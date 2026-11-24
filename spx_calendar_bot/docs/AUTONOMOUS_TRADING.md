# Autonomous trade decisions (AI mode)

In **AI mode** (`strategy.decision_mode: ai`, the default) the bot decides on its own:

- whether to open a **call calendar**, a **put calendar**, or **no trade**
- which strike and expiries to use, and how many contracts
- when to take profit, when to cut a loss early, and when to keep holding

No fixed dollar take-profit is used, and you do not choose calls or puts. The **Safety module keeps
the final authority**: every proposed order goes through the pre-trade checks, and the mandatory
protections are enforced by the execution engine before the AI is ever asked.

**Fixed-rules mode** (`decision_mode: rules`) is the earlier behaviour: you choose the sides, and
fixed take-profit / stop-loss percentages apply. Switch modes with `strategy.decision_mode` in
`config/default_config.yaml` (the app always uses AI mode). Only the operator can switch; the AI cannot.

Code:

- `backend/spx_bot/ai_optimization/decisions.py`: interface + rule-based engine
- `execution/engine.py`: `_ai_entry_step`, `_execute_entry`, `_manage_position`, `_ai_exit_advice`
- `execution/strategy.py`: `model_oracle`, `hold_outlook`, `evaluate_exit_hard`

Tests: `backend/tests/test_decisions.py`. Demo: `backend/scripts/demo_autonomous.py`.

## The workflow

1. **Data.** The bot fetches the delayed / simulated / replayed SPXW option chain. Every decision
   uses only data up to the current (simulated) minute; replayed data is played forward in time.
2. **Candidates.** For each side, the strategy builds the best calendar (sell 0DTE, buy 1DTE; call
   strike above SPX, put strike below) and checks the data quality, liquidity and price range.
3. **Analysis.** The decision engine receives the candidates plus market context: SPX move today,
   implied and realized volatility, expected move, time left, account equity and buying power,
   recent trades and the Safety limits.
4. **Decision.** CALL, PUT or NO TRADE, with the strike (from the candidates), contracts, an initial
   exit plan, the reasons, and each side's score.
5. **Safety.** Every check must pass: kill switch, pause, contracts, open positions, duplicates,
   limit price, max debit per trade, daily loss, buying power and account exposure. Otherwise no order.
6. **Execution.** One multi-leg paper order with the 3-second fill rule (ER-04).
7. **Monitoring.** Every loop: mark-to-market, mandatory limits, then the decision engine's exit
   advice. The model outlook is refreshed once a minute.
8. **Exit.** The bot closes when the decision engine (or a mandatory limit) says so.
9. **Recording.** The account balance, positions, daily report, and every decision with its reasons
   are saved to the database (`trade_decisions`, `positions.entry_reason` / `exit_detail`).

The bot holds **one position at a time** in AI mode, at most `ai_max_trades_per_day` (3) a day, and
waits `ai_reentry_cooldown_min` (15) minutes after a close.

## The rule-based decision engine (placeholder for the team's model)

It is transparent and explainable, and it does **not** claim to predict profitable trades. Its
numbers are model estimates: a Monte Carlo simulation of SPX valued with Black-Scholes, after the
bid/ask spread and fees. The dashboard labels them as estimates and shows actual results separately.

### Entry rules

| Step | Rule |
|---|---|
| Time | Needs at least 90 minutes before the forced exit; otherwise NO TRADE (the sold option needs time to decay) |
| Volatility | After 30 minutes of data: NO TRADE if realized volatility exceeds 1.25 × implied (calendars lose when SPX moves a lot). The model uses a blend of realized and implied volatility |
| Losses | After two losing trades in a row, wait 30 minutes |
| Score per side | The model's expected value for the best take-profit / stop-loss pair, plus a trend tilt: rising SPX favours the call calendar, falling SPX the put calendar |
| Decide | Best side if expected value ≥ `min_ev_usd` (0) and win chance ≥ `min_pop` (50%); else NO TRADE |
| Size | Contracts so the planned stop risks ≤ `ai_risk_per_trade_pct` (5%) of equity, then capped by the Safety limits (max contracts, max debit, buying power). If even one contract is too much: NO TRADE |

