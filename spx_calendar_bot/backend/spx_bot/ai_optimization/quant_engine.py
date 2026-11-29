"""
QuantDecisionEngine - the learning trade-decision engine (default: run.decision_engine = "quant").

It trades EXACTLY the policy that the learning cycle validated (spx_bot/quant/learning.py), so what
was tested out-of-sample is what runs:

  entry   both sides' calendars are described by the same features as the learning dataset
          (spx_bot/quant/features.py: moneyness and trend in expected moves, realized/implied vol,
          term structure, costs, calendar Greeks per $, Monte Carlo expected value after costs)
          -> skip if < 90 min left, or < 90 min since the open (not enough realized data yet)
          -> volatility forecast: today's realized volatility since the open (1-minute returns), converted
             to the model's calendar-time units (spx_bot/quant/features.py, chosen in scripts/quant_study.py)
          -> skip a side if its model EV per $ at risk < the policy's minimum
          -> skip a side if the ML win probability < the policy's threshold (only when a validated
             ML model is part of the active policy)
          -> trade the side with the highest EV per $ at risk, or NO TRADE
  size    fractional (half) Kelly from the estimated win probability and the Monte Carlo average
          win / loss, capped by the risk budget (5 % of equity at the stop) and the Safety limits
  exits   the policy's take-profit, stop-loss and trailing rule (plus the mandatory hard stop and
          15:30 time exit enforced by the execution engine before this engine is asked)

Version 0 (no learned policy yet) uses the default policy: +25 % / -30 %, trailing on, EV >= 0, no ML.
A new version is loaded only at the start of a session, and only if the learning cycle ACCEPTED it.
"""
from __future__ import annotations

from typing import Dict, Optional

from spx_bot.quant.backtest import Policy, RegimePolicy, regime_of
from spx_bot.quant.features import entry_features, model_vol_ratio, vol_ratio_estimate
from spx_bot.quant.learning import DEFAULT_POLICY
from spx_bot.quant.ml import WinModel
from spx_bot.quant.stats import kelly_contracts

from .decisions import EntryContext, EntryPlan, ExitAdvice, PositionContext, TradeDecisionEngine, _usd

STD_TP, STD_SL = 0.25, 0.30      # exits used for the EV feature (identical in the learning dataset)


