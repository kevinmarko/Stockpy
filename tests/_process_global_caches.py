"""Process-global caches a test can leave filled, and how the suite puts them back.

Production code keeps a number of module-level caches and singletons (``global
_X; _X = ...``, ``functools.lru_cache``, module dicts written at call time).
They live for the whole pytest worker process, and ``make ci`` runs
``-n auto --dist loadgroup``, so whatever one test leaves in one of them is
read by every later test on that worker. When the value was built from a
``MagicMock``, a stubbed module, or a test-only path or setting, the later test
silently computes against the earlier test's fixture.

``RESETTABLE`` lists the caches where that can change a later test's result
(value derived from test-controlled input; key, if any, does not capture it) and
that no other root-conftest fixture already resets. The caches PR #1310 reset
(`_reset_advisory_engine_singletons_in_tests`, `_reset_network_source_caches_in_tests`,
`_isolate_daemon_control_api_in_tests`) stay there and are classified below.
The root ``conftest.py`` autouse fixture ``_restore_process_global_caches_after_each_test``
calls :func:`snapshot` at test setup and :func:`restore` at teardown, so a test
leaves each of them exactly as it found it.

``CLASSIFIED_BENIGN`` lists every other module-global cache the AST inventory in
``tests/test_process_global_cache_isolation.py`` finds, with the reason it needs
no reset. Adding a new cache to production code makes that test fail until the
cache is put in one of the two tables, so a new leak cannot arrive unreviewed.

Known-good alternative for a single test: ``monkeypatch.setattr(module, "_X",
...)`` (pytest restores it), as in
``tests/test_news_catalyst.py::test_finbert_loads_from_the_local_cache_without_network``.
Investigation and evidence: ``docs/known_issues/module_global_cache_test_leaks_2026_11.md`` (PR #1310)
and ``docs/known_issues/module_global_cache_registry_followup_2026_11.md``.
"""

from __future__ import annotations

import sys
from typing import Any, Dict, List, NamedTuple, Tuple


class ProcessCache(NamedTuple):
    module: str
    attr: str
    kind: str  # "attr" (rebound by `global`), "container" (dict/set mutated in place), "lru" (functools cache)
    pristine: Any  # value of a never-populated cache; ignored for "container" (empty) and "lru" (empty)

    @property
    def name(self) -> str:
        return f"{self.module}:{self.attr}"


