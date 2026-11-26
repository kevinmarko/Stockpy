"""IC panel: a module's missing-input placeholder score is not a score.

Several signal modules return a finite neutral ``score=0.0`` when their input
is missing (lgbm_ranker: rank 0.5 -> 0.0). Before this fix
``pipeline/production_steps.py::_module_score_rows`` wrote every finite score
into ``signal_module_scores_daily`` and ``signals/dynamic_weights.py``'s rank
IC ranked those placeholders as real scores (a sweep probe pulled a live IC
from 0.276 to 0.210). Now each module answers
``SignalModule.is_missing_input(ticker, output)`` from its own missing-input
branch and the panel drops those rows, while a REAL 0.0 score is kept.

Scoring never calls the hook, so the aggregated final scores are unchanged:
``test_final_scores_never_depend_on_the_hook`` proves it.

docs/known_issues/ic_panel_placeholder_scores_2026_11.md
"""
from __future__ import annotations

import math
from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from dto_models import MacroEconomicDTO
from settings import settings
from signals import dynamic_weights as dw
from signals.base import SignalContext, SignalModule, SignalOutput
from signals.registry import global_registry

MACRO = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)


def _mod(name: str) -> SignalModule:
    return global_registry.get(name)


def _bare(macro=MACRO) -> SignalContext:
    return SignalContext(bar=None, fundamentals=None, macro=macro)


def _ctx(**fields) -> SignalContext:
    ctx = _bare()
    for k, v in fields.items():
        setattr(ctx, k, v)
    return ctx


def _vec(name: str, df: pd.DataFrame, ctx: SignalContext | None = None) -> dict:
    """{ticker: SignalOutput} from the module's own vectorized path."""
    out = _mod(name).compute_vectorized(df, ctx or _ctx())
    return {
        t: SignalOutput(score=float(r["score"]), confidence=float(r["confidence"]),
                        explanation=str(r["explanation"]))
        for t, r in out.iterrows()
    }


# ---------------------------------------------------------------------------
# Per-module: the module's own placeholder is flagged, a real 0.0 is not
# ---------------------------------------------------------------------------
def test_macro_regime_no_macro_is_placeholder_real_zero_is_not():
    m = _mod("macro_regime")
    row = pd.Series({"Symbol": "AAA", "sector": "Technology"})
    placeholder = m.compute(row, _bare(None))
    neutral = SimpleNamespace(market_regime="NEUTRAL", killSwitch=False)
    real = m.compute(row, _bare(neutral))  # NEUTRAL regime: a measured 0
    assert placeholder.score == 0.0 and real.score == 0.0
    assert m.is_missing_input("AAA", placeholder) is True
    assert m.is_missing_input("AAA", real) is False


def test_timeseries_momentum_missing_inputs_is_placeholder():
    df = pd.DataFrame({"ROC_12M": [np.nan, settings.RISK_FREE_RATE], "GARCH_Vol": [0.2, 0.2]},
                      index=["MISS", "ZERO"])
    outs = _vec("timeseries_momentum", df)
    assert outs["MISS"].score == 0.0 and outs["ZERO"].score == 0.0
    m = _mod("timeseries_momentum")
    assert m.is_missing_input("MISS", outs["MISS"]) is True
    assert m.is_missing_input("ZERO", outs["ZERO"]) is False  # ROC == rf: a real 0
    scalar = m.compute(pd.Series({"ROC_12M": np.nan, "GARCH_Vol": 0.2}), _ctx())
    assert m.is_missing_input("MISS", scalar) is True


def test_rsi2_nan_inputs_is_placeholder_downtrend_zero_is_not():
    df = pd.DataFrame({"Close": [np.nan, 10.0], "RSI_2": [5.0, 5.0], "SMA_5": [11.0, 11.0],
                       "SMA_200": [9.0, 12.0]}, index=["MISS", "DOWN"])
    outs = _vec("rsi2_mean_reversion", df)
    m = _mod("rsi2_mean_reversion")
    assert outs["DOWN"].score == 0.0
    assert m.is_missing_input("MISS", outs["MISS"]) is True
    assert m.is_missing_input("DOWN", outs["DOWN"]) is False


