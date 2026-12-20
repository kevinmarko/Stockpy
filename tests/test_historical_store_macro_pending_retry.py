"""HistoricalStore.get_macro(): retry a FRED observation that was not posted yet.

Production case (2026-11-23): the 05:01 ET top-up stored Friday 11-20 with
``VIXCLS`` and ``BAMLH0A0HYM2`` NULL (FRED posts them a business day late)
while ``T10Y2Y`` already had a value. With ``MACRO_REFRESH_HOURS=24`` the
NULLs stayed all day and the HMM's newest complete feature row stayed on
Thursday. A trailing NULL on a daily series is now retried hourly; monthly
series and complete caches keep the normal refresh window.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pandas as pd
import pytest

import settings as settings_module
from data.historical_store import HistoricalStore


def _engine(macro_df: pd.DataFrame) -> MagicMock:
    de = MagicMock()
    de.fetch_macro_history.return_value = macro_df
    return de


def _age_fetch(db: str, hours: float) -> None:
    ts = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE macro_history SET fetched_at=?", (ts,))
        conn.commit()


@pytest.fixture
def refresh_24h(monkeypatch):
    """The live deployment's .env value (the coded default is 12)."""
    monkeypatch.setattr(settings_module.settings, "MACRO_REFRESH_HOURS", 24)


def _week(vix_friday: float | None, credit_friday: float | None) -> pd.DataFrame:
    """Mon 11-16 .. Fri 11-20, Friday's VIX / HY spread optionally unposted."""
    dates = pd.bdate_range("2026-11-16", "2026-11-20")
    df = pd.DataFrame(
        {
            "VIXCLS": [22.91, 25.46, 24.56, 28.44, vix_friday],
            "T10Y2Y": [0.31, 0.30, 0.27, 0.28, 0.29],
            "BAMLH0A0HYM2": [3.34, 3.43, 3.47, 3.52, credit_friday],
        },
        index=dates,
    )
    return df.astype(float)


