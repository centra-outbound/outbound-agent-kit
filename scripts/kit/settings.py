"""Sending defaults, and the user's changes to them.

The defaults apply until the user states otherwise; a change is stored in the
database (`meta` table), so it holds for every later run. The time zone has no
default: it is the user's own, and nothing is planned or sent until it is set.
"""
from datetime import time, timedelta
from zoneinfo import ZoneInfo

from .db import transaction

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

DEFAULTS = {
    "timezone": "",                          # IANA name, for example Europe/Paris
    "send_from": "08:00",                    # sending window, in the user's time zone
    "send_until": "18:00",
    "send_days": "mon,tue,wed,thu,fri",
    "emails_per_day": 25,                    # per inbox, from the first day (no ramp-up)
    "linkedin_messages_per_day": 25,         # per LinkedIn account
    "linkedin_invitations_per_day": 20,      # per LinkedIn account
    "linkedin_inmails_per_month": 50,        # per LinkedIn account; each one is confirmed by the user
    "followup_wait_working_days": 4,
    "sequence_steps": 3,                     # messages per person, the first included
}

PREFIX = "setting."


class SettingsError(ValueError):
    """A setting is missing or not usable. The message says what to run."""


def _clock(text):
    try:
        hours, minutes = text.split(":")
        return time(int(hours), int(minutes))
    except (ValueError, AttributeError):
        raise SettingsError(f"not a time of day (HH:MM): {text!r}") from None


def _check(key, value):
    """Returns the value as it is stored, or raises SettingsError."""
    if key not in DEFAULTS:
        raise SettingsError(f"unknown setting {key!r}; known: {', '.join(DEFAULTS)}")
    value = str(value).strip()
    if key == "timezone":
        try:
            ZoneInfo(value)
        except Exception:
            raise SettingsError(f"not a time zone name: {value!r} (expected for example Europe/Paris)") from None
    elif key in ("send_from", "send_until"):
        _clock(value)
    elif key == "send_days":
        days = [day.strip().lower() for day in value.split(",") if day.strip()]
        if not days or any(day not in DAYS for day in days):
            raise SettingsError(f"send_days is a list such as mon,tue,wed,thu,fri; got {value!r}")
        value = ",".join(day for day in DAYS if day in days)
    else:
        if not value.isdigit() or (key in ("followup_wait_working_days", "sequence_steps") and int(value) < 1):
            raise SettingsError(f"{key} is a whole number; got {value!r}")
    return value


def load(db):
    """Every setting, the user's value where there is one, as plain values."""
    values = dict(DEFAULTS)
    for row in db.execute("select key, value from meta where key like ?", (PREFIX + "%",)):
        key = row["key"][len(PREFIX):]
        if key in DEFAULTS:
            values[key] = int(row["value"]) if isinstance(DEFAULTS[key], int) else row["value"]
    return values


def change(db, changes):
    """Stores {key: value}. All of them or none."""
    checked = {key: _check(key, value) for key, value in changes.items()}
    merged = {**load(db), **checked}
    if _clock(merged["send_from"]) >= _clock(merged["send_until"]):
        raise SettingsError("send_from must be earlier than send_until")
    with transaction(db):
        for key, value in checked.items():
            db.execute("insert into meta (key, value) values (?, ?) on conflict (key) do update set value = excluded.value", (PREFIX + key, value))
    return load(db)


class Window:
    """When sending is allowed: days of the week and hours, in the user's time zone."""

    def __init__(self, values):
        if not values["timezone"]:
            raise SettingsError("the user's time zone is not set; run: outbound.py settings --set timezone=Europe/Paris (with the user's own zone)")
        self.zone = ZoneInfo(values["timezone"])
        self.opens = _clock(values["send_from"])
        self.closes = _clock(values["send_until"])
        self.days = {DAYS.index(day) for day in values["send_days"].split(",")}
        self.minutes = (self.closes.hour - self.opens.hour) * 60 + self.closes.minute - self.opens.minute

    def is_working_day(self, day):
        return day.weekday() in self.days

    def is_open(self, moment):
        local = moment.astimezone(self.zone)
        return self.is_working_day(local.date()) and self.opens <= local.time().replace(tzinfo=None) < self.closes

    def add_working_days(self, day, count):
        while count > 0:
            day += timedelta(days=1)
            if self.is_working_day(day):
                count -= 1
        return day
