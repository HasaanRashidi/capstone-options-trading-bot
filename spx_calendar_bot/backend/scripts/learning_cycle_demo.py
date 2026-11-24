"""
Reproducible demonstration of the complete learning cycle on SIMULATED market days.

    1. the bot paper-trades N simulated days (scenarios rotate: normal, calm, trends, volatile)
    2. every trade and every 10-minute opportunity (features + real price path) is saved to a database
    3-4. the learning cycle analyses wins and losses (P&L attribution, Bayesian regime win rates, ML)
    5. it proposes a better policy (grid search on the TRAIN days, chosen on VALIDATION days)
    6. it tests the proposal on unseen TEST days vs the current policy and the fixed baseline,
       plus a walk-forward check, with a bootstrap significance test
    7. it adopts the proposal ONLY if every rule passes (and it is within the Safety bounds)
    8. the bot trades further (later) days with whatever policy is active, and keeps collecting data

Simulated data is used because there is not yet enough recorded real data (each real day adds ~50
opportunities). The same code runs unchanged on recorded / delayed real data.

    python scripts/learning_cycle_demo.py                 # 30 days to learn from + 8 later days
    python scripts/learning_cycle_demo.py --days 40 --forward 10 --database-url sqlite:///C:/tmp/demo.db
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from spx_bot.app import build_engine, run_built_engine  # noqa: E402
from spx_bot.core.config import load_config  # noqa: E402
from spx_bot.core.market_calendar import next_trading_days  # noqa: E402
from spx_bot.persistence import AccountStore, Database  # noqa: E402
from spx_bot.quant.learning import LearningSettings, run_learning  # noqa: E402

logging.getLogger("spx_bot").setLevel(logging.ERROR)
logging.getLogger("spx_bot").propagate = False
SCENARIOS = ["normal", "calm", "trend_up", "normal", "trend_down", "volatile", "calm"]


def trade_days(db, account, days, start_index, out, label):
    total = 0.0
    for i, d in enumerate(days):
        sc = SCENARIOS[(start_index + i) % len(SCENARIOS)]
        cfg = load_config(overrides={"run": {"scenario": sc, "seed": 1000 + start_index + i, "start_date": str(d),
                                             "output_dir": out, "ai_engine": "none"}})
        store = AccountStore(db, account, 10_000)
        eng = build_engine(cfg, f"demo_{d}", store=store)
        s = run_built_engine(eng, cfg)
        pnl = sum(t["pnl_usd"] for t in s["trades"])
        total += pnl
        ver = eng.decider.version if eng.decider else "?"
        print(f"  {d} {sc:<10} policy {ver:<4} trades {len(s['trades'])}  P&L ${pnl:>8,.2f}  "
              f"opportunities {len(eng.opportunities)}")
    return total


def show(report):
    print(f"\n  status: {report['status']}  -  {report.get('message', '')}")
    if report["status"] in ("INSUFFICIENT_DATA", "ERROR"):
        return
    w = report["data_window"]
    print(f"  chronological split: train {w['train']} ({w['days'][0]} days) | validation {w['validation']} "
          f"({w['days'][1]}) | test {w['test']} ({w['days'][2]})")
    ta = report["trade_analysis"]
    print(f"  trades analysed: {ta['n']}; main drivers: " +
          ", ".join(f"{k} x{v['count']} (${v['pnl']:,.0f})" for k, v in sorted(ta["drivers"].items(), key=lambda kv: kv[1]["pnl"])))
    print("  Bayesian win rate of a standard trade by regime (posterior mean [90% interval], n):")
    for r in report["regimes"]:
        print(f"    {r['bucket']:<45} {r['mean']:.0%} [{r['low']:.0%}-{r['high']:.0%}]  n={r['n']}")
    ml = report["ml"]
    v = ml.get("validation", {})
    print(f"  ML (logistic regression): {ml['note']}; validation Brier skill {v.get('brier_skill')}, AUC {v.get('auc')}")
    if ml.get("coefficients"):
        print("    strongest effects: " + ", ".join(f"{c['feature']} {c['coef']:+.2f}" for c in ml["coefficients"][:5]))
    m = report["metrics"]
    print("  validation top candidates: " + "; ".join(f"{x['policy']} {x['mean_daily']:+.1f}$/day" for x in m["validation"]["top3"]))
    t = m["test"]
    for k in ("candidate", "current", "baseline"):
        x = t[k]
        print(f"  TEST {k:<9} P&L ${x['pnl']:>8,.0f}  trades {x['trades']:>3}  win {x['win_rate'] or 0:.0%}  "
              f"Sharpe {x['sharpe']}  Sortino {x['sortino']}  maxDD ${x['max_drawdown']['usd']:,.0f}")
    b = m["test_vs_current"]
    print(f"  candidate - current per test day: {b['mean']:+.2f} $ (90% CI {b['low']} .. {b['high']}), bootstrap p = {b['p_value']}")
    wf = m["walk_forward"]
    print(f"  walk-forward totals: re-selected ${wf['selected_total']:,.0f} | current ${wf['current_total']:,.0f} | "
          f"baseline ${wf['baseline_total']:,.0f}")
    print("  acceptance rules:")
    for r in report["reasons"]:
        print("    " + r)
    print("  explanation: " + " | ".join(report["explanation"]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--forward", type=int, default=8)
    ap.add_argument("--start", default="2026-06-01")
    ap.add_argument("--account", default="demo-research")
    ap.add_argument("--database-url", default=None)
    a = ap.parse_args()
    out = tempfile.mkdtemp(prefix="spx_learn_")
    url = a.database_url or "sqlite:///" + os.path.join(out, "learning_demo.db").replace("\\", "/")
    db = Database(url)
    cfg = load_config()
    settings = LearningSettings.from_dict(cfg.learning)
    from datetime import date
    days = next_trading_days(date.fromisoformat(a.start), a.days + a.forward)
    t0 = time.time()
    print(f"Database: {db.description}\n\n1-2. Paper-trading {a.days} simulated days (policy v0) and recording everything ...")
    p1 = trade_days(db, a.account, days[:a.days], 0, out, "collect")
    print(f"  total P&L with v0: ${p1:,.2f}   ({time.time() - t0:.0f} s)")

    print("\n3-7. Learning cycle (analysis -> proposal -> out-of-sample validation -> decision)")
    rep = run_learning(db, a.account, settings, cfg.param_bounds, hard_stop=cfg.risk.max_loss_pct_per_trade,
                       equity=10_000, trigger="demo")
    show(rep)

    print(f"\n8. Trading {a.forward} LATER days with the active policy (new data keeps being collected) ...")
    p2 = trade_days(db, a.account, days[a.days:], a.days, out, "forward")
    print(f"  total P&L on the later days: ${p2:,.2f}")
    rep2 = run_learning(db, a.account, settings, cfg.param_bounds, hard_stop=cfg.risk.max_loss_pct_per_trade,
                        equity=10_000, trigger="demo (after more data)")
    print(f"\nSecond learning cycle on the larger dataset: {rep2['status']} - {rep2.get('message', '')}")
    print(f"\nDone in {time.time() - t0:.0f} s. Simulated data: this shows the method, not real-market profitability.")


if __name__ == "__main__":
    main()
