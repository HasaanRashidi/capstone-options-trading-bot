"""
The learning cycle: analyse past trades and opportunities, propose a better policy, validate it
out-of-sample, and adopt it ONLY if the evidence is strong enough.

    1. Data         recorded opportunities (features + real price paths) and closed trades, from the database
    2. Analysis     P&L attribution of every closed trade (direction / time / volatility / costs), Bayesian
                    win rates per market regime, ML feature effects
    3. Split        trading days in CHRONOLOGICAL order: 60 % train | 20 % validation | 20 % test
                    (the test days are never looked at until the final check -> no selection bias)
    4. Supervised   logistic regression P(win | features) fitted on TRAIN only; kept only if it beats the
                    base rate out-of-sample on VALIDATION (Brier skill > 0 and AUC > 0.55)
    5. Optimise     grid of entry/exit policies (take-profit, stop, trailing, EV filter, ML filter) ranked on
                    TRAIN; the top 3 are compared on VALIDATION; the best one is the candidate
    6. Test         candidate vs the CURRENT policy vs the fixed BASELINE on the TEST days, with realistic costs
    7. Walk-forward rolling re-selection (expanding window, 3-day steps) as a robustness check
    8. Decide       ACCEPT only if every rule passes (enough data, beats current on test with a day-blocked
                    bootstrap p-value <= 0.10, beats the baseline, drawdown not materially worse, walk-forward
                    not worse, parameters inside the Safety bounds); otherwise REJECT with the reasons
    9. Registry     every candidate is saved (model_versions) with its metrics, reasons and explanation;
                    accepted ones become ACTIVE and are used from the NEXT trading session

It never edits code, never touches risk limits or the account, and can only change the decision
policy's parameters within the Safety module's bounds.
"""
from __future__ import annotations

import traceback
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Dict, List, Optional

import numpy as np
from sqlalchemy import func, select

from spx_bot.persistence.db import Database
from spx_bot.persistence.models import Account, LearningRun, ModelVersion, OpportunityRecord, PositionRecord

from . import stats
from .backtest import (BASELINE, DEFAULT_REGIME_POLICY, Policy, RegimePolicy, active_grid, default_grid, evaluate,
                       label_win)
from .ml import WinModel, bucket_key


@dataclass
class LearningSettings:
    enabled: bool = True
    auto_run_after_session: bool = True
    min_days: int = 12                  # trading days of recorded opportunities before any update
    min_opportunities: int = 150
    min_test_trades: int = 8
    max_p_value: float = 0.10           # one-sided, day-blocked bootstrap vs the current policy
    opportunity_every_min: float = 10.0  # record each side's best calendar this often
    path_every_s: float = 120.0         # ... and its price path at this resolution

    @classmethod
    def from_dict(cls, d: Optional[Dict]) -> "LearningSettings":
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in (d or {}).items() if k in known})


DEFAULT_POLICY = DEFAULT_REGIME_POLICY     # used until a learned policy is accepted


# ================================================================================= data
def load_opportunities(db: Database, account_name: str) -> Dict[date, List[Dict]]:
    days = defaultdict(list)
    with db.read() as s:
        for o in s.execute(select(OpportunityRecord).where(OpportunityRecord.account_name == account_name,
                                                           OpportunityRecord.complete.is_(True))
                           .order_by(OpportunityRecord.ts)).scalars():
            days[o.trading_date].append({"id": o.id, "ts": o.ts, "side": o.side, "features": dict(o.features),
                                         "entry_mid": float(o.entry_mid), "entry_width": float(o.entry_width),
                                         "path": o.path})
    return dict(sorted(days.items()))


def load_trades(db: Database, account_name: str) -> List[Dict]:
    with db.read() as s:
        ids = [a.id for a in s.execute(select(Account).where(Account.name == account_name)).scalars()]
        rows = s.execute(select(PositionRecord).where(PositionRecord.account_id.in_(ids),
                                                      PositionRecord.status == "CLOSED")
                         .order_by(PositionRecord.exit_time)).scalars().all() if ids else []
        return [{"position_id": r.position_id, "side": r.side, "pnl": float(r.realized_pnl or 0),
                 "exit_date": r.exit_date, "exit_reason": r.exit_reason, "analysis": r.analysis,
                 "features": r.entry_features or {}, "engine": (r.decision or {}).get("engine") or
                 ("fixed rules" if r.decision_mode == "rules" else "manual/other"),
                 "return": float(r.return_on_risk or 0), "data_source": r.data_source} for r in rows]


