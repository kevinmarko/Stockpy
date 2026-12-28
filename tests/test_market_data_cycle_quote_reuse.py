"""Cycle quote reuse window and fundamentals quote reuse (operator, 2026-12-04).

Inside a pipeline cycle, quote fetches may reuse a usable FMP /quote answer up
to CYCLE_QUOTE_REUSE_SECONDS old; outside one every quote is fresh (30 s
composite cache only). The fundamentals refresh may reuse one up to
FUNDAMENTALS_QUOTE_REUSE_SECONDS old. A reused quote is aged in the composite
cache from its real fetch, so a reader outside the cycle never gets it.
"""
from __future__ import annotations

import time
import asyncio
import contextvars
import inspect
import math

import pytest

from data import market_data as md
from data.market_data import (
    FMPProvider,
    Quote,
    _QuoteCache,
    current_quote_reuse_seconds,
    cycle_quote_reuse,
)

# A current quote time: an FMP quote from before the last session reads as frozen.
_NOW_TS = int(time.time())


def _payload(symbol: str, price: float = 100.0):
    return [{"symbol": symbol, "price": price, "timestamp": _NOW_TS}]


@pytest.fixture
def counted_quote(monkeypatch):
    calls = []

    def _quote(symbol):
        calls.append(symbol)
        return _payload(symbol.upper(), 100.0 + len(calls))

    monkeypatch.setattr("data.fmp_client.quote", _quote)
    return calls


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1_000_000.0}
    monkeypatch.setattr(md, "_wall_clock", lambda: now["t"])
    return now


# ── the window itself ─────────────────────────────────────────────────────────

class TestWindow:
    def test_default_is_no_reuse(self):
        assert current_quote_reuse_seconds() == 0.0

    def test_set_and_reset(self):
        with cycle_quote_reuse(480) as value:
            assert value == 480.0
            assert current_quote_reuse_seconds() == 480.0
        assert current_quote_reuse_seconds() == 0.0

    @pytest.mark.parametrize("bad", [None, "x", float("nan"), float("inf"), -5])
    def test_bad_values_mean_no_reuse(self, bad):
        with cycle_quote_reuse(bad):
            assert current_quote_reuse_seconds() == 0.0

    def test_plain_thread_pool_does_not_inherit_but_copy_context_does(self):
        from concurrent.futures import ThreadPoolExecutor

        with cycle_quote_reuse(480):
            with ThreadPoolExecutor(max_workers=1) as pool:
                plain = pool.submit(current_quote_reuse_seconds).result()
                copied = pool.submit(contextvars.copy_context().run, current_quote_reuse_seconds).result()
        assert plain == 0.0
        assert copied == 480.0


# ── FMPProvider.get_latest_quote ──────────────────────────────────────────────

