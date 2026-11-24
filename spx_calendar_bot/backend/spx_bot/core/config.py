"""
Configuration loading and validation.

* Strategy parameters (StrategyParams) are the knobs the AI Optimization
  Module tunes. The six "core" parameters come directly from the supervisor's
  lecture on SPX calendar spreads:
      1. take_profit_pct        (TP)
      2. stop_loss_pct          (SL)
      3. entry_time             (time of entry, 9:30-16:00)
      4. strike_offset_points   (how far above SPX for calls / below SPX for puts)
      5. front_dte              (DTE of the SHORT leg: 0DTE, 1DTE, ...)
      6. back_dte               (DTE of the LONG leg:  1DTE, 2DTE, ...)
* Risk limits (RiskLimits) are safety settings and are NOT AI-tunable.
* Secrets / connection details come only from environment variables or a
  local .env file (ER-05, CR-10) -- never from YAML or source code.
"""
from __future__ import annotations

import copy
import os
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from spx_bot.core.models import Right

PROJECT_ROOT = Path(__file__).resolve().parents[2]   # backend/
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default_config.yaml"


class ConfigError(ValueError):
    pass


def parse_hhmm(value: str) -> time:
    try:
        hh, mm = str(value).split(":")
        return time(int(hh), int(mm))
    except Exception as exc:  # noqa: BLE001
        raise ConfigError(f"Invalid time '{value}', expected HH:MM") from exc


def _coerce_time_str(value: Any) -> Any:
    """PyYAML reads unquoted 10:00 as the sexagesimal integer 600. Undo that."""
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value // 60:02d}:{value % 60:02d}"
    return value


def _from_dict(cls, data: Optional[Dict], time_fields=()):
    data = dict(data or {})
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"Unknown {cls.__name__} key(s): {sorted(unknown)}")
    for k in time_fields:
        if k in data:
            data[k] = _coerce_time_str(data[k])
    obj = cls(**data)
    obj.validate()
    return obj


