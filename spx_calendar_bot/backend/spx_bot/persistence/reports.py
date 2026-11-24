"""
Read-only reports from the database for the API / React "Trading History & Performance" page:
account overview, trade history, daily summaries, one day in detail, period performance
(day / week / month / all), equity curve and CSV exports.
"""
from __future__ import annotations

import csv
import io
import math
from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import select

from spx_bot.performance.analyzer import MIN_DAYS_FOR_SHARPE

from .db import Database
from .models import (AIDecisionRecord, Account, CashLedger, ChartPoint, DailyPerformance, EquitySnapshot,
                     PositionRecord, SafetyEventRecord, SessionTickChunk, TradeDecisionRecord, TradingSessionRecord)
from .store import active_account

TRADE_FIELDS = ["position_id", "status", "data_source", "side", "direction", "strike", "front_expiry",
                "back_expiry", "quantity", "entry_time", "entry_price", "entry_short_leg_price",
                "entry_long_leg_price", "cost_basis", "entry_fees", "exit_time", "exit_price", "exit_fees",
                "exit_reason", "realized_pnl", "return_on_risk", "last_mark", "take_profit_pct",
                "take_profit_usd", "stop_loss_pct", "session_id", "note", "decision_mode", "entry_reason",
                "exit_detail"]
DAY_FIELDS = ["trading_date", "status", "starting_equity", "ending_equity", "daily_pnl", "daily_return", "cash_flows",
              "realized_pnl", "unrealized_change", "unrealized_end", "fees", "trades_opened", "trades_closed",
              "winning_trades", "losing_trades", "win_rate", "open_positions_eod", "starting_cash",
              "ending_cash", "sessions", "finalized_at"]


def _d(v) -> Optional[date]:
    if v in (None, ""):
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def resolve_account(db: Database, account_id: Optional[int] = None, name: Optional[str] = None) -> Optional[Account]:
    with db.read() as s:
        if account_id:
            return s.get(Account, int(account_id))
        if name:
            return active_account(s, name)
        return None


# ----------------------------------------------------------------------------------- accounts
def account_dict(a: Account) -> Dict:
    deposits = float(a.net_deposits or 0.0)
    total = a.equity - a.initial_balance - deposits          # trading result only (deposits excluded)
    base = a.initial_balance + deposits
    return {"account_id": a.id, "name": a.name, "status": a.status, "initial_balance": a.initial_balance,
            "net_deposits": deposits, "funded": round(base, 2),
            "cash": a.cash_balance, "buying_power": a.buying_power, "open_value": a.open_value,
            "equity": a.equity, "realized_pnl": a.realized_pnl_total, "unrealized_pnl": a.unrealized_pnl,
            "total_pnl": round(total, 2), "total_return": round(total / base, 6) if base > 0 else None,
            "fees_total": a.fees_total, "created_at": a.created_at, "updated_at": a.updated_at,
            "archived_at": a.archived_at, "note": a.note}


def account_overview(db: Database, account_id: int) -> Dict:
    with db.read() as s:
        a = s.get(Account, account_id)
        if a is None:
            raise ValueError(f"account #{account_id} not found")
        out = account_dict(a)
        opens = s.execute(select(PositionRecord).where(PositionRecord.account_id == a.id,
                                                       PositionRecord.status == "OPEN")).scalars().all()
        out["open_positions"] = [_trade(p) for p in opens]
        out["trades_total"] = s.query(PositionRecord).filter(PositionRecord.account_id == a.id).count()
        out["trading_days"] = s.query(DailyPerformance).filter(DailyPerformance.account_id == a.id).count()
        last = s.execute(select(DailyPerformance).where(DailyPerformance.account_id == a.id)
                         .order_by(DailyPerformance.trading_date.desc())).scalars().first()
        out["last_day"] = _day(last) if last else None
        # integrity check shown in the UI: cash balance == sum of the cash ledger
        ledger = sum(float(x) for x in s.execute(select(CashLedger.amount).where(CashLedger.account_id == a.id)).scalars())
        out["ledger_balance"] = round(ledger, 2)
        out["ledger_ok"] = abs(round(ledger, 2) - a.cash_balance) < 0.005
        return out


def list_accounts(db: Database) -> List[Dict]:
    with db.read() as s:
        return [account_dict(a) for a in s.execute(select(Account).order_by(Account.name, Account.id.desc())).scalars()]


