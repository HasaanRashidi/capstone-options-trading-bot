"""Cboe delayed-feed parsing (offline: uses a fake fetcher, no internet needed)."""
import json
import unittest
from datetime import date, datetime

from spx_bot.core.clock import SimClock, utc_to_eastern
from spx_bot.data_input.base import DataUnavailableError
from spx_bot.data_input.cboe_delayed import CboeDelayedProvider, parse_occ_symbol
from spx_bot.core.models import DataSource, Right


def fake_feed(options, ts="2026-11-19 15:30:00", spot=7175.83):
    doc = {"timestamp": ts, "symbol": "_SPX", "data": {"current_price": spot, "options": options}}
    return lambda: json.dumps(doc).encode()


OPTS = [
    {"option": "SPXW261120C07200000", "bid": 40.4, "ask": 40.7, "iv": 0.328, "delta": 0.45},
    {"option": "SPXW261123C07200000", "bid": 63.8, "ask": 64.2, "iv": 0.24, "delta": 0.47},
    {"option": "SPXW261120P07150000", "bid": 0.0, "ask": 0.0, "iv": 0.0, "delta": -0.4},    # no market
    {"option": "SPX261120C07200000", "bid": 41.0, "ask": 42.0, "iv": 0.3, "delta": 0.45},    # AM-settled root
    {"option": "SPXW261120C07900000", "bid": 0.0, "ask": 0.05, "iv": 0.5, "delta": 0.0},    # far OTM
]


class CboeTests(unittest.TestCase):
    def provider(self, options=OPTS, **kw):
        p = CboeDelayedProvider(SimClock(datetime(2026, 11, 19, 10, 0)), fetcher=fake_feed(options, **kw))
        p.connect()
        return p

    def test_parse_occ_symbol(self):
        self.assertEqual(parse_occ_symbol("SPXW261120C07175000"), ("SPXW", date(2026, 11, 20), Right.CALL, 7175.0))
        self.assertEqual(parse_occ_symbol("SPXW261120P07172500")[3], 7172.5)
        self.assertIsNone(parse_occ_symbol("garbage"))

    def test_quotes_are_delayed_real_and_spxw_only(self):
        snap = self.provider().get_chain_snapshot([date(2026, 11, 20), date(2026, 11, 23)], width_points=1000)
        self.assertEqual(snap.source, DataSource.DELAYED_REAL)
        self.assertTrue(all(k.startswith("SPXW") for k in snap.quotes))
        q = snap.get(date(2026, 11, 20), 7200.0, Right.CALL)
        self.assertEqual((q.bid, q.ask, q.iv, q.source), (40.4, 40.7, 0.328, DataSource.DELAYED_REAL))

    def test_no_offer_becomes_missing_quote(self):
        snap = self.provider().get_chain_snapshot([date(2026, 11, 20)], width_points=1000)
        q = snap.get(date(2026, 11, 20), 7150.0, Right.PUT)
        self.assertIsNone(q.bid)
        self.assertIsNone(q.iv)
        self.assertEqual(snap.get(date(2026, 11, 20), 7900.0, Right.CALL).bid, 0.0)  # bid 0 / ask 0.05 is valid

    def test_timestamp_is_eastern_minus_delay(self):
        p = self.provider(ts="2026-11-19 15:30:00")       # 15:30 UTC = 10:30 EST
        self.assertEqual(p.file_timestamp_et, datetime(2026, 11, 19, 10, 30))
        self.assertEqual(p.get_underlying_price()[1], datetime(2026, 11, 19, 10, 15))

    def test_width_filter_keeps_explicit_strikes(self):
        snap = self.provider().get_chain_snapshot([date(2026, 11, 20)], strikes=[7900.0], width_points=50)
        self.assertIsNotNone(snap.get(date(2026, 11, 20), 7900.0, Right.CALL))
        self.assertIsNotNone(snap.get(date(2026, 11, 20), 7200.0, Right.CALL))

    def test_bad_feed_raises_data_unavailable(self):
        p = CboeDelayedProvider(SimClock(datetime(2026, 11, 19, 10, 0)), fetcher=lambda: b"{not json")
        with self.assertRaises(DataUnavailableError):
            p.connect()

    def test_dst_conversion(self):
        self.assertEqual(utc_to_eastern(datetime(2026, 7, 1, 14, 0)), datetime(2026, 7, 1, 10, 0))   # EDT
        self.assertEqual(utc_to_eastern(datetime(2026, 12, 1, 15, 0)), datetime(2026, 12, 1, 10, 0))  # EST


if __name__ == "__main__":
    unittest.main()
