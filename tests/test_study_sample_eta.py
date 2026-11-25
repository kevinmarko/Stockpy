"""Tests for ``shared/study_sample_eta.py::project_eta`` (Rule Tests sample size and ETA, backlog F1).

The rate/ETA math: zero, few and many entries, a stalled study, the lag window,
the hard-stop flag, and that an unmeasurable input is a reason, never a date.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from shared.study_sample_eta import ETA_FIELDS, MIN_ENTRIES_FOR_RATE, project_eta

TODAY = date(2026, 12, 30)
START = date(2026, 11, 1)


def _days_back(*offsets):
    return [TODAY - timedelta(days=o) for o in offsets]


def test_shape_is_always_every_field():
    for kwargs in (dict(n=None, planned_n=100), dict(n=3, planned_n=None), dict(n=10, planned_n=100)):
        out = project_eta([], today=TODAY, **kwargs)
        assert tuple(sorted(out)) == tuple(sorted(ETA_FIELDS))


def test_many_entries_projects_a_date_at_the_trailing_rate():
    # 14 entries in the last 28 days -> 0.5 a day; 40 of 100 done -> 120 days.
    dates = _days_back(*range(0, 28, 2)) + _days_back(40, 45)  # the two old ones are outside the window
    out = project_eta(dates, n=40, planned_n=100, today=TODAY, start=START)
    assert out["window_entries"] == 14 and out["window_days"] == 28
    assert out["rate_per_week"] == pytest.approx(3.5)
    assert out["eta_date"] == (TODAY + timedelta(days=120)).isoformat()
    assert out["eta_unavailable_reason"] is None
    assert out["progress"] == pytest.approx(0.4) and out["reached"] is False


def test_eta_rounds_up_to_a_whole_day():
    dates = _days_back(1, 2, 3, 4, 5, 6)  # 6 in 28 days
    out = project_eta(dates, n=6, planned_n=10, today=TODAY, start=START)
    assert out["eta_date"] == (TODAY + timedelta(days=math.ceil(4 / (6 / 28)))).isoformat()


def test_zero_entries_is_unavailable_never_a_date():
    out = project_eta([], n=0, planned_n=100, today=TODAY, start=START)
    assert out["eta_date"] is None and out["window_entries"] == 0
    assert out["rate_per_week"] == 0.0
    assert "rate is 0" in out["eta_unavailable_reason"]
    assert out["progress"] == 0.0  # a real, measured 0 of 100


@pytest.mark.parametrize("k", range(1, MIN_ENTRIES_FOR_RATE))
def test_few_entries_is_unavailable(k):
    out = project_eta(_days_back(*range(k)), n=k, planned_n=100, today=TODAY, start=START)
    assert out["eta_date"] is None and out["window_entries"] == k
    assert out["eta_unavailable_reason"] == (
        f"too few entries to project a date: {k} in the last 28 days, fewer than {MIN_ENTRIES_FOR_RATE}")
    assert out["rate_per_week"] is not None  # the observed rate is still reported


def test_exactly_the_minimum_projects():
    out = project_eta(_days_back(*range(MIN_ENTRIES_FOR_RATE)), n=MIN_ENTRIES_FOR_RATE, planned_n=100,
                      today=TODAY, start=START)
    assert out["eta_date"] is not None


def test_stalled_study_is_unavailable_with_its_own_reason():
    # 20 entries, all more than 28 days ago: the study stalled.
    out = project_eta(_days_back(*range(40, 60)), n=20, planned_n=100, today=TODAY, start=START)
    assert out["eta_date"] is None and out["window_entries"] == 0
    assert out["eta_unavailable_reason"].startswith("stalled")


def test_reached_has_no_date_and_no_reason():
    out = project_eta(_days_back(1, 2), n=100, planned_n=100, today=TODAY, start=START)
    assert out["reached"] is True and out["eta_date"] is None and out["eta_unavailable_reason"] is None
    assert out["progress"] == 1.0


def test_unknown_n_or_planned_n_is_a_reason_not_a_zero():
    a = project_eta(_days_back(1), n=None, planned_n=100, today=TODAY)
    assert a["n"] is None and a["progress"] is None and a["reached"] is None
    assert "count unavailable" in a["eta_unavailable_reason"]
    b = project_eta(_days_back(1), n=5, planned_n=None, today=TODAY)
    assert b["planned_n"] is None and b["progress"] is None and "no planned n" in b["eta_unavailable_reason"]
    for bad in (float("nan"), -1, 2.5, True, "x"):
        assert project_eta([], n=bad, planned_n=100, today=TODAY)["n"] is None


def test_unreadable_dates_are_unavailable():
    out = project_eta(None, n=10, planned_n=100, today=TODAY, start=START)
    assert out["eta_date"] is None and "dates unavailable" in out["eta_unavailable_reason"]


def test_window_is_shortened_to_the_time_since_start():
    start = TODAY - timedelta(days=6)  # 7 days including the start day
    out = project_eta(_days_back(*range(7)), n=7, planned_n=14, today=TODAY, start=start)
    assert out["window_days"] == 7 and out["window_start"] == start.isoformat()
    assert out["eta_date"] == (TODAY + timedelta(days=7)).isoformat()


def test_one_day_window_reason_is_singular():
    out = project_eta([TODAY], n=1, planned_n=60, today=TODAY, unit="sessions", start=TODAY)
    assert out["eta_unavailable_reason"] == "too few sessions to project a date: 1 in the last 1 day, fewer than 5"


def test_study_starting_today_has_one_day_of_window():
    out = project_eta([TODAY] * 5, n=5, planned_n=10, today=TODAY, start=TODAY)
    assert out["window_days"] == 1 and out["eta_date"] == (TODAY + timedelta(days=1)).isoformat()


def test_lag_moves_the_window_back():
    # Units resolve 15 days late: the 15 days before today are not a slowdown.
    dates = _days_back(*range(15, 43, 2))  # 14 in (today-43, today-15]
    lagged = project_eta(dates, n=14, planned_n=100, today=TODAY, start=START, lag_days=15)
    assert lagged["window_end"] == (TODAY - timedelta(days=15)).isoformat()
    assert lagged["window_entries"] == 14 and lagged["eta_date"] is not None
    plain = project_eta(dates, n=14, planned_n=100, today=TODAY, start=START)
    assert plain["window_entries"] < 14


def test_after_hard_stop_flag():
    dates = _days_back(*range(5))
    late = project_eta(dates, n=5, planned_n=100, today=TODAY, start=START, hard_stop=TODAY + timedelta(days=30))
    assert late["after_hard_stop"] is True and late["hard_stop_date"] == (TODAY + timedelta(days=30)).isoformat()
    soon = project_eta(dates, n=95, planned_n=100, today=TODAY, start=START, hard_stop=TODAY + timedelta(days=300))
    assert soon["after_hard_stop"] is False
    assert project_eta(dates, n=95, planned_n=100, today=TODAY, start=START)["after_hard_stop"] is None


def test_garbage_dates_are_skipped_and_counted():
    out = project_eta(["2026-12-29", "nope", None, TODAY], n=2, planned_n=10, today=TODAY, start=START)
    assert out["unparsed_dates"] == 2 and out["window_entries"] == 2


def test_no_outcome_field_can_appear():
    out = project_eta(_days_back(*range(10)), n=10, planned_n=100, today=TODAY, start=START)
    for word in ("mean", "diff", "p_value", "verdict", "lower_bound", "return", "pnl", "se"):
        assert not any(word == k or k.startswith(word + "_") for k in out), word
