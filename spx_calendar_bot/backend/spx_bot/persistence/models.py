"""
Database tables (SQLAlchemy ORM).

    accounts            persistent paper account: initial balance, cash, buying power, equity
    cash_ledger         every cash movement (deposit, debit paid, credit received, fees) with the
                        balance after it -> cash_balance can always be re-derived and audited
    trading_sessions    one row per bot session (start/stop, data source, output folder)
    positions           every calendar spread: OPEN rows are the open positions, CLOSED rows the
                        trade history (entry/exit, strike, expiries, premiums, size, fees, P&L)
    daily_performance   one row per account and US trading date (America/New_York)
    equity_snapshots    account value over time (about once a minute while a session runs)
    ai_decisions        every parameter proposal (AI engine or operator) and the safety verdict
    safety_events       risk rejections, kill switch, manual commands, other warnings
    market_snapshots    option-chain snapshots used for decisions (source + timestamp) ...
    option_quotes       ... and their quotes

Money is stored as Numeric(…, 2) (exact on PostgreSQL/MySQL; SQLite stores it as REAL and the
code rounds every amount to the cent before writing).
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from sqlalchemy import (JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

MONEY = Numeric(16, 2, asdecimal=False)
PRICE = Numeric(16, 4, asdecimal=False)


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")      # ACTIVE | ARCHIVED (after a reset)
    initial_balance: Mapped[float] = mapped_column(MONEY)
    cash_balance: Mapped[float] = mapped_column(MONEY)
    open_value: Mapped[float] = mapped_column(MONEY, default=0.0)          # open calendars at last mark
    unrealized_pnl: Mapped[float] = mapped_column(MONEY, default=0.0)
    equity: Mapped[float] = mapped_column(MONEY)                           # cash + open_value
    buying_power: Mapped[float] = mapped_column(MONEY)                     # cash not committed to positions/orders
    realized_pnl_total: Mapped[float] = mapped_column(MONEY, default=0.0)
    fees_total: Mapped[float] = mapped_column(MONEY, default=0.0)
    net_deposits: Mapped[Optional[float]] = mapped_column(MONEY, nullable=True, default=0.0)  # deposits - withdrawals
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    note: Mapped[str] = mapped_column(String(255), default="")
    version_id: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # optimistic locking: two writers can never silently overwrite each other's balance
    __mapper_args__ = {"version_id_col": version_id}


class CashLedger(Base):
    __tablename__ = "cash_ledger"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime)                 # market time (ET)
    trading_date: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(32))  # INITIAL_DEPOSIT | DEPOSIT | WITHDRAWAL | OPEN_DEBIT | CLOSE_CREDIT | SETTLEMENT_CREDIT | FEE
    amount: Mapped[float] = mapped_column(MONEY)                   # + cash in / - cash out
    balance_after: Mapped[float] = mapped_column(MONEY)
    position_ref: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    description: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime)         # wall-clock write time


class TradingSessionRecord(Base):
    __tablename__ = "trading_sessions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    trading_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    data_source: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(String(160), default="")
    run_dir: Mapped[str] = mapped_column(String(400), default="")
    end_state: Mapped[str] = mapped_column(String(32), default="RUNNING")
    market_start: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)   # first recorded market time
    market_end: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)     # last recorded market time
    ticks: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, default=0)    # recorded price updates
    start_equity: Mapped[Optional[float]] = mapped_column(MONEY, nullable=True)
    end_equity: Mapped[Optional[float]] = mapped_column(MONEY, nullable=True)


class PositionRecord(Base):
    __tablename__ = "positions"
    __table_args__ = (UniqueConstraint("account_id", "position_id", name="uq_position_per_account"),
                      Index("ix_positions_account_status", "account_id", "status"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    session_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_sessions.id"), nullable=True)
    position_id: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(8))                 # OPEN | CLOSED
    data_source: Mapped[str] = mapped_column(String(24))
    strategy: Mapped[str] = mapped_column(String(32), default="calendar_spread")
    direction: Mapped[str] = mapped_column(String(48), default="LONG_CALENDAR")  # sell short-dated, buy long-dated
    side: Mapped[str] = mapped_column(String(4))                   # call | put
    strike: Mapped[float] = mapped_column(PRICE)
    front_expiry: Mapped[date] = mapped_column(Date)               # short (sold) leg
    back_expiry: Mapped[date] = mapped_column(Date)                # long (bought) leg
    quantity: Mapped[int] = mapped_column(Integer)
    # entry
    entry_time: Mapped[datetime] = mapped_column(DateTime)
    entry_date: Mapped[date] = mapped_column(Date, index=True)
    entry_price: Mapped[float] = mapped_column(PRICE)              # net debit per spread (points)
    entry_short_leg_price: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)  # premium received (mid)
    entry_long_leg_price: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)   # premium paid (mid)
    entry_fees: Mapped[float] = mapped_column(MONEY)
    cost_basis: Mapped[float] = mapped_column(MONEY)               # entry_price x 100 x qty (cash paid)
    # mark-to-market
    last_mark: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)
    last_mark_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    max_mark: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)
    min_mark: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)
    # exit
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    exit_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    exit_price: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)   # net credit per spread
    exit_fees: Mapped[float] = mapped_column(MONEY, default=0.0)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    realized_pnl: Mapped[Optional[float]] = mapped_column(MONEY, nullable=True)
    return_on_risk: Mapped[Optional[float]] = mapped_column(Numeric(12, 6, asdecimal=False), nullable=True)
    # context
    take_profit_pct: Mapped[Optional[float]] = mapped_column(Numeric(8, 4, asdecimal=False), nullable=True)
    take_profit_usd: Mapped[Optional[float]] = mapped_column(MONEY, nullable=True)
    stop_loss_pct: Mapped[Optional[float]] = mapped_column(Numeric(8, 4, asdecimal=False), nullable=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    params_meta: Mapped[dict] = mapped_column(JSON, default=dict)
    entry_features: Mapped[dict] = mapped_column(JSON, default=dict)
    note: Mapped[str] = mapped_column(String(255), default="")
    decision_mode: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)     # ai | rules | manual
    entry_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    exit_detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    decision: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    exit_features: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)   # market at the close (SPX, IVs, Greeks)
    analysis: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)        # P&L attribution + main driver


class DailyPerformance(Base):
    __tablename__ = "daily_performance"
    __table_args__ = (UniqueConstraint("account_id", "trading_date", name="uq_day_per_account"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    trading_date: Mapped[date] = mapped_column(Date, index=True)   # US market date (America/New_York)
    status: Mapped[str] = mapped_column(String(8), default="OPEN")  # OPEN (day in progress) | FINAL
    starting_equity: Mapped[float] = mapped_column(MONEY)
    starting_cash: Mapped[float] = mapped_column(MONEY)
    unrealized_start: Mapped[float] = mapped_column(MONEY, default=0.0)
    ending_equity: Mapped[float] = mapped_column(MONEY)
    ending_cash: Mapped[float] = mapped_column(MONEY)
    unrealized_end: Mapped[float] = mapped_column(MONEY, default=0.0)
    realized_pnl: Mapped[float] = mapped_column(MONEY, default=0.0)        # trades closed this day
    unrealized_change: Mapped[float] = mapped_column(MONEY, default=0.0)
    daily_pnl: Mapped[float] = mapped_column(MONEY, default=0.0)           # ending - starting equity - cash flows
    cash_flows: Mapped[Optional[float]] = mapped_column(MONEY, nullable=True, default=0.0)  # deposits - withdrawals that day
    daily_return: Mapped[float] = mapped_column(Numeric(12, 6, asdecimal=False), default=0.0)
    fees: Mapped[float] = mapped_column(MONEY, default=0.0)
    trades_opened: Mapped[int] = mapped_column(Integer, default=0)
    trades_closed: Mapped[int] = mapped_column(Integer, default=0)
    winning_trades: Mapped[int] = mapped_column(Integer, default=0)
    losing_trades: Mapped[int] = mapped_column(Integer, default=0)
    win_rate: Mapped[Optional[float]] = mapped_column(Numeric(8, 4, asdecimal=False), nullable=True)
    open_positions_eod: Mapped[int] = mapped_column(Integer, default=0)
    sessions: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    finalized_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class EquitySnapshot(Base):
    __tablename__ = "equity_snapshots"
    __table_args__ = (Index("ix_equity_account_ts", "account_id", "ts"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    session_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_sessions.id"), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime)
    trading_date: Mapped[date] = mapped_column(Date, index=True)
    cash: Mapped[float] = mapped_column(MONEY)
    open_value: Mapped[float] = mapped_column(MONEY)
    equity: Mapped[float] = mapped_column(MONEY)
    realized_total: Mapped[float] = mapped_column(MONEY)
    unrealized: Mapped[float] = mapped_column(MONEY)
    open_positions: Mapped[int] = mapped_column(Integer, default=0)
    spot: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)


class AIDecisionRecord(Base):
    __tablename__ = "ai_decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    session_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_sessions.id"), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime)
    trading_date: Mapped[date] = mapped_column(Date, index=True)
    source: Mapped[str] = mapped_column(String(48))               # "AI:MockAIEngine" | "MANUAL" ...
    engine: Mapped[str] = mapped_column(String(48), default="")
    reason: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(12))               # ACCEPTED | PARTIAL | REJECTED | NO_CHANGE
    accepted: Mapped[bool] = mapped_column(Boolean, default=False)
    proposed: Mapped[dict] = mapped_column(JSON, default=dict)
    applied: Mapped[dict] = mapped_column(JSON, default=dict)
    rejected: Mapped[dict] = mapped_column(JSON, default=dict)
    rationale: Mapped[dict] = mapped_column(JSON, default=dict)
    checks: Mapped[list] = mapped_column(JSON, default=list)
    market_context: Mapped[dict] = mapped_column(JSON, default=dict)
    params_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class TradeDecisionRecord(Base):
    """Every decision of the trade decision engine: entries (CALL / PUT / NO_TRADE) and exits (HOLD / CLOSE).
    These are the bot's REASONS and model ESTIMATES - actual results are in `positions`."""
    __tablename__ = "trade_decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    session_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_sessions.id"), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime)
    trading_date: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(8))                  # ENTRY | EXIT
    action: Mapped[str] = mapped_column(String(12))               # CALL | PUT | NO_TRADE | HOLD | CLOSE
    code: Mapped[str] = mapped_column(String(32), default="")
    side: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    position_ref: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    summary: Mapped[str] = mapped_column(Text)
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    details: Mapped[dict] = mapped_column(JSON, default=dict)    # scores, model estimate, targets, inputs
    engine: Mapped[str] = mapped_column(String(64), default="")


