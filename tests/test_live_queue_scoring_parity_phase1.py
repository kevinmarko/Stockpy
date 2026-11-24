"""tests/test_live_queue_scoring_parity_phase1.py

Scoring-parity Phase 1 (plan
``.claude/scoring_parity_and_input_defaults_implementation_plan.md``): the
live Robinhood queue (``engine/advisory.py::evaluate`` ->
``StrategyEngine.evaluate_security``) scores with the same inputs as the paper
pipeline. One test per fix, with the reason codes of
``tests/test_strategy_eval_scoring_path_parity.py``:

* **C** -- ``evaluate_security``'s row carries ``Symbol`` and every
  pre-computed ``SignalContext`` field from ``context_extras`` reaches the
  modules, so cross_sectional_momentum and multifactor score.
* **E** -- the advisory technicals get the cycle's SPY bars, so relative
  strength is measured (NaN, not 0.0, without them).
* **F** -- the RS-MACD slope never reaches edge_garch as an Edge Ratio.
* **G** -- the advisory path keeps the pipeline's bars window, so ROC_12M is
  measured and timeseries_momentum scores.
* **H** -- short history gives ``trend_strength`` NaN, not a fabricated 50 that
  aroon_trend scored "+10 Bullish".

Plus: ``build_context_extras`` exports SPY and every pre-computed field (and
reuses the pipeline's context when given it), ``api/metrics_api.py`` builds
the same row as ``evaluate_security``, and on the production-shaped fixture
the two scoring paths agree for every module Phase 1 touches.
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


def _ohlcv(n: int, seed: int, drift: float) -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    dates = pd.date_range(end=pd.Timestamp("2026-11-13"), periods=n, freq="B")
    close = np.maximum(100.0 + np.cumsum(rng.normal(drift, 1.0, n)), 5.0)
    return pd.DataFrame({
        "Open": close + rng.normal(0, 0.3, n), "High": close + rng.uniform(0, 1.0, n),
        "Low": close - rng.uniform(0, 1.0, n), "Close": close,
        "Volume": rng.randint(100_000, 1_000_000, n).astype(float),
    }, index=dates)


class _Market:
    """Offline provider: quote = last close; a symbol without bars raises."""

    def __init__(self, bars: Dict[str, pd.DataFrame]):
        self.bars = bars

    def get_latest_quote(self, symbol: str):
        return SimpleNamespace(price=float(self.bars[symbol]["Close"].iloc[-1]), is_stale=False)

    def get_intraday_bars(self, symbol: str, lookback_days: int = 252):
        return self.bars[symbol].copy()

    def get_fundamentals(self, symbol: str):
        return dict(_INFO, currentPrice=float(self.bars[symbol]["Close"].iloc[-1]))


class _Recorder:
    """Real StrategyEngine; records each evaluate_security call."""

    def __init__(self, engine: Any):
        self._engine = engine
        self.calls: Dict[str, Dict[str, Any]] = {}

    def evaluate_security(self, *args, **kwargs):
        out = self._engine.evaluate_security(*args, **kwargs)
        self.calls[kwargs["bar"].ticker] = {"kwargs": kwargs, "output": out}
        return out

    def __getattr__(self, item):
        return getattr(self._engine, item)


class _NoForecast:
    def generate_forecast(self, *a, **k):
        return {}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False, raising=False)


def _store():
    from transactions_store import TransactionsStore

    return TransactionsStore(db_url="sqlite:///:memory:")


def _evaluate(symbol: str, bars: Dict[str, pd.DataFrame], context_extras: Dict[str, Any]) -> Dict[str, Any]:
    """advisory.evaluate() for one symbol; returns the recorded
    evaluate_security call ({"kwargs", "output"})."""
    from engine.advisory import evaluate
    from strategy_engine import StrategyEngine

    store = _store()
    recorder = _Recorder(StrategyEngine(transactions_store=store))
    last = float(bars[symbol]["Close"].iloc[-1])
    evaluate(
        symbol=symbol, position=None, market=_Market(bars), snapshot=None,
        macro_dto=_MACRO, transactions_store=store, context_extras=context_extras,
        strategy_engine=recorder, forecasting_engine=_NoForecast(),
        precomputed_garch=0.2, precomputed_forecast=last * 1.03,
        precomputed_forecast_is_fallback=False, persist_forecast=False,
    )
    return recorder.calls[symbol]


def _bar_and_fund(symbol: str, price: float = 100.0):
    bar = MarketBarDTO(date=pd.Timestamp("2026-11-13").to_pydatetime(), ticker=symbol,
                       open_price=price, high_price=price, low_price=price,
                       close_price=price, volume=1000)
    return bar, FundamentalDataDTO.from_raw_dict(symbol, dict(_INFO, currentPrice=price))


# ---------------------------------------------------------------------------
# C -- Symbol + every pre-computed context field
# ---------------------------------------------------------------------------

def test_evaluate_security_scores_xsec_and_multifactor_from_context_extras():
    from strategy_engine import StrategyEngine

    bar, fund = _bar_and_fund("UPT")
    out = StrategyEngine(transactions_store=_store()).evaluate_security(
        bar=bar, fundamentals=fund, macro=_MACRO, forecast_price=float("nan"),
        trend_strength=float("nan"),
        context_extras={
            "xsec_percentile_ranks": {"UPT": 1.0, "DNT": 0.0},
            "multifactor_scores": {"UPT": {"Multifactor_Composite": 1.5, "excluded_microcap": False}},
        },
    )
    comps = out["Score_Components"]
    # Rank 1.0 -> score +1 -> the module's full weight; composite 1.5 -> tanh(0.75).
    assert comps["cross_sectional_momentum"] == pytest.approx(settings.SIGNAL_WEIGHTS["cross_sectional_momentum"])
    assert comps["multifactor"] == pytest.approx(
        math.tanh(0.75) * settings.SIGNAL_WEIGHTS["multifactor"], rel=1e-6)


def test_signal_row_carries_symbol():
    from strategy_engine import StrategyEngine

    bar, fund = _bar_and_fund("UPT")
    row = StrategyEngine.build_signal_row(bar, fund, forecast_price=0.0, trend_strength=float("nan"))
    assert row["Symbol"] == "UPT" and row["ticker"] == "UPT"


def test_every_precomputed_context_field_reaches_the_signal_context(monkeypatch):
    from signals.aggregator import SignalAggregator
    from strategy_engine import StrategyEngine, precomputed_context_fields

    fields = precomputed_context_fields()
    # The fields signals/base.py declares today (a new one is copied too).
    assert {"xsec_percentile_ranks", "multifactor_scores", "lgbm_scores",
            "news_sentiment_scores", "earnings_dates",
            "sentiment_credibility_scores", "sector_quality_ranks"} <= set(fields)
    assert not {"bar", "fundamentals", "macro"} & set(fields)

    seen = {}
    real = SignalAggregator.aggregate

    def _capture(self, row, context):
        seen["context"] = context
        return real(self, row, context)

    monkeypatch.setattr(SignalAggregator, "aggregate", _capture)
    sentinels = {name: {"UPT": f"sentinel-{name}"} for name in fields}
    bar, fund = _bar_and_fund("UPT")
    try:
        StrategyEngine(transactions_store=_store()).evaluate_security(
            bar=bar, fundamentals=fund, macro=_MACRO, forecast_price=float("nan"),
            trend_strength=float("nan"), context_extras=sentinels,
        )
    except Exception:
        pass  # sentinel strings may break a module's maths; the copy is what's tested
    for name in fields:
        assert getattr(seen["context"], name) is sentinels[name], name


# ---------------------------------------------------------------------------
# E + F -- SPY for relative strength; RS-MACD never an Edge Ratio
# ---------------------------------------------------------------------------

def test_advisory_measures_relative_strength_against_the_cycle_spy():
    from processing_engine import ProcessingEngine

    bars = {"UPT": _ohlcv(300, 10, 0.4), "SPY": _ohlcv(300, 99, 0.1)}
    call = _evaluate("UPT", bars, {"bars": {"UPT": bars["UPT"]}, "benchmark_bars": bars["SPY"]})
    rs = call["kwargs"]["relative_strength"]
    expected = ProcessingEngine().calculate_technical_metrics(
        {"UPT": bars["UPT"].copy(), "SPY": bars["SPY"].copy()})["UPT"]["RS vs SPY"]
    assert math.isfinite(rs) and rs == pytest.approx(expected)
    assert call["output"]["Score_Components"]["relative_strength"] != 0.0


def test_advisory_relative_strength_is_nan_without_spy():
    bars = {"UPT": _ohlcv(300, 10, 0.4)}
    call = _evaluate("UPT", bars, {"bars": {"UPT": bars["UPT"]}})
    assert math.isnan(call["kwargs"]["relative_strength"])
    assert call["output"]["Score_Components"].get("relative_strength", 0.0) == 0.0


def test_rs_macd_never_reaches_edge_garch():
    from engine.advisory import security_inputs_from_technicals

    assert math.isnan(security_inputs_from_technicals({"RS-MACD": 2.5}, n_bars=300)["edge_ratio"])

    # End to end, with SPY present (RS-MACD is then a real, finite number).
    bars = {"UPT": _ohlcv(300, 10, 0.4), "SPY": _ohlcv(300, 99, 0.1)}
    call = _evaluate("UPT", bars, {"bars": {"UPT": bars["UPT"]}, "benchmark_bars": bars["SPY"]})
    assert math.isnan(call["kwargs"]["edge_ratio"])
    # garch_vol 0.2 is below edge_garch's 0.40 penalty, so with no edge the module adds nothing.
    assert call["output"]["Score_Components"].get("edge_garch", 0.0) == 0.0


def test_advisory_scores_the_realized_edge_ratio_from_context_extras():
    """evaluate() replaces the technicals' NaN with the cycle's scored Edge
    Ratio (context_extras["edge_ratio_scoring"], built by
    build_context_extras through the wrapper StrategyEvalStep uses), and
    edge_garch's realized-edge half fires on it."""
    bars = {"UPT": _ohlcv(300, 10, 0.4), "SPY": _ohlcv(300, 99, 0.1)}
    extras = {"bars": {"UPT": bars["UPT"]}, "benchmark_bars": bars["SPY"],
              "edge_ratio_scoring": {"UPT": 1.6}}
    call = _evaluate("UPT", bars, extras)
    assert call["kwargs"]["edge_ratio"] == 1.6
    assert call["output"]["Score_Components"]["edge_garch"] == pytest.approx(15.0)
    # A symbol missing from the map is unmeasured, never 0.0.
    extras["edge_ratio_scoring"] = {"OTHER": 1.6}
    assert math.isnan(_evaluate("UPT", bars, extras)["kwargs"]["edge_ratio"])


