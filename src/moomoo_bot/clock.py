"""Clock utilities — the frozen time interface (PRD §15).

Storage: UTC, ISO-8601 with explicit offset. Session logic: America/New_York
via zoneinfo, never a fixed UTC offset. Every later story imports these.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = timezone.utc


def now_utc() -> datetime:
    return datetime.now(UTC)


def now_et() -> datetime:
    return datetime.now(ET)


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime rejected: all timestamps must be tz-aware")
    return dt.astimezone(UTC)


def to_utc_iso(dt: datetime) -> str:
    """UTC ISO-8601 with explicit offset, e.g. 2026-11-17T14:30:00.000000Z.

    Fixed microsecond width keeps SQLite TEXT timestamps lexicographically
    sortable and never truncates sub-second ordering (citation checks)."""
    return to_utc(dt).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp; reject naive values."""
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError(f"naive timestamp rejected: {value!r}")
    return dt.astimezone(UTC)


def to_et(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime rejected")
    return dt.astimezone(ET)


def et_date(dt: datetime):
    return to_et(dt).date()


def format_dual(dt: datetime, operator_tz: str = "Asia/Singapore") -> str:
    """Notification format: ET with explicit suffix + operator local time (§15)."""
    et = to_et(dt)
    op = dt.astimezone(ZoneInfo(operator_tz))
    return (
        f"{et.strftime('%Y-%m-%d %H:%M:%S')} ET "
        f"({op.strftime('%Y-%m-%d %H:%M:%S')} {operator_tz})"
    )