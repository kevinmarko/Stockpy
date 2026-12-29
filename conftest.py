"""
conftest.py — Root-level pytest configuration for InvestYo Quant Platform.

Adds the project root directory to sys.path so that all test modules can
import the platform packages (strategy_engine, sizing, signals, etc.)
without needing to install the project as a package or set PYTHONPATH
manually.
"""
import sys
import os
import re
from pathlib import Path
from typing import Any, Iterator, Optional

import pytest

# Add the project root (this file's directory) to sys.path so that
# `from sizing.kelly import ...`, `from strategy_engine import ...`, etc.
# resolve correctly regardless of where pytest is invoked from.
sys.path.insert(0, os.path.dirname(__file__))

# Cap native thread pools BEFORE numpy / scipy / LightGBM / torch are imported (they read these
# once, at load). Under pytest-xdist every worker otherwise starts one OpenMP/BLAS thread per core,
# so N workers on N cores run N*N threads and spin against each other. Measured on a 4-core box
# (2026-11-24): the offline suite stalled at 44% after 20+ minutes uncapped (load average ~16) and
# finished in 7m26s capped (18,720 passed). scripts/local_ci.py already sets OMP_THREAD_LIMIT for its
# xdist steps; setting them here covers `pytest -n auto`, `make ci` and the Claude hooks too.
# setdefault: an operator who deliberately exports another value keeps it.
# LOKY_MAX_CPU_COUNT is the same rule for joblib: code under test that passes n_jobs=-1
# (ml/forecast_backfill.py) otherwise starts one process per core inside every worker. Measured
# 2026-12-23 on that module's tests: 233s -> 138s serial, 88s -> 64s on 3 workers.
for _thread_cap_var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_THREAD_LIMIT",
                        "LOKY_MAX_CPU_COUNT"):
    os.environ.setdefault(_thread_cap_var, "1")

# Keep the test suite out of the operator's live OUTPUT_DIR
# (~/.stockpy_local/output). Without this, tests that write through default
# OUTPUT_DIR paths overwrote live files: queue_sources/advisory.json (emptied
# while main.py's real queue source was live), risk_gate_blocks.jsonl,
# progress.json, watch_state.json, dead_letter.json and others (2026-10-05,
# docs/known_issues/output_dir_test_contamination_2026_10.md). Set as a real
# environment variable BEFORE any platform import, so settings.OUTPUT_DIR AND
# every module-level constant derived from it at import time point at a
# throwaway directory. An inherited OUTPUT_DIR is honored only when it is one
# of these throwaway directories (the xdist controller's, which its workers
# inherit and share). Any other inherited value is replaced: a parent process
# that called load_dotenv() (the daemon, the Pilots API, the MCP server's
# run_platform_tests) exports .env's real OUTPUT_DIR into os.environ, and a
# pytest it spawns then wrote fixture data into the live directory -- a test's
# daemon.json (pid of the test worker, port 1) replaced the running daemon's
# (2026-11-23, docs/known_issues/output_dir_inherited_from_dotenv_parent_2026_11.md).
_TEST_OUTPUT_DIR_PREFIX = "stockpy_test_output_"
if not os.path.basename(
    os.path.normpath(os.environ.get("OUTPUT_DIR") or "")
).startswith(_TEST_OUTPUT_DIR_PREFIX):
    import tempfile

    os.environ["OUTPUT_DIR"] = tempfile.mkdtemp(prefix=_TEST_OUTPUT_DIR_PREFIX)

# The same for LOCAL_DATA_ROOT (~/.stockpy_local): the live DB, caches,
# rate-limiter state files and logs all derive their paths from
# settings.LOCAL_DATA_ROOT, many at import time. Six writers leaked into it one
# by one (2026-11-15, docs/known_issues/synthetic_data_gate_keyless_cycle_2026_10.md);
# pointing the root itself at a throwaway directory covers every store that
# derives its path from the setting, including ones added later. It does NOT
# cover a store that hardcodes ``Path.home() / ".stockpy_local"`` instead:
# runtime_flags.DEFAULT_STORE_PATH (it cannot import settings) has its own
# INVESTYO_RUNTIME_FLAGS_PATH override, set by the fixtures below. An explicit
# DATABASE_URL in .env is not covered either. Always overridden, unlike
# OUTPUT_DIR: the operator's shell may export the REAL root, and honoring it
# would reopen every leak. Each pytest process (controller and every xdist
# worker) makes its own and removes it at exit.
import atexit as _atexit  # noqa: E402
import shutil as _shutil  # noqa: E402
import tempfile as _tempfile  # noqa: E402

os.environ["LOCAL_DATA_ROOT"] = _tempfile.mkdtemp(prefix="stockpy_test_local_data_root_")
_atexit.register(_shutil.rmtree, os.environ["LOCAL_DATA_ROOT"], True)

@pytest.fixture
def tmp_path(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """pytest's ``tmp_path`` with a random suffix in place of a number.

    The built-in picks the next number by listing every folder already in the run's
    base folder, so its cost grows with each test (9,500 empty tests: 43.6 s against
    5.9 s here). The folder is still new, private, named after the test and inside the
    same base folder, so pytest's clean-up of old runs covers it.
    ``tests/test_conftest_tmp_path.py`` pins this."""
    name = re.sub(r"\W", "_", request.node.name)[:30]
    return Path(_tempfile.mkdtemp(prefix=f"{name}_", dir=tmp_path_factory.getbasetemp()))


def _field_default(model_cls: type, name: str) -> Any:
    """The TRUE coded default for a Settings field, independent of .env, real
    shell env, and output/runtime_flags.json.

    Deliberately NOT ``Settings(_env_file=None)``: that constructor argument
    only skips parsing the ``.env`` FILE -- pydantic-settings still reads
    ``os.environ`` as an independent, lower-precedence-than-nothing source.
    ~14 call sites in this codebase (main.py, main_orchestrator.py, every
    standalone ``api/*.py`` FastAPI service -- see settings.py's ENV_PATH
    comment) call python-dotenv's ``load_dotenv()``, which DOES mutate real
    ``os.environ`` the first time one of those modules is imported. Proven
    empirically: importing ``api.metrics_api`` alone injects
    ``os.environ["VALIDATION_HARNESS_OOS_GATE_ENABLED"] = "true"`` for the
    rest of the process. In a single pytest invocation covering multiple test
    files, THAT import can happen during collection of one file and silently
    poison ``Settings(_env_file=None)``'s reading of ``os.environ`` for every
    other file's tests in the same run -- which is exactly why an earlier
    version of this fix (reconstructing via ``Settings(_env_file=None)``)
    passed every affected test file in isolation but still failed when run
    together with ``tests/test_metrics_api.py`` in the same process.
    Reading the field's own declared default (``Field(default=...)`` /
    ``default_factory=``) directly off the model class is immune to all of
    that -- it never touches the environment at all.
    """
    finfo = model_cls.model_fields[name]
    if finfo.default_factory is not None:
        return finfo.default_factory()
    return finfo.default


# Reset settings singleton to clean defaults on test session initialization.
#
# Every boolean settings field is additionally forced to its CODED default
# (ignoring .env / real shell env / output/runtime_flags.json), computed once
# here and reused by `_clean_settings_between_tests` below for the per-test
# reset.
#
# Why this exists: `.env` and the runtime-flags store are both legitimate,
# real configuration layers for a live operator run (see settings.py's own
# ENV_PATH/runtime_flags.py docstrings) -- but every one of this codebase's
# "opt-in, defaults preserve exact current behavior" feature flags (dozens of
# them, per CLAUDE.md's own convention) is boolean, and a test asserting
# "default (unset) behavior" is asserting the CODED default, not whatever an
# operator happened to flip on for their own live checkout. A prior version
# of this reset used a hand-maintained 7-key tuple; it missed
# VALIDATION_HARNESS_OOS_GATE_ENABLED, which this operator's real .env sets
# to True, silently breaking every test asserting that flag's documented
# default-off behavior (tests/test_harness_oos_gate.py::TestFlagDefaultOff,
# tests/test_harness_calmar_degenerate_guard.py) -- an allowlist that only
# grows by discovering the next broken test is the wrong shape for this.
# Booleans only (not the full field set): non-bool fields (paths, numeric
# thresholds, credentials) are far more likely to be something a specific
# test legitimately relies on from a real .env (e.g. a network-marked test
# needing a real API key), and every "TestFlagEnabled"-style test in this
# suite already explicitly `monkeypatch.setattr`s the ONE flag it needs on,
# rather than relying on ambient state -- so resetting every boolean to its
# coded default cannot break a test that follows this codebase's own
# established convention.
_BOOL_FIELD_NAMES: tuple[str, ...] = ()
# Every `env_io.SECRET_KEYS` entry that is also a real `Settings` field --
# the STRING-typed sibling of `_BOOL_FIELD_NAMES` above, computed once here and
# reused by `_clean_settings_between_tests` below for the per-test reset.
#
# Why this exists: `_BOOL_FIELD_NAMES` closed the boolean half of "this
# operator's real .env pollutes test isolation" -- but that .env also sets
# real command tokens / API keys / paths (FMP_API_KEY, ORCHESTRATOR_DAEMON_
# TOKEN, DATABASE_URL, ...) that plenty of tests assume are unset (empty
# string, matching the coded default) so they can assert "no credential
# configured" behavior, or so a test-local monkeypatched value isn't shadowed
# by a real one already sitting on the singleton before the test even sets
# it up. `env_io.SECRET_KEYS` is this codebase's own canonical list of
# which `Settings` fields are secrets (CONSTRAINT #3) -- reusing it here
# instead of hand-picking fields avoids yet another hand-maintained allowlist
# that only grows by discovering the next broken test (see
# `_clean_settings_between_tests`'s docstring for that exact history with
# booleans).
#
# `env_io` (relocated from `gui/env_io.py` to the repo root -- F13, docs/
# module_efficiency_redundancy_audit.md) is imported LAZILY here (not at
# conftest.py module top) even though, as of this writing, it only imports
# `ENV_PATH` from `settings` (not the `settings` singleton itself) and so has
# no live circular-import hazard today -- keeping the import inside this try
# block, after `settings`/`runtime_flags` have already fully imported, means
# a future change to env_io.py's own imports (e.g. importing the `settings`
# singleton directly) can never turn into an import-order failure for every
# single test file via conftest.py, only a caught-and-ignored no-op here.
#
# Two things this set deliberately is NOT allowed to include:
#   1. A `SECRET_KEYS` entry that isn't a real `Settings.model_fields` name
#      (e.g. a legacy/removed key like `NTFY_TOPIC`/`PROMPT_REGISTRY_
#      CREDENTIALS`, which are secrets in spirit but never became actual
#      pydantic fields) -- skipped via `hasattr`/membership check, never a
#      crash, matching this fixture's dead-letter-per-key convention.
#   2. A non-string-typed field -- as of this writing every real
#      `SECRET_KEYS` field is `str`/`Optional[str]`, but the filter is kept
#      explicit rather than assumed, since a future secret field added as
#      some other type (e.g. a parsed dict) is exactly the kind of value a
#      test might legitimately construct from a real `.env` fixture and this
#      reset has no business overwriting sight-unseen.
_SECRET_STR_FIELD_NAMES: tuple[str, ...] = ()
#
# Keep the operator's live ``.env`` out of the test process entirely
# (2026-11-23, docs/known_issues/pytest_loads_live_dotenv_2026_11.md).
# ``settings.Settings`` reads ``settings.ENV_PATH`` (repo-anchored), so a pytest
# run from a checkout that holds the operator's real ``.env`` (``make verify``
# from the main checkout) loaded it into the singleton: a non-empty
# DISABLED_SIGNAL_MODULES, RAG_INDEX_LOOKBACK_DAYS=669, 400-row forecast
# backfill windows... broke 22 default- and golden-asserting tests that pass in
# a worktree with no ``.env``. Tests therefore always see "no .env": python-dotenv's
# one shared file-open (used by pydantic-settings' file source AND every
# ``load_dotenv(ENV_PATH)`` caller, which would otherwise copy the file into
# os.environ and poison fresh ``Settings()`` too) serves an empty stream for the
# repo ``.env`` path, installed BEFORE ``settings`` is first imported (the
# singleton is built at import time). ``ENV_PATH`` / ``model_config`` stay as-is:
# tests/test_env_loading.py pins them. Another path (a test's own tmp .env) is
# read normally. See tests/_empty_dotenv.py.
from tests._empty_dotenv import install_empty_repo_dotenv  # noqa: E402

install_empty_repo_dotenv()

try:
    from settings import Settings, settings
    import runtime_flags
    # Reset singleton to clean defaults (still .env-sourced, matching prior
    # behavior for non-bool fields).
    _defaults = Settings()
    for field_name in type(_defaults).model_fields:
        setattr(settings, field_name, getattr(_defaults, field_name))
    # Then force every boolean to its true coded default, bypassing .env AND
    # real os.environ (see _field_default's docstring for why the latter
    # matters).
    _BOOL_FIELD_NAMES = tuple(
        name
        for name, finfo in type(settings).model_fields.items()
        if finfo.annotation is bool
    )
    for field_name in _BOOL_FIELD_NAMES:
        setattr(settings, field_name, _field_default(type(settings), field_name))
    # Now the secret-string half: env_io.SECRET_KEYS intersected with real
    # Settings fields, filtered to string-typed ones (see the block comment
    # above for why both filters are needed).
    import shared.env_io as _env_io
    _model_fields = type(settings).model_fields
    _SECRET_STR_FIELD_NAMES = tuple(
        name
        for name in dict.fromkeys(_env_io.SECRET_KEYS)  # de-dupe, preserve order
        if name in _model_fields and _model_fields[name].annotation in (str, Optional[str])
    )
    for field_name in _SECRET_STR_FIELD_NAMES:
        setattr(settings, field_name, _field_default(type(settings), field_name))
except Exception:
    pass


@pytest.fixture(autouse=True)
def _reset_sync_report_cache_in_tests() -> Any:
    """Clear the GET /data/sync-report response cache (``api.data_api``) and
    the observability forecast-section cache (``pilots.observability``)
    around every test, so one test's cached result never answers another's.
    Only touches the module when a test already imported it (it is heavy)."""
    def _reset() -> None:
        mod = sys.modules.get("api.data_api")
        if mod is not None:
            mod._SYNC_REPORT_CACHE = None
        obs = sys.modules.get("pilots.observability")
        if obs is not None:
            obs.reset_forecast_section_cache()

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _no_gdelt_throttle_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path_factory) -> Any:
    """Disable the shared GDELT request throttle and reset its limiter state
    for every test.

    ``settings.GDELT_MIN_REQUEST_INTERVAL_SECONDS`` defaults to 5 s of REAL
    ``time.sleep`` between GDELT calls, which is correct in production and
    intolerable in a suite where a single windowed-backfill test issues 60 of
    them. Tests that are specifically about the limiter set their own values
    explicitly, so zeroing it here changes nothing for them.

    The state reset matters just as much as the interval: the limiter's
    consecutive-failure count and cooldown are module-level, so without this a
    test that exercises the breaker would leak an open cooldown into every
    test that ran after it and silently turn their GDELT calls into skips.
    """
    from settings import settings as _settings
    from data.sentiment_sources import reset_gdelt_rate_limiter

    # The breaker's persisted dead-host state file (survives daemon restarts)
    # goes to a per-test dir: the shared OUTPUT_DIR is one directory for every
    # xdist worker, so a tripped breaker's file would reach other tests.
    monkeypatch.setattr(
        "data.sentiment_sources._gdelt_cooldown_state_path_override",
        _fresh_per_test_dir(tmp_path_factory, "gdelt_cooldown_state") / "gdelt_cooldown_state.json",
        raising=False,
    )
    monkeypatch.setattr(_settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 0.0, raising=False)
    monkeypatch.setattr(_settings, "GDELT_RETRY_BACKOFF_SECONDS", 0.0, raising=False)
    reset_gdelt_rate_limiter()
    yield
    reset_gdelt_rate_limiter()


