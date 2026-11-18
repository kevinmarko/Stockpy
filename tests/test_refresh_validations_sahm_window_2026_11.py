"""Sahm-rule window and publication lag in the validation backtests (2026-11-18).

``scripts/refresh_validations.py`` reconstructs the Sahm indicator from UNRATE
for ``macro_regime_pit`` and ``signal_replay_balanced_blend``. The definition
(FRED SAHMREALTIME) is: current 3-month MA of UNRATE minus the minimum of the
3-month MA over the PREVIOUS 12 months (t-12..t-1). Both sites previously used
``ma3.rolling(12).min()`` (window includes the current month -> understated
while unemployment rises) and the signal-replay site also skipped the 1-month
BLS publication lag (~1 month lookahead).

Expected values are computed by hand in plain Python, never by the code under
test. No network access is used.
"""
from __future__ import annotations

import ast
import inspect
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from scripts import refresh_validations as rv
from scripts.refresh_validations import (
    _asof_align,
    _build_signal_replay_adapter,
    _sahm_from_unrate,
)


def _monthly(values, start="2015-01-01"):
    return pd.Series(
        [float(v) for v in values],
        index=pd.date_range(start, periods=len(values), freq="MS"),
    )


def _sahm_by_definition(values):
    """Plain-Python Sahm per month (None where not computable), with the
    1-month publication lag: the value at month i uses UNRATE through month
    i-1 only."""
    out = [None] * len(values)
    for i in range(len(values)):
        lagged = {j: values[j - 1] for j in range(1, i + 1)}

        def ma3(j):
            if j - 2 < 1:
                return None
            return sum(lagged[k] for k in (j - 2, j - 1, j)) / 3.0

        cur = ma3(i)
        prev = [ma3(j) for j in range(i - 12, i)]  # t-12..t-1
        if cur is None or any(p is None for p in prev):
            continue
        out[i] = cur - min(prev)
    return out


def _old_window_sahm(values):
    """The pre-fix formula (lagged, window includes the current month)."""
    s = _monthly(values).shift(1)
    ma3 = s.rolling(3).mean()
    return ma3 - ma3.rolling(12).min()


# A rising-unemployment path: flat then a steady climb.
RISING = [4.0] * 10 + [4.0 + 0.15 * k for k in range(1, 16)]


class TestHelperMatchesDefinition:
    def test_equals_hand_computation(self):
        rng = np.random.RandomState(5)
        values = list(np.round(5.0 + rng.normal(0, 0.1, 40).cumsum() * 0.1, 3))
        expected = _sahm_by_definition(values)
        got = _sahm_from_unrate(_monthly(values))
        assert len(got) == len(expected)
        n_checked = 0
        for g, e in zip(got, expected):
            if e is None:
                assert pd.isna(g)
            else:
                assert g == pytest.approx(e, abs=1e-12)
                n_checked += 1
        assert n_checked > 15

    def test_rising_unemployment_old_window_understates(self):
        new = _sahm_from_unrate(_monthly(RISING)).dropna()
        old = _old_window_sahm(RISING).dropna()
        common = new.index.intersection(old.index)
        assert len(common) > 5
        diff = new.loc[common] - old.loc[common]
        assert (diff >= -1e-12).all()
        assert diff.max() > 0.05  # the old window visibly understated a rise

    def test_falling_unemployment_can_go_negative(self):
        values = [6.0] * 8 + [6.0 - 0.2 * k for k in range(1, 14)]
        got = _sahm_from_unrate(_monthly(values)).dropna()
        assert got.min() < -0.1
        # the old window could never be negative
        assert _old_window_sahm(values).dropna().min() >= -1e-12

    def test_warmup_needs_sixteen_rows_and_is_nan_not_fabricated(self):
        s = _sahm_from_unrate(_monthly([4.0] * 20))
        assert s.iloc[:15].isna().all()  # 1 lag + 3 + 12 -> first value at row 15
        assert s.iloc[15] == pytest.approx(0.0)
        assert _sahm_from_unrate(_monthly([4.0] * 15)).isna().all()

    def test_empty_and_none_inputs_return_empty_float_series(self):
        for bad in (pd.Series(dtype=float), None):
            out = _sahm_from_unrate(bad)
            assert out.empty and out.dtype == float

    def test_nan_month_propagates_instead_of_being_filled(self):
        s = _monthly([4.0] * 30)
        s.iloc[12] = np.nan
        out = _sahm_from_unrate(s)
        assert out.iloc[13:28].isna().all()
        assert out.iloc[-1] == pytest.approx(0.0)  # recovers once it leaves the windows

    def test_unsorted_input_is_sorted(self):
        s = _monthly(RISING)
        shuffled = s.sample(frac=1.0, random_state=1)
        pd.testing.assert_series_equal(
            _sahm_from_unrate(shuffled), _sahm_from_unrate(s), check_freq=False
        )