@pytest.mark.parametrize("name,attr", [
    ("cross_sectional_momentum", "xsec_percentile_ranks"),
    ("sector_quality_rank", "sector_quality_ranks"),
])
def test_rank_modules_unavailable_is_placeholder_median_rank_is_not(name, attr):
    """confidence = |score| here, so a real median rank (score 0.0) ALSO has
    confidence 0.0: only the module's reason string tells them apart."""
    m = _mod(name)
    ctx = _ctx(**{attr: {"MID": 0.5}})
    real = m.compute(pd.Series({"Symbol": "MID", "sector": "Tech"}), ctx)
    placeholder = m.compute(pd.Series({"Symbol": "GONE", "sector": "Tech"}), ctx)
    assert real.score == 0.0 and real.confidence == 0.0
    assert placeholder.score == 0.0 and placeholder.confidence == 0.0
    assert m.is_missing_input("MID", real) is False
    assert m.is_missing_input("GONE", placeholder) is True


def test_multifactor_every_missing_branch_is_placeholder_zero_composite_is_not():
    m = _mod("multifactor")
    ctx = _ctx(multifactor_scores={
        "MICRO": {"excluded_microcap": True},
        "NAN": {"Multifactor_Composite": float("nan")},
        "ZERO": {"Multifactor_Composite": 0.0},
    })
    for t in ("ABSENT", "MICRO", "NAN"):
        out = m.compute(pd.Series({"Symbol": t}), ctx)
        assert out.score == 0.0 and m.is_missing_input(t, out) is True, t
    real = m.compute(pd.Series({"Symbol": "ZERO"}), ctx)
    assert real.score == 0.0 and m.is_missing_input("ZERO", real) is False


def test_graham_not_reported_is_placeholder():
    df = pd.DataFrame({"current_price": [10.0, 10.0], "graham_number": [np.nan, 0.0]},
                      index=["MISS", "NOGR"])
    outs = _vec("graham_value", df)
    m = _mod("graham_value")
    assert outs["MISS"].score == 0.0
    assert m.is_missing_input("MISS", outs["MISS"]) is True
    assert m.is_missing_input("NOGR", outs["NOGR"]) is False


def test_dividend_not_reported_is_placeholder_non_payer_zero_is_not():
    df = pd.DataFrame({"dividend_yield": [np.nan, 0.02, 0.0],
                       "is_dividend_sustainable": [True, np.nan, True]},
                      index=["NOYLD", "NOSUST", "NONPAY"])
    outs = _vec("dividend_quality", df)
    m = _mod("dividend_quality")
    assert all(o.score == 0.0 for o in outs.values())
    assert m.is_missing_input("NOYLD", outs["NOYLD"]) is True
    assert m.is_missing_input("NOSUST", outs["NOSUST"]) is True
    assert m.is_missing_input("NONPAY", outs["NONPAY"]) is False  # measured 0% yield


def test_forecast_alignment_no_usable_forecast_is_placeholder():
    df = pd.DataFrame({"current_price": [10.0, 10.0], "forecast_price": [np.nan, 12.0]},
                      index=["MISS", "UP"])
    outs = _vec("forecast_alignment", df)
    m = _mod("forecast_alignment")
    assert outs["MISS"].score == 0.0
    assert m.is_missing_input("MISS", outs["MISS"]) is True
    assert m.is_missing_input("UP", outs["UP"]) is False


