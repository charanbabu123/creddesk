"""Business-hours calendar arithmetic (US Eastern, 9-17, Monday to Friday)."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from app.analytics.business_hours import BusinessCalendar

ET = ZoneInfo("America/New_York")
CAL = BusinessCalendar.from_config()


def et(*args: int) -> datetime:
    return datetime(*args, tzinfo=ET)


def test_add_minutes_within_a_day() -> None:
    assert CAL.add_minutes(et(2026, 11, 2, 10, 0), 90) == et(2026, 11, 2, 11, 30).astimezone(UTC)


def test_add_minutes_rolls_over_nights_and_weekends() -> None:
    # Friday 16:30 + 60 business minutes = Monday 09:30.
    assert CAL.add_minutes(et(2026, 11, 6, 16, 30), 60) == et(2026, 11, 9, 9, 30).astimezone(UTC)
    # Saturday counts from Monday's opening.
    assert CAL.add_minutes(et(2026, 11, 7, 12, 0), 30) == et(2026, 11, 9, 9, 30).astimezone(UTC)


def test_minutes_between_skips_closed_hours() -> None:
    assert CAL.minutes_between(et(2026, 11, 6, 16, 0), et(2026, 11, 9, 10, 0)) == 120
    assert CAL.minutes_between(et(2026, 11, 2, 18, 0), et(2026, 11, 2, 20, 0)) == 0
    assert CAL.minutes_between(et(2026, 11, 3, 9, 0), et(2026, 11, 2, 9, 0)) == 0


def test_round_trip_across_dst_change() -> None:
    start = et(2026, 10, 30, 15, 0)  # DST ends 2026-11-01 in the US
    later = CAL.add_minutes(start, 600)
    assert CAL.minutes_between(start, later) == pytest.approx(600)
    assert CAL.minutes_per_day == 480


def test_naive_datetimes_are_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        CAL.add_minutes(datetime(2026, 11, 2, 10, 0), 5)
