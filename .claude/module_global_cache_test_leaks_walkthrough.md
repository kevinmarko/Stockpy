# Module-global cache test leaks: walkthrough

## What was wrong
Tests filled module-global caches in production code and left them filled for every later test on the same pytest worker: a `MagicMock` `api.control_api._daemon` (a later `/health` reported `daemon_alive: True`), a real FinBERT pipeline, alert-dedup keys, cached economics-calendar rows, a `_FakeSQLAlchemyEngine` in `investyo_mcp_server._readonly_engine`, advisory/provider singletons bound to an earlier test's DB. Each was reproduced with `pytest <leaking test> <consumer test>` against a control (consumer alone). Full evidence: `docs/known_issues/module_global_cache_test_leaks_2026_11.md`.

## What changed (test-only)
- `tests/_process_global_caches.py`: `RESETTABLE` (24 caches) with `snapshot()`/`restore()`; `CLASSIFIED_BENIGN` (87, with reasons).
- `conftest.py::_restore_process_global_caches_after_each_test` (autouse): snapshot at setup, restore at teardown.
- `tests/test_sentiment_sources.py`: two EDGAR full-text tests patch `_get_finbert_pipeline` to `None` (they loaded the real model, 10-30 s each).
- `tests/test_process_global_cache_isolation.py`: per-cache restore test, leak-then-clean pair, AST inventory that fails on an unclassified new cache.

## Verification (python3 scripts/local_ci.py --profile pr)
| step | result |
|---|---|
| lint | PASS |
| offline | PASS (683.9 s) |
| coverage | PASS |
| slow | PASS (187.7 s) |
| webapp-typecheck | PASS |
| webapp-test | PASS on re-run (174 files / 2256 tests). The first two runs failed in `StrategyMatrix.test.tsx` while machine load was 45 from another session's job; the file passes alone and the branch changes nothing under `webapp/` |
| webapp-build | PASS |
| bandit | PASS |
| pip-audit | PASS |
| ml-audit, ml-lookahead | SKIPPED (no watched path changed) |

Mutation checks: restore call disabled -> `TestAutouseFixtureIsWired::test_b` fails; `observability.alerts` dropped from `RESETTABLE` -> pair test A and the classification test fail; `sizing.kelly:_BOOTSTRAP_MEMO` unclassified -> classification test fails. Touched files also run alone and in reverse file order (1,304 tests, both orders pass).
