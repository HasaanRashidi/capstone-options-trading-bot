"""
Autonomous trade decisions (AI Optimization Module -> Trading & Execution Module).

The execution engine asks a TradeDecisionEngine two questions:

    decide_entry(EntryContext) -> EntryPlan     call calendar, put calendar or NO TRADE; strike (from the
                                                candidates offered), contracts, initial exit plan, reasons
    decide_exit(PositionContext) -> ExitAdvice  HOLD or CLOSE an open position, and why; may move its targets

It never places orders and never sees the broker. Everything it proposes still goes through the Safety
module (pre-trade checks, buying power, exposure, size limits), and the execution engine applies the
mandatory protections BEFORE asking it: the hard stop-loss, the forced time exit and the kill switch
cannot be overridden or disabled by a decision engine.

RuleBasedDecisionEngine is a transparent, explainable placeholder until the team's trained model is
ready. It does NOT predict profitable trades: its numbers are model estimates (Monte Carlo on Black-Scholes
values, see execution/calendar_model.py), shown separately from actual trade results.

To plug in the team's model: subclass TradeDecisionEngine and set `run.decision_engine` in the config
to "package.module:ClassName". No change to the execution module is needed.
"""
from __future__ import annotations

import importlib
import math
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional

# ---------------------------------------------------------------------------------- contexts


@dataclass
class SideCandidate:
    """One side's best calendar right now, prepared by the execution module."""
    side: str                                   # "call" | "put"
    tradable: bool                              # data, liquidity and debit checks all passed
    blockers: List[str] = field(default_factory=list)
    spread_key: Optional[str] = None
    strike: Optional[float] = None
    front_expiry: Optional[str] = None
    back_expiry: Optional[str] = None
    debit: Optional[float] = None               # mid price of the calendar (points)
    combo_width: Optional[float] = None         # natural debit - natural credit (points)
    front_iv: Optional[float] = None
    back_iv: Optional[float] = None
    distance_points: Optional[float] = None     # strike - SPX
    # evaluate(vol_ratio, tp_grid, sl_grid) -> ModelResult (best TP/SL pair by expected value) or None
    evaluate: Optional[Callable] = None

    def public(self) -> Dict:
        d = asdict(self)
        d.pop("evaluate", None)
        return d


@dataclass
class EntryContext:
    timestamp: datetime
    spot: float
    ret_since_open_pct: float
    expected_move_points: Optional[float]       # 1-sigma SPX move until the forced exit (implied vol)
    realized_vol: Optional[float]               # today's annualized realized volatility (None early in the day)
    implied_vol: Optional[float]                # front ATM implied volatility
    minutes_to_exit: float                      # until the forced exit of the short leg
    candidates: Dict[str, SideCandidate]
    equity: float
    buying_power: float
    open_risk_usd: float
    trades_today: int
    recent_trades: List[Dict]                   # last few closed trades (pnl_usd, exit_time, side)
    limits: Dict                                # max_contracts, max_debit_usd, hard_stop_pct, max_exposure_pct
    params: Dict                                # strategy parameters in force (risk per trade, min EV, ...)
    minutes_since_open: float = 0.0             # since the 9:30 open (realized vol / trend need ~30 min of data)


@dataclass
class EntryPlan:
    action: str                                 # "CALL" | "PUT" | "NO_TRADE"
    reasons: List[str]
    engine: str = ""
    side: Optional[str] = None
    quantity: int = 0
    take_profit_pct: Optional[float] = None     # initial targets; the exit decisions may move them
    stop_loss_pct: Optional[float] = None
    scores: Dict[str, Dict] = field(default_factory=dict)   # per side: EV, win chance, trend tilt, score
    expected: Dict = field(default_factory=dict)            # model estimate for the chosen trade (NOT a result)
    model: object = None                        # ModelResult of the chosen trade (not serialized)
    code: str = ""                              # short machine reason, e.g. NEGATIVE_EV

    @property
    def summary(self) -> str:
        if self.action == "NO_TRADE":
            return "NO TRADE: " + (self.reasons[0] if self.reasons else "")
        return f"{self.action} calendar x{self.quantity}: " + (self.reasons[0] if self.reasons else "")

    def to_dict(self) -> Dict:
        d = {k: v for k, v in asdict(self).items() if k != "model"}
        d["summary"] = self.summary
        return d


