"""FMP PR 8: one ``/quote`` seam per symbol, and the TTM static cache across a
daemon restart (``data/market_data.py``).

Offline: ``data.fmp_client`` endpoints are replaced by counting fakes; the root
conftest redirects the fundamentals disk cache per test.
"""
from __future__ import annotations

import threading
import time
from unittest.mock import patch

import pytest

import data.market_data as md
from data import fmp_client
from settings import settings

_FMP_COMPOSITE = dict(
    MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_FALLBACK_ENABLED=True,
    FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True, FUNDAMENTALS_SOURCE="yahoo",
)
_TS = int(time.time())  # current: an older FMP quote reads as frozen


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1_000_000.0}
    monkeypatch.setattr(md, "_wall_clock", lambda: state["now"])
    return state


@pytest.fixture
def fmp(monkeypatch):
    """Counting fakes for every endpoint get_fundamentals / get_latest_quote use."""
    counts: dict = {}
    payloads = {
        "quote": lambda s: [{"symbol": s, "price": 100.0, "marketCap": 2_000_000.0,
                             "timestamp": _TS}],
        "profile": lambda s: [{"companyName": s, "sector": "Technology", "marketCap": 1.5e6}],
        "key_metrics_ttm": lambda s: [{"returnOnEquityTTM": 0.2}],
        "ratios_ttm": lambda s: [{"priceToEarningsRatioTTM": 20.0, "netIncomePerShareTTM": 5.0,
                                  "priceToBookRatioTTM": 4.0, "bookValuePerShareTTM": 25.0,
                                  "dividendYieldTTM": 0.02, "grossProfitMarginTTM": 0.4}],
        "dividends": lambda s: [],
    }
    per_symbol: dict = {}

    def _make(name):
        def _fn(symbol):
            counts[name] = counts.get(name, 0) + 1
            per_symbol[(name, str(symbol).upper())] = per_symbol.get((name, str(symbol).upper()), 0) + 1
            return payloads[name](str(symbol).upper())
        return _fn

    for name in payloads:
        monkeypatch.setattr(fmp_client, name, _make(name))
    monkeypatch.setattr(md.FMPProvider, "_compute_beta", lambda self, s: float("nan"))
    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
    monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 30)
    return {"counts": counts, "payloads": payloads, "per_symbol": per_symbol}


# ---------------------------------------------------------------------------
# Quote: one request per symbol inside the shared window
# ---------------------------------------------------------------------------

def test_fundamentals_reuses_a_quote_fetched_seconds_earlier(fmp, clock):
    provider = md.FMPProvider(api_key="k")
    provider.get_latest_quote("CAH")          # e.g. the position mark / advisory quote
    clock["now"] += 10
    provider.get_fundamentals("CAH")          # same symbol, 10 s later
    assert fmp["per_symbol"][("quote", "CAH")] == 1


def test_fundamentals_reuse_a_quote_up_to_their_window(fmp, clock, monkeypatch):
    """2026-12-04: the fundamentals refresh may reuse any caller's usable quote
    up to FUNDAMENTALS_QUOTE_REUSE_SECONDS old (it only stamps price ratios and
    refreshes market cap), e.g. last cycle's marking or advisory quote."""
    monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 30)
    monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 3900.0)
    provider = md.FMPProvider(api_key="k")
    provider.get_latest_quote("CAH")
    # Warm the ratios-ttm cache while the quote is fresh: a FRESH ratios fetch
    # stamps with a quote no older than MARKET_DATA_QUOTE_TTL_SECONDS (batch
    # review 25 br002); the routine refresh below serves cached ratios.
    provider.get_fundamentals("CAH")
    clock["now"] += 3900                      # at the edge: still reused
    provider.get_fundamentals("CAH")
    assert fmp["per_symbol"][("quote", "CAH")] == 1


def test_shared_quote_expires_with_the_fundamentals_window(fmp, clock, monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 30)
    monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 3900.0)
    provider = md.FMPProvider(api_key="k")
    provider.get_latest_quote("CAH")
    clock["now"] += 3901                      # past the window: FMP is asked again
    provider.get_fundamentals("CAH")
    assert fmp["per_symbol"][("quote", "CAH")] == 2


def test_shared_quote_expires_with_the_quote_ttl_when_the_window_is_off(fmp, clock, monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 30)
    monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 0.0)
    provider = md.FMPProvider(api_key="k")
    provider.get_latest_quote("CAH")
    clock["now"] += 31                        # past MARKET_DATA_QUOTE_TTL_SECONDS (30)
    provider.get_fundamentals("CAH")
    assert fmp["per_symbol"][("quote", "CAH")] == 2