def test_build_context_extras_exports_the_scoring_edge_ratio_map(monkeypatch):
    """build_context_extras reads the advisory ledger once and exports the
    map evaluate() scores with (omitted when nothing is measured)."""
    import engine.advisory as adv
    from pipeline.advisory_inputs import build_context_extras
    from tests.test_edge_ratio_scoring_inputs import _expected, _seed

    bars = _universe_bars(with_spy=True)
    store = _store()
    sym = next(s for s in bars if s != "SPY")
    _seed(store, sym, bars[sym], favourable=True)
    monkeypatch.setattr(adv, "_get_transactions_store", lambda: store)
    extras = build_context_extras(list(bars), bars, _MACRO, _Market(bars))
    expected = _expected(store.closed_trades_df(), bars)  # model trades, the settings' knobs
    assert extras["edge_ratio_scoring"] == pytest.approx(expected)
    assert set(expected) == {sym}

    monkeypatch.setattr(adv, "_get_transactions_store", _store)
    assert "edge_ratio_scoring" not in build_context_extras(list(bars), bars, _MACRO, _Market(bars))


# ---------------------------------------------------------------------------
# G -- the pipeline's bars window: ROC_12M measured
# ---------------------------------------------------------------------------

def test_advisory_keeps_the_full_window_so_roc_12m_is_measured():
    bars = {"UPT": _ohlcv(300, 10, 0.4)}
    call = _evaluate("UPT", bars, {"bars": {"UPT": bars["UPT"]}})
    close = bars["UPT"]["Close"]
    expected = close.iloc[-2] / close.iloc[-254] - 1.0  # Close[t-1] / Close[t-253] - 1
    assert call["kwargs"]["roc_12m"] == pytest.approx(expected)
    assert call["output"]["Score_Components"]["timeseries_momentum"] != 0.0


