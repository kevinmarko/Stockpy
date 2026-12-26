"""FMP PR 6 part A: the daemon keeps the raw analyst grade counts.

``fetch_analyst_snapshot`` already downloads the ``/grades-consensus`` record to
derive ``grade_score``; PR 6 stores its five counts and the consensus label on
``analyst_history`` (no extra request), migrates old DBs in place, and keeps
the ``analyst_revisions`` CLI from downloading what the daemon stored today.
Plan: ``.claude/fmp_pr6_analyst_counts_and_trim_implementation_plan.md``.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data import analyst_revisions as ar
from data import fmp_feeds_company as feeds
from data.historical_store import HistoricalStore
from pipeline.production_steps import _apply_fmp_analyst
from settings import settings

_GRADES = {"strongBuy": 12, "buy": 20, "hold": 8, "sell": 1, "strongSell": 0, "consensus": "Buy"}
_TARGETS = {"targetConsensus": 250.0, "targetMedian": 255.0, "targetHigh": 300.0, "targetLow": 200.0}
_COUNT_COLS = ("grade_strong_buy", "grade_buy", "grade_hold", "grade_sell", "grade_strong_sell")


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


# ---------------------------------------------------------------------------
# 1. feed
# ---------------------------------------------------------------------------

class TestFetchAnalystSnapshotKeepsCounts:
    def test_counts_and_label_from_one_record_one_call_per_leg(self):
        with patch.object(feeds.fmp_client, "price_target_consensus", return_value=[_TARGETS]) as pt, \
             patch.object(feeds.fmp_client, "grades_summary", return_value=[_GRADES]) as gs:
            out = feeds.fetch_analyst_snapshot("AAPL")
        assert pt.call_count == 1 and gs.call_count == 1
        assert [out[c] for c in _COUNT_COLS] == [12, 20, 8, 1, 0]
        assert out["grade_consensus"] == "Buy"
        assert out["grade_score"] == pytest.approx((12 + 20 - 1 - 0) / 41)

    def test_missing_count_is_none_not_zero(self):
        rec = {"strongBuy": 3, "buy": 4, "hold": 5, "sell": 6, "consensus": "Hold"}  # no strongSell
        with patch.object(feeds.fmp_client, "price_target_consensus", return_value=[_TARGETS]), \
             patch.object(feeds.fmp_client, "grades_summary", return_value=[rec]):
            out = feeds.fetch_analyst_snapshot("AAPL")
        assert out["grade_strong_sell"] is None
        assert out["grade_hold"] == 5
        assert out["grade_score"] is None  # unchanged rule: any missing count -> no score

    @pytest.mark.parametrize("bad", ["many", -2, 3.5, True, float("nan"), None])
    def test_malformed_count_is_none(self, bad):
        rec = dict(_GRADES, hold=bad)
        with patch.object(feeds.fmp_client, "price_target_consensus", return_value=[]), \
             patch.object(feeds.fmp_client, "grades_summary", return_value=[rec]):
            out = feeds.fetch_analyst_snapshot("AAPL")
        assert out["grade_hold"] is None
        assert out["grade_buy"] == 20

    def test_label_is_stripped_capped_and_blank_is_none(self):
        with patch.object(feeds.fmp_client, "price_target_consensus", return_value=[]), \
             patch.object(feeds.fmp_client, "grades_summary",
                          return_value=[dict(_GRADES, consensus="  " + "x" * 80 + "  ")]):
            out = feeds.fetch_analyst_snapshot("AAPL")
        assert out["grade_consensus"] == "x" * 40
        with patch.object(feeds.fmp_client, "price_target_consensus", return_value=[]), \
             patch.object(feeds.fmp_client, "grades_summary",
                          return_value=[dict(_GRADES, consensus="   ")]):
            assert feeds.fetch_analyst_snapshot("AAPL")["grade_consensus"] is None

    def test_everything_missing_is_still_empty_dict(self):
        with patch.object(feeds.fmp_client, "price_target_consensus", return_value=[]), \
             patch.object(feeds.fmp_client, "grades_summary", return_value=[]):
            assert feeds.fetch_analyst_snapshot("AAPL") == {}


# ---------------------------------------------------------------------------
# 2. schema + migration + reader
# ---------------------------------------------------------------------------

_OLD_DDL = """
CREATE TABLE analyst_history (
    symbol TEXT NOT NULL, as_of TEXT NOT NULL, target_consensus REAL, target_median REAL,
    target_high REAL, target_low REAL, grade_score REAL, source TEXT, fetched_at TEXT NOT NULL,
    PRIMARY KEY (symbol, as_of))
