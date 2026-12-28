"""tests/test_production_steps_input_coverage.py

Phase 0 of ``.claude/scoring_parity_and_input_defaults_implementation_plan.md``
(no decision may change) for ``pipeline/production_steps.py::StrategyEvalStep``:

1. **Neutral fills -> NaN, decisions identical.** ``MISSING_NEUTRAL_INPUT``
   (NaN) replaced the 0.0 fill for GARCH vol, Sortino, max drawdown, the
   30-day forecast, ATR, the chandelier stops and ROC_12M (vectorized frame and
   per-row arguments). The test re-runs the step with the constant set back to
   0.0 (exactly the old fills) and asserts every decision column is identical:
   on the vectorized path and the per-ticker fallback, under measured-Kelly and
   cold-start vol-target sizing, with no MetaLabeler registered. With one
   registered whose model reads every NaN-ified column, scores and actions are
   still identical but a gap leaves the composite unmeasured, so the name is
   sized at 0 (2026-12; a gap used to be filled with 0.0).
2. **Input coverage telemetry.** Per-column missing counts measured before any
   fill, exposed as ``ctx.context_extras["input_coverage"]`` (and on the frame's
   attrs, which ``RunPipelineStep`` lifts into the outer context), one INFO
   line per cycle.
3. **Scoring path flag.** ``scoring_path`` is ``"vectorized"`` or
   ``"per_ticker_fallback"`` (with the exception class and a grep-able
   WARNING) when ``aggregate_vectorized`` raises.
"""
from __future__ import annotations

import copy
import functools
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

NAN = float("nan")

_DECISION_COLS = [
    "Action Signal", "Advice", "Actionable Advice Signal", "Kelly Target", "Score",
    "Sizing_Was_Capped", "Sizing_Binding_Constraint", "Meta_Label_Composite",
    "Regime_Multiplier", "Kelly_Target_Pre_Regime", "Kelly_Target_Post_Regime",
    "buyRange", "sellRange", "Score_Components",
]

_INFO = {
    "shortName": "Acme Corp", "sector": "Technology", "trailingPE": 20.0,
    "priceToBook": 3.0, "bookValue": 10.0, "trailingEps": 5.0,
    "dividendYield": 0.01, "payoutRatio": 0.2, "marketCap": 1_000_000_000.0,
    "currentPrice": 150.0, "beta": 1.1,
}

_SYMS = ["UPT", "DNT", "FLT", "GNO", "SRT", "ZRO", "VOL"]
# GNO: trend-vol + forecast failure (every neutral input missing at once).
_GNO_MISSING = ["GARCH_Vol", "Sortino Ratio", "Max Drawdown", "Forecast_30", "ATR", "ROC_12M"]
# The vectorized-frame columns the change turned from 0.0 into NaN.
_NEUTRAL_VEC_COLS = ["forecast_price", "atr", "sortino_ratio", "max_drawdown", "garch_vol",
                     "chandelier_long", "chandelier_short", "roc_12m"]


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
    def evaluate_portfolio(self, df, benchmark_df=None, data_provider=None, **_kw):
        return df


def _bare_ctx() -> RunContext:
    return RunContext(
        force_account=False, started_at=datetime.now(), watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None,
        build_macro_dto_fn=lambda *a, **k: None, get_provider_fn=lambda *a, **k: None,
        fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
    )


