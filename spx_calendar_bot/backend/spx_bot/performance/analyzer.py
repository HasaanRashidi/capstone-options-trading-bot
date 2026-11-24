"""
Output & Performance Module interface + default implementation
(owners: Natnael + Sandra -- replace DefaultPerformanceAnalyzer with the team's
version by implementing PerformanceAnalyzer; nothing else changes).

Inputs  : closed-trade records (TRADE_RECORD_FIELDS), open positions with their
          current marks, the equity curve.
Outputs : a metrics dict shown on the dashboard and written to session_summary.json.

Definitions used
----------------
realized P&L      sum of closed-trade P&L after fees
unrealized P&L    open positions marked at the spread mid, after entry fees
win rate          winning trades / closed trades (P&L > 0)
profit factor     gross profit / |gross loss|
expectancy        average P&L per closed trade
max drawdown      largest peak-to-trough fall of the equity curve (realized +
                  unrealized, in $ and as % of account capital)
Sharpe (daily)    mean / stdev of daily P&L returns on account capital x sqrt(252);
                  needs >= 5 trading days, otherwise null
Sharpe (per trade) mean / stdev of per-trade return-on-risk (not annualized);
                  a rough indicator for short demos with few trades
"""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from typing import Dict, Iterable, List, Optional


MIN_DAYS_FOR_SHARPE = 5


class PerformanceAnalyzer(ABC):
    @abstractmethod
    def compute(self, trades: List[Dict], open_positions: Iterable, equity_curve: List[float]) -> Dict:
        """Return a metrics dict (see DefaultPerformanceAnalyzer for keys)."""


def _stdev(xs: List[float]) -> Optional[float]:
    if len(xs) < 2:
        return None
    mu = sum(xs) / len(xs)
    return math.sqrt(sum((x - mu) ** 2 for x in xs) / (len(xs) - 1))


class DefaultPerformanceAnalyzer(PerformanceAnalyzer):
    def __init__(self, account_capital: float = 25_000.0):
        self.capital = account_capital

    def compute(self, trades: List[Dict], open_positions: Iterable, equity_curve: List[float]) -> Dict:
        pnls = [float(t["pnl_usd"]) for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        realized = sum(pnls)
        opens = list(open_positions)
        unrealized = sum(p.unrealized_pnl() for p in opens)

        # drawdown on the equity curve (plus the current point)
        curve = list(equity_curve) + [realized + unrealized]
        peak, mdd = 0.0, 0.0
        for e in curve:
            peak = max(peak, e)
            mdd = min(mdd, e - peak)

        by_day: Dict[str, float] = {}
        for t in trades:
            by_day[t["trade_date"]] = by_day.get(t["trade_date"], 0.0) + float(t["pnl_usd"])
        daily = [v / self.capital for v in by_day.values()]
        sd = _stdev(daily)
        # fewer than MIN_DAYS_FOR_SHARPE daily returns give a meaningless (often huge) number
        sharpe_daily = (round(sum(daily) / len(daily) / sd * math.sqrt(252), 2)
                        if sd and len(daily) >= MIN_DAYS_FOR_SHARPE else None)

        rors = [float(t["return_on_risk"]) for t in trades if t.get("return_on_risk") not in ("", None)]
        sd_t = _stdev(rors)
        sharpe_trade = round(sum(rors) / len(rors) / sd_t, 3) if sd_t else None

        gross_win, gross_loss = sum(wins), -sum(losses)
        return {
            "realized_pnl": round(realized, 2),
            "unrealized_pnl": round(unrealized, 2),
            "total_pnl": round(realized + unrealized, 2),
            "trades": len(pnls),
            "open_positions": len(opens),
            "wins": len(wins), "losses": len(losses),
            "win_rate": round(len(wins) / len(pnls), 3) if pnls else None,
            "avg_win": round(gross_win / len(wins), 2) if wins else None,
            "avg_loss": round(-gross_loss / len(losses), 2) if losses else None,
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
            "expectancy": round(realized / len(pnls), 2) if pnls else None,
            "max_drawdown_usd": round(mdd, 2),
            "max_drawdown_pct": round(mdd / self.capital * 100, 2),
            "sharpe_daily": sharpe_daily,
            "sharpe_per_trade": sharpe_trade,
            "trading_days": len(by_day),
            "account_capital": self.capital,
        }