@pytest.fixture(autouse=True)
def _no_fmp_throttle_in_tests(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Disable the shared FMP request throttle and reset its client state for
    every test — the sibling of ``_no_gdelt_throttle_in_tests`` above, for the
    same two reasons.

    ``settings.FMP_MIN_REQUEST_INTERVAL_SECONDS`` defaults to 0.25 s of REAL
    ``time.sleep`` between FMP calls (240 req/min by construction), which is
    correct in production and pure dead weight in a suite where a single
    fixture-driven test issues dozens of them. ``data/fmp_client.py``'s own
    tests set their own values explicitly, so zeroing it here changes nothing
    for them.

    The state reset matters at least as much as the interval, and here it
    guards MORE state than the GDELT fixture does. ``data/fmp_client.py``
    keeps FIVE pieces of module-level state: the spacing clock, the
    consecutive-failure run, the cooldown, the once-per-process 401 log latch,
    and — the dangerous one — the per-endpoint DEAD-ENDPOINT set. A test that
    exercises the breaker or the 403/entitlement path would otherwise leak an
    open cooldown or a latched dead endpoint into every test that ran after it,
    silently turning their FMP calls into zero-network skips: a whole file of
    tests passing for entirely the wrong reason. ``reset_fmp_rate_limiter()``
    clears all five plus the call counters.

    The import is lazy and inside the fixture (rather than at module scope) so
    a broken ``data/fmp_client.py`` import surfaces as a test failure rather
    than breaking collection for the ENTIRE suite.
    """
    from settings import settings as _settings
    from data.fmp_client import reset_fmp_rate_limiter

    monkeypatch.setattr(_settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0, raising=False)
    monkeypatch.setattr(_settings, "FMP_RETRY_BACKOFF_SECONDS", 0.0, raising=False)
    reset_fmp_rate_limiter()
    yield
    reset_fmp_rate_limiter()


@pytest.fixture(autouse=True)
def _no_edgar_cooldown_leak_in_tests() -> Any:
    """Reset data/edgar_fundamentals.py's cooldown/circuit-breaker state
    between every test -- added alongside that module's F8 fix (see
    docs/module_efficiency_redundancy_audit.md), which gave it the same
    module-level consecutive-failure/cooldown state
    _no_gdelt_throttle_in_tests / _no_fmp_throttle_in_tests already guard for
    their own modules. Without this, a test that exercises the breaker (a
    429/5xx) would leak an open cooldown into every EDGAR test that ran after
    it, silently turning their calls into skips.

    Unlike the GDELT/FMP fixtures, there is no settings-driven request
    interval to zero here -- data/edgar_fundamentals.py's spacing delay
    (_REQUEST_DELAY) is a fixed 0.15s module constant, not read from
    settings, and predates this fixture; existing tests already tolerate it.

    The import is lazy and inside the fixture (rather than at module scope)
    so a broken data/edgar_fundamentals.py import surfaces as a test failure
    rather than breaking collection for the ENTIRE suite.
    """
    from data.edgar_fundamentals import reset_edgar_rate_limiter

    reset_edgar_rate_limiter()
    yield
    reset_edgar_rate_limiter()


@pytest.fixture(autouse=True)
def _reset_dividends_cache_in_tests() -> Any:
    """Clear ``data_engine``'s per-symbol dividends TTL cache around every test.

    ``DataEngine.fetch_fundamentals_raw`` caches ``yf.Ticker(symbol).dividends``
    in a module-level dict for the fundamentals TTL (it otherwise re-downloads
    the symbol's whole price history each cycle). Without this reset a Series
    cached by one test (tests reuse AAPL/MSFT with differently patched
    ``yf.Ticker``) would answer the next test's fetch and make its patched
    ``yf.Ticker`` assertions pass or fail for the wrong reason. Only touches
    the module when a test already imported it.
    """
    def _reset() -> None:
        mod = sys.modules.get("data_engine")
        if mod is not None and hasattr(mod, "reset_dividends_cache"):
            mod.reset_dividends_cache()

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _isolate_validation_runs_db_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the default ``validation_runs`` DB resolver at an in-memory db
    for every test, unless the test passes its own explicit ``db_url``.

    ``StrategyValidationHarness.run()`` (``validation/harness.py``) writes a
    best-effort row to the real, shared ``~/.stockpy_local/quant_platform.db``
    on every call via ``_record_validation_run_to_db`` — unlike
    ``TransactionsStore``/``RunHistoryStore``, whose every test call site
    constructs the store directly with its own ``db_url``, this write
    happens IMPLICITLY, deep inside ``run()``, with no way for the ~25
    pre-existing test files across this suite that call ``.run()`` for real
    (``tests/test_harness_*.py``, ``tests/test_validation_*.py``, ...) to opt
    out short of editing every one of them. Left unguarded, running this
    suite would silently write dozens of fake ``strategy_id`` rows (e.g.
    ``"TestStrategy"``, ``"RunOnceTest"``) into a real operator's production
    database on every test run — the same class of risk
    ``_no_gdelt_throttle_in_tests``/``_no_fmp_throttle_in_tests`` above exist
    to prevent for their own shared resources, and the reason for a
    session-wide autouse fixture here rather than the file-local opt-in
    pattern ``tests/conftest.py`` otherwise prefers.

    Lazy import (mirrors the FMP/GDELT fixtures above) so a broken
    ``validation/validation_history_store.py`` import surfaces as a test
    failure for whichever test actually touches it, not a collection-time
    failure for the entire suite.
    """
    import validation.validation_history_store as _vhs

    monkeypatch.setattr(_vhs, "resolve_database_url", lambda: "sqlite:///:memory:")


# _isolate_execution_audit_db_in_tests removed (step 4b, options desk
# archive): data/execution_audit_store.py moved to
# legacy/data/execution_audit_store.py -- no test under tests/ constructs it
# any more, and its own dedicated test file moved to
# legacy/tests/test_sec_rule_606_reporter.py alongside it.


@pytest.fixture(autouse=True)
def _isolate_repo_watchlist_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Tests never read or write the operator's repo-root ``watchlist.txt``.

    ``RunContext.watchlist_file`` and ``pipeline.advisory_inputs.WATCHLIST_FILE``
    are the bare relative path ``"watchlist.txt"``, so under pytest started from
    a checkout that holds the operator's real (gitignored) watchlist the
    universe gained ~27 extra names and ``test_main_body_engine_injection``
    saw them instead of ``["AAPL"]`` (2026-11-23,
    docs/known_issues/pytest_loads_live_dotenv_2026_11.md). The writers
    (``pilots.watchlist_writer``, the daemon's discovery auto-watch step) default
    to the same relative path. Only a path that is ``<repo>/watchlist.txt`` is
    redirected, for the loader and for every writer, to one per-test file that
    does not exist until the test writes it; a test's own tmp watchlist, or one
    in a chdir'd tmp dir, resolves elsewhere and is used as before.
    """
    from pathlib import Path

    import data.portfolio_sync as _ps
    import pilots.watchlist_writer as _ww

    _repo_watchlist = os.path.realpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchlist.txt")
    )
    _isolated = Path(tmp_path) / "repo_watchlist_isolated" / "watchlist.txt"
    _real_load = _ps.load_env_watchlist
    _real_resolve = _ww.resolve_watchlist_path

    def _redirect(path: Any) -> Any:
        try:
            if os.path.realpath(os.fspath(path)) == _repo_watchlist:
                return _isolated
        except (OSError, TypeError, ValueError):
            pass
        return path

    def _load_env_watchlist(watchlist_file: Any) -> Any:
        return _real_load(_redirect(watchlist_file))

    def _resolve_watchlist_path(path: Any = None) -> Any:
        return _redirect(_real_resolve(path))

    monkeypatch.setattr(_ps, "load_env_watchlist", _load_env_watchlist)
    monkeypatch.setattr(_ww, "resolve_watchlist_path", _resolve_watchlist_path)


@pytest.fixture(autouse=True)
def _isolate_repo_prompt_cache_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Tests never read the operator's repo-root ``output/prompt_cache/``.

    ``CacheManager``'s default (and ``get_registry()``'s fallback) is the bare
    relative ``output/prompt_cache``, resolved against the pytest cwd. In a
    checkout that holds real cached prompt versions (the main one) the registry
    resolved ``gravity.step_01`` from ``cache`` instead of ``baseline`` and
    ``test_pilots_api::TestPromptsRead`` failed (2026-11-23,
    docs/known_issues/pytest_loads_live_dotenv_2026_11.md). Only a path that is
    ``<repo>/output/prompt_cache`` is redirected, to an empty per-test dir; a
    test's own ``CacheManager(tmp_path)`` is untouched.
    """
    from pathlib import Path

    import prompt_registry.cache as _pc

    _repo_cache = str(Path(os.path.abspath(os.path.dirname(__file__))) / "output" / "prompt_cache")
    _real_init = _pc.CacheManager.__init__

    def _init(self: Any, cache_dir: Any = _pc._DEFAULT_CACHE_DIR, **kwargs: Any) -> None:
        try:
            if os.path.abspath(os.fspath(cache_dir)) == _repo_cache:
                cache_dir = tmp_path / "prompt_cache_isolated"
        except (OSError, TypeError, ValueError):
            pass
        _real_init(self, cache_dir, **kwargs)

    monkeypatch.setattr(_pc.CacheManager, "__init__", _init)


@pytest.fixture(autouse=True)
def _isolate_daily_alert_guard_in_tests(monkeypatch, tmp_path):
    """Per-test once-per-day alert claims (observability/daily_alert_guard.py),
    so one test's claim can never suppress another test's alert."""
    import observability.daily_alert_guard as _dag

    _dag.reset_memory_claims()
    monkeypatch.setattr(_dag, "_guard_path", lambda: tmp_path / _dag.GUARD_FILENAME)
    yield
    _dag.reset_memory_claims()


@pytest.fixture(autouse=True)
def _isolate_run_history_db_in_tests(monkeypatch, tmp_path):
    """Point a bare ``RunHistoryStore()`` at a per-test temp DB.

    ``OrchestratorDaemon.start()`` now builds one (to mark leftover RUNNING
    rows ``interrupted``) and every run writes a RUNNING row, so any test that
    starts a daemon or triggers a run would otherwise write ``pipeline_runs``
    rows into the DB that ``settings.DATABASE_URL`` (possibly the operator's
    live one, from ``.env``) names. Tests passing their own ``db_url``, using
    ``redirect_class_to_memory_db``, or pointing ``settings.DATABASE_URL`` at
    their own temp DB still win."""
    import desktop.run_history_store as _rhs

    isolated_url = f"sqlite:///{tmp_path / 'isolated_pipeline_runs.db'}"
    monkeypatch.setattr(_rhs, "resolve_database_url", _redirect_default_db_url(_rhs, isolated_url))


@pytest.fixture(autouse=True)
def _isolate_live_trade_proposals_db_in_tests(monkeypatch, tmp_path):
    """Point a bare ``LiveTradeProposalStore()`` at a per-test temp DB.

    ``OrchestratorDaemon.start()`` builds a write-mode store (to create the
    ``live_trade_proposals`` table for the read-only API processes), and many
    tests start a daemon. Without this, an explicit ``DATABASE_URL`` in the
    operator's ``.env`` would let the suite run ``create_all`` on the live DB.
    A test that passes its own ``db_url`` or points ``settings.DATABASE_URL``
    at its own temp DB (tests/test_pilots_api.py) still wins."""
    import execution.live_trade_proposals_store as _ltp

    isolated_url = f"sqlite:///{tmp_path / 'isolated_live_trade_proposals.db'}"
    monkeypatch.setattr(_ltp, "resolve_database_url", _redirect_default_db_url(_ltp, isolated_url))


@pytest.fixture(autouse=True)
def _isolate_broker_fills_db_in_tests(monkeypatch):
    """Point the default broker-order-fills DB resolver at an in-memory db
    for every test, unless the test passes its own explicit ``db_url`` to
    ``BrokerFillsStore``.

    Same risk class as ``_isolate_validation_runs_db_in_tests`` /
    ``_isolate_execution_audit_db_in_tests`` above: ``data.broker_fills_store``
    becomes reachable from widely-called functions with no store of their
    own -- ``main._build_universe`` and ``data.portfolio_sync.build_sync_report``
    both call ``recently_closed_symbols()`` (universe retention), which
    constructs ``BrokerFillsStore(readonly=True)`` with no explicit URL --
    and both are exercised by dozens of pre-existing test files. Left
    unguarded, running this suite would (a) mutate the operator's real
    ``~/.stockpy_local/quant_platform.db`` schema via the write-mode
    constructor's ``Base.metadata.create_all``, and (b) let any reachable
    write path (e.g. a test that drives ``data.broker_fills_store.
    ingest_filled_orders``) seed it with fake fills.

    Lazy import so a broken import in the module surfaces as a test failure
    for whichever test actually touches it, not a collection-time failure
    for the entire suite.
    """
    import data.broker_fills_store as _bfs

    monkeypatch.setattr(_bfs, "resolve_database_url", lambda: "sqlite:///:memory:")


@pytest.fixture(autouse=True)
def _isolate_daemon_control_api_in_tests(monkeypatch):
    """Point ``shared.daemon_client`` at a closed port for every test.

    ``daemon_client._base_url()`` is ``http://127.0.0.1:<ORCHESTRATOR_API_PORT>``,
    and on the operator's machine the live daemon listens on the default 8601.
    Since step 5.6 removed ``ORCHESTRATOR_DAEMON_ENABLED``,
    ``shared.orchestrator_runner.launch_orchestrator()`` tries the daemon on every
    non-dry run, so a test reaching it unpatched would ``POST /run`` a real cycle.
    Port 1 is never served locally, so the probe fails fast and the code takes
    its documented fallback. A test that needs a specific port sets its own.

    Each test also starts with no daemon attached to the in-process Control API
    (``api.control_api._daemon``). ``desktop.orchestrator_daemon.run_forever``
    attaches one with ``set_daemon`` and its tests pass a ``MagicMock``, which
    otherwise stayed for every later test on the worker: ``GET /health`` then
    reported ``daemon_alive: True`` with no daemon
    (docs/known_issues/module_global_cache_test_leaks_2026_11.md). Only touched
    when the module is already imported.
    """
    import sys

    from settings import settings as _settings

    monkeypatch.setattr(_settings, "ORCHESTRATOR_API_PORT", 1)
    _control_api = sys.modules.get("api.control_api")
    if _control_api is not None:
        monkeypatch.setattr(_control_api, "_daemon", None)


# Features that ship ON by default (operator, 2026-11-21) but change which paper
# orders go, what HMM value every consumer reads, what forecasts publish, or
# reach the network (backfill EDGAR facts, headless Chromium). Most of the suite predates
# them and pins exact order lists / raw P(bull) values, so tests start from the
# features-off baseline. A test that exercises one of them sets it explicitly
# (its own monkeypatch runs after this). The shipped defaults are pinned ON by
# tests/test_paper_entry_rules.py, tests/test_hmm_regime_calibration.py and
# tests/test_paper_pipeline_regime_skip.py, which
# read ``Settings.model_fields`` directly.
_FEATURES_OFF_BASELINE_FOR_TESTS = {
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": 0,
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR": 0,
    "PAPER_PIPELINE_ATR_STOP_MULTIPLE": 0.0,
    "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS": 0,
    "PAPER_PIPELINE_MAX_RUNUP_20D": 0.0,
    "PAPER_PIPELINE_SKIP_REGIME_GATES": False,
    "HMM_REGIME_CALIBRATION_ENABLED": False,
    "BROWSER_DIAGNOSTICS_ENABLED": False,
    "SIZING_CAP_ALERT_ENABLED": False,
    "FEATURE_DRIFT_PSI_ENABLED": False,
    "EVAL_BROKER_TRADES_ENABLED": False,
    "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED": False,
    "FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED": False,
    "HMM_CREDIT_SPREAD_FEATURE_ENABLED": False,
    "SIZING_CAP_ESCALATION_ENABLED": False,
    "FORECAST_NAIVE_GATE_ENABLED": False,
    # Rule-study shadow ledger (execution/rule_shadow.py): writes
    # rule_shadow_legs each cycle and adds open-leg symbols to the universe.
    # Pinned ON by tests/test_rule_studies.py.
    "RULE_STUDIES_ENABLED": False,
    "RULE_STUDY_MAX_UNIVERSE_SYMBOLS": 0,
    # FMP byte ledger (data/fmp_usage.py): off, so tests that fake
    # requests.get never open a ledger or meet a budget refusal. Pinned ON by
    # tests/test_fmp_usage.py, which turns it on against a per-test root.
    "FMP_USAGE_METER_ENABLED": False,
}


@pytest.fixture(autouse=True)
def _features_off_baseline_in_tests(monkeypatch):
    """Start every test with the default-on paper/HMM features switched off."""
    from settings import settings as _settings

    for _key, _value in _FEATURES_OFF_BASELINE_FOR_TESTS.items():
        monkeypatch.setattr(_settings, _key, _value)


@pytest.fixture(autouse=True)
def _isolate_forecast_model_cache_in_tests(monkeypatch, tmp_path_factory):
    """Give every test its own forecast model cache folder.

    ``FORECAST_MODEL_PERSISTENCE_ENABLED`` ships on (2026-11-22), so any test
    that runs Prophet saves a per-ticker model under
    ``forecasting.model_persistence.MODELS_DIR`` and reuses it for
    ``FORECAST_MODEL_RETRAIN_DAYS``. That folder sits under the session-wide
    temp ``LOCAL_DATA_ROOT``, so without this a model fitted by one test would
    be loaded by a later test forecasting the same ticker on different data,
    and results would depend on test order. The folder is created lazily by
    ``artifact_path``; nothing is made here unless a test writes."""
    import uuid

    import forecasting.model_persistence as _mp

    monkeypatch.setattr(
        _mp, "MODELS_DIR", tmp_path_factory.getbasetemp() / "forecast_cache" / uuid.uuid4().hex,
    )


@pytest.fixture(autouse=True)
def _reset_network_source_caches_in_tests():
    """Clear the process-wide caches and 429 cooldowns that one test could
    otherwise leave for the next: the Wikimedia per-day series cache and
    cooldown (``data.attention_sources``), the Yahoo RSS throttle and
    cooldown (``data.sentiment_sources``), NewsCatalyst's earnings-rows TTL
    cache (``signals.news_catalyst``), the economics-calendar cache
    (``data.fmp_feeds_market``), the stale-quote fallback price cache
    (``pilots.price_provider``), the frozen-quote detector's state, which is
    loaded once from the report under the ``OUTPUT_DIR`` of the test that
    first used it (``data.frozen_quote_detector``), and the alert dedup table
    (``observability.alerts``), plus the shared read-only paper engines
    (``data.paper_account_store``, disposed so no test reuses another's). Each
    of the four before that was shown to change a
    later test's result
    (docs/known_issues/module_global_cache_test_leaks_2026_11.md). Only
    modules already imported are touched, so this adds no import cost to
    tests that never use them."""
    import sys

    def _reset():
        for mod_name, fn_name in (
            ("data.attention_sources", "reset_attention_caches"),
            ("data.sentiment_sources", "reset_yahoo_rss_limiter"),
            ("signals.news_catalyst", "reset_earnings_rows_cache"),
            ("data.sentiment_sources", "reset_sector_heat_cache"),
            ("shared.api_bar_cache", "reset_api_bar_cache"),
            ("pilots.observability", "reset_observability_summary_cache"),
            ("pilots.scoring", "reset_snapshot_cache"),
            ("data.fmp_feeds_market", "reset_econ_calendar_cache"),
            ("pilots.price_provider", "_reset_stale_quote_fallback_cache"),
            ("data.frozen_quote_detector", "reset_for_tests"),
            ("observability.alerts", "reset_dedup_state"),
            ("data.paper_account_store", "reset_shared_readonly_engines"),
        ):
            fn = getattr(sys.modules.get(mod_name), fn_name, None)
            if callable(fn):
                fn()

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _restore_process_global_caches_after_each_test() -> Any:
    """Put the module-global caches in ``tests/_process_global_caches.py`` back
    the way each test found them (control-api daemon, FinBERT pipeline, alert
    dedup, economics-calendar cache, advisory/provider singletons, ...).

    They live for the whole pytest worker, so a test that fills one (a
    ``MagicMock`` daemon, a fake DB engine, a real model) hands it to every later
    test on that worker. Snapshot at setup and restore at teardown, as
    ``_restore_live_settings_fields_after_each_test`` does for ``settings``: a
    wider-scoped fixture's state is kept, only the test's own change is undone.
    Only modules already imported are touched. A new cache is classified by
    ``tests/test_process_global_cache_isolation.py``."""
    from tests._process_global_caches import restore, snapshot

    snap = snapshot()
    yield
    # The background watch-alert dispatcher owns a daemon thread: stop it BEFORE
    # `restore` rebinds its module attribute, or the thread would be orphaned.
    _watch = sys.modules.get("watch_engine")
    if _watch is not None:
        _watch.reset_watch_alert_dispatcher()
    restore(snap)


def _fresh_per_test_dir(tmp_path_factory: Any, label: str) -> Any:
    """Create a fresh, empty, uniquely named directory for ONE test, in O(1).

    Per-test autouse fixtures must use this instead of
    ``tmp_path_factory.mktemp(name)``. ``mktemp`` numbers its directory by
    scanning every entry already in the worker's base temp dir
    (``_pytest.pathlib.make_numbered_dir`` -> ``find_prefixed``), and that dir
    holds one entry per test (``tmp_path``) plus one per ``mktemp`` call, so the
    scan grows with the tests already run: a quadratic per-worker cost. Two
    ``mktemp`` calls per test (runtime-flags store, Robinhood login lock) made
    4000 trivial tests take 65 s instead of 26 s (min of runs, same box;
    sys time 22 s -> 5 s), which an xdist worker running ~4.7k tests of the full
    suite pays on top of its real work. Here the unique name is a uuid and the
    parent is one shared sub-dir, so nothing is ever scanned. The directory is
    still created eagerly, empty, per test and under pytest's base temp dir, so
    it is cleaned up with the session exactly as ``mktemp`` dirs were.
    ``tests/test_conftest_per_test_dir_scan_guard.py`` fails if a per-test
    autouse fixture calls ``mktemp`` again."""
    import uuid

    root = tmp_path_factory.getbasetemp() / "per_test_dirs"
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / f"{label}_{uuid.uuid4().hex}"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture(autouse=True)
def _isolate_runtime_flags_store_in_tests(monkeypatch, tmp_path_factory):
    """Point the runtime-flags store (and its sibling audit log) at a per-test
    temp file for every test.

    ``runtime_flags_writer.write_override`` with no ``path=`` resolves
    ``runtime_flags.store_path()``, which is the machine-global
    ``~/.stockpy_local/output/runtime_flags.json`` that the live daemon reads
    and every worktree shares. It is reachable implicitly from every
    ``/settings/*`` PUT in ``api/pilots_api.py`` (``_apply_live_overrides``),
    so a test that drives one of those endpoints with only the ``.env`` write
    mocked writes the operator's live store. That happened: from 2026-09-07
    ``tests/test_settings_reference.py`` wrote ``SECTOR_HEAT_ENABLED=true`` on
    every suite run, and from 2026-09-27 (when ``ADVISORY_ONLY`` became
    ``live_safe``) ``ADVISORY_ONLY=false`` too, all under the real API's actor
    name — see
    ``docs/known_issues/runtime_flags_store_test_contamination_2026_10.md``.

    ``INVESTYO_RUNTIME_FLAGS_PATH`` is the override both the writer and the
    read path (``runtime_flags.load_store``/``apply_overrides``) honour. A
    test that needs a specific store still sets it (or passes ``path=``)
    itself; its later ``setenv`` wins. ``runtime_flags_writer`` additionally
    refuses the live default store whenever pytest is loaded, as a backstop.
    """
    import runtime_flags as _rf

    store_dir = _fresh_per_test_dir(tmp_path_factory, "runtime_flags")
    monkeypatch.setenv(_rf.PATH_OVERRIDE_ENV_VAR, str(store_dir / _rf.STORE_FILENAME))


_SETTINGS_FIELD_MISSING = object()


@pytest.fixture(autouse=True)
def _restore_live_settings_fields_after_each_test():
    """Put every field of the process-wide ``settings`` singleton back to the
    value it had when this test started.

    The fixture above isolates the runtime-flags store FILE, but applying a
    store (``runtime_flags.apply_overrides``, reached via
    ``OrchestratorDaemon.maybe_refresh_settings`` and the ``/settings/*``
    endpoints) writes the values onto the live singleton, which nothing
    restored. ``tests/test_daemon_runtime.py`` applied ``KELLY_FRACTION=0.6``
    and the next Kelly test on the same xdist worker sized at 1.2x half-Kelly
    (``docs/known_issues/local_ci_red_on_main_test_clock_and_tf_stub_2026_11.md``).
    Per-test ``monkeypatch.setattr(settings, ...)`` stays the way to change a
    setting; this is the backstop for writes that bypass monkeypatch.

    Module/class/session fixtures are set up before this function-scoped one,
    so values they set are part of the snapshot and survive. The restore
    writes ``__dict__`` directly: it puts back already-validated values
    without running validators or on-change hooks.
    """
    from settings import settings as live

    fields = tuple(type(live).model_fields)
    before = {k: live.__dict__.get(k, _SETTINGS_FIELD_MISSING) for k in fields}
    yield
    state = live.__dict__
    for k, v in before.items():
        if state.get(k, _SETTINGS_FIELD_MISSING) is not v:
            if v is _SETTINGS_FIELD_MISSING:
                state.pop(k, None)
            else:
                state[k] = v


@pytest.fixture(autouse=True)
def _restore_urllib_default_opener_after_each_test():
    """Undo any process-wide ``urllib`` opener a test leaves installed.

    ``fredapi.Fred(...)`` calls ``urllib.request.install_opener`` whenever
    ``HTTP_PROXY`` or ``HTTPS_PROXY`` is set (``fredapi/fred.py``), building the
    proxy map as ``{'http': HTTP_PROXY, 'https': HTTPS_PROXY}``. With only ONE of
    the two set -- the usual corporate or sandbox shape, ``HTTPS_PROXY`` only --
    that map holds ``'http': None``, and from then on every plain ``http://``
    ``urlopen`` in the process (e.g. ``shared/daemon_client`` talking to
    ``http://127.0.0.1``) raises ``TypeError`` inside urllib's ``_parse_proxy``.
    ``DataEngine`` builds a real ``Fred`` in many tests, so which LATER test failed
    depended on pytest-xdist scheduling: ``tests/test_pilots_api.py::
    TestAutomationStatus::test_read_token_gates_the_endpoint`` failed
    intermittently and passed alone. Restoring the opener after every test
    confines the damage to the test that caused it.
    """
    import urllib.request as _urlreq

    before = getattr(_urlreq, "_opener", None)
    yield
    if getattr(_urlreq, "_opener", None) is not before:
        _urlreq.install_opener(before)


@pytest.fixture(autouse=True)
def _isolate_robinhood_login_lock_in_tests(monkeypatch, tmp_path_factory):
    """Point data.robinhood_login's cross-process login lock (+ its owner
    sidecar) at a per-test temp dir. Without this, every xdist worker's
    stub-worker login tests would flock the SAME ``OUTPUT_DIR`` lock file
    and refuse each other (``RobinhoodLoginInProgress``), and the suite
    could contend with a live daemon's real lock. The dir comes from
    ``_fresh_per_test_dir`` (a uuid-named dir, no base-temp scan; ``mktemp``
    is quadratic over a long worker); tests that need two processes on one
    lock set ``_lock_dir_override`` themselves."""
    import data.robinhood_login as _rhl

    monkeypatch.setattr(_rhl, "_lock_dir_override", _fresh_per_test_dir(tmp_path_factory, "rh_login_lock"))
    monkeypatch.setattr(_rhl, "_xlock_holder", None)


@pytest.fixture(autouse=True)
def _no_forecast_tracker_due_date_lookup_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable ForecastTracker.update_actuals's due-date-close lookup (the F5
    fix, ``settings.FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED``) for every test.

    That lookup lazily constructs a bare ``data.historical_store.
    HistoricalStore()`` (no explicit ``db_path``) the first time a pending row
    is actualized -- unlike every existing ``tests/test_historical_store.py``
    call site, which always passes its own isolated ``db_path``, this
    construction is IMPLICIT, deep inside ``update_actuals``, and reachable
    from dozens of pre-existing tests (``tests/test_forecast_tracker.py``,
    ``tests/test_forecasting_engine.py``, ``tests/test_forecast_skill_uplift.py``,
    ...) that construct a ``ForecastTracker`` with their own isolated sqlite
    file and have no reason to expect a SECOND, unrelated store to be reached
    from inside it. Left unguarded, the default bare-``HistoricalStore()``
    resolution would (a) read/write the operator's real shared
    ``~/.stockpy_local/quant_platform.db`` bars table, and (b) attempt a live
    market-data fetch for whatever symbol the test happens to use (e.g.
    "AAPL") whenever the DB doesn't already have data for the test's
    synthetic date -- silently reintroducing a network dependency into what
    should be a pure-sqlite unit test, and risking a real close price
    overwriting a test's hardcoded expected actualization value. Same risk
    class and same fixture shape as ``_isolate_validation_runs_db_in_tests``
    et al. above, gating a *setting* rather than a DB-URL resolver since the
    lookup itself (not just its default DB path) is what needs disabling. A
    test that wants to exercise the real lookup re-enables it explicitly via
    ``monkeypatch.setattr(settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", True)``.
    """
    from settings import settings as _settings

    monkeypatch.setattr(_settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", False, raising=False)


@pytest.fixture(autouse=True)
def _isolate_trends_store_db_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the default Google Trends store DB resolver at an in-memory db
    for every test, unless the test passes its own explicit ``db_url`` to
    ``TrendsStore``.

    Same risk class as ``_isolate_validation_runs_db_in_tests`` /
    ``_isolate_execution_audit_db_in_tests`` / ``_isolate_broker_fills_db_in_tests``
    above: ``TrendsStore()`` is constructed with no explicit ``db_url`` from
    widely-called production functions far outside any single test file's
    control -- ``desktop/daemon_runtime.py``'s ``maybe_refresh_google_trends``
    and ``pipeline/production_steps.py``'s Google Trends ASVI wiring both
    resolve straight to the real, shared ``~/.stockpy_local/quant_platform.db``
    via ``resolve_database_url()`` when unpatched. Left unguarded, any test
    exercising either path would mutate the operator's real production
    database schema (write-mode construction calls ``Base.metadata.
    create_all``) and seed it with fake ``raw_trends_downloads``/
    ``stitched_google_trends`` rows -- a session-wide autouse fixture here
    (rather than per-file opt-in) is required for the same reason as its
    three siblings above: there is no single choke point to edit instead.

    This fixture previously lived in ``tests/conftest.py`` as a bare
    ``mock.patch`` context manager; moved here (and rewritten to match the
    ``monkeypatch.setattr`` + lazy-import style of its three siblings above)
    because ``tests/conftest.py``'s own docstring is explicit that it is
    "deliberately small and opt-in (no test-suite-wide autouse fixtures
    here)" -- this class of "protect a widely-reachable shared production
    DB from every test in the suite" fixture belongs at the root level
    alongside the validation-runs/execution-audit/broker-fills siblings, not
    in the file that documents avoiding exactly this pattern.

    Lazy import (mirrors the three siblings above) so a broken
    ``data/trends_store.py`` import surfaces as a test failure for whichever
    test actually touches it, not a collection-time failure for the entire
    suite.
    """
    import data.trends_store as _trends_store_mod

    monkeypatch.setattr(_trends_store_mod, "resolve_database_url", lambda: "sqlite:///:memory:")


@pytest.fixture(autouse=True)
def _isolate_forecast_tracker_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the default ``ForecastTracker`` DB resolver at a per-test
    temp-file db for every test, unless the test passes its own explicit
    ``db_path`` to ``ForecastTracker``.

    Same risk class as ``_isolate_validation_runs_db_in_tests`` /
    ``_isolate_execution_audit_db_in_tests`` / ``_isolate_broker_fills_db_in_tests``
    / ``_isolate_trends_store_db_in_tests`` above, newly introduced by the
    2026-09 fix that decouples forecast-coverage recording from
    ``settings.FORECAST_SKILL_WEIGHTING_ENABLED``: ``main_orchestrator.py::
    EngineContext.build``, ``engine/advisory.py::_build_forecasting_engine``,
    and ``pipeline/production_steps.py::ForecastingStep.run`` now ALWAYS
    construct a bare, write-mode ``ForecastTracker()`` (previously only when
    that flag -- default ``False`` and forced to its coded default in every
    test via this file's boolean-settings reset above -- was on, meaning
    these three production call sites were never actually reached by the
    real ``ForecastTracker`` class during a test run before this fix).
    Dozens of pre-existing test files exercise these three functions (or
    ``run_pipeline``/``evaluate``, which call them) with no ``ForecastTracker``
    of their own; left unguarded, running this suite would now mutate the
    operator's real, shared ``~/.stockpy_local/quant_platform.db`` schema
    (write-mode construction calls ``_ensure_table()``) and seed it with fake
    ``forecast_errors`` rows whenever a test's forecasting path actually
    generates a forecast for a real/mocked history.

    A per-test TEMP FILE, not ``sqlite:///:memory:`` -- unlike its four
    siblings above (each a SQLAlchemy-engine-backed store, where SQLAlchemy
    transparently pools a single persistent connection for a ``:memory:``
    URL), ``ForecastTracker`` talks to sqlite directly via two independent
    raw ``sqlite3.connect()`` calls: a throwaway one in ``_ensure_table()``
    (closed immediately after creating the schema) and a separate one
    lazily cached in ``_get_conn()`` for all later reads/writes. A bare
    ``:memory:`` database is private to the single connection that created
    it and vanishes the instant that connection closes, so the schema
    ``_ensure_table()`` creates would already be gone by the time
    ``_get_conn()`` opens its own, brand-new, empty ``:memory:`` database --
    every subsequent read/write would dead-letter with "no such table:
    forecast_errors" (confirmed by writing exactly this fixture with
    ``:memory:`` first and watching a real ``record_forecasts()`` call
    silently fail that way). A real temp file is shared correctly across
    both connections, exactly like the production case this is standing in
    for.

    ``ForecastTracker.__init__`` resolves its default ``db_path`` via a
    MODULE-TOP-LEVEL ``from db_config import resolve_database_url`` binding
    (``forecasting.forecast_tracker.resolve_database_url``) rather than the
    deferred-inside-``__init__`` pattern some sibling stores use -- patching
    that local binding, instead of ``db_config.resolve_database_url`` itself,
    keeps this fixture's blast radius scoped to ``ForecastTracker`` alone
    rather than also silently redirecting every OTHER deferred consumer of
    ``db_config.resolve_database_url`` (``data/historical_store.py``,
    ``investyo_mcp_server.py``, ``scripts/preflight_check.py``) suite-wide.

    Lazy import (mirrors the four siblings above) so a broken
    ``forecasting/forecast_tracker.py`` import surfaces as a test failure for
    whichever test actually touches it, not a collection-time failure for the
    entire suite.
    """
    import forecasting.forecast_tracker as _forecast_tracker_mod

    fake_db = str(tmp_path / "isolated_forecast_tracker.db")
    monkeypatch.setattr(_forecast_tracker_mod, "resolve_database_url", lambda: f"sqlite:///{fake_db}")


@pytest.fixture(autouse=True)
def _isolate_symbol_view_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the default ``SymbolViewStore`` DB resolver at a per-test
    temp-file db for every test, unless the test passes its own explicit
    ``db_url`` to ``SymbolViewStore``.

    Same risk class as ``_isolate_validation_runs_db_in_tests`` /
    ``_isolate_execution_audit_db_in_tests`` / ``_isolate_broker_fills_db_in_tests``
    / ``_isolate_trends_store_db_in_tests`` / ``_isolate_forecast_tracker_db_in_tests``
    above: ``api/data_api.py::explain_ticker`` and
    ``api/pilots_api.py::get_symbol_detail`` both construct
    ``data.symbol_view_store.SymbolViewStore()`` with no explicit ``db_url``
    on every real request (a best-effort view-tracking side effect of an
    otherwise read-only endpoint) -- an IMPLICIT write reachable from
    dozens of pre-existing tests that exercise either endpoint via
    ``TestClient`` (``tests/test_data_api.py``, ``tests/test_pilots_api.py``,
    ``tests/test_m3_explain_adversarial_stress.py``) with no store of their
    own. Left unguarded, running this suite would silently write real
    ``symbol_views`` rows into the operator's shared
    ``~/.stockpy_local/quant_platform.db`` on every test run that touches
    either endpoint -- the exact same class of live-DB test contamination
    incident already documented for ``paper_positions``/``trades`` in
    ``docs/known_issues/pr872_live_db_test_contamination_2026.md``.

    A per-test TEMP FILE, not ``sqlite:///:memory:`` like most siblings
    above -- ``SymbolViewStore(readonly=True)`` opens a SECOND, independent
    SQLAlchemy engine (via ``create_readonly_db_engine``) against the same
    resolved URL, distinct from the write-mode engine
    ``create_db_engine``/``Base.metadata.create_all`` set up. Two separate
    engine objects each get their own private, empty ``:memory:`` database
    (SQLAlchemy's single-connection-pool trick that makes ``:memory:`` work
    for the other siblings only holds WITHIN one engine, not across two), so
    a readonly store would never see rows a write-mode store on the "same"
    URL had already committed -- exactly the failure mode
    ``_isolate_forecast_tracker_db_in_tests`` above documents in more detail
    for its own, differently-caused, version of this same two-connections
    problem. ``tests/test_symbol_view_store.py`` relies on this cross-engine
    visibility directly (``test_symbol_view_store_readonly_enforcement``
    writes via one store and reads via a second, ``readonly=True`` one).

    This fixture previously lived in ``tests/conftest.py`` as a bare
    ``mock.patch`` context manager, requested opt-in by only
    ``tests/test_symbol_view_store.py`` itself; moved here (and rewritten to
    match the ``monkeypatch.setattr`` + lazy-import style of its siblings
    above) for the same reason ``_isolate_trends_store_db_in_tests`` was:
    ``tests/conftest.py``'s own docstring is explicit that it is
    "deliberately small and opt-in (no test-suite-wide autouse fixtures
    here)" -- this class of "protect a widely-reachable shared production DB
    from every test in the suite" fixture belongs at the root level, not in
    the file that documents avoiding exactly this pattern.

    Lazy import (mirrors the siblings above) so a broken
    ``data/symbol_view_store.py`` import surfaces as a test failure for
    whichever test actually touches it, not a collection-time failure for
    the entire suite.
    """
    import data.symbol_view_store as _svs

    fake_db = str(tmp_path / "isolated_symbol_views.db")
    monkeypatch.setattr(_svs, "resolve_database_url", lambda: f"sqlite:///{fake_db}")


@pytest.fixture(autouse=True)
def _isolate_symbol_rating_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect every bare ``SymbolRatingStore()`` (no explicit ``db_url``) to a
    private per-test temp file instead of the operator's real
    ``~/.stockpy_local/quant_platform.db``.

    Same risk class as ``_isolate_symbol_view_db_in_tests`` above, but worse:
    ``settings.SYMBOL_RATING_ENABLED`` defaults to **True**, and the store is
    written from ``pipeline/production_steps.py`` (and, until shrink step 5.5
    archived it, ``pipeline/steps.py``), so any test that drives
    ``StrategyEvalStep`` reaches it without naming it. Before this fixture,
    ``tests/test_run_once.py`` (now in ``legacy/tests/``),
    ``tests/test_pipeline_smoke.py`` and ``tests/test_progress_emission.py``
    wrote ~26.5k fixture rows (constant score 55.0 or 1.0) into the live
    ``symbol_rating_events`` table, which reset real BAD streaks and delayed
    auto-drops. See ``docs/known_issues/symbol_rating_burst_rows_test_leakage.md``.

    A per-test temp FILE, not ``:memory:``: a write-mode store and a later
    ``readonly=True`` store in the same test must see each other's rows. The
    schema is created up front so a readonly store opened before any write does
    not fail on a missing file. A test passing an explicit ``db_url`` is
    unaffected.
    """
    import rating.symbol_rating_store as _srs

    isolated_url = f"sqlite:///{tmp_path / 'isolated_symbol_rating.db'}"
    monkeypatch.setattr(_srs, "resolve_database_url", lambda: isolated_url)


@pytest.fixture(autouse=True)
def _isolate_fundamentals_disk_cache_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Give every test its own on-disk fundamentals cache directory.

    ``CompositeProvider.get_fundamentals`` writes positive payloads to
    ``LOCAL_DATA_ROOT/cache/fundamentals`` so they survive a daemon restart
    (review 2026-11-23). ``LOCAL_DATA_ROOT`` is one temp dir for the whole
    session, so without this a payload one test fetched would answer another
    test's "fresh" fetch, which the old in-process cache (one per provider
    instance) never did.
    """
    import data.market_data as _md

    monkeypatch.setattr(_md, "_fund_disk_dir", lambda: tmp_path / "fundamentals_disk_cache")


@pytest.fixture(autouse=True)
def _isolate_historical_store_process_caches_in_tests() -> None:
    """``HistoricalStore`` ensures each DB's schema once per process and
    shares one engine per DB URL (review 2026-11-23). Tests reuse paths (a
    test edits a DB and reopens it expecting the schema step to run), so start
    every test with both memos empty, as a fresh process would."""
    import data.historical_store as _hs

    _hs.reset_schema_ensure_cache()


@pytest.fixture(autouse=True)
def _isolate_cap_audit_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect every bare ``CapAuditStore()`` (no explicit ``db_url``) to a
    private per-test temp file instead of the operator's real
    ``quant_platform.db`` under ``settings.LOCAL_DATA_ROOT``.

    Same risk class as ``_isolate_symbol_rating_db_in_tests`` above:
    ``settings.SIZING_CAP_AUDIT_ENABLED`` defaults to True, ``StrategyEvalStep``
    writes ``sizing_cap_events`` rows on every real-data cycle, and
    ``StrategyEngine.cap_audit_store`` builds a bare write-mode store too.
    Before this fixture every test that drove ``StrategyEvalStep`` wrote
    fixture rows into the shared DB. The synthetic-data gate now stops a Mock
    cycle from writing them; this fixture covers real-engine tests and
    opted-in Mock tests. A per-test temp FILE, for the reason the
    symbol-rating fixture gives. A test passing an explicit ``db_url`` is
    unaffected.
    """
    import sizing.cap_audit_store as _cas

    isolated_url = f"sqlite:///{tmp_path / 'isolated_cap_audit.db'}"
    monkeypatch.setattr(_cas, "resolve_database_url", lambda: isolated_url)


@pytest.fixture(autouse=True)
def _isolate_signal_score_panel_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect every bare ``SignalScorePanelStore()`` (no explicit ``db_url``)
    to a private per-test temp file instead of the operator's real
    ``quant_platform.db``.

    ``StrategyEvalStep`` writes the ``signal_module_scores_daily`` panel on
    every real-data vectorized cycle (dynamic signal weights,
    ``data/signal_score_panel_store.py``), and ``signals/dynamic_weights.py``
    reads it -- the same risk class as ``_isolate_cap_audit_db_in_tests``. A
    test passing an explicit ``db_url`` is unaffected.
    """
    import data.signal_score_panel_store as _ssp

    isolated_url = f"sqlite:///{tmp_path / 'isolated_signal_score_panel.db'}"
    monkeypatch.setattr(_ssp, "resolve_database_url", lambda: isolated_url)


@pytest.fixture(autouse=True)
def _isolate_entry_decision_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect every bare ``EntryDecisionStore()`` (no explicit ``db_url``) to
    a private per-test temp file instead of the operator's real
    ``quant_platform.db``. The daemon's cycle writes the ``entry_decisions``
    log (``data/entry_decision_store.py``) and the fill job reads it, so an
    unredirected test would append fake decisions to the real table. A test
    passing its own ``db_url`` (or pointing ``settings.DATABASE_URL`` at its
    own temp DB) still wins.
    """
    import data.entry_decision_store as _eds

    isolated_url = f"sqlite:///{tmp_path / 'isolated_entry_decisions.db'}"
    monkeypatch.setattr(_eds, "resolve_database_url", _redirect_default_db_url(_eds, isolated_url))


@pytest.fixture(autouse=True)
def _isolate_advice_call_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The same redirect for a bare ``AdviceCallStore()``: every full cycle writes
    the ``advice_calls`` log (``pipeline/advice_log_step.py``), and a test's fake
    calls must never be scored beside real ones."""
    import data.advice_call_store as _acs

    isolated_url = f"sqlite:///{tmp_path / 'isolated_advice_calls.db'}"
    monkeypatch.setattr(_acs, "resolve_database_url", _redirect_default_db_url(_acs, isolated_url))


@pytest.fixture(autouse=True)
def _isolate_rule_shadow_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect every bare ``RuleShadowStore()`` (no explicit ``db_url``) to a
    private per-test temp file instead of the operator's real
    ``quant_platform.db``. The daemon's ``RuleShadowStep`` writes the
    ``rule_shadow_legs`` ledger (``data/rule_shadow_store.py``) and the
    universe builder reads it, so an unredirected test would open fake legs
    in the real table. A test passing its own ``db_url`` (or pointing
    ``settings.DATABASE_URL`` at its own temp DB) still wins.
    """
    import data.rule_shadow_store as _rss

    isolated_url = f"sqlite:///{tmp_path / 'isolated_rule_shadow.db'}"
    monkeypatch.setattr(_rss, "resolve_database_url", _redirect_default_db_url(_rss, isolated_url))


@pytest.fixture(autouse=True)
def _isolate_rule_study_promotion_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect every bare ``RuleStudyPromotionStore()`` (no explicit ``db_url``)
    to a private per-test temp file instead of the operator's real
    ``quant_platform.db``. ``scripts/rule_study_promotion.py`` and the daily
    evidence timer write the ``rule_study_promotions`` audit table
    (``data/rule_study_promotion_store.py``); an unredirected test would put
    fake promotions in it (and a fake ``applied`` row blocks the study's real
    promotion for good). A test passing its own ``db_url`` still wins.
    """
    import data.rule_study_promotion_store as _rsp

    isolated_url = f"sqlite:///{tmp_path / 'isolated_rule_study_promotion.db'}"
    monkeypatch.setattr(_rsp, "resolve_database_url", _redirect_default_db_url(_rsp, isolated_url))


@pytest.fixture(autouse=True)
def _isolate_pit_feature_store_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the default ``PITFeatureStore()`` cache directory at a per-test
    temp dir instead of ``settings.LOCAL_DATA_ROOT / "ml_feature_cache"``.

    ``settings.PIT_CAPTURE_ENABLED`` defaults to True, and ``StrategyEvalStep``
    writes ``features_<YYYYMMDD>.parquet`` there (one file per day, so a test
    overwrote the operator's real snapshot for today). ``ml.training_data``
    reads the same default directory. Tests that seed their own cache keep
    patching ``ml.data.store._CACHE_DIR`` or pass ``cache_dir=`` (both still
    win: a test's own monkeypatch runs after this one).
    """
    import ml.data.store as _pit_store

    monkeypatch.setattr(_pit_store, "_CACHE_DIR", tmp_path / "isolated_pit_feature_cache")


@pytest.fixture(autouse=True)
def _isolate_sneqr_companyfacts_cache_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the live SNEQR EDGAR companyfacts cache
    (``data/sneqr_live_quality_facts.py``, default
    ``settings.LOCAL_DATA_ROOT / "edgar_companyfacts_cache"``) at a per-test
    temp dir. ``ProcessingEngine.calculate_fundamental_metrics`` reaches it
    whenever a test turns ``SNEQR_LIVE_QUALITY_FACTS_ENABLED`` on; without
    this a test could read a stale real entry (or a previous test's fake one)
    instead of its own mocked EDGAR facts, or write fixture facts into the
    operator's cache. A test that sets its own override still wins (its
    monkeypatch runs after this one).
    """
    import data.sneqr_live_quality_facts as _sneqr_live

    monkeypatch.setattr(_sneqr_live, "_cache_dir_override", tmp_path / "isolated_sneqr_companyfacts_cache")


@pytest.fixture(autouse=True)
def _isolate_edgar_disk_cache_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the shared on-disk EDGAR state (``data/edgar_disk_cache.py``: the
    ticker->CIK map, per-CIK submissions, the weekly backfill's per-ticker
    state; default ``settings.LOCAL_DATA_ROOT / "edgar_cache"``) at a per-test
    temp dir. Without it a test could read the operator's real CIK map or
    submissions instead of its own mocked EDGAR responses, or write fixture
    filings into them. A test that sets its own override still wins (its
    monkeypatch runs after this one).
    """
    import data.edgar_disk_cache as _edgar_disk_cache

    monkeypatch.setattr(_edgar_disk_cache, "_cache_root_override", tmp_path / "isolated_edgar_cache")


def _redirect_default_db_url(module, isolated_url: str):
    """A ``resolve_database_url`` replacement for ``module`` that returns
    ``isolated_url`` only while the configured URL is still the real default.
    A test that points ``settings.DATABASE_URL`` at its own temp DB (the
    pattern tests/test_pilots_api.py's RLHF tests use) keeps getting that DB.
    """
    real = module.resolve_database_url
    default_url = real()

    def _resolve() -> str:
        current = real()
        return isolated_url if current == default_url else current

    return _resolve


@pytest.fixture(autouse=True)
def _isolate_rlhf_store_and_sync_report_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect two more implicit-default writers found by diffing
    ``LOCAL_DATA_ROOT`` around a full offline run (2026-11-15): every run added
    one ``rlhf_calibration_proposals`` row to the real ``quant_platform.db``
    (a bare ``RlhfCalibrationStore()`` resolves the shared DB) and rewrote the
    real ``robinhood_cache/sync_report.json`` (``data.portfolio_sync._CACHE_PATH``
    is built from ``LOCAL_DATA_ROOT`` at import time). Tests that pass their own
    ``db_url``/``path`` or patch ``_CACHE_PATH`` themselves still win.
    """
    import data.portfolio_sync as _ps
    import rlhf_calibration_store as _rlhf

    rlhf_url = f"sqlite:///{tmp_path / 'isolated_rlhf.db'}"
    monkeypatch.setattr(_rlhf, "resolve_database_url", _redirect_default_db_url(_rlhf, rlhf_url))
    monkeypatch.setattr(_ps, "_CACHE_PATH", tmp_path / "isolated_sync_report.json")


@pytest.fixture(autouse=True)
def _isolate_analyst_revision_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect every bare ``AnalystRevisionStore()`` (no explicit ``db_url``)
    to a private per-test temp file instead of the operator's real
    ``quant_platform.db``. ``data/analyst_revisions.py``'s snapshot CLI writes
    the default store, so a test that drives it without naming a DB would
    otherwise append fixture rows the revision report later reads as real
    analyst history. A test passing its own ``db_url`` (or pointing
    ``settings.DATABASE_URL`` at its own temp DB) still wins.
    """
    import data.analyst_revisions as _ar

    isolated_url = f"sqlite:///{tmp_path / 'isolated_analyst_revisions.db'}"
    monkeypatch.setattr(_ar, "resolve_database_url", _redirect_default_db_url(_ar, isolated_url))


@pytest.fixture(autouse=True)
def _isolate_fmp_usage_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the FMP byte ledger, its anchors and the job-lock directory
    (``data/fmp_usage.py``, default ``LOCAL_DATA_ROOT/fmp_usage``) at a
    per-test dir, and clear its in-process state. The meter is off in the
    features-off baseline; a test that turns it on writes here, never into the
    operator's real ledger (which the daemon's admission reads)."""
    import data.fmp_usage as _fu

    monkeypatch.setattr(_fu, "_root_override", tmp_path / "isolated_fmp_usage")
    _fu.reset_state()


@pytest.fixture(autouse=True)
def _isolate_fmp_news_store_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the persisted FMP news store (``data/fmp_news_store.py``, default
    ``LOCAL_DATA_ROOT/fmp_news/news.db``) at a per-test dir. Both news
    consumers (the news catalyst signal and ``FMPNewsSource``) write it on
    every fetch, so without this a test's fake articles and coverage would
    reach the operator's real store -- and one test's stored coverage would
    make the next test's fetch "warm" (no request)."""
    import data.fmp_news_store as _fns

    monkeypatch.setattr(_fns, "_root_override", tmp_path / "isolated_fmp_news")


@pytest.fixture(scope="session", autouse=True)
def _session_baseline_store_isolation(tmp_path_factory) -> Any:
    """Session-wide baseline for the redirects the LOCAL_DATA_ROOT env var
    above does NOT already give: the cap-audit, RLHF and analyst-revision
    stores' database URL
    (an explicit DATABASE_URL in .env bypasses the temp root) and the
    runtime-flags store (hardcoded under ``~/.stockpy_local``).

    The per-store fixtures are set up per TEST, and pytest builds
    wider-scoped fixtures first. So a module- or class-scoped fixture that
    runs a pipeline cycle (``tests/test_orchestrator_e2e.py``'s
    ``orchestrator_run``, which opts back into synthetic-cycle writes) ran
    BEFORE any of them and wrote one ``sizing_cap_events`` row into the
    operator's real ``quant_platform.db`` on every test run (measured
    2026-11-15: run that one file, diff ``LOCAL_DATA_ROOT``). A session
    fixture is set up before any module fixture, so this baseline covers them;
    the per-test fixtures still layer a private copy per test on top of it.
    Path-only stores (PIT feature cache, sync report, rate-limiter state
    files) derive from ``settings.LOCAL_DATA_ROOT`` and need nothing here.
    """
    import data.analyst_revisions as _ar
    import desktop.run_history_store as _rhs
    import execution.live_trade_proposals_store as _ltp
    import rlhf_calibration_store as _rlhf
    import runtime_flags as _rf
    import sizing.cap_audit_store as _cas
    import data.signal_score_panel_store as _ssp
    import data.rule_shadow_store as _rss
    import data.entry_decision_store as _eds
    import data.advice_call_store as _acs

    base = tmp_path_factory.mktemp("session_store_isolation")
    mp = pytest.MonkeyPatch()
    panel_url = f"sqlite:///{base / 'session_signal_score_panel.db'}"
    mp.setattr(_ssp, "resolve_database_url", lambda: panel_url)
    cap_url = f"sqlite:///{base / 'session_cap_audit.db'}"
    rlhf_url = f"sqlite:///{base / 'session_rlhf.db'}"
    analyst_url = f"sqlite:///{base / 'session_analyst_revisions.db'}"
    mp.setattr(_cas, "resolve_database_url", lambda: cap_url)
    mp.setattr(_rlhf, "resolve_database_url", _redirect_default_db_url(_rlhf, rlhf_url))
    mp.setattr(_ar, "resolve_database_url", _redirect_default_db_url(_ar, analyst_url))
    # OrchestratorDaemon.start() builds both stores (run rows: marks leftover
    # RUNNING rows interrupted; proposals: create_all).
    mp.setattr(_rhs, "resolve_database_url", _redirect_default_db_url(
        _rhs, f"sqlite:///{base / 'session_pipeline_runs.db'}"))
    mp.setattr(_ltp, "resolve_database_url", _redirect_default_db_url(
        _ltp, f"sqlite:///{base / 'session_live_trade_proposals.db'}"))
    # Cycle-written ledgers: RuleShadowStep's rule_shadow_legs and the
    # entry-decision log (a module-scoped cycle fixture runs before the
    # per-test redirects).
    mp.setattr(_rss, "resolve_database_url", _redirect_default_db_url(
        _rss, f"sqlite:///{base / 'session_rule_shadow.db'}"))
    mp.setattr(_eds, "resolve_database_url", _redirect_default_db_url(
        _eds, f"sqlite:///{base / 'session_entry_decisions.db'}"))
    mp.setattr(_acs, "resolve_database_url", _redirect_default_db_url(
        _acs, f"sqlite:///{base / 'session_advice_calls.db'}"))
    import data.rule_study_promotion_store as _rsp
    mp.setattr(_rsp, "resolve_database_url", _redirect_default_db_url(
        _rsp, f"sqlite:///{base / 'session_rule_study_promotion.db'}"))
    mp.setenv(_rf.PATH_OVERRIDE_ENV_VAR, str(base / _rf.STORE_FILENAME))
    # The separate paper-lab ledger (OrchestratorDaemon.start() seeds it).
    import execution.paper_lab_ledger as _pll
    _session_lab_url = f"sqlite:///{base / 'session_paper_lab.db'}"
    mp.setattr(_pll, "resolve_paper_lab_database_url", lambda: (_session_lab_url, None))
    # The options recorder's own database (OptionsShadowStep writes it).
    import data.options_snapshot_store as _oss
    _session_options_url = f"sqlite:///{base / 'session_options_snapshots.db'}"
    mp.setattr(_oss, "resolve_options_snapshot_database_url", lambda: (_session_options_url, None))
    # The separate paper-sleeves ledger (OrchestratorDaemon.start() seeds it too).
    import execution.paper_sleeves_ledger as _psl
    _session_sleeves_url = f"sqlite:///{base / 'session_paper_sleeves.db'}"
    mp.setattr(_psl, "resolve_paper_sleeves_database_url", lambda: (_session_sleeves_url, None))
    # The agent-test ledger (OrchestratorDaemon.start() seeds it too).
    import execution.paper_agent_ledger as _pal
    _session_agent_url = f"sqlite:///{base / 'session_paper_agent.db'}"
    mp.setattr(_pal, "resolve_paper_agent_database_url", lambda: (_session_agent_url, None))
    # The paper-sleeves switch date ships set (2026-12-07). Most of the suite
    # pins sleeve orders on the main account, and a clock past that date would
    # route them to the sleeves ledger (and write the sticky switch marker), so
    # the baseline is "not switched". Session-scoped, so module/session
    # fixtures that run a cycle see it too; a test of the switch sets the date
    # itself. The shipped default is pinned by tests/test_paper_sleeves_ledger.py.
    from settings import settings as _settings_for_switch
    mp.setattr(_settings_for_switch, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)
    # The FMP byte ledger (a module-scoped fixture that drives _fmp_get runs
    # before the per-test redirect).
    import data.fmp_usage as _fu
    mp.setattr(_fu, "_root_override", base / "session_fmp_usage")
    # The FMP daily-bar store (data/eod_bar_store.py): its DB and lock folder.
    import data.eod_bar_store as _ebs
    _session_eod_url = f"sqlite:///{base / 'session_fmp_eod_bars.db'}"
    mp.setattr(_ebs, "_resolve_store_url", lambda: (_session_eod_url, None))
    # The FMP news store (a module-scoped cycle fixture runs the news catalyst
    # before the per-test redirect).
    import data.fmp_news_store as _fns
    mp.setattr(_fns, "_root_override", base / "session_fmp_news")
    try:
        yield
    finally:
        mp.undo()


# Set to "1" ONLY in the dedicated child process that
# tests/test_rag_index.py::test_real_faiss_in_subprocess spawns to run the
# real-faiss tests. See _block_real_faiss_in_pytest_process below.
REAL_FAISS_SUBPROCESS_ENV = "STOCKPY_REAL_FAISS_SUBPROCESS"


@pytest.fixture(autouse=True)
def _block_real_faiss_in_pytest_process() -> Any:
    """Never let real ``faiss`` load into a pytest worker process.

    faiss wheels bundle their own libomp.dylib. Once that copy is loaded, a
    later real lightgbm train in the SAME process segfaults (macOS arm64,
    three independent libomp copies -- see
    docs/known_issues/lightgbm_faiss_libomp_collision_segfault.md, Round 3).
    Under ``pytest -n auto`` that only happened when xdist put a real-faiss
    test and a lightgbm test on the same worker, so it surfaced as a random
    "node down" whenever test distribution shifted.

    The real-faiss tests now run in their own fresh subprocess (see
    tests/test_rag_index.py). Here every other test sees ``faiss`` as
    not installed (a ``None`` entry in ``sys.modules`` makes ``import faiss``
    raise ImportError), so no test can load faiss in-process, directly or
    through production code such as ``data.rag_index``. The one exception
    is that child process, which sets ``REAL_FAISS_SUBPROCESS_ENV=1`` and
    runs nothing but the real-faiss tests.

    If faiss is somehow already loaded (for example a module-level
    ``import faiss`` during collection), fail loudly rather than hide it:
    the dylib is already in the process and the crash risk is back.
    """
    if os.environ.get(REAL_FAISS_SUBPROCESS_ENV) == "1":
        yield
        return
    if sys.modules.get("faiss") is not None:
        pytest.fail(
            "real faiss is loaded in this pytest worker process; it must only "
            "load in the isolated subprocess (tests/test_rag_index.py). See "
            "docs/known_issues/lightgbm_faiss_libomp_collision_segfault.md."
        )
    # Set and cleared by hand, not via the ``monkeypatch`` fixture: requesting
    # monkeypatch here would instantiate it before the other autouse fixtures
    # below, which changes teardown order and breaks fixtures that expect a
    # test's own monkeypatch to be undone after they tear down.
    sys.modules["faiss"] = None
    yield
    if "faiss" in sys.modules and sys.modules["faiss"] is None:
        del sys.modules["faiss"]


@pytest.fixture(autouse=True)
def _clean_meta_registry_between_tests() -> Any:
    """Reset global_meta_registry state so tests that register temporary
    MetaLabelers do not leak gating decisions into subsequent test files."""
    try:
        import ml.meta_labeling as _ml_meta
        _ml_meta.global_meta_registry._labelers.clear()
        yield
        _ml_meta.global_meta_registry._labelers.clear()
    except Exception:
        yield


@pytest.fixture(autouse=True)
def _clean_settings_between_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset mutable settings attributes between tests so tests that mutate
    settings (e.g. weights, disabled modules) don't leak state.

    Dead-letter-per-key (CONSTRAINT #6, matching runtime_flags.py's own
    convention): each key is reset independently so one bad/renamed field
    name can never silently abort the reset of every key listed after it.
    A prior version reset all keys in a single try/except around the whole
    loop with "KILL_SWITCH_ACTIVE" first in the tuple -- that name was never
    a real Settings field (the kill switch is file-based state owned by
    execution/kill_switch.py, not a Settings field) and its getattr()
    silently raised AttributeError every single test, caught by the outer
    except and aborting before ever resetting
    VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED, META_LABELING_ENABLED,
    or META_LABEL_MIN_CONFIDENCE for the entire session. Dropped the bogus
    key rather than trying to resolve it to a real field, since no such
    field exists.

    An even later version hand-maintained a 7-key tuple of settings deemed
    worth resetting; it missed VALIDATION_HARNESS_OOS_GATE_ENABLED, which a
    real operator .env on the machine this was found on sets to True,
    silently breaking every test asserting that flag's documented
    default-off behavior. Every boolean field is now reset unconditionally
    (via the module-level `_BOOL_FIELD_NAMES`, computed once) rather than
    hand-picking which ones matter -- this closes the whole bug class
    instead of the one instance that happened to get caught. The three
    dict/list-typed fields below are not boolean and stay explicit; so does
    META_LABEL_MIN_CONFIDENCE (float).

    Sourced via ``_field_default`` (the raw pydantic field default), NOT
    ``Settings(_env_file=None)`` -- the latter still reads real ``os.environ``,
    which collecting certain OTHER test files (anything importing
    main.py/main_orchestrator.py/a standalone ``api/*.py`` service) mutates
    via their own ``load_dotenv()`` call, silently reintroducing the exact
    pollution this fixture exists to strip. See ``_field_default``'s
    docstring above for the empirical proof.

    ``_SECRET_STR_FIELD_NAMES`` (module-level, computed once alongside
    ``_BOOL_FIELD_NAMES`` above) extends this same per-test reset to every
    string-typed ``env_io.SECRET_KEYS`` field that is a real ``Settings``
    field -- this operator's real ``.env`` sets real command tokens / API
    keys / paths that a test may assume are unset (the coded default, empty
    string) just as reliably as it sets stray booleans on. See that
    module-level block's own comment for the full reasoning and the two
    deliberate exclusions (legacy/removed ``SECRET_KEYS`` entries with no
    matching field; non-string-typed fields)."""
    try:
        import copy
        from settings import Settings, settings
    except Exception:
        return
    for k in _BOOL_FIELD_NAMES + _SECRET_STR_FIELD_NAMES + (
        "SIGNAL_WEIGHTS",
        "DISABLED_SIGNAL_MODULES",
        "REGIME_SIGNAL_WEIGHTS",
        "META_LABEL_MIN_CONFIDENCE",
    ):
        try:
            val = _field_default(Settings, k)
            if isinstance(val, (dict, list, set)):
                val = copy.deepcopy(val)
            monkeypatch.setattr(settings, k, val, raising=False)
        except Exception:
            continue


@pytest.fixture(autouse=True)
def _clean_signal_registry_between_tests() -> Any:
    """Reset global_registry._modules so dynamically registered mock/synthesized
    signal modules (e.g. from research copilot tests) do not leak into other tests."""
    standard_names = {
        "macro_regime", "graham_value", "dividend_quality", "macd_momentum",
        "aroon_trend", "forecast_alignment", "relative_strength", "rsi_extremes",
        "sortino_drawdown", "edge_garch", "timeseries_momentum", "cross_sectional_momentum",
        "rsi2_mean_reversion", "multifactor", "regime_multiplier", "lgbm_ranker",
        "news_catalyst", "sector_quality_rank",
    }
    try:
        import signals  # noqa: F401 -- ensures all 18 standard modules are registered
        from signals.registry import global_registry
        for k in list(global_registry._modules.keys()):
            if k not in standard_names:
                global_registry.unregister(k)
    except Exception:
        pass

    yield

    try:
        from signals.registry import global_registry
        for k in list(global_registry._modules.keys()):
            if k not in standard_names:
                global_registry.unregister(k)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_paper_and_transactions_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point PaperAccountStore's and TransactionsStore's default DB
    resolver at a private, per-test temp-file db for every test, unless the
    test passes its own explicit ``db_url``.

    Incident (2026-08, PR 872 remediation): both ``data.paper_account_store``
    and ``transactions_store`` resolve ``db_url or resolve_database_url()``
    in ``__init__`` when no explicit URL is given -- and PR 872 added a new
    IMPLICIT write path (``PaperAccountStore._record_closed_trade``'s
    ``transactions_store`` bridge) that fires deep inside a normal paper-fill
    call, with no way for a caller who forgets to pass ``db_url`` to opt
    out. Before this fixture existed, running this repo's test suite against
    that branch -- from ANY of this repo's several concurrent agent
    worktrees, not just one -- silently wrote 260+ synthetic rows (entry/exit
    prices like "AAPL $150.00 -> $150.00", expiries in the past, tagged
    ``notes="Paper bridge, ..."``) into the real, shared, live
    ``~/.stockpy_local/quant_platform.db``'s ``trades`` table over the
    course of roughly a day before it was caught by a manual DB audit --
    confirmed 100% test contamination (every row bridge-tagged; the table
    had 0 rows before this branch's bridge feature existed at all) and
    cleaned up by hand, backed up first via ``sqlite3 ... ".backup"``.

    This is the exact same risk class ``_isolate_validation_runs_db_in_tests``
    above exists to prevent for ``validation_history_store`` -- a session-wide
    autouse fixture here (rather than per-file opt-in) is required for the
    same reason: dozens of pre-existing test files across this suite
    construct these stores directly, with no single choke point to edit
    instead.

    Lazy imports (mirrors the FMP/GDELT/validation-runs fixtures above) so a
    broken import in either module surfaces as a test failure for whichever
    test actually touches it, not a collection-time failure for the entire
    suite.

    A PLAIN ``sqlite:///:memory:`` is NOT sufficient here and was tried
    first: SQLite gives each separate Engine/connection its OWN private
    in-memory database even when they share the identical URL string, so a
    pre-existing test that constructs TWO independent store instances
    expecting them to see each other's writes (e.g.
    ``tests/test_investyo_mcp_server.py``'s ``TestGetOrderExecutionHistory``,
    which builds a ``TransactionsStore()`` to seed rows and then calls
    ``get_order_execution_history()`` -- itself a SEPARATE
    ``TransactionsStore()`` construction, by design, since it's a real
    production code path, not test scaffolding) would silently read back
    nothing, exactly the "no execution history recorded yet" false-empty
    result caught while verifying this fixture. Before this fixture
    existed, both constructions coincidentally resolved to the SAME real
    file, which is what let them see each other's data (and is the
    coupling that let live-DB contamination happen in the first place).

    A SQLite shared-cache in-memory URI (``file:<name>?mode=memory&
    cache=shared``) would restore that "every construction in this test
    sees the same db" property in principle, but fights
    ``db_config.create_db_engine``'s own pooling logic in a way that
    matters here: its ``is_memory`` check is a literal
    ``url.database in (None, "", ":memory:")`` test, which a
    ``file:...?mode=memory&cache=shared`` URL fails (the ``database``
    component is the whole ``file:...`` string, not literally
    ``":memory:"``), so it would get routed onto the file-backed branch
    (``NullPool`` + the WAL/busy_timeout PRAGMA hook) instead of the
    memory branch -- and with ``NullPool``, connections are opened and
    closed constantly, so the one guarantee a shared-cache memory db
    actually needs (at least one connection to that name stays open at
    all times, or SQLite destroys it) is not reliably held, risking a
    flaky "the data vanished between the write and the read" failure mode
    strictly worse than what this fixture exists to fix.

    A private, per-test temp FILE sidesteps all of that: it is correctly
    recognized by ``create_db_engine`` as file-backed (so it gets the
    exact PRAGMA/pooling treatment production code gets -- a strictly
    more faithful test double, and the only way to exercise Agent 4's
    WAL-lock-contention fix at all, since that fix is specific to
    file-backed SQLite), naturally lets any number of separate store
    constructions within one test see each other's writes (matching what
    these pre-existing tests actually rely on), and is isolated from both
    the real live db AND every other test by pytest's own per-test
    ``tmp_path`` (a fresh, automatically-cleaned-up temp directory).
    """
    import data.paper_account_store as _pas
    import transactions_store as _ts

    isolated_url = f"sqlite:///{tmp_path / 'pytest_isolated_paper_and_transactions.db'}"

    monkeypatch.setattr(_pas, "resolve_database_url", lambda: isolated_url)
    monkeypatch.setattr(_ts, "resolve_database_url", lambda: isolated_url)


@pytest.fixture(autouse=True)
def _isolate_paper_lab_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the paper-lab ledger (execution/paper_lab_ledger.py) at a private
    per-test temp file, so no test can create or write the operator's real
    ``LOCAL_DATA_ROOT/paper_lab.db`` (the PR 872 contamination class, see
    ``_isolate_paper_and_transactions_db_in_tests`` above). The file differs
    from that fixture's main paper DB, so the two ledgers stay two databases
    in every test, as in production. Tests of the resolver itself call
    ``db_config.resolve_paper_lab_database_url`` directly."""
    import execution.paper_lab_ledger as _pll

    lab_url = f"sqlite:///{tmp_path / 'pytest_isolated_paper_lab.db'}"
    monkeypatch.setattr(_pll, "resolve_paper_lab_database_url", lambda: (lab_url, None))


@pytest.fixture(autouse=True)
def _isolate_options_snapshot_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the options recorder's store (data/options_snapshot_store.py) at a
    private per-test file, so no test can write the operator's real
    ``LOCAL_DATA_ROOT/options_snapshots.db``."""
    import data.options_snapshot_store as _oss

    url = f"sqlite:///{tmp_path / 'pytest_isolated_options_snapshots.db'}"
    monkeypatch.setattr(_oss, "resolve_options_snapshot_database_url", lambda: (url, None))


@pytest.fixture(autouse=True)
def _isolate_paper_sleeves_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the paper-sleeves ledger (execution/paper_sleeves_ledger.py) at a
    private per-test temp file, so no test can create or write the operator's
    real ``LOCAL_DATA_ROOT/paper_sleeves.db``. Distinct from the per-test main
    and lab files, so the three ledgers stay three databases in every test.
    Tests of the resolver itself call
    ``db_config.resolve_paper_sleeves_database_url`` directly."""
    import execution.paper_sleeves_ledger as _psl

    sleeves_url = f"sqlite:///{tmp_path / 'pytest_isolated_paper_sleeves.db'}"
    monkeypatch.setattr(_psl, "resolve_paper_sleeves_database_url", lambda: (sleeves_url, None))


@pytest.fixture(autouse=True)
def _isolate_paper_agent_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the agent-test ledger (execution/paper_agent_ledger.py) at a private
    per-test temp file, so no test can create or write the operator's real
    ``LOCAL_DATA_ROOT/paper_agent.db``. Tests of the resolver itself call
    ``db_config.resolve_paper_agent_database_url`` directly."""
    import execution.paper_agent_ledger as _pal

    agent_url = f"sqlite:///{tmp_path / 'pytest_isolated_paper_agent.db'}"
    monkeypatch.setattr(_pal, "resolve_paper_agent_database_url", lambda: (agent_url, None))


@pytest.fixture(autouse=True)
def _isolate_eod_bar_store_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the FMP daily-bar store (data/eod_bar_store.py, PR 2b) at a
    private per-test temp file, so no test can create or write the operator's
    real ``LOCAL_DATA_ROOT/fmp_eod_bars.db``. The store's lock folder sits next
    to its database, so it moves too. The process store is rebuilt whenever the
    resolved path changes (and is RESETTABLE in tests/_process_global_caches.py).
    Tests of the resolver itself call ``db_config.resolve_eod_bar_store_url``
    directly."""
    import data.eod_bar_store as _ebs

    eod_url = f"sqlite:///{tmp_path / 'pytest_isolated_fmp_eod_bars.db'}"
    monkeypatch.setattr(_ebs, "_resolve_store_url", lambda: (eod_url, None))


@pytest.fixture(autouse=True)
def _isolate_hold_window_bars_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Point the closed-trade hourly-bars cache (data/hold_window_bars.py, FMP
    PR 4; default ``LOCAL_DATA_ROOT/cache/hold_window_bars_1h``) at a per-test
    dir. ``LOCAL_DATA_ROOT`` is already a temp dir, but it is shared by every
    test of the session, so a hold one test stored would be served to the next
    (its in-process failure latch is RESETTABLE in
    tests/_process_global_caches.py)."""
    import data.hold_window_bars as _hwb

    monkeypatch.setattr(_hwb, "cache_dir", lambda: tmp_path / "isolated_hold_window_bars_1h")


@pytest.fixture(autouse=True)
def _isolate_historical_store_db_in_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect every bare ``HistoricalStore()`` (no explicit ``db_path``)
    to a private per-test temp file instead of the operator's real
    ``~/.stockpy_local/quant_platform.db``.

    Same risk class as ``_isolate_paper_and_transactions_db_in_tests`` above.
    ``HistoricalStore`` is constructed implicitly deep inside production
    code (``processing_engine``, ``macro_engine``, ``pilots/*``, the MCP
    server, the production pipeline steps, ...), so tests reach it without
    ever naming it. A 2026-10-02 probe of the offline suite found 172 tests
    in ~30 files doing so, each running ``_ensure_tables()`` (DDL plus a
    ``schema_version`` write) and whatever bar/news/fundamentals upserts the
    test drove, all against the live DB. The live DB's stray
    ``schema_version=2`` stamp (2026-08-23) came from the same gap, by way
    of an uncommitted ``PaperAccountStore`` version stamp sharing the table.
    See ``docs/known_issues/historical_store_schema_version_stamp_drift.md``.

    A per-test temp FILE, not ``:memory:``, for the reason the fixture above
    gives: separate constructions within one test must see each other's
    writes. A test that passes an explicit ``db_path`` is unaffected, and so
    is one that points ``settings.DATABASE_URL`` at its own seeded DB
    (``tests/test_macro_snapshot.py``, ``tests/test_flatten_proposal.py``):
    only the baseline resolution, the one that would reach the real DB, is
    redirected.
    """
    import data.historical_store as _hs
    import db_config as _dbc

    isolated_url = f"sqlite:///{tmp_path / 'pytest_isolated_historical_store.db'}"
    baseline_url = _dbc.resolve_database_url()

    def _resolve() -> str:
        current = _dbc.resolve_database_url()
        return isolated_url if current == baseline_url else current

    monkeypatch.setattr(_hs, "resolve_database_url", _resolve)


@pytest.fixture(autouse=True)
def _force_mock_data_engine_in_tests(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pipeline tests use ``MockDataEngine`` unless they opt in.

    ``data_engine.live_data_configured()`` (true when a FRED key is set) picks
    the real ``DataEngine`` in ``AsyncDataFetchStep`` and the daemon. A
    developer shell or ``.env`` with ``FRED_API_KEY`` set would otherwise
    send unpatched pipeline tests to live FRED/market data. Before 2026-09
    the switch was ``credentials.json`` in the CWD, which tests got as
    "absent" for free. Opt out with ``@pytest.mark.live_data_engine``.
    """
    if request.node.get_closest_marker("live_data_engine") is not None:
        return
    try:
        import data_engine as _de
    except Exception:
        return
    monkeypatch.setattr(_de, "live_data_configured", lambda: False)


@pytest.fixture(autouse=True)
def _stub_advisory_macro_resolver_in_tests(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``engine.advisory.evaluate(macro_dto=None)`` off live FRED in tests.

    Since 2026-11-23 a missing ``macro_dto`` is built for real through
    ``pipeline.advisory_inputs.build_macro_dto`` (a FRED fetch + HMM fit when a
    key is configured) instead of invented RISK-ON values
    (docs/known_issues/advisory_invented_macro_defaults_2026_11.md). Dozens of
    pre-existing tests call ``evaluate`` without a DTO, so this stub hands them
    a measured, benign test DTO (the inputs those tests were written against).
    Test-only; production never sees it. Opt out with
    ``@pytest.mark.real_advisory_macro_resolver`` and patch
    ``pipeline.advisory_inputs.build_macro_dto`` yourself.
    """
    try:
        import engine.advisory as _adv
        from dto_models import MacroEconomicDTO as _Macro
    except Exception:
        return
    if request.node.get_closest_marker("real_advisory_macro_resolver") is not None:
        # The real resolver caches its DTO briefly; start each test empty.
        monkeypatch.setattr(_adv, "_MACRO_FALLBACK_CACHE", None)
        return
    monkeypatch.setattr(
        _adv, "_resolve_missing_macro_dto",
        lambda: _Macro(
            yield_curve_10y_2y=0.50, high_yield_oas=3.50, inflation_rate=3.0,
            nominal_10y=4.5, vix_value=18.0, sahm_rule_indicator=0.0,
        ),
    )


# engine.advisory's lazily built process-wide singletons. Each one captures
# its environment when it is first built: a DB path (the stores, and the
# ForecastTracker inside the forecasting engine) or settings values
# (ProcessingEngine copies RISK_FREE_RATE & co. in __init__).
_ADVISORY_SINGLETONS = (
    "_FORECASTING_ENGINE",
    "_TRANSACTIONS_STORE",
    "_HISTORICAL_STORE",
    "_STRATEGY_ENGINE",
    "_PROCESSING_ENGINE",
    "_GARCH_ESTIMATOR",
)


@pytest.fixture(autouse=True)
def _reset_advisory_engine_singletons_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with engine.advisory's singletons unbuilt, and put
    them back afterwards.

    The first test to call ``evaluate()`` used to build
    ``_FORECASTING_ENGINE`` with a ``ForecastTracker`` bound to *that test's*
    ``_isolate_forecast_tracker_db_in_tests`` temp DB, and the engine stayed
    cached for the rest of the xdist worker. Every later ``evaluate()`` then
    recorded its forecasts into (and read skill weights from) the first
    test's DB instead of its own: a probe test found 29 rows in its own DB
    when run alone and 0 when run after
    ``tests/test_advisory.py::TestHistoricalStoreRouting``
    (docs/known_issues/module_global_cache_test_leaks_2026_11.md). The other
    singletons have the same lifecycle and bind a DB or settings at
    construction, so they are reset together. monkeypatch restores whatever
    value was there before the test, so nothing a test builds survives it.
    """
    try:
        import engine.advisory as _adv
    except Exception:
        return
    for name in _ADVISORY_SINGLETONS:
        monkeypatch.setattr(_adv, name, None, raising=False)


@pytest.fixture(autouse=True)
def _stub_paper_marking_network_in_tests(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``PaperAccountStore`` position marking network-free in tests.

    ``get_account()``/``get_open_positions()`` mark positions through two
    live seams -- ``_fetch_stock_prices`` (CompositeProvider batch quotes,
    with an FMP/yfinance fallback chain) and ``_fetch_option_chain``
    (a yfinance option chain). Dozens of pre-existing tests open paper
    positions without mocking either, so without this stub they would make
    real outbound requests. Default stub: no live data at all, so every
    position is marked at cost basis and flagged unpriced -- a test that
    needs real marks patches the seam itself (a ``patch(...)`` inside the
    test overrides this monkeypatch for its duration). Tests of the real
    seams opt out with ``@pytest.mark.real_paper_marking``. The module-level
    option-chain cache is cleared either way so cached chains never leak
    between tests.
    """
    try:
        import data.paper_account_store as _pas
    except Exception:
        return
    _pas._OPTION_CHAIN_CACHE.clear()
    if request.node.get_closest_marker("real_paper_marking") is not None:
        return
    monkeypatch.setattr(_pas, "_fetch_stock_prices", lambda symbols: {})
    monkeypatch.setattr(_pas, "_fetch_option_chain", lambda underlying, expiration: None)


@pytest.fixture(autouse=True)
def _stub_paper_liquidity_network_in_tests(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``FMPPaperBroker``'s liquidity lookup network-free in tests.

    Every equity paper fill asks ``execution/paper_liquidity.py`` for ADV,
    daily volatility and (when the quote has none) the market cap, through two
    live seams -- ``_fetch_daily_bars`` (CompositeProvider daily bars) and
    ``_fetch_profile`` (FMP ``/profile``). Default stub: no data, so ADV,
    volatility and the profile cap are unknown (no participation cap from ADV,
    no impact term, an unknown cap priced at the mid tier) -- a test that needs
    liquidity patches the seams itself. Tests of the real seams opt out with
    ``@pytest.mark.real_paper_liquidity``. The cache is cleared either way.
    """
    try:
        import execution.paper_liquidity as _pl
    except Exception:
        return
    _pl.reset_cache()
    if request.node.get_closest_marker("real_paper_liquidity") is not None:
        return
    monkeypatch.setattr(_pl, "_fetch_daily_bars", lambda symbol: None)
    monkeypatch.setattr(_pl, "_fetch_profile", lambda symbol: None)


def pytest_configure(config: pytest.Config) -> None:
    """Install the offline network guard once per process (controller and every
    xdist worker), before collection, so a collection-time import and a module-
    or session-scoped fixture are covered as well as a test body. The patches are
    permanent and switched by a flag; ``pytest_runtest_setup`` /
    ``pytest_runtest_teardown`` below set it per test. See
    ``tests/_offline_network_guard.py``."""
    from tests import _offline_network_guard

    _offline_network_guard.install()


# Backstop for the LOCAL_DATA_ROOT redirect above: the real default root (the
# same literal as settings.LOCAL_DATA_ROOT's field default). Anything that
# reaches it skipped the redirect -- e.g. Settings.model_construct(), which
# ignores the environment (tests/test_no_bare_settings_model_construct_in_tests.py).
# A machine that already has the root (the operator's Mac) cannot tell a new
# entry from a live one, so this only fires where the root did not exist when the
# run started (a fresh checkout, a cloud session): there the run must not create it.
_REAL_LOCAL_DATA_ROOT = os.path.join(os.path.expanduser("~"), ".stockpy_local")
_real_local_data_root_existed_at_start: Optional[bool] = None


def pytest_sessionstart(session: pytest.Session) -> None:
    """Record whether the real ``~/.stockpy_local`` exists as the run starts
    (controller only: xdist workers start later and end earlier)."""
    global _real_local_data_root_existed_at_start
    if hasattr(session.config, "workerinput"):
        return
    _real_local_data_root_existed_at_start = os.path.exists(_REAL_LOCAL_DATA_ROOT)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the run when it created the real ``~/.stockpy_local``: some test
    escaped the conftest redirect and could as well have written the live DB."""
    if hasattr(session.config, "workerinput"):
        return
    if _real_local_data_root_existed_at_start is not False:
        return
    if not os.path.exists(_REAL_LOCAL_DATA_ROOT):
        return
    created = sorted(
        os.path.relpath(os.path.join(dirpath, name), _REAL_LOCAL_DATA_ROOT)
        for dirpath, dirnames, filenames in os.walk(_REAL_LOCAL_DATA_ROOT)
        for name in dirnames + filenames
    )
    message = (
        f"This test run created the real data root {_REAL_LOCAL_DATA_ROOT} "
        f"(entries: {created or 'none'}). A test skipped the conftest LOCAL_DATA_ROOT "
        "redirect; find it (e.g. a bare Settings.model_construct()) and redirect it. "
        "If another process on this machine created the folder during the run, "
        "remove it and run again."
    )
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_sep("=", "real ~/.stockpy_local created", red=True)
        reporter.write_line(message)
    else:
        sys.stderr.write(message + "\n")
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Switch the offline network guard for this test BEFORE any of its fixtures
    are built: ON (non-loopback urllib / requests / curl_cffi / httpx / EDGAR
    calls and external socket connects fail as a refused connection does) unless the test's closest ``network`` marker
    exists (class-, module- and parametrize-level marks included:
    ``tests/_offline_network_guard.py::_network_allowed``). A test that needs the
    live network is ``@pytest.mark.network``; a normal test never opts in to the
    guard (``tests/test_offline_network_guard_pinned.py``).

    A hook, not an autouse fixture, on purpose: a module- or class-scoped fixture
    of a ``network`` test (a Yahoo download built once for the file) is set up
    before any function-scoped autouse fixture runs, so a fixture could not exempt
    it, and requesting ``monkeypatch`` there would also change the autouse
    teardown order (see ``_block_real_faiss_in_pytest_process``).
    """
    from tests import _offline_network_guard as guard

    guard.set_active(not guard._network_allowed(item))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: Optional[pytest.Item]) -> Iterator[None]:
    """Turn the offline network guard back ON after the test and its teardown
    (module-scoped finalizers run inside this hook, still under the test's own
    setting), so collection and the next test's setup start guarded."""
    try:
        yield
    finally:
        from tests import _offline_network_guard as guard

        guard.set_active(True)


@pytest.fixture(autouse=True)
def _allow_synthetic_outputs_when_marked(request: pytest.FixtureRequest) -> Iterator[None]:
    """Opt a single test back into Mock-cycle outputs (``synthetic_outputs_allowed``).

    No-op unless the test carries ``@pytest.mark.synthetic_outputs_allowed``;
    see ``tests/_synthetic_outputs.py``. The gate itself is never disabled
    suite-wide.
    """
    if request.node.get_closest_marker("synthetic_outputs_allowed") is None:
        yield
        return
    from tests._synthetic_outputs import allow_synthetic_outputs

    with allow_synthetic_outputs():
        yield


@pytest.fixture(autouse=True)
def _stub_synthetic_cycle_alert_in_tests(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never send the real synthetic-data CRITICAL alert from a test.

    Every Mock-engine cycle in the suite is a synthetic cycle, and
    ``pipeline/synthetic_gate.py::send_synthetic_cycle_alert`` dispatches
    through ``observability.alerts.send_alert`` to every channel a
    developer's ``.env`` configures (webhooks, SMTP, the alert file). The
    stub records nothing and sends nothing. Tests of the real function opt
    out with ``@pytest.mark.real_synthetic_cycle_alert`` (and patch
    ``send_alert`` themselves).
    """
    if request.node.get_closest_marker("real_synthetic_cycle_alert") is not None:
        return
    try:
        import pipeline.synthetic_gate as _sg
    except Exception:
        return
    monkeypatch.setattr(_sg, "send_synthetic_cycle_alert", lambda reason: None)
