"""GDELT dead-host state: escalates across hourly cycles, survives restarts,
and a skipped request costs nothing (data/sentiment_sources.py).

Live evidence 2026-12-04 (docs/known_issues/gdelt_persistent_429_cycle_budget_2026_12.md):
GDELT answered nothing since 2026-11-23, yet every hourly daemon cycle spent
the whole 60 s ingestion budget on it, because the breaker's deadline and
escalation level lived only in memory and a daemon restart forgot a dead host.
The state is now mirrored to ``OUTPUT_DIR/gdelt_cooldown_state.json``.

No real network, no real sleeps in the limiter tests: ``requests.get`` is
patched and the module's ``time`` is a fake clock (a ``restart`` is
``reset_gdelt_rate_limiter(keep_persisted=True)``: in-memory state gone, file
kept). The state file is redirected per test by the root conftest.
"""
from __future__ import annotations

import json
import threading
import time as real_time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from data import sentiment_sources as ss
from data.sentiment_sources import (
    GDELTCooldownOpen,
    _gdelt_get,
    reset_gdelt_rate_limiter,
)
from settings import settings

HOUR = 3600.0
EPOCH0 = 1_800_000_000.0
SINCE = datetime(2026, 11, 1, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _timeout(*_a, **_k):
    raise requests.exceptions.ReadTimeout("read timed out")


def _resp(status: int) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.json.return_value = {"articles": []}
    resp.raise_for_status = MagicMock()
    return resp


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr("data.sentiment_sources.time", fake)
    monkeypatch.setattr("data.cross_process_throttle.time", fake)
    monkeypatch.setattr(
        ss, "_gdelt_wall_time", lambda: EPOCH0 + (fake.now - 1000.0), raising=False
    )
    monkeypatch.setattr(settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_THRESHOLD", 3)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_SECONDS", 300.0)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_BACKOFF_FACTOR", 2.0, raising=False)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_MAX_SECONDS", 21600.0, raising=False)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_CLEAR_SUCCESSES", 2)
    reset_gdelt_rate_limiter()
    yield fake
    reset_gdelt_rate_limiter()


def _restart() -> None:
    """A daemon restart: in-memory limiter state gone, state file kept."""
    try:
        reset_gdelt_rate_limiter(keep_persisted=True)
    except TypeError:
        # A limiter with no persisted state (origin/main): a restart simply
        # loses everything. Lets the fail-first run fail on behaviour.
        reset_gdelt_rate_limiter()


def _cycle(n_calls: int, side_effect=_timeout) -> tuple:
    """One simulated cycle: ``n_calls`` GDELT requests. Returns (requests
    issued, calls skipped by the breaker)."""
    skipped = 0
    with patch("data.sentiment_sources.requests.get", side_effect=side_effect) as get:
        for i in range(n_calls):
            try:
                _gdelt_get({"query": f"S{i}"})
            except GDELTCooldownOpen:
                skipped += 1
            except requests.exceptions.RequestException:
                pass
    return get.call_count, skipped


def _state_file():
    return ss._gdelt_cooldown_state_path()


def _remaining(clock) -> float:
    return ss._gdelt_cooldown_until - clock.now


class TestEscalationAcrossRestarts:
    def test_dead_host_with_a_restart_each_cycle_still_escalates_toward_the_cap(self, clock):
        total_issued = 0
        trips_seen = []
        for _ in range(48):  # two days of hourly cycles, a restart before each
            issued, _skipped = _cycle(10)
            total_issued += issued
            trips_seen.append(ss._gdelt_cooldown_trips)
            clock.now += HOUR
            _restart()
        assert max(trips_seen) >= 8
        # Escalation level only ever goes up while the host stays dead.
        assert trips_seen == sorted(trips_seen)
        # 3 requests to discover the outage, then one probe per cooldown expiry
        # (12 of them in 48 h at 300 -> 21600 s): never 3 per cycle (144).
        assert total_issued <= 16

    def test_cooldown_lengths_double_across_restarts_then_hold_at_the_cap(self, clock):
        _cycle(10)
        lengths = [_remaining(clock)]
        for _ in range(12):
            clock.now += 21600.0 + 1.0  # past any cooldown: the next call is the probe
            _restart()
            issued, _ = _cycle(10)
            assert issued == 1  # exactly one probe, the other nine skipped
            lengths.append(_remaining(clock))
        assert lengths[:8] == [300, 600, 1200, 2400, 4800, 9600, 19200, 21600]
        assert set(lengths[7:]) == {21600.0}

    def test_restart_inside_the_cooldown_keeps_it_open_with_no_request(self, clock):
        _cycle(10)
        assert _remaining(clock) == 300.0
        clock.now += 100.0
        _restart()
        issued, skipped = _cycle(10)
        assert issued == 0 and skipped == 10
        assert _remaining(clock) == pytest.approx(200.0)

    def test_restart_after_expiry_is_on_probation_with_one_probe(self, clock):
        _cycle(10)
        clock.now += HOUR
        _restart()
        issued, skipped = _cycle(10)
        assert (issued, skipped) == (1, 9)
        assert ss._gdelt_cooldown_trips == 2  # not back to the base level

    def test_concurrent_burst_after_restart_is_one_probe(self, clock):
        _cycle(10)
        clock.now += HOUR
        _restart()
        # a second restart in the same hour must not lose it either
        _restart()
        issued, _ = _cycle(5)
        assert issued == 1


