"""
tests/test_local_ci_memory_guard.py
===================================
The memory guard in scripts/local_ci.py (added 2026-11-25 after the 16 GB Mac mini ran out of
RAM; docs/known_issues/mac_mini_ram_exhaustion_2026_11.md):

* ``--max-workers`` caps ``--workers auto``;
* the mid-run guard (``guarded_runner``) kills a step's whole process group and reports ERROR
  when free memory stays low, and stops later steps;
* ``--precheck-gib`` / ``--precheck-wait`` defer the whole run (exit 75, nothing runs) while
  the machine is busy, and run it once it frees up.

No real suite runs here: the runner and memory samples are fakes, except the process-group
test, which runs a tiny ``sh`` tree.
"""
from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path

import pytest

from scripts import local_ci
from shared.memory_guard import GIB, MemorySnapshot
from tests.test_local_ci import FakeRunner, _run, _statuses  # noqa: F401 - reuse the fakes


def _snap(avail_gib: float, pressure=None) -> MemorySnapshot:
    return MemorySnapshot(total_bytes=16 * GIB, available_bytes=int(avail_gib * GIB),
                          swap_used_bytes=None, swap_total_bytes=None, pressure_level=pressure)


@pytest.fixture(autouse=True)
def _tools_exist(monkeypatch):
    monkeypatch.setattr(local_ci.shutil, "which", lambda name: f"/usr/bin/{name}")


@pytest.fixture(autouse=True)
def _fake_repo_root(tmp_path, monkeypatch):
    (tmp_path / "webapp" / "node_modules").mkdir(parents=True)
    monkeypatch.setattr(local_ci, "REPO_ROOT", tmp_path)
    return tmp_path


class TestMaxWorkers:
    def test_caps_auto(self):
        code, text, runner = _run(["--only", "offline", "--max-workers", "2"],
                                  measure=lambda: ("6", "test sizing"))
        assert code == 0
        assert runner.calls[0][runner.calls[0].index("-n") + 1] == "2"
        assert "capped by --max-workers 2" in text

    def test_leaves_a_smaller_auto_alone(self):
        _, _, runner = _run(["--only", "offline", "--max-workers", "5"],
                            measure=lambda: ("3", "test sizing"))
        assert runner.calls[0][runner.calls[0].index("-n") + 1] == "3"

    def test_xdist_auto_fallback_becomes_the_cap(self):
        assert local_ci.cap_workers(("auto", "no psutil"), 3)[0] == "3"

    def test_explicit_workers_win(self):
        _, _, runner = _run(["--only", "offline", "--workers", "4", "--max-workers", "2"])
        assert runner.calls[0][runner.calls[0].index("-n") + 1] == "4"

    @pytest.mark.parametrize("bad", ["0", "-2", "x"])
    def test_bad_value_is_a_usage_error(self, bad):
        with pytest.raises(SystemExit) as exc:
            _run(["--only", "offline", "--max-workers", bad])
        assert exc.value.code == 2


class TestMemoryEmergency:
    def test_unmeasurable_is_never_an_emergency(self):
        assert local_ci.memory_emergency(None, 1.0) is None

    def test_low_free_memory(self):
        assert "below 1 GiB" in local_ci.memory_emergency(_snap(0.5), 1.0)

    def test_critical_pressure_even_with_free_memory(self):
        assert "critical" in local_ci.memory_emergency(_snap(8.0, pressure=4), 1.0)

    def test_warn_pressure_is_not_an_emergency(self):
        assert local_ci.memory_emergency(_snap(8.0, pressure=2), 1.0) is None


