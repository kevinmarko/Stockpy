"""
tests/test_historical_store_integrity_fixes.py — bar-store integrity fixes
from the 2026-11-18 data-pipeline review (``data/historical_store.py``,
``data/market_data.py``).

A. Split/dividend splice: an adjusted vendor rescales ALL earlier prices on a
   split or ex-dividend, so a small top-up must never be spliced onto history
   stored at the old scale. A Close mismatch on overlapping FINAL stored rows
   triggers a full re-backfill that replaces the symbol's rows in one
   transaction; a failed re-backfill keeps the old rows and marks them stale.
B. In-progress bar refresh: a bar stored before the 16:30 ET final cutoff on
   its own date is refreshed by a write-mode store (never by a readonly one).
C. Stale marker: DB rows served after a failed/empty top-up that left a
   COMPLETED session missing carry ``df.attrs[STALE_BARS_ATTR]``.
D. NYSE calendar: ``holidays.NYSE()`` (open Columbus/Veterans Day, closed Good
   Friday), falling back to pandas' federal calendar only if unimportable.
E. lookback_days is a CALENDAR-day window on every path (live fallbacks are
   trimmed to ``_read_from_db``'s cutoff); cold-start fetch size unchanged.
F. Provenance: ``price_bars.source`` names the bars backend that served the
   rows (``df.attrs["source"]``), not the fundamentals provider.

Fully offline: a deterministic fake vendor (``lookback_days`` = BAR count, as
FMP/yfinance ``.tail(n)``), a temp SQLite DB per test, and the store's clock
seam (``data.historical_store._now_et``) pinned so nothing depends on wall
time. Reads use a very wide calendar window because ``_read_from_db``'s cutoff
is measured from the wall clock.
"""

from __future__ import annotations

import ast
import logging
import sqlite3
from contextlib import closing
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional
from unittest.mock import patch

import pandas as pd
import pytest

import data.historical_store as hs
from data.historical_store import STALE_BARS_ATTR, HistoricalStore

_WIDE = 20_000  # calendar-day read window that includes any pinned date
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _backfill_bars() -> int:
    from settings import settings

    return int(settings.BARS_BACKFILL_DAYS)


def _et(day, hour: int, minute: int = 0) -> datetime:
    d = pd.Timestamp(day)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=hs._SENTIMENT_ET)


def _pin(monkeypatch, day, hour: int, minute: int = 0) -> None:
    """Pin the store's clock seam to *day* at HH:MM America/New_York."""
    moment = _et(day, hour, minute)
    monkeypatch.setattr(hs, "_now_et", lambda: moment)


def _base_close(d: pd.Timestamp, scale: float = 1.0) -> float:
    """Unadjusted 'true' close for date *d*: smooth, deterministic by date."""
    return (400.0 + (pd.Timestamp(d) - pd.Timestamp("2020-01-01")).days * 0.01) * scale


class _Vendor:
    """A consistent adjusted-bars vendor.

    Close on date ``d`` is ``_base_close(d) * factor(d)`` regardless of how
    many bars are requested (unlike a fake whose values depend on the request
    length), so two fetches agree on every date they share unless the test
    changes ``factor`` (a split / dividend re-adjustment) or ``overrides``
    (an in-progress intraday bar).
    """

    def __init__(self, end, *, scale: float = 1.0, source_name: object = "yfinance",
                 attrs_source: Optional[str] = None) -> None:
        self.end = pd.Timestamp(end)
        self.scale = scale
        self.factor: Callable[[pd.Timestamp], float] = lambda d: 1.0
        self.overrides: Dict[pd.Timestamp, float] = {}
        self.fail_when: Optional[Callable[[int], bool]] = None
        self.empty_when: Optional[Callable[[int], bool]] = None
        self.calls: List[int] = []
        self.source_name = source_name
        self.attrs_source = attrs_source

    def close_on(self, d) -> float:
        d = pd.Timestamp(d)
        if d in self.overrides:
            return self.overrides[d]
        return _base_close(d, self.scale) * self.factor(d)

    def get_intraday_bars(self, symbol, lookback_days=252, interval="1d"):
        self.calls.append(int(lookback_days))
        if self.fail_when is not None and self.fail_when(int(lookback_days)):
            raise RuntimeError("vendor outage")
        if self.empty_when is not None and self.empty_when(int(lookback_days)):
            return pd.DataFrame()
        idx = pd.bdate_range(end=self.end, periods=int(lookback_days))
        close = [self.close_on(d) for d in idx]
        df = pd.DataFrame(
            {"Open": close, "High": close, "Low": close, "Close": close,
             "Volume": [1_000_000] * len(idx)},
            index=idx,
        )
        if self.attrs_source:
            df.attrs["source"] = self.attrs_source
        return df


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


