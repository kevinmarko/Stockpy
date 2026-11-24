"""Sentiment-ingest bottleneck fixes (2026-11-24).

Live daemon cycles spent 30-50 s in GDELT sentiment ingest. Covered here:

* per-(symbol, source) high-water mark narrowing ``fetch_all``'s window,
* GDELT windows fetched newest-first,
* ``_gdelt_get`` refusing a throttle wait / retry sleep past the deadline,
* the (connect, read) request timeout,
* the cooldown needing ``GDELT_COOLDOWN_CLEAR_SUCCESSES`` successes to clear,
* the per-sector heat memo.

Every monkeypatch is applied from a fixture or inside a test; nothing is
written at module top level.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List
from unittest.mock import MagicMock, patch

import pytest

import data.sentiment_sources as ss
from data.sentiment_sources import (
    CompositeSentimentSource,
    GDELTCooldownOpen,
    GDELTDeadlineReached,
    GDELTSource,
    SentimentSource,
    _gdelt_get,
    compute_sector_heat_factors,
    reset_gdelt_rate_limiter,
    reset_sector_heat_cache,
)
from settings import settings


class FakeClock:
    """Stand-in for the module's ``time``: ``sleep`` advances and records."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _resp(status: int = 200, *, payload=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.json.return_value = payload if payload is not None else {"articles": []}
    resp.raise_for_status = MagicMock()
    return resp


@pytest.fixture(autouse=True)
def _reset_module_caches():
    reset_gdelt_rate_limiter()
    reset_sector_heat_cache()
    yield
    reset_gdelt_rate_limiter()
    reset_sector_heat_cache()


@pytest.fixture
def clock(monkeypatch, tmp_path):
    fake = FakeClock()
    monkeypatch.setattr(ss, "_gdelt_throttle_state_path_override", tmp_path / "gdelt.state")
    monkeypatch.setattr("data.sentiment_sources.time", fake)
    monkeypatch.setattr("data.cross_process_throttle.time", fake)
    reset_gdelt_rate_limiter()
    yield fake
    reset_gdelt_rate_limiter()


@pytest.fixture
def limiter_settings(monkeypatch):
    monkeypatch.setattr(settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "GDELT_RETRY_BACKOFF_SECONDS", 4.0)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_THRESHOLD", 3)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_SECONDS", 300.0)
    monkeypatch.setattr(settings, "GDELT_COOLDOWN_CLEAR_SUCCESSES", 2)
    monkeypatch.setattr(settings, "GDELT_REQUEST_TIMEOUT_SECONDS", 5.0)
    return settings


# ─────────────────────────────────────────────────────────────────────────────
# High-water mark
# ─────────────────────────────────────────────────────────────────────────────

class _RecordingSource(SentimentSource):
    name = "fake"

    def __init__(self) -> None:
        self.calls: List[tuple] = []

    def fetch(self, symbol, since):
        self.calls.append((symbol, since))
        return []


@pytest.fixture
def hwm_settings(monkeypatch):
    monkeypatch.setattr(settings, "SENTIMENT_INGESTION_LOOKBACK_DAYS", 90)
    monkeypatch.setattr(settings, "SENTIMENT_INGESTION_HWM_OVERLAP_HOURS", 24.0)
    return settings


def _composite_with_marks(monkeypatch, marks):
    reader = MagicMock(return_value=marks)
    monkeypatch.setattr(
        "data.historical_store.HistoricalStore.get_sentiment_high_water_marks",
        lambda self: reader(),
    )
    src = _RecordingSource()
    composite = CompositeSentimentSource(sources={"fake": src})
    composite.reset_cycle()
    return composite, src, reader


