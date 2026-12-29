"""scripts/local_ci.py: the local replacement for the GitHub Actions workflows.

GitHub Actions is no longer used (2026-10-29), so this runner is the only thing standing
between a change and a merge. These tests pin the properties that make it trustworthy as a
gate: the step table mirrors the old jobs, a failing/missing/slow step makes the exit code
non-zero (fail closed, CONSTRAINT #6), skips are limited to the documented legitimate
reasons and are always labelled, and ``--dry-run``/``--list`` never execute anything.

A fake runner stands in for subprocesses and ``shutil.which`` is stubbed so the tests do
not depend on npm/uvx being installed. The exceptions use real child processes: the
timeout/interrupt tests, and one tiny pytest+coverage run in a temporary project.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import local_ci  # noqa: E402

# The native-thread cap every xdist step must run under, pinned as a literal (not read back from
# local_ci.XDIST_ENV) so a dropped variable fails here. Same names, same order as the root
# conftest.py's os.environ.setdefault loop.
FULL_THREAD_CAP = (
    "OMP_NUM_THREADS=1",
    "OPENBLAS_NUM_THREADS=1",
    "MKL_NUM_THREADS=1",
    "OMP_THREAD_LIMIT=1",
    "LOKY_MAX_CPU_COUNT=1",
)


def _steps(coverage: bool = True) -> list[local_ci.Step]:
    return local_ci.build_steps(python="/usr/bin/python3", coverage=coverage,
                                site_packages="/venv/lib/python3.12/site-packages")


class FakeRunner:
    """Records every command; returns exit code ``codes.get(<step first arg>, 0)``."""

    def __init__(self, codes: dict[str, int] | None = None, raises: dict[str, Exception] | None = None):
        self.codes = codes or {}
        self.raises = raises or {}
        self.calls: list[tuple[str, ...]] = []

    def _key(self, cmd) -> str:
        """Map a command back to its step id, using the table the CLI itself builds
        (``sys.executable`` + this environment's site-packages), with and without coverage."""
        argv = list(cmd)
        if argv and argv[0] == "env":  # steps may run under `env KEY=VALUE ...`: look through it
            argv = argv[1:]
            while argv and "=" in argv[0] and not argv[0].startswith("/"):
                argv = argv[1:]
        # A worker count filled in at run time maps back to the table's placeholder; a step with a
        # fixed count (repo-guards) matches as written.
        filled = [local_ci.WORKERS_TOKEN if i and argv[i - 1] == "-n" else a for i, a in enumerate(argv)]
        texts = (" ".join(argv), " ".join(filled))
        for coverage in (True, False):
            for step in local_ci.build_steps(python=sys.executable, coverage=coverage,
                                             site_packages=sysconfig.get_paths()["purelib"]):
                if " ".join(step.cmd) in texts:
                    return step.id
        return texts[0]

    def __call__(self, cmd, timeout, cwd) -> int:
        self.calls.append(tuple(cmd))
        key = self._key(cmd)
        if key in self.raises:
            raise self.raises[key]
        return self.codes.get(key, 0)


@pytest.fixture(autouse=True)
def _tools_exist(monkeypatch):
    monkeypatch.setattr(local_ci.shutil, "which", lambda name: f"/usr/bin/{name}")


@pytest.fixture(autouse=True)
def _fake_repo_root(tmp_path, monkeypatch):
    """A repo root with webapp/node_modules, so the webapp preflight passes unless a test removes it."""
    (tmp_path / "webapp" / "node_modules").mkdir(parents=True)
    monkeypatch.setattr(local_ci, "REPO_ROOT", tmp_path)
    return tmp_path


def _run(argv, *, runner=None, changed=lambda base: [], lock_path=None,
         measure=lambda: ("4", "test sizing"), describe=lambda: "HEAD abc123 (test checkout)"):
    out = io.StringIO()
    runner = runner or FakeRunner()
    code = local_ci.main(argv, runner=runner, changed=changed, out=out, lock_path=lock_path,
                         measure=measure, describe=describe)
    return code, out.getvalue(), runner


def _statuses(text: str) -> dict[str, str]:
    """Parse the summary block: step id -> status."""
    block = text.split("== summary", 1)[1]
    found = {}
    for line in block.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in {local_ci.PASS, local_ci.FAIL, local_ci.ERROR,
                                            local_ci.TIMEOUT, local_ci.SKIPPED}:
            found[parts[0]] = parts[1]
    return found


# --------------------------------------------------------------------------- the step table


class TestStepTable:
    def test_ids_unique_and_complete(self):
        ids = [s.id for s in _steps()]
        assert len(ids) == len(set(ids))
        assert {"lint", "offline", "coverage", "slow", "webapp-typecheck", "webapp-test",
                "webapp-build", "bandit", "pip-audit", "ml-audit", "ml-lookahead",
                "nightly", "nightly-coverage"} <= set(ids)

    def test_every_step_is_well_formed(self):
        ids = {s.id for s in _steps()}
        for s in _steps():
            assert s.cmd and all(isinstance(a, str) and a for a in s.cmd), s.id
            assert s.timeout > 0, s.id
            assert s.mirrors, s.id
            assert set(s.profiles) <= set(local_ci.PROFILES), s.id
            assert set(s.needs) <= ids, s.id
            assert set(s.needs_ran) <= ids, s.id

    def test_commands_match_what_the_old_workflows_ran(self):
        by = {s.id: " ".join(s.cmd) for s in _steps()}
        assert "ruff check . --select=F821,F822,F823,E9" in by["lint"]
        assert '-m not network and not slow' in by["offline"] and "--dist loadgroup" in by["offline"]
        assert "--timeout=180" in by["offline"]
        assert "-m slow and not network" in by["slow"] and "--timeout=600" in by["slow"]
        assert "-r . -x ./tests,./webapp,./.venv,./node_modules,./legacy,./.claude/worktrees -ll -ii" in by["bandit"]
        assert "--fail-on HIGH" in by["ml-audit"]
        assert (f"scripts/pip_audit_gate.py --pip-audit {local_ci.PIP_AUDIT_PIN} "
                "--path /venv/lib/python3.12/site-packages") in by["pip-audit"]
        for sid in ("slow", "nightly"):  # xdist_group markers mean nothing without loadgroup
            assert "--dist loadgroup" in by[sid], sid
        nightly = next(s for s in _steps() if s.id == "nightly")
        # The nightly job ran the COMPLETE suite: no `-m <marker>` filter after `python -m pytest`.
        assert nightly.cmd[:3] == ("/usr/bin/python3", "-m", "pytest")
        assert "-m" not in nightly.cmd[3:]
        # Skip reasons must reach the log, and f/E must stay: -r replaces the default "fE",
        # and the notifier reads the FAILED/ERROR summary lines.
        assert "-rfEs" in nightly.cmd
        # A per-test timeout kills the worker silently; the stack dump must fire before it.
        options = dict(a.split("=", 1) for a in nightly.cmd if "=" in a)
        assert 0 < int(options["faulthandler_timeout"]) < int(options["--timeout"])

    def test_xdist_steps_are_thread_capped_and_the_others_are_not(self):
        """LightGBM starts one OpenMP thread per core in EVERY xdist worker, and OpenBLAS/MKL one
        BLAS thread per core; on a 4-core box, 4 workers x 4 threads stalled or crashed training
        (reproduced on clean main; uncapped `-n 4` stalled the offline suite at 44% after 20+
        minutes, the four-variable cap finished it in 7m26s). OMP_THREAD_LIMIT alone does not cap
        OpenBLAS's own pool. Exactly the steps that fan out across workers carry the full cap."""
        steps = {s.id: s for s in _steps()}
        for sid in ("offline", "slow", "nightly", "ml-lookahead"):
            assert "-n" in steps[sid].cmd, f"{sid} is expected to be an xdist step"
            assert steps[sid].env == FULL_THREAD_CAP, sid
            assert steps[sid].argv[:1 + len(FULL_THREAD_CAP)] == ("env", *FULL_THREAD_CAP), sid
            assert steps[sid].argv[1 + len(FULL_THREAD_CAP):] == steps[sid].cmd, sid
        for sid in ("lint", "coverage", "webapp-test", "bandit", "pip-audit", "ml-audit"):
            assert steps[sid].env == () and steps[sid].argv == steps[sid].cmd, sid

    def test_coverage_arguments_only_when_enabled(self):
        on = {s.id: s for s in _steps(coverage=True)}
        off = {s.id: s for s in _steps(coverage=False)}
        assert "--cov" in on["offline"].cmd and not on["coverage"].skip_reason
        assert "--cov" not in off["offline"].cmd
        assert off["coverage"].skip_reason  # labelled skip, not silently dropped
        assert "--cov" in on["nightly"].cmd and not on["nightly-coverage"].skip_reason
        assert "--cov" not in off["nightly"].cmd
        assert off["nightly-coverage"].skip_reason

    def test_profiles(self):
        steps = _steps()
        pr = {s.id for s in local_ci.select_steps(steps, profile="pr", only=[], skip=[])}
        quick = {s.id for s in local_ci.select_steps(steps, profile="quick", only=[], skip=[])}
        nightly = {s.id for s in local_ci.select_steps(steps, profile="nightly", only=[], skip=[])}
        assert {"offline", "coverage", "slow", "pip-audit"} <= pr
        assert not ({"offline", "coverage", "slow", "pip-audit", "nightly"} & quick)
        assert {"lint", "bandit", "webapp-test"} <= quick
        # CLAUDE.md: the nightly run is the full suite, coverage and pip-audit.
        assert [s.id for s in local_ci.select_steps(steps, profile="nightly", only=[], skip=[])] == [
            "pip-audit", "nightly", "nightly-coverage"]
        assert nightly == {"pip-audit", "nightly", "nightly-coverage"}

    def test_pr_runs_the_lookahead_files_through_offline_and_slow(self):
        """ml-lookahead is quick-only. In "pr" its files are covered by offline ("not network
        and not slow") plus slow ("slow and not network"), which together are every test that
        is not network-marked, so these files must not have one."""
        steps = {s.id: s for s in _steps()}
        assert steps["ml-lookahead"].profiles == ("quick",)
        assert "not network and not slow" in steps["offline"].cmd and "pr" in steps["offline"].profiles
        assert "slow and not network" in steps["slow"].cmd and "pr" in steps["slow"].profiles
        for name in local_ci.ML_LOOKAHEAD_TESTS:
            assert "mark.network" not in (REPO_ROOT / name).read_text(encoding="utf-8"), name

    def test_only_overrides_profile_and_skip_removes(self):
        steps = _steps()
        only = local_ci.select_steps(steps, profile="quick", only=["offline"], skip=[])
        assert [s.id for s in only] == ["offline"]
        skipped = local_ci.select_steps(steps, profile="quick", only=[], skip=["bandit"])
        assert "bandit" not in {s.id for s in skipped}

    def test_unknown_step_id_is_rejected(self):
        with pytest.raises(ValueError, match="unknown step id"):
            local_ci.select_steps(_steps(), profile="pr", only=["nope"], skip=[])


# --------------------------------------------------------------------------- running


class TestRunning:
    def test_all_pass_exits_zero_in_order(self):
        code, text, runner = _run(["--profile", "quick"])
        assert code == 0
        assert "all selected steps passed" in text
        assert [c[0] for c in runner.calls][:1] == [sys.executable]
        quick_ids = [s.id for s in local_ci.select_steps(_steps(), profile="quick", only=[], skip=[])]
        # ml steps are path-gated (changed=[]) so they skip; everything else ran, in table order
        ran = [k for k in (FakeRunner()._key(c) for c in runner.calls)]
        assert ran == [i for i in quick_ids if i not in {"ml-audit", "ml-lookahead"}]

    def test_a_failing_step_makes_the_exit_code_nonzero_and_others_still_run(self):
        runner = FakeRunner(codes={"lint": 1})
        code, text, _ = _run(["--profile", "quick"], runner=runner)
        assert code == 1
        status = _statuses(text)
        assert status["lint"] == local_ci.FAIL and status["bandit"] == local_ci.PASS
        assert "FAILED: lint" in text

    def test_fail_fast_stops_and_labels_the_rest(self):
        runner = FakeRunner(codes={"lint": 1})
        code, text, _ = _run(["--profile", "quick", "--fail-fast"], runner=runner)
        assert code == 1
        status = _statuses(text)
        assert status["lint"] == local_ci.FAIL
        assert all(v == local_ci.SKIPPED for k, v in status.items() if k != "lint")
        assert "stopped by --fail-fast" in text

    def test_timeout_is_a_failure(self):
        runner = FakeRunner(raises={"lint": subprocess.TimeoutExpired(cmd="x", timeout=1)})
        code, text, _ = _run(["--only", "lint"], runner=runner)
        assert code == 1 and _statuses(text)["lint"] == local_ci.TIMEOUT

    def test_a_command_that_cannot_start_is_an_error_not_a_skip(self):
        runner = FakeRunner(raises={"lint": OSError("exec format error")})
        code, text, _ = _run(["--only", "lint"], runner=runner)
        assert code == 1 and _statuses(text)["lint"] == local_ci.ERROR

    def test_missing_tool_is_an_error_not_a_skip(self, monkeypatch):
        monkeypatch.setattr(local_ci.shutil, "which", lambda name: None if name == "uvx" else f"/usr/bin/{name}")
        code, text, runner = _run(["--only", "bandit"])
        assert code == 1
        assert _statuses(text)["bandit"] == local_ci.ERROR
        assert "executable not found: uvx" in text
        assert runner.calls == []  # never attempted


class TestEnvPrefix:
    def test_the_runner_receives_the_env_prefixed_command(self):
        code, text, runner = _run(["--only", "offline"])
        assert code == 0
        assert runner.calls[0][:1 + len(FULL_THREAD_CAP)] == ("env", *FULL_THREAD_CAP)
        for assignment in FULL_THREAD_CAP:  # and every one is visible in the printed command
            assert assignment in text, assignment

    def test_a_serial_step_runs_without_a_prefix(self):
        code, text, runner = _run(["--only", "lint"])
        assert runner.calls[0][0] == sys.executable

    def test_list_shows_the_prefix(self):
        code, text, _ = _run(["--list"])
        assert "env " + " ".join(FULL_THREAD_CAP) + " " in text

    def test_missing_env_program_is_an_error_not_a_skip(self, monkeypatch):
        monkeypatch.setattr(local_ci.shutil, "which",
                            lambda name: None if name == "env" else f"/usr/bin/{name}")
        code, text, runner = _run(["--only", "offline"])
        assert code == 1 and _statuses(text)["offline"] == local_ci.ERROR
        assert "executable not found: env" in text
        assert runner.calls == []


class TestCoverageDependency:
    def test_coverage_runs_after_a_passing_offline(self):
        code, text, runner = _run(["--only", "offline,coverage"])
        assert code == 0
        assert _statuses(text) == {"offline": local_ci.PASS, "coverage": local_ci.PASS}

    def test_coverage_is_skipped_when_offline_fails(self):
        runner = FakeRunner(codes={"offline": 1})
        code, text, _ = _run(["--only", "offline,coverage"], runner=runner)
        status = _statuses(text)
        assert code == 1
        assert status["offline"] == local_ci.FAIL and status["coverage"] == local_ci.SKIPPED
        assert "needs offline to pass first" in text

    def test_coverage_alone_is_skipped_not_passed(self):
        """A .coverage file left by an earlier run (maybe on another branch) is not evidence that
        THIS tree meets the floor: coverage needs offline to pass in the same run."""
        code, text, runner = _run(["--only", "coverage"])
        assert code == 0 and _statuses(text) == {"coverage": local_ci.SKIPPED}
        assert "needs offline in this run" in text
        assert runner.calls == []

    def test_coverage_is_skipped_when_offline_is_skipped(self):
        code, text, runner = _run(["--only", "offline,coverage", "--skip", "offline"])
        assert _statuses(text) == {"coverage": local_ci.SKIPPED} and runner.calls == []

    def test_no_coverage_is_labelled(self):
        code, text, runner = _run(["--only", "offline,coverage", "--no-coverage"])
        assert code == 0
        assert _statuses(text)["coverage"] == local_ci.SKIPPED
        assert "--no-coverage given" in text
        assert all("--cov" not in c for c in runner.calls)


class TestPathGatedMlSteps:
    ML = ["--only", "ml-audit,ml-lookahead"]

    def test_skipped_when_no_watched_path_changed(self):
        code, text, runner = _run(self.ML, changed=lambda base: ["README.md", "docs/RUNBOOK.md"])
        assert code == 0 and runner.calls == []
        assert set(_statuses(text).values()) == {local_ci.SKIPPED}
        assert "no watched path changed vs origin/main" in text

    @pytest.mark.parametrize("path", ["ml/train_lgbm.py", "sizing/kelly.py",
                                      "scripts/backfill_forecast_backfill_x.py",
                                      "forecasting_engine.py"])
    def test_runs_when_a_watched_path_changed(self, path):
        code, text, runner = _run(self.ML, changed=lambda base: ["README.md", path])
        assert code == 0 and len(runner.calls) == 2
        assert set(_statuses(text).values()) == {local_ci.PASS}

    def test_runs_when_git_cannot_say(self):
        """Fail closed: unknown change set means RUN the gate, never skip it."""
        code, text, runner = _run(self.ML, changed=lambda base: None)
        assert len(runner.calls) == 2
        assert "running to be safe" in text

    def test_all_paths_forces_the_run(self):
        code, text, runner = _run(self.ML + ["--all-paths"], changed=lambda base: [])
        assert len(runner.calls) == 2

    def test_base_ref_is_passed_through(self):
        seen = []
        _run(self.ML + ["--base", "origin/dev"], changed=lambda base: seen.append(base) or [])
        assert seen == ["origin/dev"]


class TestListAndDryRun:
    def test_list_shows_every_step_and_runs_nothing(self):
        class Boom:
            def __call__(self, *a, **k):
                raise AssertionError("nothing may execute under --list")

        code, text, _ = _run(["--list"], runner=Boom())
        assert code == 0
        for step in _steps():
            assert step.id in text

    def test_dry_run_shows_selected_commands_and_runs_nothing(self):
        class Boom:
            def __call__(self, *a, **k):
                raise AssertionError("nothing may execute under --dry-run")

        code, text, _ = _run(["--dry-run", "--only", "lint"], runner=Boom())
        assert code == 0 and "ruff check ." in text and "bandit" not in text


class TestUsage:
    def test_unknown_step_is_a_usage_error(self):
        with pytest.raises(SystemExit) as exc:
            _run(["--only", "nosuchstep"])
        assert exc.value.code == 2

    def test_selecting_nothing_is_a_usage_error(self):
        with pytest.raises(SystemExit) as exc:
            _run(["--profile", "quick", "--skip", ",".join(s.id for s in _steps())])
        assert exc.value.code == 2


class TestRunOrder:
    def test_seconds_long_steps_run_before_the_long_suites(self):
        """A typo or a missing node_modules must be reported before ~10 minutes of pytest."""
        ids = [s.id for s in _steps()]
        first_suite = ids.index("offline")
        for sid in ("lint", "webapp-typecheck", "webapp-test", "webapp-build", "bandit",
                    "ml-audit", "ml-lookahead"):
            assert ids.index(sid) < first_suite, sid

    def test_security_tools_are_pinned(self):
        by = {s.id: s.cmd for s in _steps()}
        assert by["bandit"][1] == local_ci.BANDIT_PIN and "@" in local_ci.BANDIT_PIN
        assert local_ci.PIP_AUDIT_PIN in by["pip-audit"] and "@" in local_ci.PIP_AUDIT_PIN

    def test_only_the_multi_worker_pytest_steps_are_heavy(self):
        """A step that fans out across workers must hold the suite lock (16 GB Mac)."""
        heavy = {s.id for s in _steps() if s.heavy}
        assert heavy == {"offline", "slow", "nightly", "ml-lookahead"}
        assert heavy == {s.id for s in _steps() if local_ci.WORKERS_TOKEN in s.cmd}

    def test_every_profile_that_bundles_the_webapp_also_typechecks_it_first(self):
        """webapp-build runs `vite build` only, so the typecheck step must go with it."""
        ids = [s.id for s in _steps()]
        assert ids.index("webapp-typecheck") < ids.index("webapp-build")
        for profile in local_ci.PROFILES:
            chosen = {s.id for s in _steps() if profile in s.profiles}
            assert "webapp-build" not in chosen or "webapp-typecheck" in chosen, profile
        scripts = json.loads((REPO_ROOT / "webapp" / "package.json").read_text())["scripts"]
        assert scripts["build:bundle"] == "vite build"
        assert scripts["typecheck"] == "tsc --noEmit"
        assert scripts["build"].startswith("tsc --noEmit && ")  # a manual build still typechecks


class TestWorkers:
    @pytest.mark.parametrize("cpus,gib,expected", [
        (10, 8.0, 4),    # memory-bound: (8 - 3 reserve) / 1.25
        (10, 3.0, 1),    # everything inside the reserve: still one worker
        (10, 64.0, 8),   # capped
        (4, 64.0, 3),    # one core left free
        (10, 0.5, 1),    # never zero
        (1, 64.0, 1),    # never zero
    ])
    def test_auto_workers(self, cpus, gib, expected):
        assert local_ci.auto_workers(cpus=cpus, available_bytes=gib * 2**30) == expected

    def test_auto_measures_once_and_fills_every_suite(self):
        calls = []

        def measure():
            calls.append(1)
            return "5", "test"

        code, text, runner = _run(["--only", "offline,slow"], measure=measure)
        assert code == 0 and calls == [1]
        for cmd in runner.calls:
            assert cmd[cmd.index("-n") + 1] == "5"
            assert local_ci.WORKERS_TOKEN not in cmd
        assert "workers: 5 (test)" in text

    def test_explicit_workers_never_measures(self):
        def measure():
            raise AssertionError("--workers N must not measure")

        code, _, runner = _run(["--only", "offline", "--workers", "2"], measure=measure)
        assert code == 0 and runner.calls[0][runner.calls[0].index("-n") + 1] == "2"

    def test_no_suite_no_measurement(self):
        def measure():
            raise AssertionError("no xdist step selected")

        code, _, _ = _run(["--profile", "quick"], measure=measure)
        assert code == 0

    @pytest.mark.parametrize("bad", ["0", "-1", "many"])
    def test_bad_workers_is_a_usage_error(self, bad):
        with pytest.raises(SystemExit) as exc:
            _run(["--only", "offline", "--workers", bad])
        assert exc.value.code == 2

    def test_measure_workers_returns_a_count(self):
        count, how = local_ci.measure_workers()
        assert count == "auto" or int(count) >= 1
        assert how


class TestSuiteLock:
    def test_second_holder_is_refused_with_no_wait_and_names_the_first(self, tmp_path):
        path = tmp_path / "locks" / "suite.lock"
        first = local_ci.SuiteLock(path, wait=False, out=io.StringIO(), describe="first run")
        second = local_ci.SuiteLock(path, wait=False, out=io.StringIO())
        assert first.acquire() is None and first.held
        why = second.acquire()
        assert why is not None and "first run" in why and "--no-wait" in why
        assert not second.held
        first.release()
        assert second.acquire() is None
        second.release()

    def test_waiting_holder_gets_it_after_release(self, tmp_path):
        path = tmp_path / "suite.lock"
        first = local_ci.SuiteLock(path, wait=False, out=io.StringIO())
        assert first.acquire() is None
        out = io.StringIO()
        waiter = local_ci.SuiteLock(path, wait=True, out=out, poll_seconds=0.01, notify_seconds=0.0)
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 3:
                first.release()

        original = local_ci.time.sleep
        local_ci.time.sleep = fake_sleep
        try:
            assert waiter.acquire() is None
        finally:
            local_ci.time.sleep = original
        assert len(sleeps) == 3 and "waiting for the suite lock" in out.getvalue()
        waiter.release()

    def test_heavy_step_with_no_wait_is_an_error_and_light_steps_still_ran(self, tmp_path):
        path = tmp_path / "suite.lock"
        holder = local_ci.SuiteLock(path, wait=False, out=io.StringIO(), describe="other session")
        assert holder.acquire() is None
        try:
            code, text, runner = _run(["--only", "lint,offline", "--no-wait"], lock_path=path)
        finally:
            holder.release()
        status = _statuses(text)
        assert code == 1
        assert status == {"lint": local_ci.PASS, "offline": local_ci.ERROR}
        assert "other session" in text
        assert [FakeRunner()._key(c) for c in runner.calls] == ["lint"]

    def test_lock_is_released_when_the_run_ends(self, tmp_path):
        path = tmp_path / "suite.lock"
        code, _, _ = _run(["--only", "offline"], lock_path=path)
        assert code == 0
        probe = local_ci.SuiteLock(path, wait=False, out=io.StringIO())
        assert probe.acquire() is None
        probe.release()

    def test_lock_is_released_when_the_runner_raises(self, tmp_path):
        path = tmp_path / "suite.lock"

        def boom(cmd, timeout, cwd):
            raise RuntimeError("unexpected")

        with pytest.raises(RuntimeError):
            _run(["--only", "offline"], runner=boom, lock_path=path)
        probe = local_ci.SuiteLock(path, wait=False, out=io.StringIO())
        assert probe.acquire() is None
        probe.release()

    def test_quick_profile_never_takes_the_lock(self, tmp_path):
        path = tmp_path / "suite.lock"
        code, _, _ = _run(["--profile", "quick"], lock_path=path)
        assert code == 0 and not path.exists()

    def test_workers_are_measured_after_the_lock_is_held(self, tmp_path):
        path = tmp_path / "suite.lock"
        seen = []

        def measure():
            probe = local_ci.SuiteLock(path, wait=False, out=io.StringIO())
            seen.append(probe.acquire())  # must be refused: this run already holds it
            return "3", "test"

        code, _, _ = _run(["--only", "offline"], lock_path=path, measure=measure)
        assert code == 0 and len(seen) == 1 and seen[0] is not None

    def test_default_lock_path_is_machine_wide(self):
        from settings import settings

        path = local_ci.default_lock_path()
        assert path.name == "local_ci_suite.lock"
        assert Path(settings.LOCAL_DATA_ROOT).expanduser() in path.parents


class TestPreflightAndInterrupts:
    def test_missing_node_modules_is_an_error_with_the_fix(self, _fake_repo_root):
        (_fake_repo_root / "webapp" / "node_modules").rmdir()
        code, text, runner = _run(["--only", "webapp-typecheck,webapp-test,lint"])
        status = _statuses(text)
        assert code == 1
        assert status["webapp-typecheck"] == status["webapp-test"] == local_ci.ERROR
        assert status["lint"] == local_ci.PASS
        assert "npm ci --prefix webapp" in text
        assert [FakeRunner()._key(c) for c in runner.calls] == ["lint"]

    def test_ctrl_c_records_an_error_and_stops(self):
        runner = FakeRunner(raises={"lint": KeyboardInterrupt()})
        code, text, _ = _run(["--profile", "quick"], runner=runner)
        status = _statuses(text)
        assert code == 1 and status["lint"] == local_ci.ERROR and "interrupted" in text
        assert all(v == local_ci.SKIPPED for k, v in status.items() if k != "lint")

    def test_summary_names_what_was_tested(self):
        code, text, _ = _run(["--only", "lint"])
        assert "tested: HEAD abc123 (test checkout)" in text.split("== summary", 1)[1]

    def test_describe_checkout_names_head_and_interpreter(self):
        text = local_ci.describe_checkout()
        assert "HEAD " in text and sys.executable in text


class TestVenvCheck:
    def test_project_venv_is_fine(self):
        assert local_ci.venv_problem("/repo/.venv", "/usr") == ""

    @pytest.mark.parametrize("prefix,base", [("/opt/homebrew/py", "/opt/homebrew/py"),
                                             ("/home/x/other-env", "/usr")])
    def test_non_venv_is_a_problem(self, prefix, base):
        assert local_ci.venv_problem(prefix, base)

    def test_pip_audit_outside_venv_is_an_error_and_never_runs(self, monkeypatch):
        monkeypatch.setattr(local_ci.sys, "prefix", "/opt/homebrew/py")
        monkeypatch.setattr(local_ci.sys, "base_prefix", "/opt/homebrew/py")
        code, text, runner = _run(["--only", "pip-audit,lint"])
        status = _statuses(text)
        assert code == 1 and status["pip-audit"] == local_ci.ERROR and status["lint"] == local_ci.PASS
        assert "./setup.sh" in text
        assert [FakeRunner()._key(c) for c in runner.calls] == ["lint"]


class TestDefaultRunner:
    def test_success_and_failure_exit_codes(self, tmp_path):
        assert local_ci.default_runner(["sh", "-c", "exit 0"], 30, tmp_path) == 0
        assert local_ci.default_runner(["sh", "-c", "exit 3"], 30, tmp_path) == 3

    def test_timeout_kills_the_whole_process_group(self, tmp_path):
        """subprocess.run(timeout=) killed only the leader; xdist/vitest workers outlived it."""
        pidfile = tmp_path / "child.pid"
        script = f"sleep 60 & echo $! > {pidfile}; wait"
        with pytest.raises(subprocess.TimeoutExpired):
            local_ci.default_runner(["sh", "-c", script], 1, tmp_path)
        child = int(pidfile.read_text().strip())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(child, 9)
            pytest.fail("the step's background child survived the timeout")


# --------------------------------------------------------------------------- git helper


class TestChangedFiles:
    def test_unions_committed_uncommitted_and_untracked(self, monkeypatch):
        outputs = iter(["a.py\nb.py\n", "b.py\nc.py\n", "d.py\n"])

        def fake_run(cmd, **kwargs):
            assert "timeout" in kwargs  # repo rule: every subprocess call has a timeout
            if cmd[1] == "diff":  # a moved file must list its old path too
                assert "--no-renames" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout=next(outputs), stderr="")

        monkeypatch.setattr(local_ci.subprocess, "run", fake_run)
        assert local_ci.changed_files("origin/main") == ["a.py", "b.py", "c.py", "d.py"]

    def test_none_when_git_fails(self, monkeypatch):
        monkeypatch.setattr(local_ci.subprocess, "run",
                            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 128, stdout="", stderr="bad ref"))
        assert local_ci.changed_files("nope") is None

    def test_none_when_git_is_missing(self, monkeypatch):
        def boom(cmd, **kw):
            raise FileNotFoundError("git")

        monkeypatch.setattr(local_ci.subprocess, "run", boom)
        assert local_ci.changed_files("origin/main") is None


