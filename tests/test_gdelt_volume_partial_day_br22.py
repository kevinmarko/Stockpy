"""br-22 A4: a day with any invalid sub-daily point is a gap, never a partial sum."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

from data.sentiment_sources import GDELTVolumeSource, reset_gdelt_rate_limiter
from tests.test_batch_review_21_fixes import _volume_resp


def _counts(points):
    reset_gdelt_rate_limiter()
    with patch("data.sentiment_sources.requests.get", return_value=_volume_resp(points)):
        return GDELTVolumeSource().fetch_daily_counts(
            query="q", since=datetime(2026, 7, 19, tzinfo=timezone.utc),
            until=datetime(2026, 7, 21, tzinfo=timezone.utc),
        )


def test_day_with_one_missing_value_point_is_dropped_not_summed_partially():
    out = _counts([
        {"date": "20260720000000", "value": 4.0},
        {"date": "20260720120000"},
        {"date": "20260719000000", "value": 2.0},
    ])
    assert out == {"2026-07-19": 2.0}


def test_day_with_non_finite_or_non_numeric_point_is_dropped():
    out = _counts([
        {"date": "20260719000000", "value": 1.0},
        {"date": "20260719060000", "value": "inf"},
        {"date": "20260720000000", "value": 3.0},
        {"date": "20260720060000", "value": "n/a"},
    ])
    assert out == {}


def test_point_with_unparseable_date_is_still_just_skipped():
    out = _counts([
        {"date": "garbage", "value": 9.0},
        {"date": "20260719000000", "value": 2.0},
        {"date": "20260719120000", "value": 3.0},
    ])
    assert out == {"2026-07-19": 5.0}
