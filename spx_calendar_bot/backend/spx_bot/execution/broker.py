"""
Broker interface + PaperBroker (local paper-trading simulator).

Only PAPER brokers exist in this project. PaperBroker never touches any real
account -- it simulates an exchange's response to multi-leg (BAG / combo)
limit orders using the current option quotes. IBKRPaperBroker (in
spx_bot.data_input.ibkr_adapter) implements the same interface for the IBKR paper
account once API access is available.

Fill model (PaperBroker)
------------------------
BUY calendar at limit L (natural = long.ask - short.bid):
    L >= natural            -> fills immediately at natural (marketable)
    mid <= L < natural      -> fills each second with probability
                               p = base + slope * (L - mid)/(natural - mid)
    L < mid                 -> does not fill
SELL is symmetric (natural = long.bid - short.ask). The whole quantity fills
at once (no partial fills) -- a simplification for combo orders.
"""
from __future__ import annotations

import random
from abc import ABC, abstractmethod
from collections import defaultdict
from typing import Dict, Optional

from spx_bot.core.clock import Clock
from spx_bot.core.models import (CalendarSpread, ComboOrder, OrderStatus, SpreadQuote)


class BrokerError(Exception):
    """API-level failure (timeout, rejected request, connection problem)."""


class Broker(ABC):
    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def disconnect(self) -> None: ...

    @abstractmethod
    def account_info(self) -> Dict:
        """Must include 'account_id' and 'is_paper'."""

    @abstractmethod
    def submit(self, order: ComboOrder) -> str:
        """Submit a combo limit order, return the broker order id."""

    @abstractmethod
    def poll(self, order_id: str) -> ComboOrder:
        """Return the order with its latest status/fill info."""

    @abstractmethod
    def cancel(self, order_id: str) -> None:
        """Request cancellation (may race with a fill -- always re-poll)."""

    @abstractmethod
    def positions(self) -> Dict[str, int]:
        """Net quantity per option contract key (long > 0, short < 0)."""


class PaperBroker(Broker):
    ACCOUNT_ID = "DU-SIM-0001"

    def __init__(self, data, clock: Clock, fee_per_contract: float = 1.10, seed: int = 7,
                 base_fill_prob: float = 0.20, slope_fill_prob: float = 0.60,
                 api_error_prob: float = 0.0, cancel_race_prob: float = 0.0):
        self.data = data                 # market-data provider = the simulated "exchange"
        self.clock = clock
        self.fee = fee_per_contract
        self.base_p = base_fill_prob
        self.slope_p = slope_fill_prob
        self.api_error_prob = api_error_prob
        self.cancel_race_prob = cancel_race_prob
        self._rng = random.Random(seed)
        self._orders: Dict[str, ComboOrder] = {}
        self._legs: Dict[str, int] = defaultdict(int)
        self._seq = 0
        self._connected = False
        self.realized_cash = 0.0

    # ------------------------------------------------------------ plumbing
    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def _api(self) -> None:
        if not self._connected:
            raise BrokerError("paper broker not connected")
        if self.api_error_prob and self._rng.random() < self.api_error_prob:
            raise BrokerError("SIMULATED API error")

    def account_info(self) -> Dict:
        self._api()
        return {"account_id": self.ACCOUNT_ID, "is_paper": True,
                "broker": "PaperBroker (local simulation, no real orders)"}

    # ------------------------------------------------------------ market
    def _spread_quote(self, spread: CalendarSpread) -> Optional[SpreadQuote]:
        try:
            snap = self.data.get_chain_snapshot([spread.front_expiry, spread.back_expiry],
                                                strikes=[spread.strike], width_points=0,
                                                rights=(spread.right,))
        except Exception:  # noqa: BLE001 - exchange unreachable -> no fill this second
            return None
        sq = spread.quote(snap)
        if sq is None:
            return None
        for q in (sq.long_quote, sq.short_quote):
            if q.bid is None or q.ask is None or q.bid > q.ask:
                return None
        return sq

    def _try_fill(self, o: ComboOrder) -> None:
        if not o.is_active:
            return
        sq = self._spread_quote(o.spread)
        if sq is None:
            return
        mid = sq.mid
        if o.is_buy:
            natural = sq.natural_debit
            if o.limit_price >= natural - 1e-9:
                return self._fill(o, natural)
            if o.limit_price >= mid - 1e-9 and natural > mid:
                frac = (o.limit_price - mid) / (natural - mid)
                if self._rng.random() < self.base_p + self.slope_p * frac:
                    return self._fill(o, o.limit_price)
        else:
            natural = sq.natural_credit
            if o.limit_price <= natural + 1e-9:
                return self._fill(o, natural)
            if o.limit_price <= mid + 1e-9 and mid > natural:
                frac = (mid - o.limit_price) / (mid - natural)
                if self._rng.random() < self.base_p + self.slope_p * frac:
                    return self._fill(o, o.limit_price)

    def _fill(self, o: ComboOrder, price: float) -> None:
        o.status = OrderStatus.FILLED
        o.filled_qty = o.quantity
        o.avg_fill_price = round(price, 2)
        o.fees = round(self.fee * 2 * o.quantity, 2)   # two legs
        o.closed_at = self.clock.now()
        sign = 1 if o.is_buy else -1
        self._legs[o.spread.long_leg.key] += sign * o.quantity
        self._legs[o.spread.short_leg.key] -= sign * o.quantity
        self.realized_cash += (-sign) * price * 100 * o.quantity - o.fees

    # ------------------------------------------------------------ orders
    def submit(self, order: ComboOrder) -> str:
        self._api()
        if order.quantity < 1 or order.limit_price is None:
            order.status = OrderStatus.REJECTED
            order.note = "invalid quantity/price"
            raise BrokerError("order rejected: invalid quantity/price")
        self._seq += 1
        oid = f"P{self._seq:05d}"
        order.order_id = oid
        order.status = OrderStatus.SUBMITTED
        order.submitted_at = self.clock.now()
        self._orders[oid] = order
        self._try_fill(order)
        return oid

    def poll(self, order_id: str) -> ComboOrder:
        self._api()
        o = self._orders[order_id]
        self._try_fill(o)
        return o

    def cancel(self, order_id: str) -> None:
        self._api()
        o = self._orders[order_id]
        if not o.is_active:
            return
        if self.cancel_race_prob and self._rng.random() < self.cancel_race_prob:
            sq = self._spread_quote(o.spread)    # exchange filled it just before the cancel arrived
            if sq is not None:
                self._fill(o, o.limit_price)
                return
        o.status = OrderStatus.CANCELLED
        o.closed_at = self.clock.now()

    def positions(self) -> Dict[str, int]:
        self._api()
        return {k: v for k, v in self._legs.items() if v != 0}

    def restore_position(self, spread: CalendarSpread, quantity: int) -> None:
        """A position carried over from an earlier session (read from the database): the local
        simulator forgets its book when the program stops, so it is told about it again.
        (A real IBKR paper account keeps its own positions and does not need this.)"""
        self._legs[spread.long_leg.key] += quantity
        self._legs[spread.short_leg.key] -= quantity

    # ------------------------------------------------------------ settlement (sim only)
    def settle_position(self, spread: CalendarSpread, quantity: int, price: float) -> None:
        """Simulate 4 PM cash settlement of the expiring short leg plus
        liquidation of the long leg at `price` (per spread)."""
        self._legs[spread.long_leg.key] -= quantity
        self._legs[spread.short_leg.key] += quantity
        self.realized_cash += price * 100 * quantity
