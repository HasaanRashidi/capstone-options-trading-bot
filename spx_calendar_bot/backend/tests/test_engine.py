"""End-to-end: full simulated sessions, safety behaviour, AI parameter guardrails."""
import csv
import json
import logging
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from spx_bot.ai_optimization.offline import AIRecommendationProvider, clip_to_bounds
from spx_bot.app import build_engine, run_engine
from spx_bot.core.config import EnvSettings, load_config
from spx_bot.safety import LiveTradingBlocked

logging.getLogger("spx_bot").setLevel(logging.CRITICAL + 1)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def cfg(self, run=None, strategy=None):
        r = {"output_dir": self.tmp.name}
        r.update(run or {})
        # mechanics tests: model filter off unless a test turns it on (the model has its own tests)
        return load_config(overrides={"run": r, "strategy": dict({"use_model": False, "decision_mode": "rules"}, **(strategy or {}))})

    def test_full_day_both_sides(self):
        s = run_engine(self.cfg(), "t_full")
        self.assertEqual(len(s["trades"]), 2)
        self.assertFalse(s["kill_switch"]["tripped"])
        self.assertEqual(s["open_positions"], [])
        self.assertGreater(s["reconciliations_ok"], 100)
        with open(Path(s["output_dir"]) / "trades.csv", newline="") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertEqual(r["data_source"], "SIMULATED")
            entry = datetime.fromisoformat(r["entry_time"]).time().strftime("%H:%M")
            self.assertTrue("09:30" <= entry <= "15:25", entry)          # inside entry window (cut off 5 min before exit)
            self.assertLessEqual(datetime.fromisoformat(r["exit_time"]).time().strftime("%H:%M"), "15:31")
        sides = {r["side"] for r in rows}
        self.assertEqual(sides, {"call", "put"})
        call = next(r for r in rows if r["side"] == "call")
        put = next(r for r in rows if r["side"] == "put")
        self.assertGreater(float(call["strike"]), float(put["strike"]))   # call above / put below SPX

    def test_ai_dataset_written(self):
        s = run_engine(self.cfg(), "t_ai")
        with open(Path(s["output_dir"]) / "ai_training_dataset.csv", newline="") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), len(s["trades"]))
        for col in ("p_take_profit_pct", "p_entry_time", "f_iv_ratio", "f_strike_dist_pct", "pnl_usd", "win"):
            self.assertIn(col, rows[0])

    def test_faults_trip_kill_switch_and_flatten(self):
        s = run_engine(self.cfg(run={"scenario": "faults"}, strategy={"mode": "call"}), "t_faults")
        self.assertTrue(s["kill_switch"]["tripped"])
        self.assertEqual(s["open_positions"], [])
        self.assertEqual(s["trades"][-1]["exit_reason"], "EMERGENCY_FLATTEN")
        self.assertGreater(s["data_rejections"], 0)
        halted_at = s["kill_switch"]["at"]
        for t in s["trades"]:                                  # nothing opened after the halt
            self.assertLess(datetime.fromisoformat(t["entry_time"]), halted_at)

    def test_live_configuration_refused_before_any_order(self):
        cfg = self.cfg()
        cfg.env = EnvSettings(trading_mode="live")
        eng = build_engine(cfg, "t_live")
        try:
            with self.assertRaises(LiveTradingBlocked):
                eng.start()
            self.assertEqual(eng.orders.history, [])
        finally:
            eng.rec.close()

    def test_overnight_calendar_1dte_2dte(self):
        s = run_engine(self.cfg(run={"num_days": 3}, strategy={"mode": "call", "front_dte": 1, "back_dte": 2,
                                                               "take_profit_pct": 0.6, "stop_loss_pct": 0.5}),
                       "t_overnight")
        self.assertTrue(s["trades"])
        first = s["trades"][0]
        self.assertNotEqual(first["entry_time"][:10], first["exit_time"][:10])
        self.assertFalse(s["kill_switch"]["tripped"])


class AIGuardrailTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def provider(self, params):
        path = Path(self.tmp.name) / "rec.json"
        path.write_text(json.dumps({"version": "test", "params": params}))
        return AIRecommendationProvider(self.cfg.strategy, str(path), self.cfg.param_bounds)

    def test_values_clipped_to_bounds(self):
        p, meta = self.provider({"take_profit_pct": 5.0, "entry_time": "09:00",
                                 "strike_offset_points": 500}).get_params(None)
        self.assertEqual(p.take_profit_pct, 1.0)
        self.assertEqual(p.entry_time, "09:30")
        self.assertEqual(p.strike_offset_points, 75)
        self.assertEqual(meta["source"], "ai_recommendation")

    def test_ai_cannot_touch_risk_settings(self):
        p, meta = self.provider({"max_daily_loss_usd": 1e9, "take_profit_pct": 0.3}).get_params(None)
        self.assertEqual(p.take_profit_pct, 0.3)
        self.assertTrue(any("non-tunable" in n for n in meta["guardrail_notes"]))

    def test_invalid_recommendation_falls_back_to_baseline(self):
        p, meta = self.provider({"front_dte": 2, "back_dte": 1}).get_params(None)  # long leg before short leg
        self.assertEqual(p, self.cfg.strategy)
        self.assertIn("fallback", meta["version"])

    def test_missing_file_falls_back(self):
        prov = AIRecommendationProvider(self.cfg.strategy, "does_not_exist.json", self.cfg.param_bounds)
        self.assertEqual(prov.get_params(None)[0], self.cfg.strategy)

    def test_clip_helper(self):
        out, notes = clip_to_bounds({"front_dte": 0.6}, {"front_dte": [0, 2]})
        self.assertEqual(out["front_dte"], 1)


if __name__ == "__main__":
    unittest.main()
