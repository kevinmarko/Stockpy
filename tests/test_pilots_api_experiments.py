"""Tests for ``GET /strategy/experiments`` and ``GET /strategy/experiments/detail``
(fail-open read tier, lazy import of ``pilots/experiments.py``; an honest empty
payload on any failure, never a 500)."""

from __future__ import annotations

import sys
import types

from fastapi.testclient import TestClient

from api import pilots_api
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123), raise_server_exceptions=False)

_LIST = {"generated_at": "2026-11-26T15:00:00+00:00", "basis_note": "b",
         "track_record": {"closed": 38, "target": 50, "kelly_pace": None, "reason": None},
         "ledgers": {}, "rows": [{"sleeve_id": "module/momentum", "win_rate": 0.58}], "sources": {}}


def _install_fake(monkeypatch, **fns):
    fake = types.ModuleType("pilots.experiments")
    for name, fn in fns.items():
        setattr(fake, name, fn)
    monkeypatch.setitem(sys.modules, "pilots.experiments", fake)
    import pilots

    monkeypatch.setattr(pilots, "experiments", fake, raising=False)


def _open(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)


def test_list_happy_path(monkeypatch):
    _open(monkeypatch)
    _install_fake(monkeypatch, compute_experiments=lambda: _LIST)
    r = client.get("/strategy/experiments")
    assert r.status_code == 200
    assert r.json()["rows"][0]["win_rate"] == 0.58
    assert r.json()["track_record"]["closed"] == 38


def test_list_import_error_degrades(monkeypatch):
    _open(monkeypatch)
    monkeypatch.setitem(sys.modules, "pilots.experiments", None)
    import pilots

    monkeypatch.delattr(pilots, "experiments", raising=False)
    r = client.get("/strategy/experiments")
    assert r.status_code == 200
    body = r.json()
    assert body["rows"] == [] and body["error"].startswith("experiments unavailable:")
    assert body["track_record"]["closed"] is None
    assert body["ledgers"]["lab"]["available"] is False


def test_list_exception_never_500(monkeypatch):
    _open(monkeypatch)

    def boom():
        raise RuntimeError("db locked")

    _install_fake(monkeypatch, compute_experiments=boom)
    r = client.get("/strategy/experiments")
    assert r.status_code == 200 and "db locked" in r.json()["error"]


def test_list_real_helper_fail_open_200(monkeypatch):
    """No token configured, the real helper on the per-test temp DBs: 200 with the shape."""
    _open(monkeypatch)
    r = client.get("/strategy/experiments")
    assert r.status_code == 200
    body = r.json()
    assert {"generated_at", "basis_note", "track_record", "ledgers", "rows", "sources"} <= set(body)
    assert any(row["sleeve_id"] == "main_pipeline" for row in body["rows"])


def test_read_token_enforced_when_set(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "read-tok", raising=False)
    _install_fake(monkeypatch, compute_experiments=lambda: _LIST,
                  compute_experiment_detail=lambda sid: {"sleeve_id": sid, "available": False})
    assert client.get("/strategy/experiments").status_code == 401
    assert client.get("/strategy/experiments/detail", params={"sleeve_id": "x"}).status_code == 401
    assert client.get("/strategy/experiments", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/strategy/experiments", headers={"Authorization": "Bearer read-tok"})
    assert ok.status_code == 200
    ok = client.get("/strategy/experiments/detail", params={"sleeve_id": "x"},
                    headers={"Authorization": "Bearer read-tok"})
    assert ok.status_code == 200


def test_detail_passes_sleeve_id(monkeypatch):
    _open(monkeypatch)
    seen = {}

    def fake(sid):
        seen["sid"] = sid
        return {"sleeve_id": sid, "available": True}

    _install_fake(monkeypatch, compute_experiment_detail=fake)
    r = client.get("/strategy/experiments/detail", params={"sleeve_id": "module/momentum"})
    assert r.status_code == 200 and r.json()["available"] is True
    assert seen["sid"] == "module/momentum"


def test_detail_exception_never_500(monkeypatch):
    _open(monkeypatch)

    def boom(sid):
        raise RuntimeError("locked")

    _install_fake(monkeypatch, compute_experiment_detail=boom)
    r = client.get("/strategy/experiments/detail", params={"sleeve_id": "module/momentum"})
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is False and "locked" in body["reason"]
    assert body["trades"] == [] and body["impact"]["bps"] is None


def test_detail_unknown_sleeve_real_helper_is_available_false(monkeypatch):
    _open(monkeypatch)
    from data.paper_account_store import PaperAccountStore

    PaperAccountStore().release()  # create the per-test temp DB's schema
    r = client.get("/strategy/experiments/detail", params={"sleeve_id": "module/does_not_exist"})
    assert r.status_code == 200 and r.json()["available"] is False
    r = client.get("/strategy/experiments/detail")  # missing sleeve_id
    assert r.status_code == 200 and r.json()["available"] is False