@functools.lru_cache(maxsize=1)
def _processed_base():
    """Production-shaped dashboard (real ProcessingStep), built once."""
    ctx = _bare_ctx()
    drifts = [0.4, -0.4, 0.0, 0.2, 0.3, 0.1, 0.05]
    lengths = [300, 300, 300, 300, 150, 300, 300]  # SRT: short history (ROC_12M/SMA_200 NaN)
    ctx.symbols = list(_SYMS)
    ctx.tech_raw = {s: _ohlcv(n, i, d) for i, (s, d, n) in enumerate(zip(_SYMS, drifts, lengths))}
    ctx.fund_raw = {s: {"info": dict(_INFO)} for s in _SYMS}
    ctx.macro_dto = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)
    ctx.context_extras["data_is_synthetic"] = True  # the step writes nothing durable
    # Hermetic fundamentals: with the HistoricalStore on (the production default)
    # ``calculate_fundamental_metrics`` refreshes every ticker from the LIVE
    # provider (yfinance HTTP, ~3-4 s per symbol when the network is blocked, and
    # real Yahoo data for these made-up tickers when it is not). The fixture
    # already supplies ``fund_raw``, which is all the property under test reads;
    # the dashboard is bit-identical with the store off (checked with
    # ``assert_frame_equal(check_exact=True)`` while the network was failing).
    # Same switch as ``tests/conftest.py::disable_historical_store``.
    with mock.patch("settings.settings.HISTORICAL_STORE_ENABLED", False):
        ps.ProcessingStep().run(ctx)
    df = ctx.dashboard_df

    def setv(sym, col, value):
        df.loc[df["Symbol"] == sym, col] = value

    for col in _GNO_MISSING:
        setv("GNO", col, NAN)
    setv("UPT", "GARCH_Vol", 0.55)  # above edge_garch's 0.40 penalty line
    setv("VOL", "GARCH_Vol", 0.30)
    setv("DNT", "Forecast_30", NAN)
    for sym, mult in (("UPT", 1.05), ("FLT", 0.97), ("VOL", 1.02), ("SRT", 1.01)):
        setv(sym, "Forecast_30", float(df.loc[df["Symbol"] == sym, "Price"].iloc[0]) * mult)
    setv("ZRO", "Price", 0.0)  # unscored row
    ctx.context_extras["trend_vol_indicators"] = {
        "UPT": {"Chandelier_Long": 95.0, "Chandelier_Short": 120.0},
        "DNT": {"Chandelier_Long": 0.0, "Chandelier_Short": 0.0},
        "VOL": {},  # present but empty: the per-key default applies
    }
    return ctx


def _ctx() -> RunContext:
    base = _processed_base()
    ctx = _bare_ctx()
    ctx.symbols = list(base.symbols)
    ctx.tech_raw = {k: v.copy() for k, v in base.tech_raw.items()}
    ctx.fund_raw = copy.deepcopy(base.fund_raw)
    # A measured, neutral HMM opinion: since 2026-11 a missing one sizes every
    # new entry at 0 (operator decision), which would make the "sizing is not
    # trivially zero" check below meaningless.
    ctx.macro_dto = copy.copy(base.macro_dto)
    ctx.macro_dto.hmm_risk_on_probability = 1.0
    ctx.dashboard_df = base.dashboard_df.copy()
    ctx.context_extras = copy.deepcopy(base.context_extras)
    from strategy_engine import StrategyEngine
    ctx.engine_context = SimpleNamespace(strategy_engine=StrategyEngine(),
                                         evaluation_engine=_PassThroughEvaluator())
    return ctx


class _FeatureSensitiveModel:
    """Fake classifier whose probability moves with every NaN-ified input."""

    def __init__(self, features):
        self.features = features

    def predict_proba(self, X):
        z = np.zeros(len(X))
        for i, col in enumerate(self.features):
            z = z + (0.003 * (i + 1)) * X[col].to_numpy(dtype=float)
        p = 1.0 / (1.0 + np.exp(-z))
        return np.column_stack([1.0 - p, p])


_META_FEATURES = ["forecast_price", "atr", "sortino_ratio", "max_drawdown", "garch_vol",
                  "GARCH_Vol", "chandelier_long", "chandelier_short", "roc_12m", "ROC_12M"]


