"""
Record REAL delayed SPX/SPXW quotes from Cboe to CSV during market hours, so a
real trading day can be replayed later (demo outside market hours, AI training,
regression tests). Output rows are labelled source=DELAYED_REAL.

    python scripts/record_market_data.py                       # today, every 60 s, until 16:00 market time
    python scripts/record_market_data.py --every 120 --width 150 --out data/cboe_2026-11-20.csv

Replay it:
    Start a session with source 'Recorded CSV' in the React app (Dashboard -> Start session), or
    python scripts/run_simulation.py --csv data/cboe_2026-11-20.csv --date 2026-11-20 --days 1

Personal, non-commercial research use; do not redistribute Cboe data.
"""
from __future__ import annotations

import argparse
import csv
import sys
import time
from datetime import time as dtime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spx_bot.core.clock import MarketClock                          # noqa: E402
from spx_bot.data_input.cboe_delayed import CboeDelayedProvider      # noqa: E402
from spx_bot.data_input.yahoo_delayed import YahooDelayedProvider    # noqa: E402
from spx_bot.core.market_calendar import add_trading_days           # noqa: E402

FIELDS = ["timestamp", "underlying_price", "expiry", "strike", "right", "bid", "ask", "iv", "delta", "source"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="yahoo", choices=["yahoo", "cboe"])
    ap.add_argument("--every", type=float, default=60.0, help="seconds between samples (min 30)")
    ap.add_argument("--width", type=float, default=150.0, help="strikes within +/- this of SPX")
    ap.add_argument("--dte", type=int, default=3, help="record expiries 0..N trading days out")
    ap.add_argument("--out")
    a = ap.parse_args()

    clock = MarketClock(15)
    feed = (YahooDelayedProvider if a.source == "yahoo" else CboeDelayedProvider)(clock, refresh_s=max(30.0, a.every))
    day = clock.now().date()
    out = Path(a.out or f"data/{a.source}_{day}.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    new = not out.exists()
    print(f"Recording {a.source} delayed SPXW quotes -> {out} every {a.every:g}s until 16:00 market time. Ctrl+C to stop.")
    with open(out, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(FIELDS)
        last_ts = None
        while True:
            now = clock.now()
            if now.time() >= dtime(16, 0) or now.date() != day:
                break
            if now.time() < dtime(9, 30):
                time.sleep(30)
                continue
            try:
                if not feed.is_connected:
                    feed.connect()
                expiries = [add_trading_days(day, k) for k in range(a.dte + 1)]
                snap = feed.get_chain_snapshot(expiries, width_points=a.width)
                if snap.timestamp != last_ts:            # only new Cboe publications
                    last_ts = snap.timestamp
                    for q in snap.quotes.values():
                        c = q.contract
                        w.writerow([snap.timestamp.isoformat(sep=" "), snap.underlying_price, c.expiry.isoformat(),
                                    c.strike, c.right.value, q.bid, q.ask, q.iv, q.delta, snap.source.value])
                    fh.flush()
                    print(f"  {snap.timestamp:%H:%M:%S} SPX {snap.underlying_price:,.2f}  {len(snap.quotes)} quotes")
            except (ConnectionError, Exception) as exc:  # noqa: BLE001 - keep recording through hiccups
                print(f"  fetch failed: {exc} (retrying)")
            time.sleep(max(30.0, a.every))
    print("Done:", out)


if __name__ == "__main__":
    main()
