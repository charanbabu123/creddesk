"""Business-hours calendar arithmetic for SLA timing (SPEC §7.3, §18).

A `BusinessCalendar` has a time zone, daily working hours and working weekdays (no holidays yet).
`add_minutes` moves forward by working minutes; `minutes_between` counts working minutes between
two instants. All datetimes must be timezone-aware; results come back in UTC.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

US_EASTERN = "America/New_York"


@dataclass(frozen=True)
class BusinessCalendar:
    tz: ZoneInfo
    start: time = time(9, 0)
    end: time = time(17, 0)
    workdays: frozenset[int] = frozenset({0, 1, 2, 3, 4})  # Monday = 0

    @classmethod
    def from_config(
        cls, timezone: str = US_EASTERN, start: str = "09:00", end: str = "17:00",
        workdays: list[int] | None = None,
    ) -> BusinessCalendar:  # fmt: skip
        return cls(
            tz=ZoneInfo(timezone),
            start=time.fromisoformat(start),
            end=time.fromisoformat(end),
            workdays=frozenset(workdays if workdays is not None else [0, 1, 2, 3, 4]),
        )

    @property
    def minutes_per_day(self) -> float:
        today = datetime(2000, 1, 3)
        return (
            datetime.combine(today, self.end) - datetime.combine(today, self.start)
        ).seconds / 60

    def _window(self, day: datetime) -> tuple[datetime, datetime] | None:
        if day.weekday() not in self.workdays:
            return None
        opens = datetime.combine(day.date(), self.start, tzinfo=self.tz)
        closes = datetime.combine(day.date(), self.end, tzinfo=self.tz)
        return opens, closes

    def add_minutes(self, start: datetime, minutes: float) -> datetime:
        if start.tzinfo is None:
            raise ValueError("start must be timezone-aware")
        if minutes < 0:
            raise ValueError("minutes must be >= 0")
        current = start.astimezone(self.tz)
        remaining = minutes
        for _ in range(3660):  # ten years of days is plenty
            window = self._window(current)
            if window is not None:
                opens, closes = window
                begin = max(current, opens)
                if begin < closes:
                    available = (closes - begin).total_seconds() / 60
                    if remaining <= available:
                        return (begin + timedelta(minutes=remaining)).astimezone(UTC)
                    remaining -= available
            next_day = (current + timedelta(days=1)).date()
            current = datetime.combine(next_day, time(0, 0), tzinfo=self.tz)
        raise ValueError("too many minutes")

    def minutes_between(self, a: datetime, b: datetime) -> float:
        if a.tzinfo is None or b.tzinfo is None:
            raise ValueError("datetimes must be timezone-aware")
        if b <= a:
            return 0.0
        current = a.astimezone(self.tz)
        end = b.astimezone(self.tz)
        total = 0.0
        while current < end:
            window = self._window(current)
            if window is not None:
                opens, closes = window
                lo = max(current, opens)
                hi = min(end, closes)
                if hi > lo:
                    total += (hi - lo).total_seconds() / 60
            next_day = (current + timedelta(days=1)).date()
            current = datetime.combine(next_day, time(0, 0), tzinfo=self.tz)
        return total