class TestDotenvExportsDoNotReachSteps:
    """bootstrap() copies .env into os.environ; local_ci.py must take it back out before any
    step (a child process) inherits it, or the operator's .env reaches pytest as real shell env
    (docs/known_issues/pytest_loads_live_dotenv_2026_11.md, the 2026-11-25 Mac nightly)."""

    def test_keys_added_by_dotenv_are_removed_and_shell_values_restored(self):
        shell = {"PATH": "/usr/bin", "DEFAULT_TICKERS": "SHELL"}
        env = dict(shell)
        env["RAG_INDEX_LOOKBACK_DAYS"] = "669"
        env["PAPER_PIPELINE_ATR_STOP_MULTIPLE"] = "2.5"
        env["DEFAULT_TICKERS"] = "SHELL"  # override=False: the shell value already won
        removed = local_ci.drop_dotenv_exports(shell, env)
        assert removed == ["PAPER_PIPELINE_ATR_STOP_MULTIPLE", "RAG_INDEX_LOOKBACK_DAYS"]
        assert env == shell

    def test_a_changed_shell_value_is_put_back(self):
        shell = {"FOO": "shell"}
        env = {"FOO": "dotenv"}
        assert local_ci.drop_dotenv_exports(shell, env) == []
        assert env == {"FOO": "shell"}

    def test_entrypoint_strips_what_bootstrap_loaded_before_main_runs(self, monkeypatch):
        import scripts._bootstrap as boot

        monkeypatch.delenv("STOCKPY_TEST_DOTENV_ONLY_KEY", raising=False)

        def fake_bootstrap():
            os.environ["STOCKPY_TEST_DOTENV_ONLY_KEY"] = "from-dotenv"

        seen = {}

        def fake_main(lock_path=None):
            seen["value"] = os.environ.get("STOCKPY_TEST_DOTENV_ONLY_KEY")
            return 0

        monkeypatch.setattr(boot, "bootstrap", fake_bootstrap)
        monkeypatch.setattr(local_ci, "main", fake_main)
        monkeypatch.setattr(local_ci, "default_lock_path", lambda: None)
        assert local_ci._entrypoint() == 0
        assert seen == {"value": None}
        assert "STOCKPY_TEST_DOTENV_ONLY_KEY" not in os.environ


