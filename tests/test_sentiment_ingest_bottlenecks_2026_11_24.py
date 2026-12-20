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
    # A short connect timeout: these tests exercise the throttle/retry deadline
    # logic with deadlines of a few seconds, which the 20 s production connect
    # timeout would (correctly) refuse to start a request inside.
    monkeypatch.setattr("data.sentiment_sources._GDELT_CONNECT_TIMEOUT_SECONDS", 1.0)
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
# Fetch coverage (fetched-through marker) for reports_coverage sources
# ─────────────────────────────────────────────────────────────────────────────

class _RangeSource(SentimentSource):
    """Coverage-reporting fake. ``script`` is a list of callables
    ``(since, until) -> (docs, reached)``; the last one repeats."""

    name = "rangefake"
    reports_coverage = True

    def __init__(self, script=None) -> None:
        self.calls: List[tuple] = []
        self.fetch_calls: List[tuple] = []
        self.script = script or [lambda since, until: ([], since)]

    def fetch(self, symbol, since):
        self.fetch_calls.append((symbol, since))
        return []

    def fetch_range(self, symbol, since, until):
        self.calls.append((symbol, since, until))
        step = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        return step(since, until)


@pytest.fixture
def coverage_settings(monkeypatch):
    monkeypatch.setattr(settings, "SENTIMENT_INGESTION_LOOKBACK_DAYS", 90)
    monkeypatch.setattr(settings, "SENTIMENT_INGESTION_HWM_OVERLAP_HOURS", 24.0)
    monkeypatch.setattr(settings, "SENTIMENT_AUDIT_ENABLED", True)
    monkeypatch.setattr(settings, "SENTIMENT_MAX_DOCUMENTS_PER_CYCLE", 10_000)
    monkeypatch.setattr(settings, "SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE", 10_000.0)
    return settings


def _stored_coverage():
    from data.historical_store import HistoricalStore

    return HistoricalStore().get_sentiment_fetch_coverage()


def _near(a: datetime, b: datetime, seconds: float = 5.0) -> bool:
    return abs((a - b).total_seconds()) < seconds


def _cycle(src) -> CompositeSentimentSource:
    """A fresh composite (a daemon restart: no in-memory state) with one cycle open."""
    composite = CompositeSentimentSource(sources={src.name: src})
    composite.reset_cycle()
    return composite


