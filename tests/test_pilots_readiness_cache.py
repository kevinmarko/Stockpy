"""Tests for the 60 s TTL cache around pilots.readiness.readiness (C-4)."""
from __future__ import annotations

import threading
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from pilots import readiness
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))


def _ok_payload(n: int = 1, quality=None):
    freeze = {"available": True, "reason": None, "closed_pipeline_trades": n}
    if quality is not None:
        freeze["quality"] = quality
    return {"generated_at": f"t{n}", "freeze": freeze,
            "track_record": {"available": True, "reason": None, "days_elapsed": 3}}


@pytest.fixture(autouse=True)
def _fresh_cache():
    readiness.clear_cache()
    yield
    readiness.clear_cache()


@pytest.fixture
def clock(monkeypatch):
    state = {"t": 1000.0}
    monkeypatch.setattr(readiness.time, "monotonic", lambda: state["t"])
    return state


def _counting(monkeypatch, payloads):
    calls = []

    def fake(now=None):
        calls.append(1)
        return payloads[min(len(calls), len(payloads)) - 1]

    monkeypatch.setattr(readiness, "readiness", fake)
    return calls


def test_hit_within_ttl_computes_once(monkeypatch, clock):
    calls = _counting(monkeypatch, [_ok_payload(1), _ok_payload(2)])
    first = readiness.cached_readiness()
    clock["t"] += readiness.CACHE_TTL_SECONDS - 1
    second = readiness.cached_readiness()
    assert len(calls) == 1 and first == second == _ok_payload(1)


def test_miss_after_ttl_recomputes(monkeypatch, clock):
    calls = _counting(monkeypatch, [_ok_payload(1), _ok_payload(2)])
    readiness.cached_readiness()
    clock["t"] += readiness.CACHE_TTL_SECONDS + 1
    assert readiness.cached_readiness()["generated_at"] == "t2"
    assert len(calls) == 2


def test_ttl_is_sixty_seconds():
    assert readiness.CACHE_TTL_SECONDS == 60.0


def test_returned_payload_is_a_copy(monkeypatch, clock):
    _counting(monkeypatch, [_ok_payload(1)])
    readiness.cached_readiness()["freeze"]["closed_pipeline_trades"] = 999
    assert readiness.cached_readiness()["freeze"]["closed_pipeline_trades"] == 1


@pytest.mark.parametrize("bad", [
    {"generated_at": "x", "freeze": {"available": False, "reason": "r"},
     "track_record": {"available": True}},
    {"generated_at": "x", "freeze": {"available": True},
     "track_record": {"available": False, "reason": "r"}},
    _ok_payload(1, quality={"error": "bootstrap failed"}),
])
def test_unsuccessful_payload_is_not_cached(monkeypatch, clock, bad):
    calls = _counting(monkeypatch, [bad, _ok_payload(2)])
    assert readiness.cached_readiness() == bad
    assert readiness.cached_readiness()["generated_at"] == "t2"  # recomputed, not served stale
    assert len(calls) == 2
    readiness.cached_readiness()  # the successful one is now cached
    assert len(calls) == 2


def test_quality_without_error_key_is_cached(monkeypatch, clock):
    calls = _counting(monkeypatch, [_ok_payload(1, quality={"independence": {"effective_n": 12}})])
    readiness.cached_readiness()
    readiness.cached_readiness()
    assert len(calls) == 1


def test_clear_cache_forces_recompute(monkeypatch, clock):
    calls = _counting(monkeypatch, [_ok_payload(1), _ok_payload(2)])
    readiness.cached_readiness()
    readiness.clear_cache()
    assert readiness.cached_readiness()["generated_at"] == "t2" and len(calls) == 2


def test_readiness_with_injected_now_bypasses_cache(monkeypatch, clock):
    # the cache wraps only the default call; the uncached function is untouched
    from datetime import datetime, timezone

    monkeypatch.setattr(readiness, "freeze_status", lambda store=None: {"available": True})
    monkeypatch.setattr(readiness, "track_record_gate", lambda: {"available": True})
    out = readiness.readiness(now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert out["generated_at"].startswith("2026-01-01")
    readiness.cached_readiness()  # populates the cache with a different generated_at
    assert readiness.readiness(now=datetime(2026, 1, 1, tzinfo=timezone.utc))["generated_at"].startswith(
        "2026-01-01")


def test_concurrent_callers_share_one_cache_entry_safely(monkeypatch, clock):
    calls = _counting(monkeypatch, [_ok_payload(1)])
    readiness.cached_readiness()
    results = []
    threads = [threading.Thread(target=lambda: results.append(readiness.cached_readiness()))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1 and len(results) == 8 and all(r == _ok_payload(1) for r in results)


def test_route_uses_the_cache(monkeypatch, clock):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)
    calls = _counting(monkeypatch, [_ok_payload(1), _ok_payload(2)])
    a = client.get("/readiness").json()
    b = client.get("/readiness").json()
    assert a == b == _ok_payload(1) and len(calls) == 1


def test_route_still_200_when_uncached_helper_raises(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)
    monkeypatch.setattr(readiness, "readiness", mock.Mock(side_effect=RuntimeError("boom")))
    resp = client.get("/readiness")
    assert resp.status_code == 200
    assert resp.json()["freeze"]["available"] is False


def test_cache_is_registered_as_resettable():
    from tests._process_global_caches import RESETTABLE

    assert any(c.module == "pilots.readiness" and c.attr == "_cache" for c in RESETTABLE)


def test_readiness_cold_cache_is_single_flight_across_threads(monkeypatch):
    import threading
    import time as _t

    from pilots import readiness

    readiness.clear_cache()
    calls = []
    gate = threading.Event()

    def slow(now=None):
        calls.append(1)
        gate.wait(5)
        return {"generated_at": "t1",
                "freeze": {"available": True, "reason": None},
                "track_record": {"available": True, "reason": None}}

    monkeypatch.setattr(readiness, "readiness", slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(readiness.cached_readiness())) for _ in range(8)]
    for t in threads:
        t.start()
    deadline = _t.monotonic() + 5
    while not calls and _t.monotonic() < deadline:
        _t.sleep(0.01)
    _t.sleep(0.1)  # let the other threads reach the compute lock
    gate.set()
    for t in threads:
        t.join(10)
    readiness.clear_cache()
    assert len(calls) == 1 and len(results) == 8
    results[0]["freeze"]["x"] = 1  # private copies
    assert "x" not in results[1]["freeze"]
