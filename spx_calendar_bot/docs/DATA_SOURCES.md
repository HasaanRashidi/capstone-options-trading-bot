# Temporary market-data sources (until IBKR access)

## Requirements

The team needs SPX/SPXW option chains with strikes, expirations, bid/ask and ideally IV and delta. The source should be free and not need a paid subscription, and it must be replaceable by IBKR without rewriting the bot.

## Current source: Yahoo Finance (`yfinance`), chosen 2026-11-19

Used for real delayed data until the team's IBKR access is ready (`data_source: yahoo_delayed`, or *Yahoo Finance* in the app).

| | |
|---|---|
| Content | ^SPX option chains (SPX and SPXW roots, about 50 expiries): bid, ask, last price, Yahoo's IV. SPX index level. |
| Delay | About 15 minutes; Yahoo gives **no quote timestamp**, so the bot stamps each download with its delayed clock |
| Cost / account | Free; no account. Unofficial: personal/educational use only, requests kept to one per expiry per 60 s |
| Checked | 2026-11-19 after the close: 50 expiries including dailies (11/20, 11/23, ...). Near SPX only part of the 5-point strike grid is listed (e.g. 5 SPXW calls for 11/23), and bid/ask were 0 after hours. Quote quality during market hours still has to be confirmed on the first live day. |
| Handling | Only SPXW (PM-settled) contracts are used; 0/0 quotes count as missing; IV and delta are recomputed from the mid price; any failure becomes a connection error (heartbeat/kill-switch rules apply) |
| Code | [spx_bot/data_input/yahoo_delayed.py](../backend/spx_bot/data_input/yahoo_delayed.py) |

## Earlier source: Cboe delayed quotes (verified, now blocked)

| | |
|---|---|
| Endpoint | `https://cdn.cboe.com/api/global/delayed_quotes/options/_SPX.json` |
| Cost / account | Free; no account or API key |
| Content | Full SPX chain: about 31,000 contracts, including **SPXW** dailies and SPX monthlies. Each has bid, ask, sizes, **IV, delta, gamma, theta, vega**, open interest, volume and last trade. Also the SPX index level. |
| Delay | About **15 minutes** |
| Size | About 2 MB per download (gzip); the bot downloads at most once per 60 s |
| Verified | 2026-11-19: SPX close 7175.83; SPXW 0DTE, 1DTE and later expiries present; parsed and traded on paper (see `scripts/check_delayed_data.py`) |
| Label in the bot | `DELAYED_REAL` |
| Code | [spx_bot/data_input/cboe_delayed.py](../backend/spx_bot/data_input/cboe_delayed.py) |

> **Status update (2026-11-19, about 17:30 ET):** the endpoint now redirects to `cdn-api.cboe.com`, which returns **HTTP 403 Forbidden** to automated clients. It worked earlier the same day. We do **not** try to get around this block. The bot reports the refusal clearly and stops that session safely. Until access returns, use a recorded CSV (if one was captured), the simulator (labelled SIMULATED), or a sign-up based delayed source such as the Tradier sandbox, which would need a new `MarketDataProvider` and an API key in `.env`.

**Limitations, which should be stated in the demo:**

1. **15-minute delay.** The bot's clock runs 15 minutes behind so its rules line up with the data. Results are a forward test on delayed prices, not real-time execution.
2. **Current snapshot only, no history.** Use `scripts/record_market_data.py` during market hours to save the chain to CSV. The recorded day can then be replayed at any time and stays labelled `DELAYED_REAL`.
3. **Simulated fills.** Orders are filled by the local paper simulator against the real quotes. Queue position and partial fills are not modelled.
4. **Terms of use.** The feed is for personal, non-commercial research. Do not redistribute the data, and keep the request rate low.
5. **Expired contracts.** Today's 0DTE options lose their quotes after the 4 PM close.

## Other options considered (not tested in this project)

| Source | Notes |
|---|---|
| Tradier developer sandbox | Free account, but it needs sign-up and an API key. Provides delayed option chains with greeks. A reasonable second choice if Cboe changes its feed. |
| Polygon.io / Massive, ORATS, Cboe DataShop, AlgoSeek | Professional historical or real-time data, mostly **paid**. AlgoSeek is the vendor mentioned in the supervisor's Lecture 1 for the back-tester group's tick data. That data can be fed in through `historical_csv`. |
| Free end-of-day archives (e.g. OptionsDX) | End-of-day history is useful for AI training, but too coarse for intraday 0DTE entries and exits. Check each site's licence. |

## How the source is swapped

Every source implements one interface, `MarketDataProvider` in [spx_bot/data_input/base.py](../backend/spx_bot/data_input/base.py), and the choice is a configuration setting:

```yaml
run:
  data_source: simulated | historical_csv | yahoo_delayed | cboe_delayed | ibkr
```

| Source | Class | Label |
|---|---|---|
| Simulator (Black-Scholes) | `SimulatedSPXProvider` | `SIMULATED` |
| Recorded or purchased CSV | `CSVReplayProvider` | `source` column, otherwise `HISTORICAL` |
| Yahoo Finance delayed | `YahooDelayedProvider` | `DELAYED_REAL` |
| Cboe delayed | `CboeDelayedProvider` | `DELAYED_REAL` |
| IBKR (when access arrives) | `IBKRMarketDataProvider` | `LIVE_IBKR` |

The strategy, safety, execution, AI and performance code never knows which source is in use. Every quote, trade, CSV row and dashboard badge carries the data-source label, so simulated prices are never presented as real.
