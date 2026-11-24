"""tests/test_advisory_benchmark_and_core_input_parity.py

Review findings 3 / 12 / 13 (2026-11-19) on the live-queue advisory path:

* **3** -- ``security_inputs_from_technicals({})`` keeps MACD line/signal, ATR,
  the chandelier stops, SMA_200 and ROC_6M/5/20 NaN, as the pipeline's
  ``_build_scoring_inputs`` does, so the core-input coverage floor counts the
  MACD group as unmeasured on both paths (a 0.0 fill counted it measured on
  the live queue only).
* **12** -- relative strength is measured against the cycle's SPY closes
  without adding SPY to every symbol's ``calculate_technical_metrics`` call
  (numerically identical "RS vs SPY"); ``api/metrics_api`` fetches SPY once
  per signal-importance batch.
* **13** -- with the pipeline's ``shared_context``, ``build_context_extras``
  skips the inputs that only fed the skipped ``run_pre_compute`` but still
  exports the fundamentals DTOs.
"""
from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any, Dict

import numpy as np
import pandas as pd
import pytest

from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from settings import settings

from tests._offline_network_guard import block_external_network  # noqa: F401  (fixture)

# Hermetic: this module reaches SEC EDGAR / Yahoo only by accident (see
# tests/_offline_network_guard.py); fail those calls like a blocked network does.
pytestmark = pytest.mark.usefixtures("block_external_network")

_INFO = {
    "shortName": "Acme Corp", "sector": "Technology", "trailingPE": 20.0,
    "priceToBook": 3.0, "bookValue": 10.0, "trailingEps": 5.0,
    "dividendYield": 0.01, "payoutRatio": 0.2, "marketCap": 1_000_000_000.0,
}
_MACRO = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)

_NAN_WHEN_ABSENT = ("atr", "macd_line", "macd_signal", "chandelier_long",
                    "chandelier_short", "sma_200", "roc_6m", "roc_5", "roc_20")


def _ohlcv(n: int, seed: int, drift: float, end: str = "2026-11-13") -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    dates = pd.date_range(end=pd.Timestamp(end), periods=n, freq="B")
    close = np.maximum(100.0 + np.cumsum(rng.normal(drift, 1.0, n)), 5.0)
    return pd.DataFrame({
        "Open": close + rng.normal(0, 0.3, n), "High": close + rng.uniform(0, 1.0, n),
        "Low": close - rng.uniform(0, 1.0, n), "Close": close,
        "Volume": rng.randint(100_000, 1_000_000, n).astype(float),
    }, index=dates)


class _Market:
    def __init__(self, bars: Dict[str, pd.DataFrame]):
        self.bars = bars

    def get_latest_quote(self, symbol: str):
        return SimpleNamespace(price=float(self.bars[symbol]["Close"].iloc[-1]), is_stale=False)

    def get_intraday_bars(self, symbol: str, lookback_days: int = 252):
        return self.bars[symbol].copy()

    def get_fundamentals(self, symbol: str):
        return dict(_INFO, currentPrice=float(self.bars[symbol]["Close"].iloc[-1]))


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False, raising=False)


def _bar_and_fund(symbol: str, price: float = 100.0):
    bar = MarketBarDTO(date=pd.Timestamp("2026-11-13").to_pydatetime(), ticker=symbol,
                       open_price=price, high_price=price, low_price=price,
                       close_price=price, volume=1000)
    return bar, FundamentalDataDTO.from_raw_dict(symbol, dict(_INFO, currentPrice=price))


# ---------------------------------------------------------------------------
# Finding 3 -- empty technicals stay NaN; MACD counted unmeasured
# ---------------------------------------------------------------------------

def test_empty_technicals_keep_pipeline_nan_inputs():
    from engine.advisory import security_inputs_from_technicals

    inputs = security_inputs_from_technicals({}, n_bars=20)
    for key in _NAN_WHEN_ABSENT:
        assert math.isnan(inputs[key]), key
    # RSI_2 keeps its 50.0 fill (the pipeline's too).
    assert inputs["rsi_2"] == 50.0
    # A measured 0.0 is kept, never replaced.
    measured = security_inputs_from_technicals(
        {"MACD_Line": 0.0, "MACD_Signal": 0.0, "SMA_200": 0.0}, n_bars=300)
    assert measured["macd_line"] == 0.0 and measured["macd_signal"] == 0.0
    assert measured["sma_200"] == 0.0


