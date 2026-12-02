"""
tests/test_bar_store_scale_check_backfill.py -- the bar store's one-time deep
scale check (``data/historical_store.py``, ``price_bars_scale_check``).

The adjustment-drift check compares a top-up with the stored rows only over
the top-up's few-day window. A history spliced BEFORE that check existed (a
split re-adjusted the vendor's prices and the old code appended new-scale rows
onto old-scale ones) has its splice deep in history, where that window never
looks. So the first write-mode top-up of a symbol not yet recorded at
``_SCALE_CHECK_VERSION`` fetches its WHOLE stored span in that one call, runs
the same drift comparison over all of it, and on a breach replaces the
symbol's rows with the frame it already fetched. The check is recorded once
it succeeds (and by a cold start, which stores one scale).

Fully offline: the pinned clock seam, temp SQLite DB and consistent fake
vendor of ``tests/test_historical_store_integrity_fixes.py``; the vendor here
serves NYSE sessions (as FMP/yfinance do) rather than plain weekdays, so a
request sized from the store's NYSE session span covers exactly that span.
"""

from __future__ import annotations

import logging
import sqlite3

import pandas as pd
import pytest

import data.historical_store as hs
from data.historical_store import STALE_BARS_ATTR, HistoricalStore
from tests.test_historical_store_integrity_fixes import (
    _WIDE,
    _backfill_bars,
    _db_rows,
    _new_store,
    _pin,
    _seed,
    _Vendor,
    _worst_abs_return,
)


class _SessionVendor(_Vendor):
    """``_Vendor`` whose ``lookback_days`` BARS are the last NYSE sessions
    ending at ``end`` (holidays skipped), like the real providers."""

    def get_intraday_bars(self, symbol, lookback_days=252, interval="1d"):
        n = int(lookback_days)
        self.calls.append(n)
        if self.fail_when is not None and self.fail_when(n):
            raise RuntimeError("vendor outage")
        if self.empty_when is not None and self.empty_when(n):
            return pd.DataFrame()
        idx = hs._nyse_sessions(self.end - pd.Timedelta(days=int(n * 1.6) + 10), self.end)[-n:]
        close = [self.close_on(d) for d in idx]
        return pd.DataFrame(
            {"Open": close, "High": close, "Low": close, "Close": close,
             "Volume": [1_000_000] * len(idx)},
            index=idx,
        )


def _check_rows(db: str) -> dict:
    with sqlite3.connect(db) as conn:
        return {
            s: (v, c)
            for s, v, c in conn.execute(
                "SELECT symbol, version, checked_at FROM price_bars_scale_check"
            ).fetchall()
        }


def _forget_check(db: str, symbol: str) -> None:
    """Make *symbol*'s stored history look like one stored before the check
    existed (no ``price_bars_scale_check`` row)."""
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM price_bars_scale_check WHERE symbol = ?", (symbol,))


def _seed_spliced(store, db, monkeypatch, symbol: str, *, depth: int, ratio: float = 4.0):
    """Seed *symbol* (Fri 2026-11-13, after the close) with every row older
    than *depth* sessions at *ratio* x the vendor's CURRENT scale -- a 4:1
    split spliced in by the pre-fix store -- and no scale-check row. Returns
    the vendor (now serving one consistent current scale) and the splice date.
    """
    vendor = _SessionVendor(end="2026-11-13")
    splice = hs._nyse_sessions("2023-01-01", "2026-11-13")[-depth]
    vendor.factor = lambda d: ratio if pd.Timestamp(d) < splice else 1.0
    _seed(store, vendor, monkeypatch, symbol, "2026-11-13", 17, 30)
    _forget_check(db, symbol)
    vendor.factor = lambda d: 1.0  # the vendor's history: one scale throughout
    vendor.calls.clear()
    return vendor, splice


class _ReplaceSpy:
    def __init__(self, store, monkeypatch):
        self.calls = 0
        real = store._replace_all_bars

        def spy(*a, **k):
            self.calls += 1
            return real(*a, **k)

        monkeypatch.setattr(store, "_replace_all_bars", spy)