def _db_rows(db: str, symbol: str) -> pd.DataFrame:
    with closing(sqlite3.connect(db)) as conn, conn:
        return pd.read_sql_query(
            "SELECT date, close, source, fetched_at FROM price_bars "
            "WHERE symbol = ? ORDER BY date",
            conn, params=(symbol,),
        )


def _seed(store: HistoricalStore, vendor: _Vendor, monkeypatch, symbol: str, day, hour: int,
          minute: int = 0) -> pd.DataFrame:
    """Cold-start *symbol* with *vendor* while the clock reads *day* HH:MM ET."""
    vendor.end = pd.Timestamp(day)
    _pin(monkeypatch, day, hour, minute)
    out = store.get_bars(symbol, lookback_days=_WIDE, provider=vendor)
    assert vendor.calls[-1] == _backfill_bars()
    return out


def _worst_abs_return(df: pd.DataFrame) -> float:
    return float(df["Close"].astype(float).pct_change().dropna().abs().max())


def _new_store(tmp_path, name: str = "bars.db"):
    db = str(tmp_path / name)
    return db, HistoricalStore(db_path=db)


# ─────────────────────────────────────────────────────────────────────────────
# A. Split / dividend splice → full re-backfill
# ─────────────────────────────────────────────────────────────────────────────

