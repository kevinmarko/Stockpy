"""lgbm_ranker leaves ``context.lgbm_scores`` empty when it measured nothing (sweep P7).

Write-up: ``docs/known_issues/lgbm_ranker_placeholder_scores_2026_11.md``. Before, every
no-measurement branch wrote a placeholder rank 0.5 for every ticker, so the dict looked like
model output. ``compute()`` already defaults a missing ticker to rank 0.5, so the per-ticker
output is unchanged; these tests pin both halves.
"""
from __future__ import annotations

import math

import pandas as pd
import pytest

from signals.base import SignalContext, SignalOutput
from signals.lgbm_ranker import LGBMRankerSignal

UNIVERSE = pd.DataFrame({"Symbol": ["AAPL", "MSFT"], "Close": [1.0, 2.0]})
# compute()'s output for an unmeasured ticker, byte for byte (unchanged by this fix).
NEUTRAL = SignalOutput(score=0.0, confidence=1.0, explanation="LGBM cross-sectional rank=0.500")


def _ctx() -> SignalContext:
    ctx = SignalContext.__new__(SignalContext)
    ctx.macro = None
    return ctx


def _run(monkeypatch, *, deployable=True, load=None, features=None, predict=None):
    import ml.feature_engineering as fe
    import ml.lgbm_ranker as ml_lgbm

    monkeypatch.setattr("signals.lgbm_ranker._registry_deployable", lambda: deployable)

    class _Model:
        def predict_score(self, feat_df):
            return predict(feat_df)

    monkeypatch.setattr(ml_lgbm.LGBMCrossSectionalRanker, "load_latest",
                        staticmethod(load or (lambda *a, **k: _Model())))
    monkeypatch.setattr(fe, "build_pit_feature_matrix",
                        features or (lambda *a, **k: pd.DataFrame(index=["AAPL", "MSFT"])))
    sig, ctx = LGBMRankerSignal(), _ctx()
    sig.pre_compute(UNIVERSE, ctx)
    return sig, ctx


def _raise(exc):
    def _f(*a, **k):
        raise exc
    return _f


BRANCHES = {
    "not_deployable": dict(deployable=False),
    "no_model": dict(load=_raise(FileNotFoundError("no model"))),
    "feature_build_failed": dict(features=_raise(ValueError("bad features"))),
    "predict_failed": dict(predict=_raise(RuntimeError("bad predict"))),
}


@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_no_measurement_leaves_the_dict_empty(monkeypatch, branch):
    sig, ctx = _run(monkeypatch, **BRANCHES[branch])
    assert ctx.lgbm_scores == {}  # was {"AAPL": 0.5, "MSFT": 0.5}
    for sym in ("AAPL", "MSFT"):
        out = sig.compute(pd.Series({"Symbol": sym}), ctx)
        assert out == NEUTRAL  # per-ticker output unchanged
        assert sig.is_missing_input(sym, out) is True


def test_nan_predicted_rank_is_dropped(monkeypatch):
    sig, ctx = _run(monkeypatch, predict=lambda f: pd.Series({"AAPL": 0.9, "MSFT": float("nan")}))
    assert ctx.lgbm_scores == {"AAPL": 0.9}
    assert sig.compute(pd.Series({"Symbol": "MSFT"}), ctx) == NEUTRAL
    assert sig.is_missing_input("MSFT", NEUTRAL) is True
    assert sig.is_missing_input("AAPL", NEUTRAL) is False


def test_measured_ranks_are_kept_and_scored(monkeypatch):
    sig, ctx = _run(monkeypatch, predict=lambda f: pd.Series({"AAPL": 0.9, "MSFT": 0.1}))
    assert ctx.lgbm_scores == {"AAPL": 0.9, "MSFT": 0.1}
    assert math.isclose(sig.compute(pd.Series({"Symbol": "AAPL"}), ctx).score, 0.8)
    assert math.isclose(sig.compute(pd.Series({"Symbol": "MSFT"}), ctx).score, -0.8)


def test_dict_keys_match_measured_tickers(monkeypatch):
    sig, ctx = _run(monkeypatch, predict=lambda f: pd.Series({"AAPL": 0.7, "MSFT": float("inf")}))
    assert set(ctx.lgbm_scores) == set(sig._measured_tickers) == {"AAPL"}
