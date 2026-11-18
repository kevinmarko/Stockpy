"""``DataEngine.last_macro_raw_as_of`` (2026-11-18): the observation date
behind each value of the current FRED macro snapshot, reported (never guessed)
so the regime explainer can show how old the kill-switch inputs are. FRED
publishes with a lag (UNRATE is monthly), so the read time is not the data's
date. A fabricated placeholder reports None.

Uses a fake ``fredapi.Fred`` so the real ``fetch_macro_raw_detailed`` runs.
"""
from __future__ import annotations

import math
from dataclasses import FrozenInstanceError

import pandas as pd
import pytest

import data_engine
from data_engine import (
    FRED_SNAPSHOT_WINDOW,
    DataEngine,
    MacroRawSnapshot,
    MockDataEngine,
    _iso_date_or_none,
)
from dto_models import MacroEconomicDTO
from macro_engine import macro_killswitch_data_unavailable
from settings import settings

NaN = float("nan")


class _FakeFred:
    """Behaves like ``fredapi.Fred.get_series`` against the real FRED API.

    Each series is stored as its FULL history in ascending date order. Like
    FRED's ``series/observations``, ``sort_order`` defaults to ``asc`` and
    ``limit`` keeps the first N rows of that order, so ``limit=1`` alone
    returns the OLDEST observation. The Series comes back in API order (as
    fredapi builds it), newest-first for ``desc``. Calls are recorded.
    """

    def __init__(self, series, fail=frozenset()):
        self._series = {k: v.sort_index() for k, v in series.items()}
        self._fail = fail
        self.calls = []

    def get_series(self, series_id, observation_start=None, observation_end=None, **kwargs):
        self.calls.append((series_id, dict(kwargs)))
        if series_id in self._fail:
            raise RuntimeError(f"{series_id} unavailable")
        history = self._series[series_id]
        sort_order = kwargs.get("sort_order", "asc")
        if sort_order not in ("asc", "desc"):
            raise ValueError(f"bad sort_order {sort_order!r}")
        rows = history if sort_order == "asc" else history.iloc[::-1]
        limit = kwargs.get("limit")
        if limit is not None:
            rows = rows.iloc[: int(limit)]
        return pd.Series(rows.to_numpy(), index=rows.index)


def _hist(*points):
    """A series from ``(date, value)`` pairs."""
    return pd.Series([v for _, v in points], index=pd.DatetimeIndex([pd.Timestamp(d) for d, _ in points]))


# Full histories, oldest first. The oldest values are the series' first
# observations on FRED (benign-looking and decades old); the newest are the
# readings the kill switch must see.
SERIES = {
    "T10Y2Y": _hist(("1976-06-01", 0.68), ("2026-11-13", 0.40), ("2026-11-16", 0.42)),
    "BAMLH0A0HYM2": _hist(("1996-12-31", 3.13), ("2026-11-13", 3.0), ("2026-11-14", 3.1)),
    "UNRATE": _hist(("1948-01-01", 3.4), ("2026-09-01", 4.1), ("2026-10-01", 4.2)),
    "VIXCLS": _hist(("1990-01-02", 17.24), ("2026-11-13", 17.0), ("2026-11-16", NaN)),
}


def _engine(monkeypatch, fred):
    monkeypatch.setattr(data_engine, "Fred", lambda api_key: fred)
    return DataEngine(fred_api_key="fake-test-key")


def test_reports_each_series_observation_date(monkeypatch):
    de = _engine(monkeypatch, _FakeFred(SERIES))
    raw, fabricated = de.fetch_macro_raw_detailed()
    assert not fabricated
    assert raw["VIXCLS"] == 17.0
    # VIX's last row is NaN and dropped: its date is that of the value used.
    assert de.last_macro_raw_as_of == {
        "T10Y2Y": "2026-11-16", "BAMLH0A0HYM2": "2026-11-14",
        "UNRATE": "2026-10-01", "VIXCLS": "2026-11-13",
    }


def test_fabricated_vix_reports_none(monkeypatch):
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({"VIXCLS"})))
    _, fabricated = de.fetch_macro_raw_detailed()
    assert fabricated == frozenset({"VIXCLS"})
    assert de.last_macro_raw_as_of["VIXCLS"] is None
    assert de.last_macro_raw_as_of["T10Y2Y"] == "2026-11-16"


