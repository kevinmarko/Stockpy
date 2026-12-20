"""Tests for scripts/audit_synthetic_data_leftovers.py (read-only audit of what
pre-gate synthetic cycles and leaked test runs left in the live data), plus the
regression test for the module-scoped-fixture leak that the session baseline
in the root conftest.py closes.
"""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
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
        with closing(sqlite3.connect(tmp_path / "empty.db")) as c, c:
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


# --------------------------------------------------------------------------- #
# 5-8. Live-record sections
# --------------------------------------------------------------------------- #
import json
from datetime import datetime, timezone

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def _gate_line(ts: str, sid: str = "main_pipeline", reason: str = "kill switch") -> str:
    return json.dumps({"ts": ts, "check": "c", "reason": reason, "symbol": "AAPL",
                       "side": "buy", "qty": 1, "strategy_id": sid})


class TestRiskGateLog:
    def _write(self, tmp_path: Path, lines) -> Path:
        p = tmp_path / "risk_gate_blocks.jsonl"
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def test_rules_overlap_dedupe_and_informational_hour(self, tmp_path: Path) -> None:
        fixture_reason = "order $1,000 exceeds max $1,000 (100% of $1,000 equity)"
        p = self._write(tmp_path, [
            _gate_line("2026-10-01T14:30:11+00:00"),                              # clean
            _gate_line("2026-10-02T15:00:00+00:00"),                              # clean, on the hour
            _gate_line("2026-10-03T14:31:00+00:00", sid="test"),                  # strategy only
            _gate_line("2024-01-05T10:11:12+00:00", sid="test_strategy",
                       reason=fixture_reason),                                    # 3 rules overlap
            _gate_line("2024-01-06T10:11:12+00:00"),                              # ts only
            _gate_line("2026-11-02T10:11:12+00:00", reason=fixture_reason),       # reason only
            _gate_line("2026-11-03T09:00:00+00:00", sid="mcp-agent"),             # strategy, on the hour
            "not json",
            "",
        ])
        r = audit.scan_risk_gate_log([p], now=NOW)
        assert r["lines"] == 7 and r["unparseable_json_lines"] == 1
        assert r["suspect_lines"] == 5            # the overlap line counts once
        assert r["clean_lines"] == 2
        assert r["per_rule"] == {"test_strategy_id": 3, "ts_outside_lifetime": 2,
                                 "fixture_reason": 2, "ts_unparseable": 0}
        assert r["overlaps"] == {"test_strategy_id+ts_outside_lifetime+fixture_reason": 1}
        assert r["latest_suspect_ts"].startswith("2026-11-03T09:00:00")
        assert r["earliest_clean_date"] == "2026-11-04"
        # on-the-hour is informational: the clean 15:00 line is not suspect
        assert r["on_the_hour_lines_informational"] == 2
        assert r["suspect_by_strategy_id"]["test"] == 1

    def test_on_the_hour_alone_is_not_suspect(self, tmp_path: Path) -> None:
        p = self._write(tmp_path, [_gate_line("2026-10-02T15:00:00+00:00")])
        r = audit.scan_risk_gate_log([p], now=NOW)
        assert r["suspect_lines"] == 0 and r["on_the_hour_lines_informational"] == 1
        assert r["earliest_clean_date"] is None

    def test_missing_file_is_unavailable(self) -> None:
        assert audit.scan_risk_gate_log([])["available"] is False


def _snap(out: Path, day: str, **kw) -> None:
    h = out / "history"
    h.mkdir(exist_ok=True)
    body = {"market_regime": "RISK_ON", "vix": 20.26, "yield_curve": 0.5,
            "sahm_rule": 0.1, "high_yield_oas": 3.0}
    body.update(kw)
    (h / f"state_snapshot_{day.replace('-', '')}T140000Z.json").write_text(json.dumps(body))


