"""Incremental FRED macro-history top-up (2026-12-01).

``HistoricalStore.get_macro`` used to re-download every FRED series' ENTIRE
history (UNRATE from 1948, T10Y2Y from 1976, nine series) on each
``MACRO_REFRESH_HOURS`` refresh and each hourly pending-observation retry. Once
the table holds every series, the top-up now asks FRED only for the tail it
lacks plus a revision overlap (``observation_start``), through the real
``DataEngine.fetch_macro_history`` and the real SQLite store, with a fake FRED
that honours ``observation_start`` and counts what it served.

Pins: the incremental request parameters; revised overlap values replace the
stored ones; no gap between the stored tail and the new data; a stored real
value outside the fetched window is never overwritten with NULL; a full pull
for an empty/missing series, for a stale oldest row and for an engine without
the parameter; the readonly guard and the optional series still behave.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import pandas as pd
import pytest

import data_engine
import settings as settings_module
from data.historical_store import (
    _MACRO_FULL_REFRESH_DAYS,
    _MACRO_REVISION_OVERLAP_DAYS,
    HistoricalStore,
)
from data_engine import FRED_MACRO_HISTORY_SERIES, DataEngine

MONTHLY = {"UNRATE", "FEDFUNDS", "SAHMREALTIME"}
TODAY = pd.Timestamp(datetime.now(timezone.utc).date())


class _CountingFred:
    """fredapi stand-in that serves ``truth`` and honours ``observation_start``,
    recording every call so a test can see what was (not) downloaded."""

    def __init__(self, truth: Dict[str, pd.Series], raise_on=frozenset()):
        self.truth = truth
        self.raise_on = raise_on
        self.calls: List[tuple] = []

    def get_series(self, series_id, observation_start=None, **kwargs):
        self.calls.append((series_id, observation_start))
        if series_id in self.raise_on:
            raise RuntimeError(f"FRED unavailable for {series_id}")
        s = self.truth[series_id].sort_index()
        if observation_start is not None:
            s = s[s.index >= pd.Timestamp(observation_start)]
        return s.copy()


def _daily(n_days: int, base: float, end=None) -> pd.Series:
    end = end or TODAY
    idx = pd.bdate_range(end=end, periods=n_days)
    return pd.Series([base + 0.01 * i for i in range(n_days)], index=idx, dtype=float)


def _monthly(n_months: int, base: float, end=None) -> pd.Series:
    end = end or (TODAY.replace(day=1) - pd.DateOffset(months=1))
    idx = pd.date_range(end=end, periods=n_months, freq="MS")
    return pd.Series([base + 0.1 * i for i in range(n_months)], index=idx, dtype=float)


def _truth(with_sahm: bool = True) -> Dict[str, pd.Series]:
    t = {sid: _daily(600, 1.0 + i) for i, sid in enumerate(
        ("VIXCLS", "T10Y2Y", "BAMLH0A0HYM2", "BAA10Y", "T10YIE", "BAMLC0A0CM"))}
    t["UNRATE"] = _monthly(120, 4.0)
    t["FEDFUNDS"] = _monthly(120, 3.0)
    if with_sahm:
        t["SAHMREALTIME"] = _monthly(120, 0.1)
    return t


@pytest.fixture(autouse=True)
def _refresh_window(monkeypatch):
    monkeypatch.setattr(settings_module.settings, "MACRO_REFRESH_HOURS", 24)


def _engine(monkeypatch, fred: _CountingFred) -> DataEngine:
    monkeypatch.setattr(data_engine, "Fred", lambda api_key: fred)
    return DataEngine(fred_api_key="fake-test-key")


def _age_all_fetches(db: str, hours: float) -> None:
    ts = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE macro_history SET fetched_at=?", (ts,))
        conn.commit()


def _stored(db: str, series_id: str) -> Dict[str, Optional[float]]:
    with closing(sqlite3.connect(db)) as conn, conn:
        rows = conn.execute(
            "SELECT date, value FROM macro_history WHERE series_id=?", (series_id,)
        ).fetchall()
    return {d: v for d, v in rows}


def _seed(monkeypatch, tmp_path, truth=None):
    """A store holding the full history from one real (full) top-up."""
    db = str(tmp_path / "macro.db")
    store = HistoricalStore(db_path=db)
    fred = _CountingFred(truth if truth is not None else _truth())
    de = _engine(monkeypatch, fred)
    store.get_macro("VIXCLS", data_engine=de)
    assert all(start is None for _sid, start in fred.calls), "first fill must be a full pull"
    fred.calls.clear()
    return db, store, fred, de


class TestIncrementalRequest:
    def test_first_fill_is_a_full_pull_then_a_refresh_asks_only_for_the_tail(self, monkeypatch, tmp_path):
        db, store, fred, de = _seed(monkeypatch, tmp_path)
        _age_all_fetches(db, 30.0)  # past MACRO_REFRESH_HOURS
        store.get_macro("VIXCLS", data_engine=de)

        assert {sid for sid, _ in fred.calls} == set(FRED_MACRO_HISTORY_SERIES)
        starts = {start for _sid, start in fred.calls}
        assert len(starts) == 1 and None not in starts  # one common, explicit start
        # Newest MONTHLY real date minus the overlap: the stalest live series.
        stalest = min(s.index.max() for s in fred.truth.values())
        expected = (stalest - pd.Timedelta(days=_MACRO_REVISION_OVERLAP_DAYS)).strftime("%Y-%m-%d")
        assert starts == {expected}

    def test_fresh_cache_makes_no_request_at_all(self, monkeypatch, tmp_path):
        db, store, fred, de = _seed(monkeypatch, tmp_path)
        store.get_macro("VIXCLS", data_engine=de)
        assert fred.calls == []

    def test_incremental_pull_serves_far_fewer_rows_than_the_full_history(self, monkeypatch, tmp_path):
        db, store, fred, de = _seed(monkeypatch, tmp_path)
        full_rows = sum(len(s) for s in fred.truth.values())
        served = []
        real = fred.get_series

        def _spy(series_id, observation_start=None, **kw):
            out = real(series_id, observation_start=observation_start, **kw)
            served.append(len(out))
            return out

        fred.get_series = _spy
        _age_all_fetches(db, 30.0)
        store.get_macro("VIXCLS", data_engine=de)
        assert sum(served) < full_rows / 3


class TestMerge:
    def test_revised_overlap_value_replaces_the_stored_one_and_new_days_are_appended(self, monkeypatch, tmp_path):
        truth = _truth()
        db, store, fred, de = _seed(monkeypatch, tmp_path, truth)
        vix = truth["VIXCLS"]
        revised_day = vix.index[-3]
        old_value = float(vix.iloc[-3])
        # FRED revises a recent value and publishes two more business days.
        truth["VIXCLS"] = vix.copy()
        truth["VIXCLS"].loc[revised_day] = old_value + 7.0
        extra = pd.bdate_range(start=vix.index[-1] + pd.Timedelta(days=1), periods=2)
        truth["VIXCLS"] = pd.concat([truth["VIXCLS"], pd.Series([42.0, 43.0], index=extra)])

        _age_all_fetches(db, 30.0)
        out = store.get_macro("VIXCLS", data_engine=de)

        assert out.loc[revised_day] == pytest.approx(old_value + 7.0)
        assert out.loc[extra[0]] == pytest.approx(42.0)
        assert out.loc[extra[1]] == pytest.approx(43.0)
        # No gap: every business day of the original history is still there.
        assert set(vix.index) <= set(out.index)

    def test_no_gap_between_the_stored_tail_and_the_new_data(self, monkeypatch, tmp_path):
        truth = _truth()
        db, store, fred, de = _seed(monkeypatch, tmp_path, truth)
        last = truth["T10Y2Y"].index[-1]
        gap_days = pd.bdate_range(start=last + pd.Timedelta(days=1), periods=15)
        truth["T10Y2Y"] = pd.concat([truth["T10Y2Y"], pd.Series(range(15), index=gap_days, dtype=float)])
        _age_all_fetches(db, 30.0)
        out = store.get_macro("T10Y2Y", data_engine=de)
        expected = truth["T10Y2Y"]
        assert list(out.index) == list(expected.index)
        assert out.to_numpy() == pytest.approx(expected.to_numpy())

    def test_values_outside_the_fetched_window_are_never_nulled(self, monkeypatch, tmp_path):
        truth = _truth()
        db, store, fred, de = _seed(monkeypatch, tmp_path, truth)
        before = {sid: _stored(db, sid) for sid in FRED_MACRO_HISTORY_SERIES}
        _age_all_fetches(db, 30.0)
        store.get_macro("VIXCLS", data_engine=de)
        start = pd.Timestamp(fred.calls[0][1])
        for sid in FRED_MACRO_HISTORY_SERIES:
            after = _stored(db, sid)
            for d, v in before[sid].items():
                if pd.Timestamp(d) < start and v is not None:
                    assert after[d] == v, (sid, d)
            # No stored real value anywhere turned into NULL.
            real_before = {d for d, v in before[sid].items() if v is not None}
            real_after = {d for d, v in after.items() if v is not None}
            assert real_before <= real_after, sid

    def test_incremental_read_equals_a_full_pull_read(self, monkeypatch, tmp_path):
        truth = _truth()
        db, store, fred, de = _seed(monkeypatch, tmp_path, truth)
        _age_all_fetches(db, 30.0)
        incremental = {s: store.get_macro(s, data_engine=de) for s in FRED_MACRO_HISTORY_SERIES}

        db2 = str(tmp_path / "full.db")
        full_store = HistoricalStore(db_path=db2)
        full = {s: full_store.get_macro(s, data_engine=_engine(monkeypatch, _CountingFred(truth)))
                for s in FRED_MACRO_HISTORY_SERIES}
        for s in FRED_MACRO_HISTORY_SERIES:
            pd.testing.assert_series_equal(incremental[s], full[s], check_freq=False)


class TestFullPullFallbacks:
    def test_series_with_no_rows_forces_a_full_pull(self, monkeypatch, tmp_path):
        db, store, fred, de = _seed(monkeypatch, tmp_path)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DELETE FROM macro_history WHERE series_id='BAA10Y'")
            conn.commit()
        _age_all_fetches(db, 30.0)
        store.get_macro("VIXCLS", data_engine=de)
        assert all(start is None for _sid, start in fred.calls)
        assert any(v is not None for v in _stored(db, "BAA10Y").values())

    def test_oldest_row_past_the_full_refresh_window_forces_a_full_pull(self, monkeypatch, tmp_path):
        db, store, fred, de = _seed(monkeypatch, tmp_path)
        old = (datetime.now(timezone.utc) - timedelta(days=_MACRO_FULL_REFRESH_DAYS + 1)).isoformat()
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE macro_history SET fetched_at=? WHERE series_id='UNRATE' AND date=(SELECT MIN(date) FROM macro_history WHERE series_id='UNRATE')", (old,))
            conn.commit()
        recent = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE macro_history SET fetched_at=? WHERE fetched_at > ?", (recent, old))
            conn.commit()
        store.get_macro("VIXCLS", data_engine=de)
        assert fred.calls and all(start is None for _sid, start in fred.calls)
        # The full pull restamped every row, so the next refresh is incremental again.
        _age_all_fetches(db, 30.0)
        fred.calls.clear()
        store.get_macro("VIXCLS", data_engine=de)
        assert fred.calls and all(start is not None for _sid, start in fred.calls)

    def test_missing_optional_series_does_not_force_full_pulls(self, monkeypatch, tmp_path):
        truth = _truth(with_sahm=False)
        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        fred = _CountingFred(truth, raise_on=frozenset({"SAHMREALTIME"}))
        de = _engine(monkeypatch, fred)
        store.get_macro("VIXCLS", data_engine=de)
        assert _stored(db, "SAHMREALTIME") == {}
        fred.calls.clear()
        _age_all_fetches(db, 30.0)
        store.get_macro("VIXCLS", data_engine=de)
        assert {sid for sid, start in fred.calls if start is not None} >= {"VIXCLS", "UNRATE"}
        assert all(start is not None for _sid, start in fred.calls)

    def test_discontinued_series_does_not_widen_the_window(self, monkeypatch, tmp_path):
        truth = _truth()
        truth["BAA10Y"] = _daily(300, 2.0, end=TODAY - pd.Timedelta(days=900))
        db, store, fred, de = _seed(monkeypatch, tmp_path, truth)
        _age_all_fetches(db, 30.0)
        store.get_macro("VIXCLS", data_engine=de)
        start = pd.Timestamp(fred.calls[0][1])
        assert (TODAY - start).days < 400 + _MACRO_REVISION_OVERLAP_DAYS + 40

    def test_engine_without_the_parameter_gets_a_plain_call_and_its_frame_is_stored(self, tmp_path):
        class _OldEngine:
            def __init__(self):
                self.calls = 0

            def fetch_macro_history(self):
                self.calls += 1
                return pd.DataFrame({"VIXCLS": [1.0, 2.0]},
                                    index=pd.to_datetime(["2026-11-02", "2026-11-03"]))

        db = str(tmp_path / "macro.db")
        store = HistoricalStore(db_path=db)
        eng = _OldEngine()
        store.get_macro("VIXCLS", data_engine=eng)
        _age_all_fetches(db, 30.0)
        store.get_macro("VIXCLS", data_engine=eng)
        assert eng.calls == 2


class TestGuardsUnchanged:
    def test_readonly_store_never_reaches_fred(self, monkeypatch, tmp_path):
        db, store, fred, de = _seed(monkeypatch, tmp_path)
        _age_all_fetches(db, 30.0)
        ro = HistoricalStore(db_path=db, readonly=True)
        ro.get_macro("VIXCLS", data_engine=de)
        assert fred.calls == []

    def test_a_failing_optional_series_is_left_out_but_the_rest_is_stored(self, monkeypatch, tmp_path):
        db, store, fred, de = _seed(monkeypatch, tmp_path)
        before = _stored(db, "SAHMREALTIME")
        fred.raise_on = frozenset({"SAHMREALTIME"})
        truth = fred.truth
        extra = pd.bdate_range(start=truth["VIXCLS"].index[-1] + pd.Timedelta(days=1), periods=1)
        truth["VIXCLS"] = pd.concat([truth["VIXCLS"], pd.Series([99.0], index=extra)])
        _age_all_fetches(db, 30.0)
        out = store.get_macro("VIXCLS", data_engine=de)
        assert out.loc[extra[0]] == pytest.approx(99.0)
        assert _stored(db, "SAHMREALTIME") == before

    def test_data_engine_passes_observation_start_only_when_asked(self, monkeypatch):
        fred = _CountingFred(_truth())
        de = _engine(monkeypatch, fred)
        de.fetch_macro_history()
        assert all(start is None for _sid, start in fred.calls)
        fred.calls.clear()
        de.fetch_macro_history(observation_start="2026-01-01")
        assert {start for _sid, start in fred.calls} == {"2026-01-01"}
        assert len(fred.calls) == len(FRED_MACRO_HISTORY_SERIES)
