"""The bot adapts to different markets (trades in quiet, busy and trending simulations, inside the safety
limits) and the Trading page's option chain shows the bot's contracts."""
import logging
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from spx_bot.api import views                               # noqa: E402
from spx_bot.app import build_engine, run_built_engine      # noqa: E402
from spx_bot.core.config import load_config                 # noqa: E402
from scenario_report import run_scenario                    # noqa: E402

logging.getLogger("spx_bot").setLevel(logging.ERROR)


class ScenarioAdaptationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = {s: run_scenario(s, seed=42) for s in ("calm", "volatile", "trend_down")}

    def test_trades_when_the_edge_is_there_and_explains_every_no_trade(self):
        # quiet market: trades. Busy / trending markets: trades only if the model EV after costs is positive;
        # otherwise it must decline with a recorded reason (no forced trades).
        self.assertTrue(self.res["calm"]["trades"], f"calm: no trades ({self.res['calm']['top_reason']})")
        for name, r in self.res.items():
            if not r["trades"]:
                self.assertTrue(r["top_reason"] and r["top_reason"][0][0], f"{name}: no trade and no reason")
                self.assertEqual(r["no_trade"], r["decisions"], name)

    def test_every_trade_respects_the_safety_limits(self):
        for name, r in self.res.items():
            self.assertEqual(r["problems"], [], name)
            for t in r["trades"]:
                self.assertTrue(t["exit_reason"])                       # every trade was closed by the bot
                self.assertNotEqual(t["exit_reason"], "MANUAL_EXIT")
                self.assertLessEqual(str(t["exit_time"])[11:16], "15:30")   # forced exit time respected

    def test_regime_is_detected_and_explained(self):
        self.assertIn("calm", self.res["calm"]["regimes"])
        self.assertIn("active", self.res["volatile"]["regimes"])

    def test_same_seed_same_result(self):
        again = run_scenario("calm", seed=42)
        self.assertEqual([(t["entry_time"], t["pnl_usd"]) for t in again["trades"]],
                         [(t["entry_time"], t["pnl_usd"]) for t in self.res["calm"]["trades"]])


class ChainViewTests(unittest.TestCase):
    def test_chain_shows_quotes_calendars_and_positions(self):
        import tempfile
        cfg = load_config(overrides={"run": {"scenario": "calm", "seed": 42, "output_dir": tempfile.mkdtemp(),
                                             "ai_engine": "none"}})
        eng = build_engine(cfg, "chain")

        class M:
            engine = eng
        self.assertEqual(views.chain(M)["available"], False)
        seen = []
        orig = eng._after_entry_decision

        def hook(*a, **k):
            orig(*a, **k)
            if eng._open_positions() and not seen:
                seen.append(views.chain(M))
        eng._after_entry_decision = hook
        run_built_engine(eng, cfg)
        self.assertTrue(seen, "no position was opened")
        c = seen[0]
        self.assertEqual(c["source"], "SIMULATED")
        self.assertEqual(c["source_info"]["kind"], "simulated")
        self.assertGreaterEqual(len(c["chains"]), 2)
        row = c["chains"][0]["rows"][0]
        for k in ("bid", "ask", "mid", "spread", "iv"):
            self.assertIn(k, row["call"])
        self.assertTrue(c["calendars"])
        cal = c["calendars"][0]
        self.assertAlmostEqual(cal["debit_natural"], cal["buy"]["ask"] - cal["sell"]["bid"], places=4)
        self.assertGreater(cal["cost_one_calendar_usd"], cal["debit_mid"] * 100)       # fees included
        pos = c["positions"][0]
        self.assertEqual(pos["status"], "OPEN")
        self.assertIsNotNone(pos["unrealized_pnl"])
        tagged = [q for ch in c["chains"] for r in ch["rows"] for q in (r["call"], r["put"]) if q and q["bot"]]
        self.assertTrue(any("open position" in t for q in tagged for t in q["bot"]))


if __name__ == "__main__":
    unittest.main()