# Each entry was seen filled at test teardown in the 2026-11-23 offline run
# (docs/known_issues/module_global_cache_registry_followup_2026_11.md). The FinBERT
# and read-only-engine entries were also proven to change what a later test returned.
RESETTABLE: Tuple[ProcessCache, ...] = (
    # Real FinBERT pipeline loaded by the EDGAR full-text tests (a ~10-30 s model
    # load) and then served to every later NewsCatalyst test on the worker.
    ProcessCache("signals.news_catalyst", "_FINBERT_PIPELINE", "attr", None),
    ProcessCache("signals.news_catalyst", "_FINBERT_LOAD_ATTEMPTED", "attr", False),
    # lru_cache holding a _FakeSQLAlchemyEngine keyed by the test's db_url.
    ProcessCache("investyo_mcp_server", "_readonly_engine", "lru", None),
    # Provider / source singletons are built from the settings and patches live
    # at first call.
    ProcessCache("data.market_data", "_default_provider", "attr", None),
    # A gap one test warned about would be silent in a later caplog test.
    ProcessCache("data.bar_cleaning", "_WARNED_GAPS", "container", None),
    ProcessCache("data.market_data", "_default_options_provider", "attr", None),
    ProcessCache("data.market_data", "_PROVIDER_SERVE_COUNTS", "container", None),
    ProcessCache("data.attention_sources", "_default_source", "attr", None),
    ProcessCache("data.sentiment_sources", "_default_source", "attr", None),
    # Caches whose key omits the input a test varies (csv_path; fake provider).
    ProcessCache("engine.portfolio_exposure", "_SECTOR_MAP_CACHE", "container", None),
    ProcessCache("engine.portfolio_exposure", "_SECTOR_MAP_LOADED", "attr", False),
    ProcessCache("data.paper_account_store", "_OPTION_CHAIN_CACHE", "container", None),
    # Per-ET-session stale-quote reject tally (paper broker telemetry): a test's
    # rejects would raise a later test's counts and stuck-exit list.
    ProcessCache("execution.stale_quote_rejects", "_REJECTS", "container", None),
    # Paper-sleeves switch markers already seen (execution/paper_sleeves_ledger.py),
    # keyed by the main DB URL: a test that records a marker on its temp main DB
    # must not leave the guard "switched" for a later test on a reused path.
    ProcessCache("execution.paper_sleeves_ledger", "_MARKERS_SEEN", "container", None),
    # Its last good "no marker" reads (same key): a test's dormant read must not
    # let a later test on a reused path skip its own marker read.
    ProcessCache("execution.paper_sleeves_ledger", "_NO_MARKER_SEEN", "container", None),
    # GET /strategy/rule-studies and /strategy/entry-decisions TTL caches: keyed by
    # (today, output_dir) / (since), not by the DB or settings a test redirects.
    ProcessCache("pilots.rule_studies", "_cache", "container", None),
    ProcessCache("pilots.entry_decisions", "_cache", "container", None),
    # The advice scorecard payload, built from whatever log the test pointed at.
    ProcessCache("pilots.advice_scorecard", "_cache", "container", None),
    # GET /strategy/experiments: 30 s cache of M1's closed-trade rows, keyed by db_url only.
    # GET /readiness 60 s TTL cache (pilots.readiness.cached_readiness): the payload is
    # derived from the test-redirected paper DB, but the key (a single slot) does not
    # capture it.
    ProcessCache("pilots.readiness", "_cache", "container", None),
    # Lazy-prophet import failure: once set, every later Prophet forecast on the
    # worker is NaN without retrying the import. A test that blocks the import
    # (``sys.modules["prophet"] = None``) would otherwise leave real-prophet tests
    # returning NaN.
    ProcessCache("forecasting_engine", "_PROPHET_IMPORT_ERROR", "attr", None),
    # GET /strategy/rule-studies/{study_id}/detail TTL cache (30 s): keyed by
    # study_id, not by the DB or OUTPUT_DIR a test redirects.
    ProcessCache("pilots.rule_study_lab", "_cache", "container", None),
    # GET /diagnostics/{id} TTL cache (300 s): keyed by diagnostic id only, not by
    # the DB, OUTPUT_DIR or settings a test redirects.
    ProcessCache("shared.research_diagnostics", "_cache", "container", None),
    # In-memory copy of each sector-embedding cache file, keyed by path: a test
    # that patches _EMBEDDING_CACHE_PATH to a tmp file fills it with fake vectors.
    ProcessCache("data.sector_embeddings", "_EMBEDDING_CACHE", "container", None),
    # GET /pilots/paper-broker/session TTL cache (15 s payload, 30 s ext skips):
    # keyed by ET date, not by the DB or settings a test redirects.
    ProcessCache("pilots.paper_sessions", "_cache", "container", None),
    # Shared read-only engines for the Pilots API's paper reads, keyed by DB URL
    # (each test resolves its own temp DB, so tests never share one); the root
    # conftest's _reset_network_source_caches_in_tests also disposes them.
    ProcessCache("data.paper_account_store", "_SHARED_READONLY_ENGINES", "container", None),
    # Paper-fill liquidity (ADV / volatility / profile market cap) keyed by
    # (symbol, ET date), not by the stubbed seams a test installs.
    ProcessCache("execution.paper_liquidity", "_CACHE", "container", None),
    ProcessCache("execution.paper_liquidity", "_KEY_LOCKS", "container", None),
    # FMP-outage Yahoo fallback (2026-12-01): the 60 s per-symbol quote memo is
    # keyed by symbol only (not the patched Yahoo seam), the per-cycle fetch
    # counts by owner id, and the refusal tally by reason code.
    ProcessCache("execution.fmp_paper_broker", "_YAHOO_OUTAGE_MEMO", "container", None),
    ProcessCache("execution.fmp_paper_broker", "_YAHOO_OUTAGE_FETCHES", "container", None),
    ProcessCache("execution.fmp_paper_broker", "_YAHOO_OUTAGE_REJECTS", "container", None),
    # Unstored fallback bars frames (PR 1b, 2026-12-01), keyed by (symbol,
    # lookback_days) only, not by the patched vendor seams or temp DB a test uses:
    # a cached frame would be served to a later test's get_bars with no fetch.
    ProcessCache("data.historical_store", "_FALLBACK_FRAME_CACHE", "container", None),
    # FMP byte ledger process state (data/fmp_usage.py): the cached process
    # label (a test may patch sys.argv), schema-ready ledger paths, the
    # housekeeping clock, log-once latches and the CLI's daytime force.
    ProcessCache("data.fmp_usage", "_PROC", "container", None),
    # FMP beta per (symbol, ET date): the value comes from the bars a test fakes.
    ProcessCache("data.market_data", "_BETA_DAY_CACHE", "container", None),
    # FMP daily-bar store (data/eod_bar_store.py, PR 2b): the process store is
    # rebuilt when the resolved path moves, but a test that installs its own
    # EodBarStore (or a store whose path a later test reuses) must not leave it
    # behind; the schema-ready set is keyed by path only.
    ProcessCache("data.eod_bar_store", "_STORE", "attr", None),
    ProcessCache("data.eod_bar_store", "_SCHEMA_READY", "container", None),
    # FMP PR 4 (no re-downloads of stored history). Each is keyed by symbol /
    # trade / ET date, not by the fake vendor or temp store a test installs:
    # the closed-trade hourly fetch-failure latch, ...
    ProcessCache("data.hold_window_bars", "_FETCH_FAILED", "container", None),
    # ... the readonly bar store's per-symbol tail / whole-window cache, ...
    ProcessCache("data.historical_store", "_READONLY_TAIL_CACHE", "container", None),
    # ... the bar store's per-day daemon_read failure latch, and the dual
    # momentum allocator's per-session provider fallback memo.
    ProcessCache("data.eod_bar_store", "_DAEMON_READ_FAILED", "container", None),
    ProcessCache("allocators.dual_momentum", "_PROVIDER_FALLBACK_CACHE", "container", None),
    # Symbols whose FMP news batch walk hit the page ceiling today (FMP PR 5): a
    # test's capped walk must not exclude the symbol from a later test's batch.
    ProcessCache("data.fmp_news_store", "_BATCH_CAPPED_DAY", "container", None),
    ProcessCache("data.fmp_news_store", "_BATCH_FOREIGN_DAY", "container", None),
    # FMP PR 6: the per-(symbol, limit) /earnings payload memo (10 min) and its
    # per-key locks: the key does not capture the fake FMP a test patches, so a
    # memoised payload would be served to a later test with no fetch.
    # br009: the day's FMP splits-calendar rows and the 15-minute failure memo: a test's fake
    # calendar (or its refused fetch) must not answer, or suppress the fetch of, a later test.
    ProcessCache("data.split_calendar", "_STATE", "container", None),
    # br004: (symbol, ex-date) disagreements already warned about; a test's warning must not
    # downgrade a later test's first-time WARNING to DEBUG.
    ProcessCache("execution.paper_corporate_actions", "_WARNED_DISAGREEMENTS", "container", None),
    # Dividend twin of the two entries above: the day's /dividends-calendar rows + failure memo, and
    # the (symbol, ex-date) dividend disagreements already warned about.
    ProcessCache("data.dividend_calendar", "_STATE", "container", None),
    ProcessCache("execution.paper_corporate_actions", "_WARNED_DIV_DISAGREEMENTS", "container", None),
    # Per-symbol analyst empty-fetch back-off (monotonic next-try): a test's empty
    # fetch must not suppress a later test's fetch of the same symbol.
    ProcessCache("pipeline.production_steps", "_ANALYST_EMPTY_RETRY_AT", "container", None),
    ProcessCache("data.fmp_feeds_company", "_EARNINGS_MEMO", "container", None),
    ProcessCache("data.fmp_feeds_company", "_EARNINGS_MEMO_KEY_LOCKS", "container", None),
    # Background watch-alert dispatcher (a daemon thread + queue, built lazily at the
    # first submit): a test's dispatcher would keep the settings, notify mock and queued
    # batches of that test. `_restore_process_global_caches_after_each_test` (root conftest) stops
    # its thread through reset_watch_alert_dispatcher() before this entry is restored.
    ProcessCache("watch_engine", "_DISPATCHER", "attr", None),
)

