"""Test helpers: deterministic snapshots and positions."""
from __future__ import annotations

from datetime import date, datetime

from spx_bot.core.clock import SimClock
from spx_bot.core.config import StrategyParams
from spx_bot.data_input.simulated import SimulatedSPXProvider
from spx_bot.core.models import (CalendarSpread, ChainSnapshot, DataSource, OptionContract,
                            OptionQuote, Position, Right)

DAY = date(2026, 11, 16)        # Monday
NEXT = date(2026, 11, 17)


def at(hh: int, mm: int, ss: int = 0, d: date = DAY) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, ss)


def sim_snapshot(when: datetime, scenario: str = "calm", seed: int = 42) -> ChainSnapshot:
    clock = SimClock(when)
    sim = SimulatedSPXProvider(clock, scenario=scenario, seed=seed)
    sim.connect()
    return sim.get_chain_snapshot([when.date(), NEXT], width_points=80)


def quote(expiry, strike, right, bid, ask, ts, iv=0.15) -> OptionQuote:
    return OptionQuote(OptionContract(expiry, strike, right), bid, ask, ts, DataSource.SIMULATED, iv=iv)


def calendar_snapshot(ts: datetime, front_bid, front_ask, back_bid, back_ask,
                      strike=7725.0, right=Right.CALL, spot=7700.0, quote_ts=None) -> ChainSnapshot:
    snap = ChainSnapshot(ts, spot, DataSource.SIMULATED)
    qts = quote_ts or ts
    snap.add(quote(DAY, strike, right, front_bid, front_ask, qts))
    snap.add(quote(NEXT, strike, right, back_bid, back_ask, qts))
    return snap


def open_position(entry=10.0, strike=7725.0, right=Right.CALL) -> Position:
    return Position("T-TEST", CalendarSpread(right, strike, DAY, NEXT), 1, entry, at(10, 0), 2.2,
                    DataSource.SIMULATED, params_snapshot=StrategyParams().to_dict())
