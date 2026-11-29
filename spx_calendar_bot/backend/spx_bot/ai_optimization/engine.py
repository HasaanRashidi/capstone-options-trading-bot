"""
AI Optimization Engine interface (owners: Jayden + Noah).

The Trading & Execution Module calls the engine DURING the session:
    * when the entry window opens,
    * after a position closes (before a possible re-entry),
    * when the operator presses "Ask AI" on the dashboard.

It passes a MarketContext (built from the live/delayed option chain) plus the
current parameters and recent trade results; the engine returns an
AISuggestion. The suggestion is NOT applied directly: the safety module
(execution/risk.py: ParameterSafetyValidator) checks every value first, and
changes only ever affect the NEXT trade -- open positions keep the rules they
were opened with.

Implementations here:
    MockAIEngine   rule-based PLACEHOLDER (not trained) so the full loop can be
                   demonstrated before the team's model exists.
    FileAIEngine   reads the team's model output (ai_recommended_params.json),
                   i.e. a model trained offline on ai_training_dataset.csv.
    NoAIEngine     never suggests anything (static rule-based baseline).
To plug in the real model: subclass AIEngine and implement suggest().
"""
from __future__ import annotations

import json
import math
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, date
from pathlib import Path
from typing import Dict, List, Optional

from spx_bot.core.config import StrategyParams
from spx_bot.core.market_calendar import session_close
from spx_bot.core.models import ChainSnapshot, Right
from spx_bot.core.pricing import year_fraction


@dataclass
class MarketContext:
    """Market data handed from the execution module to the AI engine."""
    timestamp: datetime
    data_source: str
    spot: float
    session_open_spot: float
    ret_since_open_pct: float
    front_expiry: str
    back_expiry: str
    front_atm_iv: Optional[float]
    back_atm_iv: Optional[float]
    iv_ratio: Optional[float]
    expected_move_points: Optional[float]   # 1-sigma SPX move until the short leg expires
    realized_vol: Optional[float]            # annualized, from today's SPX path (None if too short)
    minutes_to_close: float

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["timestamp"] = self.timestamp.isoformat(sep=" ")
        return d


@dataclass
class AISuggestion:
    engine: str
    version: str
    changes: Dict = field(default_factory=dict)        # param name -> proposed value
    rationale: Dict = field(default_factory=dict)      # param name -> reason
    confidence: Optional[float] = None
    note: str = ""


class AIEngine(ABC):
    name = "abstract"
    version = "0"

    @abstractmethod
    def suggest(self, ctx: MarketContext, current: StrategyParams, recent_trades: List[Dict]) -> AISuggestion:
        ...


# --------------------------------------------------------------------------
def build_market_context(snap: ChainSnapshot, now: datetime, front, back,
                         session_open_spot: Optional[float], spot_history: List[float],
                         loop_interval_s: float, minute_prices: Optional[List[float]] = None) -> MarketContext:
    spot = snap.underlying_price

    def atm_iv(expiry):
        best = None
        for r in (Right.CALL, Right.PUT):
            for k in snap.strikes(expiry, r):
                q = snap.get(expiry, k, r)
                if q is not None and q.iv and (best is None or abs(k - spot) < best[0]):
                    best = (abs(k - spot), q.iv)
        return best[1] if best else None

    f_iv, b_iv = atm_iv(front), atm_iv(back)
    T = year_fraction(now, front)
    exp_move = spot * f_iv * math.sqrt(T) if (f_iv and T > 0) else None
    rv = None
    if minute_prices is not None:
        # since the open, from 1-minute returns: robust to the polling rate (the old 10-second estimate read
        # ~2.4x too low on prices interpolated inside the minute) and covers the whole session
        from spx_bot.quant.features import realized_vol_minutes
        rv = realized_vol_minutes(minute_prices)
    elif len(spot_history) >= 20:
        rets = [math.log(b / a) for a, b in zip(spot_history[:-1], spot_history[1:]) if a > 0 and b > 0]
        if len(rets) >= 10:
            mu = sum(rets) / len(rets)
            var = sum((x - mu) ** 2 for x in rets) / (len(rets) - 1)
            periods_per_year = 252 * 6.5 * 3600 / max(loop_interval_s, 1.0)
            rv = math.sqrt(var * periods_per_year)
    open_spot = session_open_spot or spot
    return MarketContext(
        timestamp=now, data_source=snap.source.value, spot=round(spot, 2),
        session_open_spot=round(open_spot, 2), ret_since_open_pct=round((spot / open_spot - 1) * 100, 3),
        front_expiry=front.isoformat(), back_expiry=back.isoformat(),
        front_atm_iv=round(f_iv, 4) if f_iv else None, back_atm_iv=round(b_iv, 4) if b_iv else None,
        iv_ratio=round(f_iv / b_iv, 3) if (f_iv and b_iv) else None,
        expected_move_points=round(exp_move, 1) if exp_move else None,
        realized_vol=round(rv, 4) if rv else None,
        minutes_to_close=round((session_close(now.date()) - now).total_seconds() / 60, 1),
    )


# --------------------------------------------------------------------------
class NoAIEngine(AIEngine):
    name, version = "none", "0"

    def suggest(self, ctx, current, recent_trades):
        return AISuggestion(self.name, self.version, note="AI disabled - static baseline parameters")


