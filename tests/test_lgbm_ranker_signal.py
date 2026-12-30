"""
InvestYo Quant Platform - LGBM Ranker SignalModule Tests
========================================================
Regression coverage for two latent bugs in ``signals/lgbm_ranker.py`` that
masked each other (the module was never registered, so its broken
``compute()`` was never exercised):

* **Bug A — never registered.** Every other signal module ends with
  ``global_registry.register(...)``; this one did not, so despite being
  imported in ``signals/__init__.py`` it never participated in aggregation and
  its ``settings.SIGNAL_WEIGHTS["lgbm_ranker"]`` weight was a dead key.
* **Bug B — invalid SignalOutput construction.** ``compute()`` passed ``name=``
  and ``weight=`` kwargs that do not exist on the ``SignalOutput`` dataclass
  (fields: ``score, confidence, explanation, meta_label_proba``); it would raise
  ``TypeError`` the instant it was called — which would have happened the moment
  a trained model was deployed and the module activated.

These tests pin: registration, registry/weights consistency, the rank→score
map, neutral behavior when a ticker has no rank (no fabricated exposure), and
that ``compute()`` returns a valid ``SignalOutput`` without raising.
"""

import dataclasses

import pandas as pd
import pytest

from signals.base import SignalContext, SignalModule, SignalOutput
from signals.registry import global_registry
from signals.lgbm_ranker import LGBMRankerSignal
from settings import settings


def _ctx_with_scores(scores: dict) -> SignalContext:
    """A SignalContext carrying only the lgbm_scores the ranker reads."""
    ctx = SignalContext.__new__(SignalContext)
    ctx.lgbm_scores = scores
    return ctx


# ---------------------------------------------------------------------------
# Bug A — registration
# ---------------------------------------------------------------------------
def test_lgbm_ranker_is_registered():
    names = set(global_registry.get_all().keys())
    assert "lgbm_ranker" in names, (
        "LGBMRankerSignal must auto-register (it ends signals/lgbm_ranker.py "
        "with global_registry.register(...))"
    )


def test_registry_and_weights_are_consistent():
    """No dead weight keys and no weightless modules — every registered module
    has a weight and every weight maps to a registered module."""
    reg = set(global_registry.get_all().keys())
    weights = set(settings.SIGNAL_WEIGHTS.keys())
    assert weights - reg == set(), f"dead weight keys with no module: {weights - reg}"
    assert reg - weights == set(), f"registered modules with no weight: {reg - weights}"


def test_lgbm_ranker_has_a_weight():
    # Checked against a freshly-constructed, .env-isolated Settings instance
    # (not the live `settings` singleton) since an operator may have
    # legitimately re-tuned SIGNAL_WEIGHTS via the Strategy Matrix tab -- a
    # valid deployment state, not a violation of the declared class default
    # this test is pinning down.
    from settings import Settings

    isolated_weights = Settings(_env_file=None).SIGNAL_WEIGHTS
    assert isolated_weights.get("lgbm_ranker") == pytest.approx(0.10)


# ---------------------------------------------------------------------------
# Bug B — SignalOutput construction must not raise, must be the right type
# ---------------------------------------------------------------------------
def test_compute_returns_valid_signal_output():
    out = LGBMRankerSignal().compute(pd.Series({"Symbol": "AAPL"}), _ctx_with_scores({"AAPL": 0.7}))
    assert isinstance(out, SignalOutput)
    # The fields the dataclass actually exposes — not the phantom name/weight.
    field_names = {f.name for f in dataclasses.fields(SignalOutput)}
    assert field_names == {"score", "confidence", "explanation", "meta_label_proba"}
    assert out.confidence == 1.0
    assert "rank" in out.explanation


def test_signal_output_rejects_phantom_kwargs():
    """Guard the exact regression: name=/weight= are NOT valid kwargs."""
    with pytest.raises(TypeError):
        SignalOutput(name="x", score=0.1, weight=0.1, explanation="e", confidence=1.0)