class TestFetchCoverageComposite:
    def test_complete_empty_fetch_advances_coverage_for_a_quiet_symbol(self, coverage_settings):
        src = _RangeSource()
        before = datetime.now(timezone.utc)
        _cycle(src).fetch_and_archive("QUIET")
        [(_, since1, until1)] = src.calls
        assert _near(since1, before - timedelta(days=90))
        lo, hi = _stored_coverage()[("QUIET", "rangefake")]
        assert lo == since1 and hi == until1

        # Next cycle, new instance: only the overlap is requested, once.
        src.calls.clear()
        _cycle(src).fetch_and_archive("QUIET")
        [(_, since2, until2)] = src.calls
        assert since2 == hi - timedelta(hours=24)
        lo2, hi2 = _stored_coverage()[("QUIET", "rangefake")]
        assert lo2 == lo and hi2 == until2

    def test_nothing_completed_does_not_advance(self, coverage_settings):
        src = _RangeSource()
        _cycle(src).fetch_and_archive("AAPL")
        stored = _stored_coverage()[("AAPL", "rangefake")]
        src.script = [lambda since, until: ([], None)]
        _cycle(src).fetch_and_archive("AAPL")
        assert _stored_coverage()[("AAPL", "rangefake")] == stored

    def test_truncated_first_fetch_stores_only_the_covered_part_then_fills_the_gap(
        self, coverage_settings,
    ):
        # Cycle 1: newest-first walk cut off 20 days back.
        src = _RangeSource([lambda since, until: ([], until - timedelta(days=20))])
        _cycle(src).fetch_and_archive("AAPL")
        lo, hi = _stored_coverage()[("AAPL", "rangefake")]
        assert lo == hi - timedelta(days=20)

        # Cycle 2 (restart): the newest overlap first, then the older gap
        # [lookback, lo + overlap] that cycle 1 never reached.
        src.calls.clear()
        src.script = [lambda since, until: ([], since)]
        before = datetime.now(timezone.utc)
        _cycle(src).fetch_and_archive("AAPL")
        assert len(src.calls) == 2
        (_, s1, _u1), (_, s2, u2) = src.calls
        assert s1 == hi - timedelta(hours=24)
        assert _near(s2, before - timedelta(days=90))
        assert u2 == lo + timedelta(hours=24)
        lo2, _hi2 = _stored_coverage()[("AAPL", "rangefake")]
        assert lo2 == s2

    def test_truncated_newest_part_keeps_the_newer_interval_not_the_gap(
        self, coverage_settings,
    ):
        src = _RangeSource()
        _cycle(src).fetch_and_archive("AAPL")
        old_lo, old_hi = _stored_coverage()[("AAPL", "rangefake")]
        # Pretend the record is 30 days stale, then a cut-short newest walk.
        from data.historical_store import HistoricalStore

        stale_hi = old_hi - timedelta(days=30)
        HistoricalStore().save_sentiment_fetch_coverage("AAPL", "rangefake", old_lo, stale_hi)
        src.calls.clear()
        src.script = [lambda since, until: ([], until - timedelta(days=7))]
        _cycle(src).fetch_and_archive("AAPL")
        [(_, s1, u1)] = src.calls  # no older-gap call: the walk did not join
        assert s1 == stale_hi - timedelta(hours=24)
        lo, hi = _stored_coverage()[("AAPL", "rangefake")]
        assert (lo, hi) == (u1 - timedelta(days=7), u1)

        # Next cycle re-requests everything older than the kept interval.
        src.calls.clear()
        src.script = [lambda since, until: ([], since)]
        _cycle(src).fetch_and_archive("AAPL")
        assert len(src.calls) == 2
        assert src.calls[1][2] == lo + timedelta(hours=24)

    def test_explicit_since_bypasses_coverage_and_writes_none(self, coverage_settings, monkeypatch):
        src = _RangeSource()
        _cycle(src).fetch_and_archive("AAPL")
        stored = _stored_coverage()
        src.calls.clear()
        explicit = datetime(2026, 7, 1, tzinfo=timezone.utc)
        with patch(
            "data.historical_store.HistoricalStore.get_sentiment_fetch_coverage",
            side_effect=AssertionError("coverage must not be read"),
        ) as reader, patch(
            "data.historical_store.HistoricalStore.save_sentiment_fetch_coverage",
            side_effect=AssertionError("coverage must not be written"),
        ) as writer:
            _cycle(src).fetch_and_archive("AAPL", since=explicit)
        assert src.calls == []
        assert src.fetch_calls == [("AAPL", explicit)]
        reader.assert_not_called()
        writer.assert_not_called()
        assert _stored_coverage() == stored

    def test_archive_failure_does_not_advance(self, coverage_settings, monkeypatch):
        doc = ss.SentimentDocument(
            as_of=datetime.now(timezone.utc) - timedelta(hours=1), symbol="AAPL",
            source_name="rangefake", text_content="headline", raw_sentiment_score=0.1,
        )
        src = _RangeSource([lambda since, until: ([doc], since)])
        monkeypatch.setattr(
            "data.historical_store.HistoricalStore.save_sentiment_documents",
            lambda self, rows: False,
        )
        monkeypatch.setattr(
            "signals.credibility.score_documents",
            lambda docs, remaining_seconds=None: [MagicMock(
                s_authority=None, s_humanity=None, s_verification=None,
                credibility_weight=1.0, is_bot=False, verification_method="placeholder",
            ) for _ in docs],
        )
        _cycle(src).fetch_and_archive("AAPL")
        assert ("AAPL", "rangefake") not in _stored_coverage()

    def test_audit_disabled_writes_no_coverage(self, coverage_settings, monkeypatch):
        monkeypatch.setattr(settings, "SENTIMENT_AUDIT_ENABLED", False)
        src = _RangeSource()
        _cycle(src).fetch_and_archive("AAPL")
        assert _stored_coverage() == {}

    def test_fetch_all_alone_never_writes_coverage(self, coverage_settings):
        src = _RangeSource()
        _cycle(src).fetch_all("AAPL")
        assert _stored_coverage() == {}

    def test_coverage_read_failure_falls_back_to_full_lookback(
        self, coverage_settings, monkeypatch,
    ):
        def _boom(self):
            raise RuntimeError("db locked")

        monkeypatch.setattr(
            "data.historical_store.HistoricalStore.get_sentiment_fetch_coverage", _boom,
        )
        src = _RangeSource()
        before = datetime.now(timezone.utc)
        _cycle(src).fetch_all("AAPL")
        assert _near(src.calls[0][1], before - timedelta(days=90))

    def test_future_record_is_ignored(self, coverage_settings):
        from data.historical_store import HistoricalStore

        now = datetime.now(timezone.utc)
        HistoricalStore().save_sentiment_fetch_coverage(
            "AAPL", "rangefake", now - timedelta(days=1), now + timedelta(days=2),
        )
        src = _RangeSource()
        _cycle(src).fetch_all("AAPL")
        assert _near(src.calls[0][1], now - timedelta(days=90))

    def test_non_coverage_sources_keep_the_document_mark(self, coverage_settings, monkeypatch):
        mark = datetime.now(timezone.utc) - timedelta(hours=2)
        composite, src, _ = _composite_with_marks(monkeypatch, {("AAPL", "fake"): mark})
        composite.fetch_and_archive("AAPL")
        assert src.calls[0][1] == mark - timedelta(hours=24)
        assert _stored_coverage() == {}


