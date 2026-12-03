"""
tests/test_macro_engine.py
===========================
Unit coverage for macro_engine.py beyond what
tests/test_macro_hmm_integration.py and tests/test_bug_fixes.py already pin.

Those two files cover: MacroEconomicDTO's HMM disagreement-downgrade /
agreement fast-trigger logic, and compute_hmm_risk_on_probability's None
degradation for missing SPY data / insufficient feature rows, plus the
Sahm Rule wiring regression (BUG-1/BUG-2).

This file fills the remaining gaps: calculate_sahm_rule's FRED success and
fallback paths, run_macro_killswitch's full regime-classification truth
table + MacroDataSchema conformance, the HistoricalStore Phase-3 routing
fallback inside compute_hmm_risk_on_probability (never previously exercised
in isolation), the HMM fit/predict exception path, calculate_fama_french_alpha
and its offline proxy-factor fallback.
"""

import math
from datetime import datetime, timezone
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import data_engine
from data_engine import MockDataEngine
from macro_engine import (
    MacroDataSchema,
    MacroEngine,
    macro_killswitch_data_unavailable,
    KILLSWITCH_CRITICAL_MACRO_KEYS,
    REGIME_CRITICAL_MACRO_KEYS,
)


# ============================================================================
# Fixtures / helpers
# ============================================================================

#: Pinned "now" for the FRED staleness bound (data_engine.
#: FRED_MAX_OBSERVATION_AGE_DAYS): the dated fakes below are relative to it,
#: so the result does not depend on the day the suite runs. A real fredapi
#: Series is always dated; an undated one is rejected (fail closed).
PINNED_NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
#: The newest monthly observation date a just-published release carries.
LATEST_MONTH = "2026-10-01"


@pytest.fixture(autouse=True)
def _pin_now(monkeypatch):
    monkeypatch.setattr(data_engine, "_utc_now", lambda: PINNED_NOW)


def _monthly(values, end=LATEST_MONTH):
    """A FRED monthly series (dated the 1st) whose newest row is ``end``."""
    return pd.Series(list(values), index=pd.date_range(end=end, periods=len(values), freq="MS"))


def _fred_order(series, limit=None, sort_order="asc"):
    """Like FRED's series/observations: ``sort_order`` (default ``asc``)
    then ``limit`` rows of that order, returned in API order."""
    rows = series.sort_index()
    if sort_order == "desc":
        rows = rows.iloc[::-1]
    if limit is not None:
        rows = rows.iloc[: int(limit)]
    return rows


class _FakeFred:
    """Stand-in for fredapi.Fred whose get_series honours FRED's
    series/observations semantics: rows ascending by date unless
    ``sort_order='desc'``, and ``limit`` applied AFTER that ordering (so
    ``limit=1`` with the default order is the OLDEST row, as on real FRED)."""

    def __init__(self, series_map=None, raise_on=None):
        self._series_map = series_map or {}
        self._raise_on = raise_on or set()

    def get_series(self, series_id, observation_start=None, observation_end=None, **kwargs):
        """fredapi's real signature; FRED series/observations semantics
        (ascending by date unless ``sort_order='desc'``; ``limit`` applied
        after that ordering) via ``_fred_order``."""
        if series_id in self._raise_on:
            raise RuntimeError(f"FRED unavailable for {series_id}")
        return _fred_order(
            self._series_map.get(series_id, pd.Series(dtype=float)),
            kwargs.get("limit"), kwargs.get("sort_order", "asc"),
        )


class _FakeEngineWithFred:
    def __init__(self, fred):
        self.fred = fred


@pytest.fixture
def engine():
    return MacroEngine(data_engine=MockDataEngine())


# ============================================================================
# calculate_sahm_rule
# ============================================================================

class TestCalculateSahmRule:
    def test_no_data_engine_returns_fallback(self):
        me = MacroEngine(data_engine=None)
        assert me.calculate_sahm_rule(fallback_val=0.42) == 0.42

    def test_data_engine_without_fred_attribute_returns_fallback(self):
        """MockDataEngine carries no `.fred` attribute -- calculate_sahm_rule
        must degrade to the fallback rather than raising AttributeError."""
        me = MacroEngine(data_engine=MockDataEngine())
        assert me.calculate_sahm_rule(fallback_val=0.0) == 0.0

    def test_direct_sahmrealtime_series_is_used_when_available(self):
        fred = _FakeFred(series_map={"SAHMREALTIME": _monthly([0.1, 0.2, 0.35])})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me.calculate_sahm_rule() == 0.35

    def test_falls_back_to_unrate_computation_when_sahmrealtime_unavailable(self):
        # 15 months of UNRATE: flat 4.0 then a jump to 5.0 for the last 3 months,
        # producing a positive (rising) Sahm reading via the 3mo-MA - min(3mo-MA) formula.
        unrate_values = [4.0] * 12 + [4.5, 5.0, 5.5]
        idx = pd.date_range(end=LATEST_MONTH, periods=len(unrate_values), freq="MS")
        unrate = pd.Series(unrate_values, index=idx)
        fred = _FakeFred(series_map={"UNRATE": unrate}, raise_on={"SAHMREALTIME"})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        result = me.calculate_sahm_rule()
        assert result > 0.0  # unemployment is rising relative to its 12mo trailing low

    def test_empty_unrate_series_returns_fallback(self):
        fred = _FakeFred(series_map={"UNRATE": pd.Series(dtype=float)}, raise_on={"SAHMREALTIME"})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me.calculate_sahm_rule(fallback_val=-1.0) == -1.0

    def test_total_fred_failure_returns_fallback_never_raises(self):
        class _BrokenFred:
            fred_active = True

            def get_series(self, *a, **k):
                raise ConnectionError("network down")

        me = MacroEngine(data_engine=_FakeEngineWithFred(_BrokenFred()))
        assert me.calculate_sahm_rule(fallback_val=0.0) == 0.0


