"""Per-host failure cooldown that outlives one cycle (data/sentiment_sources.py).

2026-12-03 live log: every hourly daemon cycle paid a GDELT read timeout (and
Yahoo RSS 429s) at hosts that had failed the cycle before, because the fixed
300 s cooldown had always expired by the next cycle. The cooldown now escalates
(``base * factor**(n-1)`` capped) and one probe request goes out per expiry.

No real network, no real sleeps: ``requests.get`` is patched and the module's
``time`` is a fake clock.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from data import sentiment_sources as ss
from data.sentiment_sources import (
    GDELTCooldownOpen,
    GDELTUnavailable,
    _gdelt_get,
    reset_gdelt_rate_limiter,
)
from settings import settings

HOUR = 3600.0
SINCE = datetime(2020, 1, 1, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _ok() -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {}
    resp.json.return_value = {"articles": []}
    resp.raise_for_status = MagicMock()
    return resp


def _timeout(*_a, **_k):
    raise requests.exceptions.ReadTimeout("read timed out")


@pytest.fixture
def clock(monkeypatch, tmp_path):
    fake = FakeClock()
    monkeypatch.setattr("data.sentiment_sources._gdelt_throttle_state_path_override",
                        tmp_path / "gdelt.state")
    monkeypatch.setattr("data.sentiment_sources.time", fake)
    monkeypatch.setattr("data.cross_process_throttle.time", fake)
    monkeypatch.setattr(settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_THRESHOLD", 3)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_SECONDS", 300.0)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_BACKOFF_FACTOR", 2.0, raising=False)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_MAX_SECONDS", 21600.0, raising=False)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_CLEAR_SUCCESSES", 2)
    monkeypatch.setattr(settings, "YAHOO_RSS_COOLDOWN_BACKOFF_FACTOR", 2.0, raising=False)
    monkeypatch.setattr(settings, "YAHOO_RSS_COOLDOWN_MAX_SECONDS", 21600.0, raising=False)
    reset_gdelt_rate_limiter()
    ss.reset_yahoo_rss_limiter()
    yield fake
    reset_gdelt_rate_limiter()
    ss.reset_yahoo_rss_limiter()


def _cycle(n_calls: int) -> tuple:
    """One simulated cycle: ``n_calls`` GDELT requests against a dead host.
    Returns (requests issued, calls skipped by the breaker)."""
    skipped = 0
    with patch("data.sentiment_sources.requests.get", side_effect=_timeout) as get:
        for i in range(n_calls):
            try:
                _gdelt_get({"query": f"S{i}"})
            except GDELTCooldownOpen:
                skipped += 1
            except requests.exceptions.ReadTimeout:
                pass
    return get.call_count, skipped


def _remaining(clock) -> float:
    return ss._gdelt_cooldown_until - clock.now


class TestBackoffArithmetic:
    def test_doubles_then_caps(self):
        seq = [ss._backoff_cooldown_seconds(300, 2.0, 5000, n) for n in range(1, 8)]
        assert seq == [300, 600, 1200, 2400, 4800, 5000, 5000]

    def test_factor_one_is_fixed(self):
        assert [ss._backoff_cooldown_seconds(300, 1.0, 21600, n) for n in (1, 5, 50)] == [300] * 3

    def test_factor_below_one_never_shrinks(self):
        assert ss._backoff_cooldown_seconds(300, 0.5, 21600, 4) == 300

    def test_huge_streak_does_not_overflow(self):
        assert ss._backoff_cooldown_seconds(300, 10.0, 21600, 10_000) == 21600

    def test_cap_below_base_keeps_the_base(self):
        assert ss._backoff_cooldown_seconds(300, 2.0, 10, 3) == 300

    @pytest.mark.parametrize("base", [0.0, -5.0, math.nan, math.inf])
    def test_unusable_base_means_no_cooldown(self, base):
        assert ss._backoff_cooldown_seconds(base, 2.0, 21600, 3) == 0.0


class TestGdeltAcrossCycles:
    def test_dead_host_costs_one_probe_in_the_next_cycle_not_three_timeouts(self, clock):
        issued, _ = _cycle(10)
        assert issued == 3  # cycle 1 discovers the outage: threshold failures
        clock.now += HOUR
        issued, skipped = _cycle(10)
        assert issued == 1  # one probe, everything else skipped
        assert skipped == 9

    def test_probe_failure_escalates_the_cooldown(self, clock):
        _cycle(3)
        assert _remaining(clock) == pytest.approx(300.0)
        durations = []
        for _ in range(3):
            clock.now += _remaining(clock) + 1.0  # cooldown just expired
            issued, _ = _cycle(5)
            assert issued == 1
            durations.append(_remaining(clock))
        assert durations == pytest.approx([600.0, 1200.0, 2400.0])

    def test_skipped_inside_the_cooldown_across_an_hourly_gap(self, clock):
        # After four failed probes the cooldown is 4800 s: the cycle one hour
        # later is still inside it and makes ZERO requests.
        _cycle(3)
        for _ in range(4):
            clock.now += _remaining(clock) + 1.0
            _cycle(2)
        assert _remaining(clock) == pytest.approx(4800.0)
        clock.now += HOUR
        issued, skipped = _cycle(10)
        assert (issued, skipped) == (0, 10)

    def test_cooldown_is_capped(self, clock, monkeypatch):
        monkeypatch.setattr(settings, "GDELT_COOLDOWN_MAX_SECONDS", 1000.0, raising=False)
        _cycle(3)
        seen = []
        for _ in range(5):
            clock.now += _remaining(clock) + 1.0
            _cycle(2)
            seen.append(_remaining(clock))
        assert seen == pytest.approx([600.0, 1000.0, 1000.0, 1000.0, 1000.0])

    def test_default_cap_is_six_hours(self, clock):
        _cycle(3)
        for _ in range(12):
            clock.now += _remaining(clock) + 1.0
            _cycle(1)
        assert _remaining(clock) == pytest.approx(6 * HOUR)

    def test_success_resets_the_streak(self, clock):
        _cycle(3)
        clock.now += _remaining(clock) + 1.0
        _cycle(1)  # probe fails: escalation level 2
        assert ss._gdelt_cooldown_trips == 2
        clock.now += _remaining(clock) + 1.0
        with patch("data.sentiment_sources.requests.get", return_value=_ok()):
            _gdelt_get({"query": "A"})
            _gdelt_get({"query": "B"})  # CLEAR_SUCCESSES=2: trusted again
        assert ss._gdelt_cooldown_trips == 0
        assert ss._gdelt_consecutive_failures == 0
        # A fresh outage starts again from the base cooldown.
        _cycle(3)
        assert _remaining(clock) == pytest.approx(300.0)

    def test_lone_probation_success_then_failure_keeps_backing_off(self, clock):
        _cycle(3)
        clock.now += _remaining(clock) + 1.0
        with patch("data.sentiment_sources.requests.get",
                   side_effect=[_ok(), requests.exceptions.ReadTimeout("x")]):
            _gdelt_get({"query": "A"})
            with pytest.raises(requests.exceptions.ReadTimeout):
                _gdelt_get({"query": "B"})
        assert ss._gdelt_cooldown_trips == 2
        assert _remaining(clock) == pytest.approx(600.0)

    def test_factor_one_restores_the_fixed_cooldown(self, clock, monkeypatch):
        monkeypatch.setattr(settings, "GDELT_COOLDOWN_BACKOFF_FACTOR", 1.0, raising=False)
        _cycle(3)
        for _ in range(3):
            clock.now += _remaining(clock) + 1.0
            _cycle(1)
            assert _remaining(clock) == pytest.approx(300.0)

    def test_stragglers_failing_after_the_breaker_opened_do_not_escalate(self, clock):
        """Requests in flight when the cooldown opened fail after it (the live
        16:12 burst): one episode, trips stays 1, cooldown stays the base."""
        _cycle(3)
        assert ss._gdelt_cooldown_trips == 1
        until = ss._gdelt_cooldown_until
        for _ in range(4):
            ss._gdelt_note_failure(3, 300.0, 2.0, 21600.0)
        assert ss._gdelt_cooldown_trips == 1
        assert ss._gdelt_cooldown_until == until
        assert _remaining(clock) == pytest.approx(300.0)

    def test_failed_probe_after_expiry_escalates_once(self, clock):
        _cycle(3)
        clock.now += _remaining(clock) + 1.0
        ss._gdelt_note_failure(3, 300.0, 2.0, 21600.0)  # the probe
        assert ss._gdelt_cooldown_trips == 2
        assert _remaining(clock) == pytest.approx(600.0)
        ss._gdelt_note_failure(3, 300.0, 2.0, 21600.0)  # straggler after it
        assert ss._gdelt_cooldown_trips == 2
        assert _remaining(clock) == pytest.approx(600.0)

    def test_only_one_probe_in_flight(self, clock):
        _cycle(3)
        clock.now += _remaining(clock) + 1.0
        nested: list = []

        def _probe(*_a, **_k):
            try:
                _gdelt_get({"query": "concurrent"})
            except GDELTCooldownOpen as exc:
                nested.append(exc)
            return _ok()

        with patch("data.sentiment_sources.requests.get", side_effect=_probe) as get:
            _gdelt_get({"query": "probe"})
        assert get.call_count == 1 and len(nested) == 1
        assert ss._gdelt_probe_in_flight is False  # released

    def test_probe_slot_released_when_the_request_raises(self, clock):
        _cycle(3)
        clock.now += _remaining(clock) + 1.0
        _cycle(1)
        assert ss._gdelt_probe_in_flight is False

    def test_http_429_probe_also_escalates(self, clock):
        _cycle(3)
        clock.now += _remaining(clock) + 1.0
        resp = _ok()
        resp.status_code = 429
        with patch("data.sentiment_sources.requests.get", return_value=resp) as get:
            with pytest.raises(GDELTUnavailable):
                _gdelt_get({"query": "A"})
        assert get.call_count == 1
        assert _remaining(clock) == pytest.approx(600.0)

    def test_missing_stays_missing_during_a_cooldown(self, clock):
        _cycle(3)
        recent = datetime.now(timezone.utc) - timedelta(days=1)
        with patch("data.sentiment_sources.requests.get") as get:
            assert ss.GDELTSource().fetch("AAPL", recent) == []
            assert ss.GDELTVolumeSource().fetch_daily_counts("q", recent) == {}
        get.assert_not_called()

    def test_reset_clears_the_new_state(self, clock):
        _cycle(3)
        clock.now += _remaining(clock) + 1.0
        _cycle(1)
        reset_gdelt_rate_limiter()
        assert ss._gdelt_cooldown_trips == 0 and ss._gdelt_probe_in_flight is False


def _yahoo_resp(status: int) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.content = b"<rss><channel></channel></rss>"
    if status >= 400:
        r.raise_for_status.side_effect = RuntimeError(f"HTTP {status}")
    return r


def _yahoo_cycle(status: int, symbols: str = "ABCDEF") -> int:
    src = ss.YahooRSSSource()
    with patch("data.sentiment_sources.requests.get", return_value=_yahoo_resp(status)) as get:
        for sym in symbols:
            assert src.fetch(sym, SINCE) == []
    return get.call_count


def _yahoo_remaining(clock) -> float:
    return ss._yahoo_rss_cooldown_until - clock.now


class TestYahooAcrossCycles:
    def test_429_cooldown_honored_across_an_hourly_gap_with_a_single_probe(self, clock):
        assert _yahoo_cycle(429) == 3
        assert _yahoo_remaining(clock) == pytest.approx(300.0, abs=1.0)
        clock.now += 100.0  # next cycle inside the cooldown: nothing is sent
        assert _yahoo_cycle(429) == 0
        clock.now += HOUR
        assert _yahoo_cycle(429) == 1  # one probe, not three fresh 429s
        assert _yahoo_remaining(clock) == pytest.approx(600.0, abs=1.0)

    def test_escalation_and_cap(self, clock, monkeypatch):
        monkeypatch.setattr(settings, "YAHOO_RSS_COOLDOWN_MAX_SECONDS", 1000.0, raising=False)
        _yahoo_cycle(429)
        seen = []
        for _ in range(4):
            clock.now += _yahoo_remaining(clock) + 1.0
            assert _yahoo_cycle(429) == 1
            seen.append(_yahoo_remaining(clock))
        assert seen == pytest.approx([600.0, 1000.0, 1000.0, 1000.0], abs=1.0)

    def test_success_resets_the_streak(self, clock):
        _yahoo_cycle(429)
        clock.now += _yahoo_remaining(clock) + 1.0
        _yahoo_cycle(429, "A")
        assert ss._yahoo_rss_cooldown_trips == 2
        clock.now += _yahoo_remaining(clock) + 1.0
        assert _yahoo_cycle(200, "AB") == 2
        assert ss._yahoo_rss_cooldown_trips == 0
        # three fresh 429s needed again, escalation back at the base 300 s
        assert _yahoo_cycle(429) == 3
        assert _yahoo_remaining(clock) == pytest.approx(300.0, abs=1.0)

    def test_429_stragglers_while_open_do_not_escalate(self, clock):
        _yahoo_cycle(429)
        assert ss._yahoo_rss_cooldown_trips == 1
        until = ss._yahoo_rss_cooldown_until
        for _ in range(4):
            ss._yahoo_rss_note_status(429)
        assert ss._yahoo_rss_cooldown_trips == 1
        assert ss._yahoo_rss_cooldown_until == until

    def test_probe_slot_released_when_the_request_raises(self, clock):
        _yahoo_cycle(429)
        clock.now += _yahoo_remaining(clock) + 1.0
        with patch("data.sentiment_sources.requests.get",
                   side_effect=requests.exceptions.ReadTimeout("x")):
            assert ss.YahooRSSSource().fetch_checked("A", SINCE) is None
        assert ss._yahoo_rss_probe_in_flight is False

    def test_missing_stays_none_while_cooling_down(self, clock):
        _yahoo_cycle(429)
        with patch("data.sentiment_sources.requests.get") as get:
            assert ss.YahooRSSSource().fetch_checked("Z", SINCE) is None
        get.assert_not_called()

    def test_reset_clears_the_new_state(self, clock):
        _yahoo_cycle(429)
        ss.reset_yahoo_rss_limiter()
        assert ss._yahoo_rss_cooldown_trips == 0 and ss._yahoo_rss_probe_in_flight is False
