"""Offline tests for execution/extended_quotes.py."""
import threading
import time
from datetime import datetime, timezone

import pytest

from execution import extended_quotes as eq

NOW = datetime(2026, 11, 25, 22, 0, 0, tzinfo=timezone.utc)
NOW_S = NOW.timestamp()


def row(bid=350.82, ask=351.0, ts=None, **kw):
    d = {"symbol": "AAPL", "bidSize": 2, "bidPrice": bid, "askSize": 80,
         "askPrice": ask, "volume": 1.0, "timestamp": ts if ts is not None else int(NOW_S * 1000)}
    d.update(kw)
    return d


def parse(payload, age=300.0, spread=100.0):
    return eq.parse_aftermarket_quote(payload, now_utc=NOW, max_age_seconds=age, max_spread_bps=spread)


def test_ms_and_seconds_timestamps():
    q, r = parse([row(ts=int(NOW_S * 1000))])
    assert r is None and q.ts == NOW
    q2, r2 = parse(row(ts=int(NOW_S)))
    assert r2 is None and q2.ts == NOW
    assert q.bid_size == 2 and q.ask_size == 80
    assert q.mid == pytest.approx((350.82 + 351.0) / 2)
    assert q.spread_bps == pytest.approx(0.18 / q.mid * 1e4)


@pytest.mark.parametrize("payload", [[], None, {}, "x", [None]])
def test_no_quote(payload):
    assert parse(payload) == (None, eq.EXT_NO_QUOTE)


@pytest.mark.parametrize("kw", [
    dict(bid=0), dict(bid=-1), dict(ask=0), dict(bid=352, ask=351),
    dict(bid=float("nan")), dict(ask=float("inf")), dict(bid=None), dict(bid="abc"),
])
def test_bad_prices(kw):
    assert parse([row(**kw)]) == (None, eq.EXT_BAD_QUOTE)


def test_equal_bid_ask_allowed():
    q, r = parse([row(bid=100, ask=100)])
    assert r is None and q.spread_bps == 0


def test_spread_boundary():
    q, r = parse([row(bid=99.5, ask=100.5)], spread=100.0)
    assert r is None or r == eq.EXT_SPREAD_TOO_WIDE
    mid = 100.0
    bps = (100.5 - 99.5) / mid * 1e4
    assert parse([row(bid=99.5, ask=100.5)], spread=bps)[1] is None
    assert parse([row(bid=99.5, ask=100.5)], spread=bps - 0.01) == (None, eq.EXT_SPREAD_TOO_WIDE)


def test_age_boundary():
    ok = parse([row(ts=int((NOW_S - 300) * 1000))], age=300)
    assert ok[1] is None
    assert parse([row(ts=int((NOW_S - 301) * 1000))], age=300) == (None, eq.EXT_STALE_QUOTE)


@pytest.mark.parametrize("age", [0, 0.0, -1, float("nan"), float("inf"), None])
def test_age_check_cannot_be_disabled(age):
    with pytest.raises(ValueError):
        parse([row()], age=age)


@pytest.mark.parametrize("ts", [None, "abc", 0, -5, float("nan")])
def test_missing_timestamp_is_stale(ts):
    assert parse([row(ts=ts, timestamp=ts)]) == (None, eq.EXT_STALE_QUOTE)


def test_missing_timestamp_key():
    d = row()
    del d["timestamp"]
    assert parse([d]) == (None, eq.EXT_STALE_QUOTE)


def test_future_timestamp():
    assert parse([row(ts=int((NOW_S + 120) * 1000))]) == (None, eq.EXT_BAD_QUOTE)
    assert parse([row(ts=int((NOW_S + 30) * 1000))])[1] is None


def make_book(fetch, **kw):
    return eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100,
                                fetch=fetch, clock=lambda: NOW, **kw)


def test_memoization_and_case_variants():
    calls = []

    def fetch(sym):
        calls.append(sym)
        return [row()]

    b = make_book(fetch)
    a1 = b.get("aapl")
    a2 = b.get(" AAPL ")
    a3 = b.get("AAPL")
    assert a1 == a2 == a3 and a1[1] is None
    assert calls == ["AAPL"]
    assert b.stats()["fetches"] == 1


