# Regime-adaptive PR A: calibrated HMM regime measure (walkthrough)

Plan: `/Users/kevinlee/.claude/plans/swift-purring-bubble.md`, section "PR A". Branch
`regime-calibrated-hmm-measure`.

## What

An opt-in calibrated HMM regime measure, behind `HMM_REGIME_CALIBRATION_ENABLED` (default `False`,
`DANGEROUS_KEYS`). It is computed once, in `macro_engine.py::compute_hmm_risk_on_probability`.
That function's `risk_on_probability` is what both DTO builders (`pipeline/production_steps.py`,
`pipeline/advisory_inputs.py`, neither edited) pass into `MacroEconomicDTO.hmm_risk_on_probability`.
So the four consumers switch together:

| Consumer | Reads | Raw (flag off) | Calibrated (flag on) |
|---|---|---|---|
| `signals/regime_multiplier.py` -> sizing | p | Kelly x P(bull) | Kelly x (1 - risk_score) |
| `dto_models.py` RISK ON->NEUTRAL | p < 0.30 | P(bull) < 0.30 | 1 - risk_score < 0.30 |
| `dto_models.py` RECESSION kill-switch agreement | 1 - p > 0.70 | 1 - P(bull) | risk_score |
| `execution/risk_gate.py::hmm_regime_check` | 1 - p > 0.80 | 1 - P(bull) | risk_score |

Here `risk_score = clip(HMM_SIDEWAYS_RISK_WEIGHT * P(sideways) + P(bear), 0, 1)`.

## Files

- `regime/hmm_regime.py` adds `state_means_raw`, `identify_states_by_mean_risk`,
  `filtered_posteriors`, `fit_id` and `calibrated_regime`. Nothing existing calls them, so the raw
  `predict_proba` path is unchanged.
- `macro_engine.py` adds `drop_partial_session_row`, `_utc_now` (a seam for tests), `_json_safe`
  and `MacroEngine._apply_hmm_calibration`. `compute_hmm_risk_on_probability` returns the
  untouched `predict_proba` dict when the flag is off.
- `shared/market_hours.py` adds `has_regular_session_closed`: the ET clock is at or past 16:00 on
  that ET date. It is purely additive and covered in `tests/test_shared_market_hours.py`.
- `settings.py` adds the four settings and their validators. `settings_keysets.py` adds the
  safety-critical reason for the flag. `shared/env_io.py` adds the four keys to `ALLOWED_KEYS`.
- Tests: `tests/test_hmm_regime_calibration.py` (new), `tests/test_shared_market_hours.py`
  (extended).
- Docs: `docs/regime_model_tuning_guide.md` (new section), `docs/signals/regime_multiplier.md`
  (flag effect, and the stale "None -> 1.0" text fixed to NaN -> size 0),
  `docs/architecture/signal-engines.md`, `docs/RUNBOOK.md` §3.6,
  `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`. The generated `docs/settings_liveness.json` and
  `docs/settings_field_census.*` were regenerated.

## Why

- **Saturation.** Persistent level features make the posteriors overconfident (live 4.8e-21 ...
  1.0). Temperature `T` divides each row's emission log-likelihood. The k-session mean of
  *filtered* rows limits a one-day flip to 1/k of the reading.
- **Labels by variance.** A calm, tight "sideways" state ranks as the riskiest and reads as fully
  risk-off. The new labels use the fitted means of `realized_vol_20d` and `vix_level` in raw units.
  If the two orderings disagree, the result is None (fail closed).
- **Smoothed interior rows.** hmmlearn's `predict_proba` is forward-backward, so averaging its
  interior rows would look ahead. `filtered_posteriors` is an explicit forward-only pass.
- **Partial bar.** On the calibrated path, today's still-forming SPY bar is dropped before 16:00
  ET. A future-dated or undatable last row is also dropped (fail closed).

## Tests (`tests/test_hmm_regime_calibration.py`, 58 tests)

- Mean labels vs variance labels on a hand-set model where they differ. Ambiguous cases (orderings
  disagree, ties, missing column) give None. 2-state and 4-state labelling.
- Filtering. Rows are probabilities. At T = 1 the last row matches `model.predict_proba(X)[-1]` to
  1e-9 (full and truncated frames). T = 1, k = 1 with variance labels reproduces today's
  `risk_on_probability` to 1e-9.
