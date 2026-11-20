# Regime Model Tuning Guide

## Theoretical Foundation
The regime model is based on the Hamilton (1989) Gaussian Hidden Markov Model (HMM). It seeks to identify latent market regimes (e.g., bull, bear, high volatility, low volatility) from observable market data like returns and realized volatility.

## Hyperparameter Definitions, Covariance Structures, EM Convergence, and Regularization
- **Hyperparameters:** The model requires specifying the number of latent states.
- **Covariance Structures:** `HMMRegimeDetector`'s `covariance_type` (`settings.HMM_COVARIANCE_TYPE`) supports all four of hmmlearn's structures:
  - `diag` (**default**) — one variance per feature per state (no cross-feature correlation). Safe, well-tested, and the recommended default.
  - `full` — a full covariance matrix per state (models cross-feature correlation). More expressive, more parameters to fit; also safe.
  - `spherical` — a single scalar variance per state, broadcast across all features. As of a 2026-08 fix (see `docs/known_issues/hmm_regime_state_mislabeling_spherical_tied.md`), state labeling ("bull"/"sideways"/"bear") is correct; safe to use.
  - `tied` — a single covariance matrix shared across ALL states. As of the same fix, state *labeling* is correct, but `tied` has a separate, structural limitation for regime detection specifically: forcing one shared covariance directly conflicts with distinguishing regimes whose defining characteristic IS different variance (e.g. calm vs. turbulent). Verified empirically on synthetic bull/bear data (`tests/test_hmm_synthetic.py::test_risk_on_probability_higher_in_calm_regime_across_covariance_types` deliberately excludes `tied` and documents why): the EM fit collapsed to a single dominant state for both a purely-calm and a purely-turbulent window, reproducibly across every `random_state`/`n_inits` combination tried. **`tied` is not recommended for volatility-regime detection** even though its labeling is now correct — prefer `diag` (default), `full`, or `spherical`.
  `scripts/audit_regime_model.py --compare`'s AIC/BIC comparison grid is hardcoded to `["diag", "full"]` and does not sweep `spherical`/`tied` (`--cov` does not affect the `--compare` grid — it only overrides the single covariance type used for that same invocation's walk-forward run and full diagnostics). To audit `spherical`/`tied` directly, run a plain (non-`--compare`) invocation with `--cov spherical` or `--cov tied` and inspect its diagnostics/state labels.
- **EM Convergence:** The model is estimated using the Expectation-Maximization (EM) algorithm. Convergence is determined by a tolerance threshold on the log-likelihood or a maximum number of iterations.
- **Regularization:** Regularization techniques might be used to prevent overfitting, such as imposing priors on the covariance matrices or transition probabilities.

## Walk-Forward Backtesting Methodology and Volatility Monotonicity Gate
- **Walk-Forward Backtesting:** The model's performance is evaluated using a walk-forward approach, where the model is trained on a rolling window and its out-of-sample predictions are used to form a trading strategy.
- **Volatility Monotonicity Gate:** A rule to ensure that higher volatility states correspond to higher risk or specific regime classifications.

## Calibrated regime measure (opt-in)

**Flag:** `HMM_REGIME_CALIBRATION_ENABLED` (default `False`; a `DANGEROUS_KEYS` member, so a GUI
write needs typed confirmation). With the flag off, `MacroEngine.compute_hmm_risk_on_probability`
returns exactly what it returned before and writes no file.

**Why.** Today one number, `risk_on_probability = P(bull)`, reaches four consumers through
`MacroEconomicDTO.hmm_risk_on_probability`: the regime sizing multiplier (Kelly x P(bull)), the
RISK ON->NEUTRAL downgrade (P(bull) < `HMM_RISK_ON_DOWNGRADE_THRESHOLD`), the RECESSION kill-switch
agreement (1-P(bull) > `HMM_RISK_OFF_AGREEMENT_THRESHOLD`) and the risk gate's `hmm_regime` BUY
veto (1-P(bull) > `HMM_RISK_OFF_BLOCK_THRESHOLD`). Two problems:

- **Saturation.** Three of the four features (VIX, 20d realized vol, 10y-2y) are persistent levels
  fed to a Gaussian HMM as if each day were fresh evidence, so the posteriors are overconfident.
  Live readings swing between values like 4.8e-21 and 1.0 from one day to the next.
- **Labels by spread, not location.** `identify_states_by_vol` ranks states by summed emission
  *variance*. A calm, tightly clustered "sideways" state can rank as the riskiest, so a calm market
  reads as fully risk-off.

