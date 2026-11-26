"""Tests for pilots/readiness.py and the Pilots API's GET /readiness.

The freeze block must match ``scripts/feature_freeze_status.py`` exactly (same
count, same ``EXCLUDED_TRADES`` exclusion), report a missing table as
unavailable (never 0 trades), and degrade independently of the track-record
block. The route never 500s. Every DB here is a temp SQLite file; the root
conftest's store isolation fixtures cover anything else.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from pilots import readiness
from scripts import feature_freeze_status as ffs
from scripts import track_record_status as trs
from settings import settings

_REPO_ROOT = Path(__file__).resolve().parent.parent
# Loopback host: require_read_token fails closed for non-loopback clients.
client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))

# The trade the operator ruled out (scripts/feature_freeze_status.py::EXCLUDED_TRADES),
# in the naive form the DB stores.
_EXCLUDED_SPY = (2, "SPY", "2026-09-30 14:34:25.398092")


def _seed_db(path: Path, n_counted: int, *, with_excluded: bool = True) -> None:
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE paper_positions (symbol TEXT, strategy_id TEXT, pilot_id TEXT, experiment_arm TEXT,
        qty REAL, avg_entry_price REAL, entry_ts TEXT, entry_snapshot_id TEXT,
        PRIMARY KEY (symbol, strategy_id));
    CREATE TABLE paper_closed_trades (trade_id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_id TEXT,
        pilot_id TEXT, experiment_arm TEXT, symbol TEXT, side TEXT, qty REAL, entry_ts TEXT,
        entry_price REAL, exit_ts TEXT, exit_price REAL, commission REAL, realized_pnl REAL,
        realized_pnl_pct REAL, holding_period_days REAL, close_reason TEXT, leg_group_id TEXT,
        entry_snapshot_id TEXT, bridge_status TEXT, bridged_trade_id INTEGER, bridge_error TEXT,
        bridged_at TEXT);
    CREATE TABLE price_bars (symbol TEXT, date TEXT, close REAL, PRIMARY KEY (symbol, date));
    """)
    c.execute("INSERT INTO paper_positions VALUES ('ARR','main_pipeline',NULL,NULL,10,10.0,"
              "'2026-10-01 14:00:00.000000',NULL)")
    c.execute("INSERT INTO paper_positions VALUES ('ABR','Manual Trade',NULL,NULL,5,5.0,NULL,NULL)")
    cols = ("trade_id,strategy_id,symbol,side,qty,entry_ts,entry_price,exit_ts,exit_price,"
            "commission,realized_pnl,holding_period_days,close_reason,bridge_status")
    rows = []
    if with_excluded:
        tid, sym, entry = _EXCLUDED_SPY
        rows.append((tid, "main_pipeline", sym, "long", 1, entry, 1, "2026-10-01 14:00:00", 1, 0,
                     -4.87, 1.0, "flatten", "not_attempted"))
    tid = 10
    for i in range(n_counted):
        rows.append((tid + i, "main_pipeline", "AGNC", "long", 1, "2026-10-02 14:00:00", 1,
                     "2026-10-03 14:00:00", 1, 0, 2.0 if i % 2 == 0 else -1.0, 1.0,
                     "flatten", "not_attempted"))
    # A manual trade never counts.
    rows.append((500, "Manual Trade", "ABR", "long", 1, "2026-10-02 14:00:00", 1,
                 "2026-10-03 14:00:00", 1, 0, 99.0, 1.0, "manual", "not_attempted"))
    c.executemany(f"INSERT INTO paper_closed_trades ({cols}) VALUES "
                  f"({','.join('?' * 14)})", rows)
    c.execute("INSERT INTO price_bars VALUES ('ARR','2026-10-02',11.0)")
    c.commit()
    c.close()


def _point_default_store_at(monkeypatch, db: Path) -> None:
    """Every PaperAccountStore() opens ``db`` read-only (the script's own test pattern)."""
    import data.paper_account_store as pas
    real_init = pas.PaperAccountStore.__init__
    monkeypatch.setattr(
        pas.PaperAccountStore, "__init__",
        lambda self, db_url=None, *, readonly=False: real_init(self, f"sqlite:///{db}", readonly=True))


@pytest.fixture
def seeded_db(tmp_path, monkeypatch):
    db = tmp_path / "paper.db"
    _seed_db(db, n_counted=3)
    _point_default_store_at(monkeypatch, db)
    return db


def _no_network(*a, **k):
    raise AssertionError("readiness must not touch the network")


@pytest.fixture(autouse=True)
def _forbid_network_marks(monkeypatch):
    import pilots.price_provider as pp
    import data.paper_account_store as pas
    monkeypatch.setattr(pp, "get_latest_prices", _no_network)
    monkeypatch.setattr(pas.PaperAccountStore, "get_open_positions", _no_network)


