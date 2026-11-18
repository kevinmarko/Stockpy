"""FRED snapshot reads the LATEST observation (data-pipeline review 2026-11-18).

FRED's ``series/observations`` endpoint defaults to ``sort_order=asc`` with
``limit`` capping the response from the oldest end, and fredapi 0.5.2's
``get_series`` forwards extra kwargs into that request and builds its
``pd.Series`` in response order. So the old ``get_series(id, limit=1)`` read
each series' FIRST-EVER observation (T10Y2Y 1976, UNRATE 1948, VIX 1990,
SAHMREALTIME 1959) -- the kill switch and regime ran on those constants.

Pins, with an order-faithful fake FRED:
- ``DataEngine.fetch_macro_raw_detailed`` returns each key's newest finite
  value and its own observation date, asking FRED for ``sort_order='desc'``;
- a NaN latest observation (FRED's ``'.'``) is skipped, and an all-NaN
  window takes that key's existing failure path, never a NaN reading;
- ``MacroEngine`` Sahm reads the newest SAHMREALTIME, falls back to UNRATE
  when it fails, and both FRED calls run under ``FRED_REQUEST_TIMEOUT_SECONDS``;
- a NaN macro value fails the kill-switch availability check closed.
"""
from __future__ import annotations

import socket
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import data_engine
from data_engine import DataEngine, fred_latest_observation, fred_series
from dto_models import MacroEconomicDTO
from macro_engine import (
    REGIME_CRITICAL_MACRO_KEYS,
    MacroEngine,
    macro_killswitch_data_unavailable,
)
from settings import settings

NAN = float("nan")
_TIMEOUT = 7.25  # a distinctive value, so a match can't be a coincidence


class _OrderFaithfulFred:
    """fredapi.Fred stand-in with FRED's documented ordering: rows ascending
    by date unless ``sort_order='desc'``, ``limit`` applied AFTER ordering.
    Records each call's kwargs and the socket default timeout in force while
    the call ran."""

    def __init__(self, series_map, raise_on=frozenset()):
        self._series_map = series_map
        self._raise_on = raise_on
        self.calls = []  # (series_id, kwargs, socket default timeout)

    def get_series(self, series_id, observation_start=None, observation_end=None, **kwargs):
        self.calls.append((series_id, dict(kwargs), socket.getdefaulttimeout()))
        if series_id in self._raise_on:
            raise RuntimeError(f"FRED unavailable for {series_id}")
        if series_id not in self._series_map:
            raise ValueError(f"No data exists for series id: {series_id}")
        series = self._series_map[series_id].sort_index()
        if kwargs.get("sort_order", "asc") == "desc":
            series = series.iloc[::-1]
        if kwargs.get("limit") is not None:
            series = series.iloc[: int(kwargs["limit"])]
        return series

    def calls_for(self, series_id):
        return [c for c in self.calls if c[0] == series_id]


class _FakeEngineWithFred:
    def __init__(self, fred):
        self.fred = fred


def _s(rows):
    return pd.Series(
        [v for _, v in rows], index=pd.DatetimeIndex([pd.Timestamp(d) for d, _ in rows])
    )


def _daily(first_date, first_value, latest_rows):
    """A series that starts decades back (first_date/first_value) and ends
    with *latest_rows* -- oldest value != latest value by construction."""
    return _s([(first_date, first_value)] + list(latest_rows))


def _snapshot_series():
    return {
        "T10Y2Y": _daily("1976-06-01", 0.68, [("2026-11-13", 0.40), ("2026-11-16", 0.42)]),
        "BAMLH0A0HYM2": _daily("1996-12-31", 3.13, [("2026-11-13", 2.95), ("2026-11-14", 3.05)]),
        "UNRATE": _daily("1948-01-01", 3.4, [("2026-09-01", 4.2), ("2026-10-01", 4.1)]),
        "VIXCLS": _daily("1990-01-02", 17.24, [("2026-11-13", 21.5), ("2026-11-16", 19.75)]),
    }


