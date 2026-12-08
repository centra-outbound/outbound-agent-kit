"""Chooses which connected account sends, and on which day.

Pure functions over plain data, so the choice is reproducible: the earliest
day with room wins, ties go to the account with the smaller ID, and when no
account has room the answer is "defer", never "send anyway".
"""
from datetime import date, timedelta


def earliest_slot(accounts, reserved, start, horizon_days=60, working_days=(0, 1, 2, 3, 4)):
    """Returns (account_id, day) or None.

    accounts: [{"id": str, "daily_capacity": int, "eligible": bool}]
    reserved: {(account_id, "YYYY-MM-DD"): count}  planned and sent actions
    start:    datetime.date, the first day to consider
    """
    usable = sorted((a for a in accounts if a.get("eligible", True) and a.get("daily_capacity", 0) > 0), key=lambda a: a["id"])
    if not usable:
        return None
    for offset in range(horizon_days):
        day = start + timedelta(days=offset)
        if day.weekday() not in working_days:
            continue
        for account in usable:
            if reserved.get((account["id"], day.isoformat()), 0) < account["daily_capacity"]:
                return account["id"], day
    return None


def reservations(db):
    """Planned and already-sent actions per account per day, from the local database."""
    rows = db.execute(
        "select account_id, substr(due_at, 1, 10) as day, count(*) as n from actions "
        "where status in ('planned','claimed','sent','unknown') group by account_id, day"
    )
    return {(row["account_id"], row["day"]): row["n"] for row in rows}


def parse_day(text):
    return date.fromisoformat(text[:10])
