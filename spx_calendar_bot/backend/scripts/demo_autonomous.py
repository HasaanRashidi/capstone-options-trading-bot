"""
Demonstration: the autonomous decision engine on several simulated market days.

For each scenario the bot runs one full simulated day in AI mode (decision_mode: ai) and prints:
  - its entry decisions (CALL / PUT / NO TRADE) and why,
  - every trade: side, strike, contracts, why it was opened, why it was closed, P&L,
  - the day's result.

Simulated data only. Decisions use information up to the current simulated minute (no future data).
Model numbers are ESTIMATES; the P&L lines are the actual (simulated) trade results.

    python scripts/demo_autonomous.py                 # calm, normal, trend_up, trend_down, volatile
    python scripts/demo_autonomous.py --scenarios calm volatile --date 2026-11-17
"""
from __future__ import annotations

import argparse
import logging
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from spx_bot.app import build_engine, run_built_engine  # noqa: E402
from spx_bot.core.config import load_config  # noqa: E402

logging.getLogger("spx_bot").setLevel(logging.ERROR)
logging.getLogger("spx_bot").propagate = False


def wrap(text: str, indent: str = "      ") -> str:
    return textwrap.fill(text, width=110, initial_indent=indent, subsequent_indent=indent)


def run(scenario: str, day: str, out: str) -> dict:
    cfg = load_config(overrides={"run": {"scenario": scenario, "start_date": day, "output_dir": out,
                                         "ai_engine": "none"},
                                 "strategy": {"decision_mode": "ai"}})
    eng = build_engine(cfg, f"auto_{scenario}")
    summary = run_built_engine(eng, cfg)
    summary["decisions"] = list(eng.decision_log)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenarios", nargs="+", default=["calm", "normal", "trend_up", "trend_down", "volatile"])
    ap.add_argument("--date", default="2026-11-16")
    a = ap.parse_args()
    out = tempfile.mkdtemp(prefix="spx_auto_")
    total = 0.0
    for sc in a.scenarios:
        s = run(sc, a.date, out)
        print("=" * 112)
        print(f"Scenario: {sc}  ({a.date}, simulated data, AI decision mode)")
        entries = [d for d in s["decisions"] if d["kind"] == "ENTRY"]
        no = [d for d in entries if d["action"] == "NO_TRADE"]
        print(f"  entry decisions logged: {len(entries)} ({len(no)} NO TRADE, "
              f"{len(entries) - len(no)} CALL/PUT)")
        for d in entries[:6]:
            print(f"   {str(d['time'])[11:16]}  {d['action']:<8} {d['summary'][:92]}")
        if len(entries) > 6:
            print(f"   ... {len(entries) - 6} more")
        if not s["trades"]:
            print("  trades: none - the bot decided not to trade today")
        for t in s["trades"]:
            print(f"  {t['trade_id']}  {t['side'].upper()} {t['strike']:g} x{t['quantity']}  "
                  f"{t['entry_time'][11:16]} @ {t['entry_price']:.2f} -> {t['exit_time'][11:16]} @ "
                  f"{t['exit_price']:.2f}   {t['exit_reason']:<16}  P&L ${t['pnl_usd']:>9,.2f}")
            print(wrap("why opened: " + t["entry_reason"]))
            print(wrap("why closed: " + t["exit_detail"]))
        pnl = sum(t["pnl_usd"] for t in s["trades"])
        total += pnl
        print(f"  day result: ${pnl:,.2f} on {len(s['trades'])} trade(s)")
    print("=" * 112)
    print(f"Total over {len(a.scenarios)} simulated day(s): ${total:,.2f}  "
          "(simulated data; not evidence of real-market profitability)")


if __name__ == "__main__":
    main()
