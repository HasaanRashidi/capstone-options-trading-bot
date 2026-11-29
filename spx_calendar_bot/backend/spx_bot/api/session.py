"""
SessionManager -- starts / stops one bot session at a time on a background
thread so the API (and the React frontend) can control it.

Sources:
    sim   SimulatedSPXProvider, played at `speed` x real time (0 = as fast as possible)
    yahoo YahooDelayedProvider, REAL delayed data (~15 min) from Yahoo Finance, real time
    cboe  CboeDelayedProvider, REAL delayed data, real time (bot clock shifted back 15 min)
    csv   CSVReplayProvider, a recorded file (e.g. from scripts/record_market_data.py), played at `speed` x
All sessions are PAPER: orders go to the local paper broker.
"""
from __future__ import annotations

import csv
import re
import threading
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Dict, Optional

from spx_bot.app import build_engine, run_built_engine
from spx_bot.core.clock import MarketClock, PacedSimClock, SimClock
from spx_bot.core.config import PROJECT_ROOT, load_config
from spx_bot.core.market_calendar import add_trading_days, is_trading_day, session_open
from spx_bot.execution.engine import TradingEngine
from spx_bot.persistence import AccountStore, get_database

DATA_DIR = PROJECT_ROOT / "data"

# One-click demo for short presentations: a fixed simulated day (same prices every time) on its own paper
# account, reset to the default balance before each run so the bot starts from the default policy and
# makes the same trades every time. It plays the whole day in under a minute: 450x, with the bot deciding
# every 10 simulated seconds (a 1-second loop cannot keep up at that speed).
DEMO_DAY = {"scenario": "calm", "date": "2026-12-16"}
DEMO_ACCOUNT = "paper-demo"
DEMO_SPEED = 450.0
DEMO_LOOP_S = 10


@dataclass
class SessionOptions:
    source: str = "sim"            # sim | yahoo | cboe | csv
    scenario: str = "normal"
    speed: float = 30.0            # sim/csv: x real time
    mode: str = "both"
    ai: str = "mock"               # mock | file | none
    date: Optional[str] = None     # sim: first trading day (None: the day after the account's last simulated day)
    days: int = 1                  # sim: number of consecutive trading days to simulate (1-20)
    csv_file: Optional[str] = None
    strategy: Dict = field(default_factory=dict)   # optional parameter overrides
    account: Optional[str] = None  # persistent paper account (default: live account for real data, sim account otherwise)
    demo: bool = False             # one-click demo: a fixed simulated day that trades early (see DEMO_DAY)

    @classmethod
    def from_dict(cls, d: Dict) -> "SessionOptions":
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in (d or {}).items() if k in known})


