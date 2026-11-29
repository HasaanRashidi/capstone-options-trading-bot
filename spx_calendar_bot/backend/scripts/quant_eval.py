"""
Offline evaluation of decision variants on the research data from quant_research.py (simulation only).

Every variant is replayed with the SAME day simulator, the same recorded calendar paths and the same
safety limits as the live engine:
    one position at a time, <= 3 trades a day, 15 min cooldown, entries need >= 90 min left,
    exits on the recorded path (policy TP / SL / trailing, 50 % hard stop, 15:30 forced exit),
    entry at mid + 1/4 width, exit at mid - 1/4 width, $4.40 fees per calendar,
    quantity <= 5, planned stop-loss risk <= 5 % of equity, cost <= $7,000 per trade,
    no new entries after a $2,000 realized loss in the day.
Account: $25,000 at the start of each seed, P&L compounds into the sizing.

Units: the simulator moves SPX in trading time (variance per trading minute = sigma^2 / (252 * 390)) and
prices options in calendar time; the Monte Carlo model simulates SPX in calendar time with
sigma = front IV x multiplier. Within the session one trading second is one calendar second, so a
trading-time realized volatility sigma_f corresponds to a model volatility of C x sigma_f with
C = sqrt(365*24*3600 / (252*6.5*3600)) = 2.3126.
"""
from __future__ import annotations

import gzip
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from spx_bot.quant.backtest import exit_on_path               # noqa: E402
from spx_bot.quant.stats import kelly_contracts               # noqa: E402

C_UNITS = math.sqrt(365 * 24 * 3600 / (252 * 6.5 * 3600))
ANN_MIN = 252 * 390                     # trading minutes per year
DATA = Path(__file__).resolve().parent.parent / "data" / "research"
TRAIN_SEEDS = (1, 2)
TEST_SEEDS = (42, 7, 11, 101, 202)
START_EQUITY = 25_000.0
DAY_LOSS_LIMIT = 2_000.0
MAX_QTY, RISK_PCT, MAX_COST = 5, 0.05, 7_000.0
MAX_TRADES, COOLDOWN, MIN_LEFT = 3, 15.0, 90.0
HARD_STOP = 0.50


# ----------------------------------------------------------------------------- data
@dataclass
class Day:
    seed: int
    date: str
    opps: List[Dict]
    spx: np.ndarray
    info: Dict
    hist_rv2: List[float] = field(default_factory=list)   # previous days' realized variance (same seed)


def load(seeds) -> List[Day]:
    out = []
    for s in seeds:
        d = json.load(gzip.open(DATA / f"seed{s}.json.gz", "rt"))
        prev = []
        for day in sorted(d["opps"]):
            info = d["day_info"][day]
            spx = np.array(info["spx_1min"], dtype=float)
            dd = Day(s, day, d["opps"][day], spx, info, hist_rv2=list(prev))
            for o in dd.opps:
                o["_t"] = datetime.fromisoformat(o["ts"])
                enrich(o, dd)
            out.append(dd)
            r = np.diff(np.log(spx))
            prev.append(float((r ** 2).sum() / len(r) * ANN_MIN))
    return out


def realized_var(spx: np.ndarray, i0: int, i1: int) -> Optional[float]:
    """Annualized (trading-time) realized variance from 1-minute log returns between minute i0 and i1."""
    if i1 - i0 < 2:
        return None
    r = np.diff(np.log(spx[i0:i1 + 1]))
    return float((r ** 2).mean() * ANN_MIN)


def ewma_var(spx: np.ndarray, i1: int, lam: float, step: int = 5) -> Optional[float]:
    """RiskMetrics EWMA of squared `step`-minute returns up to minute i1 (annualized, trading time)."""
    idx = list(range(0, i1 + 1, step))
    if len(idx) < 3:
        return None
    r = np.diff(np.log(spx[idx]))
    v = r[0] ** 2
    for x in r[1:]:
        v = lam * v + (1 - lam) * x * x
    return float(v * ANN_MIN / step)


