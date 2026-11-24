"""
AI feedback-loop demonstration (PLACEHOLDER OPTIMIZER).

!!! The optimizer below is a simple grid search used only to show HOW the
!!! Trading & Execution Module plugs into the AI Optimization Module.
!!! Jayden + Noah replace it with the real model (e.g. Random Forest /
!!! Gradient Boosting). The contract between the modules is:
!!!   input : ai_training_dataset.csv   (written by the execution module)
!!!   output: ai_recommended_params.json (read by AIRecommendationProvider)

Steps:
  1. TRAIN period: run the baseline (rule-based) parameters -> training dataset.
  2. "Optimize": try TP/SL combinations on the TRAIN days, pick the best.
  3. Write ai_recommended_params.json (the file the real AI module will produce).
  4. TEST period (unseen days): baseline vs recommendation, through the same
     guardrails (bounds clipping + validation) used in production.

    python scripts/demo_ai_loop.py            (about 1-2 minutes)
    python scripts/demo_ai_loop.py --quick    (about 20 seconds)
"""
from __future__ import annotations

import argparse
import itertools
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spx_bot.ai_optimization.offline import AIRecommendationProvider                          # noqa: E402
from spx_bot.app import run_engine, setup_console_logging                          # noqa: E402
from spx_bot.core.config import load_config                                             # noqa: E402
from spx_bot.core.market_calendar import next_trading_days                              # noqa: E402


def run(cfg_over, provider_factory=None, name="run"):
    cfg = load_config(overrides=cfg_over)
    provider = provider_factory(cfg) if provider_factory else None
    return run_engine(cfg, name, params_provider=provider)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--mode", default="both", choices=["call", "put", "both"])
    ap.add_argument("--scenario", default="normal")
    a = ap.parse_args()
    setup_console_logging()
    logging.getLogger("spx_bot").setLevel(logging.ERROR)

    train_days, test_days = (4, 4) if a.quick else (10, 10)
    tps = [0.15, 0.40] if a.quick else [0.15, 0.25, 0.40]
    sls = [0.20, 0.45] if a.quick else [0.20, 0.30, 0.45]
    train_start = "2026-10-05"
    test_start = next_trading_days(datetime.fromisoformat(train_start).date(), train_days + 1)[-1].isoformat()
    out_dir = Path("output") / "ai_loop"
    base_run = {"scenario": a.scenario, "output_dir": str(out_dir), "loop_interval_s": 20}

    def over(start, days, **strategy):
        return {"run": dict(base_run, start_date=start, num_days=days),
                "strategy": dict({"mode": a.mode}, **strategy)}

    print("=" * 90)
    print("AI FEEDBACK LOOP DEMO -- placeholder grid-search optimizer, SIMULATED data, PAPER trades")
    print("=" * 90)
    base = run(over(train_start, train_days), name="ai_train_baseline")
    print(f"[1] Baseline on TRAIN ({train_days} days from {train_start}): "
          f"P&L ${base['performance'].get('realized_pnl', 0):,.2f}, "
          f"{base['performance'].get('trades', 0)} trades")
    print(f"    training dataset -> {Path(base['output_dir']) / 'ai_training_dataset.csv'}")

    print("[2] Searching TP x SL on TRAIN days ...")
    best = None
    for tp, sl in itertools.product(tps, sls):
        s = run(over(train_start, train_days, take_profit_pct=tp, stop_loss_pct=sl), name=f"ai_grid_tp{tp}_sl{sl}")
        pnl = s["performance"].get("realized_pnl", 0.0)
        print(f"    TP {tp:.0%}  SL {sl:.0%}  ->  train P&L ${pnl:>9,.2f}")
        if best is None or pnl > best[0]:
            best = (pnl, tp, sl)

    rec = {"version": f"gridsearch-{datetime.now():%Y%m%d-%H%M}", "model": "PLACEHOLDER grid search",
           "generated_at": datetime.now().isoformat(timespec="seconds"),
           "trained_on": {"start": train_start, "days": train_days, "objective": "total P&L"},
           "params": {"take_profit_pct": best[1], "stop_loss_pct": best[2]}}
    out_dir.mkdir(parents=True, exist_ok=True)
    rec_path = out_dir / "ai_recommended_params.json"
    rec_path.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    print(f"[3] Recommendation written -> {rec_path}: {rec['params']}")

    print(f"[4] Out-of-sample TEST ({test_days} unseen days from {test_start}) ...")
    b = run(over(test_start, test_days), name="ai_test_baseline")
    r = run(over(test_start, test_days),
            provider_factory=lambda cfg: AIRecommendationProvider(cfg.strategy, str(rec_path), cfg.param_bounds),
            name="ai_test_recommended")
    for label, s in (("baseline (static rules)", b), ("AI-recommended params", r)):
        m = s["performance"]
        print(f"    {label:<26} trades {m.get('trades', 0):>3} | P&L ${m.get('realized_pnl', 0):>9,.2f} | "
              f"win rate {(m.get('win_rate') or 0):.0%} | max DD ${m.get('max_drawdown_usd', 0):,.2f}")
    print("\nNOTE: results on simulated data say nothing about real profitability; this demonstrates")
    print("the data flow and guardrails between the Execution and AI modules (PR2 Concept 2).")


if __name__ == "__main__":
    main()
