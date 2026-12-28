# Forecast review fixes and playbook follow-ups (2026-12-20)

**Status:** fixed in code (branch `goteamgo/affectionate-dirac-7uq0wq`). Paper behaviour changes are listed
at the end. Source: a `/code-review` (xhigh) pass over the forecasting subsystem on 2026-12-20, plus four
follow-ups from the operator's *Stockpy Forecasting Playbook* (2026-12-14).

## Live symptom

The discovery-scan summaries of 2026-12-16 and 12-17 report "All forecasts used the fallback (0.0%
upside)". That is the F3 naive gate working as designed (no model has yet beaten the price-stays-flat
forecast by the required margin), not a crash. The fixes below make what the gate scores honest and
make the long-horizon bands calibratable. None of them forces a model past the gate.

**Label (2026-12-28):** the discovery scans of 12-24, 12-25 and 12-28 still read "0.0% upside" on every
name. `engine/advisory.py::_build_rationale` now names a stand-in forecast as "no 30-day forecast" with the
reason, and the MCP `get_recommendation` / `trigger_forecasting` line says "none (stand-in $X, not a
prediction; scored as neutral)". Wording only: the price, `forecast_30d_pct`, scores and actions are unchanged.

## The five findings

| # | Where | Defect | Fix |
|---|---|---|---|
| 1 | `forecasting_engine.py::run_monte_carlo` / `generate_forecast` | The published Monte Carlo point was the lognormal **mean** `S0·exp(μh + ½σ²h)`. With `shrink_drift` zeroing μ for most symbols, the ½σ²h term became the forecast's direction: about +4.5% at h=90 for a 50%-vol name, purely from variance. | Publish the **median** `S0·exp(μh)`, which minimises the ledger's median \|log error\| metric. `monte_carlo_median` became blend-eligible; `monte_carlo` (the mean) stays recorded, with its band and `band_scale`, as measurement-only. The two series never mix under one name. |
| 2 | `forecast_tracker.py::mc_band_calibration_many` | A fixed 180-day window can never hold 40 matured rows / 3 non-overlapping outcomes at h=60/90, so those bands could never be calibrated. | `band_calibration_lookback_days`: per horizon, `max(window, ⌈(min_indep+1)·h·365.25/252⌉, ⌈(min_rows+h)·365.25/252⌉)`, which gives 180/180/348/522 days for h=10/30/60/90. One query from the widest window, filtered per horizon. |
| 3 | `run_monte_carlo` | A "looks annualized" heuristic divided a real daily σ > 0.20 by √252 and a real \|μ\| > 0.05 by 252, giving a band ~16× too narrow for very volatile names. | Both branches deleted. Daily \|μ\| > `MC_DAILY_MU_MAX` (0.05) or σ > `MC_DAILY_SIGMA_MAX` (0.5) returns the NaN tuple (CONSTRAINT #4). Monte Carlo drops out and the other models renormalise. |
| 4 | `generate_forecast` log returns | `np.log(h/h.shift(1)).dropna()` keeps ±inf from a zero close, so μ and σ become NaN and Monte Carlo was silently dropped. A trailing NaN close also switched off the F2 input-price guard. | `clean_log_returns` drops non-finite and non-positive closes before differencing. `last_close` is the last finite positive close. The ForecastingStep fallback uses the same helper. |
| 5 | `api/metrics_api.py`, `engine/llm_commentary.py` | Read-only paths called `advisory.evaluate()` without `persist_forecast=False`, so browsing a symbol wrote forecast-ledger rows. | Both pass `persist_forecast=False` (as the MCP server already did, sw080). |

### Side decision in fix 1: forecast-alignment neutral band

With μ=0 and Monte Carlo as the sole survivor, the seeded median sits a hair below the price, and
`signals/forecast_alignment.py` scored any forecast ≤ price as −10 ("structural price erosion"). It now
has `NEUTRAL_BAND_PCT = 1.0`: a forecast within ±1% of the price scores 0 ("no directional view").
Side effect: a real blend between 0% and +1% scores 0 instead of +5, and between −1% and 0% scores 0
instead of −10. The advisory goldens changed only for MSFT (−10 → 0, score 58 → 68).

## Playbook follow-ups

| Item | What | Paper behaviour |
|---|---|---|
| (a) Forecast-combination puzzle | `compute_naive_gate(equal_weight_shrink=)` and the setting `FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK` (default 0.5): `w = λ/k + (1−λ)·inv_i/Σinv` over the admitted-and-produced survivors. Estimated combination weights are noisy and rarely beat equal weights (Claeskens et al. 2016). The backfill script keeps λ=0. | Yes, wherever ≥2 models are admitted. |
| (b) Fat-tailed Monte Carlo | `monte_carlo_t`: a measurement-only shadow row with Student-t shocks (ν from the GJR-GARCH-t fit), recorded with its band for coverage scoring. **Expected result:** the band will be equal or slightly *narrower* than the Gaussian one. A unit-variance t has narrower 5/95 quantiles (ν=5: 1.56σ vs 1.645σ), and summed i.i.d. shocks converge to Gaussian. Real multi-day fat tails come from volatility clustering, which a constant-σ simulation lacks. | None. |
| (c) Adaptive conformal | `forecasting/forecast_band_aci.py` + `scripts/forecast_skill_report.py --aci`: Gibbs–Candès ACI with **delayed feedback** (an h-day miss counts only after its due day). Coverage of the raw, published (split-conformal) and ACI bands per horizon, over the same per-horizon pool as the published calibration. Report-only. | None. |
| (d) Evaluation | The skill report's HAR t-test on by-date loss differentials is already a DM-type test (fixed-b EWC variance, more robust than the HLN correction), now labelled as such. `scripts/garch_vol_qlike_report.py` does a walk-forward QLIKE comparison of GJR-GARCH-t vs EWMA (λ 0.94) vs 20-day std on offline bars. | None. |

## Paper behaviour changes (`git pull` changes these)

1. `MC_Target`, the static blend and the fallback `Forecast_h` use the GBM median (lower by about ½σ²h).
2. Forecast-alignment neutral band (±1% → 0).
3. Gate weights shrink halfway to equal when ≥2 models are admitted.
4. Out-of-range daily μ/σ refuse Monte Carlo instead of rescaling it.
5. `monte_carlo_median` has about one month of ledger history, so the naive gate treats it as immature at
   first: more symbols publish the naive price until it earns admission.

## Follow-ups not done here

- ~~A closed-form Monte Carlo~~ **Done (2026-12-20, follow-up PR).** `run_monte_carlo` now computes the
  GBM median, mean and p5/p95 exactly (`S0*exp(mu*T)`, `S0*exp(mu*T + sigma^2*T/2)`,
  `S0*exp(mu*T -/+ 1.6449*sigma*sqrt(T))`) instead of simulating 4000 paths. Values move only by the
  removed sampling noise (about `0.02*sigma*sqrt(T)` in log terms; e.g. the zero-drift h=30, sigma=2%
  median goes from 100.06 to exactly 100.00), so the ledger and the band-calibration history stay
  comparable and no cutover was needed. About 0.8 µs per call instead of about 3.6 ms. `simulations`
  and `seed` no longer affect the Gaussian result; `FORECAST_MC_RANDOM_SEED` now seeds only the
  Student-t shadow, which stays simulated (a sum of t shocks has no closed form). Tests:
  `tests/test_forecast_mc_closed_form.py`.
- ~~Count how often ≥2 models are admitted~~ **Tooling done (2026-12-20).**
  `python scripts/forecast_skill_report.py --gate` now prints, per horizon, the days with 0 (naive), 1, 2,
  3… admitted models, the days and symbols where the equal-weight shrink can act (≥2 admitted) and the
  most common admitted sets (`ForecastTracker.gate_side_by_side` activity: `admitted_size_counts`,
  `multi_model_days`, `multi_model_symbols`, `multi_model_sets`, `unrecorded_days`).
  **Live result (2026-12-20, read-only on the Mac ledger):** at h=10, 7,046 gated rows fell back to naive,
  63 admitted 1 model, 97 admitted 2 and 65 admitted 3 (most common sets ARIMA + Holt-Winters + Monte
  Carlo, then ARIMA + Monte Carlo); h=30 admitted anything on 12 rows, h=60/90 never. **Every admission
  is dated 2026-10-19 → 2026-11-19; from 2026-11-20 the gate admitted nothing**, although it kept
  recording 250–300 symbols a day. So the shrink currently changes no forecast.
- **The naive gate is structurally locked on a young ledger (found 2026-12-20).** The 2026-11-19 review
  (finding 12) made the gate count `n_eff`, non-overlapping outcomes (forecasts at least h trading days
  apart), instead of daily scored pairs. That was right: daily h-day forecasts share h−1 of their days.
  But `FORECAST_NAIVE_GATE_MIN_OBS` stayed at 60, a number sized for daily pairs. One non-overlapping
  outcome completes at most every h trading days, so 60 needs about 600 trading days of matured
  forecasts at h=10 (about 1,800 at h=30). The live ledger's matured ARIMA history starts 2026-07-10
  (112 forecast days at h=10, so `n_eff` ≈ 11), so no symbol can be admitted at h=10 before about late
  2028. It costs little today: on 3,243 matured h=10 days naive's median |log error| is 0.0450,
  gated_blend 0.0455 (slightly worse even while it still admitted) and the plain blend 0.0475. The
  operator chose (2026-12-20) to keep the threshold and **make the lock visible**: `--gate` now prints a
  `gate lock:` line per horizon (`scripts/forecast_skill_report.py::gate_lock_status`, from the same
  `naive_gate_stats_many` stats the live gate reads, retired and blend-ineligible models skipped): LOCKED
  or OPEN, how many symbols have `n_eff >= min_obs`, the best `n_eff` and the earliest possible admission
  (as_of plus h business days per missing outcome, a lower bound). The setting description, the
  `env_io` comment, both help glossaries and the Forecasts screen's gate line now say "non-overlapping
  outcomes" instead of "scored pairs". Re-tuning `min_obs` to the `n_eff` scale, or replacing the count
  with an overlap-aware (HAC) significance test, is left as an open option, not done.
- Read `--aci` and the QLIKE report on the live ledger and bars (Mac), then decide whether ACI should feed
  `band_scale`.
