"""Fundamentals refresh bottlenecks (2026-11-24).

AsyncDataFetchStep went from ~15 s to ~112 s whenever the fundamentals cache
expired, because (1) every symbol shared one expiry, (2) each refresh made
seven FMP calls, three of them for slow-moving endpoints, and (3) beta pulled
two years of EOD bars per symbol over the network. These tests pin the fixes
in ``data/market_data.py``:

* beta reads the closes already stored in ``price_bars`` first and equals the
  network beta on the same data; a short stored history falls back to the
  network; nothing available -> NaN (never 0.0 / 1.0);
* stored bars are used only when they reach back to the network window's
  start, end recently and have no hole; a NULL close is dropped, never padded
  into a fabricated 0.0 return;
* per-symbol TTL jitter is deterministic and within (0.5, 1.0] x TTL, applied
  to the memory and disk caches;
* profile / shares-float / dividends are cached for
  ``FUNDAMENTALS_STATIC_TTL_SECONDS`` while quote and TTM are refetched.
"""
from __future__ import annotations

import time
import math
import zlib
from datetime import date

import numpy as np
import pandas as pd
import pytest

import data.historical_store as hs
import data.market_data as md
from data.fmp_client import FMPUnavailable
from settings import settings

# A current quote time: an FMP quote from before the last session reads as frozen.
_NOW_TS = int(time.time())


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _business_days(n: int) -> pd.DatetimeIndex:
    end = pd.Timestamp(date.today()) - pd.Timedelta(days=1)
    return pd.bdate_range(end=end, periods=n)


def _closes(n: int, seed: int, base: float = 100.0) -> pd.Series:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0005, 0.01, size=n)
    return pd.Series(base * np.cumprod(1 + rets), index=_business_days(n))


def _eod_payload(closes: pd.Series):
    """FMP dividend-adjusted EOD payload (descending, as FMP answers)."""
    return [
        {"date": d.strftime("%Y-%m-%d"), "adjOpen": c, "adjHigh": c,
         "adjLow": c, "adjClose": float(c), "volume": 1000}
        for d, c in sorted(closes.items(), reverse=True)
    ]


class _FakeStore:
    """Stands in for HistoricalStore.read_stored_bars (no DB, no network)."""

    def __init__(self, frames):
        self.frames = frames
        self.calls = []

    def read_stored_bars(self, symbol, lookback_days=3650):
        self.calls.append((symbol, lookback_days))
        closes = self.frames.get(symbol)
        if closes is None:
            return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])
        # The real store's own window (_read_from_db), not a re-implementation:
        # a private copy on the host clock drifted from the ET-dated network
        # window by a day on a UTC host between 00:00 and 05:00 UTC.
        cutoff = pd.Timestamp(hs._bars_lookback_cutoff(lookback_days))
        closes = closes[closes.index >= cutoff]
        return pd.DataFrame(
            {"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": 1000.0}
        )


@pytest.fixture
def provider():
    return md.FMPProvider(api_key="test-key")


@pytest.fixture
def eod_calls(monkeypatch):
    """Patch fmp_client.historical_eod from a dict of closes; count calls."""
    from data import fmp_client

    state = {"frames": {}, "calls": []}

    def _historical_eod(symbol, **kwargs):
        state["calls"].append(symbol)
        closes = state["frames"].get(symbol)
        if closes is None:
            raise FMPUnavailable("no data")
        start = pd.Timestamp(kwargs["from_date"])
        return _eod_payload(closes[closes.index >= start])

    monkeypatch.setattr(fmp_client, "historical_eod", _historical_eod)
    return state


def _use_store(monkeypatch, provider, frames):
    store = _FakeStore(frames)
    monkeypatch.setattr(provider, "_bars_store", lambda: store)
    return store


# ---------------------------------------------------------------------------
# 1. beta from stored bars
# ---------------------------------------------------------------------------

