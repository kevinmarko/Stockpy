"""Batch review 21 fixes (2026-12-03): br005 and br009 in data/sentiment_sources.py.

See docs/known_issues/batch_review_21_fixes_2026_12.md.
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from data import sentiment_sources as ss
from data.sentiment_sources import GDELTCooldownOpen, GDELTVolumeSource, reset_gdelt_rate_limiter
from settings import settings


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch, tmp_path):
    fake = _Clock()
    monkeypatch.setattr("data.sentiment_sources._gdelt_throttle_state_path_override",
                        tmp_path / "gdelt.state")
    monkeypatch.setattr("data.sentiment_sources.time", fake)
    monkeypatch.setattr("data.cross_process_throttle.time", fake)
    monkeypatch.setattr(settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_THRESHOLD", 3)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_SECONDS", 300.0)
    reset_gdelt_rate_limiter()
    yield fake
    reset_gdelt_rate_limiter()


def _timeout(*_a, **_k):
    raise requests.exceptions.ReadTimeout("read timed out")


def _trip(clock) -> None:
    with patch("data.sentiment_sources.requests.get", side_effect=_timeout):
        for i in range(3):
            try:
                ss._gdelt_get({"query": f"S{i}"})
            except (GDELTCooldownOpen, requests.exceptions.ReadTimeout):
                pass
    assert ss._gdelt_cooldown_until > clock.now


class TestBr005ProbeClaimRechecksCooldown:
    def test_claim_refused_when_the_cooldown_reopened_after_the_caller_checked(self, clock, monkeypatch):
        # Thread A saw the expired cooldown (``_gdelt_in_cooldown`` False); the
        # in-flight probe then failed, re-opened the cooldown and released the
        # slot. A's claim must now be refused, not sent into the open cooldown.
        _trip(clock)
        monkeypatch.setattr(ss, "_gdelt_in_cooldown", lambda: False)
        with patch("data.sentiment_sources.requests.get") as get:
            with pytest.raises(GDELTCooldownOpen):
                ss._gdelt_get({"query": "late"})
        get.assert_not_called()
        assert ss._gdelt_probe_in_flight is False

    def test_claim_still_admits_one_probe_after_expiry(self, clock):
        _trip(clock)
        clock.now = ss._gdelt_cooldown_until + 1.0
        assert ss._gdelt_claim_probe() == (True, True)
        assert ss._gdelt_claim_probe() == (False, False)
        ss._gdelt_release_probe()


def _volume_resp(points) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {}
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"timeline": [{"series": "timelinevol", "data": points}]}
    return resp


class TestBr009VolumePointWithoutValueIsSkipped:
    def _counts(self, points):
        reset_gdelt_rate_limiter()
        with patch("data.sentiment_sources.requests.get", return_value=_volume_resp(points)):
            return GDELTVolumeSource().fetch_daily_counts(
                query="q", since=datetime(2026, 7, 19, tzinfo=timezone.utc),
                until=datetime(2026, 7, 21, tzinfo=timezone.utc),
            )

    def test_missing_value_is_not_counted_as_zero(self):
        counts = self._counts([
            {"date": "20260719000000"},
            {"date": "20260720000000", "value": 4.0},
        ])
        assert counts == {"2026-07-20": 4.0}  # 07-19 is missing, never 0.0

    def test_non_finite_value_is_skipped(self):
        counts = self._counts([
            {"date": "20260719000000", "value": float("nan")},
            {"date": "20260720000000", "value": 4.0},
            {"date": "20260720120000", "value": "inf"},
        ])
        # a day with any invalid point is a gap, never a partial sum (br-22 A4)
        assert counts == {}