def test_fetch_failure_retried_then_reported():
    calls = []

    def fetch(sym):
        calls.append(sym)
        raise RuntimeError("boom secret=abc")

    b = make_book(fetch)
    assert b.get("X") == (None, eq.EXT_FETCH_FAILED)
    assert b.get("x") == (None, eq.EXT_FETCH_FAILED)  # retry (attempt 2)
    assert b.get("X") == (None, eq.EXT_FETCH_FAILED)  # budget spent: no third call
    assert len(calls) == 2
    assert b.stats() == {"fetches": 2, "refetches": 0, "symbols": 0, "reasons": {eq.EXT_FETCH_FAILED: 2}}
    assert b.get("") == (None, eq.EXT_NO_QUOTE)


def test_fetch_failure_then_success_is_used():
    outcomes = [RuntimeError("timeout"), [row()]]

    def fetch(sym):
        o = outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o

    b = make_book(fetch)
    assert b.get("AAPL") == (None, eq.EXT_FETCH_FAILED)
    q, r = b.get("AAPL")
    assert r is None and q.bid == 350.82
    assert b.get("AAPL")[1] is None and outcomes == []  # memoized: no more fetches


def test_max_fetch_attempts_configurable():
    calls = []

    def fetch(sym):
        calls.append(sym)
        raise TimeoutError()

    b = make_book(fetch, max_fetch_attempts=1)
    for _ in range(3):
        assert b.get("A") == (None, eq.EXT_FETCH_FAILED)
    assert calls == ["A"]


@pytest.mark.parametrize("n", [0, -1, 1.5, True, None])
def test_max_fetch_attempts_invalid(n):
    with pytest.raises(ValueError):
        make_book(lambda s: [], max_fetch_attempts=n)


def test_empty_payload_is_no_quote_and_memoized():
    calls = []

    def fetch(sym):
        calls.append(sym)
        return []

    b = make_book(fetch)
    assert b.get("A") == (None, eq.EXT_NO_QUOTE)
    assert b.get("A") == (None, eq.EXT_NO_QUOTE)
    assert calls == ["A"]


@pytest.mark.parametrize("kw", [dict(bidSize=0), dict(askSize=0), dict(bidSize=0.0, askSize=0)])
def test_zero_touch_size_is_no_quote(kw):
    assert parse([row(**kw)]) == (None, eq.EXT_NO_QUOTE)


@pytest.mark.parametrize("kw", [dict(bidSize=None), dict(askSize="n/a")])
def test_unknown_touch_size_allowed(kw):
    q, r = parse([row(**kw)])
    assert r is None
    assert (q.bid_size is None) or (q.ask_size is None)


def test_memo_hit_ages_past_limit_becomes_stale():
    now = [NOW]
    calls = []

    def fetch(sym):
        calls.append(sym)
        return [row(ts=int((NOW_S - 100) * 1000))]

    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, fetch=fetch, clock=lambda: now[0])
    assert b.get("AAPL")[1] is None  # 100 s old at fetch
    now[0] = datetime.fromtimestamp(NOW_S + 200, tz=timezone.utc)
    assert b.get("AAPL")[1] is None  # 300 s: still at the limit
    now[0] = datetime.fromtimestamp(NOW_S + 201, tz=timezone.utc)
    # Memo hit aged out: one refetch (same aged payload), still stale.
    assert b.get("AAPL") == (None, eq.EXT_STALE_QUOTE)
    assert b.peek("AAPL") == (None, eq.EXT_STALE_QUOTE)
    assert calls == ["AAPL", "AAPL"]
    assert b.get("AAPL") == (None, eq.EXT_STALE_QUOTE)  # refetch budget spent
    assert calls == ["AAPL", "AAPL"]


def test_not_before_floor():
    floor = datetime.fromtimestamp(NOW_S - 60, tz=timezone.utc)
    b = make_book(lambda s: [row(ts=int((NOW_S - 61) * 1000))])
    assert b.get("A", not_before=floor) == (None, eq.EXT_STALE_QUOTE)
    assert b.get("A")[1] is None  # same memoized quote, no floor
    b2 = make_book(lambda s: [row(ts=int((NOW_S - 60) * 1000))])
    assert b2.get("A", not_before=floor)[1] is None  # exactly at the floor is in session
    assert parse([row(ts=int((NOW_S - 61) * 1000))])[1] is None
    assert eq.parse_aftermarket_quote([row(ts=int((NOW_S - 61) * 1000))], now_utc=NOW,
                                      max_age_seconds=300, max_spread_bps=100,
                                      not_before=floor) == (None, eq.EXT_STALE_QUOTE)