class SafetyEventRecord(Base):
    __tablename__ = "safety_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    session_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_sessions.id"), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime)
    trading_date: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    severity: Mapped[str] = mapped_column(String(10))
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class MarketSnapshotRecord(Base):
    __tablename__ = "market_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    session_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_sessions.id"), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime)                # snapshot time (market time)
    trading_date: Mapped[date] = mapped_column(Date, index=True)
    source: Mapped[str] = mapped_column(String(24))               # SIMULATED | DELAYED_REAL | HISTORICAL | LIVE_IBKR
    purpose: Mapped[str] = mapped_column(String(16))              # PERIODIC | ENTRY | EXIT
    underlying: Mapped[float] = mapped_column(PRICE)
    position_ref: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    quote_count: Mapped[int] = mapped_column(Integer, default=0)
    quotes: Mapped[list["OptionQuoteRecord"]] = relationship(back_populates="snapshot",
                                                             cascade="all, delete-orphan")


class OptionQuoteRecord(Base):
    __tablename__ = "option_quotes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("market_snapshots.id", ondelete="CASCADE"), index=True)
    expiry: Mapped[date] = mapped_column(Date)
    strike: Mapped[float] = mapped_column(PRICE)
    right: Mapped[str] = mapped_column(String(1))                 # C | P
    bid: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)
    ask: Mapped[Optional[float]] = mapped_column(PRICE, nullable=True)
    iv: Mapped[Optional[float]] = mapped_column(Numeric(10, 6, asdecimal=False), nullable=True)
    delta: Mapped[Optional[float]] = mapped_column(Numeric(10, 6, asdecimal=False), nullable=True)
    quote_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    snapshot: Mapped[MarketSnapshotRecord] = relationship(back_populates="quotes")


