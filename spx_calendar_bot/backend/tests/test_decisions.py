"""Autonomous trade decisions: call/put/no-trade choice, sizing, dynamic exits, and the Safety limits
that no decision engine can override."""
import logging
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import select

from spx_bot.ai_optimization.decisions import (EntryContext, EntryPlan, ExitAdvice, PositionContext,
                                               RuleBasedDecisionEngine, SideCandidate, TradeDecisionEngine,
                                               make_decision_engine)
from spx_bot.app import build_engine, run_built_engine
from spx_bot.core.config import StrategyParams, load_config
from spx_bot.core.models import Right
from spx_bot.execution.strategy import CalendarSpreadStrategy
from spx_bot.persistence import AccountStore, Database
from spx_bot.persistence.models import PositionRecord, TradeDecisionRecord
from spx_bot.safety import ParameterSafetyValidator

from tests.helpers import at, calendar_snapshot, open_position

logging.getLogger("spx_bot").setLevel(logging.CRITICAL + 1)
NOW = datetime(2026, 11, 16, 11, 0)
LIMITS = {"max_contracts": 5, "max_debit_usd": 4000, "hard_stop_pct": 0.5, "max_exposure_pct": 0.6}


def res(ev, pop=0.55, tp=0.25, sl=0.30):
    return SimpleNamespace(ev_usd=ev, pop=pop, take_profit_pct=tp, stop_loss_pct=sl, p_take_profit=0.4,
                           p_stop_loss=0.2)


def cand(side, ev, pop=0.55, debit=15.0, tradable=True):
    return SideCandidate(side=side, tradable=tradable, blockers=[] if tradable else ["debit outside range"],
                         spread_key=f"CAL {side.upper()} 7700", strike=7725.0 if side == "call" else 7675.0,
                         debit=debit, combo_width=1.0,
                         evaluate=(lambda vr, tps, sls: res(ev, pop)) if tradable else None)


def ctx(call_ev=10.0, put_ev=30.0, ret=0.0, rv=None, iv=0.15, minutes_left=270, since_open=90, equity=10_000,
        recent=None, **cands):
    c = {"call": cands.get("call") or cand("call", call_ev), "put": cands.get("put") or cand("put", put_ev)}
    return EntryContext(timestamp=NOW, spot=7700.0, ret_since_open_pct=ret, expected_move_points=20.0,
                        realized_vol=rv, implied_vol=iv, minutes_to_exit=minutes_left, candidates=c, equity=equity,
                        buying_power=equity, open_risk_usd=0.0, trades_today=0, recent_trades=recent or [],
                        limits=LIMITS, params=StrategyParams().to_dict(), minutes_since_open=since_open)


def pos_ctx(mark, entry=10.0, peak=None, hold=None, tp=0.25, sl=0.30, minutes_left=200):
    return PositionContext(timestamp=NOW, position_id="T1", side="call", strike=7725.0, quantity=1,
                           entry_price=entry, mark=mark, peak_mark=peak or max(mark, entry),
                           pnl_usd=(mark - entry) * 100 - 2.2, pnl_pct=(mark - entry) / entry, exit_cost_usd=52.2,
                           minutes_held=60, minutes_to_exit=minutes_left, spot=7700.0, take_profit_pct=tp,
                           stop_loss_pct=sl, hard_stop_pct=0.5, hold=hold)