def test_empty_technicals_count_macd_group_as_unmeasured():
    from engine.advisory import security_inputs_from_technicals
    from signals.aggregator import core_input_coverage
    from signals.registry import global_registry
    from strategy_engine import StrategyEngine

    if "macd_momentum" not in global_registry.get_all():
        pytest.skip("macd_momentum not registered")
    bar, fund = _bar_and_fund("SHORT")
    inputs = security_inputs_from_technicals({}, n_bars=20)
    row = StrategyEngine.build_signal_row(bar, fund, forecast_price=0.0,
                                          garch_vol=float("nan"), **inputs)
    frame = pd.DataFrame([row])
    missing = core_input_coverage(frame, global_registry, _MACRO)
    assert "macd_momentum" in missing.get(frame.index[0], []), missing

    # The old 0.0/0.0 fill is what made the advisory path count it measured.
    filled = row.copy()
    filled["macd_line"] = 0.0
    filled["macd_signal"] = 0.0
    filled_missing = core_input_coverage(pd.DataFrame([filled]), global_registry, _MACRO)
    assert "macd_momentum" not in filled_missing.get(frame.index[0], [])


def test_short_history_evaluate_scores_without_crash_and_passes_nan():
    from engine.advisory import evaluate
    from strategy_engine import StrategyEngine
    from transactions_store import TransactionsStore

    calls: Dict[str, Any] = {}

    class _Recorder:
        def __init__(self, eng):
            self._eng = eng

        def evaluate_security(self, *a, **kw):
            out = self._eng.evaluate_security(*a, **kw)
            calls["kwargs"], calls["output"] = kw, out
            return out

        def __getattr__(self, item):
            return getattr(self._eng, item)

    class _NoForecast:
        def generate_forecast(self, *a, **k):
            return {}

    store = TransactionsStore(db_url="sqlite:///:memory:")
    bars = {"MID": _ohlcv(20, 13, 0.1)}
    rec = evaluate(
        symbol="MID", position=None, market=_Market(bars), snapshot=None,
        macro_dto=_MACRO, transactions_store=store, context_extras={"bars": bars},
        strategy_engine=_Recorder(StrategyEngine(transactions_store=store)),
        forecasting_engine=_NoForecast(), precomputed_garch=0.2,
        precomputed_forecast=float(bars["MID"]["Close"].iloc[-1]) * 1.03,
        precomputed_forecast_is_fallback=False, persist_forecast=False,
    )
    assert rec is not None
    for key in ("macd_line", "macd_signal", "atr", "sma_200"):
        assert math.isnan(calls["kwargs"][key]), key
    # NaN MACD never scores a fabricated crossover.
    assert calls["output"]["Score_Components"].get("macd_momentum", 0.0) == 0.0


# ---------------------------------------------------------------------------
# Finding 12 -- RS vs SPY without SPY in every technicals call
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("n_stock", [300, 63])
def test_relative_strength_identical_to_passing_spy_bars(n_stock):
    from engine.advisory import (
        benchmark_close_series, security_inputs_from_technicals,
        technical_metrics_vs_benchmark,
    )
    from processing_engine import ProcessingEngine

    stock = _ohlcv(n_stock, 10, 0.4)
    spy = _ohlcv(400, 99, 0.1)
    pe = ProcessingEngine()
    reference = pe.calculate_technical_metrics({"UPT": stock.copy(), "SPY": spy.copy()})["UPT"]
    fast = technical_metrics_vs_benchmark(
        pe, "UPT", stock, benchmark_close_series(benchmark_bars=spy))
    assert math.isfinite(fast["RS vs SPY"])
    assert fast["RS vs SPY"] == reference["RS vs SPY"]  # bit-identical
    ref_inputs = security_inputs_from_technicals(reference, n_bars=len(stock))
    fast_inputs = security_inputs_from_technicals(fast, n_bars=len(stock))
    for key, ref_val in ref_inputs.items():
        val = fast_inputs[key]
        if isinstance(ref_val, float) and math.isnan(ref_val):
            assert isinstance(val, float) and math.isnan(val), key
        else:
            assert val == ref_val, key


def test_relative_strength_nan_without_benchmark_and_self_for_spy():
    from engine.advisory import technical_metrics_vs_benchmark
    from processing_engine import ProcessingEngine

    stock = _ohlcv(300, 10, 0.4)
    pe = ProcessingEngine()
    assert math.isnan(technical_metrics_vs_benchmark(pe, "UPT", stock, None)["RS vs SPY"])
    spy = _ohlcv(300, 99, 0.1)
    own = pe.calculate_technical_metrics({"SPY": spy.copy()})["SPY"]["RS vs SPY"]
    assert technical_metrics_vs_benchmark(pe, "SPY", spy, None)["RS vs SPY"] == own


