"""``DataEngine.last_macro_raw_as_of`` (2026-11-18): the observation date
behind each value of the current FRED macro snapshot, reported (never guessed)
so the regime explainer can show how old the kill-switch inputs are. FRED
publishes with a lag (UNRATE is monthly), so the read time is not the data's
date. A fabricated placeholder reports None.

Uses a fake ``fredapi.Fred`` so the real ``fetch_macro_raw_detailed`` runs.
"""
from __future__ import annotations

import logging
import math
import socket
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import data_engine
from data_engine import (
    FRED_MAX_OBSERVATION_AGE_DAYS,
    FRED_SNAPSHOT_WINDOW,
    DataEngine,
    MacroRawSnapshot,
    MockDataEngine,
    _bounded_fred_timeout,
    _iso_date_or_none,
    FredNoCurrentObservation,
    fred_latest_observation,
    fred_observation_is_stale,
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


#: The fixed "now" every test in this file runs at: the series above are dated
#: relative to it, so the staleness bound (FRED_MAX_OBSERVATION_AGE_DAYS)
#: gives the same answer whatever day the suite runs.
PINNED_NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _pin_now(monkeypatch):
    monkeypatch.setattr(data_engine, "_utc_now", lambda: PINNED_NOW)


def _engine(monkeypatch, fred):
    monkeypatch.setattr(data_engine, "Fred", lambda api_key: fred)
    return DataEngine(fred_api_key="fake-test-key")


def test_reports_each_series_observation_date(monkeypatch):
    de = _engine(monkeypatch, _FakeFred(SERIES))
    raw, fabricated = de.fetch_macro_raw_detailed()
    assert not fabricated
    # The LATEST observation of each series, never the first-ever row.
    assert raw == {"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.1, "UNRATE": 4.2, "VIXCLS": 17.0}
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
    # Per-key degrade (review 2 of #1184): only a TOTAL outage, every series
    # failing, fabricates every key (one failing series costs only its key).
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset(SERIES)))
    raw, fabricated = de.fetch_macro_raw_detailed()
    assert raw == dict(DataEngine._MACRO_HARDCODED_FALLBACK)
    assert fabricated == frozenset(raw)
    assert de.last_macro_raw_as_of == {k: None for k in raw}


