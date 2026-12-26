"""
tests/test_memory_guard.py
==========================
shared/memory_guard.py: the cheap, never-raising memory probes behind local_ci.py's memory
guard, the nightly precheck and the daemon's memory warning
(docs/known_issues/mac_mini_ram_exhaustion_2026_11.md).
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from shared import memory_guard as mg
from shared.memory_guard import GIB, HeavyJob, MemorySnapshot


def _snap(avail_gib: float, pressure=None) -> MemorySnapshot:
    return MemorySnapshot(total_bytes=16 * GIB, available_bytes=int(avail_gib * GIB),
                          swap_used_bytes=5 * GIB, swap_total_bytes=6 * GIB,
                          pressure_level=pressure)


class TestSnapshot:
    def test_reads_this_machine(self):
        snap = mg.read_snapshot()
        assert snap is not None  # psutil is pinned in requirements.txt
        assert 0 < snap.available_bytes <= snap.total_bytes
        assert "GiB available" in snap.describe()

    def test_none_without_psutil(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "psutil", None)  # makes `import psutil` raise
        assert mg.read_snapshot() is None
        assert mg.find_heavy_jobs() is None
        assert mg.process_rss_bytes() is None

    def test_pressure_names(self):
        assert _snap(4, 1).pressure_name == "normal"
        assert _snap(4, 2).pressure_name == "warn"
        assert _snap(4, 4).pressure_name == "critical"
        assert _snap(4, None).pressure_name == "unavailable"  # never guessed (CONSTRAINT #4)

    def test_describe_says_unavailable_swap_honestly(self):
        snap = MemorySnapshot(16 * GIB, 4 * GIB, None, None, None)
        assert "swap unavailable" in snap.describe()


class TestPressureLevel:
    def test_none_off_macos(self, monkeypatch):
        monkeypatch.setattr(mg.sys, "platform", "linux")
        assert mg.macos_pressure_level() is None

    def test_reads_sysctl_on_macos(self, monkeypatch):
        monkeypatch.setattr(mg.sys, "platform", "darwin")
        monkeypatch.setattr(mg.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
            a[0], 0, stdout="2\n", stderr=""))
        assert mg.macos_pressure_level() == 2

    @pytest.mark.parametrize("result", [
        subprocess.CompletedProcess([], 1, stdout="", stderr="unknown oid"),
        subprocess.CompletedProcess([], 0, stdout="garbage", stderr=""),
    ])
    def test_unreadable_is_none(self, monkeypatch, result):
        monkeypatch.setattr(mg.sys, "platform", "darwin")
        monkeypatch.setattr(mg.subprocess, "run", lambda *a, **k: result)
        assert mg.macos_pressure_level() is None

    def test_timeout_is_none(self, monkeypatch):
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(a[0], 5)
        monkeypatch.setattr(mg.sys, "platform", "darwin")
        monkeypatch.setattr(mg.subprocess, "run", boom)
        assert mg.macos_pressure_level() is None


class TestHeadroom:
    def test_plenty(self):
        assert mg.headroom_problem(_snap(10, 1), min_available_gib=6, heavy_jobs=[]) is None

    def test_too_little_free(self):
        assert "only 4.0 GiB available, need 6.0" in mg.headroom_problem(
            _snap(4, 1), min_available_gib=6, heavy_jobs=[])

    def test_warn_pressure_blocks_a_start(self):
        assert "pressure is warn" in mg.headroom_problem(_snap(10, 2), min_available_gib=6)

    def test_another_heavy_job_blocks_a_start(self):
        job = HeavyJob(123, 2 * GIB, "python -m pytest -n 3")
        why = mg.headroom_problem(_snap(10, 1), min_available_gib=6, heavy_jobs=[job])
        assert "1 other heavy job" in why and "pid 123" in why

    def test_unmeasurable_does_not_block(self):
        assert mg.headroom_problem(None, min_available_gib=6, heavy_jobs=None) is None


class TestHeavyJobs:
    def test_pattern_match(self):
        assert mg._is_heavy(["python", "-m", "pytest", "-n", "3"], mg.HEAVY_JOB_PATTERNS)
        assert mg._is_heavy(["node", "/x/node_modules/.bin/vitest", "run"], mg.HEAVY_JOB_PATTERNS)
        assert not mg._is_heavy(["python", "-m", "desktop.orchestrator_daemon"], mg.HEAVY_JOB_PATTERNS)

    def test_own_children_are_never_counted(self):
        marker = "memguard-own-child-7f3a"
        proc = subprocess.Popen(["sh", "-c", f"sleep 30 # {marker}"])
        try:
            assert mg.find_heavy_jobs(patterns=(marker,)) == []
        finally:
            proc.kill()
            proc.wait(timeout=10)

    def test_finds_a_foreign_job_once_with_its_tree(self, tmp_path):
        # The outer sh exits at once, so the inner sh (and its sleep) is orphaned: no longer in
        # our process tree, exactly like another agent's pytest run.
        import time
        marker = "memguard-foreign-7f3a"
        pidfile = tmp_path / "pid"
        subprocess.run(["sh", "-c", f'sh -c "sleep 30; : {marker}" >/dev/null 2>&1 & echo $! > {pidfile}'],
                       check=True, timeout=10)
        pid = int(pidfile.read_text().strip())
        try:
            found = []
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not found:
                found = mg.find_heavy_jobs(patterns=(marker,)) or []
                time.sleep(0.05)
            assert [j.pid for j in found] == [pid]  # the sh, not also its sleep child
            assert found[0].rss_bytes > 0
            assert mg.find_heavy_jobs(patterns=(marker,), exclude_pids=[pid]) == []
        finally:
            import psutil
            try:
                parent = psutil.Process(pid)
                for p in [*parent.children(recursive=True), parent]:
                    p.kill()
            except psutil.Error:
                pass


_TOP_OUTPUT = """Processes: 5 total, 2 running, 3 sleeping, 40 threads
2026/12/23 09:46:00
PhysMem: 15G used (2431M wired, 5400M compressor), 850M unused.