class TestStoredBarBeta:
    def test_stored_bar_beta_equals_network_beta_on_same_data(self, provider, eod_calls, monkeypatch):
        frames = {"AAPL": _closes(600, 1), "SPY": _closes(600, 2, base=400.0)}
        eod_calls["frames"] = frames

        # Network path: an empty store forces both legs over FMP.
        _use_store(monkeypatch, provider, {})
        network_beta = provider._compute_beta("AAPL")
        assert eod_calls["calls"] == ["AAPL", "SPY"]
        assert math.isfinite(network_beta)

        # Stored path on the same closes: no network call at all. (The beta
        # day cache would otherwise serve the first value without a read.)
        md.reset_beta_day_cache()
        fresh = md.FMPProvider(api_key="test-key")
        store = _use_store(monkeypatch, fresh, frames)
        eod_calls["calls"].clear()
        stored_beta = fresh._compute_beta("AAPL")
        assert eod_calls["calls"] == []
        assert stored_beta == pytest.approx(network_beta, abs=1e-12)
        # Same calendar window as the network request.
        assert {lb for _, lb in store.calls} == {fresh._beta_lookback_calendar_days()}

    def test_short_stored_history_falls_back_to_network(self, provider, eod_calls, monkeypatch):
        full = {"AAPL": _closes(600, 3), "SPY": _closes(600, 4, base=400.0)}
        eod_calls["frames"] = full
        # 40 stored AAPL bars (< 60 returns) -> network; SPY fully stored.
        _use_store(monkeypatch, provider, {"AAPL": full["AAPL"].tail(40), "SPY": full["SPY"]})
        beta = provider._compute_beta("AAPL")
        assert eod_calls["calls"] == ["AAPL"]

        reference = md.FMPProvider(api_key="test-key")
        _use_store(monkeypatch, reference, full)
        assert beta == pytest.approx(reference._compute_beta("AAPL"), abs=1e-12)

    def test_unavailable_everywhere_is_nan_never_zero(self, provider, eod_calls, monkeypatch):
        _use_store(monkeypatch, provider, {})
        eod_calls["frames"] = {}
        beta = provider._compute_beta("AAPL")
        assert isinstance(beta, float) and math.isnan(beta)

    def test_non_dividend_adjusted_store_is_not_used(self, provider, eod_calls, monkeypatch):
        frames = {"AAPL": _closes(600, 5), "SPY": _closes(600, 6, base=400.0)}
        eod_calls["frames"] = frames
        store = _use_store(monkeypatch, provider, frames)
        monkeypatch.setattr(settings, "FMP_BARS_ADJUSTMENT", "full")
        provider._compute_beta("AAPL")
        assert store.calls == []
        assert eod_calls["calls"] == ["AAPL", "SPY"]

    def test_store_built_once_per_db_url(self, provider, monkeypatch, tmp_path):
        from data import historical_store as hs

        url = f"sqlite:///{tmp_path / 'beta.db'}"
        monkeypatch.setattr(hs, "resolve_database_url", lambda: url)
        built = []
        real = hs.HistoricalStore

        def _counting(*a, **kw):
            built.append(kw)
            return real(*a, **kw)

        monkeypatch.setattr(hs, "HistoricalStore", _counting)
        first = provider._bars_store()
        second = provider._bars_store()
        assert first is second
        assert built == [{"db_path": url, "readonly": True}]

    def test_real_store_rows_feed_beta(self, provider, eod_calls, monkeypatch, tmp_path):
        """End to end through a real HistoricalStore file."""
        from data import historical_store as hs

        frames = {"AAPL": _closes(600, 7), "SPY": _closes(600, 8, base=400.0)}
        eod_calls["frames"] = frames
        url = f"sqlite:///{tmp_path / 'bars.db'}"
        monkeypatch.setattr(hs, "resolve_database_url", lambda: url)
        writer = hs.HistoricalStore(db_path=url)
        for sym, closes in frames.items():
            df = pd.DataFrame(
                {"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": 1000.0}
            )
            writer._write_bars(sym, df, "fmp", replace_all=True)

        network = md.FMPProvider(api_key="test-key")
        _use_store(monkeypatch, network, {})
        network_beta = network._compute_beta("AAPL")
        eod_calls["calls"].clear()

        stored_beta = provider._compute_beta("AAPL")
        assert eod_calls["calls"] == []
        assert stored_beta == pytest.approx(network_beta, abs=1e-9)


    # -- window / recency / gap / NULL-close guards (review findings 1-2) --

    def test_store_shorter_than_the_window_is_used_with_a_year_stored(
        self, provider, eod_calls, monkeypatch
    ):
        """FMP PR 4: 400 stored bars (the live BARS_BACKFILL_DAYS, ~560
        calendar days) no longer reach the ~806-day window start, but hold
        >= 252 returns: beta is computed from them with NO network call, over
        the stored span (the network leg on the same 400 bars gives the same
        value)."""
        full = {"AAPL": _closes(600, 11), "SPY": _closes(600, 12, base=400.0)}
        short = {k: v.tail(400) for k, v in full.items()}
        eod_calls["frames"] = full
        _use_store(monkeypatch, provider, short)
        beta = provider._compute_beta("AAPL")
        assert eod_calls["calls"] == []
        assert math.isfinite(beta)

        md.reset_beta_day_cache()
        eod_calls["frames"] = short
        reference = md.FMPProvider(api_key="test-key")
        _use_store(monkeypatch, reference, {})
        assert beta == pytest.approx(reference._compute_beta("AAPL"), abs=1e-12)

    def test_less_than_a_year_stored_falls_back_to_the_network(self, provider, eod_calls, monkeypatch):
        """200 stored bars (< 252 returns): the network leg, as before."""
        full = {"AAPL": _closes(600, 21), "SPY": _closes(600, 22, base=400.0)}
        eod_calls["frames"] = full
        _use_store(monkeypatch, provider, {"AAPL": full["AAPL"].tail(200), "SPY": full["SPY"]})
        provider._compute_beta("AAPL")
        assert eod_calls["calls"] == ["AAPL"]

    def test_stored_beta_is_lookahead_free(self, provider, eod_calls, monkeypatch):
        """Perturbation: a row dated in the FUTURE (after today ET) in the
        store, mutated wildly, leaves today's stored returns and beta
        bit-identical (only closes dated on or before today are read)."""
        closes = _closes(400, 31)
        spy = _closes(400, 32, base=400.0)
        eod_calls["frames"] = {}
        _use_store(monkeypatch, provider, {"AAPL": closes, "SPY": spy})
        base_rets = provider._stored_daily_returns("AAPL")
        base_beta = provider._compute_beta("AAPL")
        assert base_rets is not None and math.isfinite(base_beta)

        md.reset_beta_day_cache()
        future = pd.Timestamp(md._et_today()) + pd.Timedelta(days=3)
        perturbed = pd.concat([closes, pd.Series([closes.iloc[-1] * 50.0], index=[future])])
        spy_perturbed = pd.concat([spy, pd.Series([spy.iloc[-1] * 0.01], index=[future])])

        class _FutureStore(_FakeStore):
            def read_stored_bars(self, symbol, lookback_days=3650):
                s = self.frames[symbol]
                return pd.DataFrame({"Open": s, "High": s, "Low": s, "Close": s, "Volume": 1.0})

        fresh = md.FMPProvider(api_key="test-key")
        monkeypatch.setattr(fresh, "_bars_store",
                            lambda: _FutureStore({"AAPL": perturbed, "SPY": spy_perturbed}))
        pd.testing.assert_series_equal(fresh._stored_daily_returns("AAPL"), base_rets, check_freq=False)
        assert fresh._compute_beta("AAPL") == base_beta
        assert eod_calls["calls"] == []

    def test_stale_last_stored_bar_falls_back(self, provider, eod_calls, monkeypatch):
        full = {"AAPL": _closes(600, 13), "SPY": _closes(600, 14, base=400.0)}
        eod_calls["frames"] = full
        # Last 10 sessions missing from the store (~2 weeks behind).
        _use_store(monkeypatch, provider, {"AAPL": full["AAPL"].iloc[:-10], "SPY": full["SPY"]})
        provider._compute_beta("AAPL")
        assert eod_calls["calls"] == ["AAPL"]

    def test_internal_gap_falls_back(self, provider, eod_calls, monkeypatch):
        full = {"AAPL": _closes(600, 15), "SPY": _closes(600, 16, base=400.0)}
        eod_calls["frames"] = full
        holed = full["AAPL"].drop(full["AAPL"].index[300:306])  # ~8 calendar days missing
        _use_store(monkeypatch, provider, {"AAPL": holed, "SPY": full["SPY"]})
        assert provider._stored_daily_returns("AAPL") is None
        provider._compute_beta("AAPL")
        assert eod_calls["calls"] == ["AAPL"]

    def test_null_close_is_dropped_never_a_zero_return(self, provider, eod_calls, monkeypatch):
        closes = _closes(600, 17)
        nulled_at = closes.index[300]
        with_null = closes.copy()
        with_null.loc[nulled_at] = np.nan
        _use_store(monkeypatch, provider, {"AAPL": with_null})
        rets = provider._stored_daily_returns("AAPL")
        assert rets is not None
        assert nulled_at not in rets.index
        assert not (rets == 0.0).any()
        nxt = closes.index[301]
        prev = closes.index[299]
        assert rets.loc[nxt] == pytest.approx(closes.loc[nxt] / closes.loc[prev] - 1.0, abs=1e-15)
        assert eod_calls["calls"] == []


