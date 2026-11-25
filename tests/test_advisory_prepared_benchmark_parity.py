"""AdvisoryOverlayStep reuses the once-per-cycle ``PreparedBenchmark`` for each
symbol's relative strength (batch1 review fix). The result must be bit-identical
to measuring against the raw SPY series, including a messy one (NaNs, tz-aware
index, duplicate dates)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from engine.advisory import prepared_benchmark_for_rs, technical_metrics_vs_benchmark
from processing_engine import PreparedBenchmark, ProcessingEngine


def _ohlcv(n, seed, drift, end="2026-11-13"):
    rng = np.random.RandomState(seed)
    dates = pd.date_range(end=pd.Timestamp(end), periods=n, freq="B")
    close = np.maximum(100.0 + np.cumsum(rng.normal(drift, 1.0, n)), 5.0)
    return pd.DataFrame({
        "Open": close, "High": close + 1.0, "Low": close - 1.0, "Close": close,
        "Volume": rng.randint(100_000, 1_000_000, n).astype(float),
    }, index=dates)


def _messy_spy():
    spy = _ohlcv(400, 99, 0.1)["Close"]
    spy.iloc[[5, 50]] = np.nan
    dup = pd.concat([spy, spy.iloc[-3:] * 1.01])  # duplicate trailing dates
    return dup.tz_localize("UTC")


@pytest.mark.parametrize("n_stock", [300, 63])
@pytest.mark.parametrize("messy", [False, True])
def test_prepared_equals_raw_series_bit_identical(n_stock, messy):
    spy_close = _messy_spy() if messy else _ohlcv(400, 99, 0.1)["Close"]
    stock = _ohlcv(n_stock, 10, 0.4)
    pe = ProcessingEngine()
    raw = technical_metrics_vs_benchmark(pe, "UPT", stock, spy_close)
    prepared = technical_metrics_vs_benchmark(pe, "UPT", stock, PreparedBenchmark(spy_close))
    assert math.isfinite(raw["RS vs SPY"])
    assert prepared["RS vs SPY"] == raw["RS vs SPY"]  # bit-identical


def test_prepared_benchmark_for_rs_prefers_prepared_and_falls_back():
    spy_close = _ohlcv(400, 99, 0.1)["Close"]
    prep = PreparedBenchmark(spy_close)
    assert prepared_benchmark_for_rs({"benchmark_prepared": prep, "benchmark_close": spy_close}) is prep
    assert prepared_benchmark_for_rs({"benchmark_close": spy_close}) is spy_close
    assert prepared_benchmark_for_rs({}) is None
    assert prepared_benchmark_for_rs(None) is None


def test_build_context_extras_stores_prepared_next_to_benchmark_close():
    import inspect
    import pipeline.advisory_inputs as ai
    src = inspect.getsource(ai)
    assert 'extras["benchmark_prepared"]' in src
