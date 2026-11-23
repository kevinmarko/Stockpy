# Module-global cache guard follow-up: implementation plan

**Goal.** Keep the unique parts of the second module-global cache audit (PR kevinmarko/Stockpy#1312) on top of
the first one that already merged (#1310), without duplicating #1310's resets.

**Scope (test-only, no product code, no defaults changed).**
1. `tests/test_sentiment_sources.py`: patch `signals.news_catalyst._get_finbert_pipeline` in the two
   EDGAR full-text tests so they stop loading the real FinBERT model.
2. `tests/_process_global_caches.py`: `RESETTABLE` = only caches no root fixture resets (11);
   everything #1310 resets moves to `CLASSIFIED_BENIGN` under `_CONFTEST`.
3. `conftest.py`: autouse `_restore_process_global_caches_after_each_test` (snapshot/restore).
4. `tests/test_process_global_cache_isolation.py`: per-cache restore tests, a leak-then-clean pair
   limited to `RESETTABLE` caches, and the AST inventory guard.
5. Docs: extend `docs/known_issues/module_global_cache_test_leaks_2026_11.md` (follow-up section, guard
   rationale, inventory rows), its README row, `docs/architecture/testing.md`, and the test-isolation
   rule in `CLAUDE.md`/`AGENTS.md`.

**Verification.** Targeted tests; mutation checks (fixture not wired, one table entry removed);
`scripts/local_ci.py --profile pr`.
