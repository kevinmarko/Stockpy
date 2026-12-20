# Forecast review fixes + playbook follow-ups (one PR, session branch `goteamgo/affectionate-dirac-7uq0wq`)

## Context
The 2026-12 `/code-review xhigh` found five forecasting defects. Fixes 2, 4 and 5 are merged on the session branch with tests green. Fix 1 (publish the GBM median) is ~80% done in its worktree; it paused when plan mode turned on, and ~38 pinned tests still need rewriting. Fix 3 (drop the "annualized" rescale) hasn't started.

The operator now wants the follow-ups from their **Stockpy Forecasting Playbook** (artifact, 2026-12-14) in the same PR:
- (a) the forecast-combination puzzle
- (b) fat-tailed Monte Carlo
- (c) adaptive conformal intervals
- (d) Diebold-Mariano/QLIKE evaluation

Fable advised on each (read-only); its recommendations are adopted below. The 12-09 "Forecast maths review" doc is about a different project and is not used.

## Already done / in flight
| Item | State | Next step |
|---|---|---|
| Fix 2 per-horizon band window | merged (ecf78730) | — |
| Fix 4 clean log returns | merged (8441d525) | — |
| Fix 5 read paths don't persist | merged (b2552348, b23f1d8d) | — |
| Fix 1 MC median (Opus) | worktree, uncommitted | **Resume the same agent** (SendMessage): rewrite the pinned tests, add test (b), docs, remove the `node_modules` symlink, commit. Then I merge. |
| Fix 3 drop "annualized" rescale (Sonnet) | not started | After fix 1 merges. Spec unchanged: `MC_DAILY_MU_MAX=0.05`, `MC_DAILY_SIGMA_MAX=0.5`, NaN tuple above either. |

**Fix 1 side decision to surface in the PR:** `signals/forecast_alignment.py` gains `NEUTRAL_BAND_PCT = 1.0`. A forecast within ±1% of price now scores 0 ("no directional view"), not −10 or +5. Without it, every zero-drift name where Monte Carlo is the only survivor would score −10, because the seeded median sits a hair below price. This is a paper-behaviour change.

## Playbook follow-ups

### (a) Shrink gate weights toward equal (Sonnet, parallel now)
- `forecasting/forecast_tracker.py::compute_naive_gate` gets a new arg `equal_weight_shrink: float = 0.0`. The pure default is unchanged.
- The shrink applies after the admitted-and-produced set is final: `w = lam/k + (1-lam)·inv_i/Σinv`. Non-finite `lam` → 0; clamp to [0,1].
- New setting `FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK` (default **0.5**, ships on), plumbed through `forecasting_engine.py::_read_naive_gate_settings` / `_naive_gated_forecast`. Add it to `shared/env_io.py::ALLOWED_KEYS` and the settings census test.
- Tests:
  - k=1 unchanged
  - lam=0 bit-identical to today
  - lam=1 gives equal weights
  - weights sum to 1
  - a non-produced model is excluded before the shrink
  - NaN lam
- Paper change: `Forecast_h` moves wherever two or more models are admitted.
- Before claiming a benefit, report how often two or more models are admitted, using the recorded gate lists.

### (b) Student-t Monte Carlo as a measurement-only shadow (Opus, after fix 3)
- `volatility/garch.py`:
  - New `estimate_gjr_garch_fit(df, horizons)` returns `{term_structure, nu, fitted}`.
  - The existing term-structure method delegates to it and keeps its return shape.
  - nu comes from `res.params["nu"]`; pin that with a test.
- `forecasting_engine.py`:
  - New helper `_mc_student_t_band`. Shocks are `standard_t(nu)·√((nu−2)/nu)`. It applies the same `band_log_shift` and no `band_scale`; the point is `S0·exp(mu·h)`.
  - Carry nu through `_estimate_daily_sigma_multi_horizon`.
  - No row when nu is missing, non-finite, ≤2.05, the fit fell back, or the term structure was precomputed without nu. A Gaussian band is never recorded under the t name.
- `forecast_tracker.py`:
  - Add `MODEL_MONTE_CARLO_T` to `ALL_MODEL_NAMES`, `NON_BLEND_MODEL_NAMES` and `_SKILL_ARITHMETIC_EXCLUDED`.
  - Update the `len(ALL_MODEL_NAMES)` test.
  - Record it via `recordable_forecasts` + `model_bounds`.
  - Fix the "only monte_carlo publishes bounds" comments.
  - Add it to the `--models` example in `scripts/forecast_skill_report.py`.
- Tests:
  - unit variance of the scaled shocks
  - each no-row case
  - it can never be admitted by the gate
  - published columns byte-identical with and without it
  - lookahead perturbation on the fit helper
- No paper change. The PR states the expected result: the t band will be **the same or slightly narrower**. Summed i.i.d. t shocks converge to Gaussian; real multi-day fat tails come from volatility clustering.

