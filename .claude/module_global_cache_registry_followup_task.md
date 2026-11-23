# Module-global cache registry follow-up: task tracker

- [x] AST inventory (111 caches) and full-suite snapshot run (16,955 tests)
- [x] Leak-then-consumer proofs with controls (FinBERT, read-only engine, provider)
- [x] `tests/_process_global_caches.py` + root autouse fixture
- [x] Patch the two EDGAR full-text tests (no real FinBERT load)
- [x] `tests/test_process_global_cache_isolation.py` + mutation checks
- [x] Merge #1310 (landed first); cut `RESETTABLE` to the delta, classify the rest
- [x] Docs: follow-up known issue, README row, testing.md, CLAUDE.md/AGENTS.md
- [x] `python3 scripts/local_ci.py --profile pr` green on the merged tree
- [x] Push the merge to PR #1312