def active_model(db: Database, account_name: str) -> Optional[ModelVersion]:
    with db.read() as s:
        return s.execute(select(ModelVersion).where(ModelVersion.account_name == account_name,
                                                    ModelVersion.status == "ACTIVE")
                         .order_by(ModelVersion.version.desc())).scalars().first()


# ================================================================================= analysis
def analyse_trades(trades: List[Dict]) -> Dict:
    """What drove wins and losses, per side and overall (from real/simulated closed trades)."""
    drivers = defaultdict(lambda: {"count": 0, "pnl": 0.0})
    comp_totals = defaultdict(float)
    for t in trades:
        a = t.get("analysis") or {}
        if not a:
            continue
        key = f"{'loss' if t['pnl'] <= 0 else 'win'}: {a.get('driver')}"
        drivers[key]["count"] += 1
        drivers[key]["pnl"] += t["pnl"]
        for k, v in (a.get("attribution") or {}).items():
            comp_totals[k] += v
    by_side = {}
    for side in ("call", "put"):
        pn = [t["pnl"] for t in trades if t["side"] == side]
        wins = sum(1 for x in pn if x > 0)
        by_side[side] = {"trades": len(pn), "pnl": round(sum(pn), 2), "win_rate_posterior": stats.beta_posterior(wins, len(pn)),
                         "mean_pnl_posterior": stats.normal_posterior_mean(pn)}
    by_engine = defaultdict(list)
    for t in trades:
        by_engine[t["engine"]].append(t["pnl"])
    return {"n": len(trades), "drivers": {k: {"count": v["count"], "pnl": round(v["pnl"], 2)} for k, v in drivers.items()},
            "attribution_totals": {k: round(v, 2) for k, v in comp_totals.items()}, "by_side": by_side,
            "by_model": {k: {"trades": len(v), "pnl": round(sum(v), 2),
                             "win_rate": round(sum(1 for x in v if x > 0) / len(v), 4) if v else None,
                             "mean_ci": stats.mean_ci(v)} for k, v in by_engine.items()}}


def regime_buckets(days: Dict[date, List[Dict]]) -> List[Dict]:
    """Bayesian (Beta-Binomial) win rate of a standard trade per market regime, from opportunities."""
    agg = defaultdict(lambda: [0, 0, []])
    for opps in days.values():
        for o in opps:
            k = bucket_key(o["features"])
            w = label_win(o)
            agg[k][0] += w
            agg[k][1] += 1
    out = []
    for k, (w, n, _) in sorted(agg.items()):
        post = stats.beta_posterior(w, n)
        out.append({"bucket": k, **post})
    return out


# ================================================================================= optimisation
def _subset(days: Dict, keys) -> Dict:
    return {d: days[d] for d in keys}


def _fit_ml(days: Dict) -> Optional[WinModel]:
    rows, y = [], []
    for opps in days.values():
        for o in opps:
            rows.append(o["features"])
            y.append(label_win(o))
    if len(y) < 60 or sum(y) < 15 or len(y) - sum(y) < 15:
        return None
    return WinModel().fit(rows, y)


def _ml_eval(model: Optional[WinModel], days: Dict) -> Dict:
    if model is None:
        return {"n": 0}
    rows, y = [], []
    for opps in days.values():
        for o in opps:
            rows.append(o["features"])
            y.append(label_win(o))
    if not y:
        return {"n": 0}
    return WinModel.evaluate(model.predict(rows), y, model.base_rate)


def _objective(res: Dict) -> float:
    d = list(res["pnl_by_day"].values())
    return float(np.mean(d)) if d else -1e9


def _select(days: Dict, ml: Optional[WinModel], ml_ok: bool, top: int = 3,
            current: Optional[RegimePolicy] = None) -> List[tuple]:
    """Coordinate search over the two regimes: best CALM policy (active part fixed), then best ACTIVE
    policy for that calm part. Ranked by mean daily P&L on the given (training) days."""
    fn = ml.predict_one if (ml is not None and ml_ok) else None
    base = current or DEFAULT_REGIME_POLICY
    need = max(3, int(0.3 * len(days)))

    def score(rp):
        res = evaluate(days, rp, fn)
        return (_objective(res), rp, res) if len(res["trades"]) >= need else None

    calm = [x for x in (score(RegimePolicy(p, base.active)) for p in default_grid(ml_ok)) if x]
    calm.sort(key=lambda x: -x[0])
    best_calm = calm[0][1].calm if calm else base.calm
    act = [x for x in (score(RegimePolicy(best_calm, p)) for p in active_grid(ml_ok)) if x]
    allc = sorted(calm[:top] + act, key=lambda x: -x[0])
    out, seen = [], set()
    for x in allc:
        if x[1].key() not in seen:
            seen.add(x[1].key())
            out.append(x)
    return out[:top]


