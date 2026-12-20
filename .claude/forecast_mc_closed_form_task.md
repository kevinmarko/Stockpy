# Closed-form Gaussian Monte Carlo: task tracker

- [x] Restart branch from origin/main (PR #1730 squash-merged; trees identical)
- [x] `run_monte_carlo` closed form (`_MC_Z95`), signature and early returns unchanged
- [x] Existing tests: exception path injected via `_MC_Z95`; f2 all-dropped test given a measured drift, plus a zero-drift companion test
- [x] New `tests/test_forecast_mc_closed_form.py`
- [x] Docs: review-fixes follow-up, signal-engines, ito note, forecast_alignment rationale, seed setting text, testing index, FEATURE_TIER_HISTORY
- [x] Wide forecasting test selection + `make local-ci ARGS="--profile quick"`
- [ ] Push, draft PR, merge when green
