"""
SIMULATED SPX option data (temporary replacement for the IBKR feed).

!!! Every quote produced here is tagged DataSource.SIMULATED. It is synthetic
!!! data for development and demonstration only -- not real market prices.

Model
-----
* Underlying: geometric Brownian motion on a 1-minute grid for each session
  (9:30-16:00 ET), with an overnight gap. Each day draws its own realized
  volatility and drift so multi-day runs contain varied market conditions.
  Optional per scenario: mean reversion toward the open (pinned, sideways days),
  scheduled jumps (sudden drops / rallies) and an intraday implied-vol trend.
* Inside each minute: either linear interpolation (default, used by the tests)
  or, with intraminute="bridge", a Brownian bridge at 1-SECOND resolution: a
  genuinely simulated path that passes through the same minute values, so
  per-second updates are real simulated observations, not interpolations.
* Implied volatility surface: per-day base ATM IV, a separate premium on the
  0DTE expiry, spot/vol correlation (IV rises when SPX falls), a negative
  skew with a small smile, and small intraday noise.
* Premiums: Black-Scholes (SPX options are European and cash-settled).
* Quotes: SPXW-like bid/ask (wider for pricier options, 0.05 tick below
  $3.00 and 0.10 above).
* Faults (for safety testing): stale quotes, missing quotes, crossed quotes,
  disconnect windows and latency spikes, either random or scheduled.
"""
from __future__ import annotations

import math
import random
from datetime import date, datetime, time, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from spx_bot.core.clock import Clock
from spx_bot.core.market_calendar import (SESSION_CLOSE, SESSION_OPEN, is_trading_day,
                               next_trading_days, session_open,
                               trading_days_between)
from spx_bot.core.models import ChainSnapshot, DataSource, OptionContract, OptionQuote, Right
from spx_bot.core.pricing import DEFAULT_DIV_YIELD, DEFAULT_RATE, bs_delta, bs_price, year_fraction
from spx_bot.data_input.base import DataUnavailableError, MarketDataProvider

MINUTES_PER_SESSION = 390

DEFAULTS: Dict = {
    "start_price": 7700.0,
    "realized_vol": 0.13,          # annualized, before the per-day random factor
    "realized_vol_day_sd": 0.25,   # lognormal dispersion of daily realized vol
    "drift_pct_per_day": 0.0,
    "drift_day_sd": 0.003,
    "base_iv_range": [0.11, 0.18],
    "front_iv_premium_mean": 0.005,
    "front_iv_premium_sd": 0.015,
    "term_slope_per_day": 0.0,
    "spot_vol_beta": 1.0,          # +1 vol point per -1 % move since the open
    "skew": -0.8,
    "smile": 4.0,
    "iv_noise_sd": 0.002,
    "rate": DEFAULT_RATE,
    "div_yield": DEFAULT_DIV_YIELD,
    "strike_step": 5.0,
    "expiries_listed": 10,
    # random faults (probability per request)
    "stale_prob": 0.0,
    "missing_quote_prob": 0.0,
    "crossed_quote_prob": 0.0,
    "latency_spike_prob": 0.0,
    # scheduled faults: [{"start": "11:30", "end": "11:32", "type": "disconnect|stale|latency"}]
    "scheduled_faults": [],
    # scenario shapes
    "mean_reversion": 0.0,         # pull of log price toward the open, per minute (0 = pure random walk)
    "jumps": [],                   # [{"at": "11:45", "size": -0.015}]: instant moves (fraction of price)
    "iv_intraday_change": 0.0,     # implied vol drifts by this many vol points (x0.01) over the session
    "intraminute": "linear",       # "linear" | "bridge" (1-second Brownian bridge between minute points)
}

SCENARIOS: Dict[str, Dict] = {
    "normal": {},
    "pinned": {"realized_vol": 0.07, "realized_vol_day_sd": 0.05, "drift_day_sd": 0.0,
               "mean_reversion": 0.02},
    "flash_crash": {"realized_vol": 0.09, "realized_vol_day_sd": 0.05, "drift_day_sd": 0.0005,
                    "jumps": [{"at": "11:45", "size": -0.016}, {"at": "12:30", "size": 0.004}]},
    "spike_up": {"realized_vol": 0.08, "realized_vol_day_sd": 0.05, "drift_day_sd": 0.0005,
                 "jumps": [{"at": "13:15", "size": 0.012}]},
    "whipsaw": {"realized_vol": 0.12, "realized_vol_day_sd": 0.05, "drift_day_sd": 0.0,
                "jumps": [{"at": "10:40", "size": 0.008}, {"at": "12:50", "size": -0.013},
                          {"at": "14:20", "size": 0.006}]},
    "vol_crush": {"realized_vol": 0.06, "realized_vol_day_sd": 0.05, "drift_day_sd": 0.0005,
                  "iv_intraday_change": -0.04},
    "calm": {"realized_vol": 0.05, "realized_vol_day_sd": 0.05, "drift_day_sd": 0.0005},
    "trend_up": {"realized_vol": 0.08, "realized_vol_day_sd": 0.05,
                 "drift_pct_per_day": 0.015, "drift_day_sd": 0.0},
    "trend_down": {"realized_vol": 0.08, "realized_vol_day_sd": 0.05,
                   "drift_pct_per_day": -0.015, "drift_day_sd": 0.0},
    "volatile": {"realized_vol": 0.30},
    "faults": {
        "realized_vol": 0.06, "realized_vol_day_sd": 0.05, "drift_day_sd": 0.0005,
        "missing_quote_prob": 0.01, "crossed_quote_prob": 0.005,
        "scheduled_faults": [
            {"start": "10:20", "end": "10:21", "type": "stale"},
            {"start": "11:30", "end": "11:32", "type": "disconnect"},
        ],
    },
}


