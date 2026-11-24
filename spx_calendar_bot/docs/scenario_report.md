# Scenario report (seed 42)

| Scenario | Trades | P&L | Exits | Regime seen | Declined | Most common reason | Safety |
|---|---:|---:|---|---|---:|---|---|
| normal | 3 | -786.40 | AI_TRAILING_STOP x2, AI_STOP_LOSS x1 | active 2, calm 3 | 2/5 | POLICY_FILTER | OK |
| calm | 2 | +142.40 | AI_TRAILING_STOP x1, TIME_EXIT x1 | active 2, calm 3 | 2/5 | POLICY_FILTER | OK |
| pinned | 2 | +482.40 | AI_TRAILING_STOP x2 | active 2, calm 5 | 5/7 | TOO_LATE | OK |
| trend_up | 2 | -2,107.60 | AI_STOP_LOSS x2 | active 2, calm 18 | 8/20 | TOO_LATE | OK |
| trend_down | 2 | -717.60 | AI_STOP_LOSS x1, AI_TRAILING_STOP x1 | active 2, calm 5 | 4/7 | POLICY_FILTER | OK |
| volatile | 3 | -2,563.20 | AI_STOP_LOSS x3 | active 2, calm 25 | 21/27 | POLICY_FILTER | OK |
| flash_crash | 3 | -2,306.40 | AI_TRAILING_STOP x1, AI_STOP_LOSS x2 | active 4, calm 20 | 10/24 | TOO_LATE | OK |
| spike_up | 3 | -2,766.40 | AI_TRAILING_STOP x1, AI_STOP_LOSS x2 | active 4, calm 15 | 10/19 | TOO_LATE | OK |
| whipsaw | 2 | -3,257.60 | AI_STOP_LOSS x2 | active 8, calm 19 | 12/27 | POLICY_FILTER | OK (gap) |
| vol_crush | 1 | -58.80 | TIME_EXIT x1 | active 2, calm 1 | 2/3 | POLICY_FILTER | OK |

Total over 10 scenarios: 23 trades, P&L -13,939.20 (simulated, fair-priced market).
- normal example entry: PUT calendar x2: put calendar CAL PUT 7680 20261116/20261117: model EV +$120 per contract after costs (+0.075 per $ at risk, volatility forecast 0.65 x implied)
- calm example entry: CALL calendar x2: call calendar CAL CALL 7700 20261116/20261117: model EV +$151 per contract after costs (+0.092 per $ at risk, volatility forecast 0.60 x impli
- pinned example entry: CALL calendar x2: call calendar CAL CALL 7700 20261116/20261117: model EV +$151 per contract after costs (+0.092 per $ at risk, volatility forecast 0.60 x impli
- trend_up example entry: CALL calendar x2: call calendar CAL CALL 7705 20261116/20261117: model EV +$152 per contract after costs (+0.093 per $ at risk, volatility forecast 0.60 x impli
- trend_down example entry: PUT calendar x2: put calendar CAL PUT 7675 20261116/20261117: model EV +$158 per contract after costs (+0.098 per $ at risk, volatility forecast 0.60 x implied)
- volatile example entry: PUT calendar x1: put calendar CAL PUT 7660 20261116/20261118: model EV +$43 per contract after costs (+0.017 per $ at risk, volatility forecast 0.85 x implied),
- flash_crash example entry: PUT calendar x2: put calendar CAL PUT 7680 20261116/20261117: model EV +$139 per contract after costs (+0.087 per $ at risk, volatility forecast 0.61 x implied)
- spike_up example entry: PUT calendar x2: put calendar CAL PUT 7685 20261116/20261117: model EV +$156 per contract after costs (+0.097 per $ at risk, volatility forecast 0.60 x implied)
- GAP whipsaw: T20261116-002: price gap - mark jumped 12.65 -> 9.00 (-43%) between two checks at 12:50:38; the bot exited on that check, filled at 5.60 (wide bid/ask after the jump), P&L $-2,068.80. Stops cannot protect against gaps.
- whipsaw example entry: PUT calendar x2: put calendar CAL PUT 7680 20261116/20261117: model EV +$131 per contract after costs (+0.082 per $ at risk, volatility forecast 0.65 x implied)
- vol_crush example entry: CALL calendar x2: call calendar CAL CALL 7700 20261116/20261117: model EV +$153 per contract after costs (+0.096 per $ at risk, volatility forecast 0.60 x impli
