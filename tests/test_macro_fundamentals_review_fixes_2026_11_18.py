"""Review fixes for the 2026-11-18 data-pipeline branch (macro / fundamentals).

Sahm Rule from UNRATE (``MacroEngine._calculate_sahm_rule_detailed``'s
fallback when SAHMREALTIME cannot be read). FRED's SAHMREALTIME -- the value
the primary path returns -- is the current 3-month average of UNRATE minus
the minimum of the 3-month averages over the PREVIOUS 12 months (months
t-12..t-1). The fallback used ``ma3.rolling(12).min()``, a window of months
t-11..t that includes the current month, so:

- it could never be negative (the current average is always in its own
  window), although SAHMREALTIME is negative whenever unemployment is falling;
- it missed a low exactly 12 months back, understating a rise -- enough to
  keep a real >= 0.6 reading below the RECESSION threshold.

The expected values below are computed by hand from the definition, not by
the code under test. The FRED fake models FRED's ordering (ascending unless
``sort_order='desc'``, ``limit`` applied after ordering).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest

import data_engine
from macro_engine import MacroEngine
from settings import settings

#: Pinned "now" for the FRED staleness bound (data_engine.
#: FRED_MAX_OBSERVATION_AGE_DAYS, folded in by the merge with #1186): the
#: UNRATE fixtures end 2026-10-01, which the 100-day monthly bound would
#: reject from 2027-01-10 on. Pinning keeps the production bound intact.
PINNED_NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _pin_now(monkeypatch):
    monkeypatch.setattr(data_engine, "_utc_now", lambda: PINNED_NOW)


class _OrderFaithfulFred:
    """fredapi.Fred stand-in: rows ascending by date unless
    ``sort_order='desc'``; ``limit`` applied after ordering."""

    def __init__(self, series_map, raise_on=frozenset()):
        self._series_map = series_map
        self._raise_on = raise_on

    def get_series(self, series_id, observation_start=None, observation_end=None, **kwargs):
        if series_id in self._raise_on:
            raise RuntimeError(f"FRED unavailable for {series_id}")
        series = self._series_map[series_id].sort_index()
        if kwargs.get("sort_order", "asc") == "desc":
            series = series.iloc[::-1]
        if kwargs.get("limit") is not None:
            series = series.iloc[: int(kwargs["limit"])]
        return series


class _FakeEngineWithFred:
    def __init__(self, fred):
        self.fred = fred


def _unrate(values):
    return pd.Series(values, index=pd.date_range(end="2026-10-01", periods=len(values), freq="MS"))


def _sahm_by_definition(values):
    """3-month average at the last month minus the minimum of the 3-month
    averages of the 12 months before it (plain Python, no pandas windows)."""
    ma3 = [sum(values[i - 2:i + 1]) / 3.0 for i in range(2, len(values))]
    return ma3[-1] - min(ma3[-13:-1])


def _engine_for(values):
    fred = _OrderFaithfulFred({"UNRATE": _unrate(values)}, raise_on=frozenset({"SAHMREALTIME"}))
    return MacroEngine(data_engine=_FakeEngineWithFred(fred))


@pytest.fixture(autouse=True)
def _bounded(monkeypatch):
    monkeypatch.setattr(settings, "FRED_REQUEST_TIMEOUT_SECONDS", 5.0)


class TestSahmFromUnrateMatchesTheDefinition:
    def test_low_exactly_twelve_months_back_is_in_the_window(self):
        # ma3 is 3.0 at t-12, then rises; current ma3 is 4.1.
        values = [3.0] * 3 + [4.1] * 13
        expected = _sahm_by_definition(values)
        assert expected == pytest.approx(4.1 - (3.0 + 3.0 + 4.1) / 3.0)  # ~0.733

        value, used_fallback = _engine_for(values)._calculate_sahm_rule_detailed()

        assert used_fallback is False
        # Rounded to FRED's published two decimals (macro_engine.SAHM_DECIMALS,
        # PR #1186 review F1).
        assert value == round(expected, 2) == 0.73

    def test_a_definition_reading_above_the_threshold_classifies_recession(self):
        values = [3.0] * 3 + [4.1] * 13
        me = _engine_for(values)
        value, _ = me._calculate_sahm_rule_detailed()

        df = me.run_macro_killswitch({"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0}, value)

        assert value >= 0.6
        assert df["market_regime"].iloc[0] == "RECESSION"

    def test_falling_unemployment_gives_a_negative_reading_like_sahmrealtime(self):
        values = [5.0] * 12 + [4.8, 4.6, 4.4]
        expected = _sahm_by_definition(values)
        assert expected == pytest.approx(-0.2)

        value, used_fallback = _engine_for(values)._calculate_sahm_rule_detailed()

        assert used_fallback is False
        assert value == pytest.approx(expected)

    def test_flat_history_reads_zero(self):
        value, used_fallback = _engine_for([4.0] * 20)._calculate_sahm_rule_detailed()
        assert (value, used_fallback) == (pytest.approx(0.0), False)

    def test_too_short_for_a_previous_twelve_month_window_is_the_flagged_fallback(self):
        # 14 months give 12 three-month averages: the current one plus only
        # 11 previous ones -- the definition needs 12 previous ones (15 months).
        value, used_fallback = _engine_for([4.0] * 14)._calculate_sahm_rule_detailed(fallback_val=0.0)
        assert (value, used_fallback) == (0.0, True)

    def test_fifteen_months_is_enough(self):
        values = [4.0] * 12 + [4.5, 5.0, 5.5]
        value, used_fallback = _engine_for(values)._calculate_sahm_rule_detailed()
        assert used_fallback is False
        assert value == pytest.approx(_sahm_by_definition(values))
