"""Campaign enrollment and follow-ups: who may be contacted, from which account, and when.

Nothing here sends. It decides eligibility, reserves capacity and writes
planned actions that still need approval.
"""
import json
from datetime import datetime, timedelta, timezone

from . import allocator, registry
from .db import new_id, now_iso, transaction
from .gateway import GatewayUnavailable

TOOL = {"linkedin": "linkedin.send_message", "email": "email.send"}


def create_campaign(db, name, channel, now=None):
    with transaction(db):
        row = db.execute("select id from campaigns where name = ?", (name,)).fetchone()
        if row:
            return row["id"]
        campaign_id = new_id()
        db.execute("insert into campaigns (id, name, channel, created_at) values (?, ?, ?, ?)", (campaign_id, name, channel, now_iso(now)))
        return campaign_id


def _gateway_history(gateway, people):
    """Asks the gateway whether it has already contacted these people.

    Returns {person_id: [contact, ...]} for hits and the set of person ids it
    could vouch for. Anyone not in that set is unresolved, which is not the
    same as clean.
    """
    hits, checked = {}, set()
    batch = []
    for person_id, aliases in people:
        for alias in aliases:
            batch.append((person_id, alias))
    for start in range(0, len(batch), 100):
        chunk = batch[start : start + 100]
        payload = {
            "emails": [a["value"] for _, a in chunk if a["kind"] == "email"],
            "linkedin": [a["value"] for _, a in chunk if a["kind"] == "linkedin"],
        }
        envelope = gateway.call("check_contact_history", {key: value for key, value in payload.items() if value})
        if envelope.get("status") != "completed":
            continue
        by_identifier = {(r["channel"], r["identifier"]): r for r in envelope["data"]["results"]}
        for person_id, alias in chunk:
            result = by_identifier.get((alias["kind"], alias["value"]))
            if result is None:
                continue
            checked.add(person_id)
            if result.get("contacts") or result.get("suppressed"):
                found = [dict(contact, channel=alias["kind"]) for contact in result.get("contacts") or []]
                if result.get("suppressed"):
                    found.append({"suppressed": True})
                hits.setdefault(person_id, []).extend(found)
    return hits, checked


def enroll(db, campaign_id, list_id, accounts, message_for, gateway=None, start=None, now=None):
    """Enrolls the eligible members of a list and plans their first message.

    accounts:    [{"id", "daily_capacity", "eligible"}] from the gateway's list_accounts plus local limits
    message_for: callable(person_row, alias) -> tool args, or None to skip (no draft yet)
    Returns counts and the reason each excluded person was left out.
    """
    stamp = now_iso(now)
    campaign = db.execute("select channel from campaigns where id = ?", (campaign_id,)).fetchone()
    channel = campaign["channel"]
    members = [dict(row) for row in db.execute(
        "select p.id, p.display_name, p.company from list_members m join persons p on p.id = m.person_id where m.list_id = ? order by p.id",
        (list_id,),
    )]

    report = {"enrolled": 0, "excluded": {}, "deferred_no_capacity": 0}

    def exclude(reason):
        report["excluded"][reason] = report["excluded"].get(reason, 0) + 1

    candidates = []
    for person in members:
        standing = registry.classify_person(db, person["id"])
        if standing in (registry.SUPPRESSED, registry.ACTIVE, registry.CONTACTED):
            exclude(standing)
            continue
        alias = db.execute("select kind, value from aliases where person_id = ? and kind = ? order by verified desc, value", (person["id"], channel)).fetchone()
        if not alias or (channel == "email" and not db.execute(
            "select 1 from aliases where person_id = ? and kind = 'email' and verified = 1", (person["id"],)).fetchone()):
            exclude("no_usable_identifier")
            continue
        candidates.append((person, dict(alias)))

    # The gateway may know about contact this database has lost or never saw.
    if gateway is not None and candidates:
        try:
            hits, checked = _gateway_history(gateway, [(p["id"], registry.aliases_for(db, p["id"])) for p, _ in candidates])
        except GatewayUnavailable:
            hits, checked = {}, set()
        remaining = []
        for person, alias in candidates:
            if person["id"] in hits:
                _record_gateway_contacts(db, person["id"], channel, hits[person["id"]], stamp)
                exclude(registry.CONTACTED)
            elif person["id"] not in checked:
                exclude("history_unresolved")      # not knowing is not permission
            else:
                remaining.append((person, alias))
        candidates = remaining

    reserved = allocator.reservations(db)
    first_day = allocator.parse_day(start or stamp)
    for person, alias in candidates:
        args = message_for(person, alias)
        if args is None:
            exclude("no_draft")
            continue
        slot = allocator.earliest_slot(accounts, reserved, first_day)
        if slot is None:
            report["deferred_no_capacity"] += 1
            continue
        account_id, day = slot
        with transaction(db):
            db.execute(
                "insert into enrollments (campaign_id, person_id, state, account_id) values (?, ?, 'active', ?)",
                (campaign_id, person["id"], account_id),
            )
            db.execute(
                "insert into actions (id, campaign_id, person_id, account_id, tool_id, args, due_at, updated_at) values (?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id(), campaign_id, person["id"], account_id, TOOL[channel], json.dumps(args, sort_keys=True), f"{day.isoformat()}T09:00:00Z", stamp),
            )
        reserved[(account_id, day.isoformat())] = reserved.get((account_id, day.isoformat()), 0) + 1
        report["enrolled"] += 1
    return report