class TestAdjustmentDriftRebackfill:
    def test_split_triggers_full_rebackfill_and_no_spliced_return(self, tmp_path, monkeypatch, caplog):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "SPLT", "2026-11-13", 17, 30)  # Fri, after the close
        assert _db_rows(db, "SPLT")["close"].min() > 300  # pre-split scale (~$420)

        # 4:1 split: the vendor now serves EVERY date at a quarter of the price.
        vendor.factor = lambda d: 0.25
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            result = store.get_bars("SPLT", lookback_days=_WIDE, provider=vendor)

        n = _backfill_bars()
        assert vendor.calls[0] == n
        assert vendor.calls[2:] == [n], f"expected top-up then one {n}-bar re-backfill, got {vendor.calls}"
        assert vendor.calls[1] < 30  # the incremental top-up
        assert "re-adjusted" in caplog.text

        # No -75% one-day "return" anywhere; every row on the new scale.
        assert _worst_abs_return(result) < 0.01
        stored = _db_rows(db, "SPLT")
        assert len(stored) == n
        assert stored["close"].max() < 150
        assert result.index[-1] == pd.Timestamp("2026-11-18")
        assert STALE_BARS_ATTR not in result.attrs

    def test_failed_rebackfill_keeps_old_rows_skips_topup_and_marks_stale(self, tmp_path, monkeypatch, caplog):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "SPLT", "2026-11-13", 17, 30)
        before = _db_rows(db, "SPLT")

        n = _backfill_bars()
        vendor.factor = lambda d: 0.25
        vendor.end = pd.Timestamp("2026-11-18")
        vendor.fail_when = lambda bars: bars == n  # the re-backfill fails, the top-up works
        _pin(monkeypatch, "2026-11-18", 17, 30)
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            result = store.get_bars("SPLT", lookback_days=_WIDE, provider=vendor)

        after = _db_rows(db, "SPLT")
        pd.testing.assert_frame_equal(after, before)  # untouched: no splice, no partial write
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-13"
        assert result.index[-1] == pd.Timestamp("2026-11-13")
        assert _worst_abs_return(result) < 0.01
        assert "STALE" in caplog.text

    def test_empty_rebackfill_is_treated_as_failed(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "SPLT", "2026-11-13", 17, 30)
        before = _db_rows(db, "SPLT")

        n = _backfill_bars()
        vendor.factor = lambda d: 0.25
        vendor.end = pd.Timestamp("2026-11-18")
        vendor.empty_when = lambda bars: bars == n
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("SPLT", lookback_days=_WIDE, provider=vendor)

        pd.testing.assert_frame_equal(_db_rows(db, "SPLT"), before)
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-13"

    def test_rebackfill_delete_and_insert_are_one_transaction(self, tmp_path, monkeypatch):
        """The INSERT failing after the DELETE must roll the DELETE back."""
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "SPLT", "2026-11-13", 17, 30)
        before = _db_rows(db, "SPLT")

        vendor.factor = lambda d: 0.25
        vendor.end = pd.Timestamp("2026-11-18")
        # An unbindable source label makes executemany raise AFTER the DELETE ran.
        vendor.source_name = object()
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("SPLT", lookback_days=_WIDE, provider=vendor)

        pd.testing.assert_frame_equal(_db_rows(db, "SPLT"), before)
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-13"

    def test_dividend_sized_drift_triggers_rebackfill(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "DIVY", "2026-11-13", 17, 30)

        ex_date = pd.Timestamp("2026-11-17")
        vendor.factor = lambda d: 0.996 if pd.Timestamp(d) < ex_date else 1.0  # 0.4% dividend
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("DIVY", lookback_days=_WIDE, provider=vendor)

        assert vendor.calls[-1] == _backfill_bars()
        stored = _db_rows(db, "DIVY").set_index("date")["close"]
        # Every pre-ex-date row now carries the vendor's adjusted value.
        assert stored["2026-11-13"] == pytest.approx(vendor.close_on("2026-11-13"))
        assert stored["2025-06-02"] == pytest.approx(vendor.close_on("2025-06-02"))
        assert _worst_abs_return(result) < 0.01

    def test_sub_tolerance_noise_does_not_rebackfill(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13")
        _seed(store, vendor, monkeypatch, "NOIS", "2026-11-13", 17, 30)

        vendor.factor = lambda d: 1.0 + 5e-5  # vendor noise well under 5e-4
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("NOIS", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 2  # seed + top-up, no re-backfill
        assert result.index[-1] == pd.Timestamp("2026-11-18")

    def test_rounding_noise_on_a_low_priced_name_does_not_rebackfill(self, tmp_path, monkeypatch):
        """A ~$4 stock: a 0.1% gap is only 0.4 cents -- inside the half-cent
        absolute floor 2-decimal rounding can produce."""
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13", scale=0.01)
        _seed(store, vendor, monkeypatch, "PNNY", "2026-11-13", 17, 30)

        vendor.factor = lambda d: 1.001
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("PNNY", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 2

    def test_partial_stored_bar_is_excluded_from_the_drift_check(self, tmp_path, monkeypatch):
        """Tuesday's bar was stored at 11:00 ET (in progress); its final close
        legitimately differs by 3%. That must not look like a re-adjustment --
        the top-up simply replaces it."""
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-17")
        tue = pd.Timestamp("2026-11-17")
        vendor.overrides[tue] = _base_close(tue) * 1.03
        _seed(store, vendor, monkeypatch, "PART", tue, 11, 0)

        vendor.overrides.clear()
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("PART", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 2  # no re-backfill
        stored = _db_rows(db, "PART").set_index("date")["close"]
        assert stored["2026-11-17"] == pytest.approx(_base_close(tue))

    def test_cold_start_never_runs_the_drift_check(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-18")
        _seed(store, vendor, monkeypatch, "COLD", "2026-11-18", 17, 30)
        assert vendor.calls == [_backfill_bars()]


# ─────────────────────────────────────────────────────────────────────────────
# B. In-progress bar refresh
# ─────────────────────────────────────────────────────────────────────────────

class TestInProgressBarRefresh:
    WED = pd.Timestamp("2026-11-18")

    @pytest.fixture(autouse=True)
    def _refresh_every_call(self, monkeypatch):
        # BARS_INTRADAY_REFRESH_MINUTES=0 is the pre-2026-12 "refresh on every
        # call" behaviour these tests pin (what is refreshed, never stale, the
        # post-close refresh). The default 180-minute window is covered by
        # tests/test_spread_refresh_intraday_bar_refresh.py.
        from settings import settings

        monkeypatch.setattr(settings, "BARS_INTRADAY_REFRESH_MINUTES", 0.0)

    def test_preclose_partial_bar_is_refreshed_every_cycle_until_final(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end=self.WED)
        vendor.overrides[self.WED] = 100.0
        _seed(store, vendor, monkeypatch, "FRZN", self.WED, 11, 0)

        vendor.overrides[self.WED] = 105.0
        _pin(monkeypatch, self.WED, 13, 0)
        result = store.get_bars("FRZN", lookback_days=_WIDE, provider=vendor)
        assert vendor.calls[1:] == [hs._PARTIAL_BAR_REFRESH_BARS]
        assert result["Close"].iloc[-1] == 105.0
        assert STALE_BARS_ATTR not in result.attrs

        vendor.overrides[self.WED] = 106.0
        _pin(monkeypatch, self.WED, 15, 59)
        result = store.get_bars("FRZN", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 3
        assert result["Close"].iloc[-1] == 106.0

        # A post-close cycle refreshes once more (the 15:59 bar was not final)...
        vendor.overrides[self.WED] = 107.0
        _pin(monkeypatch, self.WED, 17, 0)
        result = store.get_bars("FRZN", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 4
        assert result["Close"].iloc[-1] == 107.0

        # ...after which the bar is final: no further calls that day.
        _pin(monkeypatch, self.WED, 19, 0)
        result = store.get_bars("FRZN", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 4
        assert result["Close"].iloc[-1] == 107.0

    def test_bar_stored_after_the_close_is_up_to_date(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end=self.WED)
        _seed(store, vendor, monkeypatch, "DONE", self.WED, 16, 30)
        _pin(monkeypatch, self.WED, 18, 0)
        store.get_bars("DONE", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 1

    def test_readonly_store_never_refreshes_an_in_progress_bar(self, tmp_path, monkeypatch):
        db, writer = _new_store(tmp_path)
        vendor = _Vendor(end=self.WED)
        vendor.overrides[self.WED] = 100.0
        _seed(writer, vendor, monkeypatch, "RDON", self.WED, 11, 0)

        vendor.overrides[self.WED] = 105.0
        _pin(monkeypatch, self.WED, 13, 0)
        reader = HistoricalStore(db_path=db, readonly=True)
        result = reader.get_bars("RDON", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 1  # no network call from a readonly store
        assert result["Close"].iloc[-1] == 100.0
        assert STALE_BARS_ATTR not in result.attrs

    @pytest.mark.parametrize("hour", [13, 17])
    def test_failed_refresh_of_an_in_progress_bar_is_not_stale(self, tmp_path, monkeypatch, hour):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end=self.WED)
        vendor.overrides[self.WED] = 100.0
        _seed(store, vendor, monkeypatch, "FAIL", self.WED, 11, 0)

        vendor.fail_when = lambda bars: True
        _pin(monkeypatch, self.WED, hour, 0)
        result = store.get_bars("FAIL", lookback_days=_WIDE, provider=vendor)

        assert len(vendor.calls) == 2  # the refresh was attempted
        assert result["Close"].iloc[-1] == 100.0
        assert STALE_BARS_ATTR not in result.attrs

    def test_friday_partial_bar_is_refreshed_on_the_weekend(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        fri = pd.Timestamp("2026-11-13")
        vendor = _Vendor(end=fri)
        vendor.overrides[fri] = 100.0
        _seed(store, vendor, monkeypatch, "WKND", fri, 15, 0)

        vendor.overrides.clear()
        _pin(monkeypatch, "2026-11-14", 10, 0)  # Saturday
        result = store.get_bars("WKND", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2
        assert result["Close"].iloc[-1] == pytest.approx(_base_close(fri))

        _pin(monkeypatch, "2026-11-14", 11, 0)
        store.get_bars("WKND", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2  # now final


class TestBarWasFinal:
    @pytest.mark.parametrize(
        "bar_date, fetched_at, expected",
        [
            ("2026-11-18", "2026-11-18T16:00:00+00:00", False),  # 11:00 ET same day
            ("2026-11-18", "2026-11-18T21:29:00+00:00", False),  # 16:29 ET
            ("2026-11-18", "2026-11-18T21:30:00+00:00", True),   # 16:30 ET
            ("2026-11-18", "2026-11-19T02:00:00+00:00", True),   # 21:00 ET same ET day
            ("2026-11-17", "2026-11-18T14:00:00+00:00", True),   # fetched a later day
            ("2026-11-18", "2026-11-17T22:00:00+00:00", False),  # fetched before its own date
            ("2026-11-18", "2026-11-18T21:45:00", True),         # naive -> read as UTC
            ("2026-11-18", "not-a-timestamp", False),
            ("2026-11-18", None, False),
        ],
    )
    def test_finality_rule(self, bar_date, fetched_at, expected):
        assert hs._bar_was_final(bar_date, fetched_at) is expected


# ─────────────────────────────────────────────────────────────────────────────
# D. NYSE calendar
# ─────────────────────────────────────────────────────────────────────────────

class TestNyseCalendar:
    def test_veterans_day_is_a_session(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(store, vendor, monkeypatch, "VETS", "2026-11-10", 17, 30)
        vendor.end = pd.Timestamp("2026-11-11")
        _pin(monkeypatch, "2026-11-11", 17, 30)
        result = store.get_bars("VETS", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2
        assert result.index[-1] == pd.Timestamp("2026-11-11")

    def test_columbus_day_is_a_session(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-10-09")
        _seed(store, vendor, monkeypatch, "CLMB", "2026-10-09", 17, 30)
        vendor.end = pd.Timestamp("2026-10-12")
        _pin(monkeypatch, "2026-10-12", 17, 30)
        result = store.get_bars("CLMB", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2
        assert result.index[-1] == pd.Timestamp("2026-10-12")

    def test_good_friday_is_not_a_session(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-04-02")
        _seed(store, vendor, monkeypatch, "GDFR", "2026-04-02", 17, 30)
        _pin(monkeypatch, "2026-04-03", 17, 30)  # Good Friday
        store.get_bars("GDFR", lookback_days=_WIDE, provider=vendor)
        _pin(monkeypatch, "2026-04-04", 12, 0)   # Saturday
        store.get_bars("GDFR", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 1
        vendor.end = pd.Timestamp("2026-04-06")
        _pin(monkeypatch, "2026-04-06", 17, 30)  # Monday: a session again
        store.get_bars("GDFR", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2

    def test_good_friday_outage_is_not_stale(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-04-02")
        _seed(store, vendor, monkeypatch, "GDFR", "2026-04-02", 17, 30)
        vendor.fail_when = lambda bars: True
        _pin(monkeypatch, "2026-04-03", 17, 30)
        result = store.get_bars("GDFR", lookback_days=_WIDE, provider=vendor)
        assert STALE_BARS_ATTR not in result.attrs

    def test_elapsed_session_counts(self):
        ts = pd.Timestamp
        assert hs._elapsed_nyse_sessions(ts("2026-11-10"), ts("2026-11-11")) == 1  # Veterans Day
        assert hs._elapsed_nyse_sessions(ts("2026-10-09"), ts("2026-10-12")) == 1  # Columbus Day
        assert hs._elapsed_nyse_sessions(ts("2026-04-02"), ts("2026-04-03")) == 0  # Good Friday
        assert hs._elapsed_nyse_sessions(ts("2026-11-25"), ts("2026-11-27")) == 1  # Thanksgiving skipped
        assert hs._elapsed_nyse_sessions(ts("2026-11-18"), ts("2026-11-18")) == 0


class TestNyseCalendarFallback:
    @pytest.fixture(autouse=True)
    def _fresh_calendar_cache(self, monkeypatch):
        hs._market_holidays.cache_clear()
        monkeypatch.setattr(hs, "_NYSE_CALENDAR_FALLBACK_WARNED", False)
        yield
        hs._market_holidays.cache_clear()

    def test_falls_back_to_pandas_federal_calendar_and_warns_once(self, monkeypatch, caplog):
        monkeypatch.setitem(sys.modules, "holidays", None)  # `import holidays` -> ImportError
        ts = pd.Timestamp
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            # The federal calendar's known errors: Veterans Day "closed",
            # Good Friday "open" -- exactly why holidays.NYSE() is primary.
            assert hs._elapsed_nyse_sessions(ts("2026-11-10"), ts("2026-11-11")) == 0
            assert hs._elapsed_nyse_sessions(ts("2025-04-17"), ts("2025-04-18")) == 1
        warnings = [r for r in caplog.records if "USFederalHolidayCalendar" in r.getMessage()]
        assert len(warnings) == 1

    def test_uses_holidays_nyse_when_importable(self):
        assert hs._elapsed_nyse_sessions(pd.Timestamp("2026-11-10"), pd.Timestamp("2026-11-11")) == 1


# ─────────────────────────────────────────────────────────────────────────────
# C. Stale marker
# ─────────────────────────────────────────────────────────────────────────────

class TestStaleMarker:
    def test_attr_name_is_the_pipeline_contract(self):
        assert hs.STALE_BARS_ATTR == "stale_last_bar_date"

    @pytest.mark.parametrize("mode", ["raise", "empty"])
    def test_outage_serves_db_rows_marked_stale_with_a_warning(self, tmp_path, monkeypatch, caplog, mode):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(store, vendor, monkeypatch, "STAL", "2026-11-10", 17, 30)
        if mode == "raise":
            vendor.fail_when = lambda bars: True
        else:
            vendor.empty_when = lambda bars: True
        _pin(monkeypatch, "2026-11-18", 17, 30)
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            result = store.get_bars("STAL", lookback_days=_WIDE, provider=vendor)

        assert len(result) == _backfill_bars()
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-10"
        assert any(
            r.levelno == logging.WARNING and "STALE" in r.getMessage() and "STAL" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.parametrize("hour, stale", [(8, False), (11, False), (16, False), (17, True)])
    def test_only_a_missing_completed_session_is_stale(self, tmp_path, monkeypatch, hour, stale):
        """Last bar Tuesday (final). On Wednesday the top-up is due once the
        session opens (before 09:30 ET no Wednesday bar can exist, so none is
        attempted -- review 2026-11-23), but until Wednesday's bar is final
        the only gap is the in-progress session -- a pre-open or intraday
        outage is not stale."""
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-17")
        _seed(store, vendor, monkeypatch, "INTR", "2026-11-17", 17, 30)
        vendor.fail_when = lambda bars: True
        _pin(monkeypatch, "2026-11-18", hour, 0)
        result = store.get_bars("INTR", lookback_days=_WIDE, provider=vendor)

        # The top-up is attempted only once Wednesday's session has opened.
        assert len(vendor.calls) == (1 if hour < 9 else 2)
        assert (STALE_BARS_ATTR in result.attrs) is stale
        if stale:
            assert result.attrs[STALE_BARS_ATTR] == "2026-11-17"

    def test_no_provider_marks_stale(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(store, vendor, monkeypatch, "NOPR", "2026-11-10", 17, 30)
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store._get_bars_db_path("NOPR", _WIDE, None)
        assert result.attrs[STALE_BARS_ATTR] == "2026-11-10"

    def test_successful_topup_carries_no_stale_attr(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        _seed(store, vendor, monkeypatch, "GOOD", "2026-11-10", 17, 30)
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        result = store.get_bars("GOOD", lookback_days=_WIDE, provider=vendor)
        assert STALE_BARS_ATTR not in result.attrs
        assert result.index[-1] == pd.Timestamp("2026-11-18")

    def test_stale_attr_survives_get_bars_bulk_and_the_sink(self, tmp_path, monkeypatch):
        from data.partial_results import PartialResults
        from settings import settings as _settings

        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-10")
        for sym in ("AAA", "BBB"):
            _seed(store, vendor, monkeypatch, sym, "2026-11-10", 17, 30)
        vendor.fail_when = lambda bars: True
        _pin(monkeypatch, "2026-11-18", 17, 30)
        monkeypatch.setattr(_settings, "DATA_FETCH_MAX_CONCURRENCY", 2, raising=False)

        sink = PartialResults()
        out = store.get_bars_bulk(["AAA", "BBB"], lookback_days=_WIDE, provider=vendor, sink=sink)

        snap = sink.snapshot()
        for sym in ("AAA", "BBB"):
            assert out[sym].attrs[STALE_BARS_ATTR] == "2026-11-10"
            assert snap[sym].attrs[STALE_BARS_ATTR] == "2026-11-10"


# ─────────────────────────────────────────────────────────────────────────────
# E. lookback_days is a CALENDAR-day window on every path
# ─────────────────────────────────────────────────────────────────────────────

class TestLookbackWindowUnits:
    """Wall-clock based on purpose: the calendar cutoff under test is measured
    from the wall clock. Seeds end 10 business days back so a top-up is always
    due, whatever day the suite runs.

    The vendor must behave like the real ones, whatever day and host timezone
    the suite runs in (both broke it on 2026-12-02): it serves NYSE sessions,
    not every weekday (a weekday vendor spends the +2 bar margin of
    ``_bar_count_for_calendar_window`` on holidays and comes up short once the
    100-day window holds three, e.g. most days from 2027-01-01), and its last
    session is the ET date the store counts sessions to, not the host's
    naive local date (a UTC host is a calendar day ahead of New York from
    00:00 to 05:00 UTC)."""

    LOOKBACK = 100

    def _vendor_today(self) -> _Vendor:
        return _SessionVendor(end=pd.Timestamp(hs._now_et().date()))

    def _expected_window(self, tmp_path, vendor: _Vendor) -> pd.DatetimeIndex:
        """What _read_from_db serves for the same vendor history."""
        _, ref = _new_store(tmp_path, "reference.db")
        ref._upsert_bars("REF", vendor.get_intraday_bars("REF", lookback_days=400), source="t")
        return ref._read_from_db("REF", self.LOOKBACK).index

    def test_cutoff_is_measured_from_the_et_date_not_the_host_clock(self, monkeypatch):
        """The window's first date counts back from the ET date of the store's
        clock seam, the same date FMPProvider windows its network requests from
        and ``_bar_count_for_calendar_window`` counts sessions to. A naive
        host-clock cutoff is a day later than that on a UTC host between 00:00
        and 05:00 UTC, which made the stored beta leg start a day after the
        network leg ("the SAME calendar window") and mixed two dates inside
        ``_bar_count_for_calendar_window``. 20:16 ET is the late-evening case:
        its UTC date is already the next day."""
        _pin(monkeypatch, "2026-03-10", 20, 16)
        assert hs._bars_lookback_cutoff(100) == "2025-11-30"
        _pin(monkeypatch, "2026-12-01", 20, 16)
        assert hs._bars_lookback_cutoff(100) == "2026-08-23"
        assert hs._bars_lookback_cutoff(0) == "2026-12-01"

    def test_readonly_top_up_fetches_only_the_tail_and_serves_the_read_window(self, tmp_path):
        """FMP PR 4: a readonly store that is behind asks only the top-up
        window (as the write path does) and serves stored rows + that tail,
        trimmed to the calendar window; it no longer re-downloads the whole
        window. A second read inside 55 minutes makes no call."""
        db, writer = _new_store(tmp_path)
        seed_end = pd.Timestamp.now().normalize() - pd.offsets.BDay(10)
        seed_vendor = _Vendor(end=seed_end)
        writer._upsert_bars("RDTR", seed_vendor.get_intraday_bars("RDTR", lookback_days=50), source="t")
        stored_last = HistoricalStore(db_path=db).latest_bar_date("RDTR")

        vendor = self._vendor_today()
        reader = HistoricalStore(db_path=db, readonly=True)
        result = reader.get_bars("RDTR", lookback_days=self.LOOKBACK, provider=vendor)

        today = pd.Timestamp(hs._now_et().date())
        expected_topup = max((today - stored_last).days + 5, 7)
        assert vendor.calls == [expected_topup]
        assert result.index.min() >= pd.Timestamp(hs._bars_lookback_cutoff(self.LOOKBACK))
        assert result.index[-1] == vendor.get_intraday_bars("X", lookback_days=1).index[-1]
        vendor.calls.clear()
        again = reader.get_bars("RDTR", lookback_days=self.LOOKBACK, provider=vendor)
        assert vendor.calls == []
        pd.testing.assert_index_equal(again.index, result.index)

    def test_db_failure_fallback_is_trimmed_to_the_read_window(self, tmp_path):
        db, store = _new_store(tmp_path)
        vendor = self._vendor_today()
        with patch("sqlite3.connect", side_effect=sqlite3.OperationalError("disk error")):
            result = store.get_bars("DBFL", lookback_days=self.LOOKBACK, provider=vendor)

        # (The DB path's strict latest-date lookup raises on the DB error, so
        # the outer fallback's live fetch is the only call; no cold-start
        # fetch is attempted.) FMP PR 4: the request is a BAR count.
        assert vendor.calls[-1] == hs._bar_count_for_calendar_window(self.LOOKBACK)
        assert len(result) < self.LOOKBACK
        pd.testing.assert_index_equal(result.index, self._expected_window(tmp_path, vendor),
                                      check_names=False)

    def test_cold_start_fetch_and_store_size_unchanged(self, tmp_path):
        """What is fetched and stored on a cold start stays BARS_BACKFILL_DAYS
        bars; only the read is a calendar window."""
        db, store = _new_store(tmp_path)
        vendor = self._vendor_today()
        n = _backfill_bars()
        result = store.get_bars("COLD", lookback_days=n, provider=vendor)

        assert vendor.calls == [n]
        assert len(_db_rows(db, "COLD")) == n
        assert result.index.min() >= pd.Timestamp(hs._bars_lookback_cutoff(n))
        assert len(result) < n


# ─────────────────────────────────────────────────────────────────────────────
# F. Provenance
# ─────────────────────────────────────────────────────────────────────────────

class TestBarsProvenance:
    def test_source_label_comes_from_the_frame_attrs(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-18", source_name="fmpprovider", attrs_source="fmp")
        _seed(store, vendor, monkeypatch, "PROV", "2026-11-18", 17, 30)
        assert set(_db_rows(db, "PROV")["source"]) == {"fmp"}

    def test_falls_back_to_the_old_label_without_attrs(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-18", source_name="legacy_label")
        _seed(store, vendor, monkeypatch, "PROV", "2026-11-18", 17, 30)
        assert set(_db_rows(db, "PROV")["source"]) == {"legacy_label"}

    def test_topup_rows_carry_the_backend_that_served_them(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13", source_name="fmpprovider", attrs_source="fmp")
        _seed(store, vendor, monkeypatch, "PROV", "2026-11-13", 17, 30)
        vendor.attrs_source = "yfinance"  # FMP failed over to the fallback
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        store.get_bars("PROV", lookback_days=_WIDE, provider=vendor)

        rows = _db_rows(db, "PROV").set_index("date")["source"]
        assert rows["2026-11-18"] == "yfinance"
        assert rows["2026-10-01"] == "fmp"

    def test_live_fetch_reads_source_before_reshaping(self, tmp_path):
        _, store = _new_store(tmp_path)
        raw = _Vendor(end="2026-11-18").get_intraday_bars("X", lookback_days=5)
        raw.columns = [c.lower() for c in raw.columns]
        raw.attrs["source"] = "fmp"

        class _P:
            def get_intraday_bars(self, symbol, lookback_days=252, interval="1d"):
                return raw

        out = store._live_fetch("X", 5, _P())
        assert list(out.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert out.attrs["source"] == "fmp"


class TestCompositeProviderStampsBarsSource:
    @pytest.fixture(autouse=True)
    def _reset_serve_counts(self, monkeypatch):
        from data.market_data import reset_provider_serve_counts
        # The bars ending 2026-11-18 must read as FRESH to the FMP chain's
        # frozen-frame check, whatever the wall clock says.
        _pin(monkeypatch, "2026-11-18", 17)
        reset_provider_serve_counts()
        yield
        reset_provider_serve_counts()

    @staticmethod
    def _bars() -> pd.DataFrame:
        return _Vendor(end="2026-11-18").get_intraday_bars("AAPL", lookback_days=5)

    @staticmethod
    def _patched(**overrides):
        base = dict(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FUNDAMENTALS_SOURCE="yahoo", FMP_FALLBACK_ENABLED=True,
            FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True,
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    def test_fmp_chain_stamps_fmp_and_cache_hit_keeps_it(self):
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched():
            cp = CompositeProvider()
            with patch.object(FMPProvider, "get_intraday_bars", return_value=self._bars()) as fmp:
                first = cp.get_intraday_bars("AAPL", lookback_days=5)
                second = cp.get_intraday_bars("AAPL", lookback_days=5)  # _BarsCache hit
        assert fmp.call_count == 1
        assert first.attrs["source"] == FMPProvider.SOURCE == "fmp"
        assert second.attrs["source"] == "fmp"

    def test_fmp_chain_fallback_stamps_yfinance(self):
        from data.market_data import CompositeProvider, FMPProvider, MarketDataError, YFinanceProvider
        with self._patched():
            cp = CompositeProvider()
            with patch.object(FMPProvider, "get_intraday_bars", side_effect=MarketDataError("down")), \
                 patch.object(YFinanceProvider, "get_intraday_bars", return_value=self._bars()):
                out = cp.get_intraday_bars("AAPL", lookback_days=5)
        assert out.attrs["source"] == YFinanceProvider.SOURCE == "yfinance"

    def test_original_path_stamps_the_default_provider(self):
        from data.market_data import CompositeProvider, YFinanceProvider
        with self._patched(MARKET_DATA_PROVIDER=None, FMP_API_KEY=None):
            cp = CompositeProvider()
            with patch.object(YFinanceProvider, "get_intraday_bars", return_value=self._bars()):
                out = cp.get_intraday_bars("AAPL", lookback_days=5)
        assert out.attrs["source"] == "yfinance"

    def test_composite_source_name_is_not_the_bars_backend(self):
        """Why the attr is needed: source_name names the fundamentals provider."""
        from data.market_data import CompositeProvider
        with self._patched(FUNDAMENTALS_SOURCE="yahoo"):
            cp = CompositeProvider()
        assert cp.source_name != "fmp"


def test_repair_script_default_source_is_the_fmp_bars_label():
    """scripts/repair_price_bars_adjustment.py's --source default must be the
    label FMP-served rows now carry (FMPProvider.SOURCE). Read via AST: the
    script bootstraps (re-exec, logging config) at import time."""
    from data.market_data import FMPProvider

    tree = ast.parse((_REPO_ROOT / "scripts" / "repair_price_bars_adjustment.py").read_text())
    defaults = [
        kw.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and node.args
        and isinstance(node.args[0], ast.Constant) and node.args[0].value == "--source"
        for kw in node.keywords
        if kw.arg == "default" and isinstance(kw.value, ast.Constant)
    ]
    assert defaults == [FMPProvider.SOURCE]
