"""Consistent user-facing formatting for trusted timestamps."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import overload
from zoneinfo import ZoneInfo


def stored_utc(value: datetime) -> datetime:
    """Normalize a persisted timestamp; naive database values are UTC."""

    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return aware.astimezone(UTC)


def local_datetime(value: datetime, timezone: str) -> datetime:
    """Convert one persisted UTC timestamp to an explicit local datetime."""

    return stored_utc(value).astimezone(ZoneInfo(timezone))


def view_moment(seconds: float) -> str:
    """A stored epoch time as Work material shows it: UTC+8, to the second."""

    return datetime.fromtimestamp(seconds, timezone(timedelta(hours=8))).isoformat(
        timespec="seconds"
    )


# The last second UTC+8 can write. A wait may be registered for later than that.
_LAST_VIEW_SECOND = 253402271999.0


def view_clock(seconds: float, now: float) -> str:
    """A stored epoch time at a glance: the UTC+8 clock, dated when it is not today."""

    zone = timezone(timedelta(hours=8))
    moment = datetime.fromtimestamp(min(seconds, _LAST_VIEW_SECOND), zone)
    today = datetime.fromtimestamp(now, zone)
    if moment.date() == today.date():
        return f"{moment:%H:%M}"
    return f"{moment:%m-%d %H:%M}" if moment.year == today.year else f"{moment:%Y-%m-%d %H:%M}"


@overload
def utc_iso(value: datetime) -> str: ...


@overload
def utc_iso(value: None) -> None: ...


def utc_iso(value: datetime | None) -> str | None:
    """Render a persisted timestamp with an explicit UTC offset."""

    return stored_utc(value).isoformat() if value is not None else None


@overload
def local_iso(value: datetime, timezone: str) -> str: ...


@overload
def local_iso(value: None, timezone: str) -> None: ...


def local_iso(value: datetime | None, timezone: str) -> str | None:
    """Render a stored UTC timestamp in an explicit IANA timezone."""

    if value is None:
        return None
    return local_datetime(value, timezone).isoformat()


def local_text(value: datetime | None, timezone: str) -> str:
    """Render a compact local timestamp suitable for QQ messages."""

    rendered = local_iso(value, timezone)
    if rendered is None:
        return "无"
    return datetime.fromisoformat(rendered).strftime("%Y-%m-%d %H:%M:%S")


def runtime_current_time(value: datetime) -> str:
    """Render the trusted current time for runtime context, always in UTC+8."""

    local = stored_utc(value).astimezone(timezone(timedelta(hours=8)))
    return f"{local:%Y-%m-%d %H:%M:%S} 星期{'一二三四五六日'[local.weekday()]} (UTC+8)"
