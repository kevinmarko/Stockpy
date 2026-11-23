# Module-global cache test leaks: task tracker

- [x] AST inventory (111 caches)
- [x] Full-suite snapshot plugin run (16,955 tests, 3 workers)
- [x] Leak-then-consumer proofs with controls (control_api daemon, FinBERT, alert dedup, economics calendar, read-only engine, advisory store, provider)
- [x] `tests/_process_global_caches.py` + root autouse fixture
- [x] Patch the two EDGAR full-text tests (no real FinBERT load)
- [x] `tests/test_process_global_cache_isolation.py` + three mutation checks
- [x] Docs: known issue, README row, testing.md, CLAUDE.md/AGENTS.md
- [x] `python3 scripts/local_ci.py --profile pr` green, table in the PR
- [x] Touched/leaking files run alone and in reverse order
- [ ] PR opened