class TestNightlyCoverageDependency:
    """The nightly run hits live services, so one upstream failure must not also
    switch off the coverage floor for that night: a finished pytest run (exit 0,
    or 1 = some tests failed) has written this run's coverage data. Any other
    ending has not, so the floor is skipped with the reason."""

    ONLY = ["--only", "nightly,nightly-coverage"]

    def test_runs_after_a_passing_nightly(self):
        code, text, _ = _run(self.ONLY)
        assert code == 0
        assert _statuses(text) == {"nightly": local_ci.PASS, "nightly-coverage": local_ci.PASS}

    def test_still_judged_when_some_tests_failed(self):
        code, text, _ = _run(self.ONLY, runner=FakeRunner(codes={"nightly": 1}))
        assert code == 1  # the run is still red
        assert _statuses(text) == {"nightly": local_ci.FAIL, "nightly-coverage": local_ci.PASS}

    @pytest.mark.parametrize("exit_code", [2, 3, 4, 5, -9])
    def test_skipped_when_pytest_did_not_finish(self, exit_code):
        runner = FakeRunner(codes={"nightly": exit_code})
        code, text, _ = _run(self.ONLY, runner=runner)
        assert code == 1
        assert _statuses(text)["nightly-coverage"] == local_ci.SKIPPED
        assert "needs nightly to finish first" in text
        assert len(runner.calls) == 1

    def test_skipped_when_nightly_times_out(self):
        runner = FakeRunner(raises={"nightly": subprocess.TimeoutExpired("pytest", 1)})
        code, text, _ = _run(self.ONLY, runner=runner)
        assert code == 1
        assert _statuses(text) == {"nightly": local_ci.TIMEOUT, "nightly-coverage": local_ci.SKIPPED}

    def test_skipped_without_a_nightly_run_to_judge(self):
        code, text, runner = _run(["--only", "nightly-coverage"])
        assert _statuses(text)["nightly-coverage"] == local_ci.SKIPPED
        assert "needs nightly in this run" in text
        assert runner.calls == []

    def test_a_missed_floor_fails_the_run(self):
        # nightly-coverage runs the same command as the "coverage" step.
        code, text, _ = _run(self.ONLY, runner=FakeRunner(codes={"coverage": 2}))
        assert code == 1
        assert _statuses(text)["nightly-coverage"] == local_ci.FAIL

    def test_a_failed_audit_does_not_stop_the_nightly_suite(self):
        runner = FakeRunner(codes={"pip-audit": 1})
        code, text, _ = _run(["--profile", "nightly"], runner=runner)
        status = _statuses(text)
        if sys.prefix == sys.base_prefix:
            pytest.skip("pip-audit is a preflight error outside a virtualenv")
        assert code == 1
        assert status == {"pip-audit": local_ci.FAIL, "nightly": local_ci.PASS,
                          "nightly-coverage": local_ci.PASS}

    def test_real_tools_judge_coverage_after_a_failing_test(self, tmp_path, monkeypatch):
        """The two facts the rule rests on, checked against the installed pytest and
        pytest-cov: a failing test exits 1, and this run's coverage data is still
        written (and replaces an older file)."""
        monkeypatch.setattr(local_ci.shutil, "which", shutil.which)
        root = tmp_path / "project"
        (root / "tests").mkdir(parents=True)
        (root / ".coveragerc").write_text(
            "[run]\nsource = .\nomit = tests/*\n[report]\nfail_under = 90\n", encoding="utf-8")
        (root / "covered.py").write_text(
            "def used():\n    return 1\n\n\ndef unused():\n    a = 2\n    b = 3\n    return a + b\n",
            encoding="utf-8")
        (root / "tests" / "test_one.py").write_text(
            "import sys, pathlib\n"
            "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))\n"
            "import covered\n\n\n"
            "def test_fails_after_running_code():\n    assert covered.used() == 2\n",
            encoding="utf-8")
        (root / ".coverage").write_text("left over from an earlier run", encoding="utf-8")

        out = io.StringIO()
        code = local_ci.main(self.ONLY + ["--workers", "1"], out=out, root=root,
                             describe=lambda: "tmp project", changed=lambda base: [])
        status = _statuses(out.getvalue())
        assert code == 1
        # 3 of 6 statements run: below the 90% floor, so it was really measured.
        assert status == {"nightly": local_ci.FAIL, "nightly-coverage": local_ci.FAIL}
        assert (root / ".coverage").read_bytes()[:15] == b"SQLite format 3"


