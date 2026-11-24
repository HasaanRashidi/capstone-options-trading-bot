"""
MarketDataProvider -- the interface between the Data Input Module and the
Trading & Execution Module.

The Data Input Module (Hasaan + Jayden) only has to implement this class for
IBKR. Everything downstream (strategy, risk, execution, logging) is unchanged.
Current implementations:
    SimulatedSPXProvider  (spx_bot.data_input.simulated)       DataSource.SIMULATED
    CSVReplayProvider     (spx_bot.data_input.historical_csv)  DataSource.HISTORICAL
    IBKRMarketDataProvider(spx_bot.data_input.ibkr_adapter)    DataSource.LIVE_IBKR (skeleton)
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime
from typing import Iterable, List, Optional, Sequence, Tuple

from spx_bot.core.models import ChainSnapshot, DataSource, Right


class DataUnavailableError(Exception):
    """Data could not be produced (request rejected, no data for the time, ...)."""


class MarketDataProvider(ABC):
    source: DataSource

    @abstractmethod
    def connect(self) -> None:
        """Open the connection. Raise ConnectionError on failure."""

    @abstractmethod
    def disconnect(self) -> None: ...

    @property
    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def heartbeat(self) -> float:
        """Round-trip latency in milliseconds. Raise ConnectionError if down."""

    @abstractmethod
    def get_underlying_price(self) -> Tuple[float, datetime]: ...

    @abstractmethod
    def get_expiries(self) -> List[date]:
        """Available SPXW expiries from today onward."""

    @abstractmethod
    def get_chain_snapshot(self, expiries: Sequence[date],
                           strikes: Optional[Iterable[float]] = None,
                           width_points: float = 60.0,
                           rights: Sequence[Right] = (Right.CALL, Right.PUT)) -> ChainSnapshot:
        """Quotes for the given expiries: every listed strike within
        +/- width_points of the underlying, plus any explicit `strikes`
        (e.g. strikes of open positions). Raise ConnectionError if down,
        DataUnavailableError if the request cannot be served."""
