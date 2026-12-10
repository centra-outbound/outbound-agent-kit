"""Chooses which connected account sends, on which day and at what time.

Pure functions over plain data, so the choice is reproducible: the earliest
day with room wins, ties go to the account with the smaller ID, and when no
account has room the answer is "defer", never "send anyway".

Each kind of action has its own daily limit per account (emails, LinkedIn
messages, LinkedIn invitations). A day's sends are spread over the sending
window instead of leaving together when it opens.
"""
from datetime import datetime, timedelta, timezone

LIMIT_SETTING = {
    "email": "emails_per_day",
    "linkedin_message": "linkedin_messages_per_day",
    "linkedin_invitation": "linkedin_invitations_per_day",
}


def kind_of(tool_id):
    """Which daily limit an action counts against."""
    if tool_id.startswith("email."):
        return "email"
    return "linkedin_invitation" if tool_id == "linkedin.send_invitation" else "linkedin_message"


def next_slot(accounts, kind, booked, values, window, not_before, horizon_days=60):
    """Returns (account_id, due) with `due` an aware UTC datetime, or None.

    accounts:   [{"id": str, "eligible": bool, "daily_capacity"?: int}]; without
                daily_capacity the limit for this kind of action in the settings applies
    booked:     {(account_id, kind, "YYYY-MM-DD"): [count, last due as local datetime]}, see `bookings`
    values:     settings.load(db)
    window:     settings.Window
    not_before: aware datetime; nothing is planned earlier than this
    """
    default = values[LIMIT_SETTING[kind]]
    usable = sorted((a for a in accounts if a.get("eligible", True) and a.get("daily_capacity", default) > 0), key=lambda a: a["id"])
    if not usable:
        return None
    start = not_before.astimezone(window.zone)
    for offset in range(horizon_days):
        day = start.date() + timedelta(days=offset)
        if not window.is_working_day(day):
            continue
        opens = datetime.combine(day, window.opens, tzinfo=window.zone)
        closes = datetime.combine(day, window.closes, tzinfo=window.zone)
        for account in usable:
            capacity = account.get("daily_capacity", default)
            count, last = booked.get((account["id"], kind, day.isoformat()), (0, None))
            if count >= capacity:
                continue
            due = max(opens, start)
            if last is not None:
                due = max(due, last + timedelta(minutes=window.minutes / capacity))
            if due < closes:
                return account["id"], due.astimezone(timezone.utc)
    return None


def book(booked, account_id, kind, due, window):
    """Records a slot handed out by `next_slot`, so the next call sees it."""
    local = due.astimezone(window.zone)
    entry = booked.setdefault((account_id, kind, local.date().isoformat()), [0, None])
    entry[0] += 1
    entry[1] = local if entry[1] is None else max(entry[1], local)


def bookings(db, window, since):
    """Planned and already-sent actions per account, kind and local day, from the local database."""
    booked = {}
    rows = db.execute(
        "select account_id, tool_id, due_at from actions where status in ('planned','claimed','sent','unknown') and due_at >= ?",
        ((since - timedelta(days=2)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),),
    )
    for row in rows:
        due = datetime.strptime(row["due_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        book(booked, row["account_id"], kind_of(row["tool_id"]), due, window)
    return booked