@dataclass
class PositionContext:
    timestamp: datetime
    position_id: str
    side: str
    strike: float
    quantity: int
    entry_price: float
    mark: float
    peak_mark: float
    pnl_usd: float                              # unrealized, after entry fees, at mid
    pnl_pct: float                              # (mark - entry) / entry
    exit_cost_usd: float                        # half the bid/ask + exit fees, if closed now
    minutes_held: float
    minutes_to_exit: float
    spot: float
    take_profit_pct: float                      # current plan
    stop_loss_pct: float
    hard_stop_pct: float                        # Safety limit (enforced by the engine, shown for context)
    hold: Optional[Dict] = None                 # model outlook if held to the forced exit (see engine)
    trailing: bool = True                       # the position's exit plan uses a trailing stop


@dataclass
class ExitAdvice:
    action: str                                 # "HOLD" | "CLOSE"
    code: str                                   # AI_TAKE_PROFIT | AI_TRAILING_STOP | AI_CUT_LOSS | AI_STOP_LOSS | HOLD...
    reasons: List[str]
    engine: str = ""
    urgent: bool = False
    new_take_profit_pct: Optional[float] = None
    new_stop_loss_pct: Optional[float] = None
    targets: Dict = field(default_factory=dict)  # price levels for the dashboard

    @property
    def summary(self) -> str:
        return f"{self.action}: " + (self.reasons[0] if self.reasons else self.code)

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["summary"] = self.summary
        return d


# ---------------------------------------------------------------------------------- interface
class TradeDecisionEngine(ABC):
    name = "abstract"
    version = "0"

    @abstractmethod
    def decide_entry(self, ctx: EntryContext) -> EntryPlan: ...

    @abstractmethod
    def decide_exit(self, ctx: PositionContext) -> ExitAdvice: ...