def test_prefetch_deadline():
    ticks = iter([0.0, 0.0, 0.5, 1.0, 1.5, 2.0])
    calls = []

    def fetch(sym):
        calls.append(sym)
        return [row()] if sym != "B" else []

    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, fetch=fetch,
                             clock=lambda: NOW, monotonic=lambda: next(ticks))
    out = b.prefetch(["a", "B", "a", "C", "D"], deadline_seconds=1.0)
    assert out == {"A": None, "B": eq.EXT_NO_QUOTE, "C": eq.EXT_PREFETCH_DEADLINE,
                   "D": eq.EXT_PREFETCH_DEADLINE}
    assert calls == ["A", "B"]
    # Deadline skips are not memoized: a later get fetches.
    assert b.peek("C") == (None, eq.EXT_PREFETCH_DEADLINE)
    assert b.get("C")[1] is None and calls == ["A", "B", "C"]


@pytest.mark.parametrize("d", [-1, float("nan"), None])
def test_prefetch_invalid_deadline(d):
    with pytest.raises(ValueError):
        make_book(lambda s: [row()]).prefetch(["A"], deadline_seconds=d)


def test_prefetch_fetch_failure_reported():
    b = make_book(lambda s: (_ for _ in ()).throw(RuntimeError("x")))
    assert b.prefetch(["A"], deadline_seconds=10) == {"A": eq.EXT_FETCH_FAILED}


def test_peek_never_fetches():
    calls = []

    def fetch(sym):
        calls.append(sym)
        return [row()]

    b = make_book(fetch)
    assert b.peek("AAPL") == (None, eq.EXT_NOT_FETCHED)
    assert b.peek("") == (None, eq.EXT_NO_QUOTE)
    assert calls == []
    b.get("AAPL")
    q, r = b.peek("aapl")
    assert r is None and q.symbol == "AAPL"
    assert calls == ["AAPL"]


def test_peek_after_fetch_failure():
    b = make_book(lambda s: (_ for _ in ()).throw(RuntimeError("x")))
    b.get("A")
    assert b.peek("A") == (None, eq.EXT_FETCH_FAILED)


def test_reasons_per_symbol():
    payloads = {"A": [row()], "B": [], "C": [row(bid=90, ask=110)]}

    def fetch(sym):
        if sym == "D":
            raise RuntimeError("down")
        return payloads[sym]

    b = make_book(fetch)
    assert b.reasons() == {}
    for s in ("A", "B", "C", "D"):
        b.get(s)
    assert b.reasons() == {"A": None, "B": eq.EXT_NO_QUOTE, "C": eq.EXT_SPREAD_TOO_WIDE,
                           "D": eq.EXT_FETCH_FAILED}
    floor = datetime.fromtimestamp(NOW_S + 1, tz=timezone.utc)
    assert b.reasons(not_before=floor)["A"] == eq.EXT_STALE_QUOTE


def test_per_symbol_single_flight_does_not_block_other_symbols():
    release = threading.Event()
    a_started = threading.Event()
    calls = []

    def fetch(sym):
        calls.append(sym)
        if sym == "A":
            a_started.set()
            assert release.wait(5.0)
        return [row()]

    b = make_book(fetch)
    t = threading.Thread(target=b.get, args=("A",))
    t.start()
    assert a_started.wait(5.0)
    t0 = time.monotonic()
    assert b.get("B")[1] is None  # not blocked by the hung A fetch
    assert time.monotonic() - t0 < 2.0
    release.set()
    t.join(5.0)
    assert sorted(calls) == ["A", "B"]


@pytest.mark.parametrize("age", [0, 0.0, -5, float("nan")])
def test_book_explicit_non_positive_max_age_raises(age):
    with pytest.raises(ValueError):
        eq.ExtendedQuoteBook(max_age_seconds=age, max_spread_bps=100, fetch=lambda s: [])


def test_buy_sell_prices_and_reasons():
    b = make_book(lambda s: [row(bid=10.0, ask=10.02)])
    assert b.buy_price("a") == (10.02, None)
    assert b.sell_price("a") == (10.0, None)
    bad = make_book(lambda s: [])
    assert bad.buy_price("a") == (None, eq.EXT_NO_QUOTE)
    assert bad.sell_price("a") == (None, eq.EXT_NO_QUOTE)