def test_fmp_fallback_reports_its_row_dates(monkeypatch):
    """FRED fails T10Y2Y only: FMP serves T10Y2Y (dated by its row) and the
    other keys keep their real FRED readings. Per-key degrade: UNRATE is no
    longer thrown away with the failed T10Y2Y, so FMP's UNRATE is not asked."""
    import data.fmp_macro as fm

    unrate_calls = []
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", True)
    monkeypatch.setattr(fm, "fetch_treasury_curve",
                        lambda a, b: [{"series_id": "T10Y2Y", "date": "2026-11-17", "value": 0.4}])
    monkeypatch.setattr(fm, "fetch_unemployment_rate", lambda a, b: unrate_calls.append((a, b)) or [])
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({"T10Y2Y"})))
    raw, fabricated = de.fetch_macro_raw_detailed()
    assert fabricated == frozenset()
    assert raw["T10Y2Y"] == 0.4 and raw["UNRATE"] == 4.2
    assert de.last_macro_raw_as_of["T10Y2Y"] == "2026-11-17"
    assert de.last_macro_raw_as_of["UNRATE"] == "2026-10-01"
    assert unrate_calls == []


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
def test_all_missing_core_series_degrades_only_its_own_key(monkeypatch, series_id):
    """No finite observation in the window: a failed fetch of THAT series
    (placeholder, reported fabricated, as-of None), never a NaN that reads as
    available. The other series keep their real readings (per-key degrade;
    before review 2 of #1184 the whole snapshot was thrown away)."""
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    series = dict(SERIES)
    series[series_id] = _hist(*[(f"2026-11-{d:02d}", NaN) for d in range(1, 12)])
    de = _engine(monkeypatch, _FakeFred(series))
    snap = de.fetch_macro_raw_snapshot()
    assert all(math.isfinite(v) for v in snap.values.values())
    assert snap.fabricated_keys == frozenset({series_id})
    assert snap.values[series_id] == DataEngine._MACRO_HARDCODED_FALLBACK[series_id]
    assert snap.as_of[series_id] is None
    real = {"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.1, "UNRATE": 4.2, "VIXCLS": 17.0}
    for key, value in real.items():
        if key != series_id:
            assert snap.values[key] == value
            assert snap.as_of[key] is not None
    # T10Y2Y / OAS are kill-switch critical: the gate fails closed. UNRATE is
    # not, so its placeholder alone does not force the kill switch.
    expected_unavailable = series_id in ("T10Y2Y", "BAMLH0A0HYM2")
    assert macro_killswitch_data_unavailable(
        snap.values, fabricated_keys=snap.fabricated_keys) is expected_unavailable


def test_empty_core_series_is_a_failed_fetch(monkeypatch):
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    series = dict(SERIES)
    series["UNRATE"] = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    de = _engine(monkeypatch, _FakeFred(series))
    snap = de.fetch_macro_raw_snapshot()
    assert snap.fabricated_keys == frozenset({"UNRATE"})
    assert snap.values["T10Y2Y"] == 0.42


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


# ---------------------------------------------------------------------------
# Staleness bound (review 2 of #1184): a reading older than the series'
# maximum age is no reading, handled exactly like "no finite observation".
# ---------------------------------------------------------------------------

def _days_before_now(days):
    return (PINNED_NOW.date() - timedelta(days=days)).isoformat()


def test_max_ages_cover_normal_publication_lags():
    """Daily series get 10 days (a holiday weekend plus FRED's 1-2 business
    day lag is ~5-6), monthly 100: the newest monthly value is normally up to
    ~68 days old just before a release, plus a one-month release slip."""
    assert FRED_MAX_OBSERVATION_AGE_DAYS == {
        "T10Y2Y": 10, "BAMLH0A0HYM2": 10, "VIXCLS": 10, "UNRATE": 100, "SAHMREALTIME": 100,
    }


@pytest.mark.parametrize("series_id", sorted(FRED_MAX_OBSERVATION_AGE_DAYS))
def test_staleness_boundary_is_inclusive_of_the_max_age(series_id):
    max_age = FRED_MAX_OBSERVATION_AGE_DAYS[series_id]
    assert fred_observation_is_stale(series_id, _days_before_now(max_age)) is False
    assert fred_observation_is_stale(series_id, _days_before_now(max_age + 1)) is True


def test_staleness_fails_closed_on_an_undatable_observation():
    assert fred_observation_is_stale("T10Y2Y", None) is True
    assert fred_observation_is_stale("T10Y2Y", "not a date") is True
    # No bound configured for the series: never stale.
    assert fred_observation_is_stale("DGS10", None) is False


def test_staleness_compares_utc_dates():
    """23:00 New York on 11-27 is already 11-28 in UTC: the age is counted
    from the UTC date, 11 days after 11-17, which is stale for a daily series."""
    from zoneinfo import ZoneInfo

    ny_evening = datetime(2026, 11, 27, 23, 0, tzinfo=ZoneInfo("America/New_York"))
    assert fred_observation_is_stale("T10Y2Y", "2026-11-17", now=ny_evening) is True
    assert fred_observation_is_stale("T10Y2Y", "2026-11-18", now=ny_evening) is False
    # A naive datetime is taken as UTC.
    assert fred_observation_is_stale("T10Y2Y", "2026-11-17", now=datetime(2026, 11, 27, 23, 0)) is False


def test_latest_observation_injectable_now_and_stale_raises():
    """Merge with #1185: the unified ``fred_latest_observation`` keeps #1185's
    raise-on-no-reading contract, so a stale reading RAISES (a ValueError
    subclass) instead of returning ``(None, None)``; its value is never
    returned and its date is only named in the error message."""
    fred = _FakeFred({"VIXCLS": _hist(("2026-11-02", 22.0))})
    assert fred_latest_observation(fred, "VIXCLS", now=date(2026, 11, 12)) == (22.0, "2026-11-02")
    # 11 days later than the observation: stale.
    with pytest.raises(FredNoCurrentObservation, match="maximum age"):
        fred_latest_observation(fred, "VIXCLS", now=date(2026, 11, 13))
    assert issubclass(FredNoCurrentObservation, ValueError)
    # An explicit max_age_days overrides the per-series bound.
    assert fred_latest_observation(
        fred, "VIXCLS", now=date(2026, 11, 13), max_age_days=11,
    ) == (22.0, "2026-11-02")


def test_undated_observation_is_no_reading():
    fred = _FakeFred({"SAHMREALTIME": pd.Series([0.1, 0.2, 0.35])})
    with pytest.raises(FredNoCurrentObservation, match="undated"):
        fred_latest_observation(fred, "SAHMREALTIME")


@pytest.mark.parametrize("series_id", ["T10Y2Y", "BAMLH0A0HYM2", "UNRATE", "VIXCLS"])
def test_stale_series_degrades_to_its_placeholder(monkeypatch, series_id, caplog):
    """A paused series keeps serving its last value: past the max age it is
    reported fabricated with as-of None (the stale date is never reported as a
    used value), and the other series stay real."""
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    series = dict(SERIES)
    old = _days_before_now(FRED_MAX_OBSERVATION_AGE_DAYS[series_id] + 1)
    series[series_id] = _hist(("2000-01-03", 9.9), (old, 1.5))
    de = _engine(monkeypatch, _FakeFred(series))
    with caplog.at_level(logging.WARNING, logger="Data_Engine"):
        snap = de.fetch_macro_raw_snapshot()
    assert snap.fabricated_keys == frozenset({series_id})
    assert snap.values[series_id] == DataEngine._MACRO_HARDCODED_FALLBACK[series_id]
    assert snap.as_of[series_id] is None
    assert old not in snap.as_of.values()
    assert any(series_id in r.getMessage() and "fabricated" in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING)


def test_stale_vix_fails_the_kill_switch_closed(monkeypatch):
    series = dict(SERIES)
    series["VIXCLS"] = _hist(("2026-10-01", 12.0))  # a calm but 48-day-old reading
    de = _engine(monkeypatch, _FakeFred(series))
    snap = de.fetch_macro_raw_snapshot()
    assert snap.fabricated_keys == frozenset({"VIXCLS"})
    unavailable = macro_killswitch_data_unavailable(snap.values, fabricated_keys=snap.fabricated_keys)
    dto = MacroEconomicDTO(snap.values["T10Y2Y"], snap.values["BAMLH0A0HYM2"], 2.0,
                           vix_value=snap.values["VIXCLS"], data_unavailable=unavailable)
    assert unavailable is True and dto.killSwitch is True


# ---------------------------------------------------------------------------
# Per-key degrade (review 2 of #1184).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("series_id", ["T10Y2Y", "BAMLH0A0HYM2", "VIXCLS"])
def test_one_critical_series_erroring_keeps_the_others_and_fails_closed(monkeypatch, series_id):
    """A genuine error on ONE kill-switch-critical series degrades only that
    key; the kill switch still fails closed because the key is fabricated."""
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({series_id})))
    snap = de.fetch_macro_raw_snapshot()
    assert snap.fabricated_keys == frozenset({series_id})
    assert snap.values["UNRATE"] == 4.2 and snap.as_of["UNRATE"] == "2026-10-01"
    unavailable = macro_killswitch_data_unavailable(snap.values, fabricated_keys=snap.fabricated_keys)
    assert unavailable is True
    dto = MacroEconomicDTO(snap.values["T10Y2Y"], snap.values["BAMLH0A0HYM2"], 2.0,
                           vix_value=snap.values["VIXCLS"], data_unavailable=unavailable)
    assert dto.killSwitch is True


