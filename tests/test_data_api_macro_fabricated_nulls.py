"""
tests/test_data_api_macro_fabricated_nulls.py
=============================================
``GET /data/macro`` must not serve hardcoded placeholders as real readings
(CONSTRAINT #4).

On a FRED outage ``DataEngine.fetch_macro_raw()`` substitutes
``{T10Y2Y: 0.5, BAMLH0A0HYM2: 3.5, UNRATE: 3.8, VIXCLS: 15.0}``;
``fetch_macro_raw_detailed()`` additionally reports which keys are such
placeholders. The endpoint used to drop that second value, so the webapp Data
Explorer rendered the placeholders as live macro numbers. Every fabricated key
is now returned as JSON ``null``; the response stays a flat dict.

Offline: ``api.data_api.DataEngine`` is replaced by a fake (the module imports it
by name), mirroring ``tests/test_data_api.py::test_macro_raw``.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from api import data_api
from settings import settings

# Explicit loopback client, as in tests/test_data_api.py (TestClient's default
# "testclient" host would trip the non-loopback fail-closed read-auth branch).
client = TestClient(data_api.app, client=("127.0.0.1", 54123))

_FALLBACK = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.5, "UNRATE": 3.8, "VIXCLS": 15.0}


def _get_macro():
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        return client.get("/data/macro")


def _install(monkeypatch, engine) -> None:
    monkeypatch.setattr(data_api, "DataEngine", lambda key: engine)


def test_fabricated_keys_are_returned_as_null(monkeypatch):
    engine = SimpleNamespace(
        fetch_macro_raw_detailed=lambda: (dict(_FALLBACK), frozenset({"T10Y2Y", "VIXCLS"})),
        # A plain fetch_macro_raw is present too and must NOT be the one used.
        fetch_macro_raw=lambda: dict(_FALLBACK),
    )
    _install(monkeypatch, engine)
    resp = _get_macro()
    assert resp.status_code == 200
    assert resp.json() == {
        "T10Y2Y": None,
        "BAMLH0A0HYM2": 3.5,
        "UNRATE": 3.8,
        "VIXCLS": None,
    }


def test_total_outage_nulls_every_placeholder(monkeypatch):
    engine = SimpleNamespace(
        fetch_macro_raw_detailed=lambda: (dict(_FALLBACK), frozenset(_FALLBACK)),
    )
    _install(monkeypatch, engine)
    body = _get_macro().json()
    assert body == {k: None for k in _FALLBACK}


def test_vix_only_fabrication_keeps_the_real_readings(monkeypatch):
    """The narrower real-FRED case: T10Y2Y/OAS/UNRATE are genuine, only the VIX
    sub-fetch fell back."""
    real = {"T10Y2Y": 0.31, "BAMLH0A0HYM2": 2.9, "UNRATE": 4.1, "VIXCLS": 15.0}
    engine = SimpleNamespace(
        fetch_macro_raw_detailed=lambda: (dict(real), frozenset({"VIXCLS"})),
    )
    _install(monkeypatch, engine)
    body = _get_macro().json()
    assert body == {"T10Y2Y": 0.31, "BAMLH0A0HYM2": 2.9, "UNRATE": 4.1, "VIXCLS": None}


def test_no_fabricated_keys_returns_everything_unchanged(monkeypatch):
    real = {"T10Y2Y": 0.31, "BAMLH0A0HYM2": 2.9, "UNRATE": 4.1, "VIXCLS": 18.2}
    engine = SimpleNamespace(
        fetch_macro_raw_detailed=lambda: (dict(real), frozenset()),
    )
    _install(monkeypatch, engine)
    assert _get_macro().json() == real


def test_fabricated_key_absent_from_the_dict_is_not_invented(monkeypatch):
    engine = SimpleNamespace(
        fetch_macro_raw_detailed=lambda: ({"VIXCLS": 18.2}, frozenset({"UNRATE"})),
    )
    _install(monkeypatch, engine)
    assert _get_macro().json() == {"VIXCLS": 18.2}


def test_nan_values_still_become_null(monkeypatch):
    engine = SimpleNamespace(
        fetch_macro_raw_detailed=lambda: (
            {"VIXCLS": float("nan"), "UNRATE": 4.1},
            frozenset(),
        ),
    )
    _install(monkeypatch, engine)
    assert _get_macro().json() == {"VIXCLS": None, "UNRATE": 4.1}


def test_engine_mutation_does_not_leak_between_calls(monkeypatch):
    """The endpoint must null on a copy: the engine's own dict (which a real
    DataEngine hands out fresh, but a fake may reuse) is left untouched."""
    shared = dict(_FALLBACK)
    engine = SimpleNamespace(
        fetch_macro_raw_detailed=lambda: (shared, frozenset({"VIXCLS"})),
    )
    _install(monkeypatch, engine)
    assert _get_macro().json()["VIXCLS"] is None
    assert shared["VIXCLS"] == 15.0


def test_engine_without_the_detailed_method_still_works(monkeypatch):
    """``MockDataEngine`` and older fakes only have ``fetch_macro_raw``."""
    engine = SimpleNamespace(fetch_macro_raw=lambda: {"vix": 18.0, "sahm": float("nan")})
    _install(monkeypatch, engine)
    resp = _get_macro()
    assert resp.status_code == 200
    assert resp.json() == {"vix": 18.0, "sahm": None}


def test_real_mock_data_engine_is_served_through_the_fallback_path(monkeypatch):
    from data_engine import MockDataEngine

    assert not hasattr(MockDataEngine, "fetch_macro_raw_detailed")
    _install(monkeypatch, MockDataEngine())
    resp = _get_macro()
    assert resp.status_code == 200
    assert isinstance(resp.json(), dict)


@pytest.mark.parametrize("method", ["fetch_macro_raw_detailed", "fetch_macro_raw"])
def test_engine_exception_is_a_503(monkeypatch, method):
    def _boom():
        raise RuntimeError("FRED exploded")

    engine = SimpleNamespace(**{method: _boom})
    _install(monkeypatch, engine)
    resp = _get_macro()
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Macro data unavailable"


def test_malformed_detailed_result_fails_closed_with_503(monkeypatch):
    """A detailed method that does not return ``(dict, keys)`` must not be
    served as if it were clean data."""
    engine = SimpleNamespace(fetch_macro_raw_detailed=lambda: {"T10Y2Y": 0.5})
    _install(monkeypatch, engine)
    assert _get_macro().status_code == 503


def test_real_dataengine_during_a_fred_outage_serves_nulls(monkeypatch):
    """End to end through the REAL ``DataEngine.fetch_macro_raw_detailed``: with
    FRED uninitialised the hardcoded fallback is produced, and every one of its
    values must reach the client as null."""
    from data_engine import DataEngine

    monkeypatch.setattr(settings, "FMP_MACRO_ENABLED", False)

    def _engine(_key):
        de = DataEngine.__new__(DataEngine)
        de.fred = None  # "FRED API not initialized" -> hardcoded fallback
        return de

    monkeypatch.setattr(data_api, "DataEngine", _engine)
    resp = _get_macro()
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) >= set(_FALLBACK)
    assert all(body[k] is None for k in _FALLBACK)
