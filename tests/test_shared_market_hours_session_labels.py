"""``shared.market_hours.classify_paper_session``: the display label for when a
past paper order or trade was stamped. Fully offline (``holidays`` is local data;
the regular-session reading is the no-network ``offline_us_market_open``)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from shared import market_hours as mh

_ET = ZoneInfo("America/New_York")


def _utc(y, mo, d, h, mi=0, s=0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=_ET).astimezone(timezone.utc)


@pytest.fixture(autouse=True)
def _no_live_market_reader(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("a historical label must not read the live (network) market clock")

    monkeypatch.setattr(mh, "is_us_market_open_now", boom)


class TestNormalDay:
    # 2026-11-30 is a normal Monday.
    @pytest.mark.parametrize("h,mi,s,expected", [
        (3, 59, 59, "closed"),
        (4, 0, 0, "pre"),
        (9, 29, 59, "pre"),
        (9, 30, 0, "regular"),
        (15, 59, 59, "regular"),
        (16, 0, 1, "post"),
        (19, 59, 59, "post"),
        (20, 0, 0, "closed"),
        (23, 30, 0, "closed"),
    ])
    def test_windows(self, h, mi, s, expected):
        assert mh.classify_paper_session(_utc(2026, 11, 30, h, mi, s)) == expected


class TestCalendar:
    def test_weekend_is_closed(self):
        assert mh.classify_paper_session(_utc(2026, 11, 28, 10)) == "closed"  # Saturday

    def test_holiday_is_closed_even_in_regular_hours(self):
        assert mh.classify_paper_session(_utc(2026, 11, 26, 11)) == "closed"  # Thanksgiving

    def test_half_day_after_13_is_post_not_regular(self):
        # 2026-11-27, the day after Thanksgiving, closes at 13:00 ET.
        assert mh.classify_paper_session(_utc(2026, 11, 27, 12, 59)) == "regular"
        assert mh.classify_paper_session(_utc(2026, 11, 27, 13, 30)) == "post"
        assert mh.classify_paper_session(_utc(2026, 11, 27, 17, 0)) == "closed"

    def test_unknown_calendar_is_none_never_regular(self, monkeypatch):
        monkeypatch.setattr(mh, "_nyse_calendar", lambda: None)
        monkeypatch.setattr(mh, "offline_us_market_open", lambda now: False)
        assert mh.classify_paper_session(_utc(2026, 11, 30, 5)) is None
        assert mh.classify_paper_session(_utc(2026, 11, 30, 22)) is None


class TestInputs:
    def test_iso_strings_naive_and_z(self):
        assert mh.classify_paper_session("2026-11-30T13:12:00Z") == "pre"  # 08:12 ET
        assert mh.classify_paper_session("2026-11-30T21:40:00+00:00") == "post"  # 16:40 ET
        assert mh.classify_paper_session(datetime(2026, 11, 30, 15, 0)) == "regular"  # naive = UTC, 10:00 ET

    def test_pandas_timestamp(self):
        assert mh.classify_paper_session(pd.Timestamp("2026-11-30T15:00:00Z")) == "regular"

    @pytest.mark.parametrize("bad", [None, "", "   ", "not a date", 12345, pd.NaT])
    def test_missing_or_unparseable_is_none(self, bad):
        assert mh.classify_paper_session(bad) is None

    def test_never_raises(self, monkeypatch):
        def explode(*_a, **_k):
            raise RuntimeError("calendar broke")

        monkeypatch.setattr(mh, "paper_session", explode)
        assert mh.classify_paper_session(_utc(2026, 11, 30, 10)) is None
