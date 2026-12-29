"""Sahm-rule window and publication lag in the validation backtests (2026-11-18).

``scripts/refresh_validations.py`` reconstructs the Sahm indicator from UNRATE
for ``macro_regime_pit`` and ``signal_replay_balanced_blend``. The definition
(FRED SAHMREALTIME) is: current 3-month MA of UNRATE minus the minimum of the
3-month MA over the PREVIOUS 12 months (t-12..t-1). Both sites previously used
``ma3.rolling(12).min()`` (window includes the current month -> understated
while unemployment rises) and the signal-replay site also skipped the BLS
publication lag (~1 month lookahead).

Two branches fixed this independently and were merged into one helper,
``_sahm_from_unrate``, with these semantics (what these tests pin):

* Formula: the live ``macro_engine.sahm_series_from_unrate`` -- the definition
  above, rounded to FRED's 2 decimals (a true 0.50 otherwise computed as
  0.4999... and missed the ``>= 0.5`` threshold) on a contiguous month grid
  (an absent month is NaN, never a window stretched across the gap).
* Lag: each reference month M's value is indexed at its RELEASE date, the
  last calendar day of M+1 (``_unrate_release_dates``, with known
  shutdown-delayed releases overridden). That is never earlier than the
  one-month-shift lag this file first pinned (visible from the 1st of M+1),
  so these tests were translated from "indexed like the input, shifted one
  row" to "indexed by release date", and from unrounded to rounded values.
  Warm-up is therefore 15 input rows (3 MA + 12 window) with the lag carried
  by the index, rather than 16 rows with the lag carried by a shift.

Expected values are computed by hand in plain Python, never by the code under
test. No network access is used.
"""
from __future__ import annotations

import ast
import inspect
import re
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from scripts import refresh_validations as rv
from scripts.refresh_validations import (
    _asof_align,
    _build_signal_replay_adapter,
    _sahm_from_unrate,
    _unrate_release_dates,
)


def _monthly(values, start="2015-01-01"):
    return pd.Series(
        [float(v) for v in values],
        index=pd.date_range(start, periods=len(values), freq="MS"),
    )


def _release_date(month_start) -> pd.Timestamp:
    """Hand-computed release date: last calendar day of the following month."""
    m = pd.Timestamp(month_start)
    return (m + pd.offsets.MonthBegin(2)) - pd.Timedelta(days=1)


def _by_reference_month(out: pd.Series, months: pd.DatetimeIndex) -> pd.Series:
    """Re-key the helper's release-dated output back to reference months."""
    got = out.reindex(_unrate_release_dates(months))
    return pd.Series(got.to_numpy(dtype=float), index=months)


def _sahm_by_definition(values):
    """Plain-Python Sahm per reference month, UNROUNDED (None where not
    computable). The lag is not applied here: it lives in the output index."""
    out = [None] * len(values)

    def ma3(j):
        if j - 2 < 0:
            return None
        return sum(values[k] for k in (j - 2, j - 1, j)) / 3.0

    for i in range(len(values)):
        cur = ma3(i)
        prev = [ma3(j) for j in range(i - 12, i)] if i >= 12 else [None]  # t-12..t-1
        if cur is None or any(p is None for p in prev):
            continue
        out[i] = cur - min(prev)
    return out


def _old_window_sahm(values):
    """The pre-fix formula (window includes the current month), unrounded,
    keyed by reference month."""
    s = _monthly(values)
    ma3 = s.rolling(3).mean()
    return ma3 - ma3.rolling(12).min()


# A rising-unemployment path: flat then a steady climb.
RISING = [4.0] * 10 + [4.0 + 0.15 * k for k in range(1, 16)]


def _liquid_volume(tickers, first_date, last_date, *, force=False):
    return pd.DataFrame(100e6, index=pd.bdate_range("1998-01-01", "2030-12-31"), columns=list(tickers))