def _summary(res: Dict, equity: float) -> Dict:
    return stats.summarize(res["pnl_by_day"], [t["pnl"] for t in res["trades"]], equity)


def walk_forward(days: Dict, current, current_ml: Optional[WinModel], step: int = 3) -> Dict:
    """Expanding-window walk-forward: re-select on all days before each block, test on the block."""
    keys = list(days)
    start = max(6, len(keys) // 3)
    out = {"selected": {}, "current": {}, "baseline": {}, "steps": []}
    for k in range(start, len(keys), step):
        train, block = keys[:k], keys[k:k + step]
        tr = _subset(days, train)
        ml = _fit_ml(tr)
        ml_ok = ml is not None
        best = _select(tr, ml, ml_ok, top=1, current=current)
        if not best:
            continue
        p = best[0][1]
        fn = ml.predict_one if (ml is not None and p.ml_threshold is not None) else None
        te = _subset(days, block)
        sel = evaluate(te, p, fn)
        cur = evaluate(te, current, current_ml.predict_one if (current_ml and current.ml_threshold) else None)
        base = evaluate(te, BASELINE)
        out["selected"].update(sel["pnl_by_day"])
        out["current"].update(cur["pnl_by_day"])
        out["baseline"].update(base["pnl_by_day"])
        out["steps"].append({"train_days": len(train), "test_days": [str(d) for d in block], "policy": p.key(),
                             "pnl": round(sum(sel["pnl_by_day"].values()), 2),
                             "current_pnl": round(sum(cur["pnl_by_day"].values()), 2)})
    for k in ("selected", "current", "baseline"):
        out[k + "_total"] = round(sum(out[k].values()), 2)
    out["selected"] = {str(d): v for d, v in out["selected"].items()}
    out["current"] = {str(d): v for d, v in out["current"].items()}
    out["baseline"] = {str(d): v for d, v in out["baseline"].items()}
    return out


# ================================================================================= main entry point
def run_learning(db: Database, account_name: str, settings: LearningSettings, param_bounds: Dict,
                 hard_stop: float = 0.5, equity: float = 10_000.0, trigger: str = "manual") -> Dict:
    started = datetime.now()
    try:
        report = _run(db, account_name, settings, param_bounds, hard_stop, equity)
    except Exception as exc:  # noqa: BLE001 - a failed learning run never changes anything
        report = {"status": "ERROR", "message": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-2000:]}
    with db.tx() as s:
        run = LearningRun(account_name=account_name, started_at=started, finished_at=datetime.now(), trigger=trigger,
                          status=report["status"], n_trades=report.get("n_trades", 0),
                          n_opportunities=report.get("n_opportunities", 0), n_days=report.get("n_days", 0),
                          summary=_plain(report), message=report.get("message", ""))
        s.add(run)
        s.flush()
        report["run_id"] = run.id
        cand = report.get("candidate")
        if cand is not None:
            nxt = (s.scalar(select(func.max(ModelVersion.version)).where(ModelVersion.account_name == account_name)) or 0) + 1
            if report["status"] == "ACCEPTED":
                for old in s.execute(select(ModelVersion).where(ModelVersion.account_name == account_name,
                                                                ModelVersion.status == "ACTIVE")).scalars():
                    old.status = "RETIRED"
            s.add(ModelVersion(account_name=account_name, version=nxt, created_at=datetime.now(),
                               status="ACTIVE" if report["status"] == "ACCEPTED" else "REJECTED",
                               policy=cand["policy"], previous_policy=report.get("current_policy", {}),
                               ml_model=cand.get("ml_model"), metrics=_plain(report.get("metrics", {})),
                               reasons=report.get("reasons", []), explanation=report.get("explanation", []),
                               data_window=report.get("data_window", {}), learning_run_id=run.id))
            report["version"] = nxt
    return report