**What the flag changes.** The calibrated value is computed once, in
`macro_engine.py::compute_hmm_risk_on_probability`, so all four consumers switch together. Nothing
downstream (`pipeline/production_steps.py`, `pipeline/advisory_inputs.py`) needed an edit. The
regime explainer and the agentic preflight regime re-check also read it, through
`build_macro_dto`.

1. **Mean-based labels** (`HMMRegimeDetector.identify_states_by_mean_risk`). The fitted means are
   un-scaled back to the feature matrix's units. States are ranked by their mean
   `realized_vol_20d` and by their mean `vix_level`: lowest = `bull`, highest = `bear`, the rest
   `sideways` (or `state_<rank>` for 4+ states; 2 states = `bull`/`bear`). If the two rankings
   disagree, a feature is missing, or two states tie, the labels are **ambiguous** (`None`).
2. **Filtered, tempered posteriors** (`filtered_posteriors`). An explicit forward-only pass in log
   space: `log a_t = logsumexp(log a_{t-1} + log A) + l_t / T`, normalized each row, where `l_t` is
   `model._compute_log_likelihood` and `T = HMM_CALIBRATION_TEMPERATURE` (>= 1). hmmlearn's
   `predict_proba` interior rows are smoothed (they use later rows), so they can't be averaged.
   At T = 1 the last filtered row equals `predict_proba(X)[-1]` (tested to 1e-9).
3. **Smoothing and score** (`calibrated_regime`). The mean of the last
   `k = HMM_CALIBRATION_SMOOTHING_SESSIONS` filtered rows (all dated <= `as_of`), then
   `risk_score = clip(w * P(sideways) + P(bear), 0, 1)` with `w = HMM_SIDEWAYS_RISK_WEIGHT`, and
   `calibrated_risk_on_probability = 1 - risk_score`. `w = 0` is bear-only, the measure PR #1178
   proposed for the gate alone. `w = 1` treats sideways like bear, the shape of today's
   1 - P(bull).
4. **Completed sessions only.** The daemon runs hourly, so the SPY frame's last row can be today's
   partial bar. On the calibrated path, the last row is dropped when it is dated today (ET) and
   the 16:00 ET close hasn't passed (`shared.market_hours.has_regular_session_closed`), or when it
   is dated after today. If the date can't be read, the row is dropped (fail closed). Half days are
   treated as closing at 16:00, which drops the bar for longer than needed. The raw path is
   unchanged.

**Settings.**

| Setting | Default | Range | Meaning |
|---|---|---|---|
| `HMM_REGIME_CALIBRATION_ENABLED` | `False` | bool | master switch (typed confirmation) |
| `HMM_CALIBRATION_TEMPERATURE` | `1.0` | >= 1.0 | divides each row's emission log-likelihood; 1 = no tempering |
| `HMM_CALIBRATION_SMOOTHING_SESSIONS` | `1` | 1..20 | sessions averaged; a one-day flip moves the reading by at most 1/k |
| `HMM_SIDEWAYS_RISK_WEIGHT` | `0.5` | 0..1 | weight of P(sideways) in the risk score |

The defaults for T and k are placeholders. They will be chosen by the point-in-time validation
(PR C of the regime-adaptive plan), not fitted to the 26 closed paper trades.

**Result and sidecar.** With the flag on, the result dict gains `raw_risk_on_probability`,
`raw_regime_state_label` and a `calibration` sub-dict (`p_bull`, `p_sideways`, `p_bear`,
`risk_score`, `calibrated_risk_on_probability`, `calibrated_bear_probability`, `labels_ambiguous`,
`state_labels`, `state_means_raw`, `sessions_used`, `as_of`, `partial_session_row_dropped`, T, k,
w, `fit_id` = last fit date + a short hash of the fitted means, `error`).
`regime_state_label` becomes the mean-based label of the dominant smoothed state when the labels
are not ambiguous. One INFO log line per cycle compares raw and calibrated values. When
`persist=True` (a real-data cycle), `OUTPUT_DIR/hmm_regime_calibration.json` is written
atomically (temp file + `os.replace`, NaN -> `null`). A synthetic cycle (`persist=False`) writes
nothing.

**Limits (disclosed).**

- With the flag on, `state_snapshot.json`'s `hmm_risk_on_probability` shows the **calibrated**
  value. The raw value is only in the sidecar and the log. A snapshot field for the raw value
  needs `pipeline/production_steps.py` and is a follow-up.
