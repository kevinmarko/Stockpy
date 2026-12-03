"""FMP PR 4, item A1: a CLOSED trade's hourly hold-window bars are fetched once
and kept (``data/hold_window_bars.py``, used by
``EvaluationEngine._maybe_fetch_intraday_hold_period``).

Offline: a counting fake provider; the bar store's clock seam
(``data.historical_store._now_et``) is pinned; the root conftest points the
cache dir at a per-test temp dir.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from data import historical_store
from data import hold_window_bars as hwb
from evaluation_engine import EvaluationEngine

ET = ZoneInfo("America/New_York")
# A long hold on 2026-11-16 (naive UTC: 10:00-15:00 ET).
ENTRY = pd.Timestamp("2026-11-16 15:00")
EXIT = pd.Timestamp("2026-11-16 20:00")


class _CountingProvider:
    def __init__(self, frame=None, exc=None):
        self.frame, self.exc, self.calls = frame, exc, []

    def get_intraday_bars(self, symbol, lookback_days, interval):
        self.calls.append((symbol, lookback_days, interval))
        if self.exc is not None:
            raise self.exc
        return self.frame


def _hourly_utc(start="2026-11-16 14:00", periods=8):
    """Hourly frame on naive-UTC stamps (``start`` is UTC): the engine's own convention."""
    idx = pd.date_range(start, periods=periods, freq="1h")
    return pd.DataFrame({"Open": 100.0, "High": 101.0 + pd.RangeIndex(periods),
                         "Low": 99.0, "Close": 100.0, "Volume": 10.0}, index=idx)


def _hourly(start="2026-11-16 14:00", periods=8):
    """The same instants as a provider returns them: naive America/New_York stamps."""
    frame = _hourly_utc(start, periods)
    frame.index = frame.index.tz_localize("UTC").tz_convert(ET).tz_localize(None)
    return frame


@pytest.fixture
def enabled(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "EXCURSION_INTRADAY_ENABLED", True)


def _pin(monkeypatch, y, m, d, hh, mm=0):
    monkeypatch.setattr(historical_store, "_now_et", lambda: datetime(y, m, d, hh, mm, tzinfo=ET))


def _call(provider, entry=ENTRY, exit_=EXIT):
    return EvaluationEngine._maybe_fetch_intraday_hold_period("AAPL", provider, entry, exit_)


class TestFetchedOnceAndKept:
    def test_second_cycle_makes_no_hourly_request(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 20, 10)  # four days after the exit: final
        provider = _CountingProvider(_hourly())
        first = _call(provider)
        assert len(provider.calls) == 1
        second = _call(provider)
        third = _call(_CountingProvider(exc=AssertionError("must not be asked")))
        assert len(provider.calls) == 1
        pd.testing.assert_frame_equal(first, second, check_freq=False)
        pd.testing.assert_frame_equal(first, third, check_freq=False)

    def test_the_request_covers_entry_to_today_not_a_fixed_30_days(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 20, 10)
        provider = _CountingProvider(_hourly())
        _call(provider)
        (_sym, lookback, interval), = provider.calls
        assert interval == "1h" and lookback == (4 + 2)  # 11-16 -> 11-20, two days' margin

    def test_unfinished_hold_is_not_stored(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 16, 16, 0)  # exit day, before the 16:30 cutoff
        provider = _CountingProvider(_hourly())
        _call(provider)
        _call(provider)
        assert len(provider.calls) == 2
        assert hwb.load("AAPL", ENTRY, EXIT) is None
        _pin(monkeypatch, 2026, 11, 16, 16, 45)  # after the cutoff: final, stored
        _call(provider)
        _call(provider)
        assert len(provider.calls) == 3

    def test_a_definite_answer_with_no_bar_in_the_hold_is_stored_as_empty(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 20, 10)
        # The frame spans the hold (bars before the entry and after the exit)
        # but has no bar inside it: a definite empty answer.
        frame = pd.concat([_hourly(start="2026-11-13 14:00", periods=3),
                           _hourly(start="2026-11-18 14:00", periods=3)])
        provider = _CountingProvider(frame)
        assert _call(provider) is None
        assert _call(provider) is None
        assert len(provider.calls) == 1
        assert hwb.load("AAPL", ENTRY, EXIT).empty