def test_thread_single_flight():
    calls = []

    def fetch(sym):
        calls.append(sym)
        time.sleep(0.05)
        return [row()]

    b = make_book(fetch)
    out = []
    ts = [threading.Thread(target=lambda: out.append(b.get("AAPL"))) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 1 and len(out) == 8 and all(o == out[0] for o in out)


def test_limit_price_math():
    lp = eq.ExtendedQuoteBook.limit_price
    assert lp("BUY", 100.0, 50) == pytest.approx(100.5)
    assert lp("buy", 100.0, 0) == 100.0
    assert lp("SELL", 100.0, 50) == pytest.approx(99.5)


@pytest.mark.parametrize("p,b", [(float("nan"), 5), (100, float("nan")), (None, 5),
                                 (float("inf"), 5), ("x", 5)])
def test_limit_price_non_finite(p, b):
    assert eq.ExtendedQuoteBook.limit_price("BUY", p, b) is None
    assert eq.ExtendedQuoteBook.limit_price("SELL", p, b) is None


def test_defaults_from_settings(monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 999.0)  # regular session only
    monkeypatch.setattr(settings, "PAPER_EXT_MAX_QUOTE_AGE_SECONDS", 12.0)
    monkeypatch.setattr(settings, "PAPER_EXT_MAX_SPREAD_BPS", 34.0)
    b = eq.ExtendedQuoteBook(fetch=lambda s: [], clock=lambda: NOW)
    assert b._max_age == 12.0 and b._max_spread == 34.0


# --- wave 2: aged-memo refetch -------------------------------------------------


def _aging_book(payloads, now, **kw):
    """A book whose fetch pops ``payloads`` in order (an Exception is raised)."""
    calls = []

    def fetch(sym):
        calls.append(sym)
        o = payloads.pop(0)
        if isinstance(o, Exception):
            raise o
        return o

    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, fetch=fetch,
                             clock=lambda: now[0], **kw)
    return b, calls


def _at(offset_s):
    return datetime.fromtimestamp(NOW_S + offset_s, tz=timezone.utc)


def test_aging_memo_refetches_once_and_fresh_quote_is_used():
    now = [NOW]
    b, calls = _aging_book([[row(ts=int(NOW_S * 1000))],
                            [row(bid=351.0, ask=351.2, ts=int((NOW_S + 400) * 1000))]], now)
    assert b.get("AAPL")[1] is None
    now[0] = _at(400)  # first quote is 400 s old now
    q, r = b.get("AAPL")
    assert r is None and q.bid == 351.0  # the refetched quote
    assert calls == ["AAPL", "AAPL"]
    assert b.get("AAPL")[1] is None and len(calls) == 2  # fresh memo: no fetch
    assert b.stats()["fetches"] == 2


def test_refetch_budget_respected():
    now = [NOW]
    payloads = [[row(ts=int(NOW_S * 1000))], [row(ts=int((NOW_S + 400) * 1000))],
                [row(ts=int((NOW_S + 800) * 1000))]]
    b, calls = _aging_book(payloads, now)
    b.get("A")
    now[0] = _at(400)
    assert b.get("A")[1] is None  # refetch 1 (default budget 1)
    now[0] = _at(800)
    assert b.get("A") == (None, eq.EXT_STALE_QUOTE)  # budget spent: no third fetch
    assert len(calls) == 2


def test_refetch_budget_configurable_and_zero_disables():
    now = [NOW]
    b, calls = _aging_book([[row(ts=int(NOW_S * 1000))]], now, max_refetches=0)
    b.get("A")
    now[0] = _at(400)
    assert b.get("A") == (None, eq.EXT_STALE_QUOTE)
    assert calls == ["A"]


@pytest.mark.parametrize("n", [-1, 1.5, True, None])
def test_max_refetches_invalid(n):
    with pytest.raises(ValueError):
        make_book(lambda s: [], max_refetches=n)


def test_refetch_does_not_consume_fetch_attempts():
    now = [NOW]
    b, calls = _aging_book([[row(ts=int(NOW_S * 1000))], RuntimeError("down")], now,
                           max_fetch_attempts=1)
    b.get("A")
    now[0] = _at(400)
    assert b.get("A") == (None, eq.EXT_FETCH_FAILED)  # refetch failed: vendor failure
    assert b.peek("A") == (None, eq.EXT_STALE_QUOTE)  # the aged memo stays
    assert b._attempts == {}
    assert len(calls) == 2