- **Ambiguous labels -> `None`.** The sizing multiplier becomes NaN, so new entries are sized at 0
  (fail closed). The RISK ON downgrade and the kill-switch agreement don't fire on `None`. **The
  risk gate's `hmm_regime` check passes on `None`** (its existing "HMM unavailable - skipping"
  behavior). Sizing is still 0, so no BUY gets size from it, but the gate itself does not veto.
- A failure inside the calibrated path also gives `risk_on_probability=None`, with the raw value
  kept and the error recorded. It never raises into the cycle.
- If `HMM_STANDARDIZE_FEATURES_ENABLED` is on, the "raw" means are trailing z-scores (relative
  levels), not absolute VIX/vol levels.
- The HMM fit itself is unchanged: it still uses every row passed to it (an expanding window),
  with the same `HMM_N_INITS` and refit cadence. Only the labelling and the read-out are
  calibrated. The filter is causal given a fit (the perturbation test proves row t is
  bit-identical when rows after t change).

**Rollback.** Set `HMM_REGIME_CALIBRATION_ENABLED=False` (Settings -> Feature Flags, or the runtime
flags store). The daemon re-reads the store each wake when `RUNTIME_FLAGS_REFRESH_ENABLED`.
Otherwise, restart it. The next cycle returns the raw P(bull) and stops updating the sidecar. A
leftover sidecar file is inert.

Tests: `tests/test_hmm_regime_calibration.py`. Walkthrough:
`.claude/regime_adaptive_pr_a_calibrated_hmm_walkthrough.md`.

## CLI Usage
To audit the regime model, use the following CLI command:
```bash
python -m scripts.audit_regime_model
```

The text report's per-state table is the walk-forward one (`validation/regime_diagnostics.py`,
causal). The `model_diagnostics` block in `--json` output comes from
`HMMRegimeDetector.compute_diagnostics()` and is **in-sample and smoothed**: the model is fit on
the full window and each day's state is the argmax of hmmlearn's forward-backward posteriors over
that whole window, so it uses data after the day. Read it as a fit audit (AIC/BIC, durations,
how the states separate returns), not as tradeable per-regime performance. A state's
`sharpe_ratio` there is `null` when its volatility is below `1e-12` (unmeasurable, never `0.0`).
`log_likelihood`/`aic`/`bic` are `null` when the fit's log-likelihood is not finite, and a
state's expected duration is `null` when it is absorbing (self-transition within `1e-12` of 1) —
never `Infinity` or `0.0`.

**Unmeasured values (never a fabricated `0.0`).** In the walk-forward per-state table
(`evaluate_state_performance`), a metric that cannot be measured is `null` and its key is listed
in that state's `unavailable_reasons`: `annualized_volatility`/`sharpe_ratio` for a state with
fewer than 2 days (`fewer_than_2_days`), `sharpe_ratio` when the volatility is below `1e-12`
(`degenerate_volatility`, the repo's `validation/metrics.py::_DEGENERATE_STD` guard),
`sortino_ratio` when the state had no down days (`no_down_days`) or a downside deviation below
`1e-12`. The volatility-monotonicity gate is `UNVERIFIED` (`null`) unless all three of
bull/sideways/bear volatilities were measured. Model ranking (`compare_model_configurations`,
`select_optimal_model`) sorts a configuration with a `null` AIC/BIC last and never selects it;
`select_optimal_model` raises when no configuration has a finite criterion. The text report
prints `n/a` for any `null`; `--json`/`--output` write strict JSON (`null`, dumped with
`allow_nan=False`). These are offline audit diagnostics only — nothing in the live pipeline
reads them.

## Testing
`tests/test_audit_regime_model.py` covers the audit CLI itself (distinct from
`tests/test_regime_diagnostics.py`, which covers the underlying
`validation/regime_diagnostics.py` walk-forward/comparison engine this script
calls): a `typing.get_type_hints()` regression check on `load_historical_data`
and `main` (added 2026-08 after a missing `Tuple`/`Optional` import shipped in
PR #791 and broke `main`'s CI — see `docs/architecture/testing.md`'s entry for
why `from __future__ import annotations` doesn't shield this class of bug from
ruff's `F821` check); `load_historical_data()`'s SQLite read path against a
real temporary DB (happy path, `BAMLH0A0HYM2` absent → `credit_series is None`,
missing DB file, empty `price_bars`/`macro_history`); an argparse-only
smoke test for the `--compare`/`--json`/`--states`/`--cov`/`--output` flags;
and the `n/a` text rendering and strict-JSON (`null`, never `Infinity`/`NaN`)
dump of unmeasured values.
