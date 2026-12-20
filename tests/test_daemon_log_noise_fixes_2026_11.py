"""
tests/test_daemon_log_noise_fixes_2026_11.py
============================================
Log-noise / honest-warning fixes from the 2026-11-23 daemon review (Area 4):

* stale ``scan_candidates.json``: one WARNING per cycle (the daemon's Google
  Trends universe no longer repeats it) and one operator alert per ET day;
  the stale candidates are still merged (trading unchanged).
* ``observability/daily_alert_guard.py``: claims survive a "restart"
  (in-process memory cleared, file kept).
* ``LiveTradeProposalStore`` on a read-only engine with no table: one DEBUG
  line, no WARNING; ``database_setup.initialize_database`` creates the table.
* ``HistoricalStore.get_fundamentals[_raw]`` on a read-only store: no
  write-back attempt, no WARNING.

Offline. Hand-written fakes only.
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
import time
from datetime import datetime, timedelta, timezone

import pytest

import observability.daily_alert_guard as dag
import pipeline.advisory_inputs as ai


class _AlertRecorder:
    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, level, message, channels=None, extra=None, dedup_key=None):
        self.calls.append({"level": level, "message": message, "dedup_key": dedup_key})


@pytest.fixture
def alerts(monkeypatch):
    import observability.alerts as alerts_mod

    rec = _AlertRecorder()
    monkeypatch.setattr(alerts_mod, "send_alert", rec)
    return rec


def _settle(alerts, n: int, timeout: float = 2.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and len(alerts.calls) < n:
        time.sleep(0.01)
    time.sleep(0.05)  # let any extra (wrong) sender thread land too
    return len(alerts.calls)


# ---------------------------------------------------------------------------
# Daily guard
# ---------------------------------------------------------------------------

ET_NOON = datetime(2026, 11, 23, 17, 0, tzinfo=timezone.utc)  # 12:00 ET


class TestDailyAlertGuard:
    def test_claims_once_per_et_day(self, tmp_path):
        path = tmp_path / "guard.json"
        assert dag.claim("k", now=ET_NOON, path=path) is True
        assert dag.claim("k", now=ET_NOON + timedelta(hours=3), path=path) is False
        assert dag.claim("other", now=ET_NOON, path=path) is True
        assert dag.claim("k", now=ET_NOON + timedelta(days=1), path=path) is True

    def test_claim_survives_a_restart(self, tmp_path):
        path = tmp_path / "guard.json"
        assert dag.claim("k", now=ET_NOON, path=path) is True
        dag.reset_memory_claims()  # new process
        assert dag.claim("k", now=ET_NOON, path=path) is False

    def test_et_day_boundary_not_utc(self, tmp_path):
        path = tmp_path / "guard.json"
        late_et = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)  # 22:00 ET on 11-23
        assert dag.claim("k", now=ET_NOON, path=path) is True
        assert dag.claim("k", now=late_et, path=path) is False

    def test_corrupt_file_still_claims_and_never_raises(self, tmp_path):
        path = tmp_path / "guard.json"
        path.write_text("{not json", encoding="utf-8")
        assert dag.claim("k", now=ET_NOON, path=path) is True
        assert dag.claim("k", now=ET_NOON, path=path) is False

    def test_unwritable_location_holds_the_claim_in_memory(self, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_text("x", encoding="utf-8")
        path = blocker / "sub" / "guard.json"  # parent is a file: cannot mkdir
        assert dag.claim("k", now=ET_NOON, path=path) is True
        assert dag.claim("k", now=ET_NOON, path=path) is False

    def test_broken_guard_path_still_alerts_once_per_process_day(self, monkeypatch):
        def _boom():
            raise OSError("no OUTPUT_DIR")

        monkeypatch.setattr(dag, "_guard_path", _boom)
        assert dag.claim("k", now=ET_NOON) is True
        assert dag.claim("k", now=ET_NOON) is False

    def test_send_once_per_day_dispatches_one_alert(self, alerts):
        assert dag.send_once_per_day("k", "WARNING", "hello", now=ET_NOON) is True
        assert dag.send_once_per_day("k", "WARNING", "hello", now=ET_NOON) is False
        assert _settle(alerts, 1) == 1
        assert alerts.calls[0]["message"] == "hello"


# ---------------------------------------------------------------------------
# Stale discovery candidates
# ---------------------------------------------------------------------------


def _discovery_result(days_ago: float) -> dict:
    return {
        "generated_at": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(),
        "candidates": [{"symbol": "ZZTA"}, {"symbol": "ZZTB"}],
        "scan_configs": [],
        "reason": None,
    }


@pytest.fixture
def isolated_universe(monkeypatch):
    monkeypatch.setattr(ai, "load_watchlist", lambda *a, **k: [])
    monkeypatch.setattr(ai, "recently_closed_universe_symbols", lambda held: set())
    monkeypatch.setattr(ai, "_open_pipeline_paper_symbols", lambda: set())
    monkeypatch.setattr(ai.settings, "DEFAULT_TICKERS", [])
    monkeypatch.setattr(ai.settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)
    monkeypatch.setattr(ai, "discovery", lambda limit=None, **k: _discovery_result(9))


def _stale_warnings(caplog) -> list:
    return [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "discovery candidates" in r.getMessage()
    ]


class TestStaleDiscovery:
    def test_builder_reports_but_never_alerts(self, isolated_universe, alerts, caplog):
        with caplog.at_level(logging.WARNING):
            for _ in range(4):
                build = ai.build_universe_detailed(None)
                assert build.symbols == ["ZZTA", "ZZTB"]  # still merged
                assert "days old" in (build.stale_discovery_alert or "")
        assert len(_stale_warnings(caplog)) == 4  # one log line per build (= per cycle)
        # Scripts / make verify / the Trends universe call the builder too:
        # the alert is sent only by AsyncDataFetchStep after its synthetic
        # decision (tests/test_production_steps_universe.py).
        assert _settle(alerts, 1) == 0

    def test_many_cycles_one_alert_per_day(self, alerts):
        for _ in range(5):
            dag.send_once_per_day("discovery_candidates_stale", "WARNING", "stale")
        assert _settle(alerts, 1) == 1

    def test_secondary_builder_does_not_warn(self, isolated_universe, alerts, caplog):
        with caplog.at_level(logging.WARNING):
            build = ai.build_universe_detailed(None, warn_stale_discovery=False)
        assert build.symbols == ["ZZTA", "ZZTB"]
        assert build.stale_discovery_alert is None
        assert _stale_warnings(caplog) == []

    def test_daemon_trends_universe_does_not_repeat_the_warning(
        self, isolated_universe, alerts, caplog, monkeypatch
    ):
        from desktop.daemon_runtime import OrchestratorDaemon
        import data.robinhood_portfolio as rp

        monkeypatch.setattr(rp, "fetch_account_snapshot", lambda allow_live_fetch=False: None)
        d = OrchestratorDaemon(interval_seconds=0)
        with caplog.at_level(logging.WARNING):
            symbols = d._google_trends_universe()
        assert symbols == ["ZZTA", "ZZTB"]
        assert _stale_warnings(caplog) == []

    def test_fresh_candidates_have_no_alert_text(self, isolated_universe, monkeypatch):
        monkeypatch.setattr(ai, "discovery", lambda limit=None, **k: _discovery_result(1))
        assert ai.build_universe_detailed(None).stale_discovery_alert is None


# ---------------------------------------------------------------------------
# live_trade_proposals on a read-only engine
# ---------------------------------------------------------------------------


class TestLiveTradeProposalsReadonly:
    def test_missing_table_is_one_debug_line_not_a_warning(self, tmp_path, caplog):
        from execution.live_trade_proposals_store import LiveTradeProposalStore

        db = tmp_path / "empty.db"
        sqlite3.connect(db).close()
        store = LiveTradeProposalStore(f"sqlite:///{db}", readonly=True)
        with caplog.at_level(logging.DEBUG, logger="execution.live_trade_proposals_store"):
            assert store.get_pending() == []
            assert store.get_by_token("nope") is None
        recs = [r for r in caplog.records if r.name == "execution.live_trade_proposals_store"]
        assert [r.levelno for r in recs] == [logging.DEBUG, logging.DEBUG]
        assert all("SELECT" not in r.getMessage() for r in recs)

    def test_other_read_failures_still_warn(self, tmp_path, caplog, monkeypatch):
        from execution.live_trade_proposals_store import LiveTradeProposalStore

        store = LiveTradeProposalStore(f"sqlite:///{tmp_path / 'ok.db'}")

        def _boom():
            raise RuntimeError("disk I/O error")

        monkeypatch.setattr(store, "Session", _boom)
        with caplog.at_level(logging.WARNING, logger="execution.live_trade_proposals_store"):
            assert store.get_pending() == []
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_database_setup_creates_the_table(self, tmp_path):
        import database_setup

        db = tmp_path / "setup.db"
        database_setup.initialize_database(str(db))
        with closing(sqlite3.connect(db)) as conn, conn:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "live_trade_proposals" in names

    def test_daemon_start_creates_the_table(self, tmp_path, monkeypatch):
        import execution.live_trade_proposals_store as ltp
        import main_orchestrator
        import desktop.daemon_runtime as daemon_runtime
        from desktop.daemon_runtime import OrchestratorDaemon
        from desktop.run_history_store import RunHistoryStore

        db = tmp_path / "daemon.db"
        monkeypatch.setattr(ltp, "resolve_database_url", lambda: f"sqlite:///{db}")
        monkeypatch.setattr(daemon_runtime.data_engine, "live_data_configured", lambda: False)
        monkeypatch.setattr(
            main_orchestrator.EngineContext, "build",
            classmethod(lambda cls, *, data_engine=None: cls()),
        )
        monkeypatch.setattr(daemon_runtime.settings, "WEEKLY_DIGEST_ENABLED", False)
        monkeypatch.setattr(daemon_runtime.settings, "GOOGLE_TRENDS_ENABLED", False)
        monkeypatch.setattr(daemon_runtime.settings, "ROBINHOOD_SCHEDULED_LOGIN_ENABLED", False)
        d = OrchestratorDaemon(interval_seconds=0)
        d._run_history_store = RunHistoryStore("sqlite:///:memory:")
        d.start()
        try:
            ro = ltp.LiveTradeProposalStore(f"sqlite:///{db}", readonly=True)
            assert ro.get_pending() == []
            with closing(sqlite3.connect(db)) as conn, conn:
                names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "live_trade_proposals" in names
        finally:
            d.shutdown(timeout=3.0)


# ---------------------------------------------------------------------------
# HistoricalStore fundamentals on a read-only store
# ---------------------------------------------------------------------------


class _FakeFundamentalsProvider:
    def __init__(self) -> None:
        self.calls = 0

    def get_fundamentals(self, symbol):
        self.calls += 1
        return {"trailingPE": 21.5, "priceToBook": 3.1, "marketCap": 1.0e9, "_source": "fake"}


class TestReadonlyFundamentalsWriteBack:
    @pytest.mark.parametrize("method", ["get_fundamentals", "get_fundamentals_raw"])
    def test_readonly_skips_the_write_back_without_warning(self, tmp_path, caplog, method):
        from data.historical_store import HistoricalStore

        db = str(tmp_path / "f.db")
        HistoricalStore(db_path=db)  # create the schema
        ro = HistoricalStore(db_path=db, readonly=True)
        provider = _FakeFundamentalsProvider()
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            out = getattr(ro, method)("ZZTA", provider=provider)
        assert out  # served from the live fetch
        assert provider.calls == 1
        assert not [r for r in caplog.records if "DB write failed" in r.getMessage()]
        with closing(sqlite3.connect(db)) as conn, conn:
            assert conn.execute("SELECT COUNT(*) FROM fundamentals_history").fetchone()[0] == 0

    def test_write_mode_still_caches(self, tmp_path):
        from data.historical_store import HistoricalStore

        db = str(tmp_path / "f.db")
        store = HistoricalStore(db_path=db)
        store.get_fundamentals_raw("ZZTA", provider=_FakeFundamentalsProvider())
        with closing(sqlite3.connect(db)) as conn, conn:
            assert conn.execute("SELECT COUNT(*) FROM fundamentals_history").fetchone()[0] == 1