# ---------------------------------------------------------------------------
# 2. staggered expiry
# ---------------------------------------------------------------------------

class TestTtlJitter:
    def test_factor_is_deterministic_and_uses_a_stable_hash(self):
        for sym in ("AAPL", "MSFT", "BRK.B", "spy"):
            expected = 1.0 - 0.5 * ((zlib.crc32(sym.upper().encode()) & 0xFFFFFFFF) / 2 ** 32)
            assert md._symbol_ttl_factor(sym) == expected
            assert md._symbol_ttl_factor(sym) == md._symbol_ttl_factor(sym.lower())

    def test_factor_within_bounds_and_spread(self):
        syms = [f"SYM{i}" for i in range(500)]
        factors = [md._symbol_ttl_factor(s) for s in syms]
        assert all(0.5 < f <= 1.0 for f in factors)
        ttl = 18_000
        assert all(0.5 * ttl < md._jittered_ttl(s, ttl) <= ttl for s in syms)
        # Actually spread out, not one shared expiry: at the live 18000 s TTL
        # the expiries span more than two hourly cycles.
        assert max(factors) - min(factors) > 0.4
        spread_s = (max(factors) - min(factors)) * ttl
        assert spread_s > 2 * 3600

    def test_memory_cache_uses_jittered_ttl(self, monkeypatch):
        cache = md._FundamentalsCache(ttl_seconds=1000, neg_ttl_seconds=10, jitter=True)
        sym = "AAPL"
        ttl = md._jittered_ttl(sym, 1000)
        cache.put(sym, {"x": 1.0}, age_seconds=ttl - 5)
        assert cache.get(sym) == {"x": 1.0}
        cache.put(sym, {"x": 1.0}, age_seconds=ttl + 5)
        assert cache.get(sym) is None

    def test_disk_cache_uses_jittered_ttl(self, monkeypatch):
        import json

        monkeypatch.setattr(settings, "FUNDAMENTALS_CACHE_TTL_SECONDS", 1000)
        sym = "MSFT"
        ttl = md._jittered_ttl(sym, 1000)

        class _Backend:
            calls = 0

            def get_fundamentals(self, symbol):
                _Backend.calls += 1
                return {"currentPrice": 1.0}

        class _Composite(md.CompositeProvider):
            @property
            def _effective_fundamentals_provider(self):
                return self._backend

            @property
            def source_name(self):
                return "test"

        def _fresh():
            cp = _Composite.__new__(_Composite)
            cp._backend = _Backend()
            return cp

        _fresh().get_fundamentals(sym)
        assert _Backend.calls == 1
        path = md._fund_disk_file(sym)

        def _age(seconds):
            doc = json.loads(path.read_text())
            doc["saved_at"] = md.time.time() - seconds
            path.write_text(json.dumps(doc))

        _age(ttl - 30)
        _fresh().get_fundamentals(sym)
        assert _Backend.calls == 1  # disk hit inside the jittered TTL
        _age(ttl + 30)
        _fresh().get_fundamentals(sym)
        assert _Backend.calls == 2  # expired by the jittered TTL (< base when factor < 1)


