"""Days and months in the shop's time zone.

Timestamps are stored as naive UTC. Days must start at midnight in the shop
(settings.TIMEZONE), not at midnight UTC, which is 8 AM in the Philippines.
"""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from config import settings

try:
    LOCAL_TZ = ZoneInfo(settings.TIMEZONE)
except Exception:          # a typo in .env must not break every page
    LOCAL_TZ = ZoneInfo("UTC")


def to_local(dt: datetime) -> datetime:
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(LOCAL_TZ)


def today() -> date:
    return datetime.now(LOCAL_TZ).date()


def utc_start(day: date) -> datetime:
    """Naive UTC time at which `day` starts in the shop."""
    local = datetime.combine(day, time.min, tzinfo=LOCAL_TZ)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def month_range(month: date) -> tuple[datetime, datetime]:
    """Naive UTC start and end of the month that contains `month`."""
    first = month.replace(day=1)
    return utc_start(first), utc_start((first + timedelta(days=32)).replace(day=1))


def sqlite_offset() -> str:
    """Modifier for SQLite's date(): turns a stored UTC time into the shop's day."""
    return f"{int(datetime.now(LOCAL_TZ).utcoffset().total_seconds())} seconds"
