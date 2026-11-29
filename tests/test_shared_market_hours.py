"""
tests/test_shared_market_hours.py -- US market-hours helpers
============================================================
Covers ``shared/market_hours.py``: RTH / extended-hours detection,
``is_automatic_run_gated`` (the daemon's automatic-run window gate) and the
holiday-aware, FMP-backed ``is_us_market_open_now`` used before order
submission.

These helpers lived in ``engine/advisory_agent.py`` (main.py's ``--agent``
loop) until shrink step 5.5 archived the agent loop and moved them here; the
tests moved with them unchanged apart from the import path. Fully offline.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from shared.market_hours import (
    is_automatic_run_gated,
    is_extended_hours,
    is_us_market_open,
)


def _et(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    """Construct a UTC datetime that maps to the given America/New_York wall-clock.

    We compute it by going through ZoneInfo so DST is correctly respected.
    """
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    local = datetime(year, month, day, hour, minute, tzinfo=et)
    return local.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Market-hours detection
# ---------------------------------------------------------------------------


class TestMarketHours:
    def test_rth_open_at_0930_et(self):
        # Pick a known weekday: 2025-06-30 is a Monday.
        # 09:30 ET = 13:30 UTC during DST.
        assert is_us_market_open(_et(2025, 6, 30, 9, 30)) is True

    def test_rth_close_at_1600_et(self):
        assert is_us_market_open(_et(2025, 6, 30, 16, 0)) is True

    def test_rth_just_before_open(self):
        assert is_us_market_open(_et(2025, 6, 30, 9, 29)) is False

    def test_rth_just_after_close(self):
        assert is_us_market_open(_et(2025, 6, 30, 16, 1)) is False

    def test_weekend_is_closed(self):
        # 2025-06-28 is a Saturday.
        assert is_us_market_open(_et(2025, 6, 28, 12, 0)) is False

    def test_sunday_is_closed(self):
        # 2025-06-29 is a Sunday.
        assert is_us_market_open(_et(2025, 6, 29, 12, 0)) is False

    def test_naive_datetime_is_promoted_to_utc(self):
        # A naive datetime at 14:00 UTC = 10:00 ET on a Monday → open.
        naive = datetime(2025, 6, 30, 14, 0)
        assert is_us_market_open(naive) is True

    def test_extended_hours_includes_premarket(self):
        # 07:00 ET on a Monday → extended hours yes, RTH no.
        t = _et(2025, 6, 30, 7, 0)
        assert is_extended_hours(t) is True
        assert is_us_market_open(t) is False

    def test_extended_hours_excludes_overnight(self):
        # 03:00 ET on a Monday → before extended hours window.
        t = _et(2025, 6, 30, 3, 0)
        assert is_extended_hours(t) is False

    def test_extended_hours_excludes_weekend(self):
        t = _et(2025, 6, 28, 12, 0)
        assert is_extended_hours(t) is False


class TestIsAutomaticRunGated:
    """is_automatic_run_gated -- the single shared predicate
    desktop/daemon_runtime.py calls instead of re-deriving
    `extended_hours_only and not is_extended_hours(now)`."""

    def test_gated_when_enabled_and_outside_window(self):
        t = _et(2025, 6, 30, 3, 0)  # 3am ET Monday -- outside the window
        assert is_automatic_run_gated(t, extended_hours_only=True) is True

    def test_not_gated_when_enabled_and_inside_window(self):
        t = _et(2025, 6, 30, 12, 0)  # noon ET Monday -- inside the window
        assert is_automatic_run_gated(t, extended_hours_only=True) is False

    def test_never_gated_when_disabled(self):
        t = _et(2025, 6, 30, 3, 0)  # outside the window, but the flag is off
        assert is_automatic_run_gated(t, extended_hours_only=False) is False


# ---------------------------------------------------------------------------
# is_us_market_open_now -- holiday/early-close aware gate for order submission
# ---------------------------------------------------------------------------


class TestIsUsMarketOpenNow:
    @staticmethod
    def _utc(y, mo, d, h, mi):
        from zoneinfo import ZoneInfo
        return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)

    @pytest.fixture(autouse=True)
    def _fresh_cache(self):
        import shared.market_hours as aa
        aa.reset_market_open_cache()
        yield
        aa.reset_market_open_cache()

    def test_fmp_closed_on_a_weekday_counts_as_closed(self, monkeypatch):
        import shared.market_hours as aa
        monkeypatch.setattr(aa, "_fmp_market_is_open", lambda: False)
        assert aa.is_us_market_open_now(self._utc(2026, 10, 2, 11, 0)) is False

    def test_fmp_open_counts_as_open(self, monkeypatch):
        import shared.market_hours as aa
        monkeypatch.setattr(aa, "_fmp_market_is_open", lambda: True)
        assert aa.is_us_market_open_now(self._utc(2026, 10, 2, 11, 0)) is True

    @pytest.mark.parametrize("day", [(2026, 11, 26), (2026, 12, 25)])
    def test_fallback_is_closed_on_nyse_holidays(self, monkeypatch, day):
        import shared.market_hours as aa
        monkeypatch.setattr(aa, "_fmp_market_is_open", lambda: None)
        assert aa.is_us_market_open_now(self._utc(*day, 11, 0)) is False

    def test_fallback_open_on_a_normal_weekday_in_hours(self, monkeypatch):
        import shared.market_hours as aa
        monkeypatch.setattr(aa, "_fmp_market_is_open", lambda: None)
        assert aa.is_us_market_open_now(self._utc(2026, 10, 2, 11, 0)) is True

    def test_cache_holds_one_atomic_entry(self, monkeypatch):
        # (at, value) is stored and read as ONE tuple, so a concurrent reader
        # never pairs one call's timestamp with another call's value.
        import shared.market_hours as aa
        monkeypatch.setattr(aa, "_fmp_market_is_open", lambda: True)
        t0 = self._utc(2026, 10, 2, 11, 0)
        assert aa._MARKET_OPEN_CACHE == {"entry": None}
        aa.is_us_market_open_now(t0)
        assert aa._MARKET_OPEN_CACHE == {"entry": (t0, True)}
        aa.reset_market_open_cache()
        assert aa._MARKET_OPEN_CACHE == {"entry": None}

    def test_answer_is_cached_for_sixty_seconds(self, monkeypatch):
        import shared.market_hours as aa
        calls = []
        monkeypatch.setattr(aa, "_fmp_market_is_open", lambda: calls.append(1) or True)
        t0 = self._utc(2026, 10, 2, 11, 0)
        aa.is_us_market_open_now(t0)
        aa.is_us_market_open_now(t0 + timedelta(seconds=30))
        assert len(calls) == 1
        aa.is_us_market_open_now(t0 + timedelta(seconds=61))
        assert len(calls) == 2

    def test_fmp_payload_parsing(self, monkeypatch):
        import shared.market_hours as aa
        monkeypatch.setattr("data.fmp_client.exchange_market_hours",
                            lambda exchange="NASDAQ": [{"exchange": "NASDAQ", "isMarketOpen": False}])
        assert aa._fmp_market_is_open() is False
        monkeypatch.setattr("data.fmp_client.exchange_market_hours",
                            lambda exchange="NASDAQ": [{"exchange": "NASDAQ"}])
        assert aa._fmp_market_is_open() is None


class TestHasRegularSessionClosed:
    """``has_regular_session_closed``: ET clock at/after 16:00 on that ET date
    (used by macro_engine to drop today's partial SPY bar from the calibrated
    HMM reading)."""

    def test_before_and_at_close(self):
        from shared.market_hours import has_regular_session_closed
        assert not has_regular_session_closed(_et(2026, 11, 20, 9, 0))
        assert not has_regular_session_closed(_et(2026, 11, 20, 15, 59))
        assert has_regular_session_closed(_et(2026, 11, 20, 16, 0))
        assert has_regular_session_closed(_et(2026, 11, 20, 23, 0))

    def test_dst_and_naive_utc(self):
        from shared.market_hours import has_regular_session_closed
        # July (EDT, UTC-4): 16:00 ET == 20:00 UTC.
        assert not has_regular_session_closed(datetime(2026, 7, 15, 19, 59))
        assert has_regular_session_closed(datetime(2026, 7, 15, 20, 0, tzinfo=timezone.utc))
        # Just after ET midnight the new ET date's close has not happened yet.
        assert not has_regular_session_closed(_et(2026, 11, 21, 0, 30))


class TestLastCompletedSessionOpen:
    """``last_completed_session_open``: the 09:30 ET open of the latest NYSE
    session whose 16:00 close has passed (the frozen-quote cutoff for
    ``pilots/price_provider.get_latest_prices``)."""

    def test_mid_session_points_at_previous_session(self):
        from shared.market_hours import last_completed_session_open
        assert last_completed_session_open(_et(2026, 11, 20, 11, 0)) == _et(2026, 11, 19, 9, 30)

    def test_after_close_points_at_today(self):
        from shared.market_hours import last_completed_session_open
        assert last_completed_session_open(_et(2026, 11, 20, 16, 0)) == _et(2026, 11, 20, 9, 30)

    def test_weekend_and_holiday_are_skipped(self):
        from shared.market_hours import last_completed_session_open
        # Saturday and Sunday -> Friday.
        assert last_completed_session_open(_et(2026, 11, 22, 12, 0)) == _et(2026, 11, 20, 9, 30)
        # Thanksgiving 2026-11-26 (NYSE closed) -> Wednesday.
        assert last_completed_session_open(_et(2026, 11, 26, 18, 0)) == _et(2026, 11, 25, 9, 30)
        # Monday before the open -> the previous Friday.
        assert last_completed_session_open(_et(2026, 11, 23, 8, 0)) == _et(2026, 11, 20, 9, 30)


class TestNyseSessionAfter:
    """``nyse_session_after``: rule study S5's time-stop clock (D2 S5 PR 1).
    ``d`` is session 0; each later NYSE trading day counts one session (a half
    day counts as one); an unknown calendar is None, never a weekday count."""

    def test_counts_trading_days_skipping_weekends_and_holidays(self):
        from datetime import date

        from shared.market_hours import nyse_session_after
        wed = date(2026, 11, 25)  # the day before Thanksgiving
        assert nyse_session_after(wed, 0) == wed
        assert nyse_session_after(wed, 1) == date(2026, 11, 27), "Thanksgiving skipped, the half day counts"
        assert nyse_session_after(wed, 2) == date(2026, 11, 30), "the weekend skipped"
        assert nyse_session_after(wed, 20) == date(2026, 12, 24)
        assert nyse_session_after(date(2026, 12, 1), 20) == date(2026, 12, 30), "Christmas skipped"
        # A Saturday's next session is Monday.
        assert nyse_session_after(date(2026, 11, 28), 1) == date(2026, 11, 30)

    def test_matches_a_hand_count_over_a_year(self):
        from datetime import date

        from shared.market_hours import is_nyse_trading_day, nyse_session_after
        d0 = date(2026, 12, 18)
        days, d = [], d0
        while len(days) < 60:
            d += timedelta(days=1)
            if is_nyse_trading_day(d):
                days.append(d)
        for n in (1, 5, 20, 60):
            assert nyse_session_after(d0, n) == days[n - 1]
        assert date(2027, 1, 1) not in days, "New Year's Day"

    @pytest.mark.parametrize("n", [-1, 1.0, "20", None, True])
    def test_rejects_a_bad_count(self, n):
        from datetime import date

        from shared.market_hours import nyse_session_after
        assert nyse_session_after(date(2026, 12, 1), n) is None

    def test_unknown_calendar_is_none(self, monkeypatch):
        from datetime import date

        import shared.market_hours as mh
        monkeypatch.setattr(mh, "is_nyse_trading_day", lambda d: None)
        assert mh.nyse_session_after(date(2026, 12, 1), 20) is None
        assert mh.nyse_session_after(date(2026, 12, 1), 0) == date(2026, 12, 1)

    def test_bounded_scan(self, monkeypatch):
        from datetime import date

        import shared.market_hours as mh
        calls = []
        monkeypatch.setattr(mh, "is_nyse_trading_day", lambda d: calls.append(d) or False)
        assert mh.nyse_session_after(date(2026, 12, 1), 20) is None
        assert len(calls) == 2 * 20 + 30

    def test_accepts_a_datetime(self):
        from datetime import date

        from shared.market_hours import nyse_session_after
        assert nyse_session_after(datetime(2026, 12, 1, 23, 0), 1) == date(2026, 12, 2)
