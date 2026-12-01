"""FMP PR 6 part C: dividends are fetched only as far back as the reader needs.

* Paper corporate actions read ex-dates after the symbol's earliest booked entry,
  but pulled the full ~95-row history for every held symbol each ET session. They
  now ask FMP for ``limit=N`` newest rows (live probe 2026-12-01, AAPL
  ``limit=8``: exactly 8 rows, newest first), accept the page only when it covers
  the window, and widen (once, then the full history) when it does not.
* The catalyst calendar asks for the newest few rows.
* The fundamentals static cache keeps the FULL history (dividend growth needs it).
* Booking stays exactly once per symbol/ex-date.
"""
from __future__ import annotations

import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from typing import Any, List, Optional

import pytest

from data import catalyst_calendar as cc
from data import fmp_client
from data.paper_account_store import PaperAccountStore, PaperOrder, PaperPosition
from db_config import session_scope
from execution import paper_corporate_actions as pca
from execution.paper_corporate_actions import FetchMemo, run_paper_corporate_actions
from settings import settings

ENTRY = datetime(2026, 1, 5, 15, 0)                           # naive UTC
NOW = datetime(2026, 2, 14, 14, 0, tzinfo=timezone.utc)       # 40 days later


@pytest.fixture(autouse=True)
def _no_bridge(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False, raising=False)


def _store() -> PaperAccountStore:
    url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="pr6_div_"), "paper.db")
    store = PaperAccountStore(db_url=url)
    store.reset_account(100_000.0)
    return store


def _open(store, symbol="X", when=ENTRY) -> None:
    assert store.apply_fill(f"open-{symbol}", symbol, "buy", 100.0, 100.0, 0.0, strategy_id="main_pipeline")
    with session_scope(store.Session) as s:
        s.query(PaperPosition).filter_by(symbol=symbol).update({"entry_ts": when})
        s.query(PaperOrder).filter_by(client_order_id=f"open-{symbol}").update({"timestamp": when})


def _history(newest: str, step_days: int, n: int, symbol: str = "X") -> List[dict]:
    """``n`` dividend rows, newest first, ``step_days`` apart, ending (oldest) in the past."""
    d0 = date.fromisoformat(newest)
    return [{"symbol": symbol, "date": (d0 - timedelta(days=step_days * i)).isoformat(),
             "paymentDate": (d0 - timedelta(days=step_days * i - 10)).isoformat(),
             "dividend": 1.0, "adjDividend": 1.0} for i in range(n)]


class FakeDividends:
    """A newest-first (or ascending) ``/dividends`` that honours ``limit``."""

    supports_limit = True

    def __init__(self, rows, *, ascending: bool = False):
        self.rows = rows
        self.ascending = ascending
        self.calls: List[Optional[int]] = []

    def __call__(self, symbol: str, limit: Optional[int] = None) -> Any:
        self.calls.append(limit)
        rows = list(reversed(self.rows)) if self.ascending else list(self.rows)
        return rows[:limit] if limit is not None else rows


def _run(store, fetch, now=NOW):
    return run_paper_corporate_actions(store, now=now, fetch_dividends=fetch, fetch_splits=lambda s: [])


def _booked(store):
    return sorted((c["ex_date"], c["action_type"]) for c in store.get_corporate_actions(limit=500))


# ---------------------------------------------------------------------------
# 1. client + static cache
# ---------------------------------------------------------------------------

class TestClient:
    def test_limit_is_sent_only_when_given(self, monkeypatch):
        seen = []
        monkeypatch.setattr(fmp_client, "_fmp_get", lambda path, params=None: seen.append((path, dict(params))) or [])
        fmp_client.dividends("aapl", limit=8)
        fmp_client.dividends("aapl")
        assert seen == [("dividends", {"symbol": "AAPL", "limit": 8}), ("dividends", {"symbol": "AAPL"})]

    def test_fundamentals_static_cache_still_fetches_full_history(self, monkeypatch):
        import data.market_data as md

        calls = []

        def _div(symbol, **kw):
            calls.append(kw)
            return []

        monkeypatch.setattr(fmp_client, "dividends", _div)
        monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
        payload, _ = md.FMPProvider(api_key="k")._static_payload("AAPL", "dividends", fmp_client.dividends)
        assert payload == [] and calls == [{}]
        # and the production call site hands the wrapper over bare (no limit bound in)
        import inspect

        assert '"dividends", fmp_client.dividends)' in inspect.getsource(md.FMPProvider.get_fundamentals)


