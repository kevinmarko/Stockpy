"""Tests for scripts/audit_synthetic_data_leftovers.py (read-only audit of what
pre-gate synthetic cycles and leaked test runs left in the live data), plus the
regression test for the module-scoped-fixture leak that the session baseline
in the root conftest.py closes.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from scripts import audit_synthetic_data_leftovers as audit


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "quant_platform.db"
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE forecast_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL,
            model_name TEXT NOT NULL, horizon_days INTEGER NOT NULL,
            forecast_ts TEXT NOT NULL, forecast_price REAL NOT NULL,
            actual_price REAL, squared_error REAL, forecast_lower REAL,
            forecast_upper REAL, recorded_at TEXT NOT NULL, forecast_day TEXT,
            gate_fallback INTEGER, gate_admitted TEXT);
        CREATE TABLE macro_history (
            series_id TEXT NOT NULL, date TEXT NOT NULL, value REAL,
            source TEXT NOT NULL, fetched_at TEXT NOT NULL,
            PRIMARY KEY (series_id, date));
        CREATE TABLE sizing_cap_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp DATETIME NOT NULL,
            cycle_id VARCHAR(64), symbol VARCHAR(20) NOT NULL,
            strategy_id VARCHAR(64), raw_weight FLOAT, final_weight FLOAT,
            binding_constraint VARCHAR(40), was_capped BOOLEAN NOT NULL);
        """
    )
    fe = [
        # near-certain: real AAPL forecast stamped with the mock $10 close
        ("AAPL", "arima", 10, "2026-09-01T14:00:00+00:00", 230.0, 10.0),
        ("AAPL", "blend", 30, "2026-09-02T14:00:00+00:00", 232.0, 10.0),
        # ambiguous: a ~$10 stock that really closed at 10.00
        ("AGNC", "arima", 10, "2026-09-01T14:00:00+00:00", 9.8, 10.0),
        # clean
        ("MSFT", "arima", 10, "2026-09-01T14:00:00+00:00", 410.0, 415.2),
        ("MSFT", "arima", 30, "2026-10-01T14:00:00+00:00", 412.0, None),
    ]
    c.executemany(
        "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
        "forecast_price, actual_price, recorded_at) VALUES (?,?,?,?,?,?, 'x')", fe)
    c.commit()
    c.close()
    return path


MOCK_VALUES = {"VIXCLS": sorted([15.012345678901, 15.123456789012, 14.987654321098]),
               "T10Y2Y": sorted([0.501234567891, 0.498765432109])}


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- #
# 2. Forecast actuals
# --------------------------------------------------------------------------- #
class TestForecastActuals:
    def test_splits_near_certain_from_ambiguous(self, db: Path) -> None:
        with _connect(db) as c:
            r = audit.scan_forecast_actuals(c)
        assert r["available"] is True
        assert r["matured_rows"] == 4
        assert r["near_certain"]["rows"] == 2
        assert r["near_certain"]["symbols"] == {"AAPL": 2}
        assert r["ambiguous"]["rows"] == 1
        assert r["ambiguous"]["symbols"] == {"AGNC": 1}

    def test_clean_ledger_reports_zero(self, db: Path) -> None:
        with _connect(db) as c:
            c.execute("DELETE FROM forecast_errors WHERE actual_price = 10.0")
            r = audit.scan_forecast_actuals(c)
        assert r["near_certain"]["rows"] == 0 and r["ambiguous"]["rows"] == 0
        assert r["near_certain"]["forecast_ts_range"] is None

    def test_missing_table_is_unavailable_not_zero(self, tmp_path: Path) -> None:
        with sqlite3.connect(tmp_path / "empty.db") as c:
            r = audit.scan_forecast_actuals(c)
        assert r == {"available": False, "reason": "no forecast_errors table"}