def test_lgbm_neutral_fallback_is_placeholder_real_median_prediction_is_not(monkeypatch):
    import ml.feature_engineering as fe
    import ml.lgbm_ranker as ml_lgbm
    from signals.lgbm_ranker import LGBMRankerSignal

    universe = pd.DataFrame(index=["AAA", "BBB"], data={"Close": [1.0, 2.0]})
    sig = LGBMRankerSignal()

    # Not deployable (the shipped default): every ticker is the 0.5 fallback.
    monkeypatch.setattr("signals.lgbm_ranker._registry_deployable", lambda: False)
    ctx = _ctx()
    sig.pre_compute(universe, ctx)
    out = sig.compute(pd.Series({"Symbol": "AAA"}), ctx)
    assert out.score == 0.0 and sig.is_missing_input("AAA", out) is True

    # A real model that predicts exactly the median for AAA: a real 0.0.
    class _Model:
        def predict_score(self, feat_df):
            return pd.Series({"AAA": 0.5, "BBB": float("nan")})

    monkeypatch.setattr("signals.lgbm_ranker._registry_deployable", lambda: True)
    monkeypatch.setattr(ml_lgbm.LGBMCrossSectionalRanker, "load_latest",
                        staticmethod(lambda *a, **k: _Model()))
    monkeypatch.setattr(fe, "build_pit_feature_matrix",
                        lambda *a, **k: pd.DataFrame(index=["AAA", "BBB"]))
    ctx = _ctx()
    sig.pre_compute(universe, ctx)
    real = sig.compute(pd.Series({"Symbol": "AAA"}), ctx)
    nan_rank = sig.compute(pd.Series({"Symbol": "BBB"}), ctx)
    assert real.score == 0.0 and sig.is_missing_input("AAA", real) is False
    assert nan_rank.score == 0.0 and sig.is_missing_input("BBB", nan_rank) is True
    # A ticker the model never saw falls back to 0.5 too.
    assert sig.is_missing_input("ZZZ", sig.compute(pd.Series({"Symbol": "ZZZ"}), ctx)) is True


def test_news_catalyst_neither_input_measured_is_placeholder():
    from signals.news_catalyst import NewsCatalystSignal

    sig = NewsCatalystSignal()
    sig._news_scores = {"AAA": 0.0, "BBB": 0.0}
    sig._news_archive_scores = {"AAA": float("nan"), "BBB": 0.0}  # BBB: real neutral headlines
    sig._sentiment_credibility = {}
    sig._earnings_dt = {}
    a = sig.compute(pd.Series({"Symbol": "AAA"}), _ctx())
    b = sig.compute(pd.Series({"Symbol": "BBB"}), _ctx())
    assert a.score == 0.0 and b.score == 0.0
    assert sig.is_missing_input("AAA", a) is True
    assert sig.is_missing_input("BBB", b) is False
    sig._sentiment_credibility = {"AAA": {"credibility_weighted_sentiment": 0.0}}
    assert sig.is_missing_input("AAA", sig.compute(pd.Series({"Symbol": "AAA"}), _ctx())) is False


def test_default_hook_keeps_the_row():
    class _M(SignalModule):
        name = "plain"

        def compute(self, row, context):
            return SignalOutput(score=0.0, confidence=0.0, explanation="")

    assert _M().is_missing_input("X", SignalOutput(0.0, 0.0, "")) is False


