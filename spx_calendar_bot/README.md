# SPX Calendar Spread Bot — capstone prototype

ENGR4111U Capstone, Group G34-4-5 — *Design and Development of a Bot Trader for Trading Calendar Spread on the Market Index*

A paper-trading bot for SPX calendar spreads. Following supervisor Lecture 4, it **sells the 0DTE option and buys the 1DTE option at the same strike**, with call calendars above SPX and put calendars below. It has a Python backend and a React (Vite) frontend, and shows all five project modules working together:

| Module (owners) | Backend package | Where users see it |
|---|---|---|
| Data Input (Hasaan + Jayden) | `backend/spx_bot/data_input/` | Settings (connection status), Dashboard |
| AI Optimization (Jayden + Noah) | `backend/spx_bot/ai_optimization/`, `backend/spx_bot/quant/` | runs automatically; Trading shows its decisions |
| Safety (form: Noah + Sandra) | `backend/spx_bot/safety/` | Settings (pause, emergency stop, risk settings); alerts on the Dashboard |
| **Trading & Execution (Hasaan + Natnael)** | `backend/spx_bot/execution/` | Trading |
| Output & Performance (Natnael + Sandra) | `backend/spx_bot/performance/`, `backend/spx_bot/persistence/` | Dashboard, Performance |

The app opens on **Live Trading**: a large chart, updated every second, with + entry and × exit
markers, plus the bot controls, emergency stop, account and open positions. The other pages are:

- **History:** every recorded session, replayed from the saved data with play, pause, speed,
  scrubbing and stepping. Read-only.
- **Account:** balance, deposits and withdrawals, transactions.
- **Performance:** daily, weekly, monthly and overall results.
- **Settings:** dark / light theme, start options, risk settings.

Dark mode is the default. Models,
machine learning, safety internals and the database run in the backend and are available through
the API (e.g. `/api/learning`, `/api/decisions`, `/api/safety`) for reports, but are not shown in
the app.

> **PAPER TRADING ONLY.** The bot refuses to start unless `TRADING_MODE=paper`, blocks the IBKR live ports (7496/4001), and refuses accounts that do not start with `DU`. Every quote, trade and screen shows its data source (*Simulated*, *Historical*, *Delayed real* or *Live IBKR*). Simulated prices are never shown as real.

---

## 1. Requirements

- Windows 10/11
- **Python 3.10+**: check with `python --version`
- **Node.js 18+** (includes npm): check with `node -v`; download from nodejs.org if needed
- Google Chrome (or any modern browser)

## 2. Install (once)

```powershell
# Backend
cd backend
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements.txt
copy .env.example .env                # TRADING_MODE=paper (IBKR settings for later)

# Frontend (new terminal, from the project root)
cd frontend
npm install
npm run build                          # creates frontend/dist, served by the backend
```

## 3. Run