# --------------------------------------------------------------------------- #
# 3. Macro history
# --------------------------------------------------------------------------- #
class TestMacroHistory:
    def test_flags_only_exact_mock_values(self, db: Path) -> None:
        with _connect(db) as c:
            c.executemany(
                "INSERT INTO macro_history VALUES (?,?,?,?,?)",
                [("VIXCLS", "2026-09-01", 15.012345678901, "fred", "2026-09-01T10:00"),
                 ("VIXCLS", "2026-09-02", 15.123456789012, "fred", "2026-09-02T10:00"),
                 ("VIXCLS", "2026-09-03", 15.01, "fred", "2026-09-03T10:00"),       # real-looking
                 ("T10Y2Y", "2026-09-01", 0.501234567891, "fred", "2026-09-01T10:00"),
                 ("T10Y2Y", "2026-09-02", 0.50, "fred", "2026-09-02T10:00")],     # real-looking
            )
            r = audit.scan_macro_history(c, MOCK_VALUES)
        v, t = r["series"]["VIXCLS"], r["series"]["T10Y2Y"]
        assert (v["stored_rows"], v["synthetic_rows"]) == (3, 2)
        assert v["synthetic_date_range"] == ["2026-09-01", "2026-09-02"]
        assert v["synthetic_sources"] == {"fred": 2}
        assert (t["stored_rows"], t["synthetic_rows"]) == (2, 1)

    def test_real_mock_series_is_deterministic(self) -> None:
        # The detection relies on MockDataEngine's macro history being the
        # same values on every call (fixed seed); pin that assumption.
        a, b = audit.mock_macro_values(), audit.mock_macro_values()
        assert a == b
        assert len(a["VIXCLS"]) == 500 and len(a["T10Y2Y"]) == 500


# --------------------------------------------------------------------------- #
# 4. Cap audit
# --------------------------------------------------------------------------- #
class TestCapAudit:
    def _insert(self, c: sqlite3.Connection, cycle_id, symbol: str) -> None:
        c.execute("INSERT INTO sizing_cap_events (timestamp, cycle_id, symbol, final_weight, "
                  "was_capped) VALUES ('2026-11-10 00:00:00', ?, ?, 0.0, 0)", (cycle_id, symbol))

    def test_burst_small_and_non_timestamp_cycles_are_flagged(self, db: Path) -> None:
        with _connect(db) as c:
            # test-like burst: three cycles 5s apart
            for cid in ("2026-11-10T02:40:00+00:00", "2026-11-10T02:40:05+00:00",
                        "2026-11-10T02:40:10+00:00"):
                self._insert(c, cid, "AAPL")
            # real-like: full daemon cycles an hour apart
            for cid in ("2026-11-11T14:00:00+00:00", "2026-11-11T15:00:00+00:00"):
                self._insert(c, cid, "NVDA")
                self._insert(c, cid, "AMD")
            # a lone one-row cycle days from anything (test_orchestrator_e2e's leak)
            self._insert(c, "2026-11-13T09:00:00+00:00", "TSLA")
            self._insert(c, None, "SPY")
            # the daemon only writes isoformat ids: this is a test row
            self._insert(c, "cycle-1", "MSFT")
            r = audit.scan_cap_audit(c, burst_seconds=60, min_cycle_rows=2)
        assert r["total_rows"] == 10
        assert r["likely_test_rows"] == 5 and r["likely_test_cycles"] == 5
        assert r["likely_test_symbols"] == {"AAPL": 3, "TSLA": 1, "MSFT": 1}
        assert r["likely_test_cycles_by_reason"] == {
            "non_timestamp_cycle_id": 1, "small_cycle": 4, "burst": 3}
        assert r["rows_without_cycle_id"] == 1
        assert r["unparseable_cycle_ids"] == 1
        assert r["plausible_real_rows"] == 4  # the two full cycles only


