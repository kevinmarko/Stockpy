# Signal: `pairs_trading`

**File:** `signals/pairs_trading.py`  
**Default weight:** Advisory Analytics (Standalone Strategy)  
**Score range:** `[-1.0, +1.0]` (Position state: Long Y / Short X = +1.0, Short Y / Long X = -1.0, Cash = 0.0)  
**Regime gate:** Cointegration test (ADF p < 0.10) + Faber SMA-200 market trend filter on SPY  
**Validation Strategy ID:** `pairs_trading` (`scripts/refresh_validations.py`)  

---

## Academic Basis

Statistical arbitrage via pairs trading rests on the concept of **cointegration** established by Nobel laureates Robert Engle and Clive Granger (1987):

$$\text{Spread } u_t = \log y_t - (\alpha + \beta \log x_t) \sim I(0)$$

Even if two individual log price series are non-stationary $I(1)$ random walks, an economically cointegrated pair shares a stationary equilibrium relationship.

### 1. Recursive hedge ratio (rebuilt 2026-12-28)
A static regression over full history looks ahead and misses slow drift in the relationship. The hedge
ratio is a forward recursion (a Kalman filter whose prior covariance is the last posterior divided by a
fixed forgetting factor):

$$\log y_t = \alpha_t + \beta_t\,(\log x_t - \log x_0) + v_t, \qquad P_{t|t-1} = P_{t-1} / 0.998$$

- **Forgetting factor 0.998 per bar**, an effective memory of 500 bars. That is long against a 5-60 day
  half-life, so $\alpha$ and $\beta$ follow drift and leave the spread alone. It was not tuned on returns.
- **Scale.** Only the ratio of the state covariance to the observation noise matters, so the noise is fixed at
  1 and the starting covariance is diffuse ($10^6$). The estimate is then discounted least squares. Both logs are
  anchored at the first bar, so multiplying a price by a constant (a split, a currency) changes only $\alpha$.
- **$\beta$ is a dollar ratio:** dollars of X that hedge one dollar of Y. It is NaN until X has moved.
- `KalmanHedgeRatio` (whole history) runs `KalmanHedgeRatioTracker` (one bar at a time), so they agree exactly.
  Both take prices. A bar with a missing or non-positive price is dropped, never filled.

The **spread is the one-step-ahead innovation**: today's $\log y$ minus the prediction from yesterday's state. It is in
log units (0.01 is about 1%). The first 250 bars, counted from X's first move, are burn-in: no spread, z-score, half-life, ADF value or position.

### 2. Half-life of mean reversion
The half-life $-\ln 2 / \ln(1+\lambda)$ comes from the AR(1) regression $\Delta u_t = c + \lambda u_{t-1}$. It is refitted at
every bar on the post-burn-in spread so far, once that holds 250 bars, and sets only the z-score window
($2 \times$ the half-life, with the half-life held to 5-60 days). A spread that does not mean-revert has no half-life, so no
z-score and no position; it used to be given an invented 20 days.

**The reading is biased low for slow pairs.** The adapting hedge ratio absorbs part of every gap, so the spread closes
faster than the pair does. On 756 simulated bars a true 20 days reads about 16, 40 reads 26 and 60 reads 32, and two unrelated
walks read about 48. `analyze_pair` therefore calls a half-life tradeable only while the cointegration check also passes.

---

## Signal Mechanics & State Machine

```
Spread: u_t = log y_t - (alpha_{t-1} + beta_{t-1} * (log x_t - log x_0))
Z-Score: Z_t = (u_t - rolling_mean(u_t)) / rolling_std(u_t)
Cointegration p-value: rolling_adf_pvalue(u_t, window=250)
```

The p-value is an ADF test with a constant and one lagged difference, read against the **Engle-Granger** critical
values for two series (`mackinnonp(stat, 'c', N=2)`), because the spread is the residual of an estimated regression.

**Minimum history: 500 bars** (`MIN_HISTORY_BARS`: 250 of burn-in, then 250 for the first half-life and p-value). With
fewer, every statistic is NaN and the position is 0. `pairs_ondemand.py` fetches 756 bars and answers "insufficient
aligned history" below 500; a scan leaves short symbols out and lists them in `short_history`.

### Pair screening

