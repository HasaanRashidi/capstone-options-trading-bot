"""
HTTP API for the React frontend (Python standard library only).

    GET  /api/health                  liveness
    GET  /api/options                 sources, scenarios, recorded CSV files, AI engines, defaults, bounds
    GET  /api/state                   session + live status (positions, metrics, params, kill switch, data source)
    GET  /api/events?after=<seq>      bot event log (incremental)
    GET  /api/market                  latest option-chain snapshot + the calendars the strategy would pick
    GET  /api/chain                   Trading page: option chain (bid/ask/IV), the bot's calendars and positions
    GET  /api/series                  P&L curve, SPX, each position's value over time (+ its TP/SL)
    GET  /api/trades                  closed trades + performance metrics
    GET  /api/orders                  paper orders
    GET  /api/ai                      AI suggestions, parameter history, current parameters
    GET  /api/safety                  safety checks, risk limits, monitors, warnings, kill switch
    GET  /api/decisions               AI trade decisions: CALL / PUT / NO TRADE, exit advice, activity log
    GET  /api/learning                learning system: active model, versions, runs, risk metrics, analysis
    POST /api/learning/run            run a learning cycle now (background)
    POST /api/session/start           {"source","scenario","speed","mode","ai","date","csv_file","strategy"}
    POST /api/session/stop
    POST /api/commands                {"type": pause|resume|enter|exit|set_params|ask_ai|kill, ...}

    Persistent paper account + trading history (database, see api/history.py):
    GET  /api/accounts, /api/account, /api/history/trades|daily|day|performance|equity|export
    POST /api/account/reset           {"account", "initial_balance", "confirm": "RESET <account>"}
    POST /api/account/deposit|withdraw {"account_id" | "account", "amount", "note"}   simulated money only
    GET  /api/account/transactions    cash ledger (deposits, withdrawals, trades, commissions)
    GET  /api/chart?after=<seq>       live chart rows (SPX + calendar values) and entry / exit markers
    GET  /api/history/chart?date=     a previous day's chart with its markers;  /api/history/trade?id=  one trade
    GET  /api/sessions?account=       recorded sessions;  /api/sessions/detail?id=  one session for replay (read-only)

Everything else is served from frontend/dist (the built React app), if present.
Binds to 127.0.0.1 only (this computer). PAPER TRADING ONLY.
"""
from __future__ import annotations

import json
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from spx_bot.core.config import PROJECT_ROOT
from spx_bot.performance.recording import to_jsonable
from spx_bot.safety import LiveTradingBlocked

from spx_bot.persistence import AccountResetRefused

from . import history, learning_api, views
from .session import SessionManager

FRONTEND_DIST = PROJECT_ROOT.parent / "frontend" / "dist"
MANAGER = SessionManager()