_LATEST = {"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.05, "UNRATE": 4.1, "VIXCLS": 19.75}
_LATEST_AS_OF = {
    "T10Y2Y": "2026-11-16", "BAMLH0A0HYM2": "2026-11-14",
    "UNRATE": "2026-10-01", "VIXCLS": "2026-11-16",
}


#: Pinned "now" for the staleness bound folded into fred_latest_observation
#: by the merge with #1186 (data_engine.FRED_MAX_OBSERVATION_AGE_DAYS: 10
#: days daily, 100 monthly). The fixtures are dated 2026-11-13..16 / 10-01,
#: so without a pin they would turn stale (and raise) within days of being
#: written. Pinning keeps the production bound intact.
PINNED_NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _pin_now(monkeypatch):
    monkeypatch.setattr(data_engine, "_utc_now", lambda: PINNED_NOW)


@pytest.fixture
def bounded(monkeypatch):
    monkeypatch.setattr(settings, "FRED_REQUEST_TIMEOUT_SECONDS", _TIMEOUT)
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)


def _engine(monkeypatch, fred):
    monkeypatch.setattr(data_engine, "Fred", lambda api_key: fred)
    return DataEngine(fred_api_key="fake-test-key")


# ---------------------------------------------------------------------------
# DataEngine.fetch_macro_raw_detailed
# ---------------------------------------------------------------------------
class TestSnapshotReadsLatestObservation:
    def test_fake_models_the_bug_the_old_call_shape_reads_the_oldest_row(self):
        """Guard on the fake itself: under FRED's default ordering the old
        ``limit=1`` call returns the series' first-ever row."""
        fred = _OrderFaithfulFred(_snapshot_series())
        assert fred.get_series("T10Y2Y", limit=1).iloc[-1] == 0.68
        assert fred.get_series("UNRATE", limit=1).index[-1] == pd.Timestamp("1948-01-01")
        # And with sort_order='desc' the newest row comes FIRST, so .iloc[-1]
        # of an unsorted desc window is its OLDEST row.
        desc = fred.get_series("VIXCLS", sort_order="desc", limit=2)
        assert desc.iloc[0] == 19.75 and desc.iloc[-1] == 21.5

    def test_returns_latest_value_and_its_date_for_every_key(self, monkeypatch, bounded):
        fred = _OrderFaithfulFred(_snapshot_series())
        de = _engine(monkeypatch, fred)

        raw, fabricated = de.fetch_macro_raw_detailed()

        assert raw == _LATEST
        assert fabricated == frozenset()
        assert de.last_macro_raw_as_of == _LATEST_AS_OF
        # Never the 1948-1996 first rows.
        assert raw["T10Y2Y"] != 0.68 and raw["UNRATE"] != 3.4 and raw["VIXCLS"] != 17.24

    def test_asks_fred_for_the_newest_rows_first(self, monkeypatch, bounded):
        fred = _OrderFaithfulFred(_snapshot_series())
        _engine(monkeypatch, fred).fetch_macro_raw_detailed()

        for key in _LATEST:
            calls = fred.calls_for(key)
            assert len(calls) == 1, key
            _, kwargs, _ = calls[0]
            assert kwargs.get("sort_order") == "desc", key
            assert int(kwargs["limit"]) >= 2, key  # a window, so a holiday NaN can be skipped

    def test_every_snapshot_call_is_bounded_by_the_fred_timeout(self, monkeypatch, bounded):
        before = socket.getdefaulttimeout()
        fred = _OrderFaithfulFred(_snapshot_series())
        _engine(monkeypatch, fred).fetch_macro_raw_detailed()

        assert [c[2] for c in fred.calls] == [_TIMEOUT] * 4
        assert socket.getdefaulttimeout() == before  # restored afterwards

    def test_nan_latest_observation_is_skipped(self, monkeypatch, bounded):
        series = _snapshot_series()
        series["T10Y2Y"] = _daily("1976-06-01", 0.68, [("2026-11-13", 0.40), ("2026-11-16", NAN)])
        de = _engine(monkeypatch, _OrderFaithfulFred(series))

        raw, fabricated = de.fetch_macro_raw_detailed()

        assert raw["T10Y2Y"] == 0.40
        assert de.last_macro_raw_as_of["T10Y2Y"] == "2026-11-13"
        assert fabricated == frozenset()

    def test_all_nan_vix_window_is_fabricated_never_a_nan_reading(self, monkeypatch, bounded):
        """Twelve trailing NaN rows: the latest-n window holds no finite VIX.
        The older finite rows beyond the window are NOT reached for (that
        would be a stale reading presented as current); the existing VIX-only
        fabricated sub-fallback applies and is reported as such."""
        series = _snapshot_series()
        nan_days = pd.bdate_range(end="2026-11-16", periods=12)
        series["VIXCLS"] = pd.concat([
            _s([("1990-01-02", 17.24), ("2026-10-01", 18.0)]),
            pd.Series([NAN] * 12, index=nan_days),
        ])
        de = _engine(monkeypatch, _OrderFaithfulFred(series))

        raw, fabricated = de.fetch_macro_raw_detailed()

        assert raw["VIXCLS"] == 15.0
        assert fabricated == frozenset({"VIXCLS"})
        assert de.last_macro_raw_as_of["VIXCLS"] is None
        assert all(np.isfinite(v) for v in raw.values())
        assert raw["T10Y2Y"] == 0.42  # the other keys stay real

    def test_all_nan_t10y2y_window_degrades_only_its_own_key(self, monkeypatch, bounded):
        """Merge with #1186: per-key degrade. #1185 failed the WHOLE snapshot
        over to the hardcoded fallback here; now only T10Y2Y takes its
        flagged placeholder (as-of None) and the other keys keep their real,
        dated readings. The kill switch still fails closed, because T10Y2Y is
        reported fabricated."""
        series = _snapshot_series()
        nan_days = pd.bdate_range(end="2026-11-16", periods=12)
        series["T10Y2Y"] = pd.concat([
            _s([("1976-06-01", 0.68)]), pd.Series([NAN] * 12, index=nan_days),
        ])
        de = _engine(monkeypatch, _OrderFaithfulFred(series))

        raw, fabricated = de.fetch_macro_raw_detailed()

        assert fabricated == frozenset({"T10Y2Y"})
        assert raw == {**_LATEST, "T10Y2Y": DataEngine._MACRO_HARDCODED_FALLBACK["T10Y2Y"]}
        assert all(np.isfinite(v) for v in raw.values())
        assert de.last_macro_raw_as_of == {**_LATEST_AS_OF, "T10Y2Y": None}
        assert macro_killswitch_data_unavailable(raw, fabricated_keys=fabricated) is True


