# Task: stop module-global caches leaking between tests

- [x] Inventory: 109 module-global caches (67 global rebinds, 37 memo containers, 5 decorators)
- [x] Suite-wide sweep with two throwaway probe plugins
- [x] Proved `engine.advisory._FORECASTING_ENGINE` leak: probe's own DB 29 rows alone, 0 after `test_advisory.py::TestHistoricalStoreRouting`, 29 with the fix
- [x] Root `conftest.py::_reset_advisory_engine_singletons_in_tests` (all six singletons)
- [x] Proved four in-process cache leaks (economics calendar, stale-quote fallback, frozen-quote state, alert dedup) with before/after probes
- [x] Added their reset functions to `_reset_network_source_caches_in_tests`
- [x] `tests/test_orchestrator_e2e.py`: module fixture no longer leaves three singletons behind (probed before/after)
- [x] `tests/test_module_global_cache_isolation.py` (5 tests); mutation-checked both fixtures
- [x] Touched/dependent files pass alone and reversed (17 files)
- [x] Probes deleted
- [x] Full sweep with the fixes in (`OMP_THREAD_LIMIT=1`) found one more: a `MagicMock` daemon left in `api.control_api._daemon` (`GET /health` → `daemon_alive: True`); proved, fixed in `_isolate_daemon_control_api_in_tests`, pinned by tests 6/7, mutation-checked
- [x] Confirmation sweep with all six fixes: result in the known-issue doc
- [x] Docs: known issue + README row, testing.md, CLAUDE.md/AGENTS.md
- [x] `scripts/local_ci.py --profile pr` green on the merged head (7e092ef): 9 PASS, 2 SKIPPED (ML steps: no watched path changed)
- [x] Draft PR opened with the local-ci table
