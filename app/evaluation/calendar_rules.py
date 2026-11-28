"""US equity session counting for the 20-business-day evaluation."""

from __future__ import annotations

from datetime import date, timedelta

from app.ai.calendar import US_EARLY_CLOSES, is_trading_day, session_bar_starts

REGULAR_BARS = 78


def session_kind(day: date) -> str | None:
    """Return the session label, or None when the US cash market is closed."""
    if not is_trading_day("US", day):
        return None
    if day in US_EARLY_CLOSES:
        return "短縮取引日"
    return "通常取引日"


def expected_bar_count(day: date) -> int:
    if session_kind(day) is None:
        return 0
    return len(session_bar_starts("US", day))


def next_trading_days(start: date, count: int) -> list[date]:
    """The next `count` US cash sessions on or after `start`, including early closes."""
    if count < 0:
        raise ValueError("count must be zero or positive")
    found: list[date] = []
    cursor = start
    while len(found) < count:
        if session_kind(cursor) is not None:
            found.append(cursor)
        cursor += timedelta(days=1)
    return found
