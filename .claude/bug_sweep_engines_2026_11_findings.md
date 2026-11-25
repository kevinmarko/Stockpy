# Bug sweep — top-level engines and packages (T4 follow-on slot), 2026-11-25

Task T4 of `.claude/cloud_credit_buildout_plan.md`, extended past the six-area rotation (`data/` →
`execution/` → `sizing/` → `signals/` → `pipeline/` → `api/`) to the engines that rotation did not cover:
`forecasting_engine.py`, `processing_engine.py`, `macro_engine.py`, `strategy_engine.py`,
`data_engine.py`, `regime/hmm_regime.py`, `validation/`, `volatility/garch.py`, `trend_indicators.py`.
The audit used `docs/BUG_HUNTING_PROCESS.md` §4.E, CLAUDE.md's conventions and CONSTRAINT #4 / #6.

## Method

1. Grep pass over every file in scope for the mechanical patterns: exact `== 0` / `> 0` guards on a
   std/vol/drawdown, `max(…min(…))` clamps, `shift(-k)` / `center=True` / `bfill`, `iterrows`, global
   `np.random.seed`, FRED/yfinance/DataReader calls and their timeouts, and `return 0.0` / literal defaults.
2. Hand read of the cycle-critical paths, in budget order:
   - `forecasting_engine`: feature build, walk-forward scalers, Monte Carlo, blend, F2 guards and the NaN price entry.
   - `processing_engine`: momentum, Sortino, Gordon, price merge, rolling beta and benchmark alignment.
   - `macro_engine`: kill switch, Sahm rule, HMM path and Fama-French.
   - `regime/hmm_regime.py`: features, fit, and filtered vs smoothed posteriors.
   - `data_engine.fetch_macro_raw_detailed`, plus the pipeline wiring of `fabricated_keys`.
   - `validation/harness.py`: deployability gate, coverage and stress gates.
   - `validation/metrics.py`: Sharpe, Sortino, DSR, profit factor, UPI and WFE.
   - `validation/purged_cv.py`.
   - `volatility/garch.py` and `trend_indicators.py`.
3. One read-only Sonnet reviewer covered the secondary `validation/` modules (`walk_forward`, `var_es`,
   `paired_bootstrap`, `multiple_testing`, `paper_rules_replay`, `dynamic_weights_replay`,
   `regime_diagnostics`, `pit_hmm_regime`, `drift`, `covariate_drift`). I re-checked its one candidate by hand.
4. **CONFIRMED** means reproduced: a scratch probe or a failing regression test showed the wrong output.
   **PLAUSIBLE** means the code is wrong-shaped, but either no reachable production trigger was shown or
   the fix needs an operator decision.

Severity uses the SOP §2 tiers: S1 Critical, S2 High, S3 Medium, S4 Low.

## Checked and found correct (no finding)

- **The macro kill switch fails closed on missing FRED data.**
  - `data_engine.fetch_macro_raw_detailed` (`:597-686`) reports every key FRED could not serve in
    `fabricated_keys`.
  - `macro_killswitch_data_unavailable` (`macro_engine.py:96`) treats a fabricated, absent or non-finite
    key as unavailable.
  - `run_macro_killswitch` (`:1039-1068`) forces RECESSION on that, or on a Sahm fallback.
  - `pipeline/production_steps.py:1507-1509` defaults a missing `macro_raw_fabricated_keys` to *all*
    snapshot keys, so it fails closed, and `:1533` passes them to `MacroEconomicDTO`.
  - The Sahm rule (`:929-994`) returns `(fallback, True)` on every unavailable, stale or non-finite path.
- **The deployability gate matches `validation/thresholds.py`.** `harness.py:453-460` imports `PBO_MAX`
  0.50, `DSR_MIN` 0.95, `NET_SHARPE_MIN` 0.50 and `MAX_DRAWDOWN_MAX` 0.30, with strict inequalities as
  documented. A NaN PBO, DSR, Sharpe or MaxDD fails. The coverage gate fails on a NaN `coverage_pct`, and
  the options stress gate fails closed when no stress results exist.