class TestPendingObservationRetry:
    def test_unposted_friday_is_retried_after_an_hour(self, tmp_path, refresh_24h):
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        store.get_macro("VIXCLS", data_engine=_engine(_week(None, None)))
        _age_fetch(db, 2.0)

        later = _engine(_week(35.89, 3.76))
        vix = store.get_macro("VIXCLS", data_engine=later)

        later.fetch_macro_history.assert_called_once()
        assert vix.index[-1] == pd.Timestamp("2026-11-20")
        assert vix.iloc[-1] == pytest.approx(35.89)
        credit = store.get_macro("BAMLH0A0HYM2", data_engine=_engine(_week(35.89, 3.76)))
        assert credit.loc[pd.Timestamp("2026-11-20")] == pytest.approx(3.76)

    def test_not_retried_within_the_hour(self, tmp_path, refresh_24h):
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        store.get_macro("VIXCLS", data_engine=_engine(_week(None, None)))
        _age_fetch(db, 0.5)

        later = _engine(_week(35.89, 3.76))
        vix = store.get_macro("VIXCLS", data_engine=later)

        later.fetch_macro_history.assert_not_called()
        assert vix.index[-1] == pd.Timestamp("2026-11-19")

    def test_still_unposted_keeps_retrying_hourly(self, tmp_path, refresh_24h):
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        store.get_macro("VIXCLS", data_engine=_engine(_week(None, None)))
        _age_fetch(db, 1.5)
        second = _engine(_week(None, None))
        store.get_macro("VIXCLS", data_engine=second)
        second.fetch_macro_history.assert_called_once()

        # The retry restamped fetched_at, so the next call inside the hour is quiet.
        third = _engine(_week(None, None))
        store.get_macro("VIXCLS", data_engine=third)
        third.fetch_macro_history.assert_not_called()

    def test_complete_cache_respects_the_refresh_window(self, tmp_path, refresh_24h):
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        store.get_macro("VIXCLS", data_engine=_engine(_week(35.89, 3.76)))
        _age_fetch(db, 6.0)

        later = _engine(_week(35.89, 3.76))
        store.get_macro("VIXCLS", data_engine=later)

        later.fetch_macro_history.assert_not_called()

    def test_series_already_posted_is_not_retried(self, tmp_path, refresh_24h):
        """T10Y2Y has Friday's value even when VIX doesn't: no retry for T10Y2Y."""
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        store.get_macro("T10Y2Y", data_engine=_engine(_week(None, None)))
        _age_fetch(db, 3.0)

        later = _engine(_week(35.89, 3.76))
        store.get_macro("T10Y2Y", data_engine=later)

        later.fetch_macro_history.assert_not_called()

    def test_monthly_series_trailing_nulls_never_retry(self, tmp_path, refresh_24h):
        """UNRATE has one real value a month; its trailing NULL rows are normal."""
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        dates = pd.bdate_range("2026-10-01", "2026-11-20")
        df = pd.DataFrame(
            {"VIXCLS": 20.0, "UNRATE": float("nan")}, index=dates,
        )
        df.loc[pd.Timestamp("2026-10-01"), "UNRATE"] = 4.4
        store.get_macro("UNRATE", data_engine=_engine(df))
        _age_fetch(db, 5.0)

        later = _engine(df)
        unrate = store.get_macro("UNRATE", data_engine=later)

        later.fetch_macro_history.assert_not_called()
        assert len(unrate) == 1

    def test_long_gap_daily_series_does_not_retry(self, tmp_path, refresh_24h):
        """A daily series that stopped publishing over a week ago is not 'pending'."""
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        dates = pd.bdate_range("2026-11-02", "2026-11-20")
        df = pd.DataFrame({"VIXCLS": 20.0, "T10Y2Y": 0.3}, index=dates)
        df.loc[pd.Timestamp("2026-11-10"):, "VIXCLS"] = float("nan")
        store.get_macro("VIXCLS", data_engine=_engine(df))
        _age_fetch(db, 5.0)

        later = _engine(df)
        store.get_macro("VIXCLS", data_engine=later)
        later.fetch_macro_history.assert_not_called()

    def test_weekend_plus_holiday_gap_still_counts_as_pending(self, tmp_path, refresh_24h):
        """Last real value Thursday, NULL row the following Monday (Friday off): 4 days."""
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        dates = pd.DatetimeIndex(["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-30"])
        df = pd.DataFrame(
            {"VIXCLS": [20.0, 21.0, 22.0, float("nan")], "T10Y2Y": [0.3, 0.3, 0.3, 0.31]},
            index=dates,
        )
        store.get_macro("VIXCLS", data_engine=_engine(df))
        _age_fetch(db, 2.0)

        later = _engine(df)
        store.get_macro("VIXCLS", data_engine=later)
        later.fetch_macro_history.assert_called_once()

    def test_all_null_series_does_not_retry(self, tmp_path, refresh_24h):
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        df = _week(35.89, 3.76)
        df["NARROW"] = float("nan")
        store.get_macro("VIXCLS", data_engine=_engine(df))
        _age_fetch(db, 3.0)

        assert store._macro_pending_observation_date("NARROW") is None
        assert store._macro_pending_observation_date("MISSING") is None

    def test_helper_read_error_falls_back_to_normal_window(self, tmp_path, refresh_24h):
        """CONSTRAINT #6: a failing hint read never blocks get_macro."""
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        store.get_macro("VIXCLS", data_engine=_engine(_week(None, None)))
        _age_fetch(db, 2.0)

        original = store._get_conn
        calls = {"n": 0}

        def _flaky():
            calls["n"] += 1
            conn = original()
            return _FailingPendingQuery(conn)

        store._get_conn = _flaky
        later = _engine(_week(35.89, 3.76))
        vix = store.get_macro("VIXCLS", data_engine=later)

        assert calls["n"] >= 1
        later.fetch_macro_history.assert_not_called()
        assert vix.index[-1] == pd.Timestamp("2026-11-19")

    def test_pending_date_reported(self, tmp_path, refresh_24h):
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        store.get_macro("VIXCLS", data_engine=_engine(_week(None, None)))
        assert store._macro_pending_observation_date("VIXCLS") == "2026-11-20"
        assert store._macro_pending_observation_date("BAMLH0A0HYM2") == "2026-11-20"
        assert store._macro_pending_observation_date("T10Y2Y") is None


class _FailingPendingQuery:
    """Wraps a sqlite3 connection; only the pending-observation query fails."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args, **kwargs):
        if "CASE WHEN value IS NOT NULL" in sql:
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)