class TestFMPReuse:
    def test_outside_window_every_call_asks_fmp(self, counted_quote, clock):
        p = FMPProvider(api_key="test-key-abc123")
        p.get_latest_quote("AAPL")
        clock["t"] += 60
        q = p.get_latest_quote("AAPL")
        assert counted_quote == ["AAPL", "AAPL"]
        assert q.reused is False and q.fetched_at == clock["t"]   # arrival time of the fresh request (br003)

    def test_inside_window_reuses_any_callers_answer_with_its_real_fetch_time(self, counted_quote, clock):
        p = FMPProvider(api_key="test-key-abc123")
        first = p.get_latest_quote("AAPL")  # e.g. the data engine at :09
        fetched = clock["t"]
        clock["t"] += 300  # five minutes later
        with cycle_quote_reuse(480):
            again = p.get_latest_quote("AAPL")
        assert counted_quote == ["AAPL"]
        assert again.price == first.price
        assert again.fetched_at == fetched
        assert again.reused is True and first.reused is False

    def test_answer_older_than_window_is_refetched(self, counted_quote, clock):
        p = FMPProvider(api_key="test-key-abc123")
        p.get_latest_quote("AAPL")
        clock["t"] += 481
        with cycle_quote_reuse(480):
            q = p.get_latest_quote("AAPL")
        assert counted_quote == ["AAPL", "AAPL"]
        assert q.reused is False and q.fetched_at == clock["t"]   # arrival time of the fresh request (br003)

    def test_unusable_answer_is_never_reused(self, monkeypatch, clock):
        calls = []

        def _quote(symbol):
            calls.append(symbol)
            return [{"symbol": symbol, "price": None}]

        monkeypatch.setattr("data.fmp_client.quote", _quote)
        p = FMPProvider(api_key="test-key-abc123")
        with cycle_quote_reuse(480):
            for _ in range(2):
                with pytest.raises(md.MarketDataError):
                    p.get_latest_quote("AAPL")
        assert calls == ["AAPL", "AAPL"]

    def test_quote_pass_workers_get_the_window(self, monkeypatch, counted_quote, clock):
        """The per-symbol pass runs in pool threads, which do not inherit the
        context: the window must be handed to them."""
        from data import fmp_client

        monkeypatch.setitem(fmp_client.NOT_IN_PLAN_PATHS, "batch-quote", "measured")
        p = FMPProvider(api_key="test-key-abc123")
        for sym in ("AAPL", "MSFT", "KO"):
            p.get_latest_quote(sym)
        clock["t"] += 200
        with cycle_quote_reuse(480):
            out = p.get_quotes_batch(["AAPL", "MSFT", "KO"])
        assert set(out) == {"AAPL", "MSFT", "KO"}
        assert sorted(counted_quote) == ["AAPL", "KO", "MSFT"]  # no second request


# ── composite cache ages a reused quote from its fetch ────────────────────────

def _quote(sym: str, fetched_at=None) -> Quote:
    return Quote(sym, 10.0, math.nan, math.nan, None, True, "fmp", None, fetched_at=fetched_at)


class TestQuoteCacheAge:
    def test_fresh_quote_gets_full_ttl(self, clock):
        c = _QuoteCache(ttl_seconds=30)
        c.put(_quote("AAPL"))
        assert c.get("AAPL") is not None

    def test_reused_quote_older_than_ttl_is_not_served(self, clock):
        c = _QuoteCache(ttl_seconds=30)
        c.put(_quote("AAPL", fetched_at=clock["t"] - 300))
        assert c.get("AAPL") is None

    def test_reused_quote_within_ttl_is_served(self, clock):
        c = _QuoteCache(ttl_seconds=30)
        c.put(_quote("AAPL", fetched_at=clock["t"] - 10))
        assert c.get("AAPL") is not None

    @pytest.mark.parametrize("bad", [float("nan"), "x"])
    def test_unreadable_fetch_time_is_not_cached(self, clock, bad):
        c = _QuoteCache(ttl_seconds=30)
        c.put(_quote("AAPL", fetched_at=bad))
        assert c.get("AAPL") is None

    def test_future_fetch_time_is_not_cached(self, clock):
        c = _QuoteCache(ttl_seconds=30)
        c.put(_quote("AAPL", fetched_at=clock["t"] + 60))
        assert c.get("AAPL") is None

    def test_fetched_at_is_not_part_of_equality(self):
        assert _quote("AAPL", fetched_at=1.0) == _quote("AAPL")


# ── fundamentals reuse window ─────────────────────────────────────────────────

class TestFundamentalsReuse:
    def test_default_is_65_minutes(self, monkeypatch):
        from settings import settings

        assert type(settings).model_fields["FUNDAMENTALS_QUOTE_REUSE_SECONDS"].default == 3900.0
        monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 30)
        monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 3900.0)
        assert md._quote_reuse_seconds() == 3900.0

    @pytest.mark.parametrize("value", [0.0, float("nan"), 5.0])
    def test_never_below_cache_ttl(self, monkeypatch, value):
        from settings import settings

        monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 30)
        monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", value)
        assert md._quote_reuse_seconds() == 30.0

    def test_cycle_window_default(self):
        from settings import settings

        assert type(settings).model_fields["CYCLE_QUOTE_REUSE_SECONDS"].default == 480.0


# ── the runner sets it for every step, and only during the cycle ──────────────

