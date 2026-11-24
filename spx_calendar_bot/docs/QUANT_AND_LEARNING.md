# Quantitative models and evidence-based learning

The bot now learns from experience. Every trade and every **opportunity** it could have taken is
recorded with its market conditions and its actual price path. After each session, a learning
cycle analyses why trades won or lost and proposes a better policy. The proposal is adopted
**only** if it beats the current policy on unseen later days with statistical significance, and
stays inside the Safety limits. Nothing is changed after a single loss, and nothing is changed
without evidence.

| Code | Contents |
|---|---|
| `backend/spx_bot/quant/greeks.py` | Black-Scholes-Merton Greeks, calendar Greeks, forward volatility, realized volatility, exact P&L attribution |
| `quant/stats.py` | Sharpe, Sortino, drawdown, VaR/CVaR, t-intervals, day-blocked bootstrap, Bayesian updates, Kelly sizing |
| `quant/features.py` | the features describing an opportunity (used identically live and in training) |
| `quant/backtest.py` | path-based backtest of entry/exit policies with realistic costs |
| `quant/ml.py` | regularised logistic regression (scikit-learn), stored as plain numbers |
| `quant/learning.py` | the learning cycle: split, ML, optimisation, validation, walk-forward, decision, registry |
| `quant/analysis.py` | post-trade attribution ("why did this trade win or lose") |
| `ai_optimization/quant_engine.py` | `QuantDecisionEngine`: trades exactly the validated policy (default engine) |
| `api/learning_api.py` | `GET /api/learning`, `POST /api/learning/run` |
| `GET /api/learning` | everything below as JSON (the app itself hides these details) |
| `scripts/learning_cycle_demo.py` | reproducible end-to-end demonstration |
| `tests/test_quant.py` | Greeks vs finite differences, attribution, statistics, Kelly, backtest, ML, learning rules |

## 1. Quantitative finance

**Black-Scholes-Merton** (European options, continuous dividend yield; SPX options are European
and cash-settled):

- d₁ = [ln(S/K) + (r − q + σ²/2)T] / (σ√T), d₂ = d₁ − σ√T
- C = S e^(−qT) N(d₁) − K e^(−rT) N(d₂); P = K e^(−rT) N(−d₂) − S e^(−qT) N(−d₁)
- **Implied volatility** is found by solving the formula for σ from a market mid price (bisection).

**Greeks** (closed form, verified against finite differences in the tests):

- Δ: call = e^(−qT) N(d₁), put = −e^(−qT) N(−d₁)
- Γ = e^(−qT) n(d₁) / (Sσ√T)
- Vega = S e^(−qT) n(d₁) √T (reported per volatility point)
- Θ: per calendar day

**Calendar Greeks** = back leg − front leg, in dollars (×100 × contracts). Near the money a long
calendar is:

- **theta-positive**: the sold 0DTE option decays faster;
- **vega-positive**: long the later expiry's volatility;
- **gamma-negative**: big SPX moves hurt.

The dashboard shows live theta, vega, delta and both IVs for the open position.

**Volatility analysis:**

- implied volatility of each leg, and the front/back ratio and slope (term structure);
- **forward volatility** between the two expiries, σ_f→b = √((σ_b²T_b − σ_f²T_f)/(T_b − T_f));
- today's **realized volatility** (annualised standard deviation of log returns);
- realized ÷ implied, plus the change in each leg's IV between entry and exit (in the attribution).

**Expected value after costs:** a Monte Carlo simulation (2,000 lognormal SPX paths, both legs
revalued with Black-Scholes) applies the policy's exits and charges half the bid/ask spread plus
$4.40 commissions. It returns win probability, EV, average win/loss and P(take-profit / stop).
The volatility forecast used is ½ realized + ½ implied (implied only for the first 30 minutes),
clipped to 0.6–1.2 × implied.

**Position sizing: Kelly criterion.** For a bet that wins W or loses L per contract with
probability p, the log-wealth-optimal size is c* = B(pW − (1 − p)L)/(W·L) contracts for bankroll
B. The bot uses **half Kelly**, because inputs are estimates. It trades nothing if full Kelly is
below one contract (edge too small), and is then capped by the 5% risk budget and the Safety
limits.

**Risk metrics:**

| Metric | Definition |
|---|---|
| Sharpe | mean / standard deviation of daily returns × √252 |
| Sortino | mean / downside deviation × √252 |
| Max drawdown | largest peak-to-trough fall |
| VaR / CVaR 95% | historical, per trade |
| Expectancy | mean P&L per trade with a Student-t 95% confidence interval |
| Profit factor | gross profit / gross loss |