def test_total_outage_reports_none_for_every_key(monkeypatch):
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({"T10Y2Y"})))
    raw, fabricated = de.fetch_macro_raw_detailed()
    assert fabricated == frozenset(raw)
    assert de.last_macro_raw_as_of == {k: None for k in raw}


def test_fmp_fallback_reports_its_row_dates(monkeypatch):
    import data.fmp_macro as fm

    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", True)
    monkeypatch.setattr(fm, "fetch_treasury_curve",
                        lambda a, b: [{"series_id": "T10Y2Y", "date": "2026-11-17", "value": 0.4}])
    monkeypatch.setattr(fm, "fetch_unemployment_rate", lambda a, b: [])
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({"T10Y2Y"})))
    _, fabricated = de.fetch_macro_raw_detailed()
    assert "T10Y2Y" not in fabricated and "UNRATE" in fabricated
    assert de.last_macro_raw_as_of["T10Y2Y"] == "2026-11-17"
    assert de.last_macro_raw_as_of["UNRATE"] is None


def test_iso_date_or_none_never_guesses():
    assert _iso_date_or_none(None) is None
    assert _iso_date_or_none("not a date") is None
    assert _iso_date_or_none(float("nan")) is None
    assert _iso_date_or_none("2026-11-17T00:00:00") == "2026-11-17"


def test_macro_dto_carries_the_dates_and_defaults_to_none():
    dto = MacroEconomicDTO(0.4, 3.1, 2.0, macro_data_as_of={"T10Y2Y": "2026-11-16", "VIXCLS": None})
    assert dto.macro_data_as_of == {"T10Y2Y": "2026-11-16", "VIXCLS": None}
    assert MacroEconomicDTO(0.4, 3.1, 2.0).macro_data_as_of is None


# ---------------------------------------------------------------------------
# Newest observation, not FRED's default-ascending first one (review #1184).
# ---------------------------------------------------------------------------

def test_fake_fred_reproduces_the_ascending_default():
    """The fake is only a regression guard if a bare ``limit=1`` reproduces
    the bug: the FIRST observation in history."""
    fred = _FakeFred(SERIES)
    first = fred.get_series("T10Y2Y", limit=1)
    assert list(first.index) == [pd.Timestamp("1976-06-01")]
    newest = fred.get_series("T10Y2Y", limit=2, sort_order="desc")
    assert list(newest.index) == [pd.Timestamp("2026-11-16"), pd.Timestamp("2026-11-13")]


def test_requests_the_newest_window_in_descending_order(monkeypatch):
    fred = _FakeFred(SERIES)
    de = _engine(monkeypatch, fred)
    de.fetch_macro_raw_snapshot()
    assert [c[0] for c in fred.calls] == ["T10Y2Y", "BAMLH0A0HYM2", "UNRATE", "VIXCLS"]
    for _, kwargs in fred.calls:
        assert kwargs == {"limit": FRED_SNAPSHOT_WINDOW, "sort_order": "desc"}


def test_uses_the_newest_observation_not_the_oldest(monkeypatch):
    stressed = {
        "T10Y2Y": _hist(("1976-06-01", 0.68), ("2026-11-17", -0.9)),
        "BAMLH0A0HYM2": _hist(("1996-12-31", 3.13), ("2026-11-17", 7.5)),
        "UNRATE": _hist(("1948-01-01", 3.4), ("2026-10-01", 5.9)),
        "VIXCLS": _hist(("1990-01-02", 17.24), ("2026-11-17", 41.0)),
    }
    de = _engine(monkeypatch, _FakeFred(stressed))
    snap = de.fetch_macro_raw_snapshot()
    assert snap.values == {"T10Y2Y": -0.9, "BAMLH0A0HYM2": 7.5, "UNRATE": 5.9, "VIXCLS": 41.0}
    assert snap.fabricated_keys == frozenset()
    assert snap.as_of == {"T10Y2Y": "2026-11-17", "BAMLH0A0HYM2": "2026-11-17",
                          "UNRATE": "2026-10-01", "VIXCLS": "2026-11-17"}
    dto = MacroEconomicDTO(
        yield_curve_10y_2y=snap.values["T10Y2Y"], high_yield_oas=snap.values["BAMLH0A0HYM2"],
        inflation_rate=2.0, vix_value=snap.values["VIXCLS"],
        data_unavailable=macro_killswitch_data_unavailable(snap.values, fabricated_keys=snap.fabricated_keys),
    )
    assert dto.killSwitch is True  # VIX 41 -- invisible while the 1990 value was read