# ---------------------------------------------------------------------------
# 2. corporate actions: the window, exactly once, equal to the full history
# ---------------------------------------------------------------------------

class TestWindow:
    def test_rows_needed_formula(self):
        a = datetime(2026, 1, 5, 15, 0)
        assert pca._dividends_rows_needed(a, "2026-02-14") == 6
        assert pca._dividends_rows_needed(a, "2026-06-05") == 11  # 151 days: ceil(151/25) + 4
        assert pca._dividends_rows_needed(a, "bad") == pca._DIVIDENDS_MAX_LIMITED_ROWS

    def test_a_40_day_position_requests_six_rows_and_books_like_the_full_history(self):
        rows = _history("2026-05-11", 91, 30)   # announced 2026-05-11, then 2026-02-09, 2025-11-10 ...
        limited, full = _store(), _store()
        _open(limited)
        _open(full)
        fake = FakeDividends(rows)
        _run(limited, fake)
        _run(full, lambda s: list(rows))        # plain one-argument fake = the old full call
        assert fake.calls == [6]
        assert _booked(limited) == _booked(full) == [("2026-02-09", "dividend")]

    def test_booked_once_across_cycles_and_after_a_restart(self):
        rows = _history("2026-05-11", 91, 30)
        store = _store()
        _open(store)
        _run(store, FakeDividends(rows))
        later = NOW + timedelta(days=1)
        for _ in range(2):                       # next ET session, fresh memo each time (a restart)
            r = _run(store, FakeDividends(rows), now=later)
            assert r.dividends == []
        assert _booked(store) == [("2026-02-09", "dividend")]

    def test_a_page_that_stops_short_of_the_anchor_widens_then_goes_full(self):
        rows = _history("2026-02-12", 2, 80)     # a payment every 2 days: 6 / 12 rows span 10 / 22 days
        store = _store()
        _open(store)
        fake = FakeDividends(rows)
        _run(store, fake)
        assert fake.calls == [6, 12, None]
        full = _store()
        _open(full)
        _run(full, lambda s: list(rows))
        assert _booked(store) == _booked(full) and len(_booked(store)) > 10

    def test_widening_once_is_enough_when_twelve_rows_cover(self):
        rows = _history("2026-02-12", 5, 60)     # 6 rows span 25 days (< 40), 12 rows span 55 (>= 40)
        store = _store()
        _open(store)
        fake = FakeDividends(rows)
        _run(store, fake)
        assert fake.calls == [6, 12]

    def test_a_short_page_is_complete_and_accepted(self):
        rows = _history("2026-02-09", 91, 3)    # a young payer: only three rows exist
        store = _store()
        _open(store)
        fake = FakeDividends(rows)
        _run(store, fake)
        assert fake.calls == [6] and _booked(store) == [("2026-02-09", "dividend")]

    def test_an_ascending_page_triggers_one_full_refetch_with_correct_booking(self, caplog):
        rows = _history("2026-05-11", 91, 30)
        store = _store()
        _open(store)
        fake = FakeDividends(rows, ascending=True)
        with caplog.at_level("WARNING"):
            _run(store, fake)
        assert fake.calls == [6, None]
        assert any("oldest-first" in m for m in caplog.messages)
        assert _booked(store) == [("2026-02-09", "dividend")]

    def test_flag_off_is_the_old_single_full_call(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_DIVIDENDS_RECENT_LIMIT_ENABLED", False)
        store = _store()
        _open(store)
        fake = FakeDividends(_history("2026-05-11", 91, 30))
        _run(store, fake)
        assert fake.calls == [None]

    def test_plain_one_argument_fakes_still_work(self):
        store = _store()
        _open(store)
        r = _run(store, lambda s: _history("2026-05-11", 91, 30))
        assert [d["status"] for d in r.dividends] == ["applied"]

    def test_default_fetcher_declares_limit_support(self):
        assert pca._default_fetch_dividends.supports_limit is True


# ---------------------------------------------------------------------------
# 3. FetchMemo keeps the widest payload
# ---------------------------------------------------------------------------

class TestFetchMemo:
    def test_same_width_is_one_request_a_wider_one_widens_once(self):
        fake = FakeDividends(_history("2026-05-11", 91, 30))
        memo = FetchMemo(fetch_dividends=fake)
        memo.dividends("X", limit=6)
        memo.dividends("X", limit=6)
        memo.dividends("X", limit=12)           # an older-anchor ledger: widens
        memo.dividends("X", limit=12)
        memo.dividends("X", limit=6)            # a younger anchor reuses the wider payload
        memo.dividends("X", limit=10)
        assert fake.calls == [6, 12] and memo.calls["dividend"] == 2

    def test_a_complete_payload_serves_every_request(self):
        fake = FakeDividends(_history("2026-05-11", 91, 3))
        memo = FetchMemo(fetch_dividends=fake)
        memo.dividends("X", limit=6)            # 3 rows < 6: complete
        memo.dividends("X", limit=24)
        memo.dividends("X")
        assert fake.calls == [6]

    def test_the_full_history_is_never_refetched_for_a_limited_request(self):
        fake = FakeDividends(_history("2026-05-11", 91, 30))
        memo = FetchMemo(fetch_dividends=fake)
        memo.dividends("X")
        memo.dividends("X", limit=6)
        assert fake.calls == [None]

    def test_two_ledgers_with_different_anchors_cost_one_widening_at_most(self):
        rows = _history("2026-05-11", 91, 30)
        memo = FetchMemo(fetch_dividends=FakeDividends(rows))
        young, old = _store(), _store()
        _open(young, when=datetime(2026, 2, 1, 15, 0))     # 13 days: 6 rows
        _open(old, when=datetime(2025, 6, 1, 15, 0))       # 258 days: 15 rows
        for s in (young, old):
            _run(s, memo.dividends)
        for s in (young, old):                              # a second cycle's worth of asks
            for width in (6, 15):
                memo.dividends("X", limit=width)
        assert memo.calls["dividend"] == 2

    def test_a_plain_fetcher_is_called_with_the_symbol_alone(self):
        seen = []
        memo = FetchMemo(fetch_dividends=lambda s: seen.append(s) or _history("2026-05-11", 91, 5))
        memo.dividends("X", limit=6)
        memo.dividends("X", limit=12)
        assert seen == ["X"]

    def test_a_failed_limited_fetch_is_not_memoised_but_a_failed_full_fetch_is(self):
        def limited_refused(symbol, limit=None):
            if limit is not None:
                raise RuntimeError("limit rejected")
            return _history("2026-05-11", 91, 30)

        limited_refused.supports_limit = True  # type: ignore[attr-defined]
        memo = FetchMemo(fetch_dividends=limited_refused)
        with pytest.raises(RuntimeError):
            memo.dividends("X", limit=6)
        assert len(memo.dividends("X")) == 30      # the full history still works
        assert len(memo.dividends("X", limit=6)) == 30   # and now serves every width

        def down(symbol, limit=None):
            raise RuntimeError("down")

        down.supports_limit = True  # type: ignore[attr-defined]
        memo2 = FetchMemo(fetch_dividends=down)
        for width in (6, None, 12, None):
            with pytest.raises(RuntimeError):
                memo2.dividends("X", limit=width)
        assert memo2.calls["dividend"] == 2        # 6 (not memoised), None (memoised), then nothing


class TestLimitRejectedFallsBackToFullHistory:
    def _refusing(self, rows):
        calls = []

        def fetch(symbol, limit=None):
            calls.append(limit)
            if limit is not None:
                raise RuntimeError("HTTP 400: limit not allowed")
            return list(rows)

        fetch.supports_limit = True  # type: ignore[attr-defined]
        fetch.calls = calls  # type: ignore[attr-defined]
        return fetch

    def test_limited_fetch_raises_full_fetch_succeeds_books_exactly_once(self):
        rows = _history("2026-05-11", 91, 30)
        store = _store()
        _open(store)
        fetch = self._refusing(rows)
        r = _run(store, fetch)
        assert fetch.calls == [6, None] and r.fetch_failed == {}
        assert _booked(store) == [("2026-02-09", "dividend")]
        again = _run(store, self._refusing(rows), now=NOW + timedelta(days=1))
        assert again.dividends == [] and _booked(store) == [("2026-02-09", "dividend")]

    def test_through_the_shared_memo_two_ledgers_book_once_each(self):
        rows = _history("2026-05-11", 91, 30)
        fetch = self._refusing(rows)
        memo = FetchMemo(fetch_dividends=fetch)
        a, b = _store(), _store()
        _open(a)
        _open(b)
        for s in (a, b):
            _run(s, memo.dividends)
        assert _booked(a) == _booked(b) == [("2026-02-09", "dividend")]
        assert fetch.calls == [6, None]            # the second ledger reuses the full payload

    def test_both_fail_is_reported_as_a_fetch_failure_and_books_nothing(self):
        def down(symbol, limit=None):
            raise RuntimeError("down")

        down.supports_limit = True  # type: ignore[attr-defined]
        store = _store()
        _open(store)
        r = _run(store, down)
        assert list(r.fetch_failed) == ["dividend:X"] and _booked(store) == []


# ---------------------------------------------------------------------------
# 4. catalyst calendar
# ---------------------------------------------------------------------------

class TestCatalystCalendar:
    TODAY = date(2026, 11, 16)

    def _rows(self):
        return [{"symbol": "AAPL", "date": "2026-11-20", "paymentDate": "2026-11-27", "dividend": 0.25},
                {"symbol": "AAPL", "date": "2026-08-14", "paymentDate": "2026-08-21", "dividend": 0.25}]

    def test_sends_limit_eight_and_lists_the_same_events(self, monkeypatch):
        seen = []
        monkeypatch.setattr(fmp_client, "dividends", lambda s, limit=None: seen.append(limit) or self._rows())
        leg = cc.dividends_leg("AAPL", self.TODAY, self.TODAY + timedelta(days=14))
        assert seen == [8]
        assert [(e["type"], e["date"]) for e in leg["events"]] == [
            ("ex_dividend", "2026-11-20"), ("dividend_payment", "2026-11-27")]

    def test_a_long_window_widens_the_limit_and_a_very_long_one_is_unlimited(self, monkeypatch):
        seen = []
        monkeypatch.setattr(fmp_client, "dividends", lambda s, limit=None: seen.append(limit) or self._rows())
        cc.dividends_leg("AAPL", self.TODAY, self.TODAY + timedelta(days=180))
        cc.dividends_leg("AAPL", self.TODAY, self.TODAY + timedelta(days=900))
        assert seen == [12, None]

    def test_flag_off_sends_no_limit(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_DIVIDENDS_RECENT_LIMIT_ENABLED", False)
        seen = []
        monkeypatch.setattr(fmp_client, "dividends", lambda s, limit=None: seen.append(limit) or self._rows())
        cc.dividends_leg("AAPL", self.TODAY, self.TODAY + timedelta(days=14))
        assert seen == [None]

    def test_an_ascending_page_is_refetched_in_full(self, monkeypatch):
        seen = []
        asc = list(reversed(_history("2026-11-20", 7, 8, symbol="AAPL")))

        def _div(s, limit=None):
            seen.append(limit)
            return asc if limit else _history("2026-11-20", 7, 20, symbol="AAPL")

        monkeypatch.setattr(fmp_client, "dividends", _div)
        leg = cc.dividends_leg("AAPL", self.TODAY, self.TODAY + timedelta(days=14))
        assert seen == [8, None] and any(e["date"] == "2026-11-20" for e in leg["events"])
