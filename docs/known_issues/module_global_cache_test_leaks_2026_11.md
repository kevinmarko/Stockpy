# Module-global caches carried one test's state into the next (2026-11)

**Status: fixed (test-only, 2026-11-23).** No product code changed. Five process-wide
caches kept a value one test built or filled, and each was shown to change a later
test's result on the same xdist worker. All five are now cleared between tests by root
`conftest.py` fixtures, and `tests/test_module_global_cache_isolation.py` pins them.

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
reached these globals (the class (a) probe found none). The leak is class (b):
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
`test_synthetic_data_gate_inner_writers.py`, `test_orchestrator_e2e.py`. No test was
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

Mutation-checked:

| Mutation | Result |
|---|---|
| `_reset_advisory_engine_singletons_in_tests` body replaced by `pass` | `test_2` fails listing all six singletons; `test_3` fails on the DB path |
| the four new entries removed from `_reset_network_source_caches_in_tests` | `test_5` fails listing all four caches and their values |

## Why there is no general guard

A guard that fails any test leaving any inventoried global changed would be unreliable:

- Much of that state changes on purpose and is harmless: throttle timestamps
  (`_last_request_time`), warn-once flags, counters (`_owner_counter`), content-keyed
  memos (`sizing.kelly._BOOTSTRAP_MEMO`), static reference data (the sector map, the SEC
  ticker list) and caches keyed by a per-test temp path. The sweep logged hundreds of
  such changes; a guard would need an allowlist as long as the inventory, and every new
  warn-once flag would break it.
- "Changed" is not "leaked". Whether a leftover value matters depends on whether a later
  test reaches it with a colliding key, which only a behavioural probe shows.
- Fingerprinting every global after every test adds a full scan to each of the suite's
  tests.

So the guard is targeted instead: the regression file above pins each proven leak, and
the rule in `CLAUDE.md`/`AGENTS.md` (test isolation) now names the pattern.

## Not proven, and latent

- **`data.market_data._default_provider`.** Four tests left a real `CompositeProvider`
  in it (none a mock). After each, its quote, bars, fundamentals and dividends caches were
  empty in every rerun (one early run showed a single `MSFT` quote that did not
  reproduce). The caches are TTL-bound. Not a proven leak; not changed.
- **`ProcessingEngine`'s settings copy** (see §1): reset anyway.
- **`data.historical_store._ENGINES`** keeps one SQLAlchemy engine per DB path, so a
  worker accumulates engines for finished tests' temp DBs. Every test's path is unique,
  so no test can read another's; this costs memory only.
- **`data.edgar_fundamentals._cik_cache`** held about 10,400 entries after some tests:
  that is SEC's ticker→CIK list, the same for every test, not test data.

SWEEP_RESULTS

## Inventory

`kind` is how the scan found it: `global` = a `global X` rebind in the named function;
`memo` = a module-level container the named function writes into; `decorator` =
`lru_cache`/`cache`. "Not left changed by any test in the sweep" means the second
plugin never saw it differ after a test's teardown.

INVENTORY_TABLE