def test_advisory_bars_window_matches_the_pipeline():
    from pipeline.advisory_inputs import advisory_bars_lookback_days

    assert advisory_bars_lookback_days() == max(450, int(settings.BARS_BACKFILL_DAYS))


def test_roc_12m_is_nan_below_254_bars():
    from engine.advisory import ROC_12M_MIN_BARS, security_inputs_from_technicals

    assert ROC_12M_MIN_BARS == 254
    assert math.isnan(security_inputs_from_technicals({"ROC_12M": 0.0}, n_bars=253)["roc_12m"])
    assert security_inputs_from_technicals({"ROC_12M": 0.12}, n_bars=254)["roc_12m"] == 0.12


# ---------------------------------------------------------------------------
# H -- no fabricated trend strength on short history
# ---------------------------------------------------------------------------

def test_short_history_gets_no_fabricated_aroon_bonus():
    bars = {"MID": _ohlcv(20, 13, 0.1)}
    call = _evaluate("MID", bars, {"bars": {"MID": bars["MID"]}})
    assert math.isnan(call["kwargs"]["trend_strength"])
    assert call["kwargs"]["aroon_osc"] is None
    assert call["output"]["Score_Components"].get("aroon_trend", 0.0) == 0.0


def test_trend_strength_is_aroon_up_when_measured():
    from engine.advisory import security_inputs_from_technicals

    inputs = security_inputs_from_technicals(
        {"Aroon Up": 72.0, "Aroon Oscillator": -40.0, "RSI_2": 0.0}, n_bars=300)
    assert inputs["trend_strength"] == 72.0
    assert inputs["aroon_osc"] == -40.0
    # A measured 0.0 is kept (the old `or 50.0` turned it into 50).
    assert inputs["rsi_2"] == 0.0


