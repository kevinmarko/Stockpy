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

**Flag:** `HMM_REGIME_CALIBRATION_ENABLED` (default `True` since 2026-11-21, was `False`; a `DANGEROUS_KEYS` member, so a GUI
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

1. **Mean-based risk tiers** (`HMMRegimeDetector.mean_risk_tiering`;
   `identify_states_by_mean_risk` returns its labels). The fitted means are un-scaled back to the
   feature matrix's units.
   - **Near-tie merge.** Two states are one risk tier when their mean `realized_vol_20d` differs
     by less than `MEAN_RISK_TIE_VOL_REL = 0.10` (relative, |a−b|/max(a,b)) **and** their mean
     `vix_level` differs by less than `MEAN_RISK_TIE_VIX_POINTS = 1.5`. Merging is transitive
     (union-find). Both tolerances are set a priori, not fitted to outcomes: 10% of a 20d vol level
     is inside a 20-session window's noise, and 1.5 points is about one ordinary daily VIX move.
     Without the merge, the 2026-11-18 live fit was ambiguous every cycle. EM had split one calm
     regime into two states (vol 0.104064 vs 0.104069, VIX 16.29 vs 16.04, in opposite orders).
   - **Ordering.** Tiers are ordered by mean vol (the simple mean of their states' means). The
     result is ambiguous (`None`, fail closed) only when the tiers' mean VIX does not rise in the
     same order (`order_disagreement`), or two tiers tie (`tied_tiers`). A disagreement inside a
     merged tier is ignored.
   - **Labels.** The lowest tier is `bull`, the highest is `bear`, and any tier between is
     `sideways`. With two tiers there is no sideways mass. A single tier (everything merged) means
     the model cannot separate risk at all, so the result is ambiguous (`single_tier`). Other
     reasons: `missing_feature`, `non_finite_means`.
   - The `tiers`, `merged_states`, `ambiguity_reason` and `tie_tolerances` fields are recorded in
     the calibration sub-dict and the sidecar.
   - **Option B, the fit itself.** Duplicate states are a symptom of a single EM start.
     `HMM_N_INITS` (default 1, unchanged here) is the existing tunable for more random restarts.
     The best fit by in-sample likelihood is kept. Raising it costs proportionally more compute
     per refit and may separate a real middle state.
2. **Filtered, tempered posteriors** (`filtered_posteriors`). An explicit forward-only pass in log
   space: `log a_t = logsumexp(log a_{t-1} + log A) + l_t / T`, normalized each row, where `l_t` is
   `model._compute_log_likelihood`, `T = HMM_CALIBRATION_TEMPERATURE` (>= 1) and `A` is the
   fitted transition matrix mixed with a uniform one, `A' = (1 - eps) * A + eps / n_states`,
   `eps = HMM_CALIBRATION_TRANSITION_FLOOR` (a local copy; the fit is unchanged). hmmlearn's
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
   treated as closing at 16:00, which drops the bar for longer than needed. With the flag on, the
   row is dropped **before the HMM fit**, so the fit, the raw read-out and the calibrated filter
   all see the same frame. The raw value kept alongside is therefore computed on the dropped
   frame (`raw_computed_on_dropped_frame: true`). With the flag off, nothing is dropped and the
   raw path is byte-identical.

**Settings.**

| Setting | Default | Range | Meaning |
|---|---|---|---|
| `HMM_REGIME_CALIBRATION_ENABLED` | `True` | bool | master switch (typed confirmation) |
| `HMM_CALIBRATION_TEMPERATURE` | `20.0` (`64.0` 2026-11-23..11-25, `1.0` before) | >= 1.0 | divides each row's emission log-likelihood; 1 = no tempering |
| `HMM_CALIBRATION_TRANSITION_FLOOR` | `0.03` (new 2026-11-23) | 0..0.5 | mixes the transition matrix with a uniform one; 0 = the fitted matrix |
| `HMM_CALIBRATION_SMOOTHING_SESSIONS` | `1` | 1..20 | sessions averaged; a one-day flip moves the reading by at most 1/k |
| `HMM_SIDEWAYS_RISK_WEIGHT` | `0.5` | 0..1 | weight of P(sideways) in the risk score |

Where to edit (2026-11-21): the master switch is on the Feature Flags screen and on the Paper
Broker screen's "Trade-quality controls" panel; T, k and w are in Settings → Tunables →
"Regime Model" (`GET/PUT /settings/tunables`). Before that date no editor served T, k or w.

The 0.03 floor was chosen on 2026-11-23 from the saturation study below. T was 64 from that study
until 2026-11-25, when it went back to **20**: the 11-23 ensemble re-run of `paper_rules_family`
passed the PR C calibration test at `{T: 20, k: 1}`, so V3X (the variant matching the shipped
paper-rules defaults) was validated at T = 20, and T = 64 was never a tested cell. See
"Temperature back to 20" below.

**Result and sidecar.** With the flag on, the result dict gains `raw_risk_on_probability`,
`raw_regime_state_label` and a `calibration` sub-dict (`p_bull`, `p_sideways`, `p_bear`,
`risk_score`, `calibrated_risk_on_probability`, `calibrated_bear_probability`, `labels_ambiguous`,
`state_labels`, `state_means_raw`, `sessions_used`, `as_of`, `partial_session_row_dropped`, T, k,
w, `fit_id` = last fit date + a short hash of the fitted means, `error`).
`regime_state_label` becomes the label with the most smoothed probability mass (bull, sideways or
bear; an exact tie goes to the riskier label). When the calibrated value is `None` (ambiguous,
refused or errored), the label is `None` too, never the raw variance label beside a null
probability. `calibrated_as_of` is the date of the last session the calibrated value used. FRED
VIX lags by a day, so it can be older than the last SPY bar. One INFO log line per cycle compares raw and calibrated values. When
`persist=True` (a real-data cycle), `OUTPUT_DIR/hmm_regime_calibration.json` is written
atomically (temp file + `os.replace`, NaN -> `null`), with `written_at_utc`, `status`
(`computed` / `unavailable`) and a `reason`. With the flag on, every early `None` return on a real
cycle also writes an `unavailable` record, so the file is never silently stale. Those returns are
`no_spy_history`, `macro_history_fetch_failed`, `no_macro_history`, `feature_matrix_failed`,
`insufficient_feature_rows`, `insufficient_feature_rows_after_partial_drop` and
`fit_predict_failed`. A synthetic cycle (`persist=False`) writes nothing.

**Limits (disclosed).**

- With the flag on, `state_snapshot.json`'s `hmm_risk_on_probability` shows the **calibrated**
  value, and the snapshot also carries `hmm_raw_risk_on_probability` (the raw P(bull), `null` when
  the HMM gave no reading, never 0.0) and `hmm_data_as_of` (the calibrated session date). Both
  keys are written only with the flag on, so a flag-off snapshot is unchanged. The DTO carries
  them as `hmm_calibration_enabled` / `hmm_raw_risk_on_probability` / `hmm_data_as_of`
  (`macro_engine.hmm_calibration_dto_kwargs`, used by both DTO builders).
- **Ambiguous labels -> `None`.** The sizing multiplier becomes NaN, so new entries are sized at 0
  (fail closed). The RISK ON downgrade and the kill-switch agreement don't fire on `None`. **The
  risk gate's `hmm_regime` check passes on `None`** (its existing "HMM unavailable - skipping"
  behavior). Sizing is still 0, so no BUY gets size from it, but the gate itself does not veto.
- A failure inside the calibrated path also gives `risk_on_probability=None`, with the raw value
  kept and the error recorded. It never raises into the cycle.
- **Feature flags (2026-11-21).** `HMM_CREDIT_SPREAD_FEATURE_ENABLED` (series chosen by
  `HMM_CREDIT_SPREAD_SERIES`, default `BAA10Y` since 2026-11-23; see "Credit input with a long
  history" below) is on by
  default (operator: features ship on). `HMM_INFLATION_FEATURE_ENABLED` (T10YIE) and
  `HMM_VOL_TERM_SPREAD_FEATURE_ENABLED` were on for part of 2026-11-21 and are back **off** by the
  operator's decision: the paper-rules re-run with both on scored every HMM variant lower and none
  beat no regime input (`docs/signals/regime_multiplier.md`, "New HMM inputs").
  `HMM_STANDARDIZE_FEATURES_ENABLED` also stays **off**: calibration, also on by default, refuses standardized features
  (below), so turning it on makes the calibrated `risk_on_probability` `None` every cycle (sizing 0).
  Live check 2026-11-21 (nothing written): calibrated risk-on 0.5 with the old inputs, 0.0 with the
  three new ones, None with standardization too. BAMLH0A0HYM2 on FRED starts
  2023-08-08, so with that series the credit input shortens the fit history to that date
  (the reason the default moved to BAA10Y). A missing FRED series silently
  drops that column (the feature count changes) rather than failing the fit.
- **Standardized features are refused.** With `HMM_STANDARDIZE_FEATURES_ENABLED` on, the means
  are trailing z-scores, so the 10%-vol / 1.5-VIX-point tie rules have no meaning. The calibrated
  path fails closed (`risk_on_probability=None`,
  `ambiguity_reason="standardized_features_unsupported"`) while the raw value stays visible.
- **Non-finite inputs never read as full size.** A NaN or ±inf feature, posterior or score raises
  inside the detector, and macro_engine turns that into `None`. Without this check,
  `clip(nan, 0, 1)` reads as risk 0, which is risk-on 1.0.
- **`hmm_data_as_of` follows the calibrated session.** With the flag on, the DTO's
  `hmm_data_as_of` (read by the regime explainer and the agentic preflight staleness check) is
  `calibrated_as_of`, which can be a day older than the last SPY bar because FRED VIX lags. When the
  calibrated path produced no date (no reading, or an error) it is `None` (unknown), never the SPY
  bar date. With the flag off it is still the SPY last-bar date.
- **Transitive merging can collapse a gradient.** States A~B and B~C merge even when A and C are
  more than a tolerance apart. A smooth run of near-tied calm-to-stress states can therefore
  become one tier, which gives `single_tier` (`None`, size 0) rather than a split.
- **Tiers just outside the tolerance.** Two tiers whose VIX means differ by only slightly more
  than 1.5 points are ordered on that small gap. They become bull and bear even if the
  difference is noise. The tolerances are a priori and not validated; PR C should report how
  often the live fit sits near them.
- The HMM fit itself is unchanged: it still uses every row passed to it (an expanding window),
  with the same `HMM_N_INITS` and refit cadence. Only the labelling and the read-out are
  calibrated. The filter is causal given a fit (the perturbation test proves row t is
  bit-identical when rows after t change).

**Measured on live data (2026-11-20, read-only dry check, nothing written).** Production
settings: 3 states, diag, `HMM_N_INITS=1`. For the point-in-time rows, each date gets a fresh
detector fit only on rows ≤ that date, from production's 504-day SPY window ending at that date.
The daemon's warm-started detector can differ from a fresh fit.

| As of | Raw P(bull) (variance label) | Calibrated risk-on T=1,k=1 | T=5,k=5 | Tiers (mean vol / VIX) |
|---|---|---|---|---|
| 2026-10-20 (PIT) | 6.8e-9 (sideways) | 0.99999993 (bull) | 0.9965 (bull) | {1,2} bull 0.107/16.2 · {0} bear 0.145/20.9 |
| 2026-11-03 (PIT) | 0.0081 (sideways) | 0.99999997 (bull) | 0.9973 (bull) | {0,1} bull 0.109/16.4 · {2} bear 0.145/21.1 |
| 2026-11-18 (PIT) | 1.6e-19 (bear) | 0.0 (bear) | 0.00043 (bear) | {0,1} bull 0.104/16.2 · {2} bear 0.152/20.5 |
| live (as of 11-18) | 1.4e-19 (bear) | 0.0 (bear) | 0.00042 (bear) | {0,1} bull 0.104/16.2 · {2} bear 0.152/20.4 |

What this shows, as measured:

- On 10-20 and 11-03, the raw measure read the calm market as "sideways", so P(bull) was about 0
  and BUYs were vetoed and sized to about 0. That is consistent with the October lock-out. The
  calibrated measure reads the same days as bull, about 1.0.
- **No fit had a separate sideways tier.** Each split the calm regime into two near-identical
  states plus one stress state. So `HMM_SIDEWAYS_RISK_WEIGHT` had no effect on these dates, and
  the calibrated measure is close to 1 − P(stress state). It is a calm/stress switch, not the
  "partial size in sideways" the plan expected.
- It is still saturated. T=5, k=5 moves 0.99999993 only to 0.9965 and 0.0 to 0.00042. A one-day
  calm→stress flip still moves size from full to about zero. Larger T alone does not fix it (T=20
  stayed saturated too); see "Saturation fix: temperature 64 + transition floor" below.

### Saturation fix: temperature 64 + transition floor (2026-11-23)

**What was seen.** On 2026-11-23 the daemon's sidecar read P(bull) = 1.6e-87, so risk-on was
exactly 0.0 (as of 11-19). On the calibrated path that zeroes the regime sizing multiplier and
fires the `hmm_regime` BUY veto (risk-off 1.0 > 0.80) for every main_pipeline BUY.

**Two causes, both measured.**

1. **Evidence inflation.** The HMM treats every day as independent evidence. Four of the five
   features are persistent levels: lag-1 autocorrelation 0.903 (VIX), 0.977 (credit spread), 0.983
   (20d realized vol), 0.996 (10y-2y). One day of an AR(1) level carries about
   (1 − rho)/(1 + rho) of an independent draw's information, so the filter over-counts each day
   about 20× (VIX) to 450× (yield curve). `spy_return` (rho = −0.07) is not inflated. The last row's
   log-likelihood gap between states was 70–90 nats per day. Dividing by T in the 32–64 range
   undoes the inflation for the level features.
2. **Near-absorbing transitions.** Fitted self-transitions were 0.96–0.99, with some exits near
   0. Once the filter commits to a state, a near-zero exit pins it there however soft the emissions
   are. That is why T alone (20 in PR C, 64 here) left 21% of days saturated. A floor
   `A' = (1 − eps) A + eps/n` gives every exit at least eps/n per session.

**Study.** A walk-forward over 497 sessions from 2024-11-20 with production features from the live
DB (read-only). The model was refit every 5 sessions and each variant applied after the fit; 473
sessions were scored. "Saturated" means one state holds more than 99.9%. Log-loss is scored
against "next-21-session SPY realized vol above its median" (base rate 0.5; a constant 0.5 scores
0.693).

| T, floor | saturated days | log-loss | corr. with next-21d vol | `hmm_regime` block rate |
|---|---|---|---|---|
| 1, 0 (old default) | 90% | 1.087 | 0.37 | 18.6% |
| 64, 0 | 21% | 1.068 | 0.36 | 14.8% |
| 1, 0.03 | 87% | 1.025 | 0.46 | 19.2% |
| 16, 0.03 | 9.1% | 0.855 | — | — |
| 32, 0.03 | 3.2% | 0.808 | — | — |
| **64, 0.03 (new default)** | **1.1%** | **0.779** | 0.37 | 14.8% |
| 64, 0.10 | 0.85% | 0.750 | 0.41 | 14.6% |

0.03 was chosen over 0.10 because it changes the fitted dynamics less and saturation is already
about 1%.

**Live check after merge (#1313, daemon cycle of 2026-11-23 13:28 ET, data as of 2026-11-20).**
The sidecar recorded T = 64 and floor 0.03. The reading went from P(bull) 1.6e-87 (risk-on 0.0) to
P(bear) **0.985**, risk-on **0.0145**. That is no longer saturated, but the `hmm_regime` veto
still fires (risk-off 0.985 > 0.80), and it should: SPY fell about 9% from 11-13 to 11-20
(−3.6% on 11-20) and VIX rose from 19.3 to 35.9. The daemon's fit (`HMM_N_INITS` = 1, seed 42,
a 400-calendar-day window: the live `BARS_BACKFILL_DAYS`, whose code default is 504) merged its two calm states into one "bull"
tier, so there is no sideways state in this fit and the measure is calm vs. stress.

A pre-merge scratch check had reported risk-on 0.379 (P(sideways) 0.75) for the same date. That
check used a 730-day window, which produced a distinct sideways state. The daemon's fit is also
single-init, so the difference is the window (400 vs 730 calendar days), not the number of
starts. An earlier version of this paragraph wrongly called the daemon's fit "multi-init". A
replay of 2025-01..2026-11 across seeds {42, 1, 2, 3, 4} and windows {400, 504, 730} put 11-20 at
risk-on 0.25–0.48 on the 730-day windows and 0.01–0.18 on the shorter ones. The lesson: the
reading depends on which fit the window and seed produce, so check a change like this through
the daemon, not a scratch fit.

**Honest limits.**

- **Not a calibrated probability.** No variant beats a constant 0.5 forecast of high forward vol
  (best 0.750 vs 0.693). Log-loss keeps improving as the reading moves toward the prior, so the
  readings rank stress (corr 0.37–0.46) but their level is not a probability.
- **The veto's value is unproven.** In this 1.3-year sample, sessions the veto blocked were
  followed by a +3.5% SPY month, against +0.6% on open sessions. That is essentially one episode
  (2025), too thin to act on either way.
- **The PR C calibration test had not passed** at any cell when this section was written. With the
  floor the replay's grid cells all run at floor 0.03 (`PitHmmConfig.transition_floor`); V1/V2/V3
  fell back to the shipped defaults (then T=64, k=1, floor 0.03). It has since passed (T = 1 on the
  BAA10Y single-fit run, then T = 20 on the ensemble run; see "Temperature back to 20"). `execution/validation_owner.py` compares the live floor with the
  validated cell's `F` (missing `F` = 0.0, a pre-floor run), so the go-live verdict reads
  unvalidated until `scripts/refresh_validations.py --strategies paper_rules_family` re-runs.

### Temperature back to 20 (2026-11-25)

**Why.** The 2026-11-23 ensemble re-run of `paper_rules_family`
(`docs/VALIDATION_STRATEGY_FIX_LOG.md`) passed the pre-registered calibration test at the grid cell
`{T: 20, k: 1}` (Kendall tau 1.0, five populated buckets, 4,888 readings), so V1/V2/V3/V3X ran at
T = 20. The live default was T = 64, which is not in the grid
(`validation/pit_hmm_regime.py::DEFAULT_CALIBRATION_GRID`), so no validation ever measured it. The
operator chose to run the validated value. Validating T = 64 is left for later.

**What T does, in one paragraph.** The filter's daily update multiplies yesterday's belief by that
day's likelihood raised to 1/T. The HMM assumes each day is fresh evidence, but VIX, credit spread,
20-day vol and the yield curve are slow levels (lag-1 autocorrelation 0.90 to 0.996), so the same
information is counted again every day. Dividing by T counts each day as 1/T of an observation.
Lower T means bigger daily moves and more extreme (saturated) probabilities; higher T means a
smoother reading closer to the prior. The transition floor stops a state from becoming absorbing;
it does not cap a single day's evidence.

**Measured: T = 20 vs T = 64 on the same replay.** From the six cached ensemble members of the 11-23
run (seeds 42/1/2 x windows 504/730, BAA10Y credit, floor 0.03, k = 1), combined with
`build_pit_hmm_ensemble_series`'s own rule. 5,368 dated readings, 2005-06-24..2026-11-23.

| window | T | mean risk-on | saturated days (<0.1% or >99.9%) | days risk-on < 0.20 | days < 0.30 | crossings of 0.20 / yr |
|---|---|---|---|---|---|---|
| full | 20 | 0.559 | 5.9% | 27.8% | 33.0% | 3.85 |
| full | 64 | 0.545 | 2.0% | 25.3% | 32.7% | 3.94 |
| 2025+ | 20 | 0.565 | 3.0% | 16.5% | 23.7% | 4.38 |
| 2025+ | 64 | 0.559 | 0.7% | 15.4% | 22.8% | 4.38 |
| 2008-01..2009-06 | 20 | 0.108 | 41.9% | 71.9% | 85.9% | 2.01 |
| 2008-01..2009-06 | 64 | 0.103 | 19.4% | 71.9% | 87.3% | 2.01 |

The two series correlate 0.992. Under the ensemble, T = 20 is close to T = 64: it saturates about
three times as often (mostly inside crises, where both read deep risk-off) and sits below the 0.20
line (risk-off > 0.80, the threshold of the `hmm_regime` veto and of the advisory path's bear-size
cut) on 2.5 points more days. It does not flip across that line more often. The earlier "T = 20
stayed saturated" findings were single-fit runs without the transition floor.

**Limits.** This is the replay's weekly-refit point-in-time fit, not the daemon's warm detectors:
on 2026-11-23 the replay read 0.49 at T = 64 while the daemon's sidecar read 0.26 for the same
date, so the live T = 20 level cannot be read off this table. V3X's validation at T = 20 covers the
V3X paper rules; the live paper-rules store values (entry cap 0, run-up filter 0) matched no
variant on 2026-11-25, so the live configuration as a whole is still not validated.

**Rollback.** Set `HMM_CALIBRATION_TEMPERATURE=64` (Settings → Tunables → "Regime Model", or the
runtime flags store; the daemon re-reads it within a cycle, no restart needed).

**Rollback.** Set `HMM_CALIBRATION_TEMPERATURE=1` and `HMM_CALIBRATION_TRANSITION_FLOOR=0`
(Settings → Tunables → "Regime Model", or the runtime flags store).

**Rollback (whole measure).** Set `HMM_REGIME_CALIBRATION_ENABLED=False` (Settings -> Feature Flags, or the runtime
flags store). The daemon re-reads the store each wake when `RUNTIME_FLAGS_REFRESH_ENABLED`.
Otherwise, restart it. The next cycle returns the raw P(bull) and stops updating the sidecar. A
leftover sidecar file is inert.

Tests: `tests/test_hmm_regime_calibration.py`. Walkthrough:
`.claude/regime_adaptive_pr_a_calibrated_hmm_walkthrough.md`.

### Credit input with a long history (2026-11-23)

**Why.** FRED serves the ICE BofA high-yield spread (`BAMLH0A0HYM2`) for only about three years;
the local store starts on 2023-09-30. With it as the credit input, the point-in-time replay
(`validation/pit_hmm_regime.py`) had an HMM reading on only 10.8% of 2007–2026 sessions (first on
2024-04-19), so every HMM variant of `paper_rules_family` was validated on ~2.5 years with no 2008,
2020 or 2022. The live fit would also lose history if FRED trims the series further.

**Change.** `HMM_CREDIT_SPREAD_SERIES` (`Literal["BAA10Y", "BAMLH0A0HYM2"]`, default `BAA10Y`)
picks the series fed as the `credit_spread` feature while `HMM_CREDIT_SPREAD_FEATURE_ENABLED` is on.
Moody's Baa minus the 10-year Treasury (`BAA10Y`) is on FRED from 1986 and was already fetched and
cached (`data_engine.FRED_MACRO_HISTORY_SERIES`).

**It is not the same series.** Over their overlap, HY OAS and BAA10Y correlate 0.67 on 21-day
changes but only 0.40 on levels: same direction of credit stress, different level. The feature's
tier ranking is within one series, so the model is not mixing the two.
The rules-based regime in the backtests did mix them until 2026-12-30: it held raw Baa against the high-yield
cut-offs. It now ranks Baa within its own past (`docs/signals/macro_regime.md`, 2026-12-30).

**Measured (2007–2026 replay, T = 64, floor 0.03, seed 42, 400-day window; scratch study, nothing
written):**

| credit input | HMM coverage | veto-gated SPY Sharpe / MaxDD | risk-on-sized SPY Sharpe / MaxDD |
|---|---|---|---|
| HY OAS (before) | 10.8% (from 2024-04) | not measurable | not measurable |
| none | 90.7% | 0.68 / −29.7% | 0.79 / −17.1% |
| BAA10Y (new default) | 92.5% | 0.69 / −21.1% | 0.65 / −19.0% |
| buy & hold | — | 0.61 / −55.2% | — |

Neither input dominates: BAA10Y gives the gate its smallest drawdown, no credit input sizes better.
The `paper_rules_family` re-run (now covering 2008/2020/2022) is the real test.

**Where it is recorded.**
- The daemon's calibration record (sidecar) carries `credit_input`, the series the fit actually
  used (`"none"` when the flag is off or the series was missing, so no credit column reached the
  fit), and `credit_input_configured`, what settings asked for
  (`regime/hmm_regime.py::credit_input_id`). The two differ only when the series was missing.
- `PitHmmConfig.credit_spread_series` is in the replay's cache key (`PIT_HMM_CACHE_VERSION` 4).
- `paper_rules_family`'s calibration cell records it as `C`.
  `execution/validation_owner.py::_calibration_mismatch` compares `C` with the live input and
  reports main_pipeline as unvalidated on a mismatch; a cell without `C` predates the change and
  counts as `BAMLH0A0HYM2`.
- A missing series is left out of the fit, as before (no fabricated values).

**Rollback.** `HMM_CREDIT_SPREAD_SERIES=BAMLH0A0HYM2` (Settings → Tunables → "Regime Model", or the
runtime flags store), or `HMM_CREDIT_SPREAD_FEATURE_ENABLED=False` for no credit input.

### Fit ensemble: the calibrated risk-on averaged over several fits (2026-11-23)

**Why.** One fit's calibrated risk-on depends heavily on its random seed and training window. On the
same days, six single fits (seeds {42, 1, 2} × windows {400, 730}) differed by a median of 0.33 in
risk-on, and two seeds of the same 400-day fit disagreed on the veto on 15% of days. Sizing, the
RISK ON downgrade, the RECESSION agreement and the `hmm_regime` veto all read that one number.

**Change.** `HMM_ENSEMBLE_SEEDS` (default `[42, 1, 2]`) × `HMM_ENSEMBLE_WINDOW_DAYS` (default
`[504, 730]`) gives six fits. Each fit uses only the last *w* calendar days of SPY and macro history
(the replay slices its window the same way), and each runs `calibrated_regime` with the usual T,
floor, k and w. `regime.hmm_regime.combine_calibrated` then averages P(bull), P(sideways) and
P(bear) over the usable members:
- **Usable member:** finite readings and labels that are not ambiguous. Every other member is
  excluded and the rest renormalized (graduated degrade).
- **Majority rule:** with fewer than ceil(n/2) usable members there is no reading (fail closed,
  reported like an ambiguous single fit).
- **Risk-on:** risk_score = clip(w·P(sideways) + P(bear)) is linear in the probabilities, so the
  ensemble risk-on is the mean of the members' risk-on.
- **Label:** the argmax of the averaged probability mass.

**What is unchanged:**
- The raw/uncalibrated path (`raw_risk_on_probability`, the flag-off result) is still the single
  seed-42 detector on the full frame.
- `MacroEngine` keeps one warm detector per member and rebuilds the set when the settings change
  (runtime flags).
- When the SPY frame passed in is shorter than the longest window, the engine tops it up once from
  `HistoricalStore.get_bars("SPY")`. Read-only on a synthetic cycle. A member whose window is still
  not covered is excluded with `insufficient_history`; it is never fitted on less data.

**Measured (2007–2026 point-in-time replay, BAA10Y credit input, T = 64, floor 0.03; scratch
study, nothing written). Each table uses only the days on which every fit in it has a reading.**

Step 0, the live window (3,507 common days, 2007-01-11..2026-11-19):

| | size by risk-on: Sharpe / MaxDD | veto flips/yr |
|---|---|---|
| single fit (42, 504), the live configuration before this change | 0.555 / −14.3% | 7.8 |
| **mean of 6, windows {504, 730} (shipped)** | **0.660 / −12.3%** | 5.2 |
| mean of 6, windows {400, 730} | 0.623 / −13.2% | 4.5 |
| buy & hold | 0.442 / −56.2% | 0 |

Earlier study, windows {400, 730} (3,009 common days):

| | size by risk-on: Sharpe / MaxDD | block at risk-off > 0.8: Sharpe / MaxDD | veto flips/yr |
|---|---|---|---|
| single fit (42, 400) | 0.54 / −16.6% | 0.69 / −17.5% | 8.0 |
| median single fit of 6 | 0.67 / −13.9% | 0.70 / −24.7% | 6.1 |
| mean of 6 fits | 0.73 / −9.8% | 0.49 / −26.9% | 4.9 |
| no credit, single (42, 400) | 0.75 / −12.4% | 0.61 / −25.3% | 8.1 |
| no credit, mean of 6 | 0.83 / −10.2% | 0.56 / −25.4% | 3.7 |

Reading the tables:
- **Pre-registered rule.** Ship {504, 730} if its sizing Sharpe ≥ the live single fit's and its
  MaxDD is no worse. It passed.
- **What it improves.** The ensemble improves what is live (`HMM_REGIME_GATE_MODE=size_down`) and
  halves veto flipping.
- **What it worsens.** It worsens the old `block` mode, because averaging pulls readings off the
  extremes and so blocks fewer days. That mode is off by default.
- **Credit input.** In this study, no credit input sized slightly better than BAA10Y. The credit
  default was not changed here.

**Where it is recorded:**
- **Sidecar.** The calibration record carries `ensemble_id` (e.g. `"s1,2,42|w504,730"`),
  `ensemble_seeds`, `ensemble_window_days`, `members_total`, `members_used`, `min_members`,
  `ensemble_complete` (false, with a WARNING log, when a reading comes from only some of the
  members: the validation cell's `E` names the configured ensemble, not the members used) and
  per-member `{seed, window_days, fit_id, as_of, risk_on, label, excluded_reason}`.
- **Replay.** `validation/pit_hmm_regime.py::build_pit_hmm_ensemble_series` runs one cached replay
  per member and combines each (T, k) cell with the same `combine_calibrated`. Its raw columns are
  the primary member's (`PIT_HMM_CACHE_VERSION` 5 adds `p_bull` and `p_sideways` per cell).
- **Validation.** `paper_rules_family` records the ensemble as the calibration cell's `"E"`.
  `execution/validation_owner.py` marks main_pipeline unvalidated when live differs. A cell without
  `E` counts as the old single fit, `"s42|w504"`, and an unreadable one fails closed.

**Rollback.** `HMM_ENSEMBLE_SEEDS=[42]` and `HMM_ENSEMBLE_WINDOW_DAYS=[504]` (`.env` JSON list or
the runtime-flags store) is one fit, seed 42, on the last 504 days. This is the single fit of
before. It is not bit-identical: the live fit used to see the whole SPY frame passed in, about 504
days, and now sees exactly the window.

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
