# Batch review 14 fixes: task tracker

- [x] Branch `batch-review-14-fixes` from `origin/main` (28364c68), `.venv` and `webapp/node_modules` linked
- [x] br001 second news prefetch always runs (flag removed)
- [x] br002 no flag after a swallowed prefetch failure; docstring and FMP_INTEGRATION section 20 corrected
- [x] br003 exit inside the last hourly bar covered once the hold is final
- [x] br004 paper liquidity reads stored bars before the provider
- [x] br005 deep scale check deferred per ET day while the primary is frozen
- [x] br006 Yahoo outage-quote misses memoised
- [x] br007 `--no-offline` documented as a one-shot (no write added)
- [x] br008 emptied auto-watch headers dropped
- [x] br009 lazy holdings / rating-drop inputs for the discovery auto-watch
- [x] br010 sentiment FMP news source accepts batch coverage, records covered time
- [x] Each reproduced on main by a failing test (`tests/test_batch_review_14_*.py`)
- [x] Docs: known issue, README row, FMP_INTEGRATION section 20, replay doc, testing index
- [x] Targeted tests for every touched module
- [x] `scripts/local_ci.py --profile quick`
- [x] Commit and push the branch (PR not opened, not merged)
