"""FMP PR 5: one merged ``/news/stock`` stream per batch of warm symbols
(``data/fmp_news_store.py::FMPNewsStore.refresh_batch``).

Plan: ``.claude/fmp_pr5_news_batched_stream_implementation_plan.md``. Every test
runs against the per-test news store the root ``conftest.py`` sets up and a fake
``data.fmp_client.stock_news`` that serves one newest-first stream across the
requested ``symbols`` (each row carries its own ``symbol``), honouring FMP's
date-granular ``from``/``to``, ``page`` and ``limit``.
"""

from __future__ import annotations

import math
import sqlite3
import threading
import types
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

import pytest

import data.fmp_news_store as fns
from data.fmp_client import FMPUnavailable, NEWS_TZ
from settings import Settings, settings


# ---------------------------------------------------------------------------
# Fake FMP /news/stock (merged stream)
# ---------------------------------------------------------------------------


def _art(symbol: str, published: datetime, n: int) -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "publishedDate": published.astimezone(NEWS_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "title": f"{symbol} headline {n}",
        "url": f"https://example.test/{symbol}/{n}",
        "site": "example.test",
        "publisher": "Example",
        "text": "x" * 100,
    }


class FakeStream:
    def __init__(self) -> None:
        self.articles: Dict[str, List[Dict[str, Any]]] = {}
        self.foreign: List[Dict[str, Any]] = []  # rows for symbols nobody asked for
        self.calls: List[Dict[str, Any]] = []
        self.fail: Optional[Callable[[Dict[str, Any]], bool]] = None
        self.oldest_first = False
        self.lock = threading.Lock()

    def add(self, symbol: str, published: datetime, n: int) -> None:
        self.articles.setdefault(symbol, []).append(_art(symbol, published, n))

    def __call__(self, symbols, *, from_date=None, to_date=None, page=0, limit=100):
        wanted = [s for s in str(symbols).split(",") if s]
        call = {"symbol": symbols, "symbols": wanted, "from": from_date, "to": to_date,
                "page": page, "limit": limit}
        with self.lock:
            self.calls.append(call)
        if self.fail is not None and self.fail(call):
            raise FMPUnavailable("simulated outage")
        # FMP answers only for the FIRST 25 listed symbols (probed live 2026-12-01):
        # the rest are silently dropped, no error.
        rows = [a for s in wanted[:25] for a in self.articles.get(s, [])] + list(self.foreign)
        rows = [
            a for a in rows
            if (from_date is None or a["publishedDate"][:10] >= from_date)
            and (to_date is None or a["publishedDate"][:10] <= to_date)
        ]
        rows.sort(key=lambda a: (a["publishedDate"], a["title"]), reverse=not self.oldest_first)
        return [dict(a) for a in rows[page * limit:(page + 1) * limit]]

    def batch_calls(self) -> List[Dict[str, Any]]:
        return [c for c in self.calls if len(c["symbols"]) > 1]


@pytest.fixture
def feed(monkeypatch):
    fake = FakeStream()
    monkeypatch.setattr("data.fmp_client.stock_news", fake)
    monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
    monkeypatch.setattr(settings, "FMP_NEWS_PAGE_LIMIT", 50)
    monkeypatch.setattr(settings, "FMP_NEWS_INCREMENTAL_PAGE_LIMIT", 20)
    monkeypatch.setattr(settings, "FMP_NEWS_BATCH_SYMBOLS", 20)
    monkeypatch.setattr(settings, "FMP_NEWS_BATCH_PAGE_LIMIT", 20)
    monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 10)
    monkeypatch.setattr(settings, "NEWS_LOOKBACK_DAYS", 7)
    monkeypatch.setattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 604800.0)
    monkeypatch.setattr(settings, "FINBERT_ENABLED", False)
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False)
    return fake


NOW = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
SYMS3 = ["AAPL", "MSFT", "NVDA"]


def _seed_old(fake: FakeStream, symbol: str, until: datetime, count: int = 10,
              step: timedelta = timedelta(hours=4)) -> None:
    for i in range(count):
        fake.add(symbol, until - timedelta(minutes=5) - step * i, i)


def _warm(fake: FakeStream, store: fns.FMPNewsStore, symbols: List[str], at: datetime,
          count: int = 10, step: timedelta = timedelta(hours=4)) -> None:
    """Previous cycle at ``at``: a real cold walk fills the store."""
    for sym in symbols:
        _seed_old(fake, sym, at, count=count, step=step)
        store.ensure_fresh(sym, at - timedelta(days=7), now=at)
    fake.calls.clear()


