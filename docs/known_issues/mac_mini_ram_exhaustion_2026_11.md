# Mac mini ran out of RAM: test suites, builds and agent sessions at once (2026-11-25)

**Status:** Mitigated (2026-11-25). Safeguards are in `local_ci.py`, the nightly timer and the daemon,
and the headless agent sessions were moved to the cloud. The policy side (what runs on the Mac at
all) is in project memory and below.

## What happened

On 2026-11-25 the Claude desktop app on the operator's Mac mini (16 GB RAM, 10 cores, 6 GB swap)
crashed from running out of memory. Running at the same time were full `make local-ci` runs
(pytest-xdist over about 19,950 tests), webapp builds, the trading daemon with its forecasting
models, and several Claude sessions.

A read-only look later that afternoon showed the machine still on the edge:

| Signal | Value | What it means |
|---|---|---|
| `kern.memorystatus_vm_pressure_level` | 2 ("warn") | The kernel is compressing and swapping. At 4 ("critical") it starts killing apps. |
| `vm.swapusage` | 5.5 of 6.0 GB used | Swap is nearly full, and about 1M pages had been written out since boot. |
| headless `claude -p` sessions | 8 (about 1.3 GB, plus their node and npm helpers) | Cloud-credit buildout waves launched with `nohup` into `.claude/worktrees/credits-*` |
| one of them | `pytest -n 3` over the whole offline suite, 3 workers at 0.3 to 0.7 GB each and growing | It bypassed the `local_ci.py` suite lock, so nothing stopped a second suite from starting beside it |
| daemon RSS | 0.57 GiB (2 min after a restart) | Not the culprit |

The sessions were backed up to GitHub branches, stopped, and handed to cloud sessions (handoff:
`/mnt/project-files/mac-to-cloud-handoff/buildout_sessions_moved_2026_11_25.md`). Memory pressure
went back to "normal" within minutes.

## Root cause

There was no single bug. No layer looked at the whole machine:

1. **The suite lock only sees its own kind.** `local_ci.py`'s machine-wide `fcntl` lock serializes
   `local_ci.py` suites. A bare `pytest -n 3`, a vitest run or `npm run build` never takes it.
2. **`--workers auto` handed every free byte to xdist.** It sized workers as
   `available / 1.25 GiB` with no reserve. Whatever ran next (a daemon cycle, a new agent session)
   had nothing left, and xdist workers *grow* during a run (see the measurements), so a count that
   fit at start-up did not fit 5 minutes later.
3. **Nothing reacted mid-run.** Once a suite started, it ran to the end even if the machine was
   swapping itself to death.
4. **The nightly timer (installed 2026-11-25, `com.investyo.nightly-local-ci`, 22:30)** would have
   added a full suite every night with no check of what else was running.
5. **The daemon never reported its own memory**, so a slow leak would have shown up only as a
   crash.

## Measurements (cloud container, 2026-11-25)

The `-m "not network"` suite (19,953 tests; the nightly suite minus about 50 network tests), run from
a clean checkout in a 4-core, 15 GiB Linux container with the same thread caps as `local_ci.py`
(`OMP/OPENBLAS/MKL_NUM_THREADS=1`). It was sampled every 0.5 s by a harness that summed the RSS of
the whole pytest process tree and tracked the system's `total - available`. "System used" is the
honest number: summed RSS double-counts pages that forked workers share.

| xdist workers | wall time | peak system used (above idle) | peak tree RSS (sum) | largest single process |
|---:|---:|---:|---:|---:|
| 2 | 668 s | **3.7 GiB** | 4.5 GiB | 1.8 GiB |
| 4 | 361 s | **5.5 GiB** | 6.8 GiB | 1.6 GiB |
| 6 | 344 s | **6.8 GiB** | 8.4 GiB | 1.6 GiB |

Used memory at 25/50/75% of each run (GiB): n=2: 2.4/3.0/3.3 · n=4: 3.4/3.9/4.9 · n=6: 4.5/5.2/6.3.

How to read it:

- **Memory is roughly `2 GiB + 0.8 GiB × workers`.** The fixed part is the controller, the test
  subprocesses and the imports every worker repeats (pandas, LightGBM, statsmodels and more). Each
  worker adds about 0.8 GiB on average, and a single worker can reach 1.6 to 1.8 GiB.
- **Workers grow over the run.** xdist keeps each worker alive for the whole session, so imports,
  module caches and fragmented heaps add up. Peak memory comes near the *end*, not at start-up.
  That is why checking free memory only once, at the start, is not enough.
- **Past the core count, workers buy nothing and cost memory.** On 4 cores, 6 workers were 5%
  faster than 4 but used 1.3 GiB more. 2 workers took 1.85x as long as 4 and saved 1.8 GiB.
- On the Mac, psutil's `available` is about 4 to 5 GiB in normal use (it counts free plus inactive
  pages; macOS keeps RAM full of cache on purpose). A 4-worker suite (about 5.5 GiB) therefore does
  not fit next to the usual load, and a 2-worker one (about 3.7 GiB) fits only when the Mac is
  quiet. At night a suite has no deadline, so speed matters little there.