class EntryDecisionTests(unittest.TestCase):
    def setUp(self):
        self.e = RuleBasedDecisionEngine()

    def test_picks_side_with_best_expected_value(self):
        plan = self.e.decide_entry(ctx(call_ev=10, put_ev=30))
        self.assertEqual((plan.action, plan.side), ("PUT", "put"))
        self.assertGreaterEqual(plan.quantity, 1)
        self.assertIn("put calendar", plan.reasons[0])
        self.assertIn("not a guarantee", plan.reasons[0])
        self.assertIn("call", plan.scores)

    def test_trend_favours_the_call_side_when_spx_rises(self):
        up = self.e.decide_entry(ctx(call_ev=20, put_ev=20, ret=0.3))       # +23 pts vs 20 pt expected move
        down = self.e.decide_entry(ctx(call_ev=20, put_ev=20, ret=-0.3))
        self.assertEqual((up.action, down.action), ("CALL", "PUT"))
        self.assertTrue(any("favours the call side" in r for r in up.reasons))

    def test_no_trade_when_expected_value_negative(self):
        plan = self.e.decide_entry(ctx(call_ev=-40, put_ev=-20))
        self.assertEqual((plan.action, plan.code), ("NO_TRADE", "NEGATIVE_EV"))
        self.assertIn("expected $-20", plan.reasons[0])

    def test_no_trade_too_late_or_too_volatile(self):
        self.assertEqual(self.e.decide_entry(ctx(minutes_left=60)).code, "TOO_LATE")
        self.assertEqual(self.e.decide_entry(ctx(rv=0.30, iv=0.15)).code, "HIGH_REALIZED_VOL")
        # realized vol from only 10 minutes of data is ignored
        self.assertEqual(self.e.decide_entry(ctx(rv=0.30, iv=0.15, since_open=10)).action, "PUT")

    def test_no_trade_without_candidates_or_after_two_losses(self):
        plan = self.e.decide_entry(ctx(call=cand("call", 0, tradable=False), put=cand("put", 0, tradable=False)))
        self.assertEqual(plan.code, "NO_CANDIDATE")
        losses = [{"pnl_usd": -300, "exit_time": "2026-11-16 10:40:00"}, {"pnl_usd": -200, "exit_time": "2026-11-16 10:50:00"}]
        self.assertEqual(self.e.decide_entry(ctx(recent=losses)).code, "COOLDOWN")

    def test_position_size_follows_the_risk_budget(self):
        self.assertEqual(self.e.decide_entry(ctx(equity=10_000)).quantity, 1)     # $500 budget, ~$454 risk
        self.assertEqual(self.e.decide_entry(ctx(equity=100_000)).quantity, 2)    # capped by Safety: $4,000 max debit / trade
        small = self.e.decide_entry(ctx(equity=2_000))                            # $100 budget
        self.assertEqual((small.action, small.code), ("NO_TRADE", "TOO_LARGE"))


class ExitDecisionTests(unittest.TestCase):
    def setUp(self):
        self.e = RuleBasedDecisionEngine()

    def test_takes_profit_at_target_when_little_left_to_gain(self):
        a = self.e.decide_exit(pos_ctx(12.6, hold={"ev_hold_usd": 20, "p_profit_at_exit": 0.7}))
        self.assertEqual((a.action, a.code), ("CLOSE", "AI_TAKE_PROFIT"))

    def test_holds_past_target_when_model_expects_more(self):
        a = self.e.decide_exit(pos_ctx(12.6, hold={"ev_hold_usd": 300, "p_profit_at_exit": 0.8}))
        self.assertEqual((a.action, a.code), ("HOLD", "RAISE_TARGET"))
        self.assertAlmostEqual(a.new_take_profit_pct, 0.35)

    def test_cuts_loss_early_when_recovery_unlikely(self):
        a = self.e.decide_exit(pos_ctx(8.4, hold={"ev_hold_usd": -80, "p_profit_at_exit": 0.1}))
        self.assertEqual((a.action, a.code), ("CLOSE", "AI_CUT_LOSS"))
        hold = self.e.decide_exit(pos_ctx(8.4, hold={"ev_hold_usd": 40, "p_profit_at_exit": 0.45}))
        self.assertEqual(hold.action, "HOLD")

    def test_stop_and_trailing(self):
        self.assertEqual(self.e.decide_exit(pos_ctx(6.9)).code, "AI_STOP_LOSS")
        weak = self.e.decide_exit(pos_ctx(10.6, peak=12.0, hold={"ev_hold_usd": 5, "p_profit_at_exit": 0.5}))
        self.assertEqual((weak.action, weak.code), ("CLOSE", "AI_TRAILING_STOP"))
        strong = self.e.decide_exit(pos_ctx(10.6, peak=12.0, hold={"ev_hold_usd": 90, "p_profit_at_exit": 0.8}))
        self.assertEqual(strong.action, "HOLD")

    def test_small_profit_late_in_the_day(self):
        a = self.e.decide_exit(pos_ctx(11.0, minutes_left=40, hold={"ev_hold_usd": 10, "p_profit_at_exit": 0.6}))
        self.assertEqual((a.action, a.code), ("CLOSE", "AI_TAKE_PROFIT"))