def _register_meta_labelers(monkeypatch):
    from ml.meta_labeling import MetaLabeler, global_meta_registry
    for signal_id in ("timeseries_momentum", "forecast_alignment"):
        labeler = MetaLabeler.from_fitted(
            signal_id=signal_id, model=_FeatureSensitiveModel(_META_FEATURES),
            feature_names=list(_META_FEATURES), n_train_samples=100,
        )
        monkeypatch.setitem(global_meta_registry._labelers, signal_id, labeler)


def _run(monkeypatch, missing_value: float, *, vectorized: bool, sizing: str, tweak=None,
         labelers: bool = True):
    """One StrategyEvalStep run; returns (dashboard by Symbol, captured vec_df, ctx).

    ``tweak`` (optional) is called with the fresh per-run ``RunContext`` just
    before the step runs, so one test can adjust its OWN copy of the dashboard
    without touching the shared ``_processed_base`` frame the other tests use.
    """
    import strategy_engine as se_mod
    from signals import SignalAggregator

    monkeypatch.setattr(ps, "MISSING_NEUTRAL_INPUT", missing_value)
    if sizing == "kelly":  # measured Kelly (enough closed model trades)
        monkeypatch.setattr(
            se_mod, "aggregate_kelly_lower_bound",
            lambda *a, **k: (0.12, 80, 80, "aggregate_kelly_5th_pct(n=80,k5=0.1200,k50=0.1500)"),
        )
    else:  # cold start: vol-target fallback, where GARCH vol sizes the position
        monkeypatch.setattr(
            se_mod, "aggregate_kelly_lower_bound",
            lambda *a, **k: (NAN, 10, 40, "aggregate_kelly_insufficient(n=10,n_all=40)"),
        )
    if labelers:
        _register_meta_labelers(monkeypatch)

    captured = {}
    real_vectorized = SignalAggregator.aggregate_vectorized

    def _spy(self, universe_df, context):
        captured["vec_df"] = universe_df.copy()
        if not vectorized:
            raise RuntimeError("force the per-ticker aggregate() path")
        return real_vectorized(self, universe_df, context)

    monkeypatch.setattr(SignalAggregator, "aggregate_vectorized", _spy)
    ctx = _ctx()
    if tweak is not None:
        tweak(ctx)
    ps.StrategyEvalStep().run(ctx)
    return ctx.dashboard_df.set_index("Symbol").sort_index(), captured["vec_df"], ctx


def _decisions(df: pd.DataFrame) -> pd.DataFrame:
    return df[[c for c in _DECISION_COLS if c in df.columns]]


@pytest.mark.parametrize("sizing", ["kelly", "vol_target"])
@pytest.mark.parametrize("vectorized", [True, False], ids=["vectorized", "per_ticker"])
def test_neutral_inputs_nan_leave_every_decision_identical(monkeypatch, vectorized, sizing):
    # Scope the legacy run's patches to a nested MonkeyPatch: a bare
    # monkeypatch.undo() would also revert the conftest isolation and
    # features-off baseline for the second run.
    with monkeypatch.context() as legacy_mp:
        legacy, legacy_vec, _ = _run(legacy_mp, 0.0, vectorized=vectorized, sizing=sizing,
                                     labelers=False)
    fixed, fixed_vec, _ = _run(monkeypatch, NAN, vectorized=vectorized, sizing=sizing,
                               labelers=False)

    # The fixture really exercised the old fill: GNO's inputs were 0.0 in the
    # legacy frame and are NaN now, for every NaN-ified column.
    for col in _NEUTRAL_VEC_COLS:
        assert fixed_vec.loc["GNO", col] != fixed_vec.loc["GNO", col], col  # NaN
        assert legacy_vec.loc["GNO", col] == 0.0, col
    # VOL's empty trend-vol dict hits the per-key chandelier default; FLT has
    # no trend-vol entry at all. (SRT's short-history ROC_12M is NaN upstream
    # since Phase 2 -- processing_engine used to fill it with 0.0.)
    assert math.isnan(fixed_vec.loc["VOL", "chandelier_long"])
    assert math.isnan(fixed_vec.loc["FLT", "chandelier_short"])
    assert legacy_vec.loc["FLT", "chandelier_short"] == 0.0

    scored = legacy["Action Signal"] != ""
    assert scored.sum() == len(_SYMS) - 1 and not scored["ZRO"]
    pd.testing.assert_frame_equal(_decisions(legacy[scored]), _decisions(fixed[scored]))
    # Unscored row: still no action (so no order can follow); Kelly Target is
    # now an honest NaN instead of a fabricated 0.0.
    assert fixed.loc["ZRO", "Action Signal"] == legacy.loc["ZRO", "Action Signal"] == ""
    assert math.isnan(fixed.loc["ZRO", "Kelly Target"])
    # Sizing is not trivially zero everywhere (both modes size someone).
    assert (fixed.loc[scored, "Kelly Target"] > 0).any()