- **The HMM live read-out is lookahead-free.** It uses `predict_proba()[-1]` (smoothed equals filtered at the
  last row) or the explicit `filtered_posteriors` recursion. Feature standardization is a trailing 252-row
  rolling window.
- **Purged CPCV** (`purged_cv.py`): the purge masks cover start-overlap, end-overlap (to max test `t1`) and
  in-block rows, followed by a positional embargo. No leakage was found.
- **Metrics**: Sharpe, Sortino, DSR, the rolling beta and processing's Sortino all use the `1e-12`
  degenerate guard.
- **Forecast features**: every one is causal (no `bfill`). The walk-forward scalers use expanding min/max
  through each window's last row.
- **GARCH**: a NaN never reaches the `[0.02, 3.0]` clamp (`garch.py:175-197`).
- **No `iterrows`** in any file in scope.
- **Every FRED call** is bounded by `_bounded_fred_timeout`.

## Confirmed and fixed

None. The one fix candidate (F1 below) was measured and was not worth changing.

| # | Where | Finding | Sev | Measured outcome |
|---|-------|---------|-----|------------------|
| F1 → P11 | `validation/walk_forward.py:229` `_rebalance_cross_sectional_matrix` | The degenerate-std guard is an exact `vol.replace(0.0, 1e-4)`, not `< 1e-12` (Sonnet reviewer's candidate). | S4 | **Not changed.** Re-measured: in this environment pandas returns an exact `0.0` std for a constant-0.1 series, so the residue case did not reproduce. Even when it does, the existing 1e-4 floor already gives an exactly flat asset about 99% of the inverse-vol weight. Probe, 3 assets, top_k=2: last portfolio returns were `[0.0994, 0.0995, 0.0996]` for flat 0.1 and `[0.1243, 0.1242, 0.1240]` for flat 0.125, i.e. about 99% in the flat asset either way. A `1e-12` guard would move that from about 100% to about 99%. **No production caller** (the module docstring says so). The real issue is the 1e-4 vol floor itself, a design choice for a research-only helper. |

## Confirmed, not fixed: operator items

| # | Where | Finding | Sev | Why not fixed here |
|---|-------|---------|-----|--------------------|
| O1 (**fixed 2026-11-25**, `docs/known_issues/hmm_regime_stale_macro_history_2026_11.md`) | `macro_engine.py:395` `compute_hmm_risk_on_probability` (raw path), `regime/hmm_regime.py:316` `build_feature_matrix` | No age bound on the macro inputs. `build_feature_matrix` joins SPY with VIX/T10Y2Y and `dropna(how="any")`, so when the macro history stops (a stale HistoricalStore during a FRED outage, or a stopped top-up), the "latest" row is simply the last date that has every feature. The detector then returns a `risk_on_probability` for that old date as if it were current. The raw path carries no `as_of` (the calibrated path reports `calibrated_as_of` but does not gate on it). The snapshot path bounds the same series at 10 days (`data_engine.FRED_MAX_OBSERVATION_AGE_DAYS`); the HMM path has no bound. | S3 | **Reproduced** (scratch probe, `HISTORICAL_STORE_ENABLED=False`, calibration off): SPY through 2026-11-25, macro through 2026-09-02 (84 days stale) → `{'risk_on_probability': 0.788, 'regime_state_label': 'bull'}`, with no staleness signal. That value is `MacroEconomicDTO.hmm_risk_on_probability`, read by `execution/risk_gate.py:676` (the `hmm_regime` check, which still applies to the Robinhood queue) and by the regime sizing multiplier. Returning `None` there changes risk-gate decisions on the real-money path, so it is out of scope for an agent fix. **Proposed fix:** in `compute_hmm_risk_on_probability`, after `_build_features`, return `_unavailable("macro_history_stale")` when `features.index[-1]` is older than `max(FRED_MAX_OBSERVATION_AGE_DAYS['VIXCLS'], …)` days (10) before today's ET session. The gate then sees `None` and fails closed, and the age is recorded. |

## Plausible: recorded, not fixed

| # | Where | Finding | Sev | Why only plausible |
|---|-------|---------|-----|--------------------|
| P1 | `processing_engine.py:891` `calculate_momentum_metrics` | `Momentum_Vol_Scaled` guards with `realized_vol_60d > 0`, not `>= 1e-12`. A probe with a 60-bar price pinned at 100 with 1e-14 float noise after a trending year gave `Realized_Vol_60D = 8.1e-9` and `Momentum_Vol_Scaled = 8.1e6`. **But** that 8e-9 is pandas' rolling-std cancellation residue (the window had just left a high-variance region), so a `1e-12` guard would *not* catch it either. An exactly constant price gives `0.0` and is already guarded. | S4 | It needs a price pinned with sub-1e-13 noise; real pinned (deal or halted) prices move in cents, giving a daily std around 1e-4. A correct fix would need a relative bound (vol against price precision), which is a design choice, so nothing was changed. |
| P2 | `forecasting_engine.py:744-749` `run_monte_carlo` | The "annualized?" heuristic divides any `sigma > 0.20` by √252. A genuine daily sigma above 20% (realized fallback path only; the GARCH path caps annualized vol at 3.0, a daily sigma of 0.189) would be shrunk about 16x, and the MC band would collapse. | S4 | It needs a trailing daily log-return std above 0.20 on the realized fallback (fewer than 22 bars, or GARCH off). No such symbol was found. |
| P3 | `forecasting_engine.py:2143`, `pipeline/production_steps.py:1842` | `if not price or price == 0` lets a NaN price through. Probe: `generate_forecast(row, nan, …)` publishes ARIMA/HW-derived `Forecast_*` (Monte Carlo is NaN). | S4 | The F2 guards anchor on `last_close`, not on `current_price`, so the published targets are still history-anchored and guarded. The impact is a forecast row for a symbol with no current price. |
| P4 | `macro_engine.py:1083-1149` `calculate_fama_french_alpha` / `fetch_proxy_factors_offline` | It falls back to **synthetic** Fama-French factors (CONSTRAINT #4) and calls the global `np.random.seed(42)`. Monthly factors are `reindex(…, method="ffill")`-ed onto daily returns from the month's start timestamp, so a month's realized factor return is visible from day 1 (lookahead) and is treated as a daily factor. `web.DataReader` has no timeout. | S4 | **No production caller** (only tests). It should be archived or deleted rather than patched; that is left to the operator. |
| P5 | `forecasting_engine.py:1717` | The in-process CNN-LSTM fallback calls the global `np.random.seed(...)` from a forecasting worker thread (§4.E: process-global RNG state must be re-entrant). | S4 | Only on the non-isolated fallback path. Monte Carlo uses its own `default_rng`. No consumer of the global RNG running concurrently was found. |
| P6 | `regime/hmm_regime.py:316-318` | The standardization `(x - mean) / roll_std` has no degenerate-std guard. | S4 | pandas returns exactly 0.0 for a constant window, so 0/0 = NaN and the row is dropped. Over a 252-row window, a residue-sized std needs a feature to be flat for about a year. |
| P7 | `volatility/garch.py:181,197` | The 2% floor on annualized vol overstates cash-like ETFs (BIL/SGOV, about 0.3%). | S4 | A documented sanity bound. It only widens the MC band for those names. |
| P8 | `strategy_engine.py:768` | `unrealized_return = … else 0.0` when `true_break_even <= 0` (dividends have fully repaid the basis), which prints a fabricated "Up 0.00%". | S4 | Advisory display text only. |
| P9 | `validation/metrics.py:977-980` `ulcer_performance_index` | All-zero returns give UPI `0.0` rather than NaN. | S4 | A degenerate input that no gate reads. |
| P10 | `validation/walk_forward.py:157,193` | `pct_change().fillna(0.0)` turns missing returns into 0.0. | S4 | No production caller. |

## Before/after for valid inputs

No code changed in this sweep, so no forecast, indicator or score moved.

## Verification run this session

The existing lookahead perturbation suites back the "causal" claims above. All passed:

- `tests/test_indicators_lookahead.py`, `test_forecasting_lookahead.py`, `test_hmm_no_lookahead.py`,
  `test_attention_pit_lookahead.py` and `test_pairs_lookahead.py`: **59 passed**.
- `tests/test_processing_engine_lookahead.py` and `test_purged_cv_vectorization.py`: **16 passed**.
