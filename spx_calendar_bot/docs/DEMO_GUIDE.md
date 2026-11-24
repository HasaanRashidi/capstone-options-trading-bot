# Demo guide

The app has six pages: **Live Trading** (opens first), **Trading**, **History**, **Account**,
**Performance** and **Settings**. Dark mode is the default (toggle ☀ / ☾ in the header). Quantitative
models, machine learning, safety checks and the database all run automatically in the Python
backend. The app shows only what a user needs. Prices are always labelled *Simulated* or *Delayed real
data*; nothing is presented as a live quote, and every order is paper.

## Start

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
python run_server.py              # open http://127.0.0.1:8000
```

## Five-minute walkthrough

| Step | Where | What to show |
|---|---|---|
| 1 | **Settings → Bot controls** | Choose *Simulation* (any time) or *Live (delayed)* (market hours). For a simulation, pick a scenario (Bullish, Bearish, Sideways, Quiet, High volatility, Sudden drop, Sudden rally, Whipsaw, Volatility crush, Mixed days), the number of days and the playback speed. Press **Start bot** |
| 2 | **Live Trading** | The SPX chart, updated every second, with **+** at each entry and **×** at each exit. Hover anywhere for the exact SPX value, date, time to the second and the change since the open; drag across the chart to zoom, double-click to reset. Hover a marker for the trade, click it for full details. The bot's status and latest decision (including *why it is not trading*), account and positions |
| 3 | **Trading** | The option chain the bot trades from: calls and puts per strike for the front (sold) and back (bought) expiries, with bid, ask, mid, spread, IV and delta. The contracts the bot holds or is evaluating are highlighted (hover for details). Above it: SPX, the quote timestamp and data age, the source label, the bot's call and put calendars (both legs' bid/ask, net debit at mid and natural, cost including fees) and today's positions (entry cost, contracts, current value, unrealized P&L, status) |
| 4 | **Account** | Starting balance, cash, equity, buying power, realized and unrealized P&L. **Add money** / **Withdraw** (simulated) and the transaction history. Deposits and withdrawals are not counted as P&L |
| 5 | **Settings** | **Pause / Resume** (new trades stop, open positions are still managed), **Emergency stop** (closes everything), risk settings |
| 6 | **Performance** | Daily / weekly / monthly / all-time results, win rate, account value and daily P&L charts. CSV downloads |
| 7 | **History** | Pick a session. Its recorded chart shows every price update with the original + / × markers and the same hover tooltip and zoom. Press **Replay** and change the speed, drag the timeline or step ±1 minute. Read-only: nothing is traded |
| 8 | Restart `run_server.py` | The balance and history are unchanged (stored in the database) |

### Reproducible scenario test

```powershell
cd backend
python scripts\scenario_report.py                  # every scenario, seed 42 (about 5 min)
python scripts\scenario_report.py calm volatile --seed 7 --out ..\docs\scenario_report.md
```

For each market type it prints the trades, P&L, how they were closed, the market regime the bot
detected, how often it declined to trade and its most common reason, and a safety check of every
trade: stop ≤ 50% hard stop, contract and cost limits, and the stop fired on the first price check
that crossed it. The same seed always gives the same result.

**"OK (gap)"** means a trade lost more than the stop because the price jumped past it between two checks.
The bot exited on that check, but the fill came after the jump, when the bid/ask was wide. In the seed-42
whipsaw day the mark fell from 12.65 to 9.00 in one step and filled at 5.60. No stop that works on quotes
can prevent this, and real markets do the same, so the report shows it instead of hiding it. The real
protections against gaps are the per-trade cost cap and the small position size.

Simulation tip: *Settings → Simulation → Bearish, 60×* plays a full trading day in about 6.5 minutes and usually
produces trades. Each new simulation continues with the next market day of the simulation account.
Simulated prices are generated second by second (a Brownian bridge between minute points) and are
always labelled *Simulated*. Recorded CSV data is shown at its real 1-minute resolution. The bot
only ever sees prices up to the current simulated second.

## Behind the scenes (not shown in the app)

- **Decisions:** the bot picks call vs put, the strike distance and the long-leg expiry (by model expected value),
  the size and the exits itself (`QuantDecisionEngine`), with separate settings for calm and active markets.
- **Safety:** every order passes the Safety checks; the 50% hard stop and the 15:30 exit can't be overridden.
- **Learning:** after each session a learning cycle analyses the trades and adopts a better policy
  only if it passes out-of-sample validation (see [QUANT_AND_LEARNING.md](QUANT_AND_LEARNING.md)).
- **Technical detail:** still available through the API for reports and the capstone write-up, e.g.
  `GET /api/learning`, `/api/decisions`, `/api/safety`, `/api/market`, `/api/chain`.
- **Learning demo:** `python scripts\learning_cycle_demo.py` reproduces the full learning cycle in
  the terminal.
