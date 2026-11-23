"""
tests/test_historical_store_review_fixes_2026_11_18.py -- second-pass review
fixes for the bar store's stale marker (``data/historical_store.py``).

1. A vendor that answers the due top-up with bars but none for the missing
   COMPLETED session(s) (a lagging EOD feed) leaves the store exactly as far
   behind as a failed fetch does, so the served frame must carry
   ``df.attrs[STALE_BARS_ATTR]`` too. Before the fix only a failed or empty
   response marked it, so a lagging vendor fed old closes to the cycle as if
   they were current (and an all-symbols lag never tripped the
   ``all_bars_stale`` gate).
2. A readonly store whose due top-up fails served an EMPTY frame although it
   held the symbol's history. It now serves the stored rows, marked stale
   under the same rule as a write-mode store.

Fully offline: the deterministic vendor, temp SQLite DB and pinned clock seam
of ``tests/test_historical_store_integrity_fixes.py``.
"""

from __future__ import annotations

import logging

import pandas as pd
import pytest

from data.historical_store import STALE_BARS_ATTR, HistoricalStore
from tests.test_historical_store_integrity_fixes import (
    _WIDE,
    _backfill_bars,
    _db_rows,
    _new_store,
    _pin,
    _seed,
    _Vendor,
)


class TestLaggingVendorIsStale:
    def test_topup_that_brings_no_missing_session_is_marked_stale(self, tmp_path, monkeypatch, caplog):
        """Last bar Tue 11-10 (final). On Wed 11-18 after the cutoff the
        vendor still ends on 11-10: six completed sessions are missing."""
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(store, vendor, monkeypatch, "LAGV", "2026-11-10", 17, 30)

        _pin(monkeypatch, "2026-11-18", 17, 30)  # vendor.end stays 11-10
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            result = store.get_bars("LAGV", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 2  # the top-up was made and answered
        assert result.index[-1] == pd.Timestamp("2026-11-10")
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-10"
        assert any("STALE" in r.getMessage() and "LAGV" in r.getMessage() for r in caplog.records)

    def test_partially_caught_up_vendor_is_stale_at_its_new_last_bar(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(store, vendor, monkeypatch, "HALF", "2026-11-10", 17, 30)

        vendor.end = pd.Timestamp("2026-11-13")  # Fri; Mon-Wed still missing
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("HALF", lookback_days=_WIDE, provider=vendor)

        assert result.index[-1] == pd.Timestamp("2026-11-13")
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-13"

    @pytest.mark.parametrize("hour", [8, 11, 16])
    def test_only_the_in_progress_session_missing_is_not_stale(self, tmp_path, monkeypatch, hour):
        """Same rule as a failed top-up: before Wednesday's bar is final the
        vendor not having it yet is not stale."""
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-17")
        _seed(store, vendor, monkeypatch, "INPR", "2026-11-17", 17, 30)

        _pin(monkeypatch, "2026-11-18", hour, 0)  # vendor still ends Tue
        result = store.get_bars("INPR", lookback_days=_WIDE, provider=vendor)

        # No top-up before Wednesday's 09:30 ET open (review 2026-11-23).
        assert len(vendor.calls) == (1 if hour < 9 else 2)
        assert STALE_BARS_ATTR not in result.attrs

    def test_monday_pre_open_after_a_final_friday_is_not_stale(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "MOND", "2026-11-13", 17, 30)

        _pin(monkeypatch, "2026-11-16", 8, 0)
        result = store.get_bars("MOND", lookback_days=_WIDE, provider=vendor)
        assert STALE_BARS_ATTR not in result.attrs

    def test_current_vendor_is_not_stale(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(store, vendor, monkeypatch, "CURR", "2026-11-10", 17, 30)

        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("CURR", lookback_days=_WIDE, provider=vendor)
        assert result.index[-1] == pd.Timestamp("2026-11-18")
        assert STALE_BARS_ATTR not in result.attrs

    def test_rebackfill_that_still_lags_is_stale(self, tmp_path, monkeypatch):
        """A drift re-backfill succeeds, but the vendor's history still ends
        before the completed sessions: the frame is behind."""
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(store, vendor, monkeypatch, "RBLG", "2026-11-10", 17, 30)

        vendor.factor = lambda d: 0.5  # 2:1 split re-adjusts every date
        vendor.end = pd.Timestamp("2026-11-12")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("RBLG", lookback_days=_WIDE, provider=vendor)

        assert vendor.calls[-1] == _backfill_bars()  # the re-backfill ran
        assert _db_rows(db, "RBLG")["close"].max() < 300  # new scale stored
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-12"


class TestReadonlyOutageServesStoredRows:
    @pytest.mark.parametrize("mode", ["raise", "empty"])
    def test_readonly_outage_serves_stored_rows_marked_stale(self, tmp_path, monkeypatch, mode):
        db, writer = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(writer, vendor, monkeypatch, "ROUT", "2026-11-10", 17, 30)
        if mode == "raise":
            vendor.fail_when = lambda bars: True
        else:
            vendor.empty_when = lambda bars: True

        _pin(monkeypatch, "2026-11-18", 17, 30)
        reader = HistoricalStore(db_path=db, readonly=True)
        result = reader.get_bars("ROUT", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 2  # one live attempt, no write
        assert len(result) == _backfill_bars()
        assert result.index[-1] == pd.Timestamp("2026-11-10")
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-10"

    def test_readonly_pre_open_outage_serves_stored_rows_not_stale(self, tmp_path, monkeypatch):
        db, writer = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-17")
        _seed(writer, vendor, monkeypatch, "RPRE", "2026-11-17", 17, 30)
        vendor.fail_when = lambda bars: True

        _pin(monkeypatch, "2026-11-18", 8, 0)
        reader = HistoricalStore(db_path=db, readonly=True)
        result = reader.get_bars("RPRE", lookback_days=_WIDE, provider=vendor)

        assert result.index[-1] == pd.Timestamp("2026-11-17")
        assert STALE_BARS_ATTR not in result.attrs

    def test_readonly_lagging_live_frame_is_stale(self, tmp_path, monkeypatch):
        db, writer = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(writer, vendor, monkeypatch, "RLAG", "2026-11-10", 17, 30)

        _pin(monkeypatch, "2026-11-18", 17, 30)  # vendor still ends 11-10
        reader = HistoricalStore(db_path=db, readonly=True)
        result = reader.get_bars("RLAG", lookback_days=_WIDE, provider=vendor)

        assert result.attrs[STALE_BARS_ATTR] == "2026-11-10"

    def test_readonly_cold_start_outage_is_still_empty(self, tmp_path, monkeypatch):
        """Nothing stored and nothing fetched: an honest empty frame
        (CONSTRAINT #4), never fabricated rows."""
        db, _writer = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-18")
        vendor.fail_when = lambda bars: True
        _pin(monkeypatch, "2026-11-18", 17, 30)
        reader = HistoricalStore(db_path=db, readonly=True)
        result = reader.get_bars("NONE", lookback_days=_WIDE, provider=vendor)

        assert result.empty
        assert list(result.columns) == ["Open", "High", "Low", "Close", "Volume"]