@pytest.mark.parametrize("case", ["floor", "spread", "static", "unusable_at_fetch"])
def test_no_refetch_unless_stale_by_age_only(case):
    now = [NOW]
    if case == "spread":
        payload = [row(bid=90, ask=110, ts=int(NOW_S * 1000))]
    elif case == "static":
        payload = []
    else:
        payload = [row(ts=int(NOW_S * 1000))]
    b, calls = _aging_book([payload, payload], now)
    floor_at_fetch = _at(1) if case == "unusable_at_fetch" else None
    b.get("A", not_before=floor_at_fetch)
    if case == "floor":
        # Fresh by age, but before the session floor: not an age-out.
        assert b.get("A", not_before=_at(1)) == (None, eq.EXT_STALE_QUOTE)
    else:
        now[0] = _at(400)
        assert b.get("A")[1] is not None
    assert calls == ["A"]


def test_concurrent_callers_single_flight_the_refetch():
    now = [NOW]
    release = threading.Event()
    started = threading.Event()
    calls = []

    def fetch(sym):
        calls.append(sym)
        if len(calls) == 2:
            started.set()
            assert release.wait(5.0)
            return [row(ts=int((NOW_S + 400) * 1000))]
        return [row(ts=int(NOW_S * 1000))]

    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, fetch=fetch,
                             clock=lambda: now[0])
    b.get("A")
    now[0] = _at(400)
    out = []
    ts = [threading.Thread(target=lambda: out.append(b.get("A"))) for _ in range(6)]
    ts[0].start()
    assert started.wait(5.0)
    [t.start() for t in ts[1:]]
    time.sleep(0.05)
    release.set()
    [t.join(5.0) for t in ts]
    assert len(calls) == 2  # one refetch shared by all six callers
    assert len(out) == 6 and all(o[1] is None for o in out)


# --- wave 2: instant FMP skips -------------------------------------------------


@pytest.mark.parametrize("cause", ["cooldown", "no_api_key"])
def test_fmp_skip_is_distinct_and_burns_no_attempt(cause):
    from data.fmp_client import FMPRequestSkipped

    calls = []

    def fetch(sym):
        calls.append(sym)
        raise FMPRequestSkipped("skipped", cause)

    b = make_book(fetch, max_fetch_attempts=1)
    for _ in range(3):
        assert b.get("A") == (None, eq.EXT_FMP_UNAVAILABLE)
    assert len(calls) == 3  # every call asks the client again
    assert b._attempts == {}
    assert b.peek("A") == (None, eq.EXT_FMP_UNAVAILABLE)
    assert b.reasons() == {"A": eq.EXT_FMP_UNAVAILABLE}
    assert b.stats()["reasons"] == {eq.EXT_FMP_UNAVAILABLE: 3}


def test_real_fmp_failure_still_burns_attempts():
    from data.fmp_client import FMPUnavailable

    calls = []

    def fetch(sym):
        calls.append(sym)
        raise FMPUnavailable("HTTP 503")

    b = make_book(fetch, max_fetch_attempts=1)
    assert b.get("A") == (None, eq.EXT_FETCH_FAILED)
    assert b.get("A") == (None, eq.EXT_FETCH_FAILED)
    assert calls == ["A"]


def test_skip_then_success_is_used():
    from data.fmp_client import FMPRequestSkipped

    outcomes = [FMPRequestSkipped("cooldown", "cooldown"), [row()]]

    def fetch(sym):
        o = outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o

    b = make_book(fetch)
    assert b.get("A") == (None, eq.EXT_FMP_UNAVAILABLE)
    assert b.get("A")[1] is None
    assert b.peek("A")[1] is None


# --- wave 2: prefetch ----------------------------------------------------------


def test_prefetch_passes_not_before():
    floor = _at(1)
    b = make_book(lambda s: [row()])
    assert b.prefetch(["A"], deadline_seconds=10, not_before=floor) == {"A": eq.EXT_STALE_QUOTE}
    assert b.prefetch(["A"], deadline_seconds=10) == {"A": None}  # same memo, no floor
    assert b.reasons(not_before=floor) == {"A": eq.EXT_STALE_QUOTE}
    assert b.reasons() == {"A": None}


def test_prefetch_lock_wait_bounded_by_deadline():
    release = threading.Event()
    started = threading.Event()
    calls = []

    def fetch(sym):
        calls.append(sym)
        if sym == "A" and len(calls) == 1:
            started.set()
            assert release.wait(5.0)
        return [row()]

    b = make_book(fetch)
    t = threading.Thread(target=b.get, args=("A",))
    t.start()
    assert started.wait(5.0)
    t0 = time.monotonic()
    out = b.prefetch(["A", "B"], deadline_seconds=0.3)
    elapsed = time.monotonic() - t0
    release.set()
    t.join(5.0)
    assert out["A"] == eq.EXT_PREFETCH_DEADLINE
    assert elapsed < 2.0
    assert calls.count("A") == 1  # the prefetch never fetched A itself
    assert b.peek("A")[1] is None  # the other caller's fetch landed afterwards