def enrich(o: Dict, day: Day) -> None:
    """Quantities known at the decision time (only SPX minutes up to now), plus outcome labels."""
    f, c = o["features"], o["ctx"]
    i = int(c["mso"])
    exit_min = int(round(c["mso"] + c["mte"]))
    o["_i"] = i
    o["_rv2_open"] = realized_var(day.spx, 0, i)
    o["_rv2_ewma"] = ewma_var(day.spx, i, 0.94)
    o["_rv2_rem"] = realized_var(day.spx, i, min(exit_min, len(day.spx) - 1))    # outcome, training only
    iv = f.get("front_iv") or c.get("atm_iv")
    o["_iv_trading2"] = (iv / C_UNITS) ** 2 if iv else None                       # implied variance, trading units
    o["_cost"] = max(o["entry_mid"], 1e-6) * 100
    o["_y_std"] = exit_on_path(o["entry_mid"], o["entry_width"], o["path"], 0.25, 0.30, False)["pnl"]
    o["_ev_eng"] = o["mc_eng"]["0.25/0.30"][0]
    # regime inputs
    s0, st = day.spx[0], day.spx[min(i, len(day.spx) - 1)]
    sig_min = (c.get("atm_iv") or iv or 0.15) / C_UNITS / math.sqrt(ANN_MIN)
    o["_trend_z"] = math.log(st / s0) / (sig_min * math.sqrt(max(i, 1)))
    r = np.abs(np.diff(np.log(day.spx[:i + 1]))) if i >= 2 else np.array([0.0])
    o["_max_jump_z"] = float(r.max() / sig_min) if r.size else 0.0


def mc_at(o: Dict, vr: float, pair: str = "0.25/0.30") -> List[float]:
    """Monte Carlo [EV, POP, avg win, avg loss] at multiplier vr, interpolated on the recorded grid (log vr)."""
    grid = sorted(o["mc"], key=float)
    xs = np.log([float(g) for g in grid])
    x = math.log(min(max(vr, float(grid[0])), float(grid[-1])))
    return [float(np.interp(x, xs, [o["mc"][g][pair][k] for g in grid])) for k in range(4)]


# ----------------------------------------------------------------------------- variants
@dataclass
class Variant:
    name: str
    score: Callable[[Dict], Optional[float]]          # None = not tradable; higher is better
    exits: Callable[[Dict], tuple]                     # -> (tp, sl, trailing)
    size: Callable[[Dict, float, Dict], int]           # (opp, equity, state) -> contracts
    note: str = ""


def regime_eng(o):            # the live engine's regime: realized/implied vol of the last ~33 min
    return "calm" if (o["features"].get("rv_iv") or 1.0) < 0.8 else "active"


def baseline_exits(o):
    return (0.25, 0.30, True) if regime_eng(o) == "calm" else (0.20, 0.25, True)


def baseline_score(o):
    f = o["features"]
    mx = 1.25 if regime_eng(o) == "calm" else 2.5
    if f["minutes_to_exit"] < MIN_LEFT or (f.get("rv_iv") or 1.0) > mx:
        return None
    ev = f.get("model_ev_rv_ratio")
    return ev if (ev is not None and ev >= 0.0) else None