class TestHighWaterMark:
    def test_mark_narrows_since_to_mark_minus_overlap(self, monkeypatch, hwm_settings):
        mark = datetime.now(timezone.utc) - timedelta(hours=2)
        composite, src, _ = _composite_with_marks(monkeypatch, {("AAPL", "fake"): mark})
        composite.fetch_all("aapl")
        [(_, since)] = src.calls
        assert since == mark - timedelta(hours=24)

    def test_overlap_setting_is_honored(self, monkeypatch, hwm_settings):
        monkeypatch.setattr(settings, "SENTIMENT_INGESTION_HWM_OVERLAP_HOURS", 6.0)
        mark = datetime.now(timezone.utc) - timedelta(hours=2)
        composite, src, _ = _composite_with_marks(monkeypatch, {("AAPL", "fake"): mark})
        composite.fetch_all("AAPL")
        assert src.calls[0][1] == mark - timedelta(hours=6)

    def test_old_mark_never_widens_past_the_lookback(self, monkeypatch, hwm_settings):
        mark = datetime.now(timezone.utc) - timedelta(days=200)
        composite, src, _ = _composite_with_marks(monkeypatch, {("AAPL", "fake"): mark})
        before = datetime.now(timezone.utc)
        composite.fetch_all("AAPL")
        since = src.calls[0][1]
        assert abs((since - (before - timedelta(days=90))).total_seconds()) < 5

    def test_future_mark_is_ignored(self, monkeypatch, hwm_settings):
        mark = datetime.now(timezone.utc) + timedelta(days=3)
        composite, src, _ = _composite_with_marks(monkeypatch, {("AAPL", "fake"): mark})
        before = datetime.now(timezone.utc)
        composite.fetch_all("AAPL")
        since = src.calls[0][1]
        assert abs((since - (before - timedelta(days=90))).total_seconds()) < 5

    def test_mark_for_another_symbol_or_source_does_not_apply(self, monkeypatch, hwm_settings):
        mark = datetime.now(timezone.utc) - timedelta(hours=2)
        composite, src, _ = _composite_with_marks(
            monkeypatch, {("MSFT", "fake"): mark, ("AAPL", "gdelt"): mark},
        )
        before = datetime.now(timezone.utc)
        composite.fetch_all("AAPL")
        since = src.calls[0][1]
        assert abs((since - (before - timedelta(days=90))).total_seconds()) < 5

    def test_explicit_since_bypasses_the_mark(self, monkeypatch, hwm_settings):
        mark = datetime.now(timezone.utc) - timedelta(hours=2)
        composite, src, reader = _composite_with_marks(monkeypatch, {("AAPL", "fake"): mark})
        explicit = datetime(2026, 7, 1, tzinfo=timezone.utc)
        composite.fetch_all("AAPL", since=explicit)
        assert src.calls[0][1] == explicit
        reader.assert_not_called()

    def test_read_failure_falls_back_to_the_plain_lookback(self, monkeypatch, hwm_settings):
        def _boom(self):
            raise RuntimeError("db locked")

        monkeypatch.setattr(
            "data.historical_store.HistoricalStore.get_sentiment_high_water_marks", _boom,
        )
        src = _RecordingSource()
        composite = CompositeSentimentSource(sources={"fake": src})
        composite.reset_cycle()
        before = datetime.now(timezone.utc)
        assert composite.fetch_all("AAPL") == []
        since = src.calls[0][1]
        assert abs((since - (before - timedelta(days=90))).total_seconds()) < 5

    def test_marks_are_read_once_per_cycle(self, monkeypatch, hwm_settings):
        composite, src, reader = _composite_with_marks(monkeypatch, {})
        composite.fetch_all("AAPL")
        composite.fetch_all("MSFT")
        assert reader.call_count == 1
        composite.reset_cycle()
        composite.fetch_all("AAPL")
        assert reader.call_count == 2