class HardLimitTests(unittest.TestCase):
    def test_hard_stop_and_time_exit_are_mandatory(self):
        s = CalendarSpreadStrategy(StrategyParams())
        pos = open_position(entry=10.0)
        d = s.evaluate_exit_hard(pos, calendar_snapshot(at(12, 0), 6.0, 6.2, 10.6, 11.0), at(12, 0), 0.5)
        self.assertEqual((d.exit, d.reason), (True, "HARD_STOP_LOSS"))          # value 4.70 < 50 % of 10
        d = s.evaluate_exit_hard(pos, calendar_snapshot(at(15, 31), 1.0, 1.2, 13.6, 14.0), at(15, 31), 0.5)
        self.assertEqual(d.reason, "TIME_EXIT")
        d = s.evaluate_exit_hard(pos, calendar_snapshot(at(12, 0), 3.0, 3.2, 13.0, 13.4), at(12, 0), 0.5)
        self.assertFalse(d.exit)                                                # anything else: the AI decides

    def test_ai_cannot_change_mode_or_its_own_risk(self):
        v = ParameterSafetyValidator(load_config().param_bounds)
        r = v.validate(StrategyParams(), {"decision_mode": "rules", "ai_risk_per_trade_pct": 0.1}, "AI:MockAIEngine")
        self.assertEqual(set(r.rejected), {"decision_mode", "ai_risk_per_trade_pct"})
        ok = v.validate(StrategyParams(), {"decision_mode": "rules"}, "MANUAL (operator)")
        self.assertEqual(ok.applied, {"decision_mode": "rules"})


class GreedyEngine(TradeDecisionEngine):
    """Test double: always wants to trade, never wants to exit, and tries to widen its stop to 95 %."""
    name, version = "GreedyEngine", "test"

    def decide_entry(self, ctx):
        side = "put"
        c = ctx.candidates[side]
        if not c.tradable:
            return EntryPlan("NO_TRADE", ["no candidate"], engine=self.name, code="NO_CANDIDATE")
        return EntryPlan("PUT", ["test entry"], engine=self.name, side=side, quantity=1, take_profit_pct=0.9,
                         stop_loss_pct=0.95, expected={"vol_ratio": 1.0}, code="ENTER")

    def decide_exit(self, ctx):
        return ExitAdvice("HOLD", "HOLD", ["never sell"], engine=self.name, new_stop_loss_pct=0.95)


class EngineAutonomyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dbs = []

    def tearDown(self):
        for db in self.dbs:
            db.dispose()
        self.tmp.cleanup()

    def cfg(self, scenario, **run):
        return load_config(overrides={"run": dict({"output_dir": self.tmp.name, "scenario": scenario,
                                                   "ai_engine": "none"}, **run),
                                      "strategy": {"decision_mode": "ai"}})

    def test_plugin_engine_cannot_bypass_the_hard_stop(self):
        cfg = self.cfg("volatile", decision_engine="tests.test_decisions:GreedyEngine")
        eng = build_engine(cfg, "greedy")
        self.assertEqual(type(eng.decider).__name__, "GreedyEngine")   # loaded from the plugin path
        s = run_built_engine(eng, cfg)
        self.assertTrue(s["trades"])
        for t in s["trades"]:
            self.assertIn(t["exit_reason"], ("TIME_EXIT", "HARD_STOP_LOSS"))     # the AI never closed anything
            self.assertLessEqual(float(t["stop_loss_pct"]), 0.5)                 # 95 % stop clamped to the hard stop
            self.assertEqual(t["quantity"], 1)

    def test_rule_engine_trades_and_records_its_reasons(self):
        db = Database("sqlite:///" + os.path.join(self.tmp.name, "a.db").replace("\\", "/"))
        self.dbs.append(db)
        store = AccountStore(db, "auto", 10_000)
        # a quiet market: since the volatility-forecast fix (docs/DECISION_QUALITY_STUDY.md) the engine declines
        # trending and busy days whose expected value is negative, so the trade/recording checks use a calm day
        cfg = self.cfg("calm")
        eng = build_engine(cfg, "auto", store=store)
        s = run_built_engine(eng, cfg)
        self.assertTrue(s["trades"], "the calm scenario should produce at least one trade")
        self.assertTrue({t["side"] for t in s["trades"]} <= {"call", "put"})
        with db.read() as sess:
            rows = sess.execute(select(PositionRecord)).scalars().all()
            self.assertTrue(all(r.decision_mode == "ai" and r.entry_reason and r.exit_detail for r in rows))
            self.assertTrue(all(r.quantity == 1 for r in rows))                   # 5 % of $10,000 -> 1 contract
            kinds = {(d.kind, d.action) for d in sess.execute(select(TradeDecisionRecord)).scalars()}
        self.assertIn(("ENTRY", "NO_TRADE"), kinds)
        self.assertTrue(("ENTRY", "PUT") in kinds or ("ENTRY", "CALL") in kinds)
        self.assertTrue(any(k == "EXIT" for k, _ in kinds))
        st = eng.status_dict()
        self.assertIn(st["bot_activity"]["status"], ("STOPPED", "WAITING"))

    def test_plugin_loader_rejects_bad_specs(self):
        with self.assertRaises(ValueError):
            make_decision_engine("not-a-spec")
        with self.assertRaises(TypeError):
            make_decision_engine("spx_bot.core.config:StrategyParams")


if __name__ == "__main__":
    unittest.main()