_GATE_KEYS = ("closed_pipeline_trades", "excluded_pipeline_trades", "min_trades", "target_trades",
              "freeze_can_end", "win_rate", "total_realized_pnl", "unmeasured_pnl_trades",
              "open_pipeline_positions")


# ---------------------------------------------------------------------------
# freeze block
# ---------------------------------------------------------------------------

def test_freeze_parity_with_script_count_and_exclusion(seeded_db, capsys):
    rc = ffs.main(["--json"])
    cli = json.loads(capsys.readouterr().out)
    block = readiness.freeze_status()

    assert rc == 2
    assert block["available"] is True and block["reason"] is None
    for k in _GATE_KEYS:
        assert block[k] == cli[k], k
    assert block["closed_pipeline_trades"] == 3  # excluded SPY + manual trade not counted
    assert [(e["trade_id"], e["symbol"]) for e in block["excluded_pipeline_trades"]] == [(2, "SPY")]
    assert block["excluded_pipeline_trades"][0]["reason"]
    assert block["total_realized_pnl"] == pytest.approx(3.0)  # excluded -4.87 does not leak in
    assert block["open_pipeline_positions"] == ["ARR"]
    assert block["quality"]["mark_source"] == "stored_close"
    assert block["quality"]["closed_vs_open"] == cli["quality"]["closed_vs_open"]
    json.dumps(block, allow_nan=False)  # JSON-safe as served


def test_freeze_with_explicit_store_matches_default(seeded_db):
    from data.paper_account_store import PaperAccountStore
    a = readiness.freeze_status(store=PaperAccountStore(readonly=True))
    b = readiness.freeze_status()
    assert {k: a[k] for k in _GATE_KEYS} == {k: b[k] for k in _GATE_KEYS}


def test_missing_table_is_unavailable_not_zero(tmp_path, monkeypatch):
    db = tmp_path / "empty.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE something_else (x INTEGER)")
    c.commit()
    c.close()
    _point_default_store_at(monkeypatch, db)
    block = readiness.freeze_status()
    assert block["available"] is False
    assert "paper_closed_trades" in block["reason"]
    assert "closed_pipeline_trades" not in block  # never a fabricated 0/30


def test_missing_db_file_is_unavailable_and_never_raises(tmp_path, monkeypatch):
    _point_default_store_at(monkeypatch, tmp_path / "does_not_exist.db")
    block = readiness.freeze_status()
    assert block["available"] is False and block["reason"]
    assert "closed_pipeline_trades" not in block


def test_store_open_failure_is_unavailable(monkeypatch):
    import data.paper_account_store as pas

    def _boom(self, *a, **k):
        raise RuntimeError("cannot open")

    monkeypatch.setattr(pas.PaperAccountStore, "__init__", _boom)
    block = readiness.freeze_status()
    assert block == {"available": False, "reason": mock.ANY}
    assert "RuntimeError" in block["reason"]


@pytest.mark.parametrize("n_counted", [3, 30])
def test_quality_failure_does_not_change_the_gate(tmp_path, monkeypatch, n_counted):
    db = tmp_path / "q.db"
    _seed_db(db, n_counted=n_counted)
    _point_default_store_at(monkeypatch, db)
    ok = readiness.freeze_status()

    def _raise(*a, **k):
        raise RuntimeError("quality broke")

    monkeypatch.setattr(ffs, "collect_quality", _raise)
    bad = readiness.freeze_status()
    assert ok["available"] is bad["available"] is True
    assert {k: ok[k] for k in _GATE_KEYS} == {k: bad[k] for k in _GATE_KEYS}
    assert bad["freeze_can_end"] is (n_counted >= ffs.FREEZE_MIN_TRADES)
    assert "RuntimeError" in bad["quality"]["error"]


def test_non_finite_values_become_null(seeded_db, monkeypatch):
    real = ffs.summarize

    def _nan_summary(*a, **k):
        s = real(*a, **k)
        s["win_rate"] = float("nan")
        return s

    monkeypatch.setattr(ffs, "summarize", _nan_summary)
    block = readiness.freeze_status()
    assert block["win_rate"] is None
    json.dumps(block, allow_nan=False)


# ---------------------------------------------------------------------------
# track-record block
# ---------------------------------------------------------------------------