class TestTimeoutInterruptsFirst:
    """2026-11-26: the 2026-11-25 nightly timed out at 99% and its log named no
    failure -- SIGTERM/SIGKILL stop pytest before its short test summary. A
    timed-out step now gets SIGINT first (pytest's KeyboardInterrupt path prints
    the summary), then the old SIGTERM/SIGKILL."""

    def test_step_gets_sigint_and_its_summary_is_written(self, tmp_path):
        out = tmp_path / "summary.txt"
        script = (
            "import signal, sys, time\n"
            "def on_int(*_):\n"
            f"    open({str(out)!r}, 'w').write('short test summary info: FAILED x')\n"
            "    sys.exit(2)\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "time.sleep(60)\n"
        )
        with pytest.raises(subprocess.TimeoutExpired):
            local_ci.default_runner([sys.executable, "-c", script], 1, tmp_path)
        assert out.read_text() == "short test summary info: FAILED x"

    def test_a_step_ignoring_sigint_is_still_killed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(local_ci, "INTERRUPT_GRACE_SECONDS", 0.5)
        script = "import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\ntime.sleep(60)\n"
        start = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            local_ci.default_runner([sys.executable, "-c", script], 1, tmp_path)
        assert time.monotonic() - start < 20

    def test_nightly_budget_fits_before_the_daemon_window(self):
        by = {s.id: s for s in _steps()}
        wrapper = (REPO_ROOT / "scripts" / "nightly_local_ci.sh").read_text(encoding="utf-8")
        wait = int(re.search(r"NIGHTLY_CI_PRECHECK_WAIT_SECONDS:-(\d+)", wrapper).group(1))
        # 20:30 start (the plist) + the longest precheck wait + the budget must end
        # before the Sunday 02:00 weekly-edgar job (and so before 04:00).
        assert by["nightly"].timeout == 18000
        assert 20.5 + wait / 3600 + by["nightly"].timeout / 3600 <= 24 + 2


