"""Fixed Beijing-time check slots for the locally running watcher."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone


BEIJING = timezone(timedelta(hours=8), "UTC+08:00")


@dataclass(frozen=True)
class CheckSchedule:
    interval_minutes: int = 30
    start_hour: int = 8
    end_hour: int = 22

    def __post_init__(self) -> None:
        if not 0 <= self.start_hour < self.end_hour <= 23 or self.interval_minutes < 1:
            raise ValueError("Invalid scheduling window or interval.")

    def next_at(self, now: datetime) -> datetime:
        """Return the next slot (including exactly now), expressed in Beijing time."""
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("An aware datetime is required.")
        local = now.astimezone(BEIJING)
        start = datetime.combine(local.date(), time(self.start_hour), tzinfo=BEIJING)
        end = datetime.combine(local.date(), time(self.end_hour), tzinfo=BEIJING)
        if local <= start:
            return start
        if local > end:
            return start + timedelta(days=1)
        step = timedelta(minutes=self.interval_minutes)
        count, remainder = divmod(local - start, step)
        return min(end, start + (count + bool(remainder)) * step)

    def minute_window(self) -> tuple[str, str]:
        return f"{self.start_hour:02d}:00", f"{self.end_hour:02d}:00"
