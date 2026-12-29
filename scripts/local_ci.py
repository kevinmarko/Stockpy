#!/usr/bin/env python3
"""Run, on this machine, the checks GitHub Actions used to run.

GitHub Actions is no longer used for this repo (operator decision, 2026-10-29), so
nothing outside the working tree checks a change before it is merged. This script is
the replacement: it runs the same commands the old workflows ran, one after another,
and prints a pass/fail table. It is a convenience wrapper, not a new gate: every step
is a command you could type yourself, and ``--list`` shows exactly which.

The workflow files themselves were deleted on 2026-10-30 (operator decision). The
"was" column below names them as they were; the last copy of each is in the parent of the
commit that deleted it, e.g. ``git show "$(git log --diff-filter=D -1 --format=%H --
.github/workflows/ci.yml)^:.github/workflows/ci.yml"``.

What each step reproduces (in the order they run: seconds-long steps first, so a typo or a
missing ``node_modules`` is reported before the ~10-minute suites start)
-------------------------
    step              was (workflow / job)                      command
    ----------------  ----------------------------------------  --------------------------------
    lint              ci.yml / test shard 1 / Lint (ruff)       ruff check . --select=F821,...
    webapp-typecheck  ci.yml / webapp (Pilots PWA)              npm run typecheck
    webapp-test       ci.yml / webapp (Pilots PWA)              npm run test
    webapp-build      ci.yml / webapp (Pilots PWA)              npm run build:bundle (typecheck is its own step)
    bandit            ci.yml / bandit (SAST)                    bandit -r . -x ... -ll -ii (agent worktrees excluded)
    ml-audit          ml_leakage_audit.yml                      stockpy_codebase_auditor.py
    ml-lookahead      ml_leakage_audit.yml                      pytest <3 leakage test files> (quick)
    pip-audit         ci.yml / security (pip-audit)             pip_audit_gate.py (dated exceptions); also nightly
    offline           ci.yml / test shards 1-4                  pytest -m "not network and not slow"
    coverage          ci.yml / test (offline suite)             coverage report  (fail_under in .coveragerc)
    slow              ci.yml / test (slow suite)                pytest -m "slow and not network"
    nightly           nightly.yml                               pytest (no marker filter)
    nightly-coverage  (none: added 2026-12-26)                  coverage report on the nightly run

Deliberately NOT reproduced
---------------------------
* CodeQL (a GitHub-hosted analysis) and
  ``auto-update-pr-branches.yml`` (a GitHub-only branch updater) have no local form.
* Sharding. One machine runs the whole offline suite in one go, so the 4-way shard
  splitter (``scripts/ci_shard.py``) and its duration map were deleted with the workflows.
* ``npm ci``. The webapp steps need ``webapp/node_modules``; without it they are an ERROR
  (with the command that fixes it) before anything else runs, never a skip.

Fail-closed behaviour
---------------------
A step whose tool is missing, whose command cannot start, or that exceeds its timeout is
an ERROR/TIMEOUT, never a skip. The only legitimate skips are shown with their reason:
``--skip``/``--no-coverage`` (you asked), an unmet dependency (``coverage`` when ``offline``
did not pass, or ``nightly-coverage`` when ``nightly`` did not finish, in THIS run: a
``.coverage`` file left by an earlier run is not evidence), and
the path-gated ML-leakage steps when git says nothing watched changed (and when git cannot
say, they RUN).

One suite at a time, machine-wide
---------------------------------
The multi-worker pytest steps (``ml-lookahead``, ``offline``, ``slow``, ``nightly``) take an exclusive lock
(``<LOCAL_DATA_ROOT>/locks/local_ci_suite.lock``, an ``fcntl`` lock the OS releases if the
holder dies) before they start, and hold it until the run ends. Two suites at once on the
16 GB Mac swapped or got workers killed; sessions used to queue with ``while pgrep ...;
sleep`` loops, which race. Now a second run simply waits (printing who holds the lock) or,
with ``--no-wait``, reports ERROR at once. The seconds-long steps run before the lock.

Worker count
------------
``--workers auto`` (default) picks the xdist worker count AFTER the lock is held, from free
memory (``PER_WORKER_GIB`` per worker, measured 0.35-1.0 GB RSS) and cores (one left free),
capped at ``MAX_AUTO_WORKERS``. ``-n auto`` used one worker per core whatever the memory,
which is why sessions pinned ``PYTEST_XDIST_AUTO_NUM_WORKERS=3``; with the lock guaranteeing
one suite at a time, a quiet machine can use more. ``--workers N`` pins it.
Auto keeps ``RESERVE_GIB`` free for everything else on the machine (the daemon, the Claude app,
editors) and ``--max-workers N`` caps it (the nightly timer passes a cap).

Memory guard (2026-11-25, after the Mac mini's Claude app crashed out of RAM)
------------------------------------------------------------------------------
* ``--abort-below-gib F`` (default ``DEFAULT_ABORT_BELOW_GIB``; 0 turns it off): while any step
  runs, free memory is sampled every few seconds; if it stays below F GiB, or macOS reports
  *critical* memory pressure, for several samples in a row, the step's whole process group is
  killed and reported ERROR ("aborted to protect the machine"), and no later step starts. A red
  CI run is cheap; a Mac that starts killing apps (or the trading daemon) is not.
* ``--precheck-gib F`` (off by default; the nightly timer uses it): before anything runs, require
  F GiB available, normal memory pressure and no other heavy job (a pytest suite, vitest or a
  webapp build outside this run, see ``shared/memory_guard.py``). ``--precheck-wait S`` retries
  every minute for up to S seconds; if the machine never frees up, nothing runs and the exit
  code is ``EX_DEFERRED`` (75). The suite lock only sees other ``local_ci.py`` runs; this check
  also sees an agent's bare ``pytest -n 3``.

Thread cap for parallel steps
-----------------------------
The ``offline``, ``slow`` and ``nightly`` steps fan out across pytest-xdist workers and run under
``env OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 OMP_THREAD_LIMIT=1`` (see
``XDIST_ENV``): without it LightGBM starts one OpenMP thread per core in every worker, and
OpenBLAS/MKL one BLAS thread per core, which oversubscribes the CPUs; training calls stall or
crash workers. This was reproduced on a clean ``origin/main`` and is why a plain ``-n auto`` run
could not finish on a 4-core machine (the offline suite stalled at 44% after 20+ minutes uncapped
and passed in 7m26s capped). ``OMP_THREAD_LIMIT`` alone does not cap OpenBLAS's own pool. The
root ``conftest.py`` sets the same four variables (``setdefault``) for runs that bypass this
script. It changes thread counts only, not which tests run.

Each step runs in its own process group; a timeout or Ctrl-C terminates the whole group, so no
xdist or vitest worker outlives its step (they used to, holding memory for the next run).

The summary names the commit, tree and interpreter that were tested, so a pasted table can be
matched to the code it covers.

Exit codes: 0 every selected step passed or was legitimately skipped; 1 at least one
step failed, errored or timed out; 2 bad usage; 75 deferred by ``--precheck-gib`` (nothing ran).

Examples::

    python scripts/local_ci.py --list
    python scripts/local_ci.py --profile quick           # everything except the long suites
    python scripts/local_ci.py --only lint,ml-audit      # just those steps
    python scripts/local_ci.py --no-coverage --fail-fast # the full set, without coverage
    python scripts/local_ci.py --workers 4 --no-wait     # pin workers; don't queue behind another run
    python scripts/local_ci.py --profile nightly --max-workers 2 --precheck-gib 5 --precheck-wait 3600
    make local-ci ARGS="--profile quick"
"""

