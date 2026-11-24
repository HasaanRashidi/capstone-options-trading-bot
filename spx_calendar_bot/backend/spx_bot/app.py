"""
Composition root: builds the engine from configuration. This is the ONE place
that decides which data source and broker are used -- switching to IBKR later
means changing `run.data_source` / `run.broker` in the config, not the code.
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from typing import Dict, Optional

from spx_bot.ai_optimization.decisions import make_decision_engine
from spx_bot.ai_optimization.engine import make_ai_engine
from spx_bot.ai_optimization.offline import AIRecommendationProvider, ParameterProvider, StaticParameterProvider
from pathlib import Path

from spx_bot.execution.controls import QueueControlChannel
from spx_bot.performance.analyzer import DefaultPerformanceAnalyzer
from spx_bot.core.clock import Clock, MarketClock, RealClock, SimClock
from spx_bot.core.config import PROJECT_ROOT, AppConfig
from spx_bot.data_input.base import MarketDataProvider
from spx_bot.execution.broker import Broker, PaperBroker
from spx_bot.execution.engine import TradingEngine
from spx_bot.core.market_calendar import next_trading_days, session_open
from spx_bot.performance.recording import TradeRecorder


def setup_console_logging(verbose: bool = False) -> None:
    log = logging.getLogger("spx_bot")
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    if not any(isinstance(h, logging.StreamHandler) and getattr(h, "_spx", False) for h in log.handlers):
        h = logging.StreamHandler(sys.stdout)
        h._spx = True
        h.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(h)
    log.propagate = False


def make_clock(cfg: AppConfig) -> Clock:
    if cfg.run.data_source == "ibkr":
        return RealClock()
    if cfg.run.data_source in ("cboe_delayed", "yahoo_delayed"):
        return MarketClock(delay_minutes=cfg.run.data_delay_minutes)
    return SimClock(session_open(cfg.run.start) if cfg.run.start else datetime.now())


def make_data_provider(cfg: AppConfig, clock: Clock) -> MarketDataProvider:
    src = cfg.run.data_source
    if src == "simulated":
        from spx_bot.data_input.simulated import SimulatedSPXProvider
        return SimulatedSPXProvider(clock, cfg.sim, scenario=cfg.run.scenario, seed=cfg.run.seed)
    if src == "historical_csv":
        from spx_bot.data_input.historical_csv import CSVReplayProvider
        return CSVReplayProvider(cfg.run.csv_path, clock)
    if src == "yahoo_delayed":
        from spx_bot.data_input.yahoo_delayed import YahooDelayedProvider
        return YahooDelayedProvider(clock, delay_minutes=cfg.run.data_delay_minutes,
                                    refresh_s=cfg.run.delayed_refresh_s)
    if src == "cboe_delayed":
        from spx_bot.data_input.cboe_delayed import CboeDelayedProvider
        return CboeDelayedProvider(clock, delay_minutes=cfg.run.data_delay_minutes,
                                   refresh_s=cfg.run.delayed_refresh_s)
    if src == "ibkr":
        from spx_bot.data_input.ibkr_adapter import IBKRMarketDataProvider
        return IBKRMarketDataProvider(cfg.env, clock)
    raise ValueError(src)


def make_broker(cfg: AppConfig, data: MarketDataProvider, clock: Clock,
                broker_kwargs: Optional[Dict] = None) -> Broker:
    if cfg.run.broker == "paper_sim":
        return PaperBroker(data, clock, fee_per_contract=cfg.risk.fee_per_contract,
                           seed=cfg.run.seed + 1, **(broker_kwargs or {}))
    if cfg.run.broker == "ibkr_paper":
        from spx_bot.data_input.ibkr_adapter import IBKRPaperBroker
        return IBKRPaperBroker(cfg.env, clock, fee_per_contract=cfg.risk.fee_per_contract)
    raise ValueError(cfg.run.broker)


def make_param_provider(cfg: AppConfig) -> ParameterProvider:
    if cfg.run.ai_params_file:
        return AIRecommendationProvider(cfg.strategy, cfg.run.ai_params_file, cfg.param_bounds)
    return StaticParameterProvider(cfg.strategy)


def build_engine(cfg: AppConfig, run_name: str = "run",
                 params_provider: Optional[ParameterProvider] = None,
                 broker_kwargs: Optional[Dict] = None, clock: Optional[Clock] = None,
                 store=None) -> TradingEngine:
    """`store`: optional spx_bot.persistence.AccountStore -> trades are booked to a persistent account."""
    clock = clock or make_clock(cfg)
    data = make_data_provider(cfg, clock)
    broker = make_broker(cfg, data, clock, broker_kwargs)
    out = Path(cfg.run.output_dir)
    recorder = TradeRecorder(str(out if out.is_absolute() else PROJECT_ROOT / out), run_name)
    ai = make_ai_engine(cfg.run.ai_engine, cfg.run.ai_params_file)
    controls = QueueControlChannel()                       # API / frontend -> bot commands
    perf = DefaultPerformanceAnalyzer(cfg.run.account_capital)
    engine = TradingEngine(cfg, data, broker, params_provider or make_param_provider(cfg), recorder, clock,
                           ai_engine=ai, controls=controls, performance=perf)
    engine.store = store
    engine.decider = make_decision_engine(cfg.run.decision_engine)
    return engine


def run_engine(cfg: AppConfig, run_name: str = "run",
               params_provider: Optional[ParameterProvider] = None,
               broker_kwargs: Optional[Dict] = None, clock: Optional[Clock] = None) -> Dict:
    """Build, start, run all configured days, write the summary, clean up."""
    return run_built_engine(build_engine(cfg, run_name, params_provider, broker_kwargs, clock), cfg)


def run_built_engine(engine: TradingEngine, cfg: AppConfig) -> Dict:
    try:
        engine.start()
        summary = engine.run(next_trading_days(cfg.run.start, cfg.run.num_days))
        summary["scenario"] = cfg.run.scenario if cfg.run.data_source == "simulated" else None
        engine.rec.write_summary(summary)
        return summary
    finally:
        engine.shutdown()
        engine.rec.close()
