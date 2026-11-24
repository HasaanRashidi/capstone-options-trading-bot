"""
Entry features: the quantitative description of a calendar-spread opportunity at the moment of a
decision. The SAME function is used (a) live by the decision engine and (b) to build the learning
dataset, so the model is trained on exactly what it will see when trading.

No look-ahead: every input is known at the decision time (quotes of that minute, SPX path up to that
minute, the expiry dates). Outcomes are attached later from the recorded price path.
"""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Dict, Optional

from spx_bot.core.models import Right
from spx_bot.core.pricing import year_fraction

from .greeks import calendar_greeks, forward_vol

# features given to the machine-learning model (kept small on purpose: little data -> few, meaningful inputs)
ML_FEATURES = ["is_call", "trend_aligned", "abs_moneyness_z", "rv_iv", "iv_ratio", "term_slope", "cost_ratio",
               "theta_per_debit", "vega_per_debit", "gamma_risk", "minutes_to_exit", "model_ev_rv_ratio"]


def vol_ratio_estimate(realized_vol: Optional[float], implied_vol: Optional[float], minutes_since_open: float) -> float:
    """Volatility forecast for the rest of the day as a multiple of implied volatility: an equal blend of
    today's realized and the implied volatility (implied only before 30 min of data), clipped to [0.6, 1.2]."""
    if realized_vol and implied_vol and minutes_since_open >= 30:
        return min(1.2, max(0.6, 0.5 + 0.5 * realized_vol / implied_vol))
    return 1.0


def _d(v) -> date:
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def entry_features(*, side: str, now: datetime, spot: float, strike: float, front_expiry, back_expiry,
                   front_iv: Optional[float], back_iv: Optional[float], debit: float, width: float,
                   ret_since_open_pct: float, expected_move: Optional[float], realized_vol: Optional[float],
                   implied_vol: Optional[float], minutes_since_open: float, minutes_to_exit: float,
                   model_ev_usd: Optional[float] = None, model_pop: Optional[float] = None,
                   model_ev_rv_usd: Optional[float] = None) -> Dict[str, float]:
    right = Right.CALL if side == "call" else Right.PUT
    fe, be = _d(front_expiry), _d(back_expiry)
    em = expected_move or (spot * (implied_vol or front_iv or 0.15) * math.sqrt(max(minutes_to_exit, 1) / (365 * 24 * 60)))
    em = max(em, 1e-6)
    trend_z = (ret_since_open_pct / 100 * spot) / em if minutes_since_open >= 30 else 0.0
    sign = 1.0 if side == "call" else -1.0
    g = calendar_greeks(spot, strike, right, now, fe, be, front_iv, back_iv) if (front_iv and back_iv) else None
    cost = max(debit, 1e-6) * 100
    t_f, t_b = year_fraction(now, fe), year_fraction(now, be)
    fwd = forward_vol(front_iv, back_iv, t_f, t_b) if (front_iv and back_iv) else None
    rv_iv = (realized_vol / implied_vol) if (realized_vol and implied_vol and minutes_since_open >= 30) else 1.0
    return {
        "is_call": 1.0 if side == "call" else 0.0,
        "moneyness_z": round((strike - spot) / em, 4),               # strike distance in expected moves
        "abs_moneyness_z": round(abs(strike - spot) / em, 4),
        "trend_z": round(trend_z, 4),                                 # today's SPX move in expected moves
        "trend_aligned": round(trend_z * sign, 4),                    # > 0: SPX drifting toward the strike side
        "front_iv": front_iv, "back_iv": back_iv,
        "iv_ratio": round(front_iv / back_iv, 4) if (front_iv and back_iv) else None,
        "term_slope": round(back_iv - front_iv, 4) if (front_iv and back_iv) else None,
        "forward_vol": round(fwd, 4) if fwd else None,
        "rv_iv": round(rv_iv, 4),
        "cost_ratio": round(width / max(debit, 1e-6), 4),            # bid/ask width relative to the price
        "debit": round(debit, 4),
        "cal_delta": round(g.delta, 3) if g else None, "cal_gamma": round(g.gamma, 5) if g else None,
        "cal_theta": round(g.theta_day, 2) if g else None, "cal_vega": round(g.vega, 2) if g else None,
        "theta_per_debit": round(g.theta_day / cost, 5) if g else None,
        "vega_per_debit": round(g.vega / cost, 5) if g else None,
        # expected gamma loss over the move to the exit, relative to the price: -1/2 Gamma EM^2 / cost
        "gamma_risk": round(-0.5 * g.gamma * em * em / cost, 5) if g else None,
        "minutes_since_open": round(minutes_since_open, 1),
        "minutes_to_exit": round(minutes_to_exit, 1),
        "model_ev_usd": round(model_ev_usd, 2) if model_ev_usd is not None else None,
        "model_ev_ratio": round(model_ev_usd / cost, 5) if model_ev_usd is not None else None,
        "model_pop": round(model_pop, 4) if model_pop is not None else None,
        # expected value with the realized-volatility-adjusted forecast (the policy's EV filter uses this)
        "model_ev_rv_usd": round(model_ev_rv_usd, 2) if model_ev_rv_usd is not None else None,
        "model_ev_rv_ratio": round(model_ev_rv_usd / cost, 5) if model_ev_rv_usd is not None else None,
        "expected_move": round(em, 3), "spot": round(spot, 2), "strike": strike,
    }
