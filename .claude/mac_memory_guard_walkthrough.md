# Mac memory guard: walkthrough (2026-11-25)

**Task:** after the Claude app on the 16 GB Mac mini crashed from running out of RAM, keep it from happening again. The full write-up is in `docs/known_issues/mac_mini_ram_exhaustion_2026_11.md`.

## Plan, as built
1. **Measure.** Ran the `not network` suite in a cloud container at 2, 4 and 6 xdist workers, sampling memory every 0.5 s. Peak system memory used was 3.7, 5.5 and 6.8 GiB. That fits about 2 GiB plus 0.8 GiB per worker, and the workers keep growing during the run.
2. **Probes.** `shared/memory_guard.py` reads available memory, the macOS memory-pressure level and swap use, and finds other heavy jobs (pytest, vitest, builds) outside its own process tree.
3. **local_ci.py.** `--workers auto` now keeps a 3 GiB reserve. Also new: `--max-workers`, a mid-run abort (`--abort-below-gib`, default 1 GiB, on for every run) and a start gate (`--precheck-gib` / `--precheck-wait`) that exits 75 when the machine is busy.
4. **Nightly timer.** Runs with 2 workers, starts only when 5 GiB is free and nothing else heavy is running, and waits up to an hour for that. If it never gets there, the run is recorded as `exit=deferred`.
5. **Daemon.** `maybe_warn_on_memory` logs the daemon's RSS and the host's memory every cycle and alerts on high values. It only reads and alerts.
6. **Docs.** Updated the RUNBOOK §5.1b, the known-issue write-up and index row, the architecture docs (observability, testing), and the CLAUDE.md/AGENTS.md command note.

## Verification
- Targeted tests: `tests/test_memory_guard.py`, `tests/test_local_ci_memory_guard.py`, `tests/test_daemon_memory_guard.py`, `tests/test_local_ci.py`, `tests/test_nightly_local_ci_schedule.py`, and the daemon, control API, env_io, settings census and liveness, keysets, agent docs sync, bootstrap, timeouts, global-cache and tunables tests: 843 passed, 1 skipped.
- `local_ci.py --profile quick`: all steps passed.
- Checked by hand with the real probes: `--precheck-gib 999` deferred and ran nothing; `--precheck-gib 2` passed the gate and ran the step.

## Defaults changed (git pull changes behaviour)
- `--workers auto` keeps a 3 GiB reserve, so it picks fewer workers than before on the same free memory.
- `--abort-below-gib 1` is on for every `local_ci.py` run.
- The nightly run uses 2 workers and a 5 GiB start gate.
- `DAEMON_MEMORY_GUARD_ENABLED` defaults to true. It is read-only and never restarts anything.
