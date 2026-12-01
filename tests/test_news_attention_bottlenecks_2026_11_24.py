"""NewsCatalyst / Attention daemon bottleneck fixes (2026-11-24).

- incremental FMP headline fetch (moved to tests/test_fmp_news_store.py in FMP PR 3)
- batched FinBERT cache read (``HistoricalStore.get_finbert_scores``)
- pytrends overlay cooldowns (``data.attention_sources._fetch_pytrends_attention_score``)
- Wikipedia 404 negative cache (``WikipediaPageviewsSource.fetch_daily_series``)
"""

from __future__ import annotations

import sys
import types
from datetime import date
from unittest.mock import MagicMock

import pandas as pd
import pytest

import data.attention_sources as attn
import signals.news_catalyst as nc


# ---------------------------------------------------------------------------
# Incremental headline fetch
# ---------------------------------------------------------------------------
# The in-memory headline-window cache these tests pinned
# (``_HEADLINE_CACHE``, ``_headline_full_refresh_seconds``) was replaced by the
# persisted per-symbol news store in FMP PR 3. Its equivalents (stop at an
# already-stored article, a partial walk records no coverage, a page-0 failure
# serves what is stored, an unsorted page never ends the walk early, the
# jittered weekly re-walk, re-walk 0 = full walk every call, FMP off = no
# request, incremental window == full-fetch window) live in
# tests/test_fmp_news_store.py.

# ---------------------------------------------------------------------------
# Batched FinBERT cache read
# ---------------------------------------------------------------------------

