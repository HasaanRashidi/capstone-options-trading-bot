"""Post-trade analysis: why did this calendar make or lose money? (full-revaluation attribution)"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, Optional

from spx_bot.core.models import Position

from .greeks import attribute_pnl, explain_attribution


def analyze_trade(pos: Position) -> Optional[Dict]:
    """Needs the market at entry (entry_features) and at the close (exit_features); None otherwise."""
    f, x = pos.entry_features or {}, pos.exit_features or {}
    need = (f.get("spot"), f.get("front_iv"), f.get("back_iv"), x.get("spot"), x.get("front_iv"), x.get("back_iv"))
    if any(v is None for v in need) or pos.exit_time is None or pos.closed_qty == 0:
        return None
    mid0 = f.get("debit_mid") or pos.entry_price
    mid1 = x.get("mid") if x.get("mid") is not None else pos.exit_price
    t1 = x.get("time")
    t1 = t1 if isinstance(t1, datetime) else (datetime.fromisoformat(str(t1)) if t1 else pos.exit_time)
    pnl = pos.realized_pnl()
    att = attribute_pnl(right=pos.spread.right, strike=pos.spread.strike, front_expiry=pos.spread.front_expiry,
                        back_expiry=pos.spread.back_expiry, quantity=pos.closed_qty, t0=pos.entry_time,
                        s0=f["spot"], f_iv0=f["front_iv"], b_iv0=f["back_iv"], mid0=mid0, t1=t1, s1=x["spot"],
                        f_iv1=x["front_iv"], b_iv1=x["back_iv"], mid1=mid1, realized_pnl=pnl)
    em = (pos.decision or {}).get("details", {}).get("market", {}).get("expected_move") or f.get("expected_move")
    why = explain_attribution(att, pnl, f["spot"], x["spot"], em, f["front_iv"], x["front_iv"],
                              f["back_iv"], x["back_iv"])
    return {"pnl": round(pnl, 2), "attribution": att, **why,
            "summary": f"{'Won' if pnl > 0 else 'Lost'} ${abs(pnl):,.0f}: mainly {why['explanation']}"}
