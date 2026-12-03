"""``historical_eod_full_range``: "exhausted history" is a WARNING only for a real
short history (paper-lab fill day 2026-12-02: ~200 names logged it because the
liquidity window's ``from_date`` fell on a Saturday and the first row was the
next session).

The follow-up request is still made (the request count is unchanged: this is a
log-level change only), and the returned rows are unchanged.
"""
from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from data.fmp_client import _business_days_before, historical_eod_full_range


#: A row after every ``from_date`` below, so ``earliest`` is the first row.
LAST_ROW = "2027-01-04"


def _bars(dates):
    return [{"date": d, "adjClose": 1.0, "volume": 10} for d in dates]


def _run(from_date, first_row, caplog):
    with patch("data.fmp_client.historical_eod", side_effect=[_bars([first_row, LAST_ROW]), []]) as mock, \
            caplog.at_level(logging.DEBUG, logger="data.fmp_client"):
        rows = historical_eod_full_range("LABX", variant="dividend-adjusted",
                                         from_date=from_date, to_date="2027-01-15")
    exhausted = [r for r in caplog.records if "exhausted history" in r.getMessage()]
    return rows, mock.call_count, exhausted


@pytest.mark.parametrize("from_date, first_row", [
    ("2026-10-17", "2026-10-19"),   # Saturday -> Monday (the 2026-12-02 live case)
    ("2026-10-18", "2026-10-19"),   # Sunday -> Monday
    ("2026-11-26", "2026-11-27"),   # Thanksgiving Thursday -> Friday
    ("2026-12-25", "2026-12-28"),   # Friday holiday + weekend -> Monday
    ("2026-10-12", "2026-10-15"),   # exactly three business days (Mon, Tue, Wed)
])
def test_start_on_a_non_session_is_not_a_warning(from_date, first_row, caplog):
    rows, calls, exhausted = _run(from_date, first_row, caplog)
    assert calls == 2                                   # the follow-up page is still requested
    assert [r["date"] for r in rows] == [first_row, LAST_ROW]
    assert exhausted and all(r.levelno == logging.DEBUG for r in exhausted)


@pytest.mark.parametrize("from_date, first_row", [
    ("2026-10-12", "2026-10-16"),   # four business days (Mon..Thu) before the first row
    ("2026-10-17", "2026-11-09"),   # a real short history (three weeks late)
    ("1990-01-01", "2015-01-01"),   # IPO long after the requested start
])
def test_a_real_short_history_still_warns(from_date, first_row, caplog):
    rows, calls, exhausted = _run(from_date, first_row, caplog)
    assert calls == 2
    assert [r["date"] for r in rows] == [first_row, LAST_ROW]
    assert exhausted and all(r.levelno == logging.WARNING for r in exhausted)
    assert "requested from " + from_date in exhausted[0].getMessage()


@pytest.mark.parametrize("a, b, expected", [
    ("2026-10-17", "2026-10-19", 0),      # Sat, Sun
    ("2026-10-19", "2026-10-19", 0),
    ("2026-10-23", "2026-10-19", 0),      # first row before the start: nothing to count
    ("2026-10-12", "2026-10-15", 3),
    ("2026-10-17", "2026-11-09", 15),
])
def test_business_days_before(a, b, expected):
    assert _business_days_before(a, b) == expected


@pytest.mark.parametrize("a, b", [("not-a-date", "2026-10-19"), ("2026-10-17", None), (None, None)])
def test_unreadable_dates_count_as_a_real_gap(a, b):
    assert _business_days_before(a, b) is None