# ---------------------------------------------------------------------------
# The helpers themselves
# ---------------------------------------------------------------------------
class TestHelpers:
    def test_latest_observation_value_and_date(self, bounded):
        fred = _OrderFaithfulFred(_snapshot_series())
        assert fred_latest_observation(fred, "UNRATE") == (4.1, "2026-10-01")

    def test_latest_observation_raises_on_an_all_nan_window(self, bounded):
        fred = _OrderFaithfulFred({"X": _s([("2000-01-03", 1.0), ("2026-11-13", NAN), ("2026-11-16", NAN)])})
        with pytest.raises(ValueError):
            fred_latest_observation(fred, "X", n=2)
        # A wider window reaches the older finite row, with that row's date.
        assert fred_latest_observation(fred, "X", n=3) == (1.0, "2000-01-03")

    def test_latest_observation_raises_on_an_empty_response(self, bounded):
        fred = _OrderFaithfulFred({"X": pd.Series(dtype=float)})
        with pytest.raises(ValueError):
            fred_latest_observation(fred, "X")

    def test_fred_series_is_ascending_bounded_and_keeps_gaps(self, bounded):
        before = socket.getdefaulttimeout()
        unrate = _s([("2025-09-01", 4.4), ("2025-10-01", NAN), ("2025-11-01", 4.5)])
        fred = _OrderFaithfulFred({"UNRATE": unrate.iloc[::-1]})
        out = fred_series(fred, "UNRATE")
        assert list(out.index) == sorted(out.index)
        assert out.isna().sum() == 1  # the caller decides how a gap is handled
        assert fred.calls[0][2] == _TIMEOUT
        assert socket.getdefaulttimeout() == before


# ---------------------------------------------------------------------------
# MacroEngine Sahm rule
# ---------------------------------------------------------------------------
def _monthly(first_date, first_value, values, end="2026-10-01"):
    recent = pd.Series(values, index=pd.date_range(end=end, periods=len(values), freq="MS"))
    return pd.concat([_s([(first_date, first_value)]), recent])


