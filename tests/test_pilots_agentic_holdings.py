"""Tests for GET /agentic/holdings (pilots/agentic_holdings.py).

The view reads ``OUTPUT_DIR/agentic/agentic_holdings.json`` (the root conftest
points ``OUTPUT_DIR`` at a temp dir; these tests use their own ``tmp_path``),
shows a stale file instead of hiding it, lists positions the daemon would skip
with the reason, and never 500s.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from execution import agentic_holdings as ah
from pilots import agentic_holdings as view_mod
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))

NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_read_token():
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        yield


def _write(tmp_path, doc) -> None:
    path = ah.holdings_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")


def _doc(age_hours: float, positions=None) -> dict:
    return {
        "fetched_at": (NOW - timedelta(hours=age_hours)).isoformat(),
        "source": "risk",
        "positions": positions if positions is not None else {
            "AAPL": {"quantity": 2, "sellable": 2, "average_cost": 150.0, "current_price": 160.0},
            "MSFT": {"quantity": 1, "sellable": 1, "average_cost": 300.0, "current_price": None},
            "OLD": {"quantity": 0, "sellable": 0, "average_cost": 10.0, "current_price": 11.0},
        },
    }


class TestAgenticHoldingsView:
    def test_fresh_file(self, tmp_path):
        _write(tmp_path, _doc(2.0))
        body = view_mod.agentic_holdings_view(tmp_path, now=NOW)
        assert body["available"] is True and body["reason"] is None
        assert body["source"] == "risk"
        assert body["age_hours"] == pytest.approx(2.0)
        assert body["stale"] is False and body["used_by_daemon"] is True
        assert body["max_age_hours"] == ah.MAX_AGE_HOURS
        assert body["n_positions"] == 3 and body["n_evaluable"] == 1
        by = {p["symbol"]: p for p in body["positions"]}
        assert by["AAPL"] == {
            "symbol": "AAPL", "quantity": 2.0, "sellable": 2.0, "average_cost": 150.0,
            "current_price": 160.0, "market_value": 320.0, "evaluable": True, "skip_reason": None,
        }
        # Missing price is null, never 0, and the position is listed, not hidden.
        assert by["MSFT"]["current_price"] is None and by["MSFT"]["market_value"] is None
        assert by["MSFT"]["evaluable"] is False and by["MSFT"]["skip_reason"] == "no current_price"
        assert by["OLD"]["evaluable"] is False

    def test_stale_file_is_shown_not_hidden(self, tmp_path):
        _write(tmp_path, _doc(120.0))
        body = view_mod.agentic_holdings_view(tmp_path, now=NOW)
        assert body["available"] is True
        assert body["stale"] is True and body["used_by_daemon"] is False
        assert body["n_positions"] == 3
        assert "ignores" in body["reason"]
        # The daemon's reader indeed drops it.
        assert ah.load_agentic_positions(tmp_path, now=NOW) == {}

    def test_exactly_at_limit(self, tmp_path):
        _write(tmp_path, _doc(ah.MAX_AGE_HOURS))
        body = view_mod.agentic_holdings_view(tmp_path, now=NOW)
        assert body["stale"] is True
        # The daemon's reader still uses it (it drops only files OLDER than the limit).
        assert body["used_by_daemon"] is True
        assert ah.load_agentic_positions(tmp_path, now=NOW) != {}

    def test_evaluable_matches_daemon_reader(self, tmp_path):
        positions = {
            "A": {"quantity": 1, "average_cost": 1.0, "current_price": 1.0},
            "B": {"quantity": -1, "average_cost": 1.0, "current_price": 1.0},
            "C": {"quantity": 1, "average_cost": None, "current_price": 1.0},
            "D": {"quantity": 1, "average_cost": 1.0, "current_price": 0},
            "E": {"quantity": "x", "average_cost": 1.0, "current_price": 1.0},
            "F": "not-a-dict",
            "G": {"quantity": 3, "average_cost": 2.0, "current_price": float("inf")},
            "H": {"quantity": 3, "average_cost": 2.0, "current_price": 5.0},
        }
        _write(tmp_path, _doc(1.0, positions))
        body = view_mod.agentic_holdings_view(tmp_path, now=NOW)
        evaluable = {p["symbol"] for p in body["positions"] if p["evaluable"]}
        assert evaluable == set(ah.load_agentic_positions(tmp_path, now=NOW)) == {"A", "H"}
        assert body["n_positions"] == len(positions)

    def test_missing_file(self, tmp_path):
        body = view_mod.agentic_holdings_view(tmp_path, now=NOW)
        assert body["available"] is False and "no Agentic holdings file" in body["reason"]
        assert body["positions"] == [] and body["n_positions"] is None
        assert body["fetched_at"] is None and body["stale"] is None

    @pytest.mark.parametrize("content,needle", [
        ("{not json", "unreadable"),
        ("[1, 2]", "not a JSON object"),
        (json.dumps({"source": "risk", "positions": {}}), "fetched_at"),
        (json.dumps({"fetched_at": "2026-11-18T10:00:00+00:00", "positions": []}), "positions"),
    ])
    def test_corrupt_file(self, tmp_path, content, needle):
        _write(tmp_path, content)
        body = view_mod.agentic_holdings_view(tmp_path, now=NOW)
        assert body["available"] is False and needle in body["reason"]

    def test_future_file(self, tmp_path):
        _write(tmp_path, _doc(-2.0))
        body = view_mod.agentic_holdings_view(tmp_path, now=NOW)
        assert body["available"] is False and "future" in body["reason"]
        assert body["used_by_daemon"] is False

    def test_empty_book_is_a_real_reading(self, tmp_path):
        _write(tmp_path, _doc(1.0, {}))
        body = view_mod.agentic_holdings_view(tmp_path, now=NOW)
        assert body["available"] is True and body["n_positions"] == 0 and body["positions"] == []


class TestAgenticHoldingsRoute:
    def test_reads_output_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        doc = _doc(0.0)
        doc["fetched_at"] = datetime.now(timezone.utc).isoformat()
        _write(tmp_path, doc)
        resp = client.get("/agentic/holdings")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True and body["n_positions"] == 3
        assert body["stale"] is False

    def test_missing_file_route(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        body = client.get("/agentic/holdings").json()
        assert body["available"] is False

    def test_never_500(self, monkeypatch):
        monkeypatch.setattr(view_mod, "agentic_holdings_view", mock.Mock(side_effect=RuntimeError("x")))
        resp = client.get("/agentic/holdings")
        assert resp.status_code == 200
        assert resp.json()["available"] is False

    def test_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            assert client.get("/agentic/holdings").status_code == 401
            ok = client.get("/agentic/holdings", headers={"Authorization": "Bearer read-tok"})
        assert ok.status_code == 200