def cap_qty(o, equity, sl):
    risk_per = o["entry_mid"] * 100 * sl + 4.4
    return min(int(equity * RISK_PCT // risk_per) if risk_per > 0 else 0, MAX_QTY,
               int(MAX_COST // max(1.0, o["_cost"])), int(equity // max(1.0, o["_cost"] + 4.4)))


def baseline_size(o, equity, state, stats=None, exits=None):
    tp, sl, _ = exits or baseline_exits(o)
    sl = min(sl, HARD_STOP)
    pair = "0.25/0.30" if (tp, sl) == (0.25, 0.30) else "0.20/0.25"
    ev, p, W, L = stats if stats is not None else o["mc_eng"][pair]
    k = kelly_contracts(p, W, -L, equity, fraction=0.5)
    if k["kelly_contracts"] < 1:
        return 0
    cap = cap_qty(o, equity, sl)
    return max(1, min(cap, k["contracts"])) if cap >= 1 else 0


BASELINE = Variant("baseline (current engine)", baseline_score, baseline_exits, baseline_size)


# ----------------------------------------------------------------------------- simulator
def run(days: List[Day], v: Variant) -> Dict:
    pnl_by_day, trades = {}, []
    by_seed = defaultdict(list)
    for d in days:
        by_seed[d.seed].append(d)
    for seed, ds in by_seed.items():
        equity, state = START_EQUITY, {"consec_losses": 0}
        for d in sorted(ds, key=lambda x: x.date):
            day_pnl, n, free_at = 0.0, 0, None
            state["day_pnl"] = 0.0
            by_ts = defaultdict(list)
            for o in d.opps:
                by_ts[o["_t"]].append(o)
            for ts in sorted(by_ts):
                if n >= MAX_TRADES or day_pnl <= -DAY_LOSS_LIMIT:
                    break
                if free_at is not None and ts < free_at:
                    continue
                best, best_s = None, None
                for o in by_ts[ts]:
                    if o["features"]["minutes_to_exit"] < MIN_LEFT:
                        continue
                    s = v.score(o)
                    if s is not None and (best is None or s > best_s):
                        best, best_s = o, s
                if best is None:
                    continue
                tp, sl, trail = v.exits(best)
                qty = v.size(best, equity, state)
                if qty < 1:
                    continue
                r = exit_on_path(best["entry_mid"], best["entry_width"], best["path"], tp, min(sl, HARD_STOP), trail)
                pnl = r["pnl"] * qty
                day_pnl += pnl
                equity += pnl
                state["day_pnl"] = day_pnl
                state["consec_losses"] = state["consec_losses"] + 1 if pnl <= 0 else 0
                n += 1
                trades.append({"seed": seed, "day": d.date, "ts": ts, "side": best["side"], "strike": best["strike"],
                               "qty": qty, "pnl": round(pnl, 2), "pnl1": r["pnl"], "reason": r["reason"],
                               "scenario": d.info["scenario"]})
                free_at = ts + timedelta(minutes=r["minutes"] + COOLDOWN)
            pnl_by_day[(seed, d.date)] = round(day_pnl, 2)
    return {"pnl_by_day": pnl_by_day, "trades": trades}


def metrics(res: Dict) -> Dict:
    days = np.array(list(res["pnl_by_day"].values()))
    tr = np.array([t["pnl"] for t in res["trades"]])
    # drawdown on the cumulative P&L, seed by seed run back to back (chronological within a seed)
    cum = np.cumsum([res["pnl_by_day"][k] for k in sorted(res["pnl_by_day"])])
    peak = np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]
    return {"pnl": round(float(days.sum()), 2), "trades": int(tr.size),
            "win_rate": round(float((tr > 0).mean()), 3) if tr.size else None,
            "max_dd": round(float((cum - peak).min()), 2) if cum.size else 0.0,
            "worst_day": round(float(days.min()), 2) if days.size else 0.0,
            "sharpe_daily": round(float(days.mean() / days.std(ddof=1)), 3) if days.size > 1 and days.std() > 0 else None,
            "days": int(days.size), "traded_days": int((days != 0).sum())}


def paired_diff(a: Dict, b: Dict, n_boot: int = 5000, seed: int = 11) -> Dict:
    """Day-block bootstrap of mean(b - a) per day: 90 % interval and P(mean <= 0)."""
    keys = sorted(a["pnl_by_day"])
    d = np.array([b["pnl_by_day"][k] - a["pnl_by_day"][k] for k in keys])
    rng = np.random.default_rng(seed)
    m = d[rng.integers(0, d.size, size=(n_boot, d.size))].mean(axis=1)
    return {"mean_per_day": round(float(d.mean()), 2), "lo90": round(float(np.quantile(m, 0.05)), 2),
            "hi90": round(float(np.quantile(m, 0.95)), 2), "p_not_better": round(float((m <= 0).mean()), 4)}


def fmt_row(name: str, m: Dict) -> str:
    wr = f"{m['win_rate']:.0%}" if m["win_rate"] is not None else "-"
    sh = f"{m['sharpe_daily']:+.3f}" if m["sharpe_daily"] is not None else "-"
    return (f"| {name} | {m['pnl']:+,.0f} | {m['trades']} | {wr} | {m['max_dd']:,.0f} | {m['worst_day']:,.0f} | {sh} |")


HEADER = "| Variant | P&L ($) | Trades | Win rate | Max drawdown ($) | Worst day ($) | Sharpe (daily mean/std) |\n|---|---:|---:|---:|---:|---:|---:|"