class TestSahmReadsLatestAndIsBounded:
    def test_returns_the_latest_sahmrealtime_value(self, bounded):
        # SAHMREALTIME starts 1959-12 at 0.77; real recent readings go negative.
        fred = _OrderFaithfulFred({"SAHMREALTIME": _monthly("1959-12-01", 0.77, [0.07, -0.03, -0.07, 0.0, 0.12])})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))

        assert me._calculate_sahm_rule_detailed() == (0.12, False)
        _, kwargs, _ = fred.calls_for("SAHMREALTIME")[0]
        assert kwargs.get("sort_order") == "desc"
        assert fred.calls_for("UNRATE") == []  # SAHMREALTIME succeeded

    def test_negative_latest_sahm_is_returned_and_accepted_by_the_killswitch(self, bounded):
        fred = _OrderFaithfulFred({"SAHMREALTIME": _monthly("1959-12-01", 0.77, [0.07, -0.03, -0.07])})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))

        value, used_fallback = me._calculate_sahm_rule_detailed()
        assert (value, used_fallback) == (-0.07, False)
        df = me.run_macro_killswitch({"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0}, value)
        assert df["market_regime"].iloc[0] == "RISK ON"

    def test_nan_latest_sahm_is_skipped(self, bounded):
        fred = _OrderFaithfulFred({"SAHMREALTIME": _monthly("1959-12-01", 0.77, [0.2, 0.25, NAN])})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me._calculate_sahm_rule_detailed() == (0.25, False)

    def test_falls_back_to_unrate_when_sahmrealtime_fails(self, bounded):
        unrate = _monthly("1948-01-01", 3.4, [4.0] * 12 + [4.5, 5.0, 5.5])
        fred = _OrderFaithfulFred({"UNRATE": unrate}, raise_on=frozenset({"SAHMREALTIME"}))
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))

        value, used_fallback = me._calculate_sahm_rule_detailed()

        # 3mo-MA now (5.0) minus min 3mo-MA over the 12-month window (4.0).
        assert value == pytest.approx(1.0)
        assert used_fallback is False

    def test_falls_back_to_unrate_when_the_sahmrealtime_window_is_all_nan(self, bounded):
        fred = _OrderFaithfulFred({
            "SAHMREALTIME": _monthly("1959-12-01", 0.77, [NAN] * 12),
            "UNRATE": _monthly("1948-01-01", 3.4, [4.0] * 12 + [4.5, 5.0, 5.5]),
        })
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))

        value, used_fallback = me._calculate_sahm_rule_detailed()

        assert value == pytest.approx(1.0) and used_fallback is False
        assert len(fred.calls_for("UNRATE")) == 1

    def test_unrate_gap_in_the_window_fails_closed_never_a_nan_reading(self, bounded):
        """FRED's UNRATE has no 2025-10 observation ('.'): the windowed
        indicator is NaN, which is reported as the fallback (fail closed)."""
        values = [4.3, 4.3, 4.4, NAN, 4.5, 4.4, 4.3, 4.4, 4.3, 4.3, 4.3, 4.2, 4.1, 4.1, 4.2, 4.1]
        fred = _OrderFaithfulFred(
            {"UNRATE": _monthly("1948-01-01", 3.4, values)}, raise_on=frozenset({"SAHMREALTIME"}),
        )
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        assert me._calculate_sahm_rule_detailed(fallback_val=0.0) == (0.0, True)

    def test_both_sahm_fred_calls_run_under_the_fred_timeout(self, bounded):
        before = socket.getdefaulttimeout()
        fred = _OrderFaithfulFred(
            {"UNRATE": _monthly("1948-01-01", 3.4, [4.0] * 15)}, raise_on=frozenset({"SAHMREALTIME"}),
        )
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        me._calculate_sahm_rule_detailed()

        assert [c[0] for c in fred.calls] == ["SAHMREALTIME", "UNRATE"]
        assert [c[2] for c in fred.calls] == [_TIMEOUT, _TIMEOUT]
        assert socket.getdefaulttimeout() == before


