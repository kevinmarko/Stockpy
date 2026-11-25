"""``data.historical_store._nyse_sessions`` memo (efficiency review 2026-11, E5:
``.claude/efficiency_review_2026_11_findings.md``).

The memo must return exactly the uncached answer, never serve sessions built
from a different holiday calendar, and be safe under the bars pool's threads.
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import pytest

import data.historical_store as hs


def _uncached(start, end) -> pd.DatetimeIndex:
    days = pd.bdate_range(start=pd.Timestamp(start).normalize(), end=pd.Timestamp(end).normalize())
    if len(days) == 0:
        return days
    closed = hs._market_holidays(int(days[0].year), int(days[-1].year))
    return days[~days.isin(closed)]


@pytest.fixture(autouse=True)
def _fresh():
    hs.reset_nyse_sessions_cache()
    hs._market_holidays.cache_clear()
    yield
    hs.reset_nyse_sessions_cache()
    hs._market_holidays.cache_clear()


def _spans(n: int = 300):
    rng = np.random.default_rng(7)
    base = pd.Timestamp("2019-12-20")
    for _ in range(n):
        a = base + pd.Timedelta(days=int(rng.integers(0, 2600)))
        b = a + pd.Timedelta(days=int(rng.integers(-3, 400)))
        yield a, b
    # Year boundaries on weekends, single days, holidays, reversed span.
    yield pd.Timestamp("2022-12-31"), pd.Timestamp("2023-01-02")
    yield "2026-11-26", "2026-11-26"  # Thanksgiving
    yield "2026-11-27 13:45", "2026-11-27 23:59"  # time of day is dropped
    yield "2026-12-01", "2026-11-01"


def test_memo_returns_the_uncached_answer_twice():
    for a, b in _spans():
        want = _uncached(a, b)
        first = hs._nyse_sessions(a, b)
        second = hs._nyse_sessions(a, b)  # memo hit
        pd.testing.assert_index_equal(first, want)
        pd.testing.assert_index_equal(second, want)


def test_elapsed_and_finality_helpers_unchanged_by_the_memo():
    ts = pd.Timestamp
    for _ in range(2):  # second pass is served from the memo
        assert hs._elapsed_nyse_sessions(ts("2026-11-10"), ts("2026-11-11")) == 1  # Veterans Day open
        assert hs._elapsed_nyse_sessions(ts("2026-04-02"), ts("2026-04-03")) == 0  # Good Friday closed
        assert hs._elapsed_nyse_sessions(ts("2026-11-25"), ts("2026-11-27")) == 1  # Thanksgiving
        assert hs._is_nyse_session(ts("2026-11-26")) is False
        assert hs._is_nyse_session(ts("2026-11-27")) is True


def test_a_rebuilt_calendar_is_never_served_stale_sessions(monkeypatch):
    ts = pd.Timestamp
    # Primary calendar (holidays.NYSE): Veterans Day is a session.
    assert hs._elapsed_nyse_sessions(ts("2026-11-10"), ts("2026-11-11")) == 1
    # Calendar rebuilt from the pandas federal fallback (Veterans Day closed):
    # the memo entry was built from the other holiday index, so it must miss.
    hs._market_holidays.cache_clear()
    monkeypatch.setattr(hs, "_NYSE_CALENDAR_FALLBACK_WARNED", True)
    monkeypatch.setitem(sys.modules, "holidays", None)
    assert hs._elapsed_nyse_sessions(ts("2026-11-10"), ts("2026-11-11")) == 0
    monkeypatch.delitem(sys.modules, "holidays")
    hs._market_holidays.cache_clear()
    assert hs._elapsed_nyse_sessions(ts("2026-11-10"), ts("2026-11-11")) == 1


def test_concurrent_callers_agree():
    spans = list(_spans(80))
    want = [_uncached(a, b) for a, b in spans]
    hs.reset_nyse_sessions_cache()

    def run(_):
        return [hs._nyse_sessions(a, b) for a, b in spans]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run, range(16)))
    for got in results:
        for g, w in zip(got, want):
            pd.testing.assert_index_equal(g, w)


def test_memo_is_bounded(monkeypatch):
    monkeypatch.setattr(hs, "_SESSIONS_CACHE_MAX", 5)
    for a, b in list(_spans(40)):
        hs._nyse_sessions(a, b)
        assert len(hs._SESSIONS_CACHE) <= 5


def test_bdate_range_calls_per_symbol_drop(monkeypatch):
    """Before/after count: the per-symbol calendar work is done once per span."""
    calls = {"n": 0}
    real = pd.bdate_range

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(hs.pd, "bdate_range", counting)
    today, max_date = pd.Timestamp("2026-11-25"), pd.Timestamp("2026-11-24")
    for _sym in range(50):  # what 50 symbols' get_bars ask for
        hs._elapsed_nyse_sessions(max_date, today)
        hs._is_nyse_session(max_date)
    assert calls["n"] == 2  # was 100 (two per symbol) before the memo
