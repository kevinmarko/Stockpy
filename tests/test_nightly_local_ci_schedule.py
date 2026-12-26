"""
tests/test_nightly_local_ci_schedule.py
=======================================
Pins the nightly local-CI launchd timer (scripts/com.investyo.nightly-local-ci.plist)
and its wrapper (scripts/nightly_local_ci.sh), and lints every launchd plist under
scripts/ so a malformed one (for example a "--" inside an XML comment) fails here
instead of at `launchctl load` time on the Mac.

The wrapper is exercised for real with a stub `make` first on PATH, from a copy of
the script in a temp checkout, so the test never runs the real suite and never
writes outside tmp_path.
"""
from __future__ import annotations

import os
import plistlib
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
PLIST = SCRIPTS / "com.investyo.nightly-local-ci.plist"
WRAPPER = SCRIPTS / "nightly_local_ci.sh"
ALL_PLISTS = sorted(SCRIPTS.glob("*.plist"))


# ---------------------------------------------------------------------------
# Lint for every plist in scripts/
# ---------------------------------------------------------------------------

def test_every_scripts_plist_is_found():
    assert PLIST in ALL_PLISTS
    assert len(ALL_PLISTS) >= 2


@pytest.mark.parametrize("path", ALL_PLISTS, ids=lambda p: p.name)
def test_plist_parses_and_label_matches_filename(path):
    data = plistlib.loads(path.read_bytes())
    assert data["Label"] == path.stem
    assert data["ProgramArguments"], "a launchd job needs ProgramArguments"


# ---------------------------------------------------------------------------
# The nightly timer
# ---------------------------------------------------------------------------

class TestNightlyPlist:
    data = plistlib.loads(PLIST.read_bytes())

    def test_runs_the_wrapper(self):
        assert self.data["ProgramArguments"] == [
            "/bin/bash", "__STOCKPY_REPO__/scripts/nightly_local_ci.sh",
        ]

    def test_once_a_day_outside_market_hours(self):
        cal = self.data["StartCalendarInterval"]
        # One dict, no Weekday key: every day, once.
        assert isinstance(cal, dict) and "Weekday" not in cal and "Day" not in cal
        # Regular US session is 09:30-16:00 ET and the daemon's automatic window is
        # 04:00-20:00 ET; the nightly run must start outside both.
        assert not (4 <= cal["Hour"] < 20)

    def test_never_runs_at_load_or_restarts(self):
        assert self.data["RunAtLoad"] is False
        assert not self.data.get("KeepAlive")
        assert "StartInterval" not in self.data

    def test_no_hard_coded_user_home(self):
        text = PLIST.read_text()
        assert "/Users/" not in text and "/home/" not in text
        assert "~" not in "".join(self.data["ProgramArguments"])
        # Logging is done by the wrapper under LOCAL_DATA_ROOT, not by launchd.
        assert "StandardOutPath" not in self.data and "StandardErrorPath" not in self.data

    def test_not_auto_installed(self):
        for installer in ("install_schedule.command", "install_stack_service.command"):
            assert "nightly-local-ci" not in (SCRIPTS / installer).read_text()

    def test_runbook_documents_install_and_uninstall(self):
        runbook = (REPO / "docs" / "RUNBOOK.md").read_text()
        assert 'sed "s|__STOCKPY_REPO__|$PWD|g" scripts/com.investyo.nightly-local-ci.plist' in runbook
        assert "launchctl load ~/Library/LaunchAgents/com.investyo.nightly-local-ci.plist" in runbook
        assert "launchctl unload ~/Library/LaunchAgents/com.investyo.nightly-local-ci.plist" in runbook


def test_no_github_workflows_directory():
    # Standing policy: no GitHub Actions, ever. The nightly run is local only.
    assert not (REPO / ".github" / "workflows").exists()


# ---------------------------------------------------------------------------
# The wrapper
# ---------------------------------------------------------------------------