@pytest.mark.parametrize("vectorized", [True, False], ids=["vectorized", "per_ticker"])
def test_a_gap_a_registered_labeler_reads_is_unmeasured_not_zero(monkeypatch, vectorized):
    with monkeypatch.context() as mp:
        plain, _, _ = _run(mp, NAN, vectorized=vectorized, sizing="kelly", labelers=False)
    fixed, vec, _ = _run(monkeypatch, NAN, vectorized=vectorized, sizing="kelly")

    pd.testing.assert_frame_equal(fixed[["Score", "Action Signal"]], plain[["Score", "Action Signal"]])
    # UPT has every input: the labelers ran and moved it off the 1.0 no-op.
    assert vec.loc["UPT", _META_FEATURES].notna().all()
    assert 0.0 < fixed.loc["UPT", "Meta_Label_Composite"] < 1.0
    # These have a forecast view but no measured GARCH vol or chandelier stop.
    for sym in ("FLT", "SRT", "VOL"):
        assert vec.loc[sym, _META_FEATURES].isna().any(), sym
        assert math.isnan(fixed.loc[sym, "Meta_Label_Composite"]), sym
        assert fixed.loc[sym, "Kelly Target"] == 0.0, sym
    # Neither labeled signal has a view (no forecast, no measured momentum):
    # the labelers stay out and the size is the one without them.
    for sym in ("GNO", "DNT"):
        assert fixed.loc[sym, "Meta_Label_Composite"] == 1.0, sym
        assert fixed.loc[sym, "Kelly Target"] == plain.loc[sym, "Kelly Target"], sym
    assert (plain.loc[["FLT", "SRT", "VOL", "GNO", "DNT"], "Kelly Target"] > 0).any()


def test_roc_12m_missing_reads_as_missing_not_bearish(monkeypatch):
    """Display text: a missing ROC_12M used to read "Bearish (ROC_12M=0.0%)".

    SRT is given a real, positive GARCH_Vol (on this test's own copy of the
    frame) while its ROC_12M stays NaN. The momentum module masks a row with
    ``roc_12m.notna() & garch_vol.notna() & (garch_vol > 0)``, so with SRT's
    default NaN GARCH_Vol too, a mutation that filled ONLY ROC_12M (NaN -> 0.0)
    was hidden by the GARCH half of the mask and this test could not fail.
    With a usable GARCH_Vol, a ROC-only fill makes the row valid and the
    "Bearish (ROC_12M=0.0%, ...)" explanation appears.
    """
    def _give_srt_usable_garch_vol(ctx):
        df = ctx.dashboard_df  # per-run copy (see _ctx), not the shared base frame
        assert df.loc[df["Symbol"] == "SRT", "ROC_12M"].isna().all()  # stays missing
        df.loc[df["Symbol"] == "SRT", "GARCH_Vol"] = 0.25

    fixed, vec, _ = _run(monkeypatch, NAN, vectorized=True, sizing="kelly",
                         tweak=_give_srt_usable_garch_vol)
    # Precondition: the frame the signal modules see has ROC_12M missing but
    # GARCH_Vol usable, so only the ROC_12M half of the mask is under test.
    assert math.isnan(vec.loc["SRT", "ROC_12M"])
    assert vec.loc["SRT", "GARCH_Vol"] == pytest.approx(0.25)
    notes = fixed.loc["SRT", "Strategy Explainer Notes"]
    assert "ROC_12M=0.0%" not in notes
    # Positive control: the momentum module really treated the row as missing.
    assert "Missing ROC_12M or GARCH_Vol" in notes


