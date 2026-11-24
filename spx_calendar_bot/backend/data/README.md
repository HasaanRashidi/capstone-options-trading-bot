# Recorded market data

CSV files in this folder can be replayed with **Start session → Recorded CSV** in the app, or with `python scripts\run_simulation.py --csv data\<file>.csv`.

- `python scripts\record_market_data.py` records real delayed quotes (Yahoo Finance by default, `--source cboe` for Cboe) during market hours, labelled `DELAYED_REAL`.
- Purchased historical data works too if it uses the same columns: `timestamp, underlying_price, expiry, strike, right, bid, ask[, iv, delta, source]`. Rows without a `source` column are labelled `HISTORICAL`.

CSV files are git-ignored (licensed or large data).
