"""Regression tests for the 2026-11-22 codebase-wide review fixes.

Paper-order fixes (Quick Trade limit pricing, fill idempotency, OrderManager
reject handling) are pinned in tests/test_paper_equity_order.py and
tests/test_order_manager_idempotency.py; this file covers the rest:
Retry-After cap, re-entrant FRED socket bound, GARCH NaN clamp, per-cycle
sizing cache + bootstrap memo, and the reused Yahoo fundamentals fallback.
"""
from __future__ import annotations

import socket
import threading
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
import pytest


# ---------------------------------------------------------------------------
# Retry-After cap (FMP + GDELT)
# ---------------------------------------------------------------------------

def _resp(header):
    return SimpleNamespace(headers={"Retry-After": header} if header is not None else {})


@pytest.mark.parametrize("fn_path", [
    "data.fmp_client._fmp_retry_after_seconds",
    "data.sentiment_sources._gdelt_retry_after_seconds",
])
def test_retry_after_is_capped_and_non_finite_falls_back(fn_path):
    import importlib

    mod_name, fn_name = fn_path.rsplit(".", 1)
    mod = importlib.import_module(mod_name)
    fn = getattr(mod, fn_name)
    cap = mod._RETRY_AFTER_CAP_SECONDS
    assert fn(_resp("3600"), 2.0) == cap
    assert fn(_resp("5"), 2.0) == 5.0
    assert fn(_resp("-4"), 2.0) == 0.0
    assert fn(_resp("inf"), 2.0) == 2.0
    assert fn(_resp("nan"), 2.0) == 2.0
    assert fn(_resp(None), 2.0) == 2.0
    assert fn(_resp("Wed, 21 Oct 2015 07:28:00 GMT"), 2.0) == 2.0


# ---------------------------------------------------------------------------
# _bounded_fred_timeout: overlapping blocks never strand the default
# ---------------------------------------------------------------------------

def test_overlapping_fred_bounds_restore_the_original_default():
    from data_engine import _bounded_fred_timeout

    original = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(None)
        a_in, b_in, a_out = threading.Event(), threading.Event(), threading.Event()
        seen = {}

        def thread_a():
            with _bounded_fred_timeout(10.0):
                a_in.set()
                b_in.wait(5)
            a_out.set()

        def thread_b():
            a_in.wait(5)
            with _bounded_fred_timeout(10.0):
                b_in.set()
                a_out.wait(5)
                # A exited first: B's call must still be bounded.
                seen["during_b"] = socket.getdefaulttimeout()

        ta, tb = threading.Thread(target=thread_a), threading.Thread(target=thread_b)
        ta.start(); tb.start(); ta.join(10); tb.join(10)
        assert seen["during_b"] == 10.0
        # And the process default is the original, not a stuck 10 s.
        assert socket.getdefaulttimeout() is None
    finally:
        socket.setdefaulttimeout(original)


# ---------------------------------------------------------------------------
# GARCH: a NaN variance path is never reported as a measured 300 % vol
# ---------------------------------------------------------------------------

def _bars(n=120, seed=0):
    rng = np.random.default_rng(seed)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.01, n))
    idx = pd.date_range("2024-01-01", periods=n, freq="B")
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99,
                         "Close": close, "Volume": 1_000_000}, index=idx)


def test_nan_garch_variance_falls_back_to_historical_vol():
    import volatility.garch as garch

    if not garch.ARCH_AVAILABLE:
        pytest.skip("arch not installed")

    class _Res:
        def forecast(self, horizon):
            return SimpleNamespace(variance=pd.DataFrame([[np.nan] * horizon]))

    class _Model:
        def fit(self, **kw):
            return _Res()

    engine_cls = next(
        getattr(garch, n) for n in dir(garch)
        if isinstance(getattr(garch, n), type)
        and hasattr(getattr(garch, n), "estimate_gjr_garch_volatility_term_structure")
    )
    engine = engine_cls()
    df = _bars()
    with mock.patch.object(garch, "arch_model", return_value=_Model()):
        ts = engine.estimate_gjr_garch_volatility_term_structure(df.copy(), horizons=(1, 10))
    assert ts is not None
    returns = engine.sanitize_ohlcv(df)["Close"].pct_change().dropna()
    expected = float(returns.tail(20).std() * np.sqrt(252))
    for h in (1, 10):
        assert ts[h] != 3.0
        assert ts[h] == pytest.approx(max(0.02, min(3.0, expected)))


# ---------------------------------------------------------------------------
# Sizing: one closed-trades read per cycle; bootstrap memoized
# ---------------------------------------------------------------------------

class _CountingStore:
    def __init__(self, df):
        self.df = df
        self.reads = 0

    def closed_trades_df(self):
        self.reads += 1
        return self.df.copy()


def test_cycle_cache_reads_once_inside_and_every_time_outside():
    from sizing.kelly import cached_closed_trades, sizing_cycle_cache

    store = _CountingStore(pd.DataFrame({"x": [1, 2]}))
    cached_closed_trades(store); cached_closed_trades(store)
    assert store.reads == 2  # no cycle open: byte-identical to before
    with sizing_cycle_cache():
        first = cached_closed_trades(store)
        first.loc[0, "x"] = 99  # callers get a copy
        second = cached_closed_trades(store)
    assert store.reads == 3
    assert second.loc[0, "x"] == 1
    cached_closed_trades(store)
    assert store.reads == 4  # cache dropped when the cycle closed