# --------------------------------------------------------------------------
# Strategy parameters (AI-tunable)
# --------------------------------------------------------------------------
@dataclass
class StrategyParams:
    # --- who decides (AI Optimization Module) ---
    decision_mode: str = "ai"          # ai: the decision engine picks call/put/no trade, size and exits
                                       # rules: fixed rules below (sides from `mode`, fixed TP/SL)
    ai_risk_per_trade_pct: float = 0.05  # ai: size so the planned stop-loss risks <= this share of equity
    ai_max_trades_per_day: int = 3     # ai: at most this many trades per day (one position at a time)
    ai_reentry_cooldown_min: float = 15.0  # ai: wait this long after a close before the next entry

    # --- which side(s) to trade (CR-03) ---
    mode: str = "both"                 # rules mode: call | put | both (call above SPX + put below SPX)

    # --- the six core lecture parameters ---
    take_profit_pct: float = 0.25      # close when value >= entry debit * (1 + TP)
    take_profit_usd: float = 0.0       # also close once unrealized P&L >= this many $ (0 = off); whichever comes first
    stop_loss_pct: float = 0.30        # close when value <= entry debit * (1 - SL)
    entry_time: str = "09:30"          # earliest entry time (ET)
    strike_offset_points: float = 25.0 # call strike >= SPX + offset, put strike <= SPX - offset
    front_dte: int = 0                 # short leg DTE (trading days)
    back_dte: int = 1                  # long leg DTE  (trading days)

    # --- supporting rules (sensible configurable defaults) ---
    entry_window_minutes: int = 390    # entry allowed from entry_time to entry_time + window (0DTE: cut off 5 min before exit_time)
    exit_time: str = "15:30"           # forced exit on the short leg's expiry day (before 4 PM settlement)
    min_debit: float = 0.50            # reject calendars cheaper than this (points)
    max_debit: float = 40.0            # reject calendars more expensive than this (points)
    max_leg_width_pct: float = 0.25    # max (ask-bid)/mid allowed on each leg (liquidity)
    min_iv_ratio: Optional[float] = None          # optional filter: front IV / back IV >= x
    max_strike_distance_pct: Optional[float] = None  # optional exit if |SPX-K|/SPX > x
    # --- math model (execution/calendar_model.py): only enter when the odds favour the trade ---
    use_model: bool = True             # Monte Carlo probability-of-profit / expected-value filter
    min_pop: float = 0.50              # minimum modelled probability of profit (after costs)
    min_ev_usd: float = 0.0            # minimum modelled expected profit per trade ($, after costs)
    strike_search_points: float = 15.0 # also try strikes this many points closer/further than the offset
    optimize_exits: bool = False       # let the model choose take-profit / stop-loss per trade (max EV)
    model_vol_ratio: float = 1.00      # model assumption: SPX moves this fraction of implied volatility
    quantity: int = 1
    max_entries_per_day_per_side: int = 1

    # --- execution tactics ---
    entry_limit_offset: float = 0.05   # each entry retry pays this much more than mid
    exit_limit_offset: float = 0.05    # each exit retry accepts this much less than mid
    max_entry_attempts: int = 3
    max_exit_attempts: int = 3

    TIME_FIELDS = ("entry_time", "exit_time")

    def validate(self) -> None:
        errs: List[str] = []
        if self.mode not in ("call", "put", "both"):
            errs.append("mode must be call|put|both")
        if self.decision_mode not in ("ai", "rules"):
            errs.append("decision_mode must be ai | rules")
        if not (0 < self.ai_risk_per_trade_pct <= 0.20):
            errs.append("ai_risk_per_trade_pct must be in (0, 0.20]")
        if not (1 <= self.ai_max_trades_per_day <= 10):
            errs.append("ai_max_trades_per_day must be 1..10")
        if self.ai_reentry_cooldown_min < 0:
            errs.append("ai_reentry_cooldown_min must be >= 0")
        if self.take_profit_usd < 0:
            errs.append("take_profit_usd must be >= 0 (0 = off)")
        if not (0 < self.take_profit_pct <= 5):
            errs.append("take_profit_pct must be in (0, 5]")
        if not (0 < self.stop_loss_pct < 1):
            errs.append("stop_loss_pct must be in (0, 1)")
        if self.strike_offset_points < 0:
            errs.append("strike_offset_points must be >= 0 (direction is set by the side)")
        if self.front_dte < 0 or self.back_dte <= self.front_dte:
            errs.append("need 0 <= front_dte < back_dte")
        try:
            et, xt = parse_hhmm(self.entry_time), parse_hhmm(self.exit_time)
            if not (time(9, 30) <= et < time(16, 0)):
                errs.append("entry_time must be within 09:30-16:00")
            if self.front_dte == 0:
                cutoff = (datetime.combine(date.today(), xt) - timedelta(minutes=5)).time()
                if et >= cutoff:
                    errs.append("entry_time must be at least 5 min before exit_time for 0DTE short legs")
        except ConfigError as e:
            errs.append(str(e))
        if self.entry_window_minutes < 1:
            errs.append("entry_window_minutes must be >= 1")
        if not (0 < self.min_debit < self.max_debit):
            errs.append("need 0 < min_debit < max_debit")
        if self.max_leg_width_pct <= 0:
            errs.append("max_leg_width_pct must be > 0")
        if self.min_iv_ratio is not None and self.min_iv_ratio <= 0:
            errs.append("min_iv_ratio must be > 0 or null")
        if not (0 <= self.min_pop < 1):
            errs.append("min_pop must be in [0, 1)")
        if not (0.3 <= self.model_vol_ratio <= 1.5):
            errs.append("model_vol_ratio must be in [0.3, 1.5]")
        if self.strike_search_points < 0:
            errs.append("strike_search_points must be >= 0")
        if self.max_strike_distance_pct is not None and self.max_strike_distance_pct <= 0:
            errs.append("max_strike_distance_pct must be > 0 or null")
        if int(self.quantity) != self.quantity or self.quantity < 1:
            errs.append("quantity must be a positive integer")
        if self.max_entries_per_day_per_side < 1:
            errs.append("max_entries_per_day_per_side must be >= 1")
        if self.entry_limit_offset < 0 or self.exit_limit_offset < 0:
            errs.append("limit offsets must be >= 0")
        if self.max_entry_attempts < 1 or self.max_exit_attempts < 1:
            errs.append("max attempts must be >= 1")
        if errs:
            raise ConfigError("Invalid strategy parameters: " + "; ".join(errs))

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "StrategyParams":
        return _from_dict(cls, data, cls.TIME_FIELDS)

    def to_dict(self) -> Dict:
        return asdict(self)

    def with_updates(self, **kw) -> "StrategyParams":
        for k in self.TIME_FIELDS:
            if k in kw:
                kw[k] = _coerce_time_str(kw[k])
        p = replace(self, **kw)
        p.validate()
        return p

    def sides(self) -> List[Right]:
        return {"call": [Right.CALL], "put": [Right.PUT],
                "both": [Right.CALL, Right.PUT]}[self.mode]