# ---------------------------------------------------------------------------
# 3. slow-moving endpoints cached separately
# ---------------------------------------------------------------------------

@pytest.fixture
def fmp_calls(monkeypatch):
    from data import fmp_client

    counts = {}
    payloads = {
        "quote": [{"price": 150.0, "marketCap": 2_000_000.0, "timestamp": _NOW_TS}],
        "profile": [{"companyName": "Apple", "sector": "Technology",
                     "marketCap": 1_500_000.0, "price": 140.0}],
        "key_metrics_ttm": [{}],
        "ratios_ttm": [{"priceToEarningsRatioTTM": 20.0, "netIncomePerShareTTM": 5.0}],
        "income_statement_ttm": [{}],
        "dividends": [],
        "shares_float": [{"outstandingShares": 100_000.0}],
    }

    def _make(name):
        def _fn(symbol):
            counts[name] = counts.get(name, 0) + 1
            return payloads[name]
        return _fn

    for name in payloads:
        monkeypatch.setattr(fmp_client, name, _make(name))
    return {"counts": counts, "payloads": payloads}


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1_000_000.0}
    monkeypatch.setattr(md, "_wall_clock", lambda: state["now"])
    # These tests step the clock past the quote cache TTL to mean "the next
    # fundamentals refresh asks FMP for a new quote". Pin the fundamentals quote
    # reuse window (FUNDAMENTALS_QUOTE_REUSE_SECONDS, 65 min by default since
    # 2026-12-04) to that TTL so it still does; the window itself is tested in
    # tests/test_market_data_cycle_quote_reuse.py.
    monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 0.0)
    return state


