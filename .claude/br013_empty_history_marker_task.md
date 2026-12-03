# br013 follow-up: empty-history marker (task tracker)

- [x] Read f0335 (`docs/known_issues/opus_api_audit_security_data_2026_11.md`) and br013 notes
- [x] Cold path: serve a live `<namespace>__empty_history` marker without fetching
- [x] Cold path: empty frame -> marker for `min(CADENCE_TTL[cadence], EMPTY_RESULT_TTL)`; never `history_cache`
- [x] Cold path: `None` -> cache nothing
- [x] `clear(namespace)` drops the markers
- [x] Update `test_empty_cold_history_fetch_is_not_persisted`; add TTL-cap, expiry, None, namespace/clear tests
- [x] Prove the tests fail on the pre-fix code (4/5) and on mutants (None marked; full-cadence TTL)
- [x] Docs: br013 row, `docs/architecture/data-layer.md`
- [x] `tests/test_cache_store.py` green (63 passed)
- [x] `scripts/local_ci.py --profile quick` (results in the PR)
