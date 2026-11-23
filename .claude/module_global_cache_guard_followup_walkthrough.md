# Module-global cache guard follow-up: walkthrough

Two independent audits of module-global caches ran on 2026-11-23. The first (#1310) merged and resets
six proven leaks with dedicated fixtures. The second (#1312) overlapped it and conflicted. This change
keeps only what #1312 added beyond #1310.

**Proven leaks #1310 had marked benign** (probe after suspect vs probe alone, main d4b0d791):
- `investyo_mcp_server._readonly_engine` (`lru_cache`): `TestDbQueryPostgresBranch` caches a
  `_FakeSQLAlchemyEngine` for `postgresql://u:p@host/db3`; a later call for that URL got the fake.
- FinBERT: `TestEdgarFullTextSearch` loaded the real model (93.5 s) because it patched
  `score_headlines` but not the pipeline getter `EdgarSource.fetch` calls first.

**Not proven, restored as hygiene:** `data.market_data._default_provider` persists after
`tests/test_advisory_benchmark_and_core_input_parity.py`, but no changed result was shown.

**Guard.** `_restore_process_global_caches_after_each_test` snapshots/restores 11 `RESETTABLE` caches.
The AST inventory (111 caches found) requires each to be `RESETTABLE` or `CLASSIFIED_BENIGN` with a
reason, so a new cache cannot land unreviewed. Restore (not clear) keeps wider-scoped fixture state.

**Mutation evidence.** Without the fixture, `test_b_the_next_test_starts_with_those_caches_clean`
fails. Removing `engine.portfolio_exposure:_SECTOR_MAP_LOADED` from the table makes
`test_every_module_global_cache_is_classified` fail naming it.
