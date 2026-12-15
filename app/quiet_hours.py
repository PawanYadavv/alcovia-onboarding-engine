"""Quiet hours. All times in the DB are UTC. We convert to the window's timezone
(Asia/Kolkata) only to read the wall clock. So it is correct wherever the server runs."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


def next_allowed(t: datetime, window: dict) -> datetime:
    """Earliest moment >= t inside the send window.
    Example: due 22:00 IST -> 08:00 IST next day (delayed, never skipped)."""
    tz = ZoneInfo(window["timezone"])
    local = t.astimezone(tz)
    start, end = time.fromisoformat(window["start"]), time.fromisoformat(window["end"])

    if start <= local.time() < end:
        return t                                   # allowed right now
    day = local.date() if local.time() < start else local.date() + timedelta(days=1)
    return datetime.combine(day, start, tzinfo=tz).astimezone(timezone.utc)


def is_allowed(t: datetime, window: dict) -> bool:
    return next_allowed(t, window) == t


def next_local_time(t: datetime, hhmm: str, tz_name: str = "Asia/Kolkata") -> datetime:
    """Next time it is HH:MM (local), strictly after t. Used for the daily study-log check."""
    tz = ZoneInfo(tz_name)
    local = t.astimezone(tz)
    target = datetime.combine(local.date(), time.fromisoformat(hhmm), tzinfo=tz)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(timezone.utc)



def local_date(t: datetime, tz_name: str = "Asia/Kolkata"):
    return t.astimezone(ZoneInfo(tz_name)).date()



