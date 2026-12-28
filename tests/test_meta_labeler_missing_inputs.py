"""A meta-labeler never sees a fabricated input, and never judges a signal
that has no view.

* A trained feature that is missing makes the probability NaN (unmeasured), so
  the composite is NaN and ``size_position`` sizes a new entry at 0. It used to
  be filled with 0.0, a row training never contains.
* A signal whose own score is 0 or missing has no pick to judge: its labeler
  stays out, as if none were registered (operator decision, 2026-12).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

import signals.aggregator as agg_mod
from ml.meta_labeling import MetaLabeler, MetaLabelerRegistry
from pipeline.production_steps import _build_scoring_inputs, _evaluate_security_kwargs
from settings import settings
from sizing.position_sizer import size_position
from tests.test_aggregator_nan_guard import _aggregator, _Const, _ctx, _universe
from tests.test_meta_labeler_feature_parity import _live_rows
from tests.test_meta_labeler_primary_score_parity import _close

NAN = float("nan")
FEATURES = ["ROC_20", "ROC_6M", "Vol_20", "Vol_50", "RSI_14", "primary_score"]
SIG = "timeseries_momentum"


def _training_data(n=300):
    rng = np.random.default_rng(0)
    X = pd.DataFrame(rng.normal(size=(n, len(FEATURES))), columns=FEATURES)
    return X, pd.Series((X["primary_score"] + rng.normal(0, 0.3, n) > 0).astype(int))


@pytest.fixture(scope="module")
def labeler():
    fitted = MetaLabeler(signal_id=SIG).fit(*_training_data())
    assert fitted._model is not None
    return fitted


class _Fixed:
    """A classifier that always answers ``p`` and fails on a missing input."""

    def __init__(self, p):
        self.p = p

    def predict_proba(self, X):
        assert np.isfinite(X.to_numpy(dtype=float)).all()
        return np.column_stack([np.full(len(X), 1 - self.p), np.full(len(X), self.p)])


def _register(monkeypatch, labeler):
    registry = MetaLabelerRegistry()
    registry.register(labeler)
    monkeypatch.setattr(agg_mod, "_get_meta_registry", lambda: registry)


def _fixed_labeler(p, features=("Vol_20", "primary_score")):
    return MetaLabeler.from_fitted(SIG, _Fixed(p), list(features), 100)


def _both_paths(agg, universe):
    """{ticker: (row-wise tuple, vectorized tuple)}"""
    vec = agg.aggregate_vectorized(universe, _ctx())
    return {t: (agg.aggregate(universe.loc[t], _ctx()), vec[t]) for t in universe.index}


def _same(a, b):
    assert (math.isnan(a[5]) and math.isnan(b[5])) or a[5] == pytest.approx(b[5], abs=1e-12)
    assert a[0] == b[0] and a[2] == b[2]


# ── The labeler ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [NAN, None, np.inf])
def test_only_rows_with_a_missing_feature_are_unmeasured(labeler, bad):
    X = _training_data()[0].head(4).astype(object)
    X.iloc[1, 3] = bad
    got = labeler.predict_proba(X)
    whole = labeler._model.predict_proba(X.iloc[[0, 2, 3]].astype(float))[:, 1]
    np.testing.assert_array_equal(got[[0, 2, 3]], whole)
    assert math.isnan(got[1])
    assert math.isnan(labeler.predict_proba_scalar(X.iloc[[1]]))


def test_an_absent_feature_column_is_unmeasured_for_every_row(labeler):
    X = _training_data()[0].head(3).drop(columns="Vol_50")
    assert np.isnan(labeler.predict_proba(X)).all()
    registry = MetaLabelerRegistry()
    registry.register(labeler)
    assert math.isnan(registry.get_proba(SIG, X.head(1)))


def test_class_labels_are_refused_when_an_input_is_missing(labeler):
    X = _training_data()[0].head(3)
    assert set(labeler.predict(X)) <= {0, 1}
    with pytest.raises(ValueError, match="missing"):
        labeler.predict(X.assign(Vol_20=NAN))


def test_an_untrained_labeler_stays_neutral():
    X = pd.DataFrame({"a": [NAN, 1.0]})
    assert (MetaLabeler(signal_id="x").predict_proba(X) == 1.0).all()


def test_fit_drops_incomplete_rows_instead_of_filling_them():
    X, y = _training_data()
    X.iloc[:40, 2] = NAN
    fitted = MetaLabeler(signal_id=SIG).fit(X, y)
    clean = MetaLabeler(signal_id=SIG).fit(X.iloc[40:], y.iloc[40:])
    assert fitted._n_train_samples == len(X) - 40
    probe = _training_data()[0]
    np.testing.assert_array_equal(fitted.predict_proba(probe), clean.predict_proba(probe))


# ── Both scoring paths ───────────────────────────────────────────────────────

def test_paths_agree_on_every_case_in_a_mixed_universe(monkeypatch):
    _register(monkeypatch, _fixed_labeler(0.25))
    monkeypatch.setattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.4)
    scores = {"FULL": 0.5, "BEAR": -0.5, "GAP": 0.5, "ZERO": 0.0, "NONE": NAN, "ZEROGAP": 0.0}
    agg = _aggregator(_Const(SIG, scores=scores), _Const("other", 0.5),
                      weights={SIG: 10.0, "other": 10.0})
    uni = _universe(*scores).assign(Vol_20=0.2)
    uni.loc[["GAP", "ZEROGAP"], "Vol_20"] = NAN
    out = _both_paths(agg, uni)
    for row, vec in out.values():
        _same(row, vec)
    composite = {t: row[5] for t, (row, _) in out.items()}
    assert composite["FULL"] == composite["BEAR"] == 0.0  # P 0.25 < 0.4: hard gate
    assert math.isnan(composite["GAP"])
    assert composite["ZERO"] == composite["NONE"] == composite["ZEROGAP"] == 1.0
    assert any("gave no usable probability" in w for w in out["GAP"][0][2])
    assert not any("gave no usable probability" in w for w in out["ZEROGAP"][0][2])


def test_a_raising_labeler_only_affects_names_it_was_asked_about(monkeypatch):
    broken = _fixed_labeler(0.9)
    broken._model = object()
    _register(monkeypatch, broken)
    agg = _aggregator(_Const(SIG, scores={"VIEW": 0.5, "ZERO": 0.0}), weights={SIG: 10.0})
    out = _both_paths(agg, _universe("VIEW", "ZERO").assign(Vol_20=0.2))
    for row, vec in out.values():
        _same(row, vec)
    assert math.isnan(out["VIEW"][0][5]) and out["ZERO"][0][5] == 1.0


# ── From a missing close to the position size ────────────────────────────────

def _weight(composite):
    return size_position(pre_regime_weight=0.05, regime_multiplier=1.0,
                         meta_label_composite=composite, max_position_weight=0.1).final_weight


def test_one_missing_close_sizes_a_new_entry_at_zero_on_every_path(monkeypatch, labeler):
    _register(monkeypatch, labeler)
    monkeypatch.setattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.0)
    agg = _aggregator(_Const(SIG, 0.5), weights={SIG: 10.0})
    close = _close(3, n=400)
    gap = close.copy()
    gap.iloc[-5] = NAN

    def composites(series):
        rows = _live_rows(series, close.index[-1])
        batch = agg.aggregate_vectorized(pd.DataFrame([rows[0]], index=["S"]), _ctx())["S"]
        return [batch[5]] + [agg.aggregate(r, _ctx())[5] for r in rows]

    measured = composites(close)
    assert all(_weight(c) > 0 for c in measured) and np.ptp(measured) < 1e-9
    missing = composites(gap)
    assert all(math.isnan(c) and _weight(c) == 0.0 for c in missing)


def test_a_missing_rsi_reaches_the_labeler_as_missing_but_scores_as_neutral():
    dash = pd.DataFrame({"Symbol": ["S"], "Price": [100.0], "RSI": [NAN]})
    inputs, _ = _build_scoring_inputs(dash, {}, {})
    row = inputs.loc["S"]
    assert math.isnan(row["RSI_14"]) and row["rsi"] == 50.0
    kwargs = _evaluate_security_kwargs(row)
    assert math.isnan(kwargs["rsi_14"]) and kwargs["rsi"] == 50.0


def test_a_low_placeholder_never_gates_a_name_the_labeler_was_not_asked_about(monkeypatch):
    _register(monkeypatch, _fixed_labeler(0.9))
    monkeypatch.setattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.4)
    agg = _aggregator(_Const(SIG, scores={"VIEW": 0.5, "ZERO": 0.0}, meta=0.3), weights={SIG: 10.0})
    out = _both_paths(agg, _universe("VIEW", "ZERO").assign(Vol_20=0.2))
    for row, vec in out.values():
        _same(row, vec)
    assert out["ZERO"][0][5] == pytest.approx(0.3) and out["VIEW"][0][5] == pytest.approx(0.9)


@pytest.mark.parametrize("rsi_14, measured", [(NAN, False), (50.0, True), (None, True)])
def test_evaluate_security_forwards_a_missing_rsi_to_the_labeler(monkeypatch, rsi_14, measured):
    """The per-ticker fallback builds its own row: the gap must survive it."""
    from tests.test_strategy_engine import _bar, _engine_warm_vol_target, _fund, _macro_riskon

    _register(monkeypatch, _fixed_labeler(0.9, ("RSI_14", "primary_score")))
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    got = _engine_warm_vol_target().evaluate_security(
        bar=_bar(), fundamentals=_fund(), macro=_macro_riskon(hmm=1.0), forecast_price=168.0,
        trend_strength=72.0, atr=2.5, garch_vol=0.2, roc_12m=0.3, rsi=50.0, rsi_14=rsi_14,
    )
    assert math.isnan(got["Meta_Label_Composite"]) is not measured
    assert (got["Kelly Target"] > 0) is measured


class _FollowsScore:
    def predict_proba(self, X):
        p = 0.5 + 0.4 * X["primary_score"].to_numpy(dtype=float)
        return np.column_stack([1 - p, p])


def test_each_name_is_judged_on_its_own_score(monkeypatch):
    _register(monkeypatch, MetaLabeler.from_fitted(SIG, _FollowsScore(), ["primary_score"], 100))
    monkeypatch.setattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.0)
    scores = {"ZERO": 0.0, "A": 0.5, "B": -0.1, "C": 1.0}  # no view listed first
    out = _both_paths(_aggregator(_Const(SIG, scores=scores), weights={SIG: 10.0}), _universe(*scores))
    for row, vec in out.values():
        _same(row, vec)
    assert [out[t][1][5] for t in scores] == pytest.approx([1.0, 0.7, 0.46, 0.9])


def test_a_raising_labeler_is_unmeasured_even_with_a_low_placeholder(monkeypatch):
    broken = _fixed_labeler(0.9)
    broken._model = object()
    _register(monkeypatch, broken)
    monkeypatch.setattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.4)
    agg = _aggregator(_Const(SIG, 0.5, meta=0.3), weights={SIG: 10.0})
    row, vec = _both_paths(agg, _universe("T").assign(Vol_20=0.2))["T"]
    assert math.isnan(row[5]) and math.isnan(vec[5])


def test_fit_accepts_an_object_column_holding_none():
    X, y = _training_data()
    X = X.astype({"Vol_20": object})
    X.iloc[3, 2] = None
    assert MetaLabeler(signal_id=SIG).fit(X, y)._n_train_samples == len(X) - 1
