"""Regression: two ``PUT /prompts/pin`` calls without a daemon restart keep
both pins (docs/known_issues/prompt_pin_second_write_drops_first_2026_11.md).

The endpoint writes ``.env`` only (``settings`` is not patched), but merged the
new pin onto the stale in-process ``settings.PROMPT_REGISTRY_PINS``, so the
second write silently dropped the first pin.
"""

from __future__ import annotations

import json
from unittest import mock

from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))
_TOK = "cmd-tok"


def _fake_env():
    """A tiny in-memory .env: write_setting stores the JSON-encoded value,
    get_value reads it back -- the real functions' contract."""
    store: dict = {}

    def write_setting(key, value):
        store[key] = json.dumps(value)
        return store[key]

    def get_value(key, default=""):
        return store.get(key, default)

    return store, write_setting, get_value


def _pin(prompt_id, version="baseline"):
    return client.put(
        "/prompts/pin",
        json={"prompt_id": prompt_id, "version": version},
        headers={"Authorization": f"Bearer {_TOK}"},
    )


def test_second_pin_keeps_the_first(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _TOK)
    monkeypatch.setattr(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True)
    monkeypatch.setattr(settings, "PROMPT_REGISTRY_PINS", {})
    store, write_setting, get_value = _fake_env()
    monkeypatch.setattr(pilots_api.env_io, "write_setting", write_setting)
    monkeypatch.setattr(pilots_api.env_io, "get_value", get_value)
    with mock.patch.object(
        pilots_api.prompt_registry_reader, "get_prompt_body", return_value={"found": True}
    ):
        assert _pin("a.step").status_code == 200
        resp = _pin("b.step")
    assert resp.status_code == 200, resp.text
    written = json.loads(store["PROMPT_REGISTRY_PINS"])
    assert written == {"a.step": "baseline", "b.step": "baseline"}
    assert resp.json()["pins"] == written


def test_clear_after_pin_removes_only_that_pin(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _TOK)
    monkeypatch.setattr(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True)
    monkeypatch.setattr(settings, "PROMPT_REGISTRY_PINS", {"a.step": "v1"})
    store, write_setting, get_value = _fake_env()
    monkeypatch.setattr(pilots_api.env_io, "write_setting", write_setting)
    monkeypatch.setattr(pilots_api.env_io, "get_value", get_value)
    with mock.patch.object(
        pilots_api.prompt_registry_reader, "get_prompt_body", return_value={"found": True}
    ):
        assert _pin("b.step").status_code == 200
        resp = _pin("b.step", version=None)
    assert resp.status_code == 200, resp.text
    assert json.loads(store["PROMPT_REGISTRY_PINS"]) == {"a.step": "v1"}


def test_unparseable_env_value_falls_back_to_settings(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _TOK)
    monkeypatch.setattr(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True)
    monkeypatch.setattr(settings, "PROMPT_REGISTRY_PINS", {"a.step": "v1"})
    written = {}
    monkeypatch.setattr(
        pilots_api.env_io, "write_setting", lambda k, v: written.setdefault(k, v)
    )
    monkeypatch.setattr(pilots_api.env_io, "get_value", lambda k, d="": "{not json")
    with mock.patch.object(
        pilots_api.prompt_registry_reader, "get_prompt_body", return_value={"found": True}
    ):
        resp = _pin("b.step")
    assert resp.status_code == 200, resp.text
    assert written["PROMPT_REGISTRY_PINS"] == {"a.step": "v1", "b.step": "baseline"}