class SessionManager:
    def __init__(self):
        self._lock = threading.Lock()
        self.engine: Optional[TradingEngine] = None
        self.thread: Optional[threading.Thread] = None
        self.options: Optional[SessionOptions] = None
        self.started_at: Optional[datetime] = None
        self.finished_at: Optional[datetime] = None
        self.error: Optional[str] = None
        self.summary: Optional[Dict] = None
        self.label = ""
        self.account: Optional[Dict] = None      # {"name", "account_id"} of the persistent account in use
        self.clock = None                        # PacedSimClock of a simulated / replayed session (playback controls)

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def info(self) -> Dict:
        return {"running": self.running, "has_session": self.engine is not None,
                "options": asdict(self.options) if self.options else None, "label": self.label,
                "started_at": self.started_at, "finished_at": self.finished_at, "error": self.error,
                "account": self.account, "playback": self.playback_info(),
                "run_dir": str(self.engine.rec.dir) if self.engine else None}

    # ------------------------------------------------------------------ start / stop
    def start(self, raw: Dict) -> Dict:
        with self._lock:
            if self.running:
                raise ValueError("a session is already running - stop it first")
            o = SessionOptions.from_dict(raw)
            if o.demo:
                o.source, o.scenario, o.date, o.days = "sim", DEMO_DAY["scenario"], DEMO_DAY["date"], 1
                o.speed = DEMO_SPEED
                o.mode, o.strategy = "both", {}
                o.account = self._fresh_demo_account()
            if o.source not in ("sim", "yahoo", "cboe", "csv"):
                raise ValueError("source must be sim | yahoo | cboe | csv")
            run = {"ai_engine": o.ai, "num_days": 1, "monitor_log_every_s": 1800}
            risk: Dict = {}
            strat = dict({"mode": o.mode}, **(o.strategy or {}))
            self.clock = None
            if o.source == "sim":
                from spx_bot.data_input.simulated import SCENARIO_INFO, SCENARIOS
                if o.scenario not in SCENARIOS and o.scenario != "mixed":
                    raise ValueError(f"unknown scenario {o.scenario!r}")
                days = int(o.days or 1)
                if not 1 <= days <= 20:
                    raise ValueError("days must be 1-20")
                start = o.date or self._next_sim_day(o.account)
                # paced playback: the bot loop runs every simulated SECOND on a genuinely simulated
                # 1-second price path (Brownian bridge); as-fast-as-possible runs keep 10 s loops
                run.update(data_source="simulated", scenario=o.scenario, start_date=start, num_days=days,
                           loop_interval_s=DEMO_LOOP_S if o.demo else (1 if o.speed > 0 else 10))
                cfg = load_config(overrides={"run": run, "strategy": strat,
                                             "sim": {"intraminute": "bridge" if o.speed > 0 else "linear"}})
                clock = PacedSimClock(session_open(cfg.run.start), o.speed) if o.speed > 0 \
                    else SimClock(session_open(cfg.run.start))
                self.clock = clock if isinstance(clock, PacedSimClock) else None
                name = SCENARIO_INFO.get(o.scenario, {}).get("label", o.scenario)
                self.label = (f"Demo · {name} · {start}" if o.demo else f"Simulated · {name} · {start}") \
                    + (f" + {days - 1} day(s)" if days > 1 else "")
            elif o.source == "csv":
                path = self._csv_path(o.csv_file)
                with open(path, newline="", encoding="utf-8") as fh:
                    first = next(csv.DictReader(fh))
                run.update(data_source="historical_csv", csv_path=str(path), start_date=first["timestamp"][:10])
                risk["max_stale_data_s"] = 150
                cfg = load_config(overrides={"run": run, "strategy": strat, "risk": risk})
                clock = PacedSimClock(session_open(cfg.run.start), max(o.speed, 1.0))
                self.clock = clock
                self.label = f"Recorded · {path.name} ({first.get('source') or 'HISTORICAL'}) · {o.speed:g}x"
            else:
                mkt = MarketClock(15).now()
                start = mkt.date() if (is_trading_day(mkt.date()) and mkt.time() < time(16, 0)) \
                    else add_trading_days(mkt.date(), 1)
                src_id = "yahoo_delayed" if o.source == "yahoo" else "cboe_delayed"
                run.update(data_source=src_id, start_date=start.isoformat(), loop_interval_s=30)
                risk["max_stale_data_s"] = 240
                cfg = load_config(overrides={"run": run, "strategy": strat, "risk": risk})
                clock = None
                name = "Yahoo Finance" if o.source == "yahoo" else "Cboe"
                self.label = f"{name} delayed (real, ~15 min) · {start}"
            store, self.account = None, None
            if cfg.account.enabled:
                name = (o.account or (cfg.account.sim_account if o.source in ("sim", "csv")
                                      else cfg.account.live_account)).strip()
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
                    raise ValueError("account name: 1-64 letters, digits, '-', '_' or '.'")
                store = AccountStore(get_database(cfg.account.database_url), name, cfg.account.initial_balance,
                                     equity_every_s=cfg.account.equity_snapshot_s,
                                     save_market_data=cfg.account.save_market_data,
                                     market_data_every_s=cfg.account.market_data_every_s)
                self.account = {"name": name, "account_id": store.account_id}
            engine = build_engine(cfg, f"ui_{o.source}_{o.mode}", clock=clock, store=store)
            engine.session_label = self.label
            engine.always_fetch_market = True     # keep the Market Data page fresh all day
            self.engine, self.options, self.error, self.summary = engine, o, None, None
            self.started_at, self.finished_at = datetime.now(), None
            self.thread = threading.Thread(target=self._run, args=(engine, cfg), daemon=True, name="bot")
            self.thread.start()
            return self.info()

    @staticmethod
    def _fresh_demo_account() -> str:
        """Reset the demo account to the default balance (archives the old one; history is kept). If it still
        holds an open position (a demo stopped mid-trade), the reset is refused, so use the next demo account."""
        from spx_bot.persistence.store import AccountResetRefused, reset_account
        cfg = load_config()
        db = get_database(cfg.account.database_url)
        for i in range(1, 21):
            name = DEMO_ACCOUNT if i == 1 else f"{DEMO_ACCOUNT}-{i}"
            try:
                reset_account(db, name, cfg.account.initial_balance, f"RESET {name}")
                return name
            except AccountResetRefused:
                continue
        raise ValueError("every demo account has an open position - close them on the Account page first")

    def _run(self, engine: TradingEngine, cfg) -> None:
        try:
            self.summary = run_built_engine(engine, cfg)
            self._learn_after(engine, cfg)
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            self.error = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        finally:
            self.finished_at = datetime.now()

    def _learn_after(self, engine: TradingEngine, cfg) -> None:
        """After a session: run a learning cycle on the account's data (changes apply from the NEXT session)."""
        if self.options is not None and self.options.demo:
            return                   # the demo account stays on the default policy so every demo run is identical
        if engine.store is None or not (cfg.learning or {}).get("enabled", True)                 or not (cfg.learning or {}).get("auto_run_after_session", True):
            return
        try:
            from .learning_api import learn_for
            self.last_learning = learn_for(engine.store.account_name, "after session")
        except Exception as exc:  # noqa: BLE001 - learning never affects the session result
            self.last_learning = {"status": "ERROR", "message": str(exc)}

    def stop(self) -> Dict:
        if self.engine is not None and self.running:
            self.engine.stop_requested = True
            self.thread.join(timeout=20)
        return self.info()

    def send(self, cmd: Dict) -> Dict:
        if self.engine is None or not self.running:
            raise ValueError("no running session")
        if (cmd or {}).get("type") == "playback":
            return self.playback(cmd)
        return self.engine.controls.send(cmd)

    # ------------------------------------------------------------------ simulation playback
    SPEEDS = (1, 5, 10, 30, 60, 120, 450)

    def playback(self, cmd: Dict) -> Dict:
        """Pause / resume / change the speed of a simulated or replayed session's clock."""
        if self.clock is None:
            raise ValueError("playback controls are only available for simulated or recorded sessions")
        action = cmd.get("action")
        if action == "pause":
            self.clock.pause()
        elif action == "resume":
            self.clock.resume()
        elif action == "speed":
            sp = float(cmd.get("speed") or 0)
            if sp not in self.SPEEDS:
                raise ValueError(f"speed must be one of {self.SPEEDS}")
            self.clock.set_speed(sp)
        else:
            raise ValueError("action must be pause | resume | speed")
        return {"type": "playback", **self.playback_info()}

    def playback_info(self) -> Optional[Dict]:
        if self.clock is None:
            return None
        return {"speed": self.clock.speed, "paused": self.clock.paused, "speeds": list(self.SPEEDS)}

    def _next_sim_day(self, account: Optional[str]) -> str:
        """Simulated days continue where the simulation account left off (each run is a new market day)."""
        from datetime import date as _date
        from spx_bot.persistence.models import Account, DailyPerformance
        from sqlalchemy import func, select
        default = "2026-11-16"
        try:
            cfg = load_config()
            name = account or cfg.account.sim_account
            db = get_database(cfg.account.database_url)
            with db.read() as s:
                ids = [a.id for a in s.execute(select(Account).where(Account.name == name)).scalars()]
                last = s.scalar(select(func.max(DailyPerformance.trading_date))
                                .where(DailyPerformance.account_id.in_(ids))) if ids else None
        except Exception:  # noqa: BLE001
            return default
        if last is None:
            return default
        return add_trading_days(last if isinstance(last, _date) else _date.fromisoformat(str(last)), 1).isoformat()

    @staticmethod
    def _csv_path(name: Optional[str]) -> Path:
        if not name:
            raise ValueError("choose a recorded CSV file")
        p = (DATA_DIR / Path(name).name).resolve()
        if p.parent != DATA_DIR.resolve() or not p.exists():
            raise ValueError(f"CSV file not found in backend/data: {name}")
        return p

    @staticmethod
    def csv_files():
        return sorted(p.name for p in DATA_DIR.glob("*.csv")) if DATA_DIR.exists() else []