def _direct_cov(store: fns.FMPNewsStore, sym: str, covered_to: datetime,
                covered_from: Optional[datetime] = None, last_full_walk: Optional[datetime] = None,
                capped: bool = False) -> None:
    store._write(
        sym, [],
        fns._Coverage(
            int((covered_from or NOW - timedelta(days=30)).timestamp()),
            int(covered_to.timestamp()),
            int((last_full_walk or covered_to).timestamp()),
            capped,
        ),
        None, int(covered_to.timestamp()),
    )


def _refresh(store, symbols, now=NOW, **kw):
    return store.refresh_batch(symbols, now - timedelta(days=7), now=now, **kw)


def _ensure(store, sym, now=NOW, **kw):
    return store.ensure_fresh(sym, now - timedelta(days=7), now=now, **kw)


def _stored(store: fns.FMPNewsStore, symbol: str) -> List[tuple]:
    with store._connect() as conn:
        return conn.execute(
            "SELECT ident, published_at_utc FROM news_articles WHERE symbol = ? ORDER BY ident",
            (symbol,),
        ).fetchall()


# ---------------------------------------------------------------------------
# 1. Warm steady state
# ---------------------------------------------------------------------------


class TestWarmSteadyState:
    def test_one_request_stores_new_article_and_makes_per_symbol_calls_free(self, feed):
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        feed.add("MSFT", NOW - timedelta(minutes=20), 900)

        res = _refresh(store, SYMS3)

        assert len(feed.calls) == 1
        assert feed.calls[0]["symbols"] == SYMS3
        assert feed.calls[0]["limit"] == 20 and feed.calls[0]["page"] == 0
        assert res.requests == 1 and res.batches == 1
        assert sorted(res.refreshed) == SYMS3 and res.skipped == {}
        assert any(a[0].startswith("https://example.test/MSFT/900") for a in _stored(store, "MSFT"))
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW
        feed.calls.clear()
        for sym in SYMS3:
            win = _ensure(store, sym)
            assert win.mode == "recent" and win.requests == 0 and win.available
        assert feed.calls == []
        titles = [a["headline"] for a in _ensure(store, "MSFT").articles]
        assert "MSFT headline 900" in titles


# ---------------------------------------------------------------------------
# 2 / 3. Paging and the stop rule
# ---------------------------------------------------------------------------