RESETTABLE_NAMES = frozenset(c.name for c in RESETTABLE)

_Snapshot = Dict[str, Tuple[str, Any]]


def snapshot() -> _Snapshot:
    """Record the current state of every :data:`RESETTABLE` cache whose module is
    already imported. A module not imported yet has no state to record; if a test
    imports it, :func:`restore` returns it to its never-populated value."""
    snap: _Snapshot = {}
    for cache in RESETTABLE:
        module = sys.modules.get(cache.module)
        if module is None or not hasattr(module, cache.attr):
            continue
        value = getattr(module, cache.attr)
        if cache.kind == "container":
            snap[cache.name] = ("container", dict(value) if isinstance(value, dict) else set(value))
        elif cache.kind == "lru":
            snap[cache.name] = ("lru", value.cache_info().currsize)
        else:
            snap[cache.name] = ("attr", value)
    return snap


def restore(snap: _Snapshot) -> List[str]:
    """Put every :data:`RESETTABLE` cache back to what :func:`snapshot` recorded
    (or to its never-populated value if the module was imported during the test).
    Returns the names that had to be changed."""
    changed: List[str] = []
    for cache in RESETTABLE:
        module = sys.modules.get(cache.module)
        if module is None or not hasattr(module, cache.attr):
            continue
        current = getattr(module, cache.attr)
        recorded = snap.get(cache.name)
        if cache.kind == "container":
            baseline = recorded[1] if recorded else ({} if isinstance(current, dict) else set())
            if current != baseline:
                current.clear()
                current.update(baseline)
                changed.append(cache.name)
        elif cache.kind == "lru":
            baseline_size = recorded[1] if recorded else 0
            if current.cache_info().currsize != baseline_size:
                current.cache_clear()
                changed.append(cache.name)
        else:
            baseline = recorded[1] if recorded else cache.pristine
            if current is not baseline and not (
                isinstance(current, (bool, int, float, str, type(None))) and current == baseline
            ):
                setattr(module, cache.attr, baseline)
                changed.append(cache.name)
    return changed