def test_wrapper_is_executable_and_valid_bash():
    assert WRAPPER.stat().st_mode & stat.S_IXUSR
    subprocess.run(["bash", "-n", str(WRAPPER)], check=True, timeout=30)


def _run_wrapper(tmp_path: Path, make_exit: int, *, venv_python_exit: int | None = None,
                 extra_env: dict | None = None,
                 make_stdout: str = "",
                 with_notify_script: bool = False) -> tuple[subprocess.CompletedProcess, Path]:
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    script = checkout / "scripts" / "nightly_local_ci.sh"
    shutil.copy2(WRAPPER, script)
    if with_notify_script:
        # Only its presence matters: the stub interpreter records the call.
        (checkout / "scripts" / "nightly_ci_notify.py").write_text("# stub\n")
    if venv_python_exit is not None:
        # A stub .venv interpreter: the settings probe (`-c ...`) fails so the
        # wrapper falls back to LOCAL_DATA_ROOT; any other call is recorded.
        venv_bin = checkout / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        stub = venv_bin / "python3"
        stub.write_text(
            "#!/bin/bash\n"
            'if [ "$1" = "-c" ]; then exit 1; fi\n'
            f'echo "venv python called with: $*" >> "{tmp_path}/python_calls"\n'
            'echo "fake regen output"\n'
            f"exit {venv_python_exit}\n"
        )
        stub.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_make = bin_dir / "make"
    stdout_file = tmp_path / "make_stdout.txt"
    stdout_file.write_text(make_stdout)
    fake_make.write_text(
        "#!/bin/bash\n"
        'echo "fake make called with: $*"\n'
        'echo "cwd: $PWD"\n'
        'echo "uvx: $(command -v uvx)"\n'
        f'cat "{stdout_file}"\n'
        f"exit {make_exit}\n"
    )
    fake_make.chmod(0o755)

    data_root = tmp_path / "data_root"
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "LOCAL_DATA_ROOT": str(data_root),
        **(extra_env or {}),
    }
    proc = subprocess.run(["/bin/bash", str(script)], env=env, capture_output=True,
                          text=True, timeout=60)
    return proc, data_root / "logs" / "nightly_ci"


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
@pytest.mark.parametrize("make_exit", [0, 3])
def test_wrapper_runs_nightly_profile_and_logs_under_local_data_root(tmp_path, make_exit):
    proc, log_dir = _run_wrapper(tmp_path, make_exit)

    # The make exit code is the job's exit code (a red nightly run is visible).
    assert proc.returncode == make_exit, proc.stderr

    logs = sorted(log_dir.glob("nightly_ci_*.log"))
    assert len(logs) == 1
    text = logs[0].read_text()
    assert "fake make called with: local-ci ARGS=--profile nightly" in text
    assert f"cwd: {tmp_path / 'checkout'}" in text
    assert f"exit={make_exit}" in text

    assert (log_dir / "latest.log").resolve() == logs[0].resolve()
    status = (log_dir / "last_status").read_text()
    assert f"exit={make_exit}" in status and str(logs[0]) in status

    # Nothing is written inside the checkout.
    assert sorted(p.name for p in (tmp_path / "checkout").rglob("*")) == ["nightly_local_ci.sh", "scripts"]


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_wrapper_prunes_logs_older_than_30_days(tmp_path):
    log_dir = tmp_path / "data_root" / "logs" / "nightly_ci"
    log_dir.mkdir(parents=True)
    old = log_dir / "nightly_ci_20200101_223000.log"
    old.write_text("old")
    month_ago = old.stat().st_mtime - 40 * 86400
    os.utime(old, (month_ago, month_ago))
    keep = log_dir / "nightly_ci_20990101_223000.log"
    keep.write_text("recent")

    proc, _ = _run_wrapper(tmp_path, 0)

    assert proc.returncode == 0, proc.stderr
    assert not old.exists()
    assert keep.exists()