**Option A, one terminal (recommended for the demo):**

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
python run_server.py
```

Open **http://127.0.0.1:8000**. The backend serves the API and the built React app. Run `npm run build` again after any frontend change.

**Option B, development with hot reload (two terminals):**

```powershell
# terminal 1                      # terminal 2
cd backend                        cd frontend
python run_server.py              npm run dev
```

Open **http://localhost:5173**. Vite forwards `/api` calls to the backend on port 8000.

**Using the app:**

1. In **Settings**, choose *Live (delayed)* (real SPX options, market hours) or *Simulation*, then press **Start bot**.
2. The bot decides call / put / no trade, size and exits by itself.
3. Follow it on **Dashboard** and **Trading**, review results on **Performance**, and use **Settings**
   to pause, stop, trigger the **emergency stop** or change the basic risk settings. Close a single
   position from **Trading**.

[docs/DEMO_GUIDE.md](docs/DEMO_GUIDE.md) is a five-minute walkthrough.

## 4. Test

```powershell
cd backend
python -m unittest discover -s tests -t . -v      # about 160 tests, about 6 min
python scripts\scenario_report.py                 # reproducible run of every market scenario
cd ..\frontend
npm run build                                       # must finish with "built in ..."
```

The backend tests cover:

- strategy rules, pricing and the 3-second order timeout;
- paper-only guards, the error-rate kill switch, rate limiting and duplicate protection;
- the parameter safety validator, the mock AI, and operator override beating the AI;
- performance metrics and Cboe parsing (offline);
- pause, manual entry and exit, the kill switch with flatten, and full simulated days;
- the **HTTP API**: a real server with a session started, commands sent and every endpoint checked.
- the **persistent paper account**: losses and profits ($10,000 → $9,800 → $10,150), open-position valuation, buying power, no double counting, rollback of a failed write, restart, day-to-day carry-over, daily reports, confirmed reset, and the engine taking over an open position after a restart.

**Manual end-to-end check:**

1. Run `python run_server.py` and open http://127.0.0.1:8000.
2. **Settings → Simulation**, Market *Falling*, Speed *120×*, then **Start bot**.
3. **Live Trading** shows the chart, the bot's decision and, once it trades, the open position. Press **Close**: it closes. **Trading** shows the option chain with the bot's contracts highlighted.
4. **Settings → Pause trading**, then **Resume**; **Emergency stop** closes everything and the header shows *Emergency stop*.
5. **Performance** shows the day, the trades and the charts. Stop and restart `run_server.py`: the balance and history are unchanged.

## 5. Project structure

```
spx_calendar_bot/
├── backend/
│   ├── run_server.py                 starts the API (+ serves frontend/dist)
│   ├── requirements.txt              numpy, PyYAML, python-dotenv, SQLAlchemy, yfinance
│   ├── .env.example                  TRADING_MODE=paper, IBKR settings (copy to .env)
│   ├── config/
│   │   ├── default_config.yaml       strategy (AI-tunable), risk limits, AI bounds, simulator
│   │   └── ai_recommended_params.example.json   format of the AI team's model output
│   ├── spx_bot/
│   │   ├── core/                     models (shared data contract), config, clock, pricing, market calendar
│   │   ├── data_input/               MarketDataProvider interface; simulated, yahoo_delayed, cboe_delayed, historical_csv,
│   │   │                             ibkr_adapter (skeleton); quote validation
│   │   ├── ai_optimization/          decisions (autonomous call/put/no-trade + exits), AIEngine parameter tuner,
│   │   │                             offline parameter files
│   │   ├── safety/                   guards (paper only), monitors (rate limit, error rate, kill switch),
│   │   │                             pre_trade checks, parameters (AI/manual change validation)
│   │   ├── execution/                strategy, order_manager (3 s timeout, FSM), broker (paper), engine, controls
│   │   ├── performance/              analyzer (P&L, Sharpe, drawdown, win rate), recording (files + API memory)
│   │   ├── persistence/              persistent paper account + trading history (SQLAlchemy; SQLite by default)
│   │   ├── api/                      server (routes), views (JSON), history (account/history), session (start/stop)
│   │   └── app.py                    builds the engine from config (the one place data source/broker are chosen)
│   ├── scripts/                      run_demo.py, run_simulation.py, check_delayed_data.py, record_market_data.py,
│   │                                 demo_ai_loop.py, demo_autonomous.py (command-line tools)
│   ├── tests/                        125 unittest tests
│   ├── data/                         paper_trading.db (the account database) + recorded market-data CSVs
│   └── output/                       one folder per session: trades.csv, ai_training_dataset.csv, logs (generated)
├── frontend/
│   ├── package.json, vite.config.js, index.html
│   └── src/
│       ├── main.jsx, App.jsx, styles.css
│       ├── api/client.js             every backend endpoint in one place
│       ├── context/BotContext.jsx    shared live state, polling, commands
│       ├── hooks/usePoll.js
│       ├── utils/format.js
│       ├── components/               Layout (top navigation), ui (cards, stats, buttons, dialogs),
│       │                             charts (account value, daily P&L), positions (positions, trades)
│       └── pages/                    Live, History (session replay), Account, Performance, Settings
└── docs/                             ARCHITECTURE, DATA_SOURCES, SAFETY_SUMMARY, STRATEGY_AND_ASSUMPTIONS,
                                      DEMO_GUIDE, Part4_Trading_Execution_Summary.pdf