# ---------------------------------------------------------------------------
# rank → score mapping  (2*(rank-0.5), clipped to [-1, 1])
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("rank,expected", [
    (1.0, 1.0),
    (0.9, 0.8),
    (0.5, 0.0),
    (0.25, -0.5),
    (0.0, -1.0),
])
def test_rank_maps_to_score(rank, expected):
    out = LGBMRankerSignal().compute(pd.Series({"Symbol": "AAPL"}), _ctx_with_scores({"AAPL": rank}))
    assert out.score == pytest.approx(expected)


def test_missing_ticker_is_neutral_not_fabricated():
    """A ticker absent from lgbm_scores defaults to rank 0.5 → score 0.0
    (CONSTRAINT #4 — no fabricated exposure)."""
    out = LGBMRankerSignal().compute(pd.Series({"Symbol": "ZZZ"}), _ctx_with_scores({"AAPL": 0.9}))
    assert out.score == 0.0


def test_nan_rank_is_neutral():
    out = LGBMRankerSignal().compute(pd.Series({"Symbol": "AAPL"}), _ctx_with_scores({"AAPL": float("nan")}))
    assert out.score == 0.0


def test_score_clipped_to_unit_band():
    # Even a degenerate out-of-range rank can't push the score past ±1.
    out_hi = LGBMRankerSignal().compute(pd.Series({"Symbol": "A"}), _ctx_with_scores({"A": 5.0}))
    out_lo = LGBMRankerSignal().compute(pd.Series({"Symbol": "A"}), _ctx_with_scores({"A": -5.0}))
    assert out_hi.score == 1.0
    assert out_lo.score == -1.0


# ---------------------------------------------------------------------------
# ABC conformance
# ---------------------------------------------------------------------------
def test_abc_conformance():
    mod = LGBMRankerSignal()
    assert isinstance(mod, SignalModule)
    assert mod.name == "lgbm_ranker"


# ---------------------------------------------------------------------------
# pre_compute degrades to neutral when no model is available (default state)
# ---------------------------------------------------------------------------
@pytest.fixture
def deployable(monkeypatch):
    """Registry says lgbm_ranker is deployable (scoring-path tests)."""
    monkeypatch.setattr("signals.lgbm_ranker._registry_deployable", lambda: True)


def test_pre_compute_neutral_when_no_model(monkeypatch, deployable):
    """With no trained model (the documented default), pre_compute must leave
    lgbm_scores empty (no placeholder ranks: sweep P7) and never raise."""
    import ml.lgbm_ranker as ml_lgbm

    def _boom(*a, **k):
        raise FileNotFoundError("no model")

    monkeypatch.setattr(ml_lgbm.LGBMCrossSectionalRanker, "load_latest", staticmethod(_boom))

    universe = pd.DataFrame(index=["AAPL", "MSFT"], data={"Close": [1.0, 2.0]})
    ctx = SignalContext.__new__(SignalContext)
    ctx.macro = None
    LGBMRankerSignal().pre_compute(universe, ctx)

    assert ctx.lgbm_scores == {}
    # And the per-ticker compute therefore contributes exactly 0.0.
    out = LGBMRankerSignal().compute(pd.Series({"Symbol": "AAPL"}), ctx)
    assert out.score == 0.0


def test_pre_compute_neutral_and_never_predicts_when_not_deployable(monkeypatch):
    """A non-deployable registry entry -> neutral, no model load, no feature build, no predict."""
    import ml.feature_engineering as fe
    import ml.lgbm_ranker as ml_lgbm

    calls = []

    class _Model:
        def predict_score(self, feat_df):
            calls.append("predict")
            raise AssertionError("predict_score must not be called")

    monkeypatch.setattr(
        ml_lgbm.LGBMCrossSectionalRanker, "load_latest", staticmethod(lambda *a, **k: _Model())
    )
    monkeypatch.setattr(
        fe, "build_pit_feature_matrix", lambda *a, **k: calls.append("features")
    )
    monkeypatch.setattr(
        "ml.registry_io.load_registry",
        lambda *a, **k: {"models": {"lgbm_ranker": {"deployable": False}}},
    )

    universe = pd.DataFrame(index=["AAPL", "MSFT"], data={"Close": [1.0, 2.0]})
    ctx = SignalContext.__new__(SignalContext)
    ctx.macro = None
    LGBMRankerSignal().pre_compute(universe, ctx)

    assert calls == []
    assert ctx.lgbm_scores == {}
    assert LGBMRankerSignal().compute(pd.Series({"Symbol": "AAPL"}), ctx).score == 0.0


