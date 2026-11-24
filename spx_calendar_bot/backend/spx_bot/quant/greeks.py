"""
Black-Scholes-Merton Greeks, calendar-spread Greeks, volatility term structure, and P&L attribution.

Model: Black-Scholes-Merton for a European option on an index with continuous dividend yield q
(SPX options are European and cash-settled, so the model's exercise assumption matches):

    d1 = [ln(S/K) + (r - q + sigma^2/2) T] / (sigma sqrt(T)),   d2 = d1 - sigma sqrt(T)
    call delta = e^{-qT} N(d1)                put delta = -e^{-qT} N(-d1)
    gamma      = e^{-qT} n(d1) / (S sigma sqrt(T))                    (same for calls and puts)
    vega       = S e^{-qT} n(d1) sqrt(T)        per 1.00 (100 vol points) of volatility
    theta(call)= -S e^{-qT} n(d1) sigma / (2 sqrt T) - r K e^{-rT} N(d2) + q S e^{-qT} N(d1)   per year
    theta(put) = -S e^{-qT} n(d1) sigma / (2 sqrt T) + r K e^{-rT} N(-d2) - q S e^{-qT} N(-d1) per year

Known limitations (documented in docs/QUANT_AND_LEARNING.md): constant volatility per option (no smile
dynamics), lognormal returns (no jumps / fat tails), constant r and q, continuous hedging assumptions.
For 0DTE options the volatility smile is steep and intraday volatility is not constant; Greeks become
unstable in the last minutes, which is one reason the bot exits at 15:30.

A long calendar = long the back (later) expiry, short the front expiry, same strike:
    Greeks(calendar) = Greeks(back) - Greeks(front)
Typical sign pattern near the money: theta > 0 (the short front decays faster), vega > 0 (long the
longer-dated vega), gamma < 0 (short the higher front gamma): it profits from time passing and rising
back-month volatility, and loses on large moves of SPX.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Dict, Optional

from spx_bot.core.models import Right
from spx_bot.core.pricing import DEFAULT_DIV_YIELD, DEFAULT_RATE, bs_price, norm_cdf, norm_pdf, year_fraction

MULT = 100.0


@dataclass
class Greeks:
    price: float
    delta: float          # per 1 point of SPX
    gamma: float          # per 1 point^2
    theta_day: float      # per calendar day (price points)
    vega: float           # per 1 volatility point (0.01)

    def scaled(self, k: float) -> "Greeks":
        return Greeks(*(getattr(self, f) * k for f in ("price", "delta", "gamma", "theta_day", "vega")))

    def __sub__(self, o: "Greeks") -> "Greeks":
        return Greeks(*(getattr(self, f) - getattr(o, f) for f in ("price", "delta", "gamma", "theta_day", "vega")))

    def to_dict(self, digits: int = 4) -> Dict:
        return {k: round(v, digits) for k, v in asdict(self).items()}


def bsm_greeks(S: float, K: float, T: float, sigma: float, right: Right,
               r: float = DEFAULT_RATE, q: float = DEFAULT_DIV_YIELD) -> Greeks:
    """Price and Greeks of one European option (per 1 unit of the index, i.e. before x100)."""
    if T <= 0 or sigma <= 0:
        intrinsic = max(S - K, 0.0) if right is Right.CALL else max(K - S, 0.0)
        itm = (S > K) if right is Right.CALL else (S < K)
        return Greeks(intrinsic, (1.0 if itm else 0.0) * (1 if right is Right.CALL else -1), 0.0, 0.0, 0.0)
    sq = math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sq)
    d2 = d1 - sigma * sq
    dq, dr = math.exp(-q * T), math.exp(-r * T)
    pdf = norm_pdf(d1)
    gamma = dq * pdf / (S * sigma * sq)
    vega = S * dq * pdf * sq / 100.0
    if right is Right.CALL:
        delta = dq * norm_cdf(d1)
        theta = -S * dq * pdf * sigma / (2 * sq) - r * K * dr * norm_cdf(d2) + q * S * dq * norm_cdf(d1)
    else:
        delta = -dq * norm_cdf(-d1)
        theta = -S * dq * pdf * sigma / (2 * sq) + r * K * dr * norm_cdf(-d2) - q * S * dq * norm_cdf(-d1)
    return Greeks(bs_price(S, K, T, sigma, right, r, q), delta, gamma, theta / 365.0, vega)


def calendar_greeks(S: float, K: float, right: Right, now: datetime, front_expiry: date, back_expiry: date,
                    front_iv: float, back_iv: float, quantity: int = 1) -> Greeks:
    """Greeks of a long calendar position in DOLLARS (x100 x contracts)."""
    g_back = bsm_greeks(S, K, year_fraction(now, back_expiry), back_iv, right)
    g_front = bsm_greeks(S, K, year_fraction(now, front_expiry), front_iv, right)
    return (g_back - g_front).scaled(MULT * quantity)


def leg_vegas(S: float, K: float, right: Right, now: datetime, front_expiry: date, back_expiry: date,
              front_iv: float, back_iv: float) -> Dict[str, float]:
    return {"front": bsm_greeks(S, K, year_fraction(now, front_expiry), front_iv, right).vega * MULT,
            "back": bsm_greeks(S, K, year_fraction(now, back_expiry), back_iv, right).vega * MULT}


# ---------------------------------------------------------------------------- volatility
def forward_vol(front_iv: float, back_iv: float, t_front: float, t_back: float) -> Optional[float]:
    """Implied volatility for the period BETWEEN the two expiries (variance is additive in time):
        sigma_fwd^2 = (sigma_b^2 T_b - sigma_f^2 T_f) / (T_b - T_f)
    None if the term structure is so inverted that the forward variance is negative (an arbitrage
    signal or bad data)."""
    if t_back <= t_front or not front_iv or not back_iv:
        return None
    var = (back_iv ** 2 * t_back - front_iv ** 2 * t_front) / (t_back - t_front)
    return math.sqrt(var) if var > 0 else None


def realized_vol(prices, seconds_between: float) -> Optional[float]:
    """Annualized close-to-close realized volatility from equally spaced prices:
    sqrt(sample variance of log returns x periods per year), using 252 trading days x 6.5 h."""
    xs = [p for p in prices if p and p > 0]
    if len(xs) < 11:
        return None
    rets = [math.log(b / a) for a, b in zip(xs[:-1], xs[1:])]
    mu = sum(rets) / len(rets)
    var = sum((x - mu) ** 2 for x in rets) / (len(rets) - 1)
    periods = 252 * 6.5 * 3600 / max(seconds_between, 1.0)
    return math.sqrt(var * periods)


# ---------------------------------------------------------------------------- P&L attribution
ATTRIBUTION_KEYS = ("direction", "time", "front_vol", "back_vol", "model_residual", "costs")


def attribute_pnl(*, right: Right, strike: float, front_expiry: date, back_expiry: date, quantity: int,
                  t0: datetime, s0: float, f_iv0: float, b_iv0: float, mid0: float,
                  t1: datetime, s1: float, f_iv1: float, b_iv1: float, mid1: float,
                  realized_pnl: float) -> Dict[str, float]:
    """Explain a closed trade's P&L by full revaluation, one factor at a time (exact, no Taylor error):

        direction  = V(S1, t0, vols0) - V(S0, t0, vols0)       SPX moved
        time       = V(S1, t1, vols0) - V(S1, t0, vols0)       time passed (theta)
        front_vol  = V(S1, t1, f1, b0) - V(S1, t1, f0, b0)     short front-month IV changed
        back_vol   = V(S1, t1, f1, b1) - V(S1, t1, f1, b0)     long back-month IV changed
        model_residual = (mid1 - mid0) x 100 x qty - (sum of the above)   market vs model (smile, quotes)
        costs      = realized P&L - (mid1 - mid0) x 100 x qty  bid/ask paid + commissions

    The components add up EXACTLY to the realized P&L."""

    def v(S, t, fiv, biv):
        return (bs_price(S, strike, year_fraction(t, back_expiry), biv, right)
                - bs_price(S, strike, year_fraction(t, front_expiry), fiv, right)) * MULT * quantity

    base = v(s0, t0, f_iv0, b_iv0)
    a = v(s1, t0, f_iv0, b_iv0)
    b = v(s1, t1, f_iv0, b_iv0)
    c = v(s1, t1, f_iv1, b_iv0)
    d = v(s1, t1, f_iv1, b_iv1)
    mid_change = (mid1 - mid0) * MULT * quantity
    out = {"direction": a - base, "time": b - a, "front_vol": c - b, "back_vol": d - c,
           "model_residual": mid_change - (d - base), "costs": realized_pnl - mid_change}
    return {k: round(x, 2) for k, x in out.items()}


def explain_attribution(att: Dict[str, float], pnl: float, s0: float, s1: float, expected_move: Optional[float],
                        f_iv0: float, f_iv1: float, b_iv0: float, b_iv1: float) -> Dict:
    """Name the main driver of a trade's result in plain language."""
    factors = {k: v for k, v in att.items()}
    if pnl < 0:
        driver = min(factors, key=lambda k: factors[k])
    else:
        driver = max(factors, key=lambda k: factors[k])
    move = s1 - s0
    z = abs(move) / expected_move if expected_move else None
    text = {
        "direction": f"SPX moved {move:+.1f} pts" + (f" ({z:.1f}x the expected move)" if z else "")
                     + (" away from the strike" if pnl < 0 else " in the calendar's favour"),
        "time": "time decay" + (" did not cover the other losses" if pnl < 0 else " of the short option paid off"),
        "front_vol": f"front-month IV {f_iv0:.1%} -> {f_iv1:.1%}",
        "back_vol": f"back-month IV {b_iv0:.1%} -> {b_iv1:.1%}" + (" (long leg lost value)" if pnl < 0 else ""),
        "model_residual": "market prices moved differently from the Black-Scholes model (smile / quote changes)",
        "costs": f"bid/ask spread and commissions (${-att['costs']:,.0f})",
    }[driver]
    labels = {"direction": "DIRECTION", "time": "TIME", "front_vol": "VOLATILITY", "back_vol": "VOLATILITY",
              "model_residual": "MODEL", "costs": "COSTS"}
    return {"driver": labels[driver], "component": driver, "explanation": text, "move_points": round(move, 2),
            "move_z": round(z, 2) if z else None}