# User-facing names (simulated data is always labelled SIMULATED)
SCENARIO_INFO: Dict[str, Dict] = {
    "normal": {"label": "Normal", "about": "Typical day: moderate moves, random direction"},
    "calm": {"label": "Quiet (low volatility)", "about": "Small moves all day"},
    "pinned": {"label": "Sideways (pinned)", "about": "SPX keeps returning to its opening level - usually good for calendars"},
    "trend_up": {"label": "Bullish", "about": "Steady rise through the day"},
    "trend_down": {"label": "Bearish", "about": "Steady fall through the day"},
    "volatile": {"label": "High volatility", "about": "Large swings - usually hard for calendars"},
    "flash_crash": {"label": "Sudden drop", "about": "A sharp 1.6 % drop around 11:45, partial rebound"},
    "spike_up": {"label": "Sudden rally", "about": "A sharp 1.2 % jump around 13:15"},
    "whipsaw": {"label": "Whipsaw", "about": "Up, then sharply down, then up again"},
    "vol_crush": {"label": "Volatility crush", "about": "Quiet market while option prices fall all day"},
    "mixed": {"label": "Mixed days", "about": "Each day is a different scenario (for multi-day runs)"},
    "faults": {"label": "Data problems", "about": "Stale quotes and a short outage (safety test)"},
}
MIXED_POOL = ["normal", "calm", "pinned", "trend_up", "trend_down", "volatile", "flash_crash", "spike_up",
              "whipsaw", "vol_crush"]


def _hhmm(s: str) -> time:
    hh, mm = str(s).split(":")
    return time(int(hh), int(mm))