def _run(db, account_name, settings, param_bounds, hard_stop, equity) -> Dict:
    days = load_opportunities(db, account_name)
    trades = load_trades(db, account_name)
    n_opps = sum(len(v) for v in days.values())
    active = active_model(db, account_name)
    current = RegimePolicy.from_dict(active.policy) if active else DEFAULT_POLICY
    current_ml = WinModel.from_dict(active.ml_model) if (active and active.ml_model) else None
    report = {"n_trades": len(trades), "n_opportunities": n_opps, "n_days": len(days),
              "current_policy": current.to_dict(), "current_version": active.version if active else 0,
              "trade_analysis": analyse_trades(trades), "regimes": regime_buckets(days)}
    if len(days) < settings.min_days or n_opps < settings.min_opportunities:
        report.update(status="INSUFFICIENT_DATA",
                      message=(f"Not enough data to learn safely: {len(days)} trading day(s) and {n_opps} recorded "
                               f"opportunities; at least {settings.min_days} days and {settings.min_opportunities} "
                               f"opportunities are required. Nothing was changed; the bot keeps collecting data."))
        return report

    keys = list(days)
    n = len(keys)
    n_test = max(2, round(0.2 * n))
    n_val = max(2, round(0.2 * n))
    tr_k, va_k, te_k = keys[:n - n_val - n_test], keys[n - n_val - n_test:n - n_test], keys[n - n_test:]
    train, val, test = _subset(days, tr_k), _subset(days, va_k), _subset(days, te_k)
    report["data_window"] = {"train": [str(tr_k[0]), str(tr_k[-1])], "validation": [str(va_k[0]), str(va_k[-1])],
                             "test": [str(te_k[0]), str(te_k[-1])], "days": [len(tr_k), len(va_k), len(te_k)]}

    # --- supervised model (train only), judged on validation
    ml = _fit_ml(train)
    ml_val = _ml_eval(ml, val)
    ml_ok = bool(ml is not None and (ml_val.get("brier_skill") or 0) > 0 and (ml_val.get("auc") or 0) > 0.55)
    report["ml"] = {"fitted": ml is not None, "validation": ml_val, "used": ml_ok,
                    "train": _ml_eval(ml, train), "coefficients": ml.explain() if ml else [],
                    "note": ("logistic regression kept: it beats the base win rate on unseen validation days" if ml_ok
                             else "no ML filter: the model did not beat the base win rate on unseen days" if ml
                             else "not enough labelled opportunities to fit the model")}

    # --- policy search: rank on train, choose on validation
    top = _select(train, ml, ml_ok, top=3, current=current)
    if not top:
        report.update(status="REJECTED", message="No candidate policy traded enough on the training days.",
                      reasons=["no candidate met the minimum number of trades"])
        return report
    fn_val = ml.predict_one if ml_ok else None
    val_scores = [(_objective(evaluate(val, p, fn_val if p.ml_threshold else None)), p) for _, p, _ in top]
    best = max(val_scores, key=lambda x: x[0])[1]

    # --- final model for test / live: refit on train + validation (test still untouched)
    trval = _subset(days, tr_k + va_k)
    ml_final = _fit_ml(trval) if (best.ml_threshold is not None) else None
    if best.ml_threshold is not None and ml_final is None:
        best = RegimePolicy(Policy(**{**best.calm.to_dict(), "ml_threshold": None}),
                            Policy(**{**best.active.to_dict(), "ml_threshold": None}))
    fn_test = ml_final.predict_one if ml_final else None

    res_new = evaluate(test, best, fn_test)
    res_cur = evaluate(test, current, current_ml.predict_one if (current_ml and current.ml_threshold) else None)
    res_base = evaluate(test, BASELINE)
    diffs = [res_new["pnl_by_day"][d] - res_cur["pnl_by_day"][d] for d in te_k]
    boot = stats.block_bootstrap_diff(diffs)
    wf = walk_forward(days, current, current_ml)
    m_new, m_cur, m_base = (_summary(r, equity) for r in (res_new, res_cur, res_base))
    report["metrics"] = {"test": {"candidate": m_new, "current": m_cur, "baseline": m_base},
                         "test_vs_current": boot, "walk_forward": wf,
                         "train": _summary(evaluate(train, best, ml.predict_one if (ml_ok and best.ml_threshold) else None), equity),
                         "validation": {"candidate": round(max(v for v, _ in val_scores), 2),
                                        "top3": [{"policy": p.key(), "mean_daily": round(v, 2)} for v, p in val_scores]}}

    # --- acceptance rules
    checks = []

    def rule(ok: bool, text: str):
        checks.append({"ok": bool(ok), "rule": text})

    rule(best.key() != current.key(), f"candidate differs from the current policy ({current.key()})")
    rule(m_new["trades"] >= settings.min_test_trades, f"at least {settings.min_test_trades} trades on the test days "
                                                      f"(had {m_new['trades']})")
    rule(boot["mean"] > 0 and boot["p_value"] <= settings.max_p_value,
         f"beats the current policy on unseen test days: {boot['mean']:+.2f} $/day, bootstrap p = {boot['p_value']} "
         f"(needs <= {settings.max_p_value})")
    rule(m_new["pnl"] > m_base["pnl"], f"beats the fixed baseline on test days (${m_new['pnl']:,.0f} vs "
                                       f"${m_base['pnl']:,.0f})")
    dd_new, dd_cur = m_new["max_drawdown"]["usd"], m_cur["max_drawdown"]["usd"]
    rule(dd_new >= 1.25 * dd_cur - 50, f"max drawdown not materially worse (${dd_new:,.0f} vs ${dd_cur:,.0f})")
    rule(wf["selected_total"] >= wf["current_total"], f"walk-forward re-selection not worse than current "
                                                      f"(${wf['selected_total']:,.0f} vs ${wf['current_total']:,.0f})")
    tpb, slb = param_bounds.get("take_profit_pct", [0.05, 1.0]), param_bounds.get("stop_loss_pct", [0.10, 0.60])
    rule(all(tpb[0] <= p.take_profit <= tpb[1] and slb[0] <= p.stop_loss <= min(slb[1], hard_stop)
             for p in (best.calm, best.active)),
         f"parameters inside the Safety bounds (TP {tpb}, SL {slb}, hard stop {hard_stop:.0%})")
    accepted = all(c["ok"] for c in checks)

    report["candidate"] = {"policy": best.to_dict(), "key": best.key(),
                           "ml_model": ml_final.to_dict() if ml_final else None}
    report["checks"] = checks
    report["reasons"] = [("PASS: " if c["ok"] else "FAIL: ") + c["rule"] for c in checks]
    report["explanation"] = _explain(current, best, report, ml_final)
    report["status"] = "ACCEPTED" if accepted else "REJECTED"
    report["message"] = (f"New policy {best.key()} ACCEPTED: it will be used from the next session."
                         if accepted else f"Candidate {best.key()} REJECTED: "
                         + "; ".join(c["rule"] for c in checks if not c["ok"]))
    return report