def test_unrate_erroring_alone_keeps_the_kill_switch_inputs_real(monkeypatch):
    """UNRATE is not kill-switch critical: its loss no longer discards the
    real T10Y2Y / OAS / VIX readings."""
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({"UNRATE"})))
    snap = de.fetch_macro_raw_snapshot()
    assert snap.fabricated_keys == frozenset({"UNRATE"})
    assert snap.values == {"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.1, "UNRATE": 3.8, "VIXCLS": 17.0}
    assert macro_killswitch_data_unavailable(snap.values, fabricated_keys=snap.fabricated_keys) is False


def test_flag_off_per_key_failure_makes_no_fmp_request(monkeypatch):
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({"T10Y2Y", "UNRATE"})))
    with patch("data.fmp_client.requests.get") as get:
        snap = de.fetch_macro_raw_snapshot()
    get.assert_not_called()
    assert snap.fabricated_keys == frozenset({"T10Y2Y", "UNRATE"})


def test_flag_on_fmp_is_asked_only_for_the_keys_fred_missed(monkeypatch):
    import data.fmp_macro as fm

    calls = []
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", True)
    monkeypatch.setattr(fm, "fetch_treasury_curve", lambda a, b: calls.append("curve") or [])
    monkeypatch.setattr(fm, "fetch_unemployment_rate", lambda a, b: calls.append("unrate") or [
        {"series_id": "UNRATE", "date": "2026-10-01", "value": 4.3}])
    series = dict(SERIES)
    series["UNRATE"] = _hist(("2026-07-01", 4.0))  # stale (140 days > 100)
    de = _engine(monkeypatch, _FakeFred(series, fail=frozenset({"BAMLH0A0HYM2"})))
    snap = de.fetch_macro_raw_snapshot()
    assert calls == ["unrate"]  # T10Y2Y came from FRED; OAS has no FMP source
    assert snap.values["UNRATE"] == 4.3 and snap.as_of["UNRATE"] == "2026-10-01"
    assert snap.fabricated_keys == frozenset({"BAMLH0A0HYM2"})