# ---------------------------------------------------------------------------------- rule-based engine
class RuleBasedDecisionEngine(TradeDecisionEngine):
    """
    Explainable placeholder for the team's AI.

    ENTRY (evaluated about once a minute while flat and inside the entry window)
      1. Enough time left?   needs >= MIN_MINUTES_LEFT before the forced exit (the sold option needs time to decay).
      2. Volatility regime.  realized vs implied volatility: calendars lose when SPX moves more than options
                             imply -> no trade if realized > 1.25 x implied. The model is run with a volatility
                             estimate that blends today's realized volatility with implied volatility.
      3. Recent losses.      after two losing trades in a row, wait 30 minutes.
      4. Each side:          the model's expected value (after bid/ask and fees) for the best take-profit /
                             stop-loss pair, plus a small trend tilt: a calendar earns most if SPX ends near its
                             strike, so a rising SPX favours the call calendar (strike above) and a falling SPX
                             the put calendar (strike below).
      5. Decide:             best side if its expected value >= min_ev_usd and win chance >= min_pop, else NO TRADE.
      6. Size:               contracts so that the planned stop-loss risks at most ai_risk_per_trade_pct of equity
                             (then capped by Safety's limits). If even 1 contract is too much: NO TRADE.

    EXIT (every loop; model outlook about once a minute)
      - AI stop-loss reached                         -> CLOSE (AI_STOP_LOSS)
      - target reached: hold only if the model expects clearly more gain, else CLOSE (AI_TAKE_PROFIT);
        when holding past the target, the target moves up and a trailing stop protects the gain
      - gave back half of a meaningful peak gain     -> CLOSE (AI_TRAILING_STOP)
      - in profit, < 60 min left, little left to earn -> CLOSE (AI_TAKE_PROFIT)
      - losing and the model gives < 20% chance to recover -> CLOSE early (AI_CUT_LOSS)
      - otherwise HOLD, with the model's outlook as the reason
    """
    name, version = "RuleBasedDecisionEngine", "1.0"
    MIN_MINUTES_LEFT = 90
    MAX_RV_TO_IV = 1.25
    MIN_MINUTES_FOR_RV = 30          # realized volatility needs at least 30 minutes of data to mean anything
    TREND_TILT_USD = 100.0
    TP_GRID = (0.15, 0.20, 0.25, 0.30, 0.40)
    SL_GRID = (0.25, 0.30, 0.40)

    # ------------------------------------------------------------------ entry
    def decide_entry(self, ctx: EntryContext) -> EntryPlan:
        p, eng = ctx.params, f"{self.name} {self.version}"
        min_ev, min_pop = float(p.get("min_ev_usd", 0.0)), float(p.get("min_pop", 0.5))

        def no(code, *reasons, scores=None):
            return EntryPlan("NO_TRADE", list(reasons), engine=eng, scores=scores or {}, code=code)

        if ctx.minutes_to_exit < self.MIN_MINUTES_LEFT:
            return no("TOO_LATE", f"only {ctx.minutes_to_exit:.0f} min left before the forced exit "
                                  f"(needs {self.MIN_MINUTES_LEFT}) - not enough time for the sold option to decay")
        iv, rv = ctx.implied_vol, ctx.realized_vol
        if ctx.minutes_since_open < self.MIN_MINUTES_FOR_RV:
            rv = None                                  # too little data: rely on implied volatility only
        if iv and rv and rv > self.MAX_RV_TO_IV * iv:
            return no("HIGH_REALIZED_VOL", f"SPX is moving more than options imply (realized {rv:.0%} vs implied "
                                           f"{iv:.0%}); calendar spreads lose money when SPX moves a lot")
        last = ctx.recent_trades[-2:]
        if len(last) == 2 and all(float(t.get("pnl_usd") or 0) < 0 for t in last):
            done = last[-1].get("exit_time")
            if done and (ctx.timestamp - _dt(done)).total_seconds() < 1800:
                return no("COOLDOWN", "two losing trades in a row - waiting 30 minutes before trading again")

        # volatility estimate for the model: blend realized with implied (implied only early in the day)
        vol_ratio = 1.0
        if iv and rv:
            vol_ratio = min(1.2, max(0.6, 0.5 + 0.5 * rv / iv))
        trend = 0.0
        if ctx.expected_move_points and ctx.minutes_since_open >= self.MIN_MINUTES_FOR_RV:
            trend = max(-1.0, min(1.0, (ctx.ret_since_open_pct / 100 * ctx.spot) / ctx.expected_move_points))

        scores, best = {}, None
        for side, c in ctx.candidates.items():
            if not c.tradable or c.evaluate is None:
                scores[side] = {"tradable": False, "why": "; ".join(c.blockers) or "no suitable contract"}
                continue
            res = c.evaluate(vol_ratio, self.TP_GRID, self._sl_grid(c, ctx))
            if res is None:
                scores[side] = {"tradable": False, "why": "model could not price this calendar"}
                continue
            tilt = self.TREND_TILT_USD * trend * (1 if side == "call" else -1)
            score = res.ev_usd + tilt
            scores[side] = {"tradable": True, "spread": c.spread_key, "debit": c.debit, "ev_usd": round(res.ev_usd, 2),
                            "pop": round(res.pop, 4), "trend_tilt_usd": round(tilt, 2), "score": round(score, 2),
                            "take_profit_pct": res.take_profit_pct, "stop_loss_pct": res.stop_loss_pct,
                            "p_take_profit": round(res.p_take_profit, 4), "p_stop_loss": round(res.p_stop_loss, 4)}
            if best is None or score > best[2]:
                best = (side, res, score, c)
        if best is None:
            why = "; ".join(f"{s}: {v['why']}" for s, v in scores.items())
            return no("NO_CANDIDATE", f"no tradable calendar ({why})", scores=scores)
        side, res, score, c = best
        if res.ev_usd < min_ev or res.pop < min_pop:
            return no("NEGATIVE_EV",
                      f"best was the {side} calendar {c.spread_key}: expected ${res.ev_usd:,.0f} per contract "
                      f"(needs >= ${min_ev:,.0f}), win chance {res.pop:.0%} (needs >= {min_pop:.0%}) - waiting",
                      scores=scores)

        # position size from the risk budget
        risk_per = (c.debit or 0) * 100 * res.stop_loss_pct + 4.4
        budget = ctx.equity * float(p.get("ai_risk_per_trade_pct", 0.05))
        qty = int(budget // risk_per) if risk_per > 0 else 0
        qty = min(qty, int(ctx.limits.get("max_contracts", 1)),
                  int(ctx.limits.get("max_debit_usd", 1e12) // max(1.0, (c.debit or 1) * 100)),
                  int(ctx.buying_power // max(1.0, (c.debit or 1) * 100 + 4.4)))
        if qty < 1:
            return no("TOO_LARGE", f"one {side} calendar risks ${risk_per:,.0f} at its stop-loss - more than the "
                                   f"${budget:,.0f} risk budget ({float(p.get('ai_risk_per_trade_pct', 0.05)):.0%} of "
                                   f"equity) or the buying power / size limits", scores=scores)
        other = "put" if side == "call" else "call"
        reasons = [f"{side} calendar {c.spread_key} has the best expected value: ${res.ev_usd:,.0f} per contract, "
                   f"win chance {res.pop:.0%} (model estimate, not a guarantee)"]
        if abs(trend) >= 0.2:
            reasons.append(f"SPX is {'up' if trend > 0 else 'down'} {abs(ctx.ret_since_open_pct):.2f}% today, "
                           f"which favours the {'call' if trend > 0 else 'put'} side")
        if other in scores and scores[other].get("tradable"):
            reasons.append(f"{other} side scored lower (expected ${scores[other]['ev_usd']:,.0f})")
        elif other in scores:
            reasons.append(f"{other} side not tradable: {scores[other].get('why')}")
        reasons.append(f"volatility estimate {vol_ratio:.2f} x implied"
                       + (f" (realized {rv:.0%} vs implied {iv:.0%})" if (rv and iv)
                          else " (implied only: under 30 min of realized data)"))
        reasons.append(f"{qty} contract(s): stop-loss risk ${risk_per * qty:,.0f} within the "
                       f"${budget:,.0f} budget; initial exit plan +{res.take_profit_pct:.0%} / -{res.stop_loss_pct:.0%}")
        return EntryPlan(side.upper(), reasons, engine=eng, side=side, quantity=qty,
                         take_profit_pct=res.take_profit_pct, stop_loss_pct=res.stop_loss_pct, scores=scores,
                         expected={"ev_usd": round(res.ev_usd * qty, 2), "pop": round(res.pop, 4),
                                   "p_take_profit": round(res.p_take_profit, 4),
                                   "p_stop_loss": round(res.p_stop_loss, 4), "vol_ratio": round(vol_ratio, 3)},
                         model=res, code="ENTER")

    def _sl_grid(self, c: SideCandidate, ctx: EntryContext):
        hard = float(ctx.limits.get("hard_stop_pct", 0.5))
        return tuple(s for s in self.SL_GRID if s < hard) or (min(self.SL_GRID),)

    # ------------------------------------------------------------------ exit
    def decide_exit(self, x: PositionContext) -> ExitAdvice:
        eng = f"{self.name} {self.version}"
        tp, sl = x.take_profit_pct, x.stop_loss_pct
        peak_gain = (x.peak_mark - x.entry_price) / x.entry_price
        h = x.hold or {}
        ev_hold, p_profit = h.get("ev_hold_usd"), h.get("p_profit_at_exit")
        targets = {"take_profit": round(x.entry_price * (1 + tp), 2), "stop": round(x.entry_price * (1 - sl), 2),
                   "hard_stop": round(x.entry_price * (1 - x.hard_stop_pct), 2), "trailing": None}
        trail_on = peak_gain >= 0.5 * tp and x.peak_mark > x.entry_price
        if trail_on:
            targets["trailing"] = round(x.entry_price + 0.5 * (x.peak_mark - x.entry_price), 2)

        def adv(action, code, *reasons, urgent=False, **kw):
            return ExitAdvice(action, code, list(reasons), engine=eng, urgent=urgent, targets=targets, **kw)

        outlook = (f"model: holding to the forced exit is worth {_usd(ev_hold)} more on average, "
                   f"{p_profit:.0%} chance to end in profit" if ev_hold is not None and p_profit is not None
                   else "model outlook not available yet")
        if x.pnl_pct <= -sl:
            return adv("CLOSE", "AI_STOP_LOSS", f"value fell {x.pnl_pct:.0%} (AI stop -{sl:.0%}); limiting the loss",
                       outlook, urgent=True)
        if x.pnl_pct >= tp:
            if ev_hold is not None and ev_hold > 2 * x.exit_cost_usd and (p_profit or 0) >= 0.6 and tp < 0.6:
                new_tp = round(min(0.6, tp + 0.10), 2)
                targets["take_profit"] = round(x.entry_price * (1 + new_tp), 2)
                return adv("HOLD", "RAISE_TARGET", f"target +{tp:.0%} reached ({_usd(x.pnl_usd)}) but the model expects "
                                                   f"{_usd(ev_hold)} more - raising the target to +{new_tp:.0%}, "
                                                   f"trailing stop protects the gain", outlook, new_take_profit_pct=new_tp)
            return adv("CLOSE", "AI_TAKE_PROFIT", f"target +{tp:.0%} reached: locking in {_usd(x.pnl_usd)} "
                                                  f"({x.pnl_pct:+.0%})", outlook)
        if trail_on and x.mark <= targets["trailing"] and x.pnl_usd > 0:
            if p_profit is not None and p_profit >= 0.7 and (ev_hold or 0) > 0:
                return adv("HOLD", "HOLD_TRAILING", f"gave back half of the {peak_gain:+.0%} peak gain, but the model "
                                                    f"still gives {p_profit:.0%} chance to finish in profit - holding",
                           outlook)
            return adv("CLOSE", "AI_TRAILING_STOP", f"gave back half of the {peak_gain:+.0%} peak gain and the outlook "
                                                    f"is weaker; protecting the remaining {_usd(x.pnl_usd)}", outlook)
        if x.pnl_usd > x.exit_cost_usd and x.minutes_to_exit < 60 and ev_hold is not None and ev_hold < x.exit_cost_usd:
            return adv("CLOSE", "AI_TAKE_PROFIT", f"{x.minutes_to_exit:.0f} min left and little left to earn: "
                                                  f"taking {_usd(x.pnl_usd)} now", outlook)
        if x.pnl_pct <= -0.5 * sl and p_profit is not None and p_profit < 0.20 and (ev_hold or 0) < 0:
            return adv("CLOSE", "AI_CUT_LOSS", f"down {x.pnl_pct:.0%} and the model gives only {p_profit:.0%} chance "
                                               f"to recover by the forced exit - closing early", outlook, urgent=True)
        state = "in profit" if x.pnl_usd > 0 else "below entry"
        return adv("HOLD", "HOLD", f"{state} ({_usd(x.pnl_usd)}, {x.pnl_pct:+.0%}); targets +{tp:.0%} / -{sl:.0%}",
                   outlook)


# ---------------------------------------------------------------------------------- helpers
def _usd(v) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "n/a"
    return f"{'-' if v < 0 else '+'}${abs(v):,.0f}"


def _dt(v):
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))


def make_decision_engine(spec: str = "rules") -> TradeDecisionEngine:
    """'quant' -> QuantDecisionEngine (learning, default); 'rules' -> RuleBasedDecisionEngine;
    'package.module:ClassName' -> the team's own engine."""
    if spec in (None, "", "quant"):
        from .quant_engine import QuantDecisionEngine
        return QuantDecisionEngine()
    if spec == "rules":
        return RuleBasedDecisionEngine()
    if ":" not in spec:
        raise ValueError("run.decision_engine must be 'quant', 'rules' or 'package.module:ClassName'")
    mod, cls = spec.split(":", 1)
    obj = getattr(importlib.import_module(mod), cls)()
    if not isinstance(obj, TradeDecisionEngine):
        raise TypeError(f"{spec} is not a TradeDecisionEngine")
    return obj
