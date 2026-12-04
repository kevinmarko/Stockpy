"""FMP connection reuse (2026-12-04): ``data/fmp_client.py::_http_get`` keeps one
``requests.Session`` per thread so FMP requests stop opening a new TCP+TLS
connection each. Offline: ``requests.Session.request`` / ``HTTPAdapter.send``
are replaced, nothing touches the network."""
from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest
import requests

from data import fmp_client, fmp_usage
from data.fmp_client import FMPUnavailable, _fmp_get
from settings import settings


def _real_response(payload=b'[{"symbol": "AAPL", "price": 1.0}]', status=200) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = payload
    r.headers["Content-Type"] = "application/json"
    return r


@pytest.fixture(autouse=True)
def _key_and_clean_session(monkeypatch):
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key-abc123")
    monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    # requests.get must be the original for the session path to be taken.
    local = getattr(fmp_client, "_http_local", None)  # absent on the pre-change client
    if local is not None:
        assert requests.get is fmp_client._ORIGINAL_REQUESTS_GET
        local.__dict__.clear()
    yield
    if local is not None:
        local.__dict__.clear()


@pytest.fixture
def record_sessions(monkeypatch):
    seen = []

    def fake_request(self, method, url, **kwargs):
        assert kwargs.get("timeout") is not None
        seen.append(self)
        return _real_response()

    monkeypatch.setattr(requests.Session, "request", fake_request)
    return seen


def test_sequential_calls_in_one_thread_share_one_session(record_sessions):
    _fmp_get("quote", {"symbol": "AAPL"})
    _fmp_get("quote", {"symbol": "MSFT"})
    assert len(record_sessions) == 2
    assert record_sessions[0] is record_sessions[1]


def test_different_threads_get_different_sessions(record_sessions):
    def work():
        _fmp_get("quote", {"symbol": "AAPL"})
        _fmp_get("quote", {"symbol": "AAPL"})

    threads = [threading.Thread(target=work) for _ in range(2)]
    for t in threads:
        t.start()
        t.join()
    assert len(record_sessions) == 4
    assert record_sessions[0] is record_sessions[1]
    assert record_sessions[2] is record_sessions[3]
    assert record_sessions[0] is not record_sessions[2]


def test_session_pool_and_retries_are_configured():
    s = fmp_client._new_http_session()
    adapter = s.get_adapter("https://financialmodelingprep.com/x")
    assert adapter.max_retries.total == 0
    assert adapter._pool_connections == 1 and adapter._pool_maxsize == 2


def test_patched_requests_get_still_used_with_timeout(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append((url, timeout))
        return _real_response()

    monkeypatch.setattr(fmp_client.requests, "get", fake_get)
    monkeypatch.setattr(
        requests.Session, "request",
        lambda *a, **k: pytest.fail("session path must not run when requests.get is patched"),
    )
    assert _fmp_get("quote", {"symbol": "AAPL"})
    assert len(calls) == 1 and calls[0][1] is not None


def test_stale_keepalive_connection_is_replayed_once_on_a_fresh_session(monkeypatch):
    seen = []
    state = {"n": 0}

    def fake_request(self, method, url, **kwargs):
        seen.append(self)
        state["n"] += 1
        if state["n"] == 2:  # the pooled connection the server closed while idle
            raise requests.exceptions.ConnectionError("Connection aborted (RemoteDisconnected)")
        return _real_response()

    monkeypatch.setattr(requests.Session, "request", fake_request)
    _fmp_get("quote", {"symbol": "AAPL"})
    assert _fmp_get("quote", {"symbol": "MSFT"})  # succeeds despite the stale connection
    assert len(seen) == 3
    assert seen[2] is not seen[1]  # replayed on a fresh Session, not the dead one


def test_first_use_connection_error_is_not_replayed(monkeypatch):
    n = {"n": 0}

    def fake_request(self, method, url, **kwargs):
        n["n"] += 1
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(requests.Session, "request", fake_request)
    with pytest.raises(FMPUnavailable) as ei:
        _fmp_get("quote", {"symbol": "AAPL"})
    assert ei.value.kind == "transport"
    assert n["n"] == 1
    assert "test-key-abc123" not in str(ei.value)


def test_read_timeout_is_not_replayed(monkeypatch):
    n = {"n": 0}

    def fake_request(self, method, url, **kwargs):
        n["n"] += 1
        if n["n"] == 1:
            return _real_response()
        raise requests.exceptions.ReadTimeout("slow")

    monkeypatch.setattr(requests.Session, "request", fake_request)
    _fmp_get("quote", {"symbol": "AAPL"})
    with pytest.raises(FMPUnavailable):
        _fmp_get("quote", {"symbol": "AAPL"})
    assert n["n"] == 2


def test_metering_records_each_call_exactly_once(monkeypatch, record_sessions):
    rec = MagicMock()
    monkeypatch.setattr(fmp_usage, "record", rec)
    _fmp_get("quote", {"symbol": "AAPL"})
    _fmp_get("quote", {"symbol": "MSFT"})
    assert rec.call_count == 2
    assert all(c.kwargs.get("status") == 200 for c in rec.call_args_list)


def test_stale_replay_is_metered_once(monkeypatch):
    state = {"n": 0}

    def fake_request(self, method, url, **kwargs):
        state["n"] += 1
        if state["n"] == 2:
            raise requests.exceptions.ConnectionError("reset")
        return _real_response()

    monkeypatch.setattr(requests.Session, "request", fake_request)
    rec = MagicMock()
    monkeypatch.setattr(fmp_usage, "record", rec)
    _fmp_get("quote", {"symbol": "AAPL"})
    _fmp_get("quote", {"symbol": "MSFT"})
    assert rec.call_count == 2


def test_offline_guard_refuses_the_session_path():
    # No Session patch: the root offline guard (HTTPAdapter.send) must refuse a
    # non-loopback host, so the real session path cannot reach the network.
    s = fmp_client._new_http_session()
    with pytest.raises(requests.exceptions.ConnectionError, match="offline network guard"):
        s.get("https://financialmodelingprep.com/stable/quote", timeout=1.0)
    with pytest.raises(FMPUnavailable) as ei:
        _fmp_get("quote", {"symbol": "AAPL"})
    assert ei.value.kind == "transport"