class MockAIEngine(AIEngine):
    """PLACEHOLDER rule-based 'AI'. Transparent rules so the demo can explain
    every suggestion. NOT a trained model and NOT evidence of an edge."""
    name, version = "MockAIEngine", "0.1-rules"

    def suggest(self, ctx: MarketContext, current: StrategyParams, recent_trades: List[Dict]) -> AISuggestion:
        ch, why = {}, {}
        # A weekend/holiday between the two expiries inflates the long leg's IV (more calendar days),
        # so the front/back IV ratio is not a fair signal then (e.g. Friday 0DTE vs Monday 1DTE).
        gap_days = (date.fromisoformat(ctx.back_expiry) - date.fromisoformat(ctx.front_expiry)).days
        iv_ratio = ctx.iv_ratio if gap_days <= 1 else None

        # Strike distance: about 0.35 x the expected move until the short leg expires
        if ctx.expected_move_points:
            off = min(max(5 * round(0.35 * ctx.expected_move_points / 5), 10), 60)
            if off != current.strike_offset_points:
                ch["strike_offset_points"] = off
                why["strike_offset_points"] = (f"expected move {ctx.expected_move_points:.0f} pts -> place strikes "
                                               f"~0.35 sigma from SPX ({off} pts)")

        # Take-profit: richer front IV (front/back ratio > 1) -> faster decay -> aim higher
        if iv_ratio:
            tp = round(min(max(0.20 + 0.5 * (iv_ratio - 1.0), 0.15), 0.40), 2)
            if abs(tp - current.take_profit_pct) >= 0.01:
                ch["take_profit_pct"] = tp
                why["take_profit_pct"] = f"front/back IV ratio {iv_ratio:.2f} -> TP {tp:.0%}"

        # Stop-loss: wider when the market is moving more (realized vol, else front IV)
        vol = ctx.realized_vol or ctx.front_atm_iv
        if vol:
            sl = round(min(max(0.25 + 0.75 * (vol - 0.15), 0.20), 0.45), 2)
            if abs(sl - current.stop_loss_pct) >= 0.01:
                ch["stop_loss_pct"] = sl
                src = "realized" if ctx.realized_vol else "implied"
                why["stop_loss_pct"] = f"{src} vol {vol:.0%} -> SL {sl:.0%}"

        # Entry time: after a large opening move, wait 30 min for the market to settle
        if abs(ctx.ret_since_open_pct) > 1.0:
            t = datetime.combine(ctx.timestamp.date(), datetime.strptime(current.entry_time, "%H:%M").time())
            later = (max(t, ctx.timestamp.replace(second=0, microsecond=0)) + _minutes(30)).strftime("%H:%M")
            ch["entry_time"] = later
            why["entry_time"] = f"SPX moved {ctx.ret_since_open_pct:+.2f}% since open -> delay entry to {later}"

        # Expiration: when the front month is CHEAP vs the back (ratio < 0.9), use a 2-day long leg
        if iv_ratio and iv_ratio < 0.9 and current.back_dte == current.front_dte + 1:
            ch["back_dte"] = current.front_dte + 2
            why["back_dte"] = f"front IV cheap vs back ({iv_ratio:.2f}) -> longer-dated long leg"

        # Recent results: two losses in a row -> tighter stop
        if len(recent_trades) >= 2 and all(float(t["pnl_usd"]) < 0 for t in recent_trades[-2:]):
            sl = max(0.20, round(ch.get("stop_loss_pct", current.stop_loss_pct) - 0.05, 2))
            ch["stop_loss_pct"] = sl
            why["stop_loss_pct"] = why.get("stop_loss_pct", "") + f"; last 2 trades lost -> tighten SL to {sl:.0%}"

        return AISuggestion(self.name, self.version, ch, why, confidence=0.5,
                            note="rule-based placeholder until the team's trained model is connected")


def _minutes(n):
    from datetime import timedelta
    return timedelta(minutes=n)


class FileAIEngine(AIEngine):
    """Reads parameters produced offline by the team's trained model."""
    name = "FileAIEngine"

    def __init__(self, path: str):
        self.path = Path(path)
        self.version = "?"

    def suggest(self, ctx, current, recent_trades):
        if not self.path.exists():
            return AISuggestion(self.name, self.version, note=f"{self.path} not found - no change")
        try:
            rec = json.loads(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            return AISuggestion(self.name, self.version, note=f"unreadable recommendation file: {exc}")
        self.version = str(rec.get("version", "unversioned"))
        params = rec.get("params") or {}
        changes = {k: v for k, v in params.items() if current.to_dict().get(k) != v}
        return AISuggestion(f"{self.name}:{rec.get('model', '')}", self.version, changes,
                            {k: f"model output ({rec.get('model', 'model')})" for k in changes},
                            confidence=rec.get("confidence"), note=str(self.path))


def make_ai_engine(kind: str, file_path: Optional[str] = None) -> AIEngine:
    if kind == "mock":
        return MockAIEngine()
    if kind == "file":
        return FileAIEngine(file_path or "config/ai_recommended_params.json")
    return NoAIEngine()
