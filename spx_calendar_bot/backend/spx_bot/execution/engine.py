"""
TradingEngine -- orchestrates the Trading & Execution Module.

Each loop (default every 10 s of market time):
    1. Connectivity: heartbeat (latency limit) or bounded-backoff reconnect.
    2. Safety: ER-03 error-rate check -> kill switch.
    3. Data: fetch + validate an option-chain snapshot (stale/missing -> skip).
    4. Exits: evaluate every open position (TP / SL / time / emergency flatten).
    5. Entries: for each enabled side (call/put) evaluate the entry rules,
       run pre-trade risk checks, then execute the combo order (3 s timeout).
    6. Reconcile internal positions with the broker every 30 s (ER-02).
    7. Record mark-to-market equity.

The engine never trades without a validated quote, never opens while the
kill switch is tripped, and always prefers "stop / skip" to "guess" (PR1).
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict, deque
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from spx_bot.ai_optimization.decisions import (EntryContext, PositionContext, SideCandidate,
                                               TradeDecisionEngine)
from spx_bot.ai_optimization.engine import AIEngine, NoAIEngine, build_market_context
from spx_bot.quant.analysis import analyze_trade
from spx_bot.quant.features import entry_features, model_vol_ratio, vol_ratio_estimate
from spx_bot.quant.greeks import calendar_greeks
from spx_bot.quant.learning import LearningSettings
from spx_bot.ai_optimization.offline import ParameterProvider
from spx_bot.core.clock import Clock
from spx_bot.execution.controls import ControlChannel, NullControlChannel
from spx_bot.performance.analyzer import DefaultPerformanceAnalyzer, PerformanceAnalyzer
from spx_bot.core.config import AppConfig, StrategyParams, parse_hhmm
from spx_bot.data_input.base import DataUnavailableError, MarketDataProvider
from spx_bot.data_input.validation import validate_snapshot, validate_spread_quotes
from spx_bot.core.market_calendar import add_trading_days, is_trading_day, session_close, session_open
from spx_bot.core.models import (ChainSnapshot, ComboOrder, OrderAction, Position, Right,
                      SPX_MULTIPLIER)
from spx_bot.core.pricing import intrinsic
from spx_bot.performance.recording import TradeRecorder, to_jsonable
from spx_bot.execution.broker import Broker, BrokerError
from spx_bot.execution.order_manager import (OrderManager, OrderStateUnknown, SlotState,
                            StateMachine, TradeSlot)
from spx_bot.safety import (ErrorRateMonitor, KillSwitch, ParameterSafetyValidator, RateLimiter,
                   RiskManager, assert_paper_account, assert_paper_environment)
from spx_bot.execution.strategy import CalendarSpreadStrategy, ExitDecision

log = logging.getLogger("spx_bot")
# plain-language explanation of exits not decided by the decision engine
EXIT_TEXT = {
    "TIME_EXIT": "forced exit before the short option's 4 PM cash settlement (mandatory)",
    "HARD_STOP_LOSS": "Safety hard stop-loss reached (mandatory limit, cannot be disabled by the AI)",
    "EMERGENCY_FLATTEN": "kill switch: all positions closed",
    "MANUAL_EXIT": "closed manually by the operator",
    "EXPIRY_SETTLEMENT": "short leg reached its 4 PM cash settlement (fallback)",
    "TAKE_PROFIT": "fixed rule: value reached the take-profit level",
    "STOP_LOSS": "fixed rule: value fell to the stop-loss level",
    "STRIKE_BREACH": "fixed rule: SPX moved too far from the strike",
    "EXPIRED_WHILE_OFFLINE": "short leg expired while the bot was offline; closed at its last recorded value",
}
WARN, CRIT, DEBUG = logging.WARNING, logging.CRITICAL, logging.DEBUG
# events also saved to the database safety log (plus anything at WARNING or above)
SAFETY_EVENT_KINDS = {"SAFETY_CHECK", "SAFETY_APPROVED", "RISK_REJECTED", "KILL_SWITCH", "HALTED", "MANUAL_COMMAND",
                      "MANUAL_REJECTED", "SAFETY_PARAMS", "RECONCILE_FAILED", "ORDER_STATE_UNKNOWN", "SETTLEMENT",
                      "EXIT_BLOCKED", "POSITION_RESTORED", "POSITION_LEFT_OPEN", "ACCOUNT"}


class TradingEngine:
    def __init__(self, cfg: AppConfig, data: MarketDataProvider, broker: Broker,
                 params_provider: ParameterProvider, recorder: TradeRecorder, clock: Clock,
                 ai_engine: Optional[AIEngine] = None, controls: Optional[ControlChannel] = None,
                 performance: Optional[PerformanceAnalyzer] = None):
        self.cfg, self.L = cfg, cfg.risk
        self.data, self.broker = data, broker
        self.params_provider = params_provider
        self.rec, self.clock = recorder, clock
        self.ai = ai_engine or NoAIEngine()
        self.controls = controls or NullControlChannel()
        self.perf = performance or DefaultPerformanceAnalyzer()
        self.param_guard = ParameterSafetyValidator(cfg.param_bounds)
        self.kill = KillSwitch()
        self.errors = ErrorRateMonitor(self.L.error_rate_threshold, self.L.error_window_s,
                                       self.L.error_min_samples, self.L.max_consecutive_errors)
        self.rate = RateLimiter(self.L.max_requests_per_second)
        self.risk = RiskManager(self.L)
        self.orders = OrderManager(broker, clock, self.L.order_timeout_s, self.errors,
                                   self.rate, self._on_order_event,
                                   abort_check=lambda: self.kill.tripped or self.controls.has_kill())
        self.paused = False
        self.params_version = 0
        self._ai_due = False
        self._spot_hist: List[float] = []
        self._spot_min: List[float] = []         # SPX once per minute since the open (realized volatility)
        self._spot_min_last: Optional[int] = None
        self._equity_hist: List[float] = []
        self._last_snap: Optional[ChainSnapshot] = None
        self.last_checks: Dict[str, Dict] = {}
        self.last_ai: Optional[Dict] = None
        self.stop_requested = False
        self.always_fetch_market = False   # API sessions: refresh market data every loop (Market Data page)
        self.operator_locked: Dict = {}     # parameters set manually -> the AI may not change them
        self.slots: Dict[Right, TradeSlot] = {}
        self.closed: List[Position] = []
        self.realized_by_day: Dict[date, float] = defaultdict(float)
        self.params: Optional[StrategyParams] = None
        self.params_meta: Dict = {}
        self.strategy: Optional[CalendarSpreadStrategy] = None
        self.state = "INITIALIZED"
        self.account: Dict = {}
        self.stats: Counter = Counter()
        self._day: Optional[date] = None
        self._connected = False
        self._disc_since: Optional[datetime] = None
        self._next_reconnect: Optional[datetime] = None
        self._reconnect_attempts = 0
        self._last_reconcile: Optional[datetime] = None
        self._last_monitor: Dict[str, datetime] = {}
        self._last_data_issue = ""
        self._pos_seq = 0
        # persistent paper account (spx_bot.persistence.AccountStore); None = files only (backtests, tests)
        self.store = None
        self.session_label = ""
        # autonomous decisions (AI Optimization Module): see spx_bot/ai_optimization/decisions.py
        self.decider: Optional[TradeDecisionEngine] = None
        self.last_decision: Optional[Dict] = None
        self.decision_log: deque = deque(maxlen=300)
        self._decision_last: Dict = {}
        self._next_ai_eval: Optional[datetime] = None
        self._ai_cooldown_until: Optional[datetime] = None
        self._exit_advice: Dict[str, Dict] = {}
        self._hold_cache: Dict[str, tuple] = {}
        self._activity_note = ""
        # learning dataset: opportunities (features + recorded price paths), see spx_bot/quant
        self.learning = LearningSettings.from_dict(getattr(cfg, "learning", None))
        self.opportunities: List[Dict] = []
        self._opps_open: List[Dict] = []
        self._next_opp_time: Optional[datetime] = None
        # live chart (every loop) and its 5-second thinned copy saved to the database
        self.chart_rows: deque = deque(maxlen=40000)
        self._chart_seq = 0
        self._tick_buf: List[Dict] = []              # every update, saved to the database in ~1-minute blocks
        self._cash_est: Optional[float] = None       # account cash, kept in step with fills (resynced each minute)
        self._restored = False
        self._store_failed = False

    # ================================================================ events
    def _event(self, kind: str, msg: str, level: int = logging.INFO, **data) -> None:
        now = self.clock.now()
        self.rec.event(kind, msg, now, level, **data)
        if self.store is not None and (kind in SAFETY_EVENT_KINDS or level >= WARN):
            try:
                self.store.safety_event(now, kind, logging.getLevelName(level), msg, data)
            except Exception as exc:  # noqa: BLE001 - logging must never recurse into _halt
                log.error(f"[database] could not save safety event {kind}: {exc}")

    # ================================================================ persistent account
    def _persist(self, what: str, method: str, *args, **kw):
        """Call AccountStore.<method>. A failed write HALTS trading (kill switch): the bot must
        never keep trading while its account records are out of date."""
        if self.store is None:
            return None
        try:
            try:
                return getattr(self.store, method)(*args, **kw)
            except Exception as first:  # noqa: BLE001
                if type(first).__name__ != "StaleDataError":
                    raise
                return getattr(self.store, method)(*args, **kw)     # someone else updated the account: retry once
        except Exception as exc:  # noqa: BLE001
            log.exception(f"[database] {what} failed")
            if not self._store_failed:
                self._store_failed = True
                self._halt(f"DATABASE WRITE FAILED ({what}): {type(exc).__name__}: {exc}")
            return None

    def _buying_power_check(self, limit: float, qty: int) -> Dict:
        need = (limit or 0.0) * SPX_MULTIPLIER * qty + 2 * qty * self.L.fee_per_contract
        try:
            bp = self.store.buying_power()
        except Exception as exc:  # noqa: BLE001
            return {"check": "buying_power", "ok": False, "detail": f"account unavailable: {exc}"}
        return {"check": "buying_power", "ok": need <= bp + 1e-9,
                "detail": f"${need:,.2f} needed (debit + fees), ${bp:,.2f} available"}

    def _restore_positions(self, day: date) -> None:
        """After a restart: positions still OPEN in the database are taken over again by this session."""
        if self._restored or self.store is None:
            return
        self._restored = True
        rows = self._persist("load open positions", "open_positions") or []
        for pos in rows:
            stale = pos.spread.front_expiry < day or pos.entry_time.date() > day
            slot = self.slots.get(pos.spread.right)
            if stale or slot is None or slot.position is not None or slot.fsm.state is not SlotState.FLAT:
                why = ("its short leg expired on " + str(pos.spread.front_expiry)) if stale else "the slot is busy"
                value = pos.last_mark if pos.last_mark is not None else pos.entry_price
                self._persist("close stale position", "close_stale", pos, self.clock.now(), "EXPIRED_WHILE_OFFLINE")
                self._event("POSITION_RESTORED", f"{pos.position_id} {pos.spread.key}: {why} while the bot was "
                                                 f"offline -> closed at its last recorded value {value:.2f}", WARN)
                continue
            slot.fsm.transition(SlotState.ENTRY_PENDING, "restored from database")
            slot.fsm.transition(SlotState.OPEN, "restored from database")
            slot.position = pos
            if pos.entry_time.date() == day:
                slot.entries_today += 1
            if hasattr(self.broker, "restore_position"):
                self.broker.restore_position(pos.spread, pos.remaining_qty)
            self._event("POSITION_RESTORED", f"{pos.position_id} {pos.spread.key} x{pos.remaining_qty} @ "
                                             f"{pos.entry_price:.2f} taken over from the database (opened "
                                             f"{pos.entry_time:%Y-%m-%d %H:%M}); TP/SL/time exit apply as before")

    def _on_order_event(self, stage: str, o: ComboOrder) -> None:
        self.rec.order(stage, o, self.clock.now())
        verb = "BUY" if o.is_buy else "SELL"
        if stage == "ORDER_SUBMITTED":
            self._event(stage, f"{o.order_id} {verb} {o.spread.key} x{o.quantity} "
                               f"LMT {o.limit_price:.2f} (attempt {o.attempt + 1}, {o.reason})")
        elif stage == "ORDER_FILLED":
            self._event(stage, f"{o.order_id} filled {o.filled_qty} @ {o.avg_fill_price:.2f} "
                               f"(fees ${o.fees:.2f})")
        elif stage == "ORDER_CANCELLED":
            self._event(stage, f"{o.order_id} {o.note}")
        elif stage == "ORDER_STATE_UNKNOWN":
            self._event(stage, f"{o.order_id} final state unknown", CRIT)
        else:
            self._event(stage, f"{o.order_id or o.client_tag} {o.note}", WARN)

    def _on_fsm(self, name: str, old: SlotState, new: SlotState, reason: str) -> None:
        self._event("STATE", f"{name}: {old.value} -> {new.value} {('(' + reason + ')') if reason else ''}", DEBUG)

    # ================================================================ lifecycle
    def start(self) -> None:
        assert_paper_environment(self.cfg.env, self.cfg.run.broker)
        self._event("SAFETY_CHECK", f"paper-only configuration verified "
                                    f"(TRADING_MODE={self.cfg.env.trading_mode}, broker={self.cfg.run.broker})")
        self.data.connect()
        self._connected = True
        self.broker.connect()
        self.account = self.broker.account_info()
        assert_paper_account(self.account)
        self._event("STARTUP", f"data source = {self.data.source.value} | account {self.account['account_id']} "
                               f"is PAPER | {self.account.get('broker', '')}")
        self._reconcile(self.clock.now())
        if self.store is not None:
            self._persist("start session", "start_session", self.data.source.value, self.session_label,
                          str(self.rec.dir), self.cfg.run.start)
            if self.decider is not None and hasattr(self.decider, "load_model"):
                model = self._persist("load model", "active_model")
                if model:
                    self.decider.load_model(model)
                    self._event("MODEL", f"learned policy v{model['version']} loaded "
                                         f"({self.decider.describe()['policy_key']}), accepted {model['created_at']:%Y-%m-%d %H:%M}")
                else:
                    self._event("MODEL", "no learned policy accepted yet: default policy v0")
            acct = self._persist("read account", "snapshot") or {}
            if acct.get("cash") is not None:
                self._cash_est = float(acct["cash"])
            if acct.get("equity"):
                self.perf.capital = float(acct["equity"])     # session metrics on the real account size
            self._event("ACCOUNT", f"paper account '{acct.get('name')}' (#{acct.get('account_id')}): equity "
                                   f"${acct.get('equity', 0):,.2f}, cash ${acct.get('cash', 0):,.2f}, buying power "
                                   f"${acct.get('buying_power', 0):,.2f}")
        self.state = "RUNNING"

    def shutdown(self) -> None:
        for fn in (self.data.disconnect, self.broker.disconnect):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        if self.state not in ("FINISHED", "HALTED", "STOPPED_BY_USER"):
            self.state = "STOPPED"
        if self.store is not None and self.store.session_id is not None:
            snap = self._last_snap
            self._persist("final equity", "on_tick", self.clock.now(), self._open_positions(),
                          snap.underlying_price if snap else None, True)
            if self._tick_buf:
                buf, self._tick_buf = self._tick_buf, []
                self._persist("price history", "save_ticks", buf, self.data.source.value)
            self._persist("end session", "end_session", self.state)

    def run(self, days: List[date]) -> Dict:
        for d in days:
            if self.stop_requested:
                break
            if self.kill.tripped and not self._open_positions():
                self._event("SESSION_SKIPPED", f"{d}: kill switch active ({self.kill.reason}); "
                                               f"manual review + restart required", WARN)
                continue
            self.run_session(d)
        if not self.kill.tripped:
            self.state = "STOPPED_BY_USER" if self.stop_requested else "FINISHED"
        return self.summary()

    # ================================================================ session
    def run_session(self, day: date) -> None:
        if not is_trading_day(day):
            self._event("SESSION_SKIPPED", f"{day} is not a trading day")
            return
        self._day = day
        self.params, meta = self.params_provider.get_params(day)
        self.params_version += 1
        self.params_meta = {"source": meta.get("source"), "version": meta.get("version")}
        self.strategy = CalendarSpreadStrategy(self.params, self.L.max_stale_data_s, self.L.fee_per_contract)
        self.param_guard.new_session()
        self.operator_locked = {}
        self._ai_due, self._spot_hist = True, []
        self._spot_min, self._spot_min_last = [], None
        self._write_session_params()
        open_dt, close_dt = session_open(day), session_close(day)
        if self.clock.is_simulated:
            if self.clock.now() < open_dt:
                self.clock.set(open_dt)
        else:
            self.state = "WAITING_FOR_OPEN"
            while self.clock.now() < open_dt and not self.stop_requested:
                self.clock.sleep(min(5.0, (open_dt - self.clock.now()).total_seconds()))
        p = self.params
        self._event("SESSION_START",
                    f"{day:%a %Y-%m-%d} | mode={p.mode} TP=+{p.take_profit_pct:.0%} SL=-{p.stop_loss_pct:.0%} "
                    f"entry={p.entry_time} offset={p.strike_offset_points:g}pts "
                    f"short={p.front_dte}DTE long={p.back_dte}DTE exit={p.exit_time} | "
                    f"params: {meta.get('source')} ({meta.get('version')})")
        for side in (Right.CALL, Right.PUT):   # both slots always exist (manual entries on either side)
            if side not in self.slots:
                self.slots[side] = TradeSlot(side, StateMachine(f"{side.label}-slot", on_change=self._on_fsm))
        for slot in self.slots.values():
            if slot.fsm.state is SlotState.DONE:
                slot.fsm.transition(SlotState.FLAT, "new session")
            slot.entries_today, slot.cooldown_until, slot.last_entry_summary = 0, None, ""

        self._restore_positions(day)
        self._persist("begin day", "begin_day", day)

        if self.state == "WAITING_FOR_OPEN":
            self.state = "RUNNING"
        while self.clock.now() < close_dt and not self.stop_requested:
            self._tick(day)
            if self.kill.tripped and not self._open_positions():
                self._event("HALTED", "kill switch tripped and no open positions -> session stopped", WARN)
                break
            self.clock.sleep(self.cfg.run.loop_interval_s)
        self._end_of_session(day)

    def _tick(self, day: date) -> None:
        self._process_commands(day)                 # operator commands first (kill, pause, ...)
        self._check_connectivity()
        reason = self.errors.check(self.clock.now())
        if reason:
            self._halt(reason)
        # Only request the option chain when it is needed (CR-08: no unnecessary requests):
        # open positions to manage, inside the entry window, or first loop of the day.
        need = self.always_fetch_market or bool(self._open_positions()) or bool(self._opps_open) or \
            self.strategy.session_open_spot is None or \
            (not self.kill.tripped and self.strategy.in_entry_window(self.clock.now()))
        snap = self._fetch_snapshot(day) if (self._connected and need) else None
        if snap is not None:
            self._last_snap = snap
            self._persist("market data", "market_snapshot", snap)
            self._spot_hist.append(snap.underlying_price)
            m = int((self.clock.now() - session_open(day)).total_seconds() // 60)
            if m >= 0 and m != self._spot_min_last:
                self._spot_min.append(snap.underlying_price)
                self._spot_min_last = m
            self._track_opportunities(snap)
            if self.strategy.session_open_spot is None:
                self.strategy.session_open_spot = snap.underlying_price
        for slot in list(self.slots.values()):
            if slot.position is not None and slot.fsm.state is SlotState.OPEN:
                self._manage_position(slot, snap, day)
        if snap is not None and not self.kill.tripped and not self.paused:
            if self._ai_due and self.strategy.in_entry_window(self.clock.now()):
                self._consult_ai(day, snap, "entry window open" if not self.closed else "before re-entry")
            if self.learning.enabled:
                self._record_opportunities(snap, day)
            if self.params.decision_mode == "ai" and self.decider is not None:
                self._ai_entry_step(snap, day)
            else:
                for side in self.params.sides():
                    self._consider_entry(self.slots[side], snap, day)
        if snap is not None:
            self._chart_point(snap)
        now = self.clock.now()
        if self._connected and (self._last_reconcile is None or
                                (now - self._last_reconcile).total_seconds() >= self.L.reconcile_interval_s):
            self._reconcile(now)
        self._record_equity(snap)

    # ================================================================ connectivity
    def _check_connectivity(self) -> None:
        now = self.clock.now()
        if not self._connected:
            if self._disc_since and (now - self._disc_since).total_seconds() > self.L.max_disconnect_s:
                self._halt(f"disconnected for more than {self.L.max_disconnect_s:.0f}s")
            if self._next_reconnect is None or now >= self._next_reconnect:
                self.rate.acquire(self.clock)
                try:
                    self.data.connect()
                except ConnectionError as exc:
                    self.errors.record(now, False)
                    self._reconnect_attempts += 1
                    backoff = min(2 ** self._reconnect_attempts, self.L.max_reconnect_backoff_s)
                    self._next_reconnect = now + timedelta(seconds=backoff)
                    self._event("RECONNECT_FAILED", f"{exc} -> next attempt in {backoff:.0f}s "
                                                    f"(bounded exponential backoff)", WARN)
                    return
                self.errors.record(now, True)
                down = (now - self._disc_since).total_seconds() if self._disc_since else 0
                self._connected, self._disc_since, self._reconnect_attempts = True, None, 0
                self._event("RECONNECTED", f"market data restored after {down:.0f}s")
            return
        self.rate.acquire(self.clock)
        try:
            latency = self.data.heartbeat()
            self.errors.record(now, True)
        except ConnectionError as exc:
            self.errors.record(now, False)
            self._connected, self._disc_since = False, now
            self._next_reconnect, self._reconnect_attempts = now + timedelta(seconds=1), 0
            self._event("DISCONNECTED", f"heartbeat failed: {exc}", WARN)
            return
        if latency > self.L.heartbeat_max_latency_ms:
            self._halt(f"heartbeat latency {latency:.0f} ms > {self.L.heartbeat_max_latency_ms:.0f} ms")

    def _halt(self, reason: str) -> None:
        if self.kill.trip(reason, self.clock.now()):
            self.state = "HALTED"
            extra = " Open positions will be flattened." if (self.L.flatten_on_halt and self._open_positions()) else ""
            self._event("KILL_SWITCH", f"{reason} -> trading HALTED, no new entries.{extra}", CRIT)

    # ================================================================ data
    def _fetch_snapshot(self, day: date) -> Optional[ChainSnapshot]:
        front, back = self.strategy.expiries_for(day)
        expiries, strikes = {front, back}, set()
        if self.params.decision_mode == "ai":       # the bot also considers a one-day-longer long leg
            expiries.add(add_trading_days(day, self.params.back_dte + 1))
        for pos in self._open_positions():
            expiries.update({pos.spread.front_expiry, pos.spread.back_expiry})
            strikes.add(pos.spread.strike)
        for o in self._opps_open:
            expiries.update({o["spread"].front_expiry, o["spread"].back_expiry})
            strikes.add(o["spread"].strike)
        width = self.cfg.run.snapshot_width_points + self.params.strike_offset_points
        self.rate.acquire(self.clock)
        now = self.clock.now()
        try:
            snap = self.data.get_chain_snapshot(sorted(expiries), strikes=sorted(strikes), width_points=width)
            self.errors.record(now, True)
        except ConnectionError as exc:
            self.errors.record(now, False)
            if self._connected:
                self._connected, self._disc_since = False, now
                self._next_reconnect = now + timedelta(seconds=1)
                self._event("DISCONNECTED", f"snapshot request failed: {exc}", WARN)
            return None
        except DataUnavailableError as exc:
            self._data_issue(f"data unavailable: {exc}")
            return None
        res = validate_snapshot(snap, self.clock.now(), self.L.max_stale_data_s)
        if not res.ok:
            self._data_issue("snapshot REJECTED: " + "; ".join(res.issues))
            return None
        if self._last_data_issue:
            self._event("DATA_OK", "valid market data again")
            self._last_data_issue = ""
        return snap

    def _data_issue(self, msg: str) -> None:
        self.stats["data_rejections"] += 1
        if msg != self._last_data_issue:
            self._event("DATA_REJECTED", msg + " -> no trading decisions this loop", WARN)
            self._last_data_issue = msg

    # ================================================================ entries
    def _consider_entry(self, slot: TradeSlot, snap: ChainSnapshot, day: date, manual: bool = False) -> bool:
        """Automatic entry (rules + window) or manual entry (operator; skips the time
        window / daily entry count but NOT the strategy data checks or safety checks)."""
        p, now = self.params, self.clock.now()
        if slot.fsm.state is SlotState.DONE and slot.position is None \
                and (manual or slot.entries_today < p.max_entries_per_day_per_side):
            slot.fsm.transition(SlotState.FLAT, "manual entry" if manual else "re-entry allowed")
        if slot.fsm.state is not SlotState.FLAT:
            if manual:
                self._event("MANUAL_REJECTED", f"{slot.side.label}: a {slot.side.label} position is already "
                                               f"open/working ({slot.fsm.state.value})", WARN)
            return False
        if not manual:
            if slot.entries_today >= p.max_entries_per_day_per_side:
                return False
            if slot.cooldown_until and now < slot.cooldown_until:
                return False
            if not self.strategy.in_entry_window(now):
                return False
        if (now - snap.timestamp).total_seconds() > 1.0:     # time moved on (orders this loop)
            snap = self._fetch_snapshot(day)
            if snap is None:
                return False
        dec = self.strategy.evaluate_entry(slot.side, snap, now, manual=manual)
        self.rec.decision("ENTRY_EVAL", dict(dec.to_dict(), manual=manual))
        key = "ENTER" if dec.enter else ",".join(k for k, ok in dec.checks.items() if not ok)
        if manual or key != slot.last_entry_summary:
            self._event("ENTRY_EVAL", f"{slot.side.label}{' (MANUAL)' if manual else ''}: {dec.summary()}",
                        logging.INFO if dec.enter or not manual else WARN)
            slot.last_entry_summary = key
        if not dec.enter:
            self._record_checks(slot.side, "strategy", [{"check": k, "ok": v, "detail": ""}
                                                        for k, v in dec.checks.items()], dec.reasons, manual)
            return False

        return self._execute_entry(slot, snap, dec, day, manual)

    def _execute_entry(self, slot: TradeSlot, snap: ChainSnapshot, dec, day: date, manual: bool = False,
                       quantity: Optional[int] = None, plan=None) -> bool:
        """Safety checks + paper order for an entry decided by the fixed rules, the operator or the AI
        decision engine. The Safety module has the final word: any failed check means no order."""
        p = self.params
        qty = int(quantity or p.quantity)
        ai = plan is not None
        sq, spot = dec.quote, snap.underlying_price
        self._event("CONTRACT_SELECTED",
                    f"{slot.side.label.upper()} calendar @ strike {dec.spread.strike:g} "
                    f"({dec.spread.strike - spot:+.1f} pts vs SPX {spot:.2f}) | "
                    f"SELL {dec.spread.short_leg.key} {sq.short_quote.bid:.2f}/{sq.short_quote.ask:.2f} | "
                    f"BUY {dec.spread.long_leg.key} {sq.long_quote.bid:.2f}/{sq.long_quote.ask:.2f} | "
                    f"debit mid {sq.mid:.2f}, natural {sq.natural_debit:.2f}")

        for attempt in range(p.max_entry_attempts):
            if attempt > 0:
                snap = self._fetch_snapshot(day)
                if snap is None:
                    break
                new = self.strategy.evaluate_entry(slot.side, snap, self.clock.now(), manual=manual, with_model=not ai)
                if not new.enter or (ai and new.spread != dec.spread):
                    self._event("ENTRY_EVAL", f"{slot.side.label}: conditions changed: {new.summary()}")
                    break
                if ai:
                    new.model = dec.model
                    new.features = dict(new.features, **{k: v for k, v in dec.features.items()
                                                         if k.startswith(("model_", "ai_"))})
                dec = new
            limit = self.strategy.entry_limit_price(dec.quote, attempt)
            self._kill_pending()              # a kill pressed a moment ago must block this order
            checks = self.risk.pre_trade_checks(
                spread=dec.spread, quantity=qty, limit_price=limit,
                open_positions=self._open_positions(), day_pnl=self._day_pnl(day),
                kill_switch=self.kill, paused=self.paused, manual=manual)
            if self.store is not None:
                checks.append(self._buying_power_check(limit, qty))
                checks.append(self._exposure_check(limit, qty))
            strat_checks = [{"check": k, "ok": v, "detail": "strategy rule"} for k, v in dec.checks.items()]
            fails = [c for c in checks if not c["ok"]]
            self._record_checks(slot.side, dec.spread.key, strat_checks + checks,
                                [f"{c['check']}: {c['detail']}" for c in fails], manual)
            if fails:
                self._event("RISK_REJECTED", f"{dec.spread.key}: " +
                            "; ".join(f"{c['check']} ({c['detail']})" for c in fails), WARN)
                slot.cooldown_until = self.clock.now() + timedelta(seconds=self.L.entry_cooldown_s)
                return False
            self._event("SAFETY_APPROVED", f"{dec.spread.key}: all {len(checks)} pre-trade safety checks passed "
                                           f"(${limit * SPX_MULTIPLIER * qty:,.0f} at risk)")
            order = ComboOrder(client_tag=self.orders.new_tag(slot.side, "OPEN"), spread=dec.spread,
                               action=OrderAction.OPEN, quantity=qty, limit_price=limit,
                               created_at=self.clock.now(),
                               reason="MANUAL_ENTRY" if manual else ("AI_ENTRY" if ai else "ENTRY"),
                               attempt=attempt)
            slot.fsm.transition(SlotState.ENTRY_PENDING, order.client_tag)
            try:
                final = self.orders.execute(order)
            except OrderStateUnknown as exc:
                self._halt(str(exc))
                return False
            if final.filled_qty > 0:
                if ai:
                    why = "; ".join(plan.reasons)
                elif manual:
                    why = "manual entry by the operator (strategy and safety checks passed)"
                else:
                    why = f"fixed rules: {dec.summary()}"
                self._open_position(slot, final, dec, plan=plan, entry_reason=why)
                return True
            slot.fsm.transition(SlotState.FLAT, "entry not filled")
            if self._kill_pending() or self.kill.tripped:
                return False
        slot.cooldown_until = self.clock.now() + timedelta(seconds=self.L.entry_cooldown_s)
        self._event("ENTRY_ABANDONED", f"{slot.side.label}: not filled after {p.max_entry_attempts} "
                                       f"attempt(s); retry after {self.L.entry_cooldown_s:.0f}s cooldown")
        return False

    def _open_position(self, slot: TradeSlot, order: ComboOrder, dec, plan=None, entry_reason: str = "") -> None:
        p = self.params
        if plan is not None:
            # the decision engine's exit plan is stored with the position (no fixed $ take-profit);
            # the stop can never be looser than the Safety hard stop
            p = p.with_updates(take_profit_pct=plan.take_profit_pct, take_profit_usd=0.0,
                               stop_loss_pct=min(plan.stop_loss_pct, self.L.max_loss_pct_per_trade))
        if p.use_model and p.optimize_exits and getattr(dec, "model", None) is not None:
            # the math model chose this trade's exits; they are stored with the position
            p = p.with_updates(take_profit_pct=dec.model.take_profit_pct, stop_loss_pct=dec.model.stop_loss_pct)
        self._pos_seq += 1
        pid = f"T{self._day:%Y%m%d}-{self._pos_seq:03d}"
        if self.store is not None:
            pid = self._persist("position id", "next_position_id", self._day) or pid
        pos = Position(position_id=pid, spread=order.spread,
                       quantity=order.filled_qty, entry_price=order.avg_fill_price,
                       entry_time=order.closed_at or self.clock.now(), entry_fees=order.fees,
                       data_source=self.data.source, params_snapshot=p.to_dict(),
                       params_meta=dict(self.params_meta), entry_features=dec.features)
        pos.entry_reason = entry_reason
        if plan is not None:
            pos.decision = plan.to_dict()
            pos.params_snapshot["ai_vol_ratio"] = plan.expected.get("vol_ratio", 1.0)
            pos.params_snapshot["ai_trailing"] = bool(plan.expected.get("trailing", True))
        elif p.decision_mode == "ai" and self.decider is not None:
            pos.params_snapshot["take_profit_usd"] = 0.0          # manual entry in AI mode: AI manages the exit
        pos.update_mark(dec.quote.mid)
        self.rec.mark(pos.entry_time, pos.position_id, dec.features.get("spot"), pos.entry_price,
                      0.0, note="ENTRY", force=True)
        slot.position = pos
        slot.entries_today += 1
        slot.pending_exit_reason = None
        slot.fsm.transition(SlotState.OPEN, "entry filled")
        e = pos.entry_price
        self._event("POSITION_OPENED",
                    f"{pos.position_id} {pos.spread.key} x{pos.quantity} @ {e:.2f} debit "
                    f"(${pos.max_risk_usd:,.0f} at risk) | TP at {CalendarSpreadStrategy.take_profit_level(e, pos.quantity, pos.entry_fees, p.to_dict()):.2f}"
                    f"{f' (+${p.take_profit_usd:,.0f})' if p.take_profit_usd else ''}, "
                    f"SL at {e * (1 - p.stop_loss_pct):.2f}, time exit {p.exit_time} on {pos.spread.front_expiry}"
                    + (f" | hard stop {e * (1 - self.L.max_loss_pct_per_trade):.2f}" if p.decision_mode == "ai" else "")
                    + (f" | why: {entry_reason}" if entry_reason else ""))
        if self._cash_est is not None:
            self._cash_est -= pos.entry_price * SPX_MULTIPLIER * pos.quantity + pos.entry_fees
        if self.store is not None:
            self._persist("record open", "record_open", pos)
            self._persist("market data", "market_snapshot", self._last_snap, "ENTRY", pos.position_id, True)
            self._persist("equity", "on_tick", self.clock.now(), self._open_positions(),
                          dec.features.get("spot"), True)

    # ================================================================ exits
    def _manage_position(self, slot: TradeSlot, snap: Optional[ChainSnapshot], day: date) -> None:
        pos, now = slot.position, self.clock.now()
        ai = (pos.params_snapshot or {}).get("decision_mode") == "ai" and self.decider is not None
        if ai:
            # mandatory protections are checked by the execution engine itself, BEFORE the AI is asked
            dec = self.strategy.evaluate_exit_hard(pos, snap, now, self.L.max_loss_pct_per_trade)
            if dec.reason == "HARD_STOP_LOSS":
                pos.exit_detail = (f"Safety hard stop-loss: value fell {dec.pnl_pct:.0%} (limit "
                                   f"-{self.L.max_loss_pct_per_trade:.0%}); the AI cannot override this")
        else:
            dec = self.strategy.evaluate_exit(pos, snap, now)
        if dec.mark is not None:
            pos.update_mark(dec.mark)
            self.rec.mark(now, pos.position_id, snap.underlying_price, dec.mark, dec.pnl_pct)
        if ai and not dec.exit and dec.quote is not None and not self.kill.tripped and not slot.pending_exit_reason:
            advice = self._ai_exit_advice(pos, dec, snap, now)
            if advice is not None and advice.action == "CLOSE":
                dec = ExitDecision(True, advice.code, advice.urgent, dec.mark, dec.pnl_pct, dec.quote)
                pos.exit_detail = "; ".join(advice.reasons)
        if not dec.exit and dec.quote is not None:
            if self.kill.tripped and self.L.flatten_on_halt:
                dec = ExitDecision(True, "EMERGENCY_FLATTEN", True, dec.mark, dec.pnl_pct, dec.quote)
            elif slot.pending_exit_reason:
                dec = ExitDecision(True, slot.pending_exit_reason, True, dec.mark, dec.pnl_pct, dec.quote)
        self._maybe_monitor(pos, dec, snap)
        if not dec.exit:
            return
        if dec.quote is None:
            slot.pending_exit_reason = dec.reason
            self._event("EXIT_BLOCKED", f"{pos.spread.key}: {dec.reason} required but no valid quote "
                                        f"-> retry next loop", WARN)
            return
        self._exit_position(slot, dec, day)

    def _maybe_monitor(self, pos: Position, dec: ExitDecision, snap: Optional[ChainSnapshot]) -> None:
        now = self.clock.now()
        last = self._last_monitor.get(pos.position_id)
        if dec.mark is None or (last and (now - last).total_seconds() < self.cfg.run.monitor_log_every_s):
            return
        self._last_monitor[pos.position_id] = now
        ps, e = pos.params_snapshot or {}, pos.entry_price
        tp, sl = float(ps.get("take_profit_pct", 0.25)), float(ps.get("stop_loss_pct", 0.30))
        self.rec.decision("EXIT_EVAL", {"timestamp": now, "position": pos.position_id,
                                        "mark": dec.mark, "pnl_pct": dec.pnl_pct, "decision": dec.reason})
        self._event("MONITOR", f"{pos.position_id} SPX {snap.underlying_price:.2f} | mark {dec.mark:.2f} "
                               f"vs entry {e:.2f} ({dec.pnl_pct:+.1%}) | unrealized "
                               f"${pos.unrealized_pnl():,.0f} | TP {e * (1 + tp):.2f} / "
                               f"SL {e * (1 - sl):.2f} -> {dec.reason}")

    def _exit_position(self, slot: TradeSlot, dec: ExitDecision, day: date) -> None:
        pos, p = slot.position, self.params
        slot.fsm.transition(SlotState.EXIT_PENDING, dec.reason)
        self._event("EXIT_SIGNAL", f"{pos.position_id} {dec.reason}: mark {dec.mark:.2f} vs entry "
                                   f"{pos.entry_price:.2f} ({dec.pnl_pct:+.1%})",
                    WARN if dec.urgent else logging.INFO)
        sq = dec.quote
        for attempt in range(p.max_exit_attempts):
            if attempt > 0:
                snap = self._fetch_snapshot(day)
                ok = snap is not None and not validate_spread_quotes(pos.spread, snap, self.clock.now(),
                                                                     self.L.max_stale_data_s)
                sq = pos.spread.quote(snap) if ok else None
                if sq is None:
                    break
            price = self.strategy.exit_limit_price(sq, attempt, dec.urgent)
            order = ComboOrder(client_tag=self.orders.new_tag(pos.spread.right, "CLOSE"), spread=pos.spread,
                               action=OrderAction.CLOSE, quantity=pos.remaining_qty, limit_price=price,
                               created_at=self.clock.now(), reason=dec.reason, attempt=attempt)
            try:
                final = self.orders.execute(order)
            except OrderStateUnknown as exc:
                self._halt(str(exc))
                return
            if final.filled_qty > 0:
                pos.record_exit_fill(final.avg_fill_price, final.filled_qty, final.fees,
                                     self.clock.now(), dec.reason)
            if not pos.is_open:
                break
        if pos.is_open:
            slot.fsm.transition(SlotState.OPEN, "exit not filled")
            if dec.urgent:
                slot.pending_exit_reason = dec.reason
            self._event("EXIT_RETRY", f"{pos.position_id} exit not filled; will retry next loop", WARN)
            return
        self._close_out(slot, pos)

    def _close_out(self, slot: TradeSlot, pos: Position) -> None:
        try:
            snap, now = self._last_snap, self.clock.now()
            sq = pos.spread.quote(snap) if snap is not None else None
            if sq is not None:
                spot = snap.underlying_price
                pos.exit_features = {"time": now, "spot": spot, "mid": sq.mid, "width": sq.width,
                                     "front_iv": self.strategy.leg_iv(sq.short_quote, spot, now),
                                     "back_iv": self.strategy.leg_iv(sq.long_quote, spot, now)}
                a = analyze_trade(pos)
                if a:
                    pos.exit_features["analysis"] = a
                    self._event("TRADE_ANALYSIS", f"{pos.position_id}: {a['summary']} | attribution "
                                + ", ".join(f"{k} {v:+,.0f}" for k, v in a["attribution"].items()))
        except Exception as exc:  # noqa: BLE001 - analysis must never block a close
            log.warning(f"trade analysis failed for {pos.position_id}: {exc}")
        if not pos.exit_detail:
            pos.exit_detail = EXIT_TEXT.get(pos.exit_reason or "", pos.exit_reason or "")
        if (pos.params_snapshot or {}).get("decision_mode") == "ai":
            if not str(pos.exit_reason).startswith("AI_"):
                self._log_decision("EXIT", "CLOSE", pos.exit_reason or "", f"CLOSE: {pos.exit_detail}",
                                   [pos.exit_detail], side=pos.spread.right.label, position_ref=pos.position_id,
                                   engine="execution / safety")
            self._ai_cooldown_until = self.clock.now() + timedelta(minutes=self.params.ai_reentry_cooldown_min)
            self._next_ai_eval = None
        self._exit_advice.pop(pos.position_id, None)
        self._hold_cache.pop(pos.position_id, None)
        slot.fsm.transition(SlotState.DONE, pos.exit_reason or "")
        row = self.rec.trade(pos)
        self.rec.mark(pos.exit_time, pos.position_id, None, pos.exit_price,
                      (pos.exit_price - pos.entry_price) / pos.entry_price, note="EXIT", force=True)
        self.realized_by_day[pos.exit_time.date()] += pos.realized_pnl()
        if self._cash_est is not None:
            self._cash_est += pos.exit_value_sum * SPX_MULTIPLIER - pos.exit_fees
        self.closed.append(pos)
        slot.position, slot.pending_exit_reason = None, None
        if self.store is not None:
            self._persist("record close", "record_close", pos)
            self._persist("market data", "market_snapshot", self._last_snap, "EXIT", pos.position_id, True)
            self._persist("equity", "on_tick", self.clock.now(), self._open_positions(),
                          self._last_snap.underlying_price if self._last_snap else None, True)
        self._ai_due = True                 # let the AI re-assess before any re-entry
        self._event("POSITION_CLOSED",
                    f"{pos.position_id} {pos.exit_reason} ({pos.exit_detail}) | entry {pos.entry_price:.2f} -> exit "
                    f"{pos.exit_price:.2f} | P&L ${row['pnl_usd']:,.2f} "
                    f"({row['return_on_risk']:+.1%} on risk) | held {row['holding_minutes']} min")

    # ================================================================ end of day
    def _end_of_session(self, day: date) -> None:
        day_over = self.clock.now() >= session_close(day)
        for slot in self.slots.values():
            pos = slot.position
            if pos is None or not pos.is_open:
                continue
            if self.store is not None and not day_over:
                self._event("POSITION_LEFT_OPEN", f"{pos.position_id} left open (session stopped before the "
                                                  f"close); it stays in the account and the next session takes "
                                                  f"it over", WARN)
                continue
            if pos.spread.front_expiry <= day:
                self._settle(slot, pos, day)
            else:
                self._event("POSITION_CARRIED", f"{pos.position_id} held overnight "
                                                f"(short leg expires {pos.spread.front_expiry})")
        realized = self.realized_by_day.get(day, 0.0)
        n = sum(1 for c in self.closed if c.exit_time and c.exit_time.date() == day)
        self._record_equity(None, force=True)
        self._flush_opportunities()
        summary = self._persist("end of day", "end_day", day, day_over)
        self._event("SESSION_END", f"{day}: {n} trade(s) closed, realized P&L ${realized:,.2f}")
        if summary:
            self._event("DAILY_SUMMARY",
                        f"{day} ({'final' if day_over else 'partial, session stopped early'}): equity "
                        f"${summary['starting_equity']:,.2f} -> ${summary['ending_equity']:,.2f} "
                        f"({summary['daily_pnl']:+,.2f}, {summary['daily_return']:+.2%}) | "
                        f"{summary['trades_closed']} closed, {summary['winning_trades']} won / "
                        f"{summary['losing_trades']} lost")

    def _settle(self, slot: TradeSlot, pos: Position, day: date) -> None:
        """Fallback only: the short leg reached 4 PM cash settlement because
        it could not be closed (e.g. data outage). Short leg pays intrinsic
        value at the settlement price; the long leg is valued at its mid."""
        price = pos.last_mark if pos.last_mark is not None else 0.0
        try:
            snap = self.data.get_chain_snapshot([pos.spread.back_expiry], strikes=[pos.spread.strike],
                                                width_points=0, rights=(pos.spread.right,))
            back = snap.quotes.get(pos.spread.long_leg.key)
            if back is not None and back.mid is not None:
                price = back.mid - intrinsic(snap.underlying_price, pos.spread.strike, pos.spread.right)
        except Exception as exc:  # noqa: BLE001
            self._event("SETTLEMENT", f"settlement price unavailable ({exc}); using last mark", WARN)
        if not hasattr(self.broker, "settle_position"):
            self._event("SETTLEMENT", f"{pos.position_id} short leg expired -- MANUAL INTERVENTION REQUIRED", CRIT)
            return
        self.broker.settle_position(pos.spread, pos.remaining_qty, price)
        slot.fsm.transition(SlotState.EXIT_PENDING, "EXPIRY_SETTLEMENT")
        pos.record_exit_fill(price, pos.remaining_qty, 0.0, self.clock.now(), "EXPIRY_SETTLEMENT")
        self._event("SETTLEMENT", f"{pos.position_id} short leg cash-settled at 4 PM; long leg "
                                  f"liquidated -> {price:.2f}", WARN)
        self._close_out(slot, pos)

    # ================================================================ reconciliation
    def _reconcile(self, now: datetime) -> None:
        """ER-02: compare internal leg quantities with the broker's account state."""
        self._last_reconcile = now
        self.rate.acquire(self.clock)
        try:
            broker_pos = self.broker.positions()
            self.errors.record(now, True)
        except BrokerError as exc:
            self.errors.record(now, False)
            self._event("RECONCILE_FAILED", str(exc), WARN)
            return
        expected: Dict[str, int] = defaultdict(int)
        for pos in self._open_positions():
            expected[pos.spread.long_leg.key] += pos.remaining_qty
            expected[pos.spread.short_leg.key] -= pos.remaining_qty
        expected = {k: v for k, v in expected.items() if v}
        if expected != broker_pos:
            diff = {k: {"internal": expected.get(k, 0), "broker": broker_pos.get(k, 0)}
                    for k in set(expected) | set(broker_pos) if expected.get(k, 0) != broker_pos.get(k, 0)}
            self._halt(f"RECONCILIATION MISMATCH internal vs broker: {diff}")
        else:
            self.stats["reconciliations_ok"] += 1

    # ================================================================ operator controls
    def _kill_pending(self) -> bool:
        """Trip the kill switch at once if the operator pressed it (also used mid-order)."""
        if not self.kill.tripped and self.controls.has_kill():
            self._halt("MANUAL KILL SWITCH pressed by operator")
        return self.kill.tripped

    def _process_commands(self, day: date) -> None:
        for cmd in self.controls.poll():
            t = cmd.get("type")
            self.rec.jsonl("commands_log.jsonl", dict(cmd, received_at=self.clock.now()))
            if t == "kill":
                self._halt("MANUAL KILL SWITCH pressed by operator")
                self._event("MANUAL_COMMAND", "KILL SWITCH: new entries blocked, pending orders cancelled, "
                            + ("open positions will be closed" if self.L.flatten_on_halt else
                               "open positions left open (flatten_on_halt=false)"), CRIT)
            elif t == "pause":
                self.paused = True
                if not self.kill.tripped:
                    self.state = "PAUSED"
                self._event("MANUAL_COMMAND", "PAUSE: no new automatic entries; open positions still managed "
                                              "(TP/SL/time exit stay active)", WARN)
            elif t == "resume":
                self.paused = False
                if not self.kill.tripped:
                    self.state = "RUNNING"
                self._event("MANUAL_COMMAND", "RESUME: automatic trading re-enabled")
            elif t == "enter":
                side = Right.CALL if cmd.get("side") == "call" else Right.PUT
                self._event("MANUAL_COMMAND", f"ENTER {side.label} calendar now (safety checks still apply)")
                if self.kill.tripped:
                    self._event("MANUAL_REJECTED", "kill switch is active - no new trades", WARN)
                    continue
                snap = self._fetch_snapshot(day)
                if snap is None:
                    self._event("MANUAL_REJECTED", "no valid market data right now", WARN)
                    continue
                self._consider_entry(self.slots[side], snap, day, manual=True)
            elif t == "exit":
                which = cmd.get("side", "all")
                targets = [s for s in self.slots.values() if s.position is not None and s.position.is_open
                           and (which == "all" or s.side.label == which)]
                self._event("MANUAL_COMMAND", f"CLOSE {which}: {len(targets)} open position(s)")
                for slot in targets:
                    self._manual_exit(slot, day)
            elif t == "set_params":
                self._event("MANUAL_COMMAND", f"parameter change requested: {cmd.get('params')}")
                self._propose_params(cmd.get("params") or {}, "MANUAL (operator)")
            elif t == "ask_ai":
                snap = self._fetch_snapshot(day)
                if snap is not None:
                    self._consult_ai(day, snap, "operator request")
                else:
                    self._event("MANUAL_REJECTED", "no valid market data for the AI right now", WARN)

    def _manual_exit(self, slot: TradeSlot, day: date) -> None:
        if slot.fsm.state is not SlotState.OPEN:
            return
        snap = self._fetch_snapshot(day)
        dec = self.strategy.evaluate_exit(slot.position, snap, self.clock.now())
        if dec.quote is None:
            slot.pending_exit_reason = "MANUAL_EXIT"
            self._event("EXIT_BLOCKED", f"{slot.position.position_id}: no valid quote now; manual exit "
                                        f"will be retried every loop", WARN)
            return
        self._exit_position(slot, ExitDecision(True, "MANUAL_EXIT", True, dec.mark, dec.pnl_pct, dec.quote), day)

    # ================================================================ AI engine + parameter changes
    def _consult_ai(self, day: date, snap: ChainSnapshot, reason: str) -> None:
        self._ai_due = False
        front, back = self.strategy.expiries_for(day)
        ctx = build_market_context(snap, self.clock.now(), front, back, self.strategy.session_open_spot,
                                   self._spot_hist[-200:], self.cfg.run.loop_interval_s,
                                   minute_prices=self._spot_min)
        try:
            sug = self.ai.suggest(ctx, self.params, list(self.rec.trade_rows[-5:]))
        except Exception as exc:  # noqa: BLE001 - an AI failure must never stop trading safely
            self._event("AI_ERROR", f"{self.ai.name} failed: {exc} -> keeping current parameters", WARN)
            return
        self._event("AI_SUGGESTION",
                    f"{sug.engine} v{sug.version} ({reason}): "
                    + (", ".join(f"{k}={v}" for k, v in sug.changes.items()) or "no change")
                    + f" | IV ratio {ctx.iv_ratio}, expected move {ctx.expected_move_points} pts")
        if self.params.decision_mode == "ai" and self.decider is not None:
            # in AI mode the decision engine sets each trade's exits; the tuner only adjusts strikes / expiries
            sug.changes = {k: v for k, v in sug.changes.items()
                           if k not in ("take_profit_pct", "stop_loss_pct", "take_profit_usd")}
        val = self._propose_params(sug.changes, f"AI:{sug.engine}",
                                   ai_info={"engine": f"{sug.engine} {sug.version}", "reason": reason,
                                            "rationale": sug.rationale, "context": ctx.to_dict()})
        self.last_ai = {"time": self.clock.now(), "reason": reason, "engine": sug.engine, "version": sug.version,
                        "context": ctx.to_dict(), "changes": sug.changes, "rationale": sug.rationale,
                        "confidence": sug.confidence, "note": sug.note,
                        "validation": val.to_dict() if val else None, "params_version": self.params_version}
        self.rec.jsonl("ai_suggestions.jsonl", self.last_ai)

    def _propose_params(self, changes: Dict, source: str, ai_info: Optional[Dict] = None):
        val = self._propose_params_checked(changes, source)
        if self.store is not None and val is not None:
            info = ai_info or {}
            self._persist("ai decision", "ai_decision", self.clock.now(), source, val.to_dict(),
                          dict(val.proposed or changes or {}), engine=info.get("engine", ""),
                          reason=info.get("reason", "operator change" if source.startswith("MANUAL") else ""),
                          rationale=info.get("rationale"), context=info.get("context"),
                          params_version=self.params_version)
        return val

    def _propose_params_checked(self, changes: Dict, source: str):
        """Every parameter change (AI or operator) goes through the safety validator.
        Values set by the operator are locked for the AI for the rest of the session
        (a human override always takes priority over the AI)."""
        manual = source.startswith("MANUAL")
        locked = {k: v for k, v in (changes or {}).items() if not manual and k in self.operator_locked}
        changes = {k: v for k, v in (changes or {}).items() if k not in locked}
        val = self.param_guard.validate(self.params, changes, source, now=self.clock.now())
        for k, v in locked.items():
            val.checks.insert(0, {"param": k, "check": "operator_override", "status": "FAIL",
                                  "detail": "set manually by the operator - AI may not change it this session"})
            val.rejected[k] = v
            val.proposed[k] = v
        if manual and val.approved:
            self.operator_locked.update(val.applied)
        self.rec.jsonl("safety_checks.jsonl", {"time": self.clock.now(), "kind": "PARAMETER_CHANGE",
                                               **val.to_dict()})
        self.last_checks["parameters"] = {"time": self.clock.now(), "kind": "PARAMETER_CHANGE", **val.to_dict()}
        clipped = [c for c in val.checks if c["status"] == "CLIPPED"]
        failed = [c for c in val.checks if c["status"] == "FAIL"]
        if not val.approved:
            self._event("SAFETY_PARAMS", f"{source} change REJECTED: " +
                        "; ".join(f"{c['param']} {c['check']}: {c['detail']}" for c in failed), WARN)
            return val
        if val.applied:
            old = self.params.to_dict()
            self._apply_params(val.new_params, source)
            def f(x):
                return f"{x:g}" if isinstance(x, float) else str(x)
            diff = ", ".join(f"{k} {f(old.get(k))} -> {f(v)}" for k, v in val.applied.items())
            extra = (" | adjusted: " + "; ".join(f"{c['param']} {c['detail']}" for c in clipped)) if clipped else ""
            extra += (" | refused: " + "; ".join(f"{c['param']}: {c['detail']}" for c in failed)) if failed else ""
            self._event("PARAMS_APPLIED", f"v{self.params_version} from {source}: {diff}{extra} "
                                          f"(new trades only)")
        elif changes:
            self._event("SAFETY_PARAMS", f"{source}: no effective change after safety checks"
                        + ("; refused: " + "; ".join(f"{c['param']}: {c['detail']}" for c in failed) if failed else ""))
        return val

    def _apply_params(self, new: StrategyParams, source: str) -> None:
        open_spot = self.strategy.session_open_spot if self.strategy else None
        self.params = new
        self.params_version += 1
        self.params_meta = {"source": source, "version": f"v{self.params_version}"}
        self.strategy = CalendarSpreadStrategy(new, self.L.max_stale_data_s, self.L.fee_per_contract)
        self.strategy.session_open_spot = open_spot
        self._write_session_params()

    def _record_checks(self, side: Right, target: str, checks: List[Dict], failures: List[str], manual: bool) -> None:
        rec = {"time": self.clock.now(), "kind": "PRE_TRADE", "side": side.label, "target": target,
               "manual": manual, "approved": not failures, "checks": checks, "failures": failures}
        prev = self.last_checks.get(side.label)
        # avoid flooding the log with identical "not yet" evaluations every loop
        if prev is None or prev.get("failures") != failures or prev.get("target") != target or not failures:
            self.rec.jsonl("safety_checks.jsonl", rec)
        self.last_checks[side.label] = rec

    # ================================================================ autonomous decisions
    # ---------------------------------------------------------------- live chart
    def _chart_point(self, snap: ChainSnapshot) -> None:
        """One recorded update: SPX, each open calendar's value (mid, sell-now and buy-now prices),
        account equity and unrealized P&L. Kept in memory for the live chart and saved in full."""
        now = self.clock.now()
        opens = self._open_positions()
        marks, bids, asks = {}, {}, {}
        for p in opens:
            if p.last_mark is not None:
                marks[p.position_id] = round(p.last_mark, 4)
            q = p.spread.quote(snap)
            if q is not None:
                bids[p.position_id], asks[p.position_id] = q.natural_credit, q.natural_debit
        upnl = round(sum(p.unrealized_pnl() for p in opens), 2)
        equity = None
        if self._cash_est is not None:
            equity = round(self._cash_est + sum((p.last_mark or p.entry_price) * SPX_MULTIPLIER * p.remaining_qty
                                                for p in opens), 2)
        self._chart_seq += 1
        row = {"ts": now, "spot": round(snap.underlying_price, 2), "marks": marks, "equity": equity, "upnl": upnl}
        self.chart_rows.append(dict(row, seq=self._chart_seq))
        self._tick_buf.append(dict(row, bids=bids, asks=asks))

    def chart_markers(self) -> List[Dict]:
        """Entry (+) and exit (x) of every position this session, at the actual fill times and prices."""
        out = []
        for pos in list(self.closed) + self._open_positions():
            f, x = pos.entry_features or {}, pos.exit_features or {}
            base = {"position_id": pos.position_id, "side": pos.spread.right.label, "strike": pos.spread.strike,
                    "quantity": pos.quantity, "front_expiry": pos.spread.front_expiry,
                    "back_expiry": pos.spread.back_expiry}
            out.append(dict(base, type="entry", ts=pos.entry_time, spot=f.get("spot"), price=pos.entry_price,
                            reason=pos.entry_reason))
            if not pos.is_open and pos.exit_time is not None:
                out.append(dict(base, type="exit", ts=pos.exit_time, spot=x.get("spot"), price=pos.exit_price,
                                pnl=round(pos.realized_pnl(), 2), reason=pos.exit_reason, detail=pos.exit_detail))
        return out

    # ---------------------------------------------------------------- learning dataset
    def _record_opportunities(self, snap: ChainSnapshot, day: date) -> None:
        """Every few minutes: each side's best calendar with its features (known now). Its price is then
        followed until the forced exit, whether or not the bot trades it (unbiased research data)."""
        now = self.clock.now()
        if not self.strategy.in_entry_window(now):
            return
        if self._next_opp_time is not None and now < self._next_opp_time:
            return
        self._next_opp_time = now + timedelta(minutes=self.learning.opportunity_every_min)
        if (now - snap.timestamp).total_seconds() > 1.0:
            return
        ctx, decs, _ = self._entry_context(snap, day)
        for side, c in ctx.candidates.items():
            d = decs[side]
            if not c.tradable or c.evaluate is None or d.quote is None:
                continue
            std = c.evaluate(1.0, (0.25,), (0.30,))
            vr = model_vol_ratio(ctx.realized_vol, c.front_iv) or vol_ratio_estimate(
                ctx.realized_vol, ctx.implied_vol, ctx.minutes_since_open)
            adj = c.evaluate(vr, (0.25,), (0.30,)) if (std is not None and vr != 1.0) else std
            f = entry_features(side=side, now=now, spot=ctx.spot, strike=c.strike, front_expiry=c.front_expiry,
                               back_expiry=c.back_expiry, front_iv=c.front_iv, back_iv=c.back_iv, debit=c.debit,
                               width=c.combo_width or 0.0, ret_since_open_pct=ctx.ret_since_open_pct,
                               expected_move=ctx.expected_move_points, realized_vol=ctx.realized_vol,
                               implied_vol=ctx.implied_vol, minutes_since_open=ctx.minutes_since_open,
                               minutes_to_exit=ctx.minutes_to_exit,
                               model_ev_usd=std.ev_usd if std else None, model_pop=std.pop if std else None,
                               model_ev_rv_usd=adj.ev_usd if adj else None)
            self._opps_open.append({"ts": now, "side": side, "spread": d.spread, "spread_key": d.spread.key,
                                    "features": f, "entry_mid": round(d.quote.mid, 4),
                                    "entry_width": round(d.quote.width, 4), "path": [],
                                    "exit_at": datetime.combine(d.spread.front_expiry, self.strategy.exit_time),
                                    "_next": now})

    def _track_opportunities(self, snap: ChainSnapshot) -> None:
        now = self.clock.now()
        for o in list(self._opps_open):
            if now >= o["_next"]:
                o["_next"] = now + timedelta(seconds=self.learning.path_every_s)
                if not validate_spread_quotes(o["spread"], snap, now, self.L.max_stale_data_s):
                    q = o["spread"].quote(snap)
                    if q is not None:
                        o["path"].append([round((now - o["ts"]).total_seconds() / 60, 2), round(q.mid, 4),
                                          round(q.width, 4)])
            if now >= o["exit_at"]:
                o["complete"] = bool(o["path"])
                self._opps_open.remove(o)
                self.opportunities.append(o)

    def _flush_opportunities(self) -> None:
        """End of session: opportunities followed to the forced exit are complete; others are kept but
        marked incomplete (not used for learning)."""
        now = self.clock.now()
        for o in list(self._opps_open):
            o["complete"] = bool(o["path"]) and now >= o["exit_at"] - timedelta(minutes=5)
            self._opps_open.remove(o)
            self.opportunities.append(o)
        new = [o for o in self.opportunities if not o.get("_saved")]
        if self.store is not None and new:
            rows = [{k: v for k, v in o.items() if not k.startswith("_") and k not in ("spread", "exit_at")}
                    for o in new]
            if self._persist("save opportunities", "save_opportunities", rows, self.data.source.value) is not None:
                for o in new:
                    o["_saved"] = True
                self._event("LEARNING_DATA", f"{len(new)} opportunities recorded today "
                                             f"({sum(1 for o in new if o.get('complete'))} complete) for the learning dataset")

    def _trades_today(self, day: date) -> int:
        n = sum(1 for c in self.closed if c.entry_time.date() == day)
        return n + sum(1 for p in self._open_positions() if p.entry_time.date() == day)

    def _account_now(self) -> Dict:
        if self.store is not None:
            a = self._persist("read account", "snapshot") or {}
            if a:
                return {"equity": float(a["equity"]), "buying_power": float(a["buying_power"])}
        eq = self.perf.capital + sum(self.realized_by_day.values()) + \
            sum(p.unrealized_pnl() for p in self._open_positions())
        cash = eq - sum(p.entry_price * SPX_MULTIPLIER * p.remaining_qty for p in self._open_positions())
        return {"equity": eq, "buying_power": max(0.0, cash)}

    def _exposure_check(self, limit: float, qty: int) -> Dict:
        acct = self._account_now()
        open_debit = sum(p.entry_price * SPX_MULTIPLIER * p.remaining_qty for p in self._open_positions())
        new = (limit or 0.0) * SPX_MULTIPLIER * qty
        cap = self.L.max_account_exposure_pct * acct["equity"]
        return {"check": "account_exposure", "ok": open_debit + new <= cap + 1e-9,
                "detail": f"${open_debit + new:,.0f} in open calendars after this trade, limit ${cap:,.0f} "
                          f"({self.L.max_account_exposure_pct:.0%} of equity)"}

    def _ai_entry_step(self, snap: ChainSnapshot, day: date) -> None:
        """Ask the decision engine whether to open a call calendar, a put calendar or nothing."""
        p, now = self.params, self.clock.now()
        if self._open_positions() or any(sl.fsm.state not in (SlotState.FLAT, SlotState.DONE)
                                         for sl in self.slots.values()):
            return
        if not self.strategy.in_entry_window(now):
            return
        if self._trades_today(day) >= p.ai_max_trades_per_day:
            return
        if self._ai_cooldown_until and now < self._ai_cooldown_until:
            return
        if self._next_ai_eval and now < self._next_ai_eval:
            return
        self._next_ai_eval = now + timedelta(seconds=60)
        if (now - snap.timestamp).total_seconds() > 1.0:
            snap = self._fetch_snapshot(day)
            if snap is None:
                return
        ctx, decs, mc = self._entry_context(snap, day)
        try:
            plan = self.decider.decide_entry(ctx)
        except Exception as exc:  # noqa: BLE001 - a decision-engine failure must never place an order
            self._event("AI_ERROR", f"decision engine failed: {exc} -> no trade", WARN)
            return
        self._after_entry_decision(plan, ctx, decs, mc, snap, day)

    def _entry_context(self, snap: ChainSnapshot, day: date):
        """Candidates for both sides + market context, exactly as the decision engine sees them."""
        p, now = self.params, self.clock.now()
        front, back = self.strategy.expiries_for(day)
        mc = build_market_context(snap, now, front, back, self.strategy.session_open_spot,
                                  self._spot_hist[-200:], self.cfg.run.loop_interval_s,
                                   minute_prices=self._spot_min)
        vr = vol_ratio_estimate(mc.realized_vol, mc.front_atm_iv, (now - session_open(day)).total_seconds() / 60)
        decs, cands = {}, {}
        for side in (Right.CALL, Right.PUT):
            d = self._best_strike(side, snap, now, vr, mc.realized_vol)
            decs[side.label] = d
            f = d.features or {}
            cands[side.label] = SideCandidate(
                side=side.label, tradable=d.enter, blockers=list(d.reasons),
                spread_key=d.spread.key if d.spread else None, strike=d.spread.strike if d.spread else None,
                front_expiry=str(d.spread.front_expiry) if d.spread else None,
                back_expiry=str(d.spread.back_expiry) if d.spread else None,
                debit=d.quote.mid if d.quote else None, combo_width=d.quote.width if d.quote else None,
                front_iv=f.get("front_iv"), back_iv=f.get("back_iv"), distance_points=f.get("strike_offset_actual"),
                evaluate=self.strategy.model_oracle(d, now) if d.enter else None)
        # what the bot is currently looking at (shown on the Trading page's option chain)
        self.chosen_calendars = {
            s: {"time": now, "spread": d.spread.key, "strike": d.spread.strike, "tradable": d.enter,
                "front_expiry": d.spread.front_expiry, "back_expiry": d.spread.back_expiry,
                "short_leg": d.spread.short_leg.key, "long_leg": d.spread.long_leg.key,
                "blockers": list(d.reasons)}
            for s, d in decs.items() if d.spread is not None}
        acct = self._account_now()
        exit_dt = datetime.combine(front, self.strategy.exit_time)
        ctx = EntryContext(
            timestamp=now, spot=snap.underlying_price, ret_since_open_pct=mc.ret_since_open_pct,
            expected_move_points=mc.expected_move_points, realized_vol=mc.realized_vol,
            implied_vol=mc.front_atm_iv, minutes_to_exit=(exit_dt - now).total_seconds() / 60,
            candidates=cands, equity=acct["equity"], buying_power=acct["buying_power"], open_risk_usd=0.0,
            minutes_since_open=(now - session_open(day)).total_seconds() / 60,
            trades_today=self._trades_today(day), recent_trades=list(self.rec.trade_rows[-5:]),
            limits={"max_contracts": self.L.max_contracts_per_order, "max_debit_usd": self.L.max_debit_usd_per_trade,
                    "hard_stop_pct": self.L.max_loss_pct_per_trade,
                    "max_exposure_pct": self.L.max_account_exposure_pct},
            params=p.to_dict())
        return ctx, decs, mc

    STRIKE_OFFSETS = (5.0, 15.0, 25.0, 35.0)

    def _best_strike(self, side: Right, snap: ChainSnapshot, now: datetime, vol_ratio: float,
                     realized_vol: Optional[float] = None):
        """Strike AND expiry selection by expected value: try several distances from SPX and a 1- or 2-day
        long leg, and keep the tradable calendar with the highest model expected value per $ at risk
        (after bid/ask and fees). A fixed choice is wrong on quiet days (far strikes are worth almost
        nothing) and on busy days (near strikes are hit by the move)."""
        best, best_score, fallback, seen = None, None, None, set()
        backs = (self.params.back_dte, self.params.back_dte + 1)
        combos = [(off, b) for b in backs
                  for off in sorted(set(self.STRIKE_OFFSETS) | {float(self.params.strike_offset_points)})]
        for off, b in combos:
            d = self.strategy.evaluate_entry(side, snap, now, with_model=False, offset=off, back_dte=b)
            key = (d.spread.strike, d.spread.back_expiry) if d.spread else None
            if key in seen:
                continue
            seen.add(key)
            if fallback is None:
                fallback = d
            if not d.enter or d.quote is None:
                continue
            oracle = self.strategy.model_oracle(d, now)
            vr_c = model_vol_ratio(realized_vol, (d.features or {}).get("front_iv")) or vol_ratio
            res = oracle(vr_c, (0.25,), (0.30,)) if oracle else None
            if res is None:
                continue
            score = res.ev_usd / max(d.quote.mid * SPX_MULTIPLIER, 1.0)
            if best is None or score > best_score:
                best, best_score = d, score
        return best or fallback

    def _after_entry_decision(self, plan, ctx, decs, mc, snap: ChainSnapshot, day: date) -> None:
        details = {"scores": plan.scores, "expected": plan.expected, "quantity": plan.quantity,
                   "take_profit_pct": plan.take_profit_pct, "stop_loss_pct": plan.stop_loss_pct,
                   "market": {"spot": snap.underlying_price, "ret_since_open_pct": mc.ret_since_open_pct,
                              "expected_move": mc.expected_move_points, "implied_vol": mc.front_atm_iv,
                              "realized_vol": mc.realized_vol, "minutes_to_exit": round(ctx.minutes_to_exit, 1),
                              "data_source": snap.source.value, "snapshot_time": snap.timestamp}}
        self._log_decision("ENTRY", plan.action, plan.code, plan.summary, plan.reasons, side=plan.side,
                           details=details, engine=plan.engine)
        if plan.action not in ("CALL", "PUT"):
            return
        side = Right.CALL if plan.action == "CALL" else Right.PUT
        slot = self.slots[side]
        if slot.fsm.state is SlotState.DONE and slot.position is None:
            slot.fsm.transition(SlotState.FLAT, "AI entry")
        dec = decs[side.label]
        dec.model = plan.model
        if plan.model is not None:
            m = plan.model
            dec.features.update({"model_pop": round(m.pop, 4), "model_ev_usd": round(m.ev_usd, 2),
                                 "model_tp": m.take_profit_pct, "model_sl": m.stop_loss_pct,
                                 "model_p_tp": round(m.p_take_profit, 4), "model_p_sl": round(m.p_stop_loss, 4)})
        self._execute_entry(slot, snap, dec, day, manual=False, quantity=plan.quantity, plan=plan)

    def _ai_exit_advice(self, pos: Position, dec: ExitDecision, snap: ChainSnapshot, now: datetime):
        """Ask the decision engine whether to hold or close (the model outlook is refreshed once a minute)."""
        ps = pos.params_snapshot
        pid, q = pos.position_id, pos.remaining_qty
        hard = self.L.max_loss_pct_per_trade
        tp = float(ps.get("take_profit_pct") or 0.25)
        sl = min(float(ps.get("stop_loss_pct") or 0.30), hard)
        cached = self._hold_cache.get(pid)
        if cached is None or (now - cached[0]).total_seconds() >= 60:
            hold = self.strategy.hold_outlook(pos, dec.quote, snap.underlying_price, now,
                                              float(ps.get("ai_vol_ratio") or 1.0))
            self._hold_cache[pid] = (now, hold)
        hold = self._hold_cache[pid][1]
        exit_t = parse_hhmm(ps["exit_time"]) if ps.get("exit_time") else self.strategy.exit_time
        exit_dt = datetime.combine(pos.spread.front_expiry, exit_t)
        ctx = PositionContext(
            timestamp=now, position_id=pid, side=pos.spread.right.label, strike=pos.spread.strike, quantity=q,
            entry_price=pos.entry_price, mark=dec.mark, peak_mark=max(pos.max_mark or dec.mark, dec.mark),
            pnl_usd=pos.unrealized_pnl(dec.mark), pnl_pct=dec.pnl_pct,
            exit_cost_usd=max(dec.quote.width, 0.0) / 2 * SPX_MULTIPLIER * q + 2 * q * self.L.fee_per_contract,
            minutes_held=(now - pos.entry_time).total_seconds() / 60,
            minutes_to_exit=(exit_dt - now).total_seconds() / 60, spot=snap.underlying_price,
            take_profit_pct=tp, stop_loss_pct=sl, hard_stop_pct=hard, hold=hold,
            trailing=bool(ps.get("ai_trailing", True)))
        try:
            advice = self.decider.decide_exit(ctx)
        except Exception as exc:  # noqa: BLE001 - on failure the mandatory limits still protect the position
            self._event("AI_ERROR", f"decision engine failed on {pid}: {exc} -> holding (hard stop and time "
                                    f"exit still apply)", WARN)
            return None
        # exit-plan updates are validated here: the stop can never be looser than the hard stop
        if advice.new_take_profit_pct is not None:
            new_tp = round(min(1.0, max(0.05, float(advice.new_take_profit_pct))), 4)
            if new_tp != tp:
                ps["take_profit_pct"] = new_tp
                self._event("AI_EXIT_PLAN", f"{pid}: target {tp:+.0%} -> {new_tp:+.0%} ({advice.reasons[0]})")
        if advice.new_stop_loss_pct is not None:
            new_sl = round(min(hard, max(0.05, float(advice.new_stop_loss_pct))), 4)
            if new_sl != sl:
                ps["stop_loss_pct"] = new_sl
                self._event("AI_EXIT_PLAN", f"{pid}: stop -{sl:.0%} -> -{new_sl:.0%}"
                                            + (" (limited by the hard stop)" if new_sl == hard else ""))
        greeks = None
        try:
            f_iv = self.strategy.leg_iv(dec.quote.short_quote, snap.underlying_price, now)
            b_iv = self.strategy.leg_iv(dec.quote.long_quote, snap.underlying_price, now)
            if f_iv and b_iv:
                g = calendar_greeks(snap.underlying_price, pos.spread.strike, pos.spread.right, now,
                                    pos.spread.front_expiry, pos.spread.back_expiry, f_iv, b_iv, q)
                greeks = dict(g.to_dict(2), front_iv=round(f_iv, 4), back_iv=round(b_iv, 4))
        except Exception:  # noqa: BLE001 - display only
            greeks = None
        self._exit_advice[pid] = dict(advice.to_dict(), time=now, hold=hold, mark=dec.mark, greeks=greeks,
                                      pnl_usd=round(ctx.pnl_usd, 2), pnl_pct=round(dec.pnl_pct, 4),
                                      minutes_to_exit=round(ctx.minutes_to_exit, 1), spot=snap.underlying_price,
                                      data_time=snap.timestamp, data_source=snap.source.value)
        self._log_decision("EXIT", advice.action, advice.code, advice.summary, advice.reasons,
                           side=pos.spread.right.label, position_ref=pid,
                           details={"targets": advice.targets, "hold": hold, "pnl_usd": round(ctx.pnl_usd, 2),
                                    "mark": dec.mark, "spot": snap.underlying_price}, engine=advice.engine)
        return advice

    def _log_decision(self, kind: str, action: str, code: str, summary: str, reasons: List[str], *,
                      side: Optional[str] = None, position_ref: Optional[str] = None,
                      details: Optional[Dict] = None, engine: str = "") -> None:
        """Live: always. Activity log, files and database: when the decision changes (or every 15 min)."""
        now = self.clock.now()
        rec = {"time": now, "kind": kind, "action": action, "code": code, "side": side, "position": position_ref,
               "summary": summary, "reasons": reasons, "details": details or {}, "engine": engine}
        if kind == "ENTRY":
            self.last_decision = rec
        slot_key = kind + (position_ref or "")
        key = (action, code, side)
        last = self._decision_last.get(slot_key)
        if last is not None and last[0] == key and (now - last[1]).total_seconds() < 900:
            return
        self._decision_last[slot_key] = (key, now)
        self.decision_log.append(to_jsonable(rec))
        self.rec.jsonl("trade_decisions.jsonl", rec)
        self._event("AI_DECISION", f"{kind} {summary}")
        self._persist("trade decision", "trade_decision", now, kind, action, summary, reasons, code=code,
                      side=side, position_ref=position_ref, details=details, engine=engine)

    def bot_activity(self):
        """(status, explanation) for the dashboard."""
        if self.kill.tripped:
            return "HALTED", f"kill switch: {self.kill.reason}"
        if self.state in ("FINISHED", "STOPPED", "STOPPED_BY_USER", "INITIALIZED"):
            return "STOPPED", "session not running"
        if self.state == "WAITING_FOR_OPEN":
            return "WAITING", "market closed - waiting for the open"
        if self.paused:
            return "PAUSED", "automatic trading paused by the operator"
        if self._open_positions():
            return "TRADING", "managing an open position"
        if self.params is None or self.strategy is None:
            return "WAITING", "starting"
        now = self.clock.now()
        if not self.strategy.in_entry_window(now):
            return "WAITING", "outside the entry window"
        if self.params.decision_mode == "ai" and self._day and self._trades_today(self._day) >= \
                self.params.ai_max_trades_per_day:
            return "WAITING", f"daily limit of {self.params.ai_max_trades_per_day} trades reached"
        if self._ai_cooldown_until and now < self._ai_cooldown_until:
            return "WAITING", f"cooling down after a trade until {self._ai_cooldown_until:%H:%M}"
        return "ANALYZING", "looking for a trade"

    # ================================================================ status (live dashboard)
    def _write_session_params(self) -> None:
        self.rec.write_json("session_params.json", {
            "trading_day": self._day, "params": self.params.to_dict(), "params_meta": self.params_meta,
            "params_version": self.params_version, "data_source": self.data.source.value,
            "account": self.account.get("account_id")})

    def metrics(self) -> Dict:
        return self.perf.compute(self.rec.trade_rows, self._open_positions(), self._equity_hist)

    def status_dict(self) -> Dict:
        """Live state for the API / React frontend (called from the API thread)."""
        if self.params is None:
            return {"state": self.state}
        positions = []
        for s in self.slots.values():
            pos = s.position
            if pos is None or not pos.is_open:
                continue
            ps = pos.params_snapshot
            mark = pos.last_mark
            positions.append({
                "id": pos.position_id, "side": s.side.label, "key": pos.spread.key, "qty": pos.remaining_qty,
                "entry": pos.entry_price, "entry_time": pos.entry_time, "mark": mark,
                "pnl_pct": round((mark / pos.entry_price - 1), 4) if mark else None,
                "unrealized": round(pos.unrealized_pnl(), 2),
                "tp_level": CalendarSpreadStrategy.take_profit_level(pos.entry_price, pos.remaining_qty, pos.entry_fees, ps),
                "sl_level": round(pos.entry_price * (1 - ps.get("stop_loss_pct", 0)), 2),
                "exit_time": f"{ps.get('exit_time')} on {pos.spread.front_expiry}",
                "state": s.fsm.state.value, "pending_exit": s.pending_exit_reason,
                "strike": pos.spread.strike, "front_expiry": pos.spread.front_expiry,
                "back_expiry": pos.spread.back_expiry, "decision_mode": ps.get("decision_mode"),
                "hard_stop_level": round(pos.entry_price * (1 - self.L.max_loss_pct_per_trade), 2),
                "entry_reason": pos.entry_reason, "ai_exit": self._exit_advice.get(pos.position_id)})
        return {
            "updated": datetime.now(), "market_time": self.clock.now(), "state": self.state,
            "paused": self.paused, "kill": {"tripped": self.kill.tripped, "reason": self.kill.reason,
                                            "at": self.kill.tripped_at},
            "flatten_on_halt": self.L.flatten_on_halt, "data_source": self.data.source.value,
            "spot": self._last_snap.underlying_price if self._last_snap else None,
            "params": self.params.to_dict(), "params_version": self.params_version,
            "params_source": self.params_meta.get("source"), "ai_engine": f"{self.ai.name} {self.ai.version}",
            "positions": positions, "metrics": self.metrics(), "last_checks": self.last_checks,
            "last_ai": self.last_ai, "slots": {s.side.label: {"state": s.fsm.state.value,
                                                              "entries_today": s.entries_today}
                                               for s in self.slots.values()},
            "account": self.account.get("account_id"), "api_calls": self.errors.total_calls,
            "api_errors": self.errors.total_errors, "data_rejections": self.stats["data_rejections"],
            "reconciliations_ok": self.stats["reconciliations_ok"], "trading_day": self._day,
            "stop_requested": self.stop_requested,
            "decision_mode": self.params.decision_mode,
            "decision_engine": f"{self.decider.name} {self.decider.version}" if self.decider else None,
            "decision_model": self.decider.describe() if hasattr(self.decider, "describe") else None,
            "opportunities_today": len(self.opportunities) + len(self._opps_open),
            "bot_activity": dict(zip(("status", "note"), self.bot_activity())),
            "ai_decision": self.last_decision}

    # ================================================================ helpers
    def _open_positions(self) -> List[Position]:
        return [s.position for s in self.slots.values() if s.position is not None and s.position.is_open]

    def _day_pnl(self, day: date) -> float:
        return self.realized_by_day.get(day, 0.0) + sum(p.unrealized_pnl() for p in self._open_positions())

    def _record_equity(self, snap: Optional[ChainSnapshot], force: bool = False) -> None:
        realized = sum(self.realized_by_day.values())
        opens = self._open_positions()
        unreal = sum(p.unrealized_pnl() for p in opens)
        self._equity_hist.append(realized + unreal)
        self.rec.equity(self.clock.now(), snap.underlying_price if snap else None,
                        realized, unreal, len(opens), force)
        if self.store is not None:
            self._persist("equity", "on_tick", self.clock.now(), opens,
                          snap.underlying_price if snap else None, force)
            if self._tick_buf and (force or len(self._tick_buf) >= 60 or
                                   (self.clock.now() - self._tick_buf[0]["ts"]).total_seconds() >= 60):
                buf, self._tick_buf = self._tick_buf, []
                self._persist("price history", "save_ticks", buf, self.data.source.value)
                acct = self._persist("read account", "snapshot") or {}
                if acct.get("cash") is not None:
                    self._cash_est = float(acct["cash"])    # resync (deposits / withdrawals)

    def summary(self) -> Dict:
        statuses = Counter(o.status.value for o in self.orders.history)
        rows = self.rec.trade_rows
        return {
            "output_dir": str(self.rec.dir),
            "data_source": self.data.source.value,
            "account": self.account,
            "engine_state": self.state,
            "kill_switch": {"tripped": self.kill.tripped, "reason": self.kill.reason,
                            "at": self.kill.tripped_at},
            "api_calls": self.errors.total_calls, "api_errors": self.errors.total_errors,
            "rate_limiter_waits": self.rate.throttled,
            "data_rejections": self.stats["data_rejections"],
            "reconciliations_ok": self.stats["reconciliations_ok"],
            "orders": dict(statuses),
            "open_positions": [p.position_id for p in self._open_positions()],
            "last_params": self.params.to_dict() if self.params else None,
            "params_meta": self.params_meta,
            "performance": self.metrics(),
            "ai_engine": f"{self.ai.name} {self.ai.version}",
            "params_version": self.params_version,
            "trades": rows,
        }
