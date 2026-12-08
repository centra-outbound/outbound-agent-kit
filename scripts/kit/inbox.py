"""Turns gateway events into local facts. Deterministic: no model is involved.

A reply from someone we contacted stops their campaigns straight away, before
anything else is decided about it. Reading and answering the reply is the
agent's job afterwards. Message content is never stored here.
"""
from . import identity
from .db import now_iso, transaction

CURSOR = "events_cursor"
NOTICES = {"account.connected", "account.connected_unpaid", "account.fee_unpaid", "account.disconnected_unpaid", "account.status.disconnected", "account.status.errored", "account.remove"}


def _cursor(db):
    row = db.execute("select value from meta where key = ?", (CURSOR,)).fetchone()
    return int(row["value"]) if row else 0


def _person_for_chat(db, chat_id):
    row = db.execute("select person_id from actions where thread_ref = ? limit 1", (chat_id,)).fetchone() if chat_id else None
    return row["person_id"] if row else None


def _person_for_alias(db, kind, value):
    normalised = identity.normalize(kind, value) if value else ""
    row = db.execute("select person_id from aliases where kind = ? and value = ?", (kind, normalised)).fetchone() if normalised else None
    return row["person_id"] if row else None


def _email_sender(gateway, event):
    """The sender's address, read through the gateway. None if it cannot be told."""
    envelope = gateway.call("execute_tool", {
        "tool_id": "email.get",
        "args": {"email_id": event["email_id"]},
        "account_id": event["account_id"],
        "idempotency_key": f"read-event-{event['id']}",
    })
    data = envelope.get("data") if envelope.get("status") == "completed" else None
    sender = (data or {}).get("from") if isinstance(data, dict) else None
    if isinstance(sender, dict):
        return sender.get("email") or sender.get("identifier")
    return sender if isinstance(sender, str) else None


def _record_reply(db, event, person_id, channel, thread_ref, stamp):
    """Stops the person's campaigns and files the reply. Safe to repeat for the same event."""
    with transaction(db):
        inserted = db.execute(
            "insert or ignore into replies (event_id, person_id, channel, account_id, thread_ref, at) values (?, ?, ?, ?, ?, ?)",
            (event["id"], person_id, channel, event["account_id"], thread_ref, event.get("occurred_at") or stamp),
        ).rowcount
        db.execute("update enrollments set state = 'stopped', stop_reason = 'replied' where person_id = ? and state = 'active'", (person_id,))
        db.execute("update actions set status = 'cancelled', error = 'replied', updated_at = ? where person_id = ? and status = 'planned'", (stamp, person_id))
    return bool(inserted)


def poll(db, gateway, now=None, max_pages=20):
    """Fetches new events since the stored cursor and applies them.

    Returns {"replies": n, "ignored": n, "notices": [...]}. If the gateway
    cannot be reached nothing is lost: the cursor only moves after a page has
    been applied.
    """
    stamp = now_iso(now)
    summary = {"replies": 0, "ignored": 0, "notices": []}
    for _ in range(max_pages):
        cursor = _cursor(db)
        envelope = gateway.call("get_events", {"after": cursor, "limit": 200})
        if envelope.get("status") != "completed":
            break
        events = envelope["data"]["events"]
        for event in events:
            kind = event.get("type")
            person_id, channel, thread_ref = None, None, None
            if kind == "message.new" and not event.get("is_sender"):
                channel, thread_ref = "linkedin", event.get("chat_id")
                person_id = _person_for_chat(db, thread_ref) or _person_for_alias(db, "linkedin", event.get("sender_id"))
            elif kind == "email.new" and event.get("email_id"):
                channel, thread_ref = "email", event["email_id"]
                person_id = _person_for_alias(db, "email", _email_sender(gateway, event))
            elif kind in NOTICES:
                summary["notices"].append({"type": kind, "account_id": event.get("account_id")})
                continue

            if person_id and _record_reply(db, event, person_id, channel, thread_ref, stamp):
                summary["replies"] += 1
            elif not person_id:
                summary["ignored"] += 1      # our own sends, or mail from people we never contacted

        next_cursor = envelope["data"].get("next_cursor", cursor)
        with transaction(db):
            db.execute("insert into meta (key, value) values (?, ?) on conflict (key) do update set value = excluded.value", (CURSOR, str(next_cursor)))
        if not events or next_cursor == cursor:
            break
    return summary


def open_replies(db):
    """Replies the agent has not dealt with yet, oldest first."""
    return [dict(row) for row in db.execute(
        "select r.event_id, r.person_id, p.display_name, p.company, r.channel, r.account_id, r.thread_ref, r.at "
        "from replies r join persons p on p.id = r.person_id where r.handled = 0 order by r.at"
    )]


def mark_handled(db, event_id):
    with transaction(db):
        db.execute("update replies set handled = 1 where event_id = ?", (event_id,))