# ---------------------------------------------------------------------------
# Memory guard (2026-11-25, docs/known_issues/mac_mini_ram_exhaustion_2026_11.md)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_wrapper_caps_workers_and_prechecks_memory(tmp_path):
    proc, log_dir = _run_wrapper(tmp_path, 0)
    assert proc.returncode == 0, proc.stderr
    text = (log_dir / "latest.log").read_text()
    assert ("fake make called with: local-ci ARGS=--profile nightly --max-workers 2 "
            "--precheck-gib 5 --precheck-wait 1800") in text


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_wrapper_finds_uvx_installed_under_the_home_directory(tmp_path):
    """The plist's PATH has no ~/.local/bin, where uv's own installer puts uvx, and
    the nightly run's pip-audit step needs it (2026-12-26, the operator's Mac)."""
    uvx = tmp_path / "home" / ".local" / "bin" / "uvx"
    uvx.parent.mkdir(parents=True)
    uvx.write_text("#!/bin/bash\n")
    uvx.chmod(0o755)
    proc, log_dir = _run_wrapper(tmp_path, 0)
    assert proc.returncode == 0, proc.stderr
    assert f"uvx: {uvx}" in (log_dir / "latest.log").read_text()


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_a_deferred_run_exits_zero_and_says_deferred(tmp_path):
    # local_ci.py exits 75 (EX_DEFERRED) when the memory precheck never passed: nothing ran.
    proc, log_dir = _run_wrapper(tmp_path, 75)
    assert proc.returncode == 0, proc.stderr
    status = (log_dir / "last_status").read_text()
    assert "exit=deferred" in status
    assert "nothing ran" in (log_dir / "latest.log").read_text()


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_a_deferred_run_through_real_make_is_still_deferred(tmp_path):
    # Real GNU make reports a recipe's exit 75 as "Error 75" and exits 2 itself, so the
    # wrapper reads local_ci.py's own deferral line from the log (sweep finding sw140).
    out = "== deferred, nothing ran: 3.1 GiB free < 5.0 GiB\nmake: *** [Makefile:85: local-ci] Error 75\n"
    proc, log_dir = _run_wrapper(tmp_path, 2, make_stdout=out)
    assert proc.returncode == 0, proc.stderr
    assert "exit=deferred" in (log_dir / "last_status").read_text()
    from pilots import testing_health as th

    block, _ = th.nightly_ci(tmp_path / "data_root")
    assert block["state"] == "warn" and block["result"] == "deferred"


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_a_real_failure_through_make_stays_red(tmp_path):
    proc, log_dir = _run_wrapper(tmp_path, 2, make_stdout=_summary(("nightly", "FAIL", 9.0, "exit 1")))
    assert proc.returncode == 2, proc.stderr
    assert "exit=2" in (log_dir / "last_status").read_text()


