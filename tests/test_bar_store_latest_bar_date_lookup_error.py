"""
tests/test_bar_store_latest_bar_date_lookup_error.py -- a failed "latest stored
bar date" lookup in ``data/historical_store.py`` must not be read as "this
symbol has no rows".

``HistoricalStore.latest_bar_date`` dead-letters any DB error to ``None``, the
same value it returns for a symbol with no stored rows. ``get_bars``'s DB path
used to call it directly, so a transient error (a locked DB, an
``OperationalError``) sent a symbol WITH history down the cold-start branch:
a ``BARS_BACKFILL_DAYS`` fetch upserted over the stored rows with no
adjustment-drift check (a fresh old-scale/new-scale splice when the vendor had
re-adjusted its history) and the one-time deep scale check recorded as done,
so that splice would never be deep-checked.

The DB path now uses a strict lookup: on an error it writes nothing, records
no scale check, logs a WARNING and serves ``get_bars``'s existing DB-error
fallback (an unpersisted live fetch trimmed to the read window).
``latest_bar_date``'s public contract (``None`` on error) is unchanged.

Fully offline: the pinned clock seam, temp SQLite DB and consistent fake
vendors of ``tests/test_historical_store_integrity_fixes.py`` and
``tests/test_bar_store_scale_check_backfill.py``.
"""

from __future__ import annotations

import logging
import sqlite3

import pandas as pd
import pytest

import data.historical_store as hs
from data.historical_store import HistoricalStore
from tests.test_bar_store_scale_check_backfill import (
    _check_rows,
    _forget_check,
    _SessionVendor,
)
from tests.test_historical_store_integrity_fixes import (
    _WIDE,
    _backfill_bars,
    _db_rows,
    _new_store,
    _pin,
    _seed,
    _worst_abs_return,
)

_MAX_DATE_SQL = "SELECT MAX(date) FROM price_bars"


class _FailingMaxDateConn:
    """Proxy over the store's cached sqlite3 connection that raises a
    transient ``OperationalError`` for the next *failures* executions of
    ``latest_bar_date``'s ``SELECT MAX(date)`` query only; every other
    statement (reads, writes, the scale-check table) goes through."""

    def __init__(self, conn: sqlite3.Connection, failures: int) -> None:
        self._conn = conn
        self.remaining = failures
        self.raised = 0

    def execute(self, sql, *args, **kwargs):
        if self.remaining > 0 and str(sql).lstrip().startswith(_MAX_DATE_SQL):
            self.remaining -= 1
            self.raised += 1
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _inject_max_date_failure(store: HistoricalStore, monkeypatch, failures: int = 1):
    real_get_conn = store._get_conn
    holder = {}

    def get_conn():
        conn = real_get_conn()
        proxy = holder.get("proxy")
        if proxy is None or proxy._conn is not conn:
            proxy = _FailingMaxDateConn(conn, failures if proxy is None else proxy.remaining)
            holder["proxy"] = proxy
        return proxy

    monkeypatch.setattr(store, "_get_conn", get_conn)
    store._get_conn()  # build the proxy now so the test can read its counters
    return holder["proxy"]


def _seed_long_history(store, db, monkeypatch, symbol: str, *, checked: bool):
    """Store more history than one cold-start fetch covers (BARS_BACKFILL_DAYS
    + 250 NYSE sessions, ending Fri 2026-11-13 after the close), then let the
    vendor re-adjust EVERY date to a quarter of the price (a 4:1 split).
    Returns the vendor, now serving the new scale, and the stored rows."""
    n_hist = _backfill_bars() + 250
    vendor = _SessionVendor(end="2026-11-13")
    _pin(monkeypatch, "2026-11-13", 17, 30)
    store._upsert_bars(symbol, vendor.get_intraday_bars(symbol, n_hist), source="yfinance")
    if checked:
        store._record_scale_check(symbol)
    else:
        _forget_check(db, symbol)
    vendor.factor = lambda d: 0.25
    vendor.calls.clear()
    vendor.end = pd.Timestamp("2026-11-18")
    _pin(monkeypatch, "2026-11-18", 17, 30)
    return vendor, _db_rows(db, symbol)


