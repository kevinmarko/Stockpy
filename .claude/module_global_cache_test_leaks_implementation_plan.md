# Module-global cache test leaks: implementation plan

Branch: `module-global-cache-test-leaks`. Test-only; no product behaviour change (tier: low-risk, but shipped as a PR because it touches the root `conftest.py`).

## Goal
Find tests that leave a module-global cache in production code filled with test data or a value built from a fake; fix the real leaks; add a guard if it can be made reliable.

## Approach
1. AST inventory of module-global caches (non-test, non-legacy): `global` rebinds, module containers written in functions, `functools` caches. 111 found.
2. Measure instead of reading: a throwaway pytest plugin (kept out of the repo) snapshots every inventoried global after each test's teardown, over the full offline suite, and logs transitions.
3. Prove each suspect with `pytest <suspect> <consumer>` in one process plus a control (consumer alone).
4. Fix: one registry (`tests/_process_global_caches.py::RESETTABLE`) and one root autouse fixture that snapshots at setup and restores at teardown; patch the two EDGAR tests that loaded a real FinBERT.
5. Guard: restore-per-cache test; leak-then-clean ordered pair under `xdist_group`; AST inventory that fails on an unclassified new cache. Mutation-check each.

## Documentation step
- `docs/known_issues/module_global_cache_test_leaks_2026_11.md` (new): inventory, proofs, fix, not-leaks.
- `docs/known_issues/README.md`: row.
- `docs/architecture/testing.md`: entry for the new test file and helper.
- `CLAUDE.md` / `AGENTS.md` (mirrors): one sentence in the test-isolation rule.

## Risks
- Restoring at teardown could break a test that silently depended on a leak (as `TestCnnLstmCacheConventionStamp` did in #1302): run touched files alone and in reverse, then the full gate.
- Serialize full runs on the 16 GB Mac (another session's suite was running).
