"""Review fixes (2026-12-20): the GDELT request timeout is clamped to the
caller's deadline, GDELT reuses one keep-alive Session per thread, and the
Student-t Monte Carlo shadow refuses a nu pinned at arch's 2.05 bound.
Offline: Session.get is replaced, nothing touches the network."""
from __future__ import annotations

import time

import pytest
import requests

from data import sentiment_sources as ss
from forecasting_engine import ForecastingEngine


def test_timeout_unchanged_without_deadline():
    assert ss._gdelt_timeout_within_deadline((20.0, 20.0), None) == (20.0, 20.0)


def test_read_timeout_clamped_to_time_left():
    connect, read = ss._gdelt_timeout_within_deadline((20.0, 20.0), time.monotonic() + 25.0)
    assert connect == 20.0 and 0.001 <= read <= 5.0


def test_request_not_started_when_less_than_connect_left():
    with pytest.raises(ss.GDELTDeadlineReached):
        ss._gdelt_timeout_within_deadline((20.0, 20.0), time.monotonic() + 5.0)


def test_session_reused_per_thread(monkeypatch):
    ss._gdelt_http_local.__dict__.clear()
    sessions = []

    def fake_get(self, url, params=None, timeout=None):
        sessions.append(self)
        r = requests.Response()
        r.status_code = 200
        return r

    monkeypatch.setattr(requests.Session, "get", fake_get)
    ss._gdelt_http_get({"q": "a"}, (1.0, 1.0))
    ss._gdelt_http_get({"q": "b"}, (1.0, 1.0))
    assert len(sessions) == 2 and sessions[0] is sessions[1]
    ss._gdelt_http_local.__dict__.clear()


def test_patched_requests_get_still_sees_the_call(monkeypatch):
    calls = []
    monkeypatch.setattr(ss.requests, "get", lambda *a, **k: calls.append(k) or "resp")
    assert ss._gdelt_http_get({"q": "a"}, (1.0, 2.0)) == "resp"
    assert calls and calls[0]["timeout"] == (1.0, 2.0)


@pytest.mark.parametrize("nu", [2.05, 2.0500000000157312, 2.0500009])
def test_t_shadow_refuses_nu_pinned_at_bound(nu):
    assert ForecastingEngine()._mc_student_t_band(100.0, 0.0, 0.02, nu, 10) is None


def test_t_shadow_accepts_a_real_nu():
    assert ForecastingEngine()._mc_student_t_band(100.0, 0.0, 0.02, 5.0, 10) is not None


# --- batch review 31 ---

def test_stale_session_replay_past_the_deadline_raises_instead_of_a_second_request(monkeypatch):
    ss._gdelt_http_local.__dict__.clear()
    gets = []

    def fake_get(self, url, params=None, timeout=None):
        gets.append(timeout)
        raise requests.exceptions.ConnectionError("pooled connection closed")

    monkeypatch.setattr(requests.Session, "get", fake_get)
    ss._gdelt_http_local.session = requests.Session()  # a reused (pooled) session
    try:
        with pytest.raises(ss.GDELTDeadlineReached):
            ss._gdelt_http_get({"q": "a"}, (1.0, 1.0), time.monotonic() - 1.0)
        assert len(gets) == 1  # no replay was issued
    finally:
        ss._gdelt_http_local.__dict__.clear()


class _Resp429:
    status_code = 429
    headers = {"Retry-After": "10"}


def _admitted_call(monkeypatch, http_get, deadline, timeout=(5.0, 5.0)):
    failures, sleeps = [], []
    monkeypatch.setattr(ss, "_gdelt_throttle", lambda *a, **k: None)
    monkeypatch.setattr(ss, "_gdelt_http_get", http_get)
    monkeypatch.setattr(ss, "_gdelt_note_failure", lambda *a, **k: failures.append(1))
    monkeypatch.setattr(ss, "_gdelt_in_cooldown", lambda *a, **k: False)
    monkeypatch.setattr(ss.time, "sleep", lambda s: sleeps.append(s))
    with pytest.raises(ss.GDELTDeadlineReached):
        ss._gdelt_get_admitted({"q": "a"}, timeout, deadline, 0.0, 2, 1.0, 3, 300.0, 2.0, 3600.0)
    return failures, sleeps


def test_a_deadline_raised_by_the_http_helper_is_not_counted_as_a_breaker_failure(monkeypatch):
    def boom(params, timeout, deadline=None):
        raise ss.GDELTDeadlineReached("out of time")

    failures, _ = _admitted_call(monkeypatch, boom, time.monotonic() + 100.0)
    assert failures == []


def test_a_429_wait_that_leaves_no_room_for_the_next_connect_does_not_sleep(monkeypatch):
    # Retry-After 10 s fits before a deadline 12 s out, but 10 + the 5 s connect timeout does not.
    failures, sleeps = _admitted_call(monkeypatch, lambda p, t, d=None: _Resp429(), time.monotonic() + 12.0)
    assert sleeps == []
