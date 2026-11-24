"""
User settings saved from the app's Settings page (backend/config/user_settings.json, git-ignored).

Only a short whitelist of plain-language settings can be changed, each with a safe range.
They are merged on top of default_config.yaml when a session starts. Everything else
(models, safety internals, learning) stays automatic.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict

from .config import PROJECT_ROOT

PATH = PROJECT_ROOT / "config" / "user_settings.json"

# key -> (section, field, min, max, type)
ALLOWED = {
    "risk_per_trade_pct": ("strategy", "ai_risk_per_trade_pct", 0.01, 0.10, float),
    "max_trades_per_day": ("strategy", "ai_max_trades_per_day", 1, 5, int),
    "max_daily_loss_usd": ("risk", "max_daily_loss_usd", 100, 10_000, float),
    "max_risk_per_trade_usd": ("risk", "max_debit_usd_per_trade", 500, 10_000, float),
}


def enabled() -> bool:
    return os.getenv("SPXBOT_NO_USER_SETTINGS", "") == ""


def load() -> Dict:
    if not enabled() or not PATH.exists():
        return {}
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if k in ALLOWED}


def as_overrides(values: Dict) -> Dict:
    out: Dict = {}
    for k, v in values.items():
        section, field, *_ = ALLOWED[k]
        out.setdefault(section, {})[field] = v
    return out


def save(changes: Dict) -> Dict:
    """Validate and store; returns the full saved settings. Raises ValueError for bad input."""
    current = load()
    for k, v in (changes or {}).items():
        if k not in ALLOWED:
            raise ValueError(f"unknown setting: {k}")
        _, _, lo, hi, typ = ALLOWED[k]
        try:
            v = typ(v)
        except (TypeError, ValueError):
            raise ValueError(f"{k}: not a number")
        if not (lo <= v <= hi):
            raise ValueError(f"{k} must be between {lo} and {hi}")
        current[k] = v
    PATH.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current
