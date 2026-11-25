"""SPY benchmark prepared once per ``calculate_technical_metrics`` call, and the
processing phase-timing log (efficiency review 2026-11, E3/E4:
``.claude/efficiency_review_2026_11_findings.md``).

The prepared forms must return exactly what the per-call forms return; these
tests compare them value for value (NaN == NaN) across the awkward inputs:
unsorted, tz-aware, duplicated dates, NaN closes, empty, undated, disjoint.
"""
from __future__ import annotations

import logging
import math

import numpy as np
import pandas as pd
import pytest

from processing_engine import (
    PreparedBenchmark,
    ProcessingEngine,
    benchmark_return_over_window,
)
from research_engine import AdvancedResearchEngine, rs_series_by_date


def _same(a: float, b: float) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    return a == b and type(a) is type(b)


def _closes(n: int, *, start: str = "2025-01-02", tz=None, seed: int = 0) -> pd.Series:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(start, periods=n, tz=tz)
    return pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.01, n))), index=idx)


def _benchmark_variants():
    base = _closes(300, seed=1)
    unsorted = base.sample(frac=1.0, random_state=3)
    with_nan = base.copy()
    with_nan.iloc[[5, 150, -1]] = np.nan
    dup = pd.concat([base, base.iloc[[10, -2]] * 1.01])
    intraday = base.copy()
    intraday.index = intraday.index + pd.Timedelta(hours=15, minutes=59)
    return {
        "plain": base,
        "unsorted": unsorted,
        "nan": with_nan,
        "dup_dates": dup,
        "tz_aware": _closes(300, tz="America/New_York", seed=1),
        "time_of_day": intraday,
        "empty": base.iloc[:0],
        "all_nan": base * np.nan,
        "undated": pd.Series(base.to_numpy()),
        "none": None,
    }


def _stock_indexes():
    return {
        "inside": _closes(120, start="2025-03-03", seed=2).index,
        "starts_before": _closes(80, start="2024-10-01", seed=2).index,
        "after": _closes(30, start="2026-06-01", seed=2).index,
        "tz": _closes(60, start="2025-05-01", tz="UTC", seed=2).index,
        "empty": pd.DatetimeIndex([]),
        "undated": pd.RangeIndex(50),
    }


@pytest.mark.parametrize("bname", list(_benchmark_variants()))
def test_prepared_benchmark_matches_the_per_call_path(bname):
    bench = _benchmark_variants()[bname]
    prepared = PreparedBenchmark(bench)
    for sname, sidx in _stock_indexes().items():
        raw = benchmark_return_over_window(sidx, bench)
        fast = benchmark_return_over_window(sidx, prepared)
        assert _same(raw, fast), (bname, sname, raw, fast)


def test_prepared_benchmark_series_is_shared_not_mutated():
    bench = _benchmark_variants()["unsorted"]
    before = bench.copy()
    prepared = PreparedBenchmark(bench)
    snapshot = prepared.series.copy()
    for sidx in _stock_indexes().values():
        benchmark_return_over_window(sidx, prepared)
    pd.testing.assert_series_equal(bench, before)
    pd.testing.assert_series_equal(prepared.series, snapshot)


@pytest.mark.parametrize("bname", ["plain", "unsorted", "nan", "dup_dates", "tz_aware", "time_of_day"])
def test_rs_slope_with_prebuilt_spy_matches(bname):
    spy = _benchmark_variants()[bname]
    eng = AdvancedResearchEngine()
    prebuilt = rs_series_by_date(pd.Series(spy, dtype=float))
    for seed, n, start in ((4, 200, "2025-03-03"), (5, 40, "2025-12-01"), (6, 31, "2026-06-01")):
        asset = _closes(n, start=start, seed=seed)
        raw = eng.calculate_relative_strength_momentum_slope(asset, spy)
        fast = eng.calculate_relative_strength_momentum_slope(asset, spy, spy_by_date=prebuilt)
        assert _same(raw, fast), (bname, n, raw, fast)


def _frame(n: int, *, seed: int, start: str = "2025-01-02") -> pd.DataFrame:
    c = _closes(n, start=start, seed=seed)
    rng = np.random.default_rng(seed + 100)
    return pd.DataFrame(
        {"Open": c, "High": c * 1.01, "Low": c * 0.99, "Close": c,
         "Volume": rng.integers(100_000, 1_000_000, n).astype(float)},
        index=c.index,
    )


def test_cycle_results_equal_the_per_ticker_raw_path():
    """Every ticker's RS vs SPY / RS-MACD equals what the un-prepared helpers
    give for that ticker's own (sorted) frame and the raw SPY series."""
    spy = _frame(400, seed=1).sample(frac=1.0, random_state=0)  # unsorted on purpose
    raw = {"SPY": spy, **{f"S{i}": _frame(260 + 13 * i, seed=10 + i) for i in range(6)},
           "LATE": _frame(90, seed=99, start="2026-03-02")}
    res = ProcessingEngine().calculate_technical_metrics({k: v.copy() for k, v in raw.items()})
    assert set(res) == set(raw)
    eng = AdvancedResearchEngine()
    spy_close_sorted = spy.sort_index()["Close"]
    for t, df in raw.items():
        d = df.sort_index()
        stock_ret = (d["Close"].iloc[-1] - d["Close"].iloc[0]) / d["Close"].iloc[0]
        want_rs = float(stock_ret - benchmark_return_over_window(d.index, spy_close_sorted))
        want_slope = eng.calculate_relative_strength_momentum_slope(d["Close"], spy["Close"])
        assert _same(res[t]["RS vs SPY"], want_rs), t
        assert _same(res[t]["RS-MACD"], want_slope), t
        assert math.isfinite(res[t]["RS vs SPY"])


def test_fundamentals_breakdown_logged_at_info_for_a_batch_and_debug_for_one(caplog):
    """One breakdown line per call; the technical phase is timed by
    ProcessingStep's step timer only (no second, competing line here)."""
    pe = ProcessingEngine()
    with caplog.at_level(logging.DEBUG, logger="processing_engine"):
        pe.calculate_technical_metrics({"SPY": _frame(300, seed=1), "A": _frame(300, seed=2)})
        pe.calculate_fundamental_metrics({"A": None, "B": None})
        pe.calculate_fundamental_metrics({"A": None})
    msgs = [r for r in caplog.records if r.name == "processing_engine"]
    lines = [r for r in msgs if "Processing fundamentals breakdown" in r.getMessage()]
    assert [r.levelno for r in lines] == [logging.INFO, logging.DEBUG]
    assert "(2 DTOs, 0 produced)" in lines[0].getMessage()
    assert "historical_store_refresh=0.00s over 0 calls" in lines[0].getMessage()
    assert not [r for r in msgs if "technical" in r.getMessage().lower()]
