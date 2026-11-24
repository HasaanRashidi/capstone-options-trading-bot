"""
US equity-options trading calendar (regular hours, ET).

All datetimes in this project are *naive datetimes in US/Eastern time*
(Ontario is also on Eastern time, so a local clock matches).
Early-close days (1:00 PM) are not modelled -- see docs/ASSUMPTIONS.md.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import List

SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(16, 0)

# NYSE/Cboe full-day holidays (2026-2027)
HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
}


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


@lru_cache(maxsize=4096)
def add_trading_days(d: date, n: int) -> date:
    """Trading day `n` sessions after `d` (n=0 returns d itself if it trades,
    otherwise the next trading day)."""
    cur = d
    while not is_trading_day(cur):
        cur += timedelta(days=1)
    steps = 0
    while steps < n:
        cur += timedelta(days=1)
        if is_trading_day(cur):
            steps += 1
    return cur


@lru_cache(maxsize=4096)
def trading_days_between(start: date, end: date) -> int:
    """Number of trading sessions from start to end (0 if same day)."""
    if end <= start:
        return 0
    n, cur = 0, start
    while cur < end:
        cur += timedelta(days=1)
        if is_trading_day(cur):
            n += 1
    return n


def next_trading_days(start: date, count: int) -> List[date]:
    return list(_next_trading_days(start, count))


@lru_cache(maxsize=1024)
def _next_trading_days(start: date, count: int):
    out, cur = [], start
    while len(out) < count:
        if is_trading_day(cur):
            out.append(cur)
        cur += timedelta(days=1)
    return tuple(out)


def session_open(d: date) -> datetime:
    return datetime.combine(d, SESSION_OPEN)


def session_close(d: date) -> datetime:
    return datetime.combine(d, SESSION_CLOSE)
