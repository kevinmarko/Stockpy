"""Regression: /ws/chat/live rejects with accept-then-close 4003, like the
other WebSockets, not a pre-accept close (an HTTP 403 the browser sees as
1006 and retries) -- docs/known_issues/ws_live_chat_close_before_accept_2026_11.md."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api import ws_api


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(ws_api.live_chat_router)
    return TestClient(app, client=("127.0.0.1", 54321))


def _assert_visible_4003(client, path):
    with client.websocket_connect(path) as ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
    assert exc_info.value.code == ws_api.WS_AUTH_REJECTED_CODE == 4003


@pytest.mark.parametrize("query", ["", "?token=wrong-token"])
def test_unauthenticated_live_chat_sees_4003(client, monkeypatch, query):
    monkeypatch.setattr(ws_api.settings, "STATE_API_TOKEN", "secret-token-123")
    _assert_visible_4003(client, "/ws/chat/live" + query)


def test_disabled_live_chat_sees_4003(client, monkeypatch):
    monkeypatch.setattr(ws_api.settings, "STATE_API_TOKEN", "secret-token-123")
    monkeypatch.setattr(ws_api.settings, "GEMINI_LIVE_CHAT_ENABLED", False)
    _assert_visible_4003(client, "/ws/chat/live?token=secret-token-123")
