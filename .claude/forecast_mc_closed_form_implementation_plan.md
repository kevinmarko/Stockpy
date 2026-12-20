# Closed-form GBM quantiles for the Gaussian Monte Carlo (follow-up to PR #1730)

## Context
`ForecastingEngine.run_monte_carlo` (`forecasting_engine.py:916`) simulates i.i.d. Gaussian daily
shocks: 4000 paths × T days. The terminal log return is the sum of T i.i.d. N(μ, σ²) draws, so it
is **exactly** N(μT, σ²T). The simulation only reproduces a known answer and adds sampling noise:

- median = S0·e^(μT), mean = S0·e^(μT + σ²T/2)
- p5 / p95 = S0·e^(μT ∓ z·σ√T), where z = Φ⁻¹(0.95) = 1.6448536…

The noise is about 0.02·σ√T in log terms. With the fixed seed it pushes the zero-drift median
slightly below price at every horizon, which is half of why the ±1% neutral band was needed. It
also costs time: about 3.6 ms per call, about 18 ms per symbol per cycle across 5 horizons, all
for numbers known exactly. PR #1730 listed this as a follow-up.

Outcome: the same contract with exact values, no RNG, and about 100× faster.

## Change (one function)
`forecasting_engine.py::run_monte_carlo`. Replace the simulation block with the closed form.
- Keep the signature and return shapes exactly as they are:
  - `(mean, p5, p95)` / `(…, median)`
  - every early return: `days_forward <= 0` / `simulations <= 0` → start_price tuple; non-finite or negative σ → NaN; the `MC_DAILY_*` bounds → NaN + log line
  - the exception → NaN
- `simulations` and `seed` stay in the signature for compatibility. The docstring will say they no longer affect the Gaussian result.
- z from stdlib `statistics.NormalDist().inv_cdf(0.95)`, computed once as a module constant `_MC_Z95` (no new dependency).
- `band_scale` and `band_log_shift` use the existing formulas unchanged. Applied to the exact quantiles, `band_scale` gives `median·e^(±k·z·σ√T)`.
- σ = 0 gives p5 = p95 = median = mean. That matches today, where a zero-variance simulation already returns that.
- Rewrite the docstring: closed form, why it is exact, what `simulations`/`seed` mean now.

**Unchanged:**
- `_mc_student_t_band` stays simulated, because the sum of t shocks has no closed form. It keeps using `FORECAST_MC_RANDOM_SEED`. Its t vs Gaussian comparison now compares a simulated t band against an exact Gaussian one. The docstring will say so.
- `FORECAST_MC_RANDOM_SEED` stays. Only the t shadow uses it now. Its `settings.py` description and the `shared/env_io.py` comment get updated.
- The callers: `forecasting_engine.py` lines ~1999 and ~2273, and `pipeline/production_steps.py` ~2078. They take index 3 (the median) and the band as before.
- No new model name and no ledger break. New `monte_carlo` / `monte_carlo_median` rows differ from the old seeded ones only by the sampling noise, which is well inside a day's price move.
- **The ±1% neutral band stays.** With zero drift (most symbols, after drift shrinkage), the median now equals price *exactly*. Without the band, `forecast_price > current_price` is False, so an exactly flat forecast would score −10 ("erosion"). Only the band's stated rationale changes: it is now "an exactly flat or near-flat forecast is no directional view", not "simulation noise".

## Tests
New `tests/test_forecast_mc_closed_form.py`:
- Values equal the formulas to 1e-12 for several (μ, σ, T), and for `band_scale` ≠ 1 and `band_log_shift` ≠ 0.
- Agrees with a large independent simulation (200k paths, its own RNG) within a statistical tolerance, at h = 1/10/90.
- Deterministic: the same output for any `seed`/`simulations` value, and no RNG is called (patch `np.random.default_rng` to raise).
- With zero drift the median == start_price exactly. Mean/median = e^(σ²T/2) exactly.
- The early-return cases are unchanged: NaN inputs, out-of-range bounds, `days_forward <= 0`, a 3- vs 4-tuple.

Update existing tests that pin seeded simulation values (`tests/test_forecasting_engine.py`,
`test_forecast_mc_band_calibration.py`, `test_bug_fixes.py`, `test_forecast_parallel.py`,
`test_forecast_mc_student_t_shadow.py`, `test_forecasting_drift_shrinkage.py`, and any advisory
goldens that move). Each one keeps its intent: an assertion about the noise ("roughly equal",
"varies with seed") becomes an exact one, and a pinned number gets the exact value with a comment.
A test that asserted run-to-run *variation* under `seed=None` checks the t shadow instead, or is
rewritten to assert determinism. Nothing is skipped or deleted.

Then re-run the wide forecasting set (the same 106-file selection as PR #1730) and
`signals/forecast_alignment` + advisory golden tests. If the goldens move, regenerate them and
state the diff in the PR.

## Docs
- `docs/known_issues/forecast_review_2026_12_fixes.md`: mark the closed-form follow-up done, with the measured speed-up.
- `docs/architecture/signal-engines.md`: the Monte Carlo bullet describes the closed form.
- `docs/known_issues/forecast_ito_double_correction_and_horizon_units.md`: a short note that the formula is now evaluated exactly.
- `signals/forecast_alignment.py` docstring and `docs/signals/forecast_alignment.md`: the new neutral-band rationale.
- A `docs/FEATURE_TIER_HISTORY.md` entry.
- PR artifacts: `.claude/forecast_mc_closed_form_{implementation_plan,task,walkthrough}.md`.
- CLAUDE.md is untouched.

## Branch and execution
- PR #1730 was squash-merged, so restart the session branch `goteamgo/affectionate-dirac-7uq0wq` from `origin/main`. Its old commits are all in main via the squash, so a force-with-lease push is fine.
- I do it myself, with no subagents. It is one function plus test updates, small enough that handing it off would cost more than it saves.

## Verification
- New and updated targeted tests green, plus the wide forecasting selection.
- Before/after script:
  - per-call time, old vs new
  - median at μ=0 equals price exactly
  - p5/p95 vs a 200k-path simulation
- `make local-ci ARGS="--profile quick"`, with the table pasted into the PR.
- The PR states the paper change: MC values shift only by the removed sampling noise, and the zero-drift median is now exactly price. Draft PR, subscribe, then merge myself once it is green and self-reviewed. That follows your merge go-ahead for the last PR. If you would rather review this one first, say so when approving.
