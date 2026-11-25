# Module-global cache registry follow-up: walkthrough

## Relationship to #1310
#1310 (landed first) reset the `engine.advisory` singletons, the economics-calendar / stale-quote / frozen-quote / alert-dedup caches and the Control API daemon through conftest fixtures. This PR keeps that work untouched and adds what it did not cover.

## What changed (test-only)
- `tests/_process_global_caches.py`: `RESETTABLE` (FinBERT x2, `investyo_mcp_server._readonly_engine`, `data.market_data` providers and serve counts, attention/sentiment default sources, sector map, option-chain cache); `CLASSIFIED_BENIGN` (100 reasons).
- `conftest.py::_restore_process_global_caches_after_each_test`.
- `tests/test_sentiment_sources.py`: two EDGAR full-text tests patch `_get_finbert_pipeline` to `None`.
- `tests/test_process_global_cache_isolation.py`: restore per cache, leak-then-clean pair, AST classification guard.

Evidence and details: `docs/known_issues/module_global_cache_registry_followup_2026_11.md`.

## Verification (python3 scripts/local_ci.py --profile pr, on the tree merged with #1310)
| step | result |
|---|---|
| lint | PASS |
| offline | PASS (648.2 s) |
| coverage | PASS |
| slow | PASS (83.7 s) |
| webapp-typecheck / webapp-test / webapp-build | PASS / PASS / PASS |
| bandit, pip-audit | PASS, PASS |
| ml-audit, ml-lookahead | SKIPPED (no watched path changed) |

Mutation checks: restore call disabled -> `TestAutouseFixtureIsWired::test_b` fails (`_default_provider` still set); entry dropped from `RESETTABLE` -> pair test and classification test fail; `sizing.kelly:_BOOTSTRAP_MEMO` unclassified -> classification test fails.