class TestGuardedRunner:
    def test_passes_exit_codes_through_when_memory_is_fine(self, tmp_path):
        run = local_ci.guarded_runner(floor_gib=1.0, sample=lambda: _snap(8.0), poll_seconds=0.05)
        assert run(["sh", "-c", "exit 0"], 30, tmp_path) == 0
        assert run(["sh", "-c", "exit 3"], 30, tmp_path) == 3

    def test_one_dip_is_tolerated(self, tmp_path):
        samples = iter([_snap(0.2)] + [_snap(8.0)] * 1000)
        run = local_ci.guarded_runner(floor_gib=1.0, sample=lambda: next(samples),
                                      poll_seconds=0.05, strikes=3)
        assert run(["sh", "-c", "sleep 0.5; exit 0"], 30, tmp_path) == 0

    def test_sustained_low_memory_kills_the_whole_group(self, tmp_path):
        pidfile = tmp_path / "child.pid"
        run = local_ci.guarded_runner(floor_gib=1.0, sample=lambda: _snap(0.3),
                                      poll_seconds=0.05, strikes=3)
        with pytest.raises(local_ci.MemoryAbort, match="below 1 GiB"):
            run(["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"], 60, tmp_path)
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
            pytest.fail("the step's background child survived the memory abort")

    def test_timeout_still_applies(self, tmp_path):
        run = local_ci.guarded_runner(floor_gib=1.0, sample=lambda: _snap(8.0), poll_seconds=0.05)
        with pytest.raises(local_ci.subprocess.TimeoutExpired):
            run(["sh", "-c", "sleep 30"], 1, tmp_path)

    def test_abort_is_an_error_and_stops_later_steps(self):
        runner = FakeRunner(raises={"offline": local_ci.MemoryAbort("free memory fell below 1 GiB")})
        code, text, _ = _run(["--only", "offline,slow"], runner=runner)
        status = _statuses(text)
        assert code == 1
        assert status["offline"] == local_ci.ERROR and status["slow"] == local_ci.SKIPPED
        assert "aborted to protect the machine" in text

    def test_main_uses_the_guard_by_default_and_not_when_off(self, monkeypatch):
        built = []
        monkeypatch.setattr(local_ci, "guarded_runner",
                            lambda **kw: built.append(kw) or (lambda cmd, t, cwd: 0))
        local_ci.main(["--only", "lint"], runner=local_ci.default_runner, out=io.StringIO(),
                      describe=lambda: "t")
        assert built == [{"floor_gib": local_ci.DEFAULT_ABORT_BELOW_GIB}]
        built.clear()
        local_ci.main(["--only", "lint", "--abort-below-gib", "0"], runner=lambda c, t, w: 0,
                      out=io.StringIO(), describe=lambda: "t")
        assert built == []

    @pytest.mark.parametrize("bad", ["-1", "nan", "lots"])
    def test_bad_floor_is_a_usage_error(self, bad):
        with pytest.raises(SystemExit) as exc:
            _run(["--only", "lint", "--abort-below-gib", bad])
        assert exc.value.code == 2


class TestPrecheck:
    def _main(self, argv, answers, sleeps):
        out = io.StringIO()
        it = iter(answers)
        runner = FakeRunner()
        code = local_ci.main(argv, runner=runner, out=out, describe=lambda: "t",
                             measure=lambda: ("2", "test"), headroom=lambda: next(it),
                             sleep=sleeps.append)
        return code, out.getvalue(), runner

    def test_off_by_default(self):
        code, _, runner = self._main(["--only", "lint"], [], [])
        assert code == 0 and len(runner.calls) == 1

    def test_busy_machine_defers_and_runs_nothing(self):
        code, text, runner = self._main(["--only", "lint", "--precheck-gib", "6"],
                                        ["only 2.0 GiB available"], [])
        assert code == local_ci.EX_DEFERRED == 75
        assert runner.calls == []
        assert "deferred, nothing ran: only 2.0 GiB available" in text

    def test_waits_then_runs_once_the_machine_frees_up(self):
        sleeps = []
        code, text, runner = self._main(
            ["--only", "lint", "--precheck-gib", "6", "--precheck-wait", "3600"],
            ["pytest running", "pytest running", None], sleeps)
        assert code == 0 and len(runner.calls) == 1
        assert len(sleeps) == 2 and "memory precheck: ok" in text

    def test_wait_gives_up_at_the_deadline(self):
        now = [0.0]
        sleeps = []

        def sleep(s):
            sleeps.append(s)
            now[0] += s

        why = local_ci.wait_for_headroom(lambda: "busy", wait_seconds=150, out=io.StringIO(),
                                         poll_seconds=60, sleep=sleep, clock=lambda: now[0])
        assert why == "busy" and sleeps == [60, 60, 30]


def test_reserve_is_applied_in_the_sizing_note():
    count, how = local_ci.measure_workers()
    assert count == "auto" or int(count) >= 1
    assert count == "auto" or "reserve" in how


def test_memory_abort_skips_the_sigint_grace(tmp_path, monkeypatch):
    # Batch review #5 (2026-11-26): the SIGINT-first kill (#1500) gave a step up
    # to INTERRUPT_GRACE_SECONDS more during a memory emergency. A memory abort
    # now goes straight to SIGTERM/SIGKILL.
    monkeypatch.setattr(local_ci, "INTERRUPT_GRACE_SECONDS", 30.0)
    run = local_ci.guarded_runner(floor_gib=1.0, sample=lambda: _snap(0.3),
                                  poll_seconds=0.05, strikes=2)
    script = "import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\ntime.sleep(60)\n"
    start = time.monotonic()
    with pytest.raises(local_ci.MemoryAbort):
        run([sys.executable, "-c", script], 60, tmp_path)
    assert time.monotonic() - start < 10
