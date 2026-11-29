"""Tests for ``GET /strategy/rule-studies`` and ``GET /strategy/entry-decisions``
(fail-open read tier, lazy import of ``pilots/rule_studies.py`` /
``pilots/entry_decisions.py``; degrade to an honest empty payload, never a 500)."""

from __future__ import annotations

import sys
import types

import pytest
from fastapi.testclient import TestClient

from api import pilots_api
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))

_RS = {"generated_at": "2026-11-24T15:00:00+00:00", "today_et": "2026-11-24", "error": None,
       "studies": [{"study_id": "s2_atr_stop", "read_state": "collecting"}]}
_ED = {"generated_at": "2026-11-24T15:00:00+00:00", "since": None, "error": None, "raw_rows": 0,
       "groups": [], "study": None}


def _install(monkeypatch, mod, attr, fn):
    fake = types.ModuleType(f"pilots.{mod}")
    setattr(fake, attr, fn)
    monkeypatch.setitem(sys.modules, f"pilots.{mod}", fake)
    import pilots

    monkeypatch.setattr(pilots, mod, fake, raising=False)


@pytest.fixture(autouse=True)
def _open_read_tier(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)


# -- /strategy/rule-studies ---------------------------------------------------------

def test_rule_studies_happy_path(monkeypatch):
    _install(monkeypatch, "rule_studies", "compute_rule_studies", lambda: _RS)
    r = client.get("/strategy/rule-studies")
    assert r.status_code == 200 and r.json()["studies"][0]["read_state"] == "collecting"


def test_rule_studies_import_error_degrades(monkeypatch):
    monkeypatch.setitem(sys.modules, "pilots.rule_studies", None)
    import pilots

    monkeypatch.delattr(pilots, "rule_studies", raising=False)
    r = client.get("/strategy/rule-studies")
    assert r.status_code == 200
    body = r.json()
    assert body["studies"] == [] and body["error"].startswith("rule studies unavailable:")


def test_rule_studies_exception_degrades(monkeypatch):
    def boom():
        raise RuntimeError("db locked")

    _install(monkeypatch, "rule_studies", "compute_rule_studies", boom)
    r = client.get("/strategy/rule-studies")
    assert r.status_code == 200 and "db locked" in r.json()["error"] and r.json()["studies"] == []


def test_rule_studies_real_helper_end_to_end_on_isolated_dbs():
    from pilots import rule_studies as prs

    prs.clear_cache()
    r = client.get("/strategy/rule-studies")
    assert r.status_code == 200
    body = r.json()
    assert body["error"] is None and body["studies"][0]["study_id"] == "s2_atr_stop"
    prs.clear_cache()


def test_rule_study_detail_import_error_degrades_with_the_full_shape(monkeypatch):
    """The route's own fallback carries every key of the lab's payload (status,
    queue_entry, withheld_fields, ...), so the webapp never meets a missing key."""
    from pilots import rule_study_lab as lab

    monkeypatch.setitem(sys.modules, "pilots.rule_study_lab", None)
    import pilots

    monkeypatch.delattr(pilots, "rule_study_lab", raising=False)
    r = client.get("/strategy/rule-studies/s6_sizing/detail")
    assert r.status_code == 200
    body = r.json()
    assert body["error"].startswith("rule study detail unavailable:")
    assert set(body) - {"generated_at"} == set(lab._base_payload("x")) - {"generated_at"}
    assert body["entries"] is None and body["arms"] == [] and body["queue_entry"] is None


# -- /strategy/entry-decisions ------------------------------------------------------

def test_entry_decisions_happy_path_passes_since(monkeypatch):
    seen = {}

    def fake(since=None):
        seen["since"] = since
        return _ED

    _install(monkeypatch, "entry_decisions", "compute_entry_decisions", fake)
    r = client.get("/strategy/entry-decisions", params={"since": "2026-11-01"})
    assert r.status_code == 200 and r.json()["raw_rows"] == 0
    assert seen["since"] == "2026-11-01"
    assert client.get("/strategy/entry-decisions").status_code == 200 and seen["since"] is None


@pytest.mark.parametrize("bad", ["2026-13-01", "2026-02-30", "11/01/2026", "2026-1-1", "yesterday", "",
                                 "2026-11-01; drop"])
def test_entry_decisions_invalid_since_is_422(monkeypatch, bad):
    called = []
    _install(monkeypatch, "entry_decisions", "compute_entry_decisions",
             lambda since=None: called.append(since) or _ED)
    r = client.get("/strategy/entry-decisions", params={"since": bad})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "invalid_since"
    assert called == []


def test_entry_decisions_exception_degrades(monkeypatch):
    def boom(since=None):
        raise RuntimeError("db locked")

    _install(monkeypatch, "entry_decisions", "compute_entry_decisions", boom)
    r = client.get("/strategy/entry-decisions")
    assert r.status_code == 200
    body = r.json()
    assert "db locked" in body["error"] and body["groups"] == [] and body["study"] is None
    assert set(body["fill_freshness"].values()) == {None}


def test_entry_decisions_import_error_degrades(monkeypatch):
    monkeypatch.setitem(sys.modules, "pilots.entry_decisions", None)
    import pilots

    monkeypatch.delattr(pilots, "entry_decisions", raising=False)
    r = client.get("/strategy/entry-decisions")
    assert r.status_code == 200 and r.json()["error"].startswith("entry decisions unavailable:")


# -- auth tier -----------------------------------------------------------------------

@pytest.mark.parametrize("path,mod,attr,fn", [
    ("/strategy/rule-studies", "rule_studies", "compute_rule_studies", lambda: _RS),
    ("/strategy/entry-decisions", "entry_decisions", "compute_entry_decisions", lambda since=None: _ED),
])
def test_read_token_enforced_when_set(monkeypatch, path, mod, attr, fn):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "read-tok", raising=False)
    _install(monkeypatch, mod, attr, fn)
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer read-tok"}).status_code == 200
