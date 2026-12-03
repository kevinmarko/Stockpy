"""``data/split_basis.py``: the one rule that decides whether a price-dependent
fundamentals payload may be restamped to today's price (batch review 17 br009).

Offline: the split calendar is replaced by a fake ``splits_between``.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from data import split_basis as sb
from data import split_calendar as sc

NOW = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)            # 10:00 ET, 2026-12-03
PRE_OPEN = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)       # 08:00 ET, 2026-12-01
POST_OPEN = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)      # 11:00 ET, 2026-12-01


@pytest.fixture
def calendar(monkeypatch):
    state = {"answer": [], "calls": []}

    def _fake(symbol, start, end, *, allow_fetch):
        state["calls"].append((symbol, start, end, allow_fetch))
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(sc, "splits_between", _fake)
    return state


def _check(as_of=POST_OPEN, a=100.0, n=100.0, allow_fetch=True):
    return sb.check_price_basis("AAA", as_of, a, n, now_utc=NOW, allow_fetch=allow_fetch)


@pytest.mark.parametrize("a,n", [(None, 100.0), (100.0, None), (0.0, 100.0), (100.0, float("nan")),
                                 (-1.0, 100.0), (True, 100.0), ("x", 100.0)])
def test_no_usable_price(calendar, a, n):
    out = _check(a=a, n=n)
    assert out == sb.BasisCheck(None, sb.NO_PRICE) and not out.suspect
    assert calendar["calls"] == []          # the calendar is not asked without prices


@pytest.mark.parametrize("n", [126.0, 74.0, 1000.0, 10.0])
def test_move_beyond_the_bound_is_too_far_without_asking_the_calendar(calendar, n):
    out = _check(n=n)                       # includes a reverse split (price x10) and a 10:1 split
    assert out.reason == sb.MOVE_TOO_FAR and out.factor is None and out.suspect
    assert calendar["calls"] == []


def test_split_after_the_copy_was_priced_is_in_window(calendar):
    calendar["answer"] = [date(2026, 12, 2)]
    out = _check(n=80.0)                    # a 5:4 split: -20%, inside the old 25% bound
    assert out == sb.BasisCheck(None, sb.SPLIT_IN_WINDOW) and out.suspect


def test_split_today_is_in_window(calendar):
    calendar["answer"] = [date(2026, 12, 3)]
    assert _check(n=100.0).reason == sb.SPLIT_IN_WINDOW


def test_same_day_ex_date_counts_only_when_the_copy_was_priced_before_the_open(calendar):
    calendar["answer"] = [date(2026, 12, 1)]
    assert _check(as_of=PRE_OPEN, n=80.0).reason == sb.SPLIT_IN_WINDOW
    out = _check(as_of=POST_OPEN, n=80.0)   # priced after the open: already post-split
    assert out == sb.BasisCheck(pytest.approx(0.8), sb.RESTAMPED)


def test_ex_date_before_the_copy_was_priced_is_ignored(calendar):
    calendar["answer"] = [date(2026, 11, 30)]
    assert _check(n=110.0).reason == sb.RESTAMPED


def test_known_empty_calendar_rescales_even_a_twenty_percent_fall(calendar):
    out = _check(n=80.0)
    assert out.reason == sb.RESTAMPED and out.factor == pytest.approx(0.8)


def test_unknown_calendar_refuses_a_fall_but_not_a_rise(calendar):
    calendar["answer"] = None
    assert _check(n=90.0) == sb.BasisCheck(None, sb.SPLITS_UNKNOWN_FALL)
    assert _check(n=97.0).reason == sb.RESTAMPED          # inside UNKNOWN_SPLITS_MAX_FALL
    out = _check(n=110.0)
    assert out.reason == sb.RESTAMPED and out.factor == pytest.approx(1.1)


def test_a_failing_calendar_lookup_is_unknown(calendar):
    calendar["answer"] = RuntimeError("boom")
    assert _check(n=90.0).reason == sb.SPLITS_UNKNOWN_FALL
    assert _check(n=105.0).reason == sb.RESTAMPED


def test_unknown_age_checks_the_whole_window(calendar):
    calendar["answer"] = [date(2026, 11, 28)]
    assert _check(as_of=None, n=100.0).reason == sb.SPLIT_IN_WINDOW
    _symbol, start, end, _ = calendar["calls"][-1]
    assert start == sc.window_start(date(2026, 12, 3)) and end == date(2026, 12, 3)
    calendar["answer"] = None
    assert _check(as_of=None, n=90.0).reason == sb.SPLITS_UNKNOWN_FALL


def test_dates_are_et_and_allow_fetch_is_passed_through(calendar):
    _check(as_of=PRE_OPEN, n=100.0, allow_fetch=False)
    symbol, start, end, allow = calendar["calls"][-1]
    assert (symbol, start, end, allow) == ("AAA", date(2026, 12, 1), date(2026, 12, 3), False)


def test_price_factor_has_no_calendar():
    assert sb.price_factor(100.0, 120.0).factor == pytest.approx(1.2)
    assert sb.price_factor(100.0, 126.0).reason == sb.MOVE_TOO_FAR
    assert sb.price_factor(None, 1.0).reason == sb.NO_PRICE


def test_br001_dotted_symbol_with_a_dashed_calendar_row_is_a_split_not_a_restamp(monkeypatch):
    from data import fmp_client
    from settings import settings

    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 259_200)
    monkeypatch.setattr(settings, "FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS", 4)
    monkeypatch.setattr(fmp_client, "splits_calendar", lambda f, t: [
        {"symbol": "BRK-B", "date": "2026-12-02", "numerator": 4, "denominator": 5}])
    sc.reset_cache()
    out = sb.check_price_basis("BRK.B", POST_OPEN, 100.0, 80.0, now_utc=NOW, allow_fetch=True)
    assert out == sb.BasisCheck(None, sb.SPLIT_IN_WINDOW)