@pytest.fixture(autouse=True)
def _liquid_dollar_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name trades $100M a day, so these tests never open the bar store
    (the floor is tested in test_validation_liquidity_floor_capped_tier.py)."""
    import scripts.refresh_validations as rv

    monkeypatch.setattr(rv, "_load_dollar_volume", _liquid_volume)


class TestHelperMatchesDefinition:
    def test_equals_hand_computation_rounded_to_fred_precision(self):
        rng = np.random.RandomState(5)
        values = list(np.round(5.0 + rng.normal(0, 0.1, 40).cumsum() * 0.1, 3))
        expected = _sahm_by_definition(values)
        s = _monthly(values)
        out = _sahm_from_unrate(s)
        # One value per reference month, each indexed at its release date.
        assert list(out.index) == [_release_date(m) for m in s.index]
        got = _by_reference_month(out, s.index)
        n_checked = 0
        for g, e in zip(got, expected):
            if e is None:
                assert pd.isna(g)  # never a fabricated warm-up value
            else:
                # Rounded to FRED's 2 decimals: within half a unit of the exact
                # definition, and on the 0.01 grid.
                assert abs(g - e) <= 0.005 + 1e-9
                assert abs(g * 100 - round(g * 100)) < 1e-9
                n_checked += 1
        assert n_checked > 15

    def test_rising_unemployment_old_window_understates(self):
        s = _monthly(RISING)
        new = _by_reference_month(_sahm_from_unrate(s), s.index).dropna()
        old = _old_window_sahm(RISING).dropna()
        common = new.index.intersection(old.index)
        assert len(common) > 5
        diff = new.loc[common] - old.loc[common]
        assert (diff >= -0.005 - 1e-12).all()  # rounding is the only slack
        assert diff.max() > 0.05  # the old window visibly understated a rise

    def test_falling_unemployment_can_go_negative(self):
        values = [6.0] * 8 + [6.0 - 0.2 * k for k in range(1, 14)]
        got = _sahm_from_unrate(_monthly(values)).dropna()
        assert got.min() < -0.1
        # the old window could never be negative
        assert _old_window_sahm(values).dropna().min() >= -1e-12

    def test_warmup_needs_fifteen_rows_and_is_nan_not_fabricated(self):
        s = _monthly([4.0] * 20)
        out = _sahm_from_unrate(s)
        assert out.iloc[:14].isna().all()  # 3 (MA) + 12 (window) -> first value at row 14
        assert out.iloc[14] == pytest.approx(0.0)
        # ...which is first visible at row 14's release date: the end of
        # row 15's month, never before the old shift-lag's first date (the
        # start of row 15's month).
        assert out.dropna().index[0] == _release_date(s.index[14])
        assert out.dropna().index[0] >= s.index[15]
        assert _sahm_from_unrate(_monthly([4.0] * 14)).isna().all()

    def test_empty_and_none_inputs_return_empty_float_series(self):
        for bad in (pd.Series(dtype=float), None):
            out = _sahm_from_unrate(bad)
            assert out.empty and out.dtype == float

    def test_nan_month_propagates_instead_of_being_filled(self):
        s = _monthly([4.0] * 30)
        s.iloc[12] = np.nan
        out = _sahm_from_unrate(s)
        # ma3 is NaN at rows 12..14 and the previous-12 window holds one of
        # them through row 26.
        assert out.iloc[12:27].isna().all()
        assert out.iloc[27] == pytest.approx(0.0)  # recovers once it leaves the windows

    def test_absent_month_is_nan_not_a_stretched_window(self):
        """HistoricalStore.get_macro omits an unpublished month instead of
        storing NaN; the helper must treat the absent row exactly like a NaN
        month, never run a positional window across the gap."""
        full = _monthly([4.0] * 30)
        with_nan = full.copy()
        with_nan.iloc[12] = np.nan
        dropped = full.drop(full.index[12])
        pd.testing.assert_series_equal(
            _sahm_from_unrate(dropped), _sahm_from_unrate(with_nan), check_freq=False
        )

    def test_unsorted_input_is_sorted(self):
        s = _monthly(RISING)
        shuffled = s.sample(frac=1.0, random_state=1)
        pd.testing.assert_series_equal(
            _sahm_from_unrate(shuffled), _sahm_from_unrate(s), check_freq=False
        )

    def test_release_index_never_earlier_than_one_month_lag(self):
        """The release-date lag is the conservative side: every value becomes
        visible strictly after the 1st of the following month."""
        s = _monthly(RISING + [5.0] * 20)
        out = _sahm_from_unrate(s).dropna()
        ref = pd.DatetimeIndex([m for m in s.index if _release_date(m) in out.index])
        assert len(ref) == len(out)
        assert (out.index > ref + pd.offsets.MonthBegin(1)).all()


class TestConsistencyWithLiveEngine:
    def test_live_definition_reindexed_to_release_dates_equals_helper(self):
        # Live definition (macro_engine.sahm_series_from_unrate):
        #   ma3 = unrate.rolling(3).mean(); min_ma3 = ma3.shift(1).rolling(12).min()
        #   sahm = (ma3 - min_ma3).round(2)
        # The helper keys each reference month's value at its release date.
        from macro_engine import sahm_series_from_unrate

        s = _monthly(RISING + [5.5])
        ma3 = s.rolling(3).mean()
        live = (ma3 - ma3.shift(1).rolling(12).min()).round(2)
        expected = pd.Series(live.to_numpy(), index=[_release_date(m) for m in s.index])
        got = _sahm_from_unrate(s)
        pd.testing.assert_series_equal(got, expected, check_names=False, check_freq=False)
        engine = sahm_series_from_unrate(s)
        np.testing.assert_array_equal(got.to_numpy(), engine.to_numpy())

    def test_live_engine_value_matches_helper(self):
        from macro_engine import MacroEngine
        from settings import settings
        from tests.test_macro_fundamentals_review_fixes_2026_11_18 import (
            _FakeEngineWithFred,
            _OrderFaithfulFred,
        )

        # End on last month so the live engine's UNRATE staleness bound
        # (data_engine.FRED_MAX_OBSERVATION_AGE_DAYS) accepts the series.
        last_month = pd.Timestamp.today().normalize().replace(day=1) - pd.offsets.MonthBegin(1)
        start = last_month - pd.offsets.MonthBegin(len(RISING) - 1)
        s = _monthly(RISING, start=start)
        fred = _OrderFaithfulFred({"UNRATE": s}, raise_on=frozenset({"SAHMREALTIME"}))
        with patch.object(settings, "FRED_REQUEST_TIMEOUT_SECONDS", 5.0):
            live, fallback = MacroEngine(
                data_engine=_FakeEngineWithFred(fred)
            )._calculate_sahm_rule_detailed()
        assert fallback is False
        # The helper's last value is the reading the live engine computes
        # from the same UNRATE, made visible at the last month's release date.
        out = _sahm_from_unrate(s)
        assert out.iloc[-1] == pytest.approx(live)
        assert out.index[-1] == _release_date(s.index[-1])


class TestNoLookahead:
    def test_mutating_a_month_only_changes_dates_from_its_release_on(self):
        idx = pd.bdate_range("2015-01-01", "2018-12-31")
        base = _monthly(RISING + [5.0] * 20)
        target = base.index[-2]
        mutated = base.copy()
        mutated.iloc[-2] = 99.0

        a = _asof_align(_sahm_from_unrate(base), idx)
        b = _asof_align(_sahm_from_unrate(mutated), idx)

        # Month dated YYYY-MM-01 is visible only from its release date (the
        # end of the following month) -- later than the 1st of next month.
        visible_from = _release_date(target)
        assert visible_from > target + pd.offsets.MonthBegin(1)
        before = idx < visible_from
        assert before.sum() > 100
        assert a[before].equals(b[before])  # bit-identical, NaNs in the same places
        after = ~before
        assert after.any()
        assert not a[after].equals(b[after])

    def test_mutating_the_last_month_changes_nothing_before_its_release(self):
        base = _monthly(RISING + [5.0] * 20)
        release = _release_date(base.index[-1])
        mutated = base.copy()
        mutated.iloc[-1] = 99.0
        # As of any date before the last month's release (the realistic
        # "today" case), the newest observation changes nothing at all.
        idx = pd.bdate_range("2015-01-01", release - pd.Timedelta(days=1))
        a = _asof_align(_sahm_from_unrate(base), idx)
        b = _asof_align(_sahm_from_unrate(mutated), idx)
        assert a.equals(b)
        # ...and it does show up from the release date on.
        idx_after = pd.bdate_range(release, release + pd.Timedelta(days=10))
        a2 = _asof_align(_sahm_from_unrate(base), idx_after)
        b2 = _asof_align(_sahm_from_unrate(mutated), idx_after)
        assert not a2.equals(b2)

    def test_value_for_month_m_is_invisible_until_its_release(self):
        idx = pd.bdate_range("2016-01-01", "2017-12-29")
        values = [4.0] * 16 + [8.0] + [4.0] * 9  # spike in month index 16
        s = _monthly(values, start="2016-01-01")
        spike_month = s.index[16]
        release = _release_date(spike_month)
        daily = _asof_align(_sahm_from_unrate(s), idx)
        during = daily[(idx >= spike_month) & (idx < release)]
        assert during.notna().any()  # earlier months' readings are visible...
        assert (during.dropna().abs() < 1e-12).all()  # ...but not the spike, in M or M+1
        assert daily[idx >= release].iloc[0] > 0.5  # visible from the release date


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

    def test_reconstruct_macro_regime_calls_helper_with_raw_unrate(self):
        idx = pd.bdate_range("2016-01-01", "2016-03-31")
        flat = pd.Series(1.0, index=idx)
        un = _monthly([4.0] * 20, start="2015-01-01")
        seen = []
        real = rv._sahm_from_unrate

        def spy(unrate):
            seen.append(unrate)
            return real(unrate)

        with patch.object(rv, "_sahm_from_unrate", spy):
            rv._reconstruct_macro_regime_series(idx, flat, flat, flat, un)
        assert len(seen) == 1
        pd.testing.assert_series_equal(seen[0], un)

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
        # Two DTO maps are built (release-lagged for the aggregator,
        # observation-dated for the paper-rules replays, audit w013); each
        # passes the raw UNRATE series to the helper.
        assert len(seen) == 2
        for got in seen:
            pd.testing.assert_series_equal(got, store.get_macro("UNRATE"))

    def test_no_inline_sahm_window_formula_remains(self):
        """No function in refresh_validations.py does its own rolling-12
        Sahm math -- not even the helper, which must delegate to the live
        macro_engine definition -- and the helper is defined exactly once (a
        merge that kept two definitions would silently shadow one)."""
        src = inspect.getsource(rv)
        tree = ast.parse(src)
        rolling_12 = re.compile(r"rolling\(\s*(window\s*=\s*)?12\s*[,)]")
        offenders = []
        helper_defs = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                text = ast.get_source_segment(src, node) or ""
                if node.name == "_sahm_from_unrate":
                    helper_defs.append(text)
                if "sahm" in text.lower() and rolling_12.search(text):
                    offenders.append(node.name)
        assert offenders == []
        assert len(helper_defs) == 1
        assert "sahm_series_from_unrate" in helper_defs[0]
