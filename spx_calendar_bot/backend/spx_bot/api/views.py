"""
API views: turn the running engine's state into JSON for the React frontend.
Read-only except commands/session (see server.py for the route table).
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Dict, List

from spx_bot.core.models import Right
from spx_bot.execution.strategy import CalendarSpreadStrategy
from spx_bot.data_input.simulated import SCENARIOS
from spx_bot.performance.recording import to_jsonable
from spx_bot.safety import AI_TUNABLE_PARAMS, MAX_STEP

from .session import SessionManager

SOURCE_INFO = {
    "SIMULATED": {"label": "Simulated", "kind": "simulated",
                  "note": "Synthetic prices from the project's SPX simulator (Black-Scholes premiums, simulated "
                          "bid/ask). NOT real market data."},
    "DELAYED_REAL": {"label": "Delayed real data", "kind": "delayed",
                     "note": "Real SPX/SPXW quotes, about 15 minutes delayed (Yahoo Finance or Cboe). The bot's clock "
                             "runs 15 minutes behind to match. Orders are still paper: fills are simulated against "
                             "these real quotes."},
    "HISTORICAL": {"label": "Historical", "kind": "historical",
                   "note": "Recorded or purchased market data replayed from a CSV file."},
    "LIVE_IBKR": {"label": "Live IBKR", "kind": "live", "note": "Real-time Interactive Brokers market data."},
}


def _m(x):
    return None if x is None else round(x, 4)


def options(mgr: SessionManager) -> Dict:
    from spx_bot.core.config import load_config
    cfg = load_config()
    return {
        "sources": [{"id": "sim", "label": "Simulated market", "data": "SIMULATED"},
                    {"id": "yahoo", "label": "Yahoo Finance (real, ~15 min delayed)", "data": "DELAYED_REAL"},
                    {"id": "cboe", "label": "Cboe delayed (currently blocked)", "data": "DELAYED_REAL"},
                    {"id": "csv", "label": "Recorded CSV replay", "data": "from file"}],
        "scenarios": sorted(SCENARIOS), "csv_files": mgr.csv_files(),
        "ai_engines": [{"id": "mock", "label": "Mock AI (rule-based placeholder)"},
                       {"id": "file", "label": "Team model file (ai_recommended_params.json)"},
                       {"id": "none", "label": "No AI (static baseline)"}],
        "defaults": cfg.strategy.to_dict(), "param_bounds": cfg.param_bounds,
        "tunable": sorted(AI_TUNABLE_PARAMS), "max_step": MAX_STEP,
    }


def state(mgr: SessionManager) -> Dict:
    out = {"session": mgr.info()}
    eng = mgr.engine
    if eng is not None:
        st = eng.status_dict()
        st["metrics"] = st.get("metrics") or eng.metrics()
        src = st.get("data_source") or eng.data.source.value
        st["data_info"] = SOURCE_INFO.get(src, {"label": src, "kind": "other", "note": ""})
        st["capital"] = eng.cfg.run.account_capital
        st["risk_limits"] = asdict(eng.L)
        out["status"] = st
    return to_jsonable(out)


def events(mgr: SessionManager, after: int = 0) -> Dict:
    eng = mgr.engine
    rows = [e for e in list(eng.rec.event_rows) if e["seq"] > after] if eng else []
    return {"events": rows[-500:], "last_seq": rows[-1]["seq"] if rows else after}


def trades(mgr: SessionManager) -> Dict:
    eng = mgr.engine
    if eng is None:
        return {"trades": [], "metrics": {}, "equity": []}
    return to_jsonable({"trades": list(eng.rec.trade_rows), "metrics": eng.metrics(),
                        "equity": list(eng.rec.equity_rows), "capital": eng.cfg.run.account_capital})


def orders(mgr: SessionManager) -> Dict:
    eng = mgr.engine
    return {"orders": list(eng.rec.order_rows)[-300:] if eng else []}


def ai(mgr: SessionManager) -> Dict:
    eng = mgr.engine
    if eng is None:
        return {"suggestions": []}
    hist = [e for e in list(eng.rec.event_rows) if e["kind"] == "PARAMS_APPLIED"]
    return to_jsonable({
        "engine": f"{eng.ai.name} {eng.ai.version}", "params": eng.params.to_dict() if eng.params else None,
        "params_version": eng.params_version, "params_source": eng.params_meta.get("source"),
        "suggestions": list(eng.rec.logs.get("ai_suggestions.jsonl", [])), "history": hist,
        "baseline": eng.cfg.strategy.to_dict()})


def safety(mgr: SessionManager) -> Dict:
    eng = mgr.engine
    if eng is None:
        return {"checks": []}
    rate, n = eng.errors.stats(eng.clock.now())
    warnings = [e for e in list(eng.rec.event_rows) if e["level"] in ("WARNING", "CRITICAL")][-60:]
    return to_jsonable({
        "checks": list(eng.rec.logs.get("safety_checks.jsonl", []))[-150:],
        "last_checks": eng.last_checks, "risk_limits": asdict(eng.L), "param_bounds": eng.cfg.param_bounds,
        "max_step": MAX_STEP,
        "kill": {"tripped": eng.kill.tripped, "reason": eng.kill.reason, "at": eng.kill.tripped_at},
        "paused": eng.paused,
        "monitor": {"error_rate_1m": round(rate, 4), "calls_1m": n, "consecutive_errors": eng.errors.consecutive_errors,
                    "total_calls": eng.errors.total_calls, "total_errors": eng.errors.total_errors,
                    "rate_limiter_waits": eng.rate.throttled},
        "paper": {"trading_mode": eng.cfg.env.trading_mode, "broker": eng.cfg.run.broker,
                  "account": eng.account.get("account_id"), "is_paper": eng.account.get("is_paper")},
        "warnings": warnings})


def market(mgr: SessionManager) -> Dict:
    eng = mgr.engine
    if eng is None or eng._last_snap is None or eng.strategy is None:
        return {"available": False}
    snap, strat, now = eng._last_snap, eng.strategy, eng.clock.now()
    front, back = strat.expiries_for(eng._day)
    spot = snap.underlying_price
    sel = {r.label: strat.select_strike(r, snap, front, back) for r in (Right.CALL, Right.PUT)}

    def leg(q):
        return None if q is None else {"bid": q.bid, "ask": q.ask, "mid": _m(q.mid), "iv": q.iv, "delta": q.delta}

    strikes = [k for k in snap.strikes(front) if abs(k - spot) <= max(60.0, eng.params.strike_offset_points + 30)]
    rows = []
    for k in strikes:
        r = {"strike": k}
        for right in (Right.CALL, Right.PUT):
            fq, bq = snap.get(front, k, right), snap.get(back, k, right)
            r[f"{right.label}_front"], r[f"{right.label}_back"] = leg(fq), leg(bq)
            r[f"{right.label}_calendar"] = _m(bq.mid - fq.mid) if (fq and bq and fq.mid is not None
                                                                  and bq.mid is not None) else None
        rows.append(r)
    candidates = []
    for right in (Right.CALL, Right.PUT):
        # evaluated at the snapshot's own time: data age is reported separately (age_seconds)
        dec = strat.evaluate_entry(right, snap, snap.timestamp, manual=True)
        q = dec.quote
        candidates.append({
            "side": right.label, "spread": dec.spread.key if dec.spread else None,
            "strike": dec.spread.strike if dec.spread else None, "would_enter": dec.enter,
            "checks": dec.checks, "reasons": dec.reasons,
            "short_leg": dec.spread.short_leg.key if dec.spread else None,
            "long_leg": dec.spread.long_leg.key if dec.spread else None,
            "debit_mid": _m(q.mid) if q else None, "debit_natural": _m(q.natural_debit) if q else None,
            "risk_usd": round(q.mid * 100 * eng.params.quantity, 0) if q else None,
            "tp_level": CalendarSpreadStrategy.take_profit_level(q.mid, eng.params.quantity, 2 * eng.params.quantity * eng.L.fee_per_contract, eng.params.to_dict()) if q else None,
            "sl_level": round(q.mid * (1 - eng.params.stop_loss_pct), 2) if q else None,
            "features": dec.features})
    src = snap.source.value
    return to_jsonable({
        "available": True, "source": src, "source_info": SOURCE_INFO.get(src, {}),
        "snapshot_time": snap.timestamp, "market_time": now,
        "age_seconds": round((now - snap.timestamp).total_seconds(), 1),
        "underlying": spot, "front_expiry": front, "back_expiry": back, "selected": sel,
        "quotes_in_snapshot": len(snap.quotes), "rows": rows, "candidates": candidates,
        "entry_window": [str(strat.entry_window(eng._day)[0].time())[:5], str(strat.entry_window(eng._day)[1].time())[:5]],
        "in_entry_window": strat.in_entry_window(now)})


def series(mgr: SessionManager) -> Dict:
    eng = mgr.engine
    if eng is None:
        return {"equity": [], "positions": []}
    positions: List[Dict] = []
    open_ids = set()
    for p in eng.closed + eng._open_positions():
        if p.position_id in open_ids:
            continue
        open_ids.add(p.position_id)
        ps = p.params_snapshot or {}
        positions.append({
            "id": p.position_id, "side": p.spread.right.label, "key": p.spread.key, "strike": p.spread.strike,
            "entry_time": p.entry_time, "entry": p.entry_price, "open": p.is_open,
            "exit_time": p.exit_time if not p.is_open else None, "exit": p.exit_price if not p.is_open else None,
            "reason": p.exit_reason if not p.is_open else None,
            "pnl": round(p.realized_pnl(), 2) if not p.is_open else round(p.unrealized_pnl(), 2),
            "tp_level": CalendarSpreadStrategy.take_profit_level(p.entry_price, p.remaining_qty, p.entry_fees, ps),
            "sl_level": round(p.entry_price * (1 - ps.get("stop_loss_pct", 0)), 2),
            "marks": [{"t": m["sim_time"], "mark": m["mark"]} for m in eng.rec.mark_history.get(p.position_id, [])]})
    return to_jsonable({"equity": list(eng.rec.equity_rows), "positions": positions,
                        "trading_day": eng._day, "capital": eng.cfg.run.account_capital})


def decisions(mgr: SessionManager) -> Dict:
    """Autonomous decision engine: latest entry decision, per-position exit advice, activity log."""
    eng = mgr.engine
    if eng is None or eng.params is None:
        return {"log": [], "last": None, "mode": None}
    status, note = eng.bot_activity()
    return to_jsonable({
        "mode": eng.params.decision_mode,
        "engine": f"{eng.decider.name} {eng.decider.version}" if eng.decider else None,
        "activity": {"status": status, "note": note},
        "last": eng.last_decision,
        "exits": dict(eng._exit_advice),
        "log": list(eng.decision_log)[-150:],
    })


def settings(mgr: SessionManager) -> Dict:
    """Plain-language settings for the app's Settings page (current values + allowed ranges)."""
    from spx_bot.core import user_settings
    from spx_bot.core.config import load_config
    cfg = load_config()
    vals = {"risk_per_trade_pct": cfg.strategy.ai_risk_per_trade_pct,
            "max_trades_per_day": cfg.strategy.ai_max_trades_per_day,
            "max_daily_loss_usd": cfg.risk.max_daily_loss_usd,
            "max_risk_per_trade_usd": cfg.risk.max_debit_usd_per_trade}
    return {"values": vals, "ranges": {k: [v[2], v[3]] for k, v in user_settings.ALLOWED.items()},
            "fixed": {"hard_stop_pct": cfg.risk.max_loss_pct_per_trade, "forced_exit": cfg.strategy.exit_time,
                      "max_contracts": cfg.risk.max_contracts_per_order,
                      "initial_balance": cfg.account.initial_balance},
            "accounts": {"live": cfg.account.live_account, "sim": cfg.account.sim_account}}


