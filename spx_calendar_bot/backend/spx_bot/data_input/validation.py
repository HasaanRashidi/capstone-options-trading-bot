"""
Market-data validation (CR-06): reject missing, stale, crossed or malformed
data instead of "guessing" (PR1 Problem Definition).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import List

from spx_bot.core.models import CalendarSpread, ChainSnapshot, OptionQuote


@dataclass
class ValidationResult:
    issues: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues


def _bad_number(x) -> bool:
    return x is None or not isinstance(x, (int, float)) or math.isnan(x) or math.isinf(x)


def validate_quote(q: OptionQuote, now: datetime, max_age_s: float) -> List[str]:
    k = q.contract.key
    issues = []
    if _bad_number(q.bid) or _bad_number(q.ask):
        return [f"{k}: missing bid/ask"]
    if q.bid < 0 or q.ask <= 0:
        issues.append(f"{k}: non-positive quote (bid={q.bid}, ask={q.ask})")
    if q.bid > q.ask:
        issues.append(f"{k}: crossed quote (bid {q.bid} > ask {q.ask})")
    age = (now - q.timestamp).total_seconds()
    if age > max_age_s:
        issues.append(f"{k}: stale quote ({age:.0f}s old > {max_age_s:.0f}s)")
    if age < -max_age_s:
        issues.append(f"{k}: quote timestamp in the future ({-age:.0f}s)")
    return issues


def validate_snapshot(snap: ChainSnapshot, now: datetime, max_age_s: float) -> ValidationResult:
    res = ValidationResult()
    if snap is None:
        res.issues.append("no snapshot")
        return res
    if _bad_number(snap.underlying_price) or snap.underlying_price <= 0:
        res.issues.append(f"invalid underlying price {snap.underlying_price}")
    age = (now - snap.timestamp).total_seconds()
    if age > max_age_s:
        res.issues.append(f"stale snapshot ({age:.0f}s old > {max_age_s:.0f}s)")
    if not snap.quotes:
        res.issues.append("empty option chain")
    return res


def validate_spread_quotes(spread: CalendarSpread, snap: ChainSnapshot,
                           now: datetime, max_age_s: float) -> List[str]:
    issues = []
    for leg in (spread.short_leg, spread.long_leg):
        q = snap.quotes.get(leg.key)
        if q is None:
            issues.append(f"{leg.key}: not in chain")
        else:
            issues.extend(validate_quote(q, now, max_age_s))
    return issues