class SimulatedSPXProvider(MarketDataProvider):
    source = DataSource.SIMULATED

    def __init__(self, clock: Clock, settings: Optional[Dict] = None,
                 scenario: str = "normal", seed: int = 42):
        if scenario not in SCENARIOS and scenario != "mixed":
            raise ValueError(f"Unknown scenario '{scenario}'. Options: {sorted(SCENARIOS) + ['mixed']}")
        s = dict(DEFAULTS)
        s.update(settings or {})
        s.update(SCENARIOS.get(scenario, {}))   # scenario preset wins over generic settings
        self.s = s
        self._base_settings = dict(DEFAULTS, **(settings or {}))
        self._day_s: Dict[date, Dict] = {}
        self._bridge: Dict[Tuple[date, int], np.ndarray] = {}
        self.scenario = scenario
        self.seed = int(seed)
        self.clock = clock
        self._paths: Dict[date, np.ndarray] = {}
        self._day: Dict[date, Dict] = {}
        self._last_close = float(s["start_price"])
        self._noise_cache: Dict[Tuple, float] = {}
        self._fault_rng = random.Random(self.seed * 7919 + 13)
        self._connected = False

    # ------------------------------------------------------------------ path
    def _settings_for(self, d: date) -> Dict:
        """Scenario settings of one day ('mixed': a different preset each day, chosen from the date)."""
        if self.scenario != "mixed":
            return self.s
        if d not in self._day_s:
            pick = MIXED_POOL[int(np.random.default_rng([self.seed, d.toordinal(), 77]).integers(len(MIXED_POOL)))]
            self._day_s[d] = dict(self._base_settings, **SCENARIOS[pick], _scenario=pick)
        return self._day_s[d]

    def _ensure_day(self, d: date) -> None:
        if d in self._paths:
            return
        s = self._settings_for(d)
        rng = np.random.default_rng([self.seed, d.toordinal()])
        rv = s["realized_vol"] * float(rng.lognormal(0.0, s["realized_vol_day_sd"]))
        drift = s["drift_pct_per_day"] + float(rng.normal(0.0, s["drift_day_sd"]))
        gap = float(rng.normal(0.0, rv * math.sqrt(1 / 252) * 0.3)) if self._paths else 0.0
        open_px = self._last_close * math.exp(gap)
        dt = 1.0 / (252 * MINUTES_PER_SESSION)
        mu = math.log(1.0 + drift) / MINUTES_PER_SESSION
        z = rng.standard_normal(MINUTES_PER_SESSION)
        rets = mu - 0.5 * rv * rv * dt + rv * math.sqrt(dt) * z
        jumps = np.zeros(MINUTES_PER_SESSION)
        for j in s.get("jumps") or []:
            t = _hhmm(j["at"])
            k = (t.hour * 60 + t.minute) - (SESSION_OPEN.hour * 60 + SESSION_OPEN.minute)
            if 0 <= k < MINUTES_PER_SESSION:
                jumps[k] += math.log(1.0 + float(j["size"]))
        kappa = float(s.get("mean_reversion") or 0.0)
        if kappa > 0:                       # Ornstein-Uhlenbeck pull of log price toward the open
            logp = np.empty(MINUTES_PER_SESSION + 1)
            logp[0] = 0.0
            for i in range(MINUTES_PER_SESSION):
                logp[i + 1] = logp[i] - kappa * logp[i] + rets[i] + jumps[i]
            path = open_px * np.exp(logp)
        else:
            path = open_px * np.exp(np.concatenate([[0.0], np.cumsum(rets + jumps)]))
        lo, hi = s["base_iv_range"]
        self._paths[d] = path
        self._day[d] = {
            "realized_vol": rv, "drift": drift, "scenario": s.get("_scenario", self.scenario),
            "base_iv": float(rng.uniform(lo, hi)),
            "front_premium": float(rng.normal(s["front_iv_premium_mean"], s["front_iv_premium_sd"])),
        }
        self._last_close = float(path[-1])

    def _minute_index(self, ts: datetime) -> float:
        m = (ts - session_open(ts.date())).total_seconds() / 60.0
        return min(max(m, 0.0), float(MINUTES_PER_SESSION))

    def spot_at(self, ts: datetime) -> float:
        d = ts.date()
        if not is_trading_day(d):
            raise DataUnavailableError(f"{d} is not a trading day")
        self._ensure_day(d)
        path = self._paths[d]
        m = self._minute_index(ts)
        i = int(math.floor(m))
        if i >= MINUTES_PER_SESSION:
            return float(path[-1])
        frac = m - i
        if self._settings_for(d).get("intraminute") == "bridge":
            b = self._bridge_minute(d, i)
            sec = frac * 60.0
            k = int(math.floor(sec))
            return float(b[k] + (b[min(k + 1, 60)] - b[k]) * (sec - k))
        return float(path[i] * (1 - frac) + path[i + 1] * frac)

    def _bridge_minute(self, d: date, i: int) -> np.ndarray:
        """61 prices (second 0..60) of minute i: a Brownian bridge in log space between the two minute
        points with the day's per-second volatility. Deterministic per (seed, day, minute)."""
        key = (d, i)
        b = self._bridge.get(key)
        if b is None:
            path, rv = self._paths[d], self._day[d]["realized_vol"]
            a, c = math.log(path[i]), math.log(path[i + 1])
            sd = rv * math.sqrt(1.0 / (252 * MINUTES_PER_SESSION * 60))
            w = np.concatenate([[0.0], np.cumsum(np.random.default_rng([self.seed, d.toordinal(), i, 5])
                                                 .standard_normal(60) * sd)])
            t = np.arange(61) / 60.0
            b = np.exp(a + (c - a) * t + (w - t * w[-1]))      # bridge: pinned at both minute points
            if len(self._bridge) > 5000:
                self._bridge.clear()
            self._bridge[key] = b
        return b

    def day_info(self, d: date) -> Dict:
        self._ensure_day(d)
        return dict(self._day[d], open=float(self._paths[d][0]), close=float(self._paths[d][-1]))

    # ------------------------------------------------------------------ IV
    def _noise(self, d: date, minute: int, dte: int) -> float:
        key = (d, minute, dte)
        v = self._noise_cache.get(key)
        if v is None:
            r = random.Random(self.seed * 1_000_003 + d.toordinal() * 1009 + minute * 31 + dte)
            v = r.gauss(0.0, self.s["iv_noise_sd"])
            if len(self._noise_cache) > 200_000:
                self._noise_cache.clear()
            self._noise_cache[key] = v
        return v

    def implied_vol(self, ts: datetime, expiry: date, strike: float, spot: float) -> float:
        d = ts.date()
        self._ensure_day(d)
        p, s = self._day[d], self._settings_for(d)
        dte = trading_days_between(d, expiry)
        ret_open = spot / float(self._paths[d][0]) - 1.0
        minute = self._minute_index(ts)
        atm = (p["base_iv"] + (p["front_premium"] if dte == 0 else 0.0)
               + s["term_slope_per_day"] * dte - s["spot_vol_beta"] * ret_open
               + float(s.get("iv_intraday_change") or 0.0) * minute / MINUTES_PER_SESSION
               + self._noise(d, int(minute), dte))
        m = math.log(strike / spot)
        return min(max(atm + s["skew"] * m + s["smile"] * m * m, 0.04), 1.5)

    # ------------------------------------------------------------------ quotes
    def _make_quote(self, contract: OptionContract, ts: datetime, spot: float) -> OptionQuote:
        T = year_fraction(ts, contract.expiry)
        iv = self.implied_vol(ts, contract.expiry, contract.strike, spot)
        theo = bs_price(spot, contract.strike, T, iv, contract.right, self.s["rate"], self.s["div_yield"])
        delta = bs_delta(spot, contract.strike, T, iv, contract.right, self.s["rate"], self.s["div_yield"])
        tick = 0.05 if theo < 3.0 else 0.10
        width = min(0.10 + 0.02 * theo, 5.0)
        bid = math.floor((theo - width / 2) / tick + 1e-9) * tick
        ask = math.ceil((theo + width / 2) / tick - 1e-9) * tick
        bid = max(0.0, bid)
        if ask <= bid:
            ask = bid + tick
        return OptionQuote(contract=contract, bid=round(bid, 2), ask=round(ask, 2),
                           timestamp=ts, source=self.source,
                           iv=round(iv, 5) if T > 0 else None, delta=round(delta, 4))

    def quote(self, contract: OptionContract, ts: Optional[datetime] = None) -> OptionQuote:
        ts = ts or self.clock.now()
        return self._make_quote(contract, ts, self.spot_at(ts))

    # ------------------------------------------------------------------ faults
    def _active_fault(self, ts: datetime, kind: str) -> bool:
        t = ts.time()
        for f in self.s.get("scheduled_faults") or []:
            if f.get("type") == kind and _hhmm(f["start"]) <= t < _hhmm(f["end"]):
                return True
        return False

    def _check_link(self) -> None:
        now = self.clock.now()
        if self._active_fault(now, "disconnect"):
            self._connected = False
            raise ConnectionError("SIMULATED network outage")
        if not self._connected:
            raise ConnectionError("not connected (call connect())")

    # ------------------------------------------------------------------ API
    def connect(self) -> None:
        if self._active_fault(self.clock.now(), "disconnect"):
            raise ConnectionError("SIMULATED network outage: connect failed")
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def heartbeat(self) -> float:
        self._check_link()
        now = self.clock.now()
        if self._active_fault(now, "latency") or self._fault_rng.random() < self.s["latency_spike_prob"]:
            return 2500.0
        return max(15.0, self._fault_rng.gauss(70.0, 15.0))

    def get_underlying_price(self) -> Tuple[float, datetime]:
        self._check_link()
        now = self.clock.now()
        return self.spot_at(now), now

    def get_expiries(self) -> List[date]:
        self._check_link()
        return next_trading_days(self.clock.now().date(), int(self.s["expiries_listed"]))

    def get_chain_snapshot(self, expiries: Sequence[date],
                           strikes: Optional[Iterable[float]] = None,
                           width_points: float = 60.0,
                           rights: Sequence[Right] = (Right.CALL, Right.PUT)) -> ChainSnapshot:
        self._check_link()
        now = self.clock.now()
        today = now.date()
        if not is_trading_day(today) or not (SESSION_OPEN <= now.time() <= SESSION_CLOSE):
            raise DataUnavailableError("market closed")
        spot = self.spot_at(now)
        step = self.s["strike_step"]
        atm = round(spot / step) * step
        n = int(width_points // step)
        strike_set = {atm + i * step for i in range(-n, n + 1)}
        strike_set.update(float(k) for k in (strikes or []))

        stale = self._active_fault(now, "stale") or self._fault_rng.random() < self.s["stale_prob"]
        ts = now - timedelta(seconds=30) if stale else now
        snap = ChainSnapshot(timestamp=ts, underlying_price=round(spot, 2), source=self.source)
        listed = set(next_trading_days(today, int(self.s["expiries_listed"])))
        for exp in expiries:
            if exp < today or exp not in listed:
                continue
            for k in sorted(strike_set):
                for r in rights:
                    q = self._make_quote(OptionContract(exp, float(k), r), now, spot)
                    q.timestamp = ts
                    if self._fault_rng.random() < self.s["missing_quote_prob"]:
                        continue
                    if self._fault_rng.random() < self.s["crossed_quote_prob"]:
                        q.bid, q.ask = q.ask + 0.10, q.bid
                    snap.add(q)
        return snap
