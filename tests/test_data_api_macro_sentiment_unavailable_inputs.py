"""
tests/test_data_api_macro_sentiment_unavailable_inputs.py
=========================================================
GET /data/macro/sentiment must not turn a missing macro input into a "healthy"
score (CONSTRAINT #4). state_snapshot.json writes null for a fabricated or
unavailable FRED value; the endpoint used ``float(x or 0.0)``, so a FRED outage
showed VIX 0.0 -> the calmest possible score (and OAS 0.0 -> perfect credit).
An unavailable indicator is now omitted (the same contract as an unrecognised
regime string), a real 0.0 is kept, and a missing prior value gives "flat".
"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from settings import settings
import api.data_api as data_api

client = TestClient(data_api.app, client=("127.0.0.1", 54125))

_VIX = "VIX (Volatility)"
_SAHM = "Sahm Rule (Recession Signal)"
_OAS = "High-Yield OAS (Credit Stress)"
_CURVE = "Yield Curve (10Y-2Y)"


def _write(path, **fields) -> None:
    path.write_text(json.dumps(fields), encoding="utf-8")


def _get(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    resp = client.get("/data/macro/sentiment")
    assert resp.status_code == 200
    return resp.json()


def test_null_inputs_are_omitted_not_scored_as_calm(tmp_path, monkeypatch):
    _write(tmp_path / "state_snapshot.json",
           vix=None, sahm_rule=0.1, high_yield_oas=None, yield_curve=0.3,
           market_regime="RISK ON")
    body = _get(tmp_path, monkeypatch)
    subjects = {row["subject"] for row in body["macro_data"]}
    assert _VIX not in subjects and _OAS not in subjects
    assert {_SAHM, _CURVE, "Market Regime"} <= subjects


def test_missing_key_and_non_numeric_are_omitted(tmp_path, monkeypatch):
    _write(tmp_path / "state_snapshot.json",
           sahm_rule="n/a", high_yield_oas=3.0, yield_curve=0.3)
    body = _get(tmp_path, monkeypatch)
    subjects = {row["subject"] for row in body["macro_data"]}
    assert subjects == {_OAS, _CURVE}


def test_a_real_zero_is_kept(tmp_path, monkeypatch):
    # A flat curve (exactly 0.0) is a real reading, not "missing".
    _write(tmp_path / "state_snapshot.json",
           vix=15.0, sahm_rule=0.0, high_yield_oas=3.0, yield_curve=0.0)
    body = _get(tmp_path, monkeypatch)
    subjects = {row["subject"] for row in body["macro_data"]}
    assert {_SAHM, _CURVE} <= subjects


def test_all_inputs_unavailable_gives_empty_with_reason(tmp_path, monkeypatch):
    _write(tmp_path / "state_snapshot.json",
           vix=None, sahm_rule=None, high_yield_oas=None, yield_curve=None,
           market_regime="UNKNOWN")
    body = _get(tmp_path, monkeypatch)
    assert body["macro_data"] == []
    assert body["reason"]


def test_missing_previous_value_gives_flat_trend_not_a_move(tmp_path, monkeypatch):
    hist = tmp_path / "history"
    hist.mkdir()
    _write(hist / "state_snapshot_20261117T000000Z.json",
           vix=None, sahm_rule=0.1, high_yield_oas=3.0, yield_curve=0.3)
    _write(tmp_path / "state_snapshot.json",
           vix=30.0, sahm_rule=0.6, high_yield_oas=3.0, yield_curve=0.3)
    body = _get(tmp_path, monkeypatch)
    by_subject = {row["subject"]: row for row in body["macro_data"]}
    # Control: the history file was read (Sahm rose -> a real "down").
    assert by_subject[_SAHM]["trend"] == "down"
    # VIX has no prior value: "flat", never a move computed against 0.0.
    assert by_subject[_VIX]["trend"] == "flat"
