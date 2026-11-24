"""Persistent paper account: balances, open positions, restarts, daily transitions, atomicity, reset,
and the engine booking real (simulated) trades into the database."""
import logging
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from unittest import mock

from sqlalchemy import func, select

from spx_bot.app import build_engine, run_built_engine
from spx_bot.core.config import load_config
from spx_bot.core.market_calendar import add_trading_days
from spx_bot.core.models import CalendarSpread, DataSource, Position, Right
from spx_bot.persistence import AccountResetRefused, AccountStore, Database, reset_account
from spx_bot.persistence import reports
from spx_bot.persistence.models import Account, CashLedger, PositionRecord

logging.getLogger("spx_bot").setLevel(logging.CRITICAL + 1)

D1, D2 = date(2026, 11, 16), date(2026, 11, 17)


def make_pos(pid, entry, day=D1, fees=0.0, right=Right.CALL, strike=7725.0, hour=10):
    spread = CalendarSpread(right, strike, day, add_trading_days(day, 1))
    pos = Position(pid, spread, 1, entry, datetime.combine(day, time(hour)), fees, DataSource.SIMULATED,
                   params_snapshot={"take_profit_pct": 0.25, "stop_loss_pct": 0.30})
    pos.update_mark(entry)
    return pos


def close(pos, price, fees=0.0, when=None, reason="TAKE_PROFIT"):
    pos.update_mark(price)
    pos.record_exit_fill(price, pos.remaining_qty, fees, when or pos.entry_time + timedelta(hours=1), reason)
    return pos


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.url = "sqlite:///" + os.path.join(self.tmp.name, "acct.db").replace("\\", "/")
        self.db = Database(self.url)
        self.extra_dbs = []

    def open_db(self):
        db = Database(self.url)
        self.extra_dbs.append(db)
        return db

    def tearDown(self):
        for db in [self.db] + self.extra_dbs:
            db.dispose()
        self.tmp.cleanup()

    def ledger_sum(self, account_id):
        with self.db.read() as s:
            return round(sum(float(x) for x in s.execute(
                select(CashLedger.amount).where(CashLedger.account_id == account_id)).scalars()), 2)


