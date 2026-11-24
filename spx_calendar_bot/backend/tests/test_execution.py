"""Order execution: 3-second timeout (ER-04), cancel/fill race, duplicates, FSM."""
import unittest

from spx_bot.core.clock import SimClock
from spx_bot.data_input.simulated import SimulatedSPXProvider
from spx_bot.execution.broker import PaperBroker
from spx_bot.execution.order_manager import (DuplicateOrderError, IllegalTransition, OrderManager,
                                             SlotState, StateMachine)
from spx_bot.safety import ErrorRateMonitor, RateLimiter
from spx_bot.core.models import CalendarSpread, ComboOrder, OrderAction, OrderStatus, Right

from tests.helpers import DAY, NEXT, at


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock(at(10, 30))
        self.sim = SimulatedSPXProvider(self.clock, scenario="calm", seed=1)
        self.sim.connect()
        self.events = []
        self.errors = ErrorRateMonitor(0.05, 60, 10, 3)

    def make(self, **broker_kw):
        broker = PaperBroker(self.sim, self.clock, seed=3, **broker_kw)
        broker.connect()
        om = OrderManager(broker, self.clock, 3.0, self.errors, RateLimiter(40),
                          lambda stage, o: self.events.append(stage))
        spot = self.sim.spot_at(self.clock.now())
        spread = CalendarSpread(Right.CALL, round(spot / 5) * 5 + 25, DAY, NEXT)
        sq = spread.quote(self.sim.get_chain_snapshot([DAY, NEXT], strikes=[spread.strike], width_points=0))
        return broker, om, spread, sq

    def order(self, om, spread, price, action=OrderAction.OPEN, tag=None):
        return ComboOrder(tag or om.new_tag(Right.CALL, action.value), spread, action, 1, price, self.clock.now())

    def test_unfilled_order_cancelled_after_3_seconds(self):
        broker, om, spread, sq = self.make()
        start = self.clock.now()
        final = om.execute(self.order(om, spread, round(sq.mid - 2.0, 2)))   # far below mid: never fills
        self.assertEqual(final.status, OrderStatus.CANCELLED)
        self.assertEqual(final.filled_qty, 0)
        self.assertGreaterEqual((final.closed_at - start).total_seconds(), 3.0)
        self.assertLessEqual((final.closed_at - start).total_seconds(), 4.0)
        self.assertEqual(broker.positions(), {})

    def test_marketable_order_fills_at_natural(self):
        broker, om, spread, sq = self.make()
        final = om.execute(self.order(om, spread, sq.natural_debit + 1.0))
        self.assertEqual(final.status, OrderStatus.FILLED)
        self.assertAlmostEqual(final.avg_fill_price, sq.natural_debit)
        self.assertEqual(broker.positions(), {spread.long_leg.key: 1, spread.short_leg.key: -1})

    def test_cancel_fill_race_reports_the_fill(self):
        broker, om, spread, sq = self.make(cancel_race_prob=1.0, base_fill_prob=0.0, slope_fill_prob=0.0)
        final = om.execute(self.order(om, spread, round(sq.mid, 2)))
        self.assertEqual(final.status, OrderStatus.FILLED)       # broker truth wins
        self.assertEqual(sum(abs(v) for v in broker.positions().values()), 2)

    def test_duplicate_client_tag_rejected(self):
        broker, om, spread, sq = self.make()
        om.execute(self.order(om, spread, sq.natural_debit, tag="T1"))
        with self.assertRaises(DuplicateOrderError):
            om.execute(self.order(om, spread, sq.natural_debit, tag="T1"))
        self.assertEqual(broker.positions()[spread.long_leg.key], 1)   # still only one position

    def test_api_errors_reject_order_and_are_counted(self):
        broker, om, spread, sq = self.make(api_error_prob=1.0)
        final = om.execute(self.order(om, spread, sq.natural_debit))
        self.assertEqual(final.status, OrderStatus.REJECTED)
        self.assertEqual(self.errors.total_errors, 1)

    def test_fsm_blocks_illegal_transitions(self):
        fsm = StateMachine("call-slot")
        with self.assertRaises(IllegalTransition):
            fsm.transition(SlotState.OPEN)          # cannot be OPEN without an entry order
        fsm.transition(SlotState.ENTRY_PENDING)
        fsm.transition(SlotState.OPEN)
        with self.assertRaises(IllegalTransition):
            fsm.transition(SlotState.ENTRY_PENDING)  # no second entry while a position is open


if __name__ == "__main__":
    unittest.main()
