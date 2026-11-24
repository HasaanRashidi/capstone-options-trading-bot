"""Safety: paper-only guards, error-rate kill switch, rate limiting, pre-trade checks."""
import unittest
from datetime import timedelta

from spx_bot.core.clock import SimClock
from spx_bot.core.config import EnvSettings, RiskLimits
from spx_bot.safety import (ErrorRateMonitor, KillSwitch, LiveTradingBlocked, RateLimiter,
                                    RiskManager, assert_paper_account, assert_paper_environment)
from spx_bot.core.models import CalendarSpread, Right

from tests.helpers import DAY, NEXT, at, open_position


class PaperOnlyGuardTests(unittest.TestCase):
    def test_paper_sim_ok(self):
        assert_paper_environment(EnvSettings(), "paper_sim")

    def test_live_mode_blocked(self):
        with self.assertRaises(LiveTradingBlocked):
            assert_paper_environment(EnvSettings(trading_mode="live"), "paper_sim")

    def test_live_ports_blocked(self):
        for port in (7496, 4001):
            with self.assertRaises(LiveTradingBlocked):
                assert_paper_environment(EnvSettings(ibkr_port=port), "ibkr_paper")

    def test_non_paper_account_blocked(self):
        with self.assertRaises(LiveTradingBlocked):
            assert_paper_environment(EnvSettings(ibkr_port=7497, ibkr_account_id="U1234567"), "ibkr_paper")
        assert_paper_environment(EnvSettings(ibkr_port=7497, ibkr_account_id="DU1234567"), "ibkr_paper")

    def test_connected_account_must_report_paper(self):
        with self.assertRaises(LiveTradingBlocked):
            assert_paper_account({"account_id": "U1234567", "is_paper": False})
        assert_paper_account({"account_id": "DU1234567", "is_paper": True})


class MonitorTests(unittest.TestCase):
    def test_error_rate_above_5_percent_trips(self):
        m = ErrorRateMonitor(0.05, 60, 10, 99)
        t = at(11, 0)
        for i in range(19):
            m.record(t + timedelta(seconds=i), True)
        m.record(t + timedelta(seconds=19), False)
        self.assertIsNone(m.check(t + timedelta(seconds=20)))        # 1/20 = 5 % -> not above 5 %
        m.record(t + timedelta(seconds=21), False)
        self.assertIn("error rate", m.check(t + timedelta(seconds=22)))  # 2/21 = 9.5 %

    def test_old_errors_leave_the_window(self):
        m = ErrorRateMonitor(0.05, 60, 10, 99)
        t = at(11, 0)
        for i in range(10):
            m.record(t, i != 0)
        self.assertIsNotNone(m.check(t))
        for i in range(10):
            m.record(t + timedelta(seconds=90), True)
        self.assertIsNone(m.check(t + timedelta(seconds=90)))

    def test_consecutive_failures_trip(self):
        m = ErrorRateMonitor(0.05, 60, 10, 3)
        for _ in range(3):
            m.record(at(11, 0), False)
        self.assertIn("consecutive", m.check(at(11, 0)))

    def test_rate_limiter_caps_requests_per_second(self):
        clock = SimClock(at(11, 0))
        rl = RateLimiter(40)
        for _ in range(100):
            rl.acquire(clock)
        self.assertGreaterEqual((clock.now() - at(11, 0)).total_seconds(), 2.0)   # 100 req at 40/s

    def test_kill_switch_latches_first_reason(self):
        k = KillSwitch()
        self.assertTrue(k.trip("first", at(11, 0)))
        self.assertFalse(k.trip("second", at(11, 1)))
        self.assertEqual(k.reason, "first")


class PreTradeTests(unittest.TestCase):
    def setUp(self):
        self.rm = RiskManager(RiskLimits(max_debit_usd_per_trade=2000, max_daily_loss_usd=1000))
        self.spread = CalendarSpread(Right.CALL, 7725.0, DAY, NEXT)

    def check(self, **kw):
        args = dict(spread=self.spread, quantity=1, limit_price=12.0, open_positions=[],
                    day_pnl=0.0, kill_switch=KillSwitch())
        args.update(kw)
        return self.rm.pre_trade_check(**args)

    def test_approved(self):
        self.assertEqual(self.check(), [])

    def test_duplicate_position_rejected(self):
        self.assertTrue(any("duplicate" in f for f in self.check(open_positions=[open_position()])))

    def test_max_debit(self):
        self.assertTrue(any("debit" in f for f in self.check(limit_price=25.0)))

    def test_daily_loss_limit(self):
        self.assertTrue(any("daily loss" in f for f in self.check(day_pnl=-1000.0)))

    def test_kill_switch_blocks_entries(self):
        k = KillSwitch()
        k.trip("test", at(11, 0))
        self.assertTrue(any("kill switch" in f for f in self.check(kill_switch=k)))


if __name__ == "__main__":
    unittest.main()
