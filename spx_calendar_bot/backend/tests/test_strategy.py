"""Strategy rules: contract selection, entry and exit conditions (deterministic)."""
import unittest

from spx_bot.core.config import StrategyParams
from spx_bot.execution.strategy import CalendarSpreadStrategy
from spx_bot.core.models import Right

from tests.helpers import DAY, NEXT, at, calendar_snapshot, open_position, sim_snapshot


class ContractSelectionTests(unittest.TestCase):
    def setUp(self):
        self.s = CalendarSpreadStrategy(StrategyParams(strike_offset_points=25, use_model=False))
        self.snap = sim_snapshot(at(10, 0))

    def test_expiries_0dte_short_1dte_long(self):
        self.assertEqual(self.s.expiries_for(DAY), (DAY, NEXT))

    def test_friday_long_leg_is_next_monday(self):
        from datetime import date
        self.assertEqual(self.s.expiries_for(date(2026, 11, 20)), (date(2026, 11, 20), date(2026, 11, 23)))

    def test_call_strike_above_spx_by_offset(self):
        k = self.s.select_strike(Right.CALL, self.snap, DAY, NEXT)
        self.assertGreaterEqual(k, self.snap.underlying_price + 25)
        self.assertLess(k, self.snap.underlying_price + 25 + 5)   # nearest listed strike

    def test_put_strike_below_spx_by_offset(self):
        k = self.s.select_strike(Right.PUT, self.snap, DAY, NEXT)
        self.assertLessEqual(k, self.snap.underlying_price - 25)
        self.assertGreater(k, self.snap.underlying_price - 25 - 5)

    def test_entry_builds_same_strike_calendar(self):
        dec = self.s.evaluate_entry(Right.CALL, self.snap, at(10, 0))
        self.assertTrue(dec.enter, dec.reasons)
        sp = dec.spread
        self.assertEqual(sp.short_leg.strike, sp.long_leg.strike)
        self.assertEqual((sp.short_leg.expiry, sp.long_leg.expiry), (DAY, NEXT))
        self.assertGreater(dec.quote.mid, 0)                       # opened for a debit
        self.assertIn("iv_ratio", dec.features)


class EntryConditionTests(unittest.TestCase):
    def test_no_entry_before_entry_time(self):
        s = CalendarSpreadStrategy(StrategyParams(entry_time="10:00"))
        dec = s.evaluate_entry(Right.CALL, sim_snapshot(at(9, 45)), at(9, 45))
        self.assertFalse(dec.enter)
        self.assertFalse(dec.checks["entry_window"])

    def test_no_entry_after_window(self):
        s = CalendarSpreadStrategy(StrategyParams(entry_time="10:00", entry_window_minutes=60))
        dec = s.evaluate_entry(Right.CALL, sim_snapshot(at(11, 5)), at(11, 5))
        self.assertFalse(dec.enter)

    def test_default_window_is_all_day_until_cutoff(self):
        s = CalendarSpreadStrategy(StrategyParams())            # 09:30, all day, 0DTE short leg
        start, end = s.entry_window(at(9, 30).date())
        self.assertEqual((start, end), (at(9, 30), at(15, 25)))  # 5 min before the 15:30 forced exit
        self.assertTrue(s.in_entry_window(at(14, 0)))
        self.assertFalse(s.in_entry_window(at(15, 26)))

    def test_stale_quotes_rejected(self):
        s = CalendarSpreadStrategy(StrategyParams(strike_offset_points=25), max_stale_s=5)
        snap = calendar_snapshot(at(10, 0), 3.0, 3.2, 14.0, 14.4, quote_ts=at(9, 59, 30))
        dec = s.evaluate_entry(Right.CALL, snap, at(10, 0))
        self.assertFalse(dec.enter)
        self.assertFalse(dec.checks["quotes_valid"])

    def test_crossed_quote_rejected(self):
        s = CalendarSpreadStrategy(StrategyParams(strike_offset_points=25))
        dec = s.evaluate_entry(Right.CALL, calendar_snapshot(at(10, 0), 3.4, 3.0, 14.0, 14.4), at(10, 0))
        self.assertFalse(dec.enter)
        self.assertFalse(dec.checks["quotes_valid"])

    def test_illiquid_leg_rejected(self):
        s = CalendarSpreadStrategy(StrategyParams(strike_offset_points=25, max_leg_width_pct=0.25))
        dec = s.evaluate_entry(Right.CALL, calendar_snapshot(at(10, 0), 2.0, 4.0, 14.0, 14.4), at(10, 0))
        self.assertFalse(dec.checks["liquidity"])

    def test_iv_ratio_filter(self):
        s = CalendarSpreadStrategy(StrategyParams(strike_offset_points=25, min_iv_ratio=1.5))
        dec = s.evaluate_entry(Right.CALL, calendar_snapshot(at(10, 0), 3.0, 3.2, 14.0, 14.4), at(10, 0))
        self.assertFalse(dec.checks["iv_term_structure"])

    def test_entry_limit_never_above_natural(self):
        s = CalendarSpreadStrategy(StrategyParams(strike_offset_points=25))
        dec = s.evaluate_entry(Right.CALL, calendar_snapshot(at(10, 0), 3.0, 3.2, 14.0, 14.4), at(10, 0))
        self.assertTrue(dec.enter, dec.reasons)
        self.assertEqual(s.entry_limit_price(dec.quote, 0), 11.1)   # mid = 14.2 - 3.1
        self.assertLessEqual(s.entry_limit_price(dec.quote, 50), dec.quote.natural_debit)