@pytest.mark.parametrize("series_id", ["T10Y2Y", "BAMLH0A0HYM2", "UNRATE", "VIXCLS"])
def test_trailing_missing_marker_falls_back_to_newest_finite_value(monkeypatch, series_id):
    """FRED's "." on the newest date (NaN once parsed) is skipped: the value
    used is the newest finite one, dated by its own observation."""
    series = dict(SERIES)
    series[series_id] = _hist(("2000-01-03", 9.9), ("2026-11-12", 1.25), ("2026-11-13", 1.5), ("2026-11-16", NaN))
    de = _engine(monkeypatch, _FakeFred(series))
    snap = de.fetch_macro_raw_snapshot()
    assert snap.values[series_id] == 1.5
    assert snap.as_of[series_id] == "2026-11-13"
    assert snap.fabricated_keys == frozenset()


@pytest.mark.parametrize("series_id", ["T10Y2Y", "BAMLH0A0HYM2", "UNRATE"])
def test_all_missing_core_series_is_a_failed_fetch_not_a_nan_reading(monkeypatch, series_id):
    """No finite observation in the window: handled exactly like a FRED error
    for that series (the whole snapshot falls through to the placeholder,
    every key reported fabricated), never a NaN that reads as available."""
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    series = dict(SERIES)
    series[series_id] = _hist(*[(f"2026-11-{d:02d}", NaN) for d in range(1, 12)])
    de = _engine(monkeypatch, _FakeFred(series))
    snap = de.fetch_macro_raw_snapshot()
    assert all(math.isfinite(v) for v in snap.values.values())
    assert series_id in snap.fabricated_keys
    assert snap.fabricated_keys == frozenset(snap.values)
    assert snap.as_of == {k: None for k in snap.values}
    assert macro_killswitch_data_unavailable(snap.values, fabricated_keys=snap.fabricated_keys) is True


def test_empty_core_series_is_a_failed_fetch(monkeypatch):
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    series = dict(SERIES)
    series["UNRATE"] = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    de = _engine(monkeypatch, _FakeFred(series))
    snap = de.fetch_macro_raw_snapshot()
    assert snap.fabricated_keys == frozenset(snap.values)


def test_all_missing_vix_is_reported_fabricated(monkeypatch):
    series = dict(SERIES)
    series["VIXCLS"] = _hist(*[(f"2026-11-{d:02d}", NaN) for d in range(1, 12)])
    de = _engine(monkeypatch, _FakeFred(series))
    snap = de.fetch_macro_raw_snapshot()
    assert snap.fabricated_keys == frozenset({"VIXCLS"})
    assert snap.as_of["VIXCLS"] is None
    assert snap.values["T10Y2Y"] == 0.42  # the other series stay real


def test_newest_finite_value_outside_the_window_is_not_reached(monkeypatch):
    """Only the most recent FRED_SNAPSHOT_WINDOW observations are read: a
    finite value older than that is not dug up from deep history."""
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    series = dict(SERIES)
    gap = [(str(pd.Timestamp("2026-10-01") + pd.Timedelta(days=d))[:10], NaN)
           for d in range(FRED_SNAPSHOT_WINDOW)]
    series["T10Y2Y"] = _hist(("2026-09-01", 0.3), *gap)
    de = _engine(monkeypatch, _FakeFred(series))
    snap = de.fetch_macro_raw_snapshot()
    assert "T10Y2Y" in snap.fabricated_keys


# ---------------------------------------------------------------------------
# The kill-switch availability check fails closed on non-finite values.
# ---------------------------------------------------------------------------

_GOOD = {"T10Y2Y": 0.4, "BAMLH0A0HYM2": 3.1, "VIXCLS": 17.0}


@pytest.mark.parametrize("bad", [NaN, float("inf"), float("-inf"), None, "n/a", ".", True])
@pytest.mark.parametrize("key", ["T10Y2Y", "BAMLH0A0HYM2", "VIXCLS"])
def test_killswitch_data_unavailable_for_non_finite_values(key, bad):
    raw = dict(_GOOD)
    raw[key] = bad
    assert macro_killswitch_data_unavailable(raw) is True


