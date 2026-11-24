"""
Calendar trade model: probability of profit, expected value and the best
take-profit / stop-loss, computed BEFORE entering a trade.

For one candidate calendar (sell front / buy back, same strike):

 1. SPX paths: geometric Brownian motion until the forced exit, many paths.
    Path volatility = front-leg implied volatility x `vol_ratio`.
      * vol_ratio = 1.0 assumes SPX moves exactly as much as options imply.
      * Historically SPX index options are priced above the volatility that
        follows (the "volatility risk premium"); the default 0.85 encodes that
        assumption. It is a modelling assumption, shown on the dashboard.
 2. Each step values both legs with Black-Scholes (IVs held fixed) ->
    calendar value matrix V[step, path].
 3. For every take-profit / stop-loss pair on a grid, the first step where
    V >= entry x (1+TP) or V <= entry x (1-SL) ends the path; otherwise it is
    closed at the forced exit time. Costs are charged: exit slippage (half the
    combo bid/ask) and fees on 4 contracts.
 4. Outputs per pair: probability of profit (POP), expected value (EV, $),
    P(take-profit), P(stop-loss), P(time exit), average win / loss.
    The pair with the highest EV (ties: higher POP) is recommended.

The same random numbers are reused for every strike and TP/SL pair, so the
comparison between choices is fair (common random numbers).

Limitations: real markets have jumps, news and changing IVs; the model is a
filter that avoids trades with poor odds, not a guarantee of profit.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Sequence

import numpy as np

from spx_bot.core.models import Right
from spx_bot.core.pricing import DEFAULT_DIV_YIELD, DEFAULT_RATE, year_fraction

_SQRT2 = math.sqrt(2.0)
TP_GRID = (0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50)
SL_GRID = (0.15, 0.20, 0.25, 0.30, 0.40, 0.50, 0.60)


def _erf(x: np.ndarray) -> np.ndarray:
    """Vectorized error function (Abramowitz & Stegun 7.1.26, |error| < 1.5e-7)."""
    s = np.sign(x)
    a = np.abs(x)
    t = 1.0 / (1.0 + 0.3275911 * a)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t
               + 0.254829592) * t * np.exp(-a * a)
    return s * y


def _ncdf(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + _erf(x / _SQRT2))


def bs_vec(S: np.ndarray, K: float, T: float, sigma: float, right: Right,
           r: float = DEFAULT_RATE, q: float = DEFAULT_DIV_YIELD) -> np.ndarray:
    """Black-Scholes price for an array of spot prices (same strike / expiry)."""
    if T <= 0 or sigma <= 0:
        return np.maximum(S - K, 0.0) if right is Right.CALL else np.maximum(K - S, 0.0)
    vt = sigma * math.sqrt(T)
    d1 = (np.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / vt
    d2 = d1 - vt
    dfr, dfq = math.exp(-r * T), math.exp(-q * T)
    if right is Right.CALL:
        return S * dfq * _ncdf(d1) - K * dfr * _ncdf(d2)
    return K * dfr * _ncdf(-d2) - S * dfq * _ncdf(-d1)


@dataclass
class ModelResult:
    take_profit_pct: float
    stop_loss_pct: float
    pop: float              # probability the trade ends with a profit (after costs)
    ev_usd: float           # expected P&L per trade in $
    ev_pct: float           # EV / debit at risk
    p_take_profit: float
    p_stop_loss: float
    p_time_exit: float
    avg_win_usd: float
    avg_loss_usd: float
    expected_move: float    # 1-sigma SPX move (points) until the exit, at the model's volatility
    vol_used: float
    paths: int
    grid_tested: int = 1
    grid_top: List[Dict] = field(default_factory=list)   # best few TP/SL pairs, for the dashboard

    def to_dict(self) -> Dict:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


class CalendarModel:
    def __init__(self, paths: int = 2000, max_steps: int = 48, seed: int = 7, vol_ratio: float = 0.85):
        self.paths = paths
        self.max_steps = max_steps
        self.seed = seed
        self.vol_ratio = vol_ratio

    def value_paths(self, *, right: Right, strike: float, spot: float, now: datetime, front_expiry: date,
                    back_expiry: date, front_iv: float, back_iv: float, exit_at: datetime):
        """Calendar value matrix V[step, path] along simulated SPX paths."""
        horizon = (exit_at - now).total_seconds()
        if horizon <= 0 or not front_iv or not back_iv:
            raise ValueError("model inputs incomplete")
        steps = max(4, min(self.max_steps, int(horizon // 300)))      # ~5-minute steps, capped
        dt_s = horizon / steps
        sigma = front_iv * self.vol_ratio
        dt_y = dt_s / (365.0 * 24 * 3600)
        z = np.random.default_rng(self.seed).standard_normal((steps, self.paths))
        drift = (DEFAULT_RATE - DEFAULT_DIV_YIELD - 0.5 * sigma * sigma) * dt_y
        S = spot * np.exp(np.cumsum(drift + sigma * math.sqrt(dt_y) * z, axis=0))
        V = np.empty_like(S)
        for i in range(steps):
            t = now + timedelta(seconds=dt_s * (i + 1))
            V[i] = (bs_vec(S[i], strike, year_fraction(t, back_expiry), back_iv, right)
                    - bs_vec(S[i], strike, year_fraction(t, front_expiry), front_iv, right))
        expected_move = spot * sigma * math.sqrt(horizon / (365.0 * 24 * 3600))
        return V, expected_move, sigma

    def _exit_stats(self, V: np.ndarray, entry: float, tp: float, sl: float, slip: float,
                    fees: float, qty: int) -> Dict:
        hit_tp = V >= entry * (1 + tp)
        hit_sl = V <= entry * (1 - sl)
        steps = V.shape[0]
        first_tp = np.where(hit_tp.any(0), hit_tp.argmax(0), steps)
        first_sl = np.where(hit_sl.any(0), hit_sl.argmax(0), steps)
        exit_step = np.minimum(np.minimum(first_tp, first_sl), steps - 1)
        outcome = np.where(first_tp <= first_sl, np.where(first_tp < steps, 1, 3),
                           np.where(first_sl < steps, 2, 3))
        exit_val = V[exit_step, np.arange(V.shape[1])]
        pnl = (exit_val - slip - entry) * 100 * qty - fees
        wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
        return {"take_profit_pct": tp, "stop_loss_pct": sl, "pop": float((pnl > 0).mean()),
                "ev_usd": float(pnl.mean()), "ev_pct": float(pnl.mean() / (entry * 100 * qty)),
                "p_take_profit": float((outcome == 1).mean()), "p_stop_loss": float((outcome == 2).mean()),
                "p_time_exit": float((outcome == 3).mean()),
                "avg_win_usd": float(wins.mean()) if wins.size else 0.0,
                "avg_loss_usd": float(losses.mean()) if losses.size else 0.0}

    def evaluate(self, *, right: Right, strike: float, spot: float, now: datetime, front_expiry: date,
                 back_expiry: date, front_iv: float, back_iv: float, entry_price: float,
                 take_profit_pct: float, stop_loss_pct: float, exit_at: datetime, exit_slippage: float,
                 fees_usd: float, quantity: int = 1, optimize_exits: bool = False,
                 tp_grid: Sequence[float] = TP_GRID, sl_grid: Sequence[float] = SL_GRID,
                 min_pop: float = 0.0) -> ModelResult:
        """Stats for the given TP/SL, or (optimize_exits=True) for the best TP/SL
        on the grid: highest EV among pairs with POP >= min_pop (fallback: highest EV)."""
        if entry_price <= 0:
            raise ValueError("entry price must be positive")
        V, move, sigma = self.value_paths(right=right, strike=strike, spot=spot, now=now,
                                          front_expiry=front_expiry, back_expiry=back_expiry,
                                          front_iv=front_iv, back_iv=back_iv, exit_at=exit_at)
        pairs = [(tp, sl) for tp in tp_grid for sl in sl_grid] if optimize_exits \
            else [(take_profit_pct, stop_loss_pct)]
        stats = [self._exit_stats(V, entry_price, tp, sl, exit_slippage, fees_usd, quantity) for tp, sl in pairs]
        ok = [s for s in stats if s["pop"] >= min_pop]
        best = max(ok or stats, key=lambda s: (s["ev_usd"], s["pop"]))
        top = sorted(stats, key=lambda s: -s["ev_usd"])[:5]
        return ModelResult(**best, expected_move=float(move), vol_used=float(sigma), paths=self.paths,
                           grid_tested=len(pairs),
                           grid_top=[{k: round(v, 4) for k, v in s.items()} for s in top])
