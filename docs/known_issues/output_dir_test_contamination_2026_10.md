# Test suite wrote into the live OUTPUT_DIR (2026-10)

**Status:** Fixed (2026-10-05); reopened and fixed again (2026-11-23, see below).

## What happened
The root `conftest.py` isolated the SQLite stores and the runtime-flags store, but not `OUTPUT_DIR` (`~/.stockpy_local/output`). Tests that write through default `OUTPUT_DIR` paths therefore wrote into the operator's live output directory on every run, from every worktree. One controlled run touched:

- `queue_sources/advisory.json`: replaced with an empty `targets: []`. That afternoon (16:27 ET) it overwrote `main.py`'s real 08:47 ET advisory source. The step-5 shadow comparison then showed all 23 advisory targets as "only in shadow".
- `risk_gate_blocks.jsonl` (appended fake AAPL/NVDA blocks), `progress.json`, `daemon.tmp`, `watch_state.json`, `dead_letter.json`, `last_data_refresh.txt`, `llm_status.json`, and the HTML dashboards / `artifacts/`.

`execution_queue.json`, the real Robinhood queue, was not overwritten in that run.

## Fix
At import time the root `conftest.py` sets the `OUTPUT_DIR` environment variable to a fresh temp dir, before any platform module is imported. (Until 2026-11-23 it kept a value the shell already set; see the recurrence below.) Real environment variables take top precedence (`settings.py`). This covers `settings.OUTPUT_DIR` and every module-level path derived from it at import.
- `tests/test_output_dir_test_isolation.py` pins this, including a default `write_advisory_source` call.
- Three tests in `tests/test_robinhood_execution_panel.py` that asserted the literal folder name `output` now compare against the resolved `settings.OUTPUT_DIR`.

## Clean-up
The files above are rewritten by the next daemon or `main.py` cycle. The exception is `risk_gate_blocks.jsonl`, an append-only log that keeps the fake rows; treat AAPL/NVDA `strategy_id=advisory` rows in it with suspicion. The real advisory source is rewritten by `main.py` at 08:45 ET on the next weekday.

Worktrees still on pre-fix code keep writing into the live dir when their tests run, until they pull this change.

## Recurrence (2026-11-23): `make local-ci` passed the real folder in

**What happened.** The 2026-10-05 fix kept any `OUTPUT_DIR` already in the environment. `make local-ci` runs `scripts/local_ci.py`, which calls `scripts/_bootstrap.py::bootstrap()`, which loads `.env` into its own process environment. The operator's `.env` names the real `OUTPUT_DIR` (and `LOCAL_DATA_ROOT`), and the pytest that `local_ci.py` launches inherits both. Conftest replaced `LOCAL_DATA_ROOT` with a temp dir but kept `OUTPUT_DIR`, so every `make local-ci` run from a checkout with a `.env` ran on a fresh temp paper account while writing into `~/.stockpy_local/output`. A plain `pytest` run was not affected, which is why it went unnoticed.

**Visible symptom.** `tests/test_advisory_only.py::test_execute_broker_orders_does_not_log_quarantine_when_flag_disabled` (and other tests that call the real `main_orchestrator._execute_broker_orders`) recorded the fresh paper account's $100,000 starting cash as today's `start_of_day_equity.json`. The live daemon then measured its ~$94.6k account against $100,000, saw a -5% "daily loss" and the risk gate blocked every buy. A stack-trace probe counted 197 writes to the live file across two `make local-ci` runs and 0 across the same suite run with plain `pytest`. The same runs also rewrote `queue_sources/advisory.json`, `daemon.json`, `progress.json`, `dead_letter.json`, the dashboards, `fmp_plan_skips.json` (fake plan-skip latches from test processes) and appended to `risk_gate_blocks.jsonl`.

**Fix.** The root `conftest.py` now always overrides `OUTPUT_DIR` (and removes the temp dir at exit), exactly as it already did for `LOCAL_DATA_ROOT`. `tests/test_output_dir_test_isolation.py::test_inherited_output_dir_is_not_honored` starts a child pytest with `OUTPUT_DIR` pointing at a sentinel folder and asserts the folder stays empty; it fails on the old conftest. The existing check also compares against `~/.stockpy_local/output` directly, since under pytest `LOCAL_DATA_ROOT/output` is itself a temp path.

**Clean-up done that day.** `start_of_day_equity.json` deleted (the daemon re-records it on its next cycle); the 20 test latches removed from `fmp_plan_skips.json` (backup `fmp_plan_skips.json.bak-20261123-sodhunt`). Other files are rewritten by the next cycle or daemon start. `risk_gate_blocks.jsonl` keeps the appended rows, as before.

Worktrees still on older code keep writing into the live dir under `make local-ci` until they pull this change.
