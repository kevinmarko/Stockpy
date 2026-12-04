"""br-22 C2: no dividend candidates -> the dividend calendar is never asked (no metered fetch)."""
from __future__ import annotations

from tests.test_paper_corporate_actions import TestDividendCalendarGate as _G
from tests.test_paper_corporate_actions import _run_ca


def test_all_held_symbols_already_checked_today_makes_zero_calendar_calls():
    h = _G()
    sym = h._sym((2,))
    store = h._lab([sym])
    store.mark_corporate_action_checked([sym], h.WED_D, "dividend")
    cal_calls = []
    fetch_calls = []

    def cal(today):
        cal_calls.append(today)
        return None

    rep = _run_ca(store, now=h.WED, fetch_splits=lambda s: [],
                  fetch_dividends=lambda s: fetch_calls.append(s) or [],
                  dividend_calendar=cal, memo_holds_dividends=None)
    assert cal_calls == []
    assert fetch_calls == []
    assert rep.fetch_failed == {}


def test_a_candidate_still_consults_the_calendar():
    h = _G()
    sym = h._sym((2,))
    store = h._lab([sym])
    cal_calls = []

    def cal(today):
        cal_calls.append(today)
        return None

    _run_ca(store, now=h.WED, fetch_splits=lambda s: [], fetch_dividends=lambda s: [],
            dividend_calendar=cal, memo_holds_dividends=None)
    assert len(cal_calls) == 1