# ============================================================================ learning
class OpportunityRecord(Base):
    """A calendar the bot COULD have traded at a decision time: entry features (known then) plus the
    calendar's recorded price path until the forced exit. The research dataset for learning."""
    __tablename__ = "opportunities"
    __table_args__ = (Index("ix_opp_account_date", "account_name", "trading_date"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_name: Mapped[str] = mapped_column(String(64))
    session_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_sessions.id"), nullable=True)
    data_source: Mapped[str] = mapped_column(String(24))
    ts: Mapped[datetime] = mapped_column(DateTime)
    trading_date: Mapped[date] = mapped_column(Date)
    side: Mapped[str] = mapped_column(String(4))
    spread_key: Mapped[str] = mapped_column(String(48))
    features: Mapped[dict] = mapped_column(JSON)
    entry_mid: Mapped[float] = mapped_column(PRICE)
    entry_width: Mapped[float] = mapped_column(PRICE)
    path: Mapped[list] = mapped_column(JSON)                      # [[minutes_after, mid, width], ...]
    complete: Mapped[bool] = mapped_column(Boolean, default=False)  # followed until the forced exit


class ModelVersion(Base):
    """Every strategy/model the learning system produced, accepted or not, with its evidence."""
    __tablename__ = "model_versions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_name: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(12))               # ACTIVE | REJECTED | RETIRED
    policy: Mapped[dict] = mapped_column(JSON)                    # entry/exit parameters
    previous_policy: Mapped[dict] = mapped_column(JSON, default=dict)
    ml_model: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)     # train / validation / test / walk-forward
    reasons: Mapped[list] = mapped_column(JSON, default=list)     # why accepted or rejected
    explanation: Mapped[list] = mapped_column(JSON, default=list)  # what changed and why, in plain language
    data_window: Mapped[dict] = mapped_column(JSON, default=dict)
    learning_run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class LearningRun(Base):
    __tablename__ = "learning_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_name: Mapped[str] = mapped_column(String(64), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    trigger: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24))               # ACCEPTED | REJECTED | INSUFFICIENT_DATA | ERROR
    n_trades: Mapped[int] = mapped_column(Integer, default=0)
    n_opportunities: Mapped[int] = mapped_column(Integer, default=0)
    n_days: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)     # analysis, buckets, ML, optimisation results
    message: Mapped[str] = mapped_column(Text, default="")


