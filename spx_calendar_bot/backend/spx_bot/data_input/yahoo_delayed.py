"""
DELAYED REAL market data from Yahoo Finance (via the `yfinance` package).

Temporary source until the team's IBKR access is ready. No account needed.
Every quote is tagged DataSource.DELAYED_REAL.

What Yahoo provides (checked 2026-11-19)
---------------------------------------
* ^SPX option chains with SPX (AM-settled monthly) and SPXW (PM-settled daily)
  contracts, ~50 expiries, bid / ask / last / implied volatility.
* Option quotes are delayed (~15 minutes) and carry NO quote timestamp, so each
  snapshot is stamped with the download time minus `delay_minutes`; the bot's
  clock runs the same amount behind (core.clock.MarketClock).

Limitations (state them in the demo)
------------------------------------
* Unofficial source: may change, rate-limit or break without notice.
* Coverage is patchy: Yahoo often lists only some strikes near SPX. The bot
  only trades strikes listed in BOTH expiries with a real bid/ask, otherwise
  it skips (never guesses).
* Outside market hours bid/ask are 0 -> treated as missing quotes.
* Yahoo's IV is unreliable (often ~0); IV and delta are recomputed here from
  the mid price with Black-Scholes when needed.
* Personal / educational use only (Yahoo terms); requests are kept to at most
  one download per expiry per `refresh_s` seconds.
"""
from __future__ import annotations

import math
import time as _time
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from spx_bot.core.clock import Clock
from spx_bot.core.models import ChainSnapshot, DataSource, OptionContract, OptionQuote, Right
from spx_bot.core.pricing import bs_delta, implied_vol, year_fraction
from spx_bot.data_input.base import DataUnavailableError, MarketDataProvider
from spx_bot.data_input.cboe_delayed import parse_occ_symbol


class YFinanceFetcher:
    """Thin wrapper around yfinance (replaceable with a fake in tests)."""

    def __init__(self, ticker: str = "^SPX"):
        try:
            import yfinance as yf
        except ImportError as exc:
            raise ConnectionError("Yahoo Finance support needs `pip install yfinance` "
                                  "(see backend/requirements.txt)") from exc
        self._tk = yf.Ticker(ticker)

    def expiries(self) -> List[str]:
        return list(self._tk.options)

    def spot(self) -> float:
        return float(self._tk.fast_info.last_price)

    def chain(self, expiry: str) -> List[Dict]:
        ch = self._tk.option_chain(expiry)
        rows = []
        for right, df in (("C", ch.calls), ("P", ch.puts)):
            for r in df[["contractSymbol", "bid", "ask", "lastPrice", "impliedVolatility"]].itertuples(index=False):
                rows.append({"symbol": r.contractSymbol, "bid": r.bid, "ask": r.ask, "last": r.lastPrice,
                             "iv": r.impliedVolatility})
        return rows


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


