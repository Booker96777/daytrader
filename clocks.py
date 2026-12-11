"""Clock comparisons that never mix datetime.time with strings.

Python 3 raises TypeError if you compare a datetime.time to a 'HH:MM' string.
Every deadline in this process goes through as_time() first.
"""
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def as_time(value):
    """Naive datetime.time from a datetime, a time, or 'HH:MM'."""
    if isinstance(value, datetime):
        return value.time().replace(tzinfo=None)
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        parts = value.strip().split(":")
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise ValueError(f"clock time must be HH:MM, got {value!r}")
        return time(int(parts[0]), int(parts[1]))
    raise TypeError(
        f"clock time must be datetime, time, or HH:MM string, got {type(value).__name__}")


def as_datetime(value):
    """Timezone-aware datetime. Naive values are treated as UTC. ISO strings are accepted."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed
    raise TypeError(
        f"timestamp must be datetime or iso string, got {type(value).__name__}")


def clock_reached(now, deadline, tz=ET):
    """True when `now` in `tz` is at or past `deadline` (time or 'HH:MM')."""
    moment = as_datetime(now).astimezone(tz)
    return as_time(moment) >= as_time(deadline)