class TestStopRule:
    def test_pages_until_a_page_holds_a_known_article_at_or_before_the_cursor(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_PAGE_LIMIT", 10)
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        for i in range(25):  # all newer than the cursor (NOW - 1h)
            feed.add(SYMS3[i % 3], NOW - timedelta(minutes=2 * (i + 1)), 100 + i)

        res = _refresh(store, SYMS3)

        # 10 new, 10 new, then 5 new + 5 already-stored articles: stop on page 2.
        assert [c["page"] for c in feed.calls] == [0, 1, 2]
        assert res.requests == 3 and sorted(res.refreshed) == SYMS3
        total_new = sum(
            1 for s in SYMS3 for a in _stored(store, s) if "/10" in a[0] or "/11" in a[0] or "/12" in a[0]
        )
        assert total_new == 25

    def test_quiet_batch_is_one_request_on_an_empty_page(self, feed):
        store = fns.FMPNewsStore()
        # Stored articles older than the stream's date-granular ``from``.
        _warm(feed, store, SYMS3, NOW - HOUR, count=3, step=timedelta(days=3))
        res = _refresh(store, SYMS3)
        assert len(feed.calls) == 1 and res.requests == 1
        assert sorted(res.refreshed) == SYMS3
        assert store.coverage("AAPL")[1] == NOW

    def test_short_page_ends_the_walk(self, feed):
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        feed.add("AAPL", NOW - timedelta(minutes=5), 901)
        res = _refresh(store, SYMS3)
        assert len(feed.calls) == 1 and sorted(res.refreshed) == SYMS3


class TestStopRuleBAlone:
    def test_short_page_with_no_known_article_ends_the_walk_in_one_request(self, feed):
        """Only rule (b) can end this walk: the page holds two new articles and
        no stored article at or before the cursor (the stored ones are older
        than the stream's ``from`` date). Without (b) the walk would ask again."""
        store = fns.FMPNewsStore()
        at = NOW - HOUR
        for sym in SYMS3:  # every stored article is older than the stream's ``from`` date
            for i in range(3):
                feed.add(sym, at - timedelta(days=3, hours=i), i)
            store.ensure_fresh(sym, at - timedelta(days=7), now=at)
        feed.calls.clear()
        feed.add("AAPL", NOW - timedelta(minutes=5), 801)
        feed.add("NVDA", NOW - timedelta(minutes=9), 802)
        res = _refresh(store, SYMS3)
        assert len(feed.calls) == 1 and res.requests == 1  # 2 rows < limit 20
        assert sorted(res.refreshed) == SYMS3
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW
        assert len(_stored(store, "AAPL")) == 4 and len(_stored(store, "NVDA")) == 4


# ---------------------------------------------------------------------------
# 4. Incomplete walks claim nothing
# ---------------------------------------------------------------------------


class TestIncompleteWalksClaimNothing:
    def _setup(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_PAGE_LIMIT", 10)
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        for i in range(25):
            feed.add(SYMS3[i % 3], NOW - timedelta(minutes=2 * (i + 1)), 100 + i)
        return store

    def _assert_nothing_claimed_then_per_symbol(self, feed, store, res):
        assert res.refreshed == [] and res.skipped.get("incomplete_walk") == 3
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW - HOUR
        feed.calls.clear()
        for sym in SYMS3:
            win = _ensure(store, sym)
            assert win.mode == "incremental" and win.complete and win.requests >= 1
        assert all(c["symbols"] in (["AAPL"], ["MSFT"], ["NVDA"]) for c in feed.calls)
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW

    def test_fmp_error_on_page_one(self, feed, monkeypatch):
        store = self._setup(feed, monkeypatch)
        feed.fail = lambda c: c["page"] == 1 and len(c["symbols"]) > 1
        res = _refresh(store, SYMS3)
        assert len(feed.batch_calls()) == 2
        self._assert_nothing_claimed_then_per_symbol(feed, store, res)

    def test_deadline_cut(self, feed, monkeypatch):
        store = self._setup(feed, monkeypatch)
        res = _refresh(store, SYMS3, deadline_exceeded=lambda: len(feed.calls) >= 1)
        assert len(feed.calls) == 1
        self._assert_nothing_claimed_then_per_symbol(feed, store, res)

    def test_out_of_order_stream(self, feed, monkeypatch):
        store = self._setup(feed, monkeypatch)
        feed.oldest_first = True
        res = _refresh(store, SYMS3)
        self._assert_nothing_claimed_then_per_symbol_ordered(feed, store, res)

    def _assert_nothing_claimed_then_per_symbol_ordered(self, feed, store, res):
        assert res.refreshed == [] and res.skipped.get("incomplete_walk") == 3
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW - HOUR

    def test_page_ceiling_reached(self, feed, monkeypatch):
        store = self._setup(feed, monkeypatch)
        monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 2)
        res = _refresh(store, SYMS3)
        assert len(feed.batch_calls()) == 2
        assert res.refreshed == [] and res.skipped.get("incomplete_walk") == 3
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW - HOUR

    def test_non_list_body_is_a_cut(self, feed, monkeypatch):
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        monkeypatch.setattr("data.fmp_client.stock_news", lambda *a, **k: {"Error Message": "x"})
        res = _refresh(store, SYMS3)
        assert res.refreshed == [] and res.skipped.get("incomplete_walk") == 3
        assert store.coverage("AAPL")[1] == NOW - HOUR


class TestCappedSymbolsLeaveTheBatchForTheDay:
    def test_a_page_capped_batch_is_not_repeated_the_same_et_day(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_PAGE_LIMIT", 10)
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        for i in range(25):
            feed.add(SYMS3[i % 3], NOW - timedelta(minutes=2 * (i + 1)), 100 + i)
        monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 2)
        first = _refresh(store, SYMS3)
        assert first.skipped.get("incomplete_walk") == 3 and len(feed.calls) == 2

        feed.calls.clear()
        second = _refresh(store, SYMS3)  # same ET day: no batch request at all
        assert feed.calls == [] and second.skipped == {"capped_today": 3}

        # A later ET day batches them again.
        for sym in SYMS3:
            fns._BATCH_CAPPED_DAY[sym] = "2000-01-01"
        _refresh(store, SYMS3)
        assert len(feed.batch_calls()) >= 1

    def test_a_complete_walk_registers_nothing(self, feed):
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        _refresh(store, SYMS3)
        assert fns._BATCH_CAPPED_DAY == {}


# ---------------------------------------------------------------------------
# 5. Eligibility
# ---------------------------------------------------------------------------


class TestEligibility:
    def test_only_warm_symbols_are_batched_and_the_rest_keep_their_per_symbol_path(self, feed):
        store = fns.FMPNewsStore()
        _warm(feed, store, ["WARM1", "WARM2"], NOW - HOUR)
        # gap: coverage starts after the retention start and is not capped
        _direct_cov(store, "GAP", NOW - HOUR, covered_from=NOW - timedelta(days=1))
        # full walk due: last full walk far older than the (jittered) weekly interval
        _direct_cov(store, "DUE", NOW - HOUR, last_full_walk=NOW - timedelta(days=30))
        _direct_cov(store, "RECENT", NOW - timedelta(seconds=60))
        _direct_cov(store, "LAGGY", NOW - timedelta(hours=8), last_full_walk=NOW - timedelta(hours=8))
        symbols = ["WARM1", "WARM2", "COLD", "GAP", "DUE", "RECENT", "LAGGY", "warm1", ""]

        res = _refresh(store, symbols)

        assert [c["symbols"] for c in feed.calls] == [["WARM1", "WARM2"]]
        assert res.skipped == {"cold_or_gap": 2, "full_walk_due": 1, "recent": 1, "lagging": 1}
        assert sorted(res.refreshed) == ["WARM1", "WARM2"]
        feed.calls.clear()
        expected = {"COLD": "full_walk", "GAP": "full_walk", "DUE": "full_walk",
                    "RECENT": "recent", "LAGGY": "incremental"}
        for sym, mode in expected.items():
            assert _ensure(store, sym).mode == mode, sym
        assert not any(c["symbols"] in (["WARM1"], ["WARM2"]) for c in feed.calls)
        assert {c["symbols"][0] for c in feed.calls} == {"COLD", "GAP", "DUE", "LAGGY"}


# ---------------------------------------------------------------------------
# 6. Locks
# ---------------------------------------------------------------------------


class TestLocks:
    def test_held_lock_drops_the_symbol_and_never_waits(self, feed):
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        held = fns._symbol_lock("MSFT")
        assert held.acquire(blocking=False)
        try:
            done: Dict[str, Any] = {}
            t = threading.Thread(target=lambda: done.setdefault("res", _refresh(store, SYMS3)))
            t.start()
            t.join(timeout=10)
            assert not t.is_alive(), "refresh_batch waited on a held lock"
        finally:
            held.release()
        res = done["res"]
        assert [c["symbols"] for c in feed.calls] == [["AAPL", "NVDA"]]
        assert res.skipped == {"lock_held": 1} and sorted(res.refreshed) == ["AAPL", "NVDA"]
        assert store.coverage("MSFT")[1] == NOW - HOUR
        for sym in SYMS3:  # every lock taken was released
            lock = fns._symbol_lock(sym)
            assert lock.acquire(blocking=False)
            lock.release()

    def test_locks_are_released_when_the_walk_raises(self, feed, monkeypatch):
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)

        def boom(*a, **k):
            raise RuntimeError("unexpected")

        monkeypatch.setattr(fns.FMPNewsStore, "_walk_batch", boom)
        res = _refresh(store, SYMS3)  # never raises
        assert res.refreshed == []
        for sym in SYMS3:
            lock = fns._symbol_lock(sym)
            assert lock.acquire(blocking=False)
            lock.release()


