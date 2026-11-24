"""
SPX calendar spread strategy -- contract selection, entry rules, exit rules
and limit-price logic. Pure decision logic: no broker or network calls, so
it is deterministic and unit-testable (PR1 "functionally correct" objective).

Strategy (supervisor lecture 4)
-------------------------------
    CALL calendar:  SELL call (front_dte, e.g. 0DTE)  +  BUY call (back_dte, e.g. 1DTE)
                    same strike, placed ABOVE SPX by strike_offset_points
    PUT calendar:   SELL put  (front_dte)             +  BUY put  (back_dte)
                    same strike, placed BELOW SPX by strike_offset_points
    OTM strikes are used because their bid/ask spreads are tighter (more liquid).

    The position is opened for a net DEBIT. Its value is greatest when SPX
    finishes near the strike at the short leg's expiry: the short leg decays
    to (almost) zero while the long leg keeps time value.

Entry: at/after entry_time (within entry_window_minutes) when quotes are
    valid and fresh, both legs are liquid, the debit is within bounds, and
    the optional IV-term-structure filter passes.
Exit (first rule that fires):
    TIME_EXIT     now >= exit_time on the short leg's expiry day (never let
                  the short leg reach the 4 PM cash settlement)
    STOP_LOSS     spread mid <= entry debit * (1 - SL)
    STRIKE_BREACH optional, |SPX - K| / SPX > max_strike_distance_pct
    TAKE_PROFIT   spread mid >= entry debit * (1 + TP)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from spx_bot.core.config import StrategyParams, parse_hhmm
from spx_bot.core.market_calendar import add_trading_days, session_close, session_open
from spx_bot.core.models import (CalendarSpread, ChainSnapshot, OptionQuote, Position, Right,
                      SpreadQuote, round_to_tick)
from spx_bot.core.pricing import implied_vol, year_fraction
from spx_bot.data_input.validation import validate_spread_quotes
from spx_bot.execution.calendar_model import CalendarModel, ModelResult

# Features recorded at entry -> AI training dataset columns.
FEATURE_NAMES: List[str] = [
    "spot", "strike", "strike_offset_actual", "strike_dist_pct",
    "front_iv", "back_iv", "iv_ratio", "front_delta", "back_delta",
    "front_mid", "back_mid", "debit_mid", "debit_natural", "combo_width",
    "minutes_since_open", "minutes_to_close", "ret_since_open_pct",
    "day_of_week", "front_dte", "back_dte",
    "model_pop", "model_ev_usd", "model_p_tp", "model_p_sl", "model_tp", "model_sl",
]


@dataclass
class EntryDecision:
    side: Right
    timestamp: datetime
    enter: bool
    reasons: List[str] = field(default_factory=list)   # why NOT entering
    checks: Dict[str, bool] = field(default_factory=dict)
    spread: Optional[CalendarSpread] = None
    quote: Optional[SpreadQuote] = None
    features: Dict[str, float] = field(default_factory=dict)
    model: Optional[ModelResult] = None
    model_note: str = ""

    def summary(self) -> str:
        if self.enter:
            extra = f" | model POP {self.model.pop:.0%}, EV ${self.model.ev_usd:,.0f}" if self.model else ""
            return f"ENTER {self.spread.key} mid={self.quote.mid:.2f}{extra}"
        return "SKIP: " + "; ".join(self.reasons)

    def to_dict(self) -> Dict:
        return {
            "timestamp": self.timestamp.isoformat(sep=" "),
            "side": self.side.label, "enter": self.enter,
            "spread": self.spread.key if self.spread else None,
            "checks": self.checks, "reasons": self.reasons,
            "features": self.features,
            "model": self.model.to_dict() if self.model else None, "model_note": self.model_note,
        }


@dataclass
class ExitDecision:
    exit: bool
    reason: str
    urgent: bool = False
    mark: Optional[float] = None
    pnl_pct: Optional[float] = None
    quote: Optional[SpreadQuote] = None


class CalendarSpreadStrategy:
    def __init__(self, params: StrategyParams, max_stale_s: float = 5.0, fee_per_contract: float = 1.10):
        params.validate()
        self.p = params
        self.max_stale_s = max_stale_s
        self.fee_per_contract = fee_per_contract
        self.model = CalendarModel(vol_ratio=params.model_vol_ratio)
        self._model_cache: Dict = {}
        self.entry_time = parse_hhmm(params.entry_time)
        self.exit_time = parse_hhmm(params.exit_time)
        self.session_open_spot: Optional[float] = None   # set by the engine each day

    # ------------------------------------------------------------ contracts
    def expiries_for(self, day: date) -> Tuple[date, date]:
        """(short-leg expiry, long-leg expiry) for a given trading day."""
        return add_trading_days(day, self.p.front_dte), add_trading_days(day, self.p.back_dte)

    def entry_window(self, day: date) -> Tuple[datetime, datetime]:
        """Entry window; for a short leg expiring today it is cut off 5 min before the forced exit."""
        start = datetime.combine(day, self.entry_time)
        end = start + timedelta(minutes=self.p.entry_window_minutes)
        if self.p.front_dte == 0:
            end = min(end, datetime.combine(day, self.exit_time) - timedelta(minutes=5))
        return start, end

    def in_entry_window(self, now: datetime) -> bool:
        start, end = self.entry_window(now.date())
        return start <= now <= end

    def select_strike(self, side: Right, snap: ChainSnapshot,
                      front: date, back: date, offset: Optional[float] = None) -> Optional[float]:
        """Call: lowest listed strike >= SPX + offset (above SPX).
        Put: highest listed strike <= SPX - offset (below SPX).
        The strike must be listed in BOTH expiries."""
        common = sorted(set(snap.strikes(front, side)) & set(snap.strikes(back, side)))
        if not common:
            return None
        spot = snap.underlying_price
        off = self.p.strike_offset_points if offset is None else offset
        if side is Right.CALL:
            cands = [k for k in common if k >= spot + off]
            return cands[0] if cands else None
        cands = [k for k in common if k <= spot - off]
        return cands[-1] if cands else None

    # ------------------------------------------------------------ helpers
    def leg_iv(self, q: OptionQuote, spot: float, now: datetime) -> Optional[float]:
        if q.iv is not None:
            return q.iv
        T = year_fraction(now, q.contract.expiry)
        return implied_vol(q.mid, spot, q.contract.strike, T, q.contract.right)

    def _features(self, spread: CalendarSpread, sq: SpreadQuote, snap: ChainSnapshot,
                  now: datetime, front_iv, back_iv) -> Dict[str, float]:
        spot = snap.underlying_price
        d = now.date()
        open_spot = self.session_open_spot or spot

        def r(x, n=4):
            return round(x, n) if x is not None else None
        return {
            "spot": r(spot, 2), "strike": spread.strike,
            "strike_offset_actual": r(spread.strike - spot, 2),
            "strike_dist_pct": r(abs(spread.strike - spot) / spot * 100, 4),
            "front_iv": r(front_iv), "back_iv": r(back_iv),
            "iv_ratio": r(front_iv / back_iv) if front_iv and back_iv else None,
            "front_delta": sq.short_quote.delta, "back_delta": sq.long_quote.delta,
            "front_mid": r(sq.short_quote.mid), "back_mid": r(sq.long_quote.mid),
            "debit_mid": r(sq.mid), "debit_natural": r(sq.natural_debit),
            "combo_width": r(sq.width),
            "minutes_since_open": r((now - session_open(d)).total_seconds() / 60, 1),
            "minutes_to_close": r((session_close(d) - now).total_seconds() / 60, 1),
            "ret_since_open_pct": r((spot / open_spot - 1) * 100, 4),
            "day_of_week": d.weekday(),
            "front_dte": self.p.front_dte, "back_dte": self.p.back_dte,
        }

    # ------------------------------------------------------------ entry
    def evaluate_entry(self, side: Right, snap: ChainSnapshot, now: datetime,
                       manual: bool = False, with_model: bool = True,
                       offset: Optional[float] = None, back_dte: Optional[int] = None) -> EntryDecision:
        """manual=True (operator 'enter now'): the entry-time window is skipped,
        but entering after the forced-exit time of the short leg is still refused.
        with_model=False: data/rule checks only (the AI decision engine runs the model itself)."""
        dec = EntryDecision(side=side, timestamp=now, enter=False)

        def check(name: str, ok: bool, why: str) -> bool:
            dec.checks[name] = bool(ok)
            if not ok:
                dec.reasons.append(why)
            return ok

        front, back = self.expiries_for(now.date())
        if back_dte is not None:
            back = add_trading_days(now.date(), int(back_dte))
        if manual:
            deadline = datetime.combine(front, self.exit_time)
            if not check("before_forced_exit", now < deadline - timedelta(minutes=5),
                         f"too close to the {self.p.exit_time} forced exit of the short leg"):
                return dec
        else:
            start, end = self.entry_window(now.date())
            if not check("entry_window", start <= now <= end,
                         f"outside entry window {start:%H:%M}-{end:%H:%M}"):
                return dec
        strike = self.select_strike(side, snap, front, back, offset)
        if not check("contracts_available", strike is not None,
                     f"no {side.label} strike {'above' if side is Right.CALL else 'below'} "
                     f"SPX by {self.p.strike_offset_points:g} listed for {front} and {back}"):
            return dec

        base = self._evaluate_strike(side, strike, front, back, snap, now)
        chosen, model = base, None
        if self.p.use_model and with_model and all(base["checks"].values()):
            chosen, model, dec.model_note = self._model_pick(side, base, front, back, snap, now)
        for k, ok in chosen["checks"].items():
            check(k, ok, chosen["why"].get(k, k))
        if self.p.use_model and with_model and model is not None:
            check("model_edge", model.pop >= self.p.min_pop and model.ev_usd >= self.p.min_ev_usd,
                  f"model: probability of profit {model.pop:.0%} (need {self.p.min_pop:.0%}), "
                  f"expected value ${model.ev_usd:,.0f} (need ${self.p.min_ev_usd:,.0f})")
        dec.spread, dec.quote, dec.model = chosen["spread"], chosen["quote"], model
        if chosen["quote"] is not None:
            dec.features = self._features(chosen["spread"], chosen["quote"], snap, now, chosen["f_iv"], chosen["b_iv"])
            if model is not None:
                dec.features.update({"model_pop": round(model.pop, 4), "model_ev_usd": round(model.ev_usd, 2),
                                     "model_tp": model.take_profit_pct, "model_sl": model.stop_loss_pct,
                                     "model_p_tp": round(model.p_take_profit, 4),
                                     "model_p_sl": round(model.p_stop_loss, 4)})
        dec.enter = all(dec.checks.values())
        return dec

    def _evaluate_strike(self, side: Right, strike: float, front: date, back: date,
                         snap: ChainSnapshot, now: datetime) -> Dict:
        """Data and rule checks for one strike (no model)."""
        checks, why = {}, {}

        def check(name, ok, msg):
            checks[name] = bool(ok)
            if not ok:
                why[name] = msg
        spread = CalendarSpread(side, strike, front, back)
        out = {"spread": spread, "quote": None, "checks": checks, "why": why, "f_iv": None, "b_iv": None}
        issues = validate_spread_quotes(spread, snap, now, self.max_stale_s)
        check("quotes_valid", not issues, "; ".join(issues))
        if issues:
            return out
        sq = spread.quote(snap)
        out["quote"] = sq
        widths = [(q.ask - q.bid) / q.mid for q in (sq.short_quote, sq.long_quote) if q.mid > 0]
        worst = max(widths) if len(widths) == 2 else float("inf")
        check("liquidity", worst <= self.p.max_leg_width_pct,
              f"leg bid/ask too wide ({worst:.1%} > {self.p.max_leg_width_pct:.0%} of mid)")
        check("positive_debit", sq.mid > 0 and sq.natural_debit > 0,
              f"non-positive calendar debit (mid {sq.mid:.2f}) -- bad data")
        check("debit_range", self.p.min_debit <= sq.mid <= self.p.max_debit,
              f"debit {sq.mid:.2f} outside [{self.p.min_debit}, {self.p.max_debit}]")
        spot = snap.underlying_price
        out["f_iv"] = f_iv = self.leg_iv(sq.short_quote, spot, now)
        out["b_iv"] = b_iv = self.leg_iv(sq.long_quote, spot, now)
        if self.p.min_iv_ratio is not None:
            ratio = (f_iv / b_iv) if (f_iv and b_iv) else None
            check("iv_term_structure", ratio is not None and ratio >= self.p.min_iv_ratio,
                  f"front/back IV ratio {ratio if ratio is None else round(ratio, 3)} < {self.p.min_iv_ratio}")
        if self.p.max_strike_distance_pct is not None:
            dist = abs(strike - spot) / spot
            check("strike_distance", dist <= self.p.max_strike_distance_pct,
                  f"strike {dist:.2%} from SPX > {self.p.max_strike_distance_pct:.2%}")
        return out

    # ------------------------------------------------------------ math model
    def model_for(self, side: Right, cand: Dict, front: date, now: datetime, spot: float):
        """Monte Carlo probability of profit / expected value for one candidate (cached per 5 minutes)."""
        sq, spread = cand["quote"], cand["spread"]
        if sq is None or not cand["f_iv"] or not cand["b_iv"]:
            return None
        bucket = now.replace(second=0, microsecond=0, minute=now.minute - now.minute % 5)
        key = (side, spread.strike, spread.front_expiry, spread.back_expiry, bucket,
               self.p.take_profit_pct, self.p.stop_loss_pct)
        if key in self._model_cache:
            return self._model_cache[key]
        try:
            res = self.model.evaluate(
                right=side, strike=spread.strike, spot=spot, now=now, front_expiry=spread.front_expiry,
                back_expiry=spread.back_expiry, front_iv=cand["f_iv"], back_iv=cand["b_iv"],
                entry_price=sq.mid, take_profit_pct=self.p.take_profit_pct, stop_loss_pct=self.p.stop_loss_pct,
                exit_at=datetime.combine(front, self.exit_time), exit_slippage=max(sq.width, 0.0) / 2,
                fees_usd=4 * self.fee_per_contract * self.p.quantity, quantity=self.p.quantity,
                optimize_exits=self.p.optimize_exits, min_pop=self.p.min_pop)
        except ValueError:
            res = None
        if len(self._model_cache) > 500:
            self._model_cache.clear()
        self._model_cache[key] = res
        return res

    def _model_pick(self, side: Right, base: Dict, front: date, back: date, snap: ChainSnapshot, now: datetime):
        """Try strikes around the target distance; keep the best expected value
        among those meeting the probability-of-profit threshold."""
        spot = snap.underlying_price
        lo = max(0.0, self.p.strike_offset_points - self.p.strike_search_points)
        hi = self.p.strike_offset_points + self.p.strike_search_points
        common = sorted(set(snap.strikes(front, side)) & set(snap.strikes(back, side)))
        if side is Right.CALL:
            strikes = [k for k in common if spot + lo <= k <= spot + hi]
        else:
            strikes = [k for k in common if spot - hi <= k <= spot - lo]
        if base["spread"].strike not in strikes:
            strikes.append(base["spread"].strike)
        scored = []
        for k in strikes:
            cand = base if k == base["spread"].strike else self._evaluate_strike(side, k, front, back, snap, now)
            if not all(cand["checks"].values()):
                continue
            res = self.model_for(side, cand, front, now, spot)
            if res is not None:
                scored.append((cand, res))
        if not scored:
            return base, None, "model could not price any candidate"
        good = [x for x in scored if x[1].pop >= self.p.min_pop and x[1].ev_usd >= self.p.min_ev_usd]
        cand, res = max(good or scored, key=lambda x: (x[1].ev_usd, x[1].pop))
        note = (f"{len(scored)} strikes x {res.grid_tested} TP/SL pairs modelled; best {cand['spread'].strike:g} "
                f"with TP +{res.take_profit_pct:.0%} / SL -{res.stop_loss_pct:.0%}: POP {res.pop:.0%}, "
                f"EV ${res.ev_usd:,.0f}, P(TP) {res.p_take_profit:.0%}, P(SL) {res.p_stop_loss:.0%}")
        return cand, res, note

    def entry_limit_price(self, sq: SpreadQuote, attempt: int) -> float:
        """BUY limit: start at mid, pay one more offset per retry, never
        above the natural (immediately marketable) debit."""
        price = round_to_tick(sq.mid + self.p.entry_limit_offset * attempt, mode="up")
        return round(min(price, sq.natural_debit), 2)

    # ------------------------------------------------------------ AI decision support
    def model_oracle(self, dec: "EntryDecision", now: datetime):
        """A function the decision engine can call: (vol_ratio, tp_grid, sl_grid) -> best ModelResult
        for this candidate (highest expected value over the TP/SL grid), or None."""
        f = dec.features or {}
        if dec.spread is None or dec.quote is None or not f.get("front_iv") or not f.get("back_iv"):
            return None
        spread, sq = dec.spread, dec.quote
        spot = f.get("spot")
        exit_at = datetime.combine(spread.front_expiry, self.exit_time)
        bucket = now.replace(second=0, microsecond=0)

        def evaluate(vol_ratio=1.0, tp_grid=(0.25,), sl_grid=(0.30,)):
            key = ("oracle", spread.key, bucket, round(vol_ratio, 3), tuple(tp_grid), tuple(sl_grid))
            if key in self._model_cache:
                return self._model_cache[key]
            try:
                res = CalendarModel(paths=1500, vol_ratio=vol_ratio).evaluate(
                    right=spread.right, strike=spread.strike, spot=spot, now=now,
                    front_expiry=spread.front_expiry, back_expiry=spread.back_expiry,
                    front_iv=f["front_iv"], back_iv=f["back_iv"], entry_price=sq.mid,
                    take_profit_pct=tp_grid[0], stop_loss_pct=sl_grid[0], exit_at=exit_at,
                    exit_slippage=max(sq.width, 0.0) / 2, fees_usd=4 * self.fee_per_contract,
                    quantity=1, optimize_exits=True, tp_grid=tp_grid, sl_grid=sl_grid)
            except ValueError:
                res = None
            if len(self._model_cache) > 500:
                self._model_cache.clear()
            self._model_cache[key] = res
            return res
        return evaluate

    def hold_outlook(self, pos: Position, sq: SpreadQuote, spot: float, now: datetime,
                     vol_ratio: float = 1.0) -> Optional[Dict]:
        """Model outlook if the position is held to its forced exit (no TP/SL): expected change in value,
        chance it ends in profit, chance it ends above today's value. An estimate, not a prediction."""
        ps = pos.params_snapshot or {}
        exit_t = parse_hhmm(ps["exit_time"]) if ps.get("exit_time") else self.exit_time
        exit_at = datetime.combine(pos.spread.front_expiry, exit_t)
        f_iv = self.leg_iv(sq.short_quote, spot, now)
        b_iv = self.leg_iv(sq.long_quote, spot, now)
        if not f_iv or not b_iv or exit_at <= now:
            return None
        try:
            V, move, _ = CalendarModel(paths=1500, vol_ratio=vol_ratio).value_paths(
                right=pos.spread.right, strike=pos.spread.strike, spot=spot, now=now,
                front_expiry=pos.spread.front_expiry, back_expiry=pos.spread.back_expiry,
                front_iv=f_iv, back_iv=b_iv, exit_at=exit_at)
        except ValueError:
            return None
        q, mark, slip = pos.remaining_qty, sq.mid, max(sq.width, 0.0) / 2
        v_end = V[-1]
        exit_fees = 2 * self.fee_per_contract * q
        final_pnl = (v_end - slip - pos.entry_price) * 100 * q - pos.entry_fees - exit_fees
        return {"ev_hold_usd": round(float((v_end.mean() - mark) * 100 * q), 2),
                "p_profit_at_exit": round(float((final_pnl > 0).mean()), 4),
                "p_better": round(float((v_end > mark).mean()), 4),
                "expected_move": round(float(move), 2), "minutes_left": round((exit_at - now).total_seconds() / 60, 1),
                "vol_ratio": round(vol_ratio, 3)}

    def evaluate_exit_hard(self, pos: Position, snap: Optional[ChainSnapshot], now: datetime,
                           hard_stop_pct: float) -> ExitDecision:
        """Mandatory protections only (AI mode): forced time exit and the Safety hard stop-loss.
        Everything else is the decision engine's call."""
        ps = pos.params_snapshot or {}
        exit_t = parse_hhmm(ps["exit_time"]) if ps.get("exit_time") else self.exit_time
        time_exit = now >= datetime.combine(pos.spread.front_expiry, exit_t)
        sq = None
        if snap is not None and not validate_spread_quotes(pos.spread, snap, now, self.max_stale_s):
            sq = pos.spread.quote(snap)
        if sq is None:
            return ExitDecision(exit=time_exit, reason="TIME_EXIT" if time_exit else "NO_VALID_MARK", urgent=time_exit)
        mark = sq.mid
        pnl_pct = (mark - pos.entry_price) / pos.entry_price
        base = dict(mark=mark, pnl_pct=pnl_pct, quote=sq)
        if time_exit:
            return ExitDecision(True, "TIME_EXIT", urgent=True, **base)
        if pnl_pct <= -hard_stop_pct:
            return ExitDecision(True, "HARD_STOP_LOSS", urgent=True, **base)
        return ExitDecision(False, "HOLD", **base)

    # ------------------------------------------------------------ exit
    @staticmethod
    def take_profit_level(entry: float, qty: int, entry_fees: float, params: Dict) -> float:
        """Spread value that triggers TAKE_PROFIT: +take_profit_pct on the debit, or the value at
        which unrealized P&L (after entry fees) reaches take_profit_usd, whichever is LOWER."""
        level = entry * (1 + params.get("take_profit_pct", 0.0))
        usd = params.get("take_profit_usd") or 0.0
        if usd > 0 and qty > 0:
            level = min(level, entry + (usd + entry_fees) / (100.0 * qty))
        return round(level, 2)

    def evaluate_exit(self, pos: Position, snap: Optional[ChainSnapshot], now: datetime) -> ExitDecision:
        """Uses the rules the position was OPENED with (params_snapshot), so an AI
        or manual parameter change never alters an open trade."""
        spread = pos.spread
        ps = pos.params_snapshot or {}
        tp_params = {"take_profit_pct": ps.get("take_profit_pct", self.p.take_profit_pct),
                     "take_profit_usd": ps.get("take_profit_usd", self.p.take_profit_usd)}
        sl = ps.get("stop_loss_pct", self.p.stop_loss_pct)
        max_dist = ps.get("max_strike_distance_pct", self.p.max_strike_distance_pct)
        exit_t = parse_hhmm(ps["exit_time"]) if ps.get("exit_time") else self.exit_time
        deadline = datetime.combine(spread.front_expiry, exit_t)
        time_exit = now >= deadline

        sq = None
        if snap is not None and not validate_spread_quotes(spread, snap, now, self.max_stale_s):
            sq = spread.quote(snap)
        if sq is None:
            return ExitDecision(exit=time_exit, reason="TIME_EXIT" if time_exit else "NO_VALID_MARK",
                                urgent=time_exit)
        mark = sq.mid
        pnl_pct = (mark - pos.entry_price) / pos.entry_price
        base = dict(mark=mark, pnl_pct=pnl_pct, quote=sq)
        if time_exit:
            return ExitDecision(True, "TIME_EXIT", urgent=True, **base)
        if pnl_pct <= -sl:
            return ExitDecision(True, "STOP_LOSS", urgent=True, **base)
        if max_dist is not None:
            dist = abs(spread.strike - snap.underlying_price) / snap.underlying_price
            if dist > max_dist:
                return ExitDecision(True, "STRIKE_BREACH", urgent=True, **base)
        if mark >= self.take_profit_level(pos.entry_price, pos.remaining_qty, pos.entry_fees, tp_params):
            return ExitDecision(True, "TAKE_PROFIT", urgent=False, **base)
        return ExitDecision(False, "HOLD", **base)

    def exit_limit_price(self, sq: SpreadQuote, attempt: int, urgent: bool) -> float:
        """SELL limit. Take-profit exits work the order from mid; urgent
        exits (SL / time / emergency) concede faster and cross the spread
        (natural credit) on the final attempt."""
        off = self.p.exit_limit_offset
        if urgent:
            price = sq.natural_credit if attempt >= 2 else sq.mid - off * (attempt + 1)
        else:
            price = sq.mid - off * attempt
        price = round_to_tick(price, mode="down")
        return round(max(price, sq.natural_credit), 2)