def test_evaluate_never_passes_spy_to_the_technicals_call():
    from engine.advisory import evaluate
    from processing_engine import ProcessingEngine
    from strategy_engine import StrategyEngine
    from transactions_store import TransactionsStore

    seen = []

    class _PE(ProcessingEngine):
        def calculate_technical_metrics(self, raw, *a, **k):
            seen.append(sorted(raw))
            return super().calculate_technical_metrics(raw, *a, **k)

    class _NoForecast:
        def generate_forecast(self, *a, **k):
            return {}

    bars = {"UPT": _ohlcv(300, 10, 0.4), "SPY": _ohlcv(300, 99, 0.1)}
    store = TransactionsStore(db_url="sqlite:///:memory:")
    evaluate(
        symbol="UPT", position=None, market=_Market(bars), snapshot=None,
        macro_dto=_MACRO, transactions_store=store,
        context_extras={"bars": {"UPT": bars["UPT"]}, "benchmark_bars": bars["SPY"]},
        strategy_engine=StrategyEngine(transactions_store=store),
        forecasting_engine=_NoForecast(), processing_engine=_PE(),
        precomputed_garch=0.2, precomputed_forecast=float(bars["UPT"]["Close"].iloc[-1]),
        precomputed_forecast_is_fallback=False, persist_forecast=False,
    )
    assert seen and all(keys == ["UPT"] for keys in seen), seen


def test_build_context_extras_exports_sorted_benchmark_close():
    from pipeline.advisory_inputs import build_context_extras

    bars = {s: _ohlcv(300, i + 10, 0.1) for i, s in enumerate(("UPT", "DNT"))}
    spy = _ohlcv(300, 99, 0.1).iloc[::-1]  # unsorted on purpose
    extras = build_context_extras(["UPT", "DNT"], bars, _MACRO, _Market(bars),
                                  benchmark_bars=spy)
    assert extras["benchmark_close"].equals(spy.sort_index()["Close"])


def test_metrics_api_signal_importance_fetches_spy_once(monkeypatch):
    import api.metrics_api as metrics_api

    fetched = []
    bars = _ohlcv(300, 10, 0.4)

    def _fetch(sym, lb):
        fetched.append(sym)
        return bars

    class _Prov:
        def get_fundamentals(self, symbol):
            return dict(_INFO)

        def get_latest_quote(self, symbol):
            return SimpleNamespace(price=float(bars["Close"].iloc[-1]), is_stale=False)

    monkeypatch.setattr(metrics_api, "_fetch_bars", _fetch)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _Prov())
    metrics_api._signal_importance(["AAA", "BBB", "CCC"])
    assert fetched.count("SPY") == 1, fetched


# ---------------------------------------------------------------------------
# Finding 13 -- shared_context skips the pre_compute-only inputs
# ---------------------------------------------------------------------------

def test_shared_context_skips_pre_compute_only_inputs(monkeypatch):
    import pipeline.advisory_inputs as ai
    from processing_engine import ProcessingEngine
    from signals.base import SignalContext

    def _must_not_run(*_a, **_k):
        raise AssertionError("pre_compute-only input built although shared_context was given")

    monkeypatch.setattr(ai, "build_realized_vol_60d_map", _must_not_run)
    monkeypatch.setattr(ProcessingEngine, "calculate_fundamental_metrics", _must_not_run)
    monkeypatch.setattr(ai.global_registry, "run_pre_compute", _must_not_run)

    bars = {s: _ohlcv(300, i + 10, 0.1) for i, s in enumerate(("UPT", "DNT"))}
    bar, fund = _bar_and_fund("__UNIVERSE__")
    shared = SignalContext(bar=bar, fundamentals=fund, macro=_MACRO,
                           xsec_percentile_ranks={"UPT": 0.9},
                           multifactor_scores={"UPT": {"Multifactor_Composite": 0.4}})
    extras = ai.build_context_extras(["UPT", "DNT"], bars, _MACRO, _Market(bars),
                                     shared_context=shared, benchmark_bars=_ohlcv(300, 99, 0.1))
    assert extras["xsec_percentile_ranks"] is shared.xsec_percentile_ranks
    assert extras["multifactor_scores"] is shared.multifactor_scores
    # Still exported: evaluate()'s Step 3 reuses them.
    assert set(extras["fundamentals"]) == {"UPT", "DNT"}
    assert "xsec_12_1m" in extras