# ---------------------------------------------------------------------------
# build_context_extras -- SPY + every pre-computed field, pipeline reuse
# ---------------------------------------------------------------------------

def _universe_bars(with_spy: bool) -> Dict[str, pd.DataFrame]:
    bars = {s: _ohlcv(300, i + 10, d) for i, (s, d) in
            enumerate(zip(("UPT", "DNT", "FLT"), (0.4, -0.4, 0.0)))}
    if with_spy:
        bars["SPY"] = _ohlcv(300, 99, 0.1)
    return bars


def test_build_context_extras_exports_spy_and_every_precomputed_field():
    from pipeline.advisory_inputs import build_context_extras, fetch_bars_for_universe
    from strategy_engine import precomputed_context_fields

    bars = _universe_bars(with_spy=True)
    market = _Market(bars)
    symbols = ["UPT", "DNT", "FLT"]
    extras = build_context_extras(symbols, fetch_bars_for_universe(symbols, market), _MACRO, market)
    assert extras["benchmark_bars"]["Close"].equals(bars["SPY"]["Close"])
    for name in precomputed_context_fields():
        assert name in extras, name
    # The benchmark is not ranked as a universe member.
    assert set(extras["xsec_percentile_ranks"]) == set(symbols)


def test_build_context_extras_without_spy_omits_the_benchmark():
    from pipeline.advisory_inputs import build_context_extras, fetch_bars_for_universe

    market = _Market(_universe_bars(with_spy=False))
    symbols = ["UPT", "DNT", "FLT"]
    extras = build_context_extras(symbols, fetch_bars_for_universe(symbols, market), _MACRO, market)
    assert extras  # the pass still ran
    assert "benchmark_bars" not in extras


def test_build_context_extras_reuses_the_pipeline_shared_context(monkeypatch):
    import pipeline.advisory_inputs as ai
    from signals.base import SignalContext

    def _must_not_run(*_a, **_k):
        raise AssertionError("run_pre_compute ran although the pipeline's context was given")

    monkeypatch.setattr(ai.global_registry, "run_pre_compute", _must_not_run)
    bars = _universe_bars(with_spy=True)
    market = _Market(bars)
    bar, fund = _bar_and_fund("__UNIVERSE__")
    shared = SignalContext(bar=bar, fundamentals=fund, macro=_MACRO,
                           xsec_percentile_ranks={"UPT": 0.9},
                           sector_quality_ranks={"UPT": 0.3})
    symbols = ["UPT", "DNT", "FLT"]
    extras = ai.build_context_extras(symbols, {s: bars[s] for s in symbols}, _MACRO, market,
                                     shared_context=shared, benchmark_bars=bars["SPY"])
    assert extras["xsec_percentile_ranks"] is shared.xsec_percentile_ranks
    assert extras["sector_quality_ranks"] is shared.sector_quality_ranks
    assert extras["benchmark_bars"] is bars["SPY"]