def test_prefetch_lock_timeout_not_memoized():
    b = make_book(lambda s: [row()])
    lock = b._symbol_lock("A")
    lock.acquire()
    try:
        assert b.prefetch(["A"], deadline_seconds=0.05) == {"A": eq.EXT_PREFETCH_DEADLINE}
        assert b.peek("A") == (None, eq.EXT_PREFETCH_DEADLINE)
    finally:
        lock.release()
    assert b.get("A")[1] is None


# --- wave 2: sizes and malformed payloads --------------------------------------


@pytest.mark.parametrize("kw", [
    dict(bidSize=-1), dict(askSize=-0.5), dict(bidSize=float("nan")), dict(askSize=float("inf")),
    dict(bidSize=-1, askSize=0),
])
def test_negative_or_non_finite_size_is_bad_quote(kw):
    assert parse([row(**kw)]) == (None, eq.EXT_BAD_QUOTE)


def test_none_sizes_allowed():
    q, r = parse([row(bidSize=None, askSize=None)])
    assert r is None and q.bid_size is None and q.ask_size is None


def test_payload_whose_get_raises_is_bad_quote():
    class Exploding(dict):
        def get(self, *a, **k):
            raise RuntimeError("malformed")

    b = make_book(lambda s: [Exploding(row())])
    assert b.get("A") == (None, eq.EXT_BAD_QUOTE)
    assert b.peek("A") == (None, eq.EXT_BAD_QUOTE)


def test_fmp_skip_during_refetch_spends_no_refetch_budget():
    from data.fmp_client import FMPRequestSkipped

    now = [NOW]
    b, calls = _aging_book([[row(ts=int(NOW_S * 1000))], FMPRequestSkipped("c", "cooldown"),
                            [row(ts=int((NOW_S + 400) * 1000))]], now)
    b.get("A")
    now[0] = _at(400)
    assert b.get("A") == (None, eq.EXT_FMP_UNAVAILABLE)
    assert b.get("A")[1] is None  # the refetch budget was still there
    assert len(calls) == 3


# -- PR-2: may_continue and prefetch_then_peek ----------------------------------

def test_prefetch_may_continue_false_stops_fetching():
    from datetime import datetime, timezone

    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    calls = []
    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75,
                             fetch=lambda s: calls.append(s) or [], clock=lambda: now)
    left = iter([True, False])
    out = b.prefetch(["A", "B", "C"], deadline_seconds=60, may_continue=lambda: next(left, False))
    assert calls == ["A"]
    assert out == {"A": eq.EXT_NO_QUOTE, "B": eq.EXT_PREFETCH_DEADLINE, "C": eq.EXT_PREFETCH_DEADLINE}

    def _raise():
        raise RuntimeError("gate unreadable")

    calls.clear()
    b2 = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75,
                              fetch=lambda s: calls.append(s) or [], clock=lambda: now)
    b2.prefetch(["A"], deadline_seconds=60, may_continue=_raise)
    assert calls == [], "an unreadable gate stops fetching (fail closed)"


def test_prefetch_then_peek_reads_only_the_memo_after_the_deadline(monkeypatch):
    from datetime import datetime, timezone

    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    t = {"v": 0.0}
    calls = []

    def fetch(s):
        calls.append(s)
        t["v"] += 2.0
        return []

    monkeypatch.setattr(eq, "prefetch_deadline_seconds", lambda book=None: 1.0)
    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch,
                             clock=lambda: now, monotonic=lambda: t["v"])
    got = eq.prefetch_then_peek(b, ["a", "B", "a"], not_before=None)
    assert calls == ["A"]
    assert got == {"A": (None, eq.EXT_NO_QUOTE), "B": (None, eq.EXT_PREFETCH_DEADLINE)}


# -- extended-hours PR-2 fixes: refetch rules, cycle budget, get wait cap ----------

def _consumer_fetch(now, calls):
    """Fetch returning a quote printed 'now' on the book's fake clock."""
    def fetch(sym):
        calls.append(sym)
        return [row(ts=int(now[0].timestamp() * 1000))]
    return fetch


