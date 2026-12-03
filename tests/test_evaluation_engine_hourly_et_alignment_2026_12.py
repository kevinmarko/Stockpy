"""Hourly excursion bars are exchange-local (ET) naive stamps, not naive UTC.

Both providers (``FMPProvider`` /historical-chart/1hour and ``YFinanceProvider``
hourly, whose tz is stripped with ``tz_localize(None)``) return TIMEZONE-NAIVE
hourly indexes in America/New_York wall time. ``EvaluationEngine`` slices the
hold on naive UTC, so before the fix a 10:35 ET entry (15:35 UTC) skipped every
bar of its own session (bars stamped 09:30..15:30 ET are all "before 15:35")
and measured from the NEXT session: on 2026-11-27 (half day, last bar 12:30 ET)
PRAX's fill of 352.665 was compared with Monday's first bar and logged
"Entry price ... not measurable" every cycle
(docs/known_issues/log_hygiene_kelly_edgar_entryprice_2026_12.md).
Fully offline: a fake provider returns the synthetic hourly frame.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from data import historical_store
from evaluation_engine import EvaluationEngine

ET = ZoneInfo("America/New_York")
ENTRY = pd.Timestamp("2026-11-27 15:35")   # naive UTC = 10:35 ET, half-day Friday
EXIT = pd.Timestamp("2026-11-30 20:00")    # Monday 15:00 ET
FILL = 352.665


class _Provider:
    def __init__(self, frame):
        self.frame = frame

    def get_intraday_bars(self, symbol, lookback_days, interval):
        return self.frame


def _prax_hourly_et_naive() -> pd.DataFrame:
    """ET-naive hourly bars: the half day (09:30..12:30) around the fill, then
    Monday 09:30..15:30 at a far lower price (a separate level, 2%+ away)."""
    friday = pd.date_range("2026-11-27 09:30", periods=4, freq="1h")
    monday = pd.date_range("2026-11-30 09:30", periods=7, freq="1h")
    idx = friday.append(monday)
    low = np.r_[np.full(4, 347.5), np.full(7, 318.0)]
    high = np.r_[np.full(4, 360.9), np.full(7, 326.0)]
    return pd.DataFrame({"Open": low, "High": high, "Low": low,
                         "Close": (low + high) / 2, "Volume": 1.0}, index=idx)


@pytest.fixture
def enabled(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "EXCURSION_INTRADAY_ENABLED", True)
    monkeypatch.setattr(
        historical_store, "_now_et", lambda: datetime(2026, 12, 3, 10, 0, tzinfo=ET)
    )


def test_hold_slice_starts_in_the_entry_session(enabled):
    hold = EvaluationEngine._maybe_fetch_intraday_hold_period(
        "PRAX", _Provider(_prax_hourly_et_naive()), ENTRY, EXIT
    )
    assert hold is not None
    # Entry 10:35 ET falls inside the 10:30 bar; the first bar at/after the fill
    # is 11:30 ET (naive-UTC 16:30), still on the entry day, not Monday.
    first_utc = hold.index[0]
    assert first_utc == pd.Timestamp("2026-11-27 16:30")
    assert hold.index[-1] <= EXIT


def test_prax_fill_inside_entry_session_is_measurable(enabled):
    res = EvaluationEngine().calculate_edge_ratio(
        _prax_hourly_et_naive(), FILL, ENTRY, EXIT, symbol="PRAX",
        intraday_provider=_Provider(_prax_hourly_et_naive()), side="long",
    )
    assert np.isfinite(res["MFE"]) and np.isfinite(res["MAE"])


def test_utc_aware_hourly_index_is_unchanged(enabled):
    frame = _prax_hourly_et_naive()
    frame.index = frame.index.tz_localize(ET)
    hold = EvaluationEngine._maybe_fetch_intraday_hold_period(
        "PRAX", _Provider(frame), ENTRY, EXIT
    )
    assert hold is not None and hold.index[0] == pd.Timestamp("2026-11-27 16:30")


# ---------------------------------------------------------------------------
# "Entry price not measurable": names the symbol, WARNING once per process
# ---------------------------------------------------------------------------


def _daily_bars() -> pd.DataFrame:
    idx = pd.to_datetime(["2026-11-27", "2026-11-30"])
    return pd.DataFrame({"Open": 350.0, "High": [360.9, 365.0], "Low": [347.5, 340.0],
                         "Close": 355.0, "Volume": 1.0}, index=idx)


@pytest.fixture
def fresh_warned(monkeypatch):
    monkeypatch.setattr("evaluation_engine._ENTRY_UNMEASURABLE_WARNED", set(), raising=False)


def _unmeasurable_warnings(caplog):
    import logging

    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "not measurable" in r.getMessage()]


def test_outside_bar_fill_warns_once_with_the_symbol(fresh_warned, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="QuantTelemetry")
    ee = EvaluationEngine()
    results = [
        ee.calculate_edge_ratio(_daily_bars(), 500.0, pd.Timestamp("2026-11-27 15:35"),
                                pd.Timestamp("2026-11-30 20:00"), symbol="PRAX", side="long")
        for _ in range(2)
    ]
    assert all(np.isnan(r["MFE"]) and np.isnan(r["MAE"]) for r in results)
    warns = _unmeasurable_warnings(caplog)
    assert len(warns) == 1 and "PRAX" in warns[0].getMessage()
    assert any(r.levelno == logging.DEBUG and "not measurable" in r.getMessage()
               for r in caplog.records)


def test_another_symbol_or_price_warns_again(fresh_warned, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="QuantTelemetry")
    ee = EvaluationEngine()
    args = (_daily_bars(), 500.0, pd.Timestamp("2026-11-27 15:35"), pd.Timestamp("2026-11-30 20:00"))
    ee.calculate_edge_ratio(*args, symbol="PRAX", side="long")
    ee.calculate_edge_ratio(*args, symbol="ARR", side="long")
    ee.calculate_edge_ratio(args[0], 501.0, *args[2:], symbol="PRAX", side="long")
    assert len(_unmeasurable_warnings(caplog)) == 3


def test_inside_bar_fill_still_computes(fresh_warned, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="QuantTelemetry")
    res = EvaluationEngine().calculate_edge_ratio(
        _daily_bars(), FILL, pd.Timestamp("2026-11-27 15:35"),
        pd.Timestamp("2026-11-30 20:00"), symbol="PRAX", side="long",
    )
    assert np.isfinite(res["MFE"]) and np.isfinite(res["MAE"])
    assert not _unmeasurable_warnings(caplog)
