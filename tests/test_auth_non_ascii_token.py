"""Regression: a non-ASCII bearer / query token must be rejected (401 / False),
not crash the auth guard with ``TypeError`` from ``hmac.compare_digest``
(docs/known_issues/api_auth_non_ascii_token_500_2026_11.md)."""

from __future__ import annotations

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from api import auth
from api.ws_api import _check_ws_token
from settings import settings

_app = FastAPI()


@_app.get("/r", dependencies=[Depends(auth.require_read_token)])
def _r():
    return {"ok": True}


@_app.get("/w", dependencies=[Depends(auth.require_write_token)])
def _w():
    return {"ok": True}


@_app.get("/s", dependencies=[Depends(auth.require_stream_token)])
def _s():
    return {"ok": True}


@_app.get("/c", dependencies=[Depends(auth.require_follow_command_token)])
def _c():
    return {"ok": True}


_client = TestClient(_app, client=("127.0.0.1", 50000), raise_server_exceptions=False)
_BAD = "Bearer été".encode("utf-8").decode("latin-1")  # what Starlette hands over


def test_non_ascii_bearer_is_401_on_every_guard(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "tok")
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", "tok")
    for path in ("/r", "/w", "/s", "/c"):
        resp = _client.get(path, headers={"Authorization": _BAD.encode("latin-1")})
        assert resp.status_code == 401, (path, resp.status_code)


def test_non_ascii_stream_query_token_is_401(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "tok")
    resp = _client.get("/s", params={"token": "é"})
    assert resp.status_code == 401


def test_matching_token_still_accepted(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "tok")
    resp = _client.get("/r", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 200


def test_tokens_match_never_raises():
    assert auth.tokens_match("é", "abc") is False
    assert auth.tokens_match(None, "abc") is False
    assert auth.tokens_match("abc", "abc") is True
    assert auth.tokens_match("é", "é") is True


def test_ws_token_check_rejects_non_ascii(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "tok")
    assert _check_ws_token("é", None, "127.0.0.1") is False
    assert _check_ws_token(None, "Bearer é", "127.0.0.1") is False
    assert _check_ws_token("tok", None, "127.0.0.1") is True
