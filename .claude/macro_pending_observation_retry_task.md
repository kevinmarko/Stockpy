# Macro pending-observation retry: task tracker
- [x] Root-cause the stale `hmm_data_as_of` (NULL Friday VIX/HY rows + 24 h refresh window)
- [x] `get_macro()` early retry + `_macro_pending_observation_date` helper
- [x] 11 tests; mutation checks (retry hours 1e9 -> 3 fail; gap days 60 -> 2 fail)
- [x] Regression suites (historical_store, macro_engine, hmm, settings census)
- [x] Docs: `docs/architecture/data-layer.md`
- [ ] `local_ci.py --profile pr`, PR, merge
- [ ] Mac: pull, restart, confirm the log line and `hmm_data_as_of` moving to 2026-11-20
