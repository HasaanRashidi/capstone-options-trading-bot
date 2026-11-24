import math
import unittest
from datetime import date, datetime

from spx_bot.core.models import Right, round_to_tick
from spx_bot.core.pricing import bs_price, implied_vol, year_fraction


class PricingTests(unittest.TestCase):
    def test_put_call_parity(self):
        S, K, T, v, r, q = 7700, 7725, 1 / 365, 0.15, 0.04, 0.013
        c = bs_price(S, K, T, v, Right.CALL, r, q)
        p = bs_price(S, K, T, v, Right.PUT, r, q)
        self.assertAlmostEqual(c - p, S * math.exp(-q * T) - K * math.exp(-r * T), places=6)

    def test_implied_vol_round_trip(self):
        price = bs_price(7700, 7750, 2 / 365, 0.17, Right.CALL)
        self.assertAlmostEqual(implied_vol(price, 7700, 7750, 2 / 365, Right.CALL), 0.17, places=4)

    def test_implied_vol_rejects_impossible_price(self):
        self.assertIsNone(implied_vol(0.01, 7700, 7600, 1 / 365, Right.CALL))  # below intrinsic

    def test_expiry_value_is_intrinsic(self):
        # Lecture 3: SPX closes at 7753.4, 7750 call pays 3.40 (x100 = $340)
        self.assertAlmostEqual(bs_price(7753.4, 7750, 0, 0.2, Right.CALL), 3.4, places=6)
        self.assertEqual(bs_price(7700.01, 7700, 0, 0.2, Right.PUT), 0.0)

    def test_year_fraction_to_4pm_settlement(self):
        yf = year_fraction(datetime(2026, 11, 16, 15, 0), date(2026, 11, 16))
        self.assertAlmostEqual(yf, 3600 / (365 * 24 * 3600))

    def test_tick_rounding(self):
        self.assertEqual(round_to_tick(13.83), 13.85)
        self.assertEqual(round_to_tick(13.83, mode="down"), 13.80)
        self.assertEqual(round_to_tick(13.81, mode="up"), 13.85)


if __name__ == "__main__":
    unittest.main()