class TestRunnerScope:
    def _run(self, monkeypatch, seconds):
        from pipeline.runner import AsyncPipelineRunner
        from settings import settings

        monkeypatch.setattr(settings, "CYCLE_QUOTE_REUSE_SECONDS", seconds)
        seen = {}

        class _Async:
            name = "async_step"

            def should_skip(self, ctx):
                return False

            async def run(self, ctx):
                seen["async"] = current_quote_reuse_seconds()

        class _Sync:
            name = "sync_step"

            def should_skip(self, ctx):
                return False

            def run(self, ctx):  # runs in asyncio.to_thread
                seen["sync"] = current_quote_reuse_seconds()

        class _Ctx:
            symbols: list = []
            step_records: list = []
            progress = None

        asyncio.run(AsyncPipelineRunner([_Async(), _Sync()]).run(_Ctx()))
        return seen

    def test_every_step_sees_the_window(self, monkeypatch):
        assert self._run(monkeypatch, 480.0) == {"async": 480.0, "sync": 480.0}
        assert current_quote_reuse_seconds() == 0.0

    def test_zero_turns_it_off(self, monkeypatch):
        assert self._run(monkeypatch, 0.0) == {"async": 0.0, "sync": 0.0}


def test_map_in_copied_contexts_hands_the_window_to_every_worker():
    """Behavioral: each pool job sees the submitting thread's window. (Calling
    copy_context() inside the job would copy the worker's empty context:
    caught in review, 2026-12-04.)"""
    from concurrent.futures import ThreadPoolExecutor

    from pipeline.production_steps import map_in_copied_contexts

    items = list(range(8))
    with cycle_quote_reuse(480):
        with ThreadPoolExecutor(max_workers=3) as pool:
            seen = list(map_in_copied_contexts(pool, lambda _i: current_quote_reuse_seconds(), items))
    assert seen == [480.0] * len(items)
    with ThreadPoolExecutor(max_workers=3) as pool:
        outside = list(map_in_copied_contexts(pool, lambda _i: current_quote_reuse_seconds(), items))
    assert outside == [0.0] * len(items)


def test_advisory_pool_uses_the_context_copying_map():
    from pipeline.production_steps import AdvisoryOverlayStep

    src = inspect.getsource(AdvisoryOverlayStep._evaluate)
    assert "map_in_copied_contexts(pool, _eval_one, symbols)" in src


def test_cycle_quote_is_not_served_fresh_outside_the_cycle(monkeypatch, counted_quote, clock):
    """End to end through CompositeProvider: a quote fetched at :09, reused
    inside the cycle at :14, is not served to a caller outside the cycle (it
    is aged from :09 in the 30 s cache), which asks FMP again."""
    from settings import settings

    monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 30)
    fmp = FMPProvider(api_key="test-key-abc123")
    comp = md.CompositeProvider.__new__(md.CompositeProvider)
    comp._cache = _QuoteCache(ttl_seconds=30)
    monkeypatch.setattr(md.CompositeProvider, "_effective_quote_provider", property(lambda self: fmp))
    monkeypatch.setattr(md.CompositeProvider, "_get_quote_via_fmp_chain",
                        lambda self, sym, include_primary=True: fmp.get_latest_quote(sym))
    fmp.get_latest_quote("AAPL")                    # :09, data engine
    clock["t"] += 300                               # :14
    with cycle_quote_reuse(480):
        inside = comp.get_latest_quote("AAPL")
    assert counted_quote == ["AAPL"]                # reused inside the cycle
    outside = comp.get_latest_quote("AAPL")
    assert counted_quote == ["AAPL", "AAPL"]        # fresh outside it
    assert inside.reused is True and outside.reused is False


# ── batch review 24 ───────────────────────────────────────────────────────────

def _fmp_composite(monkeypatch):
    from settings import settings

    for k, v in dict(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_FALLBACK_ENABLED=True,
                     FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True, FUNDAMENTALS_SOURCE="fmp",
                     FMP_FUNDAMENTALS_ENABLED=True, MARKET_DATA_QUOTE_TTL_SECONDS=30).items():
        monkeypatch.setattr(settings, k, v, raising=False)
    return md.CompositeProvider()