def save_settings(mgr: SessionManager, body: Dict) -> Dict:
    """Save settings; strategy ones are also applied to a running session (through the safety validator)."""
    from spx_bot.core import user_settings
    saved = user_settings.save(body or {})
    live = {}
    if mgr.running and mgr.engine is not None:
        for k in ("risk_per_trade_pct", "max_trades_per_day"):
            if k in (body or {}):
                live[user_settings.ALLOWED[k][1]] = saved[k]
        if live:
            mgr.send({"type": "set_params", "params": live})
    return {"saved": saved, "applied_to_running_session": bool(live)}


RESOLUTION = {"SIMULATED": "Simulated prices · 1-second resolution",
              "HISTORICAL": "Recorded quotes · 1-minute resolution (nothing shown between minutes is real)",
              "DELAYED_REAL": "Delayed real data · refreshed every 30-60 seconds",
              "LIVE_IBKR": "Live data"}


def chart(mgr: SessionManager, after: int = 0) -> Dict:
    """Live chart: SPX + value of each open calendar for every bot loop after `after`, and the entry (+) /
    exit (x) markers at the actual fill times and prices."""
    eng = mgr.engine
    if eng is None:
        return {"rows": [], "markers": [], "last_seq": 0, "first_seq": 0}
    rows = [r for r in list(eng.chart_rows) if r["seq"] > after]
    if len(rows) > 25000:                 # a full day at 1-second updates
        rows = rows[-25000:]
    src = eng.data.source.value
    res = RESOLUTION.get(src, "")
    if src == "SIMULATED" and eng.cfg.run.loop_interval_s > 1:
        res = f"Simulated prices · every {eng.cfg.run.loop_interval_s:g} s"
    return to_jsonable({"rows": rows, "markers": eng.chart_markers(), "last_seq": eng._chart_seq,
                        "first_seq": eng.chart_rows[0]["seq"] if eng.chart_rows else 0, "source": src,
                        "resolution": res, "market_time": eng.clock.now(), "running": mgr.running,
                        "playback": mgr.playback_info(), "run_dir": str(eng.rec.dir)})


