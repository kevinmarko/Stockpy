"""Pins for the VPS deployment files (deploy/*.service, deploy/crontab.txt, deploy/setup_*.sh).

The DB, OUTPUT_DIR, models and logs live under settings.LOCAL_DATA_ROOT (default
~/.stockpy_local; db_config.DEFAULT_DB_FILE), not in the /opt/investyo checkout.
For the `investyo` service user (setup scripts: `useradd --system --create-home`)
that is /home/investyo/.stockpy_local. The 2026-11 automation audit found:

* both units ran under ProtectSystem=strict with only /opt/investyo writable, so
  the daemon could not write its own DB/output, and the MCP unit's
  ProtectHome=true hid /home entirely;
* the daily backup copied /opt/investyo/quant_platform.db, which no longer
  exists, with `2>/dev/null`, so no backup was ever made (and a `cp` of a live
  WAL DB is not a consistent copy anyway);
* the daily pipeline ran at 21:00 UTC, the 16:00 ET close itself in EST;
* the daily cron job ran a standalone main_orchestrator.py even on hosts where
  the setup scripts also install investyo-daemon.service, whose single-flight run
  slot is in-process only, so the two could run cycles at the same time. It now
  goes through deploy/run_daily_pipeline.py, which asks the daemon when there is
  one (docs/known_issues/vps_cron_pipeline_daemon_overlap_2026_11.md).
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
DATA_ROOT = "/home/investyo/.stockpy_local"


def _unit(name: str) -> dict:
    out: dict = {}
    for raw in (DEPLOY / name).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "[")) or "=" not in line:
            continue
        key, val = line.split("=", 1)
        out.setdefault(key, []).append(val)
    return out


def _cron_lines() -> list:
    return [ln for ln in (DEPLOY / "crontab.txt").read_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def test_units_can_write_the_service_users_local_data_root():
    for name in ("investyo-daemon.service", "investyo-mcp.service"):
        u = _unit(name)
        assert u["ProtectSystem"] == ["strict"], name
        rw = " ".join(u["ReadWritePaths"]).split()
        assert "/opt/investyo" in rw, name
        assert f"-{DATA_ROOT}" in rw or DATA_ROOT in rw, name
        # ProtectHome=true/tmpfs would hide the data root again.
        assert u.get("ProtectHome", ["false"])[-1] in ("false", "no", "read-only"), name


def test_backup_reads_the_db_from_local_data_root_with_sqlite_backup():
    backup = [ln for ln in _cron_lines() if "backups" in ln and "quant_platform" in ln]
    assert len(backup) == 1
    line = backup[0]
    assert '$HOME/.stockpy_local/quant_platform.db' in line
    assert "sqlite3" in line and ".backup" in line
    assert "cp /opt/investyo/quant_platform.db" not in line
    assert "2>/dev/null;" not in line.split("find")[0]   # a failure is logged, not discarded
    assert "logs/db_backup.log" in line
    # cron treats a bare % as a newline: every % in the command must be escaped.
    assert not re.search(r"(?<!\\)%", line)


def test_daily_pipeline_runs_at_least_an_hour_after_the_close_in_both_est_and_edt():
    line = next(ln for ln in _cron_lines() if "run_daily_pipeline.py" in ln)
    _minute, hour = line.split()[:2]
    # 16:00 ET = 21:00 UTC in EST (the later of the two): one hour after is 22:00 UTC.
    assert int(hour) >= 22 and line.split()[4] == "1-5"


def test_setup_scripts_create_the_data_root_before_starting_the_units():
    for name in ("setup_vps.sh", "setup_gcp_vm.sh"):
        text = (DEPLOY / name).read_text()
        mk = text.index('mkdir -p "${SERVICE_HOME}/.stockpy_local"')
        assert mk < text.index("systemctl start investyo-mcp investyo-daemon"), name
        assert "systemctl restart investyo-mcp investyo-daemon" in text, name


# ---------------------------------------------------------------------------
# Daily cron cycle vs the daemon (deploy/run_daily_pipeline.py)
# ---------------------------------------------------------------------------

def test_cron_never_starts_a_bare_orchestrator_next_to_the_daemon():
    lines = _cron_lines()
    assert not [ln for ln in lines if "main_orchestrator.py" in ln]
    daily = [ln for ln in lines if "run_daily_pipeline.py" in ln]
    assert len(daily) == 1
    line = daily[0]
    assert "cd /opt/investyo && .venv/bin/python deploy/run_daily_pipeline.py" in line
    # The digest still runs only after a successful cycle.
    assert re.search(r"run_daily_pipeline\.py .*&& \.venv/bin/python scripts/daily_briefing\.py", line)
    assert (DEPLOY / "run_daily_pipeline.py").is_file()
    for name in ("setup_vps.sh", "setup_gcp_vm.sh"):
        text = (DEPLOY / name).read_text()
        assert "investyo-daemon.service" in text and 'crontab "${INSTALL_DIR}/deploy/crontab.txt"' in text


def _rdp():
    spec = importlib.util.spec_from_file_location("run_daily_pipeline", DEPLOY / "run_daily_pipeline.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _resp(ok=False, run_id=None, error=None, existing_run_id=None, kill_switch_reason=None):
    return SimpleNamespace(ok=ok, run_id=run_id, state="queued" if ok else None, error=error,
                           existing_run_id=existing_run_id, kill_switch_reason=kill_switch_reason)


class _FakeDaemon:
    """Scripted stand-in for shared.daemon_client."""

    def __init__(self, *, available=(True,), triggers=(), statuses=None, latest=None):
        self._available = list(available)
        self._triggers = list(triggers)
        self._statuses = {k: list(v) for k, v in (statuses or {}).items()}
        self._latest = latest
        self.trigger_calls = 0

    def daemon_available(self):
        return self._available.pop(0) if len(self._available) > 1 else self._available[0]

    def trigger_run(self):
        self.trigger_calls += 1
        return self._triggers.pop(0)

    def get_run_status(self, run_id):
        seq = self._statuses.get(run_id) or [None]
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def get_latest_run(self):
        return self._latest


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _main(mod, client, *, unit_active=False, standalone_rc=0, argv=()):
    clock = _Clock()
    ran = []

    def standalone(timeout):
        ran.append(timeout)
        return standalone_rc

    rc = mod.main(list(argv), client=client, unit_active=lambda: unit_active, standalone=standalone,
                  clock=clock, sleep=clock.sleep)
    return rc, ran


def test_daemon_present_runs_the_cycle_through_the_daemon_and_waits():
    mod = _rdp()
    d = _FakeDaemon(triggers=[_resp(ok=True, run_id="r1")],
                    statuses={"r1": [{"state": "queued"}, {"state": "running"}, {"state": "succeeded"}]})
    rc, ran = _main(mod, d)
    assert rc == 0 and ran == [] and d.trigger_calls == 1


def test_daemon_cycle_failure_fails_the_cron_job_so_the_digest_is_skipped():
    mod = _rdp()
    d = _FakeDaemon(triggers=[_resp(ok=True, run_id="r1")], statuses={"r1": [{"state": "failed", "error": "x"}]})
    rc, ran = _main(mod, d)
    assert rc == mod.EXIT_RUN_FAILED and ran == []


def test_in_flight_full_cycle_is_attached_not_duplicated():
    mod = _rdp()
    d = _FakeDaemon(triggers=[_resp(error="already_running", existing_run_id="busy")],
                    statuses={"busy": [{"state": "running", "mode": "full"}, {"state": "succeeded", "mode": "full"}]})
    rc, ran = _main(mod, d)
    assert rc == 0 and ran == [] and d.trigger_calls == 1


def test_in_flight_sub_run_is_waited_out_then_a_full_cycle_is_triggered():
    mod = _rdp()
    d = _FakeDaemon(triggers=[_resp(error="already_running", existing_run_id="sub"), _resp(ok=True, run_id="r2")],
                    statuses={"sub": [{"state": "running", "mode": "data"}], "r2": [{"state": "succeeded"}]})
    rc, ran = _main(mod, d)
    assert rc == 0 and ran == [] and d.trigger_calls == 2


@pytest.mark.parametrize("error", ["kill_switch_active", "unauthorized", "command_disabled", "unavailable"])
def test_daemon_refusal_never_falls_back_to_a_parallel_standalone_cycle(error):
    mod = _rdp()
    d = _FakeDaemon(triggers=[_resp(error=error)])
    rc, ran = _main(mod, d)
    assert rc == mod.EXIT_REFUSED and ran == []


def test_no_daemon_keeps_cron_only_deployments_running_the_orchestrator():
    mod = _rdp()
    d = _FakeDaemon(available=(False,))
    rc, ran = _main(mod, d, standalone_rc=0)
    assert rc == 0 and len(ran) == 1 and d.trigger_calls == 0
    rc, _ = _main(mod, _FakeDaemon(available=(False,)), standalone_rc=1)
    assert rc == 1   # a failed standalone cycle still fails the job


def test_booting_daemon_is_waited_for_instead_of_running_standalone():
    mod = _rdp()
    d = _FakeDaemon(available=(False, False, True), triggers=[_resp(ok=True, run_id="r1")],
                    statuses={"r1": [{"state": "succeeded"}]})
    rc, ran = _main(mod, d, unit_active=True)
    assert rc == 0 and ran == []
    d = _FakeDaemon(available=(False,))
    rc, ran = _main(mod, d, unit_active=True, argv=["--startup-wait-seconds", "60", "--poll-seconds", "15"])
    assert rc == mod.EXIT_REFUSED and ran == []


def test_waiting_on_a_daemon_cycle_is_bounded():
    mod = _rdp()
    d = _FakeDaemon(triggers=[_resp(ok=True, run_id="r1")], statuses={"r1": [{"state": "running"}]})
    rc, _ = _main(mod, d, argv=["--wait-seconds", "120", "--poll-seconds", "15"])
    assert rc == mod.EXIT_TIMEOUT


def test_unit_check_is_false_without_systemctl(monkeypatch):
    mod = _rdp()
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    assert mod.daemon_unit_active() is False