# ---------------------------------------------------------------------------
# 7. Chunking
# ---------------------------------------------------------------------------


class TestChunking:
    SYMS = [f"S{i:03d}" for i in range(120)]

    def _cover(self, store):
        for i, sym in enumerate(self.SYMS):  # S000 is the newest-covered
            _direct_cov(store, sym, NOW - HOUR - timedelta(seconds=i))

    def test_batches_ordered_by_covered_to_descending(self, feed, monkeypatch):
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_SYMBOLS", 25)
        store = fns.FMPNewsStore()
        self._cover(store)
        res = _refresh(store, list(reversed(self.SYMS)))
        sizes = [len(c["symbols"]) for c in feed.calls]
        assert sizes == [25, 25, 25, 25, 20] and res.batches == 5 and res.requests == 5
        for i, call in enumerate(feed.calls):
            assert call["symbols"] == self.SYMS[25 * i:25 * (i + 1)]
        assert len(res.refreshed) == 120

    def test_configured_50_never_sends_more_than_25_symbols_per_request(self, feed, monkeypatch):
        """FMP silently answers only for the first 25 listed symbols: a larger
        configured batch is capped in code, and every coverage advance is backed
        by a request that listed the symbol within the first 25."""
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_SYMBOLS", 50)  # bypasses the le=25 bound
        store = fns.FMPNewsStore()
        symbols = self.SYMS[:60]
        for i, sym in enumerate(symbols):
            _direct_cov(store, sym, NOW - HOUR - timedelta(seconds=i))
            feed.add(sym, NOW - timedelta(minutes=5 + i % 30), i)
        res = _refresh(store, symbols)
        assert feed.calls and max(len(c["symbols"]) for c in feed.calls) <= 25
        answered = {s for c in feed.calls for s in c["symbols"][:25]}
        assert set(res.refreshed) == set(symbols) == answered
        for sym in symbols:
            assert store.coverage(sym)[1] == NOW
            assert len(_stored(store, sym)) == 1, sym  # the advance is backed by a real answer

    @pytest.mark.parametrize("value", [1, 0])
    def test_batching_off_makes_no_requests(self, feed, monkeypatch, value):
        store = fns.FMPNewsStore()
        self._cover(store)
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_SYMBOLS", value)
        res = _refresh(store, self.SYMS)
        assert feed.calls == []
        assert res.requests == 0 and res.batches == 0 and res.refreshed == [] and res.skipped == {}
        assert store.coverage("S000")[1] == NOW - HOUR


