"""The persisted per-symbol FMP news store (FMP PR 3, ``data/fmp_news_store.py``).

Once a symbol's news window is stored, a cycle asks FMP only for the newest gap
(one small page), the news catalyst signal and ``FMPNewsSource`` share that one
fetch, a restart is warm, and nothing published after ``now`` is ever served.
Every test runs against the per-test store dir the root ``conftest.py`` sets up
(``_isolate_fmp_news_store_in_tests``) and a fake ``data.fmp_client.stock_news``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

import data.fmp_news_store as fns
from data.fmp_client import FMPUnavailable, NEWS_TZ
from settings import settings


# ---------------------------------------------------------------------------
# Fake FMP /news/stock
# ---------------------------------------------------------------------------


def _art(symbol: str, published: datetime, n: int) -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "publishedDate": published.astimezone(NEWS_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "title": f"{symbol} headline {n}",
        "url": f"https://example.test/{symbol}/{n}",
        "site": "example.test",
        "publisher": "Example",
        "text": "x" * 200,  # the body FMP sends (and the store does not keep)
    }


class FakeNews:
    """Newest-first pages over ``articles[symbol]``, filtered by FMP's
    date-granular ``from``/``to`` (read as US/Eastern dates). Counts calls and
    response bytes per symbol."""

    def __init__(self) -> None:
        self.articles: Dict[str, List[Dict[str, Any]]] = {}
        self.calls: List[Dict[str, Any]] = []
        self.fail: Optional[Any] = None  # callable(call) -> bool
        self.oldest_first = False
        self.lock = threading.Lock()

    def add(self, symbol: str, published: datetime, n: int) -> None:
        self.articles.setdefault(symbol, []).append(_art(symbol, published, n))

    def __call__(self, symbols, *, from_date=None, to_date=None, page=0, limit=100):
        call = {"symbol": symbols, "from": from_date, "to": to_date, "page": page, "limit": limit}
        with self.lock:
            self.calls.append(call)
        if self.fail is not None and self.fail(call):
            call["bytes"] = 0
            raise FMPUnavailable("simulated outage")
        rows = [
            a for a in self.articles.get(symbols, [])
            if (from_date is None or a["publishedDate"][:10] >= from_date)
            and (to_date is None or a["publishedDate"][:10] <= to_date)
        ]
        rows.sort(key=lambda a: a["publishedDate"], reverse=not self.oldest_first)
        out = [dict(a) for a in rows[page * limit:(page + 1) * limit]]
        call["bytes"] = len(json.dumps(out))
        return out

    def for_symbol(self, symbol: str) -> List[Dict[str, Any]]:
        return [c for c in self.calls if c["symbol"] == symbol]


@pytest.fixture
def feed(monkeypatch):
    fake = FakeNews()
    monkeypatch.setattr("data.fmp_client.stock_news", fake)
    monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
    monkeypatch.setattr(settings, "FMP_NEWS_PAGE_LIMIT", 50)
    monkeypatch.setattr(settings, "FMP_NEWS_INCREMENTAL_PAGE_LIMIT", 20)
    monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 10)
    monkeypatch.setattr(settings, "NEWS_LOOKBACK_DAYS", 7)
    monkeypatch.setattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 604800.0)
    monkeypatch.setattr(settings, "FINBERT_ENABLED", False)
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False)
    return fake


NOW = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)


def _seed(fake: FakeNews, symbol: str = "AAPL", count: int = 30, until: datetime = NOW,
          step: timedelta = timedelta(hours=4)) -> None:
    for i in range(count):
        fake.add(symbol, until - timedelta(minutes=5) - step * i, i)


def _ensure(store: fns.FMPNewsStore, now: datetime, symbol: str = "AAPL", days: int = 7, **kw):
    return store.ensure_fresh(symbol, now - timedelta(days=days), now=now, **kw)


# ---------------------------------------------------------------------------
# Cold walk, coverage, warm incremental
# ---------------------------------------------------------------------------


class TestColdAndWarm:
    def test_cold_store_runs_one_full_walk_and_records_coverage(self, feed):
        _seed(feed)
        store = fns.FMPNewsStore()
        win = _ensure(store, NOW)
        calls = feed.for_symbol("AAPL")
        assert [c["page"] for c in calls] == [0]  # 30 < 50: one short page
        assert calls[0]["limit"] == 50
        assert calls[0]["from"] == (NOW - timedelta(days=7)).date().isoformat()
        assert win.mode == "full_walk" and win.complete and win.available
        cov_from, cov_to = store.coverage("AAPL")
        assert cov_to == NOW
        assert cov_from <= NOW - timedelta(days=7)
        assert win.reached == cov_from
        # Served newest first, only [window start, now].
        stamps = [a["datetime"] for a in win.articles]
        assert stamps == sorted(stamps, reverse=True)
        assert all(NOW.timestamp() - 7 * 86400 <= s <= NOW.timestamp() for s in stamps)
        assert {a["_provider"] for a in win.articles} == {"fmp"}
        assert "summary" not in win.articles[0]  # the body is not kept

    def test_warm_store_sends_one_small_newest_gap_request(self, feed):
        _seed(feed)
        store = fns.FMPNewsStore()
        _ensure(store, NOW)
        feed.calls.clear()
        later = NOW + timedelta(hours=1)
        feed.add("AAPL", later - timedelta(minutes=10), 100)
        win = _ensure(store, later)
        calls = feed.for_symbol("AAPL")
        assert len(calls) == 1
        assert calls[0]["page"] == 0
        assert calls[0]["limit"] == 20
        assert calls[0]["from"] == (NOW - timedelta(days=1)).date().isoformat()
        assert win.mode == "incremental"
        assert win.articles[0]["headline"] == "AAPL headline 100"
        assert store.coverage("AAPL")[1] == later

    def test_recently_fetched_symbol_makes_no_request(self, feed):
        _seed(feed)
        store = fns.FMPNewsStore()
        _ensure(store, NOW)
        feed.calls.clear()
        win = _ensure(store, NOW + timedelta(seconds=fns.RECENT_FETCH_SECONDS - 1))
        assert feed.calls == []
        assert win.mode == "recent" and win.complete

    def test_new_store_instance_after_restart_is_warm(self, feed):
        _seed(feed)
        _ensure(fns.FMPNewsStore(), NOW)
        feed.calls.clear()
        restarted = fns.FMPNewsStore()  # a new process opens the same file
        win = _ensure(restarted, NOW + timedelta(hours=1))
        assert len(feed.calls) == 1 and feed.calls[0]["limit"] == 20
        assert win.mode == "incremental" and len(win.articles) > 0

    def test_incremental_pages_until_a_page_reaches_a_stored_article(self, feed):
        _seed(feed)
        store = fns.FMPNewsStore()
        _ensure(store, NOW)
        feed.calls.clear()
        later = NOW + timedelta(hours=2)
        for i in range(25):  # more new articles than one small page
            feed.add("AAPL", later - timedelta(minutes=1 + i), 200 + i)
        win = _ensure(store, later)
        assert [c["page"] for c in feed.for_symbol("AAPL")] == [0, 1]
        headlines = {a["headline"] for a in win.articles}
        assert {f"AAPL headline {200 + i}" for i in range(25)} <= headlines

    def test_quiet_symbol_stops_at_an_empty_page(self, feed):
        store = fns.FMPNewsStore()
        win = _ensure(store, NOW)
        assert win.complete and win.available and win.articles == []
        feed.calls.clear()
        win = _ensure(store, NOW + timedelta(hours=1))
        assert len(feed.calls) == 1 and win.complete and win.articles == []

    def test_unsorted_page_never_ends_the_walk_early(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_INCREMENTAL_PAGE_LIMIT", 5)
        _seed(feed, count=12, step=timedelta(minutes=30))
        store = fns.FMPNewsStore()
        _ensure(store, NOW)
        feed.calls.clear()
        feed.oldest_first = True  # page 0 holds stored articles but ascends
        _ensure(store, NOW + timedelta(hours=1))
        assert [c["page"] for c in feed.calls] == [0, 1, 2]  # 5 + 5 + 2 (short)

    def test_incremental_page_cap_without_reaching_coverage_rewalks(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_INCREMENTAL_PAGE_LIMIT", 2)
        monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 3)
        _seed(feed, count=5)
        store = fns.FMPNewsStore()
        _ensure(store, NOW)
        feed.calls.clear()
        later = NOW + timedelta(hours=1)
        for i in range(10):  # 10 new > 3 pages x 2
            feed.add("AAPL", later - timedelta(minutes=1 + i), 300 + i)
        win = _ensure(store, later)
        limits = [c["limit"] for c in feed.calls]
        assert limits[:3] == [2, 2, 2]  # the capped newest-gap walk
        assert 50 in limits[3:]  # then a full walk
        assert win.complete and len(win.articles) == 15


# ---------------------------------------------------------------------------
# Honesty: failures, partial walks, coverage only where a walk completed
# ---------------------------------------------------------------------------


class TestFailuresAreHonest:
    def test_failure_with_nothing_stored_is_unavailable_not_empty(self, feed):
        feed.fail = lambda call: True
        win = _ensure(fns.FMPNewsStore(), NOW)
        assert win.available is False
        assert win.reached is None
        assert win.complete is False
        assert win.mode == "failed"
        assert fns.FMPNewsStore().coverage("AAPL") is None

    def test_cut_full_walk_records_no_coverage_but_serves_what_it_fetched(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_PAGE_LIMIT", 10)
        _seed(feed, count=25)
        feed.fail = lambda call: call["page"] == 1
        store = fns.FMPNewsStore()
        win = _ensure(store, NOW)
        assert store.coverage("AAPL") is None
        assert win.complete is False and win.available is True
        assert len(win.articles) == 10  # page 0 only
        # Newest-first: [oldest article reached, now] is complete this call.
        assert win.reached == datetime.fromtimestamp(win.articles[-1]["datetime"], tz=timezone.utc)
        feed.fail = None
        feed.calls.clear()
        win = _ensure(store, NOW + timedelta(minutes=1))
        assert [c["page"] for c in feed.calls] == [0, 1, 2]  # walks again, in full
        assert win.complete

    def test_deadline_cut_records_no_coverage(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_PAGE_LIMIT", 10)
        _seed(feed, count=25)
        checks = {"n": 0}

        def _deadline() -> bool:
            checks["n"] += 1
            return checks["n"] > 1

        store = fns.FMPNewsStore()
        win = _ensure(store, NOW, deadline_exceeded=_deadline)
        assert len(feed.calls) == 1
        assert store.coverage("AAPL") is None and not win.complete

    def test_incremental_failure_keeps_coverage_and_serves_the_stored_window(self, feed):
        _seed(feed)
        store = fns.FMPNewsStore()
        first = _ensure(store, NOW)
        feed.fail = lambda call: True
        later = NOW + timedelta(hours=1)
        win = _ensure(store, later)
        assert win.available is True and win.complete is False
        assert [a["headline"] for a in win.articles] == [a["headline"] for a in first.articles]
        assert store.coverage("AAPL")[1] == NOW  # not advanced

    def test_page_cap_records_only_the_walked_part_and_then_stays_incremental(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_PAGE_LIMIT", 5)
        monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 2)
        _seed(feed, count=30)
        store = fns.FMPNewsStore()
        win = _ensure(store, NOW)
        assert len(feed.calls) == 2
        assert win.capped and win.complete
        oldest = min(a["datetime"] for a in win.articles)
        assert store.coverage("AAPL")[0] == datetime.fromtimestamp(oldest, tz=timezone.utc)
        assert len(win.articles) == 10
        feed.calls.clear()
        _ensure(store, NOW + timedelta(hours=1))
        # Bounded window kept current by the newest gap, not re-walked.
        assert [c["limit"] for c in feed.calls] == [20]

    def test_undated_article_is_not_stored(self, feed):
        feed.articles["AAPL"] = [
            {"title": "no date", "publishedDate": "", "url": "https://example.test/x"},
        ]
        win = _ensure(fns.FMPNewsStore(), NOW)
        assert win.articles == [] and win.complete


# ---------------------------------------------------------------------------
# Re-walk, prune, jitter
# ---------------------------------------------------------------------------


class TestRewalkAndPrune:
    def test_safety_rewalk_at_the_jittered_interval_not_before(self, feed):
        _seed(feed)
        store = fns.FMPNewsStore()
        _ensure(store, NOW)
        interval = fns.full_walk_interval_seconds("AAPL", 604800.0)
        feed.calls.clear()
        _ensure(store, NOW + timedelta(seconds=interval - 3600))
        assert [c["limit"] for c in feed.calls] == [20]
        feed.calls.clear()
        _ensure(store, NOW + timedelta(seconds=interval + 1))
        assert [c["limit"] for c in feed.calls] == [50]

    def test_rewalk_zero_makes_every_call_a_full_walk(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 0.0)
        _seed(feed)
        store = fns.FMPNewsStore()
        _ensure(store, NOW)
        _ensure(store, NOW + timedelta(seconds=10))
        assert [c["limit"] for c in feed.calls] == [50, 50]

    def test_jitter_is_deterministic_and_within_half_to_full(self):
        import zlib

        for sym in [f"SYM{i}" for i in range(100)] + ["AAPL", "brk.b"]:
            v = fns.full_walk_interval_seconds(sym, 604800.0)
            assert 302400.0 <= v <= 604800.0
            assert v == fns.full_walk_interval_seconds(sym.lower(), 604800.0)
        expected = 604800.0 * (0.5 + 0.5 * zlib.crc32(b"AAPL") / float(0xFFFFFFFF))
        assert fns.full_walk_interval_seconds("AAPL", 604800.0) == expected
        spread = {round(fns.full_walk_interval_seconds(f"S{i}", 604800.0)) for i in range(50)}
        assert len(spread) > 40

    def test_articles_older_than_retention_are_pruned_locally(self, feed):
        _seed(feed, count=10, step=timedelta(days=2))  # spans 18 days
        store = fns.FMPNewsStore()
        _ensure(store, NOW, days=30)  # a long window stores all of them
        # With NEWS_LOOKBACK_DAYS=7 a 7-day call prunes below ~8 days.
        _ensure(store, NOW + timedelta(hours=1), days=7)
        with sqlite3.connect(str(store.path)) as conn:
            oldest = conn.execute(
                "SELECT MIN(published_at_utc) FROM news_articles WHERE symbol='AAPL'"
            ).fetchone()[0]
        cutoff = NOW + timedelta(hours=1) - timedelta(days=9)
        assert oldest >= cutoff.timestamp()
        cov_from, _ = store.coverage("AAPL")
        assert cov_from.timestamp() >= cutoff.timestamp() - 1  # no claim below what is kept

    def test_incremental_window_equals_a_fresh_full_walk(self, feed, monkeypatch, tmp_path):
        _seed(feed, count=40, step=timedelta(hours=3))
        store = fns.FMPNewsStore()
        now = NOW
        _ensure(store, now)
        for cycle in range(1, 6):
            now = now + timedelta(hours=1)
            feed.add("AAPL", now - timedelta(minutes=7), 500 + cycle)
            incremental = _ensure(store, now).articles
            fresh = fns.FMPNewsStore(tmp_path / f"fresh_{cycle}.db")
            full = _ensure(fresh, now).articles
            assert incremental == full
            assert incremental[0]["headline"] == f"AAPL headline {500 + cycle}"


# ---------------------------------------------------------------------------
# Lookahead
# ---------------------------------------------------------------------------


class TestLookahead:
    def test_future_article_never_served_and_past_output_bit_identical(self, feed, tmp_path):
        """Perturbation: add an article published after ``now`` to the feed;
        the window served for ``now`` is bit-identical."""
        _seed(feed)
        base = _ensure(fns.FMPNewsStore(tmp_path / "base.db"), NOW).articles
        feed.add("AAPL", NOW + timedelta(hours=3), 999)
        feed.add("AAPL", NOW + timedelta(days=2), 998)
        perturbed = _ensure(fns.FMPNewsStore(tmp_path / "perturbed.db"), NOW).articles
        assert perturbed == base
        assert all(a["datetime"] <= NOW.timestamp() for a in perturbed)

    def test_stored_future_article_is_not_served(self, feed):
        _seed(feed)
        store = fns.FMPNewsStore()
        before = _ensure(store, NOW).articles
        with sqlite3.connect(str(store.path)) as conn:
            conn.execute(
                "INSERT INTO news_articles VALUES ('AAPL', 'future|1', 'u', ?, 'from the future', 's', 0)",
                (int((NOW + timedelta(minutes=1)).timestamp()),),
            )
        assert store.read_window("AAPL", NOW - timedelta(days=7), NOW) == before
        assert _ensure(store, NOW + timedelta(seconds=10)).articles == before


# ---------------------------------------------------------------------------
# Both consumers share one fetch (news catalyst + FMPNewsSource)
# ---------------------------------------------------------------------------


class TestConsumersShareTheStore:
    SYMBOLS = ["AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOG"]

    def _cycle(self, now: datetime) -> None:
        """One cycle's two consumers on 4 threads each, interleaved (the
        sentiment ingestion and the news catalyst pre_compute)."""
        import data.sentiment_sources as ss
        import signals.news_catalyst as nc

        def _n1(sym):
            return nc._fetch_company_headlines_window(sym, 7, now_utc=now)

        def _n2(sym):
            return ss.FMPNewsSource().fetch_range(sym, now - timedelta(days=7), now)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_n2, s) for s in self.SYMBOLS]
            futs += [pool.submit(_n1, s) for s in self.SYMBOLS]
            for f in futs:
                f.result()

    def test_warm_cycle_sends_at_most_one_small_call_per_symbol(self, feed):
        real_now = datetime.now(timezone.utc).replace(microsecond=0)
        for sym in self.SYMBOLS:
            _seed(feed, sym, count=60, until=real_now, step=timedelta(hours=2))
        # Previous cycle, an hour ago, filled the store.
        store = fns.FMPNewsStore()
        for sym in self.SYMBOLS:
            store.ensure_fresh(sym, real_now - timedelta(hours=1, days=7),
                               now=real_now - timedelta(hours=1))
        cold_bytes = sum(c["bytes"] for c in feed.calls)
        feed.calls.clear()

        self._cycle(real_now)

        for sym in self.SYMBOLS:
            calls = feed.for_symbol(sym)
            assert len(calls) == 1, (sym, calls)  # one shared request, not one per consumer
            assert all(c["limit"] == 20 and c["page"] == 0 for c in calls)
        warm_bytes = sum(c["bytes"] for c in feed.calls)
        assert warm_bytes < cold_bytes / 2
        assert warm_bytes <= len(self.SYMBOLS) * 20 * 600  # <= 20 small articles each

    def test_cold_cycle_fetches_each_symbol_once_for_both_consumers(self, feed):
        real_now = datetime.now(timezone.utc).replace(microsecond=0)
        for sym in self.SYMBOLS:
            _seed(feed, sym, count=10, until=real_now)
        self._cycle(real_now)
        for sym in self.SYMBOLS:
            assert len(feed.for_symbol(sym)) == 1  # one full walk (short page), shared

    def test_sentiment_source_reports_store_coverage(self, feed):
        import data.sentiment_sources as ss

        real_now = datetime.now(timezone.utc).replace(microsecond=0)
        _seed(feed, "AAPL", count=10, until=real_now)
        since = real_now - timedelta(days=7)
        docs, reached = ss.FMPNewsSource().fetch_range("AAPL", since, real_now)
        assert reached == since and len(docs) == 10
        # Second call (the composite's 24 h overlap) costs no request.
        feed.calls.clear()
        docs2, reached2 = ss.FMPNewsSource().fetch_range("AAPL", real_now - timedelta(days=1), real_now)
        assert feed.calls == []
        assert reached2 == real_now - timedelta(days=1)
        assert {d.text_content for d in docs2} <= {d.text_content for d in docs}

    def test_sentiment_source_failure_with_nothing_stored_claims_nothing(self, feed):
        import data.sentiment_sources as ss

        feed.fail = lambda call: True
        real_now = datetime.now(timezone.utc)
        assert ss.FMPNewsSource().fetch_range("AAPL", real_now - timedelta(days=3), real_now) == ([], None)

    def test_news_catalyst_reports_unavailable_not_no_news(self, feed):
        import signals.news_catalyst as nc

        feed.fail = lambda call: True
        items, available = nc._fetch_company_headlines_window("AAPL", 7)
        assert items == [] and available is False
        feed.fail = None
        items, available = nc._fetch_company_headlines_window("QUIET", 7)
        assert items == [] and available is True  # a real, complete "no news"


# ---------------------------------------------------------------------------
# Store plumbing
# ---------------------------------------------------------------------------


class TestStorePlumbing:
    def test_default_path_is_under_the_isolated_root(self, tmp_path):
        # conftest points the override at the per-test tmp dir.
        assert fns.db_path().is_relative_to(tmp_path)
        assert fns.db_path().name == "news.db"

    def test_default_path_without_override_is_under_local_data_root(self, monkeypatch):
        monkeypatch.setattr(fns, "_root_override", None)
        assert fns.db_path() == settings.LOCAL_DATA_ROOT / "fmp_news" / "news.db"

    def test_wal_mode(self, feed):
        store = fns.FMPNewsStore()
        _ensure(store, NOW)
        with sqlite3.connect(str(store.path)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    def test_unreadable_db_degrades_to_the_walk_never_raises(self, feed, tmp_path):
        _seed(feed)
        bad = tmp_path / "not_a_db.db"
        bad.write_bytes(b"this is not sqlite" * 100)
        win = _ensure(fns.FMPNewsStore(bad), NOW)
        assert win.available and len(win.articles) > 0
