"""Batch review 14, br003: an exit inside the last hourly bar's interval.

Doc: ``docs/known_issues/batch_review_14_fixes_2026_12.md``.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

import data.historical_store as historical_store
import data.hold_window_bars as hwb
from evaluation_engine import EvaluationEngine

ET = ZoneInfo("America/New_York")
# naive UTC: entry 10:00 ET, exit 15:45 ET on 2026-11-16 (EST, UTC-5). FMP and
# Yahoo stamp an hourly bar at its START, so the session's last bar is 15:30 ET
# = 20:30 UTC and it spans the 15:45 exit.
ENTRY = pd.Timestamp("2026-11-16 15:00")
EXIT = pd.Timestamp("2026-11-16 20:45")
LATER = datetime(2026, 11, 20, 10, 0, tzinfo=ET)


def _frame():
    idx = pd.date_range("2026-11-16 14:30", periods=7, freq="1h")  # .. 20:30
    return pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0,
                         "Close": 100.0, "Volume": 10.0}, index=idx)


def _frame_as_provider_returns_it():
    """The same instants on naive America/New_York stamps (09:30 .. 15:30 ET)."""
    frame = _frame()
    frame.index = frame.index.tz_localize("UTC").tz_convert(ET).tz_localize(None)
    return frame


def test_final_hold_is_covered_by_the_bar_that_contains_the_exit():
    assert hwb.frame_covers_hold(_frame().index, ENTRY, EXIT, now=LATER)


def test_not_final_hold_is_not_covered_by_a_still_forming_bar():
    early = datetime(2026, 11, 16, 15, 50, tzinfo=ET)  # before the final cutoff
    assert hwb.frame_covers_hold(_frame().index, ENTRY, EXIT, now=early) is False


def test_an_exit_past_the_last_bar_interval_is_still_not_covered():
    assert hwb.frame_covers_hold(
        _frame().index, ENTRY, pd.Timestamp("2026-11-16 21:30"), now=LATER
    ) is False


def test_engine_serves_and_stores_the_hold_instead_of_latching_failed(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "EXCURSION_INTRADAY_ENABLED", True)
    monkeypatch.setattr(historical_store, "_now_et", lambda: LATER)
    calls = []

    class _Provider:
        def get_intraday_bars(self, symbol, lookback_days, interval):
            calls.append(1)
            return _frame_as_provider_returns_it()

    out = EvaluationEngine._maybe_fetch_intraday_hold_period("AAPL", _Provider(), ENTRY, EXIT)
    assert out is not None and not out.empty
    assert hwb.load("AAPL", ENTRY, EXIT) is not None  # stored, so never refetched
    assert not hwb.fetch_failed_today("AAPL", ENTRY, EXIT, LATER)
