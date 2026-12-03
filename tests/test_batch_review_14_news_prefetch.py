"""Batch review 14 fixes (br001-br009): one regression test per finding.

Doc: ``docs/known_issues/batch_review_14_fixes_2026_12.md``. Each test below
fails on origin/main (28364c68) and passes with the fix.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import data.fmp_news_store as fns
import signals.news_catalyst as nc
from settings import settings

from tests.test_fmp_pr5_news_batched_stream import feed  # noqa: F401
from tests.test_fmp_pr7_news_batch_first import (  # noqa: F401
    _run_pre_compute,
    _signal,
    warm,
)


# ---------------------------------------------------------------------------
# br001 / br002 -- news prefetch flag
# ---------------------------------------------------------------------------
class TestBr001SlowIngestionSecondPrefetch:
    def test_second_prefetch_runs_when_ingestion_outlasts_recent_window(
        self, feed, warm, monkeypatch
    ):
        """Ingestion taking > RECENT_FETCH_SECONDS must not leave every warm
        symbol to a single-symbol fetch: the second prefetch (0 requests when
        all are recent) re-batches them."""
        clock = {"t": datetime.now(timezone.utc)}

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock["t"] if tz is None else clock["t"].astimezone(tz)

        monkeypatch.setattr(nc, "datetime", FakeDT)
        sig = _signal(monkeypatch, ingest=False)

        def slow_ingest(self, symbols):
            clock["t"] = clock["t"] + timedelta(seconds=fns.RECENT_FETCH_SECONDS + 100)

        monkeypatch.setattr(nc.NewsCatalystSignal, "_run_multi_source_ingestion", slow_ingest)
        feed.calls.clear()
        _run_pre_compute(sig, warm)
        singles = [c for c in feed.calls if len(c["symbols"]) == 1]
        assert singles == [], f"{len(singles)} single-symbol fetches after a slow ingestion"
        assert len(feed.batch_calls()) >= 2  # one before the ingestion, one after


class TestBr002FlagNotSetOnFailedPrefetch:
    def test_no_prefetched_flag_left_behind(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")

        def boom():
            raise RuntimeError("store down")

        monkeypatch.setattr("data.fmp_news_store.get_news_store", boom)
        s = nc.NewsCatalystSignal.__new__(nc.NewsCatalystSignal)
        s._prefetch_for_cycle(["AAPL"])  # never raises
        assert not getattr(s, "_headlines_prefetched", False)