# ---------------------------------------------------------------------------
# The panel write: placeholder dropped, real 0.0 kept
# ---------------------------------------------------------------------------
@pytest.fixture()
def _iso(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(dw, "is_trading_day", lambda d: True)
    monkeypatch.setattr(global_registry, "last_pre_compute_skipped", frozenset())
    yield


def test_panel_drops_placeholder_rows_and_keeps_real_zero(_iso):
    from data.signal_score_panel_store import SignalScorePanelStore
    from pipeline import production_steps as ps

    xsec = _mod("cross_sectional_momentum")
    ctx = _ctx(xsec_percentile_ranks={"REAL": 0.5, "HIGH": 1.0})
    vec = {}
    for t in ("REAL", "HIGH", "GONE"):
        outs = {"cross_sectional_momentum": xsec.compute(pd.Series({"Symbol": t}), ctx),
                "macro_regime": _mod("macro_regime").compute(
                    pd.Series({"Symbol": t, "sector": "Tech"}), _bare(None))}
        vec[t] = (50.0, [], [], [], outs, 1.0)

    rows = ps._module_score_rows(vec)
    assert sorted(rows) == [("HIGH", "cross_sectional_momentum", 1.0),
                            ("REAL", "cross_sectional_momentum", 0.0)]

    ps._publish_dynamic_signal_weights(
        SimpleNamespace(context_extras={}, dashboard_df=pd.DataFrame({"Symbol": ["X"]}),
                        macro_dto=MACRO),
        SimpleNamespace(last_effective_weights=None), None,
        vectorized_results=vec, write_panel=True)
    panel = SignalScorePanelStore().read_panel()
    got = sorted(zip(panel["symbol"], panel["module"], panel["raw_score"]))
    assert got == [("HIGH", "cross_sectional_momentum", 1.0),
                   ("REAL", "cross_sectional_momentum", 0.0)]


def test_a_raising_hook_drops_the_row_and_never_raises(_iso, monkeypatch):
    from pipeline import production_steps as ps

    def _boom(self, ticker, output):
        raise RuntimeError("hook broke")

    monkeypatch.setattr(type(_mod("rsi_extremes")), "is_missing_input", _boom)
    vec = {"X": (50.0, [], [], [], {
        "rsi_extremes": SignalOutput(score=0.4, confidence=1.0, explanation=""),
        "macd_momentum": SignalOutput(score=0.2, confidence=1.0, explanation=""),
    }, 1.0)}
    assert ps._module_score_rows(vec) == [("X", "macd_momentum", 0.2)]


# ---------------------------------------------------------------------------
# Final scores are bit-identical: scoring never consults the hook
# ---------------------------------------------------------------------------
def _universe() -> pd.DataFrame:
    rows = {
        "AAA": dict(current_price=100.0, forecast_price=104.0, trend_strength=70.0, macd_line=1.2,
                    macd_signal=0.8, aroon_osc=60.0, rsi=55.0, relative_strength=0.05,
                    GARCH_Vol=0.22, garch_vol=0.22, ROC_12M=0.18, SMA_200=90.0, RSI_2=40.0,
                    SMA_5=99.0, Close=100.0, graham_number=120.0, dividend_yield=0.02,
                    is_dividend_sustainable=True, sector="Technology"),
        "BBB": dict(current_price=50.0, forecast_price=np.nan, trend_strength=30.0, macd_line=-0.5,
                    macd_signal=0.1, aroon_osc=-40.0, rsi=28.0, relative_strength=-0.04,
                    GARCH_Vol=np.nan, garch_vol=np.nan, ROC_12M=np.nan, SMA_200=55.0, RSI_2=np.nan,
                    SMA_5=51.0, Close=50.0, graham_number=np.nan, dividend_yield=np.nan,
                    is_dividend_sustainable=np.nan, sector="Unknown"),
        "CCC": dict(current_price=20.0, forecast_price=20.5, trend_strength=55.0, macd_line=0.1,
                    macd_signal=0.1, aroon_osc=10.0, rsi=72.0, relative_strength=0.0,
                    GARCH_Vol=0.18, garch_vol=0.18, ROC_12M=0.02, SMA_200=19.0, RSI_2=90.0,
                    SMA_5=19.8, Close=20.0, graham_number=10.0, dividend_yield=0.0,
                    is_dividend_sustainable=True, sector="Healthcare"),
    }
    df = pd.DataFrame.from_dict(rows, orient="index")
    df["Symbol"] = df.index
    return df


def _score_once() -> tuple:
    from signals.aggregator import SignalAggregator

    ctx = _bare()
    ctx.xsec_percentile_ranks = {"AAA": 1.0, "CCC": 0.5}
    ctx.multifactor_scores = {"AAA": {"Multifactor_Composite": 0.4}}
    ctx.lgbm_scores = {"AAA": 0.5, "BBB": 0.5, "CCC": 0.5}
    res = SignalAggregator(registry=global_registry).aggregate_vectorized(_universe(), ctx)
    return res


def _fingerprint(res) -> list:
    out = []
    for ticker, r in sorted(res.items()):
        outs = r[4]
        out.append((ticker, repr(r[0]), [str(x) for x in r[1:4]], repr(r[5]),
                    sorted((n, repr(o.score), repr(o.confidence), o.explanation)
                           for n, o in outs.items())))
    return out


def test_final_scores_never_depend_on_the_hook(monkeypatch):
    """Score every module with the hook replaced by one that raises: if any
    scoring path called it the run would fail; the final scores and every
    per-module output are identical to the normal run."""
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False, raising=False)
    baseline = _fingerprint(_score_once())

    def _boom(self, ticker, output):
        raise AssertionError("scoring must never call is_missing_input")

    for module in global_registry.get_all().values():
        monkeypatch.setattr(type(module), "is_missing_input", _boom)
    monkeypatch.setattr(SignalModule, "is_missing_input", _boom)
    assert _fingerprint(_score_once()) == baseline
    assert all(math.isfinite(float(r[0])) for r in _score_once().values())


