"""
HISTORICAL data replay from a CSV file.

Use this for recorded IBKR data, purchased historical data (e.g. the
tick-level SPX option data the back-tester group is buying), or files
recorded with scripts/record_market_data.py.

Required columns: timestamp, underlying_price, expiry, strike, right, bid, ask
Optional columns: iv, delta, source
    timestamp : ISO "YYYY-MM-DD HH:MM:SS" (US/Eastern)
    expiry    : "YYYY-MM-DD"
    right     : C or P
    source    : SIMULATED | HISTORICAL | DELAYED_REAL | LIVE_IBKR.
                If the column is missing the data is labelled HISTORICAL.
                Files exported from the simulator keep the SIMULATED label,
                so synthetic data can never be mistaken for real history.

The snapshot returned at time t is the latest file timestamp <= t, with that
original timestamp kept, so the staleness check still works: set
risk.max_stale_data_s to at least the file's sampling interval.
"""
from __future__ import annotations

import bisect
import csv
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from spx_bot.core.clock import Clock
from spx_bot.core.models import ChainSnapshot, DataSource, OptionContract, OptionQuote, Right
from spx_bot.data_input.base import DataUnavailableError, MarketDataProvider

REQUIRED = {"timestamp", "underlying_price", "expiry", "strike", "right", "bid", "ask"}


def _opt_float(v) -> Optional[float]:
    return float(v) if v not in (None, "", "NA", "nan") else None


class CSVReplayProvider(MarketDataProvider):
    def __init__(self, path: str, clock: Clock):
        self.path = Path(path)
        self.clock = clock
        self._connected = False
        self._rows: Dict[datetime, List[dict]] = defaultdict(list)
        self._spot: Dict[datetime, float] = {}
        self._times: List[datetime] = []
        self.source = DataSource.HISTORICAL
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            raise FileNotFoundError(f"Historical CSV not found: {self.path}")
        sources = set()
        with open(self.path, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            missing = REQUIRED - set(reader.fieldnames or [])
            if missing:
                raise ValueError(f"CSV missing columns: {sorted(missing)}")
            for row in reader:
                ts = datetime.fromisoformat(row["timestamp"])
                self._rows[ts].append(row)
                self._spot[ts] = float(row["underlying_price"])
                if row.get("source"):
                    sources.add(row["source"].strip().upper())
        if len(sources) > 1:
            raise ValueError(f"CSV mixes data sources {sources}; split the file")
        if sources:
            self.source = DataSource(sources.pop())
        self._times = sorted(self._rows)

    def _latest_time(self, now: datetime) -> datetime:
        i = bisect.bisect_right(self._times, now) - 1
        if i < 0 or self._times[i].date() != now.date():
            raise DataUnavailableError(f"no historical data at or before {now}")
        return self._times[i]

    # ---------------------------------------------------------------- API
    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def heartbeat(self) -> float:
        if not self._connected:
            raise ConnectionError("not connected")
        return 1.0

    def get_underlying_price(self) -> Tuple[float, datetime]:
        t = self._latest_time(self.clock.now())
        return self._spot[t], t

    def get_expiries(self) -> List[date]:
        t = self._latest_time(self.clock.now())
        return sorted({date.fromisoformat(r["expiry"]) for r in self._rows[t]})

    def get_chain_snapshot(self, expiries: Sequence[date],
                           strikes: Optional[Iterable[float]] = None,
                           width_points: float = 60.0,
                           rights: Sequence[Right] = (Right.CALL, Right.PUT)) -> ChainSnapshot:
        if not self._connected:
            raise ConnectionError("not connected")
        t = self._latest_time(self.clock.now())
        spot = self._spot[t]
        wanted_exp = set(expiries)
        extra = {float(k) for k in (strikes or [])}
        wanted_rights = {r.value for r in rights}
        snap = ChainSnapshot(timestamp=t, underlying_price=spot, source=self.source)
        for row in self._rows[t]:
            exp = date.fromisoformat(row["expiry"])
            k = float(row["strike"])
            r = row["right"].strip().upper()
            if exp not in wanted_exp or r not in wanted_rights:
                continue
            if abs(k - spot) > width_points and k not in extra:
                continue
            snap.add(OptionQuote(
                contract=OptionContract(exp, k, Right(r)),
                bid=_opt_float(row["bid"]), ask=_opt_float(row["ask"]),
                timestamp=t, source=self.source,
                iv=_opt_float(row.get("iv")), delta=_opt_float(row.get("delta"))))
        return snap
