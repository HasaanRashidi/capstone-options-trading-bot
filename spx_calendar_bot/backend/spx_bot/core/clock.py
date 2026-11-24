"""
Clock abstraction.

SimClock lets a full 6.5-hour trading session run in seconds (and makes tests
deterministic). MarketClock is real time in US/Eastern, optionally shifted back
by a data delay (used with the ~15-minute delayed Cboe feed). RealClock is
MarketClock with no delay (used with the IBKR paper connection).
All engine code calls clock.now()/clock.sleep() -- never time.time() directly.
"""
from __future__ import annotations

import time as _time
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 - tz database missing (pip install tzdata)
    _ET = None


def utc_to_eastern(utc_naive: datetime) -> datetime:
    """Naive UTC datetime -> naive US/Eastern datetime (DST aware)."""
    aware = utc_naive.replace(tzinfo=timezone.utc)
    if _ET is not None:
        return aware.astimezone(_ET).replace(tzinfo=None)
    # Fallback: US DST = 2nd Sunday of March 07:00 UTC .. 1st Sunday of November 06:00 UTC
    y = utc_naive.year
    mar = datetime(y, 3, 8) + timedelta(days=(6 - datetime(y, 3, 8).weekday()) % 7)
    nov = datetime(y, 11, 1) + timedelta(days=(6 - datetime(y, 11, 1).weekday()) % 7)
    dst = mar + timedelta(hours=7) <= utc_naive < nov + timedelta(hours=6)
    return utc_naive - timedelta(hours=4 if dst else 5)


def eastern_now() -> datetime:
    return utc_to_eastern(datetime.now(timezone.utc).replace(tzinfo=None))


class Clock(ABC):
    @abstractmethod
    def now(self) -> datetime: ...

    @abstractmethod
    def sleep(self, seconds: float) -> None: ...

    @property
    def is_simulated(self) -> bool:
        return False


class SimClock(Clock):
    def __init__(self, start: datetime):
        self._now = start

    def now(self) -> datetime:
        return self._now

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self._now += timedelta(seconds=seconds)

    def set(self, when: datetime) -> None:
        self._now = when

    @property
    def is_simulated(self) -> bool:
        return True


class PacedSimClock(SimClock):
    """Simulated time that also waits in real time, `speed` times faster than
    reality (e.g. speed=10 plays a 6.5 h session in 39 min). Used to watch a
    simulated session live. Playback can be paused, resumed and re-speeded.

    It keeps a schedule (real time = anchor + simulated time / speed), so short
    processing delays are caught up instead of slowly drifting behind. While
    paused, simulated time stands still; sleep() then returns every 0.25 s of
    real time without advancing, so the bot keeps processing commands (close a
    position, emergency stop) during a pause."""

    PAUSE_POLL_S = 0.25

    def __init__(self, start: datetime, speed: float = 120.0):
        super().__init__(start)
        self.speed = max(1.0, float(speed))
        self.paused = False
        self._anchor()

    def _anchor(self) -> None:
        self._real0, self._sim0 = _time.monotonic(), self._now

    def sleep(self, seconds: float) -> None:
        if self.paused:
            _time.sleep(self.PAUSE_POLL_S)
            return
        super().sleep(seconds)
        if seconds > 0:
            target = self._real0 + (self._now - self._sim0).total_seconds() / self.speed
            wait = target - _time.monotonic()
            if wait > 0:
                _time.sleep(wait)
            elif wait < -2.0:                     # far behind (heavy load): don't try to catch up in a burst
                self._anchor()

    def set(self, when: datetime) -> None:      # jumping to the open is instant
        super().set(when)
        self._anchor()

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False
        self._anchor()

    def set_speed(self, speed: float) -> None:
        self.speed = max(1.0, float(speed))
        self._anchor()


class MarketClock(Clock):
    """Wall-clock time in US/Eastern (independent of the computer's time zone),
    minus `delay_minutes` when trading on delayed data."""

    def __init__(self, delay_minutes: float = 0.0):
        self.delay = timedelta(minutes=delay_minutes)

    def now(self) -> datetime:
        return eastern_now() - self.delay

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            _time.sleep(seconds)


class RealClock(MarketClock):
    def __init__(self):
        super().__init__(0.0)