class TestBatchedFinbertRead:
    def test_batched_read_equals_per_row_reads(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert_batch.db"))
        headlines = [f"headline {i}" for i in range(1203)]  # > 2 chunks of 500
        hashes = [nc._content_hash(h) for h in headlines]
        store.save_finbert_scores({
            h: {"positive": 0.1 + i * 1e-4, "neutral": 0.5, "negative": 0.2}
            for i, h in enumerate(hashes) if i % 3 != 0
        })
        lookup = hashes + [nc._content_hash("never scored")]
        batched = store.get_finbert_scores(lookup)
        per_row = {h: store.get_finbert_score(h) for h in lookup}
        assert batched == {h: v for h, v in per_row.items() if v is not None}
        assert len(batched) == sum(1 for i in range(1203) if i % 3 != 0)

    def test_batched_read_failure_returns_empty(self, tmp_path, monkeypatch):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert_fail.db"))
        monkeypatch.setattr(store, "Session", MagicMock(side_effect=RuntimeError("db down")))
        assert store.get_finbert_scores(["abc"]) == {}
        assert store.get_finbert_scores([]) == {}

    def test_score_headlines_uses_batched_read_with_identical_results(self, tmp_path, monkeypatch):
        from settings import settings
        from data import historical_store as hs

        db = str(tmp_path / "finbert_sh.db")
        real_cls = hs.HistoricalStore
        monkeypatch.setattr(hs, "HistoricalStore", lambda *a, **k: real_cls(db_path=db))
        monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", True)
        monkeypatch.setattr(settings, "FINBERT_SCORE_CACHE_ENABLED", True)

        headlines = ["Stock surges on record profit", "Shares plunge after lawsuit", "Flat day"]
        def _fake_finbert(batch, **kwargs):  # only FinBERT scores are cached (audit f0209)
            return [[{"label": "positive", "score": 0.6}, {"label": "neutral", "score": 0.3},
                     {"label": "negative", "score": 0.1}] for _ in batch]

        first = nc.score_headlines(headlines, pipeline=_fake_finbert)  # fills the cache
        store = real_cls(db_path=db)
        calls = {"n": 0}
        orig = real_cls.get_finbert_score

        def _counting(self, h):
            calls["n"] += 1
            return orig(self, h)

        monkeypatch.setattr(real_cls, "get_finbert_score", _counting)
        second = nc.score_headlines(headlines, pipeline=_fake_finbert)
        assert second == first
        assert calls["n"] == 0  # per-row reads no longer used
        assert store.get_finbert_scores([nc._content_hash(h) for h in headlines]).keys() == {
            nc._content_hash(h) for h in headlines
        }


# ---------------------------------------------------------------------------
# pytrends overlay cooldowns
# ---------------------------------------------------------------------------

class TooManyRequestsError(Exception):
    pass


@pytest.fixture
def fake_pytrends(monkeypatch):
    attn.reset_attention_caches()
    built = {"n": 0}
    behavior = {"raise": None}

    class _TrendReq:
        def __init__(self, *a, **k):
            built["n"] += 1

        def build_payload(self, *a, **k):
            if behavior["raise"] is not None:
                raise behavior["raise"]

        def interest_over_time(self):
            return pd.DataFrame({"AAPL": [10.0, 20.0, 30.0]})

    pkg = types.ModuleType("pytrends")
    req = types.ModuleType("pytrends.request")
    req.TrendReq = _TrendReq
    pkg.request = req
    monkeypatch.setitem(sys.modules, "pytrends", pkg)
    monkeypatch.setitem(sys.modules, "pytrends.request", req)
    monkeypatch.setattr("data.google_trends_client.is_in_cooldown", lambda: False)
    # The overlay shares google_trends_client's request spacing: no real sleeps.
    monkeypatch.setattr(
        "settings.settings.GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS", 0.0,
    )
    from data import google_trends_client
    google_trends_client.reset_limiter_state()
    yield built, behavior
    attn.reset_attention_caches()
    google_trends_client.reset_limiter_state()


class TestPytrendsCooldown:
    def test_skipped_while_google_trends_client_cools_down(self, fake_pytrends, monkeypatch):
        built, _ = fake_pytrends
        monkeypatch.setattr("data.google_trends_client.is_in_cooldown", lambda: True)
        assert attn._fetch_pytrends_attention_score("AAPL", 90) is None
        assert built["n"] == 0

    def test_skipped_after_three_429s_until_cooldown_ends(self, fake_pytrends, monkeypatch):
        built, behavior = fake_pytrends
        behavior["raise"] = TooManyRequestsError("The request failed: Google returned a response with code 429")
        for _ in range(3):
            assert attn._fetch_pytrends_attention_score("AAPL", 90) is None
        assert built["n"] == 3
        assert attn._fetch_pytrends_attention_score("AAPL", 90) is None
        assert built["n"] == 3  # in cooldown: no client built

        behavior["raise"] = None
        monkeypatch.setattr(attn, "_pytrends_cooldown_until", attn.time.monotonic() - 1.0)
        score = attn._fetch_pytrends_attention_score("AAPL", 90)
        assert score is not None and built["n"] == 4

    def test_non_429_failures_do_not_open_the_cooldown(self, fake_pytrends):
        built, behavior = fake_pytrends
        behavior["raise"] = ValueError("malformed response")
        for _ in range(4):
            assert attn._fetch_pytrends_attention_score("AAPL", 90) is None
        assert built["n"] == 4

    def test_reset_clears_the_cooldown(self, fake_pytrends):
        built, behavior = fake_pytrends
        behavior["raise"] = TooManyRequestsError("429")
        for _ in range(3):
            attn._fetch_pytrends_attention_score("AAPL", 90)
        attn.reset_attention_caches()
        behavior["raise"] = None
        assert attn._fetch_pytrends_attention_score("AAPL", 90) is not None


# ---------------------------------------------------------------------------
# Wikipedia 404 negative cache
# ---------------------------------------------------------------------------

def _resp(status: int):
    r = MagicMock()
    r.status_code = status
    r.headers = {}
    if status >= 400:
        r.raise_for_status.side_effect = RuntimeError(f"HTTP {status}")
    r.json.return_value = {"items": [{"timestamp": "2026070100", "views": 10}]}
    return r


@pytest.fixture
def wiki_env(monkeypatch):
    attn.reset_attention_caches()
    monkeypatch.setattr(attn, "_wiki_throttle", lambda: None)
    yield
    attn.reset_attention_caches()


class TestWikipedia404NegativeCache:
    def test_404_title_is_not_requested_again_same_day(self, wiki_env, monkeypatch):
        get = MagicMock(return_value=_resp(404))
        monkeypatch.setattr(attn.requests, "get", get)
        src = attn.WikipediaPageviewsSource()
        assert src.fetch_daily_series("No Such Article", 30) is None
        assert src.fetch_daily_series("No Such Article", 30) is None
        assert src.fetch_daily_series("No Such Article", 60) is None
        assert get.call_count == 1

    def test_404_cache_expires_on_new_utc_day(self, wiki_env, monkeypatch):
        get = MagicMock(return_value=_resp(404))
        monkeypatch.setattr(attn.requests, "get", get)
        day = {"d": date(2026, 11, 24)}
        monkeypatch.setattr(attn, "_wiki_today", lambda: day["d"])
        src = attn.WikipediaPageviewsSource()
        src.fetch_daily_series("Gone", 30)
        day["d"] = date(2026, 11, 25)
        src.fetch_daily_series("Gone", 30)
        assert get.call_count == 2

    def test_other_titles_still_fetched_and_reset_clears(self, wiki_env, monkeypatch):
        get = MagicMock(side_effect=lambda url, **k: _resp(404 if "Gone" in url else 200))
        monkeypatch.setattr(attn.requests, "get", get)
        src = attn.WikipediaPageviewsSource()
        assert src.fetch_daily_series("Gone", 30) is None
        assert src.fetch_daily_series("Apple Inc.", 30) == {"2026-07-01": 10.0}
        attn.reset_attention_caches()
        src.fetch_daily_series("Gone", 30)
        assert get.call_count == 3