def test_three_consumer_sequence_stays_usable_across_the_cycle():
    """Prefetches at t+0, t+330 and t+660 (module, rule-arm steps...) each get a
    fresh quote: bounded-prefetch refetches do not spend the get() cap."""
    now = [NOW]
    calls = []
    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100,
                             fetch=_consumer_fetch(now, calls), clock=lambda: now[0])
    assert b.prefetch(["A"], deadline_seconds=60) == {"A": None}
    for t in (330, 660):
        now[0] = _at(t)
        assert b.prefetch(["A"], deadline_seconds=60) == {"A": None}, t
    assert len(calls) == 3
    # ... and the unbounded get path (fresh exit) still has its own one refetch.
    now[0] = _at(990)
    assert b.get("A")[1] is None
    assert len(calls) == 4


def test_unbounded_get_cap_unchanged_after_bounded_refetches():
    now = [NOW]
    calls = []
    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100,
                             fetch=_consumer_fetch(now, calls), clock=lambda: now[0])
    b.get("A")
    now[0] = _at(330)
    assert b.get("A")[1] is None  # the one allowed get() refetch
    now[0] = _at(660)
    assert b.get("A") == (None, eq.EXT_STALE_QUOTE)  # cap spent on the get path
    assert b.prefetch(["A"], deadline_seconds=60) == {"A": None}  # a bounded prefetch still refreshes
    assert len(calls) == 3


def test_refetch_skipped_inside_the_minimum_interval_after_a_failed_refetch():
    """A failed refetch stamps the symbol's last try: the next consumer within
    60 s does not hammer the vendor again; after the gap it retries."""
    now = [NOW]
    outcomes = [[row(ts=int(NOW_S * 1000))], RuntimeError("vendor down"),
                [row(ts=int((NOW_S + 400) * 1000))]]
    b, calls = _aging_book(outcomes, now)
    b.get("A")
    now[0] = _at(330)
    assert b.prefetch(["A"], deadline_seconds=10) == {"A": eq.EXT_FETCH_FAILED}  # refetch failed
    assert len(calls) == 2
    now[0] = _at(350)  # 20 s after the failed try
    assert b.prefetch(["A"], deadline_seconds=10) == {"A": eq.EXT_STALE_QUOTE}
    assert len(calls) == 2, "inside the minimum interval: no fetch"
    now[0] = _at(400)  # 70 s after it
    assert b.prefetch(["A"], deadline_seconds=10) == {"A": None}
    assert len(calls) == 3


def test_refetch_skipped_when_quote_was_already_old_at_fetch():
    """An illiquid name returns the same print: a quote already older than
    max_age/2 when fetched is not refetched when it ages out."""
    now = [NOW]
    calls = []
    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, clock=lambda: now[0],
                             fetch=lambda s: calls.append(s) or [row(ts=int((NOW_S - 200) * 1000))])
    assert b.get("A")[1] is None  # age 200 at fetch (> 150): usable, but old
    now[0] = _at(150)  # age 350: aged out
    assert b.prefetch(["A"], deadline_seconds=10) == {"A": eq.EXT_STALE_QUOTE}
    assert len(calls) == 1, "no wasted refetch"


def test_cycle_budget_caps_the_prefetch_deadline(monkeypatch):
    t = [100.0]
    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, fetch=lambda s: [],
                             monotonic=lambda: t[0], cycle_budget_seconds=240)
    assert b.cycle_remaining_seconds() == pytest.approx(240.0)
    monkeypatch.setattr("settings.settings.PIPELINE_STEP_TIMEOUT_SECONDS", 1800)
    assert eq.prefetch_deadline_seconds(b) == pytest.approx(120.0)  # per-consumer cap binds
    t[0] = 100.0 + 200.0
    assert eq.prefetch_deadline_seconds(b) == pytest.approx(40.0)  # the cycle remainder binds
    t[0] = 100.0 + 500.0
    assert b.cycle_remaining_seconds() == 0.0
    assert eq.prefetch_deadline_seconds(b) == 0.0  # floored at 0


def test_no_book_or_no_budget_keeps_the_per_consumer_value():
    plain = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, fetch=lambda s: [])
    assert plain.cycle_remaining_seconds() is None
    base = eq.prefetch_deadline_seconds()
    assert eq.prefetch_deadline_seconds(None) == base
    assert eq.prefetch_deadline_seconds(plain) == base


def test_invalid_cycle_budget_rejected():
    for bad in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, cycle_budget_seconds=bad)