class TestFetchCoverageStore:
    def test_roundtrip_is_utc_and_upserts(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "cov.db"))
        et = timezone(timedelta(hours=-5))
        lo = datetime(2026, 11, 1, 9, 0, tzinfo=et)
        hi = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        assert store.save_sentiment_fetch_coverage("aapl", "gdelt", lo, hi) is True
        got = store.get_sentiment_fetch_coverage()[("AAPL", "gdelt")]
        assert got == (lo, hi) and all(v.tzinfo is not None for v in got)
        assert store.save_sentiment_fetch_coverage("AAPL", "gdelt", lo, hi + timedelta(hours=1))
        assert store.get_sentiment_fetch_coverage()[("AAPL", "gdelt")][1] == hi + timedelta(hours=1)

    def test_refuses_naive_or_inverted_bounds(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "cov.db"))
        now = datetime.now(timezone.utc)
        assert store.save_sentiment_fetch_coverage("A", "gdelt", now, now - timedelta(1)) is False
        assert store.save_sentiment_fetch_coverage(
            "A", "gdelt", datetime(2026, 1, 1), now,
        ) is False
        assert store.get_sentiment_fetch_coverage() == {}

    def test_empty_table_returns_empty(self, tmp_path):
        from data.historical_store import HistoricalStore

        assert HistoricalStore(db_path=str(tmp_path / "e.db")).get_sentiment_fetch_coverage() == {}


def _window_bounds(get_mock):
    fmt = "%Y%m%d%H%M%S"
    return [
        (
            datetime.strptime(c.kwargs["params"]["startdatetime"], fmt).replace(tzinfo=timezone.utc),
            datetime.strptime(c.kwargs["params"]["enddatetime"], fmt).replace(tzinfo=timezone.utc),
        )
        for c in get_mock.call_args_list
    ]


class TestGDELTFetchRangeCoverage:
    def test_complete_empty_walk_reports_since(self, clock, limiter_settings):
        now = datetime.now(timezone.utc)
        since = now - timedelta(days=20)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)):
            docs, reached = GDELTSource().fetch_range("AAPL", since, now)
        assert docs == [] and reached == since

    def test_range_older_than_gdelt_reach_is_complete_without_requests(
        self, clock, limiter_settings,
    ):
        now = datetime.now(timezone.utc)
        since, until = now - timedelta(days=300), now - timedelta(days=200)
        with patch("data.sentiment_sources.requests.get") as get:
            _, reached = GDELTSource().fetch_range("AAPL", since, until)
        get.assert_not_called()
        assert reached == since

    def test_cooldown_cut_reports_the_last_contiguous_window_start(
        self, clock, limiter_settings, monkeypatch,
    ):
        monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 0)
        now = datetime.now(timezone.utc)
        responses = [_resp(200), _resp(200)] + [_resp(429)] * 10
        with patch("data.sentiment_sources.requests.get", side_effect=responses) as get:
            _, reached = GDELTSource().fetch_range("AAPL", now - timedelta(days=60), now)
        windows = _window_bounds(get)
        # Start of the 2nd (last completed) window; the request string is
        # second-resolution, so compare within a second.
        assert _near(reached, windows[1][0], 1.0)
        assert reached > now - timedelta(days=60)

    def test_nothing_completed_reports_none(self, clock, limiter_settings):
        src = GDELTSource()
        src.deadline = clock.now + 3.0
        now = datetime.now(timezone.utc)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(429)):
            docs, reached = src.fetch_range("AAPL", now - timedelta(days=20), now)
        assert docs == [] and reached is None

    def test_failed_middle_window_stops_coverage_but_later_windows_still_fetch(
        self, clock, limiter_settings,
    ):
        now = datetime.now(timezone.utc)
        bad = _resp(200)
        bad.json.side_effect = ValueError("not json")
        with patch(
            "data.sentiment_sources.requests.get", side_effect=[_resp(200), bad, _resp(200)],
        ) as get:
            _, reached = GDELTSource().fetch_range("AAPL", now - timedelta(days=20), now)
        windows = _window_bounds(get)
        assert len(windows) == 3
        assert _near(reached, windows[0][0], 1.0)  # only the first window is claimed