"""


def _cols(db: Path) -> set:
    con = sqlite3.connect(db)
    try:
        return {r[1] for r in con.execute("PRAGMA table_info(analyst_history)")}
    finally:
        con.close()


class TestSchema:
    def test_fresh_db_has_the_six_columns(self, tmp_path):
        db = tmp_path / "fresh.db"
        HistoricalStore(db_path=str(db))
        assert set(_COUNT_COLS) | {"grade_consensus"} <= _cols(db)

    def test_old_db_is_migrated_in_place_and_idempotently(self, tmp_path):
        db = tmp_path / "old.db"
        con = sqlite3.connect(db)
        con.execute(_OLD_DDL)
        con.execute("INSERT INTO analyst_history VALUES ('AAPL','2026-11-30',1,2,3,4,0.5,'fmp','2026-11-30T10:00:00')")
        con.commit()
        con.close()
        assert "grade_buy" not in _cols(db)
        HistoricalStore(db_path=str(db))
        HistoricalStore(db_path=str(db))  # second open: no duplicate-column error
        assert set(_COUNT_COLS) | {"grade_consensus"} <= _cols(db)
        store = HistoricalStore(db_path=str(db))
        old = store.get_analyst_snapshot("AAPL")
        assert old["target_consensus"] == 1 and old["grade_score"] == 0.5
        hist = store.get_analyst_grade_history("AAPL")
        assert len(hist) == 1
        # an old row's counts stay NULL, never inferred from grade_score
        assert all(hist[0][c] is None for c in _COUNT_COLS) and hist[0]["grade_consensus"] is None

    def test_readonly_reader_on_unmigrated_db_is_honest(self, tmp_path):
        db = tmp_path / "unmigrated.db"
        HistoricalStore(db_path=str(db))  # create the full schema, then regress the table
        con = sqlite3.connect(db)
        con.execute("DROP TABLE analyst_history")
        con.execute(_OLD_DDL)
        con.execute("INSERT INTO analyst_history VALUES ('AAPL','2026-11-30',1,2,3,4,0.5,'fmp','2026-11-30T10:00:00')")
        con.commit()
        con.close()
        ro = HistoricalStore(db_path=str(db), readonly=True)
        assert ro.get_analyst_grade_history("AAPL") == []
        assert ro.analyst_symbols_with_grade_counts() == []
        assert ro.get_analyst_snapshot("AAPL")["grade_score"] == 0.5  # dashboard read unaffected

    def test_upsert_round_trip_and_cleaning(self, tmp_path):
        store = HistoricalStore(db_path=str(tmp_path / "rt.db"))
        assert store.upsert_analyst_snapshot(
            "aapl", "2026-12-01", target_consensus=10.0, grade_score=0.4, source="fmp",
            grade_strong_buy=1, grade_buy=2, grade_hold=3, grade_sell=-1, grade_strong_sell=0,
            grade_consensus=" Buy ",
        ) == 1
        row = store.get_analyst_grade_history("AAPL")[0]
        assert [row[c] for c in _COUNT_COLS] == [1, 2, 3, None, 0]
        assert row["grade_consensus"] == "Buy"

    def test_history_is_point_in_time_oldest_first_and_limited(self, tmp_path):
        store = HistoricalStore(db_path=str(tmp_path / "pit.db"))
        for d in ("2026-11-01", "2026-11-02", "2026-11-03"):
            store.upsert_analyst_snapshot("AAPL", d, grade_strong_buy=int(d[-1]), source="fmp")
        assert [r["as_of"] for r in store.get_analyst_grade_history("AAPL")] == [
            "2026-11-01", "2026-11-02", "2026-11-03"]
        assert [r["as_of"] for r in store.get_analyst_grade_history("AAPL", as_of="2026-11-02")] == [
            "2026-11-01", "2026-11-02"]
        assert [r["as_of"] for r in store.get_analyst_grade_history("AAPL", limit=2)] == [
            "2026-11-02", "2026-11-03"]


class TestLazyGradeMigration:
    """A locked ALTER at construction must not drop the counts until the daemon restarts."""

    def _regress(self, db: Path):
        con = sqlite3.connect(db)
        con.execute("DROP TABLE analyst_history")
        con.execute(_OLD_DDL)
        con.commit()
        con.close()

    def test_columns_absent_at_upsert_are_migrated_then_counts_are_stored(self, tmp_path):
        db = tmp_path / "lazy.db"
        store = HistoricalStore(db_path=str(db))   # migrated at construction
        self._regress(db)                          # the construction-time ALTER "failed"
        assert store.upsert_analyst_snapshot("AAPL", "2026-12-01", grade_buy=3, grade_consensus="Buy",
                                             source="fmp") == 1
        row = store.get_analyst_grade_history("AAPL")[0]
        assert row["grade_buy"] == 3 and row["grade_consensus"] == "Buy"

    def test_retry_is_bounded_and_the_drop_is_logged_once(self, tmp_path, monkeypatch, caplog):
        db = tmp_path / "bounded.db"
        store = HistoricalStore(db_path=str(db))
        self._regress(db)
        calls = []
        monkeypatch.setattr(store, "_migrate_add_analyst_grade_columns", lambda conn: calls.append(1))
        clock = [1000.0]
        monkeypatch.setattr("data.historical_store.time.monotonic", lambda: clock[0])
        with caplog.at_level("WARNING", logger="data.historical_store"):
            for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
                assert store.upsert_analyst_snapshot("AAPL", day, grade_buy=3, target_consensus=1.0,
                                                     source="fmp") == 1
        assert len(calls) == 1                     # at most once per interval
        assert sum("NOT stored" in m for m in caplog.messages) == 1
        clock[0] += HistoricalStore._GRADE_MIGRATION_RETRY_SECONDS + 1
        store.upsert_analyst_snapshot("AAPL", "2026-12-04", grade_buy=3, source="fmp")
        assert len(calls) == 2
        # the legacy columns were still archived meanwhile
        assert store.get_analyst_snapshot("AAPL")["as_of"] == "2026-12-04"


# ---------------------------------------------------------------------------
# 3. _apply_fmp_analyst stores the counts and keeps its cadence
# ---------------------------------------------------------------------------

@pytest.fixture
def real_store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FMP_ANALYST_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_ANALYST_REFRESH_HOURS", 24)
    store = HistoricalStore(db_path=str(tmp_path / "feed.db"))
    with patch("data.historical_store.HistoricalStore", lambda *a, **k: store):
        yield store


class TestApplyFmpAnalystStoresCounts:
    def _run(self):
        df = pd.DataFrame({"Symbol": ["AAPL"], "Price": [100.0]})
        with patch.object(feeds.fmp_client, "price_target_consensus", return_value=[_TARGETS]) as pt, \
             patch.object(feeds.fmp_client, "grades_summary", return_value=[_GRADES]) as gs:
            _apply_fmp_analyst(df)
        return pt, gs

    def test_counts_label_and_stamps_are_stored(self, real_store):
        before = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)
        self._run()
        row = real_store.get_analyst_grade_history("AAPL")[0]
        assert row["as_of"] == _today()
        assert [row[c] for c in _COUNT_COLS] == [12, 20, 8, 1, 0] and row["grade_consensus"] == "Buy"
        fetched = datetime.fromisoformat(row["fetched_at"].replace("Z", "")).replace(tzinfo=None)
        assert before <= fetched <= before + timedelta(minutes=2)

    def test_second_call_same_day_makes_no_fmp_calls(self, real_store):
        self._run()
        pt, gs = self._run()
        assert pt.call_count == 0 and gs.call_count == 0

    def test_a_stale_row_refetches_each_leg_once(self, real_store):
        real_store.upsert_analyst_snapshot("AAPL", (datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat(),
                                           target_consensus=1.0, source="fmp")
        # Staleness is the row's real age (fetched_at), not its as_of date: age it.
        import sqlite3
        con = sqlite3.connect(real_store.engine.url.database)
        try:
            con.execute("UPDATE analyst_history SET fetched_at = ? WHERE symbol = 'AAPL'",
                        ((datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(),))
            con.commit()
        finally:
            con.close()
        pt, gs = self._run()
        assert pt.call_count == 1 and gs.call_count == 1


# ---------------------------------------------------------------------------
# 4. take_snapshots skips what the daemon stored
# ---------------------------------------------------------------------------

@pytest.fixture
def rev_store(tmp_path, monkeypatch):
    return ar.AnalystRevisionStore(db_url=f"sqlite:///{tmp_path / 'rev.db'}")


@pytest.fixture
def daemon_store(tmp_path, monkeypatch):
    store = HistoricalStore(db_path=str(tmp_path / "daemon.db"))
    monkeypatch.setattr(ar, "_daemon_store", lambda: store)
    return store


def _fmp_ok(monkeypatch):
    pt = MagicMock(return_value=[_TARGETS])
    gs = MagicMock(return_value=[_GRADES])
    monkeypatch.setattr(ar.fmp_client, "price_target_consensus", pt)
    monkeypatch.setattr(ar.fmp_client, "grades_summary", gs)
    return pt, gs


class TestTakeSnapshotsSkipsDaemonRows:
    def test_daemon_row_for_today_skips_with_zero_calls(self, rev_store, daemon_store, monkeypatch):
        pt, gs = _fmp_ok(monkeypatch)
        daemon_store.upsert_analyst_snapshot("AAPL", _today(), target_consensus=1.0, source="fmp",
                                             grade_strong_buy=1, grade_buy=3, grade_hold=2, grade_sell=0,
                                             grade_strong_sell=0)
        res = ar.take_snapshots(["AAPL"], rev_store)
        assert res["symbols"]["AAPL"]["status"] == "skipped_daemon_recent"
        assert pt.call_count == 0 and gs.call_count == 0
        assert res["counts"] == {"skipped_daemon_recent": 1}

    def test_row_predating_the_count_columns_but_with_a_grade_score_still_skips(
            self, rev_store, daemon_store, monkeypatch):
        pt, gs = _fmp_ok(monkeypatch)
        daemon_store.upsert_analyst_snapshot("AAPL", _today(), target_consensus=1.0, grade_score=0.4,
                                             source="fmp")
        res = ar.take_snapshots(["AAPL"], rev_store)
        assert res["symbols"]["AAPL"]["status"] == "skipped_daemon_recent"
        assert res["symbols"]["AAPL"]["has_grade_counts"] is False
        assert pt.call_count == 0

    def test_a_row_whose_grades_leg_failed_is_not_skipped_so_the_leg_is_retried(
            self, rev_store, daemon_store, monkeypatch):
        """The daemon's /grades-consensus leg failed transiently (counts and score NULL) while
        the price-target leg worked: skipping would leave that day's grades leg never retried."""
        pt, gs = _fmp_ok(monkeypatch)
        daemon_store.upsert_analyst_snapshot("AAPL", _today(), target_consensus=1.0, source="fmp")
        res = ar.take_snapshots(["AAPL"], rev_store)
        assert res["symbols"]["AAPL"]["status"] == "stored"
        assert gs.call_count == 1

    def test_old_daemon_row_beyond_interval_fetches(self, rev_store, daemon_store, monkeypatch):
        pt, gs = _fmp_ok(monkeypatch)
        daemon_store.upsert_analyst_snapshot("AAPL", "2026-01-01", target_consensus=1.0, source="fmp")
        res = ar.take_snapshots(["AAPL"], rev_store, now=datetime(2026, 12, 1, 12, tzinfo=timezone.utc))
        assert res["symbols"]["AAPL"]["status"] == "stored"
        assert pt.call_count == 1 and gs.call_count == 1

    def test_force_fetches_despite_daemon_row(self, rev_store, daemon_store, monkeypatch):
        pt, gs = _fmp_ok(monkeypatch)
        daemon_store.upsert_analyst_snapshot("AAPL", _today(), target_consensus=1.0, source="fmp")
        res = ar.take_snapshots(["AAPL"], rev_store, force=True)
        assert res["symbols"]["AAPL"]["status"] == "stored" and pt.call_count == 1

    def test_no_data_sentinel_does_not_suppress_the_fetch(self, rev_store, daemon_store, monkeypatch):
        pt, gs = _fmp_ok(monkeypatch)
        daemon_store.upsert_analyst_snapshot("AAPL", _today(), source="fmp-no-data")
        res = ar.take_snapshots(["AAPL"], rev_store)
        assert res["symbols"]["AAPL"]["status"] == "stored"

    def test_daemon_store_read_failure_falls_through_to_fetch(self, rev_store, monkeypatch):
        pt, gs = _fmp_ok(monkeypatch)

        def _boom():
            raise RuntimeError("db locked")

        monkeypatch.setattr(ar, "_daemon_store", _boom)
        res = ar.take_snapshots(["AAPL"], rev_store)
        assert res["symbols"]["AAPL"]["status"] == "stored" and pt.call_count == 1

    def test_cli_counts_daemon_skip_as_usable(self, monkeypatch, capsys, daemon_store, rev_store):
        daemon_store.upsert_analyst_snapshot("AAPL", _today(), target_consensus=1.0, grade_score=0.4,
                                             source="fmp")
        monkeypatch.setattr(ar, "AnalystRevisionStore", lambda *a, **k: rev_store)
        assert ar.main(["snapshot", "--symbols", "AAPL", "--json"]) == 0