### (c) Adaptive conformal intervals, report-only (Opus, parallel now)
- New pure module `forecasting/forecast_band_aci.py`, plus an `--aci` section in `scripts/forecast_skill_report.py`. It reads via `completed_rows_frame`.
- Delayed feedback, pooled per horizon and ordered by forecast day:
  `alpha_t = clip(alpha_prev + γ·(α − mean(err of rows matured strictly before t, not yet consumed)), 0.001, 0.5)`.
  Scale = the `(1−alpha_t)` quantile of standardized |e| (rows matured before t, `compute_band_scale` standardization) ÷ z, capped at `MC_BAND_CALIBRATION_MAX_SCALE`. γ=0.005, α=0.10.
- Output per horizon: coverage for the raw band, the current split-conformal band and the adaptive band, with n and n_eff; `None` below the minimum.
- Tests:
  - perturbing actuals due on or after t leaves alpha and scale up to t bit-identical
  - a constant-miss stream drives alpha to the floor
  - empty input gives an honest unavailable
- No paper change. `band_scale` stays as it is.

### (d) Evaluation (Sonnet; QLIKE part after (b)'s garch helper lands)
- Diebold-Mariano is already there: `har_t_test` is a DM-type test with fixed-b EWC variance, which is more robust than the HLN correction. Only relabel it "DM-type (EWC fixed-b)" in the report.
- New `scripts/garch_vol_qlike_report.py`:
  - offline bars via `data/eod_bar_store.py` (`allow_fetch=False`; unavailable if missing, no yfinance fallback)
  - walk-forward on closes ≤ t, refit every 5 sessions, h=1 and 10
  - forecasts: GJR-GARCH-t vs EWMA λ=0.94 vs 20-day std
  - proxy = Σ squared log returns; drop and count proxy < 1e-12
  - QLIKE = RV/σ² − ln(RV/σ²) − 1; by-date differentials through `har_t_test`
  - fallback fits reported separately via the `fitted` flag
- Tests: future-bar perturbation, QLIKE = 0 for a perfect forecast, EWMA matches a hand calculation.
- No paper change. Run it in a cloud session, never on the Mac.

## Execution order and model tiers
1. Resume fix 1 (Opus, same agent). In parallel, start **(a)** (Sonnet) and **(c)** (Opus: the delayed-feedback lookahead needs care). All work in worktrees.
2. Merge fix 1, then launch fix 3 (Sonnet).
3. Merge fix 3, then launch **(b)** (Opus: new ledger name and plumbing through the recording block).
4. After (b)'s garch helper lands, launch **(d)** (Sonnet).

I merge each worktree into the session branch and resolve conflicts. If a Sonnet agent stalls, I re-run that piece on Opus and say so.

## Documentation
- `docs/known_issues/forecast_review_2026_12_fixes.md` (new, indexed in the known_issues README): the five fixes plus the four follow-ups.
- `docs/architecture/signal-engines.md`: what Monte Carlo publishes; the shrink; the t shadow.
- `docs/signals/forecast_alignment.md`: the neutral band.
- `docs/known_issues/forecast_ito_double_correction_and_horizon_units.md` (fixes 1 and 3). `forecast_mc_band_undercoverage_2026_11.md` is already updated by fix 2.
- `docs/FEATURE_TIER_HISTORY.md` entry.
- PR artifacts: `.claude/forecast_review_2026_12_fixes_{implementation_plan,task,walkthrough}.md`.
- CLAUDE.md is untouched.

## Verification
- Every agent's targeted tests, plus the pinned set: `test_forecast_tracker.py`, `test_forecast_rebuild_f1/f2/f3.py`, `test_pilots_forecast_skill.py`, `test_pilots_forecasts.py`, `test_forecasting_step_fallback_disclosure.py`, `test_scoring_signals.py`, `test_forecasting_engine.py`, `test_forecast_mc_band_calibration.py`, `test_forecasting_log_return_cleaning.py`, `test_read_paths_do_not_persist_forecasts.py`, `test_measure_settings_census.py`, and the new test files.
- Webapp: `npm run --prefix webapp typecheck` plus vitest for ForecastViewer/Observability (mock.ts changed). It is fixture-only, so no browser check.
- Before/after script: the MC point no longer drifts with σ; a zero-close history gives a finite forecast; `run_monte_carlo(100,0,0.25,10)` → NaN.
- Run the `--aci` report and the QLIKE script once on whatever offline data the container has; if none, say so.
- `make local-ci ARGS="--profile quick"`, with results pasted into the PR.
- Push, open a draft PR that lists every paper-behaviour change (MC median, neutral band, weight shrink), and subscribe to it. The merge is left to the operator, because the published `Forecast_h` feeds the advisory score that sizes the Robinhood queue.
- Call ReportFindings with outcomes for the 5 important findings.