`find_cointegrated_pairs` tests log prices in both directions and takes $p = \min(1, 2\min(p_{xy}, p_{yx}))$. The threshold
(0.05) is a false-discovery rate: Benjamini-Hochberg over every pair actually tested. The 5-60 day half-life filter and
`max_pairs` apply only to what survives. `Pair.p_value` is the two-direction p-value, `Pair.adjusted_p_value` the corrected
one, `ticker1` the regressed leg (Y). A pair needs 250 common bars to be tested.

### State Machine Rules:

| Event | Condition | Action |
|---|---|---|
| **Long Spread Entry** | $Z_t < -2.0$ | Long \$1 of Y, short \$$\beta_t$ of X (scaled to gross 1) |
| **Short Spread Entry** | $Z_t > +2.0$ | Short \$1 of Y, long \$$\beta_t$ of X (scaled to gross 1) |
| **Mean Reversion Exit** | $Z_t$ crosses 0.0 | Close positions (Cash) |
| **Cointegration Break Exit** | Rolling ADF $p > 0.10$ | Emergency close (Cointegration broken) |
| **Stop Loss Exit** | $\|Z_t\| > 4.0$ | Hard stop exit to prevent divergence runaway |

**Entry is gated by the exit conditions (2026-11-30).** A new position needs the cointegration
intact (rolling ADF $p \le 0.10$) **and** the spread inside the stop ($\|Z_t\| < 4.0$).
Before, the entry only looked at $\|Z_t\| > 2.0$, so a bar with a broken ADF or $\|Z_t\| > 4.0$
entered and the very next bar exited on the same condition, flipping every bar and paying
turnover each time. After a **stop-loss exit** the pair stays flat until $\|Z_t\|$ is back
inside the entry band ($< 2.0$), so a spread falling from beyond the stop to just inside it
does not re-enter immediately. Normal round trips (enter at $\|Z_t\| > 2.0$ with $p \le 0.10$,
exit on the 0-cross) are unchanged. A bar with no z-score or p-value closes the position (since 2026-12-28; it used to
return after the gap without passing the entry gate). The state machine is the pure function
`signals/pairs_trading.py::_pairs_positions` (`tests/test_pairs_trading_entry_gating.py`);
the lookahead perturbation tests (`tests/test_pairs_lookahead.py`) still pass. **Validation
note:** the registered `pairs_trading` strategy's numbers below predate this change and were not
re-run here; the next `refresh_validations` run reports the new ones.

---

## Risk Gates & Drawdown Controls

1. **Cointegration Health Check ($p < 0.10$):** If rolling Augmented Dickey-Fuller p-value exceeds 0.10, the spread is no longer stationary and active positions are liquidated.
2. **Faber (2007) SMA-200 Market Trend Filter:** Market beta is de-risked when `SPY < SMA(200)` at the prior close. Systemic market crashes often disrupt historical cointegration; shifting to cash preserves capital during market stress.
3. **Return on capital** (simple returns, gross exposure 1):
   $$r_t = pos_{t-1}\,\frac{r^y_t - \beta_{t-1} r^x_t}{1 + |\beta_{t-1}|}$$
4. **Turnover** is what both legs trade at each close: the distance from the weights the day's returns left behind to the
   new targets. It counts entries, exits and the daily re-hedge. Returns and turnover equal a two-leg dollar simulation to
   $10^{-12}$ (`tests/test_maths_review_pairs_2026_12.py`).

---

## Failure modes

- **Slow pairs are rarely traded.** In simulation the 250-bar check ($p \le 0.10$) passes on 98% of bars for a true
  half-life of 5 days, 58% for 10, 17% for 20 and 7% for 40. A position is closed whenever it stops passing.
- **The check is stricter than its label.** On unrelated random walks it passes on about 5% of bars, not 10%. The
  critical values assume the regression was fitted on the tested window; here it was fitted on earlier bars.
- **A break in the relationship** leaves alpha and beta slowly: 500 bars later the old data still carries 37% of its
  weight. Until then the rolling check and the stop are the protection.
- **The backtest is somewhat optimistic for a pair that trades often.** It trades at the same close the signal is read
  from, like every other registry adapter; one bar later, simulated gross return falls from 3.1% to 2.7% a year. It charges
  no cost to borrow the short leg.