# ----------------------------------------------------------------------------------- trades
def _trade(p: PositionRecord) -> Dict:
    d = {k: getattr(p, k) for k in TRADE_FIELDS}
    d["trade_date"] = p.entry_date
    d["exit_date"] = p.exit_date
    d["holding_minutes"] = round((p.exit_time - p.entry_time).total_seconds() / 60, 2) if p.exit_time else None
    d["unrealized_pnl"] = (round((p.last_mark - p.entry_price) * 100 * p.quantity - p.entry_fees, 2)
                           if p.status == "OPEN" and p.last_mark is not None else None)
    return d


def trades(db: Database, account_id: int, start=None, end=None, status: Optional[str] = None,
           day=None, limit: int = 2000) -> List[Dict]:
    start, end, day = _d(start), _d(end), _d(day)
    with db.read() as s:
        q = select(PositionRecord).where(PositionRecord.account_id == account_id)
        if status:
            q = q.where(PositionRecord.status == status.upper())
        if day:   # trades opened OR closed that day
            q = q.where((PositionRecord.entry_date == day) | (PositionRecord.exit_date == day))
        if start:
            q = q.where(PositionRecord.entry_date >= start)
        if end:
            q = q.where(PositionRecord.entry_date <= end)
        q = q.order_by(PositionRecord.entry_time.desc()).limit(max(1, min(int(limit), 10000)))
        return [_trade(p) for p in s.execute(q).scalars()]


# ----------------------------------------------------------------------------------- days
def _day(r: DailyPerformance) -> Dict:
    return {k: getattr(r, k) for k in DAY_FIELDS}


def daily(db: Database, account_id: int, start=None, end=None) -> List[Dict]:
    start, end = _d(start), _d(end)
    with db.read() as s:
        q = select(DailyPerformance).where(DailyPerformance.account_id == account_id)
        if start:
            q = q.where(DailyPerformance.trading_date >= start)
        if end:
            q = q.where(DailyPerformance.trading_date <= end)
        return [_day(r) for r in s.execute(q.order_by(DailyPerformance.trading_date)).scalars()]


def day_detail(db: Database, account_id: int, day) -> Dict:
    day = _d(day)
    with db.read() as s:
        r = s.execute(select(DailyPerformance).where(DailyPerformance.account_id == account_id,
                                                     DailyPerformance.trading_date == day)).scalar_one_or_none()
        ai = s.execute(select(AIDecisionRecord).where(AIDecisionRecord.account_id == account_id,
                                                      AIDecisionRecord.trading_date == day)
                       .order_by(AIDecisionRecord.ts)).scalars().all()
        safety = s.execute(select(SafetyEventRecord).where(SafetyEventRecord.account_id == account_id,
                                                           SafetyEventRecord.trading_date == day)
                           .order_by(SafetyEventRecord.ts)).scalars().all()
        sessions = s.execute(select(TradingSessionRecord).where(TradingSessionRecord.account_id == account_id,
                                                                TradingSessionRecord.trading_date == day)).scalars().all()
        decisions = s.execute(select(TradeDecisionRecord).where(TradeDecisionRecord.account_id == account_id,
                                                                TradeDecisionRecord.trading_date == day)
                              .order_by(TradeDecisionRecord.ts)).scalars().all()
        ledger = s.execute(select(CashLedger).where(CashLedger.account_id == account_id, CashLedger.trading_date == day)
                           .order_by(CashLedger.id)).scalars().all()
        return {
            "date": day,
            "summary": _day(r) if r else None,
            "trades": trades(db, account_id, day=day),
            "ai_decisions": [{k: getattr(x, k) for k in ("ts", "source", "engine", "reason", "status", "accepted",
                                                         "proposed", "applied", "rejected", "rationale",
                                                         "params_version")} for x in ai],
            "safety_events": [{k: getattr(x, k) for k in ("ts", "kind", "severity", "message")} for x in safety],
            "trade_decisions": [{k: getattr(x, k) for k in ("ts", "kind", "action", "code", "side", "position_ref",
                                                            "summary", "reasons", "engine")} for x in decisions],
            "sessions": [{k: getattr(x, k) for k in ("id", "started_at", "ended_at", "data_source", "label",
                                                     "end_state")} for x in sessions],
            "cash_ledger": [{k: getattr(x, k) for k in ("ts", "kind", "amount", "balance_after", "position_ref",
                                                        "description")} for x in ledger],
            "equity": equity_series(db, account_id, start=day, end=day, max_points=400),
        }