GET_ROUTES = {
    "/api/health": lambda q: {"ok": True, "service": "spx-calendar-bot", "paper_only": True},
    "/api/options": lambda q: views.options(MANAGER),
    "/api/state": lambda q: views.state(MANAGER),
    "/api/events": lambda q: views.events(MANAGER, int(q.get("after", ["0"])[0] or 0)),
    "/api/market": lambda q: views.market(MANAGER),
    "/api/chain": lambda q: views.chain(MANAGER, float(q.get("width", ["80"])[0] or 80)),
    "/api/series": lambda q: views.series(MANAGER),
    "/api/trades": lambda q: views.trades(MANAGER),
    "/api/orders": lambda q: views.orders(MANAGER),
    "/api/ai": lambda q: views.ai(MANAGER),
    "/api/safety": lambda q: views.safety(MANAGER),
    "/api/decisions": lambda q: views.decisions(MANAGER),
    "/api/learning": lambda q: learning_api.status(MANAGER, q),
    "/api/settings": lambda q: views.settings(MANAGER),
    "/api/chart": lambda q: views.chart(MANAGER, int(q.get("after", ["0"])[0] or 0)),
    "/api/scenarios": lambda q: views.scenarios(),
    "/api/account/transactions": lambda q: history.transactions(MANAGER, q),
    "/api/history/chart": lambda q: history.chart(MANAGER, q),
    "/api/history/trade": lambda q: history.trade(MANAGER, q),
    "/api/sessions": lambda q: history.sessions(MANAGER, q),
    "/api/sessions/detail": lambda q: history.session(MANAGER, q),
    "/api/accounts": lambda q: history.accounts(MANAGER, q),
    "/api/account": lambda q: history.account(MANAGER, q),
    "/api/history/trades": lambda q: history.trades(MANAGER, q),
    "/api/history/daily": lambda q: history.daily(MANAGER, q),
    "/api/history/day": lambda q: history.day(MANAGER, q),
    "/api/history/performance": lambda q: history.performance(MANAGER, q),
    "/api/history/equity": lambda q: history.equity(MANAGER, q),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "spx-bot-api/1.0"

    # ------------------------------------------------------------ helpers
    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(to_jsonable(payload), separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n > 100_000:
            raise ValueError("request too large")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    # ------------------------------------------------------------ routes
    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/api/history/export":
            try:
                text, filename = history.export(MANAGER, parse_qs(url.query))
            except (ValueError, TypeError) as exc:
                return self._json({"error": str(exc)}, 400)
            body = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path.startswith("/api/"):
            fn = GET_ROUTES.get(url.path)
            if fn is None:
                return self._json({"error": "not found"}, 404)
            try:
                return self._json(fn(parse_qs(url.query)))
            except (ValueError, TypeError) as exc:
                return self._json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001
                return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
        return self._static(url.path)

    def do_POST(self):  # noqa: N802
        url = urlparse(self.path)
        try:
            body = self._body()
            if url.path == "/api/session/start":
                return self._json({"ok": True, "session": MANAGER.start(body)})
            if url.path == "/api/session/stop":
                return self._json({"ok": True, "session": MANAGER.stop()})
            if url.path == "/api/commands":
                return self._json({"ok": True, "command": MANAGER.send(body)})
            if url.path == "/api/account/deposit":
                return self._json({"ok": True, "transaction": history.deposit(MANAGER, body)})
            if url.path == "/api/account/withdraw":
                return self._json({"ok": True, "transaction": history.withdraw(MANAGER, body)})
            if url.path == "/api/settings":
                return self._json({"ok": True, "settings": views.save_settings(MANAGER, body)})
            if url.path == "/api/learning/run":
                return self._json({"ok": True, "learning": learning_api.run_now(MANAGER, body)})
            if url.path == "/api/account/reset":
                return self._json({"ok": True, "reset": history.reset(MANAGER, body)})
            return self._json({"error": "not found"}, 404)
        except AccountResetRefused as exc:
            return self._json({"ok": False, "error": str(exc)}, 409)
        except LiveTradingBlocked as exc:
            return self._json({"ok": False, "error": f"Refused by paper-only safety guard: {exc}"}, 403)
        except (ValueError, TypeError, KeyError, json.JSONDecodeError, FileNotFoundError) as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)

    def _static(self, path: str) -> None:
        if not FRONTEND_DIST.exists():
            body = (b"<h3>Frontend not built.</h3><p>Run <code>npm install</code> and <code>npm run build</code> in "
                    b"<code>frontend/</code>, or use the dev server: <code>npm run dev</code> "
                    b"(http://localhost:5173).</p>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
            return
        target = (FRONTEND_DIST / path.lstrip("/")).resolve()
        if not str(target).startswith(str(FRONTEND_DIST.resolve())) or not target.is_file():
            target = FRONTEND_DIST / "index.html"          # single-page app fallback
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):   # quiet terminal
        pass


def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"SPX calendar bot API on http://{host}:{port}  (PAPER TRADING ONLY)")
    if FRONTEND_DIST.exists():
        print(f"React app:  http://{host}:{port}/")
    else:
        print("React app not built yet: cd frontend && npm install && npm run dev  ->  http://localhost:5173")
    print("Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
        MANAGER.stop()
    finally:
        httpd.server_close()