# ---------------------------------------------------------------------------
# Inventoried caches that need no reset, with the reason.
# ---------------------------------------------------------------------------

_RATE_LIMIT = (
    "rate-limiter / cooldown / circuit-breaker state, reset around every test by "
    "`_no_fmp_throttle_in_tests`, `_no_gdelt_throttle_in_tests`, "
    "`_no_edgar_cooldown_leak_in_tests` and `_reset_network_source_caches_in_tests`"
)
_WARN_ONCE = "log-once / validate-once flag: it only suppresses a log line or a repeat check, it never returns a value"
_PURE_MEMO = "pure memo: the key holds every input, or the value is a static artifact no test substitutes"
_SCOPED = "scoped by a context manager that restores it in `finally` (nothing outlives the `with`)"
_CONFTEST = (
    "already reset by a root-conftest autouse fixture (`_reset_advisory_engine_singletons_in_tests`, "
    "`_reset_network_source_caches_in_tests`, `_isolate_daemon_control_api_in_tests` and the per-store `_isolate_*` fixtures)"
)
_HANDLE = "stateless handle, counter or job registry: no later test reads a value derived from test input"
_KEYED_BY_PATCHABLE_SOURCE = (
    "keyed by the identity of the function it calls (`scripts.refresh_validations._roster_source_key` is "
    "`universe_engine.get_sp500_constituents` itself), so a test that patches the scrape gets its own entry and "
    "neither reads nor leaves the real roster's; the real entry survives the patch and later tests reuse it "
    "instead of re-scraping (`tests/test_refresh_validations.py::TestLazyUniverse`)"
)
_MEASURED = (
    "ended every test of the 2026-11-23 offline run (16,955 tests, probe at teardown) "
    "in its never-populated state, so no test leaves it filled today"
)