def test_get_latest_quote_never_reads_an_older_shared_row(fmp, clock):
    """The composite quote cache holds a quote for its TTL on top of what it
    was fetched from: a reused older row would age it past that limit, so the
    quote path always asks FMP unless a request is already in flight."""
    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("CAH")
    clock["now"] += 5
    provider.get_latest_quote("CAH")
    assert fmp["per_symbol"][("quote", "CAH")] == 2


def test_missing_quote_stays_missing_and_is_never_kept(fmp, clock):
    fmp["payloads"]["quote"] = lambda s: []
    provider = md.FMPProvider(api_key="k")
    with pytest.raises(md.MarketDataError):
        provider.get_latest_quote("CAH")
    out = provider.get_fundamentals("CAH")            # no quote: still maps, no stand-in price
    assert provider._quote_memo == {}
    assert fmp["per_symbol"][("quote", "CAH")] == 2   # nothing served from a memo
    cp = out.get("currentPrice")
    assert cp is None or cp != cp                     # NaN, never a stand-in price


def test_unusable_price_is_never_kept(fmp, clock):
    fmp["payloads"]["quote"] = lambda s: [{"symbol": s, "price": float("nan")}]
    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("CAH")
    provider.get_fundamentals("CAH")
    assert provider._quote_memo == {}
    assert fmp["per_symbol"][("quote", "CAH")] == 2


def test_concurrent_callers_for_one_symbol_share_one_request(monkeypatch):
    gate = threading.Event()
    calls = []

    def _slow_quote(symbol):
        calls.append(symbol)
        gate.wait(5)
        return [{"symbol": "CAH", "price": 50.0, "timestamp": _TS}]

    monkeypatch.setattr(fmp_client, "quote", _slow_quote)
    provider = md.FMPProvider(api_key="k")
    results: list = []

    def _worker():
        results.append(provider.get_latest_quote("CAH").price)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not calls:
        time.sleep(0.01)
    time.sleep(0.2)                                    # let the others join the flight
    gate.set()
    for t in threads:
        t.join(10)
    assert results == [50.0] * 8
    assert len(calls) == 1


def test_a_failed_request_is_shared_by_joiners_not_retried_per_caller(monkeypatch):
    from data.fmp_client import FMPUnavailable

    gate = threading.Event()
    calls = []

    def _failing(symbol):
        calls.append(symbol)
        gate.wait(5)
        raise FMPUnavailable("boom")

    monkeypatch.setattr(fmp_client, "quote", _failing)
    provider = md.FMPProvider(api_key="k")
    errors: list = []

    def _worker():
        try:
            provider.get_latest_quote("CAH")
        except md.MarketDataError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert len(errors) == 4 and len(calls) == 1
    assert provider._quote_flights == {}               # nothing left in flight
    assert provider._quote_memo == {}


# ---------------------------------------------------------------------------
# Composite batch: an unusable FMP answer is not asked for twice
# ---------------------------------------------------------------------------

def test_batch_does_not_re_ask_fmp_for_a_symbol_it_just_answered_unusably(monkeypatch):
    per_symbol: dict = {}

    def _quote(symbol):
        sym = str(symbol).upper()
        per_symbol[sym] = per_symbol.get(sym, 0) + 1
        price = 100.0 if sym == "MSFT" else 0                  # BAD: served, no usable price
        return [{"symbol": sym, "price": price, "timestamp": _TS}]

    monkeypatch.setattr(fmp_client, "quote", _quote)
    monkeypatch.setattr(fmp_client, "is_endpoint_out_of_plan", lambda endpoint: endpoint == "batch-quote")
    with patch.multiple("settings.settings", **_FMP_COMPOSITE):
        cp = md.CompositeProvider()
        yf_quote = md.Quote(symbol="BAD", price=7.0, bid=float("nan"), ask=float("nan"),
                            timestamp=None, is_stale=True, source="yfinance")
        with patch.object(md.YFinanceProvider, "get_latest_quote", return_value=yf_quote):
            out = cp.get_quotes_batch(["BAD", "MSFT"])
    assert per_symbol == {"BAD": 1, "MSFT": 1}                  # main: BAD is asked twice
    assert out["MSFT"].source == "fmp" and out["BAD"] is yf_quote