def equity_series(db: Database, account_id: int, start=None, end=None, max_points: int = 600) -> List[Dict]:
    start, end = _d(start), _d(end)
    with db.read() as s:
        q = select(EquitySnapshot).where(EquitySnapshot.account_id == account_id)
        if start:
            q = q.where(EquitySnapshot.trading_date >= start)
        if end:
            q = q.where(EquitySnapshot.trading_date <= end)
        # recording order: simulated sessions may replay the same market time more than once
        rows = s.execute(q.order_by(EquitySnapshot.id)).scalars().all()
    step = max(1, math.ceil(len(rows) / max_points))
    keep = rows[::step] + ([rows[-1]] if rows and (len(rows) - 1) % step else [])
    return [{"ts": r.ts, "equity": r.equity, "cash": r.cash, "unrealized": r.unrealized,
             "realized_total": r.realized_total, "open_positions": r.open_positions} for r in keep]


# ----------------------------------------------------------------------------------- performance
def _period_key(d: date, period: str) -> str:
    if period == "week":
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"
    if period == "month":
        return f"{d:%Y-%m}"
    if period == "day":
        return d.isoformat()
    return "all"


def _stats(days: List[Dict], closed: List[Dict]) -> Dict:
    pnls = [float(t["realized_pnl"] or 0) for t in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    rets = [float(d["daily_return"] or 0) for d in days]
    sd = _stdev(rets)
    sharpe = (round(sum(rets) / len(rets) / sd * math.sqrt(252), 2)
              if sd and len(rets) >= MIN_DAYS_FOR_SHARPE else None)
    start_eq = float(days[0]["starting_equity"]) if days else None
    end_eq = float(days[-1]["ending_equity"]) if days else None
    trading_pnl = sum(float(d["daily_pnl"] or 0) for d in days)
    flows = sum(float(d.get("cash_flows") or 0) for d in days)
    # max drawdown on the trading-only equity curve (deposits / withdrawals removed)
    curve, acc = [], start_eq or 0.0
    for d in days:
        acc += float(d["daily_pnl"] or 0)
        curve.append(acc)
    peak, mdd, mdd_pct = None, 0.0, 0.0
    for v in ([start_eq] if start_eq is not None else []) + curve:
        peak = v if peak is None else max(peak, v)
        if peak and v - peak < mdd:
            mdd, mdd_pct = v - peak, (v - peak) / peak
    gp, gl = sum(wins), -sum(losses)
    return {
        "trading_days": len(days),
        "starting_equity": start_eq, "ending_equity": end_eq,
        "pnl": round(trading_pnl, 2) if days else 0.0,
        # return on the money actually put in (starting value + deposits - withdrawals in the period)
        "return": (round(trading_pnl / (start_eq + flows), 6) if days and (start_eq + flows) > 0 else None),
        "realized_pnl": round(sum(pnls), 2),
        "trades": len(pnls), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(pnls), 4) if pnls else None,
        "avg_win": round(gp / len(wins), 2) if wins else None,
        "avg_loss": round(-gl / len(losses), 2) if losses else None,
        "profit_factor": round(gp / gl, 3) if gl > 0 else None,
        "expectancy": round(sum(pnls) / len(pnls), 2) if pnls else None,
        "green_days": sum(1 for d in days if (d["daily_pnl"] or 0) > 0),
        "red_days": sum(1 for d in days if (d["daily_pnl"] or 0) < 0),
        "flat_days": sum(1 for d in days if (d["daily_pnl"] or 0) == 0),
        "best_day": max(days, key=lambda d: d["daily_pnl"] or 0)["trading_date"] if days else None,
        "best_day_pnl": max((d["daily_pnl"] or 0) for d in days) if days else None,
        "worst_day": min(days, key=lambda d: d["daily_pnl"] or 0)["trading_date"] if days else None,
        "worst_day_pnl": min((d["daily_pnl"] or 0) for d in days) if days else None,
        "sharpe_daily": sharpe,
        "sharpe_note": None if sharpe is not None else f"needs at least {MIN_DAYS_FOR_SHARPE} trading days with returns",
        "max_drawdown_usd": round(mdd, 2), "max_drawdown_pct": round(mdd_pct, 6),
    }


