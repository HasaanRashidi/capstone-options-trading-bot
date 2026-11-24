"""Yahoo Finance provider (offline: a fake fetcher stands in for yfinance)."""
import unittest
from datetime import date, datetime

from spx_bot.core.clock import SimClock
from spx_bot.core.models import DataSource, Right
from spx_bot.core.pricing import bs_price, year_fraction
from spx_bot.data_input.validation import validate_quote
from spx_bot.data_input.yahoo_delayed import YahooDelayedProvider

NOW = datetime(2026, 11, 20, 10, 0)
FRONT, BACK = date(2026, 11, 20), date(2026, 11, 23)


class FakeYahoo:
    def __init__(self):
        self.calls = 0

    def expiries(self):
        return ["2026-11-20", "2026-11-23", "2026-11-24"]

    def spot(self):
        return 7175.0

    def chain(self, expiry):
        self.calls += 1
        yy = expiry[2:4] + expiry[5:7] + expiry[8:10]
        fair = round(bs_price(7175.0, 7200.0, year_fraction(NOW, date.fromisoformat(expiry)), 0.2, Right.CALL), 1)
        return [
            {"symbol": f"SPXW{yy}C07200000", "bid": fair - 0.2, "ask": fair + 0.2, "last": fair, "iv": 1e-5},
            {"symbol": f"SPX{yy}C07200000", "bid": 30.0, "ask": 31.0, "last": 30.5, "iv": 0.2},    # AM-settled root
            {"symbol": f"SPXW{yy}P07150000", "bid": 0.0, "ask": 0.0, "last": 5.0, "iv": 1e-5},     # no market
            {"symbol": f"SPXW{yy}C09000000", "bid": 0.0, "ask": 0.05, "last": 0.05, "iv": 0.5},    # far OTM
        ]


class YahooProviderTests(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock(NOW)
        self.fake = FakeYahoo()
        self.p = YahooDelayedProvider(self.clock, fetcher=self.fake)
        self.p.connect()

    def test_spxw_only_and_labelled_delayed_real(self):
        snap = self.p.get_chain_snapshot([FRONT, BACK], width_points=100)
        self.assertEqual(snap.source, DataSource.DELAYED_REAL)
        self.assertTrue(all(k.startswith("SPXW") for k in snap.quotes))
        self.assertIsNotNone(snap.get(FRONT, 7200.0, Right.CALL))

    def test_zero_quotes_are_missing_and_iv_delta_recomputed(self):
        snap = self.p.get_chain_snapshot([FRONT], width_points=2000)
        self.assertIsNone(snap.get(FRONT, 7150.0, Right.PUT).bid)            # 0/0 after hours -> missing
        q = snap.get(FRONT, 7200.0, Right.CALL)
        self.assertAlmostEqual(q.iv, 0.2, delta=0.02)                        # Yahoo's ~0 IV replaced
        self.assertTrue(0 < q.delta < 0.5)

    def test_quotes_stamped_with_bot_clock_and_validated(self):
        q = self.p.get_chain_snapshot([FRONT], width_points=100).get(FRONT, 7200.0, Right.CALL)
        self.assertEqual(q.timestamp, NOW)
        self.assertEqual(validate_quote(q, NOW, 240), [])

    def test_downloads_are_cached(self):
        self.p.get_chain_snapshot([FRONT, BACK])
        self.p.get_chain_snapshot([FRONT, BACK])
        self.assertEqual(self.fake.calls, 2)                                 # one per expiry, not per request

    def test_failures_become_connection_errors(self):
        class Broken(FakeYahoo):
            def expiries(self):
                raise RuntimeError("HTTP 429 Too Many Requests")
        p = YahooDelayedProvider(self.clock, fetcher=Broken())
        with self.assertRaises(ConnectionError):
            p.connect()


if __name__ == "__main__":
    unittest.main()