def test_pre_compute_fails_closed_when_registry_unreadable(monkeypatch):
    def _boom(*a, **k):
        raise OSError("registry gone")

    monkeypatch.setattr("ml.registry_io.load_registry", _boom)
    assert __import__("signals.lgbm_ranker", fromlist=["x"])._registry_deployable() is False


def test_pre_compute_scores_when_deployable(monkeypatch, deployable):
    import ml.feature_engineering as fe
    import ml.lgbm_ranker as ml_lgbm

    class _Model:
        def predict_score(self, feat_df):
            return pd.Series({"AAPL": 0.9, "MSFT": 0.1})

    monkeypatch.setattr(
        ml_lgbm.LGBMCrossSectionalRanker, "load_latest", staticmethod(lambda *a, **k: _Model())
    )
    monkeypatch.setattr(
        fe, "build_pit_feature_matrix", lambda *a, **k: pd.DataFrame(index=["AAPL", "MSFT"])
    )
    universe = pd.DataFrame(index=["AAPL", "MSFT"], data={"Close": [1.0, 2.0]})
    ctx = SignalContext.__new__(SignalContext)
    ctx.macro = None
    LGBMRankerSignal().pre_compute(universe, ctx)
    assert ctx.lgbm_scores == {"AAPL": 0.9, "MSFT": 0.1}


def test_pre_compute_empty_universe_is_noop():
    ctx = SignalContext.__new__(SignalContext)
    ctx.macro = None
    LGBMRankerSignal().pre_compute(pd.DataFrame(), ctx)
    assert ctx.lgbm_scores == {}



# ---------------------------------------------------------------------------
# predict_score normalisation: (rank - 1) / (N - 1), unbiased
# ---------------------------------------------------------------------------
class _FixedModel:
    """Stands in for the fitted LGBMRanker: returns preset raw scores."""

    def __init__(self, raw):
        self._raw = raw

    def predict(self, X):
        return list(self._raw)


def _ranker_with_raw(raw):
    from ml.lgbm_ranker import LGBMCrossSectionalRanker

    r = LGBMCrossSectionalRanker()
    r._model = _FixedModel(raw)
    r._feature_names = ["f"]
    return r


def test_predict_score_is_unbiased_hand_worked():
    """Raw model scores [0.3, -1.2, 2.0, 0.9] -> ranks 2, 1, 4, 3 ->
    (r-1)/3 = 1/3, 0, 1, 2/3 -> signal scores -1/3, -1, +1, +1/3 (mean 0).
    rank(pct=True) gave 0.5/0.25/1.0/0.75 -> 0/-0.5/+1/+0.5 (mean +0.25)."""
    X = pd.DataFrame({"f": [0.0] * 4}, index=["A", "B", "C", "D"])
    ranks = _ranker_with_raw([0.3, -1.2, 2.0, 0.9]).predict_score(X)
    assert ranks.to_dict() == pytest.approx({"A": 1 / 3, "B": 0.0, "C": 1.0, "D": 2 / 3}, abs=1e-12)
    ctx = _ctx_with_scores(ranks.to_dict())
    scores = [LGBMRankerSignal().compute(pd.Series({"Symbol": t}), ctx).score for t in "ABCD"]
    assert scores == pytest.approx([-1 / 3, -1.0, 1.0, 1 / 3], abs=1e-12)
    assert sum(scores) == pytest.approx(0.0, abs=1e-12)


