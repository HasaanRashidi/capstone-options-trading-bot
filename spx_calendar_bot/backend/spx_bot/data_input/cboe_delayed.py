"""
DELAYED REAL market data from Cboe's public delayed-quotes feed (no account / API key).

    https://cdn.cboe.com/api/global/delayed_quotes/options/_SPX.json

* Real SPX index level and real SPXW option quotes (bid, ask, IV, delta) published
  by Cboe, the exchange that lists SPX options, delayed ~15 minutes.
* Every quote is tagged DataSource.DELAYED_REAL.
* Temporary stand-in until the team's IBKR real-time feed is available. Intended
  for personal, non-commercial testing; check Cboe's terms of use before any
  other use, and keep the refresh interval polite (default: at most one
  download per 60 s, ~2 MB gzip each).

Timing model
------------
The quotes describe the market ~15 minutes ago, so the bot runs on a clock
shifted back by the same delay (clock.MarketClock(delay_minutes=15)). A 10:00
entry rule therefore fires on the 10:00 quotes (seen at ~10:15 real time), and
the staleness check measures how old the downloaded file is.
"""
from __future__ import annotations

import gzip
import json
import time as _time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from spx_bot.core.clock import Clock, utc_to_eastern
from spx_bot.core.models import ChainSnapshot, DataSource, OptionContract, OptionQuote, Right
from spx_bot.data_input.base import DataUnavailableError, MarketDataProvider

CBOE_SPX_URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/_SPX.json"
USER_AGENT = "Mozilla/5.0 (paper-trading research bot)"


def parse_occ_symbol(sym: str) -> Optional[Tuple[str, date, Right, float]]:
    """'SPXW261120C07175000' -> ('SPXW', 2026-11-20, CALL, 7175.0)."""
    try:
        root, tail = sym[:-15], sym[-15:]
        exp = date(2000 + int(tail[0:2]), int(tail[2:4]), int(tail[4:6]))
        right = Right(tail[6])
        strike = int(tail[7:]) / 1000.0
        return root, exp, right, strike
    except (ValueError, IndexError):
        return None


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None   # NaN -> None


class CboeDelayedProvider(MarketDataProvider):
    source = DataSource.DELAYED_REAL

    def __init__(self, clock: Clock, delay_minutes: float = 15.0, refresh_s: float = 60.0,
                 trading_class: str = "SPXW", url: str = CBOE_SPX_URL, timeout_s: float = 20.0,
                 fetcher=None):
        self.clock = clock
        self.delay = timedelta(minutes=delay_minutes)
        self.refresh_s = max(15.0, refresh_s)     # never hammer the CDN
        self.trading_class = trading_class
        self.url = url
        self.timeout_s = timeout_s
        self._fetcher = fetcher or self._http_get   # injectable for tests
        self._connected = False
        self._fetched_at: Optional[float] = None    # monotonic seconds
        self._quotes: Dict[str, OptionQuote] = {}
        self._spot: Optional[float] = None
        self._as_of: Optional[datetime] = None      # market time the quotes describe (ET)
        self.file_timestamp_et: Optional[datetime] = None
        self.downloads = 0

    # ------------------------------------------------------------ transport
    def _http_get(self) -> bytes:
        req = urllib.request.Request(self.url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ConnectionError(
                    f"Cboe refused the request (HTTP {exc.code}). Cboe is currently blocking automated access to "
                    f"its delayed-quotes feed. Use a recorded CSV or the simulator until IBKR access is available.") from exc
            raise ConnectionError(f"Cboe delayed feed error: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ConnectionError(f"Cboe delayed feed unreachable: {exc}") from exc

    def _refresh(self, force: bool = False) -> None:
        if not force and self._fetched_at is not None and \
                _time.monotonic() - self._fetched_at < self.refresh_s:
            return
        raw = self._fetcher()
        try:
            doc = json.loads(raw)
            data = doc["data"]
            file_ts_utc = datetime.strptime(doc["timestamp"], "%Y-%m-%d %H:%M:%S")
        except (ValueError, KeyError, TypeError) as exc:
            raise DataUnavailableError(f"unexpected Cboe feed format: {exc}") from exc
        self.file_timestamp_et = utc_to_eastern(file_ts_utc)
        as_of = self.file_timestamp_et - self.delay
        quotes: Dict[str, OptionQuote] = {}
        for o in data.get("options", []):
            parsed = parse_occ_symbol(o.get("option", ""))
            if parsed is None or parsed[0] != self.trading_class:
                continue
            _, exp, right, strike = parsed
            bid, ask = _num(o.get("bid")), _num(o.get("ask"))
            if ask is not None and ask <= 0:     # no offer -> treat as missing quote
                bid, ask = None, None
            iv = _num(o.get("iv"))
            c = OptionContract(exp, strike, right, trading_class=self.trading_class)
            quotes[c.key] = OptionQuote(c, bid, ask, as_of, self.source,
                                        iv=iv if iv and iv > 0 else None,
                                        delta=_num(o.get("delta")),
                                        last=_num(o.get("last_trade_price")))
        spot = _num(data.get("current_price"))
        if not spot or not quotes:
            raise DataUnavailableError("Cboe feed returned no SPX price or no SPXW quotes")
        self._quotes, self._spot, self._as_of = quotes, spot, as_of
        self._fetched_at = _time.monotonic()
        self.downloads += 1

    # ------------------------------------------------------------ MarketDataProvider
    def connect(self) -> None:
        self._refresh(force=True)
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def heartbeat(self) -> float:
        """Latency of a lightweight HEAD request (ms)."""
        if not self._connected:
            raise ConnectionError("not connected")
        req = urllib.request.Request(self.url, method="HEAD", headers={"User-Agent": USER_AGENT})
        t0 = _time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s):
                pass
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self._connected = False
            raise ConnectionError(f"Cboe heartbeat failed: {exc}") from exc
        return (_time.perf_counter() - t0) * 1000.0

    def get_underlying_price(self) -> Tuple[float, datetime]:
        self._refresh()
        return self._spot, self._as_of

    def get_expiries(self) -> List[date]:
        self._refresh()
        return sorted({q.contract.expiry for q in self._quotes.values()})

    def get_chain_snapshot(self, expiries: Sequence[date], strikes: Optional[Iterable[float]] = None,
                           width_points: float = 60.0,
                           rights: Sequence[Right] = (Right.CALL, Right.PUT)) -> ChainSnapshot:
        if not self._connected:
            raise ConnectionError("not connected")
        self._refresh()
        extra = {float(k) for k in (strikes or [])}
        wanted, wanted_r = set(expiries), set(rights)
        snap = ChainSnapshot(timestamp=self._as_of, underlying_price=self._spot, source=self.source)
        for q in self._quotes.values():
            c = q.contract
            if c.expiry in wanted and c.right in wanted_r and \
                    (abs(c.strike - self._spot) <= width_points or c.strike in extra):
                snap.add(q)
        return snap