def _stdev(xs: List[float]) -> Optional[float]:
    if len(xs) < 2:
        return None
    mu = sum(xs) / len(xs)
    return math.sqrt(sum((x - mu) ** 2 for x in xs) / (len(xs) - 1))


def performance(db: Database, account_id: int, period: str = "all", start=None, end=None) -> Dict:
    """Overall statistics plus a breakdown per day / week / month."""
    if period not in ("day", "week", "month", "all"):
        raise ValueError("period must be day | week | month | all")
    days = daily(db, account_id, start, end)
    closed = [t for t in trades(db, account_id, status="CLOSED", limit=10000)
              if (not _d(start) or t["exit_date"] >= _d(start)) and (not _d(end) or t["exit_date"] <= _d(end))]
    groups: "OrderedDict[str, Dict]" = OrderedDict()
    for d in days:
        groups.setdefault(_period_key(d["trading_date"], period), {"days": [], "trades": []})["days"].append(d)
    for t in closed:
        groups.setdefault(_period_key(t["exit_date"], period), {"days": [], "trades": []})["trades"].append(t)
    breakdown = [dict(period=k, **_stats(v["days"], v["trades"])) for k, v in sorted(groups.items())]
    cum, curve = 0.0, []
    for d in days:
        cum += float(d["daily_pnl"] or 0)
        curve.append({"trading_date": d["trading_date"], "ending_equity": d["ending_equity"],
                      "daily_pnl": d["daily_pnl"], "cumulative_pnl": round(cum, 2)})
    return {"period": period, "overall": _stats(days, closed), "breakdown": breakdown, "curve": curve}


# ----------------------------------------------------------------------------------- CSV exports
def _csv(rows: List[Dict], fields: List[str]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: (v.isoformat(sep=" ") if isinstance(v, datetime) else v) for k, v in r.items()})
    return buf.getvalue()


def export_csv(db: Database, account_id: int, kind: str, start=None, end=None, day=None) -> str:
    if kind == "daily":
        return _csv(daily(db, account_id, start, end), DAY_FIELDS)
    if kind == "trades":
        rows = trades(db, account_id, start=start, end=end, day=day, limit=10000)
        return _csv(rows, ["trade_date", "exit_date", "holding_minutes"] + TRADE_FIELDS)
    raise ValueError("kind must be daily | trades")


def week_bounds(d: date) -> (date, date):
    start = d - timedelta(days=d.weekday())
    return start, start + timedelta(days=6)



# ----------------------------------------------------------------------------------- cash ledger
LEDGER_LABELS = {"INITIAL_DEPOSIT": "Account opened", "DEPOSIT": "Deposit", "WITHDRAWAL": "Withdrawal",
                 "OPEN_DEBIT": "Position opened", "CLOSE_CREDIT": "Position closed",
                 "SETTLEMENT_CREDIT": "Position settled", "FEE": "Commission"}


def transactions(db: Database, account_id: int, kind: str = "all", limit: int = 300) -> List[Dict]:
    """Newest first. kind='cash' -> only deposits / withdrawals / account opening."""
    with db.read() as s:
        q = select(CashLedger).where(CashLedger.account_id == account_id)
        if kind == "cash":
            q = q.where(CashLedger.kind.in_(("INITIAL_DEPOSIT", "DEPOSIT", "WITHDRAWAL")))
        rows = s.execute(q.order_by(CashLedger.id.desc()).limit(max(1, min(int(limit), 5000)))).scalars().all()
        return [{"id": r.id, "time": r.created_at, "market_time": r.ts, "trading_date": r.trading_date, "kind": r.kind,
                 "label": LEDGER_LABELS.get(r.kind, r.kind), "amount": r.amount, "balance_after": r.balance_after,
                 "position": r.position_ref, "description": r.description} for r in rows]


