"""
Decision-quality research harness (paper / simulation only - nothing here trades or changes settings).

Step 1  generate   run the real engine on simulated days with trading switched off, and every 10 minutes
                   record EVERY candidate calendar (4 strike distances x 2 back expiries x 2 sides) with
                     - the entry features the live engine uses (spx_bot/quant/features.py)
                     - Monte Carlo stats (EV, POP, avg win/loss) on a grid of volatility multipliers, for the
                       two exit pairs the policy uses, plus the engine's own multiplier (exact baseline)
                     - the calendar's recorded mid/width path until the 15:30 forced exit
                   and per day the 1-minute SPX path (for realized-variance estimators; only data before each
                   decision time is ever used).
Step 2  evaluate   replay decision variants on that data (see quant_eval.py).

    python scripts/quant_research.py generate --seed 1 --days 15 --out data/research/seed1.json.gz
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import math
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spx_bot.ai_optimization.engine import build_market_context          # noqa: E402
from spx_bot.app import build_engine, run_built_engine                     # noqa: E402
from spx_bot.core.config import load_config                                # noqa: E402
from spx_bot.core.market_calendar import session_open                      # noqa: E402
from spx_bot.core.models import Right                                      # noqa: E402
from spx_bot.execution.calendar_model import CalendarModel                 # noqa: E402
from spx_bot.quant.features import entry_features, vol_ratio_estimate      # noqa: E402

VOL_GRID = (0.6, 0.85, 1.2, 1.7, 2.4, 3.4, 4.8)       # path vol = front IV x multiplier (calendar-time GBM)
EXIT_PAIRS = ((0.25, 0.30), (0.20, 0.25))             # calm-policy and active-policy exits
OFFSETS = (5.0, 15.0, 25.0, 35.0)
FEES = 4.4


def _mc(model_args, entry, width, vr):
    m = CalendarModel(paths=1500, vol_ratio=vr)
    V, _, _ = m.value_paths(**model_args)
    out = {}
    for tp, sl in EXIT_PAIRS:
        s = m._exit_stats(V, entry, tp, sl, max(width, 0.0) / 2, FEES, 1)
        out[f"{tp:.2f}/{sl:.2f}"] = [round(s["ev_usd"], 2), round(s["pop"], 4),
                                     round(s["avg_win_usd"], 2), round(s["avg_loss_usd"], 2)]
    return out


def make_recorder(eng):
    def record(snap, day):
        st = eng.strategy                 # created per trading day by the engine
        now = eng.clock.now()
        if not st.in_entry_window(now):
            return
        if eng._next_opp_time is not None and now < eng._next_opp_time:
            return
        eng._next_opp_time = now + timedelta(minutes=10)
        front, back = st.expiries_for(day)
        mc = build_market_context(snap, now, front, back, st.session_open_spot, eng._spot_hist[-200:],
                                  eng.cfg.run.loop_interval_s)
        mso = (now - session_open(day)).total_seconds() / 60
        vr_eng = vol_ratio_estimate(mc.realized_vol, mc.front_atm_iv, mso)
        exit_at = datetime.combine(front, st.exit_time)
        mte = (exit_at - now).total_seconds() / 60
        if mte < 20:
            return
        seen = set()
        for side in (Right.CALL, Right.PUT):
            for b in (eng.params.back_dte, eng.params.back_dte + 1):
                for off in OFFSETS:
                    d = st.evaluate_entry(side, snap, now, with_model=False, offset=off, back_dte=b)
                    if d.spread is None or d.quote is None or not d.enter:
                        continue
                    key = (side, d.spread.strike, d.spread.back_expiry)
                    if key in seen:
                        continue
                    seen.add(key)
                    f0 = d.features or {}
                    if not f0.get("front_iv") or not f0.get("back_iv"):
                        continue
                    sp = d.spread
                    margs = dict(right=sp.right, strike=sp.strike, spot=snap.underlying_price, now=now,
                                 front_expiry=sp.front_expiry, back_expiry=sp.back_expiry,
                                 front_iv=f0["front_iv"], back_iv=f0["back_iv"], exit_at=exit_at)
                    try:
                        grid = {str(v): _mc(margs, d.quote.mid, d.quote.width, v) for v in VOL_GRID}
                        eng_stats = _mc(margs, d.quote.mid, d.quote.width, vr_eng)
                    except ValueError:
                        continue
                    std = _mc(margs, d.quote.mid, d.quote.width, 1.0)
                    f = entry_features(side=side.label, now=now, spot=snap.underlying_price, strike=sp.strike,
                                       front_expiry=sp.front_expiry, back_expiry=sp.back_expiry,
                                       front_iv=f0["front_iv"], back_iv=f0["back_iv"], debit=d.quote.mid,
                                       width=d.quote.width, ret_since_open_pct=mc.ret_since_open_pct,
                                       expected_move=mc.expected_move_points, realized_vol=mc.realized_vol,
                                       implied_vol=mc.front_atm_iv, minutes_since_open=mso, minutes_to_exit=mte,
                                       model_ev_usd=std["0.25/0.30"][0], model_pop=std["0.25/0.30"][1],
                                       model_ev_rv_usd=eng_stats["0.25/0.30"][0])
                    eng._opps_open.append({
                        "ts": now, "side": side.label, "spread": sp, "spread_key": sp.key,
                        "strike": sp.strike, "offset": off, "back_dte": b,
                        "front_expiry": str(sp.front_expiry), "back_expiry": str(sp.back_expiry),
                        "features": f, "entry_mid": round(d.quote.mid, 4), "entry_width": round(d.quote.width, 4),
                        "ctx": {"atm_iv": mc.front_atm_iv, "rv_eng": mc.realized_vol, "vr_eng": round(vr_eng, 4),
                                "mso": round(mso, 1), "mte": round(mte, 1), "spot": snap.underlying_price,
                                "ret_open_pct": mc.ret_since_open_pct, "em": mc.expected_move_points},
                        "mc": grid, "mc_eng": eng_stats, "mc_1": std,
                        "path": [], "exit_at": exit_at, "_next": now})
    return record


def generate(seed: int, days: int, start: str, out: str) -> None:
    logging.getLogger("spx_bot").setLevel(logging.ERROR)
    logging.getLogger("spx_bot").propagate = False
    cfg = load_config(overrides={"run": {"scenario": "mixed", "seed": seed, "start_date": start, "num_days": days,
                                         "output_dir": tempfile.mkdtemp(), "ai_engine": "none",
                                         "loop_interval_s": 10}})
    eng = build_engine(cfg, f"research-{seed}")
    eng._ai_entry_step = lambda *a, **k: None          # trading off: this run only records data
    eng._record_opportunities = make_recorder(eng)
    eng.learning.enabled = True
    t0 = time.time()
    run_built_engine(eng, cfg)
    prov = eng.data
    by_day = {}
    for o in eng.opportunities:
        if not o.get("path"):
            continue
        d = o["ts"].date().isoformat()
        rec = {k: v for k, v in o.items() if not k.startswith("_") and k not in ("spread", "exit_at")}
        rec["ts"] = o["ts"].isoformat(sep=" ")
        by_day.setdefault(d, []).append(rec)
    day_info = {}
    for d in sorted(by_day):
        dd = datetime.fromisoformat(d).date()
        info = prov.day_info(dd)
        day_info[d] = {"scenario": info["scenario"], "true_rv": round(info["realized_vol"], 4),
                       "base_iv": round(info["base_iv"], 4),
                       "spx_1min": [round(float(x), 2) for x in prov._paths[dd]]}
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt", encoding="utf-8") as fh:
        json.dump({"seed": seed, "start": start, "days": days, "vol_grid": VOL_GRID, "opps": by_day,
                   "day_info": day_info}, fh)
    n = sum(len(v) for v in by_day.values())
    print(f"seed {seed}: {len(by_day)} days, {n} candidates, {time.time() - t0:.0f}s -> {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--seed", type=int, required=True)
    g.add_argument("--days", type=int, default=10)
    g.add_argument("--start", default="2026-11-16")
    g.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.cmd == "generate":
        generate(a.seed, a.days, a.start, a.out)
