"""
Path-based backtest of trading policies on RECORDED opportunities.

While the bot runs, every 10 minutes it records each side's best calendar as an "opportunity":
the entry features (known at that time) and then the calendar's actual market path (mid price and
bid/ask width every 2 minutes) until the forced exit. Any entry + exit policy can then be evaluated
on those real (or simulated) paths without re-running the market:

    entry   at mid + COST_FRACTION x width   (between mid and the natural price, like the paper broker)
    exit    at mid - COST_FRACTION x width
    fees    $1.10 per option contract x 2 legs x 2 sides = $4.40 per calendar round trip
    stops   checked on the recorded path (every 2 min; the live bot checks every loop, so the
            backtest can miss very short-lived spikes - a known, documented approximation)

A day is simulated sequentially like the live bot: one position at a time, at most `max_trades`
per day, a cooldown after each exit, and only opportunities that exist AFTER the previous exit
(no overlapping trades, no look-ahead).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional

COST_FRACTION = 0.25
FEES_PER_CALENDAR = 4.40
HARD_STOP = 0.50


@dataclass(frozen=True)
class Policy:
    take_profit: float = 0.25          # close when the calendar is worth +x of the entry price
    stop_loss: float = 0.30            # close at -x (never looser than the hard stop)
    trailing: bool = True              # after reaching half the target, give back at most half the gain
    min_ev_ratio: Optional[float] = 0.0  # vol-adjusted model EV / $ at risk must be >= this (None: no filter)
    ml_threshold: Optional[float] = None  # ML win probability must be >= this (None: ML not used)
    max_trades: int = 3
    cooldown_min: float = 15.0
    min_minutes_left: float = 90.0
    min_minutes_since_open: float = 90.0   # first entry only after this much realized data (quant_minwait.py)
    max_rv_iv: float = 1.25

    def key(self) -> str:
        ev = "any" if self.min_ev_ratio is None else f"{self.min_ev_ratio:+.2f}"
        ml = "off" if self.ml_threshold is None else f"{self.ml_threshold:.2f}"
        return f"TP{self.take_profit:.2f}/SL{self.stop_loss:.2f}/{'trail' if self.trailing else 'notrail'}/EV{ev}/ML{ml}"

    def to_dict(self) -> Dict:
        return asdict(self)


def regime_of(features: Dict) -> str:
    """Market regime from information available at the decision time: 'calm' when today's realized
    volatility is below 0.8 x implied (after 30 min of data), otherwise 'active' (busy, or not known yet)."""
    return "calm" if (features.get("rv_iv") or 1.0) < 0.8 else "active"


@dataclass(frozen=True)
class RegimePolicy:
    """One policy per market regime, so the bot does not use the same parameters in every market."""
    calm: Policy
    active: Policy

    def for_features(self, f: Dict) -> Policy:
        return self.calm if regime_of(f) == "calm" else self.active

    def key(self) -> str:
        return f"calm[{self.calm.key()}] active[{self.active.key()}]"

    def to_dict(self) -> Dict:
        return {"calm": self.calm.to_dict(), "active": self.active.to_dict()}

    @property
    def max_trades(self):
        return self.calm.max_trades

    @property
    def cooldown_min(self):
        return self.calm.cooldown_min

    @property
    def ml_threshold(self):
        return self.calm.ml_threshold if self.calm.ml_threshold is not None else self.active.ml_threshold

    @classmethod
    def from_dict(cls, d: Dict) -> "RegimePolicy":
        known = Policy.__dataclass_fields__
        if "calm" in d:
            return cls(Policy(**{k: v for k, v in d["calm"].items() if k in known}),
                       Policy(**{k: v for k, v in d["active"].items() if k in known}))
        p = Policy(**{k: v for k, v in d.items() if k in known})      # older single-policy versions
        return cls(p, p)


def as_regime(p) -> "RegimePolicy":
    return p if isinstance(p, RegimePolicy) else RegimePolicy(p, p)


# Default (version 0): +25 % / -30 % with trailing stop, trade only when the model EV after costs >= 0 with
# the realized-volatility forecast. No separate realized/implied cutoff: the forecast EV already accounts for
# how much SPX is moving. Chosen in the decision-quality study (scripts/quant_study.py): the previous
# default (regime-specific exits, realized/implied cutoffs 1.25 / 2.5, clipped vol forecast) lost far more on
# unseen simulated days; extra gates (variance-risk-premium threshold, theta/gamma strike choice) added
# nothing measurable on unseen days, so they are not used.
DEFAULT_REGIME_POLICY = RegimePolicy(
    calm=Policy(max_rv_iv=99.0),
    active=Policy(max_rv_iv=99.0))

BASELINE = Policy(take_profit=0.25, stop_loss=0.30, trailing=False, min_ev_ratio=None, ml_threshold=None,
                  max_trades=1)       # the original fixed rules: first tradable calendar, +25 % / -30 %


def exit_on_path(entry_mid: float, entry_width: float, path: List, tp: float, sl: float, trailing: bool) -> Dict:
    """path: [[minutes_after_entry, mid, width], ...] in time order."""
    entry = entry_mid + COST_FRACTION * entry_width
    sl = min(sl, HARD_STOP)
    peak = entry
    last = None
    for m, mid, w in path:
        if mid is None:
            continue
        last = (m, mid, w)
        gain = (mid - entry) / entry
        if gain >= tp:
            return _close(entry, m, mid, w, "TAKE_PROFIT")
        if gain <= -sl:
            return _close(entry, m, mid, w, "STOP_LOSS")
        peak = max(peak, mid)
        if trailing and (peak - entry) / entry >= 0.5 * tp and mid > entry and mid <= entry + 0.5 * (peak - entry):
            return _close(entry, m, mid, w, "TRAILING_STOP")
    if last is None:
        return _close(entry, 0.0, entry_mid, entry_width, "NO_DATA")
    return _close(entry, last[0], last[1], last[2], "TIME_EXIT")


def _close(entry: float, minutes: float, mid: float, width: float, reason: str) -> Dict:
    exit_px = mid - COST_FRACTION * (width or 0.0)
    pnl = (exit_px - entry) * 100 - FEES_PER_CALENDAR
    return {"pnl": round(pnl, 2), "minutes": minutes, "reason": reason, "entry": round(entry, 4),
            "exit": round(exit_px, 4), "return": round(pnl / (entry * 100), 5)}


def simulate_day(opps: List[Dict], policy, ml_predict: Optional[Callable] = None) -> List[Dict]:
    """opps: one day's opportunities (dicts with ts, side, features, entry_mid, entry_width, path).
    `policy`: a Policy, or a RegimePolicy (the regime's policy is applied to each opportunity)."""
    regime = policy if isinstance(policy, RegimePolicy) else None
    by_time = defaultdict(list)
    for o in opps:
        by_time[o["ts"]].append(o)
    trades, free_at = [], None
    for ts in sorted(by_time):
        if len(trades) >= policy.max_trades:
            break
        if free_at is not None and ts < free_at:
            continue
        best, best_score, best_pol = None, None, None
        for o in by_time[ts]:
            f = o["features"]
            pol = regime.for_features(f) if regime else policy
            if (f.get("minutes_to_exit", 0) < pol.min_minutes_left or f.get("rv_iv", 1.0) > pol.max_rv_iv
                    or f.get("minutes_since_open", 999) < pol.min_minutes_since_open):
                continue
            ev = f.get("model_ev_rv_ratio")
            if pol.min_ev_ratio is not None and (ev is None or ev < pol.min_ev_ratio):
                continue
            if pol.ml_threshold is not None:
                if ml_predict is None or ml_predict(f) < pol.ml_threshold:
                    continue
            score = ev if ev is not None else 0.0
            if best is None or score > best_score:
                best, best_score, best_pol = o, score, pol
        if best is None:
            continue
        r = exit_on_path(best["entry_mid"], best["entry_width"], best["path"], best_pol.take_profit,
                         best_pol.stop_loss, best_pol.trailing)
        r["regime"] = regime_of(best["features"])
        r.update(opportunity_id=best.get("id"), ts=ts, side=best["side"])
        trades.append(r)
        free_at = _ts(ts) + timedelta(minutes=r["minutes"] + policy.cooldown_min)
    return trades


def _ts(v) -> datetime:
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))