def test_br001_one_fmp_provider_serves_quotes_and_fundamentals(monkeypatch):
    comp = _fmp_composite(monkeypatch)
    assert isinstance(comp._quote_provider, FMPProvider)
    assert comp._fundamentals_provider is comp._quote_provider


def test_br001_fundamentals_quote_is_reused_by_the_cycle_quote_path(monkeypatch, counted_quote, clock):
    """The live 14:09 ET cycle on 2026-12-04 showed no reuse: the data engine's
    fundamentals quote sat in a second FMPProvider's memo. Through the real
    composite wiring, a quote the fundamentals refresh fetched at :09 serves the
    marking/advisory quote at :14 inside the cycle window."""
    comp = _fmp_composite(monkeypatch)
    fund = comp._fundamentals_provider
    fund._quote_payload("AAPL", 3900.0)          # the fundamentals refresh's quote seam
    clock["t"] += 300
    with cycle_quote_reuse(480):
        q = comp.get_latest_quote("AAPL")
    assert counted_quote == ["AAPL"]
    assert q.reused is True


def test_br003_restored_fmp_quote_keeps_its_arrival_age(clock, monkeypatch):
    """A fresh FMP quote re-stored late in a long pass (its first entry already
    expired) is aged from its arrival, so it never outlives the TTL."""
    mono = {"t": 5_000.0}
    monkeypatch.setattr(md.time, "monotonic", lambda: mono["t"])
    c = _QuoteCache(ttl_seconds=30)
    q = _quote("AAPL", fetched_at=clock["t"])        # arrived now
    c.put(q)
    clock["t"] += 31
    mono["t"] += 31                                   # past the TTL mid-pass
    assert c.get("AAPL") is None
    c.put(q)                                          # the composite's re-put
    assert c.get("AAPL") is None                      # still 31 s old: not served


def test_br005_reused_quote_is_not_a_latency_sample(monkeypatch, counted_quote, clock):
    import sys
    import types

    from settings import settings

    comp = _fmp_composite(monkeypatch)
    samples = []
    fake = types.ModuleType("market_data_latency")
    fake.record_quote_latency = lambda *a, **k: samples.append(a[0])
    monkeypatch.setitem(sys.modules, "market_data_latency", fake)
    monkeypatch.setattr(settings, "MARKET_DATA_LATENCY_TRACKING_ENABLED", True)
    comp.get_latest_quote("AAPL")                     # fresh: one sample
    comp.clear_quote_cache()
    clock["t"] += 120
    with cycle_quote_reuse(480):
        assert comp.get_latest_quote("AAPL").reused is True
    assert samples == ["AAPL"]


def test_br006_ratios_stamp_carries_the_quote_fetch_time():
    stamped = md._stamp_quote_price([{"priceToEarningsRatioTTM": 20.0}],
                                    [{"price": 100.0}], 1_234.5)
    assert stamped[0][md._QUOTE_AT_STAMP] == 1_234.5


# ── batch review 25 ───────────────────────────────────────────────────────────
# br002: a FRESH ratios-ttm fetch is stamped with the price it is rescaled from on
# every later cache hit, so the stamp must be a quote no older than
# MARKET_DATA_QUOTE_TTL_SECONDS, not the up-to-65-min-old fundamentals quote.
# br003: these drive the real get_fundamentals wiring, so reverting br006 (the
# stamp time is the quote's arrival) fails here; the helper test above cannot.

def _fundamentals_provider(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 30, raising=False)
    monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 3900, raising=False)
    fmp = FMPProvider(api_key="test-key-abc123")
    stamped = []

    def _static(symbol, endpoint, fetch_fn, **_kw):
        if endpoint != "ratios_ttm":
            return None, False
        payload = fetch_fn(symbol)
        stamped.append(payload)
        return payload, False

    monkeypatch.setattr(fmp, "_static_payload", _static)
    monkeypatch.setattr(fmp, "_compute_beta", lambda symbol: math.nan)
    monkeypatch.setattr("data.fmp_client.ratios_ttm", lambda s: [{"priceToEarningsRatioTTM": 20.0}])
    return fmp, stamped


