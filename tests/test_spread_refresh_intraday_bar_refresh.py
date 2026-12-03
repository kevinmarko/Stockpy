"""Daily bars: today's in-progress bar is refetched at most every BARS_INTRADAY_REFRESH_MINUTES
(spread-refresh PR, 2026-12-01).

Live evidence: ~239 FMP ``historical-price-eod`` calls per hourly cycle, almost all of them
"refreshing in-progress bar <today>" for every symbol. Unchanged by the window: the first bar
of the day, incremental top-ups, the one refresh after the 16:30 ET final cutoff, the
partial-bar marker. ``0`` restores the old every-cycle refresh.
"""
from __future__ import annotations

import pandas as pd
import pytest

import data.historical_store as hs
from data.historical_store import HistoricalStore
from settings import Settings, settings
from tests.test_historical_store_integrity_fixes import (
    _WIDE,
    _Vendor,
    _new_store,
    _pin,
    _seed,
)

WED = pd.Timestamp("2026-11-18")
THU = pd.Timestamp("2026-11-19")


@pytest.fixture(autouse=True)
def _window(monkeypatch):
    monkeypatch.setattr(settings, "BARS_INTRADAY_REFRESH_MINUTES", 180.0)


def _calls_after(store, vendor, monkeypatch, symbol, day, hour, minute=0):
    before = len(vendor.calls)
    _pin(monkeypatch, day, hour, minute)
    result = store.get_bars(symbol, lookback_days=_WIDE, provider=vendor)
    return len(vendor.calls) - before, result


def test_default_window_is_three_hours():
    assert Settings.model_fields["BARS_INTRADAY_REFRESH_MINUTES"].default == 180.0


def test_recent_in_progress_bar_is_served_from_the_db(tmp_path, monkeypatch):
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    vendor.overrides[WED] = 100.0
    _seed(store, vendor, monkeypatch, "RECN", WED, 11, 0)

    vendor.overrides[WED] = 105.0
    for hour, minute in ((11, 30), (12, 30), (13, 59)):   # 30, 90 and 179 minutes old
        n, result = _calls_after(store, vendor, monkeypatch, "RECN", WED, hour, minute)
        assert n == 0
        assert result["Close"].iloc[-1] == 100.0          # still the stored value

    n, result = _calls_after(store, vendor, monkeypatch, "RECN", WED, 14, 0)  # exactly 180 min
    assert n == 1 and vendor.calls[-1] == hs._PARTIAL_BAR_REFRESH_BARS
    assert result["Close"].iloc[-1] == 105.0


def test_window_restarts_from_each_refresh(tmp_path, monkeypatch):
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    _seed(store, vendor, monkeypatch, "ROLL", WED, 9, 35)
    assert _calls_after(store, vendor, monkeypatch, "ROLL", WED, 12, 40)[0] == 1   # 185 min
    assert _calls_after(store, vendor, monkeypatch, "ROLL", WED, 14, 0)[0] == 0    # 80 min
    assert _calls_after(store, vendor, monkeypatch, "ROLL", WED, 15, 45)[0] == 1   # 185 min


def test_window_survives_a_new_store_object_on_the_same_db(tmp_path, monkeypatch):
    """The stored-at time is the price_bars row's fetched_at, not process memory."""
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    _seed(store, vendor, monkeypatch, "REST", WED, 11, 0)
    fresh = HistoricalStore(db_path=db)                     # a daemon restart
    assert _calls_after(fresh, vendor, monkeypatch, "REST", WED, 12, 0)[0] == 0


def test_post_cutoff_refresh_still_happens_once_even_if_the_bar_is_recent(tmp_path, monkeypatch):
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    vendor.overrides[WED] = 100.0
    _seed(store, vendor, monkeypatch, "POST", WED, 16, 20)  # stored 10 min before the cutoff

    vendor.overrides[WED] = 107.0
    n, result = _calls_after(store, vendor, monkeypatch, "POST", WED, 16, 25)
    assert n == 0                                            # before the cutoff, 5 min old
    n, result = _calls_after(store, vendor, monkeypatch, "POST", WED, 16, 30)
    assert n == 1                                            # 10 min old, but the final refresh
    assert result["Close"].iloc[-1] == 107.0
    assert _calls_after(store, vendor, monkeypatch, "POST", WED, 19, 0)[0] == 0   # now final


def test_after_close_refreshes_a_bar_stored_mid_afternoon_then_it_is_final(tmp_path, monkeypatch):
    """A bar stored at 15:00 is refreshed after 16:30 whatever its age, once."""
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    _seed(store, vendor, monkeypatch, "AFTR", WED, 15, 0)
    n, _ = _calls_after(store, vendor, monkeypatch, "AFTR", WED, 19, 0)   # same day, after close
    assert n == 1
    assert _calls_after(store, vendor, monkeypatch, "AFTR", WED, 19, 30)[0] == 0


def test_first_bar_of_the_day_is_a_normal_top_up(tmp_path, monkeypatch):
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    _seed(store, vendor, monkeypatch, "MORN", WED, 17, 0)   # Wednesday final
    vendor.end = THU
    n, _ = _calls_after(store, vendor, monkeypatch, "MORN", THU, 10, 0)
    assert n == 1                                            # session elapsed: incremental top-up
    assert _calls_after(store, vendor, monkeypatch, "MORN", THU, 11, 0)[0] == 0   # then in-window


def test_zero_minutes_restores_a_refresh_on_every_call(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BARS_INTRADAY_REFRESH_MINUTES", 0.0)
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    _seed(store, vendor, monkeypatch, "ZERO", WED, 11, 0)
    for hour in (11, 12, 13):
        assert _calls_after(store, vendor, monkeypatch, "ZERO", WED, hour, 1)[0] == 1


def test_readonly_store_still_never_refreshes(tmp_path, monkeypatch):
    db, writer = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    _seed(writer, vendor, monkeypatch, "RDON", WED, 11, 0)
    reader = HistoricalStore(db_path=db, readonly=True)
    assert _calls_after(reader, vendor, monkeypatch, "RDON", WED, 15, 0)[0] == 0


def test_partial_marker_still_set_when_the_post_close_refresh_fails(tmp_path, monkeypatch):
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=WED)
    _seed(store, vendor, monkeypatch, "PMRK", WED, 15, 0)
    vendor.fail_when = lambda bars: True
    n, result = _calls_after(store, vendor, monkeypatch, "PMRK", WED, 17, 0)
    assert n == 1                                            # the refresh was still attempted
    assert hs.PARTIAL_BAR_ATTR in result.attrs


@pytest.mark.parametrize("fetched_at", ["not-a-time", None, "2026-11-18T22:00:00+00:00"])  # last: future
def test_unreadable_or_future_stored_time_falls_back_to_refreshing(fetched_at):
    now = pd.Timestamp("2026-11-18 12:00", tz="America/New_York").to_pydatetime()
    assert HistoricalStore._in_progress_bar_is_recent(WED, fetched_at, now) is False
