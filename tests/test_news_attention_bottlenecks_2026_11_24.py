"""NewsCatalyst / Attention daemon bottleneck fixes (2026-11-24).

- incremental FMP headline fetch (``signals.news_catalyst._fetch_company_headlines_fmp``)
- batched FinBERT cache read (``HistoricalStore.get_finbert_scores``)
- pytrends overlay cooldowns (``data.attention_sources._fetch_pytrends_attention_score``)
- Wikipedia 404 negative cache (``WikipediaPageviewsSource.fetch_daily_series``)
"""

from __future__ import annotations

import sys
import types
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pandas as pd
import pytest

import data.attention_sources as attn
import signals.news_catalyst as nc
from data.fmp_client import FMPUnavailable, NEWS_TZ


# ---------------------------------------------------------------------------
# Incremental headline fetch
# ---------------------------------------------------------------------------

PAGE_LIMIT = 3


def _article(i: int, base: datetime) -> Dict[str, Any]:
    published = (base - timedelta(minutes=10 * i)).astimezone(NEWS_TZ)
    return {
        "title": f"Headline {i}",
        "publishedDate": published.strftime("%Y-%m-%d %H:%M:%S"),
        "url": f"https://example.test/a/{i}",
        "site": "example",
        "text": f"body {i}",
    }


class _FakeFeed:
    """FMP stock_news stand-in: newest-first pages of ``PAGE_LIMIT``."""

    def __init__(self, articles: List[Dict[str, Any]]):
        self.articles = articles
        self.calls: List[int] = []
        self.fail_pages: set = set()

    def __call__(self, symbol, *, from_date=None, to_date=None, page=0, limit=100):
        self.calls.append(page)
        if page in self.fail_pages:
            raise FMPUnavailable("boom")
        start = page * limit
        return [dict(a) for a in self.articles[start:start + limit]]


@pytest.fixture
def headline_env(monkeypatch):
    from settings import settings

    nc.reset_headline_cache()
    monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
    monkeypatch.setattr(settings, "FMP_NEWS_PAGE_LIMIT", PAGE_LIMIT)
    monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 10)
    monkeypatch.setattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 21600.0)
    clock = {"t": 1000.0}
    monkeypatch.setattr(nc, "_headline_now_monotonic", lambda: clock["t"])
    base = datetime.now(timezone.utc).replace(microsecond=0, second=0)
    feed = _FakeFeed([_article(i, base) for i in range(8)])  # 3 pages: 3, 3, 2
    monkeypatch.setattr("data.fmp_client.stock_news", feed)
    yield feed, clock, base
    nc.reset_headline_cache()


def _full_fetch_now(monkeypatch) -> List[Dict[str, Any]]:
    from settings import settings

    monkeypatch.setattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 0.0)
    try:
        return nc._fetch_company_headlines_fmp("AAPL", 7)
    finally:
        monkeypatch.setattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 21600.0)


class TestIncrementalHeadlineFetch:
    def test_stops_early_at_known_article_and_matches_full_fetch(self, headline_env, monkeypatch):
        feed, clock, base = headline_env
        first = nc._fetch_company_headlines_fmp("AAPL", 7)
        assert feed.calls == [0, 1, 2]
        assert len(first) == 8

        # Two newer articles arrive at the top of the feed.
        newer = [_article(-2, base), _article(-1, base)]
        feed.articles = newer + feed.articles
        feed.calls.clear()
        clock["t"] += 3600.0

        merged = nc._fetch_company_headlines_fmp("aapl", 7)
        assert feed.calls == [0]  # page 0 holds a known article -> stop
        assert [h["headline"] for h in merged[:2]] == ["Headline -2", "Headline -1"]

        feed.calls.clear()
        full = _full_fetch_now(monkeypatch)
        assert merged == full

    def test_mutating_the_result_does_not_touch_the_cache(self, headline_env):
        feed, clock, _ = headline_env
        out = nc._fetch_company_headlines_fmp("AAPL", 7)
        out[0]["headline"] = "mutated"
        clock["t"] += 60.0
        again = nc._fetch_company_headlines_fmp("AAPL", 7)
        assert again[0]["headline"] == "Headline 0"

    def test_full_refresh_after_ttl(self, headline_env):
        feed, clock, _ = headline_env
        nc._fetch_company_headlines_fmp("AAPL", 7)
        feed.calls.clear()
        clock["t"] += 21600.0
        nc._fetch_company_headlines_fmp("AAPL", 7)
        assert feed.calls == [0, 1, 2]

    def test_full_refresh_at_the_jittered_interval_not_before(self, headline_env):
        feed, clock, _ = headline_env
        refresh_after = nc._headline_full_refresh_seconds("AAPL", 21600.0)
        nc._fetch_company_headlines_fmp("AAPL", 7)
        feed.calls.clear()
        clock["t"] += refresh_after - 1.0
        nc._fetch_company_headlines_fmp("AAPL", 7)
        assert feed.calls == [0]  # still incremental
        feed.calls.clear()
        clock["t"] += 1.0
        nc._fetch_company_headlines_fmp("AAPL", 7)
        assert feed.calls == [0, 1, 2]

    def test_new_et_date_alone_does_not_force_a_full_refresh(self, headline_env, monkeypatch):
        """The ET-date trigger fired for every symbol at once; it is gone.
        Only the (jittered) TTL forces a full refetch."""
        feed, clock, _ = headline_env
        nc._fetch_company_headlines_fmp("AAPL", 7)
        feed.calls.clear()
        clock["t"] += 60.0
        nc._fetch_company_headlines_fmp("AAPL", 7)
        assert feed.calls == [0]

    def test_partial_full_fetch_is_returned_but_not_cached(self, headline_env):
        feed, clock, _ = headline_env
        feed.fail_pages = {1}
        partial = nc._fetch_company_headlines_fmp("AAPL", 7)
        assert [h["headline"] for h in partial] == ["Headline 0", "Headline 1", "Headline 2"]
        assert ("AAPL", 7) not in nc._HEADLINE_CACHE

        feed.fail_pages = set()
        feed.calls.clear()
        clock["t"] += 60.0
        full = nc._fetch_company_headlines_fmp("AAPL", 7)
        assert feed.calls == [0, 1, 2]
        assert len(full) == 8

    def test_page0_failure_on_incremental_returns_cache_unchanged(self, headline_env):
        feed, clock, _ = headline_env
        first = nc._fetch_company_headlines_fmp("AAPL", 7)
        feed.fail_pages = {0}
        clock["t"] += 60.0
        out = nc._fetch_company_headlines_fmp("AAPL", 7)
        assert out == first

    def test_unsorted_page_never_ends_the_fetch_early(self, headline_env):
        feed, clock, base = headline_env
        nc._fetch_company_headlines_fmp("AAPL", 7)
        # Oldest-first ordering: page 0 contains known articles but ascends.
        feed.articles = list(reversed(feed.articles))
        feed.calls.clear()
        clock["t"] += 60.0
        nc._fetch_company_headlines_fmp("AAPL", 7)
        assert feed.calls == [0, 1, 2]

    def test_ttl_zero_disables_the_cache(self, headline_env, monkeypatch):
        from settings import settings

        feed, clock, _ = headline_env
        monkeypatch.setattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 0.0)
        nc._fetch_company_headlines_fmp("AAPL", 7)
        assert nc._HEADLINE_CACHE == {}

    def test_fmp_disabled_caches_nothing(self, headline_env, monkeypatch):
        from settings import settings

        monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", False)
        assert nc._fetch_company_headlines_fmp("AAPL", 7) == []
        assert nc._HEADLINE_CACHE == {}


