# Forecast review fixes (2026-12): walkthrough

Plan: `.claude/forecast_review_2026_12_fixes_implementation_plan.md`. Tracker:
`.claude/forecast_review_2026_12_fixes_task.md`. Detail and rationale:
`docs/known_issues/forecast_review_2026_12_fixes.md`.

## What changed

### The five review findings
1. **MC point = GBM median, not mean** (`forecasting_engine.py`). With zero drift the
   lognormal mean sits `exp(sigma^2 h / 2)` above price, a variance-only upward bias.
   `monte_carlo_median` is now the blend-eligible model; `monte_carlo` (the mean) stays a
   measurement-only ledger row that keeps `model_bounds` and `band_scale`.
   Side decision: `signals/forecast_alignment.py` gains `NEUTRAL_BAND_PCT = 1.0`, so a
   forecast within +/-1% of price scores 0 (no directional view), not -10/+5.
2. **Per-horizon band-calibration lookback** (`forecasting/forecast_tracker.py`,
   `band_calibration_lookback_days`): 180/180/348/522 days for h = 10/30/60/90, so the
   60- and 90-day bands can ever reach the minimum independent sample.
3. **No "looks annualized" rescale** in `run_monte_carlo`: daily |mu| > 0.05 or
   sigma > 0.5 returns a NaN tuple with a log line instead of silently dividing.
4. **`clean_log_returns`**: log returns from the last finite positive close, so one zero
   or NaN close no longer yields +/-inf and drops the MC model.
5. **Read paths never write the ledger**: `api/metrics_api.py` and
   `engine/llm_commentary.py` pass `persist_forecast=False`.

### Playbook follow-ups
- (a) Gate weights shrink half-way to equal: `FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK`
  (default 0.5); `compute_naive_gate(equal_weight_shrink=)` defaults to 0 (pure).
- (b) `monte_carlo_t` shadow row: GJR-GARCH-t `nu`, unit-variance t shocks, same log
  shift, no band scale; never blend-eligible, never in skill arithmetic.
- (c) `forecasting/forecast_band_aci.py` + `scripts/forecast_skill_report.py --aci`:
  adaptive conformal coverage with delayed feedback, report-only.
- (d) `har_t_test` relabelled "DM-type test (EWC fixed-b)";
  `scripts/garch_vol_qlike_report.py` scores GJR-GARCH-t vs EWMA vs 20-day std with QLIKE,
  offline bars only.

## Before / after (same inputs, `origin/main` vs this branch)

| Check | main | branch |
|---|---|---|
| MC h=30, mu=0, sigma=1% / 2% / 3% daily: published point | 100.19 / 100.69 / 101.50 (mean) | 100.03 / 100.06 / 100.08 (median) |
| `run_monte_carlo(100, 0, 0.25, 10)` | "annualized" -> 92–108 band | 26–348 band (real 25%/day vol) |
| `run_monte_carlo(100, 0, 0.6, 10)` | rescaled, 82–121 | NaN + log line |
| `run_monte_carlo(100, 0.06, 0.01, 10)` | mu/252, 95–105 | NaN + log line |
| log returns of closes 100, 101, 0, 102, 103 | nan, 0.01, -inf, inf, 0.0098 | 0.01, 0.0099, 0.0098 |

Student-t shadow, t/Gaussian band log-width ratio: h=1 0.946, h=5 0.981, h=10 0.989,
h=30 0.999. As expected, summed i.i.d. t shocks converge to Gaussian, so the t row will not
cure multi-day under-coverage; that needs volatility clustering.

Not measured live: the container has no ledger or bar store
(`~/.stockpy_local` is empty), so `--aci` and the QLIKE report were run only on test
fixtures (the QLIKE script reports SPY "unavailable" and makes no network call).

## Paper behaviour changes (defaults)
- Published MC point is the median; `monte_carlo_median` starts cold in the gate.
- Forecast-alignment +/-1% neutral band (advisory goldens: MSFT -10 -> 0).
- Gate weights shrink 0.5 toward equal where two or more models are admitted.
- Out-of-range daily mu/sigma give no MC forecast instead of a rescaled one.
- New setting `FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK` (0.5).

## Follow-ups not done
- Closed-form GBM quantiles instead of simulation.
- Count how often >= 2 models are admitted (from recorded `gate_admitted` lists) before
  claiming a benefit from the shrink.
- Read `--aci` and the QLIKE report on the live ledger / bar store.
- `scripts/` backfill keeps lambda = 0; the advisory path records a t row only on a refit.