def test_second_ctrl_c_during_the_sigint_grace_still_kills_the_group(monkeypatch):
    # Batch review #5: a KeyboardInterrupt while _kill_group waited out the
    # SIGINT grace escaped before SIGTERM/SIGKILL, leaving the step running
    # after local_ci exited (and released the suite lock).
    import signal
    import threading

    monkeypatch.setattr(local_ci, "INTERRUPT_GRACE_SECONDS", 30.0)
    child = "import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\ntime.sleep(60)\n"
    proc = subprocess.Popen([sys.executable, "-c", child], start_new_session=True)
    time.sleep(0.3)
    timer = threading.Timer(0.5, lambda: os.kill(os.getpid(), signal.SIGINT))
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            local_ci._kill_group(proc)
        assert proc.wait(timeout=5) is not None  # the group was killed, not left running
    finally:
        timer.cancel()
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


class TestRepoGuards:
    """Tree-wide guards belong to no changed module, so the quick gate runs them by marker."""

    #: Files that match the scan signs below but are not repo-wide guards, with the reason.
    NOT_GUARDS = {
        "test_hook_verify_cache.py": "lists files of a temporary git repo it builds",
        "test_preflight.py": "mocks the ls-files call of the check it tests",
    }
    #: How a test file says it reads the whole tree (built so this file does not match itself).
    SCAN_SIGNS = ("iter_repo" + "_files(", '"ls' + '-files"', "ls" + " -files", 'rglob("*' + '.py")',
                  'rglob("test_*' + '.py")')

    MARKED = re.compile(r"^\s*@pytest\.mark\.repo_guard\b", re.M)

    def test_the_quick_gate_runs_the_marked_guards(self):
        step = {s.id: s for s in _steps()}["repo-guards"]
        assert step.profiles == ("quick",)  # "pr" already runs them in the offline suite
        assert step.cmd[step.cmd.index("-m", 2) + 1] == "repo_guard"
        assert set(local_ci.REPO_GUARD_TESTS) <= set(step.cmd)
        # A fixed, small worker count and no suite lock: a quick run must never wait behind a suite.
        assert step.cmd[step.cmd.index("-n") + 1] == "2" and not step.heavy

    @pytest.mark.repo_guard
    def test_the_gate_lists_exactly_the_files_that_have_a_guard(self):
        """The step names its files (collecting all of tests/ to select by marker costs minutes)."""
        marked = {f"tests/{p.name}" for p in (REPO_ROOT / "tests").glob("test_*.py")
                  if self.MARKED.search(p.read_text(encoding="utf-8"))}
        assert set(local_ci.REPO_GUARD_TESTS) == marked
        assert list(local_ci.REPO_GUARD_TESTS) == sorted(local_ci.REPO_GUARD_TESTS)

    @pytest.mark.repo_guard
    def test_every_whole_tree_scanner_is_marked(self):
        unmarked = []
        for path in sorted((REPO_ROOT / "tests").glob("test_*.py")):
            text = path.read_text(encoding="utf-8")
            scans = any(sign in text for sign in self.SCAN_SIGNS)
            if scans and not self.MARKED.search(text) and path.name not in self.NOT_GUARDS:
                unmarked.append(path.name)
        assert not unmarked, (
            "these test files scan the tree; mark the scanning test @pytest.mark.repo_guard "
            f"(or add the file to NOT_GUARDS with a reason): {unmarked}"
        )
