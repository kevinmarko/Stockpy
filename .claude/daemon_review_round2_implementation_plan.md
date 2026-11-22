# Daemon review round 2 — fix all 13 findings (3 parallel agents)

## Context
An xhigh `/code-review` of `desktop/orchestrator_daemon.py` + `desktop/daemon_runtime.py` found 13
issues (2 introduced by #1275/#1276, 5 older bugs, 6 speed/efficiency/convention items). The
operator asked to fix all 13, with 3 agents working in parallel. This is "Everything else"
tier (daemon/orchestrator), so: branch `daemon-review-round2-fixes`, one PR, `make local-ci`
table in the PR. No settings defaults change. Paper-behavior changes are listed under "Behavior".

## Work split (each agent in its own worktree, `isolation: "worktree"`, model inherited)
Agents run **targeted tests only** (16 GB Mac: no parallel full suites). I merge the three
branches into `daemon-review-round2-fixes`, resolve conflicts, then run the full gate once.

### Agent 1 — timer loop & settings refresh (`desktop/daemon_runtime.py`)
- **#1 stall watchdog starved** — in `_wait_for_interval_overrun`'s poll loop also call
  `_start_background_stall_check()` and `_start_background_google_trends_refresh()` each 5 s poll.
- **#3 no-op interval re-apply resets countdown** — in `maybe_refresh_settings`, call
  `set_interval(new)` only when `new != self._interval_seconds` (read under `self._lock`).
- **#4 cross-process delete never reverts** — remember the set of keys applied from the store last
  time (`self._last_store_keys`); for keys that vanished, re-derive the baseline the way
  `runtime_flags_writer._delete_override_inner` does (fresh `Settings()`, validated assignment,
  skip env-pinned/bootstrap/unknown). Extract a shared helper in `runtime_flags_writer.py` rather
  than duplicating it (it must stay out of `runtime_flags.py`, the stdlib-only leaf). Interval key
  revert goes through the same `set_interval` hook.
- **#8 checks run twice per tick** — after the interval wait, keep only `maybe_refresh_settings()`
  (flags must be fresh before the trigger) and drop the other duplicated checks; the loop top runs
  them right after.
- **#9 digest/stall alert block the timer** — generalize the single-flight thread pattern
  (`_start_background_stall_check`) into one helper and route `maybe_dispatch_weekly_digest` and
  the timer's stall check through it.
- **#10 TrendsStore per pass** — build lazily once (`self._trends_store`), like `_run_history_store`.
- **#11 ad-hoc trends universe** — use `pipeline/advisory_inputs.py::build_universe_detailed()`
  (cached snapshot via `fetch_account_snapshot(allow_live_fetch=False)`, default watchlist file)
  → `.symbols`, falling back to `DEFAULT_TICKERS` when empty.
- Tests: extend `tests/test_daemon_runtime.py` (overrun loop fires stall check; unchanged interval
  doesn't wake; deleted key reverts; trends store reused; universe includes agentic holdings).

### Agent 2 — cycle lifecycle & entrypoint (`_run_one_cycle`/`_run_cycle_coroutine`/`trigger_run` + `desktop/orchestrator_daemon.py`)
- **#2 leftover thread shares warm engines** — `_join_cycle_threads` returns the alive count; if
  >0, `_run_one_cycle` rebuilds `self._data_engine` + `self._engines`
  (`_build_data_engine()`, `EngineContext.build`) before freeing the slot; on rebuild failure set
  `self._engines = None` (`_main_body` then builds fresh). Log WARNING once.
- **#12 slot held through DB write** — order becomes: run → join → (rebuild) → publish record +
  clear `_current_run_id` under lock → persist `RunHistoryStore.record_run`. Delete the unused
  `_worker_threads` dict.
- **#6 ports open late** — in `run_forever`, start the Control API (and Pilots API) threads after
  constructing `OrchestratorDaemon` but **before** `daemon.start()` builds engines. A run
  triggered before warm-up works (engines `None` → `_main_body` builds its own). Signal mask
  stays first.
- **#5 bind failure → headless daemon** — after the readiness poll, if the Control API thread is
  dead or never reported `started`, log CRITICAL, `_teardown()` and return exit code 1 (Pilots API
  stays optional).
- **#13 fixed `daemon.tmp`** — `_write_daemon_file` uses `reporting.atomic_write.atomic_write_json`.
- Tests: `tests/test_daemon_runtime.py` (new class) + `tests/test_orchestrator_daemon.py`
  (API started before engines; bind failure exits 1; engines rebuilt after leftover threads;
  slot released before DB write).

### Agent 3 — lazy TensorFlow (`main_orchestrator.py`, `forecasting_engine.py`, `pipeline/production_steps.py`)
- **#7** — the defensive `import tensorflow` guards run only when
  `settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` is False at import time (`settings` imports no
  pandas/pyarrow, so order is kept). In `forecasting_engine.py`, `TENSORFLOW_AVAILABLE` comes from
  `importlib.util.find_spec` when isolation is on; the in-process path imports TF lazily via one
  helper and is used only if TF was imported eagerly at module load (a later live flip to
  isolation-off keeps the subprocess path and logs once — no post-pandas TF import, so no deadlock).
  Check tests that patch `forecasting_engine.tf`/`Sequential` and keep them working.
- Update `docs/known_issues/cnn_lstm_tf_deadlock.md` and the setting's description text; regenerate
  `docs/settings_liveness.json` / census with their `--write` scripts if the reads change.
- Tests: `tests/test_forecasting_engine*.py`, CNN-LSTM isolation tests, plus an import-time check
  (`import main_orchestrator` does not load `tensorflow` with isolation on).

## My part (after agents finish)
Merge, review full diff, then docs: `docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md`
(engine rebuild closes the in-memory race), `docs/architecture/webapp-and-gui.md` (startup order),
`docs/architecture/orchestration-entrypoints.md` (TF import), and PR artifacts
`.claude/daemon_review_round2_implementation_plan.md` / `_task.md` / `_walkthrough.md`.
Re-run ReportFindings with outcomes.

## Behavior (to state in the PR)
No defaults change. Daemon ports open before engine warm-up; daemon exits 1 if the Control API
can't bind; engines are rebuilt after a cycle leaves threads behind (HMM warm fit discarded only
then); digest/stall alerts run off the timer thread; Trends covers the full tracked universe;
parent process no longer loads TensorFlow by default.

## Verification
1. Targeted: `pytest tests/test_daemon_runtime.py tests/test_orchestrator_daemon.py tests/test_control_api.py tests/test_runtime_flags*.py tests/test_forecasting_engine*.py tests/test_daemon_step_timeout_abandon.py`.
2. `python -X importtime -c "import desktop.daemon_runtime"` — confirm no `tensorflow`, import time drops from ~5.7 s.
3. Smoke: `python -m desktop.orchestrator_daemon --dry-run` on spare ports (`ORCHESTRATOR_API_PORT`/`PILOTS_API_PORT` overridden), confirm `/status` answers before "engines warm" log, SIGTERM exits cleanly; second instance on the same port exits 1.
4. `PYTEST_XDIST_AUTO_NUM_WORKERS=3 make local-ci` once, table into the PR. Merge per CLAUDE.md rule 5 once green.
