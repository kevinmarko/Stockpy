"""Idle-timeout coverage for ``api/ws_api.py::ws_live_chat_endpoint``.

Before 2026-11-20 ``client_to_gemini()`` awaited ``websocket.receive_text()``
with no bound, so an idle client held the handler (and its Gemini Live socket)
forever. See docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md.
"""
from __future__ import annotations

import asyncio
import sys
import types as _pytypes
from contextlib import asynccontextmanager

import pytest

import api.ws_api as ws_api


class _SilentSocket:
    """Fake WebSocket whose client never sends anything."""

    headers: dict = {}
    client = None

    def __init__(self) -> None:
        self.accepted = False
        self.sent: list[dict] = []
        self.closed: list[tuple] = []

    async def accept(self):
        self.accepted = True

    async def send_json(self, payload):
        self.sent.append(payload)

    async def receive_text(self):
        await asyncio.sleep(3600)  # idle client: never delivers a frame

    async def close(self, code: int = 1000, reason: str | None = None):
        self.closed.append((code, reason))


class _FakeSession:
    async def receive(self):
        await asyncio.sleep(3600)  # Gemini side also silent
        yield  # pragma: no cover - makes this an async generator


class _FakeClient:
    def __init__(self, *args, **kwargs):
        @asynccontextmanager
        async def _connect(model=None, config=None):
            yield _FakeSession()

        self.aio = _pytypes.SimpleNamespace(live=_pytypes.SimpleNamespace(connect=_connect))


@pytest.fixture
def _wired(monkeypatch):
    from google import genai

    monkeypatch.setattr(ws_api, "_check_ws_token", lambda *a, **k: True)
    monkeypatch.setattr(ws_api.settings, "GEMINI_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(ws_api.settings, "AI_GENERATION_API_ENABLED", True, raising=False)
    monkeypatch.setattr(ws_api.settings, "GEMINI_LIVE_CHAT_ENABLED", True, raising=False)
    monkeypatch.setattr(genai, "Client", _FakeClient)
    monkeypatch.setitem(sys.modules, "api.data_api", _pytypes.SimpleNamespace(_CHAT_TOOLS=[]))


def test_idle_client_is_closed_after_the_bound(_wired, monkeypatch):
    monkeypatch.setattr(ws_api, "WS_LIVE_CHAT_IDLE_TIMEOUT_SECONDS", 0.2, raising=False)
    sock = _SilentSocket()

    async def _drive():
        # Outer guard: on the unbounded code the handler never returns.
        await asyncio.wait_for(ws_api.ws_live_chat_endpoint(sock, token=None), timeout=5)

    asyncio.run(_drive())

    assert sock.accepted
    assert len(sock.closed) == 1
    code, reason = sock.closed[0]
    assert code == 1000
    assert reason and "idle" in reason.lower()
