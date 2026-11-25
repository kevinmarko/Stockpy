# HMM stale macro -> unavailable — walkthrough

## Change
`macro_engine.py`
- `hmm_macro_history_staleness(features, macro_series_ids, now_utc) -> (stale, detail)`: age = ET session date (today) minus the last feature row's date, in calendar days; bound = max `FRED_MAX_OBSERVATION_AGE_DAYS` over the series used (10); stale when `age > bound` (the snapshot rule); undatable/empty = stale.
- `compute_hmm_risk_on_probability`: after the min-rows check and the calibrated path's partial-session drop, checks `fit_features`; stale -> `_unavailable("macro_history_stale", detail=...)` (returns None) plus a warning naming the as-of date, age, bound and last SPY/VIXCLS/T10Y2Y dates. The series list follows the columns actually present (`credit_spread` -> `HMM_CREDIT_SPREAD_SERIES`, `inflation_expectation` -> T10YIE, which has no bound).
- `_calibration_unavailable(..., detail=None)`: adds `detail` to the sidecar record when given.

Ensemble members (calibrated path) build their frames from the same macro frame and end on the same last date, so one check before the fit covers them.

## Evidence (measured this session)
- `tests/test_macro_engine_hmm_stale_macro.py`: 25 passed after the fix. On `origin/main`'s `macro_engine.py` the first 21 tests gave 12 failed / 9 passed (all stale cases and helper tests fail; the fresh-data cases pass, as they should).
- Cross-version check, same synthetic inputs, fresh data: `origin/main` and this branch return identical dicts (raw and calibrated; json compare True). Stale (macro through 2026-09-02): `origin/main` raw returned 1.3e-07 "sideways" on those inputs; this branch returns None.
- Targeted + HMM-touching test files (20 files): 1409 passed.
- `scripts/local_ci.py --profile quick`: all selected steps passed (ml-audit/ml-lookahead skipped by their own path filter).

## Downstream (traced, not changed)
See `docs/known_issues/hmm_regime_stale_macro_history_2026_11.md` §"What an unavailable HMM does downstream". Short form: risk gate skips; regime multiplier NaN -> `size_position` 0 for new entries -> Robinhood-queue BUYs $0 (#1371) and the preflight vetoes them (`regime_unavailable`); paper Kelly 0 and probe withheld -> no new paper entries; exits untouched; no NaN size, no exception.
