"""Safety validation of parameter changes proposed by the AI engine or the operator."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional


AI_TUNABLE_PARAMS = {
    "take_profit_pct", "take_profit_usd", "stop_loss_pct", "entry_time", "strike_offset_points",
    "front_dte", "back_dte", "exit_time", "entry_window_minutes", "mode",
    "min_iv_ratio", "max_strike_distance_pct", "quantity", "max_entries_per_day_per_side",
    "use_model", "min_pop", "min_ev_usd", "optimize_exits", "model_vol_ratio",
    "decision_mode", "ai_risk_per_trade_pct", "ai_max_trades_per_day",
}
# Settings only the human operator may change (an AI engine may never switch modes or raise its own risk).
OPERATOR_ONLY_PARAMS = {"decision_mode", "ai_risk_per_trade_pct", "ai_max_trades_per_day", "use_model"}
# Largest change allowed in ONE update (prevents an AI bug from swinging the strategy).
MAX_STEP = {"take_profit_pct": 0.15, "stop_loss_pct": 0.15, "strike_offset_points": 30,
            "entry_time": 120, "front_dte": 1, "back_dte": 2, "quantity": 1}
INTEGER_PARAMS = {"front_dte", "back_dte", "quantity", "entry_window_minutes", "max_entries_per_day_per_side",
                  "ai_max_trades_per_day"}


@dataclass
class ParamValidation:
    source: str
    proposed: Dict
    approved: bool = False
    applied: Dict = field(default_factory=dict)
    rejected: Dict = field(default_factory=dict)
    checks: List[Dict] = field(default_factory=list)   # {"param","check","status":PASS|CLIPPED|FAIL,"detail"}
    new_params: Optional[object] = None

    def to_dict(self) -> Dict:
        return {"source": self.source, "proposed": self.proposed, "approved": self.approved,
                "applied": self.applied, "rejected": self.rejected, "checks": self.checks}


def _to_min(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


class ParameterSafetyValidator:
    """Safety gate for parameter changes from the AI engine or the operator.
    Rules: only tunable keys; values within param_bounds (clipped); at most
    MAX_STEP change per update; entry time not in the past; the merged
    parameter set must be internally consistent; limited updates per session.
    Changes never touch open positions (they keep their own rules)."""

    def __init__(self, bounds: Dict, max_updates_per_session: int = 20):
        self.bounds = bounds or {}
        self.max_updates = max_updates_per_session
        self.updates_this_session = 0

    def new_session(self) -> None:
        self.updates_this_session = 0

    def validate(self, current, proposed: Dict, source: str, now: Optional[datetime] = None) -> ParamValidation:
        from spx_bot.core.config import ConfigError, _coerce_time_str
        res = ParamValidation(source=source, proposed=dict(proposed))

        def chk(param, check, status, detail):
            res.checks.append({"param": param, "check": check, "status": status, "detail": detail})

        if not proposed:
            chk("-", "has_changes", "PASS", "nothing to change")
            res.approved, res.new_params = True, current
            return res
        if self.updates_this_session >= self.max_updates:
            chk("-", "update_rate_limit", "FAIL", f"{self.max_updates} updates already this session")
            res.rejected = dict(proposed)
            return res

        cur = current.to_dict()
        accepted: Dict = {}
        for k, v in proposed.items():
            if k not in AI_TUNABLE_PARAMS:
                chk(k, "tunable_parameter", "FAIL", "safety/risk settings cannot be changed here")
                res.rejected[k] = v
                continue
            if k in OPERATOR_ONLY_PARAMS and not str(source).upper().startswith("MANUAL"):
                chk(k, "operator_only", "FAIL", "only the operator can change this setting")
                res.rejected[k] = v
                continue
            if k == "decision_mode":
                if v not in ("ai", "rules"):
                    chk(k, "valid_value", "FAIL", f"invalid decision mode {v!r}")
                    res.rejected[k] = v
                    continue
                chk(k, "valid_value", "PASS", "AI decides trades" if v == "ai" else "fixed rules")
                accepted[k] = v
                continue
            if k in ("entry_time", "exit_time"):
                v = _coerce_time_str(v)
                try:
                    _to_min(str(v))
                except (ValueError, TypeError):
                    chk(k, "valid_value", "FAIL", f"invalid time {v!r}")
                    res.rejected[k] = v
                    continue
            elif k in ("use_model", "optimize_exits"):
                if not isinstance(v, bool):
                    chk(k, "valid_value", "FAIL", f"must be true/false, got {v!r}")
                    res.rejected[k] = v
                    continue
                chk(k, "valid_value", "PASS", f"model filter {'on' if v else 'off'}")
                accepted[k] = v
                continue
            elif k == "mode":
                if v not in ("call", "put", "both"):
                    chk(k, "valid_value", "FAIL", f"invalid mode {v!r}")
                    res.rejected[k] = v
                    continue
            else:
                try:
                    v = float(v) if v is not None else None
                except (TypeError, ValueError):
                    chk(k, "valid_value", "FAIL", f"not a number: {v!r}")
                    res.rejected[k] = v
                    continue
            orig = v
            # bounds
            b = self.bounds.get(k)
            if b is not None and v is not None:
                lo, hi = b
                if k in ("entry_time", "exit_time"):
                    lo, hi = str(lo), str(hi)
                v = min(max(v, lo), hi)
                chk(k, "within_bounds", "CLIPPED" if v != orig else "PASS", f"{orig} -> {v} (bounds {lo}..{hi})"
                    if v != orig else f"{v} within {lo}..{hi}")
            # max step per update
            step = MAX_STEP.get(k)
            if step is not None and v is not None and cur.get(k) is not None:
                if k == "entry_time":
                    d = _to_min(v) - _to_min(cur[k])
                    if abs(d) > step:
                        m = _to_min(cur[k]) + (step if d > 0 else -step)
                        v2 = f"{m // 60:02d}:{m % 60:02d}"
                        chk(k, "max_change_per_update", "CLIPPED", f"{v} -> {v2} (max {step} min per update)")
                        v = v2
                    else:
                        chk(k, "max_change_per_update", "PASS", f"shift {d:+d} min")
                else:
                    d = v - float(cur[k])
                    if abs(d) > step + 1e-9:
                        v = float(cur[k]) + (step if d > 0 else -step)
                        chk(k, "max_change_per_update", "CLIPPED", f"-> {v:g} (max step {step})")
                    else:
                        chk(k, "max_change_per_update", "PASS", f"change {d:+g}")
            if k in INTEGER_PARAMS and v is not None:
                v = int(round(v))
            elif isinstance(v, float):
                v = round(v, 4)                      # no 0.32999999999999996 artifacts
            # entry time must not be in the past (intraday changes)
            if k == "entry_time" and now is not None and _to_min(v) < now.hour * 60 + now.minute \
                    and _to_min(v) != _to_min(cur[k]):
                chk(k, "entry_time_not_past", "FAIL", f"{v} is before the current time {now:%H:%M}")
                res.rejected[k] = v
                continue
            accepted[k] = v

        if accepted:
            try:
                new = current.with_updates(**accepted)
                chk("-", "consistent_parameter_set", "PASS", "merged parameters pass StrategyParams.validate()")
            except (ConfigError, TypeError, ValueError) as exc:
                chk("-", "consistent_parameter_set", "FAIL", str(exc))
                res.rejected.update(accepted)
                return res
            res.applied = {k: v for k, v in accepted.items() if cur.get(k) != v}
            res.new_params = new
            self.updates_this_session += 1
        else:
            res.new_params = current
        res.approved = True
        chk("-", "open_positions_unchanged", "PASS", "changes apply to NEW trades only")
        return res