class TestSnapshotHistory:
    def _db(self, tmp_path: Path, rows) -> sqlite3.Connection:
        c = sqlite3.connect(tmp_path / "m.db")
        c.execute("CREATE TABLE macro_history (series_id TEXT, date TEXT, value REAL, "
                  "source TEXT, fetched_at TEXT)")
        c.executemany("INSERT INTO macro_history VALUES (?,?,?, 'fred','x')", rows)
        return c

    def test_flags_frozen_vix_but_ignores_run_where_fred_was_flat(self, tmp_path: Path) -> None:
        days = [f"2026-10-{d:02d}" for d in range(1, 8)]  # 7 snapshot dates
        for d in days:
            _snap(tmp_path, d, market_regime="UNKNOWN")
        # vix frozen at 20.26 and FRED VIXCLS moved -> flagged.
        # yield_curve frozen at 0.5 but FRED T10Y2Y flat at 0.5 -> not flagged.
        rows = [("VIXCLS", d, 14.0 + i) for i, d in enumerate(days)]
        rows += [("T10Y2Y", d, 0.5) for d in days]
        c = self._db(tmp_path, rows)
        r = audit.scan_snapshot_history(audit._find_snapshots([tmp_path]), c, min_run=5)
        vix = r["series"]["VIXCLS"]
        assert len(vix["frozen_runs"]) == 1
        run = vix["frozen_runs"][0]
        assert (run["first"], run["last"], run["days"], run["value"]) == (
            "2026-10-01", "2026-10-07", 7, 20.26)
        # FRED as known on each date lags one day: 10-01 has nothing published yet
        assert run["fred_points"] == 6 and run["fred_min"] == 14.0 and run["fred_max"] == 19.0
        t10 = r["series"]["T10Y2Y"]
        assert t10["frozen_runs"] == [] and len(t10["runs_where_fred_also_flat"]) == 1
        # OAS has no FRED rows: unverifiable, never flagged; monthly SAHM flat for 6 days is
        # inside one release cycle
        assert r["series"]["BAMLH0A0HYM2"]["frozen_runs"] == []
        assert len(r["series"]["BAMLH0A0HYM2"]["runs_fred_unverifiable"]) == 1
        assert r["series"]["SAHMREALTIME"]["frozen_runs"] == []
        assert len(r["series"]["SAHMREALTIME"]["runs_shorter_than_release_cycle"]) == 1
        assert r["market_regime_unknown"]["snapshots"] == 7
        assert r["earliest_clean_date"] == "2026-10-08" == r["no_flag_after_date"]
        # the last min_run-1 = 4 snapshot dates cannot be judged
        assert r["unjudgeable_tail_dates"] == 4 and r["unjudgeable_from"] == "2026-10-04"
        assert "too recent to judge" in r["clean_date_note"]

    def test_publication_lag_is_applied_not_same_day_value(self, tmp_path: Path) -> None:
        days = [f"2026-10-{d:02d}" for d in range(1, 8)]
        for d in days:
            _snap(tmp_path, d)
        # FRED only moves on the last snapshot date; with a 1-day lag that move is not yet known
        rows = [("VIXCLS", d, 15.0) for d in days[:-1]] + [("VIXCLS", days[-1], 25.0)]
        c = self._db(tmp_path, rows)
        r = audit.scan_snapshot_history(audit._find_snapshots([tmp_path]), c, min_run=5)
        assert r["series"]["VIXCLS"]["frozen_runs"] == []
        assert len(r["series"]["VIXCLS"]["runs_where_fred_also_flat"]) == 1

    def test_monthly_series_flat_until_next_release_is_not_flagged(self, tmp_path: Path) -> None:
        days = [f"2026-10-{d:02d}" for d in range(1, 21)]
        for d in days:
            _snap(tmp_path, d, sahm_rule=0.2)
        # Sahm 0.2 for Sep, a new value dated 10-01 that is only released ~11-05
        c = self._db(tmp_path, [("SAHMREALTIME", "2026-09-01", 0.2), ("SAHMREALTIME", "2026-10-01", 0.4)])
        r = audit.scan_snapshot_history(audit._find_snapshots([tmp_path]), c, min_run=5)
        sahm = r["series"]["SAHMREALTIME"]
        assert sahm["frozen_runs"] == [] and sahm["frequency"] == "monthly"
        assert len(sahm["runs_shorter_than_release_cycle"]) == 1  # 19-day span < one cycle

    def test_monthly_series_frozen_across_a_release_is_flagged(self, tmp_path: Path) -> None:
        import datetime as dt
        start = dt.date(2026, 9, 1)
        days = [(start + dt.timedelta(days=i)).isoformat() for i in range(70)]
        for d in days:
            _snap(tmp_path, d, sahm_rule=0.2)
        c = self._db(tmp_path, [("SAHMREALTIME", "2026-08-01", 0.2), ("SAHMREALTIME", "2026-09-01", 0.3),
                                ("SAHMREALTIME", "2026-10-01", 0.5)])
        r = audit.scan_snapshot_history(audit._find_snapshots([tmp_path]), c, min_run=5)
        runs = r["series"]["SAHMREALTIME"]["frozen_runs"]
        assert len(runs) == 1 and runs[0]["fred_min"] == 0.2 and runs[0]["fred_max"] == 0.5

    def test_value_change_breaks_the_run_and_short_runs_are_ignored(self, tmp_path: Path) -> None:
        for i in range(1, 9):
            _snap(tmp_path, f"2026-10-{i:02d}", vix=20.0 if i <= 3 else 21.0 + i)
        c = self._db(tmp_path, [("VIXCLS", f"2026-10-{i:02d}", 10.0 + i) for i in range(1, 9)])
        r = audit.scan_snapshot_history(audit._find_snapshots([tmp_path]), c, min_run=5)
        assert r["series"]["VIXCLS"]["frozen_runs"] == []

    def test_no_db_marks_runs_unverifiable(self, tmp_path: Path) -> None:
        for i in range(1, 7):
            _snap(tmp_path, f"2026-10-{i:02d}")
        r = audit.scan_snapshot_history(audit._find_snapshots([tmp_path]), None, min_run=5)
        assert r["fred_comparison"] == "unavailable"
        assert r["series"]["VIXCLS"]["frozen_runs"] == []
        assert len(r["series"]["VIXCLS"]["runs_fred_unverifiable"]) == 1

    def test_no_snapshots_is_unavailable(self, tmp_path: Path) -> None:
        assert audit.scan_snapshot_history([], None)["available"] is False