class QuantDecisionEngine(TradeDecisionEngine):
    name = "QuantLearningEngine"

    def __init__(self):
        self.policy: RegimePolicy = DEFAULT_POLICY
        self.ml: Optional[WinModel] = None
        self.model_version = 0
        self.version = "v0"

    def load_model(self, model: Optional[Dict]) -> None:
        if not model:
            return
        self.policy = RegimePolicy.from_dict(model.get("policy") or {})
        self.ml = WinModel.from_dict(model["ml_model"]) if model.get("ml_model") else None
        self.model_version = int(model.get("version") or 0)
        self.version = f"v{self.model_version}"

    def describe(self) -> Dict:
        return {"engine": self.name, "version": self.version, "policy": self.policy.to_dict(),
                "policy_key": self.policy.key(), "ml": self.ml.explain() if self.ml else None}

    # ------------------------------------------------------------------ entry
    def decide_entry(self, ctx: EntryContext) -> EntryPlan:
        eng = f"{self.name} {self.version}"
        iv, rv = ctx.implied_vol, ctx.realized_vol
        rv_iv = (rv / iv) if (rv and iv and ctx.minutes_since_open >= 30) else 1.0
        regime = regime_of({"rv_iv": rv_iv})
        P = self.policy.calm if regime == "calm" else self.policy.active
        regime_txt = (f"{regime} market (realized vol {rv:.0%} vs implied {iv:.0%})" if (rv and iv and ctx.minutes_since_open >= 30)
                      else f"{regime} market (not enough data yet for realized volatility)")

        def no(code, *reasons, scores=None):
            return EntryPlan("NO_TRADE", list(reasons), engine=eng, scores=scores or {}, code=code)

        def no(code, *reasons, scores=None):    # noqa: F811 - adds the market regime to every reason
            return EntryPlan("NO_TRADE", list(reasons) + [f"market regime: {regime_txt}"], engine=eng,
                             scores=scores or {}, code=code, expected={"regime": regime})

        if ctx.minutes_to_exit < P.min_minutes_left:
            return no("TOO_LATE", f"only {ctx.minutes_to_exit:.0f} min left before the forced exit (policy needs "
                                  f"{P.min_minutes_left:.0f}): not enough time for the sold option to decay")
        if ctx.minutes_since_open < P.min_minutes_since_open:
            return no("TOO_EARLY", f"only {ctx.minutes_since_open:.0f} min since the open (policy waits "
                                  f"{P.min_minutes_since_open:.0f}): the realized-volatility forecast needs more data "
                                  f"before the model's expected value can be trusted")
        if ctx.minutes_since_open >= 30 and iv and rv and rv > P.max_rv_iv * iv:
            return no("HIGH_REALIZED_VOL", f"realized volatility {rv:.0%} > {P.max_rv_iv} x implied {iv:.0%}: "
                                           f"SPX is moving far more than options price in - even the active-market "
                                           f"settings sit this out")
        vr = vol_ratio_estimate(rv, iv, ctx.minutes_since_open)
        scores, best = {}, None
        for side, c in ctx.candidates.items():
            if not c.tradable or c.evaluate is None:
                scores[side] = {"tradable": False, "why": "; ".join(c.blockers) or "no suitable contract"}
                continue
            vr_c = model_vol_ratio(rv, c.front_iv) or vr     # this candidate's units-consistent multiplier
            std = c.evaluate(1.0, (STD_TP,), (STD_SL,))
            adj = c.evaluate(vr_c, (STD_TP,), (STD_SL,)) if (std is not None and vr_c != 1.0) else std
            if std is None or adj is None:
                scores[side] = {"tradable": False, "why": "model could not price this calendar"}
                continue
            f = entry_features(side=side, now=ctx.timestamp, spot=ctx.spot, strike=c.strike,
                               front_expiry=c.front_expiry, back_expiry=c.back_expiry, front_iv=c.front_iv,
                               back_iv=c.back_iv, debit=c.debit, width=c.combo_width or 0.0,
                               ret_since_open_pct=ctx.ret_since_open_pct, expected_move=ctx.expected_move_points,
                               realized_vol=ctx.realized_vol, implied_vol=ctx.implied_vol,
                               minutes_since_open=ctx.minutes_since_open, minutes_to_exit=ctx.minutes_to_exit,
                               model_ev_usd=std.ev_usd, model_pop=std.pop, model_ev_rv_usd=adj.ev_usd)
            p_ml = self.ml.predict_one(f) if self.ml is not None else None
            s = {"tradable": True, "spread": c.spread_key, "debit": c.debit, "ev_usd": round(adj.ev_usd, 2),
                 "ev_ratio": f["model_ev_rv_ratio"], "ev_implied_usd": round(std.ev_usd, 2), "pop": round(adj.pop, 4), "ml_p_win": round(p_ml, 4) if p_ml is not None else None,
                 "theta_day": f["cal_theta"], "vega": f["cal_vega"], "gamma_risk": f["gamma_risk"],
                 "trend_aligned": f["trend_aligned"], "score": f["model_ev_rv_ratio"]}
            ok, why = True, ""
            if P.min_ev_ratio is not None and (f["model_ev_rv_ratio"] is None or f["model_ev_rv_ratio"] < P.min_ev_ratio):
                ok, why = False, (f"model EV {_usd(adj.ev_usd)} per contract = {f['model_ev_rv_ratio']:+.3f} per $ at risk "
                                  f"(policy needs >= {P.min_ev_ratio:+.3f})")
            elif P.ml_threshold is not None and p_ml is not None and p_ml < P.ml_threshold:
                ok, why = False, f"ML win probability {p_ml:.0%} < policy threshold {P.ml_threshold:.0%}"
            s["passes_policy"], s["why"] = ok, why
            scores[side] = s
            if ok and (best is None or f["model_ev_rv_ratio"] > best[2]["model_ev_rv_ratio"]):
                best = (side, c, f, adj, p_ml, vr_c)
        if best is None:
            detail = "; ".join(f"{k}: {v.get('why')}" for k, v in scores.items())
            return no("POLICY_FILTER", f"no calendar passes the {self.version} policy ({detail})", scores=scores)

        side, c, f, std, p_ml, vr = best
        res = c.evaluate(vr, (P.take_profit,), (min(P.stop_loss, float(ctx.limits.get("hard_stop_pct", 0.5))),)) or std
        p_win = p_ml if p_ml is not None else res.pop
        W, L = res.avg_win_usd, -res.avg_loss_usd
        k = kelly_contracts(p_win, W, L, ctx.equity, fraction=0.5)
        sl = min(P.stop_loss, float(ctx.limits.get("hard_stop_pct", 0.5)))
        risk_per = (c.debit or 0) * 100 * sl + 4.4
        budget = ctx.equity * float(ctx.params.get("ai_risk_per_trade_pct", 0.05))
        cap = min(int(budget // risk_per) if risk_per > 0 else 0, int(ctx.limits.get("max_contracts", 1)),
                  int(ctx.limits.get("max_debit_usd", 1e12) // max(1.0, (c.debit or 1) * 100)),
                  int(ctx.buying_power // max(1.0, (c.debit or 1) * 100 + 4.4)))
        if k["kelly_contracts"] < 1:
            return no("KELLY_ZERO", f"best was the {side} calendar {c.spread_key}, but the Kelly criterion sizes it "
                                    f"at {k['kelly_contracts']:.2f} contracts (edge {_usd(k['edge_usd'])} per contract "
                                    f"with P(win) {p_win:.0%}, avg win {_usd(W)}, avg loss {_usd(-L)}): edge too small",
                      scores=scores)
        if cap < 1:
            return no("TOO_LARGE", f"one {side} calendar risks ${risk_per:,.0f} at the stop: above the ${budget:,.0f} "
                                   f"risk budget or the Safety / buying-power limits", scores=scores)
        qty = max(1, min(cap, k["contracts"]))
        other = "put" if side == "call" else "call"
        reasons = [f"{side} calendar {c.spread_key}: model EV {_usd(std.ev_usd)} per contract after costs "
                   f"({f['model_ev_rv_ratio']:+.3f} per $ at risk, volatility forecast {vr:.2f} x implied), "
                   f"win chance {std.pop:.0%} - an estimate, not a guarantee"]
        if p_ml is not None:
            reasons.append(f"ML model {self.version}: {p_ml:.0%} estimated win probability (validated out-of-sample)")
        reasons.append(f"Greeks per contract: theta {_usd(f['cal_theta'])}/day, vega {_usd(f['cal_vega'])}/vol pt, "
                       f"delta {f['cal_delta']:+.1f}; trend {f['trend_aligned']:+.2f} expected moves toward the strike side")
        o = scores.get(other, {})
        reasons.append(f"{other} side: " + (f"EV {o['ev_ratio']:+.3f} per $" + ("" if o.get("passes_policy") else f" ({o.get('why')})")
                                            if o.get("tradable") else f"not tradable ({o.get('why')})"))
        reasons.append(f"{regime_txt}: using the {regime}-market settings")
        reasons.append(f"size {qty} contract(s): half-Kelly {k['kelly_contracts'] / 2:.1f}, risk budget allows {cap} "
                       f"(stop -{sl:.0%} = ${risk_per * qty:,.0f}); exits: +{P.take_profit:.0%} / -{sl:.0%}"
                       f"{', trailing stop' if P.trailing else ''} (policy {self.version})")
        return EntryPlan(side.upper(), reasons, engine=eng, side=side, quantity=qty, take_profit_pct=P.take_profit,
                         stop_loss_pct=sl, scores=scores,
                         expected={"ev_usd": round(res.ev_usd * qty, 2), "pop": round(res.pop, 4),
                                   "ml_p_win": round(p_ml, 4) if p_ml is not None else None, "kelly": k,
                                   "features": f, "vol_ratio": vr, "trailing": P.trailing, "regime": regime,
                                   "policy_version": self.model_version},
                         model=res, code="ENTER")

    # ------------------------------------------------------------------ exit (the validated policy)
    def decide_exit(self, x: PositionContext) -> ExitAdvice:
        eng = f"{self.name} {self.version}"
        tp, sl = x.take_profit_pct, x.stop_loss_pct
        h = x.hold or {}
        targets = {"take_profit": round(x.entry_price * (1 + tp), 2), "stop": round(x.entry_price * (1 - sl), 2),
                   "hard_stop": round(x.entry_price * (1 - x.hard_stop_pct), 2), "trailing": None}
        peak_gain = (x.peak_mark - x.entry_price) / x.entry_price
        trail_on = x.trailing and peak_gain >= 0.5 * tp and x.peak_mark > x.entry_price
        if trail_on:
            targets["trailing"] = round(x.entry_price + 0.5 * (x.peak_mark - x.entry_price), 2)
        outlook = (f"model outlook to the forced exit: {_usd(h.get('ev_hold_usd'))} on average, "
                   f"{h.get('p_profit_at_exit', 0):.0%} chance to end in profit" if h.get("ev_hold_usd") is not None
                   else "model outlook not available yet")

        def adv(action, code, *reasons, urgent=False):
            return ExitAdvice(action, code, list(reasons), engine=eng, urgent=urgent, targets=targets)

        if x.pnl_pct >= tp:
            return adv("CLOSE", "AI_TAKE_PROFIT", f"policy target +{tp:.0%} reached: locking in {_usd(x.pnl_usd)}", outlook)
        if x.pnl_pct <= -sl:
            return adv("CLOSE", "AI_STOP_LOSS", f"policy stop -{sl:.0%} reached ({x.pnl_pct:+.0%}): limiting the loss",
                       outlook, urgent=True)
        if trail_on and x.entry_price < x.mark <= targets["trailing"]:
            return adv("CLOSE", "AI_TRAILING_STOP", f"gave back half of the {peak_gain:+.0%} peak gain: protecting "
                                                    f"the remaining {_usd(x.pnl_usd)}", outlook)
        return adv("HOLD", "HOLD", f"{'in profit' if x.pnl_usd > 0 else 'below entry'} ({_usd(x.pnl_usd)}, "
                                   f"{x.pnl_pct:+.0%}); policy exits +{tp:.0%} / -{sl:.0%}"
                                   f"{' with trailing stop' if x.trailing else ''}", outlook)
