"""Injectable UTC clock and RFC3339 formatting helpers for the memory engine."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Protocol

_RFC3339_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


class Clock(Protocol):
    """Anything that can answer the current time; tests inject deterministic clocks."""

    def now(self) -> datetime: ...


class SystemClock:
    """Default wall clock; always timezone-aware UTC."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


def to_rfc3339_millis(value: datetime) -> str:
    """Format an aware datetime as ``YYYY-MM-DDTHH:MM:SS.sssZ`` (UTC millisecond precision)."""

    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def parse_rfc3339_utc(value: str) -> datetime:
    """Parse an RFC3339 UTC timestamp; reject naive or non-UTC strings."""

    if not isinstance(value, str) or not _RFC3339_UTC.match(value):
        raise ValueError("value must be an RFC3339 UTC timestamp ending with Z")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError("value must be a valid calendar timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError("value must be UTC")
    return parsed.astimezone(timezone.utc)