from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import os
import shutil
import signal
import subprocess
import sys
import sysconfig
import time
from dataclasses import dataclass, replace
from pathlib import Path
from collections.abc import MutableMapping
from typing import Callable, Optional, Sequence, TextIO

REPO_ROOT = Path(__file__).resolve().parent.parent

# `python scripts/local_ci.py` puts scripts/ on sys.path[0], not the repo root, so
# `from scripts._bootstrap import bootstrap` (see _entrypoint) would not resolve.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PASS, FAIL, ERROR, TIMEOUT, SKIPPED = "PASS", "FAIL", "ERROR", "TIMEOUT", "SKIPPED"
BAD_STATUSES = frozenset({FAIL, ERROR, TIMEOUT})

PROFILES = ("pr", "quick", "nightly")

# Paths that gate the ML-leakage steps; copied from ml_leakage_audit.yml's `paths:` filter.
# fnmatch's `*` also matches `/`, so "ml/*" covers everything below ml/.
ML_WATCHED_PATHS = (
    "ml/*",
    "sizing/*",
    "scripts/*forecast_backfill*",
    "forecasting_engine.py",
)

# ./.claude/worktrees: agent worktrees are full copies of the repo (often another branch); scanning them
# fails bandit on code that is not this tree (2026-11-15: all 65 findings came from five finished
# agent worktrees, none from the repo itself).
BANDIT_EXCLUDES = "./tests,./webapp,./.venv,./node_modules,./legacy,./.claude/worktrees"
# Pinned so a new upstream release (new rules, new advisories format) can't turn an unchanged tree
# red. Bump deliberately.
BANDIT_PIN = "bandit@1.9.4"
PIP_AUDIT_PIN = "pip-audit@2.10.1"
# pytest-xdist runs one worker per core (`-n auto`). LightGBM, with no thread count set, starts one
# OpenMP thread per core IN EACH WORKER, so N workers on N cores run N*N threads. On a 4-core
# container that made LightGBM training stall for the full per-test timeout or crash the worker
# (measured: 23 LightGBM tests took 7-12 minutes and 6-8 of them failed under `-n 4`, on a clean
# origin/main too; with this cap they pass in 7 seconds; serial: 10 seconds). OMP_THREAD_LIMIT is
# a hard cap that LightGBM's own num_threads cannot override, but it does not touch OpenBLAS's or
# MKL's own pools (numpy/scipy BLAS calls), so the full set is capped. Measured 2026-11-24 on the
# 4-core box: uncapped `-n 4` stalled the offline suite at 44% after 20+ minutes (load average
# ~16); with all four variables set it passed in 7m26s (18,720 tests). The root conftest.py sets
# the same four with os.environ.setdefault, which covers an ad-hoc `pytest -n auto`, `make ci`
# and the Claude hooks; keep the two lists identical. Only the xdist steps get it here.
XDIST_ENV = (
    "OMP_NUM_THREADS=1",
    "OPENBLAS_NUM_THREADS=1",
    "MKL_NUM_THREADS=1",
    "OMP_THREAD_LIMIT=1",
    "LOKY_MAX_CPU_COUNT=1",  # joblib's n_jobs=-1, the same oversubscription one level up
)

# Placeholder for the xdist worker count, filled in at run time once the suite lock is held.
WORKERS_TOKEN = "{workers}"
# Measured 2026-11-23 on the 16 GB Mac: xdist workers sit at 0.35-1.0 GB RSS during the suites.
# Re-measured 2026-11-25 in a cloud container (the whole "not network" suite, docs/known_issues/
# mac_mini_ram_exhaustion_2026_11.md): see that file for the per-worker-count table.
PER_WORKER_GIB = 1.25
MAX_AUTO_WORKERS = 8
# Left free for everything that is not this suite (daemon, Claude app and sessions, editor) when
# sizing --workers auto. Without it auto handed every free byte to xdist.
RESERVE_GIB = 3.0
# --abort-below-gib default: kill the running step if free memory stays under this.
DEFAULT_ABORT_BELOW_GIB = 1.0
# How the mid-run guard samples: every MEMORY_POLL_SECONDS, abort after MEMORY_STRIKES bad
# samples in a row (a brief dip while a worker forks is not an emergency).
MEMORY_POLL_SECONDS = 5.0
MEMORY_STRIKES = 3
# --precheck-wait: how often to look again.
PRECHECK_POLL_SECONDS = 60.0
# Exit code when --precheck-gib deferred the run (EX_TEMPFAIL: "try again later").
EX_DEFERRED = 75
GIB = 2**30