class TestSuccessResetsPersistedState:
    def test_two_successes_clear_state_and_delete_the_file(self, clock):
        _cycle(10)
        assert _state_file().exists()
        clock.now += HOUR
        _restart()
        issued, _ = _cycle(2, side_effect=lambda *a, **k: _resp(200))
        assert issued == 2
        assert ss._gdelt_cooldown_until == 0.0
        assert not _state_file().exists()
        _restart()
        # fully trusted again: a restart does not bring the old backoff back
        assert ss._gdelt_cooldown_trips == 0
        issued, _ = _cycle(10)
        assert issued == 3 and _remaining(clock) == 300.0

    def test_one_success_on_probation_keeps_the_file_and_level(self, clock):
        _cycle(10)
        clock.now += HOUR
        _restart()
        issued, _ = _cycle(1, side_effect=lambda *a, **k: _resp(200))
        assert issued == 1
        assert _state_file().exists()
        assert ss._gdelt_cooldown_trips == 1

    def test_state_file_content_and_atomic_write(self, clock):
        _cycle(10)
        data = json.loads(_state_file().read_text())
        assert data["version"] == 1
        assert data["trips"] == 1
        assert data["cooldown_until_epoch"] == pytest.approx(EPOCH0 + 300.0)
        leftovers = [p.name for p in _state_file().parent.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []


class TestFailOpen:
    @pytest.mark.parametrize(
        "content",
        [
            b"",
            b"{not json",
            b"\xff\xfe\x00garbage",
            b"[1, 2, 3]",
            b'{"version": 99, "cooldown_until_epoch": 1, "trips": 3}',
            b'{"version": 1, "cooldown_until_epoch": "soon", "trips": 3}',
            b'{"version": 1, "cooldown_until_epoch": NaN, "trips": 3}',
            b'{"version": 1, "cooldown_until_epoch": 1800000300, "trips": -4}',
            b'{"version": 1, "cooldown_until_epoch": 1800000300, "trips": 0}',
            b'{"version": 1, "trips": 3}',
        ],
    )
    def test_corrupt_file_behaves_as_today_and_is_replaced(self, clock, content):
        _state_file().parent.mkdir(parents=True, exist_ok=True)
        _state_file().write_bytes(content)
        _restart()
        issued, _ = _cycle(10)
        assert issued == 3  # in-memory default: threshold failures, then skips
        assert _remaining(clock) == 300.0
        data = json.loads(_state_file().read_text())  # healed by the next trip
        assert data["version"] == 1 and data["trips"] == 1

    def test_missing_file_behaves_as_today(self, clock):
        assert not _state_file().exists()
        _restart()
        issued, _ = _cycle(10)
        assert issued == 3
        assert _state_file().exists()

    def test_unwritable_state_path_never_crashes_and_still_escalates_in_memory(
        self, clock, monkeypatch, tmp_path
    ):
        blocker = tmp_path / "a_file"
        blocker.write_text("x")
        monkeypatch.setattr(ss, "_gdelt_cooldown_state_path_override", blocker / "state.json")
        _cycle(10)
        assert ss._gdelt_cooldown_trips == 1
        clock.now += HOUR  # same process: no restart
        issued, _ = _cycle(10)
        assert issued == 1 and ss._gdelt_cooldown_trips == 2
        assert not (blocker / "state.json").exists()

    def test_clock_skewed_far_future_deadline_is_capped(self, clock):
        _state_file().parent.mkdir(parents=True, exist_ok=True)
        _state_file().write_text(json.dumps({
            "version": 1, "cooldown_until_epoch": EPOCH0 + 10 * 365 * 86400.0,
            "trips": 5, "consecutive_failures": 9,
        }))
        _restart()
        issued, skipped = _cycle(3)
        assert (issued, skipped) == (0, 3)
        assert _remaining(clock) <= 21600.0

    def test_breaker_switched_off_ignores_the_file(self, clock, monkeypatch):
        _cycle(10)
        monkeypatch.setattr(settings, "GDELT_COOLDOWN_THRESHOLD", 0)
        _restart()
        issued, skipped = _cycle(5)
        assert (issued, skipped) == (5, 0)

    def test_default_path_is_under_output_dir(self, monkeypatch):
        monkeypatch.setattr(ss, "_gdelt_cooldown_state_path_override", None)
        path = ss._gdelt_cooldown_state_path()
        assert path.name == "gdelt_cooldown_state.json"
        assert path.parent == type(path)(str(settings.OUTPUT_DIR))


class TestBothConsumersHonourIt:
    def test_volume_source_skips_after_a_restart_into_a_dead_host(self, clock):
        _cycle(10)
        clock.now += 60.0
        _restart()
        with patch("data.sentiment_sources.requests.get", side_effect=_timeout) as get:
            assert ss.GDELTVolumeSource().fetch_daily_counts("sector", SINCE) == {}
        get.assert_not_called()

    def test_article_source_skips_after_a_restart_into_a_dead_host(self, clock):
        _cycle(10)
        clock.now += 60.0
        _restart()
        with patch("data.sentiment_sources.requests.get", side_effect=_timeout) as get:
            assert ss.GDELTSource().fetch("AAPL", SINCE) == []
        get.assert_not_called()

    def test_volume_source_failure_trips_the_shared_persisted_state(self, clock):
        with patch("data.sentiment_sources.requests.get", side_effect=_timeout):
            for _ in range(3):
                ss.GDELTVolumeSource().fetch_daily_counts("sector", SINCE)
        assert json.loads(_state_file().read_text())["trips"] == 1
        _restart()
        with patch("data.sentiment_sources.requests.get", side_effect=_timeout) as get:
            assert ss.GDELTSource().fetch("AAPL", SINCE) == []
        get.assert_not_called()


class TestSkippedRequestCostsNothing:
    def test_in_cooldown_check_does_not_wait_behind_a_throttle_sleep(self, monkeypatch):
        with ss._gdelt_state_lock:
            ss._gdelt_cooldown_until = real_time.monotonic() + 300.0
        ss._gdelt_last_request_time = real_time.monotonic()
        monkeypatch.setattr("data.cross_process_throttle.wait_turn", lambda *a, **k: None)
        sleeper = threading.Thread(target=ss._gdelt_throttle, args=(0.8,))
        sleeper.start()
        try:
            real_time.sleep(0.1)  # the sleeper now holds the throttle lock
            t0 = real_time.perf_counter()
            assert ss._gdelt_in_cooldown() is True
            assert real_time.perf_counter() - t0 < 0.3
        finally:
            sleeper.join()

    def test_a_waiting_caller_rechecks_the_breaker_once_it_has_its_slot(
        self, clock, monkeypatch
    ):
        monkeypatch.setattr(settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 1.0)

        def other_thread_trips_the_breaker(*_a, **_k):
            ss._gdelt_note_failure(1, 300.0, 2.0, 21600.0)

        monkeypatch.setattr(
            "data.cross_process_throttle.wait_turn", other_thread_trips_the_breaker
        )
        with patch("data.sentiment_sources.requests.get", side_effect=_timeout) as get:
            with pytest.raises(GDELTCooldownOpen):
                _gdelt_get({"query": "A"})
        get.assert_not_called()

    def test_throttle_does_not_sleep_for_a_caller_the_breaker_would_refuse(self, clock):
        with ss._gdelt_state_lock:
            ss._gdelt_cooldown_until = clock.now + 300.0
        ss._gdelt_last_request_time = clock.now
        with pytest.raises(GDELTCooldownOpen):
            ss._gdelt_throttle(5.0, skip_if_tripped=True)
        assert clock.sleeps == []

    def test_probation_probe_is_one_request_with_no_retry_sleep(self, clock, monkeypatch):
        # Pin (also true before this change): a probe is bounded by one
        # (connect, read) timeout, never a retry-backoff sleep on top.
        monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 2)
        monkeypatch.setattr(settings, "GDELT_RETRY_BACKOFF_SECONDS", 5.0)
        monkeypatch.setattr(settings, "GDELT_REQUEST_TIMEOUT_SECONDS", 5.0)
        _cycle(10)
        clock.now += HOUR
        _restart()
        clock.sleeps.clear()
        with patch(
            "data.sentiment_sources.requests.get", side_effect=lambda *a, **k: _resp(429)
        ) as get:
            with pytest.raises(ss.GDELTUnavailable):
                _gdelt_get({"query": "probe"})
        assert get.call_count == 1
        assert get.call_args.kwargs["timeout"] == (ss._GDELT_CONNECT_TIMEOUT_SECONDS, 5.0)
        assert clock.sleeps == []
