"""Absolute UTC ISO-8601 time ranges with a per-tool maximum window."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from firebreak.tools.common.errors import ErrorCode, fail

# A little clock skew between the host and the cluster is normal.
FUTURE_SLACK = timedelta(minutes=5)


@dataclass(frozen=True)
class TimeRange:
    start: datetime
    end: datetime

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


def parse_instant(value: str, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise fail(
            ErrorCode.invalid_time_range,
            f"{name}={value!r} is not ISO-8601",
            "use absolute UTC like 2026-10-27T05:30:00Z",
        ) from None
    if parsed.tzinfo is None:
        raise fail(
            ErrorCode.invalid_time_range,
            f"{name}={value!r} has no timezone",
            "append Z for UTC, e.g. 2026-10-27T05:30:00Z",
        )
    return parsed.astimezone(UTC)


def parse_range(
    start: str,
    end: str,
    max_window: timedelta,
    *,
    now: datetime | None = None,
) -> TimeRange:
    """Validate a [start, end) range; raises `ToolCallError` with a hint on bad input."""
    s, e = parse_instant(start, "start"), parse_instant(end, "end")
    if e <= s:
        raise fail(ErrorCode.invalid_time_range, "end must be after start", "swap start and end")
    if e - s > max_window:
        raise fail(
            ErrorCode.invalid_time_range,
            f"window {e - s} exceeds this tool's max of {max_window}",
            f"narrow the window to at most {max_window}, e.g. around the alert time",
        )
    if e > (now or datetime.now(UTC)) + FUTURE_SLACK:
        raise fail(ErrorCode.invalid_time_range, "end is in the future", "use end <= now")
    return TimeRange(s, e)
