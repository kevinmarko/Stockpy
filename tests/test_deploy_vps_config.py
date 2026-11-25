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
* the daily pipeline ran at 21:00 UTC, the 16:00 ET close itself in EST.
"""
from __future__ import annotations

import re
from pathlib import Path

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
    line = next(ln for ln in _cron_lines() if "main_orchestrator.py" in ln)
    _minute, hour = line.split()[:2]
    # 16:00 ET = 21:00 UTC in EST (the later of the two): one hour after is 22:00 UTC.
    assert int(hour) >= 22 and line.split()[4] == "1-5"


def test_setup_scripts_create_the_data_root_before_starting_the_units():
    for name in ("setup_vps.sh", "setup_gcp_vm.sh"):
        text = (DEPLOY / name).read_text()
        mk = text.index('mkdir -p "${SERVICE_HOME}/.stockpy_local"')
        assert mk < text.index("systemctl start investyo-mcp investyo-daemon"), name
        assert "systemctl restart investyo-mcp investyo-daemon" in text, name