class AccountingTests(DbTestCase):
    def test_new_account_is_funded_once(self):
        st = AccountStore(self.db, "t", 10_000)
        a = st.snapshot()
        self.assertEqual((a["cash"], a["equity"], a["buying_power"]), (10_000, 10_000, 10_000))
        AccountStore(self.db, "t", 99_999)                      # same name again: NOT re-funded
        self.assertEqual(st.snapshot()["cash"], 10_000)
        self.assertEqual(self.ledger_sum(st.account_id), 10_000)

    def test_loss_then_profit_example(self):
        """$10,000 -> lose $200 -> $9,800 -> make $350 -> $10,150 (no fees)."""
        st = AccountStore(self.db, "t", 10_000)
        p1 = make_pos("T1", 10.00)
        st.record_open(p1)
        self.assertEqual(st.snapshot()["cash"], 9_000)          # debit paid
        self.assertEqual(st.snapshot()["equity"], 10_000)       # ... but the calendar is worth 1,000
        st.record_close(close(p1, 8.00))
        self.assertEqual(st.snapshot()["equity"], 9_800)
        p2 = make_pos("T2", 10.00, hour=12)
        st.record_open(p2)
        st.record_close(close(p2, 13.50))
        a = st.snapshot()
        self.assertEqual((a["equity"], a["cash"], a["realized_pnl_total"]), (10_150, 10_150, 150))

    def test_open_position_valuation_and_buying_power(self):
        st = AccountStore(self.db, "t", 10_000)
        p = make_pos("T1", 10.00, fees=2.20)
        st.record_open(p)
        a = st.snapshot()
        self.assertEqual(a["cash"], 8_997.80)                   # 10,000 - 1,000 debit - 2.20 fees
        self.assertEqual(a["buying_power"], 8_997.80)
        p.update_mark(12.00)
        st.on_tick(datetime(2026, 11, 16, 11), [p], 7700.0, force=True)
        a = st.snapshot()
        self.assertEqual(a["open_value"], 1_200)
        self.assertEqual(a["equity"], 10_197.80)
        self.assertEqual(a["unrealized_pnl"], 197.80)
        self.assertAlmostEqual(a["equity"], 10_000 + a["realized_pnl_total"] + a["unrealized_pnl"], places=2)

    def test_no_double_counting(self):
        st = AccountStore(self.db, "t", 10_000)
        p = make_pos("T1", 10.00, fees=2.20)
        self.assertTrue(st.record_open(p))
        self.assertFalse(st.record_open(p))                     # second open ignored
        close(p, 11.00, fees=2.20)
        self.assertTrue(st.record_close(p))
        self.assertFalse(st.record_close(p))                    # second close ignored
        a = st.snapshot()
        self.assertEqual(a["realized_pnl_total"], round(p.realized_pnl(), 2))   # 100 - 4.40 = 95.60
        self.assertEqual(a["cash"], 10_095.60)
        self.assertEqual(self.ledger_sum(st.account_id), a["cash"])

    def test_failed_write_rolls_back_everything(self):
        st = AccountStore(self.db, "t", 10_000)
        p = make_pos("T1", 10.00)
        st.record_open(p)
        close(p, 12.00)
        with mock.patch.object(AccountStore, "_revalue", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                st.record_close(p)
        a = st.snapshot()
        self.assertEqual((a["cash"], a["realized_pnl_total"]), (9_000, 0))   # nothing half-written
        with self.db.read() as s:
            self.assertEqual(s.execute(select(PositionRecord.status)).scalar_one(), "OPEN")
        self.assertTrue(st.record_close(p))                     # retry succeeds
        self.assertEqual(st.snapshot()["cash"], 10_200)


class RestartAndDayTests(DbTestCase):
    def test_restart_keeps_balance_and_open_positions(self):
        st = AccountStore(self.db, "t", 10_000)
        p1 = make_pos("T1", 10.00)
        st.record_open(p1)
        st.record_close(close(p1, 8.00))                        # -200
        p2 = make_pos("T2", 5.00, right=Right.PUT, strike=7675.0)
        st.record_open(p2)
        self.db.dispose()                                       # "program closed"
        db2 = Database(self.url)                                # "program restarted"
        st2 = AccountStore(db2, "t", 10_000)
        a = st2.snapshot()
        self.assertEqual((a["cash"], a["equity"]), (9_300, 9_800))
        opens = st2.open_positions()
        self.assertEqual([o.position_id for o in opens], ["T2"])
        self.assertEqual((opens[0].spread.right, opens[0].entry_price), (Right.PUT, 5.00))
        db2.dispose()

    def test_next_day_starts_from_previous_close(self):
        st = AccountStore(self.db, "t", 10_000)
        st.begin_day(D1)
        p = make_pos("T1", 10.00)
        st.record_open(p)
        st.record_close(close(p, 8.00))                         # day 1: -200
        held = make_pos("T2", 10.00, day=D1, hour=14)           # carried overnight (long leg D2)
        held = Position(held.position_id, CalendarSpread(Right.CALL, 7725.0, D2, add_trading_days(D2, 1)), 1, 10.0,
                        datetime.combine(D1, time(14)), 0.0, DataSource.SIMULATED)
        held.update_mark(10.0)
        st.record_open(held)
        held.update_mark(12.00)
        st.on_tick(datetime(2026, 11, 16, 15, 59), [held], None, force=True)
        d1 = st.end_day(D1, final=True)
        self.assertEqual((d1["starting_equity"], d1["ending_equity"], d1["daily_pnl"]), (10_000, 10_000, 0))
        self.assertEqual((d1["realized_pnl"], d1["unrealized_change"]), (-200, 200))

        d2 = st.begin_day(D2)
        self.assertEqual(d2["starting_equity"], 10_000)         # no fresh $10,000: yesterday's value
        st.record_close(close(held, 11.00, when=datetime(2026, 11, 17, 10)))   # +100 realized, -100 vs last night
        p3 = make_pos("T3", 10.00, day=D2, hour=11)
        st.record_open(p3)
        st.record_close(close(p3, 13.50))                       # +350
        d2 = st.end_day(D2, final=True)
        self.assertEqual(d2["realized_pnl"], 450)
        self.assertEqual(d2["unrealized_change"], -200)
        self.assertEqual(d2["daily_pnl"], 250)                  # realized + unrealized change
        self.assertAlmostEqual(d2["daily_return"], 250 / 10_000, places=6)
        self.assertEqual((d2["trades_closed"], d2["winning_trades"], d2["losing_trades"]), (2, 2, 0))
        # day 1 is history: not rewritten by later activity
        st.on_tick(datetime(2026, 11, 17, 15), [], None, force=True)
        rows = reports.daily(self.db, st.account_id)
        self.assertEqual([r["trading_date"] for r in rows], [D1, D2])
        self.assertEqual((rows[0]["ending_equity"], rows[0]["status"]), (10_000, "FINAL"))

        perf = reports.performance(self.db, st.account_id, "all")["overall"]
        self.assertEqual((perf["trades"], perf["wins"], perf["losses"]), (3, 2, 1))
        self.assertEqual(perf["pnl"], 250)
        self.assertIsNone(perf["sharpe_daily"])                 # needs 5 trading days
        week = reports.performance(self.db, st.account_id, "week")["breakdown"]
        self.assertEqual(len(week), 1)

    def test_drawdown_and_sharpe(self):
        st = AccountStore(self.db, "t", 10_000)
        pnl = [100, -300, 50, 200, -100, 150]
        for i, x in enumerate(pnl):
            d = add_trading_days(D1, i)
            st.begin_day(d)
            p = make_pos(f"T{i}", 10.00, day=d)
            st.record_open(p)
            st.record_close(close(p, 10.00 + x / 100))
            st.end_day(d, final=True)
        o = reports.performance(self.db, st.account_id, "all")["overall"]
        self.assertEqual(o["trading_days"], 6)
        self.assertEqual(o["max_drawdown_usd"], -300)           # 10,100 -> 9,800
        self.assertIsNotNone(o["sharpe_daily"])
        self.assertEqual((o["green_days"], o["red_days"]), (4, 2))
        csv_text = reports.export_csv(self.db, st.account_id, "daily")
        self.assertEqual(len(csv_text.strip().splitlines()), 7)  # header + 6 days


class ResetTests(DbTestCase):
    def test_reset_requires_confirmation_and_keeps_history(self):
        st = AccountStore(self.db, "t", 10_000)
        p = make_pos("T1", 10.00)
        st.record_open(p)
        with self.assertRaises(AccountResetRefused):
            reset_account(self.db, "t", 5_000, "yes")           # wrong phrase
        with self.assertRaises(AccountResetRefused):
            reset_account(self.db, "t", 5_000, "RESET t")       # open position
        st.record_close(close(p, 9.00))
        out = reset_account(self.db, "t", 5_000, "RESET t")
        self.assertEqual(out["archived_account_id"], st.account_id)
        new = AccountStore(self.db, "t", 10_000)
        self.assertEqual(new.account_id, out["account_id"])
        self.assertEqual(new.snapshot()["cash"], 5_000)
        with self.db.read() as s:
            self.assertEqual(s.get(Account, st.account_id).status, "ARCHIVED")
        self.assertEqual(len(reports.trades(self.db, st.account_id)), 1)   # old history still there
        with self.assertRaises(RuntimeError):
            st.record_open(make_pos("T9", 1.0))                # the old store can no longer trade


class EngineIntegrationTests(DbTestCase):
    def cfg(self, start="2026-11-16", **strategy):
        self.out = os.path.join(self.tmp.name, f"out{len(self.extra_dbs)}")
        return load_config(overrides={"run": {"output_dir": self.out, "scenario": "calm", "start_date": start},
                                      "strategy": dict({"mode": "call", "use_model": False, "decision_mode": "rules"}, **strategy)})

    def run_day(self, start="2026-11-16", balance=10_000, hook=None, **strategy):
        cfg = self.cfg(start, **strategy)
        store = AccountStore(self.open_db(), "eng", balance)
        eng = build_engine(cfg, "t", store=store)
        if hook:
            hook(eng)
        s = run_built_engine(eng, cfg)
        return s, store

    def test_trades_booked_and_balance_carries_to_next_day(self):
        s1, st = self.run_day("2026-11-16")
        self.assertTrue(s1["trades"])
        pnl1 = sum(t["pnl_usd"] for t in s1["trades"])
        a = st.snapshot()
        self.assertAlmostEqual(a["cash"], 10_000 + pnl1, places=2)
        self.assertEqual(a["equity"], a["cash"])                # nothing left open
        self.assertEqual(self.ledger_sum(st.account_id), a["cash"])
        day = reports.daily(self.db, st.account_id)[0]
        self.assertEqual((day["status"], day["trades_closed"]), ("FINAL", len(s1["trades"])))

        s2, st2 = self.run_day("2026-11-17")                     # next day, new engine, same account
        d2 = reports.daily(self.db, st2.account_id)[-1]
        self.assertAlmostEqual(d2["starting_equity"], 10_000 + pnl1, places=2)
        pnl2 = sum(t["pnl_usd"] for t in s2["trades"])
        self.assertAlmostEqual(st2.snapshot()["cash"], 10_000 + pnl1 + pnl2, places=2)
        with self.db.read() as s:
            self.assertEqual(s.scalar(select(func.count()).select_from(PositionRecord)),
                             len(s1["trades"]) + len(s2["trades"]))

    def test_open_position_survives_a_restart(self):
        def stop_after_entry(eng):
            orig = eng._open_position

            def wrapped(*a, **kw):
                orig(*a, **kw)
                eng.stop_requested = True                       # "program closed" with a trade open
            eng._open_position = wrapped

        s1, st = self.run_day(hook=stop_after_entry)
        self.assertEqual(s1["trades"], [])
        self.assertEqual(len(st.open_positions()), 1)
        pid = st.open_positions()[0].position_id
        s2, st2 = self.run_day()                                # restart: same day, new engine
        self.assertFalse(s2["kill_switch"]["tripped"], s2["kill_switch"])   # reconciliation matched
        self.assertEqual([t["trade_id"] for t in s2["trades"]], [pid])    # taken over and closed, no re-entry
        self.assertEqual(st2.open_positions(), [])
        a = st2.snapshot()
        self.assertAlmostEqual(a["cash"], 10_000 + s2["trades"][0]["pnl_usd"], places=2)

    def test_buying_power_blocks_oversized_trade(self):
        s, st = self.run_day(balance=500)
        self.assertEqual(s["trades"], [])
        self.assertEqual(st.snapshot()["cash"], 500)
        with self.db.read() as sess:
            from spx_bot.persistence.models import SafetyEventRecord
            msgs = [m for m in sess.execute(select(SafetyEventRecord.message)
                                            .where(SafetyEventRecord.kind == "RISK_REJECTED")).scalars()]
        self.assertTrue(any("buying_power" in m for m in msgs))


if __name__ == "__main__":
    unittest.main()
