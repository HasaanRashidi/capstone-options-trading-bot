"""Trading & Execution Module (Part 4).

Import the engine explicitly:  from spx_bot.execution.engine import TradingEngine
(kept out of this __init__ to avoid a circular import with spx_bot.performance.recording).
"""
from spx_bot.execution.broker import Broker, BrokerError, PaperBroker
from spx_bot.execution.order_manager import OrderManager, SlotState, StateMachine
from spx_bot.safety import (ErrorRateMonitor, KillSwitch, LiveTradingBlocked, RateLimiter,
                   RiskManager, assert_paper_account, assert_paper_environment)
from spx_bot.execution.strategy import CalendarSpreadStrategy, EntryDecision, ExitDecision

__all__ = ["Broker", "BrokerError", "PaperBroker", "OrderManager", "SlotState",
           "StateMachine", "ErrorRateMonitor", "KillSwitch", "LiveTradingBlocked",
           "RateLimiter", "RiskManager", "assert_paper_account", "assert_paper_environment",
           "CalendarSpreadStrategy", "EntryDecision", "ExitDecision"]
