"""Calendar-month quota windows with configurable local reset days."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class QuotaWindow:
    period: str
    started_at: datetime
    reset_at: datetime


def _month_shift(value: datetime, months: int, reset_day: int) -> datetime:
    index = value.year * 12 + value.month - 1 + months
    year, month_zero = divmod(index, 12)
    return value.replace(year=year, month=month_zero + 1, day=reset_day)


def quota_window(now: datetime, reset_day: int, timezone_name: str) -> QuotaWindow:
    """Return the active local quota window; all returned instants are aware."""

    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(ZoneInfo(timezone_name))
    boundary = local.replace(day=reset_day, hour=0, minute=0, second=0, microsecond=0)
    start = _month_shift(boundary, -1, reset_day) if local < boundary else boundary
    reset = _month_shift(start, 1, reset_day)
    return QuotaWindow(
        period=start.date().isoformat(),
        started_at=start.astimezone(UTC),
        reset_at=reset.astimezone(UTC),
    )


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