```

## 6. API (backend ↔ frontend)

| Method & path | Purpose |
|---|---|
| `GET /api/state` | Session and live status: positions, metrics, parameters, kill switch, data source |
| `GET /api/market` | Latest option chain around SPX, plus the calendars the strategy would trade now |
| `GET /api/chain` | Trading page: chain for the front / back expiries (bid, ask, mid, spread, IV, delta), the bot's calendars with net debit and fees, today's positions, source label and data age |
| `GET /api/series` | P&L curve, SPX, and each position's value with its TP/SL |
| `GET /api/trades` · `/api/orders` · `/api/events?after=n` | Trades and metrics, paper orders, event log |
| `GET /api/ai` · `/api/safety` · `/api/options` | AI suggestions and parameter history; safety checks, limits and warnings; form options |
| `POST /api/session/start` · `/api/session/stop` | Start or stop a bot session |
| `POST /api/commands` | `pause`, `resume`, `enter`, `exit`, `set_params`, `ask_ai`, `kill` |
| `GET /api/account` · `/api/accounts` | Persistent paper account: cash, buying power, equity, realized / unrealized P&L |
| `GET /api/history/trades` · `daily` · `day` · `performance` · `equity` · `export` | Trading history from the database (daily reports, period statistics, CSV) |
| `POST /api/account/reset` | Confirmed reset (archives the old account; testing only) |

### Autonomous trading (AI mode, the default)

The bot decides by itself whether to open a call calendar, a put calendar or nothing, and picks the
strike distance and long-leg expiry (by Monte Carlo expected value), the contracts (from a risk budget
of 5% of equity) and when to take profit or cut a loss, with separate settings for calm and active
markets.
There is no fixed dollar take-profit. Every order still passes the Safety checks. The hard
stop-loss (50% of the debit), the 15:30 forced exit and the kill switch are enforced by the
execution engine and cannot be overridden by the AI. The dashboard shows the AI's decision, its
reasons, the position it is managing and an activity log. The default engine is the quantitative
`QuantDecisionEngine`; another model plugs in via `run.decision_engine`. Demo:
`python scripts\demo_autonomous.py`. See [docs/AUTONOMOUS_TRADING.md](docs/AUTONOMOUS_TRADING.md).

### Quantitative models and learning

Black-Scholes-Merton Greeks (calendar theta / vega / gamma), volatility term structure, realized vs
implied volatility, Monte Carlo expected value after costs, half-Kelly sizing, and Sharpe / Sortino /
drawdown / VaR. Every trade gets an exact P&L attribution (direction, time decay, volatility, costs).
After each session a learning cycle runs Bayesian regime win rates, a regularised logistic
regression and a walk-forward policy search. It adopts a new policy only if it beats the current
one on unseen later days (bootstrap p ≤ 0.10) and stays inside the Safety bounds. Demo:
`python scripts\learning_cycle_demo.py`. See [docs/QUANT_AND_LEARNING.md](docs/QUANT_AND_LEARNING.md).

### Persistent paper account

Every session books its trades to a paper account in a database (`backend/data/paper_trading.db`,
created automatically). The account starts with $10,000 (`account.initial_balance`). Profits and
losses stay in the account across sessions, restarts and days. It never resets unless you
explicitly reset it with a typed confirmation, and a reset archives the old account with its
history. Real-data sessions use `paper-live`, simulated ones `paper-sim`. Each day's summary is
saved at the close. See [docs/DATABASE.md](docs/DATABASE.md).

## 7. Market data

| Source | Status |
|---|---|
| **Yahoo Finance** (default real source until IBKR) | Free, no account; real SPX/SPXW quotes about 15 min delayed. Unofficial: coverage is patchy (some strikes missing) and bid/ask are 0 outside market hours, so the bot skips those rather than guessing. Check it with `python scripts\check_delayed_data.py`. |
| **Simulator** | Always available; labelled *Simulated* |
| **Cboe delayed** (free, about 15 min delayed, real SPXW quotes) | Worked on 2026-11-19 until about 17:30 ET; Cboe then began refusing automated requests (HTTP 403). The bot reports this and stops the session safely; it does not try to get around the block. |
| **Recorded CSV** | Real quotes saved with `python scripts\record_market_data.py` (needs feed access), or purchased historical data |
| **IBKR** | Planned. To switch: `pip install ib_async`; log in to TWS paper; set `.env` (`TRADING_MODE=paper`, `IBKR_PORT=7497`, `IBKR_ACCOUNT_ID=DU…`); set `run.data_source: ibkr` and `run.broker: ibkr_paper` in `config/default_config.yaml`. No other code changes. |

See [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md) for details and alternatives.

## 8. Future work

This is the mid-project version, not the final product. It works end to end on simulated and delayed data. Next steps:

| Step | What it means |
|---|---|
| **Live data** | Connect Interactive Brokers (IBKR) or another real-time feed in place of the simulator and the 15-minute delayed prices. The data source is already a plug-in (see section 7). |
| **Live trading** | Run on an IBKR paper account first. Small live orders come only after a long paper track record, with the same safety limits (50% hard stop, 15:30 exit, size limits, kill switch). |
| **More data** | Record real option chains every trading day and train the learning engine on months of real data instead of simulated days. |
| **Higher win rate** | Better entry filters (volatility regime, Fed and CPI announcement days), smarter strike and expiry choice, tuned exits. A change is adopted only if it passes the statistical test on new data. |