# ============================================================================
# _calculate_sahm_rule_detailed — same paths, plus the used_fallback flag
# (pipeline/production_steps.py and main.py use this to set
# MacroEconomicDTO.data_unavailable; calculate_sahm_rule() itself is now a
# one-line delegate over this, verified byte-identical above).
# ============================================================================

class TestCalculateSahmRuleDetailed:
    def test_no_data_engine_reports_fallback_used(self):
        me = MacroEngine(data_engine=None)
        value, used_fallback = me._calculate_sahm_rule_detailed(fallback_val=0.42)
        assert value == 0.42
        assert used_fallback is True

    def test_data_engine_without_fred_attribute_reports_fallback_used(self):
        me = MacroEngine(data_engine=MockDataEngine())
        value, used_fallback = me._calculate_sahm_rule_detailed(fallback_val=0.0)
        assert value == 0.0
        assert used_fallback is True

    def test_direct_sahmrealtime_series_reports_fallback_not_used(self):
        fred = _FakeFred(series_map={"SAHMREALTIME": _monthly([0.1, 0.2, 0.35])})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        value, used_fallback = me._calculate_sahm_rule_detailed()
        assert value == 0.35
        assert used_fallback is False

    def test_unrate_computation_reports_fallback_not_used(self):
        unrate_values = [4.0] * 12 + [4.5, 5.0, 5.5]
        idx = pd.date_range(end=LATEST_MONTH, periods=len(unrate_values), freq="MS")
        unrate = pd.Series(unrate_values, index=idx)
        fred = _FakeFred(series_map={"UNRATE": unrate}, raise_on={"SAHMREALTIME"})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        value, used_fallback = me._calculate_sahm_rule_detailed()
        assert value > 0.0
        assert used_fallback is False

    def test_empty_unrate_series_reports_fallback_used(self):
        fred = _FakeFred(series_map={"UNRATE": pd.Series(dtype=float)}, raise_on={"SAHMREALTIME"})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        value, used_fallback = me._calculate_sahm_rule_detailed(fallback_val=-1.0)
        assert value == -1.0
        assert used_fallback is True

    def test_total_fred_failure_reports_fallback_used(self):
        class _BrokenFred:
            fred_active = True

            def get_series(self, *a, **k):
                raise ConnectionError("network down")

        me = MacroEngine(data_engine=_FakeEngineWithFred(_BrokenFred()))
        value, used_fallback = me._calculate_sahm_rule_detailed(fallback_val=0.0)
        assert value == 0.0
        assert used_fallback is True

    def test_direct_sahmrealtime_uses_newest_dated_observation_not_oldest(self):
        """FRED's default order is ascending, so a bare ``limit`` returned
        SAHMREALTIME's 1959 values. The newest observation is the one used."""
        idx = pd.DatetimeIndex(["1959-12-01", "1960-01-01", "2026-09-01", "2026-10-01"])
        fred = _FakeFred(series_map={"SAHMREALTIME": pd.Series([0.0, 0.03, 0.4, 0.63], index=idx)})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        value, used_fallback = me._calculate_sahm_rule_detailed()
        assert value == 0.63
        assert used_fallback is False

    def test_direct_sahmrealtime_trailing_nan_uses_newest_finite(self):
        idx = pd.DatetimeIndex(["2026-08-01", "2026-09-01", "2026-10-01"])
        fred = _FakeFred(series_map={"SAHMREALTIME": pd.Series([0.3, 0.4, float("nan")], index=idx)})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me._calculate_sahm_rule_detailed() == (0.4, False)

    def test_nan_unrate_computation_reports_fallback_used(self):
        """A missing month inside the trailing windows leaves the computed
        Sahm value NaN: reported as the fallback, never as a reading."""
        unrate_values = [4.0] * 13 + [float("nan"), 5.5]
        idx = pd.date_range(end=LATEST_MONTH, periods=len(unrate_values), freq="MS")
        fred = _FakeFred(series_map={"UNRATE": pd.Series(unrate_values, index=idx)},
                         raise_on={"SAHMREALTIME"})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me._calculate_sahm_rule_detailed(fallback_val=0.0) == (0.0, True)

    # -- staleness bound (review 2 of #1184) --------------------------------

    def test_stale_sahmrealtime_falls_to_the_unrate_computation(self):
        """A SAHMREALTIME whose newest value is past the 100-day bound is no
        reading: the manual UNRATE path runs on current data instead."""
        unrate_values = [4.0] * 12 + [4.5, 5.0, 5.5]
        fred = _FakeFred(series_map={
            "SAHMREALTIME": _monthly([0.1, 0.2, 9.9], end="2026-07-01"),  # 140 days old
            "UNRATE": _monthly(unrate_values),
        })
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        value, used_fallback = me._calculate_sahm_rule_detailed()
        assert used_fallback is False
        assert value != 9.9 and value > 0.0

    def test_undated_sahmrealtime_falls_to_the_unrate_computation(self):
        unrate_values = [4.0] * 15
        fred = _FakeFred(series_map={
            "SAHMREALTIME": pd.Series([0.1, 0.2, 0.9]),  # RangeIndex: undatable
            "UNRATE": _monthly(unrate_values),
        })
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me._calculate_sahm_rule_detailed() == (0.0, False)

    def test_sahmrealtime_within_the_bound_is_used(self):
        """Just before a release (and with a one-month slip) the newest
        monthly value is up to ~100 days old and is still a reading."""
        idx = pd.DatetimeIndex(["2026-07-10", "2026-08-10"])  # newest exactly 100 days old
        fred = _FakeFred(series_map={"SAHMREALTIME": pd.Series([0.2, 0.3], index=idx)})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me._calculate_sahm_rule_detailed() == (0.3, False)

    def test_stale_unrate_manual_path_reports_fallback(self):
        unrate_values = [4.0] * 12 + [4.5, 5.0, 5.5]
        fred = _FakeFred(series_map={"UNRATE": _monthly(unrate_values, end="2026-07-01")},
                         raise_on={"SAHMREALTIME"})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me._calculate_sahm_rule_detailed(fallback_val=0.0) == (0.0, True)

    def test_undated_unrate_manual_path_reports_fallback(self):
        fred = _FakeFred(series_map={"UNRATE": pd.Series([4.0] * 12 + [4.5, 5.0, 5.5])},
                         raise_on={"SAHMREALTIME"})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me._calculate_sahm_rule_detailed(fallback_val=0.0) == (0.0, True)

    def test_calculate_sahm_rule_is_a_byte_identical_delegate(self):
        """calculate_sahm_rule() must return exactly the float half of
        _calculate_sahm_rule_detailed()'s tuple across every path above --
        the refactor must not change any existing caller's observed value."""
        fred = _FakeFred(series_map={"SAHMREALTIME": _monthly([0.1, 0.2, 0.44])})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        detailed_value, _ = me._calculate_sahm_rule_detailed()
        assert me.calculate_sahm_rule() == detailed_value == 0.44


