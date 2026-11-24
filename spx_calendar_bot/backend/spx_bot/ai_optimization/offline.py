"""
Interface to the AI Optimization Module (Jayden + Noah).

This addresses the PR1 peer-review comment that the project "missed the main
objective: training an AI algorithm to fine-tune the trading strategy".
The Trading & Execution Module is built so the AI can close the loop:

    1. Execution module trades with parameters P and writes
       ai_training_dataset.csv (parameters + market features + outcome per trade).
    2. AI module trains on that data and writes a recommendation file:
           {
             "version": "rf-2026-11-20",
             "model": "RandomForest",
             "generated_at": "2026-11-20T08:00:00",
             "params": {"take_profit_pct": 0.30, "stop_loss_pct": 0.25,
                        "entry_time": "10:30", "strike_offset_points": 20,
                        "front_dte": 0, "back_dte": 1}
           }
    3. AIRecommendationProvider loads the file at the start of each session,
       CLIPS every value to config `param_bounds` (PR2 "programmatic clipping
       of AI output" guardrail), validates the result and falls back to the
       baseline parameters if anything is wrong. Parameters never change in
       the middle of a session or of an open trade.

Only strategy parameters can be changed by the AI. Risk limits, the paper-only
guard and the kill switch are not reachable from here.
"""
from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from datetime import date
from pathlib import Path
from typing import Dict, List, Tuple

from spx_bot.core.config import ConfigError, StrategyParams, _coerce_time_str

log = logging.getLogger("spx_bot")

# Parameters the AI is allowed to change.
AI_TUNABLE = {
    "take_profit_pct", "stop_loss_pct", "entry_time", "strike_offset_points",
    "front_dte", "back_dte", "exit_time", "entry_window_minutes", "mode",
    "min_iv_ratio", "max_strike_distance_pct", "quantity",
}


INTEGER_PARAMS = {"front_dte", "back_dte", "quantity", "entry_window_minutes"}


class ParameterProvider(ABC):
    @abstractmethod
    def get_params(self, trading_day: date) -> Tuple[StrategyParams, Dict]:
        """Return (params, meta). meta has at least 'source' and 'version'."""


class StaticParameterProvider(ParameterProvider):
    """Fixed parameters from the YAML config (the rule-based baseline)."""

    def __init__(self, params: StrategyParams, version: str = "baseline"):
        params.validate()
        self.params = params
        self.version = version

    def get_params(self, trading_day: date) -> Tuple[StrategyParams, Dict]:
        return self.params, {"source": "static_config", "version": self.version}


def clip_to_bounds(updates: Dict, bounds: Dict) -> Tuple[Dict, List[str]]:
    """Clip each value to [lo, hi] from param_bounds. Times compare as HH:MM strings."""
    out, notes = {}, []
    for k, v in updates.items():
        if k in ("entry_time", "exit_time"):
            v = _coerce_time_str(v)
        b = bounds.get(k)
        if b is None or v is None:
            out[k] = v
            continue
        lo, hi = b
        if k in ("entry_time", "exit_time"):
            lo, hi, v = str(lo), str(hi), str(v)
        clipped = min(max(v, lo), hi)
        if k in INTEGER_PARAMS:
            clipped = int(round(clipped))
        if clipped != v:
            notes.append(f"{k}: {v} clipped to {clipped}")
        out[k] = clipped
    return out, notes


class AIRecommendationProvider(ParameterProvider):
    def __init__(self, baseline: StrategyParams, path: str, bounds: Dict):
        self.baseline = baseline
        self.path = Path(path)
        self.bounds = bounds or {}
        self.last_notes: List[str] = []

    def get_params(self, trading_day: date) -> Tuple[StrategyParams, Dict]:
        self.last_notes = []
        fallback = (self.baseline, {"source": "static_config", "version": "baseline (AI fallback)"})
        if not self.path.exists():
            self.last_notes.append(f"AI file {self.path} not found -> baseline parameters")
            log.warning(self.last_notes[-1])
            return fallback
        try:
            rec = json.loads(self.path.read_text(encoding="utf-8"))
            raw = dict(rec.get("params") or {})
            rejected = sorted(set(raw) - AI_TUNABLE)
            if rejected:
                self.last_notes.append(f"ignored non-tunable keys from AI: {rejected}")
                for k in rejected:
                    raw.pop(k)
            clipped, notes = clip_to_bounds(raw, self.bounds)
            self.last_notes.extend(notes)
            params = self.baseline.with_updates(**clipped)
        except (ValueError, TypeError, ConfigError, json.JSONDecodeError) as exc:
            self.last_notes.append(f"invalid AI recommendation ({exc}) -> baseline parameters")
            log.warning(self.last_notes[-1])
            return fallback
        for n in self.last_notes:
            log.warning("AI guardrail: %s", n)
        return params, {"source": "ai_recommendation",
                        "version": str(rec.get("version", "unversioned")),
                        "model": rec.get("model", ""), "guardrail_notes": self.last_notes}