def test_flag_on_no_fmp_call_when_only_vix_or_oas_missing(monkeypatch):
    import data.fmp_macro as fm

    calls = []
    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", True)
    monkeypatch.setattr(fm, "fetch_treasury_curve", lambda a, b: calls.append("curve") or [])
    monkeypatch.setattr(fm, "fetch_unemployment_rate", lambda a, b: calls.append("unrate") or [])
    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({"VIXCLS", "BAMLH0A0HYM2"})))
    snap = de.fetch_macro_raw_snapshot()
    assert calls == []
    assert snap.fabricated_keys == frozenset({"VIXCLS", "BAMLH0A0HYM2"})


def test_fred_read_is_bounded_and_nested_bounds_restore(monkeypatch):
    """The timeout bound lives inside fred_latest_observation (via fred_series), so every
    caller is covered; nested inside a caller's own bound, each level restores
    the default it found."""
    monkeypatch.setattr(settings, "FRED_REQUEST_TIMEOUT_SECONDS", 7.0)
    seen = []

    class _Recording(_FakeFred):
        def get_series(self, *a, **k):
            seen.append(socket.getdefaulttimeout())
            return super().get_series(*a, **k)

    original = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(None)
        fred_latest_observation(_Recording(SERIES), "T10Y2Y")
        assert seen == [7.0] and socket.getdefaulttimeout() is None
        with _bounded_fred_timeout(3.0):
            fred_latest_observation(_Recording(SERIES), "T10Y2Y")
            assert socket.getdefaulttimeout() == 3.0
        assert seen == [7.0, 7.0] and socket.getdefaulttimeout() is None
    finally:
        socket.setdefaulttimeout(original)


# ---------------------------------------------------------------------------
# pipeline/advisory_inputs.py::_read_macro_snapshot: duck typing, one read.
# ---------------------------------------------------------------------------

class _CountingEngine:
    def __init__(self, snapshot):
        self._snapshot = snapshot
        self.snapshot_calls = 0
        self.raw_calls = 0

    def fetch_macro_raw_snapshot(self):
        self.snapshot_calls += 1
        return self._snapshot

    def fetch_macro_raw(self):
        self.raw_calls += 1
        return {"T10Y2Y": 0.1, "BAMLH0A0HYM2": 2.0, "UNRATE": 4.0, "VIXCLS": 12.0}


