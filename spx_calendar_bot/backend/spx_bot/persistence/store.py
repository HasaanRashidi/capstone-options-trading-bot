"""
AccountStore -- the persistent paper-trading account used by the Trading & Execution engine.

Accounting model (cash account, long calendar spreads are paid in full):
    open   : cash -= debit x 100 x qty      (OPEN_DEBIT)      cash -= entry fees   (FEE)
    close  : cash += credit x 100 x qty     (CLOSE_CREDIT)    cash -= exit fees    (FEE)
    open value     = sum(last mark x 100 x qty) of OPEN positions
    equity         = cash + open value
    unrealized P&L = sum((mark - entry) x 100 x qty - entry fees) of OPEN positions
    realized P&L   = credit - debit - all fees (per closed trade)
    buying power   = cash - cash reserved for working orders (none outside an order's 3-second life)

So   equity = initial balance + realized P&L total + unrealized P&L   always holds, and the cash
balance equals the sum of the cash ledger (tests check both).

Every operation that touches money runs in ONE database transaction: the position row, its ledger
entries and the new account balance are committed together or not at all. Opening or closing the
same position twice is a no-op (no double counting). The balance is NEVER reset automatically:
`reset_account()` must be called explicitly with a confirmation phrase, and it archives the old
account (with all its history) instead of deleting anything.

Dates: `trading_date` is the US market date. The bot's clock runs in US/Eastern market time
(delayed sources are shifted back 15 minutes), so trading_date = clock.now().date().
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime
from typing import Dict, Iterable, List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from spx_bot.core.models import CalendarSpread, ChainSnapshot, DataSource, Position, Right, SPX_MULTIPLIER

from .db import Database
from .models import (AIDecisionRecord, Account, CashLedger, DailyPerformance, EquitySnapshot,
                     ChartPoint, MarketSnapshotRecord, ModelVersion, OpportunityRecord, OptionQuoteRecord,
                     PositionRecord, SafetyEventRecord, SessionTickChunk, TradeDecisionRecord,
                     TradingSessionRecord)

log = logging.getLogger("spx_bot")


def c(x: Optional[float]) -> float:
    """Round money to the cent (avoids float drift; Numeric(…,2) on PostgreSQL/MySQL)."""
    return round(float(x or 0.0) + 0.0, 2)


class AccountResetRefused(ValueError):
    pass


# ======================================================================================== helpers
def active_account(s: Session, name: str) -> Optional[Account]:
    return s.execute(select(Account).where(Account.name == name, Account.status == "ACTIVE")
                     .order_by(Account.id.desc())).scalars().first()


def _new_account(s: Session, name: str, initial_balance: float, now: datetime, note: str = "") -> Account:
    if initial_balance <= 0:
        raise ValueError("initial balance must be > 0")
    bal = c(initial_balance)
    acct = Account(name=name, status="ACTIVE", initial_balance=bal, cash_balance=bal, open_value=0.0,
                   unrealized_pnl=0.0, equity=bal, buying_power=bal, realized_pnl_total=0.0, fees_total=0.0,
                   created_at=now, updated_at=now, note=note)
    s.add(acct)
    s.flush()
    s.add(CashLedger(account_id=acct.id, ts=now, trading_date=now.date(), kind="INITIAL_DEPOSIT",
                     amount=bal, balance_after=bal, description=f"account '{name}' funded", created_at=now))
    return acct


def get_or_create_account(db: Database, name: str, initial_balance: float) -> int:
    """Returns the ACTIVE account id. `initial_balance` is used only when the account is new."""
    with db.tx() as s:
        acct = active_account(s, name)
        if acct is None:
            acct = _new_account(s, name, initial_balance, datetime.now())
            log.info(f"[account] created paper account '{name}' with ${initial_balance:,.2f}")
        return acct.id


def reset_account(db: Database, name: str, initial_balance: float, confirm: str) -> Dict:
    """Explicit, confirmed reset: archives the current account (history is kept) and opens a new one."""
    expected = f"RESET {name}"
    if (confirm or "").strip() != expected:
        raise AccountResetRefused(f'type "{expected}" to confirm the reset')
    now = datetime.now()
    with db.tx() as s:
        old = active_account(s, name)
        if old is not None:
            n_open = s.scalar(select(func.count()).select_from(PositionRecord)
                              .where(PositionRecord.account_id == old.id, PositionRecord.status == "OPEN"))
            if n_open:
                raise AccountResetRefused(f"account '{name}' has {n_open} open position(s); close them first")
            old.status, old.archived_at, old.updated_at = "ARCHIVED", now, now
            old.note = (old.note + f" | archived by reset at {now:%Y-%m-%d %H:%M}").strip(" |")
        new = _new_account(s, name, initial_balance, now,
                           note=f"reset of account #{old.id}" if old is not None else "")
        return {"archived_account_id": old.id if old is not None else None, "account_id": new.id,
                "initial_balance": new.initial_balance}


MAX_TRANSFER = 1_000_000.0


def cash_transfer(db: Database, account_id: int, amount: float, note: str = "") -> Dict:
    """Deposit (amount > 0) or withdraw (amount < 0) simulated money. Recorded in the cash ledger as
    DEPOSIT / WITHDRAWAL, tracked in net_deposits, and never counted as trading profit or loss.
    A withdrawal cannot exceed the cash that is not tied up in open positions (buying power)."""
    amount = c(amount)
    if amount == 0 or abs(amount) > MAX_TRANSFER:
        raise ValueError(f"amount must be between $0.01 and ${MAX_TRANSFER:,.0f}")
    now = datetime.now()
    with db.tx() as s:
        acct = s.execute(select(Account).where(Account.id == account_id).with_for_update()).scalar_one_or_none()
        if acct is None:
            raise ValueError("account not found")
        if acct.status != "ACTIVE":
            raise ValueError("this account was archived by a reset")
        if amount < 0 and -amount > float(acct.buying_power) + 1e-9:
            raise ValueError(f"withdrawal of ${-amount:,.2f} is more than the available cash "
                             f"(${float(acct.buying_power):,.2f})")
        # during a session the transfer belongs to that (simulated) trading day, otherwise to today
        open_day = s.execute(select(DailyPerformance).where(DailyPerformance.account_id == acct.id,
                                                            DailyPerformance.status == "OPEN")
                             .order_by(DailyPerformance.trading_date.desc())).scalars().first()
        tdate = open_day.trading_date if open_day is not None else now.date()
        kind = "DEPOSIT" if amount > 0 else "WITHDRAWAL"
        acct.cash_balance = c(acct.cash_balance + amount)
        acct.net_deposits = c((acct.net_deposits or 0.0) + amount)
        acct.equity = c(acct.cash_balance + (acct.open_value or 0.0))
        acct.buying_power = c(max(0.0, acct.cash_balance))
        acct.updated_at = now
        s.add(CashLedger(account_id=acct.id, ts=now, trading_date=tdate, kind=kind, amount=amount,
                         balance_after=acct.cash_balance, description=note or ("Deposit" if amount > 0 else "Withdrawal"),
                         created_at=now))
        if open_day is not None:
            open_day.cash_flows = c((open_day.cash_flows or 0.0) + amount)
            open_day.ending_equity, open_day.ending_cash = acct.equity, acct.cash_balance
            open_day.daily_pnl = c(open_day.ending_equity - open_day.starting_equity - open_day.cash_flows)
            open_day.updated_at = now
        return {"kind": kind, "amount": amount, "cash": acct.cash_balance, "equity": acct.equity,
                "buying_power": acct.buying_power, "net_deposits": acct.net_deposits, "at": now}


def position_from_record(r: PositionRecord) -> Position:
    """Rebuild the engine's Position object from a database row (used after a restart)."""
    spread = CalendarSpread(Right.CALL if r.side == "call" else Right.PUT, float(r.strike),
                            r.front_expiry, r.back_expiry)
    pos = Position(position_id=r.position_id, spread=spread, quantity=r.quantity, entry_price=float(r.entry_price),
                   entry_time=r.entry_time, entry_fees=float(r.entry_fees), data_source=DataSource(r.data_source),
                   params_snapshot=dict(r.params or {}), params_meta=dict(r.params_meta or {}),
                   entry_features=dict(r.entry_features or {}))
    if r.max_mark is not None:
        pos.max_mark = float(r.max_mark)
    if r.min_mark is not None:
        pos.min_mark = float(r.min_mark)
    if r.last_mark is not None:
        pos.last_mark = float(r.last_mark)
    pos.entry_reason = r.entry_reason or ""
    pos.decision = dict(r.decision or {})
    return pos


