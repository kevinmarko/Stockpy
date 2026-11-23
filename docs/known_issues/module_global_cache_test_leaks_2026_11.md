# Tests left module-global caches filled for every later test (2026-11)

**Status: fixed (test-only, 2026-11-23).** No product code changed. This is the
follow-up to [`tensorflow_test_stub_leak_2026_11.md`](tensorflow_test_stub_leak_2026_11.md),
whose AST guard sees only `sys.modules` writes. A test can also fill a **module-global
cache** in production code (`global _X; _X = ...`, `functools.cache`, a module dict
written at call time). The value then lives as long as the pytest worker, and
`make ci` runs `-n auto --dist loadgroup`, so every later test on that worker reads it.

## Method

1. **Inventory** (AST, non-test, non-`legacy/` Python): module variables a function
   rebinds with `global`; module-level dict/list/set containers a function writes to;
   functions wrapped in `lru_cache` / `cache`. 111 caches in 415 files. The same
   detector now runs in the suite (below).
2. **Measure, don't read.** A throwaway pytest plugin snapshotted every inventoried
   global after each test's teardown and logged each change, across the full offline
   suite (`-m "not network and not slow"`, 16,955 tests, 3 xdist workers). 109 of the
   111 globals changed at some point; 41 were left non-pristine at teardown by at least
   one test and carried past it (most are timestamps, counters and warn-once flags).
3. **Prove.** For each suspect, `pytest <suspect test> <consumer test>` in one
   process, where the consumer is a realistic later test. Control: the consumer alone.

## Leaks that change a later test's result (all reproduced)

| Cache | Left behind by | What a later test saw | Control (consumer alone) |
|---|---|---|---|
| `api.control_api._daemon` | `tests/test_orchestrator_daemon.py` (38 tests call `main()`, which calls the real `set_daemon(MagicMock)`) | `GET /health` → `daemon_alive: True` with no daemon started; `get_daemon()` is `<MagicMock name='daemon_instance'>` | `daemon_alive: False` |
| `signals.news_catalyst._FINBERT_PIPELINE` / `_FINBERT_LOAD_ATTEMPTED` | `tests/test_sentiment_sources.py::TestEdgarFullTextSearch` (2 tests) | a real `TextClassificationPipeline` on `mps` served to every later NewsCatalyst test; each of the two tests took 10–30 s to load the model. `EdgarSource.fetch` asks for the pipeline before it calls the patched `score_headlines` | `None` / `False` |
| `observability.alerts._dedup_state` | `tests/test_correlation_check.py` (key `correlation_concentration`), and 25 more tests | `send_alert(..., dedup_key="correlation_concentration")` wrote **nothing** (suppressed for `ALERT_DEDUP_WINDOW_SECONDS`) | alert written |
| `data.fmp_feeds_market._ECON_CALENDAR_CACHE` | `tests/test_fmp_feeds_market.py::…::test_fetch_economics_calendar_happy_path` | a test that patched `economics_calendar` to return `NFP` got the previous test's `['CPI MoM', 'Non Farm Payrolls']` | `['NFP']` |
| `investyo_mcp_server._readonly_engine` (`@cache`) | `tests/test_investyo_mcp_server.py::TestDbQueryPostgresBranch` | `_readonly_engine("postgresql://u:p@host/db1")` returned a `_FakeSQLAlchemyEngine` | a real `OptionEngine` |
| `engine.advisory._TRANSACTIONS_STORE` (and `_PROCESSING_ENGINE`, `_FORECASTING_ENGINE`, `_GARCH_ESTIMATOR`, `_HISTORICAL_STORE`, `_STRATEGY_ENGINE`) | `tests/test_perf_hotpath.py`, `tests/test_advisory.py`, … | the singleton stayed bound to the earlier test's `pytest-…/test_advisory_engine_singleton0/…db`, not the current test's isolated DB (`_get_transactions_store()` URL ≠ `TransactionsStore().engine.url`) | same URL |
| `data.market_data._default_provider` | `tests/test_advisory_benchmark_and_core_input_parity.py` and 4 more | `md._default_provider` is a `CompositeProvider` built under the earlier test's settings when the next test starts | `None` |

Persistence (not a changed result) was also measured for `data.market_data._default_options_provider`
/ `_PROVIDER_SERVE_COUNTS`, `data.attention_sources._default_source`,
`data.frozen_quote_detector._STATE` / `_LAST_WRITE_MONO`, `pilots.price_provider._STALE_FALLBACK_CACHE`,
`engine.portfolio_exposure._SECTOR_MAP_CACHE` (its key ignores `csv_path`) and
`data.paper_account_store._OPTION_CHAIN_CACHE`. They are restored with the rest because the
helpers already existed and the cost is nil, not because a consumer was shown to fail.

