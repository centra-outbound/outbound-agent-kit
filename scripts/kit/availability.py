"""Works out when a meeting could happen. Pure functions over plain data.

Times are computed in the user's own timezone, so working hours stay fixed
across daylight-saving changes. The result is a proposal: check the calendar
again immediately before creating the event.
"""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


def _parse(text, zone):
    """An ISO 8601 instant. A value without an offset is local time in `zone`."""
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value.replace(tzinfo=zone) if value.tzinfo is None else value


def busy_from_events(events, tz_name):
    """Converts calendar events (as returned by calendar.list_busy) into busy intervals.

    All-day events block the whole local day. Cancelled events are skipped.
    Events that cannot be read are treated as blocking the full day they
    mention, because an unknown is not a free slot.
    """
    zone = ZoneInfo(tz_name)
    intervals = []
    for event in events:
        if event.get("is_cancelled"):
            continue
        start, end = event.get("start") or {}, event.get("end") or {}
        try:
            if event.get("is_all_day") or start.get("type") == "date":
                first = datetime.fromisoformat(start.get("date") or start.get("date_time")[:10]).date()
                last = datetime.fromisoformat(end.get("date") or end.get("date_time", start.get("date"))[:10]).date() if end else first
                last = max(last, first + timedelta(days=1))
                intervals.append((datetime.combine(first, time.min, zone), datetime.combine(last, time.min, zone)))
            else:
                event_zone = ZoneInfo(event["timezone"]) if event.get("timezone") else zone
                intervals.append((_parse(start["date_time"], event_zone), _parse(end["date_time"], event_zone)))
        except (KeyError, TypeError, ValueError):
            day = datetime.now(zone).date()
            intervals.append((datetime.combine(day, time.min, zone), datetime.combine(day + timedelta(days=1), time.min, zone)))
    return intervals


def free_slots(busy, tz_name, first_day, days, duration_minutes=30, buffer_minutes=10,
               work_start="09:00", work_end="18:00", working_days=(0, 1, 2, 3, 4),
               now=None, min_notice_minutes=120, step_minutes=30, max_slots=6):
    """Returns up to `max_slots` free slots as (start, end) aware datetimes in the user's timezone.

    busy:      [(start, end)] aware datetimes
    first_day: datetime.date, the first local day to consider
    """
    zone = ZoneInfo(tz_name)
    now = (now or datetime.now(timezone.utc)).astimezone(zone)
    earliest = now + timedelta(minutes=min_notice_minutes)
    buffer = timedelta(minutes=buffer_minutes)
    duration = timedelta(minutes=duration_minutes)
    blocked = sorted((start.astimezone(timezone.utc) - buffer, end.astimezone(timezone.utc) + buffer) for start, end in busy)
    opens, closes = time.fromisoformat(work_start), time.fromisoformat(work_end)

    slots = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        if day.weekday() not in working_days:
            continue
        # Each candidate is built from the wall-clock time and the zone, so 09:00
        # stays 09:00 on both sides of a clock change.
        first = opens.hour * 60 + opens.minute
        last = closes.hour * 60 + closes.minute - duration_minutes
        for minute in range(first, last + 1, step_minutes):
            start = datetime.combine(day, time(minute // 60, minute % 60), zone)
            end = start + duration
            start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
            if start < earliest or any(b_start < end_utc and start_utc < b_end for b_start, b_end in blocked):
                continue
            slots.append((start, end))
            if len(slots) >= max_slots:
                return slots
    return slots


def is_still_free(busy, start, end, buffer_minutes=0):
    """The check to repeat just before booking."""
    buffer = timedelta(minutes=buffer_minutes)
    return not any(s - buffer < end and start < e + buffer for s, e in busy)