# ---------------------------------------------------------------------------
# Input coverage
# ---------------------------------------------------------------------------

def test_compute_input_coverage_counts_exactly():
    df = pd.DataFrame({
        "Symbol": ["A", "B", "C", "D"],
        "Price": [10.0, 0.0, NAN, 5.0],
        "Aroon Oscillator": [10.0, NAN, NAN, 20.0],
        "MACD_Line": [0.1, 0.2, NAN, 0.3],
        "MACD_Signal": [0.1, 0.2, 0.3, 0.4],
        "RS vs SPY": [NAN, NAN, NAN, NAN],
        "Sortino_Ratio": [1.0, NAN, 1.0, 1.0],  # alias column is resolved
        "GARCH_Vol": [0.2, 0.2, 0.2, NAN],
    })
    good = SimpleNamespace(graham_number=50.0, dividend_yield=0.01, sector="Technology")
    blank = SimpleNamespace(graham_number=NAN, dividend_yield=None, sector="Unknown")
    cov = ps._compute_input_coverage(df, {"A": good, "B": blank})
    m = cov["missing"]
    assert cov["rows"] == 4
    assert m["Price"] == 2  # 0.0 and NaN
    assert m["Aroon Oscillator"] == 2
    assert m["MACD_Line"] == 1 and m["MACD_Signal"] == 0
    assert m["Relative Strength"] == 4
    assert m["Sortino Ratio"] == 1
    assert m["GARCH_Vol"] == 1
    # Absent columns count every row and are listed.
    assert m["ATR"] == 4 and "ATR" in cov["absent_columns"]
    assert "Aroon Oscillator" not in cov["absent_columns"]
    # Fundamentals: C and D have no DTO; B's DTO has nothing usable.
    assert m["fundamentals"] == 2
    assert m["graham_number"] == 3 and m["dividend_yield"] == 3 and m["sector"] == 3


class _TelemetryRecorder:
    """Stands in for ``pipeline.production_steps.telemetry``.

    Patched on the module itself, not on ``main_orchestrator.telemetry``: the
    module's ``TelemetryProxy`` looks ``main_orchestrator`` up again on every
    call, and in two full ``make local-ci`` runs (2026-11-25) a patch on
    ``main_orchestrator.telemetry`` missed every log line of this step (the
    real logger emitted them) although the test passes alone. The polluting
    test was not pinned down; patching the global the step reads removes the
    dependence on which ``main_orchestrator`` object is current.
    """

    def __init__(self):
        self.calls = {"info": [], "warning": []}

    def _record(self, level):
        def _log(msg, *a, **_k):
            self.calls[level].append(msg % a if a else msg)
        return _log

    def __getattr__(self, name):
        if name in ("info", "warning"):
            return self._record(name)
        return lambda *a, **k: None


