# Signal: `pairs_trading`

**File:** `signals/pairs_trading.py`  
**Default weight:** Advisory Analytics (Standalone Strategy)  
**Score range:** `[-1.0, +1.0]` (Position state: Long Y / Short X = +1.0, Short Y / Long X = -1.0, Cash = 0.0)  
**Regime gate:** Cointegration test (ADF p < 0.10) + Faber SMA-200 market trend filter on SPY  
**Validation Strategy ID:** `pairs_trading` (`scripts/refresh_validations.py`)  

---

## Academic Basis

Statistical arbitrage via pairs trading rests on the concept of **cointegration** established by Nobel laureates Robert Engle and Clive Granger (1987):

$$\text{Spread } u_t = y_t - (\alpha + \beta x_t) \sim I(0)$$

Even if two individual asset price series $y_t$ and $x_t$ are non-stationary $I(1)$ random walks, an economically cointegrated pair shares a stationary equilibrium relationship.

### 1. Dynamic Kalman Filter Hedge Ratio
Static OLS regression of $y_t$ on $x_t$ over full history introduces severe lookahead bias and fails when economic relationships undergo structural drift. This platform utilizes a state-space **Kalman Filter** (Kalman, 1960) with recursive forward-filtering:

$$\begin{aligned}
\theta_t &= \theta_{t-1} + w_t, \quad w_t \sim \mathcal{N}(0, W) \\
y_t &= F_t \theta_t + v_t, \quad v_t \sim \mathcal{N}(0, V)
\end{aligned}$$

where $\theta_t = [\alpha_t, \beta_t]^T$ and $F_t = [1, x_t]$. The forward filter (`KalmanHedgeRatio.estimate_hedge_ratio()`) updates hedge parameters strictly causally bar-by-bar.

### 2. Ornstein-Uhlenbeck Half-Life of Mean Reversion
The spread is modeled as a continuous-time Ornstein-Uhlenbeck process:

$$du_t = \theta (\mu - u_t) dt + \sigma dW_t$$

The half-life of mean reversion $\tau = -\frac{\ln(2)}{\theta}$ is estimated from a causal warmup prefix and bounded between 5 and 60 days. The lookback window for the rolling z-score is set dynamically to $2 \times \tau$.

---

## Signal Mechanics & State Machine

```
Spread: u_t = y_t - (alpha_t + beta_t * x_t)
Z-Score: Z_t = (u_t - rolling_mean(u_t)) / rolling_std(u_t)
ADF p-value: rolling_adf_pvalue(u_t, window=60)
```

### State Machine Rules:

| Event | Condition | Action |
|---|---|---|
| **Long Spread Entry** | $Z_t < -2.0$ | Long Asset Y, Short $\beta_t$ Asset X |
| **Short Spread Entry** | $Z_t > +2.0$ | Short Asset Y, Long $\beta_t$ Asset X |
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
exit on the 0-cross) are unchanged. The state machine is the pure function
`signals/pairs_trading.py::_pairs_positions` (`tests/test_pairs_trading_entry_gating.py`);
the lookahead perturbation tests (`tests/test_pairs_lookahead.py`) still pass. **Validation
note:** the registered `pairs_trading` strategy's numbers below predate this change and were not
re-run here; the next `refresh_validations` run reports the new ones.

---

## Risk Gates & Drawdown Controls

1. **Cointegration Health Check ($p < 0.10$):** If rolling Augmented Dickey-Fuller p-value exceeds 0.10, the spread is no longer stationary and active positions are liquidated.
2. **Faber (2007) SMA-200 Market Trend Filter:** Market beta is de-risked when `SPY < SMA(200)` at the prior close. Systemic market crashes often disrupt historical cointegration; shifting to cash preserves capital during market stress.
3. **Dynamic Capital Scaling:** Return on capital accounts for the dynamic hedge beta:
   $$\text{Capital}_{t-1} = y_{t-1} + |\beta_{t-1}| x_{t-1}$$

---

## Backtest Validation (`pairs_trading`)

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
