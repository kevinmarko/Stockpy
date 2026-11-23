# A test run inherited the live OUTPUT_DIR and overwrote the daemon's daemon.json (2026-11)

**Status:** Fixed in code (2026-11-23, test-only). The live `daemon.json` on the operator's Mac
stays wrong until the next daemon restart rewrites it; restarting is the operator's call.

## What was seen
On 2026-11-23 the Mac preflight printed two contradictory lines:

- `heartbeat_fresh` FAIL: heartbeat 1990 h old.
- `single_daemon_process` found one running daemon, pid 3215, started at 09:32 local time.

`heartbeat_fresh` softens to a warning only when `_daemon_confirmed_alive()` reads
`OUTPUT_DIR/daemon.json` and finds that pid alive. The live file read:

```json
{"pid": 22579, "state": "stopped", "interval_seconds": 60,
 "started_at": "2026-11-23T15:34:30.765082+00:00",
 "stopped_at": "2026-11-23T15:34:30.766737+00:00",
 "port": 1, "pilots_api_port": null}
```

No real daemon writes that file:

- **Port 1** is the root `conftest.py`'s fixture value for `ORCHESTRATOR_API_PORT`.
- **Lifetime of 1.6 ms.** It started and stopped almost at once.
- **Interval 60.** That is `run_forever(60)` from `tests/test_orchestrator_daemon.py`.

Pid 22579 was a pytest worker. It ran an hour after pid 3215 started, and it replaced the real
daemon's startup record.

## Root cause (two layers)
1. **The conftest trusted any inherited `OUTPUT_DIR`.** The root `conftest.py` set `OUTPUT_DIR` to a
   temp dir only when the environment had none.
   - The daemon, `api/pilots_api.py`, `api/data_api.py`, `investyo_mcp_server.py` and some `engine/*`
     modules call `load_dotenv(ENV_PATH, override=False)`. That exports `.env`'s
     `OUTPUT_DIR=/Users/…/.stockpy_local/output` into their own `os.environ`.
   - A pytest they spawn inherits it. Two examples: `shared/orchestrator_runner.py::launch_pytest` (the
     webapp's "run tests" button) and the MCP tool `run_platform_tests`, both of which pass
     `os.environ` on.
   - The conftest then took the inherited value as an explicit choice and kept it, so tests wrote
     into the live directory. That is the same failure as
     [`output_dir_test_contamination_2026_10.md`](output_dir_test_contamination_2026_10.md), reached
     by a different route.

   Which launcher ran at 10:34 was not pinned down. The fix does not depend on it.
2. **A test whose patch never took effect.**
   `TestControlApiStartupShutdown::test_control_api_teardown_runs_even_if_terminal_write_raises`
   meant to make the terminal `daemon.json` write fail by patching `Path.replace`. But
   `reporting/atomic_write.py::atomic_write_json` renames with `os.replace`, so the patch did
   nothing: both writes succeeded and left a real `daemon.json` in whatever `OUTPUT_DIR` was. The
   test still passed because it only asserted shutdown behaviour.

Reproduced in the container. With the old code, running `tests/test_orchestrator_daemon.py` with
`OUTPUT_DIR` pointing at a scratch "live" dir left a `daemon.json` with `port: 1`,
`state: stopped` and the worker's pid. With the fix the dir stays empty.

## Fix
- **`conftest.py`:** an inherited `OUTPUT_DIR` is kept only when its last path component starts
  with `stockpy_test_output_`, the prefix of the temp dirs the conftest itself creates. That is the
  xdist case: workers inherit the controller's temp dir and must share it. Any other value is
  replaced with a fresh temp dir. This matches how `LOCAL_DATA_ROOT` is already handled (always
  overridden).
- **`tests/test_orchestrator_daemon.py`:** the test now patches `os.replace` in
  `reporting.atomic_write`, which is what really fails the write. It runs against its own
  `TemporaryDirectory` as `settings.OUTPUT_DIR` and asserts that no `daemon.json` is left behind
  and that the failing rename was attempted at least twice.

## Clean-up / operator action
- The live `daemon.json` corrects itself the next time the daemon starts. Until then preflight's
  `heartbeat_fresh` stays a FAIL instead of a warning, and anything else that reads `daemon.json`'s
  pid or port sees the test values.
- Nothing else was found overwritten. Other files a test run could have touched are listed in the
  2026-10 write-up; each is rewritten by the next daemon cycle.
- A worktree on pre-fix code still leaks if pytest is launched from a process that loaded `.env`.
  Pull this change.
