# pytest loaded the operator's live `.env` into `settings` (2026-11)

**Status:** Fixed in code (2026-11-23, test-only).

## What was seen
`make verify` run from the main checkout (`/Users/kevinlee/Stockpy-live`, which holds the operator's
real `.env`) failed 22 tests. The same 22 passed in a worktree with no `.env`, and `make local-ci`
(run from a worktree) was green. The failures were all default- or golden-asserting tests:

- `test_disabled_signal_modules::test_default_disabled_list_is_empty` (`DISABLED_SIGNAL_MODULES` non-empty)
- `test_portfolio_context::...::test_rag_index_lookback_days_default` (`RAG_INDEX_LOOKBACK_DAYS=669`)
- `test_forecast_backfill` (4), `test_validation_stand_in_values_2026_11::TestForecastBackfillAucNaN` (2)
  (`FORECAST_BACKFILL_*` windows of 400 rows)
- `test_pilots_catalog` (2), `test_pilots_api::TestPromptsRead` (2), `test_sentiment_source_class` (2)
- the golden tests in `test_daemon_advisory_shadow_equivalence` / `test_daemon_agentic_queue_primary`,
  `test_main_body_engine_injection`, `test_sector_selection_review_populated`,
  `test_synthetic_data_gate_keyless` t7, `test_advisory_macro_and_fallback_fixes::
  TestClosedTradesReadOncePerCycle::test_outside_cycle_reads_each_time`

## Root cause
`settings.Settings` reads `settings.ENV_PATH`, which is anchored to the checkout containing
`settings.py`, and the `settings` singleton is built at import time. The root `conftest.py` already
redirected `OUTPUT_DIR` and `LOCAL_DATA_ROOT` and reset every boolean and secret-string field to its
coded default, but it deliberately left every other field "still .env-sourced". Any numeric, list or
path field the operator tuned in a real `.env` therefore leaked into the test process, and only in
a checkout that has a `.env` (the main one), so it never showed up in worktree runs or `make local-ci`.

A second path: tests that spawn a Python subprocess
(`tests/fixtures/forecast_backfill_partial_export_kill_script.py`) never load `conftest.py`, so the
child read the live `.env` regardless of what the parent did.

`shared/env_io.py` also reads `settings.ENV_PATH` (reads now see the empty stream; its *writes* are
not intercepted here, and tests that exercise them already patch the path).

## Fix
- `tests/_empty_dotenv.py::install_empty_repo_dotenv()` wraps python-dotenv's `DotEnv._get_stream`, the one
  file-open that `dotenv_values`, `load_dotenv` and pydantic-settings' own `.env` source all share, so the
  repo `.env` path yields an empty stream. Any other path (a test's own tmp `.env`) is read normally.
  This covers both the singleton and every fresh `Settings()`: `load_dotenv(ENV_PATH)` callers
  (`main_orchestrator`, `api/*`, the daemon) copy the file into `os.environ` at import time, which
  re-poisoned `Settings()` under xdist even after the singleton was fixed
  (`test_default_disabled_list_is_empty`).
- The root `conftest.py` installs it before its first `settings` import (same place and style as the
  `OUTPUT_DIR` / `LOCAL_DATA_ROOT` redirects). The kill-script fixture installs it too.
- `settings.ENV_PATH` and `Settings.model_config["env_file"]` are deliberately NOT re-pointed:
  `tests/test_env_loading.py::TestEnvPathAnchor` and `tests/test_runtime_flags.py::TestPathAnchoring`
  pin them to the real repo path (re-pointing them was the first attempt and broke those four tests).
- No test was changed or weakened.

## Follow-up: the repo-root `watchlist.txt` (2026-11-23)
After the `.env` fix, `test_main_body_engine_injection::test_injected_data_engine_bypasses_credentials_check`
still failed from the main checkout (27 extra universe names instead of `["AAPL"]`). Cause: a second
operator-local, gitignored file. `RunContext.watchlist_file` and `advisory_inputs.WATCHLIST_FILE` are the
bare relative path `"watchlist.txt"`, resolved against the pytest cwd (the repo root), i.e. the operator's real
watchlist. Fixed by the autouse `_isolate_repo_watchlist_in_tests` fixture in the root `conftest.py`: it wraps
`data.portfolio_sync.load_env_watchlist` and redirects only a path that is `<repo>/watchlist.txt` to a
nonexistent file. A test's own tmp watchlist (or one written into a chdir'd tmp dir) is read as before.
Verified by running the full `make ci` in a worktree with the operator's `.env`, `watchlist.txt` and
`credentials.json` symlinked in (17472 passed, 16 skipped; read-only, links removed afterwards).