**Optimisation:** strike selection (the strategy's ±15-point search), expiries (Lecture-4 0DTE/1DTE),
entry filters (EV threshold, ML threshold) and exits (take-profit, stop-loss, trailing stop) are
chosen by the walk-forward procedure below.

### Limitations of the models (documented on purpose)

- **Black-Scholes:** constant volatility per option, lognormal returns (no jumps or fat tails),
  constant rates and dividends. 0DTE options have a steep, fast-moving smile, so Greeks become
  unstable in the last minutes. This is one reason for the mandatory 15:30 exit.
- **Monte Carlo EV:** IV is held fixed along each path, and the volatility forecast is a simple blend.
- **Backtest:** prices are checked every 2 minutes, so very short spikes can be missed. Fills
  assume entry/exit at mid ± 25% of the bid/ask width.
- **Simulator:** prices are fair by construction, so simulated results show how the method works,
  not real-market profitability.

## 2. What is recorded (database)

| Table | Contents |
|---|---|
| `positions` | every trade: entry features (Greeks, IVs, regime), market at the close (`exit_features`), `analysis` (attribution + main driver), entry/exit reasons, decision with model estimates, P&L |
| `opportunities` | every 10 minutes, each side's best calendar: features known at that minute, and its actual mid/width every 2 minutes until the 15:30 exit. Unbiased: recorded whether or not the bot traded it. Only *complete* paths are used |
| `trade_decisions` | every CALL / PUT / NO TRADE and HOLD / CLOSE, with reasons and scores |
| `model_versions` | every proposal: policy, previous policy, ML coefficients, train/validation/test and walk-forward metrics, pass/fail reasons, explanation, data window. Status ACTIVE / REJECTED / RETIRED |
| `learning_runs` | every learning run: trigger, data size, status, full analysis summary |

All of it persists across restarts. Data accumulates per account name (`paper-sim` for simulated
data, `paper-live` for real delayed data), so simulated and real experience never mix.

## 3. Learning from trades

**Why did a trade win or lose?** Full-revaluation attribution, one factor at a time (exact, unlike
a Taylor expansion, which fails for 0DTE gamma):

- **direction** = V(S₁, t₀, σ₀) − V(S₀, t₀, σ₀)
- **time** = V(S₁, t₁, σ₀) − V(S₁, t₀, σ₀)
- **front vol** and **back vol**: each leg's IV change
- **model residual**: market price change minus model change (smile, quote effects)
- **costs**: bid/ask paid plus commissions

The components add up exactly to the realized P&L. The largest negative component is named as
the main reason for a loss (e.g. "SPX moved +45 pts = 1.8 × the expected move away from the
strike").

**Which conditions favour calls or puts?** A Bayesian Beta-Binomial win rate per regime: side ×
trend relative to the strike side × volatility regime (realized < or ≥ 0.8 × implied). Each regime
gets a Beta(2,2) prior, a posterior mean, a 90% credible interval and P(win rate > 50%). Mean P&L
per side uses a Normal-Inverse-Gamma posterior that shrinks small samples toward zero, so a few
lucky trades do not count as an edge.

**Supervised ML:** a regularised **logistic regression**, P(standard trade is profitable | features),
on 12 standardised features:

- trend alignment and moneyness, both in expected moves
- realized/implied volatility, IV ratio and term slope
- cost ratio
- theta, vega and gamma risk per $
- minutes left
- model EV

**Why not something bigger:** with tens to thousands of correlated samples, tree ensembles,
neural networks or reinforcement learning would memorise noise. A linear model with L2
regularisation is interpretable (the dashboard shows each coefficient), calibrated, and hard to
overfit. Online updating happens through the regular re-fitting after each session. Contextual
bandits were not used: exploration (deliberately taking bad trades to learn) is not justified when
the full price path of every *untaken* opportunity is already recorded. The backtest can evaluate
any policy on them without risking money.

### Adapting to the market: regimes, strikes and expiries

The bot does not use one set of parameters for every market.

- **Regime.** At each decision it classifies the market from data known at that moment: *calm* when
  today's realized volatility is below 0.8 × the options' implied volatility (after 30 minutes of
  data), otherwise *active*. Each regime has its own policy (take-profit, stop, trailing, EV
  filter, ML threshold, maximum realized/implied ratio). Default (version 0): calm = +25% / −30% with
  trailing; active = +20% / −25% with trailing, positive volatility-adjusted EV required, and trading
  allowed up to realized/implied 2.5. Every decision states the regime and which settings it used.
- **Strike and expiry search.** Instead of a fixed 25 points from SPX, each side tries 5, 15, 25 and
  35 points and a 1- or 2-day long leg. It keeps the tradable calendar with the highest Monte Carlo
  expected value per $ at risk (after bid/ask and fees), using the current volatility forecast. On
  quiet days near strikes win; on busy days farther ones do.
- **Learning per regime.** The policy search optimises the calm policy and then the active policy
  (coordinate search) on the same recorded opportunities. Adoption rules are unchanged: an update
  is used only if it beats the current policy on later unseen days, and both regimes stay inside
  the Safety bounds.
- **When it does not trade** it says why, e.g. *"no calendar passes the active-market policy: best
  volatility-adjusted EV −0.03 per $ (needs ≥ 0)"*.

## 4. The learning cycle and protection against false learning

1. **Minimum data:** ≥ 12 trading days and ≥ 150 complete opportunities. Otherwise status
   INSUFFICIENT_DATA, and nothing changes.
2. **Chronological split by trading day:** 60% train | 20% validation | 20% test. Splitting by day
   keeps correlated intraday samples together. The test days are the most recent and are not
   used until the final check.
3. **No look-ahead or leakage:**
   - features use only data up to the decision minute;
   - labels come from each opportunity's own future path;
   - the ML model is fitted on train only for validation, and on train + validation only for the test;
   - the backtest trades sequentially (one position, cooldown, max 3 per day) and only takes
     opportunities that exist after the previous exit.
4. **Realistic costs:** entry at mid + 25% of the width, exit at mid − 25%, $4.40 commissions per
   calendar, the 50% hard stop.
5. **Search:** 108 candidate policies (TP 15/25/40% × SL 20/30/40% × trailing on/off × EV filter
   none/≥0/≥0.02 per $ × ML filter on/off, the last only if the ML model beat the base rate on
   validation). They are ranked by mean daily P&L on **train**; the top 3 are compared on
   **validation**.
6. **Test:** the chosen candidate vs the **current** policy vs the **fixed baseline** (original
   rules: first tradable calendar, +25%/−30%) on the unseen test days. Significance uses a paired,
   **day-blocked bootstrap** of the daily P&L difference (one-sided p-value).
7. **Walk-forward:** expanding window, re-selected every 3 days, tested on the next 3. The total
   is reported for the re-selected, current and baseline policies.
8. **Adoption rules (all must pass):**
   - differs from the current policy;
   - at least 8 test trades;
   - beats the current policy on test with p ≤ 0.10;
   - beats the baseline;
   - drawdown not materially worse;
   - walk-forward not worse;
   - take-profit and stop inside the Safety bounds (stop ≤ 50% hard stop).
9. **Registry:** accepted becomes ACTIVE (the previous one is RETIRED) and is used from the
   **next** session. Rejected proposals are stored with the failed rules.

The tests prove the rules work both ways:

- 5 days of data: INSUFFICIENT_DATA, nothing changes;
- coin-flip data: REJECTED;
- data with a real relationship (low realized/implied volatility → calendars profit): the ML
  learns `rv_iv` as the top feature, the update passes on later unseen days and is adopted, and
  the live engine applies it;
- a second run on the same data finds nothing better and changes nothing.

## 5. What learning can never do

- Change risk limits, the account, the trading code, or enable real-money execution.
- Switch decision mode or raise its own risk budget (operator-only parameters).
- Bypass the Safety module. Every order still passes all pre-trade checks; the hard stop and
  15:30 exit are enforced by the execution engine before any decision engine is asked.
- Adopt anything mid-session: a new policy is loaded only when the next session starts.

## 6. Running it

```powershell
cd backend
pip install -r requirements.txt                        # now includes scipy, scikit-learn, pandas
python scripts\learning_cycle_demo.py                  # ~10 min: 30 simulated days, learning cycle, 8 later days
python -m unittest tests.test_quant -v
```

The app does not show these details (users see results only). `GET /api/learning?account=paper-sim` returns:

- the active model;
- the trades and opportunities analysed;
- the current policy and ML coefficients;
- the risk metrics;
- why trades won or lost;
- the Bayesian regime table;
- performance by model version;
- every update, with its test evidence and pass/fail rules;
- the run history.

*Run learning cycle now* starts one manually.

**Honest expectation:** one real trading day adds about 50 opportunities. Meaningful learning on
real data therefore needs about 3 weeks of recorded sessions. Until then the system correctly
reports INSUFFICIENT_DATA and keeps the default policy.
