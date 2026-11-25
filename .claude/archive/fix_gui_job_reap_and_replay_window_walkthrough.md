# Fix GUI job reaping and the replay date contract — walkthrough

**1. Un-reaped job children.**
- The 14:02 webapp `refresh_validations` (pid 12702) finished at 16:44 but stayed `<defunct>` under the daemon.
- `shared/orchestrator_runner.py` reaped a child only when the API polled the job. With no webapp open, nothing polled it, so every pid-based check (`kill -0`, `pgrep`, `_pid_alive`) saw a running job.
- **Fix:** `RunHandle.__post_init__` starts a daemon thread that `wait()`s on each real `subprocess.Popen` child.
  - `Popen` caches the code, so `is_running` and `returncode` behave as before.
  - It applies to real children only, so test doubles and daemon-backed handles are untouched.
- There was no fd leak.
- The live daemon needs a restart to load the fix.

**2. Replay date contract** (review nit from #1271):
- **Why it matters:** the fast `build_dynamic_schedule` compares dates normalized, while the code it replaced sliced raw labels. The two agree only for tz-naive midnight dates, which is what the one caller passes.
- **Fix:** non-midnight or tz-aware panel or closes dates now raise instead of silently diverging.

**Tests:**
- `tests/test_orchestrator_runner.py`, 3 new tests. One real child is reaped without anyone calling `poll()`, and `os.waitpid` confirms no zombie is left.
- `tests/test_signal_replay_weighting_family.py`, 2 new parametrized cases.
