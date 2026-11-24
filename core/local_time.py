"""Mila's local clock for prompts, schedules, logs and Observatory."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import settings


def local_zone() -> ZoneInfo | None:
    """Return Mila's IANA zone, or None to use OS rules for the given instant."""
    if settings.LOCAL_TIMEZONE:
        try:
            return ZoneInfo(settings.LOCAL_TIMEZONE)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return None


def now_local() -> datetime:
    """Return the current local time with its UTC offset."""
    return datetime.now(timezone.utc).astimezone(local_zone())


def local_iso(raw: str, *, display_format: str | None = None, naive_utc: bool = True) -> str:
    """Render a timestamp locally. Naive SQLite values are UTC, old file logs use OS time."""
    try:
        instant = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return raw
    if instant.tzinfo is None and naive_utc:
        instant = instant.replace(tzinfo=timezone.utc)
    local = instant.astimezone(local_zone())
    return local.strftime(display_format) if display_format else local.isoformat()
