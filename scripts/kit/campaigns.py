"""Campaign enrollment and follow-ups: who may be contacted, from which account, and when.

Nothing here sends. It decides eligibility, reserves capacity and writes
planned actions that still need approval.
"""
import json
from datetime import date, datetime, timezone

from . import allocator, registry, settings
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

    accounts:    [{"id", "eligible"}] from the gateway's list_accounts. The daily limit per account comes from
                 the settings; add "daily_capacity" to an account only when the user set a different limit for it
    message_for: callable(person_row, alias) -> tool args, or None to skip (no draft yet)
    Returns counts and the reason each excluded person was left out.
    """
    moment = now or datetime.now(timezone.utc)
    stamp = now_iso(moment)
    values = settings.load(db)
    window = settings.Window(values)          # raises when the user's time zone is not set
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

    not_before = moment
    if start:
        not_before = max(moment, datetime.combine(date.fromisoformat(start[:10]), window.opens, tzinfo=window.zone))
    kind = allocator.kind_of(TOOL[channel])
    booked = allocator.bookings(db, window, not_before)
    for person, alias in candidates:
        args = message_for(person, alias)
        if args is None:
            exclude("no_draft")
            continue
        slot = allocator.next_slot(accounts, kind, booked, values, window, not_before)
        if slot is None:
            report["deferred_no_capacity"] += 1
            continue
        account_id, due = slot
        with transaction(db):
            db.execute(
                "insert into enrollments (campaign_id, person_id, state, account_id) values (?, ?, 'active', ?)",
                (campaign_id, person["id"], account_id),
            )
            db.execute(
                "insert into actions (id, campaign_id, person_id, account_id, tool_id, args, due_at, updated_at) values (?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id(), campaign_id, person["id"], account_id, TOOL[channel], json.dumps(args, sort_keys=True), now_iso(due), stamp),
            )
        allocator.book(booked, account_id, kind, due, window)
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


def plan_followups(db, campaign_id, accounts, message_for, wait_days=None, max_steps=None, now=None):
    """Plans the next message for people who were sent one and have not replied.

    accounts:    [{"id", "eligible"}], as for enroll
    message_for: callable(person_row, previous) -> {"text": ..., "subject"?: ...}, or None to skip (no draft yet).
                 `previous` is {"step", "tool_id", "args", "sent_at"} of the last message sent.
    wait_days:   working days to leave between one message and the next (default: the setting, 4)
    max_steps:   messages per person in total, the first one included (default: the setting, 3)

    A follow-up is a planned action like any other: it needs approval, it is
    sent from the same account in the same conversation, and a reply or an
    opt-out before it is due cancels it. Safe to call as often as you like:
    a person never has more than one message waiting.
    """
    moment = now or datetime.now(timezone.utc)
    stamp = now_iso(moment)
    channel = db.execute("select channel from campaigns where id = ?", (campaign_id,)).fetchone()["channel"]
    values = settings.load(db)
    window = settings.Window(values)
    wait_days = values["followup_wait_working_days"] if wait_days is None else wait_days
    max_steps = values["sequence_steps"] if max_steps is None else max_steps
    today = moment.astimezone(window.zone).date()
    report = {"planned": 0, "completed": 0, "skipped": {}, "deferred_no_capacity": 0}

    def skip(reason):
        report["skipped"][reason] = report["skipped"].get(reason, 0) + 1

    booked = allocator.bookings(db, window, moment)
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
        earliest = window.add_working_days(sent_at.astimezone(window.zone).date(), wait_days)
        if last["step"] >= max_steps:
            # The sequence is over. Leave time for a late reply before closing the enrollment.
            if today >= earliest:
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
        tool_id, args = call
        kind = allocator.kind_of(tool_id)
        not_before = max(moment, datetime.combine(earliest, window.opens, tzinfo=window.zone))
        slot = allocator.next_slot([account], kind, booked, values, window, not_before) if account else None
        if slot is None:
            report["deferred_no_capacity"] += 1
            continue
        account_id, due = slot
        with transaction(db):
            db.execute(
                "insert into actions (id, campaign_id, person_id, step, account_id, tool_id, args, due_at, updated_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id(), campaign_id, person["id"], last["step"] + 1, account_id, tool_id, json.dumps(args, sort_keys=True), now_iso(due), stamp),
            )
        allocator.book(booked, account_id, kind, due, window)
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


def drafts(db, campaign_id):
    """What is planned and not sent yet for a campaign, in the order it will go out: the text to show the user.

    Times are in the user's time zone. `approved` is 0 until the user has agreed.
    """
    window = settings.Window(settings.load(db))
    rows = db.execute(
        "select a.step, a.tool_id, a.account_id, a.args, a.due_at, a.approved, p.display_name, p.company from actions a "
        "join persons p on p.id = a.person_id where a.campaign_id = ? and a.status = 'planned' order by a.due_at, a.id", (campaign_id,))
    listed = []
    for row in rows:
        args = json.loads(row["args"])
        due = datetime.strptime(row["due_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(window.zone)
        entry = {
            "person": row["display_name"], "company": row["company"], "step": row["step"],
            "channel": {"email": "Email", "linkedin_message": "LinkedIn message", "linkedin_invitation": "LinkedIn invitation"}[allocator.kind_of(row["tool_id"])],
            "account_id": row["account_id"], "send_at": due.strftime("%a %d %b %H:%M"), "approved": row["approved"],
            "text": args.get("text") or args.get("message") or "",
        }
        if args.get("subject"):
            entry["subject"] = args["subject"]
        listed.append(entry)
    return listed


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