def test_cycle_cache_does_not_cache_a_failed_read():
    from sizing.kelly import cached_closed_trades, sizing_cycle_cache

    class _Flaky(_CountingStore):
        def closed_trades_df(self):
            self.reads += 1
            if self.reads == 1:
                raise RuntimeError("db down")
            return self.df.copy()

    store = _Flaky(pd.DataFrame({"x": [1]}))
    with sizing_cycle_cache():
        with pytest.raises(RuntimeError):
            cached_closed_trades(store)
        assert len(cached_closed_trades(store)) == 1
        cached_closed_trades(store)
    assert store.reads == 2


def test_bootstrap_memo_returns_identical_results():
    from sizing import kelly

    rets = np.array([0.05, -0.02, 0.03, -0.01, 0.04, -0.03] * 6, dtype=float)
    kelly._BOOTSTRAP_MEMO.clear()
    first = kelly.bootstrap_kelly_confidence(rets, n_bootstraps=200)
    with mock.patch.object(kelly, "fractional_kelly", side_effect=AssertionError("recomputed")):
        second = kelly.bootstrap_kelly_confidence(rets.copy(), n_bootstraps=200)
    assert first == second
    kelly._BOOTSTRAP_MEMO.clear()
    assert kelly.bootstrap_kelly_confidence(rets, n_bootstraps=200) == first


def test_strategy_engine_reads_trades_once_per_cycle():
    from sizing.kelly import sizing_cycle_cache
    from strategy_engine import StrategyEngine

    store = _CountingStore(pd.DataFrame(columns=["entry_price", "exit_price", "side", "strategy"]))
    se = StrategyEngine(transactions_store=store)
    with sizing_cycle_cache():
        for _ in range(5):
            se._calculate_kelly_sizing(realized_vol=0.2)
    assert store.reads == 1


def test_lazy_store_built_once_under_concurrency(monkeypatch):
    import sizing.cap_audit_store as cas
    from strategy_engine import StrategyEngine

    built = []
    gate = threading.Barrier(8)

    class _Slow:
        def __init__(self):
            built.append(self)

    monkeypatch.setattr(cas, "CapAuditStore", _Slow)
    se = StrategyEngine(transactions_store=_CountingStore(pd.DataFrame()))
    results = []

    def _get():
        gate.wait(5)
        results.append(se.cap_audit_store)

    threads = [threading.Thread(target=_get) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(built) == 1
    assert all(r is built[0] for r in results)


# ---------------------------------------------------------------------------
# market_data: fallback providers reused; expiry never KeyErrors
# ---------------------------------------------------------------------------

def test_fundamentals_fallback_chain_is_built_once():
    import data.market_data as md

    provider = md.CompositeProvider.__new__(md.CompositeProvider)
    with mock.patch.object(md, "YahooFundamentalsProvider") as yahoo, \
            mock.patch.object(md, "YFinanceProvider") as yf_cls:
        a = provider._fundamentals_fallback_chain()
        b = provider._fundamentals_fallback_chain()
    assert yahoo.call_count == 1 and yf_cls.call_count == 1
    assert [id(x) for x in a] == [id(x) for x in b]


def test_expired_cache_entry_removed_twice_does_not_raise():
    import data.market_data as md

    cache = md._QuoteCache(ttl_seconds=0)
    q = SimpleNamespace(symbol="AAPL")
    cache.put(q)
    cache._store["AAPL"] = (q, -1e9)
    entry = cache._store["AAPL"]
    assert cache.get("AAPL") is None
    cache._store["AAPL"] = entry  # a second thread saw the same expired entry
    cache._store.pop("AAPL")
    assert cache.get("AAPL") is None  # absent: no KeyError path


# ---------------------------------------------------------------------------
# PIT feature store: one index name; training has its own folder
# ---------------------------------------------------------------------------

def test_pit_read_range_handles_mixed_index_names(tmp_path):
    from ml.data.store import PITFeatureStore

    store = PITFeatureStore(cache_dir=tmp_path)
    a = pd.DataFrame({"f": [1.0]}, index=pd.Index(["AAA"], name="ticker"))
    b = pd.DataFrame({"f": [2.0]}, index=pd.Index(["BBB"], name="Symbol"))
    a.to_parquet(tmp_path / "features_20261101.parquet")
    b.to_parquet(tmp_path / "features_20261102.parquet")  # legacy daemon file
    store.write(pd.Timestamp("2026-11-03"), pd.DataFrame({"f": [3.0]}, index=pd.Index(["CCC"], name="Symbol")))
    panel = store.read_range("2026-11-01", "2026-11-03")
    assert list(panel.index.names) == ["date", "ticker"]
    assert sorted(panel.index.get_level_values("ticker")) == ["AAA", "BBB", "CCC"]
    assert pd.read_parquet(tmp_path / "features_20261103.parquet").index.name == "ticker"


def test_training_store_never_shares_the_live_cache():
    from ml.data.store import PITFeatureStore, training_cache_dir
    import ml.data.store as store_mod

    assert training_cache_dir() != store_mod._CACHE_DIR
    assert PITFeatureStore.for_training()._dir == training_cache_dir()
