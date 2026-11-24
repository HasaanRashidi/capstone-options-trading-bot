"""Pre-trade risk checks run before every order (position limits, duplicates, size, loss limit)."""
from __future__ import annotations

from typing import Dict, List

from spx_bot.core.config import RiskLimits
from spx_bot.core.models import CalendarSpread, Position, SPX_MULTIPLIER
from spx_bot.safety.monitors import KillSwitch


class RiskManager:
    def __init__(self, limits: RiskLimits):
        self.limits = limits

    def pre_trade_checks(self, *, spread: CalendarSpread, quantity: int, limit_price: float,
                         open_positions: List[Position], day_pnl: float, kill_switch: KillSwitch,
                         paused: bool = False, manual: bool = False) -> List[Dict]:
        """Every check with its result -> shown on the dashboard and logged."""
        L, out = self.limits, []

        def chk(name, ok, detail):
            out.append({"check": name, "ok": bool(ok), "detail": detail})

        chk("kill_switch_off", not kill_switch.tripped,
            "armed" if not kill_switch.tripped else f"TRIPPED: {kill_switch.reason}")
        chk("trading_not_paused", manual or not paused,
            "manual order (allowed while paused)" if manual else ("running" if not paused else "auto-trading paused"))
        chk("quantity_limit", 1 <= quantity <= L.max_contracts_per_order,
            f"{quantity} contract(s), limit 1..{L.max_contracts_per_order}")
        chk("position_limit", len(open_positions) < L.max_open_positions,
            f"{len(open_positions)} open, limit {L.max_open_positions}")
        dup = any(p.spread.key == spread.key and p.is_open for p in open_positions)
        chk("no_duplicate_position", not dup, f"{spread.key} {'ALREADY OPEN' if dup else 'not held'}")
        price_ok = limit_price is not None and limit_price > 0
        chk("valid_limit_price", price_ok, f"limit {limit_price}")
        risk_usd = (limit_price or 0) * SPX_MULTIPLIER * quantity
        chk("max_risk_per_trade", price_ok and risk_usd <= L.max_debit_usd_per_trade,
            f"${risk_usd:,.0f} at risk, limit ${L.max_debit_usd_per_trade:,.0f}")
        chk("daily_loss_limit", day_pnl > -L.max_daily_loss_usd,
            f"day P&L ${day_pnl:,.0f}, limit -${L.max_daily_loss_usd:,.0f}")
        return out

    def pre_trade_check(self, *, spread: CalendarSpread, quantity: int, limit_price: float,
                        open_positions: List[Position], day_pnl: float,
                        kill_switch: KillSwitch) -> List[str]:
        """Returns a list of failures (empty list = approved)."""
        checks = self.pre_trade_checks(spread=spread, quantity=quantity, limit_price=limit_price,
                                       open_positions=open_positions, day_pnl=day_pnl,
                                       kill_switch=kill_switch)
        msgs = {"kill_switch_off": "kill switch active", "quantity_limit": "quantity outside limit",
                "position_limit": "max open positions reached", "no_duplicate_position": "duplicate",
                "valid_limit_price": "invalid limit price", "max_risk_per_trade": "debit above max per trade",
                "daily_loss_limit": "daily loss limit hit"}
        return [f"{msgs.get(c['check'], c['check'])}: {c['detail']}" for c in checks if not c["ok"]]


