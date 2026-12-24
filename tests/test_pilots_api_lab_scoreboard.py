"""Tests for ``GET /strategy/lab-scoreboard`` (fail-open read tier, lazy import of
``pilots/lab_scoreboard.py``; an honest empty payload on any failure, never a 500)."""
from __future__ import annotations

import sys
import types

from fastapi.testclient import TestClient

from api import pilots_api
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123), raise_server_exceptions=False)

_BOARD = {"generated_at": "2026-11-30T15:00:00+00:00", "no_peek_note": "n", "summary": {"tests": 1, "by_status": {}},
          "track_record": {"closed": 38, "target": 50, "kelly_pace": None, "reason": None},
          "sections": [{"kind": "main_pipeline", "rows": []}], "sources": {}, "error": None}


def _install_fake(monkeypatch, fn):
    fake = types.ModuleType("pilots.lab_scoreboard")
    fake.compute_lab_scoreboard = fn
    monkeypatch.setitem(sys.modules, "pilots.lab_scoreboard", fake)
    import pilots

    monkeypatch.setattr(pilots, "lab_scoreboard", fake, raising=False)


def _open(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)


def test_happy_path(monkeypatch):
    _open(monkeypatch)
    _install_fake(monkeypatch, lambda: _BOARD)
    r = client.get("/strategy/lab-scoreboard")
    assert r.status_code == 200 and r.json()["track_record"]["closed"] == 38


def test_import_error_degrades(monkeypatch):
    _open(monkeypatch)
    monkeypatch.setitem(sys.modules, "pilots.lab_scoreboard", None)
    import pilots

    monkeypatch.delattr(pilots, "lab_scoreboard", raising=False)
    r = client.get("/strategy/lab-scoreboard")
    assert r.status_code == 200
    body = r.json()
    assert body["sections"] == [] and body["error"].startswith("lab scoreboard unavailable:")
    assert body["track_record"]["closed"] is None


def test_exception_never_500(monkeypatch):
    _open(monkeypatch)

    def boom():
        raise RuntimeError("db locked")

    _install_fake(monkeypatch, boom)
    r = client.get("/strategy/lab-scoreboard")
    assert r.status_code == 200 and "db locked" in r.json()["error"]


def test_real_helper_fail_open_200(monkeypatch):
    _open(monkeypatch)
    r = client.get("/strategy/lab-scoreboard")
    assert r.status_code == 200
    body = r.json()
    assert [s["kind"] for s in body["sections"]] == ["main_pipeline", "forward_test", "module_sleeve",
                                                     "rule_study", "lab", "standalone_study"]


def test_read_token_enforced_when_set(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "read-tok", raising=False)
    _install_fake(monkeypatch, lambda: _BOARD)
    assert client.get("/strategy/lab-scoreboard").status_code == 401
    assert client.get("/strategy/lab-scoreboard", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/strategy/lab-scoreboard", headers={"Authorization": "Bearer read-tok"}).status_code == 200


def test_the_linked_settings_page_edits_the_study_switches():
    """The Scoreboard links the lab and O1/A1 switches to /settings/paper-broker."""
    from api import pilots_api
    from pilots.lab_scoreboard import _SWITCHES

    keys = {spec[0] for _name, specs in pilots_api._PAPER_BROKER_GROUPS for spec in specs}
    assert {name for kind in ("lab", "standalone_study") for name, _label in _SWITCHES[kind]} <= keys
