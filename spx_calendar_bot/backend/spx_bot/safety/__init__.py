"""
Safety & risk management module.

    guards.py      paper-only guards (config + connected account)
    monitors.py    rate limiter, API error-rate monitor, kill switch
    pre_trade.py   pre-trade checks before every order
    parameters.py  validation of AI / manual parameter changes
"""
from spx_bot.safety.guards import (IBKR_LIVE_PORTS, IBKR_PAPER_PORTS, LiveTradingBlocked,
                                   assert_paper_account, assert_paper_environment)
from spx_bot.safety.monitors import ErrorRateMonitor, KillSwitch, RateLimiter
from spx_bot.safety.parameters import (AI_TUNABLE_PARAMS, INTEGER_PARAMS, MAX_STEP, ParameterSafetyValidator,
                                       ParamValidation)
from spx_bot.safety.pre_trade import RiskManager

__all__ = ["IBKR_LIVE_PORTS", "IBKR_PAPER_PORTS", "LiveTradingBlocked", "assert_paper_account",
           "assert_paper_environment", "ErrorRateMonitor", "KillSwitch", "RateLimiter", "AI_TUNABLE_PARAMS",
           "INTEGER_PARAMS", "MAX_STEP", "ParameterSafetyValidator", "ParamValidation", "RiskManager"]
