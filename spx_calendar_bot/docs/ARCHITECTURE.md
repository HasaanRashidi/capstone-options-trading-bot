# Architecture — Trading & Execution Module (Part 4)

## 1. Where Part 4 sits

PR2 selected **Concept 2: a modular object-oriented architecture**. It also recommended borrowing **Concept 5's finite-state machine** for order management and fault handling. This code follows both.

```
 frontend/ (React + Vite)                                backend/ (Python, standard library + numpy/PyYAML)
 ┌──────────────────────────────┐   HTTP /api/*    ┌──────────────────────────────────────────────────────────────┐
 │ Dashboard · Trading ·        │ ───────────────► │ api/        server.py (routes) · views.py · session.py        │
 │ Performance · Settings       │ ◄─────────────── │   runs one TradingEngine session on a background thread       │
 │ (4 pages, user-facing)       │   JSON / polling │                                                              │
 └──────────────────────────────┘                  │ data_input/      MarketDataProvider: simulated | Cboe delayed │
                                                   │                  | CSV replay | IBKR (skeleton)                │
                                                   │ ai_optimization/ AIEngine (MockAIEngine / FileAIEngine)       │
                                                   │ safety/          paper guards · monitors · pre-trade checks · │
                                                   │                  ParameterSafetyValidator · kill switch       │
                                                   │ execution/       strategy · order_manager (FSM) · broker ·    │
                                                   │                  engine (main loop) · controls (commands)     │
                                                   │ performance/     analyzer (metrics) · recording (files + API) │
                                                   │ core/            models · config · clock · pricing · calendar │
                                                   └──────────────────────────────────────────────────────────────┘
```

Engine loop (every 10 s of market time): operator commands → heartbeat / reconnect → error-rate check (kill
switch) → market snapshot + validation → AI engine (when the entry window opens / after a close) → exits
(TP / SL / time / manual / emergency) → entries (strategy rules → pre-trade safety checks → combo order with
3 s timeout) → broker reconciliation every 30 s → P&L record. Each side (call / put) is a finite-state
machine: FLAT → ENTRY_PENDING → OPEN → EXIT_PENDING → DONE.

### Module communication (integration prototype)

| From → To | What is passed | Interface / file |
|---|---|---|
| Data Input → Execution | `ChainSnapshot` (quotes with bid, ask, IV, delta, timestamp, source) | `MarketDataProvider.get_chain_snapshot()` |
| Execution → AI | `MarketContext` (SPX, front/back ATM IV, IV ratio, expected move, realized vol, move since open) + current params + recent trades | `AIEngine.suggest()` |
| AI → Safety | `AISuggestion.changes` (+ rationale) | `ParameterSafetyValidator.validate()` → `ParamValidation` |
| Safety → Execution | approved `StrategyParams` (version-numbered; new trades only) | `engine._apply_params()` |
| Execution → Safety (each order) | spread, qty, limit, open positions, day P&L, kill/pause state | `RiskManager.pre_trade_checks()` |
| Execution → Broker | `ComboOrder` (BAG, limit) | `Broker.submit/poll/cancel` |
| Execution → Output | closed trades, open positions, equity curve | `PerformanceAnalyzer.compute()`; `trades.csv`, `marks.csv`, `equity_curve.csv` |
| Execution → AI (training) | params + entry features + outcome per trade | `ai_training_dataset.csv` |
| React app → Execution | operator commands (pause, resume, enter, exit, set_params, ask_ai, kill) | `POST /api/commands` → `QueueControlChannel` |
| Execution → React app | live state, market snapshot, AI log, safety log, trades, P&L series | `GET /api/state, /market, /ai, /safety, /trades, /series, /events` (`engine.status_dict()`, recorder memory) |

Engine loop order: **operator commands → connectivity/heartbeat → error-rate check → market data → AI (when the entry window opens / after a close) → exits → entries (strategy checks → safety checks → order) → reconciliation → equity → status**.

## 2. Interfaces for teammates

### Data Input Module → implement `MarketDataProvider` ([spx_bot/data_input/base.py](../backend/spx_bot/data_input/base.py))

| Method | Must return / raise |
|---|---|
| `connect()` / `disconnect()` / `is_connected` | raise `ConnectionError` on failure |
| `heartbeat()` | round-trip latency in ms; `ConnectionError` if down |
| `get_chain_snapshot(expiries, strikes, width_points, rights)` | `ChainSnapshot` with an `OptionQuote` (bid, ask, timestamp, iv, delta) for every listed strike within ±width of SPX, plus the explicit `strikes` |
| `source` | a `DataSource` label: `LIVE_IBKR`, `DELAYED_REAL`, `HISTORICAL` or `SIMULATED` |