# ============================================================================
# macro_killswitch_data_unavailable — the shared missing-key detector
# ============================================================================

class TestMacroKillswitchDataUnavailable:
    def test_all_keys_present_is_available(self):
        macro_raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "VIXCLS": 18.0}
        assert macro_killswitch_data_unavailable(macro_raw) is False

    def test_empty_dict_is_unavailable(self):
        assert macro_killswitch_data_unavailable({}) is True

    def test_missing_vixcls_alone_is_unavailable(self):
        macro_raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0}
        assert macro_killswitch_data_unavailable(macro_raw) is True

    def test_missing_t10y2y_alone_is_unavailable(self):
        macro_raw = {"BAMLH0A0HYM2": 3.0, "VIXCLS": 18.0}
        assert macro_killswitch_data_unavailable(macro_raw) is True

    def test_none_value_for_a_present_key_counts_as_missing(self):
        """A key literally present but holding None (e.g. a provider that
        returns {key: None} rather than omitting the key) must still count
        as unavailable -- CONSTRAINT #4 cares about a real reading, not
        merely key presence."""
        macro_raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": None, "VIXCLS": 18.0}
        assert macro_killswitch_data_unavailable(macro_raw) is True

    def test_restricted_keys_param_ignores_vixcls(self):
        """run_macro_killswitch() never receives VIXCLS -- passing the
        restricted REGIME_CRITICAL_MACRO_KEYS must not report unavailable
        merely because VIXCLS (outside that function's contract) is absent."""
        macro_raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0}  # no VIXCLS at all
        assert macro_killswitch_data_unavailable(macro_raw, keys=REGIME_CRITICAL_MACRO_KEYS) is False
        # But the full (default) key set correctly flags VIXCLS's absence.
        assert macro_killswitch_data_unavailable(macro_raw) is True

    def test_key_sets_are_consistent(self):
        assert set(REGIME_CRITICAL_MACRO_KEYS) == {"T10Y2Y", "BAMLH0A0HYM2"}
        assert set(KILLSWITCH_CRITICAL_MACRO_KEYS) == {"T10Y2Y", "BAMLH0A0HYM2", "VIXCLS"}

    def test_fabricated_key_reports_unavailable_even_though_present_and_non_none(self):
        """The populated-but-fabricated blind spot: data_engine.DataEngine's
        hardcoded emergency fallback populates EVERY killswitch-critical key
        with a benign literal, so plain presence/None checking alone reports
        "available" even when the whole snapshot is fabricated. A caller
        that knows which keys came from that fallback must be able to force
        the correct answer via fabricated_keys."""
        macro_raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "VIXCLS": 18.0}
        assert macro_killswitch_data_unavailable(macro_raw) is False
        assert macro_killswitch_data_unavailable(
            macro_raw, fabricated_keys=frozenset({"VIXCLS"})
        ) is True

    def test_fabricated_keys_outside_the_checked_key_set_are_ignored(self):
        """UNRATE can be fabricated (it's in _MACRO_HARDCODED_FALLBACK) but
        is not killswitch-critical -- its fabrication must not trip this
        check when only the killswitch-critical keys are real."""
        macro_raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "VIXCLS": 18.0}
        assert macro_killswitch_data_unavailable(
            macro_raw, fabricated_keys=frozenset({"UNRATE"})
        ) is False

    def test_default_fabricated_keys_is_empty_reproduces_prior_behavior(self):
        """Every pre-existing call site that doesn't pass fabricated_keys at
        all must see byte-identical behavior."""
        macro_raw = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "VIXCLS": 18.0}
        assert macro_killswitch_data_unavailable(macro_raw) is False


# ============================================================================
# run_macro_killswitch — regime classification truth table + schema
# ============================================================================

