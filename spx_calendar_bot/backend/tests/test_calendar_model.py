"""Math model: vectorized pricing, probability of profit / expected value, TP/SL optimisation."""
import unittest
from datetime import date, datetime

import numpy as np

from spx_bot.core.config import StrategyParams
from spx_bot.core.models import Right
from spx_bot.core.pricing import bs_price
from spx_bot.execution.calendar_model import CalendarModel, bs_vec
from spx_bot.execution.strategy import CalendarSpreadStrategy

from tests.helpers import at, sim_snapshot

NOW = datetime(2026, 11, 16, 10, 0)
FRONT, BACK = date(2026, 11, 16), date(2026, 11, 17)


def evaluate(model, **kw):
    args = dict(right=Right.CALL, strike=7725.0, spot=7700.0, now=NOW, front_expiry=FRONT, back_expiry=BACK,
                front_iv=0.15, back_iv=0.15, entry_price=15.0, take_profit_pct=0.25, stop_loss_pct=0.30,
                exit_at=datetime(2026, 11, 16, 15, 30), exit_slippage=0.2, fees_usd=4.4)
    args.update(kw)
    return model.evaluate(**args)


class CalendarModelTests(unittest.TestCase):
    def test_vectorized_black_scholes_matches_scalar(self):
        S = np.array([7600.0, 7700.0, 7800.0])
        for right in (Right.CALL, Right.PUT):
            vec = bs_vec(S, 7725, 1 / 365, 0.16, right)
            for s, v in zip(S, vec):
                self.assertAlmostEqual(v, bs_price(s, 7725, 1 / 365, 0.16, right), places=4)

    def test_outputs_are_probabilities(self):
        r = evaluate(CalendarModel(paths=1500))
        self.assertTrue(0 <= r.pop <= 1)
        self.assertAlmostEqual(r.p_take_profit + r.p_stop_loss + r.p_time_exit, 1.0, places=6)
        self.assertGreater(r.expected_move, 0)

    def test_optimised_exits_are_at_least_as_good(self):
        m = CalendarModel(paths=1500)
        fixed = evaluate(m)
        best = evaluate(m, optimize_exits=True)
        self.assertGreaterEqual(best.ev_usd, fixed.ev_usd - 1e-9)
        self.assertEqual(best.grid_tested, 49)

    def test_more_movement_hurts_a_calendar(self):
        calm = evaluate(CalendarModel(paths=1500, vol_ratio=0.7), strike=7700.0)
        wild = evaluate(CalendarModel(paths=1500, vol_ratio=1.3), strike=7700.0)
        self.assertGreater(calm.ev_usd, wild.ev_usd)

    def test_costs_reduce_expected_value(self):
        m = CalendarModel(paths=1500)
        self.assertGreater(evaluate(m, exit_slippage=0.0, fees_usd=0.0).ev_usd,
                           evaluate(m, exit_slippage=0.5, fees_usd=20.0).ev_usd)

    def test_strategy_skips_trades_with_poor_odds(self):
        s = CalendarSpreadStrategy(StrategyParams(min_pop=0.99))
        dec = s.evaluate_entry(Right.CALL, sim_snapshot(at(10, 0)), at(10, 0))
        self.assertFalse(dec.enter)
        self.assertFalse(dec.checks["model_edge"])
        self.assertIn("probability of profit", " ".join(dec.reasons))

    def test_model_result_and_chosen_exits_reported(self):
        s = CalendarSpreadStrategy(StrategyParams(min_pop=0.0, min_ev_usd=-1e9))
        dec = s.evaluate_entry(Right.PUT, sim_snapshot(at(10, 0)), at(10, 0))
        self.assertTrue(dec.enter, dec.reasons)
        self.assertIsNotNone(dec.model)
        self.assertIn("model_pop", dec.features)
        self.assertIn(dec.model.take_profit_pct, (0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50))


if __name__ == "__main__":
    unittest.main()