# ======================================================================================== store
class AccountStore:
    """Persistent account + trading history for ONE account, used by one engine at a time."""

    def __init__(self, db: Database, account_name: str, initial_balance: float = 10_000.0, *,
                 equity_every_s: float = 60.0, save_market_data: bool = True,
                 market_data_every_s: float = 300.0):
        self.db = db
        self.account_name = account_name
        self.account_id = get_or_create_account(db, account_name, initial_balance)
        self.session_id: Optional[int] = None
        self.equity_every_s = equity_every_s
        self.save_market_data = save_market_data
        self.market_data_every_s = market_data_every_s
        self._last_equity: Optional[datetime] = None
        self._last_market: Optional[datetime] = None
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- internals
    def _account(self, s: Session) -> Account:
        acct = s.execute(select(Account).where(Account.id == self.account_id).with_for_update()).scalar_one()
        if acct.status != "ACTIVE":
            raise RuntimeError(f"account #{acct.id} '{acct.name}' was archived (reset); start a new session")
        return acct

    @staticmethod
    def _post(s: Session, acct: Account, ts: datetime, kind: str, amount: float, ref: Optional[str],
              desc: str) -> None:
        amount = c(amount)
        if amount == 0:
            return
        acct.cash_balance = c(acct.cash_balance + amount)
        s.add(CashLedger(account_id=acct.id, ts=ts, trading_date=ts.date(), kind=kind, amount=amount,
                         balance_after=acct.cash_balance, position_ref=ref, description=desc,
                         created_at=datetime.now()))

    def _open_rows(self, s: Session) -> List[PositionRecord]:
        return list(s.execute(select(PositionRecord).where(PositionRecord.account_id == self.account_id,
                                                           PositionRecord.status == "OPEN")).scalars())

    def _revalue(self, s: Session, acct: Account) -> None:
        """Recompute open value, unrealized P&L, equity and buying power from the open positions."""
        open_value = unreal = 0.0
        for r in self._open_rows(s):
            mark = float(r.last_mark) if r.last_mark is not None else float(r.entry_price)
            open_value += mark * SPX_MULTIPLIER * r.quantity
            unreal += (mark - float(r.entry_price)) * SPX_MULTIPLIER * r.quantity - float(r.entry_fees)
        acct.open_value, acct.unrealized_pnl = c(open_value), c(unreal)
        acct.equity = c(acct.cash_balance + acct.open_value)
        acct.buying_power = c(max(0.0, acct.cash_balance))
        acct.updated_at = datetime.now()

    def _session_ref(self) -> Optional[int]:
        return self.session_id

    # ---------------------------------------------------------------- sessions
    def start_session(self, data_source: str, label: str, run_dir: str, trading_date: Optional[date]) -> int:
        with self._lock, self.db.tx() as s:
            self._account(s)
            acct = self._account(s)
            row = TradingSessionRecord(account_id=self.account_id, started_at=datetime.now(),
                                       trading_date=trading_date, data_source=data_source, label=label,
                                       run_dir=run_dir, end_state="RUNNING", ticks=0, start_equity=acct.equity)
            s.add(row)
            s.flush()
            self.session_id = row.id
            return row.id

    def end_session(self, end_state: str) -> None:
        if self.session_id is None:
            return
        with self._lock, self.db.tx() as s:
            row = s.get(TradingSessionRecord, self.session_id)
            if row is not None:
                row.ended_at, row.end_state = datetime.now(), end_state
                row.end_equity = s.get(Account, self.account_id).equity

    # ---------------------------------------------------------------- reads used by the engine
    def snapshot(self) -> Dict:
        with self.db.read() as s:
            a = s.get(Account, self.account_id)
            return {"account_id": a.id, "name": a.name, "status": a.status, "initial_balance": a.initial_balance,
                    "cash": a.cash_balance, "open_value": a.open_value, "unrealized_pnl": a.unrealized_pnl,
                    "equity": a.equity, "buying_power": a.buying_power, "realized_pnl_total": a.realized_pnl_total,
                    "fees_total": a.fees_total, "created_at": a.created_at, "updated_at": a.updated_at}

    def buying_power(self) -> float:
        with self.db.read() as s:
            return float(s.get(Account, self.account_id).buying_power)

    def open_positions(self) -> List[Position]:
        with self.db.read() as s:
            return [position_from_record(r) for r in self._open_rows(s)]

    def next_position_id(self, day: date) -> str:
        prefix = f"T{day:%Y%m%d}-"
        with self.db.read() as s:
            ids = s.execute(select(PositionRecord.position_id).where(
                PositionRecord.account_id == self.account_id,
                PositionRecord.position_id.like(prefix + "%"))).scalars().all()
        seq = max((int(x.rsplit("-", 1)[-1]) for x in ids if x.rsplit("-", 1)[-1].isdigit()), default=0)
        return f"{prefix}{seq + 1:03d}"

    # ---------------------------------------------------------------- trades (atomic)
    def record_open(self, pos: Position) -> bool:
        """Position row + OPEN_DEBIT + FEE + new balance, in one transaction. False if already recorded."""
        with self._lock, self.db.tx() as s:
            acct = self._account(s)
            if self._find(s, pos.position_id) is not None:
                return False
            self._insert_position(s, pos)
            cost = pos.entry_price * SPX_MULTIPLIER * pos.quantity
            self._post(s, acct, pos.entry_time, "OPEN_DEBIT", -cost, pos.position_id,
                       f"BUY {pos.spread.key} x{pos.quantity} @ {pos.entry_price:.2f}")
            self._post(s, acct, pos.entry_time, "FEE", -pos.entry_fees, pos.position_id, "entry commissions")
            acct.fees_total = c(acct.fees_total + pos.entry_fees)
            self._revalue(s, acct)
            return True

    def record_close(self, pos: Position) -> bool:
        """Close credit + fees + realized P&L + new balance, in one transaction.
        False (and nothing changes) if the position is already closed."""
        if pos.is_open or pos.closed_qty == 0:
            raise ValueError(f"{pos.position_id} is not fully closed")
        with self._lock, self.db.tx() as s:
            acct = self._account(s)
            row = self._find(s, pos.position_id)
            if row is None:                         # opened before the store existed -> book the open first
                row = self._insert_position(s, pos)
                self._post(s, acct, pos.entry_time, "OPEN_DEBIT", -pos.entry_price * SPX_MULTIPLIER * pos.quantity,
                           pos.position_id, f"BUY {pos.spread.key} x{pos.quantity} @ {pos.entry_price:.2f}")
                self._post(s, acct, pos.entry_time, "FEE", -pos.entry_fees, pos.position_id, "entry commissions")
                acct.fees_total = c(acct.fees_total + pos.entry_fees)
            if row.status == "CLOSED":
                return False
            kind = "SETTLEMENT_CREDIT" if pos.exit_reason == "EXPIRY_SETTLEMENT" else "CLOSE_CREDIT"
            credit = pos.exit_value_sum * SPX_MULTIPLIER
            self._post(s, acct, pos.exit_time, kind, credit, pos.position_id,
                       f"SELL {pos.spread.key} x{pos.closed_qty} @ {pos.exit_price:.2f} ({pos.exit_reason})")
            self._post(s, acct, pos.exit_time, "FEE", -pos.exit_fees, pos.position_id, "exit commissions")
            pnl = c(pos.realized_pnl())
            row.status, row.exit_time, row.exit_date = "CLOSED", pos.exit_time, pos.exit_time.date()
            row.exit_price, row.exit_fees, row.exit_reason = round(pos.exit_price, 4), c(pos.exit_fees), pos.exit_reason
            row.realized_pnl = pnl
            row.return_on_risk = round(pnl / pos.max_risk_usd, 6) if pos.max_risk_usd > 0 else None
            row.last_mark, row.last_mark_time = round(pos.exit_price, 4), pos.exit_time
            row.exit_detail = pos.exit_detail or None
            xf = dict(pos.exit_features or {})
            analysis = xf.pop("analysis", None)
            row.exit_features = _plain(xf) if xf else None
            row.analysis = _plain(analysis) if analysis else None
            row.max_mark = pos.max_mark if pos.max_mark is not None else row.max_mark
            row.min_mark = pos.min_mark if pos.min_mark is not None else row.min_mark
            acct.realized_pnl_total = c(acct.realized_pnl_total + pnl)
            acct.fees_total = c(acct.fees_total + pos.exit_fees)
            self._revalue(s, acct)
            return True

    def close_stale(self, pos: Position, when: datetime, reason: str) -> bool:
        """A position whose short leg expired while the bot was offline: close it at its last
        recorded value (no market data exists for that settlement), flagged in the note."""
        price = pos.last_mark if pos.last_mark is not None else pos.entry_price
        pos.record_exit_fill(price, pos.remaining_qty, 0.0, when, reason)
        ok = self.record_close(pos)
        with self._lock, self.db.tx() as s:
            row = self._find(s, pos.position_id)
            row.note = "closed at last recorded value: bot was offline when the short leg expired"
        return ok

    def _find(self, s: Session, position_id: str) -> Optional[PositionRecord]:
        return s.execute(select(PositionRecord).where(PositionRecord.account_id == self.account_id,
                                                      PositionRecord.position_id == position_id)).scalar_one_or_none()

    def _insert_position(self, s: Session, pos: Position) -> PositionRecord:
        f, ps = pos.entry_features or {}, pos.params_snapshot or {}
        row = PositionRecord(
            account_id=self.account_id, session_id=self._session_ref(), position_id=pos.position_id, status="OPEN",
            data_source=pos.data_source.value, side=pos.spread.right.label, strike=pos.spread.strike,
            front_expiry=pos.spread.front_expiry, back_expiry=pos.spread.back_expiry, quantity=pos.quantity,
            entry_time=pos.entry_time, entry_date=pos.entry_time.date(), entry_price=round(pos.entry_price, 4),
            entry_short_leg_price=f.get("front_mid"), entry_long_leg_price=f.get("back_mid"),
            entry_fees=c(pos.entry_fees), cost_basis=c(pos.entry_price * SPX_MULTIPLIER * pos.quantity),
            last_mark=pos.last_mark, last_mark_time=pos.entry_time, max_mark=pos.max_mark, min_mark=pos.min_mark,
            take_profit_pct=ps.get("take_profit_pct"), take_profit_usd=ps.get("take_profit_usd"),
            stop_loss_pct=ps.get("stop_loss_pct"), params=_plain(ps), params_meta=_plain(pos.params_meta),
            entry_features=_plain(f), decision_mode=ps.get("decision_mode"), entry_reason=pos.entry_reason or None,
            decision=_plain(pos.decision) if pos.decision else None)
        s.add(row)
        s.flush()
        return row

    # ---------------------------------------------------------------- mark-to-market + equity
    def on_tick(self, now: datetime, positions: Iterable[Position], spot: Optional[float],
                force: bool = False) -> bool:
        """Persist marks, account value, an equity snapshot and today's running summary
        (about once a minute, or immediately when forced)."""
        if not force and self._last_equity is not None and \
                (now - self._last_equity).total_seconds() < self.equity_every_s:
            return False
        self._last_equity = now
        with self._lock, self.db.tx() as s:
            acct = self._account(s)
            for pos in positions:
                row = self._find(s, pos.position_id)
                if row is None or row.status != "OPEN" or pos.last_mark is None:
                    continue
                row.last_mark, row.last_mark_time = round(pos.last_mark, 4), now
                row.max_mark, row.min_mark = pos.max_mark, pos.min_mark
            self._revalue(s, acct)
            n_open = len(self._open_rows(s))
            s.add(EquitySnapshot(account_id=acct.id, session_id=self._session_ref(), ts=now, trading_date=now.date(),
                                 cash=acct.cash_balance, open_value=acct.open_value, equity=acct.equity,
                                 realized_total=acct.realized_pnl_total, unrealized=acct.unrealized_pnl,
                                 open_positions=n_open, spot=spot))
            self._refresh_day(s, acct, now.date(), final=False)
        return True

    # ---------------------------------------------------------------- daily performance
    def begin_day(self, day: date) -> Dict:
        """Create today's row (if new) with the CURRENT account value as starting equity:
        the previous day's ending value, plus any change in the value of positions held overnight."""
        with self._lock, self.db.tx() as s:
            acct = self._account(s)
            self._revalue(s, acct)
            row = self._day_row(s, day)
            now = datetime.now()
            if row is None:
                row = DailyPerformance(account_id=acct.id, trading_date=day, status="OPEN", cash_flows=0.0,
                                       starting_equity=acct.equity, starting_cash=acct.cash_balance,
                                       unrealized_start=acct.unrealized_pnl, ending_equity=acct.equity,
                                       ending_cash=acct.cash_balance, unrealized_end=acct.unrealized_pnl,
                                       sessions=0, created_at=now, updated_at=now)
                s.add(row)
            row.sessions = (row.sessions or 0) + 1
            if row.status == "FINAL" and not self._is_latest_day(s, day):
                pass                                   # an older finished day is never reopened
            elif row.status == "FINAL":
                row.status = "OPEN"                    # another session on the same day: continue it
            s.flush()
            return _day_dict(row)

    def end_day(self, day: date, final: bool = True) -> Optional[Dict]:
        with self._lock, self.db.tx() as s:
            acct = self._account(s)
            self._revalue(s, acct)
            row = self._refresh_day(s, acct, day, final=final)
            return _day_dict(row) if row is not None else None

    def _day_row(self, s: Session, day: date) -> Optional[DailyPerformance]:
        return s.execute(select(DailyPerformance).where(DailyPerformance.account_id == self.account_id,
                                                        DailyPerformance.trading_date == day)).scalar_one_or_none()

    def _is_latest_day(self, s: Session, day: date) -> bool:
        later = s.scalar(select(func.count()).select_from(DailyPerformance).where(
            DailyPerformance.account_id == self.account_id, DailyPerformance.trading_date > day))
        return not later

    def _refresh_day(self, s: Session, acct: Account, day: date, final: bool) -> Optional[DailyPerformance]:
        row = self._day_row(s, day)
        if row is None:
            return None
        if not self._is_latest_day(s, day):
            return row                                 # history is never rewritten
        closed = list(s.execute(select(PositionRecord).where(PositionRecord.account_id == acct.id,
                                                             PositionRecord.status == "CLOSED",
                                                             PositionRecord.exit_date == day)).scalars())
        opened = s.scalar(select(func.count()).select_from(PositionRecord).where(
            PositionRecord.account_id == acct.id, PositionRecord.entry_date == day)) or 0
        fees = s.scalar(select(func.coalesce(func.sum(CashLedger.amount), 0.0)).where(
            CashLedger.account_id == acct.id, CashLedger.trading_date == day, CashLedger.kind == "FEE")) or 0.0
        wins = sum(1 for r in closed if (r.realized_pnl or 0) > 0)
        row.realized_pnl = c(sum(float(r.realized_pnl or 0) for r in closed))
        row.trades_closed, row.trades_opened = len(closed), int(opened)
        row.winning_trades, row.losing_trades = wins, len(closed) - wins
        row.win_rate = round(wins / len(closed), 4) if closed else None
        row.ending_equity, row.ending_cash, row.unrealized_end = acct.equity, acct.cash_balance, acct.unrealized_pnl
        row.unrealized_change = c(row.unrealized_end - row.unrealized_start)
        flows = float(row.cash_flows or 0.0)
        row.daily_pnl = c(row.ending_equity - row.starting_equity - flows)
        base = row.starting_equity + max(0.0, flows)
        row.daily_return = round(row.daily_pnl / base, 6) if base else 0.0
        row.fees = c(-float(fees))
        row.open_positions_eod = len(self._open_rows(s))
        row.updated_at = datetime.now()
        if final:
            row.status, row.finalized_at = "FINAL", row.updated_at
        return row

    # ---------------------------------------------------------------- AI decisions / safety / market data
    def ai_decision(self, ts: datetime, source: str, validation: Optional[Dict], proposed: Dict, *,
                    engine: str = "", reason: str = "", rationale: Optional[Dict] = None,
                    context: Optional[Dict] = None, params_version: Optional[int] = None) -> None:
        v = validation or {}
        applied, rejected = dict(v.get("applied") or {}), dict(v.get("rejected") or {})
        if not v.get("approved", False):
            status = "REJECTED"
        elif applied and rejected:
            status = "PARTIAL"
        elif applied:
            status = "ACCEPTED"
        else:
            status = "NO_CHANGE" if not rejected else "REJECTED"
        with self._lock, self.db.tx() as s:
            s.add(AIDecisionRecord(account_id=self.account_id, session_id=self._session_ref(), ts=ts,
                                   trading_date=ts.date(), source=source, engine=engine, reason=reason,
                                   status=status, accepted=status in ("ACCEPTED", "PARTIAL"),
                                   proposed=_plain(proposed or {}), applied=_plain(applied),
                                   rejected=_plain(rejected), rationale=_plain(rationale or {}),
                                   checks=_plain(v.get("checks") or []), market_context=_plain(context or {}),
                                   params_version=params_version))

    def trade_decision(self, ts: datetime, kind: str, action: str, summary: str, reasons: List[str], *,
                       code: str = "", side: Optional[str] = None, position_ref: Optional[str] = None,
                       details: Optional[Dict] = None, engine: str = "") -> None:
        with self._lock, self.db.tx() as s:
            s.add(TradeDecisionRecord(account_id=self.account_id, session_id=self._session_ref(), ts=ts,
                                      trading_date=ts.date(), kind=kind, action=action, code=code, side=side,
                                      position_ref=position_ref, summary=summary, reasons=_plain(reasons or []),
                                      details=_plain(details or {}), engine=engine))

    def save_ticks(self, rows: List[Dict], source: str) -> int:
        """Save a block of price updates (one compact row). rows: [{"ts", "spot", "equity", "upnl",
        "marks": {pid: mid}, "bids": {pid: credit}, "asks": {pid: debit}}] in time order."""
        if not rows or self.session_id is None:
            return 0
        t0 = rows[0]["ts"]
        pids = sorted({p for r in rows for p in (r.get("marks") or {})})

        def col(key):
            return {p: [(r.get(key) or {}).get(p) for r in rows] for p in pids}
        data = {"t": [round((r["ts"] - t0).total_seconds(), 3) for r in rows],
                "s": [r["spot"] for r in rows], "e": [r.get("equity") for r in rows],
                "u": [r.get("upnl") for r in rows], "m": col("marks"), "b": col("bids"), "a": col("asks")}
        with self._lock, self.db.tx() as s:
            s.add(SessionTickChunk(session_id=self.session_id, account_id=self.account_id, trading_date=t0.date(),
                                   t0=t0, n=len(rows), source=source, data=data))
            sess = s.get(TradingSessionRecord, self.session_id)
            if sess is not None:
                sess.market_start = sess.market_start or t0
                sess.market_end = rows[-1]["ts"]
                sess.ticks = (sess.ticks or 0) + len(rows)
        return len(rows)

    def save_chart_points(self, rows: List[Dict], source: str) -> int:
        """rows: [{"ts", "spot", "marks": {position_id: mid}}] (already thinned to ~5 s)."""
        if not rows:
            return 0
        with self._lock, self.db.tx() as s:
            for r in rows:
                s.add(ChartPoint(account_id=self.account_id, session_id=self._session_ref(),
                                 trading_date=r["ts"].date(), ts=r["ts"], spot=r["spot"],
                                 marks={k: round(v, 4) for k, v in (r.get("marks") or {}).items()} or None,
                                 source=source))
        return len(rows)

    def save_opportunities(self, opps: List[Dict], data_source: str) -> int:
        """Persist recorded opportunities (features + price path) for the learning dataset."""
        if not opps:
            return 0
        with self._lock, self.db.tx() as s:
            for o in opps:
                s.add(OpportunityRecord(account_name=self.account_name, session_id=self._session_ref(),
                                        data_source=data_source, ts=o["ts"], trading_date=o["ts"].date(),
                                        side=o["side"], spread_key=o["spread_key"], features=_plain(o["features"]),
                                        entry_mid=o["entry_mid"], entry_width=o["entry_width"],
                                        path=_plain(o["path"]), complete=bool(o.get("complete"))))
        return len(opps)

    def active_model(self) -> Optional[Dict]:
        with self.db.read() as s:
            m = s.execute(select(ModelVersion).where(ModelVersion.account_name == self.account_name,
                                                     ModelVersion.status == "ACTIVE")
                          .order_by(ModelVersion.version.desc())).scalars().first()
            if m is None:
                return None
            return {"version": m.version, "policy": dict(m.policy or {}), "ml_model": m.ml_model,
                    "created_at": m.created_at, "metrics": m.metrics}

    def safety_event(self, ts: datetime, kind: str, severity: str, message: str,
                     details: Optional[Dict] = None) -> None:
        with self._lock, self.db.tx() as s:
            s.add(SafetyEventRecord(account_id=self.account_id, session_id=self._session_ref(), ts=ts,
                                    trading_date=ts.date(), kind=kind, severity=severity, message=message,
                                    details=_plain(details or {})))

    def market_snapshot(self, snap: ChainSnapshot, purpose: str = "PERIODIC", position_ref: Optional[str] = None,
                        force: bool = False) -> bool:
        """Save an option-chain snapshot used for a decision (ENTRY/EXIT always, PERIODIC every few minutes)."""
        if not self.save_market_data or snap is None:
            return False
        if not force and self._last_market is not None and \
                (snap.timestamp - self._last_market).total_seconds() < self.market_data_every_s:
            return False
        if purpose == "PERIODIC":
            self._last_market = snap.timestamp
        with self._lock, self.db.tx() as s:
            rec = MarketSnapshotRecord(account_id=self.account_id, session_id=self._session_ref(), ts=snap.timestamp,
                                       trading_date=snap.timestamp.date(), source=snap.source.value, purpose=purpose,
                                       underlying=snap.underlying_price, position_ref=position_ref,
                                       quote_count=len(snap.quotes))
            for q in snap.quotes.values():
                rec.quotes.append(OptionQuoteRecord(expiry=q.contract.expiry, strike=q.contract.strike,
                                                    right=q.contract.right.value, bid=q.bid, ask=q.ask, iv=q.iv,
                                                    delta=q.delta, quote_time=q.timestamp))
            s.add(rec)
        return True


# ======================================================================================== utils
def _plain(o):
    """JSON-safe copy (dates -> ISO strings, enums -> values)."""
    if isinstance(o, dict):
        return {str(k): _plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_plain(v) for v in o]
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if hasattr(o, "value") and not isinstance(o, (int, float, str, bool)):
        return o.value
    if isinstance(o, float) and o != o:     # NaN
        return None
    return o


def _day_dict(r: DailyPerformance) -> Dict:
    return {k: getattr(r, k) for k in (
        "trading_date", "status", "starting_equity", "starting_cash", "unrealized_start", "ending_equity",
        "ending_cash", "unrealized_end", "realized_pnl", "unrealized_change", "daily_pnl", "daily_return", "cash_flows", "fees",
        "trades_opened", "trades_closed", "winning_trades", "losing_trades", "win_rate", "open_positions_eod",
        "sessions", "created_at", "updated_at", "finalized_at")}
