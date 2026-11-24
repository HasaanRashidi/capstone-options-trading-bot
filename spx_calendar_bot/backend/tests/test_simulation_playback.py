"""Market scenarios, per-second simulated prices, playback clock, deposits / withdrawals, chart markers."""
import logging
import os
import tempfile
import time as _time
import unittest
from datetime import date, datetime, timedelta

from spx_bot.app import build_engine, run_built_engine
from spx_bot.core.clock import PacedSimClock, SimClock
from spx_bot.core.config import load_config
from spx_bot.core.market_calendar import add_trading_days
from spx_bot.data_input.simulated import SCENARIO_INFO, SimulatedSPXProvider
from spx_bot.persistence import AccountStore, Database
from spx_bot.persistence import reports
from spx_bot.persistence.store import cash_transfer

from tests.test_persistence import close, make_pos

logging.getLogger("spx_bot").setLevel(logging.CRITICAL + 1)
DAY = date(2026, 11, 16)


def at(h, m, s=0, d=DAY):
    return datetime(d.year, d.month, d.day, h, m, s)


def sim(scenario, **settings):
    return SimulatedSPXProvider(SimClock(at(9, 30)), settings, scenario, seed=42)


class ScenarioTests(unittest.TestCase):
    def test_every_scenario_has_a_name_and_produces_a_day(self):
        for sc in SCENARIO_INFO:
            p = sim(sc)
            info = p.day_info(DAY)
            self.assertGreater(info["close"], 0, sc)

    def test_scenarios_have_their_character(self):
        move = {sc: sim(sc).day_info(DAY) for sc in ("trend_up", "trend_down", "pinned", "volatile")}
        self.assertGreater(move["trend_up"]["close"], move["trend_up"]["open"])
        self.assertLess(move["trend_down"]["close"], move["trend_down"]["open"])
        def rng(sc):
            p = sim(sc)
            p.day_info(DAY)
            return float(p._paths[DAY].max() - p._paths[DAY].min())
        self.assertLess(rng("pinned"), rng("volatile"))

    def test_sudden_moves_happen_at_their_time(self):
        p = sim("flash_crash")
        drop = p.spot_at(at(11, 46)) / p.spot_at(at(11, 45)) - 1
        self.assertLess(drop, -0.01)                                  # ~ -1.6 % in one minute
        q = sim("spike_up")
        self.assertGreater(q.spot_at(at(13, 16)) / q.spot_at(at(13, 15)) - 1, 0.008)

    def test_volatility_crush_lowers_implied_vol(self):
        p = sim("vol_crush")
        s0, s1 = p.spot_at(at(9, 35)), p.spot_at(at(15, 25))
        iv0 = p.implied_vol(at(9, 35), add_trading_days(DAY, 1), round(s0 / 5) * 5, s0)
        iv1 = p.implied_vol(at(15, 25), add_trading_days(DAY, 1), round(s1 / 5) * 5, s1)
        self.assertLess(iv1, iv0 - 0.02)

    def test_mixed_days_differ(self):
        p = sim("mixed")
        kinds = {p.day_info(add_trading_days(DAY, i))["scenario"] for i in range(12)}
        self.assertGreater(len(kinds), 3)

    def test_per_second_bridge_is_genuine_and_anchored(self):
        lin, br = sim("normal"), sim("normal", intraminute="bridge")
        for m in (0, 31, 200):
            t = at(9, 30) + timedelta(minutes=m)
            self.assertAlmostEqual(lin.spot_at(t), br.spot_at(t), places=6)    # same minute prices
        secs = [br.spot_at(at(10, 0, s)) for s in range(0, 60, 5)]
        line = [lin.spot_at(at(10, 0, s)) for s in range(0, 60, 5)]
        self.assertTrue(any(abs(a - b) > 1e-6 for a, b in zip(secs, line)))      # not a straight line
        self.assertEqual(secs, [br.spot_at(at(10, 0, s)) for s in range(0, 60, 5)])  # deterministic

    def test_no_future_prices_in_snapshots(self):
        clock = SimClock(at(10, 0))
        p = SimulatedSPXProvider(clock, {"intraminute": "bridge"}, "trend_up", seed=1)
        p.connect()
        snap = p.get_chain_snapshot([DAY, add_trading_days(DAY, 1)])
        self.assertEqual(snap.timestamp, clock.now())
        self.assertAlmostEqual(snap.underlying_price, round(p.spot_at(clock.now()), 2), places=2)
        self.assertTrue(all(q.timestamp <= clock.now() for q in snap.quotes.values()))