class ExitConditionTests(unittest.TestCase):
    def setUp(self):
        self.s = CalendarSpreadStrategy(StrategyParams(take_profit_pct=0.25, stop_loss_pct=0.30))
        self.pos = open_position(entry=10.0)

    def test_hold(self):
        d = self.s.evaluate_exit(self.pos, calendar_snapshot(at(11, 0), 3.0, 3.2, 13.0, 13.4), at(11, 0))
        self.assertEqual((d.exit, d.reason), (False, "HOLD"))

    def test_take_profit(self):
        d = self.s.evaluate_exit(self.pos, calendar_snapshot(at(12, 0), 1.0, 1.2, 13.6, 14.0), at(12, 0))
        self.assertEqual((d.exit, d.reason, d.urgent), (True, "TAKE_PROFIT", False))

    def test_dollar_take_profit_whichever_first(self):
        pos = open_position(entry=48.0)                        # +25% would need 60.00
        pos.params_snapshot["take_profit_usd"] = 500.0         # $500 after $2.20 fees -> 53.02
        hold = self.s.evaluate_exit(pos, calendar_snapshot(at(12, 0), 1.0, 1.2, 53.8, 54.2), at(12, 0))
        self.assertEqual((hold.exit, hold.reason), (False, "HOLD"))           # mark 52.90
        tp = self.s.evaluate_exit(pos, calendar_snapshot(at(12, 0), 1.0, 1.2, 54.0, 54.4), at(12, 0))
        self.assertEqual((tp.exit, tp.reason), (True, "TAKE_PROFIT"))          # mark 53.10
        self.assertEqual(CalendarSpreadStrategy.take_profit_level(48.0, 1, 2.2, pos.params_snapshot), 53.02)

    def test_stop_loss(self):
        d = self.s.evaluate_exit(self.pos, calendar_snapshot(at(12, 0), 5.0, 5.2, 11.6, 12.0), at(12, 0))
        self.assertEqual((d.exit, d.reason, d.urgent), (True, "STOP_LOSS", True))

    def test_time_exit_before_settlement(self):
        d = self.s.evaluate_exit(self.pos, calendar_snapshot(at(15, 30), 1.0, 1.2, 12.0, 12.4), at(15, 30))
        self.assertEqual((d.exit, d.reason), (True, "TIME_EXIT"))

    def test_no_mark_means_no_action(self):
        snap = calendar_snapshot(at(12, 0), None, None, 13.0, 13.4)
        d = self.s.evaluate_exit(self.pos, snap, at(12, 0))
        self.assertEqual((d.exit, d.reason), (False, "NO_VALID_MARK"))

    def test_urgent_exit_crosses_spread_on_last_attempt(self):
        d = self.s.evaluate_exit(self.pos, calendar_snapshot(at(12, 0), 5.0, 5.2, 11.6, 12.0), at(12, 0))
        self.assertEqual(self.s.exit_limit_price(d.quote, 2, urgent=True), d.quote.natural_credit)


if __name__ == "__main__":
    unittest.main()
