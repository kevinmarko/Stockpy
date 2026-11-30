"""Audit group D (w253): a failed refresh login is not reported as success.

``fetch_account_snapshot(force=True)`` swallowed a login failure (an
``EOFError`` from an ``input()`` challenge included) and returned the cached
snapshot, so the isolated worker emitted ``ok: True`` and ran the orders ingest.
Everything is mocked: no login, no network, no real session file.
"""
import os

import pytest

from data import robinhood_login_worker as worker
from data import robinhood_portfolio as rp


class _Sentinel:
    """Stands in for a cached AccountSnapshot."""

    def age_hours(self):
        return 99.0


@pytest.fixture
def stale_cache(monkeypatch):
    snap = _Sentinel()
    monkeypatch.setattr(rp, "_read_cache", lambda: snap)

    class _Store:
        def latest_account_snapshot(self, **_k):
            return None

    monkeypatch.setattr("data.historical_store.HistoricalStore", _Store)
    return snap


def _failing_login(exc):
    def _boom():
        raise exc
    return _boom


def test_default_still_degrades_to_the_cached_snapshot(monkeypatch, stale_cache):
    monkeypatch.setattr(rp, "_fetch_live_snapshot", _failing_login(EOFError()))
    assert rp.fetch_account_snapshot(force=True) is stale_cache


@pytest.mark.parametrize("exc", [EOFError(), RuntimeError("login failed")])
def test_allow_stale_fallback_false_reraises(monkeypatch, stale_cache, exc):
    monkeypatch.setattr(rp, "_fetch_live_snapshot", _failing_login(exc))
    with pytest.raises(type(exc)):
        rp.fetch_account_snapshot(force=True, allow_stale_fallback=False)


def _run_refresh(monkeypatch):
    monkeypatch.setenv("RH_LOGIN_WORKER", "0")   # _run sets it to "1"; monkeypatch restores it
    monkeypatch.setattr("settings.settings.RH_USERNAME", "u")
    monkeypatch.setattr("settings.settings.RH_PASSWORD", "p")
    ingests = []
    monkeypatch.setattr(worker, "_ingest_orders_best_effort", lambda emit: ingests.append(1))
    creds_r, creds_w = os.pipe()
    os.write(creds_w, b"\n")
    os.close(creds_w)
    events = []
    rc = worker._run("refresh", creds_r, events.append)
    return rc, events, ingests


def test_worker_reports_challenge_unsupported_not_ok(monkeypatch, stale_cache):
    monkeypatch.setattr(rp, "_fetch_live_snapshot", _failing_login(EOFError()))
    rc, events, ingests = _run_refresh(monkeypatch)
    results = [e for e in events if e.get("event") == "result"]
    assert rc == 3
    assert results == [{"event": "result", "ok": False, "code": "challenge_unsupported"}]
    assert ingests == []


def test_worker_reports_auth_failed_not_ok(monkeypatch, stale_cache):
    monkeypatch.setattr(rp, "_fetch_live_snapshot", _failing_login(RuntimeError("nope")))
    rc, events, ingests = _run_refresh(monkeypatch)
    results = [e for e in events if e.get("event") == "result"]
    assert rc == 4
    assert results[0]["ok"] is False and results[0]["code"] == "auth_failed"
    assert ingests == []


def test_worker_success_path_unchanged(monkeypatch, stale_cache):
    monkeypatch.setattr(rp, "_fetch_live_snapshot", lambda: _Sentinel())
    monkeypatch.setattr(rp, "_write_cache", lambda s: None)
    monkeypatch.setattr("data.historical_store.HistoricalStore",
                        type("S", (), {"save_account_snapshot": lambda self, s: None}))
    rc, events, ingests = _run_refresh(monkeypatch)
    assert rc == 0 and events[-1] == {"event": "result", "ok": True}
    assert ingests == [1]