class TestOneBadBatchDoesNotAbortTheRest:
    def test_an_error_in_batch_one_still_refreshes_batch_two(self, feed, monkeypatch, caplog):
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_SYMBOLS", 25)
        store = fns.FMPNewsStore()
        symbols = [f"S{i:03d}" for i in range(60)]
        for i, sym in enumerate(symbols):
            _direct_cov(store, sym, NOW - HOUR - timedelta(seconds=i))
        real = feed.__call__

        def flaky(syms, **kw):
            if "S000" in str(syms).split(","):
                raise RuntimeError("batch one exploded")
            return real(syms, **kw)

        monkeypatch.setattr("data.fmp_client.stock_news", flaky)
        with caplog.at_level("WARNING", logger="data.fmp_news_store"):
            res = _refresh(store, symbols)
        assert res.skipped == {"batch_error": 25}
        assert res.refreshed == symbols[25:]
        assert store.coverage("S000")[1] == NOW - HOUR and store.coverage("S030")[1] == NOW
        assert any("batch of 25 failed" in r.message for r in caplog.records)
        for sym in symbols:
            lock = fns._symbol_lock(sym)
            assert lock.acquire(blocking=False)
            lock.release()


# ---------------------------------------------------------------------------
# 8. Foreign symbols and future rows
# ---------------------------------------------------------------------------


class TestForeignAndFutureRows:
    @pytest.mark.parametrize("symbol", ["ZZZ", ""])
    def test_a_row_for_a_non_member_makes_the_walk_incomplete(self, feed, symbol):
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        feed.foreign.append({**_art("ZZZ", NOW - timedelta(minutes=10), 1), "symbol": symbol})
        res = _refresh(store, SYMS3)
        assert res.refreshed == [] and res.skipped.get("incomplete_walk") == 3
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW - HOUR
        assert _stored(store, "ZZZ") == [] and store.coverage("ZZZ") is None

    @pytest.mark.parametrize("label", ["BRK.B", ""])
    def test_a_mislabelled_member_row_excludes_the_batch_for_the_et_day(self, feed, caplog, label):
        syms = ["AAPL", "BRK-B"]
        store = fns.FMPNewsStore()
        _warm(feed, store, syms, NOW - HOUR)
        feed.add("BRK-B", NOW - timedelta(minutes=5), 850)
        feed.articles["BRK-B"][-1]["symbol"] = label  # FMP labels the row differently
        with caplog.at_level("WARNING", logger="data.fmp_news_store"):
            res = _refresh(store, syms)
        assert res.refreshed == [] and res.skipped == {"incomplete_walk": 2}
        for sym in syms:
            assert store.coverage(sym)[1] == NOW - HOUR
        assert any(repr(label) in r.message and "AAPL" in r.message for r in caplog.records)

        feed.calls.clear()  # same ET day: the members go per-symbol
        again = _refresh(store, syms)
        assert feed.calls == [] and again.skipped == {"foreign_label": 2}
        for sym in syms:
            win = _ensure(store, sym)
            assert win.mode == "incremental" and win.complete and win.requests >= 1
            assert store.coverage(sym)[1] == NOW
        assert {c["symbols"][0] for c in feed.calls} == set(syms)
        assert all(len(c["symbols"]) == 1 for c in feed.calls)

    def test_rows_published_after_now_are_never_stored_or_served(self, feed, monkeypatch, tmp_path):
        def run(root, with_future: bool):
            monkeypatch.setattr(fns, "_root_override", tmp_path / root)
            feed.articles.clear()
            feed.calls.clear()
            store = fns.FMPNewsStore()
            _warm(feed, store, SYMS3, NOW - HOUR)
            feed.add("AAPL", NOW - timedelta(minutes=5), 700)
            if with_future:
                feed.add("AAPL", NOW + timedelta(hours=2), 701)    # same ET date, after now + skew
                feed.add("MSFT", NOW + timedelta(seconds=60), 702)  # inside the skew: stored, never served
            _refresh(store, SYMS3)
            served = {s: store.read_window(s, NOW - timedelta(days=7), NOW) for s in SYMS3}
            win = _ensure(store, "AAPL")
            return store, served, win

        store_a, served_a, win_a = run("a", with_future=False)
        store_b, served_b, win_b = run("b", with_future=True)
        assert served_a == served_b
        assert win_a.articles == win_b.articles
        stamps = [t for _i, t in _stored(store_b, "AAPL")]
        assert all(t <= NOW.timestamp() + fns._FUTURE_SKEW_SECONDS for t in stamps)
        assert NOW.timestamp() + 7200 not in stamps
        assert all(a["datetime"] <= NOW.timestamp() for a in win_b.articles)