@pytest.fixture
def no_beta(monkeypatch):
    monkeypatch.setattr(md.FMPProvider, "_compute_beta", lambda self, s: float("nan"))


class TestStaticEndpoints:
    # FMP PR 4: key-metrics-ttm and ratios-ttm moved to the static cache.
    STATIC = ("profile", "dividends", "key_metrics_ttm", "ratios_ttm")
    # income-statement-ttm is in fmp_client.NOT_IN_PLAN_PATHS: never requested.
    DYNAMIC = ("quote",)

    def test_static_not_refetched_within_ttl_quote_and_ttm_are(
        self, provider, fmp_calls, clock, no_beta, monkeypatch
    ):
        monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
        first = provider.get_fundamentals("AAPL")
        clock["now"] += 3600
        second = provider.get_fundamentals("AAPL")
        counts = fmp_calls["counts"]
        for name in self.STATIC:
            assert counts[name] == 1, name
        for name in self.DYNAMIC:
            assert counts[name] == 2, name
        assert counts.get("income_statement_ttm", 0) == 0
        assert second["shortName"] == first["shortName"] == "Apple"

    def test_static_refetched_after_its_jittered_ttl(
        self, provider, fmp_calls, clock, no_beta, monkeypatch
    ):
        monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
        monkeypatch.setattr(settings, "FMP_DIVIDENDS_STATIC_TTL_SECONDS", 604_800)
        provider.get_fundamentals("AAPL")
        clock["now"] += md._jittered_ttl("AAPL", 86_400) + 1
        provider.get_fundamentals("AAPL")
        assert fmp_calls["counts"]["profile"] == 2
        # FMP PR 3: dividends keep their own (weekly) TTL.
        assert fmp_calls["counts"]["dividends"] == 1
        clock["now"] += md._jittered_ttl("AAPL", 604_800)
        provider.get_fundamentals("AAPL")
        assert fmp_calls["counts"]["dividends"] == 2

    def test_static_served_from_disk_by_a_new_provider(
        self, provider, fmp_calls, clock, no_beta
    ):
        provider.get_fundamentals("AAPL")
        md.FMPProvider(api_key="test-key").get_fundamentals("AAPL")
        for name in self.STATIC:
            assert fmp_calls["counts"][name] == 1, name
        assert fmp_calls["counts"]["quote"] == 2

    def test_composite_refetches_quote_after_normal_ttl_but_not_static(
        self, fmp_calls, clock, no_beta, monkeypatch
    ):
        """Through CompositeProvider: once the (jittered) fundamentals TTL
        lapses the quote/TTM endpoints are refetched, static ones are not."""
        monkeypatch.setattr(settings, "FUNDAMENTALS_CACHE_TTL_SECONDS", 1000)
        monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
        fmp = md.FMPProvider(api_key="test-key")

        class _Composite(md.CompositeProvider):
            @property
            def _effective_fundamentals_provider(self):
                return fmp

            def _get_fundamentals_via_fmp_chain(self, sym):
                return fmp.get_fundamentals(sym)

        cp = _Composite.__new__(_Composite)
        cp.get_fundamentals("AAPL")
        cp.get_fundamentals("AAPL")  # memory hit
        assert fmp_calls["counts"]["quote"] == 1

        # Expire the composite entry past its jittered TTL (memory + disk).
        ttl = md._jittered_ttl("AAPL", 1000)
        payload = cp._fundamentals_cache.get("AAPL")
        cp._fundamentals_cache.put("AAPL", payload, age_seconds=ttl + 1)
        md._fund_disk_file("AAPL").unlink()
        clock["now"] += ttl + 1

        cp.get_fundamentals("AAPL")
        assert fmp_calls["counts"]["quote"] == 2
        assert fmp_calls["counts"]["ratios_ttm"] == 1  # FMP PR 4: static now
        for name in self.STATIC:
            assert fmp_calls["counts"][name] == 1, name

    def test_cached_profile_never_serves_a_stale_price(
        self, provider, fmp_calls, clock, no_beta, monkeypatch
    ):
        provider.get_fundamentals("AAPL")
        clock["now"] += 60  # past the shared /quote window (FMP PR 8)
        # Quote now unavailable: a cached profile's day-old price must not
        # become currentPrice.
        from data import fmp_client

        def _down(symbol):
            raise FMPUnavailable("down")

        monkeypatch.setattr(fmp_client, "quote", _down)
        out = provider.get_fundamentals("AAPL")
        # FMP PR 4: the TTM endpoints are now cached too, so with the quote
        # down there is no FRESH FMP data at all: {} and the fallback chain
        # is tried (audit w336), which also never serves the stale price.
        assert out == {}
        # The cached-profile refresh itself still drops the price and keeps
        # the cached real marketCap when no fresh quote is available.
        refreshed = md.FMPProvider._refresh_cached_profile(fmp_calls["payloads"]["profile"], None)
        assert "price" not in refreshed[0]
        assert refreshed[0]["marketCap"] == 1_500_000.0  # cached real value kept

    def test_cached_profile_takes_market_cap_from_fresh_quote(
        self, provider, fmp_calls, clock, no_beta
    ):
        fresh = provider.get_fundamentals("AAPL")
        assert fresh["marketCap"] == 1_500_000.0  # fresh profile: unchanged path
        cached = provider.get_fundamentals("AAPL")
        assert cached["marketCap"] == 2_000_000.0
        assert cached["currentPrice"] == 150.0

    def test_failed_static_fetch_is_not_cached(self, provider, fmp_calls, clock, no_beta, monkeypatch):
        from data import fmp_client

        def _down(symbol):
            fmp_calls["counts"]["profile"] = fmp_calls["counts"].get("profile", 0) + 1
            raise FMPUnavailable("down")

        monkeypatch.setattr(fmp_client, "profile", _down)
        out = provider.get_fundamentals("AAPL")
        assert out["shortName"] == ""
        provider.get_fundamentals("AAPL")
        assert fmp_calls["counts"]["profile"] == 2

    def test_empty_dividends_cached_empty_profile_not(
        self, provider, fmp_calls, clock, no_beta
    ):
        fmp_calls["payloads"]["profile"] = []
        provider.get_fundamentals("AAPL")
        provider.get_fundamentals("AAPL")
        assert fmp_calls["counts"]["profile"] == 2
        assert fmp_calls["counts"]["dividends"] == 1

    def test_clear_fundamentals_cache_drops_static_entries(self, fmp_calls, clock, no_beta):
        fmp = md.FMPProvider(api_key="test-key")
        fmp.get_fundamentals("AAPL")
        cp = md.CompositeProvider.__new__(md.CompositeProvider)
        cp._fundamentals_provider = fmp
        cp.clear_fundamentals_cache()
        fmp.get_fundamentals("AAPL")
        for name in self.STATIC:
            assert fmp_calls["counts"][name] == 2, name