WEBAPP_NODE_MODULES = "webapp/node_modules"

# pytest exit codes of a run that got to the end: 0 all passed, 1 some tests failed. Only then
# is there coverage data for the whole run.
PYTEST_FINISHED = (0, 1)

#: Every test file with a ``repo_guard`` test: rules over the whole tree, which no changed module
#: maps to. Named here because collecting all of tests/ to select them costs minutes.
#: tests/test_local_ci.py keeps this list equal to the marked files.
REPO_GUARD_TESTS = (
    "tests/test_advice_label.py",
    "tests/test_agent_docs_sync.py",
    "tests/test_claude_artifact_naming.py",
    "tests/test_cnn_lstm_archive_import_smoke.py",
    "tests/test_env_loading.py",
    "tests/test_execute_broker_orders_flat_probe.py",
    "tests/test_execute_broker_orders_s5_exit_rules.py",
    "tests/test_fmp_eod_single_store_guard.py",
    "tests/test_fmp_paper_broker_fmp_outage_yahoo_fallback.py",
    "tests/test_fmp_pr6_analyst_grade_counts.py",
    "tests/test_lab_wave2_exploratory.py",
    "tests/test_local_ci.py",
    "tests/test_main_py_archive_import_smoke.py",
    "tests/test_measure_settings_census.py",
    "tests/test_meta_panel_floor.py",
    "tests/test_monkeypatch_undo_guard.py",
    "tests/test_no_bare_settings_model_construct_in_tests.py",
    "tests/test_no_direct_yfinance_in_feature_code.py",
    "tests/test_no_hardcoded_db_path_defaults.py",
    "tests/test_no_iterrows_in_core_engines.py",
    "tests/test_no_missing_call_timeouts.py",
    "tests/test_offline_network_guard_pinned.py",
    "tests/test_pipeline_smoke.py",
    "tests/test_process_global_cache_isolation.py",
    "tests/test_rag_index.py",
    "tests/test_regenerate_settings_artifacts.py",
    "tests/test_repo_walk.py",
    "tests/test_risk_gate_missing_price_invariant.py",
    "tests/test_scripts_bootstrap.py",
    "tests/test_sqlite_connection_closed_guard.py",
    "tests/test_store_isolation_contract.py",
    "tests/test_strategy_forward_test.py",
    "tests/test_symbol_view_store.py",
    "tests/test_synthetic_data_gate_keyless.py",
    "tests/test_tensorflow_stub_scoping.py",
)

ML_LOOKAHEAD_TESTS = (
    "tests/test_lgbm_no_leakage.py",
    "tests/test_forecasting_lookahead.py",
    "tests/test_forecast_backfill.py",
)


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    cmd: tuple[str, ...]
    timeout: int  # seconds; the step is killed and reported TIMEOUT after this
    mirrors: str  # which old workflow job this reproduces
    profiles: tuple[str, ...]
    needs: tuple[str, ...] = ()  # step ids that must PASS earlier in this same run
    # pytest step ids that must have run to the end earlier in this same run, passing or not.
    needs_ran: tuple[str, ...] = ()
    only_if_paths: tuple[str, ...] = ()  # run only if a changed file matches; empty = always
    skip_reason: str = ""  # non-empty = reported SKIPPED with this reason
    env: tuple[str, ...] = ()  # "KEY=VALUE" settings, applied by running the command under `env`
    heavy: bool = False  # a multi-worker pytest run: runs only while holding the machine-wide lock
    requires: tuple[tuple[str, str], ...] = ()  # (repo-relative path, how to create it)
    preflight_error: str = ""  # non-empty = reported ERROR with this reason, never run

    @property
    def argv(self) -> tuple[str, ...]:
        """What actually runs: the command, under ``env KEY=VALUE ...`` when ``env`` is set.
        Done with the ``env`` program (not by copying the process environment) so the command
        line shown by ``--list`` is the whole truth and this module never reads ``os.environ``."""
        return (("env", *self.env) if self.env else ()) + tuple(self.cmd)


@dataclass(frozen=True)
class Result:
    id: str
    status: str
    seconds: float
    detail: str = ""
    exit_code: Optional[int] = None  # None = the command never returned one


Runner = Callable[[Sequence[str], int, Path], int]
ChangedFiles = Callable[[str], Optional[list[str]]]


