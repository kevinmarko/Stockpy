"""Forecast Backfill CPCV purge windows end h TRADING days later.

The backfill's meta-labels are ``prices.shift(-h) / prices - 1`` on daily
bars: h trading rows ahead. Both CPCV callers (``ForecastBackfillPipeline``
step 5 and ``compute_backfill_cpcv_metrics``) set each event's end to
``date + Timedelta(days=h)`` -- h CALENDAR days, ~30% short for a 30-day
label (~42 calendar days) -- so training rows whose labels overlapped the
test window survived the purge. ``trading_day_event_ends`` fixes both.
"""

import numpy as np
import pandas as pd
import pytest

from ml.forecast_backfill_registry_bridge import trading_day_event_ends


def _calendar():
    # Two weeks of trading days with a Monday holiday (2024-01-15, MLK Day).
    days = pd.bdate_range("2024-01-08", "2024-01-26")
    return days[days != pd.Timestamp("2024-01-15")]


def test_end_is_h_trading_rows_later_skipping_weekends_and_holidays():
    cal = _calendar()
    ends = trading_day_event_ends(pd.DatetimeIndex(["2024-01-11"]), 3, cal)
    # Thu 11 -> Fri 12 (1), [Mon 15 holiday], Tue 16 (2), Wed 17 (3).
    assert ends.iloc[0] == pd.Timestamp("2024-01-17")
    # The old calendar-day end would be Sun 2024-01-14: three trading days short.
    assert pd.Timestamp("2024-01-11") + pd.Timedelta(days=3) < ends.iloc[0]


def test_repeated_dates_keep_their_order_and_index():
    cal = _calendar()
    dates = pd.DatetimeIndex(["2024-01-09", "2024-01-09", "2024-01-08"])
    ends = trading_day_event_ends(dates, 1, cal)
    assert list(ends.index) == list(dates)
    assert list(ends) == [pd.Timestamp("2024-01-10")] * 2 + [pd.Timestamp("2024-01-09")]


def test_past_the_last_bar_extends_by_business_days():
    cal = _calendar()  # last bar Fri 2024-01-26
    ends = trading_day_event_ends(pd.DatetimeIndex(["2024-01-25"]), 3, cal)
    # 25 -> 26 is one row; two more business days -> Tue 2024-01-30.
    assert ends.iloc[0] == pd.Timestamp("2024-01-30")


def test_without_a_calendar_the_bound_is_conservative():
    d = pd.DatetimeIndex(["2024-01-11"])
    cal = _calendar()
    exact = trading_day_event_ends(d, 3, cal).iloc[0]
    approx = trading_day_event_ends(d, 3, None).iloc[0]
    # Over-purging is safe; under-purging leaks.
    assert approx >= exact


@pytest.mark.parametrize("h", [10, 30, 60, 90])
def test_conservative_bound_covers_a_year_of_real_holidays(h):
    # 2024 NYSE-style calendar: business days minus 9 market holidays.
    holidays = pd.DatetimeIndex([
        "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27",
        "2024-06-19", "2024-07-04", "2024-09-02", "2024-11-28", "2024-12-25",
    ])
    cal = pd.bdate_range("2024-01-02", "2025-06-30")
    cal = cal[~cal.isin(holidays)]
    dates = cal[:150]
    exact = trading_day_event_ends(dates, h, cal)
    approx = trading_day_event_ends(dates, h, None)
    assert (approx.to_numpy() >= exact.to_numpy()).all()


def test_bridge_declares_horizon_and_trading_day_purge(monkeypatch):
    import validation.metrics as vm
    from ml import forecast_backfill_registry_bridge as bridge

    captured = {}

    def _fake(**kwargs):
        captured.update(kwargs)
        return {"paths": []}

    monkeypatch.setattr(vm, "run_cpcv_evaluation", _fake)
    cal = pd.bdate_range("2023-01-02", periods=400)
    dates = pd.Series(np.repeat(cal[:200:2].values, 2))  # events every 2 trading days
    n = len(dates)
    rng = np.random.default_rng(0)
    X = pd.DataFrame({"f": rng.normal(size=n)})
    bridge.compute_backfill_cpcv_metrics(
        X=X, signal_sign=pd.Series(np.ones(n)), target=pd.Series(rng.integers(0, 2, n)),
        dates=dates, horizon_days=30, min_events=10, trading_index=cal,
    )
    assert captured["return_horizon_days"] == 30
    assert captured["sampling_step_days"] == pytest.approx(2.0)
    assert captured["freq"] == pytest.approx(252 / 30)
    t1 = captured["t1"]
    first = pd.Timestamp(cal[0])
    assert t1.loc[first] == cal[30]  # 30 trading rows later, not 30 calendar days
