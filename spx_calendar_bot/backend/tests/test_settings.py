"""User settings from the app's Settings page: whitelist, ranges, persistence, merge into the config."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from spx_bot.core import user_settings
from spx_bot.core.config import load_config


class UserSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "user_settings.json"
        self.patches = [mock.patch.object(user_settings, "PATH", self.path),
                        mock.patch.dict(os.environ, {"SPXBOT_NO_USER_SETTINGS": ""})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_saved_settings_are_used_by_the_next_session(self):
        user_settings.save({"risk_per_trade_pct": 0.02, "max_trades_per_day": 2, "max_daily_loss_usd": 1000})
        cfg = load_config()
        self.assertEqual(cfg.strategy.ai_risk_per_trade_pct, 0.02)
        self.assertEqual(cfg.strategy.ai_max_trades_per_day, 2)
        self.assertEqual(cfg.risk.max_daily_loss_usd, 1000)

    def test_only_whitelisted_values_in_range(self):
        with self.assertRaises(ValueError):
            user_settings.save({"risk_per_trade_pct": 0.5})           # above 10 %
        with self.assertRaises(ValueError):
            user_settings.save({"trading_mode": "live"})              # not a user setting
        with self.assertRaises(ValueError):
            user_settings.save({"max_trades_per_day": "lots"})
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