class TestTestSourceRows:
    def test_counts_source_test_in_any_table_and_midnight_noon_info(self, db: Path) -> None:
        with _connect(db) as c:
            c.execute("INSERT INTO macro_history VALUES ('VIXCLS','2026-05-01',9.9,'test','x')")
            c.execute("INSERT INTO macro_history VALUES ('VIXCLS','2026-05-02',9.9,'TEST','x')")
            c.execute("INSERT INTO macro_history VALUES ('VIXCLS','2026-05-03',9.9,'fred','x')")
            c.execute("CREATE TABLE other (id INTEGER, source TEXT, recorded_at TEXT)")
            c.execute("INSERT INTO other VALUES (1,'test','2026-06-01T10:00:00')")
            c.execute("INSERT INTO other VALUES (2,'real','2026-06-02T12:00:00')")
            r = audit.scan_test_source_rows(c)
        assert r["rows_source_test"] == 3
        assert r["by_table"]["macro_history"]["rows_source_test"] == 2
        assert r["by_table"]["other"]["rows_source_test"] == 1
        assert r["earliest_clean_date"] == "2026-06-02"
        # noon row is informational only, not counted as test
        assert r["midnight_or_noon_timestamps_informational"]["other"]["rows"] == 1


class TestForecastDuplicates:
    def test_flags_months_with_median_over_two(self, db: Path) -> None:
        with _connect(db) as c:
            c.execute("DELETE FROM forecast_errors")
            rows = []
            for day in (1, 2, 3):                       # July: 4 rows per key
                for _ in range(4):
                    rows.append(("AAPL", "arima", 10, f"2026-07-0{day}T14:00:00+00:00", 1.0))
            for day in (1, 2, 3):                       # September: 1 row per key
                rows.append(("AAPL", "arima", 10, f"2026-09-0{day}T14:00:00+00:00", 1.0))
            c.executemany("INSERT INTO forecast_errors (symbol, model_name, horizon_days, "
                          "forecast_ts, forecast_price, recorded_at) VALUES (?,?,?,?,?,'x')", rows)
            r = audit.scan_forecast_duplicates(c)
        assert r["flagged_months"] == ["2026-07"]
        assert r["months"]["2026-07"]["median_rows_per_key"] == 4
        assert r["months"]["2026-07"]["excess_rows"] == 9
        assert r["months"]["2026-09"]["flagged"] is False
        assert r["earliest_clean_month"] == "2026-08" == r["no_flag_after_month"]
        # July: 3 keys x 4 rows; September: 3 keys x 1 row
        assert r["months"]["2026-07"]["p95_rows_per_key"] == 4
        assert r["months"]["2026-09"]["p95_rows_per_key"] == 1
        assert r["overall_max_rows_per_key"] == 4 and r["overall_p95_rows_per_key"] == 4

    def test_p95_shows_heavy_duplication_on_a_minority_of_keys(self, db: Path) -> None:
        with _connect(db) as c:
            c.execute("DELETE FROM forecast_errors")
            rows = [(f"S{i}", "m", 10, "2026-07-01T14:00:00+00:00") for i in range(18)]  # 18 keys x1
            rows += [("HOT", "m", 10, "2026-07-01T14:00:00+00:00")] * 30                 # 1 key x30
            rows += [("HOT2", "m", 10, "2026-07-01T14:00:00+00:00")] * 30                # 1 key x30
            c.executemany("INSERT INTO forecast_errors (symbol, model_name, horizon_days, "
                          "forecast_ts, forecast_price, recorded_at) VALUES (?,?,?,?,1.0,'x')", rows)
            r = audit.scan_forecast_duplicates(c)
        m = r["months"]["2026-07"]
        assert m["median_rows_per_key"] == 1 and m["flagged"] is False  # median hides it
        assert m["p95_rows_per_key"] == 30 and m["max_rows_per_key"] == 30
        text = "\n".join(audit._fmt_live_record_db_sections({"forecast_duplicates": r}))
        assert "p95 30" in text

    def test_hist_quantile_nearest_rank(self) -> None:
        from collections import Counter
        assert audit._hist_quantile(Counter({1: 19, 10: 1}), 0.95) == 1.0
        assert audit._hist_quantile(Counter({1: 18, 10: 2}), 0.95) == 10.0

    def test_et_date_groups_late_utc_with_same_et_day(self, db: Path) -> None:
        with _connect(db) as c:
            c.execute("DELETE FROM forecast_errors")
            # 02:00 UTC on the 2nd is still the 1st in New York
            c.executemany("INSERT INTO forecast_errors (symbol, model_name, horizon_days, "
                          "forecast_ts, forecast_price, recorded_at) VALUES ('A','m',10,?,1.0,'x')",
                          [("2026-07-01T14:00:00+00:00",), ("2026-07-02T02:00:00+00:00",)])
            r = audit.scan_forecast_duplicates(c)
        assert r["months"]["2026-07"]["keys"] == 1 and r["months"]["2026-07"]["max_rows_per_key"] == 2

    def test_median_helper_even_and_odd(self) -> None:
        from collections import Counter
        assert audit._hist_median(Counter({1: 1, 3: 1})) == 2.0
        assert audit._hist_median(Counter({1: 2, 5: 1})) == 1.0