## Follow-up 2: the repo-root `output/prompt_cache/` (2026-11-23)
`test_pilots_api::TestPromptsRead` (2 tests) still failed from the main checkout: `gravity.step_01` resolved from
`cache`, not `baseline`. `prompt_registry.cache.CacheManager`'s default (and `get_registry()`'s disabled-registry
fallback) is the bare relative `output/prompt_cache`, resolved against the pytest cwd, and the main checkout holds
real cached prompt versions there. Fixed by the autouse `_isolate_repo_prompt_cache_in_tests` fixture: it wraps
`CacheManager.__init__` and redirects only `<repo>/output/prompt_cache` to an empty per-test dir; a test's own
`CacheManager(tmp_path)` is untouched. Reproduced in a worktree by symlinking the main checkout's
`output/prompt_cache` in (2 failed without the fixture, 14 passed with it).

## Follow-up 3: nested agent worktrees (2026-11-23)
The first full `make ci` run from the real main checkout (after follow-ups 1 and 2) passed 17547 tests and failed one:
`test_no_missing_call_timeouts` reported `('main.py', 68)`. The AST guard `rglob`s the whole checkout, and the
main checkout contains the other sessions' worktrees (`.claude/worktrees/*`, 49 at the time); one stale agent
worktree still held a pre-archive `main.py`. No `main.py` exists in the main checkout itself. Those are separate
checkouts that run the guard on themselves, so the walker now skips a top-level `.claude`/`.gemini` directory;
nothing under this checkout's production code is excluded. Verified by running the scoped walker against
`/Users/kevinlee/Stockpy-live` (no errors). The stale worktree itself was left alone.

## 2026-11-26: `make local-ci` re-exported `.env` as shell environment
The first nightly full run on the Mac (2026-11-25) failed about 70 default- and golden-asserting tests
(`RAG_INDEX_LOOKBACK_DAYS=669`, `PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5`, `FMP_PAPER_STARTING_CASH`, the
signal-weight blend, the volume-aware-fill cash checks, the rule-study promotion suite...) that pass on the same
commit in the cloud. The shield above blanks the `.env` *file*, but `scripts/local_ci.py`'s `_entrypoint()` calls
`scripts._bootstrap.bootstrap()`, whose `load_dotenv(.env)` copied the whole file into `os.environ`, and every
step's pytest child inherited it as real shell environment, which outranks everything in the root conftest
(`runtime_flags` logged "set in the real environment; the shell value wins"). `_entrypoint()` now snapshots
`os.environ` before `bootstrap()` and `drop_dotenv_exports()` removes what `.env` added (and restores any shell
value it changed) before a step starts (`tests/test_local_ci.py::TestDotenvExportsDoNotReachSteps`).

## Still true
- Real shell environment variables still reach `settings` (pydantic precedence); the existing
  `_field_default` booleans/secrets reset covers the shell-export case for those types.
- The runtime-flags store is a separate layer, redirected by `_isolate_runtime_flags_store_in_tests`.
- Network-marked tests that need a real API key now see none; they skip or fail honestly instead of
  silently borrowing the live key. Export the key in the shell for that run if you need it.
