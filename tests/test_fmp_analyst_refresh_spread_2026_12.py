"""The FMP analyst refresh is spread by the real age of each row.

``docs/known_issues/fmp_analyst_refresh_midnight_stampede_2026_12.md``: the cadence
gate used the hours since midnight UTC of the stored ``as_of`` date, so every
symbol turned stale together at 00:00 UTC and the backlog drained alphabetically,
~30 symbols per cycle, over ~9 cycles. Freshness now reads the row's
``fetched_at``, due symbols go stalest-first, and an empty fetch for a symbol
that already has a real row backs off in-process.

All tests use a real temp-file ``HistoricalStore`` (never the live DB) and a
call-counted fake ``fetch_analyst_snapshot`` (no network).
"""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from data.historical_store import HistoricalStore
from pipeline import production_steps
from pipeline.production_steps import _apply_fmp_analyst
from settings import settings


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "analyst_spread.db")
    store = HistoricalStore(db_path=db_path)
    monkeypatch.setattr("data.historical_store.HistoricalStore", lambda *a, **kw: store)
    monkeypatch.setattr(settings, "FMP_ANALYST_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_ANALYST_REFRESH_HOURS", 24)
    monkeypatch.setattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", 120.0)
    production_steps._ANALYST_EMPTY_RETRY_AT.clear()
    calls: list[str] = []

    def seed(sym, as_of, fetched_at, tc=100.0, source="fmp"):
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "INSERT OR REPLACE INTO analyst_history "
                "(symbol, as_of, target_consensus, grade_score, source, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sym, as_of, tc, 0.5 if tc is not None else None, source, fetched_at),
            )
            con.commit()
        finally:
            con.close()

    def rows(sym):
        con = sqlite3.connect(db_path)
        try:
            return con.execute(
                "SELECT as_of, source FROM analyst_history WHERE symbol = ? ORDER BY as_of",
                (sym,),
            ).fetchall()
        finally:
            con.close()

    class Env:
        pass

    e = Env()
    e.store, e.calls, e.seed, e.rows = store, calls, seed, rows
    e.fetch_result = lambda sym: {"target_consensus": 200.0, "grade_score": 0.9, "source": "fmp"}

    def run(symbols, deadline=None):
        df = pd.DataFrame({"Symbol": symbols, "Price": [100.0] * len(symbols)})

        def fake(sym):
            calls.append(sym)
            return e.fetch_result(sym)

        monkeypatch.setattr("data.fmp_feeds_company.fetch_analyst_snapshot", fake)
        _apply_fmp_analyst(df, deadline=deadline)
        return df.set_index("Symbol")

    e.run = run
    return e


def _yesterday() -> str:
    return (_now() - timedelta(days=1)).date().isoformat()


def _iso(delta: timedelta) -> str:
    return (_now() - delta).isoformat()


def test_row_fetched_forty_minutes_ago_is_not_refetched_after_utc_midnight(env):
    # The stampede case: as_of is yesterday's date, but the fetch was 40 minutes
    # ago (23:50 UTC yesterday, now 00:30 UTC). The date rule called it stale.
    env.seed("AAPL", _yesterday(), _iso(timedelta(minutes=40)), tc=111.0)
    out = env.run(["AAPL"])
    assert env.calls == []
    assert out.loc["AAPL", "Analyst_Target_Consensus"] == pytest.approx(111.0)


def test_row_fetched_twenty_five_hours_ago_is_refetched(env):
    env.seed("AAPL", _yesterday(), _iso(timedelta(hours=25)), tc=111.0)
    out = env.run(["AAPL"])
    assert env.calls == ["AAPL"]
    assert out.loc["AAPL", "Analyst_Target_Consensus"] == pytest.approx(200.0)


def test_due_symbols_are_fetched_stalest_first_never_fetched_leading(env):
    env.seed("AAA", _yesterday(), _iso(timedelta(hours=30)))
    env.seed("BBB", _yesterday(), _iso(timedelta(hours=50)))
    env.seed("DDD", _yesterday(), _iso(timedelta(hours=40)))
    env.run(["AAA", "BBB", "CCC", "DDD"])  # CCC has no row at all
    assert env.calls == ["CCC", "BBB", "DDD", "AAA"]