PID    MEM    COMMAND
5121   1917M  Python
14879  715M+  Google Chrome He
59278  545M-  Google Chrome
37419  1.5G   Claude Helper (R
635    420M   WindowServer
44922  100M   claude
777    900K   gone
"""

_PROCS = {
    5121: ("/x/Python.framework/Resources/Python.app/Contents/MacOS/Python",
           ["python", "-u", "-m", "desktop.orchestrator_daemon", "--token", "s3cret"]),
    14879: ("/Applications/Google Chrome.app/Contents/Frameworks/G.framework/Helpers/"
            "Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper", ["x"]),
    59278: ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", ["x"]),
    37419: ("/Applications/Claude.app/Contents/Frameworks/Claude Helper (Renderer).app/"
            "Contents/MacOS/Claude Helper (Renderer)", ["x"]),
    44922: ("/Users/k/.local/share/claude/versions/2.1.0", ["claude"]),
}


class TestTopMemoryUsers:
    @pytest.fixture
    def mac(self, monkeypatch):
        import psutil

        class FakeProcess:
            def __init__(self, pid):
                if pid == 635:
                    raise psutil.AccessDenied(pid)
                if pid not in _PROCS:
                    raise psutil.NoSuchProcess(pid)
                self._exe, self._cmd = _PROCS[pid]

            def exe(self):
                return self._exe

            def cmdline(self):
                return self._cmd

        monkeypatch.setattr(mg.sys, "platform", "darwin")
        monkeypatch.setattr(psutil, "Process", FakeProcess)

        def set_top(stdout, returncode=0):
            monkeypatch.setattr(mg.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
                a[0], returncode, stdout=stdout, stderr=""))
        set_top(_TOP_OUTPUT)
        return set_top

    def test_groups_helpers_under_their_app_largest_first(self, mac):
        users = mg.top_memory_users(limit=10)
        assert [(u.name, u.processes) for u in users] == [
            ("python desktop.orchestrator_daemon", 1), ("Claude", 1), ("Google Chrome", 2),
            ("WindowServer", 1), ("claude", 1), ("gone", 1)]
        assert users[2].bytes == (715 + 545) * 2**20
        assert users[2].describe() == "Google Chrome 1.2 GiB (2 processes)"

    def test_limit(self, mac):
        assert len(mg.top_memory_users(limit=2)) == 2

    def test_never_repeats_command_line_arguments(self, mac):
        assert "s3cret" not in repr(mg.top_memory_users(limit=10))

    @pytest.mark.parametrize("cmd,label", [
        (["python", "/a/b/tool.py", "--key", "s3cret"], "tool.py"),
        (["python", "-c", "print('s3cret')"], "inline code"),
        (["python", "-m"], None),
        (["python"], None),
    ])
    def test_script_label(self, cmd, label):
        assert mg._script_label(cmd) == label

    def test_unreadable_is_none_never_empty(self, mac):
        mac("", returncode=1)
        assert mg.top_memory_users() is None
        mac("no table here\n")
        assert mg.top_memory_users() is None

    def test_timeout_is_none(self, mac, monkeypatch):
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(a[0], 10)
        monkeypatch.setattr(mg.subprocess, "run", boom)
        assert mg.top_memory_users() is None

    def test_none_off_macos(self, monkeypatch):
        monkeypatch.setattr(mg.sys, "platform", "linux")
        assert mg.top_memory_users() is None