# ----------------------------------------------------------------------------------- charts
def _marker_rows(rows: List[PositionRecord]) -> List[Dict]:
    out = []
    for p in rows:
        f, x = p.entry_features or {}, p.exit_features or {}
        base = {"position_id": p.position_id, "side": p.side, "strike": p.strike, "quantity": p.quantity,
                "front_expiry": p.front_expiry, "back_expiry": p.back_expiry}
        out.append(dict(base, type="entry", ts=p.entry_time, spot=f.get("spot"), price=p.entry_price))
        if p.status == "CLOSED" and p.exit_time:
            out.append(dict(base, type="exit", ts=p.exit_time, spot=x.get("spot"), price=p.exit_price,
                            pnl=p.realized_pnl, reason=p.exit_reason))
    return out


def day_chart(db: Database, account_id: int, day) -> Dict:
    """SPX + calendar values of one trading day (latest session that day) with entry / exit markers."""
    day = _d(day)
    with db.read() as s:
        tsid = s.execute(select(SessionTickChunk.session_id).where(SessionTickChunk.account_id == account_id,
                                                                    SessionTickChunk.trading_date == day)
                         .order_by(SessionTickChunk.id.desc()).limit(1)).scalar_one_or_none()
        if tsid is not None:                  # full recording (every price update)
            full = [t for t in _ticks(s, tsid) if t["ts"].date() == day]
            positions = s.execute(select(PositionRecord).where(
                PositionRecord.session_id == tsid,
                (PositionRecord.entry_date == day) | (PositionRecord.exit_date == day))).scalars().all()
            src = s.execute(select(SessionTickChunk.source).where(SessionTickChunk.session_id == tsid).limit(1)).scalar()
            return {"date": day, "source": src, "resolution_s": 1, "session_id": tsid,
                    "points": [{"ts": t["ts"], "spot": t["spot"], "marks": t["marks"]} for t in full],
                    "markers": _marker_rows(positions)}
        sid = s.execute(select(ChartPoint.session_id).where(ChartPoint.account_id == account_id,
                                                            ChartPoint.trading_date == day)
                        .order_by(ChartPoint.id.desc()).limit(1)).scalar_one_or_none()
        pts = s.execute(select(ChartPoint).where(ChartPoint.account_id == account_id, ChartPoint.trading_date == day,
                                                 ChartPoint.session_id == sid).order_by(ChartPoint.id)).scalars().all() \
            if sid is not None else []
        q = select(PositionRecord).where(PositionRecord.account_id == account_id,
                                         (PositionRecord.entry_date == day) | (PositionRecord.exit_date == day))
        if sid is not None:
            q = q.where(PositionRecord.session_id == sid)
        positions = s.execute(q).scalars().all()
        return {"date": day, "source": pts[0].source if pts else None, "resolution_s": 5,
                "points": [{"ts": p.ts, "spot": p.spot, "marks": p.marks or {}} for p in pts],
                "markers": _marker_rows(positions)}


def trade_detail(db: Database, account_id: int, position_id: str) -> Dict:
    with db.read() as s:
        p = s.execute(select(PositionRecord).where(PositionRecord.account_id == account_id,
                                                   PositionRecord.position_id == position_id)).scalar_one_or_none()
        if p is None:
            raise ValueError("trade not found")
        t = _trade(p)
        end = p.exit_time or datetime.max
        full = _ticks(s, p.session_id, p.entry_time, end) if p.session_id else []
        if full:
            t.update({"chart": [{"ts": x["ts"], "spot": x["spot"], "value": x["marks"].get(p.position_id)} for x in full],
                      "markers": _marker_rows([p]), "decision_mode": p.decision_mode,
                      "duration_minutes": t.get("holding_minutes")})
            return t
        pts = s.execute(select(ChartPoint).where(ChartPoint.account_id == account_id,
                                                 ChartPoint.session_id == p.session_id,
                                                 ChartPoint.ts >= p.entry_time, ChartPoint.ts <= end)
                        .order_by(ChartPoint.id)).scalars().all() if p.session_id else []
        t.update({"chart": [{"ts": x.ts, "spot": x.spot, "value": (x.marks or {}).get(p.position_id)} for x in pts],
                  "markers": _marker_rows([p]), "decision_mode": p.decision_mode,
                  "duration_minutes": t.get("holding_minutes")})
        return t