def build_steps(*, python: str, coverage: bool, site_packages: str) -> list[Step]:
    """The step table, in run order. Pure: no I/O, so tests can pin it."""
    offline = [
        python, "-m", "pytest", "-m", "not network and not slow", "-q", "--tb=short",
        "-n", WORKERS_TOKEN, "--dist", "loadgroup", "--timeout=180", "--timeout-method=thread",
    ]
    # -rfEs adds skip reasons (e.g. "Yahoo returned 2 of 9 tickers") to the short summary.
    # Keep f and E: -r replaces pytest's default "fE", and nightly_ci_notify.py names failing
    # tests from the FAILED/ERROR lines.
    # --timeout-method=thread ends the whole worker process, so a timed-out test reads only as
    # "worker crashed" with no traceback. faulthandler_timeout prints every thread's stack to
    # stderr shortly before that, so the log says where the test was stuck.
    nightly = [
        python, "-m", "pytest", "-q", "--tb=short", "-rfEs", "-n", WORKERS_TOKEN,
        "--dist", "loadgroup", "--timeout=600", "--timeout-method=thread",
        "-o", "faulthandler_timeout=570",
    ]
    if coverage:
        measure = ["--cov", "--cov-report=", "--cov-fail-under=0"]
        offline += measure
        nightly += measure
    floor = (python, "-m", "coverage", "report", "--skip-covered")
    no_floor = "" if coverage else "--no-coverage given"
    webapp = ((WEBAPP_NODE_MODULES, "npm ci --prefix webapp"),)
    return [
        Step("lint", "ruff genuine-bug rules",
             (python, "-m", "ruff", "check", ".", "--select=F821,F822,F823,E9"),
             300, "ci.yml / test shard 1 / Lint (ruff)", ("pr", "quick")),
        Step("webapp-typecheck", "webapp typecheck",
             ("npm", "--prefix", "webapp", "run", "typecheck"),
             600, "ci.yml / webapp (Pilots PWA)", ("pr", "quick"), requires=webapp),
        Step("webapp-test", "webapp unit tests (Vitest)",
             ("npm", "--prefix", "webapp", "run", "test"),
             900, "ci.yml / webapp (Pilots PWA)", ("pr", "quick"), requires=webapp),
        Step("webapp-build", "webapp production build",
             # bundle only: webapp-typecheck above already ran the same `tsc --noEmit`.
             ("npm", "--prefix", "webapp", "run", "build:bundle"),
             900, "ci.yml / webapp (Pilots PWA)", ("pr", "quick"), requires=webapp),
        Step("bandit", "bandit SAST (medium+ severity, medium+ confidence)",
             ("uvx", BANDIT_PIN, "-r", ".", "-x", BANDIT_EXCLUDES, "-ll", "-ii"),
             900, "ci.yml / bandit (SAST)", ("pr", "quick")),
        Step("ml-audit", "ML data-leakage codebase auditor",
             (python, "scripts/auditor/stockpy_codebase_auditor.py", "--root", ".",
              "--fail-on", "HIGH"),
             900, "ml_leakage_audit.yml", ("pr", "quick"), only_if_paths=ML_WATCHED_PATHS),
        Step("ml-lookahead", "ML lookahead/leakage tests",
             (python, "-m", "pytest", *ML_LOOKAHEAD_TESTS, "-q",
              "-n", WORKERS_TOKEN, "--dist", "loadgroup"),
             # quick only: in "pr" the offline and slow steps already run every test in
             # these files (tests/test_local_ci.py pins that none of them needs the network).
             1800, "ml_leakage_audit.yml", ("quick",), only_if_paths=ML_WATCHED_PATHS,
             env=XDIST_ENV, heavy=True),
        Step("repo-guards", "tree-wide guard tests (pytest -m repo_guard)",
             (python, "-m", "pytest", *REPO_GUARD_TESTS, "-m", "repo_guard", "-q", "--tb=short",
              "-n", "2", "--dist", "loadgroup", "--timeout=180", "--timeout-method=thread"),
             # quick only: "pr" runs these through offline. No changed module maps to them,
             # so without this step a runtime PR could merge with one of them red.
             900, "tests marked repo_guard (pytest.ini)", ("quick",), env=XDIST_ENV),
        Step("pip-audit", "dependency vulnerability audit of this environment",
             (python, "scripts/pip_audit_gate.py", "--pip-audit", PIP_AUDIT_PIN,
              "--path", site_packages),
             900, "ci.yml / security (pip-audit); needs network", ("pr", "nightly")),
        Step("offline", "offline test suite (not network, not slow)",
             tuple(offline), 7200, "ci.yml / test shards 1-4", ("pr",), env=XDIST_ENV,
             heavy=True),
        Step("coverage", "coverage floor (fail_under in .coveragerc)",
             floor, 600, "ci.yml / test (offline suite)", ("pr",), needs=("offline",),
             skip_reason=no_floor),
        Step("slow", "slow-marked test suite",
             (python, "-m", "pytest", "-m", "slow and not network", "-q", "--tb=short",
              "-n", WORKERS_TOKEN, "--dist", "loadgroup", "--timeout=600",
              "--timeout-method=thread"),
             3600, "ci.yml / test (slow suite)", ("pr",), env=XDIST_ENV, heavy=True),
        Step("nightly", "full suite, no marker filter (network + slow)",
             tuple(nightly),
             # 5 h: on 2026-12-25 the Mac's 1-worker run took 2 h 46 min without coverage,
             # and coverage made this suite about 1.65x slower (measured 2026-12-26).
             # 20:30 start + up to 30 min precheck wait + 5 h ends by 02:00: before the
             # Sunday weekly-edgar job and the 04:00 ET window.
             18000, "nightly.yml (hits live upstreams; a red run can be upstream flake)",
             ("nightly",), env=XDIST_ENV, heavy=True),
        # Over the whole suite (network and slow too), so a little more forgiving than the
        # offline-only "coverage" step. Judged even when some tests failed: one upstream
        # failure must not switch the floor off for the night.
        Step("nightly-coverage", "coverage floor over the nightly run",
             floor, 600, "coverage report (fail_under in .coveragerc)", ("nightly",),
             needs_ran=("nightly",), skip_reason=no_floor),
    ]


# --------------------------------------------------------------------------- selection


