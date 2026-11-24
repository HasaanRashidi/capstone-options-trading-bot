# Strategy rules, defaults and assumptions

## 1. Sources

- **Supervisor Lecture 4 (the strategy).** Example: sell the 7710 call 0DTE and buy the 7710 call 1DTE. Call calendars go **above** SPX and put calendars go **below**, because OTM options have tighter bid/ask spreads and are more liquid. Lecture 4 names six parameters: TP, SL, time of entry, distance above or below SPX, DTE of the short leg and DTE of the long leg.
- **Lecture 3.** SPX options are European and cash-settled at the 4 PM close. The bot therefore never lets a short 0DTE leg reach settlement: it exits at 15:30.
- **PR1.** The bot must stop or skip rather than guess.
- **PR1 requirements.** ER-02 to ER-05 and CR-01 to CR-11.
- **PR2.** Python; Concept 2 with FSM ideas; AI tuning of parameters.

## 2. Rules implemented

**Contract selection** ([strategy.py](../backend/spx_bot/execution/strategy.py) `select_strike`)

- Expiries: short leg = trading day + `front_dte`; long leg = trading day + `back_dte` (SPXW daily expiries; holidays are skipped). For example, Friday 0DTE/1DTE gives Friday / Monday.
- Call strike: the **lowest listed strike ≥ SPX + offset**. Put strike: the **highest listed strike ≤ SPX − offset**.
- The strike must be listed in both expiries. Both legs use the same strike and right, so it is a true horizontal calendar.

**Entry**

The bot enters if all of these hold:

1. The time is inside [`entry_time`, `entry_time` + `entry_window_minutes`].
2. Both legs have fresh (≤ 5 s), non-crossed, non-missing quotes.
3. Each leg's bid/ask width is ≤ 25 % of its mid.
4. The calendar debit is positive and within [`min_debit`, `max_debit`].
5. Optional: front IV / back IV ≥ `min_iv_ratio`.
6. Optional: the strike is within `max_strike_distance_pct` of SPX.
7. The risk checks pass: no kill switch; no duplicate position; open positions < 2; debit × 100 × quantity ≤ $4,000; day P&L > −$2,000.

**Order tactics**

- Every order is one multi-leg combo order, so there is no legging risk.
- **Buy:** limit at mid, then mid + 0.05, then mid + 0.10, capped at the natural debit.
- **Exits:**
  - Take-profit exits work from mid downwards.
  - Urgent exits (SL, time, emergency) concede faster and cross the spread on the 3rd attempt.
  - Unfilled urgent exits are retried every loop until filled.
- Every attempt waits at most **3 s**, then cancels and confirms the final state (ER-04).

**Exit** (first rule that fires, checked every loop)

| Priority | Rule | Default |
|---|---|---|
| 1 | `TIME_EXIT`: on the short leg's expiry day at `exit_time` | 15:30 |
| 2 | `STOP_LOSS`: spread mid ≤ entry × (1 − SL) | SL 30 % |
| 3 | `STRIKE_BREACH` (optional): \|SPX − K\| / SPX > x | off |
| 4 | `TAKE_PROFIT`: spread mid ≥ entry × (1 + TP) | TP 25 % |
| — | `EMERGENCY_FLATTEN`: kill switch tripped and `flatten_on_halt` | on |
| — | `EXPIRY_SETTLEMENT`: fallback only, if a short leg could not be closed before 4 PM | — |

TP and SL are measured on the spread **mid price** relative to the **debit paid**, before fees. Reported P&L includes fees.

## 3. Defaults the reports did not specify (all configurable)

| Parameter | Default | Reason |
|---|---|---|
| `take_profit_pct` / `stop_loss_pct` | 0.25 / 0.30 | A common short-dated calendar range; the AI tunes it |
| `entry_time`, `entry_window_minutes` | 09:30, 390 (all day) | Entries from the open; for 0DTE short legs the window is always cut off at 15:25 (5 min before the 15:30 forced exit). Lecture example times were 9:30, 10:00 and 3 PM. Earlier version used 10:00-11:00 |
| `strike_offset_points` | 25 | Slightly OTM at SPX ≈ 7,700, per the lecture's "above/below SPX" |
| `front_dte` / `back_dte` | 0 / 1 | Lecture example |
| `exit_time` | 15:30 | 30 min of margin before PM settlement |
| `quantity` | 1 | Smallest risk |
| `fee_per_contract` | $1.10 | Approximate IBKR commission plus exchange fees; 4 contracts per round trip |
| Risk limits | see `config/default_config.yaml` | Safety; not AI-tunable |
| Error-rate rule | > 5 % over 60 s with ≥ 10 samples, or 3 consecutive failures | ER-03 does not define a minimum sample count; without one, a single error in a quiet minute would trip |

## 4. Simulator (SIMULATED data)

[spx_bot/data_input/simulated.py](../backend/spx_bot/data_input/simulated.py) models the market as follows:

- **Underlying:** SPX starts around 7,700 and follows geometric Brownian motion on a 1-minute grid. Realized volatility and drift are drawn per day, with an overnight gap between days.
- **Implied volatility:**
  - per-day base ATM IV of 11–18 %
  - a separate 0DTE premium
  - spot/vol correlation: IV rises when SPX falls
  - negative skew plus a small smile
  - small intraday noise
- **Prices:** Black-Scholes with r = 4 % and q = 1.3 %.
- **Quotes:** width 0.10 + 2 % of premium, with a 0.05 tick below $3 and 0.10 above.
- **Scenarios:** `normal`, `calm`, `trend_up`, `trend_down`, `volatile` and `faults`. The `faults` scenario has stale data at 10:20, a disconnect from 11:30 to 11:32, and random missing or crossed quotes.

**PaperBroker fill model.**

- A marketable order fills immediately at the natural price.
- A limit between mid and natural fills with a probability of 20–80 % per second.
- A limit worse than mid never fills.
- The whole quantity fills at once (no partial fills).

## 5. Limitations (state these honestly in the presentation)

- Simulated prices are a model and are **not** evidence of profitability; P&L figures only demonstrate mechanics. The 10-day sample is net negative.
- Calendar-time Black-Scholes overweights overnight time decay (weekend 1DTE legs are priced high). There is no jump risk and no event days such as FOMC (Lecture 2 shows options get expensive then); the `volatile` scenario is a rough proxy.
- Early-close days (1 PM) are not modelled. Only regular trading hours are traded.
- PaperBroker fills ignore queue position and size. IBKR paper fills are also simulated, as PR2 notes.
- The IBKR adapter is untested.
- All times are US/Eastern, which matches Ontario, so a local clock is correct.