class TestRealClientPath:
    def test_merged_page_through_the_real_stock_news_is_stored_per_symbol(self, monkeypatch):
        """``data.fmp_client.stock_news`` returns FMP's parsed JSON as is (no
        filtering, de-duplication, capping or reordering), so a merged page
        shorter than ``limit`` is every row of the stream. Only the HTTP layer
        is faked here."""
        import json
        from unittest.mock import MagicMock, patch

        monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_SYMBOLS", 20)
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_PAGE_LIMIT", 20)
        monkeypatch.setattr(settings, "FMP_NEWS_MAX_PAGES", 10)
        monkeypatch.setattr(settings, "NEWS_LOOKBACK_DAYS", 7)
        monkeypatch.setattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 604800.0)
        store = fns.FMPNewsStore()
        for sym in SYMS3:
            _direct_cov(store, sym, NOW - HOUR)
        rows = [
            _art("MSFT", NOW - timedelta(minutes=5), 1),
            _art("AAPL", NOW - timedelta(minutes=9), 2),
            _art("AAPL", NOW - timedelta(minutes=9), 2),  # a repeated row, as FMP can send
            _art("NVDA", NOW - timedelta(minutes=20), 3),
            _art("AAPL", NOW - timedelta(minutes=40), 4),
        ]
        body = json.dumps(rows).encode()
        resp = MagicMock(status_code=200, content=body, headers={"Content-Length": str(len(body))})
        resp.json.return_value = rows
        with patch("data.fmp_client.requests.get", return_value=resp) as get:
            res = _refresh(store, SYMS3)
        assert get.call_count == 1
        assert get.call_args.kwargs["params"]["symbols"] == "AAPL,MSFT,NVDA"
        assert sorted(res.refreshed) == SYMS3 and res.requests == 1
        assert len(_stored(store, "AAPL")) == 2  # the repeat is stored once
        assert len(_stored(store, "MSFT")) == 1 and len(_stored(store, "NVDA")) == 1
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW


# ---------------------------------------------------------------------------
# 9. Prune and retention match the per-symbol path
# ---------------------------------------------------------------------------