def test_wrapper_deferred_marker_matches_local_ci():
    from scripts import local_ci
    import inspect

    assert "== deferred, nothing ran:" in inspect.getsource(local_ci)
    assert "'^== deferred, nothing ran:'" in WRAPPER.read_text()


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_real_gnu_make_turns_exit_75_into_2(tmp_path):
    """Pins the premise of the deferral read above (skipped without make)."""
    if shutil.which("make") is None:
        pytest.skip("needs make")
    (tmp_path / "Makefile").write_text("local-ci:\n\t@exit 75\n")
    proc = subprocess.run(["make", "-C", str(tmp_path), "local-ci"], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2 and "Error 75" in proc.stderr


def test_wrapper_deferred_code_matches_local_ci():
    from scripts import local_ci
    assert f"EX_DEFERRED={local_ci.EX_DEFERRED}" in WRAPPER.read_text()


# ── Settings artifacts step (scripts/regenerate_settings_artifacts.py) ──────────

@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_wrapper_regenerates_settings_artifacts_with_push_before_the_suite(tmp_path):
    proc, log_dir = _run_wrapper(tmp_path, 0, venv_python_exit=0)
    assert proc.returncode == 0, proc.stderr
    calls = (tmp_path / "python_calls").read_text()
    assert f"{tmp_path / 'checkout'}/scripts/regenerate_settings_artifacts.py --push" in calls
    text = (log_dir / "latest.log").read_text()
    assert text.index("settings artifacts: exit=0") < text.index("fake make called with")
    status = (log_dir / "settings_artifacts_status").read_text()
    assert "exit=0" in status


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
@pytest.mark.parametrize("make_exit", [0, 3])
def test_a_failed_regeneration_never_changes_the_ci_exit_code(tmp_path, make_exit):
    proc, log_dir = _run_wrapper(tmp_path, make_exit, venv_python_exit=4)
    assert proc.returncode == make_exit, proc.stderr
    assert "exit=4" in (log_dir / "settings_artifacts_status").read_text()
    assert f"exit={make_exit}" in (log_dir / "last_status").read_text()


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_regeneration_can_be_turned_off(tmp_path):
    proc, log_dir = _run_wrapper(tmp_path, 0, venv_python_exit=0,
                                 extra_env={"NIGHTLY_REGEN_SETTINGS_ARTIFACTS": "0"})
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "python_calls").exists()
    assert "skipped (disabled)" in (log_dir / "settings_artifacts_status").read_text()


# ── The ntfy push at the end of the run (scripts/nightly_ci_notify.py) ──────────

def _notify_calls(tmp_path: Path) -> list[str]:
    calls = tmp_path / "python_calls"
    if not calls.exists():
        return []
    return [l for l in calls.read_text().splitlines() if "nightly_ci_notify.py" in l]


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
@pytest.mark.parametrize("make_exit,result", [(0, "green"), (3, "red")])
def test_wrapper_pushes_the_result_and_keeps_the_exit_code(tmp_path, make_exit, result):
    proc, log_dir = _run_wrapper(tmp_path, make_exit, venv_python_exit=0, with_notify_script=True)
    assert proc.returncode == make_exit, proc.stderr
    calls = _notify_calls(tmp_path)
    assert len(calls) == 1
    assert f"--result {result}" in calls[0]
    assert str(sorted(log_dir.glob("nightly_ci_*.log"))[0]) in calls[0]


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_a_deferred_run_is_pushed_as_deferred_not_red(tmp_path):
    proc, _ = _run_wrapper(tmp_path, 2, venv_python_exit=0, with_notify_script=True,
                           make_stdout="== deferred, nothing ran: only 4.2 GiB available\n")
    assert proc.returncode == 0, proc.stderr
    assert "--result deferred" in _notify_calls(tmp_path)[0]


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_a_failing_notifier_never_changes_the_exit_code(tmp_path):
    # The stub interpreter exits 4 for every call, the notifier included.
    proc, _ = _run_wrapper(tmp_path, 0, venv_python_exit=4, with_notify_script=True)
    assert proc.returncode == 0, proc.stderr
    assert len(_notify_calls(tmp_path)) == 1


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_the_push_can_be_turned_off(tmp_path):
    proc, _ = _run_wrapper(tmp_path, 3, venv_python_exit=0, with_notify_script=True,
                           extra_env={"NIGHTLY_CI_NOTIFY": "0"})
    assert proc.returncode == 3, proc.stderr
    assert _notify_calls(tmp_path) == []


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_regeneration_is_skipped_without_a_venv(tmp_path):
    proc, log_dir = _run_wrapper(tmp_path, 0)
    assert proc.returncode == 0, proc.stderr
    assert "skipped (no .venv)" in (log_dir / "settings_artifacts_status").read_text()