# ---------------------------------------------------------------------------
# The six threshold "points" modules (follow-up, 2026-11-25): missing input
# now carries a disclosure line, measured "no condition met" stays silent
# ---------------------------------------------------------------------------
_NAN = float("nan")

# (module, columns of a fully-missing row, columns of a measured row whose
# value meets no threshold -> a REAL 0.0)
_POINTS_CASES = [
    ("rsi_extremes", {"rsi": _NAN}, {"rsi": 50.0}),
    ("relative_strength", {"relative_strength": _NAN}, None),  # every measured RS scores +-1
    ("macd_momentum", {"aroon_osc": _NAN, "macd_line": 1.0, "macd_signal": 0.5}, None),
    ("macd_momentum", {"aroon_osc": 60.0, "macd_line": _NAN, "macd_signal": 0.5}, None),
    ("aroon_trend", {"aroon_osc": _NAN, "trend_strength": _NAN}, None),  # every measured trend scores
    ("sortino_drawdown", {"sortino_ratio": _NAN, "max_drawdown": _NAN},
     {"sortino_ratio": 1.0, "max_drawdown": -0.1}),
    ("edge_garch", {"edge_ratio": _NAN, "garch_vol": _NAN},
     {"edge_ratio": 1.0, "garch_vol": 0.2}),
]


@pytest.mark.parametrize("name,missing,real", _POINTS_CASES)
def test_points_module_missing_input_is_placeholder_both_paths(name, missing, real):
    m = _mod(name)
    rows = {"MISS": missing}
    if real is not None:
        rows["REAL"] = real
    df = pd.DataFrame.from_dict(rows, orient="index")
    vec = _vec(name, df)
    for ticker, cols in rows.items():
        scalar = m.compute(pd.Series(cols), _ctx())
        # Both scoring paths agree on score and explanation.
        assert scalar.score == vec[ticker].score == 0.0, (name, ticker)
        assert scalar.explanation == vec[ticker].explanation, (name, ticker)
        assert m.is_missing_input(ticker, vec[ticker]) is (ticker == "MISS"), (name, ticker)
        assert m.is_missing_input(ticker, scalar) is (ticker == "MISS"), (name, ticker)


@pytest.mark.parametrize("name,cols", [
    ("sortino_drawdown", {"sortino_ratio": 1.0, "max_drawdown": _NAN}),  # one input measured
    ("edge_garch", {"edge_ratio": _NAN, "garch_vol": 0.2}),
    ("macd_momentum", {"aroon_osc": 60.0, "macd_line": 1.0, "macd_signal": 1.0}),  # measured bearish
])
def test_points_module_partial_or_measured_input_is_kept(name, cols):
    m = _mod(name)
    out = _vec(name, pd.DataFrame([cols], index=["X"]))["X"]
    assert m.is_missing_input("X", out) is False


