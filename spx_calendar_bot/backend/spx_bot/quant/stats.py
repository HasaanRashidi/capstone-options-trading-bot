"""
Statistics for strategy evaluation: risk-adjusted performance, confidence, Bayesian updating, sizing.

Everything here is standard and documented in docs/QUANT_AND_LEARNING.md:
  sharpe / sortino          annualized with sqrt(252) from DAILY returns (or per-trade, not annualized)
  max_drawdown              largest peak-to-trough fall of a cumulative P&L / equity curve
  var / cvar (historical)   5 % quantile of losses and the mean loss beyond it
  mean_ci                   Student-t confidence interval of a mean
  block_bootstrap_diff      paired, day-blocked bootstrap of a mean difference (one-sided p-value)
  beta_posterior            Beta-Binomial update of a win probability (conjugate Bayesian)
  normal_posterior_mean     Normal-Inverse-Gamma posterior of a mean P&L -> P(mean > 0)
  kelly_contracts           Kelly-optimal size for a win/loss bet, scaled down (fractional Kelly)
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence

import numpy as np
from scipy import stats as sps


def _arr(x) -> np.ndarray:
    return np.asarray([v for v in x if v is not None and not (isinstance(v, float) and math.isnan(v))], dtype=float)


def sharpe(returns: Sequence[float], periods_per_year: float = 252.0) -> Optional[float]:
    r = _arr(returns)
    if r.size < 2 or r.std(ddof=1) == 0:
        return None
    return float(r.mean() / r.std(ddof=1) * math.sqrt(periods_per_year))


def sortino(returns: Sequence[float], periods_per_year: float = 252.0, target: float = 0.0) -> Optional[float]:
    """Mean excess return / downside deviation (root-mean-square of returns below target, over ALL periods)."""
    r = _arr(returns)
    if r.size < 2:
        return None
    downside = np.minimum(r - target, 0.0)
    dd = math.sqrt((downside ** 2).mean())
    if dd == 0:
        return None
    return float((r.mean() - target) / dd * math.sqrt(periods_per_year))


def max_drawdown(pnl: Sequence[float], start_equity: float = 0.0) -> Dict[str, float]:
    """On the cumulative curve start_equity + cumsum(pnl)."""
    curve = start_equity + np.concatenate([[0.0], np.cumsum(_arr(pnl))])
    peaks = np.maximum.accumulate(curve)
    dd = curve - peaks
    i = int(dd.argmin())
    pct = float(dd[i] / peaks[i]) if start_equity > 0 and peaks[i] > 0 else None
    return {"usd": round(float(dd[i]), 2), "pct": round(pct, 6) if pct is not None else None}


def var_cvar(pnl: Sequence[float], level: float = 0.95) -> Dict[str, Optional[float]]:
    x = _arr(pnl)
    if x.size < 10:
        return {"var": None, "cvar": None, "level": level}
    q = float(np.quantile(x, 1 - level))
    tail = x[x <= q]
    return {"var": round(-q, 2), "cvar": round(-float(tail.mean()), 2), "level": level}


def mean_ci(x: Sequence[float], level: float = 0.95) -> Dict[str, Optional[float]]:
    a = _arr(x)
    n = a.size
    if n < 2:
        return {"n": int(n), "mean": float(a.mean()) if n else None, "low": None, "high": None, "t": None, "p_gt0": None}
    m, se = float(a.mean()), float(a.std(ddof=1) / math.sqrt(n))
    t = m / se if se > 0 else None
    h = float(sps.t.ppf(0.5 + level / 2, n - 1) * se)
    p = float(1 - sps.t.cdf(t, n - 1)) if t is not None else None       # one-sided H1: mean > 0
    return {"n": int(n), "mean": round(m, 2), "low": round(m - h, 2), "high": round(m + h, 2),
            "t": round(t, 3) if t is not None else None, "p_gt0": round(p, 4) if p is not None else None}


def block_bootstrap_diff(diffs_by_day: Sequence[float], n_boot: int = 5000, seed: int = 11) -> Dict[str, float]:
    """Paired comparison by trading day: diffs[i] = P&L(new) - P&L(old) on day i. Days are resampled
    with replacement (keeps intraday dependence inside a block). Returns the mean difference, a 90 %
    interval and the one-sided p-value for H0: mean difference <= 0."""
    d = _arr(diffs_by_day)
    if d.size < 2:
        return {"n_days": int(d.size), "mean": float(d.mean()) if d.size else 0.0, "low": None, "high": None,
                "p_value": 1.0}
    rng = np.random.default_rng(seed)
    means = d[rng.integers(0, d.size, size=(n_boot, d.size))].mean(axis=1)
    return {"n_days": int(d.size), "mean": round(float(d.mean()), 2),
            "low": round(float(np.quantile(means, 0.05)), 2), "high": round(float(np.quantile(means, 0.95)), 2),
            "p_value": round(float((means <= 0).mean()), 4)}


def beta_posterior(wins: int, n: int, a0: float = 2.0, b0: float = 2.0) -> Dict[str, float]:
    """Win probability with a Beta(2,2) prior (weakly centred on 50 %): posterior Beta(a0+wins, b0+losses)."""
    a, b = a0 + wins, b0 + (n - wins)
    d = sps.beta(a, b)
    return {"n": int(n), "wins": int(wins), "mean": round(float(d.mean()), 4), "low": round(float(d.ppf(0.05)), 4),
            "high": round(float(d.ppf(0.95)), 4), "p_gt_half": round(float(1 - d.cdf(0.5)), 4)}


def normal_posterior_mean(x: Sequence[float], prior_mean: float = 0.0, prior_n: float = 5.0) -> Dict:
    """Normal-Inverse-Gamma conjugate update for an unknown mean and variance; the marginal posterior
    of the mean is Student-t. The prior is worth `prior_n` pseudo-trades at `prior_mean` (= 0: no edge),
    which shrinks small samples toward zero instead of trusting a lucky streak."""
    a = _arr(x)
    n = a.size
    if n < 2:
        return {"n": int(n), "mean": None, "p_gt0": None, "low": None, "high": None}
    k0, a0, b0 = prior_n, 2.0, float(a.var(ddof=1)) if n > 1 else 1.0
    xbar = float(a.mean())
    kn = k0 + n
    mun = (k0 * prior_mean + n * xbar) / kn
    an = a0 + n / 2
    bn = b0 + 0.5 * float(((a - xbar) ** 2).sum()) + k0 * n * (xbar - prior_mean) ** 2 / (2 * kn)
    scale = math.sqrt(bn / (an * kn))
    t = sps.t(df=2 * an, loc=mun, scale=scale)
    return {"n": int(n), "mean": round(mun, 2), "p_gt0": round(float(1 - t.cdf(0.0)), 4),
            "low": round(float(t.ppf(0.05)), 2), "high": round(float(t.ppf(0.95)), 2)}


def kelly_contracts(p_win: float, avg_win: float, avg_loss: float, bankroll: float,
                    fraction: float = 0.5) -> Dict[str, float]:
    """Kelly criterion for a bet that wins `avg_win` $ or loses `avg_loss` $ per contract.
    Maximise E[log wealth] = p ln(1 + c W / B) + (1-p) ln(1 - c L / B) over contracts c:
        c* = B (p W - (1-p) L) / (W L)
    Full Kelly is very aggressive with estimated inputs, so `fraction` (half Kelly) is used, and the
    result is further capped by the risk budget and Safety limits by the caller."""
    q = 1 - p_win
    if avg_win <= 0 or avg_loss <= 0:
        return {"edge_usd": 0.0, "kelly_contracts": 0.0, "contracts": 0}
    edge = p_win * avg_win - q * avg_loss
    full = bankroll * edge / (avg_win * avg_loss)
    return {"edge_usd": round(edge, 2), "kelly_contracts": round(full, 3),
            "contracts": int(max(0.0, math.floor(full * fraction)))}


def summarize(pnl_by_day: Dict, trades_pnl: List[float], start_equity: float) -> Dict:
    """Risk-adjusted summary of a P&L series (days in chronological order)."""
    days = list(pnl_by_day.values())
    rets = [d / start_equity for d in days] if start_equity else days
    tr = _arr(trades_pnl)
    wins = tr[tr > 0]
    losses = tr[tr <= 0]
    return {
        "days": len(days), "trades": int(tr.size), "pnl": round(float(np.sum(days)), 2) if days else 0.0,
        "mean_daily": round(float(np.mean(days)), 2) if days else None,
        "std_daily": round(float(np.std(days, ddof=1)), 2) if len(days) > 1 else None,
        "sharpe": _r(sharpe(rets)), "sortino": _r(sortino(rets)),
        "max_drawdown": max_drawdown(days, start_equity),
        "win_rate": round(float(wins.size / tr.size), 4) if tr.size else None,
        "avg_win": round(float(wins.mean()), 2) if wins.size else None,
        "avg_loss": round(float(losses.mean()), 2) if losses.size else None,
        "profit_factor": round(float(wins.sum() / -losses.sum()), 3) if losses.size and losses.sum() < 0 else None,
        "expectancy": round(float(tr.mean()), 2) if tr.size else None,
        "var_cvar": var_cvar(tr) if tr.size else {"var": None, "cvar": None},
        "mean_trade_ci": mean_ci(tr),
    }


def _r(x, n=3):
    return round(x, n) if x is not None else None