class TestHighWaterMarkStoreRead:
    def test_grouped_max_is_utc_correct_across_offsets(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "hwm.db"))
        et = timezone(timedelta(hours=-5))
        store.save_sentiment_documents([
            # 09:00-05:00 == 14:00 UTC: later than the 12:00 UTC row even
            # though its ISO string sorts lower.
            {"as_of": datetime(2026, 11, 20, 9, 0, tzinfo=et), "symbol": "aapl",
             "source_name": "fmp_news", "text_content": "a", "raw_sentiment_score": 0.1},
            {"as_of": datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc), "symbol": "AAPL",
             "source_name": "fmp_news", "text_content": "b", "raw_sentiment_score": 0.1},
            {"as_of": datetime(2026, 11, 18, 1, 0, tzinfo=timezone.utc), "symbol": "AAPL",
             "source_name": "gdelt", "text_content": "c", "raw_sentiment_score": 0.1},
        ])
        marks = store.get_sentiment_high_water_marks()
        assert marks[("AAPL", "fmp_news")] == datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)
        assert marks[("AAPL", "gdelt")] == datetime(2026, 11, 18, 1, 0, tzinfo=timezone.utc)
        assert all(v.tzinfo is not None for v in marks.values())

    def test_empty_table_returns_empty(self, tmp_path):
        from data.historical_store import HistoricalStore

        assert HistoricalStore(db_path=str(tmp_path / "e.db")).get_sentiment_high_water_marks() == {}


# ─────────────────────────────────────────────────────────────────────────────
# GDELT windows, deadline, timeout, breaker
# ─────────────────────────────────────────────────────────────────────────────

class TestGDELTWindowsNewestFirst:
    def test_windows_run_newest_first_and_cover_the_range(self, clock, limiter_settings):
        src = GDELTSource()
        since = datetime.now(timezone.utc) - timedelta(days=20)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)) as get:
            src.fetch("AAPL", since)
        windows = [
            (c.kwargs["params"]["startdatetime"], c.kwargs["params"]["enddatetime"])
            for c in get.call_args_list
        ]
        assert len(windows) == 3
        ends = [e for _, e in windows]
        assert ends == sorted(ends, reverse=True)
        # Contiguous: each window starts where the next (older) one ends.
        for (start, _), (_, older_end) in zip(windows, windows[1:]):
            assert start == older_end
        assert windows[-1][0] == since.strftime("%Y%m%d%H%M%S")

    def test_lookback_cap_still_applies(self, clock, limiter_settings):
        src = GDELTSource()
        since = datetime.now(timezone.utc) - timedelta(days=400)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)) as get:
            src.fetch("AAPL", since)
        assert get.call_count == 13  # ceil(90 / 7)


class TestGDELTDeadline:
    def test_retry_past_deadline_raises_without_sleeping(self, clock, limiter_settings):
        deadline = clock.now + 3.0  # backoff is 4 s
        with patch("data.sentiment_sources.requests.get", return_value=_resp(429)) as get:
            with pytest.raises(GDELTDeadlineReached):
                _gdelt_get({"query": "AAPL"}, deadline=deadline)
        assert get.call_count == 1
        assert clock.sleeps == []

    def test_retry_inside_deadline_still_sleeps(self, clock, limiter_settings):
        deadline = clock.now + 100.0
        with patch(
            "data.sentiment_sources.requests.get", side_effect=[_resp(429), _resp(200)],
        ) as get:
            _gdelt_get({"query": "AAPL"}, deadline=deadline)
        assert get.call_count == 2
        assert clock.sleeps == [4.0]

    def test_throttle_wait_past_deadline_raises_without_request(
        self, clock, limiter_settings, monkeypatch,
    ):
        monkeypatch.setattr(settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 5.0)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)) as get:
            _gdelt_get({"query": "AAPL"})
            sleeps_before = list(clock.sleeps)
            with pytest.raises(GDELTDeadlineReached):
                _gdelt_get({"query": "MSFT"}, deadline=clock.now + 2.0)
        assert get.call_count == 1
        assert clock.sleeps == sleeps_before

    def test_deadline_skip_does_not_count_toward_the_cooldown(
        self, clock, limiter_settings, monkeypatch,
    ):
        monkeypatch.setattr(settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 5.0)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)):
            _gdelt_get({"query": "AAPL"})
            for _ in range(5):
                with pytest.raises(GDELTDeadlineReached):
                    _gdelt_get({"query": "MSFT"}, deadline=clock.now + 1.0)
        assert ss._gdelt_consecutive_failures == 0
        assert ss._gdelt_in_cooldown() is False

    def test_fetch_passes_its_deadline_and_stops_quietly(self, clock, limiter_settings):
        src = GDELTSource()
        src.deadline = clock.now + 3.0
        since = datetime.now(timezone.utc) - timedelta(days=20)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(429)) as get:
            assert src.fetch("AAPL", since) == []
        assert get.call_count == 1
        assert clock.sleeps == []