# --------------------------------------------------------------------------
# Risk / safety limits (NOT AI-tunable)
# --------------------------------------------------------------------------
@dataclass
class RiskLimits:
    max_open_positions: int = 2
    max_contracts_per_order: int = 5
    max_debit_usd_per_trade: float = 4000.0
    max_daily_loss_usd: float = 2000.0
    max_stale_data_s: float = 5.0          # reject quotes older than this (CR-06)
    order_timeout_s: float = 3.0           # ER-04: cancel if not completely filled in 3 s
    reconcile_interval_s: float = 30.0     # ER-02: compare internal vs broker state every 30 s
    error_rate_threshold: float = 0.05     # ER-03: 5 % ...
    error_window_s: float = 60.0           # ER-03: ... over 1 minute
    error_min_samples: int = 10
    max_consecutive_errors: int = 3
    heartbeat_max_latency_ms: float = 2000.0  # ER-03
    max_requests_per_second: int = 40      # CR-08 (IBKR TWS API allows ~50 msg/s)
    max_disconnect_s: float = 120.0
    max_reconnect_backoff_s: float = 60.0
    entry_cooldown_s: float = 60.0
    flatten_on_halt: bool = True
    fee_per_contract: float = 1.10         # USD per option contract (commission + exchange fees)
    max_loss_pct_per_trade: float = 0.50   # HARD stop: close if a calendar loses this share of its debit
                                           # (enforced by the execution engine; no AI can disable it)
    max_account_exposure_pct: float = 0.60  # open debit at risk <= this share of account equity

    def validate(self) -> None:
        for f in fields(self):
            v = getattr(self, f.name)
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)) and v <= 0 and f.name != "fee_per_contract":
                raise ConfigError(f"risk.{f.name} must be > 0")
        if not (0 < self.error_rate_threshold < 1):
            raise ConfigError("risk.error_rate_threshold must be in (0, 1)")
        if self.fee_per_contract < 0:
            raise ConfigError("risk.fee_per_contract must be >= 0")
        if not (0 < self.max_loss_pct_per_trade <= 1) or not (0 < self.max_account_exposure_pct <= 1):
            raise ConfigError("risk.max_loss_pct_per_trade and max_account_exposure_pct must be in (0, 1]")

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "RiskLimits":
        return _from_dict(cls, data)


# --------------------------------------------------------------------------
# Run settings
# --------------------------------------------------------------------------
@dataclass
class RunSettings:
    data_source: str = "simulated"     # simulated | historical_csv | yahoo_delayed | cboe_delayed | ibkr
    broker: str = "paper_sim"          # paper_sim | ibkr_paper
    scenario: str = "normal"           # simulator scenario preset
    seed: int = 42
    start_date: str = "2026-11-16"
    num_days: int = 1
    loop_interval_s: float = 10.0
    snapshot_width_points: float = 60.0
    monitor_log_every_s: float = 900.0
    output_dir: str = "output"
    csv_path: Optional[str] = None
    ai_params_file: Optional[str] = None
    data_delay_minutes: float = 15.0   # delayed sources: feed delay; the bot's clock is shifted back by this
    delayed_refresh_s: float = 60.0    # delayed sources: at most one download per this many seconds
    ai_engine: str = "mock"            # intraday AI engine: mock | file | none (see spx_bot/ai_engine.py)
    decision_engine: str = "quant"     # trade decisions: "quant" (learning engine), "rules", or "pkg.module:Class"
    account_capital: float = 25000.0   # paper account size used for Sharpe / drawdown %

    def validate(self) -> None:
        if self.data_source not in ("simulated", "historical_csv", "yahoo_delayed", "cboe_delayed", "ibkr"):
            raise ConfigError("run.data_source must be simulated|historical_csv|yahoo_delayed|cboe_delayed|ibkr")
        if self.broker not in ("paper_sim", "ibkr_paper"):
            raise ConfigError("run.broker must be paper_sim|ibkr_paper")
        if self.data_source == "historical_csv" and not self.csv_path:
            raise ConfigError("run.csv_path is required for historical_csv")
        if self.ai_engine not in ("mock", "file", "none"):
            raise ConfigError("run.ai_engine must be mock|file|none")
        if self.num_days < 1 or self.loop_interval_s <= 0:
            raise ConfigError("run.num_days >= 1 and run.loop_interval_s > 0 required")
        self.start  # parse check

    @property
    def start(self) -> date:
        v = self.start_date
        return v if isinstance(v, date) else date.fromisoformat(str(v))

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "RunSettings":
        return _from_dict(cls, data)


