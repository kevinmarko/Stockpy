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
                 extra_env: dict | None = None) -> tuple[subprocess.CompletedProcess, Path]:
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    script = checkout / "scripts" / "nightly_local_ci.sh"
    shutil.copy2(WRAPPER, script)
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
    fake_make.write_text(
        "#!/bin/bash\n"
        'echo "fake make called with: $*"\n'
        'echo "cwd: $PWD"\n'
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
            "--precheck-gib 5 --precheck-wait 3600") in text


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_a_deferred_run_exits_zero_and_says_deferred(tmp_path):
    # local_ci.py exits 75 (EX_DEFERRED) when the memory precheck never passed: nothing ran.
    proc, log_dir = _run_wrapper(tmp_path, 75)
    assert proc.returncode == 0, proc.stderr
    status = (log_dir / "last_status").read_text()
    assert "exit=deferred" in status
    assert "nothing ran" in (log_dir / "latest.log").read_text()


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


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_regeneration_is_skipped_without_a_venv(tmp_path):
    proc, log_dir = _run_wrapper(tmp_path, 0)
    assert proc.returncode == 0, proc.stderr
    assert "skipped (no .venv)" in (log_dir / "settings_artifacts_status").read_text()