class PlaybackClockTests(unittest.TestCase):
    def test_pause_resume_and_speed(self):
        c = PacedSimClock(at(9, 30), speed=50)
        t0 = _time.monotonic()
        for _ in range(10):
            c.sleep(1)
        self.assertAlmostEqual(_time.monotonic() - t0, 0.2, delta=0.15)     # 10 s at 50x
        c.pause()
        frozen = c.now()
        c.sleep(1)
        self.assertEqual(c.now(), frozen)                                    # time stands still
        c.resume()
        c.set_speed(100)
        c.sleep(1)
        self.assertEqual(c.now(), frozen + timedelta(seconds=1))


class AccountCashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.url = "sqlite:///" + os.path.join(self.tmp.name, "c.db").replace("\\", "/")
        self.db = Database(self.url)
        self.st = AccountStore(self.db, "t", 10_000)

    def tearDown(self):
        self.db.dispose()
        self.tmp.cleanup()

    def acct(self, db=None):
        return reports.account_overview(db or self.db, self.st.account_id)

    def test_deposit_and_withdrawal_change_balance_not_pnl(self):
        cash_transfer(self.db, self.st.account_id, 5_000, "Top up")
        a = self.acct()
        self.assertEqual((a["cash"], a["equity"], a["total_pnl"], a["realized_pnl"]), (15_000, 15_000, 0, 0))
        cash_transfer(self.db, self.st.account_id, -2_000, "Reduce")
        a = self.acct()
        self.assertEqual((a["cash"], a["net_deposits"], a["total_pnl"]), (13_000, 3_000, 0))
        self.assertTrue(a["ledger_ok"])
        tx = reports.transactions(self.db, self.st.account_id, "cash")
        self.assertEqual([t["kind"] for t in tx], ["WITHDRAWAL", "DEPOSIT", "INITIAL_DEPOSIT"])
        self.assertEqual(tx[0]["description"], "Reduce")
        self.assertIsNotNone(tx[0]["time"])

    def test_withdrawal_limited_to_available_cash(self):
        p = make_pos("T1", 40.0)                     # $4,000 tied up in an open calendar
        self.st.record_open(p)
        with self.assertRaises(ValueError):
            cash_transfer(self.db, self.st.account_id, -6_500)
        self.assertEqual(self.acct()["cash"], 6_000)  # nothing changed
        cash_transfer(self.db, self.st.account_id, -6_000)
        self.assertEqual(self.acct()["cash"], 0)

    def test_persists_and_daily_pnl_excludes_cash_flows(self):
        self.st.begin_day(DAY)
        cash_transfer(self.db, self.st.account_id, 5_000)          # during the open day
        p = make_pos("T1", 10.0)
        self.st.record_open(p)
        self.st.record_close(close(p, 12.0))                       # +200 trading profit
        d = self.st.end_day(DAY, final=True)
        self.assertEqual((d["daily_pnl"], d["cash_flows"]), (200, 5_000))
        self.assertEqual(d["ending_equity"], 15_200)
        self.db.dispose()
        db2 = Database(self.url)                                   # "restart"
        a = self.acct(db2)
        self.assertEqual((a["equity"], a["total_pnl"]), (15_200, 200))
        perf = reports.performance(db2, self.st.account_id)["overall"]
        self.assertEqual(perf["pnl"], 200)                         # deposit not counted as performance
        db2.dispose()


