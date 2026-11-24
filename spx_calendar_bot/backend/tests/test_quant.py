"""Quantitative core and learning: Greeks, attribution, statistics, Kelly, path backtest, ML, and the
learning cycle's validation rules (insufficient data, no-signal rejection, genuine-signal acceptance)."""
import math
import os
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta

import numpy as np
from sqlalchemy import select

from spx_bot.ai_optimization.decisions import EntryContext, SideCandidate
from spx_bot.ai_optimization.quant_engine import QuantDecisionEngine
from spx_bot.core.market_calendar import next_trading_days
from spx_bot.core.models import Right
from spx_bot.core.pricing import bs_price, year_fraction
from spx_bot.persistence import Database
from spx_bot.persistence.models import ModelVersion, OpportunityRecord
from spx_bot.quant import stats
from spx_bot.quant.backtest import Policy, RegimePolicy, exit_on_path, simulate_day
from spx_bot.quant.greeks import attribute_pnl, bsm_greeks, calendar_greeks, forward_vol
from spx_bot.quant.learning import LearningSettings, run_learning
from spx_bot.quant.ml import WinModel

NOW = datetime(2026, 11, 16, 11, 0)
D0, D1 = date(2026, 11, 16), date(2026, 11, 17)


class GreeksTests(unittest.TestCase):
    def test_greeks_match_finite_differences(self):
        S, K, T, v = 7700.0, 7725.0, 2 / 365, 0.16
        for right in (Right.CALL, Right.PUT):
            g = bsm_greeks(S, K, T, v, right)
            h = 0.5
            delta = (bs_price(S + h, K, T, v, right) - bs_price(S - h, K, T, v, right)) / (2 * h)
            gamma = (bs_price(S + h, K, T, v, right) - 2 * bs_price(S, K, T, v, right) + bs_price(S - h, K, T, v, right)) / h ** 2
            vega = (bs_price(S, K, T, v + 0.005, right) - bs_price(S, K, T, v - 0.005, right)) / 1.0   # per vol point
            dt = 0.001 / 365                                                                             # tiny step
            theta = (bs_price(S, K, T - dt, v, right) - bs_price(S, K, T, v, right)) / dt / 365         # per day
            self.assertAlmostEqual(g.delta, delta, places=4)
            self.assertAlmostEqual(g.gamma, gamma, places=5)
            self.assertAlmostEqual(g.vega, vega, places=3)
            self.assertAlmostEqual(g.theta_day, theta, delta=abs(theta) * 0.002)

    def test_calendar_greek_signs_near_the_money(self):
        g = calendar_greeks(7700.0, 7700.0, Right.CALL, NOW, D0, D1, 0.15, 0.15)
        self.assertGreater(g.theta_day, 0)     # the short 0DTE leg decays faster
        self.assertGreater(g.vega, 0)          # long the longer-dated vega
        self.assertLess(g.gamma, 0)            # short the higher front gamma

    def test_forward_volatility(self):
        self.assertAlmostEqual(forward_vol(0.15, 0.15, 0.01, 0.02), 0.15, places=6)
        self.assertIsNone(forward_vol(0.40, 0.15, 0.01, 0.02))     # inverted beyond no-arbitrage

    def test_attribution_adds_up_exactly(self):
        args = dict(right=Right.CALL, strike=7725.0, front_expiry=D0, back_expiry=D1, quantity=2,
                    t0=datetime(2026, 11, 16, 10), s0=7700.0, f_iv0=0.15, b_iv0=0.14, mid0=14.0,
                    t1=datetime(2026, 11, 16, 13), s1=7760.0, f_iv1=0.17, b_iv1=0.13, mid1=11.0, realized_pnl=-640.0)
        a = attribute_pnl(**args)
        self.assertAlmostEqual(sum(a.values()), -640.0, places=1)
        self.assertLess(a["direction"], 0)     # SPX ran past the strike