# --------------------------------------------------------------------------- #
# 1. Daemon start lines
# --------------------------------------------------------------------------- #
class TestDaemonStarts:
    def test_counts_engines_and_surfaces_mock_starts(self, tmp_path: Path) -> None:
        logs = tmp_path / "output"
        logs.mkdir()
        (logs / "stack_daemon.log").write_text(
            "2026-10-01 INFO OrchestratorDaemon started: engines warm, data_engine=MockDataEngine, interval_seconds=0\n"
            "noise\n"
            "2026-10-02 INFO OrchestratorDaemon started: engines warm, data_engine=DataEngine, interval_seconds=3600\n"
        )
        (logs / "other.txt").write_text(
            "OrchestratorDaemon started: engines warm, data_engine=MockDataEngine\n")  # wrong suffix
        r = audit.scan_daemon_starts([logs, tmp_path / "missing"])
        assert r["log_files_scanned"] == 1
        assert r["by_engine"] == {"MockDataEngine": 1, "DataEngine": 1}
        assert len(r["mock_starts"]) == 1
        assert r["last_starts"][-1]["engine"] == "DataEngine"

    def test_start_line_at_the_head_of_a_long_log_is_found(self, tmp_path: Path) -> None:
        # The pre-gate start sits at the START of an append-only log; the scan
        # streams the whole file instead of reading only its tail.
        logs = tmp_path / "output"
        logs.mkdir()
        with (logs / "stack_daemon.log").open("w") as fh:
            fh.write("2026-09-01 08:00:00 OrchestratorDaemon started: engines warm, "
                     "data_engine=MockDataEngine, interval_seconds=0\n")
            fh.write(("x" * 200 + "\n") * 20000)
        r = audit.scan_daemon_starts([logs])
        assert r["by_engine"] == {"MockDataEngine": 1}

    def test_main_checkout_root_from_a_worktree(self, tmp_path: Path) -> None:
        main = tmp_path / "main"
        wt = main / ".claude" / "worktrees" / "x"
        (main / ".git" / "worktrees" / "x").mkdir(parents=True)
        wt.mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'x'}\n")
        assert audit._main_checkout_root(wt) == main
        assert audit._main_checkout_root(main) is None  # .git is a dir: already main

    def test_rotated_backups_are_scanned_and_starts_sort_by_time(self, tmp_path: Path) -> None:
        # alerting.py's RotatingFileHandler keeps investyo.log.1 .. .5; the
        # oldest (pre-gate) start lines live there. Two directories whose path
        # order disagrees with time order: "last" must still be the newest.
        a, b = tmp_path / "a_logs", tmp_path / "b_logs"
        a.mkdir()
        b.mkdir()
        line = "{ts}  INFO      x — OrchestratorDaemon started: engines warm, data_engine={eng}, interval_seconds=0\n"
        (a / "investyo.log").write_text(line.format(ts="2026-11-14 09:00:00", eng="DataEngine"))
        (a / "investyo.log.3").write_text(line.format(ts="2026-09-20 09:00:00", eng="MockDataEngine"))
        (b / "stack_daemon.log").write_text(line.format(ts="2026-10-01 09:00:00", eng="DataEngine"))
        r = audit.scan_daemon_starts([a, b])
        assert r["log_files_scanned"] == 3
        assert r["by_engine"] == {"MockDataEngine": 1, "DataEngine": 2}
        assert [s["time"] for s in r["last_starts"]] == [
            "2026-09-20 09:00:00", "2026-10-01 09:00:00", "2026-11-14 09:00:00"]
        assert r["mock_starts"][0]["file"].endswith("investyo.log.3")


