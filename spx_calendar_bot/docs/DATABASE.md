# Persistent paper account and trading history

The bot books every simulated trade to a **persistent paper-trading account** stored in a database.
The balance carries over between sessions, program restarts and trading days. It is never reset
automatically.

Code: `backend/spx_bot/persistence/` (`db.py` connection, `models.py` tables, `store.py` accounting,
`reports.py` history and statistics). API: `backend/spx_bot/api/history.py`. Tests:
`backend/tests/test_persistence.py` and `test_api.py`.

## Setup

Nothing to initialise by hand. Install the requirements (SQLAlchemy 2.0 is included):

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

On first use, the server creates `backend/data/paper_trading.db` (SQLite) and all tables. An
account is created and funded when its first session starts. The file is git-ignored.

| Setting (`config/default_config.yaml` → `account:`) | Default | Meaning |
|---|---|---|
| `enabled` | `true` | App sessions book trades to the database |
| `database_url` | `null` | `null` uses env `DATABASE_URL`, or else the SQLite file above |
| `initial_balance` | `10000` | Starting cash. Used **only** when an account is first created (or explicitly reset) |
| `live_account` | `paper-live` | Account for real delayed data (Yahoo/Cboe) and later IBKR |
| `sim_account` | `paper-sim` | Account for simulator and recorded-CSV sessions, kept apart so simulated results never mix with real-data results |
| `equity_snapshot_s` | `60` | Account value saved about once a minute |
| `save_market_data`, `market_data_every_s` | `true`, `300` | Option-chain snapshots at every entry/exit, plus one every 5 minutes |

**Other databases.** Set `DATABASE_URL` in `backend/.env`:
`postgresql+psycopg://user:pass@host/spxbot` (`pip install "psycopg[binary]"`) or
`mysql+pymysql://user:pass@host/spxbot` (`pip install pymysql`). The models only use portable
types, and money columns are `NUMERIC(16,2)`, which is exact on PostgreSQL/MySQL. To move existing
SQLite data, copy the tables (e.g. with `pgloader`), or start a fresh account.

The command-line tools (`run_demo.py`, `run_simulation.py`) and the tests do **not** write to this
database. Tests use a throw-away database.

## Accounting

A long calendar spread is paid in full (cash account):

| Event | Cash | Ledger entries |
|---|---|---|
| Open | − debit × 100 × qty − entry fees | `OPEN_DEBIT`, `FEE` |
| Close | + credit × 100 × qty − exit fees | `CLOSE_CREDIT` (or `SETTLEMENT_CREDIT`), `FEE` |

- **Open value** = Σ last mark × 100 × qty of open positions
- **Equity** = cash + open value
- **Unrealized P&L** = Σ (mark − entry) × 100 × qty − entry fees, over open positions
- **Realized P&L** = credit − debit − all fees, per closed trade
- **Buying power** = cash not committed. The debit of an open calendar has already left the cash
  balance, and an order is only working for 3 seconds. A new trade needs debit + fees ≤ buying
  power; this is checked before every order (`buying_power` pre-trade check).

Invariants checked by the tests:

- equity = initial balance + realized P&L + unrealized P&L
- cash balance = sum of the cash ledger (also shown as "ledger ok" in the API)

Example (no fees): $10,000 → a trade loses $200 → equity $9,800 → a trade makes $350 → $10,150.

**Atomic writes.** Opening a position writes the position row, its ledger entries and the new
balance in **one transaction**; closing it does the same. If anything fails, nothing is written.
The account row uses optimistic locking (`version_id`), so two writers can never silently
overwrite a balance. Recording the same open or close twice is a no-op (no double counting). If
a write fails during trading, the engine trips the kill switch: it never keeps trading with
out-of-date records.

**Restarts.**

- Stopping a session before the close leaves open positions open in the account
  (`POSITION_LEFT_OPEN`). The next session on that account takes them over: TP, SL and the time
  exit apply as before, and the paper broker's book is restored so reconciliation still matches.
- A position whose short leg expired while the bot was offline is closed at its last recorded
  value, flagged `EXPIRED_WHILE_OFFLINE` with a note, because no market data exists for that
  settlement.

## Daily performance

There is one row per account and **US market date** (America/New_York; the bot's clock runs in
market time, shifted 15 minutes back for delayed data).

- **Starting equity** = the account value when the day starts: the previous day's ending equity,
  plus any change in positions held overnight.
- **Ending equity** = the account value at the end of the session, with open positions at their
  last mark.
- **Daily P&L** = ending − starting = realized P&L of trades closed that day + change in
  unrealized P&L. **Daily return** = daily P&L ÷ starting equity.
- Trades opened and closed, wins, losses, win rate, fees and positions open at the end of the day
  are also recorded.

The row is updated about once a minute while a session runs (status `OPEN`). It is marked
`FINAL` at the 4 PM close, or left `OPEN` (partial) if the session was stopped early. A later
session the same day continues it. **Earlier days are never rewritten.**

