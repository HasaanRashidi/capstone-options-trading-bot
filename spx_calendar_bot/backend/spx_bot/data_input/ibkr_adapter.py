"""
IBKR adapter (PAPER ONLY) -- drop-in replacement for the simulator.

STATUS: SKELETON, NOT YET TESTED AGAINST IBKR. The team has no API access
yet. The code follows the ib_async API (maintained successor of ib_insync)
and implements the same interfaces as SimulatedSPXProvider / PaperBroker, so
switching is a configuration change:

    run:
      data_source: ibkr
      broker: ibkr_paper
    .env:
      TRADING_MODE=paper
      IBKR_PORT=7497          # TWS paper (4002 = IB Gateway paper)
      IBKR_ACCOUNT_ID=DUxxxxxxx

Install:   pip install ib_async
Before trading: enable "ActiveX and Socket Clients" in TWS (paper login),
subscribe to Cboe SPX/SPXW market data (OPRA + CBOE indices) on the IBKR account.

Things to verify with real access (tracked in docs/ARCHITECTURE.md):
  * market data type (1 = live, 3 = delayed) and permissions for SPX index options
  * combo (BAG) order routing for SPXW calendars on SMART vs CBOE
  * order status strings and partial-fill behaviour for combos
  * pacing: TWS API ~50 msgs/s -- RateLimiter defaults to 40 req/s
"""
from __future__ import annotations

import time as _time
from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from spx_bot.core.clock import Clock
from spx_bot.core.config import EnvSettings
from spx_bot.core.models import (ChainSnapshot, ComboOrder, DataSource, OptionContract,
                      OptionQuote, OrderStatus, Right)
from spx_bot.data_input.base import DataUnavailableError, MarketDataProvider


def _ib_module():
    try:
        import ib_async as ib  # type: ignore
    except ImportError:
        try:
            import ib_insync as ib  # type: ignore
        except ImportError as exc:
            raise ImportError("IBKR support needs `pip install ib_async`") from exc
    return ib


def _check_paper(env: EnvSettings) -> None:
    from spx_bot.safety import assert_paper_environment
    assert_paper_environment(env, "ibkr_paper")   # defense in depth


def _num(x) -> Optional[float]:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x or x < 0 else x   # NaN / -1 (IBKR "no data") -> None