class TestTransientLookupErrorNeverWrites:
    def test_lookup_error_does_not_splice_or_record_the_scale_check(
        self, tmp_path, monkeypatch, caplog
    ):
        """The reproduction: stored history + re-adjusted vendor + one failed
        MAX(date) lookup. Before the fix this ran a cold-start backfill over
        the stored rows (newest BARS_BACKFILL_DAYS rows at 0.25x, the older
        250 left at 1x) and recorded the deep scale check."""
        db, store = _new_store(tmp_path)
        vendor, before = _seed_long_history(store, db, monkeypatch, "LOCK", checked=False)
        fault = _inject_max_date_failure(store, monkeypatch)

        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            result = store.get_bars("LOCK", lookback_days=_WIDE, provider=vendor)

        assert fault.raised == 1
        # Nothing written: the stored rows are bit-identical (no splice).
        stored = _db_rows(db, "LOCK")
        pd.testing.assert_frame_equal(stored, before)
        assert stored["close"].min() > 300  # still all on the old scale
        # The deep scale check was NOT recorded as done.
        assert "LOCK" not in _check_rows(db)
        # The caller still gets bars: get_bars' DB-error fallback, one
        # unpersisted live fetch of the read window (no cold-start fetch).
        assert vendor.calls == [hs._bar_count_for_calendar_window(_WIDE)]  # FMP PR 4: a BAR count
        assert not result.empty
        assert result.index[-1] == pd.Timestamp("2026-11-18")
        for d, c in zip(result.index, result["Close"]):
            assert c == pytest.approx(vendor.close_on(d)), d
        assert _worst_abs_return(result) < 0.01  # one scale, no splice
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("LOCK" in r.getMessage() and "falling back to live" in r.getMessage()
                   for r in warnings), caplog.text

    def test_lookup_error_on_an_already_checked_symbol_writes_nothing(
        self, tmp_path, monkeypatch
    ):
        db, store = _new_store(tmp_path)
        vendor, before = _seed_long_history(store, db, monkeypatch, "CHKD", checked=True)
        checked_before = _check_rows(db)["CHKD"]
        _inject_max_date_failure(store, monkeypatch)

        result = store.get_bars("CHKD", lookback_days=_WIDE, provider=vendor)

        pd.testing.assert_frame_equal(_db_rows(db, "CHKD"), before)
        assert _check_rows(db)["CHKD"] == checked_before  # untouched
        assert vendor.calls == [hs._bar_count_for_calendar_window(_WIDE)]  # FMP PR 4: a BAR count
        assert not result.empty

    def test_lookup_error_and_provider_failure_returns_empty_and_writes_nothing(
        self, tmp_path, monkeypatch
    ):
        """DB error + provider error is get_bars' documented total failure:
        an empty frame (CONSTRAINT #4: no fabricated rows), still no write."""
        db, store = _new_store(tmp_path)
        vendor, before = _seed_long_history(store, db, monkeypatch, "DOWN", checked=False)
        vendor.fail_when = lambda n: True
        _inject_max_date_failure(store, monkeypatch)

        result = store.get_bars("DOWN", lookback_days=_WIDE, provider=vendor)

        assert result.empty
        assert list(result.columns) == ["Open", "High", "Low", "Close", "Volume"]
        pd.testing.assert_frame_equal(_db_rows(db, "DOWN"), before)
        assert "DOWN" not in _check_rows(db)

    def test_next_call_after_the_error_clears_runs_the_deep_check(self, tmp_path, monkeypatch):
        """Once the lookup works again the symbol takes the normal path: its
        never-checked history gets the one-time deep scale check, which finds
        the vendor's re-adjustment and replaces the rows on one scale."""
        db, store = _new_store(tmp_path)
        vendor, before = _seed_long_history(store, db, monkeypatch, "NEXT", checked=False)
        fault = _inject_max_date_failure(store, monkeypatch, failures=1)

        store.get_bars("NEXT", lookback_days=_WIDE, provider=vendor)
        assert fault.raised == 1
        pd.testing.assert_frame_equal(_db_rows(db, "NEXT"), before)

        result = store.get_bars("NEXT", lookback_days=_WIDE, provider=vendor)

        assert fault.raised == 1  # the second call's lookup succeeded
        assert len(vendor.calls) == 2
        assert vendor.calls[1] >= len(before)  # deep check: whole stored span
        stored = _db_rows(db, "NEXT")
        assert stored["date"].iloc[0] <= before["date"].iloc[0]  # no history lost
        assert stored["date"].iloc[-1] == "2026-11-18"
        for d, c in zip(stored["date"], stored["close"]):
            assert c == pytest.approx(vendor.close_on(d)), d
        assert _check_rows(db)["NEXT"][0] == hs._SCALE_CHECK_VERSION
        assert _worst_abs_return(result) < 0.01

    def test_next_call_after_the_error_is_a_normal_short_topup(self, tmp_path, monkeypatch):
        """Already-checked symbol, vendor scale unchanged: after the failed
        call, the next one is the ordinary incremental top-up."""
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "TOPP", "2026-11-13", 17, 30)
        assert "TOPP" in _check_rows(db)
        before = _db_rows(db, "TOPP")
        vendor.calls.clear()
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        _inject_max_date_failure(store, monkeypatch, failures=1)

        store.get_bars("TOPP", lookback_days=_WIDE, provider=vendor)
        pd.testing.assert_frame_equal(_db_rows(db, "TOPP"), before)

        result = store.get_bars("TOPP", lookback_days=_WIDE, provider=vendor)
        expected_topup = max((pd.Timestamp("2026-11-18") - pd.Timestamp("2026-11-13")).days + 5, 7)
        assert vendor.calls == [hs._bar_count_for_calendar_window(_WIDE), expected_topup]
        stored = _db_rows(db, "TOPP")
        assert len(stored) == len(before) + 3  # Mon/Tue/Wed
        assert stored["date"].iloc[-1] == "2026-11-18"
        assert result.index[-1] == pd.Timestamp("2026-11-18")


