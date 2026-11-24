"""Module integration: AI engine -> safety validator, manual controls, kill switch, performance."""
import json
import logging
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from spx_bot.ai_optimization.engine import MarketContext, MockAIEngine
from spx_bot.app import build_engine, run_built_engine
from spx_bot.core.config import StrategyParams, load_config
from spx_bot.execution.controls import ControlChannel, QueueControlChannel
from spx_bot.safety import ParameterSafetyValidator
from spx_bot.performance.analyzer import DefaultPerformanceAnalyzer

logging.getLogger("spx_bot").setLevel(logging.CRITICAL + 1)
BOUNDS = load_config().param_bounds


class TimedControls(ControlChannel):
    """Test double: delivers each command once the bot's clock reaches its time."""

    def __init__(self, engine, schedule):
        self.engine, self.schedule = engine, sorted(schedule, key=lambda x: x[0])

    def _due(self):
        now = self.engine.clock.now()
        return [c for t, c in self.schedule if t <= now]

    def poll(self):
        due = self._due()
        self.schedule = self.schedule[len(due):]
        return due

    def has_kill(self):
        return any(c["type"] == "kill" for c in self._due())


def at(h, m):
    return datetime(2026, 11, 16, h, m)


class ParameterSafetyTests(unittest.TestCase):
    def setUp(self):
        self.v = ParameterSafetyValidator(BOUNDS)
        self.p = StrategyParams()

    def test_out_of_bounds_and_step_are_clipped(self):
        r = self.v.validate(self.p, {"take_profit_pct": 5.0}, "AI")
        self.assertTrue(r.approved)
        self.assertAlmostEqual(r.applied["take_profit_pct"], 0.40)      # bound 1.0, then max step +0.15
        self.assertEqual({c["check"] for c in r.checks if c["status"] == "CLIPPED"},
                         {"within_bounds", "max_change_per_update"})

    def test_risk_settings_cannot_be_changed(self):
        r = self.v.validate(self.p, {"max_daily_loss_usd": 1e9}, "AI")
        self.assertIn("max_daily_loss_usd", r.rejected)
        self.assertEqual(r.applied, {})

    def test_inconsistent_set_rejected(self):
        r = self.v.validate(self.p, {"front_dte": 1, "back_dte": 1}, "AI")
        self.assertFalse(r.approved)

    def test_entry_time_in_past_refused(self):
        r = self.v.validate(self.p, {"entry_time": "10:30"}, "AI", now=at(11, 0))
        self.assertIn("entry_time", r.rejected)
        r2 = self.v.validate(self.p, {"entry_time": "11:30"}, "AI", now=at(11, 0))
        self.assertEqual(r2.applied.get("entry_time"), "11:30")

    def test_update_rate_limit(self):
        v = ParameterSafetyValidator(BOUNDS, max_updates_per_session=1)
        v.validate(self.p, {"take_profit_pct": 0.3}, "AI")
        self.assertFalse(v.validate(self.p, {"take_profit_pct": 0.35}, "AI").approved)


class MockAITests(unittest.TestCase):
    def ctx(self, **kw):
        base = dict(timestamp=at(10, 0), data_source="SIMULATED", spot=7700, session_open_spot=7700,
                    ret_since_open_pct=0.0, front_expiry="2026-11-16", back_expiry="2026-11-17",
                    front_atm_iv=0.15, back_atm_iv=0.14, iv_ratio=1.07, expected_move_points=40.0,
                    realized_vol=None, minutes_to_close=360)
        base.update(kw)
        return MarketContext(**base)

    def test_suggestion_is_explained(self):
        s = MockAIEngine().suggest(self.ctx(), StrategyParams(), [])
        self.assertEqual(s.changes["strike_offset_points"], 15)          # 0.35 x 40 -> nearest 5
        self.assertTrue(all(k in s.rationale for k in s.changes))

    def test_large_move_delays_entry(self):
        s = MockAIEngine().suggest(self.ctx(ret_since_open_pct=-1.5), StrategyParams(), [])
        self.assertEqual(s.changes["entry_time"], "10:30")

    def test_weekend_gap_ignores_iv_ratio(self):
        weekday = MockAIEngine().suggest(self.ctx(iv_ratio=0.6), StrategyParams(), [])
        self.assertEqual(weekday.changes.get("back_dte"), 2)
        friday = MockAIEngine().suggest(self.ctx(iv_ratio=0.6, front_expiry="2026-11-20", back_expiry="2026-11-23"),
                                        StrategyParams(), [])
        self.assertNotIn("back_dte", friday.changes)
        self.assertNotIn("take_profit_pct", friday.changes)