# ── The PWA's testing-health reader parses what the wrapper really writes ──────
# pilots/testing_health.py reads last_status, settings_artifacts_status and the
# run log's local_ci.py summary block. These run the real wrapper (stub make that
# prints a summary made by local_ci.print_summary itself) and feed its files to it.

def _summary(*results) -> str:
    import io

    from scripts import local_ci

    buf = io.StringIO()
    local_ci.print_summary([local_ci.Result(*r) for r in results], buf, tested="abc1234 (main)")
    return buf.getvalue()


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_testing_health_reads_a_failed_run(tmp_path):
    from pilots import testing_health as th

    out = _summary(("nightly", "FAIL", 9000.5, "exit 1"), ("extra", "TIMEOUT", 12.0, "exceeded 10s"))
    proc, log_dir = _run_wrapper(tmp_path, 2, make_stdout=out)
    assert proc.returncode == 2, proc.stderr
    block, src = th.nightly_ci(tmp_path / "data_root")
    assert src["ok"] is True
    assert block["state"] == "bad" and block["result"] == "failed" and block["exit_code"] == 2
    assert block["failed_steps"] == ["nightly", "extra"]
    assert block["steps"] == [{"id": "nightly", "status": "FAIL"}, {"id": "extra", "status": "TIMEOUT"}]
    assert block["log_name"] == (log_dir / "latest.log").resolve().name
    assert block["in_progress"] is False
    assert block["stamp_local"] is not None and block["age_hours"] is not None
    assert block["settings_artifacts"] == {"result": "skipped", "reason": "no .venv"}


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_testing_health_reads_a_passed_run(tmp_path):
    from pilots import testing_health as th

    proc, _ = _run_wrapper(tmp_path, 0, venv_python_exit=0, make_stdout=_summary(("nightly", "PASS", 3.0)))
    assert proc.returncode == 0, proc.stderr
    block, _ = th.nightly_ci(tmp_path / "data_root")
    assert block["state"] == "ok" and block["result"] == "passed" and block["exit_code"] == 0
    assert block["failed_steps"] == [] and block["reason"] is None
    assert block["settings_artifacts"] == {"result": "passed", "reason": None}


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_testing_health_reads_a_deferred_run_as_a_warning(tmp_path):
    from pilots import testing_health as th

    proc, _ = _run_wrapper(tmp_path, 75, venv_python_exit=4)
    assert proc.returncode == 0, proc.stderr
    block, _ = th.nightly_ci(tmp_path / "data_root")
    assert block["state"] == "warn" and block["result"] == "deferred" and block["exit_code"] is None
    assert block["failed_steps"] is None and "deferred" in block["reason"]
    assert block["settings_artifacts"] == {"result": "failed", "reason": "exit 4"}


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_testing_health_reads_disabled_regeneration(tmp_path):
    from pilots import testing_health as th

    _run_wrapper(tmp_path, 0, extra_env={"NIGHTLY_REGEN_SETTINGS_ARTIFACTS": "0"})
    block, _ = th.nightly_ci(tmp_path / "data_root")
    assert block["settings_artifacts"] == {"result": "skipped", "reason": "disabled"}


# ── A run that never finishes still gets a push (batch review 31, br004) ────────

def _checkout_with_stubs(tmp_path: Path, make_body: str) -> tuple[Path, dict, Path]:
    """A copy of the wrapper with a recording stub .venv python, the notify
    script present, and a fake make running ``make_body``."""
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    script = checkout / "scripts" / "nightly_local_ci.sh"
    shutil.copy2(WRAPPER, script)
    (checkout / "scripts" / "nightly_ci_notify.py").write_text("# stub\n")
    venv_bin = checkout / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    stub = venv_bin / "python3"
    stub.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "-c" ]; then exit 1; fi\n'
        f'echo "venv python called with: $*" >> "{tmp_path}/python_calls"\n'
        "exit 0\n"
    )
    stub.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_make = bin_dir / "make"
    fake_make.write_text("#!/bin/bash\n" + make_body)
    fake_make.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "LOCAL_DATA_ROOT": str(tmp_path / "data_root"),
        "NIGHTLY_REGEN_SETTINGS_ARTIFACTS": "0",
    }
    return script, env, tmp_path / "data_root" / "logs" / "nightly_ci"