class TestGenuineColdStartUnchanged:
    def test_empty_symbol_still_backfills_and_records_the_check(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _SessionVendor(end="2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)

        result = store.get_bars("NEWS", lookback_days=_WIDE, provider=vendor)

        n = _backfill_bars()
        assert vendor.calls == [n]
        assert len(_db_rows(db, "NEWS")) == n
        assert _check_rows(db)["NEWS"][0] == hs._SCALE_CHECK_VERSION
        assert result.index[-1] == pd.Timestamp("2026-11-18")
        assert len(result) == n

    def test_empty_symbol_beside_a_stored_one_is_still_a_cold_start(self, tmp_path, monkeypatch):
        """"No rows for this symbol" (MAX(date) is NULL) is not an error."""
        db, store = _new_store(tmp_path)
        other = _SessionVendor(end="2026-11-18")
        _seed(store, other, monkeypatch, "HELD", "2026-11-18", 17, 30)
        vendor = _SessionVendor(end="2026-11-18")

        store.get_bars("FRSH", lookback_days=_WIDE, provider=vendor)

        assert vendor.calls == [_backfill_bars()]
        assert "FRSH" in _check_rows(db)


class TestLatestBarDatePublicContract:
    def test_returns_none_for_no_rows(self, tmp_path):
        _, store = _new_store(tmp_path)
        assert store.latest_bar_date("NONE") is None

    def test_returns_the_latest_date(self, tmp_path, monkeypatch):
        _, store = _new_store(tmp_path)
        _seed(store, _SessionVendor(end="2026-11-13"), monkeypatch, "HAVE", "2026-11-13", 17, 30)
        assert store.latest_bar_date("HAVE") == pd.Timestamp("2026-11-13")

    def test_still_returns_none_on_a_db_error(self, tmp_path, monkeypatch):
        """Existing callers keep the never-raises contract."""
        _, store = _new_store(tmp_path)
        _seed(store, _SessionVendor(end="2026-11-13"), monkeypatch, "HAVE", "2026-11-13", 17, 30)
        fault = _inject_max_date_failure(store, monkeypatch)
        assert store.latest_bar_date("HAVE") is None
        assert fault.raised == 1