class TestCoverage:
    """Review round F6: a frame that does not span entry..exit is neither
    stored nor used (it would freeze a truncated hold forever)."""

    def test_a_frame_starting_after_the_entry_is_not_stored_or_used(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 20, 10)
        provider = _CountingProvider(_hourly(start="2026-11-16 17:00"))  # entry was 15:00
        assert _call(provider) is None
        assert hwb.load("AAPL", ENTRY, EXIT) is None
        assert _call(provider) is None  # latched like a failed fetch for the ET day
        assert len(provider.calls) == 1

    def test_a_frame_starting_after_the_exit_is_not_frozen_as_empty(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 20, 10)
        provider = _CountingProvider(_hourly(start="2026-11-18 14:00"))  # starts after the exit
        assert _call(provider) is None
        assert hwb.load("AAPL", ENTRY, EXIT) is None  # never frozen as "empty"
        _pin(monkeypatch, 2026, 11, 23, 10)  # next ET day: asked again
        provider.frame = _hourly()
        assert _call(provider) is not None
        assert len(provider.calls) == 2

    def test_a_frame_ending_before_the_exit_session_is_not_stored_or_used(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 20, 10)
        provider = _CountingProvider(_hourly(start="2026-11-13 14:00", periods=5))  # ends 11-13
        assert _call(provider) is None
        assert hwb.load("AAPL", ENTRY, EXIT) is None

    def test_coverage_rule(self):
        idx = _hourly_utc().index  # 2026-11-16 14:00 .. 21:00 naive UTC
        assert hwb.frame_covers_hold(idx, ENTRY, EXIT)
        assert hwb.frame_covers_hold(idx[2:], ENTRY + pd.Timedelta(days=1), EXIT + pd.Timedelta(days=1)) is False
        assert hwb.frame_covers_hold(idx[2:], ENTRY, EXIT) is False  # first bar 16:00 > entry 15:00
        assert hwb.frame_covers_hold(idx[:7], ENTRY, EXIT)  # last bar 20:00 == exit
        assert hwb.frame_covers_hold(idx[:3], ENTRY, EXIT) is False  # ends 16:00, exit 20:00
        nxt = pd.DatetimeIndex([idx[0], pd.Timestamp("2026-11-17 15:00")])
        assert hwb.frame_covers_hold(nxt, ENTRY, EXIT)  # a later ET date
        assert hwb.frame_covers_hold(idx[:0], ENTRY, EXIT) is False


class TestUnavailableNeverRefetched:
    def test_entry_older_than_the_hourly_window_is_never_requested(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 12, 20, 10)  # 34 days after the entry
        provider = _CountingProvider(_hourly())
        for _ in range(3):
            assert _call(provider) is None
        assert provider.calls == []

    def test_a_kept_hold_is_still_served_after_the_window_moves_on(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 20, 10)
        _call(_CountingProvider(_hourly()))
        _pin(monkeypatch, 2027, 3, 1, 10)
        out = _call(_CountingProvider(exc=AssertionError("must not be asked")))
        assert out is not None and not out.empty

    def test_a_failed_fetch_is_latched_for_the_et_day(self, enabled, monkeypatch):
        _pin(monkeypatch, 2026, 11, 20, 10)
        provider = _CountingProvider(exc=RuntimeError("FMP down"))
        assert _call(provider) is None
        assert _call(provider) is None
        assert len(provider.calls) == 1
        _pin(monkeypatch, 2026, 11, 23, 10)  # next ET day: retried once
        provider.exc, provider.frame = None, _hourly()
        assert _call(provider) is not None
        assert len(provider.calls) == 2


class TestCacheFile:
    def test_round_trip_keeps_values_and_nan(self):
        frame = _hourly(periods=3)
        frame.iloc[1, frame.columns.get_loc("Volume")] = float("nan")
        assert hwb.save("aapl", ENTRY, EXIT, frame, source="fmp")
        out = hwb.load("AAPL", ENTRY, EXIT)
        pd.testing.assert_frame_equal(out, frame, check_freq=False)

    def test_another_trade_is_a_miss_and_a_corrupt_file_is_a_miss(self):
        hwb.save("AAPL", ENTRY, EXIT, _hourly())
        assert hwb.load("AAPL", ENTRY, EXIT + pd.Timedelta(hours=1)) is None
        path = hwb._path(hwb._key("AAPL", ENTRY, EXIT))
        path.write_text("{not json", encoding="utf-8")
        assert hwb.load("AAPL", ENTRY, EXIT) is None

    def test_cache_dir_is_isolated_per_test(self, tmp_path):
        assert str(hwb.cache_dir()).startswith(str(tmp_path))


class TestFmpHourlyWindow:
    """``FMPProvider.get_intraday_bars(..., interval="1h")`` asks
    ``lookback_days`` calendar days, capped at ``FMP_HOURLY_HISTORY_DAYS``
    (it used to ask 30 days whatever the caller needed)."""

    @pytest.mark.parametrize("lookback, days", [(5, 5), (252, 30), (0, 1)])
    def test_window(self, monkeypatch, lookback, days):
        import data.market_data as md
        from data import fmp_client

        _pin(monkeypatch, 2026, 11, 20, 10)
        seen = {}

        def _intraday(symbol, interval, from_date=None, to_date=None, extended=False):
            seen.update(frm=from_date, to=to_date)
            return [{"date": "2026-11-19 10:30:00", "open": 1, "high": 1, "low": 1, "close": 1,
                     "volume": 1}]

        monkeypatch.setattr(fmp_client, "intraday", _intraday)
        md.FMPProvider(api_key="k").get_intraday_bars("AAPL", lookback_days=lookback, interval="1h")
        assert seen["to"] == "2026-11-20"
        assert pd.Timestamp(seen["to"]) - pd.Timestamp(seen["frm"]) == pd.Timedelta(days=days)