# ---------------------------------------------------------------------------
# api/metrics_api.py builds evaluate_security's row
# ---------------------------------------------------------------------------

def test_metrics_api_breakdown_row_is_the_evaluate_security_row(monkeypatch):
    import api.metrics_api as metrics_api
    from signals.aggregator import SignalAggregator
    from strategy_engine import StrategyEngine

    bars = {"UPT": _ohlcv(300, 10, 0.4), "SPY": _ohlcv(300, 99, 0.1)}
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars.get(sym))
    monkeypatch.setattr(metrics_api, "_current_price",
                        lambda sym, b: float(b["Close"].iloc[-1]))
    rows = []
    real = SignalAggregator.aggregate

    def _capture(self, row, context):
        rows.append(row)
        return real(self, row, context)

    monkeypatch.setattr(SignalAggregator, "aggregate", _capture)
    metrics_api._module_breakdown("UPT", _Market(bars))
    row = rows[-1]
    bar, fund = _bar_and_fund("UPT")
    reference = StrategyEngine.build_signal_row(bar, fund, forecast_price=0.0, trend_strength=float("nan"))
    assert list(row.index) == list(reference.index)
    assert row["Symbol"] == "UPT"
    assert math.isnan(row["edge_ratio"])             # F
    assert math.isfinite(row["relative_strength"])   # E (SPY fetched)
    assert math.isfinite(row["ROC_12M"])             # G (300 bars)


# ---------------------------------------------------------------------------
# End to end on the production-shaped fixture
# ---------------------------------------------------------------------------

_FLOAT_RTOL = 1e-12
_FLOAT_ATOL = 1e-12


