"""tests/test_production_steps_edge_ratio_missing_is_nan.py

pipeline/production_steps.py::StrategyEvalStep used to seed every symbol's
'Edge Ratio' with 0.0 and default a symbol the evaluator never scored to 0.0
too -- a fabricated measurement (CONSTRAINT #4): Edge Ratio is MFE/MAE of a
REAL trade and is unknown until ``EvaluationEngine.evaluate_portfolio`` writes
it (NaN with no trade history). The placeholder is now
``MISSING_EDGE_RATIO`` (NaN).

Pinned here:

* an unscored symbol's Edge Ratio is NaN on the dashboard and ``null`` in the
  state snapshot (``main_orchestrator._safe_float_or_none``);
* every decision column (Action Signal, Advice, Actionable Advice Signal,
  Kelly Target, Score, the sizing decomposition) is bit-identical to a run
  with the old 0.0 placeholder, on the vectorized aggregation path AND the
  per-ticker fallback path (``aggregate_vectorized`` failing);
* ``StrategyEngine.evaluate_security(edge_ratio=NaN)`` == ``edge_ratio=0.0``.

``evaluate_portfolio`` is replaced with a pass-through so the placeholder is
what reaches the dashboard (it is otherwise overwritten for every row).
The cycle is flagged synthetic so the step writes nothing durable.
"""
from __future__ import annotations

import json
import math
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import pipeline.production_steps as ps
from dto_models import MacroEconomicDTO
from pipeline.context import RunContext

from tests._offline_network_guard import block_external_network  # noqa: F401  (fixture)

# Hermetic: this module reaches SEC EDGAR / Yahoo / Wikipedia only by accident (see
# tests/_offline_network_guard.py); fail those calls like a blocked network does.
pytestmark = pytest.mark.usefixtures("block_external_network")

_DECISION_COLS = [
    "Action Signal", "Advice", "Actionable Advice Signal", "Kelly Target", "Score",
    "Sizing_Was_Capped", "Sizing_Binding_Constraint", "Meta_Label_Composite",
    "Regime_Multiplier", "Kelly_Target_Pre_Regime", "Kelly_Target_Post_Regime",
    "Strategy Explainer Notes",
]

_INFO = {
    "shortName": "Acme Corp", "sector": "Technology", "trailingPE": 20.0,
    "priceToBook": 3.0, "bookValue": 10.0, "trailingEps": 5.0,
    "dividendYield": 0.01, "payoutRatio": 0.2, "marketCap": 1_000_000_000.0,
    "currentPrice": 150.0, "beta": 1.1,
}


def _ohlcv(n: int, seed: int, drift: float) -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    dates = pd.date_range(end=pd.Timestamp("2026-11-13"), periods=n, freq="B")
    close = np.maximum(100.0 + np.cumsum(rng.normal(drift, 1.0, n)), 5.0)
    return pd.DataFrame({
        "Open": close + rng.normal(0, 0.3, n), "High": close + rng.uniform(0, 1.0, n),
        "Low": close - rng.uniform(0, 1.0, n), "Close": close,
        "Volume": rng.randint(100_000, 1_000_000, n).astype(float),
    }, index=dates)


class _PassThroughEvaluator:
    """evaluate_portfolio leaves the dashboard as the step built it."""

    def evaluate_portfolio(self, df, benchmark_df=None, data_provider=None, **_kw):
        return df


def _ctx() -> RunContext:
    ctx = RunContext(
        force_account=False, started_at=datetime.now(), watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None,
        build_macro_dto_fn=lambda *a, **k: None, get_provider_fn=lambda *a, **k: None,
        fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
    )
    syms = ["UPT", "DNT", "FLT", "ZRO"]
    ctx.symbols = syms
    ctx.tech_raw = {s: _ohlcv(300, i, d) for i, (s, d) in
                    enumerate(zip(syms, (0.4, -0.4, 0.0, 0.1)))}
    ctx.fund_raw = {s: {"info": dict(_INFO)} for s in syms}
    ctx.macro_dto = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5,
                                     inflation_rate=2.0)
    ctx.context_extras["data_is_synthetic"] = True  # no durable writes from the step
    # Hermetic fundamentals: with the HistoricalStore on (the production
    # default) ProcessingStep refreshes every ticker from the LIVE provider
    # (yfinance HTTP, seconds per symbol with the network blocked, real Yahoo
    # data for these made-up tickers when it is not). ``fund_raw`` above is all
    # the property under test reads; the dashboard is bit-identical with the
    # store off. Same switch as ``tests/conftest.py::disable_historical_store``.
    with mock.patch("settings.settings.HISTORICAL_STORE_ENABLED", False):
        ps.ProcessingStep().run(ctx)
    # ZRO has no usable price: the strategy loop skips it, so the evaluator
    # never scores it -- the "unscored symbol" case.
    ctx.dashboard_df.loc[ctx.dashboard_df["Symbol"] == "ZRO", "Price"] = 0.0
    from strategy_engine import StrategyEngine
    ctx.engine_context = SimpleNamespace(strategy_engine=StrategyEngine(),
                                         evaluation_engine=_PassThroughEvaluator())
    return ctx