def _followup_call(channel, previous, draft):
    """The tool and arguments for the next message in a conversation, or None if the draft is unusable."""
    text = (draft or {}).get("text")
    if not text:
        return None
    earlier = json.loads(previous["args"])
    if channel == "linkedin":
        if previous["thread_ref"]:
            return "linkedin.reply", {"chat_id": previous["thread_ref"], "user_id": earlier["user_id"], "text": text}
        return "linkedin.send_message", {"user_id": earlier["user_id"], "text": text}
    subject = draft.get("subject") or earlier.get("subject") or ""
    if not draft.get("subject") and not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    args = {"to": earlier["to"], "subject": subject, "text": text}
    if previous["thread_ref"]:
        args["reply_to_provider_id"] = previous["thread_ref"]      # keeps the follow-up in the same thread
    return "email.send", args


def plan_followups(db, campaign_id, accounts, message_for, wait_days=4, max_steps=3, now=None):
    """Plans the next message for people who were sent one and have not replied.

    accounts:    [{"id", "daily_capacity", "eligible"}], as for enroll
    message_for: callable(person_row, previous) -> {"text": ..., "subject"?: ...}, or None to skip (no draft yet).
                 `previous` is {"step", "tool_id", "args", "sent_at"} of the last message sent.
    wait_days:   days to leave between one message and the next
    max_steps:   messages per person in total, the first one included

    A follow-up is a planned action like any other: it needs approval, it is
    sent from the same account in the same conversation, and a reply or an
    opt-out before it is due cancels it. Safe to call as often as you like:
    a person never has more than one message waiting.
    """
    moment = now or datetime.now(timezone.utc)
    stamp = now_iso(moment)
    channel = db.execute("select channel from campaigns where id = ?", (campaign_id,)).fetchone()["channel"]
    report = {"planned": 0, "completed": 0, "skipped": {}, "deferred_no_capacity": 0}

    def skip(reason):
        report["skipped"][reason] = report["skipped"].get(reason, 0) + 1

    reserved = allocator.reservations(db)
    by_id = {account["id"]: account for account in accounts}
    enrolled = db.execute(
        "select e.person_id, e.account_id, p.display_name, p.company from enrollments e join persons p on p.id = e.person_id "
        "where e.campaign_id = ? and e.state = 'active' order by e.person_id", (campaign_id,)).fetchall()
    for row in enrolled:
        person = {"id": row["person_id"], "display_name": row["display_name"], "company": row["company"]}
        history = db.execute(
            "select * from actions where campaign_id = ? and person_id = ? and status <> 'cancelled' order by step desc, updated_at desc",
            (campaign_id, person["id"])).fetchall()
        if not history:
            continue
        last = history[0]
        if last["status"] in ("planned", "claimed"):
            continue                                    # a message is already waiting
        if last["status"] != "sent":
            skip("previous_not_confirmed")              # unknown or failed: a person looks at it first
            continue
        if db.execute("select 1 from suppressed where person_id = ?", (person["id"],)).fetchone():
            skip(registry.SUPPRESSED)
            continue
        if db.execute("select 1 from replies where person_id = ?", (person["id"],)).fetchone():
            skip("replied")
            continue
        sent_at = datetime.strptime(last["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        earliest = sent_at + timedelta(days=wait_days)
        if last["step"] >= max_steps:
            # The sequence is over. Leave time for a late reply before closing the enrollment.
            if moment >= earliest:
                with transaction(db):
                    db.execute(
                        "update enrollments set state = 'completed', stop_reason = 'sequence_finished' "
                        "where campaign_id = ? and person_id = ? and state = 'active'", (campaign_id, person["id"]))
                report["completed"] += 1
            continue

        previous = {"step": last["step"], "tool_id": last["tool_id"], "args": json.loads(last["args"]), "sent_at": last["updated_at"]}
        call = _followup_call(channel, last, message_for(person, previous))
        if call is None:
            skip("no_draft")
            continue
        # The same account for the whole conversation, or not at all.
        account = by_id.get(row["account_id"])
        first_day = max(earliest, moment).date()
        slot = allocator.earliest_slot([account], reserved, first_day) if account else None
        if slot is None:
            report["deferred_no_capacity"] += 1
            continue
        account_id, day = slot
        tool_id, args = call
        with transaction(db):
            db.execute(
                "insert into actions (id, campaign_id, person_id, step, account_id, tool_id, args, due_at, updated_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id(), campaign_id, person["id"], last["step"] + 1, account_id, tool_id, json.dumps(args, sort_keys=True), f"{day.isoformat()}T09:00:00Z", stamp),
            )
        reserved[(account_id, day.isoformat())] = reserved.get((account_id, day.isoformat()), 0) + 1
        report["planned"] += 1
    return report


def _record_gateway_contacts(db, person_id, channel, contacts, stamp):
    with transaction(db):
        for contact in contacts:
            if contact.get("suppressed"):
                db.execute("insert or ignore into suppressed (person_id, reason, at) values (?, 'gateway suppression', ?)", (person_id, stamp))
                continue
            db.execute(
                "insert or ignore into contact_log (person_id, channel, at, status, execution_id, origin) values (?, ?, ?, ?, ?, 'gateway')",
                (person_id, contact.get("channel", channel), contact.get("at", stamp), contact.get("status", "completed"), contact["execution_id"]),
            )


def approve(db, campaign_id, now=None):
    """Marks every planned action of a campaign as approved to send. A person decides this, not a script."""
    with transaction(db):
        cursor = db.execute(
            "update actions set approved = 1, updated_at = ? where campaign_id = ? and status = 'planned' and approved = 0",
            (now_iso(now), campaign_id),
        )
        return cursor.rowcount


def reconcile(db, gateway, now=None):
    """Rebuilds 'already contacted' from gateway receipts, for people this database has no record of contacting.

    Used after local state was lost. It never sends anything.
    """
    stamp = now_iso(now)
    people = []
    for row in db.execute("select id from persons where id not in (select person_id from contact_log) order by id"):
        aliases = registry.aliases_for(db, row["id"])
        if aliases:
            people.append((row["id"], aliases))
    hits, checked = _gateway_history(gateway, people)
    for person_id, contacts in hits.items():
        _record_gateway_contacts(db, person_id, "linkedin", contacts, stamp)
    return {"checked": len(checked), "recovered": len(hits)}
