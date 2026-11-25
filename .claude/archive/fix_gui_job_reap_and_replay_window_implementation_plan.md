# Fix the two open issues from this session: un-reaped job children, and the replay's closes-window contract

## Context

You asked to fix all the issues found. Two are still real:

1. **Finished webapp jobs stay zombies until someone polls them.**
   - The 14:02 `refresh_validations` job (pid 12702, child of the daemon pid 296) finished at 16:44 and stayed `<defunct>`.
   - Cause: `shared/orchestrator_runner.py`'s launchers keep a `Popen`, and the child is only reaped when `RunHandle.is_running()` / `returncode()` calls `poll()`. That happens only when the API's job status or list is polled (`api/_jobs.py`).
   - Effect: with no webapp open, the child is never reaped. Anything that checks liveness by pid sees a finished job as alive, including `_pid_alive` for reconstructed handles, `kill -0` and `pgrep`. That is what hung my wait loop for the ablation run.
   - Checked and not a problem: there is no fd leak. The parent's copy of each log file closes when its launcher returns; `lsof` on the daemon shows no `gui_commands` handles.
2. **Code-review nit, previously skipped.** The fast `build_dynamic_schedule` picks the closes window by normalized date. The old code sliced raw labels (`closes.loc[lo:d]`). The two diverge only if the closes index carries a time of day, which the one caller never passes: it uses `panel.common_index`, which is daily dates. Make that an explicit fail-closed contract instead of an unstated assumption.

## Changes (one PR, `fix-gui-job-reap-and-replay-window`)

**1. `shared/orchestrator_runner.py`: reap every subprocess child as soon as it exits.**
- Add `RunHandle.__post_init__`. When `backend == "subprocess"` and `_popen` is set, it starts one daemon thread, `_reap_on_exit(popen)`. The thread calls `popen.wait()` inside try/except (never raises; CONSTRAINT #6) and logs the exit code at DEBUG.
- **Why this works:** `Popen` caches `returncode` once reaped, so `is_running()` and `returncode()` keep their current results.
- **Why it's safe:** `wait()` and `poll()` already serialize on `Popen._waitpid_lock`.
- **Coverage:** one place covers all 9 launchers that build a handle with `_popen=popen`. Daemon-backed handles and reconstructed handles without a `Popen` are untouched.
- **Test doubles:** they may lack `wait()`, so the thread guards with `getattr(popen, "wait", None)`. Nothing changes for them.

**2. `validation/dynamic_weights_replay.py::build_dynamic_schedule`: closes must be daily dates.**
- Raise `ValueError` if the normalized closes index differs from the raw one, i.e. any time-of-day or timezone. Do the same for the panel dates.
- This is the same fail-closed style as the misaligned-frame check added in #1271.

## Tests

`tests/test_orchestrator_runner.py`:
- **Reaping:** a real short child (`sys.executable -c "pass"`) wrapped in a `RunHandle` with `_popen`. Within a bounded wait (≤5 s, polling `os.waitpid(pid, WNOHANG)` semantics through `ps`, or more simply by asserting `popen.returncode is not None` without anyone calling `poll()`), the child is reaped and `is_running()` is False with `returncode() == 0`.
- **No reaper thread** for a daemon-backed handle, or for a handle without a `Popen`.
- **A fake popen** without `wait` does not crash.

`tests/test_signal_replay_weighting_family.py`:
- an intraday-timestamp closes index raises;
- a midnight index still works (the existing tests cover this).

## Verification

- Targeted: `tests/test_orchestrator_runner*.py`, `tests/test_jobs_redaction.py`, `tests/test_ai_control_center.py` and the weighting file.
- Then ruff, `make ci` and `make local-ci --profile quick`, with the table in the PR.
- **Live:** after merging, restart the daemon (`launchctl kickstart -k`, the documented restart). The fix only takes effect then. The existing zombie 12702 is collected either when the daemon restarts or on the next job poll.

## Docs

- A known-issue doc, `docs/known_issues/gui_job_children_unreaped_until_polled_2026_11.md`, plus its README index entry.
- Architecture note in `docs/architecture/webapp-and-gui.md` (the `shared/orchestrator_runner` bullet).
- PR artifacts `.claude/fix_gui_job_reap_and_replay_window_{implementation_plan,task,walkthrough}.md`.