# --------------------------------------------------------------------------
# Environment (.env) -- connection details and secrets
# --------------------------------------------------------------------------
@dataclass
class EnvSettings:
    trading_mode: str = "paper"
    ibkr_host: str = "127.0.0.1"
    ibkr_port: int = 7497
    ibkr_client_id: int = 17
    ibkr_account_id: str = ""

    @classmethod
    def load(cls, env_file: Optional[Path] = None) -> "EnvSettings":
        path = Path(env_file) if env_file else PROJECT_ROOT / ".env"
        try:
            from dotenv import load_dotenv
            if path.exists():
                load_dotenv(path, override=False)
        except ImportError:
            pass  # python-dotenv optional; plain environment variables still work
        try:
            return cls(
                trading_mode=os.getenv("TRADING_MODE", "paper").strip().lower(),
                ibkr_host=os.getenv("IBKR_HOST", "127.0.0.1").strip(),
                ibkr_port=int(os.getenv("IBKR_PORT", "7497")),
                ibkr_client_id=int(os.getenv("IBKR_CLIENT_ID", "17")),
                ibkr_account_id=os.getenv("IBKR_ACCOUNT_ID", "").strip(),
            )
        except ValueError as exc:
            raise ConfigError(f"Invalid value in environment/.env: {exc}") from exc

    def redacted(self) -> Dict:
        acct = self.ibkr_account_id
        return {"trading_mode": self.trading_mode, "ibkr_host": self.ibkr_host,
                "ibkr_port": self.ibkr_port,
                "ibkr_account_id": (acct[:2] + "****") if acct else ""}


# --------------------------------------------------------------------------
# Persistent paper account + trading history (database)
# --------------------------------------------------------------------------
@dataclass
class AccountSettings:
    enabled: bool = True               # app sessions book trades to a persistent account in the database
    database_url: Optional[str] = None  # None -> env DATABASE_URL, else backend/data/paper_trading.db (SQLite)
    initial_balance: float = 10000.0   # used ONLY when an account is first created (or explicitly reset)
    live_account: str = "paper-live"   # account for sessions on real delayed / IBKR market data
    sim_account: str = "paper-sim"     # account for simulator / recorded-CSV sessions
    equity_snapshot_s: float = 60.0    # account value saved about once a minute while a session runs
    save_market_data: bool = True      # save option-chain snapshots used for decisions
    market_data_every_s: float = 300.0  # ...plus one periodic snapshot every 5 minutes

    def validate(self) -> None:
        if self.initial_balance <= 0:
            raise ConfigError("account.initial_balance must be > 0")
        for n in (self.live_account, self.sim_account):
            if not n or len(n) > 64:
                raise ConfigError("account names must be 1-64 characters")

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "AccountSettings":
        return _from_dict(cls, data)


# --------------------------------------------------------------------------
@dataclass
class AppConfig:
    run: RunSettings
    strategy: StrategyParams
    risk: RiskLimits
    sim: Dict = field(default_factory=dict)
    param_bounds: Dict = field(default_factory=dict)
    env: EnvSettings = field(default_factory=EnvSettings)
    account: AccountSettings = field(default_factory=AccountSettings)
    learning: Dict = field(default_factory=dict)      # see spx_bot.quant.learning.LearningSettings


def _deep_merge(base: Dict, upd: Dict) -> Dict:
    out = copy.deepcopy(base)
    for k, v in (upd or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Optional[Path] = None, overrides: Optional[Dict] = None,
                env_file: Optional[Path] = None) -> AppConfig:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if path == DEFAULT_CONFIG_PATH:                       # settings saved from the app (Settings page)
        from . import user_settings
        raw = _deep_merge(raw, user_settings.as_overrides(user_settings.load()))
    raw = _deep_merge(raw, overrides or {})
    known = {"run", "strategy", "risk", "sim", "param_bounds", "account", "learning"}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"Unknown top-level config section(s): {sorted(unknown)}")
    return AppConfig(
        run=RunSettings.from_dict(raw.get("run")),
        strategy=StrategyParams.from_dict(raw.get("strategy")),
        risk=RiskLimits.from_dict(raw.get("risk")),
        sim=raw.get("sim") or {},
        param_bounds=raw.get("param_bounds") or {},
        env=EnvSettings.load(env_file),
        account=AccountSettings.from_dict(raw.get("account")),
        learning=raw.get("learning") or {},
    )