Failures in these runs were unrelated to memory. 4 `tests/test_gemini_live_chat.py` tests fail on
a clean `origin/main` in this container too (an environment difference). The settings-census and
`env_io` classification tests failed only because this change's new settings were added mid-run;
both are fixed in this change.

## Fix

`shared/memory_guard.py` (new; stdlib plus psutil, never raises, never imports `settings`) holds
the probes: a `MemorySnapshot` (available, total, swap, macOS pressure level), `find_heavy_jobs`
(a pytest, vitest, `vite build`, `npm run build`, `tsc -b` or `local_ci.py` process tree outside our
own) and `headroom_problem`. A value it cannot read is `None`, never 0 (CONSTRAINT #4).

`scripts/local_ci.py`:

- `--workers auto` now keeps `RESERVE_GIB` (3 GiB) free for the rest of the machine before sizing
  workers at 1.25 GiB each. `--max-workers N` caps auto.
- **Mid-run guard** (`--abort-below-gib`, default 1.0; 0 turns it off): every 5 s while a step runs,
  if free memory stays below the floor, or macOS pressure is critical, for 3 samples in a row, the
  step's whole process group is killed. The step is reported ERROR "aborted to protect the machine",
  and the later steps are skipped. A memory probe that fails never aborts a run.
- **Precheck** (`--precheck-gib F`, off by default; `--precheck-wait S`): before anything runs, it
  requires F GiB available, pressure "normal" and no other heavy job. Otherwise it looks again every
  minute until the wait runs out, then exits `75` (`EX_DEFERRED`) having run nothing.

`scripts/nightly_local_ci.sh` passes `--max-workers 2 --precheck-gib 5 --precheck-wait 3600`, each
overridable with `NIGHTLY_CI_MAX_WORKERS`, `NIGHTLY_CI_MIN_FREE_GIB` and
`NIGHTLY_CI_PRECHECK_WAIT_SECONDS`. A deferred night writes `exit=deferred` to `last_status` and
exits 0. It is not a red run, but several in a row mean the full suite is not being checked.

`desktop/daemon_runtime.py::OrchestratorDaemon.maybe_warn_on_memory()` (behind
`DAEMON_MEMORY_GUARD_ENABLED`, default on) logs `Daemon memory (<context>): RSS …; … available,
pressure …, swap …` after every cycle and on each timer wake. It sends a `WARNING` alert
(`dedup_key="daemon_memory"`) above `DAEMON_MEMORY_WARN_RSS_GB` (4.0), below
`DAEMON_MEMORY_WARN_AVAILABLE_GB` (1.0), or at critical pressure. It is read-only and never restarts
the daemon, like the stall watchdog.

Tests: `tests/test_memory_guard.py`, `tests/test_local_ci_memory_guard.py`,
`tests/test_daemon_memory_guard.py`, plus the changes to `tests/test_local_ci.py` (reserve) and
`tests/test_nightly_local_ci_schedule.py` (wrapper arguments, deferred status).

### Follow-up: slow cycles while the Mac swaps (2026-12-22)

Three daemon cycles on 2026-12-22 took 1062 s (14:15 ET), 892 s (16:12) and 1539 s (17:23); the
normal median is 349 s. Every phase slowed together, swap was at 6.4 to 10.1 GiB, and the daemon's
RSS after those runs was only 0.19 to 0.25 GiB: macOS had paged it out, so each phase waited for
its own memory to come back. A *small* RSS on a slow cycle is a sign of that, not of a lean daemon.

Which apps filled the memory that afternoon was never recorded. A read-only look the next morning
found browsers at 7.1 GiB, the Claude app and CLI sessions at 3.1 and everything Stockpy at 2.2
(sizes include compressed pages). That points at the other apps, but it does not prove what ran then.

So the daemon now logs `Memory by app (<context>), compressed pages included: …` beside its
`Daemon memory` line, and the memory alert names the biggest users
(`shared/memory_guard.py::top_memory_users`). It reads `top`'s MEM column, not RSS, because RSS
leaves out exactly the pages that were compressed or swapped, and psutil cannot read other users'
processes on macOS. Names are the app or script only, never the command line's arguments.

## Policy (not code)

- Headless `claude -p` waves, full test suites and webapp builds run in **cloud sessions**, not on
  the Mac. The Mac keeps the daemon, the operator's own 1 or 2 agents, and light git and restart
  steps.
- Before any Mac job, check `sysctl -n kern.memorystatus_vm_pressure_level` (1 is fine) and
  `sysctl vm.swapusage`.

## Not covered (disclosed)

- A bare `pytest -n 8` started by hand or by an agent still runs unguarded. The mid-run guard lives
  in `local_ci.py`, and the precheck only keeps the *nightly* run from piling on. Putting a guard in
  the root `conftest.py` would touch shared test infrastructure; it is a possible follow-up.
- Swap use is reported but never acted on. macOS keeps swap allocated long after the pressure ends,
  so it is a poor trigger.
- The 1.25 GiB-per-worker sizing is a mean. One worker can briefly reach about 1.8 GiB, and the
  3 GiB reserve plus the mid-run guard cover that.