# ---------------------------------------------------------------------------
# NaN fails the kill-switch availability check closed
# ---------------------------------------------------------------------------
_HEALTHY = {"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0, "VIXCLS": 15.0}


class TestNanFailsClosed:
    def test_healthy_baseline_is_available(self):
        assert macro_killswitch_data_unavailable(_HEALTHY) is False

    @pytest.mark.parametrize("key", ["T10Y2Y", "BAMLH0A0HYM2", "VIXCLS"])
    @pytest.mark.parametrize("bad", [NAN, np.nan, float("inf"), -float("inf"), pd.NA, "n/a", "."])
    def test_non_finite_or_non_numeric_value_is_unavailable(self, key, bad):
        assert macro_killswitch_data_unavailable({**_HEALTHY, key: bad}) is True

    def test_nan_t10y2y_example_from_the_review(self):
        assert macro_killswitch_data_unavailable(
            {"T10Y2Y": float("nan"), "BAMLH0A0HYM2": 3.0, "VIXCLS": 16.0}
        ) is True

    def test_numeric_string_still_counts_as_a_reading(self):
        assert macro_killswitch_data_unavailable({**_HEALTHY, "VIXCLS": "15.0"}) is False

    @pytest.mark.parametrize("key", list(REGIME_CRITICAL_MACRO_KEYS))
    def test_run_macro_killswitch_nan_is_not_risk_on_and_does_not_raise(self, key):
        me = MacroEngine(data_engine=None)
        # Without the NaN, these inputs classify RISK ON.
        assert me.run_macro_killswitch(dict(_HEALTHY), 0.0)["market_regime"].iloc[0] == "RISK ON"

        df = me.run_macro_killswitch({**_HEALTHY, key: NAN}, 0.0)

        assert df["market_regime"].iloc[0] != "RISK ON"
        assert df["market_regime"].iloc[0] == "RECESSION"
        assert bool(df["data_unavailable"].iloc[0]) is True

    @pytest.mark.parametrize("key", ["T10Y2Y", "BAMLH0A0HYM2", "VIXCLS"])
    def test_macro_dto_accepts_nan_and_fails_closed(self, key):
        raw = {**_HEALTHY, key: NAN}
        dto = MacroEconomicDTO(
            yield_curve_10y_2y=raw["T10Y2Y"],
            high_yield_oas=raw["BAMLH0A0HYM2"],
            inflation_rate=2.0,
            vix_value=raw["VIXCLS"],
            sahm_rule_indicator=0.0,
            data_unavailable=macro_killswitch_data_unavailable(raw),
        )
        assert dto.data_unavailable is True
        assert dto.killSwitch is True
        assert dto.market_regime == "RECESSION"

    def test_macro_step_with_a_nan_reading_fails_closed_without_crashing(self):
        """The live construction site (pipeline/production_steps.py::MacroStep):
        a NaN T10Y2Y must neither raise (MacroDataSchema is non-nullable) nor
        read as RISK ON."""
        from main_orchestrator import EngineContext
        from pipeline.context import RunContext
        from pipeline.production_steps import MacroStep

        fred = _OrderFaithfulFred({"SAHMREALTIME": _monthly("1959-12-01", 0.77, [0.1, 0.12])})
        me = MacroEngine(data_engine=_FakeEngineWithFred(fred))
        ctx = RunContext(
            force_account=False,
            started_at=datetime.now(timezone.utc),
            watchlist_file="watchlist.txt",
            fetch_account_snapshot_fn=lambda *a, **k: None,
            build_universe_fn=lambda *a, **k: [],
            build_macro_dto_fn=lambda: None,
            get_provider_fn=lambda: None,
            fetch_bars_fn=lambda *a, **k: {},
            build_context_extras_fn=lambda *a, **k: {},
            advisory_evaluate_fn=lambda *a, **k: None,
            symbols=[],
            market=None,
            tech_raw={},
            macro_raw={**_HEALTHY, "T10Y2Y": NAN},
            engine_context=EngineContext(macro_engine=me),
        )

        MacroStep().run(ctx)

        assert ctx.macro_dto.data_unavailable is True
        assert ctx.macro_dto.killSwitch is True
        assert ctx.macro_dto.market_regime == "RECESSION"
