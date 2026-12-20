"""FMP PR 3: the news catalyst reads earnings dates from the stored table.

``signals/news_catalyst.py::fetch_next_earnings_any`` used to download every
symbol's full FMP earnings history (in-memory cache, 6 h, lost on restart) just
to find the next report date, which the pipeline's earnings feed already keeps
in ``earnings_events``. It now reads that table first
(``_stored_earnings_rows`` -> ``HistoricalStore.latest_fetch_earnings_dates``)
and falls back to the network only for a symbol the table does not hold from a
recent fetch.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import signals.news_catalyst as nc
from data.historical_store import HistoricalStore
from settings import settings


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
    monkeypatch.setattr(settings, "FMP_EARNINGS_STALE_HOURS", 48)
    monkeypatch.setattr(settings, "FMP_EARNINGS_REFRESH_HOURS", 12)
    nc.reset_earnings_rows_cache()
    yield
    nc.reset_earnings_rows_cache()


def _day(offset: int) -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=offset)).isoformat()


def _rows(symbol: str, *offsets: int) -> list:
    return [
        {"symbol": symbol, "event_date": _day(o), "eps_actual": None, "eps_estimated": 1.0,
         "revenue_actual": None, "revenue_estimated": None, "last_updated": None, "source": "fmp"}
        for o in offsets
    ]


def _db_file() -> str:
    # The root conftest redirects the default HistoricalStore DB per test.
    import data.historical_store as hs

    return hs.resolve_database_url().replace("sqlite:///", "")


def _age(symbol: str, hours: float) -> None:
    stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with closing(sqlite3.connect(_db_file())) as conn, conn:
        conn.execute("UPDATE earnings_events SET fetched_at = ? WHERE symbol = ?", (stamp, symbol))


def _expected(offset: int) -> datetime:
    return nc._parse_earnings_datetime(_day(offset))


class TestStoredEarningsFirst:
    def test_fresh_stored_rows_are_used_without_a_request(self, enabled):
        HistoricalStore().upsert_earnings_events(_rows("AAPL", -90, 5, 95))
        with patch("data.fmp_feeds_company.fetch_earnings_rows") as fetch:
            got = nc.fetch_next_earnings_any("AAPL")
        fetch.assert_not_called()
        assert got == _expected(5)

    def test_symbol_without_rows_falls_back_to_the_network(self, enabled):
        with patch("data.fmp_feeds_company.fetch_earnings_rows",
                   return_value=_rows("MSFT", 7)) as fetch:
            got = nc.fetch_next_earnings_any("MSFT")
        fetch.assert_called_once()
        assert got == _expected(7)

    def test_old_stored_fetch_falls_back_to_the_network(self, enabled):
        HistoricalStore().upsert_earnings_events(_rows("AAPL", 5))
        _age("AAPL", 73)  # > max(48, 12) + 24
        with patch("data.fmp_feeds_company.fetch_earnings_rows",
                   return_value=_rows("AAPL", 6)) as fetch:
            got = nc.fetch_next_earnings_any("AAPL")
        fetch.assert_called_once()
        assert got == _expected(6)

    def test_only_the_latest_fetch_rows_count(self, enabled):
        """A date FMP moved (an older row the latest fetch no longer lists)
        is not read as still scheduled."""
        store = HistoricalStore()
        store.upsert_earnings_events(_rows("AAPL", 3))
        _age("AAPL", 30)  # the earlier fetch
        store.upsert_earnings_events(_rows("AAPL", 10))  # rescheduled
        with patch("data.fmp_feeds_company.fetch_earnings_rows") as fetch:
            got = nc.fetch_next_earnings_any("AAPL")
        fetch.assert_not_called()
        assert got == _expected(10)

    def test_checked_none_listed_is_none_without_a_request(self, enabled):
        HistoricalStore().mark_earnings_fetched("SPY")
        with patch("data.fmp_feeds_company.fetch_earnings_rows") as fetch:
            assert nc.fetch_next_earnings_any("SPY") is None
        fetch.assert_not_called()

    def test_post_earnings_window_still_applies(self, enabled):
        HistoricalStore().upsert_earnings_events(_rows("AAPL", -10, 30))
        with patch("data.fmp_feeds_company.fetch_earnings_rows") as fetch:
            assert nc.fetch_next_earnings_any("AAPL") == _expected(30)
        fetch.assert_not_called()

    def test_db_read_error_falls_back_to_the_network(self, enabled, monkeypatch):
        def _boom(self, *a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(HistoricalStore, "latest_fetch_earnings_dates", _boom)
        with patch("data.fmp_feeds_company.fetch_earnings_rows",
                   return_value=_rows("AAPL", 4)) as fetch:
            assert nc.fetch_next_earnings_any("AAPL") == _expected(4)
        fetch.assert_called_once()

    def test_fmp_off_reads_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", False)
        HistoricalStore().upsert_earnings_events(_rows("AAPL", 5))
        assert nc.fetch_next_earnings_any("AAPL") is None


class TestLatestFetchEarningsDates:
    def test_never_checked_is_none_and_strict_on_db_error(self, tmp_path):
        store = HistoricalStore(db_path=str(tmp_path / "e.db"))
        assert store.latest_fetch_earnings_dates("AAPL", "2000-01-01") is None
        store.upsert_earnings_events(_rows("AAPL", -1, 5))
        info = store.latest_fetch_earnings_dates("aapl", _day(0))
        assert info["dates"] == [_day(5)]
        assert info["fetched_at"]
        broken = HistoricalStore(db_path=str(tmp_path / "e.db"))
        broken.Session = lambda: (_ for _ in ()).throw(RuntimeError("down"))  # type: ignore[assignment]
        with pytest.raises(Exception):
            broken.latest_fetch_earnings_dates("AAPL", _day(0))