class ChartMarkerTests(unittest.TestCase):
    def test_markers_at_actual_fills_and_saved_history(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        db = Database("sqlite:///" + os.path.join(tmp.name, "m.db").replace("\\", "/"))
        try:
            cfg = load_config(overrides={"run": {"output_dir": tmp.name, "scenario": "trend_down", "ai_engine": "none"},
                                         "strategy": {"decision_mode": "rules", "mode": "put", "use_model": False}})
            store = AccountStore(db, "m", 10_000)
            eng = build_engine(cfg, "m", store=store)
            s = run_built_engine(eng, cfg)
            self.assertTrue(s["trades"])
            marks = eng.chart_markers()
            t = s["trades"][0]
            entry = next(m for m in marks if m["type"] == "entry" and m["position_id"] == t["trade_id"])
            exit_ = next(m for m in marks if m["type"] == "exit" and m["position_id"] == t["trade_id"])
            self.assertEqual(str(entry["ts"]), t["entry_time"])
            self.assertAlmostEqual(entry["price"], t["entry_price"])
            self.assertEqual(str(exit_["ts"]), t["exit_time"])
            self.assertAlmostEqual(exit_["pnl"], t["pnl_usd"], places=2)
            self.assertTrue(eng.chart_rows)
            day = reports.day_chart(db, store.account_id, DAY)
            self.assertTrue(day["points"])
            self.assertEqual({m["type"] for m in day["markers"]}, {"entry", "exit"})
            detail = reports.trade_detail(db, store.account_id, t["trade_id"])
            self.assertTrue(detail["entry_reason"] and detail["exit_detail"])
            self.assertTrue(any(p["value"] is not None for p in detail["chart"]))
        finally:
            db.dispose()
            tmp.cleanup()


class SessionRecordingTests(unittest.TestCase):
    def test_every_update_is_recorded_and_replayed_unchanged(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        url = "sqlite:///" + os.path.join(tmp.name, "r.db").replace("\\", "/")
        db = Database(url)
        try:
            cfg = load_config(overrides={"run": {"output_dir": tmp.name, "scenario": "trend_down", "ai_engine": "none",
                                                 "loop_interval_s": 5},
                                         "strategy": {"decision_mode": "rules", "mode": "put", "use_model": False}})
            store = AccountStore(db, "rec", 10_000)
            eng = build_engine(cfg, "rec", store=store)
            s = run_built_engine(eng, cfg)
            live = list(eng.chart_rows)
            acct_before = reports.account_overview(db, store.account_id)
            db.dispose()
            db2 = Database(url)                                          # after a restart
            sess = reports.list_sessions(db2, account_id=store.account_id)[0]
            self.assertEqual(sess["ticks"], eng._chart_seq)               # every update saved
            self.assertEqual(sess["end_state"], "FINISHED")
            rep = reports.session_detail(db2, sess["id"])
            self.assertEqual(len(rep["ticks"]), eng._chart_seq)
            tail = rep["ticks"][-len(live):]
            self.assertEqual([t["spot"] for t in tail], [r["spot"] for r in live])        # same values, same order
            self.assertEqual([str(t["ts"]) for t in tail], [str(r["ts"]) for r in live])  # same timestamps
            tr = s["trades"][0]
            entry = next(m for m in rep["markers"] if m["type"] == "entry" and m["position_id"] == tr["trade_id"])
            self.assertEqual(str(entry["ts"]), tr["entry_time"])
            held = [t for t in rep["ticks"] if tr["trade_id"] in t["marks"]]
            self.assertTrue(held and all(tr["trade_id"] in t["bids"] for t in held))  # spread prices recorded
            self.assertTrue(all(t["equity"] is not None for t in rep["ticks"]))
            self.assertAlmostEqual(rep["ticks"][-1]["equity"], acct_before["equity"], places=2)
            # replay is read-only: reading it again changes nothing in the account
            reports.session_detail(db2, sess["id"])
            self.assertEqual(reports.account_overview(db2, store.account_id)["equity"], acct_before["equity"])
            db2.dispose()
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
