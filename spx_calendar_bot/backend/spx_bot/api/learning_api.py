"""
API for the quantitative learning system (all read from the database).

    GET  /api/learning?account=paper-sim     active model, versions (accepted/rejected + evidence),
                                             learning runs, dataset size, risk metrics, latest analysis
    POST /api/learning/run {"account"}       run a learning cycle now (background thread)
"""
from __future__ import annotations

import threading
from collections import defaultdict
from datetime import datetime
from typing import Dict, Optional

from sqlalchemy import func, select

from spx_bot.core.config import load_config
from spx_bot.persistence import get_database
from spx_bot.persistence.models import (Account, DailyPerformance, LearningRun, ModelVersion, OpportunityRecord)
from spx_bot.quant import stats
from spx_bot.quant.learning import LearningSettings, load_trades, run_learning

from .session import SessionManager

_RUNNING: Dict[str, bool] = {}
_LOCK = threading.Lock()


def _account_name(mgr: SessionManager, q: Dict) -> str:
    v = q.get("account", [None])
    name = v[0] if isinstance(v, list) else v
    cfg = load_config()
    return name or (mgr.account or {}).get("name") or cfg.account.sim_account


def status(mgr: SessionManager, q: Dict) -> Dict:
    cfg = load_config()
    db = get_database(cfg.account.database_url)
    name = _account_name(mgr, q)
    with db.read() as s:
        versions = s.execute(select(ModelVersion).where(ModelVersion.account_name == name)
                             .order_by(ModelVersion.version.desc())).scalars().all()
        runs = s.execute(select(LearningRun).where(LearningRun.account_name == name)
                         .order_by(LearningRun.id.desc()).limit(25)).scalars().all()
        n_opp = s.scalar(select(func.count()).select_from(OpportunityRecord).where(OpportunityRecord.account_name == name)) or 0
        n_complete = s.scalar(select(func.count()).select_from(OpportunityRecord).where(
            OpportunityRecord.account_name == name, OpportunityRecord.complete.is_(True))) or 0
        n_days = s.scalar(select(func.count(func.distinct(OpportunityRecord.trading_date))).where(
            OpportunityRecord.account_name == name, OpportunityRecord.complete.is_(True))) or 0
        acct_ids = [a.id for a in s.execute(select(Account).where(Account.name == name)).scalars()]
        days = s.execute(select(DailyPerformance).where(DailyPerformance.account_id.in_(acct_ids))
                         .order_by(DailyPerformance.trading_date)).scalars().all() if acct_ids else []
        active = next((v for v in versions if v.status == "ACTIVE"), None)
        latest_run = runs[0] if runs else None

        def vrow(v: ModelVersion) -> Dict:
            t = (v.metrics or {}).get("test", {})
            b = (v.metrics or {}).get("test_vs_current", {})
            return {"version": v.version, "status": v.status, "created_at": v.created_at, "policy": v.policy,
                    "previous_policy": v.previous_policy, "has_ml": bool(v.ml_model),
                    "test": {k: {"pnl": t.get(k, {}).get("pnl"), "trades": t.get(k, {}).get("trades"),
                                 "sharpe": t.get(k, {}).get("sharpe"), "sortino": t.get(k, {}).get("sortino"),
                                 "win_rate": t.get(k, {}).get("win_rate"),
                                 "max_dd": (t.get(k, {}).get("max_drawdown") or {}).get("usd")}
                             for k in ("candidate", "current", "baseline")},
                    "vs_current": b, "walk_forward": {k: (v.metrics or {}).get("walk_forward", {}).get(k)
                                                      for k in ("selected_total", "current_total", "baseline_total")},
                    "reasons": v.reasons, "explanation": v.explanation, "data_window": v.data_window,
                    "ml": (v.ml_model or {}).get("coef") and [
                        {"feature": f, "coef": round(c, 3)} for f, c in
                        sorted(zip(v.ml_model["features"], v.ml_model["coef"]), key=lambda x: -abs(x[1]))]}

        out = {
            "account": name, "running": _RUNNING.get(name, False),
            "settings": LearningSettings.from_dict(cfg.learning).__dict__,
            "active": vrow(active) if active else None,
            "versions": [vrow(v) for v in versions],
            "runs": [{"id": r.id, "started_at": r.started_at, "trigger": r.trigger, "status": r.status,
                      "n_trades": r.n_trades, "n_opportunities": r.n_opportunities, "n_days": r.n_days,
                      "message": r.message} for r in runs],
            "latest": {k: (latest_run.summary or {}).get(k) for k in
                       ("trade_analysis", "regimes", "ml", "metrics", "checks", "explanation", "data_window",
                        "current_policy", "status", "message")} if latest_run else None,
            "data": {"opportunities": int(n_opp), "complete": int(n_complete), "days": int(n_days)},
        }
    trades = load_trades(db, name)
    pnl = [t["pnl"] for t in trades]
    eq0 = days[0].starting_equity if days else cfg.account.initial_balance
    out["data"]["trades"] = len(trades)
    out["risk"] = {
        "trades": stats.summarize(defaultdict(float, {str(d.trading_date): d.daily_pnl for d in days}), pnl, eq0),
        "daily_returns": {"sharpe": _r(stats.sharpe([d.daily_return for d in days])),
                          "sortino": _r(stats.sortino([d.daily_return for d in days])),
                          "days": len(days)},
    }
    eng = mgr.engine
    if eng is not None and getattr(eng, "decider", None) is not None and hasattr(eng.decider, "describe"):
        out["live_engine"] = eng.decider.describe()
    return out


def _r(x):
    return round(x, 3) if x is not None else None


def run_now(mgr: SessionManager, body: Dict) -> Dict:
    cfg = load_config()
    name = (body or {}).get("account") or (mgr.account or {}).get("name") or cfg.account.sim_account
    with _LOCK:
        if _RUNNING.get(name):
            raise ValueError("a learning cycle is already running for this account")
        _RUNNING[name] = True

    def work():
        try:
            learn_for(name, "manual (dashboard)")
        finally:
            _RUNNING[name] = False

    threading.Thread(target=work, daemon=True, name=f"learning-{name}").start()
    return {"started": True, "account": name, "at": datetime.now()}


def learn_for(account_name: str, trigger: str) -> Dict:
    cfg = load_config()
    db = get_database(cfg.account.database_url)
    with db.read() as s:
        acct = s.execute(select(Account).where(Account.name == account_name, Account.status == "ACTIVE")
                         .order_by(Account.id.desc())).scalars().first()
        equity = float(acct.equity) if acct else cfg.account.initial_balance
    return run_learning(db, account_name, LearningSettings.from_dict(cfg.learning), cfg.param_bounds,
                        hard_stop=cfg.risk.max_loss_pct_per_trade, equity=equity, trigger=trigger)
