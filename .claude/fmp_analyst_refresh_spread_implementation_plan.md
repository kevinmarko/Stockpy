# FMP analyst refresh spread: implementation plan

Branch `fmp-analyst-refresh-spread`. Cause and evidence: `docs/known_issues/fmp_analyst_refresh_midnight_stampede_2026_12.md`.

1. `data/historical_store.py`: add read-only `analyst_latest_status(symbols)` (one batched query: newest row's `as_of`, `fetched_at`, `source` per symbol).
2. `pipeline/production_steps.py::_apply_fmp_analyst`: freshness by `fetched_at` age (fallback to the as_of-date rule when unparseable); order due symbols stalest-first; per-symbol in-process back-off after an empty fetch (`_ANALYST_EMPTY_RETRY_AT`, registered RESETTABLE); warning names the analyst share.
3. Tests: `tests/test_fmp_analyst_refresh_spread_2026_12.py`; adjust the "stale row" case of `tests/test_fmp_pr6_analyst_grade_counts.py` and the fake store in `tests/test_production_steps_analyst_failure_sentinel.py`.
4. Documentation: the known-issue write-up, its README row, `docs/FMP_INTEGRATION.md` (`FMP_ANALYST_REFRESH_HOURS` row). `CLAUDE.md` unchanged (no rule or command changed).

Unchanged: budget, endpoints, columns, NaN semantics, other feeds. Defaults changed: none.