def scenarios() -> Dict:
    from spx_bot.data_input.simulated import SCENARIO_INFO
    return {"scenarios": [{"id": k, **v} for k, v in SCENARIO_INFO.items()]}


def chain(mgr: SessionManager, width: float = 80.0) -> Dict:
    """Trading page: the option chain around SPX for the expiries the bot uses, the calendars the bot is
    looking at (both legs with bid/ask, net debit and costs) and the bot's positions. Prices are whatever
    the data source provides (simulated or delayed) - never presented as live quotes."""
    from spx_bot.core.market_calendar import add_trading_days
    eng = mgr.engine
    if eng is None or eng._last_snap is None or eng.strategy is None or eng._day is None:
        return {"available": False}
    snap, strat, now = eng._last_snap, eng.strategy, eng.clock.now()
    spot = snap.underlying_price
    front, back = strat.expiries_for(eng._day)
    have = set(snap.expiries())
    wanted = [front, back, add_trading_days(eng._day, eng.params.back_dte + 1)]
    expiries = [e for e in dict.fromkeys(wanted) if e in have]
    fee = eng.L.fee_per_contract

    # which contracts the bot uses: its open positions and the calendars it is currently evaluating
    tags: Dict[str, List[str]] = {}
    positions = []
    for p in eng.closed + eng._open_positions():
        if p.entry_time.date() != eng._day:
            continue
        short_id = p.position_id
        if p.is_open:
            tags.setdefault(p.spread.short_leg.key, []).append(f"open position {short_id}: sold")
            tags.setdefault(p.spread.long_leg.key, []).append(f"open position {short_id}: bought")
        q = p.spread.quote(snap) if p.is_open else None
        mark = q.mid if q is not None else p.last_mark
        qty = p.remaining_qty if p.is_open else p.quantity
        live = p.is_open and mark is not None
        positions.append({
            "id": p.position_id, "side": p.spread.right.label, "spread": p.spread.key, "strike": p.spread.strike,
            "front_expiry": p.spread.front_expiry, "back_expiry": p.spread.back_expiry,
            "contracts": qty, "entry_time": p.entry_time, "entry_price": p.entry_price,
            "entry_cost_usd": round(p.entry_price * 100 * p.quantity + p.entry_fees, 2),
            "mark": _m(mark), "current_value_usd": round(mark * 100 * qty, 2) if live else None,
            "unrealized_pnl": round(p.unrealized_pnl(mark), 2) if live else None,
            "realized_pnl": round(p.realized_pnl(), 2) if not p.is_open else None,
            "status": "OPEN" if p.is_open else f"CLOSED ({p.exit_reason})",
            "exit_time": p.exit_time if not p.is_open else None})

    calendars = []
    for side, c in (getattr(eng, "chosen_calendars", None) or {}).items():
        tags.setdefault(c["short_leg"], []).append(f"bot's {side} calendar: sell")
        tags.setdefault(c["long_leg"], []).append(f"bot's {side} calendar: buy")
        right = Right.CALL if side == "call" else Right.PUT
        sq, lq = snap.get(c["front_expiry"], c["strike"], right), snap.get(c["back_expiry"], c["strike"], right)
        mid = (lq.mid - sq.mid) if (lq and sq and lq.mid is not None and sq.mid is not None) else None
        nat = (lq.ask - sq.bid) if (lq and sq and lq.ask is not None and sq.bid is not None) else None
        calendars.append({
            "side": side, "spread": c["spread"], "strike": c["strike"], "tradable": c["tradable"],
            "blockers": c["blockers"], "evaluated_at": c["time"],
            "sell": {"contract": c["short_leg"], "expiry": c["front_expiry"], "bid": sq.bid if sq else None,
                     "ask": sq.ask if sq else None, "iv": sq.iv if sq else None},
            "buy": {"contract": c["long_leg"], "expiry": c["back_expiry"], "bid": lq.bid if lq else None,
                    "ask": lq.ask if lq else None, "iv": lq.iv if lq else None},
            "debit_mid": _m(mid), "debit_natural": _m(nat),
            "fees_entry_per_calendar": round(2 * fee, 2),
            "fees_round_trip_per_calendar": round(4 * fee, 2),
            "cost_one_calendar_usd": round(mid * 100 + 2 * fee, 2) if mid is not None else None})

    def leg(q):
        if q is None:
            return None
        return {"key": q.contract.key, "bid": q.bid, "ask": q.ask, "mid": _m(q.mid), "last": None,
                "spread": _m(q.width), "iv": q.iv, "delta": q.delta, "bot": tags.get(q.contract.key, [])}

    chains = []
    for e in expiries:
        rows = [{"strike": k, "call": leg(snap.get(e, k, Right.CALL)), "put": leg(snap.get(e, k, Right.PUT))}
                for k in snap.strikes(e) if abs(k - spot) <= width]
        role = "front - sold" if e == front else ("back - bought" if e == back else "alternative back")
        chains.append({"expiry": e, "days": (e - eng._day).days, "role": role, "rows": rows})
    atm = min((r["strike"] for r in (chains[0]["rows"] if chains else [])), key=lambda k: abs(k - spot), default=None)
    src = snap.source.value
    return to_jsonable({
        "available": True, "source": src, "source_info": SOURCE_INFO.get(src, {}),
        "snapshot_time": snap.timestamp, "market_time": now,
        "age_seconds": round((now - snap.timestamp).total_seconds(), 1), "underlying": spot, "atm_strike": atm,
        "chains": chains, "calendars": calendars, "positions": positions,
        "last_price_note": "This data source has no last-trade prices; bid, ask and mid are shown."})
