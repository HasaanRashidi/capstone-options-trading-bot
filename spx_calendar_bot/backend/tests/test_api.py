"""HTTP API used by the React frontend: endpoints, session control, commands."""
import json
import logging
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from spx_bot.api import server

logging.getLogger("spx_bot").setLevel(logging.CRITICAL + 1)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        server.MANAGER.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return json.loads(r.read())

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait_finished(self, timeout=60):
        t0 = time.time()
        while server.MANAGER.running and time.time() - t0 < timeout:
            time.sleep(0.2)

    def test_1_options_and_health(self):
        self.assertTrue(self.get("/api/health")["paper_only"])
        o = self.get("/api/options")
        self.assertIn("calm", o["scenarios"])
        self.assertIn("take_profit_pct", o["defaults"])

    def test_2_full_session_through_api(self):
        code, r = self.post("/api/session/start", {"source": "sim", "scenario": "normal", "speed": 0, "mode": "both",
                                                           "strategy": {"use_model": False, "decision_mode": "rules"}})
        self.assertEqual(code, 200, r)
        self.wait_finished()
        st = self.get("/api/state")
        self.assertEqual(st["status"]["data_source"], "SIMULATED")
        self.assertEqual(st["status"]["state"], "FINISHED")
        self.assertIn("realized_pnl", st["status"]["metrics"])
        tr = self.get("/api/trades")
        self.assertEqual(len(tr["trades"]), 2)
        self.assertTrue(self.get("/api/ai")["suggestions"])
        sf = self.get("/api/safety")
        self.assertTrue(any(c["kind"] == "PRE_TRADE" for c in sf["checks"]))
        self.assertEqual(sf["paper"]["is_paper"], True)
        mk = self.get("/api/market")
        self.assertTrue(mk["available"])
        self.assertEqual({c["side"] for c in mk["candidates"]}, {"call", "put"})
        se = self.get("/api/series")
        self.assertEqual(len(se["positions"]), 2)
        self.assertTrue(se["positions"][0]["marks"])
        ev = self.get("/api/events?after=0")
        self.assertTrue(ev["events"])
        self.assertEqual(self.get(f"/api/events?after={ev['last_seq']}")["events"], [])
        self.assertTrue(self.get("/api/orders")["orders"])

    def test_3_commands_and_validation(self):
        code, r = self.post("/api/commands", {"type": "pause"})
        self.assertEqual(code, 400)                       # no running session
        code, r = self.post("/api/session/start", {"source": "sim", "scenario": "calm", "speed": 3000, "mode": "call"})
        self.assertEqual(code, 200, r)
        code, r = self.post("/api/commands", {"type": "explode"})
        self.assertEqual(code, 400)
        code, r = self.post("/api/session/start", {"source": "sim"})
        self.assertEqual(code, 400)                       # one session at a time
        code, r = self.post("/api/commands", {"type": "kill"})
        self.assertEqual(code, 200, r)
        self.wait_finished()
        st = self.get("/api/state")["status"]
        self.assertTrue(st["kill"]["tripped"])
        self.assertEqual(st["positions"], [])

    def test_4_bad_csv_rejected(self):
        code, r = self.post("/api/session/start", {"source": "csv", "csv_file": "../../secret.csv"})
        self.assertEqual(code, 400)

    def test_5_persistent_account_and_history(self):
        code, r = self.post("/api/session/start", {"source": "sim", "scenario": "normal", "speed": 0, "mode": "both",
                                                   "account": "api-test", "strategy": {"use_model": False, "decision_mode": "rules"}})
        self.assertEqual(code, 200, r)
        self.wait_finished()
        aid = r["session"]["account"]["account_id"]
        acct = self.get(f"/api/account?account_id={aid}")
        self.assertTrue(acct["exists"] and acct["ledger_ok"])
        trades = self.get(f"/api/history/trades?account_id={aid}")["trades"]
        self.assertEqual(len(trades), 2)
        self.assertAlmostEqual(acct["equity"], acct["initial_balance"] + sum(t["realized_pnl"] for t in trades), 2)
        days = self.get(f"/api/history/daily?account_id={aid}")["days"]
        self.assertEqual(days[-1]["status"], "FINAL")
        d = self.get(f"/api/history/day?account_id={aid}&date={days[-1]['trading_date']}")
        self.assertEqual(len(d["trades"]), 2)
        self.assertTrue(d["ai_decisions"])
        self.assertTrue(d["safety_events"])
        perf = self.get(f"/api/history/performance?account_id={aid}&period=month")
        self.assertEqual(perf["overall"]["trades"], 2)
        with urllib.request.urlopen(f"{self.base}/api/history/export?account_id={aid}&kind=trades") as resp:
            self.assertIn("text/csv", resp.headers["Content-Type"])
            self.assertEqual(len(resp.read().decode().strip().splitlines()), 3)
        self.assertTrue(any(a["account_id"] == aid for a in self.get("/api/accounts")["accounts"]))
        code, r = self.post("/api/account/reset", {"account": "api-test", "confirm": "yes please"})
        self.assertEqual(code, 409)                       # wrong confirmation phrase
        code, r = self.post("/api/account/reset", {"account": "api-test", "initial_balance": 2500,
                                                   "confirm": "RESET api-test"})
        self.assertEqual(code, 200, r)
        new = self.get("/api/account?account=api-test")
        self.assertEqual((new["equity"], new["account_id"]), (2500, r["reset"]["account_id"]))
        self.assertEqual(len(self.get(f"/api/history/trades?account_id={aid}")["trades"]), 2)   # history kept

    def test_6_playback_chart_and_cash(self):
        code, r = self.post("/api/session/start", {"source": "sim", "scenario": "pinned", "speed": 120,
                                                   "account": "api-play", "ai": "none"})
        self.assertEqual(code, 200, r)
        try:
            self.assertEqual(r["session"]["playback"]["speed"], 120)
            time.sleep(1.5)
            ch = self.get("/api/chart?after=0")
            self.assertTrue(ch["rows"])
            self.assertIn("1-second", ch["resolution"])
            seconds = {row["ts"][17:19] for row in ch["rows"][:30]}
            self.assertGreater(len(seconds), 10)                       # one row per simulated second
            self.assertEqual(self.get(f"/api/chart?after={ch['last_seq'] + 10**9}")["rows"], [])
            code, r = self.post("/api/commands", {"type": "playback", "action": "pause"})
            self.assertEqual((code, r["command"]["paused"]), (200, True))
            t0 = self.get("/api/state")["status"]["market_time"]
            time.sleep(0.8)
            self.assertEqual(self.get("/api/state")["status"]["market_time"], t0)
            code, r = self.post("/api/commands", {"type": "playback", "action": "speed", "speed": 7})
            self.assertEqual(code, 400)                               # not an offered speed
            self.post("/api/commands", {"type": "playback", "action": "speed", "speed": 10})
            self.post("/api/commands", {"type": "playback", "action": "resume"})
            code, r = self.post("/api/account/deposit", {"account": "api-play", "amount": 5000, "note": "Top up"})
            self.assertEqual((code, r["transaction"]["cash"]), (200, 15000))
            code, r = self.post("/api/account/withdraw", {"account": "api-play", "amount": 2000})
            self.assertEqual((code, r["transaction"]["cash"]), (200, 13000))
            code, r = self.post("/api/account/withdraw", {"account": "api-play", "amount": 10**6})
            self.assertEqual(code, 400)
            acct = self.get("/api/account?account=api-play")
            self.assertEqual((acct["total_pnl"], acct["net_deposits"]), (0, 3000))
            tx = self.get(f"/api/account/transactions?account_id={acct['account_id']}&kind=cash")["transactions"]
            self.assertEqual([t["label"] for t in tx], ["Withdrawal", "Deposit", "Account opened"])
            self.assertTrue(any(s["id"] == "flash_crash" for s in self.get("/api/scenarios")["scenarios"]))
        finally:
            self.post("/api/session/stop", {})


if __name__ == "__main__":
    unittest.main()