def test_batch_still_retries_fmp_for_a_symbol_whose_request_failed(monkeypatch):
    """A failed request (not a served answer) keeps the existing retry."""
    from data.fmp_client import FMPUnavailable

    per_symbol: dict = {}

    def _quote(symbol):
        sym = str(symbol).upper()
        per_symbol[sym] = per_symbol.get(sym, 0) + 1
        if sym == "FLAKY" and per_symbol[sym] == 1:
            raise FMPUnavailable("timeout")
        return [{"symbol": sym, "price": 10.0, "timestamp": _TS}]

    monkeypatch.setattr(fmp_client, "quote", _quote)
    monkeypatch.setattr(fmp_client, "is_endpoint_out_of_plan", lambda endpoint: endpoint == "batch-quote")
    with patch.multiple("settings.settings", **_FMP_COMPOSITE):
        cp = md.CompositeProvider()
        out = cp.get_quotes_batch(["FLAKY", "MSFT"])
    assert per_symbol["FLAKY"] == 2 and out["FLAKY"].source == "fmp"


def test_a_cycle_asks_fmp_for_each_symbols_quote_at_most_once(fmp, clock, monkeypatch):
    """Marks (batch) then a fundamentals refresh of the same symbols, inside the
    window: each symbol's /quote is requested once."""
    monkeypatch.setattr(fmp_client, "is_endpoint_out_of_plan", lambda endpoint: endpoint == "batch-quote")
    symbols = ["AAA", "BBB", "CCC", "DDD"]
    with patch.multiple("settings.settings", **_FMP_COMPOSITE):
        cp = md.CompositeProvider()
        cp.get_quotes_batch(symbols)
        clock["now"] += 5
        for s in symbols:
            cp._effective_quote_provider.get_fundamentals(s)
    assert {s: fmp["per_symbol"][("quote", s)] for s in symbols} == {s: 1 for s in symbols}


# ---------------------------------------------------------------------------
# TTM: a daemon restart reads the persisted store inside the TTL
# ---------------------------------------------------------------------------

def test_restart_serves_ttm_from_the_persisted_store_within_the_ttl(fmp, clock):
    symbols = [f"S{i:02d}" for i in range(12)]
    first = md.FMPProvider(api_key="k")
    for s in symbols:
        first.get_fundamentals(s)
    assert fmp["counts"]["ratios_ttm"] == 12 and fmp["counts"]["key_metrics_ttm"] == 12

    clock["now"] += 3600                                   # restart an hour later: empty memory
    restarted = md.FMPProvider(api_key="k")
    for s in symbols:
        restarted.get_fundamentals(s)
    assert fmp["counts"]["ratios_ttm"] == 12 and fmp["counts"]["key_metrics_ttm"] == 12
    assert fmp["counts"]["profile"] == 12                  # profile rides the same store


def test_restart_refetches_only_the_entries_past_their_own_ttl(fmp, clock):
    symbols = [f"S{i:02d}" for i in range(12)]
    first = md.FMPProvider(api_key="k")
    for s in symbols:
        first.get_fundamentals(s)
    clock["now"] += 18 * 3600                              # inside some jittered TTLs, past others
    expired = [s for s in symbols if 18 * 3600 > md._jittered_ttl(s, 86_400)]
    assert 0 < len(expired) < len(symbols)
    restarted = md.FMPProvider(api_key="k")
    for s in symbols:
        restarted.get_fundamentals(s)
    assert fmp["counts"]["ratios_ttm"] == 12 + len(expired)
    assert fmp["counts"]["key_metrics_ttm"] == 12 + len(expired)


# ---------------------------------------------------------------------------
# Per-symbol pass: two requests in flight, same answers, same attribution
# ---------------------------------------------------------------------------

def test_quote_pass_keeps_two_requests_in_flight_and_every_answer(monkeypatch):
    """With /batch-quote out of plan, the pass overlaps two /quote round trips
    (so the shared throttle is not left idle) and still asks each symbol once,
    keeps every good answer, records the unusable one and dead-letters a crash."""
    from data import fmp_usage

    lock = threading.Lock()
    state = {"now": 0, "peak": 0}
    per_symbol: dict = {}
    labels: list = []

    def _quote(symbol):
        sym = str(symbol).upper()
        with lock:
            per_symbol[sym] = per_symbol.get(sym, 0) + 1
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            labels.append(fmp_usage.caller_label())
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        if sym == "BOOM":
            raise RuntimeError("parser blew up")
        price = 0 if sym == "BAD" else 10.0
        return [{"symbol": sym, "price": price, "timestamp": _TS}]

    monkeypatch.setattr(fmp_client, "quote", _quote)
    monkeypatch.setattr(fmp_client, "is_endpoint_out_of_plan", lambda endpoint: endpoint == "batch-quote")
    symbols = ["A1", "A2", "BAD", "BOOM", "A3", "A4"]
    provider = md.FMPProvider(api_key="k")
    out = provider._quotes_one_by_one(symbols)

    assert state["peak"] == 2                                  # main: 1 (serial)
    assert state["peak"] <= md._QUOTE_PASS_WORKERS
    assert per_symbol == {s: 1 for s in symbols}
    assert set(out) == {"A1", "A2", "A3", "A4"}
    assert provider.take_unusable_quotes() == {"BAD"}
    # Worker-thread requests are attributed to the code that asked for the pass,
    # never to the pool's ``concurrent.futures.thread:run``.
    assert labels and all(lbl and "concurrent" not in lbl for lbl in labels)
    assert len(set(labels)) == 1


