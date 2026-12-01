"""Batch review 14, br010: the sentiment ingestion's FMP news source accepts the
batched refresh's coverage (< RECENT_FETCH_SECONDS old) instead of one
incremental request per symbol every cycle, without opening a gap.

Live 2026-12-01 14:15 ET: ``refresh_batch`` made 12 batch requests, then 77
single-symbol ``/news/stock`` requests followed because
``ensure_fresh(require_through=until)`` never counted coverage set a minute
earlier as recent. Doc: ``docs/known_issues/batch_review_14_fixes_2026_12.md``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import data.fmp_news_store as fns
from data.sentiment_sources import CompositeSentimentSource, FMPNewsSource
from tests.test_fmp_pr5_news_batched_stream import _art, _direct_cov, feed  # noqa: F401

SYMS = [f"G{i:02d}" for i in range(6)]


@pytest.fixture
def store(feed, monkeypatch, tmp_path):
    monkeypatch.setattr(fns, "_root_override", tmp_path / "store")
    return fns.FMPNewsStore()


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _composite():
    comp = CompositeSentimentSource.__new__(CompositeSentimentSource)
    return comp


def test_batch_first_then_source_makes_zero_per_symbol_requests(feed, store):
    now = _now()
    for i, sym in enumerate(SYMS):
        _direct_cov(store, sym, now - timedelta(hours=1))
        feed.articles[sym] = [_art(sym, now - timedelta(minutes=20 + i), i)]
    store.refresh_batch(SYMS, now - timedelta(days=7), now=now - timedelta(seconds=60))  # a minute earlier
    feed.calls.clear()

    src = FMPNewsSource()
    for sym in SYMS:
        docs, reached = src.fetch_range(sym, now - timedelta(days=2), now)
        assert reached is not None and docs, sym
    assert feed.calls == [], f"{len(feed.calls)} per-symbol requests after the batch"


def test_coverage_older_than_the_grace_still_fetches(feed, store):
    now = _now()
    sym = SYMS[0]
    _direct_cov(store, sym, now - timedelta(seconds=fns.RECENT_FETCH_SECONDS + 60))
    feed.articles[sym] = [_art(sym, now - timedelta(minutes=20), 1)]
    FMPNewsSource().fetch_range(sym, now - timedelta(days=2), now)
    assert len(feed.calls) == 1  # the incremental request is still made


def test_no_gap_between_consecutive_ingestions(feed, store, monkeypatch):
    """Ingestion 1 accepts coverage ending ~100 s ago and persists THAT as its
    fetched-through mark; an article published in the last 100 s is therefore
    asked for again by ingestion 2 (overlap 0), never skipped."""
    now = _now()
    sym = SYMS[0]
    covered = now - timedelta(seconds=100)
    _direct_cov(store, sym, covered)
    late = now - timedelta(seconds=50)  # published after the store's coverage
    feed.articles[sym] = [_art(sym, now - timedelta(minutes=30), 1), _art(sym, late, 2)]

    src = FMPNewsSource()
    comp = _composite()
    lookback = now - timedelta(days=2)
    docs1, interval1 = comp._fetch_with_coverage(src, sym, None, lookback, timedelta(0), now)
    assert interval1 is not None
    lo, hi = interval1
    assert abs((hi - covered).total_seconds()) <= 1, "mark must be the covered time, not now"
    assert not any(d.text_content.endswith("headline 2") for d in docs1)  # not yet fetched
    assert feed.calls == []

    # Ingestion 2, after the grace has passed (store goes incremental).
    monkeypatch.setattr(fns, "RECENT_FETCH_SECONDS", 0.0)
    later = datetime.now(timezone.utc)
    docs2, interval2 = comp._fetch_with_coverage(src, sym, (lo, hi), lookback, timedelta(0), later)
    assert any(d.text_content.endswith("headline 2") for d in docs2), "the article in the gap was lost"
    assert interval2 is not None and interval2[1] >= late