class ChartPoint(Base):
    """Price history for the trading chart (every 5 s while a session runs): SPX and the value of each
    open calendar. Used to redraw previous days with their entry / exit markers."""
    __tablename__ = "chart_points"
    __table_args__ = (Index("ix_chart_account_date", "account_id", "trading_date"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    session_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_sessions.id"), nullable=True)
    trading_date: Mapped[date] = mapped_column(Date)
    ts: Mapped[datetime] = mapped_column(DateTime)
    spot: Mapped[float] = mapped_column(PRICE)
    marks: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)   # {position_id: calendar mid}
    source: Mapped[str] = mapped_column(String(24), default="SIMULATED")


class SessionTickChunk(Base):
    """Every price update of a session, stored compactly: one row per block (about a minute) holding
    parallel arrays. 6.5 hours at 1-second updates = ~390 rows instead of 23,400.

        data = {"t": [seconds after t0], "s": [SPX], "e": [account equity], "u": [unrealized P&L],
                "m": {position_id: [calendar mid or null, aligned with t]},
                "b": {position_id: [natural credit (sell now) or null]}, "a": {position_id: [natural debit]}}
    """
    __tablename__ = "session_ticks"
    __table_args__ = (Index("ix_ticks_session_t0", "session_id", "t0"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("trading_sessions.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    trading_date: Mapped[date] = mapped_column(Date, index=True)
    t0: Mapped[datetime] = mapped_column(DateTime)
    n: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(24))
    data: Mapped[dict] = mapped_column(JSON)