@pytest.mark.parametrize("name", ["rsi_extremes", "relative_strength", "macd_momentum",
                                  "aroon_trend", "sortino_drawdown", "edge_garch"])
def test_points_module_absent_columns_are_placeholders(name):
    """A universe frame without the module's columns at all: every row is a
    placeholder (sortino_drawdown used to read an absent column as 0.0)."""
    m = _mod(name)
    df = pd.DataFrame({"Close": [1.0, 2.0]}, index=["A", "B"])
    if name == "aroon_trend":
        df["trend_strength"] = _NAN  # its required feature, all missing
    if name == "macd_momentum":
        df["macd_line"] = 1.0
        df["macd_signal"] = 0.5
    outs = _vec(name, df)
    assert all(o.score == 0.0 for o in outs.values())
    assert all(m.is_missing_input(t, o) for t, o in outs.items())


# ---------------------------------------------------------------------------
# graham_value / forecast_alignment with no usable current price (follow-up)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name,missing,real", [
    # positive Graham number, NaN price: neither comparison can fire
    ("graham_value", {"current_price": _NAN, "graham_number": 50.0},
     {"current_price": 40.0, "graham_number": 50.0}),
    ("forecast_alignment", {"current_price": _NAN, "forecast_price": 12.0},
     {"current_price": 10.0, "forecast_price": 12.0}),
    ("forecast_alignment", {"current_price": 0.0, "forecast_price": 12.0}, None),
])
def test_no_usable_price_is_placeholder_both_paths(name, missing, real):
    m = _mod(name)
    rows = {"MISS": missing}
    if real is not None:
        rows["REAL"] = real
    df = pd.DataFrame.from_dict(rows, orient="index")
    vec = _vec(name, df)
    for ticker, cols in rows.items():
        scalar = m.compute(pd.Series(cols), _ctx(fundamentals=SimpleNamespace(
            graham_number=cols.get("graham_number"))))
        assert scalar.score == vec[ticker].score, (name, ticker)
        if ticker == "MISS":
            # The placeholder text is the same on both paths. (A REAL row's
            # text may differ in number formatting, e.g. graham's "$50.0" vs
            # "$50.00": pre-existing, not what this test checks.)
            assert scalar.explanation == vec[ticker].explanation, (name, ticker)
        assert m.is_missing_input(ticker, vec[ticker]) is (ticker == "MISS"), (name, ticker)
        assert m.is_missing_input(ticker, scalar) is (ticker == "MISS"), (name, ticker)
    assert vec["MISS"].score == 0.0


def test_forecast_alignment_absent_price_columns_are_placeholders():
    """Both columns absent: every row is a placeholder (the vectorized path
    used to read them as a fabricated 0.0, which was silently excluded)."""
    m = _mod("forecast_alignment")
    outs = _vec("forecast_alignment", pd.DataFrame({"x": [1, 2]}, index=["A", "B"]))
    assert all(o.score == 0.0 for o in outs.values())
    assert all(m.is_missing_input(t, o) for t, o in outs.items())


def test_graham_nan_price_with_no_or_nonpositive_graham_keeps_existing_marker():
    """Price missing doesn't hide the existing branches: no Graham number stays
    UNAVAILABLE (placeholder), a measured non-positive one stays -5 (real)."""
    from signals.graham_value import UNAVAILABLE_EXPLANATION

    m = _mod("graham_value")
    df = pd.DataFrame({"current_price": [_NAN, _NAN], "graham_number": [_NAN, 0.0]},
                      index=["NOGR", "ZERO"])
    outs = _vec("graham_value", df)
    assert outs["NOGR"].explanation == UNAVAILABLE_EXPLANATION
    assert m.is_missing_input("NOGR", outs["NOGR"]) is True
    assert outs["ZERO"].score == pytest.approx(-5.0 / 15.0)
    assert m.is_missing_input("ZERO", outs["ZERO"]) is False
