"""Tests for ``GET /system/testing-health`` (fail-open read tier, lazy import of
``pilots/testing_health.py``; an honest empty payload on any failure, never a 500)."""
from __future__ import annotations

import json
import sys
import types

from fastapi.testclient import TestClient

from api import pilots_api
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123), raise_server_exceptions=False)

_KEYS = {"generated_at", "nightly_ci", "track_record", "lab_scheduler", "experiment_steps", "batch_review",
         "sources", "error"}


def _install_fake(monkeypatch, fn):
    fake = types.ModuleType("pilots.testing_health")
    fake.compute_testing_health = fn
    monkeypatch.setitem(sys.modules, "pilots.testing_health", fake)
    import pilots

    monkeypatch.setattr(pilots, "testing_health", fake, raising=False)


def _open(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)


def test_real_helper_200_shape_without_a_token(monkeypatch, tmp_path):
    _open(monkeypatch)
    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", tmp_path, raising=False)
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"), raising=False)
    monkeypatch.setattr("pilots.readiness.cached_readiness",
                        lambda: {"freeze": {"available": False, "reason": "no store in this test"}})
    r = client.get("/system/testing-health")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == _KEYS and body["error"] is None
    # nothing recorded in tmp_path: every state unknown with a reason, never "ok"
    assert body["nightly_ci"]["state"] == "unknown" and body["nightly_ci"]["reason"]
    assert body["lab_scheduler"]["state"] == "unknown" and body["lab_scheduler"]["reason"]
    assert body["track_record"]["closed"] is None and body["track_record"]["reason"] == "no store in this test"


def test_import_error_degrades(monkeypatch):
    _open(monkeypatch)
    monkeypatch.setitem(sys.modules, "pilots.testing_health", None)
    import pilots

    monkeypatch.delattr(pilots, "testing_health", raising=False)
    r = client.get("/system/testing-health")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == _KEYS
    assert body["error"].startswith("testing health unavailable:")
    assert body["nightly_ci"]["state"] == "unknown" and body["lab_scheduler"]["state"] == "unknown"
    assert body["track_record"]["closed"] is None and body["batch_review"]["open"] is None


def test_exception_never_500(monkeypatch):
    _open(monkeypatch)

    def boom():
        raise RuntimeError("disk gone")

    _install_fake(monkeypatch, boom)
    r = client.get("/system/testing-health")
    assert r.status_code == 200 and "disk gone" in r.json()["error"]


def test_read_token_enforced_when_set(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "read-tok", raising=False)
    _install_fake(monkeypatch, lambda: {"error": None})
    assert client.get("/system/testing-health").status_code == 401
    assert client.get("/system/testing-health", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/system/testing-health", headers={"Authorization": "Bearer read-tok"}).status_code == 200


def test_route_never_carries_blinded_scheduler_text(monkeypatch, tmp_path):
    _open(monkeypatch)
    out = tmp_path / "out"
    (out / "lab_studies").mkdir(parents=True)
    (out / "lab_studies" / "lab_scheduler_last_pass.json").write_text(json.dumps({
        "started_at": "2026-11-30T07:30:00+00:00", "finished_at": "2026-11-30T07:35:00+00:00",
        "exit_code": 0, "events": [
            {"study": "l5", "kind": "read_frozen", "detail": "d_t mean +3.21%/yr, one-sided p=0.04", "path": None},
            {"study": "sleeves", "kind": "sleeves_paused", "detail": "lab/l5/b: drawdown -27.4%", "path": None},
        ]}))
    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", tmp_path, raising=False)
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(out), raising=False)
    monkeypatch.setattr("pilots.readiness.cached_readiness", lambda: {"freeze": {"available": False,
                                                                                  "reason": "x"}})
    r = client.get("/system/testing-health")
    assert r.status_code == 200
    assert r.json()["lab_scheduler"]["counts"] == {"read_frozen": 1, "sleeves_paused": 1}
    for leak in ("+3.21%", "p=0.04", "-27.4%"):
        assert leak not in r.text
