"""
Order manager + finite-state machine.

PR2 selected Concept 2 (modular OOP) and recommended borrowing Concept 5's
finite-state-machine principles for order management and fault handling.
Each trading side (call / put) is a "slot" whose lifecycle is an explicit FSM:

    FLAT --> ENTRY_PENDING --> OPEN --> EXIT_PENDING --> DONE
      ^           |                         |             |
      +-----------+ (entry not filled)      +--> OPEN     +--> FLAT (next day /
                                              (exit not filled, retry)  re-entry)

Illegal transitions raise immediately, so a coding error cannot silently
create a second position or an orphaned order.

OrderManager.execute() implements ER-04: submit the multi-leg order, wait at
most order_timeout_s (3 s) for a COMPLETE fill, otherwise cancel and confirm
the final state (a cancel can race with a fill -- the confirmed broker state
always wins, preventing phantom or duplicate positions).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Callable, Dict, List, Optional, Set, Tuple

from spx_bot.core.clock import Clock
from spx_bot.core.models import ComboOrder, OrderStatus, Position, Right
from spx_bot.execution.broker import Broker, BrokerError
from spx_bot.safety import ErrorRateMonitor, RateLimiter


class SlotState(str, Enum):
    FLAT = "FLAT"
    ENTRY_PENDING = "ENTRY_PENDING"
    OPEN = "OPEN"
    EXIT_PENDING = "EXIT_PENDING"
    DONE = "DONE"


TRANSITIONS: Dict[SlotState, Set[SlotState]] = {
    SlotState.FLAT: {SlotState.ENTRY_PENDING},
    SlotState.ENTRY_PENDING: {SlotState.OPEN, SlotState.FLAT},
    SlotState.OPEN: {SlotState.EXIT_PENDING},
    SlotState.EXIT_PENDING: {SlotState.OPEN, SlotState.DONE},
    SlotState.DONE: {SlotState.FLAT},
}


class IllegalTransition(RuntimeError):
    pass


class DuplicateOrderError(RuntimeError):
    pass


class OrderStateUnknown(RuntimeError):
    """The final state of an order could not be confirmed -> must halt."""


class StateMachine:
    def __init__(self, name: str, initial: SlotState = SlotState.FLAT,
                 on_change: Optional[Callable[[str, SlotState, SlotState, str], None]] = None):
        self.name = name
        self.state = initial
        self.history: List[Tuple[SlotState, SlotState, str]] = []
        self._on_change = on_change

    def transition(self, new: SlotState, reason: str = "") -> None:
        if new not in TRANSITIONS[self.state]:
            raise IllegalTransition(f"{self.name}: {self.state.value} -> {new.value} not allowed")
        old, self.state = self.state, new
        self.history.append((old, new, reason))
        if self._on_change:
            self._on_change(self.name, old, new, reason)


@dataclass
class TradeSlot:
    side: Right
    fsm: StateMachine
    position: Optional[Position] = None
    entries_today: int = 0
    cooldown_until: Optional[datetime] = None
    pending_exit_reason: Optional[str] = None
    last_entry_summary: str = ""


class OrderManager:
    def __init__(self, broker: Broker, clock: Clock, timeout_s: float,
                 error_monitor: ErrorRateMonitor, rate_limiter: RateLimiter,
                 on_event: Callable[..., None], poll_interval_s: float = 1.0,
                 abort_check: Optional[Callable[[], bool]] = None):
        # abort_check() -> True means "kill switch pressed": working ENTRY orders are
        # cancelled immediately instead of waiting out the 3 s timeout.
        self.abort_check = abort_check or (lambda: False)
        self.broker = broker
        self.clock = clock
        self.timeout_s = timeout_s
        self.errors = error_monitor
        self.rate = rate_limiter
        self.on_event = on_event
        self.poll_interval_s = poll_interval_s
        self._used_tags: Set[str] = set()
        self._seq = 0
        self.history: List[ComboOrder] = []

    def new_tag(self, side: Right, action: str) -> str:
        self._seq += 1
        return f"{self.clock.now():%Y%m%d}-{side.label}-{action.lower()}-{self._seq:04d}"

    def _call(self, fn, *args):
        self.rate.acquire(self.clock)
        try:
            out = fn(*args)
            self.errors.record(self.clock.now(), True)
            return out
        except BrokerError:
            self.errors.record(self.clock.now(), False)
            raise

    def execute(self, order: ComboOrder) -> ComboOrder:
        """Submit, wait up to timeout for a full fill, else cancel and confirm."""
        if order.client_tag in self._used_tags:
            raise DuplicateOrderError(f"client tag {order.client_tag} already used")
        self._used_tags.add(order.client_tag)
        self.history.append(order)

        try:
            self._call(self.broker.submit, order)
        except BrokerError as exc:
            order.status = OrderStatus.REJECTED
            order.note = str(exc)
            order.closed_at = self.clock.now()
            self.on_event("ORDER_REJECTED", order)
            return order
        self.on_event("ORDER_SUBMITTED", order)

        start = self.clock.now()
        while order.is_active and (self.clock.now() - start).total_seconds() < self.timeout_s:
            if order.is_buy and self.abort_check():
                order.note = "cancelled by KILL SWITCH"
                break
            self.clock.sleep(self.poll_interval_s)
            try:
                order = self._call(self.broker.poll, order.order_id)
            except BrokerError:
                continue

        if order.is_active:
            try:
                self._call(self.broker.cancel, order.order_id)
            except BrokerError:
                pass  # confirmation loop below decides
            for _ in range(5):                       # confirm the terminal state
                try:
                    order = self._call(self.broker.poll, order.order_id)
                except BrokerError:
                    self.clock.sleep(self.poll_interval_s)
                    continue
                if not order.is_active:
                    break
                self.clock.sleep(self.poll_interval_s)
            if order.is_active:
                self.on_event("ORDER_STATE_UNKNOWN", order)
                raise OrderStateUnknown(f"order {order.order_id} state could not be confirmed")
            if order.status is OrderStatus.CANCELLED:
                order.note = order.note or f"not filled within {self.timeout_s:g}s -> cancelled (ER-04)"

        self.on_event("ORDER_" + order.status.value, order)
        return order
