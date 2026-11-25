"""Paper-ledger session clock: ``shared.market_hours.paper_session`` and its
NYSE calendar helpers. Fully offline (``holidays`` is local data)."""

from __future__ import annotations

import builtins
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from shared import market_hours as mh

_ET = ZoneInfo("America/New_York")


def _utc(y, mo, d, h, mi=0, s=0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=_ET).astimezone(timezone.utc)


def _boom(*_a, **_k):
    raise AssertionError("regular-session reader must not be called")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    # Default reading: the market is closed; individual tests override.
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: False)


class TestBoundaries:
    # 2026-11-30 is a normal Monday.
    @pytest.mark.parametrize("h,mi,s,expected", [
        (3, 59, 59, None),
        (4, 0, 0, "pre"),
        (9, 29, 59, "pre"),
        (16, 0, 0, "post"),
        (19, 59, 59, "post"),
        (20, 0, 0, None),
        (0, 0, 0, None),
    ])
    def test_normal_day(self, h, mi, s, expected):
        assert mh.paper_session(_utc(2026, 11, 30, h, mi, s), regular_open=False) == expected

    def test_regular_open_true(self):
        assert mh.paper_session(_utc(2026, 11, 30, 10), regular_open=True) == "regular"

    def test_regular_open_false_inside_rth_is_none(self):
        for h, mi in [(9, 30), (12, 0), (15, 59)]:
            assert mh.paper_session(_utc(2026, 11, 30, h, mi), regular_open=False) is None

    def test_naive_is_utc(self):
        naive = _utc(2026, 11, 30, 5).replace(tzinfo=None)
        assert mh.paper_session(naive, regular_open=False) == "pre"


class TestNonTradingDays:
    def test_weekend(self):
        assert mh.paper_session(_utc(2026, 11, 28, 5), regular_open=False) is None  # Sat
        assert mh.paper_session(_utc(2026, 11, 29, 17), regular_open=False) is None  # Sun

    def test_thanksgiving(self):
        assert mh.paper_session(_utc(2026, 11, 26, 5), regular_open=False) is None
        assert mh.paper_session(_utc(2026, 11, 26, 17), regular_open=False) is None


class TestHalfDay:
    # 2026-11-27, day after Thanksgiving: close 13:00.
    def test_post_starts_at_early_close(self):
        assert mh.paper_session(_utc(2026, 11, 27, 13, 0), regular_open=False) == "post"
        assert mh.paper_session(_utc(2026, 11, 27, 12, 59), regular_open=False) is None
        assert mh.paper_session(_utc(2026, 11, 27, 16, 59), regular_open=False) == "post"
        assert mh.paper_session(_utc(2026, 11, 27, 17, 0), regular_open=False) is None

    def test_pre_still_applies(self):
        assert mh.paper_session(_utc(2026, 11, 27, 4, 0), regular_open=False) == "pre"

    def test_regular_open_true_ignored_after_half_day_close(self):
        # The offline fallback reads open until 16:00 on a half day.
        assert mh.paper_session(_utc(2026, 11, 27, 14, 0), regular_open=True) == "post"
        assert mh.paper_session(_utc(2026, 11, 27, 13, 0), regular_open=True) == "post"
        assert mh.paper_session(_utc(2026, 11, 27, 17, 30), regular_open=True) is None
        assert mh.paper_session(_utc(2026, 11, 27, 12, 59), regular_open=True) == "regular"

    def test_regular_open_true_on_normal_day_after_13(self):
        assert mh.paper_session(_utc(2026, 11, 30, 14, 0), regular_open=True) == "regular"

    def test_lazy_reading_after_half_day_close(self, monkeypatch):
        monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
        assert mh.paper_session(_utc(2026, 11, 27, 15, 0)) == "post"