class TestRunMacroKillswitch:
    def test_inverted_curve_and_high_credit_spread_is_recession(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": -0.5, "BAMLH0A0HYM2": 7.0}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "RECESSION"

    def test_high_sahm_alone_is_recession_regardless_of_curve(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 1.0}, sahm_rule_val=0.65)
        assert df["market_regime"].iloc[0] == "RECESSION"

    def test_high_credit_spread_alone_is_credit_event(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 6.5}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "CREDIT EVENT"

    def test_moderate_credit_spread_is_neutral(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 5.0}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "NEUTRAL"

    def test_benign_conditions_are_risk_on(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "RISK ON"

    def test_missing_macro_keys_fail_closed_to_recession(self, engine):
        """An empty raw dict must not raise, and must NOT silently resolve to
        "RISK ON" via the substituted benign defaults (T10Y2Y=0.5,
        BAMLH0A0HYM2=3.5 -- credit_spread=3.5 is below the 4.5 NEUTRAL floor).
        CONSTRAINT #4/#6: a missing FRED reading must fail closed, not read
        as a real "not stressed" measurement -- market_regime is forced to
        RECESSION and data_unavailable is reported True."""
        df = engine.run_macro_killswitch({}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "RECESSION"
        assert df["data_unavailable"].iloc[0] == True  # noqa: E712

    @pytest.mark.parametrize("key", ["T10Y2Y", "BAMLH0A0HYM2"])
    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), "n/a"])
    def test_non_finite_macro_value_fails_closed_without_raising(self, engine, key, bad):
        """A present-but-NaN reading (FRED's "." marker) is missing data, not
        a measurement: data_unavailable=True and the regime fails closed. It
        must not crash the schema check (NaN in a non-null column) either."""
        raw = {"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}
        raw[key] = bad
        df = engine.run_macro_killswitch(raw, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "RECESSION"
        assert df["data_unavailable"].iloc[0] == True  # noqa: E712

    def test_present_macro_keys_report_data_available(self, engine):
        """When both T10Y2Y and BAMLH0A0HYM2 are present, data_unavailable
        must be False regardless of the resulting regime -- this is the
        byte-identical-when-healthy regression guard."""
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "RISK ON"
        assert df["data_unavailable"].iloc[0] == False  # noqa: E712

    def test_only_t10y2y_missing_fails_closed(self, engine):
        df = engine.run_macro_killswitch({"BAMLH0A0HYM2": 2.0}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "RECESSION"
        assert df["data_unavailable"].iloc[0] == True  # noqa: E712

    def test_only_baml_missing_fails_closed(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "RECESSION"
        assert df["data_unavailable"].iloc[0] == True  # noqa: E712

    def test_data_unavailable_never_downgrades_an_independently_worse_regime(self, engine):
        """If the (present) data already implies RECESSION/CREDIT EVENT via
        the ordinary rules, a missing key elsewhere must not soften that --
        this only forces the fallthrough "RISK ON" case, never overrides a
        worse classification already reached on real data."""
        df = engine.run_macro_killswitch({"BAMLH0A0HYM2": 7.0}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "CREDIT EVENT"
        assert df["data_unavailable"].iloc[0] == True  # noqa: E712

    def test_output_conforms_to_macro_data_schema(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0}, sahm_rule_val=0.1)
        # run_macro_killswitch already calls MacroDataSchema.validate internally;
        # re-validating here proves the contract holds independent of internals.
        validated = MacroDataSchema.validate(df)
        assert len(validated) == 1

    def test_negative_sahm_is_a_real_reading_and_passes_schema(self, engine):
        """FRED's SAHMREALTIME compares the current 3-month average against
        the minimum of the PREVIOUS 12 months, so it is legitimately negative
        while unemployment falls (2026-07 -0.03, 2026-08 -0.07). Now that the
        snapshot reads the latest observation instead of the 1959-60 rows, a
        ge=0.0 bound would turn that real reading into a SchemaError that
        crashes MacroStep and the whole cycle."""
        df = engine.run_macro_killswitch({"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0}, sahm_rule_val=-0.07)
        assert df["sahm_rule_indicator"].iloc[0] == pytest.approx(-0.07)
        assert df["market_regime"].iloc[0] == "RISK ON"
        assert df["data_unavailable"].iloc[0] == False  # noqa: E712

    def test_nan_sahm_rejected_by_schema(self, engine):
        """sahm_rule_indicator stays non-nullable in MacroDataSchema -- a NaN
        (not a reading) must fail schema validation, not silently pass."""
        with pytest.raises(Exception):
            engine.run_macro_killswitch({"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0}, sahm_rule_val=float("nan"))

    def test_fabricated_keys_forces_recession_despite_fully_populated_input(self, engine):
        """The populated-but-fabricated blind spot, at the run_macro_killswitch
        level: benign inputs that would otherwise classify RISK ON must fail
        closed to RECESSION when the caller flags T10Y2Y/BAMLH0A0HYM2 as
        fabricated, even though both keys are present and non-None."""
        df = engine.run_macro_killswitch(
            {"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}, sahm_rule_val=0.0,
            fabricated_keys=frozenset({"T10Y2Y"}),
        )
        assert df["market_regime"].iloc[0] == "RECESSION"
        assert df["data_unavailable"].iloc[0] == True  # noqa: E712

    def test_fabricated_keys_default_reproduces_prior_behavior(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}, sahm_rule_val=0.0)
        assert df["market_regime"].iloc[0] == "RISK ON"
        assert df["data_unavailable"].iloc[0] == False  # noqa: E712


# ============================================================================
# fetch_proxy_factors_offline
# ============================================================================

class TestFetchProxyFactorsOffline:
    def test_returns_expected_columns_and_length(self, engine):
        idx = pd.date_range("2024-01-01", periods=50, freq="B")
        factors = engine.fetch_proxy_factors_offline(idx)
        assert list(factors.columns) == ["Mkt-RF", "SMB", "HML", "RF"]
        assert len(factors) == 50
        assert (factors.index == idx).all()

    def test_deterministic_across_calls(self, engine):
        """Seeded RNG (seed=42) makes this offline fallback reproducible --
        a regression that removes the seed would make CI flaky."""
        idx = pd.date_range("2024-01-01", periods=20, freq="B")
        first = engine.fetch_proxy_factors_offline(idx)
        second = engine.fetch_proxy_factors_offline(idx)
        pd.testing.assert_frame_equal(first, second)


# ============================================================================
# calculate_fama_french_alpha
# ============================================================================

class TestCalculateFamaFrenchAlpha:
    def test_insufficient_points_raises_value_error(self, engine):
        short_returns = pd.Series([0.01, 0.02], index=pd.bdate_range("2024-01-01", periods=2))
        with pytest.raises(ValueError):
            engine.calculate_fama_french_alpha(short_returns)

    def test_regression_with_explicit_factors_returns_expected_keys(self, engine):
        idx = pd.bdate_range("2024-01-01", periods=60)
        rng = np.random.RandomState(11)
        stock_returns = pd.Series(rng.normal(0.001, 0.01, 60), index=idx)
        factors = engine.fetch_proxy_factors_offline(idx)
        result = engine.calculate_fama_french_alpha(stock_returns, factors_df=factors)
        for key in ("alpha", "beta_market", "beta_size", "beta_value", "p_value_alpha", "r_squared"):
            assert key in result
            assert isinstance(result[key], float)
        assert 0.0 <= result["r_squared"] <= 1.0

    def test_no_index_overlap_raises_value_error(self, engine):
        stock_idx = pd.bdate_range("2024-01-01", periods=30)
        stock_returns = pd.Series(np.random.RandomState(1).normal(0, 0.01, 30), index=stock_idx)
        disjoint_idx = pd.bdate_range("2030-01-01", periods=30)  # no overlap at all
        factors = pd.DataFrame(
            {"Mkt-RF": 0.0, "SMB": 0.0, "HML": 0.0, "RF": 0.0001}, index=disjoint_idx
        )
        with pytest.raises(ValueError):
            engine.calculate_fama_french_alpha(stock_returns, factors_df=factors)

    def test_no_datareader_is_an_honest_unavailable_not_synthetic_factors(self, engine, monkeypatch):
        """sw086: without pandas_datareader the engine used to regress on
        RANDOM synthetic factors and report the result as a real alpha. It
        now returns NaN outputs and an ``unavailable_reason``."""
        monkeypatch.setattr("macro_engine.DATA_READER_AVAILABLE", False)
        idx = pd.bdate_range("2024-01-01", periods=40)
        rng = np.random.RandomState(5)
        stock_returns = pd.Series(rng.normal(0.001, 0.01, 40), index=idx)
        result = engine.calculate_fama_french_alpha(stock_returns)
        assert math.isnan(result["alpha"]) and math.isnan(result["r_squared"])
        assert "unavailable" in result["unavailable_reason"]

    def test_fetch_failure_is_an_honest_unavailable(self, engine, monkeypatch):
        import macro_engine as me

        class _Web:
            @staticmethod
            def DataReader(*a, **k):
                raise OSError("famafrench down")

        monkeypatch.setattr(me, "DATA_READER_AVAILABLE", True)
        monkeypatch.setattr(me, "web", _Web, raising=False)
        idx = pd.bdate_range("2024-01-01", periods=40)
        result = engine.calculate_fama_french_alpha(pd.Series(0.001, index=idx))
        assert math.isnan(result["alpha"])
        assert "fetch failed" in result["unavailable_reason"]

    def test_monthly_factors_regress_on_monthly_compounded_returns(self, engine, monkeypatch):
        """sw086: monthly factors used to be forward-filled onto DAILY
        returns. The fetched path now compounds the daily returns to months
        (dropping partial months) and regresses month on month."""
        import macro_engine as me

        months = pd.period_range("2023-01", "2024-12", freq="M")
        rng = np.random.default_rng(3)
        mkt = rng.normal(0.8, 4.0, len(months))  # percent, as Ken French ships it
        ff = pd.DataFrame({"Mkt-RF": mkt, "SMB": rng.normal(0, 2, len(months)),
                           "HML": rng.normal(0, 2, len(months)), "RF": 0.3}, index=months)
        seen = {}

        class _Web:
            @staticmethod
            def DataReader(*a, **k):
                return {0: ff.copy()}

        monkeypatch.setattr(me, "DATA_READER_AVAILABLE", True)
        monkeypatch.setattr(me, "web", _Web, raising=False)

        # Daily returns built so each month compounds to exactly
        # RF + 1.0 * (Mkt-RF): beta_market 1, alpha 0 on the MONTHLY data.
        days = pd.bdate_range("2023-01-01", "2024-12-31")
        daily = pd.Series(0.0, index=days)
        for p, m, in zip(months, mkt):
            mask = days.to_period("M") == p
            n = int(mask.sum())
            monthly_total = (m + 0.3) / 100.0
            daily[mask] = (1.0 + monthly_total) ** (1.0 / n) - 1.0

        orig_ols = me.sm.OLS

        def _spy_ols(y, X):
            seen["n"] = len(y)
            return orig_ols(y, X)

        monkeypatch.setattr(me.sm, "OLS", _spy_ols)
        result = engine.calculate_fama_french_alpha(daily)
        assert seen["n"] == 24  # 24 months, not ~520 days
        assert result["beta_market"] == pytest.approx(1.0, abs=1e-6)
        assert abs(result["alpha"]) < 1e-6
        assert "unavailable_reason" not in result

    def test_synthetic_helper_does_not_reseed_the_global_rng(self, engine):
        np.random.seed(123)
        expected = np.random.random()
        np.random.seed(123)
        engine.fetch_proxy_factors_offline(pd.bdate_range("2024-01-01", periods=10))
        assert np.random.random() == expected


# ============================================================================
# _fallback_sentiment — retained keyword scorer (BUG-1 regression guard target;
# analyze_sentiment / fetch_and_compile_macro were removed as orphaned scaffolding)
# ============================================================================

class TestFallbackSentiment:
    def test_positive_keywords_yield_positive_score(self, engine):
        result = engine._fallback_sentiment("strong bullish growth outlook with profit upside")
        assert result > 0.0

    def test_negative_keywords_yield_negative_score(self, engine):
        result = engine._fallback_sentiment("bearish recession risk distress and weak sell signals")
        assert result < 0.0

    def test_mixed_keywords_partially_cancel(self, engine):
        result = engine._fallback_sentiment("bullish growth but bearish recession risk")
        assert -1.0 <= result <= 1.0

    def test_no_keyword_matches_returns_zero(self, engine):
        assert engine._fallback_sentiment("the cat sat on the mat") == 0.0

    def test_empty_string_returns_zero(self, engine):
        assert engine._fallback_sentiment("") == 0.0


# ============================================================================
# compute_hmm_risk_on_probability — gaps not covered by
# tests/test_macro_hmm_integration.py
# ============================================================================

class TestComputeHmmRiskOnProbabilityGaps:
    def _spy_df(self, n=500, seed=1):
        rng = np.random.RandomState(seed)
        prices = 400 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, n)))
        idx = pd.bdate_range(end=pd.Timestamp.now(), periods=n)
        return pd.DataFrame({"Close": prices}, index=idx)

    def test_missing_vixcls_column_returns_none(self, engine, disable_historical_store):
        """settings.HISTORICAL_STORE_ENABLED defaults True, which would route
        macro history through the real on-disk HistoricalStore (bypassing
        whatever this test patches onto data_engine.fetch_macro_history) --
        disabled via the shared fixture so the direct-fetch path under test
        is actually exercised."""
        spy_df = self._spy_df()
        broken_engine = MacroEngine(data_engine=MockDataEngine())
        with mock.patch.object(
            broken_engine.data_engine, "fetch_macro_history",
            return_value=pd.DataFrame({"NOT_VIX": [1.0] * 200}),
        ):
            result = broken_engine.compute_hmm_risk_on_probability(spy_df)
        assert result is None

    def test_hmm_fit_exception_returns_none_not_raise(self, engine, disable_historical_store):
        """A statistical second opinion failing must never crash the primary
        rules-based pipeline -- fit()/predict_proba() raising must degrade to
        None (CONSTRAINT #6).

        HISTORICAL_STORE_ENABLED disabled via the shared fixture: the
        macro-history fetch that happens before fit() is ever called would
        otherwise route through the real, on-disk HistoricalStore (confirmed
        polluting quant_platform.db's macro_history table via direct
        execution) -- this test only cares about the fit()-raises path, so
        the fetch itself uses the direct MockDataEngine.fetch_macro_history()
        path like its sibling tests in this class already do."""
        spy_df = self._spy_df()
        with mock.patch.object(engine._hmm_detector, "fit", side_effect=RuntimeError("singular matrix")):
            result = engine.compute_hmm_risk_on_probability(spy_df)
        assert result is None

    def test_historical_store_disabled_uses_direct_fetch(self, engine, disable_historical_store):
        spy_df = self._spy_df()
        result = engine.compute_hmm_risk_on_probability(spy_df)
        assert result is None or (0.0 <= result["risk_on_probability"] <= 1.0)

    def test_historical_store_failure_falls_back_to_direct_fetch(self, engine):
        """When HISTORICAL_STORE_ENABLED=True but HistoricalStore construction
        raises, the engine must fall back to data_engine.fetch_macro_history()
        (pre-Phase-3 behavior) rather than returning None outright."""
        spy_df = self._spy_df()
        with mock.patch("settings.settings.HISTORICAL_STORE_ENABLED", True), \
             mock.patch("data.historical_store.HistoricalStore", side_effect=RuntimeError("db locked")):
            result = engine.compute_hmm_risk_on_probability(spy_df)
        # Falls through to MockDataEngine.fetch_macro_history(), which returns
        # a usable 500-row synthetic series -- so this must succeed, not None.
        assert result is not None
        assert 0.0 <= result["risk_on_probability"] <= 1.0

    def test_fetch_macro_history_exception_returns_none(self, engine, disable_historical_store):
        spy_df = self._spy_df()
        with mock.patch.object(
            engine.data_engine, "fetch_macro_history", side_effect=RuntimeError("FRED down")
        ):
            result = engine.compute_hmm_risk_on_probability(spy_df)
        assert result is None


# ============================================================================
# sahm_from_unrate -- the one pure Sahm function (live UNRATE fallback and
# execution/macro_snapshot.py's cache read both call it)
# ============================================================================

class TestSahmFromUnrate:
    def test_known_numeric_example(self):
        from macro_engine import sahm_from_unrate

        # ma3(t) = mean(4.3, 4.6, 4.9) = 4.6; min ma3 over t-12..t-1 = 4.0.
        unrate = _monthly([4.0] * 12 + [4.3, 4.6, 4.9])
        assert sahm_from_unrate(unrate) == pytest.approx(0.6, abs=1e-12)

    def test_falling_unemployment_is_negative(self):
        from macro_engine import sahm_from_unrate

        # ma3(t) = 4.6; the lowest earlier ma3 is ma3(t-1) = mean(5.0, 4.8, 4.6) = 4.8.
        unrate = _monthly([5.0] * 12 + [4.8, 4.6, 4.4])
        assert sahm_from_unrate(unrate) == pytest.approx(4.6 - 4.8, abs=1e-12)

    def test_insufficient_history_is_nan_not_zero(self):
        from macro_engine import SAHM_MIN_UNRATE_ROWS, sahm_from_unrate

        assert SAHM_MIN_UNRATE_ROWS == 15
        assert math.isnan(sahm_from_unrate(_monthly([4.0] * 14)))
        assert math.isfinite(sahm_from_unrate(_monthly([4.0] * 15)))
        assert math.isnan(sahm_from_unrate(pd.Series(dtype=float)))
        assert math.isnan(sahm_from_unrate(None))

    def test_non_finite_in_window_is_nan_outside_window_is_ignored(self):
        from macro_engine import sahm_from_unrate

        values = [4.0] * 20 + [4.3, 4.6, 4.9]
        in_window = list(values)
        in_window[-10] = float("nan")
        assert math.isnan(sahm_from_unrate(_monthly(in_window)))
        outside = list(values)
        outside[2] = float("nan")  # 20 rows back: outside the 15-row window
        assert sahm_from_unrate(_monthly(outside)) == sahm_from_unrate(_monthly(values))

    def test_lookahead_free_perturbation(self):
        """Mutating rows after month t leaves the value at t bit-identical:
        the indicator at each t, computed on the series up to t, matches
        between the original and a series whose future was rewritten."""
        from macro_engine import sahm_from_unrate

        rng = np.random.RandomState(7)
        original = _monthly(4.0 + rng.normal(0, 0.2, 48).cumsum() * 0.1)
        cut = 30
        perturbed = original.copy()
        perturbed.iloc[cut:] = perturbed.iloc[cut:] * 3.0 + 1.5

        for t in range(cut):
            a = sahm_from_unrate(original.iloc[: t + 1])
            b = sahm_from_unrate(perturbed.iloc[: t + 1])
            assert (math.isnan(a) and math.isnan(b)) or a == b
        # The full-series value does see the change: the function reads the
        # last row, it is not frozen.
        assert sahm_from_unrate(original) != sahm_from_unrate(perturbed)

    def test_live_unrate_fallback_returns_exactly_the_shared_function(self):
        from macro_engine import sahm_from_unrate

        rng = np.random.RandomState(11)
        unrate = _monthly(4.0 + rng.normal(0, 0.15, 30).cumsum() * 0.1)
        fred = _FakeFred(series_map={"UNRATE": unrate}, raise_on={"SAHMREALTIME"})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        value, used_fallback = me._calculate_sahm_rule_detailed()
        assert used_fallback is False
        assert value == sahm_from_unrate(unrate)


# ============================================================================
# Real FRED data (public CSVs, fetched 2026-11-18): UNRATE as published, with
# the October 2025 release FRED never published (blank in the CSV, NaN here).
# ============================================================================

#: FRED UNRATE 2023-01-01 .. 2026-10-01 (46 months; 2025-10 unpublished).
REAL_UNRATE_2023_01_TO_2026_10 = [
    3.5, 3.6, 3.5, 3.4, 3.6, 3.6, 3.5, 3.7, 3.7, 3.9, 3.7, 3.8,          # 2023
    3.7, 3.9, 3.9, 3.9, 3.9, 4.1, 4.2, 4.2, 4.1, 4.1, 4.2, 4.1,          # 2024
    4.0, 4.2, 4.2, 4.2, 4.3, 4.1, 4.3, 4.3, 4.4, float("nan"), 4.5, 4.4,  # 2025
    4.3, 4.4, 4.3, 4.3, 4.3, 4.2, 4.1, 4.1, 4.2, 4.1,                    # 2026-01..10
]
#: FRED SAHMCURRENT (Sahm on current-vintage UNRATE) 2024-03 .. 2025-09.
REAL_SAHMCURRENT_2024_03_TO_2025_09 = [
    0.33, 0.4, 0.4, 0.43, 0.5, 0.57, 0.53, 0.4, 0.4, 0.4, 0.37, 0.3,
    0.3, 0.3, 0.33, 0.23, 0.17, 0.13, 0.23,
]
#: FRED UNRATE 2000-03-01 .. 2001-06-01: FRED's published Sahm for 2001-06 is 0.50.
REAL_UNRATE_2000_03_TO_2001_06 = [
    4.0, 3.8, 4.0, 4.0, 4.0, 4.1, 3.9, 3.9, 3.9, 3.9, 4.2, 4.2, 4.3, 4.4, 4.3, 4.5,
]
#: FRED UNRATE 2002-05-01 .. 2003-07-01: FRED's published Sahm for 2003-07 is 0.50.
REAL_UNRATE_2002_05_TO_2003_07 = [
    5.8, 5.8, 5.8, 5.7, 5.7, 5.7, 5.9, 6.0, 5.8, 5.9, 5.9, 6.0, 6.1, 6.3, 6.2,
]


def _unrounded_sahm(unrate: pd.Series) -> float:
    """The pre-F1 arithmetic (no rounding), for documenting the float error."""
    ma3 = unrate.rolling(3).mean()
    return float((ma3 - ma3.shift(1).rolling(12).min()).iloc[-1])


def _real_unrate() -> pd.Series:
    return _monthly(REAL_UNRATE_2023_01_TO_2026_10, end="2026-10-01")


class TestSahmRoundingF1:
    """F1: a true Sahm of exactly 0.50 must be 0.5, not 0.49999999999999956,
    or every ``>= 0.5`` threshold fails open on it."""

    @pytest.mark.parametrize("values,end", [
        (REAL_UNRATE_2000_03_TO_2001_06, "2001-06-01"),
        (REAL_UNRATE_2002_05_TO_2003_07, "2003-07-01"),
    ])
    def test_true_050_reading_is_exactly_half_and_trips_the_threshold(self, values, end):
        from macro_engine import sahm_from_unrate

        unrate = _monthly(values, end=end)
        # The unrounded arithmetic lands just under the line (the F1 bug).
        assert _unrounded_sahm(unrate) < 0.5
        value = sahm_from_unrate(unrate)
        assert value == 0.5
        assert value >= 0.5

    def test_2024_07_reading_is_exactly_half(self):
        from macro_engine import sahm_from_unrate

        # FRED SAHMCURRENT 2024-07 = 0.50.
        assert sahm_from_unrate(_real_unrate().loc[:"2024-07-01"]) == 0.5

    def test_dto_kill_switch_fires_on_a_true_050_reading(self):
        from dto_models import MacroEconomicDTO
        from macro_engine import sahm_from_unrate

        sahm = sahm_from_unrate(_monthly(REAL_UNRATE_2000_03_TO_2001_06, end="2001-06-01"))
        dto = MacroEconomicDTO(yield_curve_10y_2y=0.2, high_yield_oas=3.0, inflation_rate=3.0,
                               vix_value=15.0, sahm_rule_indicator=sahm)
        assert dto.killSwitch is True

    def test_matches_fred_published_sahmcurrent_on_real_data(self):
        from macro_engine import sahm_series_from_unrate

        series = sahm_series_from_unrate(_real_unrate())
        published = pd.Series(
            REAL_SAHMCURRENT_2024_03_TO_2025_09,
            index=pd.date_range("2024-03-01", "2025-09-01", freq="MS"),
        )
        pd.testing.assert_series_equal(
            series.loc["2024-03-01":"2025-09-01"], published, check_names=False, check_freq=False,
        )
        # Every month before 2024-03 has fewer than 15 months behind it.
        assert series.loc[:"2024-02-01"].isna().all()
        # Every 15-month window that holds the unpublished 2025-10 is NaN
        # (FRED's own SAHMREALTIME has a blank 2025-10 too).
        assert series.loc["2025-10-01":].isna().all()


class TestSahmSeriesFromUnrate:
    def test_last_value_is_sahm_from_unrate(self):
        from macro_engine import sahm_from_unrate, sahm_series_from_unrate

        rng = np.random.RandomState(3)
        unrate = _monthly(4.0 + rng.normal(0, 0.2, 40).cumsum() * 0.1)
        series = sahm_series_from_unrate(unrate)
        assert len(series) == 40
        assert series.iloc[-1] == sahm_from_unrate(unrate)
        for t in range(14, 40):
            assert series.iloc[t] == sahm_from_unrate(unrate.iloc[: t + 1])

    def test_absent_month_is_a_gap_not_a_stretched_window(self):
        """F8: a DatetimeIndex series with a month simply missing (a cache
        read drops NULL rows) gives exactly what the explicit NaN row gives."""
        from macro_engine import sahm_series_from_unrate

        unrate = _real_unrate()
        dropped = unrate.dropna()  # 2025-10 row removed entirely
        assert len(dropped) == len(unrate) - 1
        pd.testing.assert_series_equal(
            sahm_series_from_unrate(dropped), sahm_series_from_unrate(unrate),
            check_names=False, check_freq=False,
        )
        # Without the grid, positional rows would bridge the gap and give a
        # finite 2026-10 value; with it, the honest answer is NaN.
        assert math.isnan(sahm_series_from_unrate(dropped).iloc[-1])

    def test_grid_index_is_month_start_for_mid_month_dates(self):
        from macro_engine import sahm_series_from_unrate

        idx = pd.date_range("2025-01-15", periods=16, freq="MS") + pd.Timedelta(days=14)
        series = sahm_series_from_unrate(pd.Series([4.0] * 16, index=idx))
        assert list(series.index) == list(pd.date_range("2025-02-01", periods=16, freq="MS"))
        assert series.iloc[-1] == 0.0

    def test_duplicate_month_is_nan_only_for_its_own_windows(self):
        from macro_engine import sahm_series_from_unrate

        unrate = _monthly([4.0] * 30, end="2026-10-01")
        clean = sahm_series_from_unrate(unrate)
        doubled = pd.concat([unrate, pd.Series([4.4], index=[pd.Timestamp("2026-10-01")])])
        series = sahm_series_from_unrate(doubled)
        assert math.isnan(series.iloc[-1])  # the ambiguous month itself
        pd.testing.assert_series_equal(series.iloc[:-1], clean.iloc[:-1], check_freq=False)

    def test_positional_input_keeps_its_index(self):
        from macro_engine import sahm_series_from_unrate

        series = sahm_series_from_unrate(pd.Series([4.0] * 12 + [4.3, 4.6, 4.9]))
        assert list(series.index) == list(range(15))
        assert series.iloc[-1] == 0.6

    def test_empty_and_none(self):
        from macro_engine import sahm_series_from_unrate

        assert sahm_series_from_unrate(pd.Series(dtype=float)).empty
        assert sahm_series_from_unrate(None).empty

    def test_lookahead_free_perturbation_of_the_series(self):
        """Mutate every observation after month t and append more months:
        every row up to t is bit-identical."""
        from macro_engine import sahm_series_from_unrate

        rng = np.random.RandomState(19)
        original = _monthly(np.round(4.0 + rng.normal(0, 0.2, 60).cumsum() * 0.1, 1),
                            end="2026-10-01")
        cut = 40
        perturbed = original.copy()
        perturbed.iloc[cut:] = perturbed.iloc[cut:] * 2.0 + 1.0
        perturbed.iloc[cut + 3] = float("nan")
        extra = pd.Series([9.9, 9.8], index=pd.date_range("2026-11-01", periods=2, freq="MS"))
        perturbed = pd.concat([perturbed, extra])

        a = sahm_series_from_unrate(original)
        b = sahm_series_from_unrate(perturbed)
        pd.testing.assert_series_equal(a.iloc[:cut], b.iloc[:cut], check_freq=False)
        assert np.isfinite(a.iloc[:cut].to_numpy()[14:]).all()  # the check is not vacuous
        assert not a.iloc[cut:].equals(b.iloc[cut:len(a)])


class TestRunMacroKillswitchSahmFallback:
    """D3: run_macro_killswitch(..., sahm_used_fallback=True)."""

    def test_fallback_forces_recession_and_data_unavailable(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}, 0.0,
                                         sahm_used_fallback=True)
        assert df["market_regime"].iloc[0] == "RECESSION"
        assert df["data_unavailable"].iloc[0] == True  # noqa: E712

    def test_fallback_overrides_a_milder_measured_classification(self, engine):
        """Credit spread 5.0 alone classifies NEUTRAL; with the Sahm branch
        unevaluable the conservative answer is RECESSION."""
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 5.0}, 0.0,
                                         sahm_used_fallback=True)
        assert df["market_regime"].iloc[0] == "RECESSION"

    def test_nan_fallback_value_takes_the_placeholder_and_validates(self, engine):
        df = engine.run_macro_killswitch({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}, float("nan"),
                                         sahm_used_fallback=True)
        assert df["sahm_rule_indicator"].iloc[0] == 0.0
        assert df["data_unavailable"].iloc[0] == True  # noqa: E712

    def test_positional_fabricated_keys_and_none(self, engine):
        raw = {"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}
        assert engine.run_macro_killswitch(raw, 0.0, None)["market_regime"].iloc[0] == "RISK ON"
        assert engine.run_macro_killswitch(
            raw, 0.0, frozenset({"T10Y2Y"}))["market_regime"].iloc[0] == "RECESSION"

    @pytest.mark.parametrize("raw,sahm", [
        ({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0}, 0.0),
        ({"T10Y2Y": 1.0, "BAMLH0A0HYM2": 5.0}, 0.1),
        ({"T10Y2Y": -0.5, "BAMLH0A0HYM2": 7.0}, 0.65),
        ({"BAMLH0A0HYM2": 2.0}, 0.0),
    ])
    def test_default_false_is_byte_identical(self, engine, raw, sahm):
        explicit = engine.run_macro_killswitch(raw, sahm, sahm_used_fallback=False)
        default = engine.run_macro_killswitch(raw, sahm)
        pd.testing.assert_frame_equal(explicit.drop(columns=["date"]), default.drop(columns=["date"]))