def test_read_snapshot_accepts_a_duck_typed_snapshot_without_a_second_read():
    """A snapshot from another class (e.g. built before an
    importlib.reload(data_engine)) is read by its attributes."""
    from pipeline.advisory_inputs import _read_macro_snapshot

    duck = SimpleNamespace(values={"T10Y2Y": 0.42, "VIXCLS": 17.0},
                           fabricated_keys=frozenset({"VIXCLS"}), as_of={"T10Y2Y": "2026-11-16"})
    de = _CountingEngine(duck)
    raw, fabricated, as_of = _read_macro_snapshot(de)
    assert raw == {"T10Y2Y": 0.42, "VIXCLS": 17.0}
    assert fabricated == frozenset({"VIXCLS"}) and as_of == {"T10Y2Y": "2026-11-16"}
    assert (de.snapshot_calls, de.raw_calls) == (1, 0)


@pytest.mark.parametrize("bad", [None, MagicMock(), SimpleNamespace(values=["T10Y2Y"])])
def test_read_snapshot_fails_closed_on_a_malformed_snapshot(bad):
    from pipeline.advisory_inputs import _read_macro_snapshot

    de = _CountingEngine(bad)
    raw, fabricated, as_of = _read_macro_snapshot(de)
    assert raw == {} and as_of is None
    assert fabricated >= {"T10Y2Y", "BAMLH0A0HYM2", "UNRATE", "VIXCLS"}
    assert macro_killswitch_data_unavailable(raw, fabricated_keys=fabricated) is True
    assert (de.snapshot_calls, de.raw_calls) == (1, 0)  # never a second network read


@pytest.mark.parametrize("bad_keys", [MagicMock(), "VIXCLS", None, [1, 2]])
def test_read_snapshot_malformed_fabricated_keys_marks_everything_fabricated(bad_keys):
    from pipeline.advisory_inputs import _read_macro_snapshot

    values = {"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.1, "UNRATE": 4.2, "VIXCLS": 17.0}
    de = _CountingEngine(SimpleNamespace(values=values, fabricated_keys=bad_keys, as_of=MagicMock()))
    raw, fabricated, as_of = _read_macro_snapshot(de)
    assert raw == values and fabricated >= frozenset(values) and as_of is None
    assert (de.snapshot_calls, de.raw_calls) == (1, 0)


def test_read_snapshot_magicmock_engine_uses_the_old_single_read_path():
    """A MagicMock auto-creates fetch_macro_raw_snapshot; it is not a method
    the double defines, so the old fetch_macro_raw() path runs, once."""
    from pipeline.advisory_inputs import _read_macro_snapshot

    de = MagicMock()
    de.fetch_macro_raw.return_value = {"T10Y2Y": 0.5}
    de.last_macro_raw_fabricated_keys = frozenset({"VIXCLS"})
    raw, fabricated, as_of = _read_macro_snapshot(de)
    assert raw == {"T10Y2Y": 0.5} and fabricated == frozenset({"VIXCLS"}) and as_of is None
    de.fetch_macro_raw.assert_called_once_with()
    de.fetch_macro_raw_snapshot.assert_not_called()


def test_read_snapshot_hand_written_raw_only_double_uses_the_old_path():
    from pipeline.advisory_inputs import _read_macro_snapshot

    class _RawOnly:
        last_macro_raw_fabricated_keys = frozenset()
        last_macro_raw_as_of = {"T10Y2Y": "2026-11-16"}

        def fetch_macro_raw(self):
            return {"T10Y2Y": 0.3}

    assert _read_macro_snapshot(_RawOnly()) == ({"T10Y2Y": 0.3}, frozenset(), {"T10Y2Y": "2026-11-16"})


def test_read_snapshot_real_engine_snapshot_round_trips(monkeypatch):
    from pipeline.advisory_inputs import _read_macro_snapshot

    de = _engine(monkeypatch, _FakeFred(SERIES, fail=frozenset({"VIXCLS"})))
    raw, fabricated, as_of = _read_macro_snapshot(de)
    assert fabricated == frozenset({"VIXCLS"}) and as_of["VIXCLS"] is None
    assert raw["T10Y2Y"] == 0.42