def test_step_exposes_input_coverage_and_vectorized_path(monkeypatch):
    rec = _TelemetryRecorder()
    monkeypatch.setattr(ps, "telemetry", rec)
    seen = rec.calls["info"]
    fixed, _vec, ctx = _run(monkeypatch, NAN, vectorized=True, sizing="kelly")
    cov = ctx.context_extras["input_coverage"]
    assert ctx.context_extras["scoring_path"] == ps.SCORING_PATH_VECTORIZED
    assert cov["scoring_path"] == "vectorized" and cov["scoring_path_error"] is None
    assert cov["per_ticker_scored"] == 0
    assert cov["rows"] == len(_SYMS)
    # Measured before the fills: GNO's six missing inputs + DNT's forecast.
    # ProcessingStep alone (no TrendVolatilityStep, no SPY bars) leaves the
    # Aroon oscillator, RS and most GARCH vols unmeasured -- the fixture is a
    # trend-step + SPY outage, which is exactly what this telemetry is for.
    assert cov["missing"]["Aroon Oscillator"] == len(_SYMS)
    assert cov["missing"]["Relative Strength"] == len(_SYMS)
    assert cov["missing"]["GARCH_Vol"] == len(_SYMS) - 2  # only UPT/VOL set
    assert cov["missing"]["Forecast_30"] == 3  # GNO, DNT, ZRO
    # GNO, plus SRT: its short-history ROC_12M was a 0.0 fill upstream
    # (processing_engine) until Phase 2 (2026-11-17) made it NaN.
    assert cov["missing"]["ROC_12M"] == 2  # GNO, SRT
    assert cov["missing"]["Sortino Ratio"] == 1 and cov["missing"]["ATR"] == 1
    assert cov["missing"]["Price"] == 1  # ZRO
    # Rides on the frame's attrs for RunPipelineStep.
    assert ctx.dashboard_df.attrs["input_coverage"] is cov
    # Exactly one coverage INFO line.
    lines = [s for s in seen if s.startswith("Scoring input coverage:")]
    assert len(lines) == 1 and "scoring_path=vectorized" in lines[0]


def test_fallback_path_is_flagged_with_error_class_and_warning(monkeypatch):
    rec = _TelemetryRecorder()
    monkeypatch.setattr(ps, "telemetry", rec)
    warnings = rec.calls["warning"]
    _fixed, _vec, ctx = _run(monkeypatch, NAN, vectorized=False, sizing="kelly")
    cov = ctx.context_extras["input_coverage"]
    assert ctx.context_extras["scoring_path"] == ps.SCORING_PATH_PER_TICKER_FALLBACK
    assert cov["scoring_path_error"] == "RuntimeError"
    assert cov["per_ticker_scored"] == len(_SYMS) - 1  # every scored ticker
    hits = [w for w in warnings if "scoring_path=per_ticker_fallback" in w]
    assert len(hits) == 1 and "RuntimeError" in hits[0]


def test_run_pipeline_step_lifts_coverage_into_outer_context(monkeypatch):
    import main_orchestrator
    df = pd.DataFrame({"Symbol": ["A"]})
    cov = {"rows": 1, "missing": {}, "scoring_path": "vectorized"}
    df.attrs["input_coverage"] = cov
    df.attrs["scoring_path"] = "vectorized"
    monkeypatch.setattr(main_orchestrator, "run_pipeline",
                        lambda **kw: (df, None, None))
    ctx = _bare_ctx()
    ps.RunPipelineStep().run(ctx)
    assert ctx.context_extras["input_coverage"] is cov
    assert ctx.context_extras["scoring_path"] == "vectorized"
    assert "input_coverage" not in ctx.dashboard_df.attrs


def test_state_snapshot_step_passes_coverage_to_writer(monkeypatch, tmp_path):
    import main_orchestrator
    from settings import settings
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
    seen = {}
    monkeypatch.setattr(main_orchestrator, "_write_state_snapshot", lambda *a, **kw: seen.update(kw))
    monkeypatch.setattr(main_orchestrator, "generate_html_report", lambda *a, **kw: None)
    ctx = _bare_ctx()
    ctx.symbols = []
    ctx.dashboard_df = pd.DataFrame()
    cov = {"rows": 0, "missing": {}, "scoring_path": "vectorized"}
    ctx.context_extras["input_coverage"] = cov
    ps.StateSnapshotStep().run(ctx)
    assert seen["input_coverage"] is cov