def _assert_trees_close(a, b, path="root"):
    """Deep-compare two structures: floats via ``math.isclose`` (NaN == NaN,
    same-sign inf equal), every other leaf (str/int/bool/None/...) exactly, and
    mappings/sequences must have identical keys/length. A real divergence
    (>> 1e-12) still fails."""
    if isinstance(a, dict) and isinstance(b, dict):
        assert a.keys() == b.keys(), (path, sorted(map(str, a.keys() ^ b.keys())))
        for k in a:
            _assert_trees_close(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        assert len(a) == len(b), (path, len(a), len(b))
        for i, (x, y) in enumerate(zip(a, b)):
            _assert_trees_close(x, y, f"{path}[{i}]")
    elif (isinstance(a, float) and isinstance(b, float)
          and not isinstance(a, bool) and not isinstance(b, bool)):
        if math.isnan(a) or math.isnan(b):
            assert math.isnan(a) and math.isnan(b), (path, a, b)
        else:
            assert math.isclose(a, b, rel_tol=_FLOAT_RTOL, abs_tol=_FLOAT_ATOL), (path, a, b)
    else:
        assert a == b, (path, a, b)


def test_tree_comparison_helper_tolerates_ulp_noise_but_not_real_divergence():
    _assert_trees_close({"x": [1.0, float("nan")], "n": 3, "s": "a"},
                        {"x": [1.0 + 2e-15, float("nan")], "n": 3, "s": "a"})
    for bad in ({"x": [1.0 + 1e-9, float("nan")], "n": 3, "s": "a"},
                {"x": [1.0, 0.0], "n": 3, "s": "a"},
                {"x": [1.0, float("nan")], "n": 4, "s": "a"}):
        with pytest.raises(AssertionError):
            _assert_trees_close({"x": [1.0, float("nan")], "n": 3, "s": "a"}, bad)


_PHASE1_MODULES = ("cross_sectional_momentum", "multifactor", "relative_strength",
                   "timeseries_momentum", "edge_garch", "aroon_trend")


def test_live_queue_matches_the_pipeline_for_the_phase1_modules():
    from scripts import scoring_parity_diff as spd

    report = spd.compute_paths(spd.build_fixture_inputs("realistic"))
    for sym, e in report["symbols"].items():
        p, a = e["pipeline"], e["advisory"]
        assert p["scored"] and a["scored"], sym
        for module in _PHASE1_MODULES:
            pc = (p["modules"].get(module) or {}).get("contribution") or 0.0
            ac = (a["modules"].get(module) or {}).get("contribution") or 0.0
            assert ac == pytest.approx(pc, abs=1e-9), (sym, module, pc, ac)


# ---------------------------------------------------------------------------
# AdvisoryOverlayStep: one source of truth for the cycle's context and SPY
# ---------------------------------------------------------------------------

def _overlay_ctx(tech_raw: Dict[str, pd.DataFrame], shared_context: Any):
    from pipeline.context import RunContext

    ctx = RunContext(
        force_account=False, started_at=pd.Timestamp("2026-11-17").to_pydatetime(),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None,
        build_macro_dto_fn=lambda *a, **k: None, get_provider_fn=lambda *a, **k: None,
        fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
    )
    ctx.symbols = ["UPT", "DNT"]
    ctx.dashboard_df = pd.DataFrame({"Symbol": ["UPT", "DNT"]})
    ctx.tech_raw = tech_raw
    ctx.macro_dto = _MACRO
    if shared_context is not None:
        ctx.context_extras["shared_context"] = shared_context
    return ctx


def _patch_overlay(monkeypatch) -> Dict[str, Any]:
    from engine.advisory import Recommendation

    seen: Dict[str, Any] = {}

    def _extras(symbols, bars, macro, market, **kwargs):
        seen.update(kwargs)
        return {}

    def _evaluate(**kw):
        return Recommendation(symbol=kw["symbol"], action="HOLD", strategy="", conviction=0.0,
                              rationale="", suggested_position_pct=0.0, forecast=None,
                              key_indicators={}, data_quality="OK")

    monkeypatch.setattr(settings, "ADVISORY_MAX_CONCURRENCY", 1, raising=False)
    monkeypatch.setattr("pipeline.advisory_inputs.fetch_bars_for_universe", lambda s, m: {})
    monkeypatch.setattr("pipeline.advisory_inputs.build_context_extras", _extras)
    monkeypatch.setattr("engine.advisory.evaluate", _evaluate)
    monkeypatch.setattr("data.market_data.get_provider", lambda: object())
    monkeypatch.setattr("execution.agentic_holdings.load_agentic_positions", lambda: {})
    return seen


def test_advisory_overlay_step_hands_over_the_pipeline_context_and_spy(monkeypatch):
    """AdvisoryOverlayStep passes build_context_extras the pipeline's own
    pre-computed context and the cycle's SPY bars (no second pre_compute
    pass, no second SPY fetch)."""
    from pipeline.production_steps import AdvisoryOverlayStep

    seen = _patch_overlay(monkeypatch)
    spy = _ohlcv(300, 9, 0.05)
    shared = object()
    ctx = _overlay_ctx({"SPY": spy, "UPT": _ohlcv(300, 1, 0.1)}, shared)
    AdvisoryOverlayStep().run(ctx)
    assert ctx.context_extras.get("advisory_overlay_ok") is True
    assert seen["shared_context"] is shared
    assert seen["benchmark_bars"] is spy


def test_advisory_overlay_step_without_pipeline_context_or_spy_lets_the_builder_fall_back(monkeypatch):
    """No pipeline context (StrategyEvalStep failed) and no SPY in tech_raw:
    both are passed as None, so build_context_extras recomputes / fetches."""
    from pipeline.production_steps import AdvisoryOverlayStep

    seen = _patch_overlay(monkeypatch)
    ctx = _overlay_ctx({"UPT": _ohlcv(300, 1, 0.1), "SPY": pd.DataFrame()}, None)
    AdvisoryOverlayStep().run(ctx)
    assert ctx.context_extras.get("advisory_overlay_ok") is True
    assert seen["shared_context"] is None and seen["benchmark_bars"] is None


@pytest.mark.parametrize("scenario", ["realistic", "spy_missing_short_history"])
def test_live_queue_recommendations_identical_with_and_without_the_pipeline_context(scenario, monkeypatch):
    """The pipeline's context and SPY bars (what AdvisoryOverlayStep now hands
    over) give exactly the Recommendations the advisory path's own pre_compute
    and SPY fetch give on the same universe: same universe, same context, one
    source of truth -- reusing it changes no decision."""
    import dataclasses

    import engine.advisory as adv
    from scripts import scoring_parity_diff as spd
    from transactions_store import TransactionsStore

    recs: Dict[str, Dict[str, Any]] = {"with": {}, "without": {}}
    mode = {"now": "with"}
    original = adv.evaluate

    def _recording(*a, **k):
        rec = original(*a, **k)
        recs[mode["now"]][k["symbol"]] = rec
        return rec

    monkeypatch.setattr(adv, "evaluate", _recording)
    inputs = spd.build_fixture_inputs(scenario)
    store = TransactionsStore(db_url="sqlite:///:memory:")
    market = spd.FixtureMarket(inputs)
    with spd.read_only_mode(store):
        pipe = spd.run_pipeline_path(inputs, transactions_store=store)
        frame = pipe.pop("__frame__")
        assert frame["shared_context"] is not None
        assert (frame["benchmark_bars"] is not None) == (scenario == "realistic")
        with_ctx = spd.run_advisory_path(
            inputs, market=market, transactions_store=store, dashboard_df=frame["dashboard"],
            shared_context=frame["shared_context"], benchmark_bars=frame["benchmark_bars"],
        )
        mode["now"] = "without"
        without_ctx = spd.run_advisory_path(
            inputs, market=market, transactions_store=store, dashboard_df=frame["dashboard"],
        )

    assert set(recs["with"]) == set(recs["without"]) == set(inputs.symbols)
    for sym in inputs.symbols:
        a = dataclasses.asdict(recs["with"][sym])
        b = dataclasses.asdict(recs["without"][sym])
        # Floats compare to 1e-12 (a ~1e-15 summation-order difference shows
        # up on some PYTHONHASHSEEDs); NaN equals NaN; everything else exact.
        _assert_trees_close(a, b, path=sym)
        _assert_trees_close(with_ctx[sym]["modules"], without_ctx[sym]["modules"], path=sym)
        _assert_trees_close(with_ctx[sym]["score"], without_ctx[sym]["score"], path=sym)


# ---------------------------------------------------------------------------
# A failed fundamentals fetch is "unavailable", not 0.0 negative evidence
# ---------------------------------------------------------------------------

def test_default_fund_dto_is_the_unavailable_dto():
    from engine.advisory import _default_fund_dto

    dto = _default_fund_dto("acme")
    ref = FundamentalDataDTO.unavailable("ACME", company_name="acme")
    assert vars(dto).keys() == vars(ref).keys()
    for k, v in vars(ref).items():
        assert repr(getattr(dto, k)) == repr(v), k
    assert dto.ticker == "ACME" and dto.sector == "Unknown"
    for field in ("eps_trailing", "book_value", "dividend_yield", "dividend_growth_rate", "payout_ratio"):
        assert math.isnan(getattr(dto, field)), field  # never the old 0.0 / made-up 2%
    assert math.isnan(dto.graham_number)


def test_failed_fundamentals_fetch_scores_graham_and_dividend_as_unavailable(monkeypatch):
    """advisory.evaluate() with a provider whose fundamentals call raises:
    graham_value and dividend_quality contribute 0 ("unavailable"), never the
    old all-0.0 DTO's "-5 No Intrinsic Graham Value possible"."""
    from signals.graham_value import UNAVAILABLE_EXPLANATION

    def _boom(self, symbol):
        raise RuntimeError("fundamentals endpoint down")

    monkeypatch.setattr(_Market, "get_fundamentals", _boom)
    bars = {"UPT": _ohlcv(300, 10, 0.4), "SPY": _ohlcv(300, 99, 0.1)}
    call = _evaluate("UPT", bars, {"bars": {"UPT": bars["UPT"]}, "benchmark_bars": bars["SPY"]})
    fund = call["kwargs"]["fundamentals"]
    assert math.isnan(fund.graham_number) and math.isnan(fund.dividend_growth_rate)
    comps = call["output"]["Score_Components"]
    assert comps.get("graham_value", 0.0) == 0.0
    assert comps.get("dividend_quality", 0.0) == 0.0
    assert UNAVAILABLE_EXPLANATION in repr(call["output"])
    assert "No Intrinsic Graham Value" not in repr(call["output"])
