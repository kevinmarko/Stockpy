# Daemon review round 2 — walkthrough

Branch `daemon-review-round2-fixes`. Plan: `.claude/daemon_review_round2_implementation_plan.md`.
An xhigh code review of `desktop/orchestrator_daemon.py` and `desktop/daemon_runtime.py` found
13 problems. All 13 are fixed here. Three agents did the work in parallel (split by file), then
the branches were merged; the only conflict was two test classes both appended to
`tests/test_daemon_runtime.py` (both kept).

| # | Problem | Fix |
|---|---------|-----|
| 1 | While an interval cycle overran (`_wait_for_interval_overrun`), the timer never ran the stall check, so a wedged cycle sent no alert | Each 5 s poll also starts the background stall check and Trends refresh |
| 2 | After a step timeout, the next cycle reused warm engines a leftover thread was still changing (e.g. HMM fit) | `_join_cycle_threads` returns the alive count; if > 0 the `DataEngine` and `EngineContext` are rebuilt before the slot is freed (on failure engines = None, `_main_body` builds its own) |
| 3 | Any runtime-flags write re-applied an unchanged `ORCHESTRATOR_INTERVAL_SECONDS` and restarted the interval wait | `set_interval` only when the value changed |
| 4 | A key deleted from the store by another process kept its override in the daemon | `runtime_flags_writer.restore_baselines` (shared with `delete_override`) reverts vanished keys; a corrupt store reverts nothing |
| 5 | If the Control API could not bind, the daemon ran headless and advertised the port | CRITICAL + teardown + exit 1, no running `daemon.json`; a `daemon.start()` failure takes the same path |
| 6 | Ports opened only after imports and engine warm-up | APIs start before `daemon.start()`; `GET /status` shows `engines_warm: false` meanwhile. `start()` no longer starts a second timer thread if `PUT /interval` already made one |
| 7 | The parent imported TensorFlow (~2.5–3 s, lots of RAM) though CNN-LSTM runs in a worker process | The three TF guards run only when `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` is off at import; the isolated path no longer imports `cnn_lstm_worker` in the parent; a live flip to off keeps the subprocess path and warns (restart needed) |
| 8 | Every periodic check ran twice per interval tick | After the wait only the settings refresh runs before the trigger |
| 9 | Digest and stall alert ran synchronously on the timer thread | `_start_single_flight` background threads (`_start_background_weekly_digest` added) |
| 10 | New `TrendsStore` (engine + `create_all`) every pass | Built once, `self._trends_store` |
| 11 | Trends universe was an ad-hoc union missing Agentic holdings and recently-closed | `build_universe_detailed(fetch_account_snapshot(allow_live_fetch=False)).symbols`, `DEFAULT_TICKERS` fallback |
| 12 | Run slot held through the SQLite run-history write; `_worker_threads` dead state | Record published and slot freed under the lock first, then the DB write; dict removed |
| 13 | Fixed `daemon.tmp` temp name in the shared OUTPUT_DIR | `atomic_write_json` |

## Verification
- Targeted tests (daemon runtime, entrypoint, Control API, timeout-abandon, timer anchor, Trends
  daemon, runner cutover, run history, runtime flags + writer, TF lazy import, CNN-LSTM import
  order, settings liveness/census): 720 passed after regenerating `docs/settings_liveness.json` and
  `docs/settings_field_census.{json,md}`. Forecasting/CNN-LSTM suites (agent 3): 967 passed, 2 skipped.
- `python -X importtime -c "import desktop.daemon_runtime"`: 5.4–6.0 s before, 3.2–4.1 s after;
  `tensorflow` not in `sys.modules`.
- Smoke (scratch `LOCAL_DATA_ROOT`, ports 18601/18602, `--dry-run`): Control API answered 3.9 s
  after launch; a second instance on the same port exited 1 with CRITICAL and did not touch
  `daemon.json`; SIGTERM tore down cleanly and wrote `state: stopped`.
- `make local-ci`: see the PR.

## Defaults and behavior
No setting defaults changed. Behavior changes: ports open before engine warm-up; the daemon exits
1 when the Control API can't bind or `start()` fails; warm engines are rebuilt after a cycle leaves
threads behind (the HMM warm fit is discarded only then); periodic checks run off the timer thread;
Trends covers the full tracked universe (more terms); deleted store keys revert live;
`CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` is now listed `restart_required` for the in-process path.

## Known limits
- `shutdown()` can return while the final run-history write is still in progress (its thread is a
  daemon thread; `os._exit` follows). The record is in memory and the write is best-effort.
- `ml/models/sf_garch_lstm.py` (metrics API only, not the daemon) still imports `cnn_lstm_worker`
  in its own process on first use; noted in `docs/known_issues/cnn_lstm_tf_deadlock.md`.
