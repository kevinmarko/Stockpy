"""tests/test_aggregator_nan_guard.py

Non-finite guard in ``signals/aggregator.py`` (plan
``.claude/scoring_parity_and_input_defaults_implementation_plan.md``, Phase 0
item 1).

Before the guard, a module returning a NaN score made the per-ticker
``aggregate()`` return 100 (``max(0, min(100, nan))`` -- a STRONG BUY made of a
missing value) and made the batch ``aggregate_vectorized()`` return NaN, which
``StrategyEngine``'s ``int(round(nan))`` raised on (ticker dead-lettered). Now a
module whose ``score x weight`` is not finite contributes exactly 0 (no
renormalization: the aggregator is ``50 + sum(score x weight)``), is reported as
``"<module>: score unavailable (...)"`` in the ticker's warnings, and is listed
in ``SignalAggregator.last_unavailable_scores``.

Pinned here:

* both paths, NaN / None / +-inf scores and a non-finite weight: contribution
  0, finite final score, the same warnings on both paths;
* ``StrategyEngine.evaluate_security`` with a NaN-carrying precomputed tuple
  scores instead of raising;
* a non-finite meta-label probability is 1.0 on both paths (it used to be
  log(1e-9) on the per-ticker path for a registered labeler);
* **no decision change**: on realistic multi-symbol frames -- including the
  ``vec_df`` the real ``StrategyEvalStep`` builds on the production-shaped
  fixture, with and without SPY -- every output of both paths is identical to
  a frozen copy of the pre-guard arithmetic (``_legacy_*`` below).
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Dict, List

import numpy as np
import pandas as pd
import pytest

import signals.aggregator as agg_mod
from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from settings import settings
from signals import SignalAggregator, global_registry
from signals.base import SignalContext, SignalModule, SignalOutput
from signals.registry import SignalRegistry

from tests._offline_network_guard import block_external_network  # noqa: F401  (fixture)

# Hermetic: this module reaches SEC EDGAR / Yahoo / Wikipedia only by accident (see
# tests/_offline_network_guard.py); fail those calls like a blocked network does.
pytestmark = pytest.mark.usefixtures("block_external_network")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _ctx(**kw) -> SignalContext:
    bar = MarketBarDTO(datetime(2026, 11, 13), "T", 100.0, 101.0, 99.0, 100.0, 1_000_000)
    fund = FundamentalDataDTO(ticker="T", pe_ratio=None, pb_ratio=None, dividend_yield=0.0,
                              book_value=0.0, eps_trailing=0.0, dividend_growth_rate=0.0,
                              payout_ratio=0.0, sector="Technology", company_name="T")
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)
    return SignalContext(bar=bar, fundamentals=fund, macro=macro, **kw)


class _Const(SignalModule):
    """Scores ``scores[ticker]`` (default ``default``)."""

    required_features: List[str] = []

    def __init__(self, name, default=0.0, scores=None, meta=1.0):
        self.name = name
        self._default = default
        self._scores = scores or {}
        self._meta = meta

    def compute(self, row, context):
        score = self._scores.get(row.get("Symbol"), self._default)
        return SignalOutput(score=score, confidence=1.0,
                            explanation=f"{self.name} says {score}", meta_label_proba=self._meta)


def _aggregator(*modules, weights) -> SignalAggregator:
    reg = SignalRegistry()
    for m in modules:
        reg.register(m)
    return SignalAggregator(reg, weights=weights)


def _universe(*symbols) -> pd.DataFrame:
    return pd.DataFrame({"Symbol": list(symbols), "ticker": list(symbols)}, index=list(symbols))


@pytest.fixture(autouse=True)
def _no_disabled_modules(monkeypatch):
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {})


# ---------------------------------------------------------------------------
# Targeted non-finite tests, both paths
# ---------------------------------------------------------------------------

BAD_SCORES = [float("nan"), None, float("inf"), float("-inf"), np.float64("nan")]


@pytest.mark.parametrize("bad", BAD_SCORES, ids=["nan", "None", "inf", "-inf", "np_nan"])
def test_row_path_non_finite_score_contributes_zero_not_strong_buy(bad):
    agg = _aggregator(_Const("good", 0.5), _Const("broken", bad), weights={"good": 10.0, "broken": 20.0})
    final, score_log, warnings, details, outputs, meta = agg.aggregate(_universe("T").loc["T"], _ctx())

    assert final == 55.0  # 50 + 0.5*10; the broken module adds 0, never 100
    assert math.isfinite(final)
    assert any(w.startswith("broken: score unavailable") for w in warnings)
    assert agg.last_unavailable_scores == {"T": ["broken"]}
    assert meta == 1.0
    # The raw (non-finite) output is kept for introspection, never rewritten.
    assert outputs["broken"].score is bad


@pytest.mark.parametrize("bad", BAD_SCORES, ids=["nan", "None", "inf", "-inf", "np_nan"])
def test_vectorized_path_non_finite_score_is_finite_and_matches_row_path(bad):
    agg = _aggregator(
        _Const("good", 0.5, scores={"B": -0.5}),
        _Const("broken", 0.25, scores={"B": bad}),
        weights={"good": 10.0, "broken": 20.0},
    )
    uni = _universe("A", "B", "C")
    vec = agg.aggregate_vectorized(uni, _ctx())
    assert agg.last_unavailable_scores == {"B": ["broken"]}

    assert vec["A"][0] == 60.0  # 50 + 5 + 5
    assert vec["B"][0] == 45.0  # 50 - 5 + 0 (broken excluded)
    for t in ("A", "B", "C"):
        row_res = agg.aggregate(uni.loc[t], _ctx())
        assert math.isfinite(vec[t][0])
        assert vec[t][0] == row_res[0]
        assert vec[t][1:4] == row_res[1:4]  # score_log, warnings, details identical
        assert vec[t][5] == row_res[5]
    assert any(w.startswith("broken: score unavailable") for w in vec["B"][2])
    assert not any("score unavailable" in w for w in vec["A"][2])


def test_non_finite_weight_is_excluded_on_both_paths():
    agg = _aggregator(_Const("good", 0.5), _Const("odd", 1.0),
                      weights={"good": 10.0, "odd": float("nan")})
    uni = _universe("T")
    assert agg.aggregate(uni.loc["T"], _ctx())[0] == 55.0
    assert agg.aggregate_vectorized(uni, _ctx())["T"][0] == 55.0
    assert agg.last_unavailable_scores == {"T": ["odd"]}


def test_all_modules_non_finite_scores_neutral_50_with_every_module_reported():
    agg = _aggregator(_Const("a", float("nan")), _Const("b", None), weights={"a": 10.0, "b": 10.0})
    uni = _universe("T")
    final, _, warnings, *_ = agg.aggregate(uni.loc["T"], _ctx())
    assert final == 50.0
    assert sum(agg_mod.SCORE_UNAVAILABLE_TEXT in w for w in warnings) == 2
    assert agg.aggregate_vectorized(uni, _ctx())["T"][0] == 50.0
    assert sorted(agg.last_unavailable_scores["T"]) == ["a", "b"]


def test_last_unavailable_scores_resets_between_calls():
    agg = _aggregator(_Const("broken", float("nan")), weights={"broken": 10.0})
    agg.aggregate(_universe("T").loc["T"], _ctx())
    assert agg.last_unavailable_scores == {"T": ["broken"]}
    agg2 = _aggregator(_Const("ok", 0.1), weights={"ok": 10.0})
    agg2.aggregate(_universe("T").loc["T"], _ctx())
    assert agg2.last_unavailable_scores == {}


def test_strategy_engine_scores_a_nan_carrying_vectorized_tuple_instead_of_raising():
    from strategy_engine import StrategyEngine
    from transactions_store import TransactionsStore

    agg = _aggregator(_Const("good", 0.5), _Const("broken", float("nan")),
                      weights={"good": 10.0, "broken": 20.0})
    tup = agg.aggregate_vectorized(_universe("T"), _ctx())["T"]
    se = StrategyEngine(transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))
    out = se.evaluate_security(
        bar=MarketBarDTO(datetime(2026, 11, 13), "T", 100.0, 101.0, 99.0, 100.0, 1_000_000),
        fundamentals=_ctx().fundamentals, macro=_ctx().macro, forecast_price=101.0,
        trend_strength=60.0, precomputed_signal_tuple=tup,
    )
    assert out["Score"] == 55  # int(round(55.0)), no ValueError from a NaN
    assert out["Action Signal"] == "BUY"


# ---------------------------------------------------------------------------
# Meta-label probability
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [float("nan"), None, float("-inf")], ids=["nan", "None", "-inf"])
def test_non_finite_placeholder_meta_label_is_one_on_both_paths(bad):
    agg = _aggregator(_Const("good", 0.5, meta=0.81), _Const("broken", 0.0, meta=bad),
                      weights={"good": 10.0, "broken": 10.0})
    uni = _universe("T")
    row_meta = agg.aggregate(uni.loc["T"], _ctx())[5]
    vec_meta = agg.aggregate_vectorized(uni, _ctx())["T"][5]
    expected = math.exp((math.log(0.81) + math.log(1.0)) / 2)
    assert row_meta == pytest.approx(expected, abs=1e-15)
    assert vec_meta == pytest.approx(expected, abs=1e-15)


class _NaNLabeler:
    def predict_proba(self, df):
        return pd.Series(np.nan, index=df.index)


class _FakeMetaRegistry:
    def __init__(self):
        self._labelers = {"good": _NaNLabeler()}

    def has(self, name):
        return name in self._labelers

    def get_proba(self, name, feat_row):
        return float("nan")


def test_registered_meta_labeler_returning_nan_is_unmeasured_on_both_paths(monkeypatch):
    # Operator decision (2026-11): a REGISTERED meta-labeler that gives no
    # usable probability leaves the composite unmeasured (NaN) so the new
    # entry is sized at 0. It was 1.0 (which bypassed the hard gate), and
    # before that exp(log(1e-9)) on the row path.
    monkeypatch.setattr(agg_mod, "_get_meta_registry", lambda: _FakeMetaRegistry())
    agg = _aggregator(_Const("good", 0.5), weights={"good": 10.0})
    uni = _universe("T")
    row = agg.aggregate(uni.loc["T"], _ctx())
    vec = agg.aggregate_vectorized(uni, _ctx())["T"]
    assert math.isnan(row[5]) and math.isnan(vec[5])
    assert any("registered meta-labeler gave no usable probability" in w for w in row[2])
    assert row[2] == vec[2]


class _RaisingLabeler:
    def predict_proba(self, df):
        raise RuntimeError("model file corrupt")


class _RaisingMetaRegistry:
    def __init__(self):
        self._labelers = {"good": _RaisingLabeler()}

    def has(self, name):
        return name in self._labelers

    def get_proba(self, name, feat_row):
        raise RuntimeError("model file corrupt")


def test_registered_meta_labeler_raising_is_unmeasured_on_both_paths(monkeypatch):
    monkeypatch.setattr(agg_mod, "_get_meta_registry", lambda: _RaisingMetaRegistry())
    agg = _aggregator(_Const("good", 0.5), weights={"good": 10.0})
    uni = _universe("T")
    row = agg.aggregate(uni.loc["T"], _ctx())
    vec = agg.aggregate_vectorized(uni, _ctx())["T"]
    assert math.isnan(row[5]) and math.isnan(vec[5])
    assert row[2] == vec[2]


class _LowConfidenceLabeler:
    def predict_proba(self, df):
        return pd.Series(0.1, index=df.index)


class _GateAndFailRegistry:
    """One module's labeler fails, another's hard-gates: the gate (0.0) wins."""

    def __init__(self):
        self._labelers = {"good": _NaNLabeler(), "bad": _LowConfidenceLabeler()}

    def has(self, name):
        return name in self._labelers

    def get_proba(self, name, feat_row):
        return float("nan") if name == "good" else 0.1


def test_hard_gate_wins_over_unmeasured(monkeypatch):
    monkeypatch.setattr(agg_mod, "_get_meta_registry", lambda: _GateAndFailRegistry())
    agg = _aggregator(_Const("good", 0.5), _Const("bad", 0.5), weights={"good": 1.0, "bad": 1.0})
    uni = _universe("T")
    assert agg.aggregate(uni.loc["T"], _ctx())[5] == 0.0
    assert agg.aggregate_vectorized(uni, _ctx())["T"][5] == 0.0


def test_unregistered_module_keeps_placeholder_one(monkeypatch):
    # No MetaLabeler registered for the module: today's documented behaviour
    # (no meta gate, composite 1.0) is unchanged.
    class _Empty:
        _labelers: dict = {}

        def has(self, name):
            return False

    monkeypatch.setattr(agg_mod, "_get_meta_registry", lambda: _Empty())
    agg = _aggregator(_Const("good", 0.5), weights={"good": 10.0})
    uni = _universe("T")
    assert agg.aggregate(uni.loc["T"], _ctx())[5] == 1.0
    assert agg.aggregate_vectorized(uni, _ctx())["T"][5] == 1.0


# ---------------------------------------------------------------------------
# No decision change: frozen copy of the pre-guard arithmetic
# ---------------------------------------------------------------------------

def _parse(expl, score_log, warnings, details):
    if expl:
        for line in expl.strip().split("\n"):
            line = line.strip()
            if line.startswith("WARNING:"):
                warnings.append(line[len("WARNING:"):].strip())
            elif line.startswith("DETAIL:"):
                details.append(line[len("DETAIL:"):].strip())
            else:
                score_log.append(line)


def _legacy_aggregate(agg: SignalAggregator, row, context):
    """signals/aggregator.py::aggregate before the guard (HEAD 8efd2638)."""
    weights = agg_mod.resolve_regime_weights(
        getattr(context.macro, "market_regime", ""), settings.REGIME_SIGNAL_WEIGHTS, agg.weights)
    outputs = agg.registry.compute_all(row, context)
    score, score_log, warnings, details = 50.0, [], [], []
    meta_log_sum, n, gate = 0.0, 0, False
    reg = agg_mod._get_meta_registry()
    for name, output in outputs.items():
        if name in settings.DISABLED_SIGNAL_MODULES:
            continue
        if not agg.registry.get(name).is_active_in_regime(context.macro):
            continue
        score += output.score * weights.get(name, 0.0)
        if reg.has(name):
            feat = pd.DataFrame([row.to_dict()])
            feat["primary_score"] = output.score
            mlp = reg.get_proba(name, feat)
            if mlp < settings.META_LABEL_MIN_CONFIDENCE:
                gate, mlp = True, 0.0
        else:
            mlp = max(1e-9, min(1.0, float(output.meta_label_proba)))
        if not gate:
            meta_log_sum += math.log(max(1e-9, mlp))
        n += 1
        _parse(output.explanation, score_log, warnings, details)
    meta = 0.0 if gate else (math.exp(meta_log_sum / n) if n else 1.0)
    return max(0.0, min(100.0, score)), score_log, warnings, details, outputs, meta


def _legacy_aggregate_vectorized(agg: SignalAggregator, df: pd.DataFrame, context):
    """signals/aggregator.py::aggregate_vectorized before the guard (no meta
    labeler registered -- the deployed state: every meta_labeler_* in
    ml/registry.yaml is deployable: false)."""
    weights = agg_mod.resolve_regime_weights(
        getattr(context.macro, "market_regime", ""), settings.REGIME_SIGNAL_WEIGHTS, agg.weights)
    outputs = agg.registry.compute_all_vectorized(df, context)
    final = pd.Series(50.0, index=df.index)
    logs = {t: ([], [], []) for t in df.index}
    clamped = {}
    for name, out in outputs.items():
        gated = (name in settings.DISABLED_SIGNAL_MODULES
                 or not agg.registry.get(name).is_active_in_regime(context.macro))
        mlp_raw = out.get("meta_label_proba", pd.Series(1.0, index=df.index)).astype(float)
        if not gated:
            final += out["score"] * weights.get(name, 0.0)
            clamped[name] = mlp_raw.clip(lower=1e-9, upper=1.0)
            for t, expl in zip(out.index, out["explanation"]):
                _parse(str(expl), *logs[t])
    final = final.clip(lower=0.0, upper=100.0)
    if clamped:
        mdf = pd.DataFrame(clamped, index=df.index)
        gate = (mdf < settings.META_LABEL_MIN_CONFIDENCE).any(axis=1)
        comp = pd.Series(np.where(gate, 0.0, np.exp(np.log(mdf).sum(axis=1) / len(clamped))), index=df.index)
    else:
        comp = pd.Series(1.0, index=df.index)
    return {t: (float(final.at[t]), *logs[t], float(comp.at[t])) for t in df.index}


def _same_score(a, b) -> bool:
    return (a == b) or (isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b))


def _assert_identical_to_legacy(agg: SignalAggregator, df: pd.DataFrame, ctx: SignalContext):
    new_vec = agg.aggregate_vectorized(df, ctx)
    old_vec = _legacy_aggregate_vectorized(agg, df, ctx)
    assert agg.last_unavailable_scores == {}  # real modules: nothing excluded
    # Phase 2 (2026-11-17) added the core-input coverage floor AFTER the
    # guarded sum: a floored ticker (e.g. the fixture's 20-bar MID once its
    # missing technicals stay NaN) is held at 50 with one leading
    # "HOLD (insufficient data)" line in score_log and warnings. Everything
    # else -- and the floored ticker's remaining lines -- must still be
    # bit-identical to the pre-guard arithmetic.
    floored = dict(agg.last_insufficient_data)

    def _strip(out, is_floored):
        if not is_floored:
            return out
        assert out[0] == agg_mod.INSUFFICIENT_DATA_SCORE
        assert out[1][0].startswith(agg_mod.INSUFFICIENT_DATA_TEXT)
        assert out[2][0] == out[1][0]
        return (None, out[1][1:], out[2][1:], *out[3:])

    for t in df.index:
        n, o = _strip(new_vec[t], t in floored), old_vec[t]
        if t not in floored:
            assert n[0] == o[0], (t, n[0], o[0])  # bit-identical final score
        assert (n[1], n[2], n[3]) == (o[1], o[2], o[3])
        assert n[5] == o[4]
        new_row = agg.aggregate(df.loc[t], ctx)
        assert (t in agg.last_insufficient_data) == (t in floored), t
        new_row = _strip(new_row, t in floored)
        old_row = _legacy_aggregate(agg, df.loc[t], ctx)
        if t not in floored:
            assert new_row[0] == old_row[0], (t, new_row[0], old_row[0])
        assert new_row[1:4] == old_row[1:4]
        assert new_row[5] == old_row[5]
        assert set(new_row[4]) == set(old_row[4])
        for name in new_row[4]:
            assert _same_score(new_row[4][name].score, old_row[4][name].score)


def _realistic_frame() -> pd.DataFrame:
    from tests.test_signal_module_contracts import _realistic_row

    base = _realistic_row()
    rows = {}
    variants = {
        "AAA": {},
        "BBB": {"aroon_osc": -70.0, "trend_strength": 20.0, "macd_line": -0.4, "macd_signal": 0.1,
                "rsi": 82.0, "relative_strength": -0.05, "ROC_12M": -0.3, "roc_12m": -0.3,
                "max_drawdown": -0.4, "RSI_2": 4.0, "garch_vol": 0.55, "GARCH_Vol": 0.55},
        "CCC": {"aroon_osc": 10.0, "rsi": 25.0, "sortino_ratio": 2.5, "edge_ratio": 1.4,
                "forecast_price": 90.0, "SMA_200": 120.0},
        "DDD": {"aroon_osc": float("nan"), "relative_strength": float("nan"),
                "macd_line": float("nan"), "macd_signal": float("nan"), "sector": "Financial Services"},
        "EEE": {"current_price": 50.0, "Close": 50.0, "SMA_5": 48.0, "RSI_2": 8.0},
    }
    for sym, over in variants.items():
        r = base.copy()
        r["Symbol"] = sym
        r["ticker"] = sym
        for k, v in over.items():
            r[k] = v
        rows[sym] = r
    return pd.DataFrame(rows).T.infer_objects()


@pytest.mark.parametrize("regime_kw", [
    dict(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0),
    dict(yield_curve_10y_2y=-0.8, high_yield_oas=7.5, inflation_rate=5.0, vix_value=38.0,
         sahm_rule_indicator=0.6),
], ids=["risk_on", "stressed"])
def test_real_modules_identical_to_pre_guard_arithmetic_on_realistic_frame(regime_kw):
    df = _realistic_frame()
    ctx = _ctx(xsec_percentile_ranks={"AAA": 0.9, "BBB": 0.1, "CCC": 0.5, "DDD": 0.3, "EEE": 0.7})
    ctx.macro = MacroEconomicDTO(**regime_kw)
    _assert_identical_to_legacy(SignalAggregator(global_registry), df, ctx)


@pytest.mark.parametrize("scenario", ["realistic", "spy_missing_short_history"])
def test_real_strategy_eval_frame_identical_to_pre_guard_arithmetic(monkeypatch, scenario):
    """The vec_df and SignalContext the real StrategyEvalStep builds on the
    production-shaped fixture (scripts/scoring_parity_diff.py), scored by the
    real registered modules."""
    from scripts import scoring_parity_diff as spd
    from transactions_store import TransactionsStore

    captured: Dict[str, object] = {}
    orig = SignalAggregator.aggregate_vectorized

    def _capture(self, df, ctx):
        captured["df"], captured["ctx"] = df.copy(), ctx
        return orig(self, df, ctx)

    monkeypatch.setattr(SignalAggregator, "aggregate_vectorized", _capture)
    inputs = spd.build_fixture_inputs(scenario)
    with spd.read_only_mode():
        res = spd.run_pipeline_path(inputs, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))
    monkeypatch.setattr(SignalAggregator, "aggregate_vectorized", orig)

    assert {res[s]["scoring_path"] for s in inputs.symbols} == {"vectorized"}
    _assert_identical_to_legacy(SignalAggregator(global_registry), captured["df"], captured["ctx"])