class TestGDELTCoverageEndToEnd:
    def test_truncated_cycle_leaves_the_gap_for_the_next_cycle(
        self, clock, limiter_settings, coverage_settings, monkeypatch,
    ):
        monkeypatch.setattr(settings, "GDELT_MAX_RETRIES", 0)
        gdelt = GDELTSource()
        # Cycle 1: three windows answer, then GDELT 429s into the cooldown.
        responses = [_resp(200)] * 3 + [_resp(429)] * 10
        with patch("data.sentiment_sources.requests.get", side_effect=responses) as get:
            _cycle(gdelt).fetch_and_archive("AAPL")
        first_windows = _window_bounds(get)
        lo, hi = _stored_coverage()[("AAPL", "gdelt")]
        assert _near(lo, first_windows[2][0], 1.0)  # 21 days back, not "now"
        assert lo > hi - timedelta(days=90)

        # Cycle 2 after a restart (new composite, limiter reset): GDELT
        # serves again. The newest overlap is fetched, then every window
        # older than ``lo`` that cycle 1 skipped.
        reset_gdelt_rate_limiter()
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)) as get:
            _cycle(gdelt).fetch_and_archive("AAPL")
        second = _window_bounds(get)
        assert second[0][1] >= hi - timedelta(seconds=1)  # newest window first
        assert _near(second[0][0], hi - timedelta(hours=24), 1.0)
        older = second[1:]
        assert older, "the gap below cycle 1's coverage must be re-requested"
        assert _near(older[0][1], lo + timedelta(hours=24), 1.0)  # lo + overlap
        assert min(w[0] for w in older) < lo - timedelta(days=60)
        lo2, _ = _stored_coverage()[("AAPL", "gdelt")]
        assert lo2 < lo - timedelta(days=60)

        # Cycle 3: fully covered -> one overlap window only.
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)) as get:
            _cycle(gdelt).fetch_and_archive("AAPL")
        assert get.call_count == 1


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
        # The production connect timeout (the fixture shortens it for the deadline tests).
        monkeypatch.setattr(ss, "_GDELT_CONNECT_TIMEOUT_SECONDS", 20.0)
        with patch("data.sentiment_sources.requests.get", return_value=_resp(200)) as get:
            GDELTSource()._fetch_window(
                "AAPL",
                datetime.now(timezone.utc) - timedelta(days=1),
                datetime.now(timezone.utc),
            )
            ss.GDELTVolumeSource().fetch_daily_counts(
                "q", datetime.now(timezone.utc) - timedelta(days=1),
            )
        assert [c.kwargs["timeout"] for c in get.call_args_list] == [(20.0, 7.5), (20.0, 7.5)]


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


# ---------------------------------------------------------------------------
# FMP news fetch coverage (review follow-up, 2026-11-24)
# ---------------------------------------------------------------------------


