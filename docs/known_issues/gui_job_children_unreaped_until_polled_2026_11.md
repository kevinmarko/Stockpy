# Webapp job children stay `<defunct>` until the job is polled (2026-11)

**Status: fixed in code (2026-11-21, PR `fix-gui-job-reap-and-replay-window`). Needs a daemon restart to take effect.**

## Symptom
A full `refresh_validations` started from the webapp's Commands screen at 14:02 on 2026-11-21 (pid 12702, child of the orchestrator daemon, pid 296) finished at 16:44. It then stayed `<defunct>` in `ps`. Anything that checked liveness by pid saw a finished job as still running: `kill -0`, `pgrep` and `shared/orchestrator_runner.py::_pid_alive`. A shell loop waiting for the refresh to finish before starting the next validation run waited forever.

## Root cause
Every launcher in `shared/orchestrator_runner.py` returns a `RunHandle` holding the child's `Popen`. The child was reaped only when `RunHandle.is_running()` / `returncode()` called `Popen.poll()`, and that happens only when the Pilots/Control API's job status or list is requested (`api/_jobs.py`). With no webapp open, nothing polls, so the child stays a zombie until the next request or a daemon restart.

There was no file-descriptor leak. The parent's copy of each job log is closed when its launcher returns (`lsof` on the daemon showed no `gui_commands` handles).

## Fix
`RunHandle.__post_init__` starts one daemon thread per real subprocess child, `_reap_on_exit`, which calls `Popen.wait()`. The child is reaped the moment it exits.
- `Popen` caches the return code, so `is_running()` and `returncode()` give the same results as before.
- `wait()` and `poll()` share the Popen's own lock.
- The reaper only touches real `subprocess.Popen` objects (the class captured at import). Daemon-backed handles, handles without a `Popen` and test doubles are left alone.
- It never raises.

Tests are in `tests/test_orchestrator_runner.py` (reaping without polling, no reaper for daemon, Popen-less or double handles, tolerance of a failing `wait`).

## Rollout
The daemon must be restarted to load the fix (`docs/RUNBOOK.md`; `launchctl kickstart -k`). The existing zombie disappears on that restart or on the next job poll.
