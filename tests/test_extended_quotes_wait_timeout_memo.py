"""ExtendedQuoteBook: a waited get that timed out is not waited on again
(batch 2 review, finding 2).

Before: a hung /aftermarket-quote cost every later waited get for the symbol
its full wait (the main loop's next order, then each sleeve's), because each
one queued on the same symbol lock behind the hung fetch. After: while that
fetch is still running a later waited get returns ``ext_get_timeout`` at
once; once it finished, later waited gets read the memo only (no new FMP call
for the symbol this cycle). Unwaited gets and prefetch are unchanged.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

from execution.extended_quotes import EXT_FETCH_FAILED, EXT_GET_TIMEOUT, ExtendedQuoteBook

NOW = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)


def _payload(bid=10.0, ask=10.01, age_s=10.0):
    return [{"symbol": "AAA", "bidPrice": bid, "askPrice": ask, "bidSize": 100, "askSize": 100,
             "timestamp": (NOW - timedelta(seconds=age_s)).timestamp() * 1000}]


def _hanging_book(result):
    release = threading.Event()
    calls: list = []

    def fetch(sym):
        calls.append(sym)
        release.wait(5.0)
        if isinstance(result, Exception):
            raise result
        return result

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch, clock=lambda: NOW)
    return book, release, calls


def _wait_done(book, key="AAA"):
    worker = book._wait_timed_out[key]
    worker.join(5.0)
    assert not worker.is_alive()


def test_second_waited_get_returns_at_once_while_the_fetch_hangs():
    book, release, calls = _hanging_book(_payload())
    try:
        assert book.get("AAA", wait_seconds=0.2) == (None, EXT_GET_TIMEOUT)
        t0 = time.monotonic()
        assert book.get("AAA", wait_seconds=2.0) == (None, EXT_GET_TIMEOUT)
        assert time.monotonic() - t0 < 0.2
    finally:
        release.set()
    assert calls == ["AAA"]


def test_after_the_hung_fetch_finishes_the_memo_answers_without_a_new_fetch():
    book, release, calls = _hanging_book(_payload())
    assert book.get("AAA", wait_seconds=0.1)[1] == EXT_GET_TIMEOUT
    release.set()
    _wait_done(book)
    quote, why = book.get("AAA", wait_seconds=2.0)
    assert why is None and quote.bid == 10.0  # the late fetch memoized it
    assert calls == ["AAA"]


def test_a_failed_late_fetch_is_reported_without_another_try():
    book, release, calls = _hanging_book(ConnectionError("down"))
    assert book.get("AAA", wait_seconds=0.1)[1] == EXT_GET_TIMEOUT
    release.set()
    _wait_done(book)
    assert book.get("AAA", wait_seconds=2.0) == (None, EXT_FETCH_FAILED)
    assert calls == ["AAA"], "a waited get must not refetch a symbol that timed out this cycle"


def test_unwaited_get_keeps_its_old_behavior():
    book, release, calls = _hanging_book(ConnectionError("down"))
    assert book.get("AAA", wait_seconds=0.1)[1] == EXT_GET_TIMEOUT
    release.set()
    _wait_done(book)
    # The unbounded path still has its second attempt (max_fetch_attempts=2).
    assert book.get("AAA") == (None, EXT_FETCH_FAILED)
    assert calls == ["AAA", "AAA"]


def test_other_symbols_are_not_affected():
    calls: list = []
    release = threading.Event()

    def fetch(sym):
        calls.append(sym)
        if sym == "AAA":
            release.wait(5.0)
            return []
        return [{**_payload()[0], "symbol": sym}]

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch, clock=lambda: NOW)
    try:
        assert book.get("AAA", wait_seconds=0.1)[1] == EXT_GET_TIMEOUT
        quote, why = book.get("BBB", wait_seconds=2.0)
    finally:
        release.set()
    assert why is None and quote.symbol == "BBB"


def test_exit_widen_still_applies_after_a_timeout():
    """A late quote wider than the entry cap but inside the exit cap is still
    usable for an exit (get(exit=True)) from the memo."""
    book_payload = _payload(bid=10.0, ask=10.15)  # ~149 bps
    release = threading.Event()

    def fetch(sym):
        release.wait(5.0)
        return book_payload

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, max_exit_spread_bps=300,
                             fetch=fetch, clock=lambda: NOW)
    assert book.get("AAA", wait_seconds=0.1)[1] == EXT_GET_TIMEOUT
    release.set()
    _wait_done(book)
    assert book.get("AAA", wait_seconds=1.0)[1] == "ext_spread_too_wide"
    quote, why = book.get("AAA", wait_seconds=1.0, exit=True)
    assert why is None and quote.bid == 10.0