class TestFMPNewsFetchCoverage:
    """``FMPNewsSource`` reports how much of ``[since, until]`` it fetched, so
    a pagination run cut short leaves a re-fetchable gap instead of being
    skipped by the newest-archived-document mark."""

    @pytest.fixture
    def enabled(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        monkeypatch.setattr(settings, "FINBERT_ENABLED", False)
        monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False)
        monkeypatch.setattr(settings, "NEWS_LOOKBACK_DAYS", 0)
        monkeypatch.setattr(settings, "FMP_NEWS_PAGE_LIMIT", 2)
        monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 2)

    @staticmethod
    def _art(ts: datetime, title: str) -> dict:
        # publishedDate is naive US-Eastern; 5 h offset is fine for ordering.
        return {"publishedDate": ts.strftime("%Y-%m-%d %H:%M:%S"), "title": title}

    @staticmethod
    def _score(headlines, pipeline=None, **_kw):
        return [{"positive": 0.5, "neutral": 0.4, "negative": 0.1} for _ in headlines]

    def test_reports_coverage_flag(self):
        assert ss.FMPNewsSource.reports_coverage is True

    def test_short_page_covers_whole_range(self, enabled):
        now = datetime.now(timezone.utc)
        since = now - timedelta(days=5)
        page = [self._art(now - timedelta(days=1), "a")]
        with patch("data.fmp_client.stock_news", return_value=page), \
                patch("signals.news_catalyst.score_headlines", side_effect=self._score):
            docs, reached = ss.FMPNewsSource().fetch_range("AAPL", since, now)
        assert len(docs) == 1
        assert reached == since

    def test_page_cap_reports_oldest_article_reached(self, enabled):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        since = now - timedelta(days=30)
        pages = [
            [self._art(now - timedelta(days=1), "a"), self._art(now - timedelta(days=2), "b")],
            [self._art(now - timedelta(days=3), "c"), self._art(now - timedelta(days=4), "d")],
        ]
        with patch("data.fmp_client.stock_news", side_effect=pages), \
                patch("signals.news_catalyst.score_headlines", side_effect=self._score):
            docs, reached = ss.FMPNewsSource().fetch_range("AAPL", since, now)
        assert len(docs) == 4
        assert reached is not None
        # Not the whole range: the walk stopped around the 4-day-old article.
        assert since < reached < now - timedelta(days=3)

    def test_first_page_failure_claims_nothing(self, enabled):
        from data.fmp_client import FMPUnavailable

        now = datetime.now(timezone.utc)
        with patch("data.fmp_client.stock_news", side_effect=FMPUnavailable("down")):
            docs, reached = ss.FMPNewsSource().fetch_range("AAPL", now - timedelta(days=5), now)
        assert docs == [] and reached is None

    def test_disabled_claims_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", False)
        now = datetime.now(timezone.utc)
        assert ss.FMPNewsSource().fetch_range("AAPL", now - timedelta(days=1), now) == ([], None)

    def test_range_older_than_news_window_counts_as_covered(self, enabled, monkeypatch):
        """Like GDELT's floor: the plan serves nothing older than
        NEWS_LOOKBACK_DAYS, so that part needs no fetch and no re-try."""
        monkeypatch.setattr(settings, "NEWS_LOOKBACK_DAYS", 7)
        now = datetime.now(timezone.utc)
        since = now - timedelta(days=400)
        with patch("data.fmp_client.stock_news") as news:
            docs, reached = ss.FMPNewsSource().fetch_range(
                "AAPL", since, now - timedelta(days=30),
            )
        news.assert_not_called()
        assert docs == [] and reached == since


class TestGDELTTimeoutCoversTheHandshake:
    """2026-12-20: GDELT's TLS handshake took 10-12.7 s from the live Mac, and
    urllib3 times the handshake against the CONNECT timeout. A 3 s connect
    timeout therefore failed every request ("Read timed out. (read
    timeout=3.0)"). Pin defaults that leave room for the measured handshake
    and the measured 10-16 s end-to-end reply."""

    _MEASURED_HANDSHAKE_S = 12.7
    _MEASURED_TOTAL_S = 15.7

    def test_connect_timeout_covers_the_measured_handshake(self):
        assert ss._GDELT_CONNECT_TIMEOUT_SECONDS > self._MEASURED_HANDSHAKE_S

    def test_default_read_timeout_covers_the_measured_reply(self):
        from settings import Settings
        default = Settings.model_fields["GDELT_REQUEST_TIMEOUT_SECONDS"].default
        assert default > self._MEASURED_TOTAL_S - self._MEASURED_HANDSHAKE_S
        assert ss._GDELT_CONNECT_TIMEOUT_SECONDS + default > self._MEASURED_TOTAL_S

    def test_default_timeout_tuple(self, monkeypatch):
        monkeypatch.setattr(settings, "GDELT_REQUEST_TIMEOUT_SECONDS", 20.0)
        assert ss._gdelt_request_timeout() == (20.0, 20.0)
