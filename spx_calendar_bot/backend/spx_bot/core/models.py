"""
Shared data models -- the "contract" between the project modules.

Every module (Data Input, AI Optimization, Trading & Execution, Output &
Performance) exchanges these objects, so changing a field here is an
interface change that the whole team should agree on.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Dict, List, Optional


# --------------------------------------------------------------------------
# Enumerations
# --------------------------------------------------------------------------
class DataSource(str, Enum):
    """Where a piece of market data came from. Carried on every quote,
    position and trade record so results can never be confused."""
    SIMULATED = "SIMULATED"        # synthetic data from spx_bot.data_input.simulated
    HISTORICAL = "HISTORICAL"      # recorded / purchased data replayed from a file
    DELAYED_REAL = "DELAYED_REAL"  # real market data with an exchange delay
    LIVE_IBKR = "LIVE_IBKR"        # real-time data from Interactive Brokers


class Right(str, Enum):
    CALL = "C"
    PUT = "P"

    @property
    def label(self) -> str:
        return "call" if self is Right.CALL else "put"


class OrderAction(str, Enum):
    OPEN = "OPEN"    # BUY the calendar  (pay a debit)
    CLOSE = "CLOSE"  # SELL the calendar (receive a credit)


class OrderStatus(str, Enum):
    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


ACTIVE_ORDER_STATUSES = {OrderStatus.CREATED, OrderStatus.SUBMITTED}

SPX_MULTIPLIER = 100
COMBO_TICK = 0.05  # SPX/SPXW complex-order price increment


def round_to_tick(price: float, tick: float = COMBO_TICK, mode: str = "nearest") -> float:
    """Round a price to the exchange tick. mode = nearest | up | down."""
    n = price / tick
    if mode == "up":
        n = math.ceil(n - 1e-9)
    elif mode == "down":
        n = math.floor(n + 1e-9)
    else:
        n = round(n)
    return round(n * tick, 2)


# --------------------------------------------------------------------------
# Market data
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class OptionContract:
    expiry: date
    strike: float
    right: Right
    symbol: str = "SPX"
    trading_class: str = "SPXW"   # SPXW = daily, PM-settled SPX weeklys
    multiplier: int = SPX_MULTIPLIER

    @property
    def key(self) -> str:
        """Unique, human-readable id, e.g. 'SPXW 20261116 5900 C'."""
        return f"{self.trading_class} {self.expiry:%Y%m%d} {self.strike:g} {self.right.value}"


@dataclass
class OptionQuote:
    contract: OptionContract
    bid: Optional[float]
    ask: Optional[float]
    timestamp: datetime
    source: DataSource
    iv: Optional[float] = None
    delta: Optional[float] = None
    last: Optional[float] = None

    @property
    def mid(self) -> Optional[float]:
        if self.bid is None or self.ask is None:
            return None
        return (self.bid + self.ask) / 2.0

    @property
    def width(self) -> Optional[float]:
        if self.bid is None or self.ask is None:
            return None
        return self.ask - self.bid


@dataclass
class ChainSnapshot:
    """A point-in-time view of the SPX option chain (the Data Input Module's output)."""
    timestamp: datetime
    underlying_price: float
    source: DataSource
    quotes: Dict[str, OptionQuote] = field(default_factory=dict)

    def add(self, quote: OptionQuote) -> None:
        self.quotes[quote.contract.key] = quote

    def get(self, expiry: date, strike: float, right: Right) -> Optional[OptionQuote]:
        return self.quotes.get(OptionContract(expiry, strike, right).key)

    def expiries(self) -> List[date]:
        return sorted({q.contract.expiry for q in self.quotes.values()})

    def strikes(self, expiry: date, right: Optional[Right] = None) -> List[float]:
        return sorted({
            q.contract.strike for q in self.quotes.values()
            if q.contract.expiry == expiry and (right is None or q.contract.right == right)
        })


# --------------------------------------------------------------------------
# Calendar spread
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class SpreadQuote:
    """Combined prices for a calendar (long back-month, short front-month)."""
    long_quote: OptionQuote
    short_quote: OptionQuote

    @property
    def mid(self) -> float:
        return round(self.long_quote.mid - self.short_quote.mid, 4)

    @property
    def natural_debit(self) -> float:
        """Price to BUY the calendar immediately (pay ask on long, hit bid on short)."""
        return round(self.long_quote.ask - self.short_quote.bid, 2)

    @property
    def natural_credit(self) -> float:
        """Price to SELL the calendar immediately (hit bid on long, pay ask on short)."""
        return round(self.long_quote.bid - self.short_quote.ask, 2)

    @property
    def width(self) -> float:
        return round(self.natural_debit - self.natural_credit, 2)


@dataclass(frozen=True)
class CalendarSpread:
    """Horizontal calendar: SELL the front expiry, BUY the back expiry,
    same right and same strike. Opened for a net debit."""
    right: Right
    strike: float
    front_expiry: date
    back_expiry: date

    def __post_init__(self):
        if self.back_expiry <= self.front_expiry:
            raise ValueError("Calendar back expiry must be after front expiry")

    @property
    def short_leg(self) -> OptionContract:
        return OptionContract(self.front_expiry, self.strike, self.right)

    @property
    def long_leg(self) -> OptionContract:
        return OptionContract(self.back_expiry, self.strike, self.right)

    @property
    def key(self) -> str:
        return (f"CAL {self.right.label.upper()} {self.strike:g} "
                f"{self.front_expiry:%Y%m%d}/{self.back_expiry:%Y%m%d}")

    def quote(self, snapshot: ChainSnapshot) -> Optional[SpreadQuote]:
        lq = snapshot.quotes.get(self.long_leg.key)
        sq = snapshot.quotes.get(self.short_leg.key)
        if lq is None or sq is None or lq.mid is None or sq.mid is None:
            return None
        return SpreadQuote(long_quote=lq, short_quote=sq)


# --------------------------------------------------------------------------
# Orders and positions
# --------------------------------------------------------------------------
@dataclass
class ComboOrder:
    """A single multi-leg (BAG) limit order for one calendar spread (ER-04)."""
    client_tag: str                  # idempotency key -> duplicate-order protection
    spread: CalendarSpread
    action: OrderAction
    quantity: int
    limit_price: float               # per-spread price in index points
    created_at: datetime
    reason: str = ""
    attempt: int = 0
    order_id: Optional[str] = None   # assigned by the broker
    status: OrderStatus = OrderStatus.CREATED
    filled_qty: int = 0
    avg_fill_price: Optional[float] = None
    fees: float = 0.0
    submitted_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    note: str = ""

    @property
    def is_buy(self) -> bool:
        return self.action is OrderAction.OPEN

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_ORDER_STATUSES


@dataclass
class Position:
    position_id: str
    spread: CalendarSpread
    quantity: int
    entry_price: float               # debit paid per spread (points)
    entry_time: datetime
    entry_fees: float
    data_source: DataSource
    params_snapshot: Dict = field(default_factory=dict)
    params_meta: Dict = field(default_factory=dict)
    entry_features: Dict = field(default_factory=dict)
    closed_qty: int = 0
    exit_value_sum: float = 0.0      # sum(price * qty) of closing fills
    exit_fees: float = 0.0
    exit_time: Optional[datetime] = None
    exit_reason: Optional[str] = None
    last_mark: Optional[float] = None
    max_mark: Optional[float] = None
    min_mark: Optional[float] = None
    entry_reason: str = ""           # why the bot (or operator) opened it
    exit_detail: str = ""            # why it was closed (decision engine / safety explanation)
    decision: Dict = field(default_factory=dict)   # the entry decision (AI plan, scores, model estimate)
    exit_features: Dict = field(default_factory=dict)   # market at the close (SPX, IVs, mark, time)

    # ---- state -----------------------------------------------------------
    @property
    def remaining_qty(self) -> int:
        return self.quantity - self.closed_qty

    @property
    def is_open(self) -> bool:
        return self.remaining_qty > 0

    @property
    def exit_price(self) -> Optional[float]:
        if self.closed_qty == 0:
            return None
        return self.exit_value_sum / self.closed_qty

    @property
    def max_risk_usd(self) -> float:
        """Max loss of a long calendar is (approximately) the debit paid."""
        return self.entry_price * SPX_MULTIPLIER * self.quantity

    # ---- updates ---------------------------------------------------------
    def update_mark(self, mark: float) -> None:
        self.last_mark = mark
        self.max_mark = mark if self.max_mark is None else max(self.max_mark, mark)
        self.min_mark = mark if self.min_mark is None else min(self.min_mark, mark)

    def record_exit_fill(self, price: float, qty: int, fees: float,
                         when: datetime, reason: str) -> None:
        if qty <= 0 or qty > self.remaining_qty:
            raise ValueError(f"Invalid exit quantity {qty} (remaining {self.remaining_qty})")
        self.closed_qty += qty
        self.exit_value_sum += price * qty
        self.exit_fees += fees
        self.exit_time = when
        self.exit_reason = reason

    # ---- P&L (USD) -------------------------------------------------------
    def unrealized_pnl(self, mark: Optional[float] = None) -> float:
        mark = self.last_mark if mark is None else mark
        if mark is None or not self.is_open:
            return 0.0
        fee_share = self.entry_fees * self.remaining_qty / self.quantity
        return (mark - self.entry_price) * SPX_MULTIPLIER * self.remaining_qty - fee_share

    def realized_pnl(self) -> float:
        if self.closed_qty == 0:
            return 0.0
        gross = (self.exit_value_sum - self.entry_price * self.closed_qty) * SPX_MULTIPLIER
        fee_share = self.entry_fees * self.closed_qty / self.quantity
        return gross - fee_share - self.exit_fees

    # ---- output contract -------------------------------------------------
    def to_trade_record(self) -> Dict:
        """Flat record consumed by the Output & Performance Module."""
        holding = None
        if self.exit_time is not None:
            holding = round((self.exit_time - self.entry_time).total_seconds() / 60.0, 2)
        pnl = self.realized_pnl()
        risk = self.max_risk_usd
        return {
            "trade_id": self.position_id,
            "data_source": self.data_source.value,
            "trade_date": self.entry_time.date().isoformat(),
            "side": self.spread.right.label,
            "strategy": "calendar_spread",
            "spread_key": self.spread.key,
            "strike": self.spread.strike,
            "front_expiry": self.spread.front_expiry.isoformat(),
            "back_expiry": self.spread.back_expiry.isoformat(),
            "quantity": self.quantity,
            "entry_time": self.entry_time.isoformat(sep=" "),
            "entry_price": round(self.entry_price, 4),
            "exit_time": self.exit_time.isoformat(sep=" ") if self.exit_time else "",
            "exit_price": round(self.exit_price, 4) if self.exit_price is not None else "",
            "exit_reason": self.exit_reason or "",
            "holding_minutes": holding if holding is not None else "",
            "fees_usd": round(self.entry_fees + self.exit_fees, 2),
            "pnl_usd": round(pnl, 2),
            "return_on_risk": round(pnl / risk, 4) if risk > 0 else "",
            "max_mark": self.max_mark if self.max_mark is not None else "",
            "min_mark": self.min_mark if self.min_mark is not None else "",
            "take_profit_pct": self.params_snapshot.get("take_profit_pct", ""),
            "stop_loss_pct": self.params_snapshot.get("stop_loss_pct", ""),
            "params_source": self.params_meta.get("source", ""),
            "params_version": self.params_meta.get("version", ""),
            "decision_mode": self.params_snapshot.get("decision_mode", ""),
            "entry_reason": self.entry_reason,
            "exit_detail": self.exit_detail,
        }


TRADE_RECORD_FIELDS: List[str] = [
    "trade_id", "data_source", "trade_date", "side", "strategy", "spread_key",
    "strike", "front_expiry", "back_expiry", "quantity", "entry_time",
    "entry_price", "exit_time", "exit_price", "exit_reason", "holding_minutes",
    "fees_usd", "pnl_usd", "return_on_risk", "max_mark", "min_mark",
    "take_profit_pct", "stop_loss_pct", "params_source", "params_version",
    "decision_mode", "entry_reason", "exit_detail",
]