class IBKRMarketDataProvider(MarketDataProvider):
    source = DataSource.LIVE_IBKR

    def __init__(self, env: EnvSettings, clock: Clock, market_data_type: int = 1, client_id_offset: int = 0):
        _check_paper(env)
        self.env, self.clock = env, clock
        self.market_data_type = market_data_type
        self.client_id = env.ibkr_client_id + client_id_offset
        self.ib = None
        self._spx = None
        self._contracts: Dict[str, object] = {}

    def connect(self) -> None:
        ibm = _ib_module()
        try:
            self.ib = ibm.IB()
            self.ib.connect(self.env.ibkr_host, self.env.ibkr_port, clientId=self.client_id,
                            readonly=True, timeout=10)
        except Exception as exc:  # noqa: BLE001
            raise ConnectionError(f"IBKR connect failed: {exc}") from exc
        if self.market_data_type != 1:
            self.source = DataSource.DELAYED_REAL
        self.ib.reqMarketDataType(self.market_data_type)
        self._spx = ibm.Index("SPX", "CBOE", "USD")
        self.ib.qualifyContracts(self._spx)

    def disconnect(self) -> None:
        if self.ib is not None:
            self.ib.disconnect()

    @property
    def is_connected(self) -> bool:
        return bool(self.ib and self.ib.isConnected())

    def heartbeat(self) -> float:
        if not self.is_connected:
            raise ConnectionError("IBKR not connected")
        t0 = _time.perf_counter()
        self.ib.reqCurrentTime()
        return (_time.perf_counter() - t0) * 1000.0

    def get_underlying_price(self) -> Tuple[float, datetime]:
        if not self.is_connected:
            raise ConnectionError("IBKR not connected")
        t = self.ib.reqTickers(self._spx)[0]
        px = _num(t.marketPrice()) or _num(t.last) or _num(t.close)
        if not px:
            raise DataUnavailableError("no SPX price")
        return px, self.clock.now()

    def get_expiries(self) -> List[date]:
        chains = self.ib.reqSecDefOptParams("SPX", "", "IND", self._spx.conId)
        chain = next((c for c in chains if c.tradingClass == "SPXW" and c.exchange == "SMART"), None)
        if chain is None:
            raise DataUnavailableError("SPXW chain not found")
        today = self.clock.now().date()
        exps = sorted(datetime.strptime(e, "%Y%m%d").date() for e in chain.expirations)
        return [e for e in exps if e >= today]

    def _qualified(self, oc: OptionContract):
        c = self._contracts.get(oc.key)
        if c is None:
            ibm = _ib_module()
            c = ibm.Option("SPX", f"{oc.expiry:%Y%m%d}", oc.strike, oc.right.value, "SMART",
                           tradingClass="SPXW", currency="USD")
            if not self.ib.qualifyContracts(c):
                return None
            self._contracts[oc.key] = c
        return c

    def get_chain_snapshot(self, expiries: Sequence[date], strikes: Optional[Iterable[float]] = None,
                           width_points: float = 60.0,
                           rights: Sequence[Right] = (Right.CALL, Right.PUT)) -> ChainSnapshot:
        if not self.is_connected:
            raise ConnectionError("IBKR not connected")
        spot, _ = self.get_underlying_price()
        atm = round(spot / 5) * 5
        n = int(width_points // 5)
        ks = {atm + 5 * i for i in range(-n, n + 1)} | {float(k) for k in (strikes or [])}
        wanted = [OptionContract(e, float(k), r) for e in expiries for k in sorted(ks) for r in rights]
        pairs = [(oc, self._qualified(oc)) for oc in wanted]
        pairs = [(oc, c) for oc, c in pairs if c is not None]
        now = self.clock.now()
        snap = ChainSnapshot(timestamp=now, underlying_price=spot, source=self.source)
        tickers = self.ib.reqTickers(*[c for _, c in pairs])   # snapshot request, paced by ib_async
        for (oc, _), t in zip(pairs, tickers):
            g = t.modelGreeks
            snap.add(OptionQuote(contract=oc, bid=_num(t.bid), ask=_num(t.ask), timestamp=now,
                                 source=self.source, iv=_num(g.impliedVol) if g else None,
                                 delta=(g.delta if g else None), last=_num(t.last)))
        return snap


_STATUS = {"Filled": OrderStatus.FILLED, "Cancelled": OrderStatus.CANCELLED,
           "ApiCancelled": OrderStatus.CANCELLED, "Inactive": OrderStatus.REJECTED}


class IBKRPaperBroker:
    """Implements spx_bot.execution.broker.Broker for an IBKR PAPER account."""

    def __init__(self, env: EnvSettings, clock: Clock, fee_per_contract: float = 1.10):
        _check_paper(env)
        self.env, self.clock, self.fee = env, clock, fee_per_contract
        self.ib = None
        self._trades: Dict[str, Tuple[object, ComboOrder]] = {}
        self._md: Optional[IBKRMarketDataProvider] = None

    def connect(self) -> None:
        ibm = _ib_module()
        self.ib = ibm.IB()
        self.ib.connect(self.env.ibkr_host, self.env.ibkr_port,
                        clientId=self.env.ibkr_client_id + 1, timeout=10)
        self._md = IBKRMarketDataProvider(self.env, self.clock)
        self._md.ib = self.ib

    def disconnect(self) -> None:
        if self.ib is not None:
            self.ib.disconnect()

    def account_info(self) -> Dict:
        accts = list(self.ib.managedAccounts())
        acct = self.env.ibkr_account_id or (accts[0] if accts else "")
        is_paper = bool(acct) and acct.upper().startswith("DU") and all(a.upper().startswith("DU") for a in accts)
        return {"account_id": acct, "is_paper": is_paper, "broker": "IBKR paper (TWS/Gateway)"}

    def submit(self, order: ComboOrder) -> str:
        from spx_bot.execution.broker import BrokerError
        ibm = _ib_module()
        long_c = self._md._qualified(order.spread.long_leg)
        short_c = self._md._qualified(order.spread.short_leg)
        if long_c is None or short_c is None:
            raise BrokerError("could not qualify option legs")
        bag = ibm.Bag(symbol="SPX", exchange="SMART", currency="USD", comboLegs=[
            ibm.ComboLeg(conId=long_c.conId, ratio=1, action="BUY", exchange="SMART"),
            ibm.ComboLeg(conId=short_c.conId, ratio=1, action="SELL", exchange="SMART"),
        ])
        ib_order = ibm.LimitOrder("BUY" if order.is_buy else "SELL", order.quantity, order.limit_price,
                                  orderRef=order.client_tag, tif="DAY",
                                  account=self.env.ibkr_account_id or "")
        trade = self.ib.placeOrder(bag, ib_order)
        oid = str(trade.order.orderId)
        order.order_id, order.status, order.submitted_at = oid, OrderStatus.SUBMITTED, self.clock.now()
        self._trades[oid] = (trade, order)
        return oid

    def poll(self, order_id: str) -> ComboOrder:
        self.ib.sleep(0)   # process incoming messages
        trade, order = self._trades[order_id]
        st = trade.orderStatus
        order.filled_qty = int(st.filled or 0)
        if order.filled_qty:
            order.avg_fill_price = float(st.avgFillPrice)
        mapped = _STATUS.get(st.status)
        if mapped is not None:
            order.status = mapped
            order.closed_at = self.clock.now()
            order.fees = round(self.fee * 2 * order.filled_qty, 2)
        return order

    def cancel(self, order_id: str) -> None:
        trade, _ = self._trades[order_id]
        self.ib.cancelOrder(trade.order)

    def positions(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for p in self.ib.positions(self.env.ibkr_account_id or ""):
            c = p.contract
            if c.secType != "OPT" or c.symbol != "SPX":
                continue
            exp = datetime.strptime(c.lastTradeDateOrContractMonth[:8], "%Y%m%d").date()
            key = OptionContract(exp, float(c.strike), Right(c.right[0]),
                                 trading_class=c.tradingClass or "SPXW").key
            out[key] = out.get(key, 0) + int(p.position)
        return {k: v for k, v in out.items() if v}