def test_killswitch_data_available_for_finite_values():
    assert macro_killswitch_data_unavailable(dict(_GOOD)) is False
    assert macro_killswitch_data_unavailable({"T10Y2Y": 0, "BAMLH0A0HYM2": 0.0, "VIXCLS": 12}) is False


def test_nan_vix_dto_fails_closed():
    raw = dict(_GOOD, VIXCLS=NaN)
    dto = MacroEconomicDTO(0.4, 3.1, 2.0, vix_value=raw["VIXCLS"],
                           data_unavailable=macro_killswitch_data_unavailable(raw))
    assert dto.killSwitch is True


# ---------------------------------------------------------------------------
# One read, one snapshot (review #1184 item 6).
# ---------------------------------------------------------------------------

def test_snapshot_is_frozen_and_delegates_match(monkeypatch):
    de = _engine(monkeypatch, _FakeFred(SERIES))
    snap = de.fetch_macro_raw_snapshot()
    assert isinstance(snap, MacroRawSnapshot)
    with pytest.raises(FrozenInstanceError):
        snap.values = {}  # type: ignore[misc]
    assert de.fetch_macro_raw() == snap.values
    raw, fabricated = de.fetch_macro_raw_detailed()
    assert raw == snap.values and fabricated == snap.fabricated_keys
    # Backward-compatible attributes still describe the latest read.
    assert de.last_macro_raw_fabricated_keys == snap.fabricated_keys
    assert de.last_macro_raw_as_of == snap.as_of


def test_snapshot_keeps_its_own_dates_after_a_later_read(monkeypatch):
    """A later read on the same shared engine rewrites last_macro_raw_*; an
    earlier snapshot still carries its own values, flags and dates."""
    fred = _FakeFred(SERIES)
    de = _engine(monkeypatch, fred)
    first = de.fetch_macro_raw_snapshot()
    fred._fail = frozenset({"VIXCLS"})
    second = de.fetch_macro_raw_snapshot()
    assert first.fabricated_keys == frozenset() and first.as_of["VIXCLS"] == "2026-11-13"
    assert second.fabricated_keys == frozenset({"VIXCLS"}) and second.as_of["VIXCLS"] is None
    assert de.last_macro_raw_fabricated_keys == second.fabricated_keys


def test_mock_data_engine_snapshot():
    mock = MockDataEngine(preset_macro={"T10Y2Y": 0.1, "BAMLH0A0HYM2": 2.0, "UNRATE": 4.0})
    snap = mock.fetch_macro_raw_snapshot()
    assert snap == MacroRawSnapshot(values=mock.fetch_macro_raw(), fabricated_keys=frozenset(), as_of={})


def test_build_macro_dto_reads_the_snapshot_not_the_shared_attributes(monkeypatch):
    """build_macro_dto takes values, fabricated keys and dates from the one
    snapshot it requested, even when the engine's last_macro_raw_* attributes
    hold another read's (the overlapping-call race)."""
    from macro_engine import MacroEngine
    import pipeline.advisory_inputs as ai

    snap = MacroRawSnapshot(
        values={"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.1, "UNRATE": 4.2, "VIXCLS": 17.0},
        fabricated_keys=frozenset(),
        as_of={"T10Y2Y": "2026-11-16", "BAMLH0A0HYM2": "2026-11-14",
               "UNRATE": "2026-10-01", "VIXCLS": "2026-11-13"},
    )

    class _RacedEngine(MockDataEngine):
        def fetch_macro_raw_snapshot(self):
            # Another caller's overlapping fetch lands between our read and
            # any attribute read-back.
            self.last_macro_raw_fabricated_keys = frozenset({"T10Y2Y", "BAMLH0A0HYM2", "UNRATE", "VIXCLS"})
            self.last_macro_raw_as_of = {k: None for k in snap.values}
            return snap

        def fetch_technical_raw(self, tickers):
            return {}

    me = MacroEngine(data_engine=_RacedEngine())
    monkeypatch.setattr(me, "_calculate_sahm_rule_detailed", lambda: (0.1, False))
    monkeypatch.setattr(ai, "get_macro_engine", lambda key: me)
    monkeypatch.setattr(settings, "FRED_API_KEY", "fake-test-key")
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False)

    dto = ai.build_macro_dto(persist=False)
    assert dto.macro_data_as_of == snap.as_of
    assert dto.data_unavailable is False
    assert dto.yield_curve == 0.42