class TestPruneMatchesPerSymbolPath:
    def test_same_prune_and_covered_from_as_ensure_fresh(self, feed):
        store = fns.FMPNewsStore()
        for sym in ("AAPL", "MSFT"):
            _direct_cov(store, sym, NOW - HOUR, covered_from=NOW - timedelta(days=30))
            store._write(
                sym, [{"ident": "old|1", "url": None, "published": int((NOW - timedelta(days=20)).timestamp()),
                       "title": "ancient", "site": "x"}],
                None, None, int(NOW.timestamp()),
            )
        feed.add("AAPL", NOW - timedelta(minutes=5), 1)
        feed.add("MSFT", NOW - timedelta(minutes=5), 1)

        res = _refresh(store, ["AAPL"])  # batch path
        win = _ensure(store, "MSFT")      # per-symbol path
        assert res.refreshed == ["AAPL"] and win.mode == "incremental"
        assert [t for _i, t in _stored(store, "AAPL")] == [t for _i, t in _stored(store, "MSFT")]
        assert all(i != "old|1" for i, _t in _stored(store, "AAPL"))
        assert store.coverage("AAPL")[0] == store.coverage("MSFT")[0]
        assert store.coverage("AAPL")[0] > NOW - timedelta(days=30)

    def test_batch_keeps_last_full_walk_and_capped(self, feed):
        store = fns.FMPNewsStore()
        lfw = NOW - timedelta(days=2)
        _direct_cov(store, "AAPL", NOW - HOUR, last_full_walk=lfw, capped=True,
                    covered_from=NOW - timedelta(days=3))
        _refresh(store, ["AAPL"])
        with store._connect() as conn:
            cov = store._read_coverage(conn, "AAPL")
        assert cov.last_full_walk == int(lfw.timestamp()) and cov.capped is True
        assert cov.covered_to == int(NOW.timestamp())


# ---------------------------------------------------------------------------
# 10. DB failure
# ---------------------------------------------------------------------------


class TestDbFailure:
    def test_write_failure_claims_nothing_and_never_raises(self, feed, monkeypatch, caplog):
        store = fns.FMPNewsStore()
        _warm(feed, store, SYMS3, NOW - HOUR)
        feed.add("AAPL", NOW - timedelta(minutes=5), 1)

        def broken(self, items, now_ts):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(fns.FMPNewsStore, "_write_many", broken)
        with caplog.at_level("WARNING", logger="data.fmp_news_store"):
            res = _refresh(store, SYMS3)
        assert res.refreshed == [] and res.skipped.get("write_failed") == 3
        assert any("batch write" in r.message for r in caplog.records)
        for sym in SYMS3:
            assert store.coverage(sym)[1] == NOW - HOUR


# ---------------------------------------------------------------------------
# 11. Catalyst integration
# ---------------------------------------------------------------------------


class TestCatalystIntegration:
    N = 60

    def _cycle(self, feed, monkeypatch, tmp_path, root: str, batch: int):
        import signals.news_catalyst as nc

        monkeypatch.setattr(fns, "_root_override", tmp_path / root)
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_SYMBOLS", batch)
        monkeypatch.setattr(settings, "FMP_NEWS_BATCH_PAGE_LIMIT", 250)
        monkeypatch.setattr(nc, "fetch_next_earnings_any", lambda sym: None)
        real_now = datetime.now(timezone.utc).replace(microsecond=0)
        symbols = [f"T{i:03d}" for i in range(self.N)]
        store = fns.FMPNewsStore()
        for sym in symbols:
            _direct_cov(store, sym, real_now - HOUR, last_full_walk=real_now - HOUR)
        feed.articles.clear()
        for i, sym in enumerate(symbols):
            title_word = "surges beat record profit" if i % 2 else "plunges miss lawsuit fraud"
            feed.articles[sym] = [{
                **_art(sym, real_now - timedelta(minutes=10 + i), i),
                "title": f"{sym} {title_word}",
            }]
        feed.calls.clear()
        sig = nc.NewsCatalystSignal.__new__(nc.NewsCatalystSignal)
        sig._news_scores, sig._news_archive_scores, sig._earnings_dt = {}, {}, {}
        sig._sentiment_credibility = {}
        ctx = types.SimpleNamespace(news_sentiment_scores={}, earnings_dates={})
        sig._score_via_provider(symbols, ctx)
        return dict(sig._news_scores), list(feed.calls), symbols

    def test_batched_cycle_makes_ceil_n_over_the_effective_chunk_requests_with_identical_scores(
        self, feed, monkeypatch, tmp_path,
    ):
        batched_scores, batched_calls, symbols = self._cycle(feed, monkeypatch, tmp_path, "batched", 50)
        plain_scores, plain_calls, _ = self._cycle(feed, monkeypatch, tmp_path, "plain", 1)
        chunk = fns.FMP_NEWS_SYMBOLS_PER_REQUEST_MAX  # a configured 50 is capped at 25
        assert chunk == 25
        assert len(batched_calls) == math.ceil(self.N / chunk) == 3
        assert all(1 < len(c["symbols"]) <= chunk for c in batched_calls)
        assert len(plain_calls) == self.N
        assert set(batched_scores) == set(symbols)
        assert batched_scores == plain_scores
        assert any(v != 0.0 for v in batched_scores.values())

    def test_prefetch_is_gated_like_the_per_symbol_fetch(self, feed, monkeypatch):
        import signals.news_catalyst as nc

        touched: List[str] = []

        def spy():
            touched.append("get_news_store")
            return fns.FMPNewsStore()

        monkeypatch.setattr(fns, "get_news_store", spy)
        monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", False)
        nc._prefetch_company_headlines(["AAPL", "MSFT"], 7, NOW)
        monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "")
        nc._prefetch_company_headlines(["AAPL", "MSFT"], 7, NOW)
        assert touched == [] and feed.calls == []
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")  # control: the gate opens
        nc._prefetch_company_headlines(["AAPL", "MSFT"], 7, NOW)
        assert touched == ["get_news_store"]

    def test_prefetch_never_raises(self, feed, monkeypatch):
        import signals.news_catalyst as nc

        def boom(self, *a, **k):
            raise RuntimeError("store exploded")

        monkeypatch.setattr(fns.FMPNewsStore, "refresh_batch", boom)
        nc._prefetch_company_headlines(["AAPL", "MSFT"], 7, NOW)