Why the existing safeguards did not catch these: the leaked values are real objects or mocks
that are valid for the next test's call, so nothing fails; the next test just reads the
earlier test's data. Order-dependence only shows as a flaky or order-sensitive failure.

## Fix

* **`tests/_process_global_caches.py`** (new): `RESETTABLE`, the registry of the caches above
  (module, attribute, kind, never-populated value), with `snapshot()` / `restore()`.
* **`conftest.py::_restore_process_global_caches_after_each_test`** (autouse): snapshot at
  setup, restore at teardown. Restoring to the *setup* value, not to "empty", keeps state a
  module- or class-scoped fixture built (the same shape as
  `_restore_live_settings_fields_after_each_test`). Containers are restored in place; modules
  not imported at setup go back to the never-populated value; only imported modules are touched.
* **`tests/test_sentiment_sources.py`**: the two EDGAR full-text tests patch
  `signals.news_catalyst._get_finbert_pipeline` to `None`, as their sibling tests already do.
  The restore fixture alone would have stopped the leak; this stops two unit tests loading a
  real model (and being result-dependent on whether the model is installed).

## Guard (tests/test_process_global_cache_isolation.py)

* `test_restore_undoes_a_change_to_every_registered_cache` (one case per cache).
* `TestAutouseFixtureIsWired`: test A fills the caches through the real production paths
  (`set_daemon(MagicMock())`, `send_alert(dedup_key=…)`, `fetch_economics_calendar`, a faked
  FinBERT load, `get_provider()`, `_get_transactions_store()`, …); test B, next on the same
  worker (`xdist_group`), asserts they are clean.
* `test_every_module_global_cache_is_classified`: the AST inventory runs on every test run. A
  new module-global cache that is in neither `RESETTABLE` nor `CLASSIFIED_BENIGN` (with a
  reason) fails the test, and so does a stale entry. `test_the_detector_finds_the_known_caches`
  keeps that test from going vacuous.

Mutation checks (each reverted):

| Mutation | Result |
|---|---|
| restore call in the conftest fixture disabled | `TestAutouseFixtureIsWired::test_b…` fails: `get_daemon()` is `<MagicMock name='daemon_instance'>` |
| `observability.alerts` entry dropped from `RESETTABLE` | test A fails ("did not fill the caches it is meant to fill") and the classification test names `observability.alerts:_dedup_state` |
| `sizing.kelly:_BOOTSTRAP_MEMO` removed from `CLASSIFIED_BENIGN` | classification test fails naming it |

## Not leaks (classified, no reset)

The other 87 caches are in `CLASSIFIED_BENIGN` with a reason (the 24 in `RESETTABLE` are the rest of the 111):
rate-limit / cooldown state that existing fixtures reset around every test (28); log-once and
validate-once flags (12); pure memos whose key holds every input, or static artifacts
(`sizing.kelly._BOOTSTRAP_MEMO` is keyed by the returns bytes and parameters; `pilots.scan_config_store._CONFIG_CACHE`
by path and `(mtime, size)`; the `lru_cache`s are pure functions of their arguments) (11);
state scoped by a context manager that restores it in `finally` (7); caches an existing
root-conftest fixture already resets (8); job registries, counters and worker-process handles
(10); and 11 that no test left filled in the 16,955-test run.

Left alone on purpose: `data.edgar_fundamentals._cik_cache` holds 10,399 entries after the
suite, i.e. the **real** SEC ticker file. Some offline-marked test reaches
`urllib.request.urlopen` through `get_cik` (probably via the SNEQR backfill path from
`build_context_extras`); the sandbox allowed it, so nothing failed. Tests that mock the fetch
reset the cache themselves. Resetting it per test would only make those tests download the
file again, so it stays in the benign list. Finding which test does the real fetch and stubbing
it is a separate follow-up.

## Verification

See the PR for the `make local-ci` table (`python3 scripts/local_ci.py --profile pr`). Every
touched test file was also run alone and in reverse file order, and the leaking tests were
re-run in front of their consumers (every row above: control result).

## Rules this adds

* A test that makes production code cache into a module global must not leave it filled.
  Preferred: `monkeypatch.setattr(module, "_X", ...)` for that one test (pytest restores it),
  as `tests/test_news_catalyst.py::test_finbert_loads_from_the_local_cache_without_network` does.
* When many tests share one cache, add it to `RESETTABLE` in `tests/_process_global_caches.py`.
* A new production cache is classified in the same file or `make ci` fails.