Period statistics (`/api/history/performance`) cover day, week, month and overall: P&L, return,
win rate, average win/loss, profit factor, profitable vs losing days, best/worst day, and maximum
drawdown on the end-of-day equity curve. The Sharpe ratio (daily returns × √252) is shown only
from 5 trading days.

## Tables

| Table | Contents |
|---|---|
| `accounts` | name, status (ACTIVE/ARCHIVED), initial balance, cash, open value, unrealized P&L, equity, buying power, realized P&L total, fees total, created/updated |
| `cash_ledger` | every cash movement with the balance after it (audit trail) |
| `trading_sessions` | each bot session: data source, label, output folder, end state |
| `positions` | every calendar: OPEN rows = open positions, CLOSED rows = trade history (side, strike, expiries, size, entry/exit time and price, leg premiums at entry, fees, realized P&L, TP/SL used, parameters, entry features) |
| `daily_performance` | one row per trading day (see above) |
| `equity_snapshots` | account value over time |
| `ai_decisions` | every parameter proposal (AI engine or operator): proposed / applied / refused values, safety checks, ACCEPTED / PARTIAL / REJECTED / NO_CHANGE, AI rationale and market context |
| `safety_events` | safety checks, risk rejections, manual commands, kill switch, restored/left-open positions, all warnings |
| `market_snapshots`, `option_quotes` | option chains used for decisions: source (SIMULATED / DELAYED_REAL / HISTORICAL / LIVE_IBKR), timestamp, purpose, every quote |

## API

| Method & path | Purpose |
|---|---|
| `GET /api/accounts` | all accounts (active + archived), default account, database in use |
| `GET /api/account?account_id=` | overview: cash, buying power, equity, realized/unrealized P&L, open positions, ledger check |
| `GET /api/history/trades?account_id&start&end&status&date&limit` | trade history |
| `GET /api/history/daily?account_id&start&end` | daily summaries |
| `GET /api/history/day?account_id&date=YYYY-MM-DD` | one day: summary, trades, AI decisions, safety events, cash movements, intraday equity |
| `GET /api/history/performance?account_id&period=day\|week\|month\|all` | overall statistics, per-period breakdown, cumulative P&L curve |
| `GET /api/history/equity?account_id&start&end` | account value over time |
| `GET /api/history/export?account_id&kind=daily\|trades[&date]` | CSV download |
| `POST /api/account/reset` | `{"account", "initial_balance", "confirm": "RESET <account>"}` |

Without `account_id`, the account of the current/last session is used, or else `paper-live`.

## Reset (testing only)

Resets are never automatic. `POST /api/account/reset` (an API-only action, deliberately not in the app; reset this paper
account* in the app) requires the typed phrase `RESET <account name>`. It is refused while a
session runs on that account or while it has open positions. A reset **archives** the old account
with all of its trades, daily reports and ledger, which remain viewable, and opens a new account
with the chosen balance. Nothing is deleted.


## Deposits, withdrawals and chart history

- **Add money / Withdraw** (Account page, or `POST /api/account/deposit` / `withdraw`): a `DEPOSIT` or
  `WITHDRAWAL` row in `cash_ledger` with a timestamp and description.
  - `accounts.net_deposits` tracks the total; **total P&L = equity − starting balance − net deposits**,
    so money moved in or out is never counted as profit or loss.
  - A withdrawal cannot exceed the cash not tied up in open positions (buying power).
  - If a session is running, the transfer is recorded in that day's `daily_performance.cash_flows`,
    and the day's P&L excludes it.
- **`chart_points`**: SPX and the value of each open calendar every 5 seconds while a session runs.
  Used to redraw any previous day with its entry (+) and exit (×) markers (`GET /api/history/chart`)
  and the trade-details chart (`GET /api/history/trade`).


## Full session recording and replay

Every session (`trading_sessions`, one id each) records **every price update** the bot used, in
`session_ticks`. Each block covers about a minute and holds parallel arrays, so a 6.5-hour session at
1-second updates is about 390 rows instead of 23,400. Each update holds:

- the market timestamp and SPX;
- each open calendar's mid, sell-now and buy-now prices;
- account equity and unrealized P&L.

The session row stores the first and last market time, the number of updates, the start and end
equity and the final status.

Full option chains are saved in `market_snapshots` / `option_quotes` at every entry and exit and
every 5 minutes, rather than duplicating every chain every second. Trades (with exact fill times
and prices) are in `positions`, and the bot's decisions in `trade_decisions`.

`GET /api/sessions` lists the sessions. `GET /api/sessions/detail?id=` returns one session exactly as
recorded (column-wise for speed) for the History replay. Replay is read-only: it only reads these
tables and never trades or changes the account. Sessions recorded before full recording existed
fall back to their 5-second `chart_points`.
