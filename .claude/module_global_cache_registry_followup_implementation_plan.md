# Module-global cache registry follow-up: implementation plan

Branch: `module-global-cache-test-leaks` (PR #1312). Test-only. Follow-up to #1310, which landed the same investigation first (six caches reset by conftest fixtures); this PR is reduced to the delta after merging it.

## Goal
Restore the module-global caches #1310 did not cover, and make the suite fail when a new production cache is added without a decision.

## Approach
1. Same AST inventory (111 caches) and a suite-wide post-teardown snapshot plugin (16,955 tests); leak-then-consumer proofs with controls for FinBERT, `_readonly_engine`, `_default_provider`.
2. `tests/_process_global_caches.py`: `RESETTABLE` (11) + `snapshot()`/`restore()`; `CLASSIFIED_BENIGN` (100, with reasons, including everything #1310 reset).
3. Root autouse fixture `_restore_process_global_caches_after_each_test` (snapshot at setup, restore at teardown). Does not overlap #1310's fixtures.
4. Patch the two EDGAR full-text tests so they stop loading the real FinBERT model.
5. Guard: per-cache restore test, leak-then-clean pair under `xdist_group`, AST inventory classification test. Mutation-check each.

## Documentation step
- `docs/known_issues/module_global_cache_registry_followup_2026_11.md` (new; #1310's doc is untouched).
- `docs/known_issues/README.md` row, `docs/architecture/testing.md` entry, one sentence in `CLAUDE.md`/`AGENTS.md` (mirrors identical).

## Risks
- Restoring at teardown could break a test that silently depended on a leak: run touched files alone and in reverse, then the full gate.
- Serialize full runs on the 16 GB Mac.
