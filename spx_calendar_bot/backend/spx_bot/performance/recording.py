"""
TradeRecorder -- everything the bot does is written to disk (CR-11, PR1
"maintain sufficient logs to reconstruct its decisions and trades") and kept
in memory for the API / React frontend.

Files in backend/output/<run_id>/ :
    trades.csv               closed trades  -> Output & Performance Module
    ai_training_dataset.csv  params + entry features + outcome per trade -> AI Optimization Module
    orders.csv               every order and its outcome
    equity_curve.csv         P&L (realized / unrealized) once a minute
    marks.csv                value of each open calendar once a minute
    events.jsonl             lifecycle / safety events
    decisions.jsonl          every entry evaluation with reasons
    ai_suggestions.jsonl     every AI call: market context, proposal, safety verdict
    safety_checks.jsonl      every pre-trade check and parameter validation
    commands_log.jsonl       manual commands received
    session_params.json      parameters currently in force
    session_summary.json     run summary + performance metrics
    run.log                  human-readable log (same as the console)
"""
from __future__ import annotations

import csv
import json
import logging
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Deque, Dict, List, Optional

from spx_bot.core.config import StrategyParams
from spx_bot.core.models import TRADE_RECORD_FIELDS, ComboOrder, Position
from spx_bot.execution.strategy import FEATURE_NAMES

log = logging.getLogger("spx_bot")

ORDER_FIELDS = ["sim_time", "stage", "client_tag", "order_id", "spread_key", "action",
                "quantity", "limit_price", "status", "filled_qty", "avg_fill_price",
                "fees", "attempt", "reason", "note"]
MARK_FIELDS = ["sim_time", "position_id", "spot", "mark", "pnl_pct", "note"]
EQUITY_FIELDS = ["sim_time", "spot", "realized_pnl", "unrealized_pnl", "equity", "open_positions"]
PARAM_FIELDS = [f"p_{k}" for k in StrategyParams().to_dict()]
FEATURE_FIELDS = [f"f_{k}" for k in FEATURE_NAMES]
AI_FIELDS = (["trade_id", "data_source", "trade_date", "side", "entry_time", "exit_time",
              "params_source", "params_version"] + PARAM_FIELDS + FEATURE_FIELDS +
             ["entry_price", "exit_price", "exit_reason", "holding_minutes",
              "pnl_usd", "return_on_risk", "win"])
MEMORY_LIMIT = 3000      # records kept in memory per log for the API


def _json_default(o):
    if isinstance(o, datetime):
        return o.isoformat(sep=" ")
    if hasattr(o, "value"):
        return o.value
    return str(o)


def to_jsonable(o):
    """Round-trip through JSON so API responses never contain datetimes/enums."""
    return json.loads(json.dumps(o, default=_json_default))


class _CsvWriter:
    def __init__(self, path: Path, fields: List[str]):
        self.fh = open(path, "w", newline="", encoding="utf-8")
        self.w = csv.DictWriter(self.fh, fieldnames=fields, extrasaction="ignore")
        self.w.writeheader()

    def write(self, row: Dict) -> None:
        self.w.writerow(row)
        self.fh.flush()           # crash-safe: every row hits the disk immediately

    def close(self):
        self.fh.close()