class TestGDELTTimeout:
    def test_requests_use_connect_and_read_timeout(self, clock, limiter_settings, monkeypatch):
        monkeypatch.setattr(settings, "GDELT_REQUEST_TIMEOUT_SECONDS", 7.5)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)) as get:
            GDELTSource()._fetch_window(
                "AAPL",
                datetime.now(timezone.utc) - timedelta(days=1),
                datetime.now(timezone.utc),
            )
            ss.GDELTVolumeSource().fetch_daily_counts(
                "q", datetime.now(timezone.utc) - timedelta(days=1),
            )
        assert [c.kwargs["timeout"] for c in get.call_args_list] == [(3.0, 7.5), (3.0, 7.5)]


class TestCooldownClearing:
    def _trip(self, clock):
        # Threshold 3 with no retries: three failing calls trip the breaker.
        with patch("data.sentiment_sources.requests.get", return_value=_resp(429)):
            for _ in range(3):
                with pytest.raises(ss.GDELTUnavailable):
                    _gdelt_get({"query": "AAPL"})
        assert ss._gdelt_in_cooldown() is True
        clock.now += 301.0  # past GDELT_COOLDOWN_SECONDS: probation
        assert ss._gdelt_in_cooldown() is False

    def test_one_success_then_a_failure_reopens_immediately(self, clock, limiter_settings,
                                                            monkeypatch):
        monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 0)
        self._trip(clock)
        with patch(
            "data.sentiment_sources.requests.get", side_effect=[_resp(200), _resp(429)],
        ):
            _gdelt_get({"query": "MSFT"})
            with pytest.raises(ss.GDELTUnavailable):
                _gdelt_get({"query": "NVDA"})
        assert ss._gdelt_in_cooldown() is True
        with patch("data.sentiment_sources.requests.get") as get:
            with pytest.raises(GDELTCooldownOpen):
                _gdelt_get({"query": "TSLA"})
        get.assert_not_called()

    def test_n_successes_restore_the_full_failure_budget(self, clock, limiter_settings,
                                                         monkeypatch):
        monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 0)
        self._trip(clock)
        with patch(
            "data.sentiment_sources.requests.get",
            side_effect=[_resp(200), _resp(200), _resp(429), _resp(429)],
        ) as get:
            _gdelt_get({"query": "A"})
            _gdelt_get({"query": "B"})
            for q in ("C", "D"):
                with pytest.raises(ss.GDELTUnavailable):
                    _gdelt_get({"query": q})
        assert get.call_count == 4
        # Two failures < threshold 3: trusted again, so no cooldown.
        assert ss._gdelt_in_cooldown() is False

    def test_setting_of_one_keeps_the_old_one_success_clears_rule(
        self, clock, limiter_settings, monkeypatch,
    ):
        monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 0)
        monkeypatch.setattr(settings, "GDELT_COOLDOWN_CLEAR_SUCCESSES", 1)
        self._trip(clock)
        with patch(
            "data.sentiment_sources.requests.get", side_effect=[_resp(200), _resp(429)],
        ):
            _gdelt_get({"query": "A"})
            with pytest.raises(ss.GDELTUnavailable):
                _gdelt_get({"query": "B"})
        assert ss._gdelt_in_cooldown() is False

    def test_reset_clears_the_success_counter(self, clock, limiter_settings):
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)):
            _gdelt_get({"query": "A"})
        assert ss._gdelt_consecutive_successes == 1
        reset_gdelt_rate_limiter()
        assert ss._gdelt_consecutive_successes == 0


# ─────────────────────────────────────────────────────────────────────────────
# Sector heat memo
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def heat_settings(monkeypatch):
    monkeypatch.setattr(settings, "SECTOR_HEAT_ENABLED", True)
    monkeypatch.setattr(settings, "SECTOR_HEAT_CACHE_TTL_SECONDS", 21600.0)
    return settings


