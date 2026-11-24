"""
One-shot check with REAL (delayed) Cboe data: downloads the current SPX option
chain and shows exactly what the bot would trade -- strike selection, the two
legs' real quotes, every entry check, and the TP / SL levels.

    python scripts/check_delayed_data.py
    python scripts/check_delayed_data.py --mode put --offset 40

When the market is closed it uses the last published (closing) quotes and
evaluates the trade for the NEXT session's entry time.
Data: DELAYED_REAL (Cboe, ~15 min delayed). Nothing is traded by this script.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spx_bot.core.clock import MarketClock, eastern_now                  # noqa: E402
from spx_bot.core.config import load_config                              # noqa: E402
from spx_bot.data_input.cboe_delayed import CboeDelayedProvider
from spx_bot.data_input.yahoo_delayed import YahooDelayedProvider            # noqa: E402
from spx_bot.execution.strategy import CalendarSpreadStrategy        # noqa: E402
from spx_bot.core.market_calendar import add_trading_days, is_trading_day  # noqa: E402
from spx_bot.core.models import SPX_MULTIPLIER                    # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="yahoo", choices=["yahoo", "cboe"])
    ap.add_argument("--mode", default="both", choices=["call", "put", "both"])
    ap.add_argument("--offset", type=float, help="strike distance from SPX (points)")
    ap.add_argument("--front-dte", type=int)
    ap.add_argument("--back-dte", type=int)
    a = ap.parse_args()

    strat = {"mode": a.mode}
    for k, v in (("strike_offset_points", a.offset), ("front_dte", a.front_dte), ("back_dte", a.back_dte)):
        if v is not None:
            strat[k] = v
    p = load_config(overrides={"strategy": strat}).strategy

    clock = MarketClock(delay_minutes=15)
    feed = YahooDelayedProvider(clock) if a.source == "yahoo" else CboeDelayedProvider(clock)
    name = "Yahoo Finance" if a.source == "yahoo" else "Cboe"
    print(f"Downloading {name} delayed SPX option chain ...")
    try:
        feed.connect()
    except ConnectionError as exc:
        print(f"\nCould not get delayed data: {exc}")
        sys.exit(1)
    spot, as_of = feed.get_underlying_price()
    mkt = clock.now()
    open_now = is_trading_day(mkt.date()) and time(9, 30) <= mkt.time() < time(16, 0)

    print("=" * 96)
    print(f"DATA SOURCE: DELAYED_REAL -- {name} delayed quotes (~15 min), real SPX/SPXW market prices")
    print(f"Quotes describe ~{as_of:%H:%M} ET (market time, ~15 min ago) | "
          f"now {eastern_now():%H:%M:%S} ET | SPX {spot:,.2f}")
    if open_now:
        eval_day, eval_time, stale = mkt.date(), mkt, 600.0
        print(f"Market OPEN -> evaluating the entry rules right now (market time {mkt:%H:%M}).")
    else:
        eval_day = mkt.date() if (is_trading_day(mkt.date()) and mkt.time() < time(9, 30)) \
            else add_trading_days(mkt.date(), 1)
        eval_time = datetime.combine(eval_day, CalendarSpreadStrategy(p).entry_time)
        stale = 10 ** 7
        print(f"Market CLOSED -> using the last published quotes to preview the trade for "
              f"{eval_day:%a %Y-%m-%d} at {p.entry_time} (real prices will differ at the open).")
    print("=" * 96)

    s = CalendarSpreadStrategy(p, max_stale_s=stale)
    front, back = s.expiries_for(eval_day)
    snap = feed.get_chain_snapshot([front, back], width_points=p.strike_offset_points + 60)
    print(f"Strategy: SELL {front} ({p.front_dte}DTE) / BUY {back} ({p.back_dte}DTE), same strike, "
          f"offset {p.strike_offset_points:g} pts | TP +{p.take_profit_pct:.0%} SL -{p.stop_loss_pct:.0%}\n")

    for side in p.sides():
        k = s.select_strike(side, snap, front, back)
        print(f"--- {side.label.upper()} calendar " + "-" * 70)
        if k is None:
            print("    no suitable strike listed in both expiries\n")
            continue
        print(f"    {'strike':>7} | {'short ' + str(front):>24} | {'long ' + str(back):>24} | {'calendar mid':>12}")
        for kk in sorted(x for x in snap.strikes(front, side) if abs(x - k) <= 10):
            fq, bq = snap.get(front, kk, side), snap.get(back, kk, side)
            if not fq or not bq or fq.mid is None or bq.mid is None:
                continue
            mark = "  <-- selected" if kk == k else ""
            print(f"    {kk:>7g} | {fq.bid:>7.2f}/{fq.ask:<7.2f} iv {fq.iv or 0:>5.1%} | "
                  f"{bq.bid:>7.2f}/{bq.ask:<7.2f} iv {bq.iv or 0:>5.1%} | {bq.mid - fq.mid:>12.2f}{mark}")
        dec = s.evaluate_entry(side, snap, eval_time)
        for name, ok in dec.checks.items():
            print(f"    [{'PASS' if ok else 'FAIL'}] {name}")
        for r in dec.reasons:
            print(f"           -> {r}")
        if dec.quote is not None:
            q = dec.quote
            print(f"    Debit: mid {q.mid:.2f}, natural {q.natural_debit:.2f}  ->  ${q.mid * SPX_MULTIPLIER:,.0f} at risk per spread")
            print(f"    TP exit at {q.mid * (1 + p.take_profit_pct):.2f} | SL exit at {q.mid * (1 - p.stop_loss_pct):.2f} | "
                  f"time exit {p.exit_time} on {front}")
        print(f"    DECISION: {'WOULD ENTER (paper)' if dec.enter else 'WOULD NOT ENTER'}\n")


if __name__ == "__main__":
    main()