def _run(monkeypatch, missing_value: float, *, vectorized: bool) -> pd.DataFrame:
    monkeypatch.setattr(ps, "MISSING_EDGE_RATIO", missing_value)
    if not vectorized:
        from signals import SignalAggregator

        def _boom(self, *a, **k):
            raise RuntimeError("force the per-ticker aggregate() path")
        monkeypatch.setattr(SignalAggregator, "aggregate_vectorized", _boom)
    ctx = _ctx()
    ps.StrategyEvalStep().run(ctx)
    return ctx.dashboard_df.set_index("Symbol").sort_index()


def _decisions(df: pd.DataFrame) -> pd.DataFrame:
    return df[[c for c in _DECISION_COLS if c in df.columns]]


@pytest.mark.parametrize("vectorized", [True, False], ids=["vectorized", "per_ticker"])
def test_unscored_edge_ratio_is_nan_and_decisions_unchanged(monkeypatch, vectorized):
    # The legacy run's patches live in a nested MonkeyPatch (a bare
    # monkeypatch.undo() would also revert the conftest isolation baseline).
    with monkeypatch.context() as legacy_mp:
        legacy = _run(legacy_mp, 0.0, vectorized=vectorized)  # the old placeholder
    fixed = _run(monkeypatch, float("nan"), vectorized=vectorized)

    # Honest: no symbol has a measured Edge Ratio (pass-through evaluator), so
    # every row is NaN, including ZRO, which the evaluator never scored.
    assert fixed["Edge Ratio"].isna().all()
    assert (legacy["Edge Ratio"] == 0.0).all()  # proves the fixture hit the placeholder
    assert legacy.loc["ZRO", "Action Signal"] == ""  # ZRO really was unscored

    # No decision changes.
    assert set(_DECISION_COLS) - {"Strategy Explainer Notes"} <= set(fixed.columns)
    pd.testing.assert_frame_equal(_decisions(legacy), _decisions(fixed))
    # The fixture produced real, varied decisions (not all-empty).
    assert fixed["Action Signal"].drop("ZRO").ne("").all()


def test_snapshot_signal_row_emits_null_edge_ratio(monkeypatch):
    fixed = _run(monkeypatch, float("nan"), vectorized=True)
    from main_orchestrator import _safe_float_or_none

    zro = fixed.loc["ZRO"]
    assert math.isnan(zro["Edge Ratio"])
    payload = {"symbol": "ZRO", "edge_ratio": _safe_float_or_none(zro.get("Edge Ratio"))}
    assert json.dumps(payload, allow_nan=False) == '{"symbol": "ZRO", "edge_ratio": null}'


def test_snapshot_writer_uses_the_null_safe_converter_for_edge_ratio():
    import inspect

    import main_orchestrator
    src = inspect.getsource(main_orchestrator)
    assert '"edge_ratio": _safe_float_or_none(row.get("Edge Ratio"))' in src


def test_evaluate_security_nan_edge_equals_zero_edge():
    from dto_models import FundamentalDataDTO, MarketBarDTO
    from strategy_engine import StrategyEngine

    se = StrategyEngine()
    bar = MarketBarDTO(datetime(2026, 11, 13), "UPT", 100.0, 101.0, 99.0, 100.5, 1_000_000)
    fund = FundamentalDataDTO.from_raw_dict("UPT", dict(_INFO))
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)
    kw = dict(bar=bar, fundamentals=fund, macro=macro, forecast_price=110.0,
              trend_strength=80.0, atr=1.5, macd_line=0.8, macd_signal=0.3, aroon_osc=60.0,
              rsi=55.0, sortino_ratio=1.2, max_drawdown=-0.1, relative_strength=1.05,
              garch_vol=0.25, roc_12m=0.2, sma_200=90.0)
    out_zero = se.evaluate_security(edge_ratio=0.0, **kw)
    out_nan = se.evaluate_security(edge_ratio=float("nan"), **kw)
    for k in ("Action Signal", "Advice", "Actionable Advice Signal", "Kelly Target", "Score",
              "Strategy Explainer Notes"):
        assert out_zero.get(k) == out_nan.get(k), k
