"""Runtime monitors: API rate limiter (CR-08), error-rate monitor (ER-03), kill switch."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Deque, List, Optional, Tuple

from spx_bot.core.clock import Clock


class RateLimiter:
    """Sliding one-second window. acquire() blocks (via the clock) until a
    request slot is free, so request loops can never exceed the limit."""

    def __init__(self, max_per_second: int):
        self.max = int(max_per_second)
        self._stamps: Deque[datetime] = deque()
        self.throttled = 0

    def acquire(self, clock: Clock) -> None:
        while True:
            now = clock.now()
            while self._stamps and (now - self._stamps[0]).total_seconds() >= 1.0:
                self._stamps.popleft()
            if len(self._stamps) < self.max:
                self._stamps.append(now)
                return
            self.throttled += 1
            wait = 1.0 - (now - self._stamps[0]).total_seconds()
            clock.sleep(max(wait, 0.01))


class ErrorRateMonitor:
    """ER-03: trip if API error rate > threshold over the window (once there
    are enough samples), or after N consecutive failures."""

    def __init__(self, threshold: float, window_s: float, min_samples: int, max_consecutive: int):
        self.threshold = threshold
        self.window_s = window_s
        self.min_samples = min_samples
        self.max_consecutive = max_consecutive
        self._events: Deque[Tuple[datetime, bool]] = deque()
        self.consecutive_errors = 0
        self.total_calls = 0
        self.total_errors = 0

    def record(self, now: datetime, ok: bool) -> None:
        self._events.append((now, ok))
        self.total_calls += 1
        if ok:
            self.consecutive_errors = 0
        else:
            self.total_errors += 1
            self.consecutive_errors += 1

    def stats(self, now: datetime) -> Tuple[float, int]:
        while self._events and (now - self._events[0][0]).total_seconds() > self.window_s:
            self._events.popleft()
        n = len(self._events)
        errs = sum(1 for _, ok in self._events if not ok)
        return (errs / n if n else 0.0), n

    def check(self, now: datetime) -> Optional[str]:
        rate, n = self.stats(now)
        if n >= self.min_samples and rate > self.threshold:
            return f"API error rate {rate:.1%} over last {self.window_s:.0f}s exceeds {self.threshold:.0%}"
        if self.consecutive_errors >= self.max_consecutive:
            return f"{self.consecutive_errors} consecutive API failures"
        return None


@dataclass
class KillSwitch:
    tripped: bool = False
    reason: str = ""
    tripped_at: Optional[datetime] = None
    history: List[Tuple[datetime, str]] = field(default_factory=list)

    def trip(self, reason: str, now: datetime) -> bool:
        """Returns True the first time it trips. Manual restart required to reset."""
        self.history.append((now, reason))
        if self.tripped:
            return False
        self.tripped, self.reason, self.tripped_at = True, reason, now
        return True