class TestDividendsStaticTtl:
    """FMP PR 3: /dividends has its own static TTL
    (FMP_DIVIDENDS_STATIC_TTL_SECONDS, default 7 days); profile and
    shares-float keep FUNDAMENTALS_STATIC_TTL_SECONDS."""

    def test_default_is_seven_days(self):
        from settings import Settings

        assert Settings.model_fields["FMP_DIVIDENDS_STATIC_TTL_SECONDS"].default == 604_800

    def test_dividends_cached_past_the_general_ttl_until_their_own(
        self, provider, fmp_calls, clock, no_beta, monkeypatch
    ):
        monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
        monkeypatch.setattr(settings, "FMP_DIVIDENDS_STATIC_TTL_SECONDS", 604_800)
        from data import fmp_client

        provider._static_payload("AAPL", "dividends", fmp_client.dividends)
        clock["now"] += 3 * 86_400  # past the 1-day TTL, inside 0.5 x 7 days
        _, cached = provider._static_payload("AAPL", "dividends", fmp_client.dividends)
        assert cached is True
        assert fmp_calls["counts"]["dividends"] == 1
        clock["now"] += md._jittered_ttl("AAPL", 604_800)
        _, cached = provider._static_payload("AAPL", "dividends", fmp_client.dividends)
        assert cached is False
        assert fmp_calls["counts"]["dividends"] == 2

    def test_disk_entry_honours_the_dividends_ttl_in_a_new_provider(
        self, provider, fmp_calls, clock, no_beta, monkeypatch
    ):
        monkeypatch.setattr(settings, "FMP_DIVIDENDS_STATIC_TTL_SECONDS", 604_800)
        provider.get_fundamentals("AAPL")
        clock["now"] += 2 * 86_400
        md.FMPProvider(api_key="test-key").get_fundamentals("AAPL")  # restart: disk
        assert fmp_calls["counts"]["dividends"] == 1
        assert fmp_calls["counts"]["profile"] == 2  # its 1-day TTL lapsed

    def test_zero_dividends_ttl_disables_only_the_dividends_cache(
        self, provider, fmp_calls, clock, no_beta, monkeypatch
    ):
        monkeypatch.setattr(settings, "FMP_DIVIDENDS_STATIC_TTL_SECONDS", 0)
        provider.get_fundamentals("AAPL")
        provider.get_fundamentals("AAPL")
        assert fmp_calls["counts"]["dividends"] == 2
        assert fmp_calls["counts"]["profile"] == 1

    def test_zero_general_ttl_still_disables_dividends_too(
        self, provider, fmp_calls, clock, no_beta, monkeypatch
    ):
        monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 0)
        monkeypatch.setattr(settings, "FMP_DIVIDENDS_STATIC_TTL_SECONDS", 604_800)
        provider.get_fundamentals("AAPL")
        provider.get_fundamentals("AAPL")
        assert fmp_calls["counts"]["dividends"] == 2


class TestStaticTtlSetting:
    def test_negative_static_ttl_is_rejected(self):
        from pydantic import ValidationError

        from settings import Settings, settings

        # settings.model_copy(), not Settings.model_construct(): see
        # tests/test_no_bare_settings_model_construct_in_tests.py.
        with pytest.raises(ValidationError):
            Settings.__pydantic_validator__.validate_assignment(
                settings.model_copy(), "FUNDAMENTALS_STATIC_TTL_SECONDS", -5
            )

    def test_zero_static_ttl_disables_the_cache(self, provider, fmp_calls, clock, monkeypatch):
        monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 0)
        disk_reads = []
        disk_writes = []
        monkeypatch.setattr(md, "_fund_static_disk_get", lambda *a: disk_reads.append(a))
        monkeypatch.setattr(md, "_fund_static_disk_put", lambda *a: disk_writes.append(a))
        from data import fmp_client

        for _ in range(3):
            payload, cached = provider._static_payload("AAPL", "profile", fmp_client.profile)
            assert cached is False
            assert payload == fmp_calls["payloads"]["profile"]
        assert fmp_calls["counts"]["profile"] == 3
        assert disk_reads == [] and disk_writes == []