def test_track_record_gate_available_with_start_date(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_TRADING_START_DATE", "2026-09-01", raising=False)
    block = readiness.track_record_gate()
    assert block["available"] is True and block["reason"] is None
    assert block["start_date"] == "2026-09-01"
    assert block["gate_days"] == trs.GO_LIVE_GATE_DAYS
    assert isinstance(block["days_elapsed"], int)
    assert isinstance(block["gate_met"], bool)


def test_track_record_gate_unset_start_date_is_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_TRADING_START_DATE", None, raising=False)
    block = readiness.track_record_gate()
    assert block["available"] is False
    assert "PAPER_TRADING_START_DATE" in block["reason"]
    assert "days_elapsed" not in block


def test_track_record_uses_gate_only_not_build_status(monkeypatch):
    monkeypatch.setattr(trs, "build_status", _no_network)  # would pull evaluation_engine
    monkeypatch.setattr(settings, "PAPER_TRADING_START_DATE", "2026-09-01", raising=False)
    assert readiness.track_record_gate()["available"] is True


def test_track_record_failure_does_not_affect_freeze(seeded_db, monkeypatch):
    def _raise(*a, **k):
        raise RuntimeError("gate broke")

    monkeypatch.setattr(trs, "compute_gate_status", _raise)
    out = readiness.readiness()
    assert out["track_record"]["available"] is False
    assert "RuntimeError" in out["track_record"]["reason"]
    assert out["freeze"]["available"] is True
    assert out["freeze"]["closed_pipeline_trades"] == 3


def test_freeze_failure_does_not_affect_track_record(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_TRADING_START_DATE", "2026-09-01", raising=False)

    def _raise(*a, **k):
        raise RuntimeError("freeze broke")

    monkeypatch.setattr(readiness, "freeze_status", _raise)  # even a raising helper is contained
    out = readiness.readiness()
    assert out["freeze"]["available"] is False
    assert out["track_record"]["available"] is True
    assert out["generated_at"].endswith("+00:00")


# ---------------------------------------------------------------------------
# GET /readiness and GET /agentic/status
# ---------------------------------------------------------------------------

@pytest.fixture
def _open_read_tier(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)


def test_route_200_when_both_sources_fail(_open_read_tier, monkeypatch):
    def _raise(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(readiness, "freeze_status", _raise)
    monkeypatch.setattr(readiness, "track_record_gate", _raise)
    resp = client.get("/readiness")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"generated_at", "freeze", "track_record"}
    assert body["freeze"]["available"] is False and body["freeze"]["reason"]
    assert body["track_record"]["available"] is False and body["track_record"]["reason"]


def test_route_200_when_the_helper_itself_raises(_open_read_tier, monkeypatch):
    def _raise(*a, **k):
        raise RuntimeError("module broke")

    monkeypatch.setattr(readiness, "readiness", _raise)
    resp = client.get("/readiness")
    assert resp.status_code == 200
    body = resp.json()
    assert body["freeze"]["available"] is False and body["track_record"]["available"] is False


def test_route_serves_seeded_freeze_block(_open_read_tier, seeded_db):
    resp = client.get("/readiness")
    assert resp.status_code == 200
    freeze = resp.json()["freeze"]
    assert freeze["available"] is True and freeze["closed_pipeline_trades"] == 3


def test_route_401_on_wrong_read_token():
    with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
        resp = client.get("/readiness", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401


class _InactiveKS:
    def is_active(self):
        return False

    def reason(self):
        return None


@pytest.mark.parametrize("mode", ["off", "shadow", "primary"])
def test_agentic_status_has_daemon_queue_mode(_open_read_tier, tmp_path, monkeypatch, mode):
    monkeypatch.setattr(settings, "DAEMON_AGENTIC_QUEUE_MODE", mode, raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        with mock.patch.object(pilots_api.execution_panel, "read_execution_queue", return_value=None):
            with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                resp = client.get("/agentic/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["daemon_queue_mode"] == mode
    assert body["mode"] == "off" and body["queue"]["mode"] == "off"  # the queue file's, unchanged


# ---------------------------------------------------------------------------
# Import hygiene
# ---------------------------------------------------------------------------

def test_importing_readiness_has_no_bootstrap_side_effects():
    """Importing the helper (and the two scripts it reuses) must not run
    scripts._bootstrap.bootstrap() -- outside pytest that can re-exec the API
    process. A fresh interpreter proves it independently of import caching."""
    code = (
        "import sys\n"
        "import pilots.readiness, scripts.feature_freeze_status, scripts.track_record_status\n"
        "print('scripts._bootstrap' in sys.modules)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(_REPO_ROOT), capture_output=True, check=False,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "False"


def test_readiness_module_has_no_top_level_project_imports():
    import ast
    tree = ast.parse((_REPO_ROOT / "pilots" / "readiness.py").read_text(encoding="utf-8"))
    top = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            top.add(node.module.split(".")[0])
    assert top <= {"__future__", "logging", "math", "datetime", "typing", "copy", "threading", "time"}