_BENIGN_BY_REASON: Dict[str, Tuple[str, ...]] = {
    _RATE_LIMIT: (
        "data.fmp_client:_fmp_auth_error_logged", "data.fmp_client:_fmp_call_stats",
        "data.fmp_client:_fmp_consecutive_failures", "data.fmp_client:_fmp_cooldown_logged",
        "data.fmp_client:_fmp_cooldown_until", "data.fmp_client:_fmp_dead_endpoints",
        "data.fmp_client:_fmp_dead_param_values", "data.fmp_client:_fmp_last_request_time",
        "data.fmp_client:_fmp_not_found_paths",
        "data.edgar_fundamentals:_edgar_consecutive_failures", "data.edgar_fundamentals:_edgar_cooldown_logged",
        "data.edgar_fundamentals:_edgar_cooldown_until", "data.edgar_fundamentals:_last_request_time",
        "data.edgar_fundamentals:_cik_fetch_failed_until",  # cleared by reset_edgar_rate_limiter()
        "data.attention_sources:_wiki_consecutive_429s", "data.attention_sources:_wiki_cooldown_logged",
        "data.attention_sources:_wiki_cooldown_until", "data.attention_sources:_wiki_last_request_time",
        "data.attention_sources:_wiki_series_cache", "data.attention_sources:_wiki_missing_titles",
        "data.attention_sources:_pytrends_consecutive_429s", "data.attention_sources:_pytrends_cooldown_logged",
        "data.attention_sources:_pytrends_cooldown_until", "data.sentiment_sources:_gdelt_consecutive_successes",
        "data.sentiment_sources:_gdelt_cooldown_trips", "data.sentiment_sources:_gdelt_probe_in_flight",
        "data.sentiment_sources:_yahoo_rss_cooldown_trips", "data.sentiment_sources:_yahoo_rss_probe_in_flight",
        "data.sentiment_sources:_gdelt_consecutive_failures", "data.sentiment_sources:_gdelt_cooldown_logged",
        "data.sentiment_sources:_gdelt_cooldown_until", "data.sentiment_sources:_gdelt_last_request_time",
        "data.sentiment_sources:_gdelt_state_loaded",
        "data.sentiment_sources:_yahoo_rss_consecutive_429s", "data.sentiment_sources:_yahoo_rss_cooldown_until",
        "data.sentiment_sources:_yahoo_rss_last_request_time",
        "data.google_trends_client:_consecutive_failures", "data.google_trends_client:_cooldown_until",
        "data.google_trends_client:_last_request_time",
    ),
    _WARN_ONCE: (
        "data.cross_process_throttle:_no_fcntl_warned", "data.cross_process_throttle:_nonfinite_warned",
        "data.historical_store:_FROZEN_WARNED",
        "data.historical_store:_NEWER_SCHEMA_WARNED", "data.historical_store:_NYSE_CALENDAR_FALLBACK_WARNED",
        "data.eod_bar_store:_NYSE_CALENDAR_WARNED",  # batch review 29 br001
        "data.market_data:_fmp_bars_adjustment_warned", "data.rag_index:_faiss_threads_capped",
        "data.robinhood_login:_warned_no_xlock", "data.sentiment_sources:_UNKNOWN_SOURCES_WARNED",
        "signals.aggregator:_signal_weight_config_validated",
        "signals.aggregator:_gate_failure_logged",  # log-once per module per cycle (macro identity)
        "signals.lgbm_ranker:_NON_DEPLOYABLE_LOGGED", "sizing.kelly:_CYCLE_WARNED",
        "evaluation_engine:_ENTRY_UNMEASURABLE_WARNED",  # log-once per (symbol, entry, price, reason)
        "data.paper_account_store:_UNPRICED_WARNED",  # log-once per (ET date, symbol set)
    ),
    _PURE_MEMO: (
        "pipeline.advice_log_step:running_code_version",  # git commit of this checkout, takes no input
        "data.edgar_fundamentals:_cik_cache",  # public SEC ticker map; tests that mock the fetch reset it
        # SQLAlchemy Table objects of the paper-lab sleeve tables: a fixed schema,
        # built once, holding no data and no engine (each call passes its own store).
        "execution.lab_sleeve_store:_TABLES",
        "data.historical_store:_market_holidays", "dto_models:market_regime",
        # key = normalized (start, end) dates; a hit is served only while
        # _market_holidays still returns the holiday index it was built from.
        "data.historical_store:_SESSIONS_CACHE",
        "forecasting.forecast_tracker:_due_of_ts_str", "forecasting.forecast_tracker:_et_day_of_ts_str",
        "shared.research_diagnostics:_compute_locks",  # per-card-id lock registry: holds locks, never data
        # per-(db path, variant, symbol) thread-lock registry: holds locks, never data
        "data.eod_bar_store:_THREAD_LOCKS",
        "data.fmp_news_store:_SYMBOL_LOCKS",  # per-symbol lock registry: holds locks, never data
        "pilots.scan_config_store:_CONFIG_CACHE",  # key = file path, value stamped with (mtime, size)
        "pilots.settings_meta:_cache", "scripts.clean_forecast_ledger:_et_day_for_hour",
        "shared.observability_telemetry:_cached_process", "sizing.kelly:_BOOTSTRAP_MEMO",  # key = returns bytes + parameters
        "data.frozen_quote_detector:_ET",
        # key = (study_id, rebased_at, start_date), every input of the ET
        # conversion it memoises; bounded at 256 entries.
        "execution.rule_studies:_START_CACHE",
        # holidays.NYSE() from local package data; a failed build (package
        # missing) raises and is never cached, and tests/test_paper_session_clock.py
        # clears it around its simulated-missing-package tests.
        "shared.market_hours:_nyse_calendar_cached",
    ),
    _SCOPED: (
        "data_engine:_FRED_TIMEOUT_ACTIVE", "data_engine:_FRED_TIMEOUT_SAVED",
        "scripts.refresh_validations:_SIGNAL_REPLAY_PANEL_DEPTH", "scripts.refresh_validations:_SIGNAL_REPLAY_PANEL_MEMO",
        "sizing.kelly:_CYCLE_DEPTH", "sizing.kelly:_CYCLE_TRADES", "sizing.kelly:_CYCLE_MEMO", "pipeline.production_steps:run",
        "sizing.kelly:_CYCLE_EPOCH", "sizing.kelly:_CYCLE_COMPUTE_LOCK",  # per-scope epoch + its single-flight lock (br22 br002/br003)
        "sizing.kelly:_CYCLE_OPEN", "sizing.kelly:_CYCLE_OWNER",  # open scopes + the one served (br23 br001)
    ),
    _CONFTEST: (
        "api.control_api:_daemon", "observability.alerts:_dedup_state",
        "data.fmp_feeds_market:_ECON_CALENDAR_CACHE", "pilots.price_provider:_STALE_FALLBACK_CACHE",
        "data.frozen_quote_detector:_STATE", "data.frozen_quote_detector:_LAST_WRITE_MONO",
        "engine.advisory:_PROCESSING_ENGINE", "engine.advisory:_GARCH_ESTIMATOR",
        "engine.advisory:_FORECASTING_ENGINE", "engine.advisory:_STRATEGY_ENGINE",
        "engine.advisory:_TRANSACTIONS_STORE", "engine.advisory:_HISTORICAL_STORE",
        "api.data_api:_SYNC_REPORT_CACHE", "data_engine:_DIVIDENDS_CACHE",
        "data.historical_store:_ENGINES", "data.historical_store:_ENSURED_DB_PATHS",
        "observability.daily_alert_guard:_inflight", "observability.daily_alert_guard:_memory_claims",
        "pilots.observability:_forecast_section_cache", "signals.news_catalyst:_EARNINGS_ROWS_CACHE",
        "data.sentiment_sources:_sector_heat_cache",
        "shared.api_bar_cache:_cache", "shared.api_bar_cache:_inflight", "shared.api_bar_cache:_generation",
        "pilots.observability:_summary_cache", "pilots.observability:_summary_inflight",
        "pilots.scoring:_snapshot_cache",
    ),
    _HANDLE: (
        "data.robinhood_login:_active_job", "data.robinhood_login:_jobs", "data.robinhood_login:_xlock_holder",
        "ml.forecast_backfill_job:_active_job_id", "ml.forecast_backfill_job:_jobs",
        "pipeline.agentic_queue:_clean_push_day", "pipeline.agentic_queue:_owner_counter",
        "pipeline.agentic_queue:_owner_current",
    ),
    _KEYED_BY_PATCHABLE_SOURCE: ("scripts.refresh_validations:_resolve_xsec_roster",),
    _MEASURED: (
        "api.ws_api:_MAIN_LOOP", "engine.advisory:_MACRO_FALLBACK_CACHE", "cache.cache_store:_default_cache", "data.market_data:_SUBSTITUTION_REPORTS",
        "execution.forward_test_sleeves:_TOPUP_CACHE", "ml.forecast_backfill_job:_jobs",
        "pilots.var_es:_cache", "pipeline.advisory_inputs:_MACRO_ENGINE_CACHE",
        "pipeline.agentic_queue:_owner_current", "prompt_registry.registry:_global_registry",
        "data.sector_embeddings:_MODEL_CACHE", "shared.market_hours:_MARKET_OPEN_CACHE",
        "signals.dynamic_weights:_STATE_CACHE", "skills.discovery_skill:_SCANS",
    ),
}

CLASSIFIED_BENIGN: Dict[str, str] = {}
for _reason, _names in _BENIGN_BY_REASON.items():
    for _n in _names:
        CLASSIFIED_BENIGN.setdefault(_n, _reason)