# --------------------------------------------------------------------------- #
# Driver: read-only, report text
# --------------------------------------------------------------------------- #
class TestRunIsReadOnly:
    def test_run_never_modifies_the_database(self, db: Path, tmp_path: Path) -> None:
        before = _sha(db)
        r = audit.run(str(db), [tmp_path], 60.0, MOCK_VALUES)
        assert _sha(db) == before
        assert "db_error" not in r
        text = "\n".join(audit.format_report(r))
        assert "near-certain (forecast far from $10): 2 rows" in text
        assert "Nothing was changed." in text

    def test_connection_is_opened_read_only(self, db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        opened = []
        real_connect = sqlite3.connect

        def spy(target, *a, **kw):
            opened.append((str(target), kw.get("uri")))
            return real_connect(target, *a, **kw)

        monkeypatch.setattr(audit.sqlite3, "connect", spy)
        audit.run(str(db), [], 60.0, MOCK_VALUES)
        assert opened and all(t.endswith("?mode=ro") and uri for t, uri in opened)

    def test_missing_database_is_reported(self, tmp_path: Path) -> None:
        r = audit.run(str(tmp_path / "nope.db"), [], 60.0, MOCK_VALUES)
        assert "database file not found" in r["db_error"]
        assert "Database checks skipped" in "\n".join(audit.format_report(r))

    def test_unreadable_database_is_reported_not_raised(self, tmp_path: Path) -> None:
        # connect() is lazy; a corrupt/locked file must surface as db_error,
        # not as a traceback from inside the first scan.
        bad = tmp_path / "corrupt.db"
        bad.write_bytes(b"this is not a sqlite database" * 100)
        r = audit.run(str(bad), [], 60.0, MOCK_VALUES)
        assert "could not open database read-only" in r["db_error"]

    def test_non_sqlite_url_is_not_read(self) -> None:
        from db_config import sqlite_file_path

        assert sqlite_file_path("postgresql://u@h/db") is None
        assert sqlite_file_path("sqlite:///:memory:") is None
        assert sqlite_file_path("sqlite:////abs/quant_platform.db") == "/abs/quant_platform.db"


# --------------------------------------------------------------------------- #
# Regression: module-scoped fixtures must not see the operator's real stores
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def _module_scope_store_targets():
    """Runs at MODULE scope, i.e. before any function-scoped autouse fixture,
    exactly like tests/test_orchestrator_e2e.py's orchestrator_run."""
    import data.portfolio_sync as ps
    import ml.data.store as pit_store
    import rlhf_calibration_store as rlhf
    import runtime_flags
    import sizing.cap_audit_store as cas

    return {
        "cap_url": cas.resolve_database_url(),
        "pit_dir": Path(pit_store._CACHE_DIR),
        "rlhf_url": rlhf.resolve_database_url(),
        "sync_report": Path(ps._CACHE_PATH),
        "runtime_flags": runtime_flags.store_path(),
    }


class TestModuleScopedFixturesAreIsolated:
    def test_stores_point_at_session_temp_dirs(self, _module_scope_store_targets) -> None:
        from settings import Settings, settings

        t = _module_scope_store_targets
        # The operator's REAL root is the field's coded default, not
        # settings.LOCAL_DATA_ROOT (the root conftest.py redirects that).
        real_root = str(Path(Settings.model_fields["LOCAL_DATA_ROOT"].default).resolve())
        test_root = Path(settings.LOCAL_DATA_ROOT).resolve()
        assert str(test_root) != real_root
        assert "session_cap_audit.db" in t["cap_url"], t["cap_url"]
        assert "session_rlhf.db" in t["rlhf_url"], t["rlhf_url"]
        assert "session_store_isolation" in str(t["runtime_flags"]), t["runtime_flags"]
        # Path-only stores are covered by the LOCAL_DATA_ROOT redirect itself.
        assert t["pit_dir"].resolve().is_relative_to(test_root)
        assert t["sync_report"].resolve().is_relative_to(test_root)
        for value in (t["cap_url"], t["rlhf_url"], str(t["pit_dir"].resolve()),
                      str(t["sync_report"].resolve()), str(Path(t["runtime_flags"]).resolve())):
            assert real_root not in value, value


class TestPerTestRedirects:
    def test_rlhf_and_sync_report_are_per_test(self, tmp_path: Path) -> None:
        import data.portfolio_sync as ps
        import rlhf_calibration_store as rlhf

        assert str(tmp_path) in rlhf.resolve_database_url()
        assert Path(ps._CACHE_PATH).parent == tmp_path


# --------------------------------------------------------------------------- #
# main(): the path the operator actually runs
# --------------------------------------------------------------------------- #
class TestMain:
    @pytest.fixture(autouse=True)
    def _no_real_checkout_logs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # main() also scans this checkout's and the MAIN checkout's output/
        # (hundreds of MB of real logs on the operator's machine): keep tests off them.
        monkeypatch.setattr(audit, "_REPO_ROOT", tmp_path)

    def test_text_report_and_exit_zero(self, db: Path, tmp_path: Path,
                                       monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        monkeypatch.setattr(audit, "mock_macro_values", lambda: MOCK_VALUES)
        monkeypatch.setattr(audit, "_REPO_ROOT", tmp_path)  # keep the repo's output/ out of the count
        logs = tmp_path / "extra_logs"
        logs.mkdir()
        (logs / "d.log").write_text(
            "2026-11-01 08:00:00 OrchestratorDaemon started: engines warm, data_engine=DataEngine\n")
        assert audit.main(["--db", str(db), "--log-dir", str(logs)]) == 0
        out = capsys.readouterr().out
        assert "1 start line(s)" in out
        assert "near-certain (forecast far from $10): 2 rows" in out

    def test_json_output_parses(self, db: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        import json

        monkeypatch.setattr(audit, "mock_macro_values", lambda: MOCK_VALUES)
        assert audit.main(["--db", str(db), "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["forecast_actuals"]["near_certain"]["rows"] == 2
        assert data["cap_audit"]["available"] is True

    def test_missing_db_exits_two(self, tmp_path: Path, capsys) -> None:
        assert audit.main(["--db", str(tmp_path / "nope.db")]) == 2
        assert "database file not found" in capsys.readouterr().out

    def test_non_sqlite_url_exits_two(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        # Nothing was checked, so it must not look like a clean audit.
        import db_config

        monkeypatch.setattr(db_config, "resolve_database_url", lambda: "postgresql://u@h/db")
        assert audit.main([]) == 2
        assert "not a SQLite file" in capsys.readouterr().out

    def test_default_resolution_reads_the_configured_sqlite_db(
            self, db: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        import db_config

        monkeypatch.setattr(audit, "mock_macro_values", lambda: MOCK_VALUES)
        monkeypatch.setattr(db_config, "resolve_database_url", lambda: f"sqlite:///{db}")
        assert audit.main([]) == 0
        assert f"Database: {db}" in capsys.readouterr().out