class PerformanceTests(unittest.TestCase):
    def test_metrics(self):
        trades = [{"pnl_usd": 300, "trade_date": "2026-11-16", "return_on_risk": 0.2},
                  {"pnl_usd": -100, "trade_date": "2026-11-16", "return_on_risk": -0.07},
                  {"pnl_usd": -250, "trade_date": "2026-11-17", "return_on_risk": -0.18}]
        m = DefaultPerformanceAnalyzer(25000).compute(trades, [], [0, 300, 200, -50])
        self.assertEqual(m["realized_pnl"], -50)
        self.assertAlmostEqual(m["win_rate"], 0.333)
        self.assertEqual(m["profit_factor"], round(300 / 350, 2))
        self.assertEqual(m["max_drawdown_usd"], -350)
        self.assertIsNone(m["sharpe_daily"])                          # < 5 trading days
        days = [{"pnl_usd": p, "trade_date": f"2026-11-{16 + i}", "return_on_risk": p / 1500}
                for i, p in enumerate([300, -100, 200, -50, 150])]
        self.assertIsNotNone(DefaultPerformanceAnalyzer(25000).compute(days, [], [])["sharpe_daily"])


class ControlsEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, schedule, run=None, strategy=None):
        r = {"output_dir": self.tmp.name, "scenario": "calm"}
        r.update(run or {})
        cfg = load_config(overrides={"run": r, "strategy": dict({"mode": "call", "use_model": False, "decision_mode": "rules", "entry_time": "10:00", "entry_window_minutes": 60},  # schedules assume 10:00-11:00
                                                                    **(strategy or {}))})
        eng = build_engine(cfg, "ctl")
        eng.controls = TimedControls(eng, schedule)
        s = run_built_engine(eng, cfg)
        return eng, s

    def test_pause_blocks_automatic_entries(self):
        eng, s = self.run_with([(at(9, 31), {"type": "pause"})])
        self.assertEqual(s["trades"], [])
        self.assertTrue(eng.paused)

    def test_manual_entry_and_exit(self):
        eng, s = self.run_with([(at(9, 31), {"type": "pause"}),
                                (at(11, 30), {"type": "enter", "side": "put"}),
                                (at(12, 0), {"type": "exit", "side": "put"})])
        self.assertEqual(len(s["trades"]), 1)
        t = s["trades"][0]
        self.assertEqual((t["side"], t["exit_reason"]), ("put", "MANUAL_EXIT"))
        self.assertTrue(t["entry_time"].startswith("2026-11-16 11:30"))

    def test_kill_switch_flattens_and_blocks(self):
        eng, s = self.run_with([(at(10, 30), {"type": "kill"}),
                                (at(10, 31), {"type": "enter", "side": "put"})])
        self.assertTrue(s["kill_switch"]["tripped"])
        self.assertIn("MANUAL KILL SWITCH", s["kill_switch"]["reason"])
        self.assertEqual(s["open_positions"], [])
        self.assertEqual(len(s["trades"]), 1)                          # only the 10:00 trade, flattened
        self.assertEqual(s["trades"][0]["exit_reason"], "EMERGENCY_FLATTEN")

    def test_manual_parameter_change_is_safety_checked(self):
        eng, s = self.run_with([(at(9, 31), {"type": "set_params", "params": {"take_profit_pct": 5.0}})],
                               run={"ai_engine": "none"})
        self.assertAlmostEqual(eng.params.take_profit_pct, 0.40)
        checks = [json.loads(l) for l in open(Path(s["output_dir"]) / "safety_checks.jsonl")]
        self.assertTrue(any(c["kind"] == "PARAMETER_CHANGE" and c["source"].startswith("MANUAL") for c in checks))

    def test_operator_override_beats_ai(self):
        eng, s = self.run_with([(at(9, 31), {"type": "set_params", "params": {"take_profit_pct": 0.30}})])
        self.assertAlmostEqual(eng.params.take_profit_pct, 0.30)          # AI (wants 0.18) may not undo it
        ai = [json.loads(l) for l in open(Path(s["output_dir"]) / "ai_suggestions.jsonl")]
        self.assertIn("take_profit_pct", ai[0]["validation"]["rejected"])
        self.assertTrue(any(c["check"] == "operator_override" for c in ai[0]["validation"]["checks"]))

    def test_ai_suggestions_recorded_and_open_trades_keep_rules(self):
        eng, s = self.run_with([], strategy={"mode": "both"})
        ai = [json.loads(l) for l in open(Path(s["output_dir"]) / "ai_suggestions.jsonl")]
        self.assertTrue(ai)
        self.assertEqual(ai[0]["engine"], "MockAIEngine")
        for t in s["trades"]:                    # each trade reports the TP it was opened with
            self.assertNotEqual(t["take_profit_pct"], "")

    def test_queue_control_channel(self):
        ch = QueueControlChannel()
        ch.send({"type": "pause"})
        ch.send({"type": "kill"})
        self.assertTrue(ch.has_kill())
        self.assertEqual([c["type"] for c in ch.poll()], ["pause", "kill"])
        self.assertEqual(ch.poll(), [])
        for bad in ({"type": "rm -rf"}, {"type": "enter", "side": "both"}, {"type": "set_params"}):
            with self.assertRaises(ValueError):
                ch.send(bad)


if __name__ == "__main__":
    unittest.main()