- Perturbation at t in {120, 250, 401, 600}. Every row after t is mutated. Row t (and every row
  <= t) of the forward pass on `features[:t+1]` is bit-identical to the full mutated frame
  (`np.array_equal`).
- T > 1 reduces saturation. Results are deterministic. Bad T, k or w raise.
- `calibrated_regime`: sideways reads about 0.5 at w = 0.5; bull reads about 1 and bear about 0;
  w = 0 is bear-only. The k-session mean uses only rows <= `as_of` and is unchanged when later rows
  are mutated. k smooths a one-day flip. Ambiguous labels give all-None. `fit_id` and the echoed
  T/k/w are checked.
- Partial-session drop: before close, after close, the previous day, future-dated, undatable.
- `macro_engine` with the flag off: two fresh engines give identical dicts with exactly the old
  keys. The return value *is* the detector's `predict_proba` object. No sidecar is written even
  with `persist=True`.
- `macro_engine` with the flag on: the raw value is kept, `risk_on_probability` equals the
  calibrated value, and the sidecar is written and JSON-safe. `persist=False` writes nothing.
  Today's partial bar is dropped. Ambiguous labels give None. A calibration exception gives None
  with the error recorded; there is no crash.
- Consumer coherence (bull, sideways, bear). DTO, regime multiplier, risk gate and RISK ON
  downgrade all read the same calibrated value. In the sideways case the BUY is not vetoed, where
  raw 1 - P(bull) would veto it.
- Settings defaults are today's behavior. Validators reject out-of-range values. The flag is in
  `DANGEROUS_KEYS` and all four keys are in `ALLOWED_KEYS`.

## Disclosed limits

- With the flag on, the snapshot's `hmm_risk_on_probability` is the calibrated value. The raw value
  is only in `OUTPUT_DIR/hmm_regime_calibration.json` and the INFO log. A raw pass-through needs
  `pipeline/production_steps.py`, which is a no-touch file this week, so it is a follow-up.
- Ambiguous labels give None: sizing is 0 (NaN multiplier), but the risk gate's `hmm_regime`
  check *passes* on None (existing "unavailable - skipping" behavior), and the downgrade and
  kill-switch agreement don't fire.
- T and k defaults (1.0, 1) are placeholders until PR C's point-in-time validation chooses them.
- The fit itself (expanding window, `HMM_N_INITS=1`, refit cadence, cold fits in separate
  processes) is unchanged. Label instability *between* fits is visible through `fit_id` but is not
  fixed here.
- Half days are treated as closing at 16:00, so the partial bar is dropped for longer than
  needed (the conservative direction).

## Rollback

`HMM_REGIME_CALIBRATION_ENABLED=False` (Settings -> Feature Flags / runtime flags store; typed
confirmation). The next cycle returns the raw P(bull). A leftover sidecar is inert.

## Follow-up commit: near-tie tier merge (coordinator decision "Option A")

**Problem found by the first live dry check.** The 2026-11-18 live fit had two near-identical calm
states: vol 0.104064 vs 0.104069, VIX 16.29 vs 16.04, ranked in opposite orders. The strict
"orderings must agree" rule returned None every cycle. With the flag on, sizing would have been 0
indefinitely.

**Change.**
- `HMMRegimeDetector.mean_risk_tiering()` merges near-tied states into risk tiers with union-find.
  Two states are one tier when their vol means are less than `MEAN_RISK_TIE_VOL_REL = 0.10` apart
  (relative) and their VIX means less than `MEAN_RISK_TIE_VIX_POINTS = 1.5` points apart. Both are
  module constants, set a priori.
- Tiers are ordered by mean vol. The result is ambiguous (None) only if the tier VIX order
  disagrees (`order_disagreement`), tiers tie (`tied_tiers`) or there is a single tier
  (`single_tier`).
- Labels are bull (lowest tier), sideways (between) and bear (highest). For 4+ states the middle
  tiers are now "sideways", not `state_<rank>`.
- `identify_states_by_mean_risk` returns the tiering's labels.
- `calibrated_regime` records `tiers`, `merged_states`, `ambiguity_reason` and `tie_tolerances`.
  Its `regime_state_label` is now the label with the most smoothed mass, so two merged bull states
  splitting their mass can't mislead it.
- Option B (more EM restarts) remains the existing `HMM_N_INITS` tunable, default unchanged. The
  tuning guide mentions it.

