"""
API views for the persistent paper account and the trading history (all read from the database).

    GET  /api/accounts                                  all accounts (active + archived by resets)
    GET  /api/account?account_id=                       balance, buying power, equity, realized/unrealized P&L
    GET  /api/history/trades?account_id&start&end&status&date&limit
    GET  /api/history/daily?account_id&start&end        one row per trading day
    GET  /api/history/day?account_id&date=YYYY-MM-DD    one day: summary, trades, AI decisions, safety events
    GET  /api/history/performance?account_id&period=all|day|week|month&start&end
    GET  /api/history/equity?account_id&start&end       account value over time
    GET  /api/history/export?account_id&kind=daily|trades&start&end&date   -> CSV download
    POST /api/account/reset {"account", "initial_balance", "confirm": "RESET <account>"}

Without account_id: the account of the current/last session, else the live-data account.
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

from spx_bot.core.config import load_config
from spx_bot.persistence import get_database, reset_account
from spx_bot.persistence import reports

from .session import SessionManager


def _q(q: Dict, key: str, default=None):
    v = q.get(key, [default])
    return v[0] if isinstance(v, list) else v


def _db():
    cfg = load_config()
    return get_database(cfg.account.database_url), cfg


def account_id(mgr: SessionManager, q: Dict) -> Tuple[object, Optional[int]]:
    db, cfg = _db()
    raw = _q(q, "account_id")
    if raw not in (None, ""):
        return db, int(raw)
    name = _q(q, "account") or (mgr.account or {}).get("name") or cfg.account.live_account
    acct = reports.resolve_account(db, name=name)
    return db, (acct.id if acct else None)


def accounts(mgr: SessionManager, q: Dict) -> Dict:
    db, cfg = _db()
    _, default = account_id(mgr, {})
    return {"accounts": reports.list_accounts(db), "default_account_id": default, "database": db.description,
            "initial_balance_default": cfg.account.initial_balance,
            "live_account": cfg.account.live_account, "sim_account": cfg.account.sim_account}


def account(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = account_id(mgr, q)
    if aid is None:
        cfg = load_config()
        return {"exists": False, "name": _q(q, "account") or cfg.account.live_account,
                "initial_balance": cfg.account.initial_balance,
                "note": "The account is created (and funded) when its first session starts."}
    out = reports.account_overview(db, aid)
    out["exists"] = True
    out["session_running"] = bool(mgr.running and (mgr.account or {}).get("account_id") == aid)
    return out


def _need(mgr, q):
    db, aid = account_id(mgr, q)
    if aid is None:
        raise ValueError("no paper account yet - start a session first")
    return db, aid


def trades(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = _need(mgr, q)
    return {"account_id": aid, "trades": reports.trades(db, aid, _q(q, "start"), _q(q, "end"), _q(q, "status"),
                                                        _q(q, "date"), int(_q(q, "limit", 2000)))}


def daily(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = _need(mgr, q)
    return {"account_id": aid, "days": reports.daily(db, aid, _q(q, "start"), _q(q, "end"))}


def day(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = _need(mgr, q)
    if not _q(q, "date"):
        raise ValueError("date=YYYY-MM-DD is required")
    return dict(account_id=aid, **reports.day_detail(db, aid, _q(q, "date")))


def performance(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = _need(mgr, q)
    return dict(account_id=aid, **reports.performance(db, aid, _q(q, "period", "all"), _q(q, "start"), _q(q, "end")))


def equity(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = _need(mgr, q)
    return {"account_id": aid, "equity": reports.equity_series(db, aid, _q(q, "start"), _q(q, "end"))}


def export(mgr: SessionManager, q: Dict) -> Tuple[str, str]:
    db, aid = _need(mgr, q)
    kind = _q(q, "kind", "daily")
    text = reports.export_csv(db, aid, kind, _q(q, "start"), _q(q, "end"), _q(q, "date"))
    suffix = f"_{_q(q, 'date')}" if _q(q, "date") else ""
    return text, f"account{aid}_{kind}{suffix}.csv"


def reset(mgr: SessionManager, body: Dict) -> Dict:
    db, cfg = _db()
    name = str(body.get("account") or "").strip()
    if not name:
        raise ValueError("account is required")
    if mgr.running and (mgr.account or {}).get("name") == name:
        raise ValueError("stop the running session on this account before resetting it")
    balance = float(body.get("initial_balance") or cfg.account.initial_balance)
    if not (100 <= balance <= 10_000_000):
        raise ValueError("initial balance must be between $100 and $10,000,000")
    return reset_account(db, name, balance, str(body.get("confirm") or ""))


# ----------------------------------------------------------------------------- account cash
def _account_id_from_body(mgr, body: Dict):
    db, cfg = _db()
    if body.get("account_id"):
        return db, int(body["account_id"])
    _, aid = account_id(mgr, {"account": [body.get("account")]} if body.get("account") else {})
    if aid is None:
        raise ValueError("no paper account yet - start the bot once to open it")
    return db, aid


def deposit(mgr: SessionManager, body: Dict) -> Dict:
    from spx_bot.persistence.store import cash_transfer
    db, aid = _account_id_from_body(mgr, body or {})
    amt = float((body or {}).get("amount") or 0)
    if amt <= 0:
        raise ValueError("enter an amount above $0")
    return cash_transfer(db, aid, amt, (body or {}).get("note") or "Deposit")


def withdraw(mgr: SessionManager, body: Dict) -> Dict:
    from spx_bot.persistence.store import cash_transfer
    db, aid = _account_id_from_body(mgr, body or {})
    amt = float((body or {}).get("amount") or 0)
    if amt <= 0:
        raise ValueError("enter an amount above $0")
    return cash_transfer(db, aid, -amt, (body or {}).get("note") or "Withdrawal")


def transactions(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = _need(mgr, q)
    return {"account_id": aid, "transactions": reports.transactions(db, aid, _q(q, "kind", "all"),
                                                                     int(_q(q, "limit", 300)))}


def chart(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = _need(mgr, q)
    if not _q(q, "date"):
        raise ValueError("date=YYYY-MM-DD is required")
    return dict(account_id=aid, **reports.day_chart(db, aid, _q(q, "date")))


def trade(mgr: SessionManager, q: Dict) -> Dict:
    db, aid = _need(mgr, q)
    if not _q(q, "id"):
        raise ValueError("id (trade id) is required")
    return dict(account_id=aid, **reports.trade_detail(db, aid, _q(q, "id")))


# ----------------------------------------------------------------------------- recorded sessions (read-only)
def sessions(mgr: SessionManager, q: Dict) -> Dict:
    db, cfg = _db()
    name = _q(q, "account") or "all"
    rows = reports.list_sessions(db, account_name=None if name == "all" else name)
    names = {a["account_id"]: a["name"] for a in reports.list_accounts(db)}
    for r in rows:
        r["account"] = names.get(r["account_id"])
    running_id = mgr.engine.store.session_id if (mgr.running and mgr.engine is not None and mgr.engine.store) else None
    for r in rows:
        r["running"] = r["id"] == running_id
    return {"account": name, "sessions": rows}


def session(mgr: SessionManager, q: Dict) -> Dict:
    """One recorded session for replay: summary, trades, markers, decisions and every recorded update,
    sent column-wise (offsets in seconds from t0) to keep large sessions small and fast."""
    db, _ = _db()
    sid = _q(q, "id")
    if not sid:
        raise ValueError("id is required")
    d = reports.session_detail(db, int(sid))
    ticks = d.pop("ticks")
    pids = sorted({p for t in ticks for p in t["marks"]})
    t0 = ticks[0]["ts"] if ticks else None
    d["series"] = {
        "t0": t0, "n": len(ticks),
        "t": [round((t["ts"] - t0).total_seconds(), 3) for t in ticks],
        "s": [t["spot"] for t in ticks], "e": [t["equity"] for t in ticks], "u": [t["upnl"] for t in ticks],
        "m": {p: [t["marks"].get(p) for t in ticks] for p in pids},
    }
    d["read_only"] = True
    return d