class TestDst:
    @pytest.mark.parametrize("day", [date(2026, 3, 6), date(2026, 3, 9),  # around spring forward (3-8)
                                     date(2026, 10, 30), date(2026, 11, 2)])  # around fall back (11-1)
    def test_et_wall_clock_holds(self, day):
        y, m, d = day.year, day.month, day.day
        assert mh.paper_session(_utc(y, m, d, 3, 59), regular_open=False) is None
        assert mh.paper_session(_utc(y, m, d, 4, 0), regular_open=False) == "pre"
        assert mh.paper_session(_utc(y, m, d, 16, 0), regular_open=False) == "post"
        assert mh.paper_session(_utc(y, m, d, 19, 59), regular_open=False) == "post"
        assert mh.paper_session(_utc(y, m, d, 20, 0), regular_open=False) is None


class TestLazyRegularLookup:
    def test_none_reads_module_global(self, monkeypatch):
        monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
        assert mh.paper_session(_utc(2026, 11, 30, 11)) == "regular"
        monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: False)
        assert mh.paper_session(_utc(2026, 11, 30, 11)) is None
        assert mh.paper_session(_utc(2026, 11, 30, 5)) == "pre"

    def test_explicit_reading_skips_lookup(self, monkeypatch):
        monkeypatch.setattr(mh, "is_us_market_open_now", _boom)
        assert mh.paper_session(_utc(2026, 11, 30, 5), regular_open=False) == "pre"


class TestCalendar:
    @pytest.mark.parametrize("d,expected", [
        (date(2025, 7, 3), True), (date(2025, 11, 28), True), (date(2025, 12, 24), True),
        (date(2026, 7, 3), False),   # observed July 4 holiday
        (date(2026, 11, 27), True), (date(2026, 12, 24), True),
        (date(2027, 7, 2), False),   # not an early close under the stated rules
        (date(2027, 11, 26), True),
        (date(2027, 12, 24), False),  # Christmas observed holiday
        (date(2028, 7, 3), True), (date(2028, 11, 24), True),
        (date(2028, 12, 24), False),  # Sunday
        (date(2026, 11, 20), False),  # a Friday that is not after Thanksgiving
        (date(2026, 11, 30), False),
    ])
    def test_early_close(self, d, expected):
        assert mh.nyse_early_close(d) is expected

    def test_trading_day(self):
        assert mh.is_nyse_trading_day(date(2026, 11, 30)) is True
        assert mh.is_nyse_trading_day(date(2026, 11, 26)) is False
        assert mh.is_nyse_trading_day(date(2026, 11, 28)) is False


class TestSessionWindow:
    def test_normal_day(self):
        now = _utc(2026, 11, 30, 7)
        assert mh.paper_session_window(now, "pre") == (_utc(2026, 11, 30, 4), _utc(2026, 11, 30, 9, 30))
        assert mh.paper_session_window(now, "post") == (_utc(2026, 11, 30, 16), _utc(2026, 11, 30, 20))
        # UTC values in winter (EST, UTC-5)
        start, end = mh.paper_session_window(now, "pre")
        assert start == datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        assert end == datetime(2026, 11, 30, 14, 30, tzinfo=timezone.utc)

    def test_half_day(self):
        now = _utc(2026, 11, 27, 14)
        assert mh.paper_session_window(now, "post") == (_utc(2026, 11, 27, 13), _utc(2026, 11, 27, 17))
        assert mh.paper_session_window(now, "pre") == (_utc(2026, 11, 27, 4), _utc(2026, 11, 27, 9, 30))

    def test_dst(self):
        # Summer (EDT, UTC-4): 04:00 ET is 08:00 UTC.
        start, end = mh.paper_session_window(_utc(2026, 7, 15, 5), "pre")
        assert start == datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
        assert end == datetime(2026, 7, 15, 13, 30, tzinfo=timezone.utc)
        # Day after spring forward / fall back keeps the ET wall clock.
        assert mh.paper_session_window(_utc(2026, 3, 9, 5), "pre")[0] == datetime(2026, 3, 9, 8, 0, tzinfo=timezone.utc)
        assert mh.paper_session_window(_utc(2026, 11, 2, 17), "post") == (
            datetime(2026, 11, 2, 21, 0, tzinfo=timezone.utc), datetime(2026, 11, 3, 1, 0, tzinfo=timezone.utc))

    def test_window_is_today_in_et(self):
        # 21:00 ET is already the next UTC day; the window is still that ET date's.
        assert mh.paper_session_window(_utc(2026, 11, 30, 21), "post") == (
            _utc(2026, 11, 30, 16), _utc(2026, 11, 30, 20))

    @pytest.mark.parametrize("d", [(2026, 11, 26), (2026, 11, 28), (2026, 12, 25)])  # holiday, Sat, Christmas
    def test_non_trading_day_is_none(self, d):
        assert mh.paper_session_window(_utc(*d, 7), "pre") is None
        assert mh.paper_session_window(_utc(*d, 17), "post") is None

    @pytest.mark.parametrize("session", [None, "regular", "overnight", "PRE"])
    def test_other_sessions_none(self, session):
        assert mh.paper_session_window(_utc(2026, 11, 30, 7), session) is None

    def test_naive_is_utc(self):
        naive = _utc(2026, 11, 30, 7).replace(tzinfo=None)
        assert mh.paper_session_window(naive, "pre") == mh.paper_session_window(_utc(2026, 11, 30, 7), "pre")