def test_prefetch_with_zero_deadline_fetches_nothing_and_marks_deadline():
    calls = []
    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100,
                             fetch=lambda s: calls.append(s) or [row()])
    out = b.prefetch(["A", "B"], deadline_seconds=0)
    assert calls == []
    assert out == {"A": eq.EXT_PREFETCH_DEADLINE, "B": eq.EXT_PREFETCH_DEADLINE}
    assert b.peek("A")[1] == eq.EXT_PREFETCH_DEADLINE


def test_prefetch_stops_at_an_exhausted_cycle_budget():
    t = [0.0]
    calls = []
    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100,
                             fetch=lambda s: calls.append(s) or [row()],
                             monotonic=lambda: t[0], cycle_budget_seconds=5)
    t[0] = 6.0  # the cycle budget is gone; the caller still passed a long deadline
    out = b.prefetch(["A"], deadline_seconds=100)
    assert calls == [] and out == {"A": eq.EXT_PREFETCH_DEADLINE}


def test_get_wait_seconds_times_out_without_blocking_and_memoizes_later():
    gate = threading.Event()

    def slow(sym):
        gate.wait(5)
        return [row()]

    b = eq.ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=100, fetch=slow,
                             clock=lambda: NOW)
    t0 = time.monotonic()
    assert b.get("A", wait_seconds=0.1) == (None, eq.EXT_GET_TIMEOUT)
    assert time.monotonic() - t0 < 2.0
    gate.set()
    for _ in range(100):
        if b.peek("A")[0] is not None:
            break
        time.sleep(0.02)
    assert b.peek("A")[0] is not None, "the in-flight fetch still memoized"
    assert b.get("A", wait_seconds=0.1)[1] is None  # memo hit never waits


def test_fresh_exit_limit_falls_back_to_the_peeked_quote_on_timeout():
    class Book:
        def __init__(self, quote, why):
            self.quote, self.why = quote, why

        def get(self, symbol, *, not_before=None, wait_seconds=None):
            assert wait_seconds == 5.0
            return None, eq.EXT_GET_TIMEOUT

        def peek(self, symbol, *, not_before=None):
            return self.quote, self.why

    q = eq.ExtQuote("A", 100.0, 100.2, 10.0, 10.0, NOW)
    limit, touch, why = eq.fresh_exit_limit(Book(q, None), "A", not_before=None, wait_seconds=5.0)
    assert why is None and touch == 100.0 and limit is not None and limit < 100.0
    # Peeked memo aged out: the book's own reason, never a guessed price.
    assert eq.fresh_exit_limit(Book(None, eq.EXT_STALE_QUOTE), "A", not_before=None,
                               wait_seconds=5.0) == (None, None, eq.EXT_STALE_QUOTE)
    # Nothing memoized: the timeout itself.
    assert eq.fresh_exit_limit(Book(None, eq.EXT_NOT_FETCHED), "A", not_before=None,
                               wait_seconds=5.0) == (None, None, eq.EXT_GET_TIMEOUT)


def test_paper_session_or_regular_clock_failure_fallback(monkeypatch):
    import shared.market_hours as mh

    def boom(now, regular_open=None):
        raise RuntimeError("clock down")

    monkeypatch.setattr(mh, "paper_session", boom)
    assert eq.paper_session_or_regular(NOW, lambda _n: True) == "regular"
    assert eq.paper_session_or_regular(NOW, lambda _n: False) is None

    def bad_open(_n):
        raise RuntimeError("hours down")

    assert eq.paper_session_or_regular(NOW, bad_open) is None  # unknown: closed
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda n: True)
    assert eq.paper_session_or_regular(NOW) == "regular"


@pytest.mark.parametrize("field", ["PAPER_EXT_LIMIT_BUFFER_BPS", "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS"])
def test_limit_buffer_bps_is_bounded(field):
    """>= 10000 bps would make a SELL limit <= 0; the buffer is capped at 500."""
    from pydantic import ValidationError

    from settings import Settings

    assert getattr(Settings(_env_file=None, **{field: 500.0}), field) == 500.0
    assert getattr(Settings(_env_file=None, **{field: 0.0}), field) == 0.0
    for bad in (500.01, 10000.0, -1.0):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: bad})


def test_cycle_quote_budget_setting_defaults_on_and_must_be_positive():
    from pydantic import ValidationError

    from settings import Settings

    assert Settings(_env_file=None).PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS == 240.0
    for bad in (0.0, -5.0):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS=bad)
