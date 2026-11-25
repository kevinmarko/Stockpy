"""
tests/test_pilots_api_macro_gate_store_sync.py
==============================================
Regression test for ``PUT /observability/macro-gate`` (api/pilots_api.py)
leaving a stored runtime-flags override of ``MACRO_REGIME_GATE_ENABLED`` in
force (2026-11-25).

Precedence is shell env > runtime-flags store > ``.env``. The toggle wrote
``.env`` only, so after the gate was turned OFF through the Feature Flags
editor (a store override), turning it back ON here returned 200 while the
stored ``false`` kept the recession/credit BUY veto bypassed. See
docs/known_issues/macro_gate_toggle_ignores_runtime_flags_override_2026_11.md.

The store is the per-test temp file from the root conftest's
``_isolate_runtime_flags_store_in_tests``; ``env_io.write_setting`` is mocked
so the real ``.env`` is never written.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
import runtime_flags
import runtime_flags_writer
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))
_CMD_TOKEN = "cmd-tok"
_KEY = "MACRO_REGIME_GATE_ENABLED"


@pytest.fixture(autouse=True)
def _writable(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN)
    monkeypatch.setattr(settings, "MACRO_GATE_WRITES_ENABLED", True)


def _put(enabled: bool):
    with mock.patch.object(pilots_api.env_io, "write_setting") as w:
        resp = client.put(
            "/observability/macro-gate",
            json={"enabled": enabled, "reason": "test"},
            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
        )
    w.assert_called_once_with(_KEY, enabled)
    return resp


def test_reenabling_rewrites_a_stored_false_override(monkeypatch):
    monkeypatch.setattr(settings, _KEY, True)
    # The gate was turned off earlier through the Feature Flags editor ...
    seeded = runtime_flags_writer.write_override(_KEY, False, actor="test:seed")
    assert seeded.ok, seeded.reason
    assert runtime_flags.load_store()[0][_KEY] is False

    # ... and is now turned back ON from the Observability toggle.
    resp = _put(True)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["store_override_synced"] is True
    assert body["store_conflict"] is None

    flags, error = runtime_flags.load_store()
    assert error is None
    # Before the fix the store still said False and won over .env.
    assert flags[_KEY] is True
    assert settings.MACRO_REGIME_GATE_ENABLED is True


def test_no_stored_override_leaves_the_store_untouched():
    resp = _put(False)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["store_override_synced"] is False
    assert body["store_conflict"] is None
    assert _KEY not in runtime_flags.load_store()[0]


def test_refused_store_write_is_reported_not_a_success(monkeypatch):
    refused = SimpleNamespace(ok=False, reason="store is read-only", applied_value=None)
    monkeypatch.setattr(runtime_flags_writer, "sync_override_after_env_write",
                        mock.Mock(return_value=refused))
    resp = _put(True)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is False
    assert body["store_conflict"] == "store is read-only"
    assert "still wins" in body["note"]


def test_sync_exception_is_a_conflict_never_a_500(monkeypatch):
    monkeypatch.setattr(runtime_flags_writer, "sync_override_after_env_write",
                        mock.Mock(side_effect=RuntimeError("boom")))
    resp = _put(True)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is False and "RuntimeError" in body["store_conflict"]
    assert body["written"] == [_KEY]
