"""Time helpers. All stored timestamps are UTC ISO-8601; display and session rules use Asia/Kolkata."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class Clock:
    """Injectable clock so tests can control time."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeClock(Clock):
    def __init__(self, start: datetime) -> None:
        self._now = start.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        from datetime import timedelta

        self._now = self._now + timedelta(seconds=seconds)

    def set(self, when: datetime) -> None:
        self._now = when.astimezone(timezone.utc)


def to_iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def ist(dt: datetime) -> datetime:
    return dt.astimezone(IST)


def ist_str(value: str | datetime | None) -> str:
    if value is None:
        return ""
    dt = from_iso(value) if isinstance(value, str) else value
    if dt is None:
        return ""
    return ist(dt).strftime("%d-%b %H:%M:%S")