def test_quote_pass_of_one_symbol_runs_on_the_calling_thread(monkeypatch):
    seen: list = []

    def _quote(symbol):
        seen.append(threading.current_thread().name)
        return [{"symbol": str(symbol).upper(), "price": 10.0, "timestamp": _TS}]

    monkeypatch.setattr(fmp_client, "quote", _quote)
    provider = md.FMPProvider(api_key="k")
    out = provider._quotes_one_by_one(["ONE"])
    assert set(out) == {"ONE"} and seen == [threading.current_thread().name]
    assert provider._quotes_one_by_one([]) == {}


# ---------------------------------------------------------------------------
# Batch review 23: overlapping batches reuse each other's quotes (br008) and a
# pool that cannot start still prices every symbol (br007)
# ---------------------------------------------------------------------------

def test_br23_a_batch_reuses_quotes_an_overlapping_batch_already_fetched(monkeypatch):
    """Batch B starts while batch A is mid-pass and asks for symbols A already
    finished: B serves them from the composite cache instead of re-asking FMP
    (main asked again, because A filled the cache only when it returned)."""
    lock = threading.Lock()
    per_symbol: dict = {}
    second: dict = {}

    def _quote(symbol):
        sym = str(symbol).upper()
        with lock:
            per_symbol[sym] = per_symbol.get(sym, 0) + 1
        if sym == "S4" and not second:
            t = threading.Thread(target=lambda: second.update(cp.get_quotes_batch(["S1", "S2", "X"])))
            t.start()
            t.join(10)
        return [{"symbol": sym, "price": 10.0, "timestamp": _TS}]

    monkeypatch.setattr(fmp_client, "quote", _quote)
    monkeypatch.setattr(fmp_client, "is_endpoint_out_of_plan", lambda endpoint: endpoint == "batch-quote")
    monkeypatch.setattr(md, "_QUOTE_PASS_WORKERS", 1)   # deterministic order: S1, S2, S3, S4
    with patch.multiple("settings.settings", **_FMP_COMPOSITE):
        cp = md.CompositeProvider()
        first = cp.get_quotes_batch(["S1", "S2", "S3", "S4"])
    assert set(first) == {"S1", "S2", "S3", "S4"} and set(second) == {"S1", "S2", "X"}
    assert per_symbol == {"S1": 1, "S2": 1, "S3": 1, "S4": 1, "X": 1}   # main: S1 and S2 twice
    assert second["S1"] is first["S1"]


def test_br23_pool_that_cannot_start_prices_serially(monkeypatch):
    import concurrent.futures as cf

    class _NoThreads:
        def __init__(self, *a, **k):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(cf, "ThreadPoolExecutor", _NoThreads)
    monkeypatch.setattr(fmp_client, "quote",
                        lambda s: [{"symbol": str(s).upper(), "price": 10.0, "timestamp": _TS}])
    provider = md.FMPProvider(api_key="k")
    out = provider._quotes_one_by_one(["A1", "A2", "A3"])   # main: RuntimeError escapes
    assert set(out) == {"A1", "A2", "A3"}


def test_br23_quote_cache_is_safe_under_concurrent_put_and_get():
    cache = md._QuoteCache(ttl_seconds=30)
    errors: list = []

    def _work(i):
        try:
            for j in range(500):
                q = md.Quote(symbol=f"S{j % 20}", price=1.0 + i, bid=float("nan"), ask=float("nan"),
                             timestamp=None, is_stale=True, source="fmp")
                cache.put(q)
                cache.get(f"S{(j + 7) % 20}")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_work, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert errors == [] and all(cache.get(f"S{k}") is not None for k in range(20))