# ---------------------------------------------------------------------------
# 5. report merges the daemon's rows
# ---------------------------------------------------------------------------

def _daemon_row(store, day, *, strong_buy, as_of_ts=None, **kw):
    store.upsert_analyst_snapshot(
        "AAPL", day, target_consensus=kw.pop("tc", 100.0), source="fmp",
        grade_strong_buy=strong_buy, grade_buy=kw.pop("buy", 5), grade_hold=3, grade_sell=1,
        grade_strong_sell=0, grade_consensus="Buy",
    )


class TestReportMergesDaemonRows:
    def _three_days(self, store):
        for day, sb in (("2026-11-10", 5), ("2026-11-11", 5), ("2026-11-12", 7)):
            _daemon_row(store, day, strong_buy=sb)

    def test_grade_revision_from_daemon_rows(self, rev_store, daemon_store):
        self._three_days(daemon_store)
        rep = ar.revision_report(rev_store, ["AAPL"], days=30,
                                 as_of=datetime.now(timezone.utc) + timedelta(days=1))
        grades = rep["symbols"]["AAPL"]["grades"]
        assert grades["status"] == "ok" and grades["changed"] is True
        assert grades["net_change"]["grade_strong_buy"] == {"from": 5, "to": 7, "delta": 2}
        fetched = {r["as_of"]: r["fetched_at"] for r in daemon_store.get_analyst_grade_history("AAPL")}
        last_obs = grades["to"]["observed_at"]
        assert last_obs.startswith(fetched["2026-11-12"][:10])
        assert "analyst_history" in rep["source"]

    def test_as_of_excludes_later_rows_no_lookahead(self, rev_store, daemon_store):
        self._three_days(daemon_store)
        # rows are stamped with the real wall clock (today); an as_of before it excludes all of them
        rep = ar.revision_report(rev_store, ["AAPL"], days=30,
                                 as_of=datetime(2020, 1, 1, tzinfo=timezone.utc))
        assert rep["symbols"]["AAPL"]["status"] == "insufficient_history"
        assert rep["symbols"]["AAPL"]["n_snapshots_total"] == 0

    def test_rows_predating_the_columns_are_insufficient_for_grades_not_targets(self, rev_store, daemon_store):
        for day, tc in (("2026-11-10", 100.0), ("2026-11-11", 110.0)):
            daemon_store.upsert_analyst_snapshot("AAPL", day, target_consensus=tc, source="fmp")
        rep = ar.revision_report(rev_store, ["AAPL"], days=30,
                                 as_of=datetime.now(timezone.utc) + timedelta(days=1))
        sym = rep["symbols"]["AAPL"]
        assert sym["grades"]["status"] == "insufficient_history"
        assert sym["target"]["status"] == "ok" and sym["target"]["changed"] is True

    def test_revision_store_row_wins_same_utc_date(self, rev_store, daemon_store):
        _daemon_row(daemon_store, "2026-11-10", strong_buy=5)
        today_obs = ar._daemon_row_to_observation(daemon_store.get_analyst_grade_history("AAPL")[0])
        day = today_obs["observed_at"][:10]
        rev_store.record({
            "symbol": "AAPL", "observed_at": datetime.fromisoformat(day + "T01:00:00"),
            "target_status": "ok", "target_reason": None, "grades_status": "ok", "grades_reason": None,
            "target_consensus": 1.0, "grade_strong_buy": 99,
        })
        merged = ar._merged_history(rev_store, "AAPL", datetime(2099, 1, 1))
        same_day = [r for r in merged if r["observed_at"][:10] == day]
        assert len(same_day) == 1 and same_day[0]["grade_strong_buy"] == 99

    def test_daemon_only_symbols_reach_the_default_cli_report(self, rev_store, daemon_store, monkeypatch, capsys):
        self._three_days(daemon_store)
        monkeypatch.setattr(ar, "AnalystRevisionStore", lambda *a, **k: rev_store)
        assert ar.main(["report", "--days", "3650", "--json"]) == 0
        out = capsys.readouterr().out
        assert '"AAPL"' in out and '"grade_strong_buy"' in out

    def test_no_row_is_ever_reported_from_one_snapshot(self, rev_store, daemon_store):
        _daemon_row(daemon_store, "2026-11-10", strong_buy=5)
        rep = ar.revision_report(rev_store, ["AAPL"], days=30,
                                 as_of=datetime.now(timezone.utc) + timedelta(days=1))
        assert rep["symbols"]["AAPL"]["grades"]["status"] == "insufficient_history"


# ---------------------------------------------------------------------------
# 6. forward-archive guard
# ---------------------------------------------------------------------------

@pytest.mark.repo_guard
def test_no_scoring_dto_or_signal_file_reads_the_analyst_archive():
    from tests._repo_walk import iter_repo_files

    repo = Path(__file__).resolve().parents[1]
    needles = ("get_analyst_grade_history", "grade_strong_buy", "analyst_history")
    offenders = []
    for path in iter_repo_files("*.py", repo):
        rel = path.relative_to(repo).as_posix()
        if not (rel.startswith("signals/") or rel == "dto_models.py"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        offenders += [f"{rel}: {n}" for n in needles if n in text]
    assert not offenders, offenders
