"""FMP PR 7: the batched news refresh runs BEFORE the first per-symbol news reader.

Live 2026-12-01: ``NewsCatalystSignal.pre_compute`` ran the multi-source ingestion
(``FMPNewsSource.fetch_range`` -> ``FMPNewsStore.ensure_fresh``, one ``/news/stock``
request per symbol) before ``_score_via_provider``'s batch prefetch, so 101 warm
symbols were fetched one by one, became "recent", and the batch skipped them.
Plan: ``.claude/fmp_pr7_news_batch_first_implementation_plan.md``.
"""

from __future__ import annotations

import types
from datetime import datetime, timedelta, timezone
from typing import List

import pandas as pd
import pytest

import data.fmp_news_store as fns
import signals.news_catalyst as nc
from settings import settings

# Reuse the PR 5 fake merged stream and helpers (``feed`` is a fixture).
from tests.test_fmp_pr5_news_batched_stream import (  # noqa: F401
    FakeStream,
    _art,
    _direct_cov,
    feed,
)

HOUR = timedelta(hours=1)
N = 12


def _symbols() -> List[str]:
    return [f"T{i:03d}" for i in range(N)]


def _signal(monkeypatch, *, ingest: bool = True):
    """A NewsCatalystSignal whose multi-source ingestion is the real
    ``FMPNewsSource`` (what reads the shared store per symbol), with the
    archive/DB side stubbed out."""
    from data.sentiment_sources import FMPNewsSource

    sig = nc.NewsCatalystSignal.__new__(nc.NewsCatalystSignal)
    sig._news_scores, sig._news_archive_scores, sig._earnings_dt = {}, {}, {}
    sig._sentiment_credibility = {}
    monkeypatch.setattr(nc, "fetch_next_earnings_any", lambda sym: None)
    monkeypatch.setattr(nc.NewsCatalystSignal, "_read_sentiment_credibility_aggregate", lambda self: None)
    monkeypatch.setattr(nc.NewsCatalystSignal, "_archive_news_history", lambda self, scores: None)
    monkeypatch.setattr(nc.NewsCatalystSignal, "_build_archive_scores", lambda self, syms: {})
    if ingest:
        src = FMPNewsSource()

        def _ingest(self, symbols):
            now = datetime.now(timezone.utc)
            for sym in symbols:
                src.fetch_range(sym, now - timedelta(days=7), now)

        monkeypatch.setattr(nc.NewsCatalystSignal, "_run_multi_source_ingestion", _ingest)
    return sig


def _warm_store(feed: FakeStream, symbols: List[str]):
    real_now = datetime.now(timezone.utc).replace(microsecond=0)
    store = fns.FMPNewsStore()
    for i, sym in enumerate(symbols):
        _direct_cov(store, sym, real_now - HOUR, last_full_walk=real_now - HOUR)
        feed.articles[sym] = [_art(sym, real_now - timedelta(minutes=10 + i), i)]
    feed.calls.clear()
    return real_now


def _run_pre_compute(sig, symbols):
    ctx = types.SimpleNamespace(
        news_sentiment_scores={}, earnings_dates={}, sentiment_credibility_scores={},
    )
    sig.pre_compute(pd.DataFrame({"Symbol": symbols}), ctx)
    return ctx


@pytest.fixture
def warm(feed, monkeypatch, tmp_path):
    monkeypatch.setattr(fns, "_root_override", tmp_path / "store")
    monkeypatch.setattr(settings, "FMP_NEWS_BATCH_PAGE_LIMIT", 250)
    symbols = _symbols()
    _warm_store(feed, symbols)
    return symbols


class TestBatchRunsBeforeFirstReader:
    def test_warm_cycle_with_ingestion_first_uses_batch_requests_only(self, feed, warm, monkeypatch):
        sig = _signal(monkeypatch)
        _run_pre_compute(sig, warm)
        singles = [c for c in feed.calls if len(c["symbols"]) == 1]
        assert singles == []
        # 12 symbols fit one batch of FMP_NEWS_BATCH_SYMBOLS=20.
        assert len(feed.batch_calls()) >= 1
        assert len(feed.calls) == len(feed.batch_calls()) <= 2

    def test_prefetch_runs_before_the_ingestion_and_again_after_it(self, feed, warm, monkeypatch):
        sig = _signal(monkeypatch)
        events: List[str] = []
        real_prefetch = nc._prefetch_company_headlines
        monkeypatch.setattr(
            nc, "_prefetch_company_headlines",
            lambda *a, **k: (events.append("prefetch"), real_prefetch(*a, **k))[1],
        )
        real_ingest = nc.NewsCatalystSignal._run_multi_source_ingestion
        monkeypatch.setattr(
            nc.NewsCatalystSignal, "_run_multi_source_ingestion",
            lambda self, syms: (events.append("ingest"), real_ingest(self, syms))[1],
        )
        _run_pre_compute(sig, warm)
        # first, before the ingestion; _score_via_provider always runs its own
        # pass after it (no requests when all are recent: batch review 14 br001)
        assert events == ["prefetch", "ingest", "prefetch"]

    def test_second_prefetch_pass_is_a_noop_on_requests(self, feed, warm):
        now = datetime.now(timezone.utc)
        nc._prefetch_company_headlines(warm, 7, now)
        first = len(feed.calls)
        assert first >= 1
        nc._prefetch_company_headlines(warm, 7, now)
        assert len(feed.calls) == first

    def test_scores_cover_every_symbol(self, feed, warm, monkeypatch):
        sig = _signal(monkeypatch)
        _run_pre_compute(sig, warm)
        assert set(sig._news_scores) == set(warm)


class TestGatesAndFailure:
    @pytest.mark.parametrize("gate", ["enabled", "key", "batch1"])
    def test_gates_off_issue_no_batch_requests(self, feed, warm, monkeypatch, gate):
        if gate == "enabled":
            monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", False)
        elif gate == "key":
            monkeypatch.setattr(settings, "FMP_API_KEY", "")
        else:
            monkeypatch.setattr(settings, "FMP_NEWS_BATCH_SYMBOLS", 1)
        sig = _signal(monkeypatch, ingest=False)
        _run_pre_compute(sig, warm)
        assert feed.batch_calls() == []
        if gate != "batch1":
            assert feed.calls == []

    def test_batch_failure_still_lets_per_symbol_reads_run(self, feed, warm, monkeypatch):
        feed.fail = lambda call: len(call["symbols"]) > 1
        sig = _signal(monkeypatch)
        _run_pre_compute(sig, warm)
        singles = [c for c in feed.calls if len(c["symbols"]) == 1]
        assert singles, "per-symbol path must still run after a failed batch"
        assert len(feed.calls[0]["symbols"]) > 1, "the batch is tried before any per-symbol read"
        assert set(sig._news_scores) == set(warm)

    def test_prefetch_exception_never_raises_and_per_symbol_reads_run(self, feed, warm, monkeypatch):
        def boom(self, *a, **k):
            raise RuntimeError("store exploded")

        attempts: List[str] = []
        monkeypatch.setattr(
            fns.FMPNewsStore, "refresh_batch",
            lambda self, *a, **k: (attempts.append("batch"), boom(self))[1],
        )
        sig = _signal(monkeypatch)
        _run_pre_compute(sig, warm)  # must not raise
        assert attempts and len(attempts) <= 2
        assert any(len(c["symbols"]) == 1 for c in feed.calls)
