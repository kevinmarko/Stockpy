# Module-global caches: what #1310 left, and a registry that classifies every one (2026-11)

**Status: fixed (test-only, 2026-11-23).** No product code changed. Follow-up to
[`module_global_cache_test_leaks_2026_11.md`](module_global_cache_test_leaks_2026_11.md)
(PR #1310), which found the same class of bug independently and reset six caches
(the `engine.advisory` singletons, the economics-calendar, stale-quote, frozen-quote and
alert-dedup caches, and the Control API's daemon). This work started from the same AST
inventory (111 module-global caches) and measured every one after each test of the full
offline suite (16,955 tests, 3 xdist workers): 41 were left non-pristine at teardown by some
test. After merging #1310 the delta is the caches it did not cover.

## Leaks #1310 did not cover (reproduced with a leak-then-consumer pair and a control)

| Cache | Left behind by | What a later test saw | Control |
|---|---|---|---|
| `signals.news_catalyst._FINBERT_PIPELINE` / `_FINBERT_LOAD_ATTEMPTED` | `tests/test_sentiment_sources.py::TestEdgarFullTextSearch` (2 tests): `EdgarSource.fetch` asks for the pipeline before it calls the patched `score_headlines`, so the real model loaded (10-30 s each, on `mps`) | a real `TextClassificationPipeline` for every later NewsCatalyst test on the worker | `None` / `False` |
| `investyo_mcp_server._readonly_engine` (`@cache`) | `tests/test_investyo_mcp_server.py::TestDbQueryPostgresBranch` | `_readonly_engine("postgresql://u:p@host/db3")` returned a `_FakeSQLAlchemyEngine` (the URL that test caches; `db1` returns a real engine) | a real `OptionEngine` |
| `data.market_data._default_provider` | `tests/test_advisory_benchmark_and_core_input_parity.py` and 4 more | a `CompositeProvider` built under the earlier test's settings when the next test starts | `None` |

Persistence (no consumer shown to fail) was also measured for
`data.market_data._default_options_provider` / `_PROVIDER_SERVE_COUNTS`,
`data.attention_sources._default_source`, `data.sentiment_sources._default_source`,
`engine.portfolio_exposure._SECTOR_MAP_CACHE` / `_SECTOR_MAP_LOADED` (its key ignores `csv_path`)
and `data.paper_account_store._OPTION_CHAIN_CACHE` (keyed by underlying and expiry, so a later test
with its own fake provider gets the earlier chain). They are restored with the rest because the
helpers already exist and the cost is nil.

## Fix

* **`tests/_process_global_caches.py`** (new): `RESETTABLE`, the 11 caches above, with
  `snapshot()` / `restore()`; `CLASSIFIED_BENIGN`, the other 100, each with a reason.
* **`conftest.py::_restore_process_global_caches_after_each_test`** (autouse): snapshot at setup,
  restore at teardown, so state a module- or class-scoped fixture built is kept and only the
  test's own change is undone (the shape of `_restore_live_settings_fields_after_each_test`).
  Containers are restored in place; a module not imported at setup goes back to its
  never-populated value; only imported modules are touched. It sits next to #1310's fixtures and
  does not overlap them.
* **`tests/test_sentiment_sources.py`**: the two EDGAR full-text tests patch
  `signals.news_catalyst._get_finbert_pipeline` to `None`, as their sibling tests do.

## Guard (tests/test_process_global_cache_isolation.py)

#1310 wrote that a general guard on "any inventoried global changed" would be unreliable, and
this agrees: runtime state (throttle timestamps, warn-once flags, counters) changes on purpose.
This guard does not watch runtime changes. It is a static check on **new production code**:

* `test_every_module_global_cache_is_classified`: an AST inventory runs on every test run, and a
  module-global cache that is in neither `RESETTABLE` nor `CLASSIFIED_BENIGN` (with a reason), or
  a listed one production no longer has, fails. No per-test cost; a new cache costs one line and a
  decision. The price is the 100-entry list; a reviewer who finds that too heavy can drop the test
  and keep the registry. `test_the_detector_finds_the_known_caches` keeps it from going vacuous.
* `test_restore_undoes_a_change_to_every_registered_cache` (one case per cache) and
  `TestAutouseFixtureIsWired` (test A fills the caches through the real production paths, test B,
  next on the same worker via `xdist_group`, sees them clean).

Mutation checks (each reverted): restore call disabled -> `test_b` fails (`_default_provider` is
still set); an entry dropped from `RESETTABLE` -> the pair test and the classification test fail;
`sizing.kelly:_BOOTSTRAP_MEMO` unclassified -> the classification test names it.

## Classified, no reset (100)

6 `RESETTABLE`-adjacent groups: rate-limit / cooldown state that existing fixtures reset (28);
log-once and validate-once flags (12); pure memos keyed by every input, or static artifacts (11;
`sizing.kelly._BOOTSTRAP_MEMO` is keyed by the returns bytes and parameters,
`pilots.scan_config_store._CONFIG_CACHE` by path and `(mtime, size)`); state scoped by a context
manager that restores it in `finally` (7); caches a root-conftest fixture already resets (20,
including everything #1310 fixed); job registries, counters and worker-process handles (10); and
12 that no test left filled in the 16,955-test run.

Left alone on purpose: `data.edgar_fundamentals._cik_cache` ends the suite holding 10,399 entries,
the **real** SEC ticker file, so some offline-marked test reaches `urllib.request.urlopen`
through `get_cik`; the sandbox allowed it, so nothing failed. Tests that mock the fetch reset it
themselves, and resetting it per test would only make them download it again. Finding and stubbing
that test is a separate follow-up.

## Rules this adds

* A test that makes production code cache into a module global must not leave it filled.
  Preferred: `monkeypatch.setattr(module, "_X", ...)` for that one test, as
  `tests/test_news_catalyst.py::test_finbert_loads_from_the_local_cache_without_network` does.
* When many tests share one cache, add its reset to the fixture that owns that area, or add it to
  `RESETTABLE` in `tests/_process_global_caches.py`.
* A new production cache is classified in that file or the suite fails.