class TestOldSpliceIsRepaired:
    def test_splice_200_rows_deep_is_repaired_on_the_first_topup(self, tmp_path, monkeypatch, caplog):
        db, store = _new_store(tmp_path)
        vendor, splice = _seed_spliced(store, db, monkeypatch, "OLDS", depth=200)
        before = _db_rows(db, "OLDS").set_index("date")["close"]
        assert before[before.index < splice.strftime("%Y-%m-%d")].min() > 1000  # 4x scale
        assert "OLDS" not in _check_rows(db)

        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            result = store.get_bars("OLDS", lookback_days=_WIDE, provider=vendor)

        # Exactly one provider call, sized for the whole stored span.
        assert len(vendor.calls) == 1
        assert vendor.calls[0] >= _backfill_bars()
        assert "deep scale check found a pre-existing splice" in caplog.text

        stored = _db_rows(db, "OLDS")
        for d, c in zip(stored["date"], stored["close"]):
            assert c == pytest.approx(vendor.close_on(d)), d
        # No history lost: the stored span starts no later than it did (the
        # margin bars may reach a few sessions further back).
        assert stored["date"].iloc[0] <= before.index[0]
        assert stored["date"].iloc[-1] == "2026-11-18"
        assert _worst_abs_return(result) < 0.01
        assert STALE_BARS_ATTR not in result.attrs
        assert _check_rows(db)["OLDS"][0] == hs._SCALE_CHECK_VERSION

    def test_splice_older_than_one_backfill_is_found_without_dropping_history(
        self, tmp_path, monkeypatch
    ):
        """A history longer than one BARS_BACKFILL_DAYS fetch (it accumulated
        top-ups) with the splice beyond that window: the deep fetch covers the
        whole stored span, so the splice is seen and nothing older is lost."""
        db, store = _new_store(tmp_path)
        n_hist = _backfill_bars() + 250
        vendor = _SessionVendor(end="2026-11-13")
        splice = hs._nyse_sessions("2020-01-01", "2026-11-13")[-(_backfill_bars() + 100)]
        vendor.factor = lambda d: 4.0 if pd.Timestamp(d) < splice else 1.0
        _pin(monkeypatch, "2026-11-13", 17, 30)
        store._upsert_bars("LONG", vendor.get_intraday_bars("LONG", n_hist), source="yfinance")
        first_before = _db_rows(db, "LONG")["date"].iloc[0]
        vendor.factor = lambda d: 1.0
        vendor.calls.clear()

        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("LONG", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 1
        assert vendor.calls[0] >= n_hist
        stored = _db_rows(db, "LONG")
        assert stored["date"].iloc[0] <= first_before  # nothing older dropped
        assert len(stored) >= n_hist + 3  # + Mon/Tue/Wed
        for d, c in zip(stored["date"], stored["close"]):
            assert c == pytest.approx(vendor.close_on(d)), d
        assert "LONG" in _check_rows(db)


class TestCleanHistory:
    def test_clean_history_is_checked_once_then_short_window(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "CLEN", "2026-11-13", 17, 30)
        _forget_check(db, "CLEN")
        vendor.calls.clear()
        spy = _ReplaceSpy(store, monkeypatch)

        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("CLEN", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 1 and vendor.calls[0] >= _backfill_bars()
        assert spy.calls == 0  # upsert, not replace
        assert result.index[-1] == pd.Timestamp("2026-11-18")
        assert "CLEN" in _check_rows(db)

        # The next top-up is the normal short window.
        vendor.end = pd.Timestamp("2026-11-20")
        _pin(monkeypatch, "2026-11-20", 17, 30)
        result = store.get_bars("CLEN", lookback_days=_WIDE, provider=vendor)
        assert vendor.calls[1] == max((pd.Timestamp("2026-11-20") - pd.Timestamp("2026-11-18")).days + 5, 7)
        assert len(vendor.calls) == 2
        assert result.index[-1] == pd.Timestamp("2026-11-20")

    def test_partial_bar_refresh_also_runs_the_deep_check(self, tmp_path, monkeypatch):
        """No session elapsed but the last bar was stored in progress: the
        refresh fetch is the one that carries the deep check."""
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-18")
        _seed(store, vendor, monkeypatch, "PRTL", "2026-11-18", 11, 0)
        _forget_check(db, "PRTL")
        vendor.calls.clear()

        # #1613 refetches an in-progress bar at most every
        # BARS_INTRADAY_REFRESH_MINUTES (180); 0 restores "refresh on every call"
        # so this test keeps pinning that the refresh carries the deep check.
        from settings import settings

        monkeypatch.setattr(settings, "BARS_INTRADAY_REFRESH_MINUTES", 0.0)
        _pin(monkeypatch, "2026-11-18", 13, 0)
        store.get_bars("PRTL", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 1
        assert vendor.calls[0] >= _backfill_bars()  # not _PARTIAL_BAR_REFRESH_BARS
        assert "PRTL" in _check_rows(db)

    def test_up_to_date_symbol_makes_no_call_for_the_check(self, tmp_path, monkeypatch):
        """No fetch due -> no deep fetch either (the check rides on a fetch
        that happens anyway)."""
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-18")
        _seed(store, vendor, monkeypatch, "IDLE", "2026-11-18", 17, 30)
        _forget_check(db, "IDLE")
        vendor.calls.clear()

        _pin(monkeypatch, "2026-11-18", 19, 0)
        store.get_bars("IDLE", lookback_days=_WIDE, provider=vendor)
        assert vendor.calls == []
        assert "IDLE" not in _check_rows(db)


class TestFailuresKeepRowsAndStayUnchecked:
    def test_failed_deep_fetch_keeps_rows_and_retries_next_time(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor, _ = _seed_spliced(store, db, monkeypatch, "FAIL", depth=200)
        before = _db_rows(db, "FAIL")

        vendor.end = pd.Timestamp("2026-11-18")
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("FAIL", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 1 and vendor.calls[0] >= _backfill_bars()
        pd.testing.assert_frame_equal(_db_rows(db, "FAIL"), before)
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-13"
        assert "FAIL" not in _check_rows(db)

        # Vendor back: the deep check runs (and repairs) on the next call.
        vendor.fail_when = None
        store.get_bars("FAIL", lookback_days=_WIDE, provider=vendor)
        assert vendor.calls[1] >= _backfill_bars()
        assert _db_rows(db, "FAIL")["close"].max() < 1000
        assert "FAIL" in _check_rows(db)

    def test_empty_deep_fetch_keeps_rows_and_stays_unchecked(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor, _ = _seed_spliced(store, db, monkeypatch, "EMPT", depth=200)
        before = _db_rows(db, "EMPT")

        vendor.end = pd.Timestamp("2026-11-18")
        vendor.empty_when = lambda n: True
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("EMPT", lookback_days=_WIDE, provider=vendor)

        pd.testing.assert_frame_equal(_db_rows(db, "EMPT"), before)
        assert "EMPT" not in _check_rows(db)

    def test_failed_replace_write_keeps_rows_stale_and_unchecked(self, tmp_path, monkeypatch, caplog):
        db, store = _new_store(tmp_path)
        vendor, _ = _seed_spliced(store, db, monkeypatch, "WRTF", depth=200)
        before = _db_rows(db, "WRTF")

        vendor.end = pd.Timestamp("2026-11-18")
        # An unbindable source label makes executemany raise AFTER the DELETE.
        vendor.source_name = object()
        _pin(monkeypatch, "2026-11-18", 17, 30)
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            result = store.get_bars("WRTF", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 1  # no second fetch
        pd.testing.assert_frame_equal(_db_rows(db, "WRTF"), before)  # delete rolled back
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-13"
        assert result.index[-1] == pd.Timestamp("2026-11-13")
        assert "repair write" in caplog.text
        assert "WRTF" not in _check_rows(db)


class TestReadonlyNeverDeepChecks:
    def test_readonly_store_never_deep_fetches_or_writes_the_check(self, tmp_path, monkeypatch):
        db, writer = _new_store(tmp_path)
        vendor, _ = _seed_spliced(writer, db, monkeypatch, "RDON", depth=200)
        before = _db_rows(db, "RDON")

        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        reader = HistoricalStore(db_path=db, readonly=True)
        reader.get_bars("RDON", lookback_days=400, provider=vendor)

        # FMP PR 4: the readonly store asks only the top-up window (the
        # splice is deep in history, outside it), never the deep-check span.
        assert vendor.calls == [max((pd.Timestamp("2026-11-18") - pd.Timestamp("2026-11-13")).days + 5, 7)]
        pd.testing.assert_frame_equal(_db_rows(db, "RDON"), before)
        assert "RDON" not in _check_rows(db)


class TestCheckVersionAndBookkeeping:
    def test_cold_start_records_the_check(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "COLD", "2026-11-13", 17, 30)
        version, checked_at = _check_rows(db)["COLD"]
        assert version == hs._SCALE_CHECK_VERSION
        assert checked_at.startswith("2026-11-13T22:30")  # 17:30 ET as UTC

        # Checked: the next top-up is the short window.
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("COLD", lookback_days=_WIDE, provider=vendor)
        assert vendor.calls[1] < 30

    def test_cold_start_with_failed_fetch_records_nothing(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-13")
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, "2026-11-13", 17, 30)
        store.get_bars("NONE", lookback_days=_WIDE, provider=vendor)
        assert "NONE" not in _check_rows(db)

    def test_bumping_the_version_retriggers_the_check(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "BUMP", "2026-11-13", 17, 30)
        assert _check_rows(db)["BUMP"][0] == 1

        monkeypatch.setattr(hs, "_SCALE_CHECK_VERSION", 2)
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("BUMP", lookback_days=_WIDE, provider=vendor)

        assert vendor.calls[1] >= _backfill_bars()
        assert _check_rows(db)["BUMP"][0] == 2

    def test_successful_short_window_rebackfill_records_the_check(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "RBCK", "2026-11-13", 17, 30)
        first_checked_at = _check_rows(db)["RBCK"][1]

        vendor.factor = lambda d: 0.25  # a NEW split: the short window sees it
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("RBCK", lookback_days=_WIDE, provider=vendor)

        # Short top-up, then a re-backfill sized to the whole stored span (never
        # less than one BARS_BACKFILL_DAYS fetch).
        assert vendor.calls[1] < 30 and vendor.calls[2] >= _backfill_bars()
        assert _check_rows(db)["RBCK"][1] != first_checked_at

    def test_lookup_error_skips_the_deep_check_without_crashing(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "DBER", "2026-11-13", 17, 30)
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TABLE price_bars_scale_check")

        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("DBER", lookback_days=_WIDE, provider=vendor)

        assert vendor.calls[1:] == [max((pd.Timestamp("2026-11-18") - pd.Timestamp("2026-11-13")).days + 5, 7)]
        assert result.index[-1] == pd.Timestamp("2026-11-18")
        assert STALE_BARS_ATTR not in result.attrs

    def test_record_failure_is_swallowed(self, tmp_path, monkeypatch, caplog):
        db, store = _new_store(tmp_path)
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TABLE price_bars_scale_check")
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            store._record_scale_check("XXXX")  # must not raise
        assert "could not record the scale check" in caplog.text

    def test_table_is_created_on_init(self, tmp_path):
        db, _ = _new_store(tmp_path)
        with sqlite3.connect(db) as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(price_bars_scale_check)")]
        assert cols == ["symbol", "version", "checked_at"]


class TestDriftRebackfillKeepsLongHistory:
    """A CHECKED symbol whose vendor re-adjusts (a new split) is re-backfilled
    by the short-window drift path, which replaces ALL its rows. The
    re-backfill is sized to the whole stored span (``_scale_check_bars``), not
    one ``BARS_BACKFILL_DAYS`` fetch, so a history longer than that window is
    not cut back to it."""

    def test_new_split_on_a_long_checked_history_keeps_the_older_rows(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        n_hist = _backfill_bars() + 250
        vendor = _SessionVendor(end="2026-11-13")
        _pin(monkeypatch, "2026-11-13", 17, 30)
        store._upsert_bars("SPLT", vendor.get_intraday_bars("SPLT", n_hist), source="yfinance")
        store._record_scale_check("SPLT")
        first_before = _db_rows(db, "SPLT")["date"].iloc[0]
        vendor.calls.clear()

        # A 2:1 split on 2026-11-16: the vendor halves every earlier price.
        vendor.factor = lambda d: 0.5 if pd.Timestamp(d) < pd.Timestamp("2026-11-16") else 1.0
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("SPLT", lookback_days=_WIDE, provider=vendor)

        # Short top-up first (checked symbol), then one re-backfill sized to the
        # whole stored span.
        assert len(vendor.calls) == 2
        assert vendor.calls[0] < _backfill_bars()
        assert vendor.calls[1] >= n_hist
        stored = _db_rows(db, "SPLT")
        assert stored["date"].iloc[0] <= first_before
        for d, c in zip(stored["date"], stored["close"]):
            assert c == pytest.approx(vendor.close_on(d)), d