class TestCalendarCache:
    def test_built_once(self):
        mh._nyse_calendar_cached.cache_clear()
        a = mh._nyse_calendar()
        assert a is not None and mh._nyse_calendar() is a
        assert mh._nyse_calendar_cached.cache_info().currsize == 1


class TestHolidaysUnavailable:
    @pytest.fixture
    def no_holidays(self, monkeypatch):
        real_import = builtins.__import__

        def fake(name, *a, **k):
            if name == "holidays":
                raise ImportError("holidays unavailable")
            return real_import(name, *a, **k)

        # The calendar is cached per process: clear it so the simulated
        # missing package is actually seen (a failed build is never cached).
        mh._nyse_calendar_cached.cache_clear()
        monkeypatch.setattr(builtins, "__import__", fake)
        yield
        mh._nyse_calendar_cached.cache_clear()

    def test_failed_build_not_cached(self, no_holidays):
        assert mh._nyse_calendar() is None
        assert mh._nyse_calendar_cached.cache_info().currsize == 0

    def test_window_none(self, no_holidays):
        assert mh.paper_session_window(_utc(2026, 11, 30, 7), "pre") is None
        assert mh.paper_session_window(_utc(2026, 11, 30, 17), "post") is None

    def test_helpers_none(self, no_holidays):
        assert mh.is_nyse_trading_day(date(2026, 11, 30)) is None
        assert mh.nyse_early_close(date(2026, 11, 30)) is None

    def test_session_fails_closed(self, no_holidays):
        assert mh.paper_session(_utc(2026, 11, 30, 5), regular_open=False) is None
        assert mh.paper_session(_utc(2026, 11, 30, 17), regular_open=False) is None

    def test_regular_still_regular(self, no_holidays):
        assert mh.paper_session(_utc(2026, 11, 30, 11), regular_open=True) == "regular"


class TestUnknownEarlyCloseReading:
    """A trading day whose early-close reading is unknown gives no "post"
    (fail closed), while the calendar itself still says it is a trading day."""

    def test_post_close_time_is_none(self, monkeypatch):
        monkeypatch.setattr(mh, "nyse_early_close", lambda d: None)
        for h, mi in [(13, 30), (16, 0), (17, 0), (19, 59)]:
            assert mh.paper_session(_utc(2026, 11, 30, h, mi), regular_open=False) is None

    def test_pre_unaffected(self, monkeypatch):
        monkeypatch.setattr(mh, "nyse_early_close", lambda d: None)
        assert mh.paper_session(_utc(2026, 11, 30, 5), regular_open=False) == "pre"
        assert mh.paper_session_window(_utc(2026, 11, 30, 17), "post") is None