# ---------------------------------------------------------------------------
# 12. Settings and ledger
# ---------------------------------------------------------------------------


class TestSettingsAndLedger:
    NEW_KEYS = ("FMP_NEWS_BATCH_SYMBOLS", "FMP_NEWS_BATCH_PAGE_LIMIT")
    ALL_KEYS = NEW_KEYS + (
        "FMP_NEWS_INCREMENTAL_PAGE_LIMIT", "FMP_EARNINGS_NEAR_EVENT_DAYS",
        "FMP_EARNINGS_STALE_HOURS", "FMP_DIVIDENDS_STATIC_TTL_SECONDS",
    )

    def test_defaults_and_bounds(self):
        f = Settings.model_fields
        assert f["FMP_NEWS_BATCH_SYMBOLS"].default == 20
        assert fns.FMP_NEWS_SYMBOLS_PER_REQUEST_MAX == 25
        assert "25" in (f["FMP_NEWS_BATCH_SYMBOLS"].description or "")
        assert f["FMP_NEWS_BATCH_PAGE_LIMIT"].default == 20
        assert "disables" in (f["FMP_NEWS_BATCH_SYMBOLS"].description or "")
        with pytest.raises(Exception):
            Settings.__pydantic_validator__.validate_assignment(settings.model_copy(), "FMP_NEWS_BATCH_SYMBOLS", 26)
        with pytest.raises(Exception):
            Settings.__pydantic_validator__.validate_assignment(settings.model_copy(), "FMP_NEWS_BATCH_PAGE_LIMIT", 0)

    def test_keys_are_gui_writable(self):
        from shared.env_io import ALLOWED_KEYS

        for key in self.NEW_KEYS:
            assert key in ALLOWED_KEYS

    def test_settings_domains_contain_all_six_fmp_keys(self):
        import pilots.settings_domains as sd

        for key in self.ALL_KEYS:
            assert key in Settings.model_fields
            assert sd._OVERRIDE_DOMAINS[key] == "Market Data/DB"
            assert sd.classify_field(key) == "Market Data/DB"

    def test_ledger_symbol_for_a_merged_request(self):
        from data.fmp_client import _attribution_symbols

        assert _attribution_symbols("AAPL") == "AAPL"
        assert _attribution_symbols("AAPL,MSFT,NVDA") == "AAPL+2"
        assert _attribution_symbols(" , ") is None and _attribution_symbols(None) is None
        assert len(_attribution_symbols(",".join(f"S{i}" for i in range(200)))) <= 64

    def test_ledger_row_records_first_symbol_plus_n(self, monkeypatch):
        import contextlib
        from unittest.mock import MagicMock, patch

        from data import fmp_client, fmp_usage

        monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")
        monkeypatch.setattr(fmp_usage, "_maybe_housekeep", lambda: None)
        resp = MagicMock(status_code=200, content=b"[]", headers={"Content-Length": "2"})
        resp.json.return_value = []
        with patch("data.fmp_client.requests.get", return_value=resp):
            fmp_client.stock_news("AAPL,MSFT,NVDA", from_date="2026-11-29", to_date="2026-11-30", page=0, limit=20)
        with contextlib.closing(fmp_usage._connect(fmp_usage.ADMISSION_BUSY_TIMEOUT_SECONDS)) as c:
            (symbol, frm, to), = c.execute("SELECT symbol, from_date, to_date FROM requests").fetchall()
        assert (symbol, frm, to) == ("AAPL+2", "2026-11-29", "2026-11-30")
