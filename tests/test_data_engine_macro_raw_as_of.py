"""``DataEngine.last_macro_raw_as_of`` (2026-11-18): the observation date
behind each value of the current FRED macro snapshot, reported (never guessed)
so the regime explainer can show how old the kill-switch inputs are. FRED
publishes with a lag (UNRATE is monthly), so the read time is not the data's
date. A fabricated placeholder reports None.

Uses a fake ``fredapi.Fred`` so the real ``fetch_macro_raw_detailed`` runs.
"""
from __future__ import annotations

import pandas as pd

import data_engine
from data_engine import DataEngine, _iso_date_or_none
from dto_models import MacroEconomicDTO
from settings import settings


class _FakeFred:
    def __init__(self, series, fail=frozenset()):
        self._series = series
        self._fail = fail

    def get_series(self, series_id, **kwargs):
        if series_id in self._fail:
            raise RuntimeError(f"{series_id} unavailable")
        return self._series[series_id]


def _s(date, value):
    return pd.Series([value], index=pd.DatetimeIndex([pd.Timestamp(date)]))


SERIES = {
    "T10Y2Y": _s("2026-11-16", 0.42),
    "BAMLH0A0HYM2": _s("2026-11-14", 3.1),
    "UNRATE": _s("2026-10-01", 4.2),
    "VIXCLS": pd.Series([17.0, float("nan")],
                        index=pd.DatetimeIndex([pd.Timestamp("2026-11-13"), pd.Timestamp("2026-11-16")])),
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