def test_predict_score_single_ticker_is_neutral_not_plus_one():
    """One ticker has no cross-section: NaN rank -> compute() neutral 0.0
    (rank(pct=True) made it 1.0 -> +1.0)."""
    X = pd.DataFrame({"f": [0.0]}, index=["ONLY"])
    ranks = _ranker_with_raw([0.7]).predict_score(X)
    assert ranks.isna().all()
    out = LGBMRankerSignal().compute(pd.Series({"Symbol": "ONLY"}), _ctx_with_scores(ranks.to_dict()))
    assert out.score == 0.0


def test_pre_compute_keys_scores_by_symbol_on_a_range_indexed_universe(monkeypatch):
    """Production universes are RangeIndex frames with a ``Symbol`` column
    (``compile_dashboard`` builds dashboard_df from a row list;
    ``advisory_inputs`` builds ``pd.DataFrame(rows)``). ``compute()`` looks a
    ticker up by its Symbol, so the scores must be keyed by Symbol, not by the
    integer row label -- otherwise every lookup misses and the module scores
    the neutral 0.5 rank for every ticker (docs/known_issues/
    lgbm_ranker_signal_range_index_keys_2026_11.md)."""
    import ml.feature_engineering as fe
    import ml.lgbm_ranker as ml_lgbm

    seen = {}

    class _Model:
        def predict_score(self, feat_df):
            seen["index"] = list(feat_df.index)
            return pd.Series([0.9, 0.1], index=feat_df.index)

    monkeypatch.setattr("signals.lgbm_ranker._registry_deployable", lambda: True)
    monkeypatch.setattr(
        ml_lgbm.LGBMCrossSectionalRanker, "load_latest", staticmethod(lambda *a, **k: _Model())
    )
    monkeypatch.setattr(
        fe, "build_pit_feature_matrix", lambda universe_df, **k: pd.DataFrame(index=universe_df.index)
    )
    universe = pd.DataFrame({"Symbol": ["AAPL", "MSFT"], "Close": [1.0, 2.0]})  # RangeIndex
    ctx = SignalContext.__new__(SignalContext)
    ctx.macro = None
    sig = LGBMRankerSignal()
    sig.pre_compute(universe, ctx)

    assert seen["index"] == ["AAPL", "MSFT"]
    assert ctx.lgbm_scores == {"AAPL": 0.9, "MSFT": 0.1}
    out = sig.compute(universe.iloc[0], ctx)
    assert out.score == pytest.approx(0.8)


# ---------------------------------------------------------------------------
# The real registry gate (not monkeypatched): a passing row must count for the
# pickle it was measured on, and only for that one.
# ---------------------------------------------------------------------------
def _passing_registry(artifact_file):
    return {"models": {"lgbm_ranker": {
        "deployable": True, "cpcv_dsr": 0.98, "pbo": 0.1,
        "artifact_file": artifact_file,
    }}}


def _point_gate_at(monkeypatch, tmp_path, registry):
    import ml.lgbm_ranker as ranker_mod
    import ml.registry_io as registry_io

    monkeypatch.setattr(ranker_mod, "_MODELS_DIR", tmp_path)
    monkeypatch.setattr(registry_io, "load_registry", lambda *a, **k: registry)
    return __import__("signals.lgbm_ranker", fromlist=["x"])._registry_deployable


def test_registry_gate_true_when_newest_pickle_is_the_measured_one(monkeypatch, tmp_path):
    (tmp_path / "lgbm_20261201.pkl").write_bytes(b"x")
    gate = _point_gate_at(monkeypatch, tmp_path, _passing_registry("lgbm_20261201.pkl"))
    assert gate() is True


def test_registry_gate_false_when_a_newer_unmeasured_pickle_exists(monkeypatch, tmp_path):
    (tmp_path / "lgbm_20261201.pkl").write_bytes(b"x")
    (tmp_path / "lgbm_20261215.pkl").write_bytes(b"x")
    gate = _point_gate_at(monkeypatch, tmp_path, _passing_registry("lgbm_20261201.pkl"))
    assert gate() is False


def test_registry_gate_false_when_no_pickle(monkeypatch, tmp_path):
    gate = _point_gate_at(monkeypatch, tmp_path, _passing_registry("lgbm_20261201.pkl"))
    assert gate() is False
