"""
Black-Scholes pricing utilities (European options -- SPX options are European
and cash-settled, so Black-Scholes is an appropriate first-order model).

Used by: the simulator (to generate realistic premiums), the strategy (to
recover implied volatility when a feed does not supply it), and settlement.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time
from typing import Optional

from spx_bot.core.models import Right

DEFAULT_RATE = 0.04        # annual risk-free rate (assumption; configurable in the simulator)
DEFAULT_DIV_YIELD = 0.013  # SPX dividend yield (assumption)
SPXW_SETTLEMENT_TIME = time(16, 0)  # SPXW options are PM-settled at the 4:00 PM ET close

_SQRT2 = math.sqrt(2.0)
_SQRT2PI = math.sqrt(2.0 * math.pi)
_SECONDS_PER_YEAR = 365.0 * 24 * 3600


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT2PI


def year_fraction(now: datetime, expiry: date) -> float:
    """Calendar-time years from `now` until the 4:00 PM ET settlement on `expiry`."""
    expiry_dt = datetime.combine(expiry, SPXW_SETTLEMENT_TIME)
    return max(0.0, (expiry_dt - now).total_seconds()) / _SECONDS_PER_YEAR


def intrinsic(S: float, K: float, right: Right) -> float:
    return max(0.0, S - K) if right is Right.CALL else max(0.0, K - S)


def _d1_d2(S, K, T, sigma, r, q):
    vt = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / vt
    return d1, d1 - vt


def bs_price(S: float, K: float, T: float, sigma: float, right: Right,
             r: float = DEFAULT_RATE, q: float = DEFAULT_DIV_YIELD) -> float:
    if T <= 0 or sigma <= 0:
        return intrinsic(S, K, right)
    d1, d2 = _d1_d2(S, K, T, sigma, r, q)
    df_r, df_q = math.exp(-r * T), math.exp(-q * T)
    if right is Right.CALL:
        return S * df_q * norm_cdf(d1) - K * df_r * norm_cdf(d2)
    return K * df_r * norm_cdf(-d2) - S * df_q * norm_cdf(-d1)


def bs_delta(S: float, K: float, T: float, sigma: float, right: Right,
             r: float = DEFAULT_RATE, q: float = DEFAULT_DIV_YIELD) -> float:
    if T <= 0 or sigma <= 0:
        if right is Right.CALL:
            return 1.0 if S > K else 0.0
        return -1.0 if S < K else 0.0
    d1, _ = _d1_d2(S, K, T, sigma, r, q)
    df_q = math.exp(-q * T)
    return df_q * norm_cdf(d1) if right is Right.CALL else df_q * (norm_cdf(d1) - 1.0)


def bs_vega(S: float, K: float, T: float, sigma: float,
            r: float = DEFAULT_RATE, q: float = DEFAULT_DIV_YIELD) -> float:
    """Vega per 1.00 change in volatility."""
    if T <= 0 or sigma <= 0:
        return 0.0
    d1, _ = _d1_d2(S, K, T, sigma, r, q)
    return S * math.exp(-q * T) * norm_pdf(d1) * math.sqrt(T)


def implied_vol(price: float, S: float, K: float, T: float, right: Right,
                r: float = DEFAULT_RATE, q: float = DEFAULT_DIV_YIELD,
                lo: float = 1e-4, hi: float = 5.0, tol: float = 1e-6,
                max_iter: int = 200) -> Optional[float]:
    """Bisection implied volatility. Returns None if the price is outside
    no-arbitrage bounds (a sign of bad data)."""
    if price is None or T <= 0 or price <= 0:
        return None
    if price < bs_price(S, K, T, lo, right, r, q) - 1e-9:
        return None
    if price > bs_price(S, K, T, hi, right, r, q) + 1e-9:
        return None
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        if bs_price(S, K, T, mid, right, r, q) > price:
            hi = mid
        else:
            lo = mid
        if hi - lo < tol:
            break
    return 0.5 * (lo + hi)
