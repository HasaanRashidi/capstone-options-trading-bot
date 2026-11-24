"""
spx_bot -- SPX calendar spread paper-trading bot (ENGR4111U capstone, group G34-4-5).

This package contains Part 4, the Trading & Execution Module, plus the
interfaces the other modules plug into:
    spx_bot.data_input          Data Input Module interface + simulated / CSV sources
    spx_bot.execution     strategy, risk/safety, order manager, paper broker, engine
    spx_bot.ai_optimization.offline  AI Optimization Module interface (parameter recommendations)
    spx_bot.performance.recording     Output & Performance Module interface (trade logs, datasets)

PAPER TRADING ONLY.
"""
__version__ = "0.1.0"