class StatsTests(unittest.TestCase):
    def test_sharpe_sortino_drawdown(self):
        r = [0.01, -0.005, 0.02, -0.01, 0.015]
        mu, sd = np.mean(r), np.std(r, ddof=1)
        self.assertAlmostEqual(stats.sharpe(r), mu / sd * math.sqrt(252), places=6)
        dd = math.sqrt(np.mean(np.minimum(np.array(r), 0) ** 2))
        self.assertAlmostEqual(stats.sortino(r), mu / dd * math.sqrt(252), places=6)
        self.assertEqual(stats.max_drawdown([100, -300, 50, 200])["usd"], -300)

    def test_confidence_and_bootstrap(self):
        self.assertLess(stats.mean_ci([50, 60, 40, 55, 45, 52])["p_gt0"], 0.01)
        self.assertLess(stats.block_bootstrap_diff([30, 25, 40, 35, 20, 28])["p_value"], 0.01)
        rng = np.random.default_rng(1)
        noise = stats.block_bootstrap_diff(list(rng.normal(0, 50, 40)))
        self.assertGreater(noise["p_value"], 0.05)

    def test_bayesian_updates(self):
        b = stats.beta_posterior(7, 10)                      # Beta(2,2) prior -> Beta(9,5)
        self.assertAlmostEqual(b["mean"], 9 / 14, places=4)
        small = stats.normal_posterior_mean([300, 250])      # 2 lucky trades are shrunk toward 0
        self.assertLess(small["mean"], 275)

    def test_kelly(self):
        k = stats.kelly_contracts(0.6, 300, 300, 10_000, fraction=1.0)   # c* = B (pW - qL) / (W L)
        self.assertAlmostEqual(k["kelly_contracts"], 10_000 * (0.6 * 300 - 0.4 * 300) / (300 * 300), places=2)
        self.assertEqual(stats.kelly_contracts(0.4, 300, 300, 10_000)["contracts"], 0)   # negative edge


class BacktestTests(unittest.TestCase):
    def test_exit_rules_and_costs(self):
        up = [[2, 10.5, 0.4], [4, 12.9, 0.4]]
        r = exit_on_path(10.0, 0.4, up, 0.25, 0.30, False)
        self.assertEqual(r["reason"], "TAKE_PROFIT")
        self.assertAlmostEqual(r["pnl"], (12.9 - 0.1 - 10.1) * 100 - 4.4, places=2)
        self.assertEqual(exit_on_path(10.0, 0.4, [[2, 6.9, 0.4]], 0.25, 0.30, False)["reason"], "STOP_LOSS")
        trail = [[2, 11.7, 0.2], [4, 10.6, 0.2]]
        self.assertEqual(exit_on_path(10.0, 0.2, trail, 0.25, 0.30, True)["reason"], "TRAILING_STOP")
        self.assertEqual(exit_on_path(10.0, 0.2, trail, 0.25, 0.30, False)["reason"], "TIME_EXIT")

    def test_one_position_at_a_time(self):
        opps = [_opp(D0, k, "call", True, ev=0.01) for k in range(6)]
        trades = simulate_day(opps, Policy(min_ev_ratio=0.0, max_trades=3, cooldown_min=15))
        times = [t["ts"] for t in trades]
        self.assertLessEqual(len(trades), 3)
        for a, b, t in zip(times, times[1:], trades):
            self.assertGreaterEqual(b, a + timedelta(minutes=t["minutes"] + 15))   # no overlap, cooldown kept


def _opp(day, k, side, good, ev=0.0, rv_iv=None, oid=None):
    """Synthetic opportunity: good=True -> the path reaches +30 %, else -35 %."""
    rv = rv_iv if rv_iv is not None else (0.6 if good else 1.0)
    path = [[m, 10.0 + (3.0 if good else -3.5) * m / 60, 0.3] for m in range(2, 62, 2)]
    f = {"is_call": 1.0 if side == "call" else 0.0, "trend_aligned": 0.0, "abs_moneyness_z": 0.8,
         "rv_iv": rv, "iv_ratio": 0.95, "term_slope": 0.01, "cost_ratio": 0.03, "theta_per_debit": 0.3,
         "vega_per_debit": 0.07, "gamma_risk": 0.1, "minutes_to_exit": 300 - 15 * k, "model_ev_ratio": ev,
         "model_ev_rv_ratio": ev, "model_pop": 0.5}
    return {"id": oid, "ts": datetime.combine(day, datetime.min.time()) + timedelta(hours=10, minutes=15 * k),
            "side": side, "features": f, "entry_mid": 10.0, "entry_width": 0.3, "path": path}


class MLTests(unittest.TestCase):
    def test_learns_a_real_signal_and_round_trips(self):
        rng = random.Random(3)
        rows, y = [], []
        for i in range(400):
            good = rng.random() < 0.5
            o = _opp(D0, 0, "put", good, rv_iv=rng.gauss(0.7 if good else 1.0, 0.12))
            rows.append(o["features"])
            y.append(int(good))
        m = WinModel().fit(rows[:300], y[:300])
        ev = WinModel.evaluate(m.predict(rows[300:]), y[300:], m.base_rate)
        self.assertGreater(ev["auc"], 0.8)
        self.assertGreater(ev["brier_skill"], 0.2)
        self.assertEqual(m.explain()[0]["feature"], "rv_iv")
        m2 = WinModel.from_dict(m.to_dict())
        self.assertTrue(np.allclose(m.predict(rows[:5]), m2.predict(rows[:5])))


class LearningCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database("sqlite:///" + os.path.join(self.tmp.name, "l.db").replace("\\", "/"))
        self.settings = LearningSettings(min_days=12, min_opportunities=150, min_test_trades=8)
        self.bounds = {"take_profit_pct": [0.05, 1.0], "stop_loss_pct": [0.10, 0.60]}

    def tearDown(self):
        self.db.dispose()
        self.tmp.cleanup()

    def fill(self, n_days, signal: bool, seed=5):
        rng = random.Random(seed)
        with self.db.tx() as s:
            for d in next_trading_days(date(2026, 3, 2), n_days):
                for k in range(12):
                    for side in ("call", "put"):
                        if signal:      # low realized/implied vol -> the calendar works; EV estimate is useless noise
                            good = rng.random() < 0.5
                            o = _opp(d, k, side, good, ev=rng.uniform(-0.01, 0.03),
                                     rv_iv=rng.gauss(0.65 if good else 1.05, 0.1))
                        else:           # pure coin flip: nothing to learn
                            o = _opp(d, k, side, rng.random() < 0.45, ev=rng.uniform(-0.01, 0.03), rv_iv=rng.uniform(0.6, 1.1))
                        s.add(OpportunityRecord(account_name="t", data_source="SIMULATED", ts=o["ts"], trading_date=d,
                                                side=side, spread_key=f"CAL {side} {k}", features=o["features"],
                                                entry_mid=10.0, entry_width=0.3, path=o["path"], complete=True))

    def run_(self):
        return run_learning(self.db, "t", self.settings, self.bounds, hard_stop=0.5, equity=10_000, trigger="test")

    def versions(self):
        with self.db.read() as s:
            return s.execute(select(ModelVersion)).scalars().all()

    def test_insufficient_data_changes_nothing(self):
        self.fill(5, signal=True)
        r = self.run_()
        self.assertEqual(r["status"], "INSUFFICIENT_DATA")
        self.assertIn("at least 12 days", r["message"])
        self.assertEqual(self.versions(), [])

    def test_no_signal_is_rejected(self):
        self.fill(20, signal=False)
        r = self.run_()
        self.assertEqual(r["status"], "REJECTED", r.get("message"))
        self.assertFalse(any(v.status == "ACTIVE" for v in self.versions()))
        self.assertTrue(any(x.startswith("FAIL") for x in r["reasons"]))

    def test_genuine_signal_is_learned_validated_and_adopted(self):
        self.fill(20, signal=True)
        r = self.run_()
        self.assertEqual(r["status"], "ACCEPTED", r.get("message"))
        w = r["data_window"]
        self.assertLess(w["train"][1], w["validation"][0])            # chronological, no overlap
        self.assertLess(w["validation"][1], w["test"][0])
        self.assertTrue(r["ml"]["used"])
        cand = RegimePolicy.from_dict(r["candidate"]["policy"])          # one policy per market regime
        self.assertIsNotNone(cand.ml_threshold)
        self.assertEqual(r["ml"]["coefficients"][0]["feature"], "rv_iv")
        self.assertLess(r["metrics"]["test_vs_current"]["p_value"], 0.10)
        active = [v for v in self.versions() if v.status == "ACTIVE"]
        self.assertEqual(len(active), 1)
        adopted = RegimePolicy.from_dict(active[0].policy)
        for pol in (adopted.calm, adopted.active):
            self.assertLessEqual(pol.stop_loss, 0.5)                   # inside the Safety hard stop
        # the live engine loads it and uses the ML filter
        eng = QuantDecisionEngine()
        eng.load_model({"version": active[0].version, "policy": active[0].policy, "ml_model": active[0].ml_model})
        self.assertEqual(eng.version, f"v{active[0].version}")
        bad = eng.ml.predict_one(_opp(D0, 0, "put", False, rv_iv=1.1)["features"])
        good = eng.ml.predict_one(_opp(D0, 0, "put", True, rv_iv=0.6)["features"])
        self.assertGreater(good, adopted.ml_threshold)
        self.assertLess(bad, adopted.ml_threshold)
        # a second run on the same data finds nothing better than the now-active policy
        r2 = self.run_()
        self.assertEqual(r2["status"], "REJECTED")
        self.assertEqual(sum(v.status == "ACTIVE" for v in self.versions()), 1)


if __name__ == "__main__":
    unittest.main()