Rules:

- Return the **real quote timestamp**. Never use "now", or the staleness check (CR-06) is defeated.
- Use `None` for a missing bid or ask. Do not use 0 or -1.

### AI Optimization Module

- **Input:** `ai_training_dataset.csv`. Each row has the parameters used (`p_*`), the entry features (`f_*`, see `FEATURE_NAMES` in `strategy.py`) and the outcome (`pnl_usd`, `return_on_risk`, `win`, `exit_reason`).
- **Output:** a JSON file in the format of [config/ai_recommended_params.example.json](../backend/config/ai_recommended_params.example.json). Point `run.ai_params_file` at it.
- **Tunable keys:** only those in `AI_TUNABLE` (TP, SL, entry time, offset, front/back DTE, exit time, mode …).
- **Guardrails:**
  - Values are clipped to `param_bounds`.
  - An invalid combination falls back to the baseline parameters.
  - Risk limits cannot be changed from this interface.
  - Parameters are loaded once per session and never mid-trade.
- **Placeholder:** [scripts/demo_ai_loop.py](../backend/scripts/demo_ai_loop.py) contains a grid-search stand-in that shows the full loop and a train/test comparison.

### Output & Performance Module

`trades.csv` columns are defined by `TRADE_RECORD_FIELDS` in [spx_bot/models.py](../backend/spx_bot/core/models.py). `recording.preview_metrics()` is only a demo sanity check; the official P&L, Sharpe, drawdown and win-rate figures are this module's job.

## 3. Requirements traceability

| Requirement | Where | Verified by |
|---|---|---|
| CR-01 / ER-01 SPX option data, risk values | `data/*`, `pricing.py` (IV, delta) | `test_pricing`, `test_strategy` |
| CR-02 0DTE / 1DTE | `front_dte`, `back_dte`, `market_calendar.add_trading_days` | `test_expiries_0dte_short_1dte_long`, `test_overnight_calendar_1dte_2dte` |
| CR-03 call / put / both | `StrategyParams.mode`, per-side `TradeSlot` | `test_full_day_both_sides` |
| CR-04 consistent rules | pure, deterministic `CalendarSpreadStrategy` | `test_strategy` (all) |
| CR-05 / CR-09 / ER-05 paper only | `assert_paper_environment`, `assert_paper_account` (checked twice: config and connected account) | `PaperOnlyGuardTests`, `test_live_configuration_refused_before_any_order` |
| CR-06 bad data | `validation.py`; strategy skips without a valid mark | `test_stale_quotes_rejected`, `test_crossed_quote_rejected`, faults scenario |
| CR-07 no incorrect or repeated trades | FSM, client-tag idempotency, cancel→confirm, duplicate check, 30 s reconciliation | `test_duplicate_*`, `test_cancel_fill_race_reports_the_fill`, `test_fsm_blocks_illegal_transitions` |
| CR-08 no API floods | `RateLimiter` (40 req/s), chain fetched only when needed, bounded exponential reconnect backoff | `test_rate_limiter_caps_requests_per_second` |
| CR-10 credentials | `.env` only (git-ignored); accounts redacted in logs | `.gitignore`, `EnvSettings.redacted` |
| CR-11 / logs | `recording.py` | `test_ai_dataset_written` |
| ER-02 30 s account check | `engine._reconcile` | `reconciliations_ok` in the summary |
| ER-03 5 % / 60 s, 2000 ms | `ErrorRateMonitor`, heartbeat check → `KillSwitch` | `MonitorTests`, `test_faults_trip_kill_switch_and_flatten` |
| ER-04 multi-leg, cancel at 3 s | `ComboOrder` (BAG), `OrderManager.execute` | `test_unfilled_order_cancelled_after_3_seconds` |
| AI objective (PR1 peer review) | `ai_interface.py`, `ai_training_dataset.csv`, `demo_ai_loop.py` | `AIGuardrailTests` |

## 4. To verify when IBKR access arrives

1. Market-data permissions for SPX/SPXW. Use `market_data_type` 1 (live) or 3 (delayed); delayed data is labelled `DELAYED_REAL`.
2. Combo (BAG) routing for SPXW calendars on SMART, and whether the fill price and sign convention match `PaperBroker`.
3. IBKR order-status strings and partial-fill behaviour for combos (`_STATUS` map in `ibkr_adapter.py`).
4. Pacing. TWS allows about 50 messages per second and `max_requests_per_second` is 40. Snapshot `reqTickers` calls for about 100 contracts may need batching.
5. Run the `faults`-style tests against the paper account: pull the network cable and confirm the kill switch trips.
