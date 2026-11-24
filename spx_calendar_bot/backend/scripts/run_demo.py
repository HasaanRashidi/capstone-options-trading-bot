"""
Presentation demo -- one simulated trading day, narrated step by step.

    python scripts/run_demo.py                                  # call calendar, take-profit day
    python scripts/run_demo.py --scenario trend_down --mode call   # stop-loss
    python scripts/run_demo.py --scenario calm --mode call --tp 1.0 --sl 0.6   # time exit 15:30
    python scripts/run_demo.py --scenario faults --mode call    # kill switch + emergency flatten
    python scripts/run_demo.py --mode both                      # call above + put below SPX
    python scripts/run_demo.py --pace 0.4                       # slow the output down for a live audience

All data is SIMULATED and all orders are PAPER (local fill simulator).
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spx_bot.app import run_engine, setup_console_logging          # noqa: E402
from spx_bot.core.config import load_config                             # noqa: E402
from spx_bot.data_input.simulated import SCENARIOS                        # noqa: E402
from spx_bot.safety import LiveTradingBlocked               # noqa: E402

KEY_EVENTS = {"SESSION_START", "CONTRACT_SELECTED", "POSITION_OPENED", "EXIT_SIGNAL",
              "POSITION_CLOSED", "KILL_SWITCH"}


class PacedHandler(logging.StreamHandler):
    """Pauses after key events so a live audience can follow."""

    def __init__(self, pace: float):
        super().__init__(sys.stdout)
        self.pace = pace
        self._spx = True

    def emit(self, record):
        super().emit(record)
        if self.pace and any(k in record.getMessage() for k in KEY_EVENTS):
            time.sleep(self.pace)


def banner(text: str) -> None:
    print("\n" + "=" * 100 + f"\n{text}\n" + "=" * 100)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario", default="calm", choices=sorted(SCENARIOS))
    ap.add_argument("--mode", default="call", choices=["call", "put", "both"])
    ap.add_argument("--date", default="2026-11-16", help="trading day (YYYY-MM-DD)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--tp", type=float, help="take-profit fraction, e.g. 0.25")
    ap.add_argument("--sl", type=float, help="stop-loss fraction, e.g. 0.30")
    ap.add_argument("--entry", help="entry time HH:MM")
    ap.add_argument("--offset", type=float, help="strike offset from SPX in points")
    ap.add_argument("--ai-params", help="path to an AI recommendation JSON file")
    ap.add_argument("--pace", type=float, default=0.0, help="seconds to pause after key events")
    ap.add_argument("--verbose", action="store_true", help="show FSM transitions (DEBUG)")
    ap.add_argument("--live-speed", type=float, help="play the day in real time N x faster (e.g. 120 = ~3 min) to watch it on the live dashboard")
    a = ap.parse_args()

    strat = {"mode": a.mode}
    for k, v in (("take_profit_pct", a.tp), ("stop_loss_pct", a.sl),
                 ("entry_time", a.entry), ("strike_offset_points", a.offset)):
        if v is not None:
            strat[k] = v
    run = {"scenario": a.scenario, "start_date": a.date, "seed": a.seed, "num_days": 1,
           "monitor_log_every_s": 1800}
    if a.ai_params:
        run["ai_params_file"] = a.ai_params
    cfg = load_config(overrides={"run": run, "strategy": strat})

    if a.pace:
        log = logging.getLogger("spx_bot")
        handler = PacedHandler(a.pace)
        handler.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.DEBUG if a.verbose else logging.INFO)
        log.propagate = False
    else:
        setup_console_logging(a.verbose)

    banner("SPX CALENDAR SPREAD BOT -- Part 4: Trading & Execution Module  (PAPER TRADING ONLY)\n"
           f"DATA SOURCE: SIMULATED (scenario '{a.scenario}', seed {a.seed}) -- synthetic prices, not real market data\n"
           f"BROKER: local paper-trading simulator (no real orders)   |   trading day {a.date}")
    p = cfg.strategy
    print(f"Strategy: sell {p.front_dte}DTE / buy {p.back_dte}DTE, same strike; call calendar >= SPX+{p.strike_offset_points:g}, "
          f"put calendar <= SPX-{p.strike_offset_points:g}")
    print(f"Rules: enter from {p.entry_time} (+{p.entry_window_minutes} min window) | TP +{p.take_profit_pct:.0%} | "
          f"SL -{p.stop_loss_pct:.0%} | forced exit {p.exit_time} | order timeout {cfg.risk.order_timeout_s:g}s\n")

    try:
        clock = None
        if a.live_speed:
            from spx_bot.core.clock import PacedSimClock
            from spx_bot.core.market_calendar import session_open
            clock = PacedSimClock(session_open(cfg.run.start), a.live_speed)
            print(f"Playing the day at {a.live_speed:g}x real time\n")
        summary = run_engine(cfg, f"demo_{a.scenario}_{a.mode}", clock=clock)
    except LiveTradingBlocked as exc:
        banner(f"STARTUP REFUSED BY SAFETY GUARD (no connection made, no orders sent):\n  {exc}")
        sys.exit(2)

    banner("RESULT")
    if not summary["trades"]:
        print("No trades were placed (entry conditions never met).")
    for t in summary["trades"]:
        print(f"{t['trade_id']}  {t['spread_key']}  entry {t['entry_price']:.2f} @ {t['entry_time'][11:19]}  ->  "
              f"exit {t['exit_price']:.2f} @ {t['exit_time'][11:19]}  [{t['exit_reason']}]  "
              f"P&L ${t['pnl_usd']:,.2f}  (data: {t['data_source']})")
    m = summary["performance"]
    if m.get("trades"):
        print(f"\nRealized P&L ${m['realized_pnl']:,.2f} | win rate {m['win_rate']:.0%} | max drawdown "
              f"${m['max_drawdown_usd']:,.2f} | orders {summary['orders']} | API calls {summary['api_calls']} "
              f"(errors {summary['api_errors']})")
    ks = summary["kill_switch"]
    print(f"Kill switch: {'TRIPPED - ' + ks['reason'] if ks['tripped'] else 'not tripped'}")
    print(f"\nOutput files: {summary['output_dir']}")


if __name__ == "__main__":
    main()