### Exit rules

Checked in order each loop, after the mandatory limits:

| Situation | Decision |
|---|---|
| Value fell to the AI stop (−25% / −30% / −40%, never looser than the hard stop) | CLOSE `AI_STOP_LOSS` |
| Target reached | CLOSE `AI_TAKE_PROFIT`, unless the model expects clearly more gain (> 2× the cost of closing, ≥ 60% chance): then HOLD and raise the target by 10 points |
| Gave back half of a meaningful peak gain | CLOSE `AI_TRAILING_STOP`, unless the model still gives ≥ 70% chance to finish in profit |
| In profit, < 60 min left, little left to earn | CLOSE `AI_TAKE_PROFIT` |
| Losing and < 20% modelled chance to recover | CLOSE early `AI_CUT_LOSS` |
| Otherwise | HOLD, with the model outlook as the reason |

## What the AI can never do

| Protection | Where it is enforced |
|---|---|
| Hard stop-loss: close if a calendar loses `risk.max_loss_pct_per_trade` (50%) of its debit | Execution engine, **before** asking the AI (`evaluate_exit_hard`) |
| Forced exit at 15:30 before the 4 PM settlement | Execution engine, before asking the AI |
| A stop looser than the hard stop | Execution engine clamps every exit-plan change |
| Contracts, max debit, daily loss, buying power, account exposure (`max_account_exposure_pct`, 60% of equity) | Safety pre-trade checks on every order |
| Kill switch; manual close at any time | Operator controls (unchanged) |
| Switching mode or raising its own risk (`decision_mode`, `ai_risk_per_trade_pct`, `ai_max_trades_per_day`, `use_model`) | Parameter validator: operator only |
| Placing an order after its own error | A failing decision engine means no trade; open positions stay protected by the mandatory limits |

The tests include a deliberately "greedy" engine that always buys, never sells, and tries to widen
its stop to 95%. All of its trades still end only by the hard stop or the forced exit, and its stop
is clamped to 50%.

## Plugging in the team's model

```python
# my_team/model.py
from spx_bot.ai_optimization.decisions import EntryPlan, ExitAdvice, TradeDecisionEngine

class TeamModel(TradeDecisionEngine):
    name, version = "TeamModel", "1"
    def decide_entry(self, ctx):   # ctx: EntryContext (candidates, market context, account, limits)
        ...                        # return EntryPlan("CALL" | "PUT" | "NO_TRADE", reasons, side=..., quantity=..., ...)
    def decide_exit(self, ctx):    # ctx: PositionContext (position, mark, P&L, model outlook, limits)
        ...                        # return ExitAdvice("HOLD" | "CLOSE", code, reasons)
```

Then set `run.decision_engine: "my_team.model:TeamModel"` in `config/default_config.yaml`. The
execution module does not change. `candidate.evaluate(vol_ratio, tp_grid, sl_grid)` gives the
team's model access to the Monte Carlo pricer if it wants it.

## Demonstration

```powershell
cd backend
python scripts\demo_autonomous.py          # one simulated day each: calm, normal, trend_up, trend_down, volatile
```

It prints each day's NO TRADE / CALL / PUT decisions and every trade with *why opened*, *why
closed* and P&L. A run over the five scenarios (simulated 2026-11-16) showed:

- profitable trades (trailing stops and a +$1,877 take-profit on the falling day)
- losing trades (AI stop-losses)
- early loss cuts
- many NO TRADE decisions (too early in the day, negative expected value, too little time left)
- calls chosen on the rising day and puts on the falling day

The total over the five simulated days was −$208. Simulated results show how the bot behaves; they
are not evidence that it is profitable on real markets.