class YahooDelayedProvider(MarketDataProvider):
    source = DataSource.DELAYED_REAL
    provider_name = "Yahoo Finance"

    def __init__(self, clock: Clock, delay_minutes: float = 15.0, refresh_s: float = 60.0,
                 trading_class: str = "SPXW", ticker: str = "^SPX", fetcher=None):
        self.clock = clock
        self.delay = timedelta(minutes=delay_minutes)
        self.refresh_s = max(20.0, refresh_s)      # be polite to Yahoo
        self.trading_class = trading_class
        self.ticker = ticker
        self._fetcher = fetcher
        self._connected = False
        self._spot: Optional[float] = None
        self._spot_at: Optional[float] = None
        self._chains: Dict[date, Tuple[float, datetime, Dict[str, OptionQuote]]] = {}
        self._expiries: List[date] = []
        self.downloads = 0

    # ------------------------------------------------------------ transport helpers
    def _call(self, fn, *args):
        try:
            return fn(*args)
        except ConnectionError:
            raise
        except Exception as exc:  # noqa: BLE001 - network / HTTP / parsing errors from yfinance
            raise ConnectionError(f"Yahoo Finance request failed: {type(exc).__name__}: {exc}") from exc

    def _as_of(self) -> datetime:
        """Market time the downloaded quotes describe. The bot's clock already runs
        `delay_minutes` behind real time (MarketClock), so this is simply its 'now'."""
        return self.clock.now()

    def _refresh_spot(self, force: bool = False) -> None:
        if force or self._spot_at is None or _time.monotonic() - self._spot_at >= self.refresh_s:
            spot = _num(self._call(self._fetcher.spot))
            if not spot or spot <= 0:
                raise DataUnavailableError("Yahoo returned no SPX price")
            self._spot, self._spot_at = spot, _time.monotonic()
            self.downloads += 1

    def _load_chain(self, expiry: date) -> Dict[str, OptionQuote]:
        cached = self._chains.get(expiry)
        if cached and _time.monotonic() - cached[0] < self.refresh_s:
            return cached[2]
        rows = self._call(self._fetcher.chain, expiry.isoformat())
        self.downloads += 1
        as_of, spot = self._as_of(), self._spot
        T = year_fraction(as_of, expiry)
        quotes: Dict[str, OptionQuote] = {}
        for row in rows:
            parsed = parse_occ_symbol(str(row.get("symbol", "")))
            if parsed is None or parsed[0] != self.trading_class or parsed[1] != expiry:
                continue
            _, exp, right, strike = parsed
            bid, ask = _num(row.get("bid")), _num(row.get("ask"))
            if ask is None or ask <= 0 or bid is None or bid < 0:
                bid, ask = None, None                    # no market (e.g. after hours)
            iv = _num(row.get("iv"))
            if iv is not None and iv < 0.01:             # Yahoo's placeholder IVs (~0) are unusable
                iv = None
            delta = None
            if bid is not None and spot and T > 0:
                if iv is None:
                    iv = implied_vol((bid + ask) / 2, spot, strike, T, right)
                if iv:
                    delta = round(bs_delta(spot, strike, T, iv, right), 4)
            c = OptionContract(exp, strike, right, trading_class=self.trading_class)
            quotes[c.key] = OptionQuote(c, bid, ask, as_of, self.source, iv=round(iv, 5) if iv else None,
                                        delta=delta, last=_num(row.get("last")))
        self._chains[expiry] = (_time.monotonic(), as_of, quotes)
        return quotes

    # ------------------------------------------------------------ MarketDataProvider
    def connect(self) -> None:
        if self._fetcher is None:
            self._fetcher = YFinanceFetcher(self.ticker)
        exps = self._call(self._fetcher.expiries)
        if not exps:
            raise ConnectionError("Yahoo Finance returned no SPX option expiries")
        self._expiries = sorted(date.fromisoformat(e) for e in exps)
        self._refresh_spot(force=True)
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def heartbeat(self) -> float:
        if not self._connected:
            raise ConnectionError("not connected")
        t0 = _time.perf_counter()
        self._refresh_spot()
        return (_time.perf_counter() - t0) * 1000.0 if self._spot_at else 0.0

    def get_underlying_price(self) -> Tuple[float, datetime]:
        self._refresh_spot()
        return self._spot, self._as_of()

    def get_expiries(self) -> List[date]:
        today = self.clock.now().date()
        return [e for e in self._expiries if e >= today]

    def get_chain_snapshot(self, expiries: Sequence[date], strikes: Optional[Iterable[float]] = None,
                           width_points: float = 60.0,
                           rights: Sequence[Right] = (Right.CALL, Right.PUT)) -> ChainSnapshot:
        if not self._connected:
            raise ConnectionError("not connected")
        self._refresh_spot()
        extra = {float(k) for k in (strikes or [])}
        snap_time = None
        snap = ChainSnapshot(timestamp=self._as_of(), underlying_price=round(self._spot, 2), source=self.source)
        for exp in expiries:
            if exp not in self._expiries:
                continue
            for q in self._load_chain(exp).values():
                c = q.contract
                if c.right in rights and (abs(c.strike - self._spot) <= width_points or c.strike in extra):
                    snap.add(q)
            t = self._chains[exp][1]
            snap_time = t if snap_time is None else min(snap_time, t)
        if snap_time is not None:
            snap.timestamp = snap_time                    # oldest chain download in this snapshot
        return snap