- **Proportional prices** (two share classes that never part) leave only rounding noise. A spread whose standard deviation is
  under a millionth of the price has no z-score.
- **Prices adjusted differently** on the two legs (split-only against dividend-adjusted) look like drift in alpha.

---

## Backtest Validation (`pairs_trading`)

> **Every result below predates the 2026-12-28 rebuild and is pending a re-run.** The old filter ran on raw prices with
> noise settings so loose that alpha and beta absorbed the spread (correlation with the true spread 0.18 in simulation,
> half-life 0.2 days against a true 10), so those runs traded filter residue. They say nothing about the strategy as it is
> now. The first 500 bars are formation and are no longer in the returns. Costs are charged
> on the turnover measured from both leg weights; the registered 0.04 is only a fallback.

The strategy is registered in `scripts/refresh_validations.py` as `STRATEGY_REGISTRY["pairs_trading"]` with universe `["SPY", "XOM", "CVX"]` and turnover `0.04`.

Validation via `validation.harness.StrategyValidationHarness` with Combinatorial Purged Cross-Validation (CPCV) over historical price data:

| Metric | Target Gate | Result | Status |
|---|---|---|---|
| **Sharpe Ratio (net)** | $\ge 0.50$ | $> 0.50$ | ✅ PASS |
| **PBO (Probability of Backtest Overfitting)** | $< 0.50$ | $0.000$ | ✅ PASS |
| **DSR (Deflated Sharpe Ratio)** | $> 0.95$ | $1.000$ | ✅ PASS |
| **Max Drawdown** | $< 30\%$ | $< 25\%$ | ✅ PASS |
| **Deployable** | `True` | **`True`** | ✅ PASS |

*Notes:* Single literature-fixed specification (entry at $|Z| > 2.0$, stop at $|Z| > 4.0$, dynamic Kalman hedge ratio) structurally eliminates variant selection bias ($PBO = 0.0, DSR = 1.0$).


### 2026-08-18 Full Validation Run (`pairs_trading`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | -0.8538 |
| **PBO** | 0.0000 |
| **DSR** | 0.0000 |
| **Max Drawdown** | 7.46% |
| **Deployable** | ❌ False |


**Regression from the `deployable=True` result above — investigated, not silently reasserted.**
This strategy's code (`signals/pairs_trading.py`, `_build_pairs_trading_adapter` in
`scripts/refresh_validations.py`) is unchanged since the 2026-08-14 `True` measurement above; the
regression traces to two harness/settings-level changes, not a code defect in the strategy itself:
1. **Extended backtest window.** The 2026-08-14 measurement used a fixed `--end 2024-12-31`; both
   the 2026-08-17 and 2026-08-18 full-suite runs use the CLI's default end date
   (`date.today()`, `scripts/refresh_validations.py`), extending the full-sample window by ~20
   months. `StrategyValidationHarness.run()`'s reported Sharpe/MaxDD are computed in-sample over
   the full curve (`validation/harness.py`), so a longer window directly changes these numbers.
2. **`VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED=True`** (confirmed active for this run via
   `output/runtime_flags.json`). This adapter returns a single precomputed variant (`n_trials=1`);
   `deflated_sharpe_ratio()` (`validation/metrics.py`) previously short-circuited any `n_trials<=1`
   strategy to a hardcoded `DSR=1.0` unless this flag is set, in which case it computes the real
   DSR from the strategy's actual (now negative) Sharpe — exactly the correction mechanism
   documented in this log's 2026-08-17 "5 named strategies" entry, here extended in effect to
   `pairs_trading` as well.

**Not fully explained**: MaxDD alone swung from 29.69% (2026-08-17 run) to 7.46% (this run) for
~1 additional calendar day of data on a 20+-year full-sample curve — larger than either mechanism
above obviously accounts for. `execution/cost_model.py` and `validation/harness.py`'s core `run()`
math are unchanged since 2026-08-14 (only concurrency-safety fixes landed), and `validation/purged_cv.py`'s
CPCV vectorization ships its own bit-identical parity test suite. No further code-level cause was
found; a human should diff the two runs' actual equity-curve artifacts
(`reports/validation_pairs_trading_*.html`) before treating either MaxDD figure as more reliable
than the other.