def _explain(cur, new, report: Dict, ml: Optional[WinModel]) -> List[str]:
    out = []
    if isinstance(new, RegimePolicy):
        cur = cur if isinstance(cur, RegimePolicy) else RegimePolicy(cur, cur)
        for name in ("calm", "active"):
            sub = _explain(getattr(cur, name), getattr(new, name), {}, None)
            if sub != ["no parameter change"]:
                out.append(f"{name} markets: " + ", ".join(sub))
        if new.active.max_rv_iv != cur.active.max_rv_iv:
            out.append("active markets: " + ("sit out when SPX moves > 1.25x what options imply"
                                             if new.active.max_rv_iv <= 1.25 else "keep trading busy markets with tighter exits"))
        rest = _explain(Policy(), Policy(), report, ml)
        return out + [x for x in rest if x != "no parameter change"] or ["no parameter change"]
    if new.take_profit != cur.take_profit:
        out.append(f"take-profit {cur.take_profit:.0%} -> {new.take_profit:.0%}")
    if new.stop_loss != cur.stop_loss:
        out.append(f"stop-loss {cur.stop_loss:.0%} -> {new.stop_loss:.0%}")
    if new.trailing != cur.trailing:
        out.append(f"trailing stop {'on' if new.trailing else 'off'}")
    if new.min_ev_ratio != cur.min_ev_ratio:
        out.append(f"minimum model expected value {cur.min_ev_ratio} -> {new.min_ev_ratio} (per $ at risk)")
    if new.ml_threshold != cur.ml_threshold:
        out.append("ML filter " + (f"on: trade only if P(win) >= {new.ml_threshold:.0%}" if new.ml_threshold else "off"))
    if ml is not None:
        top = ml.explain()[:3]
        out.append("ML: strongest effects " + ", ".join(f"{t['feature']} ({'+' if t['coef'] > 0 else '-'})" for t in top))
    drv = report.get("trade_analysis", {}).get("drivers", {})
    losses = {k: v for k, v in drv.items() if k.startswith("loss")}
    if losses:
        k, v = max(losses.items(), key=lambda kv: kv[1]["count"])
        out.append(f"most losing trades were driven by {k.split(': ')[1]} ({v['count']} trades, ${v['pnl']:,.0f})")
    t = report.get("metrics", {}).get("test", {})
    if t:
        out.append(f"test days: candidate ${t['candidate']['pnl']:,.0f}, current ${t['current']['pnl']:,.0f}, "
                   f"baseline ${t['baseline']['pnl']:,.0f}")
        if t["candidate"]["pnl"] < 0:
            out.append("note: the candidate still LOST money on the test days - it is an improvement over the "
                       "current policy (smaller losses), not evidence of a profitable strategy")
    return out or ["no parameter change"]


def _plain(o):
    if isinstance(o, dict):
        return {str(k): _plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_plain(v) for v in o]
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    if isinstance(o, float) and o != o:
        return None
    return o
