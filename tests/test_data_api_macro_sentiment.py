"""
tests/test_data_api_macro_sentiment.py
=======================================
Tests for api/data_api.py::get_macro_sentiment and get_order_book_ladder.

Covers the fix from a fully hardcoded fixture (fictional CPI/PMI/Employment
categories that this platform never computes) to reading the real macro
telemetry this codebase already tracks (VIX, Sahm Rule, High-Yield OAS,
yield curve, market regime) from output/state_snapshot.json, normalized
against this codebase's own kill-switch/regime thresholds
(dto_models.py::MacroEconomicDTO.killSwitch / market_regime), with a real
trend computed against the most recently rotated prior snapshot.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from settings import settings
import api.data_api as data_api

client = TestClient(data_api.app, client=("127.0.0.1", 54124))


def _write_snapshot(path, **fields) -> None:
    path.write_text(json.dumps(fields), encoding="utf-8")


class TestGetMacroSentiment:
    def test_no_snapshot_degrades_to_empty_with_reason(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        resp = client.get("/data/macro/sentiment")
        assert resp.status_code == 200
        body = resp.json()
        assert body["macro_data"] == []
        assert body["is_synthetic"] is False
        assert body["reason"]

    def test_calm_markets_score_high_with_no_history(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        _write_snapshot(
            tmp_path / "state_snapshot.json",
            vix=13.0, sahm_rule=0.05, high_yield_oas=3.0, yield_curve=0.4,
            market_regime="RISK ON",
        )
        resp = client.get("/data/macro/sentiment")
        body = resp.json()
        assert body["is_synthetic"] is False
        assert body["reason"] is None
        by_subject = {row["subject"]: row for row in body["macro_data"]}
        assert set(by_subject) == {
            "VIX (Volatility)",
            "Sahm Rule (Recession Signal)",
            "High-Yield OAS (Credit Stress)",
            "Yield Curve (10Y-2Y)",
            "Market Regime",
        }
        for row in body["macro_data"]:
            assert row["value"] > 80, row
            # No prior snapshot to diff against -- never a fabricated up/down.
            assert row["trend"] == "flat", row

    def test_stressed_markets_score_low(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        _write_snapshot(
            tmp_path / "state_snapshot.json",
            vix=32.0, sahm_rule=0.55, high_yield_oas=6.5, yield_curve=-0.4,
            market_regime="RECESSION",
        )
        resp = client.get("/data/macro/sentiment")
        body = resp.json()
        for row in body["macro_data"]:
            assert row["value"] < 5, row

    def test_unrecognized_regime_string_omitted_not_fabricated(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        _write_snapshot(
            tmp_path / "state_snapshot.json",
            vix=15.0, sahm_rule=0.1, high_yield_oas=3.5, yield_curve=0.2,
            market_regime="UNKNOWN",
        )
        resp = client.get("/data/macro/sentiment")
        body = resp.json()
        subjects = {row["subject"] for row in body["macro_data"]}
        assert "Market Regime" not in subjects
        assert len(body["macro_data"]) == 4

    def test_trend_reflects_real_history_comparison(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        history_dir = tmp_path / "history"
        history_dir.mkdir()
        _write_snapshot(
            history_dir / "state_snapshot_20260101T000000Z.json",
            vix=14.0, sahm_rule=0.1, high_yield_oas=3.5, yield_curve=0.3,
            market_regime="RISK ON",
        )
        _write_snapshot(
            tmp_path / "state_snapshot.json",
            vix=32.0, sahm_rule=0.55, high_yield_oas=6.5, yield_curve=-0.4,
            market_regime="RECESSION",
        )
        resp = client.get("/data/macro/sentiment")
        body = resp.json()
        assert all(row["trend"] == "down" for row in body["macro_data"]), body["macro_data"]

    def test_improving_markets_trend_up(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        history_dir = tmp_path / "history"
        history_dir.mkdir()
        _write_snapshot(
            history_dir / "state_snapshot_20260101T000000Z.json",
            vix=25.0, sahm_rule=0.4, high_yield_oas=5.0, yield_curve=-0.1,
            market_regime="NEUTRAL",
        )
        _write_snapshot(
            tmp_path / "state_snapshot.json",
            vix=13.0, sahm_rule=0.05, high_yield_oas=3.0, yield_curve=0.4,
            market_regime="RISK ON",
        )
        resp = client.get("/data/macro/sentiment")
        body = resp.json()
        assert all(row["trend"] == "up" for row in body["macro_data"]), body["macro_data"]

    def test_unchanged_markets_trend_flat(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        history_dir = tmp_path / "history"
        history_dir.mkdir()
        fields = dict(vix=15.0, sahm_rule=0.1, high_yield_oas=3.5, yield_curve=0.2, market_regime="RISK ON")
        _write_snapshot(history_dir / "state_snapshot_20260101T000000Z.json", **fields)
        _write_snapshot(tmp_path / "state_snapshot.json", **fields)
        resp = client.get("/data/macro/sentiment")
        body = resp.json()
        assert all(row["trend"] == "flat" for row in body["macro_data"]), body["macro_data"]


class TestGetOrderBookLadder:
    def test_uses_real_quote_when_available(self, monkeypatch):
        class _FakeQuote:
            price = 123.45
            source = "yfinance"
            is_stale = False

        class _FakeProvider:
            def get_latest_quote(self, symbol):
                return _FakeQuote()

        # Patched at the point of use (api.data_api.get_provider, imported
        # via `from data.market_data import ... get_provider` at module
        # top), matching every other endpoint in this file's provider
        # access pattern -- NOT a fresh data.market_data.CompositeProvider(),
        # which get_order_book_ladder deliberately stopped constructing
        # (see its docstring: a fresh instance defeats the provider's own
        # quote TTL cache).
        monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
        resp = client.get("/data/ladder/AAPL")
        body = resp.json()
        assert body["current_price"] == 123.45
        assert body["is_synthetic"] is True  # depth ladder itself stays synthetic

    @pytest.mark.parametrize("symbol", ["SPY", "AAPL"])
    def test_quote_failure_returns_null_price_and_no_levels(self, monkeypatch, symbol):
        """CONSTRAINT #4 regression: the endpoint used to substitute a fixed
        450 (SPY) / 150 (everything else) and build bid/ask levels around it,
        which beat the UI's real snapshot price and staged LIMIT orders at
        ~$150.05."""
        class _FailingProvider:
            def get_latest_quote(self, symbol):
                raise RuntimeError("no network")

        monkeypatch.setattr(data_api, "get_provider", lambda: _FailingProvider())
        resp = client.get(f"/data/ladder/{symbol}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["current_price"] is None
        assert body["bids"] == []
        assert body["asks"] == []
        assert body["reason"]
        assert body["is_synthetic"] is True

    @pytest.mark.parametrize("price", [None, float("nan"), 0.0])
    def test_unusable_quote_price_returns_null(self, monkeypatch, price):
        class _Quote:
            source = "yfinance"
            is_stale = False

        _Quote.price = price

        class _Provider:
            def get_latest_quote(self, symbol):
                return _Quote()

        monkeypatch.setattr(data_api, "get_provider", lambda: _Provider())
        body = client.get("/data/ladder/MSFT").json()
        assert body["current_price"] is None
        assert body["bids"] == [] and body["asks"] == []

    def test_real_quote_builds_levels_around_it(self, monkeypatch):
        class _Quote:
            price = 200.0
            source = "fmp"
            is_stale = False

        class _Provider:
            def get_latest_quote(self, symbol):
                return _Quote()

        monkeypatch.setattr(data_api, "get_provider", lambda: _Provider())
        body = client.get("/data/ladder/MSFT").json()
        assert body["reason"] is None
        assert body["bids"][0]["price"] == 199.95
        assert body["asks"][0]["price"] == 200.05


class TestMacroSentimentMissingValues:
    """CONSTRAINT #4 regression: a null macro value in the snapshot used to be
    coerced to 0.0, which scores VIX / Sahm / credit spread as maximum calm."""

    def test_null_values_render_null_not_max_health(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        _write_snapshot(
            tmp_path / "state_snapshot.json",
            vix=None, sahm_rule=None, high_yield_oas=None, yield_curve=None,
            market_regime="NEUTRAL",
        )
        body = client.get("/data/macro/sentiment").json()
        by_subject = {row["subject"]: row for row in body["macro_data"]}
        for subject in (
            "VIX (Volatility)",
            "Sahm Rule (Recession Signal)",
            "High-Yield OAS (Credit Stress)",
            "Yield Curve (10Y-2Y)",
        ):
            row = by_subject[subject]
            assert row["value"] is None, row
            assert row["reason"], row
            assert row["trend"] == "flat", row
        # Regime row keeps its existing logic.
        assert by_subject["Market Regime"]["value"] == 60.0

    def test_missing_keys_render_null(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        _write_snapshot(tmp_path / "state_snapshot.json", vix=20.0)
        body = client.get("/data/macro/sentiment").json()
        by_subject = {row["subject"]: row for row in body["macro_data"]}
        assert by_subject["VIX (Volatility)"]["value"] is not None
        assert by_subject["VIX (Volatility)"]["reason"] is None
        assert by_subject["Sahm Rule (Recession Signal)"]["value"] is None

    def test_trend_flat_when_previous_value_is_null(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        history_dir = tmp_path / "history"
        history_dir.mkdir()
        _write_snapshot(
            history_dir / "state_snapshot_20260101T000000Z.json",
            vix=None, sahm_rule=None, high_yield_oas=None, yield_curve=None,
            market_regime="RISK ON",
        )
        _write_snapshot(
            tmp_path / "state_snapshot.json",
            vix=32.0, sahm_rule=0.55, high_yield_oas=6.5, yield_curve=-0.4,
            market_regime="RISK ON",
        )
        body = client.get("/data/macro/sentiment").json()
        for row in body["macro_data"]:
            assert row["value"] is not None, row
            assert row["trend"] == "flat", row

    def test_real_zero_yield_curve_is_not_treated_as_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        history_dir = tmp_path / "history"
        history_dir.mkdir()
        _write_snapshot(history_dir / "state_snapshot_20260101T000000Z.json", yield_curve=0.0)
        _write_snapshot(tmp_path / "state_snapshot.json", yield_curve=0.4)
        body = client.get("/data/macro/sentiment").json()
        by_subject = {row["subject"]: row for row in body["macro_data"]}
        curve = by_subject["Yield Curve (10Y-2Y)"]
        assert curve["value"] is not None
        # 0.0 -> 0.4 is a real improvement; the old `or curve` read replaced
        # the prior real 0.0 with the current value and reported "flat".
        assert curve["trend"] == "up"
