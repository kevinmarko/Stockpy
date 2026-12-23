# Memory by app log: implementation plan

**Problem.** Three daemon cycles on 2026-12-22 were 2.5 to 4.4 times slower than normal while the Mac
was swapping. The log had the daemon's own memory and the host's totals, but not which apps held the rest.

**Change.** `shared/memory_guard.py::top_memory_users()` groups macOS `top` output by app.
`OrchestratorDaemon.maybe_warn_on_memory()` logs it on its own line and adds it to the alert text.
Same switch (`DAEMON_MEMORY_GUARD_ENABLED`, default on); no new setting. Read-only, about 0.5 s
twice a cycle: on the background check thread at each wake, and on the run thread after the cycle.

**Not changed.** Trading, signals, sizing, thresholds, and the `Daemon memory` line that tools parse.

**Tests.** `tests/test_memory_guard.py`, `tests/test_daemon_memory_guard.py`.

**Docs.** `docs/known_issues/mac_mini_ram_exhaustion_2026_11.md`, `docs/RUNBOOK.md` §5.1b,
`docs/architecture/observability-and-apis.md`.