def test_deadline_hit_mid_loop_serves_archive_and_nan_only_without_a_row(env):
    env.seed("AAA", _yesterday(), _iso(timedelta(hours=30)), tc=11.0)
    env.seed("BBB", _yesterday(), _iso(timedelta(hours=50)), tc=22.0)
    # CCC has no row: it leads the order, its fetch is slow and empty, the
    # deadline passes, and AAA/BBB (due, stale) must not be fetched.
    def slow_empty(sym):
        time.sleep(0.3)
        return {}

    env.fetch_result = slow_empty
    out = env.run(["AAA", "BBB", "CCC"], deadline=time.monotonic() + 0.15)
    assert env.calls == ["CCC"]
    assert out.loc["AAA", "Analyst_Target_Consensus"] == pytest.approx(11.0)
    assert out.loc["BBB", "Analyst_Target_Consensus"] == pytest.approx(22.0)
    assert pd.isna(out.loc["CCC", "Analyst_Target_Consensus"])


def test_expired_deadline_fetches_nothing_and_never_fabricates(env):
    env.seed("AAA", _yesterday(), _iso(timedelta(hours=30)), tc=11.0)
    out = env.run(["AAA", "ZZZ"], deadline=time.monotonic() - 1.0)
    assert env.calls == []
    assert out.loc["AAA", "Analyst_Target_Consensus"] == pytest.approx(11.0)
    assert pd.isna(out.loc["ZZZ", "Analyst_Target_Consensus"])


def test_deadline_warning_names_the_analyst_share(env, caplog):
    env.seed("AAA", _yesterday(), _iso(timedelta(hours=30)))
    with caplog.at_level("WARNING"):
        env.run(["AAA"], deadline=time.monotonic() - 1.0)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "analyst share" in text and "of the 120s FMP budget" in text


def test_one_archive_row_per_symbol_per_as_of_date(env, monkeypatch):
    monkeypatch.setattr(settings, "FMP_ANALYST_REFRESH_HOURS", 1)
    today = _now().date().isoformat()
    env.seed("AAPL", today, _iso(timedelta(hours=2)), tc=50.0)
    env.run(["AAPL"])
    assert env.calls == ["AAPL"]
    assert [r[0] for r in env.rows("AAPL")] == [today]  # replaced, not duplicated
    env.run(["AAPL"])  # fresh now: no second fetch, still one row
    assert env.calls == ["AAPL"]
    assert len(env.rows("AAPL")) == 1


def test_empty_fetch_with_a_real_row_backs_off_and_keeps_the_archive(env):
    env.seed("AAPL", _yesterday(), _iso(timedelta(hours=30)), tc=77.0)
    env.fetch_result = lambda sym: {}
    out = env.run(["AAPL"])
    assert env.calls == ["AAPL"]
    assert out.loc["AAPL", "Analyst_Target_Consensus"] == pytest.approx(77.0)
    assert all(src != "fmp-no-data" for _, src in env.rows("AAPL"))
    env.run(["AAPL"])  # backed off: no second request this cycle
    assert env.calls == ["AAPL"]
    production_steps._ANALYST_EMPTY_RETRY_AT["AAPL"] = time.monotonic() - 1.0
    env.run(["AAPL"])  # back-off elapsed: retried
    assert env.calls == ["AAPL", "AAPL"]


def test_successful_fetch_clears_the_backoff(env):
    env.seed("AAPL", _yesterday(), _iso(timedelta(hours=30)))
    production_steps._ANALYST_EMPTY_RETRY_AT["AAPL"] = time.monotonic() - 1.0
    env.run(["AAPL"])
    assert "AAPL" not in production_steps._ANALYST_EMPTY_RETRY_AT


def test_legacy_row_with_unparseable_fetched_at_uses_the_as_of_rule(env):
    today = _now().date().isoformat()
    env.seed("NEWW", today, "", tc=1.0)  # as_of today -> fresh, as before
    env.seed("OLDD", (_now() - timedelta(days=3)).date().isoformat(), "garbage", tc=2.0)
    env.run(["NEWW", "OLDD"])
    assert env.calls == ["OLDD"]