def _split_ids(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def select_steps(steps: Sequence[Step], *, profile: str, only: Sequence[str],
                 skip: Sequence[str]) -> list[Step]:
    """Apply --profile / --only / --skip. Raises ValueError on an unknown step id."""
    known = {s.id for s in steps}
    unknown = [i for i in [*only, *skip] if i not in known]
    if unknown:
        raise ValueError(f"unknown step id(s): {', '.join(unknown)} (known: {', '.join(sorted(known))})")
    chosen = [s for s in steps if s.id in only] if only else [s for s in steps if profile in s.profiles]
    return [s for s in chosen if s.id not in skip]


# --------------------------------------------------------------------------- workers


def auto_workers(*, cpus: int, available_bytes: float, cap: int = MAX_AUTO_WORKERS) -> int:
    """xdist workers for the free memory and cores: >= 1, one core left free, ``RESERVE_GIB``
    left for the rest of the machine, capped."""
    usable = max(0.0, available_bytes - RESERVE_GIB * GIB)
    by_memory = int(usable // (PER_WORKER_GIB * GIB))
    return max(1, min(cpus - 1, by_memory, cap))


def measure_workers() -> tuple[str, str]:
    """(worker count for ``-n``, how it was chosen). Falls back to xdist's own ``auto``."""
    try:
        import psutil
    except ImportError:
        return "auto", "psutil not installed; xdist's own -n auto"
    cpus = psutil.cpu_count(logical=True) or os.cpu_count() or 2
    available = psutil.virtual_memory().available
    n = auto_workers(cpus=cpus, available_bytes=available)
    return str(n), (f"auto: {available / 2**30:.1f} GiB free - {RESERVE_GIB} GiB reserve / "
                    f"{PER_WORKER_GIB} GiB per worker, {cpus} cpus, cap {MAX_AUTO_WORKERS}")


def cap_workers(measured: tuple[str, str], max_workers: Optional[int]) -> tuple[str, str]:
    """Apply ``--max-workers`` to an auto measurement (xdist's own ``auto`` becomes the cap)."""
    count, how = measured
    if max_workers is None:
        return measured
    if count == "auto" or int(count) > max_workers:
        return str(max_workers), f"{how}; capped by --max-workers {max_workers}"
    return measured


def venv_problem(prefix: str, base_prefix: str) -> str:
    """Why this interpreter is not a project ``.venv`` (empty if it is). pip-audit audits the
    running interpreter's site-packages, so outside a ``.venv`` it would audit the wrong packages
    (e.g. Homebrew's) and still PASS. A worktree using the main checkout's ``.venv`` is fine."""
    if os.path.realpath(prefix) == os.path.realpath(base_prefix):
        return f"not running in a virtualenv ({prefix}); run ./setup.sh so pip-audit audits .venv"
    if Path(prefix).name != ".venv":
        return f"interpreter prefix {prefix} is not a project .venv; run ./setup.sh"
    return ""


def _parse_workers(value: str) -> str:
    if value == "auto":
        return value
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("--workers takes 'auto' or a positive integer") from None
    if n < 1:
        raise argparse.ArgumentTypeError("--workers takes 'auto' or a positive integer")
    return str(n)


def _parse_gib(value: str) -> float:
    try:
        gib = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("takes a number of GiB (0 = off)") from None
    if not (gib >= 0 and gib < 1e6):  # also rejects NaN
        raise argparse.ArgumentTypeError("takes a number of GiB (0 = off)")
    return gib


def _parse_positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("takes a positive integer") from None
    if n < 1:
        raise argparse.ArgumentTypeError("takes a positive integer")
    return n


# --------------------------------------------------------------------------- memory guard


class MemoryAbort(Exception):
    """The mid-run guard killed a step because the machine was running out of memory."""


def memory_emergency(snapshot, floor_gib: float) -> Optional[str]:
    """Why the machine is in a memory emergency right now, or None. ``None`` snapshot (cannot
    measure) is never an emergency: the guard must not kill a healthy run on a probe failure."""
    if snapshot is None:
        return None
    if snapshot.pressure_level is not None and snapshot.pressure_level >= 4:
        return f"macOS memory pressure is critical ({snapshot.describe()})"
    if snapshot.available_gib < floor_gib:
        return f"free memory fell below {floor_gib:g} GiB ({snapshot.describe()})"
    return None


def _read_snapshot():
    from shared.memory_guard import read_snapshot
    return read_snapshot()


def guarded_runner(*, floor_gib: float, sample: Callable[[], object] = _read_snapshot,
                   poll_seconds: float = MEMORY_POLL_SECONDS,
                   strikes: int = MEMORY_STRIKES) -> Runner:
    """``default_runner`` plus a memory watchdog: raises ``MemoryAbort`` (after killing the
    step's process group) when ``memory_emergency`` holds for ``strikes`` samples in a row."""
    def run(cmd: Sequence[str], timeout: int, cwd: Path) -> int:
        proc = subprocess.Popen(list(cmd), cwd=str(cwd), start_new_session=True)
        deadline = time.monotonic() + timeout
        bad = 0
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(list(cmd), timeout)
                try:
                    return proc.wait(timeout=min(poll_seconds, remaining))
                except subprocess.TimeoutExpired:
                    pass
                why = memory_emergency(sample(), floor_gib)
                bad = bad + 1 if why else 0
                if why and bad >= strikes:
                    raise MemoryAbort(why)
        except BaseException as exc:  # TimeoutExpired, MemoryAbort, KeyboardInterrupt
            # A memory emergency gets no SIGINT grace: free the memory now.
            _kill_group(proc, interrupt_grace_seconds=0 if isinstance(exc, MemoryAbort) else None)
            raise
    return run


def default_headroom_check(min_gib: float) -> Callable[[], Optional[str]]:
    def check() -> Optional[str]:
        from shared.memory_guard import find_heavy_jobs, headroom_problem, read_snapshot
        return headroom_problem(read_snapshot(), min_available_gib=min_gib,
                                heavy_jobs=find_heavy_jobs())
    return check


def wait_for_headroom(check: Callable[[], Optional[str]], *, wait_seconds: float, out: TextIO,
                      poll_seconds: float = PRECHECK_POLL_SECONDS,
                      sleep: Callable[[float], None] = time.sleep,
                      clock: Callable[[], float] = time.monotonic) -> Optional[str]:
    """None once ``check`` passes; its last reason if it never did within ``wait_seconds``."""
    deadline = clock() + wait_seconds
    while True:
        why = check()
        if why is None:
            return None
        left = deadline - clock()
        if left <= 0:
            return why
        print(f"   memory precheck: not yet ({why}); next look in {min(poll_seconds, left):.0f}s, "
              f"{left:.0f}s left", file=out, flush=True)
        sleep(min(poll_seconds, left))


# --------------------------------------------------------------------------- suite lock


class SuiteLock:
    """Exclusive, machine-wide lock around the pytest suites (``fcntl.flock``).

    The OS drops a flock when its holder exits or dies, so a crashed run never leaves a stale
    lock. The holder writes a one-line description into the file for whoever waits."""

    def __init__(self, path: Path, *, wait: bool, out: TextIO, poll_seconds: float = 5.0,
                 notify_seconds: float = 60.0, describe: str = ""):
        self.path = path
        self.wait = wait
        self.out = out
        self.poll_seconds = poll_seconds
        self.notify_seconds = notify_seconds
        self.describe = describe
        self._fd: Optional[int] = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def _holder(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8").strip() or "unknown holder"
        except OSError:
            return "unknown holder"

    def acquire(self) -> Optional[str]:
        """None once held; otherwise why not (only with wait=False, or an I/O error)."""
        import fcntl

        if self._fd is not None:
            return None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            return f"could not open the suite lock {self.path}: {exc}"
        started = time.monotonic()
        last_note = -self.notify_seconds
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not self.wait:
                        holder = self._holder()
                        os.close(fd)
                        return f"another local-ci suite holds {self.path} ({holder}); --no-wait given"
                    waited = time.monotonic() - started
                    if waited - last_note >= self.notify_seconds:
                        print(f"   waiting for the suite lock ({self._holder()}); "
                              f"waited {waited / 60:.0f} min", file=self.out, flush=True)
                        last_note = waited
                    time.sleep(self.poll_seconds)
            os.ftruncate(fd, 0)
            os.write(fd, (f"pid {os.getpid()}, {self.describe or REPO_ROOT}, since "
                          f"{_dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n").encode())
        except BaseException:  # Ctrl-C while waiting: don't leak the descriptor (or the lock)
            os.close(fd)
            raise
        self._fd = fd
        return None

    def release(self) -> None:
        if self._fd is None:
            return
        import fcntl

        try:
            os.ftruncate(self._fd, 0)
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


def default_lock_path() -> Path:
    """``<LOCAL_DATA_ROOT>/locks/local_ci_suite.lock``: shared by every worktree on the machine."""
    from settings import settings

    return Path(settings.LOCAL_DATA_ROOT).expanduser() / "locks" / "local_ci_suite.lock"


# --------------------------------------------------------------------------- environment


def changed_files(base: str, *, timeout: int = 60) -> Optional[list[str]]:
    """Paths changed vs ``base`` (committed, uncommitted and untracked), or None if git can't say.

    ``--no-renames``: with rename detection git lists only a moved file's new path, so moving a
    file out of a watched directory would skip the ML gates."""
    commands = (
        ["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"],
        ["git", "diff", "--name-only", "--no-renames", "HEAD"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )
    paths: set[str] = set()
    for cmd in commands:
        try:
            proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True,
                                  timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        paths.update(line.strip() for line in proc.stdout.splitlines() if line.strip())
    return sorted(paths)


def describe_checkout(*, timeout: int = 30) -> str:
    """What is being tested: HEAD, its tree, whether the worktree differs, and the interpreter."""
    def git(*args: str) -> Optional[str]:
        try:
            proc = subprocess.run(["git", *args], cwd=str(REPO_ROOT), capture_output=True,
                                  text=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout.strip() if proc.returncode == 0 else None

    head = git("rev-parse", "--short=12", "HEAD")
    tree = git("rev-parse", "--short=12", "HEAD^{tree}")
    status = git("status", "--porcelain")
    if status is None:
        state = "worktree state unknown"
    elif status:
        state = f"DIRTY worktree ({len(status.splitlines())} changed/untracked paths not in HEAD)"
    else:
        state = "clean worktree"
    return (f"HEAD {head or 'unknown'} (tree {tree or 'unknown'}), {state}; "
            f"python {sys.executable} (prefix {sys.prefix})")


#: Seconds a step gets after SIGINT to print what it has so far. pytest answers
#: SIGINT (KeyboardInterrupt) with its "short test summary info", naming every
#: failure up to that point; SIGTERM/SIGKILL lose it. The 2026-11-25 nightly
#: timed out at 99% with several failures and no test names in its log.
INTERRUPT_GRACE_SECONDS = 45.0


def _kill_group(proc: subprocess.Popen, grace_seconds: float = 10.0,
                interrupt_grace_seconds: Optional[float] = None) -> None:
    """SIGINT the step's whole process group (pytest then prints its failure
    summary), then SIGTERM, then SIGKILL whatever is left. ``interrupt_grace_seconds``
    defaults to :data:`INTERRUPT_GRACE_SECONDS`, read at call time; 0 skips the SIGINT.

    A second Ctrl-C while waiting SIGKILLs the group at once and re-raises: the
    step must never outlive ``local_ci`` (which then releases the suite lock)."""
    if interrupt_grace_seconds is None:
        interrupt_grace_seconds = INTERRUPT_GRACE_SECONDS
    try:
        _signal_group_then_wait(proc, grace_seconds, interrupt_grace_seconds)
    except KeyboardInterrupt:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        raise


def _signal_group_then_wait(proc: subprocess.Popen, grace_seconds: float,
                            interrupt_grace_seconds: float) -> None:
    if interrupt_grace_seconds > 0 and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=interrupt_grace_seconds)
        except subprocess.TimeoutExpired:
            pass
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            continue
        if sig == signal.SIGTERM:
            # The leader exited; its workers may not have. Make sure the group is gone.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            return


def default_runner(cmd: Sequence[str], timeout: int, cwd: Path) -> int:
    """Run ``cmd`` with inherited stdio so progress is visible; return its exit code.

    The step gets its own process group (``start_new_session``) so a timeout or Ctrl-C can stop
    the whole tree: ``subprocess.run(timeout=)`` would kill only pytest/npm and leave their
    xdist/vitest workers running."""
    proc = subprocess.Popen(list(cmd), cwd=str(cwd), start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except BaseException:  # TimeoutExpired, KeyboardInterrupt
        _kill_group(proc)
        raise


# --------------------------------------------------------------------------- execution


def _matches_any(paths: Sequence[str], patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(p, pat) for p in paths for pat in patterns)


def run_steps(steps: Sequence[Step], *, runner: Runner, changed: ChangedFiles, base: str,
              all_paths: bool, fail_fast: bool, out: TextIO,
              lock: Optional[SuiteLock] = None,
              workers: Callable[[], tuple[str, str]] = lambda: ("auto", "xdist's own -n auto"),
              root: Path = REPO_ROOT) -> list[Result]:
    results: list[Result] = []
    by_id: dict[str, Result] = {}
    changed_cache: dict[str, Optional[list[str]]] = {}
    resolved_workers: list[str] = []
    stop = False

    def unmet_why(ids: Sequence[str], met: Callable[[Result], bool], verb: str) -> list[str]:
        return [f"{n} to {verb} first" if n in by_id else f"{n} in this run"
                for n in ids if n not in by_id or not met(by_id[n])]

    def record(res: Result) -> None:
        results.append(res)
        by_id[res.id] = res
        suffix = f" ({res.detail})" if res.detail else ""
        print(f"   -> {res.status}{suffix}  [{res.seconds:.1f}s]\n", file=out, flush=True)

    for index, step in enumerate(steps, start=1):
        print(f"== [{index}/{len(steps)}] {step.id}: {step.title}\n   mirrors: {step.mirrors}",
              file=out, flush=True)
        if stop:
            record(Result(step.id, SKIPPED, 0.0, "stopped by --fail-fast"))
            continue
        if step.skip_reason:
            record(Result(step.id, SKIPPED, 0.0, step.skip_reason))
            continue
        # A dependency must PASS earlier in this same run. Not selected counts as unmet: e.g. a
        # .coverage file left by an earlier run (maybe another branch) is not evidence.
        why_unmet = (unmet_why(step.needs, lambda r: r.status == PASS, "pass")
                     + unmet_why(step.needs_ran, lambda r: r.exit_code in PYTEST_FINISHED, "finish"))
        if why_unmet:
            record(Result(step.id, SKIPPED, 0.0, f"needs {', '.join(why_unmet)}"))
            continue
        note = ""
        if step.only_if_paths and not all_paths:
            if "files" not in changed_cache:
                changed_cache["files"] = changed(base)
            files = changed_cache["files"]
            if files is None:
                note = "git could not list changed files; running to be safe"
            elif not _matches_any(files, step.only_if_paths):
                record(Result(step.id, SKIPPED, 0.0, f"no watched path changed vs {base}"))
                continue
        if note:
            print(f"   note: {note}", file=out, flush=True)
        missing = next((exe for exe in (step.argv[0], step.cmd[0]) if shutil.which(exe) is None), None)
        if missing is not None:
            record(Result(step.id, ERROR, 0.0, f"executable not found: {missing}"))
        elif step.preflight_error:
            record(Result(step.id, ERROR, 0.0, step.preflight_error))
        elif (absent := next(((p, fix) for p, fix in step.requires if not (root / p).exists()), None)):
            record(Result(step.id, ERROR, 0.0, f"{absent[0]} is missing; run `{absent[1]}`"))
        else:
            if step.heavy and lock is not None and not lock.held:
                try:
                    why = lock.acquire()
                except KeyboardInterrupt:
                    why = "interrupted while waiting for the suite lock"
                    fail_fast = True
                if why is not None:
                    record(Result(step.id, ERROR, 0.0, why))
                    if fail_fast:
                        stop = True
                    continue
            argv = step.argv
            if WORKERS_TOKEN in argv:
                if not resolved_workers:
                    count, how = workers()
                    resolved_workers.append(count)
                    print(f"   workers: {count} ({how})", file=out, flush=True)
                argv = tuple(resolved_workers[0] if a == WORKERS_TOKEN else a for a in argv)
            print(f"   $ {' '.join(argv)}", file=out, flush=True)
            started = time.monotonic()
            try:
                code = runner(argv, step.timeout, root)
            except MemoryAbort as exc:
                record(Result(step.id, ERROR, time.monotonic() - started,
                              f"aborted to protect the machine: {exc}"))
                stop = True  # every later step would need memory too
                continue
            except subprocess.TimeoutExpired:
                record(Result(step.id, TIMEOUT, time.monotonic() - started, f"exceeded {step.timeout}s"))
            except OSError as exc:
                record(Result(step.id, ERROR, time.monotonic() - started, f"could not start: {exc}"))
            except KeyboardInterrupt:
                record(Result(step.id, ERROR, time.monotonic() - started, "interrupted"))
                stop = True
                continue
            else:
                elapsed = time.monotonic() - started
                record(Result(step.id, PASS if code == 0 else FAIL, elapsed,
                              "" if code == 0 else f"exit {code}", exit_code=code))
        if fail_fast and results[-1].status in BAD_STATUSES:
            stop = True
    return results


def print_summary(results: Sequence[Result], out: TextIO, tested: str = "") -> None:
    width = max((len(r.id) for r in results), default=4)
    print("== summary", file=out)
    if tested:
        print(f"   tested: {tested}", file=out)
    for r in results:
        detail = f"  {r.detail}" if r.detail else ""
        print(f"   {r.id:<{width}}  {r.status:<7} {r.seconds:8.1f}s{detail}", file=out)
    bad = [r.id for r in results if r.status in BAD_STATUSES]
    verdict = f"FAILED: {', '.join(bad)}" if bad else "all selected steps passed"
    print(f"== {verdict}", file=out, flush=True)


# --------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="local_ci.py",
        description="Run the checks GitHub Actions used to run, on this machine.",
    )
    p.add_argument("--profile", choices=PROFILES, default="pr",
                   help="pr = everything CI ran on a PR (default); quick = pr minus the long/"
                        "network suites (offline, coverage, slow, pip-audit); nightly = full suite, "
                        "coverage floor and pip-audit")
    p.add_argument("--only", default="", help="comma-separated step ids; overrides --profile")
    p.add_argument("--skip", default="", help="comma-separated step ids to leave out")
    p.add_argument("--list", action="store_true", help="show the steps and commands, then exit")
    p.add_argument("--dry-run", action="store_true", help="show what would run, run nothing")
    p.add_argument("--fail-fast", action="store_true", help="stop after the first failing step")
    p.add_argument("--no-coverage", action="store_true",
                   help="run the offline and nightly suites without coverage (much faster) and skip "
                        "the floor")
    p.add_argument("--all-paths", action="store_true",
                   help="run the path-gated ML-leakage steps even if no watched file changed")
    p.add_argument("--base", default="origin/main",
                   help="ref to diff against for path-gated steps (default: origin/main)")
    p.add_argument("--workers", type=_parse_workers, default="auto",
                   help="xdist workers for the pytest suites: auto (default; sized from free memory "
                        "and cores once the suite lock is held) or a number")
    p.add_argument("--max-workers", type=_parse_positive_int, default=None,
                   help="upper bound for --workers auto (the nightly timer passes one)")
    p.add_argument("--abort-below-gib", type=_parse_gib, default=DEFAULT_ABORT_BELOW_GIB,
                   help="kill the running step if free memory stays below this many GiB, or "
                        f"macOS memory pressure is critical (default {DEFAULT_ABORT_BELOW_GIB:g}; "
                        "0 = off)")
    p.add_argument("--precheck-gib", type=_parse_gib, default=0.0,
                   help="before running anything, require this many GiB available, normal memory "
                        "pressure and no other heavy job; otherwise exit 75 (default 0 = off)")
    p.add_argument("--precheck-wait", type=float, default=0.0,
                   help="with --precheck-gib: keep looking (every minute) for up to this many "
                        "seconds before giving up")
    p.add_argument("--no-wait", action="store_true",
                   help="if another local-ci suite holds the machine-wide lock, report ERROR "
                        "instead of waiting for it")
    return p


def main(argv: Optional[Sequence[str]] = None, *, runner: Runner = default_runner,
         changed: ChangedFiles = changed_files, out: Optional[TextIO] = None,
         lock_path: Optional[Path] = None,
         measure: Callable[[], tuple[str, str]] = measure_workers,
         describe: Callable[[], str] = describe_checkout,
         root: Optional[Path] = None,
         headroom: Optional[Callable[[], Optional[str]]] = None,
         sleep: Callable[[float], None] = time.sleep) -> int:
    """``lock_path=None`` runs without the suite lock (tests); ``_entrypoint`` passes the real one."""
    out = out or sys.stdout
    root = root or REPO_ROOT
    parser = build_parser()
    args = parser.parse_args(argv)
    steps = build_steps(python=sys.executable, coverage=not args.no_coverage,
                        site_packages=sysconfig.get_paths()["purelib"])
    try:
        selected = select_steps(steps, profile=args.profile, only=_split_ids(args.only),
                                skip=_split_ids(args.skip))
    except ValueError as exc:
        parser.error(str(exc))  # exits 2
    if not selected:
        parser.error("no steps selected")
    if (problem := venv_problem(sys.prefix, sys.base_prefix)):
        selected = [replace(s, preflight_error=problem) if s.id == "pip-audit" else s
                    for s in selected]

    if args.list or args.dry_run:
        for s in selected if args.dry_run else steps:
            gate = f"  [only if changed: {', '.join(s.only_if_paths)}]" if s.only_if_paths else ""
            needed = (*s.needs, *s.needs_ran)
            needs = f"  [needs: {', '.join(needed)}]" if needed else ""
            lock = "  [suite lock]" if s.heavy else ""
            print(f"{s.id:<17} profiles={','.join(s.profiles):<9} timeout={s.timeout:>5}s  "
                  f"{s.mirrors}{needs}{gate}{lock}\n{'':<17} $ {' '.join(s.argv)}", file=out)
        print(f"\n{WORKERS_TOKEN} = --workers ({args.workers}); auto is sized from free memory "
              "and cores when the suite lock is taken", file=out)
        return 0

    if args.precheck_gib > 0:
        check = headroom or default_headroom_check(args.precheck_gib)
        why = wait_for_headroom(check, wait_seconds=max(0.0, args.precheck_wait), out=out,
                                sleep=sleep)
        if why is not None:
            print(f"== deferred, nothing ran: {why}", file=out, flush=True)
            return EX_DEFERRED
        print(f"   memory precheck: ok (>= {args.precheck_gib:g} GiB, no other heavy job)",
              file=out, flush=True)

    tested = describe()
    workers = ((lambda: (args.workers, "--workers")) if args.workers != "auto"
               else (lambda: cap_workers(measure(), args.max_workers)))
    if runner is default_runner and args.abort_below_gib > 0:
        runner = guarded_runner(floor_gib=args.abort_below_gib)
    lock = (SuiteLock(lock_path, wait=not args.no_wait, out=out, describe=tested)
            if lock_path is not None else None)
    try:
        results = run_steps(selected, runner=runner, changed=changed, base=args.base,
                            all_paths=args.all_paths, fail_fast=args.fail_fast, out=out,
                            lock=lock, workers=workers, root=root)
    finally:
        if lock is not None:
            lock.release()
    print_summary(results, out, tested=tested)
    return 1 if any(r.status in BAD_STATUSES for r in results) else 0


def _entrypoint() -> int:
    # `bootstrap()` re-execs under .venv's interpreter and loads .env; every scripts/*.py must
    # call it (tests/test_scripts_bootstrap.py). Placed here, not at import time, so importing
    # this module in a test never re-execs.
    from scripts._bootstrap import bootstrap

    shell_env = dict(os.environ)
    bootstrap()
    drop_dotenv_exports(shell_env)
    return main(lock_path=default_lock_path())


def drop_dotenv_exports(shell_env: dict[str, str], environ: Optional[MutableMapping[str, str]] = None) -> list[str]:
    """Undo what ``bootstrap()``'s ``load_dotenv(.env)`` copied into ``os.environ``.

    Every step is a child process and inherits ``os.environ``. Left in place, the operator's
    ``.env`` reaches the test suite as *real shell environment*, which outranks everything the
    root ``conftest.py`` does to keep it out (``tests/_empty_dotenv.py`` blanks the ``.env``
    *file*, not the environment): on the Mac's live checkout ~70 default- and golden-asserting
    tests failed (RAG_INDEX_LOOKBACK_DAYS=669, PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5, ...) while
    the same commit passed in a checkout with no ``.env``
    (docs/known_issues/pytest_loads_live_dotenv_2026_11.md). A key the shell already had,
    even with a different value, is kept as the shell had it; only keys .env added are removed
    and a changed shell value is restored. Returns the removed names (values are never logged).
    """
    env = os.environ if environ is None else environ
    removed: list[str] = []
    for key in list(env):
        if key not in shell_env:
            removed.append(key)
            del env[key]
        elif env[key] != shell_env[key]:
            env[key] = shell_env[key]
    return sorted(removed)


if __name__ == "__main__":
    sys.exit(_entrypoint())