def _wait_for(predicate, timeout: float = 20.0) -> bool:
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@pytest.mark.skipif(not Path("/bin/bash").exists() or not shutil.which("pgrep"),
                    reason="needs /bin/bash and pgrep")
def test_sigterm_ends_the_run_with_a_killed_push_and_stops_the_suite(tmp_path):
    import signal

    pidfile = tmp_path / "suite.pid"
    # The fake suite: a long sleep under make, as pytest runs under local_ci.py.
    script, env, log_dir = _checkout_with_stubs(
        tmp_path, f'sleep 60 &\necho $! > "{pidfile}"\nwait\n',
    )
    proc = subprocess.Popen(["/bin/bash", str(script)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert _wait_for(lambda: pidfile.exists() and pidfile.read_text().strip()), "suite never started"
        suite_pid = int(pidfile.read_text().strip())
        assert (log_dir / "running").exists()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)  # at once, not after the 60 s suite
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 143, proc.stderr.read()
    assert _wait_for(lambda: not _alive(suite_pid), 10.0), "the suite kept running"
    assert "exit=143" in (log_dir / "last_status").read_text()
    log = sorted(log_dir.glob("nightly_ci_*.log"))[0].read_text()
    assert "exit=143 (stopped by SIGTERM before it finished)" in log
    assert any("--result killed" in c for c in _notify_calls(tmp_path))
    assert not (log_dir / "running").exists()


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_a_previous_run_that_never_finished_gets_an_unfinished_push(tmp_path):
    script, env, log_dir = _checkout_with_stubs(tmp_path, "exit 0\n")
    log_dir.mkdir(parents=True)
    old_log = log_dir / "nightly_ci_20261219_203000.log"
    old_log.write_text("nightly local CI: start 2026-12-19 20:30:00 EST\nhead: abc1234 (main)\n")
    # pid 999999 is no live nightly_local_ci.sh: a SIGKILLed or rebooted run.
    (log_dir / "running").write_text(f"20261219_203000 pid=999999 log={old_log}\n")
    proc = subprocess.run(["/bin/bash", str(script)], env=env, capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    calls = _notify_calls(tmp_path)
    assert any("--result unfinished" in c and str(old_log) in c for c in calls)
    assert any("--result green" in c for c in calls)
    assert "exit=unfinished" in old_log.read_text()
    assert not (log_dir / "running").exists()
    assert "exit=0" in (log_dir / "last_status").read_text()


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_a_concurrent_live_run_is_not_reported_unfinished(tmp_path):
    script, env, log_dir = _checkout_with_stubs(tmp_path, "exit 0\n")
    log_dir.mkdir(parents=True)
    other_log = log_dir / "nightly_ci_20261220_203000.log"
    other_log.write_text("nightly local CI: start\n")
    # A live process whose command line names nightly_local_ci.sh.
    other = tmp_path / "other" / "nightly_local_ci.sh"
    other.parent.mkdir()
    other.write_text("#!/bin/bash\nsleep 30\n")
    other.chmod(0o755)
    live = subprocess.Popen(["/bin/bash", str(other)])
    try:
        (log_dir / "running").write_text(f"20261220_203000 pid={live.pid} log={other_log}\n")
        proc = subprocess.run(["/bin/bash", str(script)], env=env, capture_output=True,
                              text=True, timeout=60)
    finally:
        live.kill()
        live.wait(timeout=10)
    assert proc.returncode == 0, proc.stderr
    assert not any("--result unfinished" in c for c in _notify_calls(tmp_path))
    assert "exit=unfinished" not in other_log.read_text()