**New tests (66 in the file now).**
- The live-like case: states 0 and 1 both bull, state 2 bear, not ambiguous, no sideways mass.
- A vol gap above the tolerance with VIX in the opposite order gives `order_disagreement`.
- A VIX gap above the tolerance blocks a merge.
- A single tier gives `single_tier`, and `calibrated_regime` returns None for it.
- Transitive merge: 0~1 and 1~2 merge although 0 and 2 are not near each other.
- A disagreement inside a merged tier is ignored, but one between tiers is caught.
- The constants are pinned, and the sidecar carries the new fields.

**Live dry check and point-in-time check (nothing written).** The table is in
`docs/regime_model_tuning_guide.md` ("Measured on live data"). In short:
- PIT 2026-10-20 and 2026-11-03: raw P(bull) was 6.8e-9 and 0.008 (variance label "sideways").
  Calibrated reads about 1.0 (bull). This is consistent with the October lock-out hypothesis.
- 2026-11-18 and live: raw and calibrated both read bear, about 0.
- **No fit had a separate sideways tier.** The measure is therefore close to a calm/stress switch.
  `HMM_SIDEWAYS_RISK_WEIGHT` was inert on these dates, and T=5, k=5 barely softens the saturation
  (0.9965 / 0.00042). It would remove the calm-market lock-out, but it would not give partial size
  or stop full→zero flips. Choosing T and k is PR C's job.

## Follow-up commit: independent-review fixes

1. **NaN/inf can't read as full size.** `min(1, max(0, nan))` is 0, which would have turned a NaN
   into risk-on 1.0. Two changes close that:
   - `filtered_posteriors` rejects ±inf features as well as NaN, and raises on a non-finite
     posterior.
   - `calibrated_regime` raises on non-finite features, posteriors, mean posterior or score. It
     clips with `np.clip` only after those checks.
   macro_engine's except turns any of these into `None`. Tests cover an inf/-inf/NaN feature and
   a monkeypatched NaN posterior, both at the detector level and through macro_engine.
2. **Standardized features are refused.** With `HMM_STANDARDIZE_FEATURES_ENABLED` on, the
   tolerances are meaningless. The calibrated path returns `None` with
   `ambiguity_reason="standardized_features_unsupported"`.
3. **Partial bar is dropped before the fit (decision).** With the flag on, the partial row is
   dropped before `detector.fit`. The fit, the raw read-out and the filter now see the same frame.
   The result and sidecar say `raw_computed_on_dropped_frame: true`, and the flag-off path is
   byte-identical. Why this option rather than "keep the raw fit, disclose only":
   - With the flag on, the raw value feeds no consumer. It is a comparison figure, and comparing
     on the same frame is the honest comparison.
   - A still-forming intraday bar inside the fit shifts the fitted means. That moves the tier
     tolerances' inputs and the labels, so leaving it in would defeat the purpose of dropping it.
   - The warm detector (`persist=True`) is fit on the completed frame. A later flag-off refit
     simply refits on the full frame after `retrain_freq_days`.
   Test: with the clock before the close, flag off fits through the last bar (unchanged) and
   flag on fits through the previous session.
4. **`calibrated_as_of`** is in the result and the sidecar. `hmm_data_as_of`
   (`pipeline/advisory_inputs.py`, not edited) still reports the last SPY bar; switching it is a
   follow-up.

Nits:
- `regime_state_label=None` whenever the calibrated value is `None`.
- Every early `None` return writes an `unavailable` sidecar record (status, reason,
  `written_at_utc`), but only when the flag is on and `persist=True`.
- The transitive single-tier limit and the "tiers ordered on a VIX gap just over 1.5 points"
  limit are documented in the tuning guide.
- `test_four_states_generic_middle` is renamed `test_four_states_middle_tiers_are_sideways`.
- **mock.ts parity checked, nothing to add.** Live `/settings` (`api/pilots_api.py`
  `_TUNABLE_GROUPS`, "Regime Model") exposes only `HMM_N_STATES`, `HMM_RETRAIN_FREQ_DAYS` and
  `HMM_RISK_OFF_BLOCK_THRESHOLD`; `HMM_N_INITS` and the other HMM settings aren't tunables either.
  The three new numeric settings therefore need no mock.ts entry. The master flag is already in
  the mock Feature Flags list.