# ----------------------------------------------------------------------------------- sessions (history replay)
def _ticks(s, session_id: int, start=None, end=None) -> List[Dict]:
    """Decompress a session's recorded updates (in recording order)."""
    out = []
    for c in s.execute(select(SessionTickChunk).where(SessionTickChunk.session_id == session_id)
                       .order_by(SessionTickChunk.id)).scalars():
        d = c.data or {}
        for i, off in enumerate(d.get("t") or []):
            ts = c.t0 + timedelta(seconds=off)
            if (start and ts < start) or (end and ts > end):
                continue
            out.append({"ts": ts, "spot": d["s"][i], "equity": (d.get("e") or [None])[i] if d.get("e") else None,
                        "upnl": (d.get("u") or [None])[i] if d.get("u") else None,
                        "marks": {p: v[i] for p, v in (d.get("m") or {}).items() if v[i] is not None},
                        "bids": {p: v[i] for p, v in (d.get("b") or {}).items() if v[i] is not None},
                        "asks": {p: v[i] for p, v in (d.get("a") or {}).items() if v[i] is not None}})
    return out


def _session_row(s, x: TradingSessionRecord) -> Dict:
    pos = s.execute(select(PositionRecord).where(PositionRecord.session_id == x.id)).scalars().all()
    closed = [p for p in pos if p.status == "CLOSED"]
    pnl = sum(float(p.realized_pnl or 0) for p in closed)
    wins = sum(1 for p in closed if (p.realized_pnl or 0) > 0)
    return {"id": x.id, "account_id": x.account_id, "label": x.label, "data_source": x.data_source,
            "trading_date": x.trading_date, "started_at": x.started_at, "ended_at": x.ended_at,
            "end_state": x.end_state, "market_start": x.market_start, "market_end": x.market_end,
            "ticks": int(x.ticks or 0), "start_equity": x.start_equity, "end_equity": x.end_equity,
            "trades": len(closed), "open_positions": len(pos) - len(closed), "wins": wins,
            "losses": len(closed) - wins, "realized_pnl": round(pnl, 2),
            "win_rate": round(wins / len(closed), 4) if closed else None}


def list_sessions(db: Database, account_id: Optional[int] = None, account_name: Optional[str] = None,
                  limit: int = 200) -> List[Dict]:
    with db.read() as s:
        q = select(TradingSessionRecord)
        if account_id:
            q = q.where(TradingSessionRecord.account_id == account_id)
        elif account_name:
            ids = [a.id for a in s.execute(select(Account).where(Account.name == account_name)).scalars()]
            q = q.where(TradingSessionRecord.account_id.in_(ids or [-1]))
        rows = s.execute(q.order_by(TradingSessionRecord.id.desc()).limit(limit)).scalars().all()
        return [_session_row(s, x) for x in rows]


def session_detail(db: Database, session_id: int) -> Dict:
    """Everything recorded for one session (read-only): metadata, summary, trades, markers, decisions,
    and the full sequence of price updates exactly as they were recorded."""
    with db.read() as s:
        x = s.get(TradingSessionRecord, int(session_id))
        if x is None:
            raise ValueError("session not found")
        info = _session_row(s, x)
        positions = s.execute(select(PositionRecord).where(PositionRecord.session_id == x.id)
                              .order_by(PositionRecord.entry_time)).scalars().all()
        decisions = s.execute(select(TradeDecisionRecord).where(TradeDecisionRecord.session_id == x.id)
                              .order_by(TradeDecisionRecord.ts)).scalars().all()
        ticks = _ticks(s, x.id)
        resolution = "recorded every price update"
        if not ticks:                       # sessions recorded before full recording existed
            pts = s.execute(select(ChartPoint).where(ChartPoint.session_id == x.id).order_by(ChartPoint.id)).scalars().all()
            ticks = [{"ts": p.ts, "spot": p.spot, "equity": None, "upnl": None, "marks": p.marks or {},
                      "bids": {}, "asks": {}} for p in pts]
            resolution = "5-second samples (older session)" if ticks else "no price history recorded"
        eq = [t["equity"] for t in ticks if t.get("equity") is not None]
        info.update(start_equity=info["start_equity"] if info["start_equity"] is not None else (eq[0] if eq else None),
                    end_equity=info["end_equity"] if info["end_equity"] is not None else (eq[-1] if eq else None))
        return {"session": info, "resolution": resolution, "ticks": ticks,
                "markers": _marker_rows(positions), "trades": [_trade(p) for p in positions],
                "decisions": [{"ts": d.ts, "kind": d.kind, "action": d.action, "summary": d.summary,
                               "position": d.position_ref} for d in decisions]}
