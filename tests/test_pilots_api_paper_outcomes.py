"""Tests for ``GET /strategy/paper-outcomes`` (fail-open read tier, lazy import of
``pilots/paper_outcomes.py``; degrades to an honest empty payload, never a 500)."""

from __future__ import annotations

import sys
import types

from fastapi.testclient import TestClient

from api import pilots_api
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))

_PAYLOAD = {
    "generated_at": "2026-11-23T15:00:00+00:00",
    "since": None,
    "min_n": {"stats": 5, "sharpe": 10, "ic": 10},
    "strategies": [{"strategy_id": "main_pipeline", "family": "main_pipeline", "n_closed": 31}],
    "modules": [],
    "forward_tests": [],
}


def _install_fake(monkeypatch, fn):
    fake = types.ModuleType("pilots.paper_outcomes")
    fake.compute_paper_outcomes = fn
    monkeypatch.setitem(sys.modules, "pilots.paper_outcomes", fake)
    import pilots

    monkeypatch.setattr(pilots, "paper_outcomes", fake, raising=False)


def test_happy_path_passes_since(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    seen = {}

    def fake(since=None, db_url=None, blind_m1=False):
        seen["since"] = since
        seen["blind_m1"] = blind_m1
        return _PAYLOAD

    _install_fake(monkeypatch, fake)
    r = client.get("/strategy/paper-outcomes", params={"since": "2026-11-01"})
    assert r.status_code == 200
    assert r.json()["strategies"][0]["n_closed"] == 31
    assert seen["since"] == "2026-11-01"
    # The endpoint blinds M1's sample server-side (operator answer 5).
    assert seen["blind_m1"] is True


def test_import_error_degrades(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    # A None entry in sys.modules makes `from pilots import paper_outcomes` raise ImportError.
    monkeypatch.setitem(sys.modules, "pilots.paper_outcomes", None)
    import pilots

    monkeypatch.delattr(pilots, "paper_outcomes", raising=False)
    r = client.get("/strategy/paper-outcomes")
    assert r.status_code == 200
    body = r.json()
    assert body["strategies"] == [] and body["modules"] == [] and body["forward_tests"] == []
    assert body["error"].startswith("paper outcomes unavailable:")


def test_exception_degrades(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)

    def boom(since=None, db_url=None, blind_m1=False):
        raise RuntimeError("db locked")

    _install_fake(monkeypatch, boom)
    r = client.get("/strategy/paper-outcomes")
    assert r.status_code == 200
    assert "db locked" in r.json()["error"]


def test_read_token_enforced_when_set(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "read-tok", raising=False)
    _install_fake(monkeypatch, lambda since=None, db_url=None: _PAYLOAD)
    assert client.get("/strategy/paper-outcomes").status_code == 401
    ok = client.get("/strategy/paper-outcomes", headers={"Authorization": "Bearer read-tok"})
    assert ok.status_code == 200
