"""Regression: with no execution_queue.json, GET /execution-queue reports the
live kill switch and the configured mode / per-order cap, not a hard-coded
"inactive / off / $0" (docs/known_issues/execution_queue_empty_branch_fabricated_state_2026_11.md)."""

from __future__ import annotations

from unittest import mock

from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))


def _get():
    with mock.patch.object(pilots_api.execution_panel, "read_execution_queue", return_value=None):
        resp = client.get("/execution-queue")
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_active_kill_switch_reported_with_no_queue(monkeypatch):
    monkeypatch.setattr(settings, "ROBINHOOD_EXECUTION_MODE", "review")
    monkeypatch.setattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 50.0)
    ks = mock.Mock()
    ks.is_active.return_value = True
    monkeypatch.setattr(pilots_api, "GlobalKillSwitch", mock.Mock(return_value=ks))
    body = _get()
    assert body["kill_switch_active"] is True
    assert body["mode"] == "review"
    assert body["max_notional_per_order"] == 50.0
    assert body["intents"] == [] and body["reason"]


def test_unreadable_kill_switch_reads_active(monkeypatch):
    monkeypatch.setattr(pilots_api, "GlobalKillSwitch", mock.Mock(side_effect=OSError("disk")))
    assert _get()["kill_switch_active"] is True


def test_inactive_kill_switch_reported_inactive(monkeypatch):
    ks = mock.Mock()
    ks.is_active.return_value = False
    monkeypatch.setattr(pilots_api, "GlobalKillSwitch", mock.Mock(return_value=ks))
    assert _get()["kill_switch_active"] is False