class TestLiveRecordDriver:
    def test_broken_section_fails_soft_and_rest_runs(self, db: Path, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*a, **k):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(audit, "scan_test_source_rows", boom)
        (tmp_path / "risk_gate_blocks.jsonl").write_text(_gate_line("2026-10-03T14:31:00+00:00", sid="test") + "\n")
        r = audit.run(str(db), [tmp_path], 60.0, MOCK_VALUES)
        assert "kaboom" in r["test_source_rows"]["error"]
        assert r["risk_gate_blocks"]["suspect_lines"] == 1
        assert r["forecast_duplicates"]["available"] is True
        text = "\n".join(audit.format_report(r))
        assert "unavailable: RuntimeError: kaboom" in text
        assert "5. risk_gate_blocks.jsonl" in text and "8. forecast_errors" in text

    def test_run_stays_read_only_and_out_writes_only_manifest(
            self, db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        monkeypatch.setattr(audit, "_REPO_ROOT", tmp_path)
        monkeypatch.setattr(audit, "mock_macro_values", lambda: MOCK_VALUES)
        before = _sha(db)
        out = tmp_path / "manifest.json"
        assert audit.main(["--db", str(db), "--out", str(out), "--log-dir", str(tmp_path / "none")]) == 0
        assert _sha(db) == before
        data = json.loads(out.read_text())
        assert "risk_gate_blocks" in data and "snapshot_history" in data
        assert data["forecast_duplicates"]["available"] is True

    def test_file_sections_still_print_when_db_missing(self, tmp_path: Path) -> None:
        (tmp_path / "risk_gate_blocks.jsonl").write_text(_gate_line("2026-10-03T14:31:00+00:00", sid="test") + "\n")
        r = audit.run(str(tmp_path / "nope.db"), [tmp_path], 60.0)
        text = "\n".join(audit.format_report(r))
        assert "database file not found" in text and "suspect 1" in text