class TradeRecorder:
    def __init__(self, base_dir: str, run_name: str, equity_every_s: float = 60.0):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.dir = Path(base_dir) / f"{stamp}_{run_name}"
        n = 1
        while self.dir.exists():           # never overwrite an earlier run
            n += 1
            self.dir = Path(base_dir) / f"{stamp}_{run_name}_{n}"
        self.dir.mkdir(parents=True)
        self._trades = _CsvWriter(self.dir / "trades.csv", TRADE_RECORD_FIELDS)
        self._orders = _CsvWriter(self.dir / "orders.csv", ORDER_FIELDS)
        self._equity = _CsvWriter(self.dir / "equity_curve.csv", EQUITY_FIELDS)
        self._marks = _CsvWriter(self.dir / "marks.csv", MARK_FIELDS)
        self._ai = _CsvWriter(self.dir / "ai_training_dataset.csv", AI_FIELDS)
        self._decisions = open(self.dir / "decisions.jsonl", "w", encoding="utf-8")
        self._events = open(self.dir / "events.jsonl", "w", encoding="utf-8")
        self._extra: Dict[str, object] = {}
        self._file_handler = logging.FileHandler(self.dir / "run.log", encoding="utf-8")
        self._file_handler.setFormatter(logging.Formatter("%(levelname)-8s %(message)s"))
        log.addHandler(self._file_handler)
        if log.level == logging.NOTSET:
            log.setLevel(logging.INFO)
        self.equity_every_s = equity_every_s
        self._last_equity: Optional[datetime] = None
        self._last_mark: Dict[str, datetime] = {}
        # ---- in-memory copies for the API ----
        self.trade_rows: List[Dict] = []
        self.equity_rows: List[Dict] = []
        self.order_rows: Deque[Dict] = deque(maxlen=MEMORY_LIMIT)
        self.event_rows: Deque[Dict] = deque(maxlen=MEMORY_LIMIT)
        self.mark_history: Dict[str, List[Dict]] = {}
        self.logs: Dict[str, Deque[Dict]] = {}
        self._seq = 0

    # ------------------------------------------------------------ writers
    def event(self, kind: str, message: str, ts: datetime, level: int = logging.INFO, **data) -> None:
        log.log(level, f"[{ts:%Y-%m-%d %H:%M:%S}] {kind:<20} {message}")
        self._seq += 1
        rec = {"seq": self._seq, "sim_time": ts, "kind": kind, "level": logging.getLevelName(level),
               "message": message, **data}
        self._events.write(json.dumps(rec, default=_json_default) + "\n")
        self._events.flush()
        if level >= logging.INFO:
            self.event_rows.append(to_jsonable(rec))

    def decision(self, kind: str, payload: Dict) -> None:
        self._decisions.write(json.dumps({"kind": kind, **payload}, default=_json_default) + "\n")

    def order(self, stage: str, o: ComboOrder, ts: datetime) -> None:
        row = {"sim_time": ts.isoformat(sep=" "), "stage": stage, "client_tag": o.client_tag,
               "order_id": o.order_id, "spread_key": o.spread.key, "action": o.action.value,
               "quantity": o.quantity, "limit_price": o.limit_price, "status": o.status.value,
               "filled_qty": o.filled_qty, "avg_fill_price": o.avg_fill_price, "fees": o.fees,
               "attempt": o.attempt, "reason": o.reason, "note": o.note}
        self._orders.write(row)
        self.order_rows.append(row)

    def trade(self, pos: Position) -> Dict:
        row = pos.to_trade_record()
        self._trades.write(row)
        self.trade_rows.append(row)
        ai = {k: row.get(k) for k in ("trade_id", "data_source", "trade_date", "side",
                                      "entry_time", "exit_time", "params_source",
                                      "params_version", "entry_price", "exit_price",
                                      "exit_reason", "holding_minutes", "pnl_usd",
                                      "return_on_risk")}
        ai.update({f"p_{k}": v for k, v in pos.params_snapshot.items()})
        ai.update({f"f_{k}": pos.entry_features.get(k) for k in FEATURE_NAMES})
        ai["win"] = 1 if row["pnl_usd"] > 0 else 0
        self._ai.write(ai)
        return row

    def equity(self, ts: datetime, spot: Optional[float], realized: float,
               unrealized: float, open_positions: int, force: bool = False) -> None:
        if not force and self._last_equity is not None and \
                (ts - self._last_equity).total_seconds() < self.equity_every_s:
            return
        self._last_equity = ts
        row = {"sim_time": ts.isoformat(sep=" "), "spot": spot,
               "realized_pnl": round(realized, 2), "unrealized_pnl": round(unrealized, 2),
               "equity": round(realized + unrealized, 2), "open_positions": open_positions}
        self._equity.write(row)
        self.equity_rows.append(row)

    def mark(self, ts: datetime, position_id: str, spot: Optional[float], mark: float,
             pnl_pct: Optional[float], note: str = "", force: bool = False) -> None:
        """Mark-to-market of one open calendar (at most once a minute unless forced)."""
        last = self._last_mark.get(position_id)
        if not force and last is not None and (ts - last).total_seconds() < 60:
            return
        self._last_mark[position_id] = ts
        row = {"sim_time": ts.isoformat(sep=" "), "position_id": position_id, "spot": spot,
               "mark": round(mark, 4), "pnl_pct": round(pnl_pct, 5) if pnl_pct is not None else "", "note": note}
        self._marks.write(row)
        self.mark_history.setdefault(position_id, []).append(row)

    def jsonl(self, name: str, payload: Dict) -> None:
        """Append one record to <run>/<name> and to the in-memory log of that name."""
        fh = self._extra.get(name)
        if fh is None:
            fh = self._extra[name] = open(self.dir / name, "a", encoding="utf-8")
        fh.write(json.dumps(payload, default=_json_default) + "\n")
        fh.flush()
        self.logs.setdefault(name, deque(maxlen=MEMORY_LIMIT)).append(to_jsonable(payload))

    def write_json(self, name: str, payload: Dict) -> Path:
        path = self.dir / name
        path.write_text(json.dumps(payload, indent=2, default=_json_default), encoding="utf-8")
        return path

    def write_summary(self, summary: Dict) -> Path:
        return self.write_json("session_summary.json", summary)

    def close(self) -> None:
        for w in (self._trades, self._orders, self._equity, self._ai, self._marks):
            w.close()
        self._decisions.close()
        self._events.close()
        for fh in self._extra.values():
            fh.close()
        log.removeHandler(self._file_handler)
        self._file_handler.close()