class TestConsistencyWithLiveEngine:
    def test_live_fallback_expression_equals_lagged_helper(self):
        # Live engine fallback (macro_engine._calculate_sahm_rule_detailed):
        #   ma3 = unrate.rolling(3).mean(); min_ma3 = ma3.shift(1).rolling(12).min()
        # evaluated on UNRATE as-of today. The helper's publication lag makes
        # month i see UNRATE through i-1, i.e. exactly live.shift(1).
        s = _monthly(RISING + [5.5])
        ma3 = s.rolling(3).mean()
        live = ma3 - ma3.shift(1).rolling(12).min()
        pd.testing.assert_series_equal(_sahm_from_unrate(s), live.shift(1), check_names=False)

    def test_live_engine_value_matches_helper(self):
        from macro_engine import MacroEngine
        from settings import settings
        from tests.test_macro_fundamentals_review_fixes_2026_11_18 import (
            _FakeEngineWithFred,
            _OrderFaithfulFred,
        )

        s = _monthly(RISING)
        fred = _OrderFaithfulFred({"UNRATE": s}, raise_on=frozenset({"SAHMREALTIME"}))
        with patch.object(settings, "FRED_REQUEST_TIMEOUT_SECONDS", 5.0):
            live, fallback = MacroEngine(
                data_engine=_FakeEngineWithFred(fred)
            )._calculate_sahm_rule_detailed()
        assert fallback is False
        # Append one more month: the helper's last value then sees UNRATE
        # through the original last month, i.e. what the live engine read.
        nxt = s.index[-1] + pd.offsets.MonthBegin(1)
        extended = pd.concat([s, pd.Series([9.9], index=[nxt])])
        assert _sahm_from_unrate(extended).iloc[-1] == pytest.approx(live)


class TestNoLookahead:
    def test_mutating_a_month_only_changes_dates_from_the_next_month_on(self):
        idx = pd.bdate_range("2015-01-01", "2018-12-31")
        base = _monthly(RISING + [5.0] * 20)
        # mutate the second-to-last observation (the last one is never emitted
        # because of the 1-month lag)
        target = base.index[-2]
        mutated = base.copy()
        mutated.iloc[-2] = 99.0

        a = _asof_align(_sahm_from_unrate(base), idx)
        b = _asof_align(_sahm_from_unrate(mutated), idx)

        # Month dated YYYY-MM-01 is published early the next month: its value
        # may only be visible from the FOLLOWING month-start on.
        visible_from = target + pd.offsets.MonthBegin(1)
        before = idx < visible_from
        assert before.sum() > 100
        assert a[before].equals(b[before])  # bit-identical, NaNs in the same places
        after = ~before
        assert after.any()
        assert not a[after].equals(b[after])

    def test_mutating_the_last_month_changes_nothing(self):
        idx = pd.bdate_range("2015-01-01", "2018-12-31")
        base = _monthly(RISING + [5.0] * 20)
        mutated = base.copy()
        mutated.iloc[-1] = 99.0
        a = _asof_align(_sahm_from_unrate(base), idx)
        b = _asof_align(_sahm_from_unrate(mutated), idx)
        assert a.equals(b)

    def test_value_for_month_m_is_invisible_during_month_m(self):
        idx = pd.bdate_range("2016-01-01", "2017-12-29")
        values = [4.0] * 14 + [8.0] + [4.0] * 9  # spike in month index 14
        s = _monthly(values, start="2016-01-01")
        spike_month = s.index[14]
        nxt = spike_month + pd.offsets.MonthBegin(1)
        daily = _asof_align(_sahm_from_unrate(s), idx)
        during = daily[(idx >= spike_month) & (idx < nxt)]
        assert (during.dropna().abs() < 1e-12).all()  # not yet visible in month M
        assert daily[idx >= nxt].iloc[0] > 0.5  # visible from month M+1


class TestBothSitesUseHelper:
    def test_reconstruct_macro_regime_uses_helper_semantics(self):
        idx = pd.bdate_range("2016-01-01", "2018-12-31")
        vix = pd.Series(15.0, index=idx)
        yc = pd.Series(1.0, index=idx)
        oas = pd.Series(3.0, index=idx)
        values = [4.0] * 14 + [4.0 + 0.4 * k for k in range(1, 15)]
        un = _monthly(values, start="2016-01-01")
        out = rv._reconstruct_macro_regime_series(idx, vix, yc, oas, un)
        sahm_daily = _asof_align(_sahm_from_unrate(un), idx)
        recession = out["market_regime"] == "RECESSION"
        assert recession.any()
        assert (sahm_daily[recession] >= 0.6 - 1e-12).all()
        assert (sahm_daily[~recession & sahm_daily.notna()] < 0.6).all()

    def test_signal_replay_adapter_calls_helper_with_raw_unrate(self):
        from tests.test_validation_signal_replay import _mock_store, _synthetic_closes

        closes = _synthetic_closes(["SPY", "AAA"], n_days=600)
        store = _mock_store(closes.index)
        seen = []
        real = rv._sahm_from_unrate

        def spy(unrate):
            seen.append(unrate)
            return real(unrate)

        with patch.object(rv, "_sahm_from_unrate", spy):
            with patch("data.historical_store.HistoricalStore", return_value=store):
                with patch("scripts.refresh_validations._load_ticker_sectors",
                           return_value={"AAA": "Technology"}):
                    with patch("scripts.refresh_validations._download_ohlcv", return_value={}):
                        _build_signal_replay_adapter(closes)
        assert len(seen) == 1
        pd.testing.assert_series_equal(seen[0], store.get_macro("UNRATE"))

    def test_no_inline_sahm_window_formula_remains(self):
        src = inspect.getsource(rv)
        tree = ast.parse(src)
        offenders = []
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name != "_sahm_from_unrate":
                text = ast.get_source_segment(src, node) or ""
                if "sahm" in text.lower() and "rolling(window=12)" in text:
                    offenders.append(node.name)
        assert offenders == []
