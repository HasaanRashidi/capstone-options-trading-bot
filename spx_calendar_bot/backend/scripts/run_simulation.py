"""
Multi-day forward simulation (paper). Produces trades.csv and
ai_training_dataset.csv for the Output & Performance and AI Optimization modules.

    python scripts/run_simulation.py --days 20
    python scripts/run_simulation.py --days 20 --scenario volatile --mode put
    python scripts/run_simulation.py --csv data/sample_spx_chain.csv --date 2026-11-16   # replay a CSV file
    python scripts/run_simulation.py --ai-params config/ai_recommended_params.example.json
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spx_bot.app import run_engine, setup_console_logging   # noqa: E402
from spx_bot.core.config import load_config                      # noqa: E402
from spx_bot.data_input.simulated import SCENARIOS                 # noqa: E402
from spx_bot.safety import LiveTradingBlocked        # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--date", default="2026-11-02", help="first trading day")
    ap.add_argument("--scenario", default="normal", choices=sorted(SCENARIOS))
    ap.add_argument("--mode", default="both", choices=["call", "put", "both"])
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--csv", help="replay a historical/recorded CSV instead of the simulator")
    ap.add_argument("--ai-params", help="AI recommendation JSON to load each session")
    ap.add_argument("--config", help="alternative YAML config")
    ap.add_argument("--show-events", action="store_true", help="print every event (default: warnings only)")
    a = ap.parse_args()

    run = {"num_days": a.days, "start_date": a.date, "scenario": a.scenario, "seed": a.seed}
    risk = {}
    if a.csv:
        run.update(data_source="historical_csv", csv_path=a.csv, loop_interval_s=60)
        risk["max_stale_data_s"] = 65     # CSV sampled once per minute
    if a.ai_params:
        run["ai_params_file"] = a.ai_params
    cfg = load_config(a.config, overrides={"run": run, "strategy": {"mode": a.mode}, "risk": risk})
    setup_console_logging()
    if not a.show_events:
        logging.getLogger("spx_bot").setLevel(logging.WARNING)

    try:
        s = run_engine(cfg, f"sim_{a.scenario if not a.csv else 'csv'}_{a.mode}_{a.days}d")
    except LiveTradingBlocked as exc:
        print(f"STARTUP REFUSED BY SAFETY GUARD (no orders sent): {exc}")
        sys.exit(2)
    print(f"\nDATA SOURCE: {s['data_source']}  |  account {s['account'].get('account_id')} (paper)")
    print(f"{'trade':<16}{'spread':<38}{'entry':>7}{'exit':>7}  {'reason':<18}{'P&L $':>10}")
    for t in s["trades"]:
        print(f"{t['trade_id']:<16}{t['spread_key']:<38}{t['entry_price']:>7.2f}{t['exit_price']:>7.2f}  "
              f"{t['exit_reason']:<18}{t['pnl_usd']:>10,.2f}")
    print("\nPerformance:", s["performance"])
    print("Kill switch:", s["kill_switch"]["reason"] or "not tripped")
    print("Output:", s["output_dir"])


if __name__ == "__main__":
    main()
