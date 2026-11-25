"""
tests/test_pilots_api_llm_setting_store_sync.py
================================================
Regression test for ``PUT /llm/setting`` (api/pilots_api.py) leaving a stored
runtime-flags override in force.

Precedence is shell env > runtime-flags store > ``.env``. The endpoint wrote
``.env`` (and patched the in-process singleton) but never touched the store, so
a key the store also held -- e.g. ``SENTIMENT_LLM_VERIFICATION_ENABLED``, which
``PUT /settings/sentiment`` live-applies through ``write_override`` -- kept its
stored value: the daemon's next ``apply_overrides`` refresh and every restart
silently put the old value back. CLAUDE.md "Runtime flags store": a ``.env``
write of a key must also update or clear that key's store override.

The store is the per-test temp file from the root conftest's
``_isolate_runtime_flags_store_in_tests``; ``env_io.write_setting`` is mocked
so the real ``.env`` is never written.
"""

from __future__ import annotations

from unittest import mock

from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
import runtime_flags
import runtime_flags_writer
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))
_CMD_TOKEN = "cmd-tok"
_KEY = "SENTIMENT_LLM_VERIFICATION_ENABLED"


def _put(key, value):
    return client.put(
        "/llm/setting",
        json={"key": key, "value": value},
        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
    )


def test_llm_setting_write_updates_existing_store_override(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN)
    monkeypatch.setattr(settings, "LLM_WRITES_ENABLED", True)
    monkeypatch.setattr(settings, _KEY, False)
    # The operator turned it on earlier through the sentiment editor (a store
    # override) ...
    seeded = runtime_flags_writer.write_override(_KEY, True, actor="test:seed")
    assert seeded.ok, seeded.reason
    assert runtime_flags.load_store()[0][_KEY] is True

    # ... and now turns it off from the AI Control Center.
    with mock.patch.object(pilots_api.env_io, "write_setting", return_value="false"):
        resp = _put(_KEY, False)
    assert resp.status_code == 200, resp.text

    flags, error = runtime_flags.load_store()
    assert error is None
    # Before the fix the store still said True and won over .env.
    assert flags.get(_KEY) is False
    assert getattr(settings, _KEY) is False


def test_llm_setting_write_creates_no_store_override_when_none_exists(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN)
    monkeypatch.setattr(settings, "LLM_WRITES_ENABLED", True)
    monkeypatch.setattr(settings, _KEY, False)
    with mock.patch.object(pilots_api.env_io, "write_setting", return_value="true"):
        resp = _put(_KEY, True)
    assert resp.status_code == 200, resp.text
    flags, _ = runtime_flags.load_store()
    assert _KEY not in flags


def test_llm_setting_store_sync_failure_does_not_fail_the_write(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN)
    monkeypatch.setattr(settings, "LLM_WRITES_ENABLED", True)
    monkeypatch.setattr(settings, _KEY, False)
    monkeypatch.setattr(
        runtime_flags_writer,
        "sync_override_after_env_write",
        mock.Mock(side_effect=RuntimeError("boom")),
    )
    with mock.patch.object(pilots_api.env_io, "write_setting", return_value="true"):
        resp = _put(_KEY, True)
    assert resp.status_code == 200, resp.text
    assert resp.json()["written"] == [_KEY]
