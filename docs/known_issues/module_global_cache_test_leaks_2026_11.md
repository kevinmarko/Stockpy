# Module-global caches carried one test's state into the next (2026-11)

**Status: fixed (test-only, 2026-11-23).** No product code changed. Six process-wide
caches kept a value one test built or filled, and each was shown to change a later
test's result on the same xdist worker. All six are now cleared between tests by root
`conftest.py` fixtures, and `tests/test_module_global_cache_isolation.py` pins them.
Of the 109 module-global caches found, 6 leaked, 5 were reset alongside one that did,
33 were already reset by `conftest.py`, 2 are latent or not proven, and 63 are harmless
([inventory](#inventory)).

**Follow-up (2026-11-23, same day).** A second, independent audit found two more leaks the
first one had marked benign, the MCP server's read-only DB engine and the FinBERT pipeline
(see [Follow-up](#follow-up-two-more-leaks-and-a-general-guard)), and added a general
guard. A root fixture now snapshots and restores 11 caches no other fixture resets, and an AST inventory fails
`make ci` when a new module-global cache is in neither its reset list nor its
reasoned-benign list.

## Why this class of bug exists

`make ci` runs `pytest -n auto --dist loadgroup`. Each xdist worker is one Python process
that runs hundreds of tests in turn, so anything stored in a module global survives from
one test to the next unless something puts it back. Production code caches into module
globals on purpose (a singleton built once per daemon process, a memo, a TTL cache, a
warn-once flag). In the daemon that is the point. In the suite it means:

- **(a) a fake left behind.** A test patches a class, the production code caches an
  instance of the fake, and the patch is undone but the cached instance is not.
- **(b) a real object bound to one test's environment.** A singleton built during a test
  captures that test's temp DB path, `OUTPUT_DIR` or settings, and every later test
  silently uses it.
- **(c) test data served as if fresh.** A cache keyed by something many tests share (a
  date, a symbol, an alert key) hands a later test the earlier test's fake values, and
  the later test's own mock is never called.

The root `conftest.py` already resets many such caches (rate limiters, the dividends and
sync-report caches, the attention/RSS/earnings caches, the daily alert guard, the
historical store's schema cache). This audit looked for the ones it missed.

## Method

1. **Inventory.** An AST scan of every non-test, non-`legacy/` module listed each
   `global X` rebind inside a function, each `lru_cache`/`cache` decorator, and each
   module-level `dict`/`list`/`set` that a function writes into. 109 entries (67 global
   rebinds, 37 memo containers, 5 decorators). Every entry and its verdict is in the
   [inventory table](#inventory) below.
2. **Suite-wide sweep.** Two throwaway pytest plugins (not committed) ran with the whole
   offline suite (`-m "not network and not slow" -n auto --dist loadgroup`):
   - one flagged any inventoried global left holding a `Mock` or a class defined under
     `tests/` after a test's teardown (class (a));
   - one recorded every inventoried global whose identity, length or scalar value
     changed between a test's setup and the end of its teardown (after all fixtures had
     undone their patches), with the object's DB path or URL where it had one (classes
     (b) and (c)).
3. **Proof per suspect.** For each hit, a temporary probe test under `tests/` (so the
   root `conftest.py` applies to it) ran alone and then right after the suspect test with
   `pytest -p no:randomly <suspect> <probe>`. The probe printed the cached value it
   found, then did what an ordinary later test would do and printed the result. A
   suspect counts as a leak only when that result differs. The probes were deleted.

A probe placed *outside* the repo (first attempt) ran without the root `conftest.py`, so
none of the isolation fixtures applied and it wrote into the real default
`LOCAL_DATA_ROOT`. Probes for this kind of check must live under `tests/`.

## 1. `engine.advisory` singletons (class (b))

`engine/advisory.py` builds six objects lazily and keeps them in module globals:
`_FORECASTING_ENGINE`, `_TRANSACTIONS_STORE`, `_HISTORICAL_STORE`, `_STRATEGY_ENGINE`,
`_PROCESSING_ENGINE` and `_GARCH_ESTIMATOR`. When a test monkeypatches one of the engine
*classes*, `evaluate()` already builds a fresh, uncached instance, so a mock never
reached these globals (the class (a) probe found no mock in them). The leak is class (b):
`_get_forecasting_engine()` builds `ForecastingEngine(tracker=ForecastTracker())`, and
`ForecastTracker()` resolves its DB through the per-test
`_isolate_forecast_tracker_db_in_tests` redirect. Whichever test called `evaluate()`
first on a worker fixed the tracker DB for every later test on that worker.

Probe: build a market provider, call `evaluate()`, count `forecast_errors` rows in the
probe's own isolated tracker DB.

| Run | Rows in the probe's own DB | DB the cached engine wrote to |
|---|---|---|
| probe alone | 29 | its own |
| after `tests/test_advisory.py::TestHistoricalStoreRouting::test_bars_routed_through_historical_store_when_available` | **0** | `.../test_bars_routed_through_histo0/isolated_forecast_tracker.db` |
| same order, with the fix | 29 | its own |

The other five were reset with it, because they have the same build-once lifecycle and
nothing reset them either:

- the two stores and the strategy engine hold a DB connection;
- `ProcessingEngine.__init__` copies `RISK_FREE_RATE`, `MARKET_RISK_PREMIUM` and
  `REQUIRED_RETURN_RATE` from `settings` (`processing_engine.py`), so a test that patched
  one of those after the engine was built would not see its value. No current test both
  patches them and reaches `evaluate()`, so this part is latent;
- `_GARCH_ESTIMATOR` holds no state, so resetting it costs nothing.

**The e2e module fixture.** `tests/test_orchestrator_e2e.py::orchestrator_run` is
module-scoped, so it runs one full cycle before any function-scoped fixture is active.
That cycle built `_TRANSACTIONS_STORE` (its patched in-memory store), `_STRATEGY_ENGINE`
and `_PROCESSING_ENGINE`, and they stayed on the worker after the module. The per-test
reset hides them from every later test function, but a later module- or class-scoped
fixture would still have seen them. A module-scoped probe fixture run right after the
module found all three before the change and none after it.

## 2. Four in-process caches (class (c))

| Cache | Filled by (example) | What the next test saw |
|---|---|---|
| `data.fmp_feeds_market._ECON_CALENDAR_CACHE` (no TTL, keyed by `from:to`) | `tests/test_fmp_feeds_market.py::TestFetchEconomicsCalendar::test_fetch_economics_calendar_happy_path` | The probe patched `economics_calendar` to return its own event and called `fetch_economics_calendar(from_date="2026-08-01")`. Alone: `['MY OWN EVENT']`. After: `['CPI MoM', 'Non Farm Payrolls']`, the earlier test's fake payload; the probe's mock was never called. |
| `pilots.price_provider._STALE_FALLBACK_CACHE` (per symbol, `MARKET_DATA_QUOTE_TTL_SECONDS`) | `tests/test_fmp_frozen_quote_detector.py::TestWiredIntoPriceProvider::test_get_latest_prices_records_frozen_symbol` | With the fallback flag on and a fresh yfinance trade patched in, `get_latest_prices(["ET"])` returned `{'ET': 19.5}` alone and `{}` after: the earlier test's cached "price unknown" for `ET` was served. |
| `data.frozen_quote_detector._STATE` (loaded once from the report under `OUTPUT_DIR`) | `tests/test_fmp_quote_missing_timestamp.py::TestMarkingUnknownAge::test_unknown_age_is_dropped_flag_off` | The probe pointed `OUTPUT_DIR` at its own `tmp_path` and observed one frozen `MSFT` quote. Its own report listed `['MSFT']` alone and `['ET', 'MSFT']` after: the state had been loaded from the first test's `OUTPUT_DIR` and carried its `ET` entry into the probe's report. |
| `observability.alerts._dedup_state` (per `dedup_key`, `ALERT_DEDUP_WINDOW_SECONDS` = 900 s) | `tests/test_execution_queue_gating.py::test_kill_switch_sentinel_file_forces_no_placement` (17 tests in the first sweep left keys) | A real `send_alert("CRITICAL", ..., dedup_key="kill_switch_activate")` dispatched alone and was **suppressed** after. |

No test in the current suite failed because of these. Every test that asserts on one of
them happens to reset it first (`reset_dedup_state()` in `tests/test_alerts.py` and one
`tests/test_kill_switch.py` test, `reset_for_tests()` in the frozen-quote tests,
`_reset_stale_quote_fallback_cache()` in `tests/test_price_provider.py`). The next test
that does not would see the behaviour above.

## 3. The Control API's attached daemon (class (a))

`api/control_api.py` keeps the daemon it serves in `_daemon`, set by `set_daemon()`.
`desktop/orchestrator_daemon.py::run_forever` calls it, and
`tests/test_orchestrator_daemon.py::TestRunForeverHappyPath` runs `run_forever` with a
`MagicMock` daemon class, so the mock instance was attached and never detached. It was
the only class (a) leak the sweep found: the mock was still there when tests from other
files ran (775 times in the full run). `tests/test_control_api.py` resets it in its own
fixture; nothing else did.

| Run | `control_api._daemon` | `GET /health` |
|---|---|---|
| probe alone | `None` | `{'status': 'ok', 'daemon_alive': False}` |
| after `TestRunForeverHappyPath::test_daemon_json_includes_port_key` | `MagicMock` | `{'status': 'ok', 'daemon_alive': **True**}` |
| same order, with the fix | `None` | `daemon_alive: False` |

Every other Control API endpoint reads the same global, so a later test would have been
served by the mock (status, run triggers) instead of the "no daemon" path.

## Fix

- Root `conftest.py::_reset_advisory_engine_singletons_in_tests` (new, autouse,
  per-test): sets the six names in `_ADVISORY_SINGLETONS` to `None` with
  `monkeypatch.setattr`, so each test builds its own, and puts back whatever was there
  afterwards. It skips quietly if `engine.advisory` cannot be imported.
  `tests/test_perf_hotpath.py::test_advisory_engine_singletons_build_once` sets them to
  `None` itself and still passes.
- Root `conftest.py::_reset_network_source_caches_in_tests` (existing) now also calls
  `reset_econ_calendar_cache()`, `_reset_stale_quote_fallback_cache()`,
  `frozen_quote_detector.reset_for_tests()` and `alerts.reset_dedup_state()`, before and
  after every test. Each is the module's own reset function, and, as before, only modules
  already imported are touched.
- Root `conftest.py::_isolate_daemon_control_api_in_tests` (existing; it already points
  `shared.daemon_client` at a closed port) now also sets `api.control_api._daemon` to
  `None` with `monkeypatch` for each test, when the module is already imported.
- `tests/test_orchestrator_e2e.py::orchestrator_run` wraps its cycle in
  `mock.patch.multiple("engine.advisory", **{name: None for name in _ADVISORY_SINGLETONS})`.

A root fixture was used because the caches are reached from many test files (the sweep
saw 17 tests in 9 files leave alert dedup keys and several reach `evaluate()`); a per-file fix would
have to be repeated in each, and the next new test would miss it. The e2e change is in
the one file that needs it.

Every touched or dependent test file passes alone and with its tests in reverse order:
`test_module_global_cache_isolation.py`, `test_advisory.py`, `test_perf_hotpath.py`,
`test_fmp_feeds_market.py`, `test_fmp_frozen_quote_detector.py`,
`test_fmp_quote_missing_timestamp.py`, `test_price_provider.py`, `test_alerts.py`,
`test_kill_switch.py`, `test_execution_queue_gating.py`, `test_correlation_check.py`,
`test_synthetic_data_gate_inner_writers.py`, `test_orchestrator_e2e.py`,
`test_orchestrator_daemon.py`, `test_control_api.py`, `test_orchestrator_runner.py`,
`test_orchestrator_runner_daemon_cutover.py`. No test was
found that relied on a leaked value.

## Regression coverage

`tests/test_module_global_cache_isolation.py` (one `xdist_group`, so its tests run in
file order on one worker):

| Test | Checks |
|---|---|
| `test_1_a_test_that_builds_the_advisory_singletons` | builds all six singletons |
| `test_2_the_next_test_starts_with_them_unbuilt` | none of the six is set |
| `test_3_evaluate_records_forecasts_into_this_tests_own_tracker_db` | the built engine's tracker DB is this test's own, and `evaluate()` writes forecast rows into it |
| `test_4_a_test_that_fills_the_in_process_caches` | fills the four caches through their real code paths |
| `test_5_the_next_test_starts_with_them_empty` | all four are empty |
| `test_6_a_test_that_attaches_a_fake_daemon_to_the_control_api` | attaches a `MagicMock` with `set_daemon` |
| `test_7_the_next_test_sees_no_daemon_attached` | no daemon attached, and `GET /health` says `daemon_alive: False` |

Mutation-checked:

| Mutation | Result |
|---|---|
| `_reset_advisory_engine_singletons_in_tests` body replaced by `pass` | `test_2` fails listing all six singletons; `test_3` fails on the DB path |
| the four new entries removed from `_reset_network_source_caches_in_tests` | `test_5` fails listing all four caches and their values |
| the `_daemon` reset removed from `_isolate_daemon_control_api_in_tests` | `test_7` fails: `assert <MagicMock name='fake_daemon' ...> is None` |

## Why the first fix had no general guard, and what the follow-up added

The first fix argued against a guard that fails any test leaving any inventoried global
changed:

- Much of that state changes on purpose and is harmless: throttle timestamps
  (`_last_request_time`), warn-once flags, counters (`_owner_counter`), content-keyed
  memos (`sizing.kelly._BOOTSTRAP_MEMO`), static reference data (the sector map, the SEC
  ticker list) and caches keyed by a per-test temp path. With the fixes in, the final
  sweep still logged 1,335 such changes across 32 names.
- "Changed" is not "leaked". Whether a leftover value matters depends on whether a later
  test reaches it with a colliding key, which only a behavioural probe shows.
- Fingerprinting every global after every test adds a full scan to each of the suite's
  tests.

Those objections still hold against a *runtime* "nothing changed" check. The follow-up
guard avoids them by splitting the work in two:

1. **Classification at collection time, not runtime.** `tests/test_process_global_cache_isolation.py`
   walks production code with `ast` and lists every module-global cache (`global _X`
   rebinding, `functools.cache`/`lru_cache`, module dicts or sets written at call time).
   Each must be in `RESETTABLE` or in `CLASSIFIED_BENIGN` with a reason (rate limiter,
   warn-once flag, pure memo, per-test-path scoped, already reset by `conftest.py`, a
   handle, or measured harmless). An unlisted cache fails, and so does a stale entry.
   This is the allowlist the first fix called too long; it is long (100 entries), but
   each reason is written once and a new warn-once flag costs one line, not a broken suite.
2. **Restore only the caches that matter.** `_restore_process_global_caches_after_each_test`
   snapshots the 11 `RESETTABLE` caches at setup and puts them back at teardown. That is a
   handful of `getattr`s per test, not a scan. Restoring (not clearing) keeps values a
   module- or session-scoped fixture put there.

The targeted regression tests of the first fix stay as they are; the caches they cover are
listed as `_CONFTEST` (already reset) in the new table.

## Not proven, and latent

- **`data.market_data._default_provider`.** Four tests left a real `CompositeProvider`
  in it (none a mock). After each, its quote, bars, fundamentals and dividends caches were
  empty in every rerun (one early run showed a single `MSFT` quote that did not
  reproduce). The caches are TTL-bound. Not a proven leak. The follow-up re-probed it
  (`tests/test_advisory_benchmark_and_core_input_parity.py` then a probe: `CompositeProvider`;
  probe alone: `None`) and found the same: it persists, no result was shown to change. It
  is restored after each test anyway, as hygiene, since a provider built under one test's
  settings should not serve the next.
- **`ProcessingEngine`'s settings copy** (see §1): reset anyway.
- **`prompt_registry.registry._global_registry`** is built once from the
  `PROMPT_REGISTRY_*` settings, so it keeps the first caller's settings. The tests that
  read it (`tests/test_pilots_api.py::TestPromptsRead`) set it back to `None` before
  they start; no result was shown to change. Not changed.
- **`data.historical_store._ENGINES`** keeps one SQLAlchemy engine per DB path, so a
  worker accumulates engines for finished tests' temp DBs. Every test's path is unique,
  so no test can read another's; this costs memory only.
- **`data.edgar_fundamentals._cik_cache`** held about 10,400 entries after some tests:
  that is SEC's ticker→CIK list, the same for every test, not test data.

## Follow-up: two more leaks and a general guard

A second audit, run independently of the first, re-checked the caches the first had marked
benign with probe pairs on main `d4b0d791`: run a suspect test then a probe test in one
process, and the probe alone as the control (`pytest -p no:randomly -o addopts=`).

| Cache | Suspect test | Probe after suspect | Probe alone | Verdict |
|---|---|---|---|---|
| `investyo_mcp_server._readonly_engine` (`lru_cache` keyed by DB URL) | `tests/test_investyo_mcp_server.py::TestDbQueryPostgresBranch` | `_FakeSQLAlchemyEngine` for `postgresql://u:p@host/db3` | a real `OptionEngine` | **leak**, class (a): a later test asking for that URL gets the fake |
| `signals.news_catalyst._FINBERT_PIPELINE` / `_FINBERT_LOAD_ATTEMPTED` | `tests/test_sentiment_sources.py::TestEdgarFullTextSearch` (93.5 s) | `('TextClassificationPipeline', True)` | `('NoneType', False)` | **leak**: those tests patched `score_headlines` but not the pipeline getter `EdgarSource.fetch` calls first, so they loaded the real model, and every later FinBERT test on the worker saw a loaded model |
| `data.market_data._default_provider` | `tests/test_advisory_benchmark_and_core_input_parity.py` | `CompositeProvider` | `None` | persists; no changed result shown (see [Not proven](#not-proven-and-latent)) |

Why the first audit missed them: its runtime probe looked for a `MagicMock` left in a
global and for values that changed. `_FakeSQLAlchemyEngine` is a hand-written fake class, not
a `MagicMock`, and lives inside an `lru_cache` rather than a plain global. The FinBERT
pipeline is a real object, so it read as "loaded model (no test data)". Both only show up when the
later test's *result* is compared.

Fixes (test-only):

- `tests/test_sentiment_sources.py`: the two EDGAR full-text tests now also patch
  `signals.news_catalyst._get_finbert_pipeline` to return `None`, so they no longer load
  the real model (the 93 s drops to well under a second).
- `conftest.py::_restore_process_global_caches_after_each_test` restores the `RESETTABLE`
  caches in `tests/_process_global_caches.py`: the two leaks above, the market-data
  provider singletons and serve counts, the attention and sentiment source singletons,
  the advisory macro fallback and the sector map.
- `tests/test_process_global_cache_isolation.py`: per-cache restore tests, a leak-then-clean
  pair that fills the caches through the real code paths, and the AST inventory guard.

Mutation-checked: with the fixture not wired in, the pair's second test fails; with
`engine.portfolio_exposure:_SECTOR_MAP_LOADED` removed from the table, the inventory test
fails naming it as a new, unclassified cache.

## Sweep results

All runs used `-m "not network and not slow" -n auto --dist loadgroup` on 4 workers, with
both probe plugins loaded.

| Run | Result | Mock left in a global (probe 1) | Globals left changed (probe 2) |
|---|---|---|---|
| before any fix (stopped at about 46%) | n/a | none | the four caches of §2 among others (`_FORECASTING_ENGINE` was proven separately, §1) |
| with the §1 and §2 fixes, `OMP_THREAD_LIMIT=1` | 16,951 passed, 29 skipped (7 min 54 s) | `api.control_api._daemon` (§3), seen in tests of other files 775 times | 1,335 changes across 32 names |
| with all fixes | 16,953 passed, 29 skipped (7 min 40 s) | **none** | 1,328 changes across 31 names, **none of them a fixed cache** |

In the last run the only `engine.advisory` entries come from `tests/test_orchestrator_e2e.py`:
the module's first test leaves the objects its module fixture built, and its last test
leaves `None` again when the fixture's patch is undone. The remaining 28 names are all in
the inventory below as harmless, already reset, or latent.

A run without `OMP_THREAD_LIMIT=1` stalled in the LightGBM tests (each of the 4 workers
started 4 OpenMP threads); `scripts/local_ci.py` sets that limit for its xdist steps, and an
ad-hoc `pytest -n auto` run needs it too.

## Inventory

`kind` is how the scan found it: `global` = a `global X` rebind in the named function;
`memo` = a module-level container the named function writes into; `decorator` =
`lru_cache`/`cache`. "Not left changed by any test in the sweep" means the second
plugin never saw it differ after a test's teardown.

| Module | Name | Kind | Verdict |
|---|---|---|---|
| `api.control_api` | `_daemon` | global (`set_daemon`) | **Leaked, fixed.** A `MagicMock` daemon from `tests/test_orchestrator_daemon.py` stayed attached; a later `GET /health` said `daemon_alive: True` (§3) |
| `api.data_api` | `_SYNC_REPORT_CACHE` | global (`get_sync_report`) | Already reset (`_reset_sync_report_cache_in_tests`) |
| `api.ws_api` | `_MAIN_LOOP` | global (`set_main_loop`) | Benign: not left changed by any test in the sweep |
| `cache.cache_store` | `_default_cache` | global (`get_default_cache`) | Benign: not seen filled by a test |
| `cnn_lstm_process_pool` | `_pool` | global (`get_pool`) | Benign: a real worker process pool (no test data) |
| `cnn_lstm_process_pool` | `_pool_workers` | global (`get_pool`) | Benign: see `_pool` |
| `data.attention_sources` | `_default_source` | global (`get_attention_source`) | Benign: a real `WikipediaPageviewsSource`; its cache lives in the module globals reset above. Also restored after each test (follow-up guard) |
| `data.attention_sources` | `_wiki_consecutive_429s` | global (`_wiki_note_429`) | Already reset (`_reset_network_source_caches_in_tests` → `reset_attention_caches`) |
| `data.attention_sources` | `_wiki_cooldown_logged` | global (`_wiki_in_cooldown`) | Already reset (`_reset_network_source_caches_in_tests` → `reset_attention_caches`) |
| `data.attention_sources` | `_wiki_cooldown_until` | global (`_wiki_note_429`) | Already reset (`_reset_network_source_caches_in_tests` → `reset_attention_caches`) |
| `data.attention_sources` | `_wiki_last_request_time` | global (`_wiki_throttle`) | Already reset (`_reset_network_source_caches_in_tests` → `reset_attention_caches`) |
| `data.attention_sources` | `_wiki_series_cache` | memo (`_wiki_cache_put`) | Already reset (`_reset_network_source_caches_in_tests` → `reset_attention_caches`) |
| `data.cross_process_throttle` | `_no_fcntl_warned` | global (`wait_turn`) | Benign: warn-once flag |
| `data.edgar_fundamentals` | `_cik_cache` | memo (`get_cik`) | Benign: the SEC ticker→CIK list (real reference data, same for every test) |
| `data.edgar_fundamentals` | `_edgar_consecutive_failures` | global (`reset_edgar_rate_limiter`) | Already reset (`_no_edgar_cooldown_leak_in_tests`); `_last_request_time` is throttle timing only |
| `data.edgar_fundamentals` | `_edgar_cooldown_logged` | global (`reset_edgar_rate_limiter`) | Already reset (`_no_edgar_cooldown_leak_in_tests`); `_last_request_time` is throttle timing only |
| `data.edgar_fundamentals` | `_edgar_cooldown_until` | global (`reset_edgar_rate_limiter`) | Already reset (`_no_edgar_cooldown_leak_in_tests`); `_last_request_time` is throttle timing only |
| `data.edgar_fundamentals` | `_last_request_time` | global (`_throttle`) | Already reset (`_no_edgar_cooldown_leak_in_tests`); `_last_request_time` is throttle timing only |
| `data.fmp_client` | `_fmp_auth_error_logged` | global (`reset_fmp_rate_limiter`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_client` | `_fmp_call_stats` | memo (`_bump`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_client` | `_fmp_consecutive_failures` | global (`reset_fmp_rate_limiter`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_client` | `_fmp_cooldown_logged` | global (`reset_fmp_rate_limiter`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_client` | `_fmp_cooldown_until` | global (`reset_fmp_rate_limiter`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_client` | `_fmp_dead_endpoints` | memo (`_mark_endpoint_dead`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_client` | `_fmp_dead_param_values` | memo (`_mark_param_value_dead`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_client` | `_fmp_last_request_time` | global (`reset_fmp_rate_limiter`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_client` | `_fmp_not_found_paths` | memo (`_fmp_get`) | Already reset (`_no_fmp_throttle_in_tests` → `reset_fmp_rate_limiter`) |
| `data.fmp_feeds_market` | `_ECON_CALENDAR_CACHE` | memo (`fetch_economics_calendar`) | **Leaked, fixed.** A later test got the fake events; its own FMP mock never ran (§2) |
| `data.frozen_quote_detector` | `_ET` | global (`_et`) | Benign: a `ZoneInfo` constant |
| `data.frozen_quote_detector` | `_LAST_WRITE_MONO` | global (`reset_for_tests`) | Reset with `_STATE` (`reset_for_tests`) |
| `data.frozen_quote_detector` | `_STATE` | global (`_load_state`) | **Leaked, fixed.** Loaded once from the first test's `OUTPUT_DIR`; its symbols appeared in a later test's own report (§2) |
| `data.google_trends_client` | `_consecutive_failures` | global (`fetch_overlapping_windows`) | Benign in the sweep (not seen changed); network rate-limit state |
| `data.google_trends_client` | `_cooldown_until` | global (`fetch_overlapping_windows`) | Benign in the sweep (not seen changed); network rate-limit state |
| `data.google_trends_client` | `_last_request_time` | global (`fetch_overlapping_windows`) | Benign in the sweep (not seen changed); network rate-limit state |
| `data.historical_store` | `_ENGINES` | memo (`_engine_for`) | Benign: keyed by DB path; every test's path is unique (holds engines for finished tests' temp DBs: memory only) |
| `data.historical_store` | `_ENSURED_DB_PATHS` | memo (`_ensure_tables`) | Already reset (`_isolate_historical_store_process_caches_in_tests`) |
| `data.historical_store` | `_FROZEN_WARNED` | memo (`_alert_if_primary_frozen`) | Benign: warn-once set (log only) |
| `data.historical_store` | `_NEWER_SCHEMA_WARNED` | memo (`_ensure_schema_version`) | Benign: warn-once set (log only) |
| `data.historical_store` | `_NYSE_CALENDAR_FALLBACK_WARNED` | global (`_market_holidays`) | Benign: warn-once flag (log only) |
| `data.historical_store` | `_market_holidays` | decorator (`functools.lru_cache(maxsize=16)`) | Benign: pure function of the year |
| `data.market_data` | `_PROVIDER_SERVE_COUNTS` | memo (`_bump_provider_serve_count`) | Benign: counters; the tests that assert on them reset first. Also restored after each test (follow-up guard) |
| `data.market_data` | `_SUBSTITUTION_REPORTS` | memo (`_first_substitution_report`) | Benign: log-once record |
| `data.market_data` | `_default_options_provider` | global (`get_options_provider`) | Benign: never seen filled by a test. Also restored after each test (follow-up guard) |
| `data.market_data` | `_default_provider` | global (`get_provider`) | Not proven: a real `CompositeProvider`; its quote/bars/fundamentals caches were empty after every test that built it (TTL-bound). Restored anyway (follow-up) |
| `data.market_data` | `_fmp_bars_adjustment_warned` | global (`_warn_once_if_fmp_bars_adjustment_mismatched`) | Benign: warn-once flag; its test resets it |
| `data.paper_account_store` | `_OPTION_CHAIN_CACHE` | memo (`_fetch_option_chain`) | Already reset (`_stub_paper_marking_network_in_tests`) |
| `data.rag_index` | `_faiss_threads_capped` | global (`_cap_faiss_threads`) | Benign: one-time thread cap |
| `data.robinhood_login` | `_active_job` | global (`start_login`) | Benign: login job state; not left changed by any test in the sweep |
| `data.robinhood_login` | `_jobs` | memo (`_launch`) | Benign: finished login jobs, keyed by a fresh `rhlogin-<uuid>` id per attempt (memory only) |
| `data.robinhood_login` | `_warned_no_xlock` | global (`_warn_no_xlock_once`) | Benign: login job state; not left changed by any test in the sweep |
| `data.robinhood_login` | `_xlock_holder` | global (`_release_cross_process_lock`) | Benign: login job state; not left changed by any test in the sweep |
| `data.sector_embeddings` | `_MODEL_CACHE` | memo (`_get_sbert_model`) | Benign: loaded model |
| `data.sentiment_sources` | `_UNKNOWN_SOURCES_WARNED` | memo (`_build_enabled_sources`) | Benign: warn-once set (log only) |
| `data.sentiment_sources` | `_default_source` | global (`get_sentiment_source`) | Benign: not left changed by any test in the sweep. Also restored after each test (follow-up guard) |
| `data.sentiment_sources` | `_gdelt_consecutive_failures` | global (`reset_gdelt_rate_limiter`) | Already reset (`_no_gdelt_throttle_in_tests`) |
| `data.sentiment_sources` | `_gdelt_cooldown_logged` | global (`reset_gdelt_rate_limiter`) | Already reset (`_no_gdelt_throttle_in_tests`) |
| `data.sentiment_sources` | `_gdelt_cooldown_until` | global (`reset_gdelt_rate_limiter`) | Already reset (`_no_gdelt_throttle_in_tests`) |
| `data.sentiment_sources` | `_gdelt_last_request_time` | global (`reset_gdelt_rate_limiter`) | Already reset (`_no_gdelt_throttle_in_tests`) |
| `data.sentiment_sources` | `_yahoo_rss_consecutive_429s` | global (`reset_yahoo_rss_limiter`) | Already reset (`_reset_network_source_caches_in_tests`) |
| `data.sentiment_sources` | `_yahoo_rss_cooldown_until` | global (`reset_yahoo_rss_limiter`) | Already reset (`_reset_network_source_caches_in_tests`) |
| `data.sentiment_sources` | `_yahoo_rss_last_request_time` | global (`reset_yahoo_rss_limiter`) | Already reset (`_reset_network_source_caches_in_tests`) |
| `data_engine` | `_DIVIDENDS_CACHE` | memo (`_fetch_dividends_cached`) | Already reset (`_reset_dividends_cache_in_tests`) |
| `data_engine` | `_FRED_TIMEOUT_ACTIVE` | memo (`_bounded_fred_timeout`) | Benign: re-entrancy counter, restored in a `finally` |
| `data_engine` | `_FRED_TIMEOUT_SAVED` | global (`_bounded_fred_timeout`) | Benign: restored in a `finally` |
| `engine.advisory` | `_FORECASTING_ENGINE` | global (`_get_forecasting_engine`) | **Leaked, fixed.** Bound to the first test's tracker DB; later `evaluate()` calls wrote into it (§1) |
| `engine.advisory` | `_GARCH_ESTIMATOR` | global (`_get_garch_estimator`) | **Reset with it** (stateless) |
| `engine.advisory` | `_HISTORICAL_STORE` | global (`_get_historical_store`) | **Reset with it** (same lifecycle; DB-bound; built by the e2e module fixture) |
| `engine.advisory` | `_MACRO_FALLBACK_CACHE` | global (`_reset_macro_fallback_cache`) | Already stubbed (`_stub_advisory_macro_resolver_in_tests`). Also restored after each test (follow-up guard) |
| `engine.advisory` | `_PROCESSING_ENGINE` | global (`_get_processing_engine`) | **Reset with it** (copies rate settings at build: latent) |
| `engine.advisory` | `_STRATEGY_ENGINE` | global (`_get_strategy_engine`) | **Reset with it** (same lifecycle; DB-bound; built by the e2e module fixture) |
| `engine.advisory` | `_TRANSACTIONS_STORE` | global (`_get_transactions_store`) | **Reset with it** (same lifecycle; DB-bound; built by the e2e module fixture) |
| `engine.portfolio_exposure` | `_SECTOR_MAP_CACHE` | memo (`_load_sector_map`) | Benign: the repo's static `ticker_sectors.csv`. Also restored after each test (follow-up guard) |
| `engine.portfolio_exposure` | `_SECTOR_MAP_LOADED` | global (`_load_sector_map`) | Benign: latch for the static map. Also restored after each test (follow-up guard) |
| `execution.forward_test_sleeves` | `_TOPUP_CACHE` | memo (`_spy_closes`) | Benign in the sweep (not seen filled); keyed by session date |
| `forecasting.forecast_tracker` | `_due_of_ts_str` | decorator (`functools.lru_cache(maxsize=131072)`) | Benign: pure function of the timestamp string |
| `forecasting.forecast_tracker` | `_et_day_of_ts_str` | decorator (`functools.lru_cache(maxsize=131072)`) | Benign: pure function of the timestamp string |
| `forecasting_engine` | `_LATE_TF_WARNING_LOGGED` | global (`_resolve_cnn_lstm_isolation`) | Benign: log-once latch |
| `investyo_mcp_server` | `_readonly_engine` | decorator (`cache`) | **Leaked** (follow-up): a fake engine cached under a test DB URL. Restored (`_restore_process_global_caches_after_each_test`) |
| `ml.forecast_backfill_job` | `_active_job_id` | global (`_clear_active_job`) | Benign: job registry; not left changed by any test in the sweep |
| `ml.forecast_backfill_job` | `_jobs` | memo (`start_job`) | Benign: job registry; not left changed by any test in the sweep |
| `observability.alerts` | `_dedup_state` | memo (`send_alert`) | **Leaked, fixed.** A later test's real `kill_switch_activate` alert was suppressed (§2) |
| `observability.daily_alert_guard` | `_inflight` | memo (`send_once_per_day`) | Benign: emptied when each send finishes |
| `observability.daily_alert_guard` | `_memory_claims` | memo (`claim`) | Already reset (`_isolate_daily_alert_guard_in_tests`) |
| `pilots.observability` | `_forecast_section_cache` | memo (`_cached_forecast_section`) | Already reset (`_reset_sync_report_cache_in_tests`) |
| `pilots.price_provider` | `_STALE_FALLBACK_CACHE` | memo (`_fresh_fallback_mark`) | **Leaked, fixed.** A later test's fresh fallback price came back unknown (§2) |
| `pilots.scan_config_store` | `_CONFIG_CACHE` | memo (`_load`) | Benign: keyed by file path; every test's path is unique |
| `pilots.settings_meta` | `_cache` | global (`reset_cache`) | Benign: the parsed static artifact `docs/settings_liveness.json` |
| `pilots.var_es` | `_cache` | memo (`var_es_view`) | Benign: keyed by `db_path`; every test's path is unique |
| `pipeline.advisory_inputs` | `_MACRO_ENGINE_CACHE` | memo (`get_macro_engine`) | Benign: not left changed by any test in the sweep |
| `pipeline.agentic_queue` | `_clean_push_day` | global (`reset_clean_push_memory`) | Benign: not left changed by any test in the sweep; the tests that depend on it call `reset_clean_push_memory` |
| `pipeline.agentic_queue` | `_owner_counter` | global (`claim_queue_writer`) | Benign: monotonically increasing run-ownership counter (each claim compares to its own number) |
| `pipeline.agentic_queue` | `_owner_current` | global (`claim_queue_writer`) | Benign: see `_owner_counter` |
| `prompt_registry.registry` | `_global_registry` | global (`get_registry`) | Latent: built once from `settings` (`PROMPT_REGISTRY_*`), so it keeps the first caller's settings; the tests that read it (`tests/test_pilots_api.py::TestPromptsRead`) set it back to `None` first. Not shown to change a result |
| `scripts.clean_forecast_ledger` | `_et_day_for_hour` | decorator (`lru_cache(maxsize=65536)`) | Benign: pure function |
| `scripts.refresh_validations` | `_SIGNAL_REPLAY_PANEL_DEPTH` | global (`signal_replay_panel_memo`) | Benign: context-manager depth |
| `scripts.refresh_validations` | `_SIGNAL_REPLAY_PANEL_MEMO` | global (`signal_replay_panel_memo`) | Benign: cleared when the context exits |
| `shared.market_hours` | `_MARKET_OPEN_CACHE` | memo (`is_us_market_open_now`) | Benign in the sweep (not seen filled); 60 s TTL |
| `shared.observability_telemetry` | `_cached_process` | global (`collect_system_telemetry`) | Benign: this process's `psutil.Process` |
| `signals.aggregator` | `_signal_weight_config_validated` | global (`validate_signal_weight_config`) | Benign: validate-once latch (log only) |
| `signals.dynamic_weights` | `_STATE_CACHE` | memo (`_cached_state`) | Benign: keyed by path + mtime |
| `signals.lgbm_ranker` | `_NON_DEPLOYABLE_LOGGED` | global (`pre_compute`) | Benign: log-once latch |
| `signals.news_catalyst` | `_EARNINGS_ROWS_CACHE` | memo (`_cached_earnings_rows`) | Already reset (`_reset_network_source_caches_in_tests`) |
| `signals.news_catalyst` | `_FINBERT_LOAD_ATTEMPTED` | global (`_get_finbert_pipeline`) | **Leaked** (follow-up) with the pipeline. Restored |
| `signals.news_catalyst` | `_FINBERT_PIPELINE` | global (`_load_finbert_locked`) | **Leaked** (follow-up): a test loaded the real model and later tests saw it. Restored |
| `sizing.kelly` | `_BOOTSTRAP_MEMO` | memo (`bootstrap_kelly_confidence`) | Benign: keyed by the returns' bytes and parameters (a pure-function memo) |
| `sizing.kelly` | `_CYCLE_DEPTH` | global (`sizing_cycle_cache`) | Benign: context-manager depth, restored on exit |
| `sizing.kelly` | `_CYCLE_TRADES` | memo (`cached_closed_trades`) | Benign: cleared when the sizing cycle exits |
| `sizing.kelly` | `_CYCLE_WARNED` | memo (`warn_once_per_cycle`) | Benign: cleared when the sizing cycle exits |
| `skills.discovery_skill` | `_SCANS` | memo (`create_scan`) | Benign: not left changed by any test in the sweep |
