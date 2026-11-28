"""
spx_bot -- SPX calendar spread paper-trading bot (ENGR4111U capstone, group G34-4-5).

This package is the complete system - market data, the AI decision and learning engine, trading &
execution, safety, performance recording and the web API - organised as modules:
    spx_bot.data_input          Data Input Module interface + simulated / CSV sources
    spx_bot.execution     strategy, risk/safety, order manager, paper broker, engine
    spx_bot.ai_optimization.offline  AI Optimization Module interface (parameter recommendations)
    spx_bot.performance.recording     Output & Performance Module interface (trade logs, datasets)

PAPER TRADING ONLY.
"""
__version__ = "0.1.0"