def evaluate(days: Dict, policy, ml_predict: Optional[Callable] = None) -> Dict:
    """days: {trading_date: [opportunities]} -> daily P&L (every day included, 0 if no trade) + trades."""
    pnl_by_day, trades = {}, []
    for d in sorted(days):
        t = simulate_day(days[d], policy, ml_predict)
        pnl_by_day[d] = round(sum(x["pnl"] for x in t), 2)
        trades.extend(dict(x, day=d) for x in t)
    return {"pnl_by_day": pnl_by_day, "trades": trades}


def active_grid(ml_available: bool) -> List[Policy]:
    """Candidates for ACTIVE markets: includes whether to trade at all when SPX moves far more than
    options imply (max realized / implied volatility 1.25 = sit out, 2.5 = trade with these exits)."""
    out = []
    for tp in (0.15, 0.25):
        for sl in (0.20, 0.30):
            for trailing in (True, False):
                for ev in (None, 0.0, 0.02):
                    for mx in (1.25, 2.5):
                        for ml in ((None, 0.55) if ml_available else (None,)):
                            out.append(Policy(take_profit=tp, stop_loss=sl, trailing=trailing, min_ev_ratio=ev,
                                              ml_threshold=ml, max_rv_iv=mx))
    return out


def default_grid(ml_available: bool) -> List[Policy]:
    """The candidate policies the optimizer may choose from (all inside the Safety parameter bounds)."""
    grid = []
    for tp in (0.15, 0.25, 0.40):
        for sl in (0.20, 0.30, 0.40):
            for trailing in (True, False):
                for ev in (None, 0.0, 0.02):
                    for ml in ((None, 0.55) if ml_available else (None,)):
                        grid.append(Policy(take_profit=tp, stop_loss=sl, trailing=trailing, min_ev_ratio=ev,
                                           ml_threshold=ml))
    return grid


def label_win(o: Dict, policy: Policy = Policy(trailing=False)) -> int:
    """Supervised-learning label: would a standard trade (+25 % / -30 %, no trailing) opened on this
    opportunity have made money after costs? Computed only from the opportunity's own future path."""
    r = exit_on_path(o["entry_mid"], o["entry_width"], o["path"], policy.take_profit, policy.stop_loss,
                     policy.trailing)
    return 1 if r["pnl"] > 0 else 0
