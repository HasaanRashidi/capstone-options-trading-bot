# Safety summary — input for the Safety Form (Noah + Sandra)

This page lists the safety controls built into the software so the safety assessment matches the final architecture: Python, modular (PR2 Concept 2 with an FSM), AI integration, and paper trading only. Every control below is implemented and has an automated test.

## 1. Hazards and controls

| # | Hazard | Control in software | Where | Test |
|---|---|---|---|---|
| 1 | Real money traded by mistake | Refuses to start unless `TRADING_MODE=paper`; IBKR live ports 7496/4001 blocked; account must start with `DU`, checked in the config **and** after connecting | `safety.assert_paper_environment`, `assert_paper_account` | `PaperOnlyGuardTests`, `test_live_configuration_refused_before_any_order` |
| 2 | Credentials leaked | Only in `.env` (git-ignored); account ID redacted in logs | `config.EnvSettings` | — |
| 3 | AI proposes dangerous or invalid parameters | `ParameterSafetyValidator`: only tunable keys; values clipped to `param_bounds`; at most one step per update (e.g. TP ±15 points); entry time not in the past; whole parameter set must be consistent; at most 20 updates per session; changes apply to **new trades only** | `safety.ParameterSafetyValidator` | `ParameterSafetyTests`, `test_manual_parameter_change_is_safety_checked` |
| 4 | AI engine crashes or hangs the bot | AI errors are caught and logged; current parameters are kept | `engine._consult_ai` | — |
| 5 | Oversized or duplicate trade | Pre-trade checks: kill switch off, not paused (auto trades), quantity ≤ 5, open positions ≤ 2, no duplicate spread, valid price, risk ≤ $4,000 per trade, day P&L above −$2,000; client-tag idempotency; FSM blocks a second entry per side | `safety.pre_trade_checks`, `order_manager` | `PreTradeTests`, `test_duplicate_*`, `test_fsm_blocks_illegal_transitions` |
| 6 | Order stuck or filled twice | 3 s timeout, then cancel; final state confirmed; a cancel/fill race is resolved by the broker's answer; an unknown state halts trading | `OrderManager.execute` | `test_unfilled_order_cancelled_after_3_seconds`, `test_cancel_fill_race_reports_the_fill` |
| 7 | Bad, stale or crossed market data | Quote validation (stale > 5 s, crossed, missing); no decision without a valid quote | `data/validation.py` | `test_stale_quotes_rejected`, `faults` scenario |
| 8 | Broker or API failure | Error rate > 5 % over 60 s, or 3 consecutive failures, trips the kill switch; heartbeat latency > 2000 ms trips it; bounded reconnect backoff | `ErrorRateMonitor`, `engine._check_connectivity` | `MonitorTests`, `test_faults_trip_kill_switch_and_flatten` |
| 9 | Flooding the API | Rate limiter (40 requests/s); chain downloaded only when needed; Cboe at most once per 60 s | `RateLimiter`, `CboeDelayedProvider` | `test_rate_limiter_caps_requests_per_second` |
| 10 | Internal and broker positions diverge | Reconciliation every 30 s; a mismatch trips the kill switch | `engine._reconcile` | full-day tests |
| 11 | 0DTE short leg reaches settlement | Forced exit at 15:30; settlement fallback logged as critical | `strategy.evaluate_exit` | `test_time_exit_before_settlement` |
| 12 | Operator needs to stop everything now | **Manual kill switch** (React app, Settings page: *Emergency stop*): blocks new trades and cancels working orders within about 1 s, closes open positions, stays on until restart | `controls.py`, `engine._process_commands` | `test_kill_switch_flattens_and_blocks` |
| 13 | Operator error with manual trades | Manual entries go through the same strategy data checks and safety checks; no manual entry within 5 min of the forced exit; manual parameter changes go through the validator | `engine._consider_entry(manual=True)` | `test_manual_entry_and_exit` |
| 14 | Dashboard reachable by others | API server binds to `127.0.0.1` only; every API command is validated | `api/server.py`, `execution/controls.validate_command` | `test_3_commands_and_validation` |
| 15 | Simulated results mistaken for real | Data-source label on every quote, trade, CSV row and dashboard badge | `models.DataSource` | `test_quotes_are_delayed_real_and_spxw_only` |

## 2. Operator controls and their effect

| Control | New automatic entries | Manual entries | Working orders | Open positions |
|---|---|---|---|---|
| Pause | blocked | allowed (safety-checked) | unaffected | still managed (TP/SL/time) |
| Resume | allowed | allowed | — | — |
| Close call / put / all | — | — | — | closed now (urgent exit pricing) |
| **Kill switch** | **blocked** | **blocked** | **cancelled** | **closed** (`flatten_on_halt: true`; set it to false to leave them open) |

## 3. Residual risks (state these in the form)

- Paper fills are simulated and can be better than real fills.
- Delayed data (Cboe) is about 15 minutes old: this is a forward test, not real-time execution.
- The IBKR adapter is untested until API access is available.
- The mock AI is not a trained model.
- If quotes are unavailable, a flatten cannot be priced; it is retried every loop and the condition is logged.