class TestHeadlineRefreshJitter:
    def test_factor_is_deterministic_and_within_half_to_full_ttl(self):
        symbols = [f"SYM{i}" for i in range(200)] + ["AAPL", "MSFT", "brk.b"]
        for sym in symbols:
            v = nc._headline_full_refresh_seconds(sym, 21600.0)
            assert 10800.0 <= v <= 21600.0
            assert v == nc._headline_full_refresh_seconds(sym.lower(), 21600.0)
        # crc32 is stable across processes (unlike the salted hash()).
        import zlib
        expected = 21600.0 * (0.5 + 0.5 * zlib.crc32(b"AAPL") / float(0xFFFFFFFF))
        assert nc._headline_full_refresh_seconds("AAPL", 21600.0) == expected

    def test_intervals_are_spread_across_symbols(self):
        values = {round(nc._headline_full_refresh_seconds(f"SYM{i}", 21600.0)) for i in range(50)}
        assert len(values) > 40
        assert max(values) - min(values) > 21600.0 * 0.3

    def test_symbols_filled_together_refresh_at_different_times(self, headline_env):
        feed, clock, _ = headline_env
        a, b = "AAPL", "MSFT"
        ra = nc._headline_full_refresh_seconds(a, 21600.0)
        rb = nc._headline_full_refresh_seconds(b, 21600.0)
        assert ra != rb
        nc._fetch_company_headlines_fmp(a, 7)
        nc._fetch_company_headlines_fmp(b, 7)
        early, late = sorted([(ra, a), (rb, b)])
        clock["t"] += early[0]
        feed.calls.clear()
        nc._fetch_company_headlines_fmp(early[1], 7)
        assert feed.calls == [0, 1, 2]  # full refresh due
        feed.calls.clear()
        nc._fetch_company_headlines_fmp(late[1], 7)
        assert feed.calls == [0]  # still inside its own interval


class TestIncrementalWindowCap:
    def test_incremental_equals_full_fetch_under_a_small_page_cap(
        self, headline_env, monkeypatch,
    ):
        """With FMP_NEWS_MAX_PAGES x FMP_NEWS_PAGE_LIMIT = 6, a full fetch
        returns the newest 6 articles. The incremental path must return the
        same list after every cycle, never a growing union."""
        from settings import settings

        feed, clock, base = headline_env
        monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 2)
        first = nc._fetch_company_headlines_fmp("AAPL", 7)
        assert len(first) == 6
        for cycle in range(1, 5):
            # One newer article arrives at the top each cycle.
            feed.articles = [_article(-cycle, base)] + feed.articles
            clock["t"] += 600.0
            feed.calls.clear()
            incremental = nc._fetch_company_headlines_fmp("AAPL", 7)
            assert feed.calls == [0]  # stayed incremental
            full = _full_fetch_now(monkeypatch)
            assert incremental == full
            assert len(incremental) == 6
            assert incremental[0]["headline"] == f"Headline {-cycle}"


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