@pytest.fixture
def fake_volume(monkeypatch):
    fake = MagicMock()
    fake.fetch_daily_counts.return_value = {"2026-11-20": 4.0, "2026-11-21": 6.0}
    monkeypatch.setattr("data.sentiment_sources.GDELTVolumeSource", lambda: fake)
    return fake


_NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)  # 10:00 ET


class TestSectorHeatCache:
    def test_cache_hit_makes_no_gdelt_call(self, heat_settings, fake_volume):
        first = compute_sector_heat_factors(["Energy"], now=_NOW)
        second = compute_sector_heat_factors(["Energy"], now=_NOW + timedelta(hours=1))
        assert first == second and "Energy" in first
        assert fake_volume.fetch_daily_counts.call_count == 1

    def test_failed_sector_is_not_cached(self, heat_settings, fake_volume):
        fake_volume.fetch_daily_counts.return_value = {}
        assert compute_sector_heat_factors(["Energy"], now=_NOW) == {}
        fake_volume.fetch_daily_counts.return_value = {"2026-11-21": 6.0}
        assert "Energy" in compute_sector_heat_factors(["Energy"], now=_NOW)
        assert fake_volume.fetch_daily_counts.call_count == 2

    def test_exception_is_not_cached(self, heat_settings, fake_volume):
        fake_volume.fetch_daily_counts.side_effect = [RuntimeError("boom"), {"2026-11-21": 6.0}]
        assert compute_sector_heat_factors(["Energy"], now=_NOW) == {}
        assert "Energy" in compute_sector_heat_factors(["Energy"], now=_NOW)

    def test_different_et_date_misses(self, heat_settings, fake_volume):
        compute_sector_heat_factors(["Energy"], now=_NOW)
        # 2026-11-25 06:00 UTC is still 11-25 01:00 ET: a new ET date.
        compute_sector_heat_factors(["Energy"], now=datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc))
        assert fake_volume.fetch_daily_counts.call_count == 2

    def test_same_et_date_across_utc_midnight_hits(self, heat_settings, fake_volume):
        # 23:30 UTC on 11-24 and 03:00 UTC on 11-25 are both 11-24 in ET.
        compute_sector_heat_factors(["Energy"], now=datetime(2026, 11, 24, 23, 30, tzinfo=timezone.utc))
        compute_sector_heat_factors(["Energy"], now=datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc))
        assert fake_volume.fetch_daily_counts.call_count == 1

    def test_lookback_or_sigma_change_misses(self, heat_settings, fake_volume, monkeypatch):
        compute_sector_heat_factors(["Energy"], now=_NOW)
        monkeypatch.setattr(settings, "SECTOR_HEAT_SMOOTHING_SIGMA", 2.5)
        compute_sector_heat_factors(["Energy"], now=_NOW)
        assert fake_volume.fetch_daily_counts.call_count == 2

    def test_ttl_expiry_refetches(self, heat_settings, fake_volume, clock):
        compute_sector_heat_factors(["Energy"], now=_NOW)
        clock.now += 21601.0
        compute_sector_heat_factors(["Energy"], now=_NOW)
        assert fake_volume.fetch_daily_counts.call_count == 2

    def test_zero_ttl_disables_the_cache(self, heat_settings, fake_volume, monkeypatch):
        monkeypatch.setattr(settings, "SECTOR_HEAT_CACHE_TTL_SECONDS", 0.0)
        compute_sector_heat_factors(["Energy"], now=_NOW)
        compute_sector_heat_factors(["Energy"], now=_NOW)
        assert fake_volume.fetch_daily_counts.call_count == 2

    def test_reset_clears_the_cache(self, heat_settings, fake_volume):
        compute_sector_heat_factors(["Energy"], now=_NOW)
        reset_sector_heat_cache()
        compute_sector_heat_factors(["Energy"], now=_NOW)
        assert fake_volume.fetch_daily_counts.call_count == 2