def test_br25_002_fresh_ratios_are_not_stamped_with_an_hour_old_quote(monkeypatch, counted_quote, clock):
    fmp, stamped = _fundamentals_provider(monkeypatch)
    t0 = clock["t"]
    fmp._quote_payload("AAPL")                      # last cycle's marking quote, price 101
    clock["t"] += 3600                              # this cycle's fundamentals refresh
    fmp.get_fundamentals("AAPL")
    assert counted_quote == ["AAPL", "AAPL"]        # one fresh quote, for the stamp only
    row = stamped[-1][0]
    assert row[md._QUOTE_PRICE_STAMP] == 102.0
    assert row[md._QUOTE_AT_STAMP] == t0 + 3600


def test_br25_003_fresh_ratios_stamp_carries_a_recent_quotes_arrival_time(monkeypatch, counted_quote, clock):
    fmp, stamped = _fundamentals_provider(monkeypatch)
    t0 = clock["t"]
    fmp._quote_payload("AAPL")
    clock["t"] += 10                                # within the 30 s quote TTL
    fmp.get_fundamentals("AAPL")
    assert counted_quote == ["AAPL"]                # reused, no extra request
    row = stamped[-1][0]
    assert row[md._QUOTE_PRICE_STAMP] == 101.0
    assert row[md._QUOTE_AT_STAMP] == t0            # its arrival, not "now" (br006)


def test_br25_002_failed_fresh_quote_leaves_ratios_unstamped(monkeypatch, clock):
    from data.fmp_client import FMPUnavailable

    fmp, stamped = _fundamentals_provider(monkeypatch)
    answers = [_payload("AAPL", 101.0)]

    def _quote(symbol):
        if answers:
            return answers.pop()
        raise FMPUnavailable("down")

    monkeypatch.setattr("data.fmp_client.quote", _quote)
    fmp._quote_payload("AAPL")
    clock["t"] += 3600
    fmp.get_fundamentals("AAPL")
    row = stamped[-1][0]
    assert md._QUOTE_PRICE_STAMP not in row         # not cached rather than mis-stamped
    assert md._QUOTE_AT_STAMP not in row


# Batch review 26 br001/br005: the stamp /quote is fetched only when the stamp can be
# used, i.e. when the ratios payload has a row AND the static cache (the only reader of
# the stamp) is on.

def test_br26_001_empty_ratios_answer_costs_no_stamp_quote(monkeypatch, counted_quote, clock):
    fmp, stamped = _fundamentals_provider(monkeypatch)
    monkeypatch.setattr("data.fmp_client.ratios_ttm", lambda s: [])   # an ETF: no TTM ratios
    fmp._quote_payload("SPY")
    clock["t"] += 3600
    fmp.get_fundamentals("SPY")
    assert counted_quote == ["SPY"]                  # no second /quote for a useless stamp
    assert stamped[-1] == []


def test_br26_001_static_cache_off_costs_no_stamp_quote(monkeypatch, counted_quote, clock):
    from settings import settings

    fmp, stamped = _fundamentals_provider(monkeypatch)
    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 0, raising=False)
    fmp._quote_payload("AAPL")
    clock["t"] += 3600
    fmp.get_fundamentals("AAPL")
    assert counted_quote == ["AAPL"]
    assert md._QUOTE_PRICE_STAMP not in stamped[-1][0]   # never cached, so never stamped


def test_br26_001_cache_on_with_a_row_still_stamps(monkeypatch, counted_quote, clock):
    from settings import settings

    fmp, stamped = _fundamentals_provider(monkeypatch)
    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86400, raising=False)
    fmp._quote_payload("AAPL")
    clock["t"] += 3600
    fmp.get_fundamentals("AAPL")
    assert counted_quote == ["AAPL", "AAPL"]
    assert stamped[-1][0][md._QUOTE_PRICE_STAMP] == 102.0
