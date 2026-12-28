"""Every meta-labeler training feature is a column of the live row, with the
live value, and a model trained on anything else cannot be registered.

A model trained on a name that is not in the live row could never be measured
live (``MetaLabeler.predict_proba`` is NaN when a trained feature is missing).
``primary_score`` itself is covered by test_meta_labeler_primary_score_parity.py.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import ml.meta_bootstrap as mb
import ml.meta_labeling as ml_mod
import processing_engine
import scripts.train_meta_labelers as trainer
from engine.advisory import security_inputs_from_technicals
from ml.meta_labeling import MetaLabeler, global_meta_registry
from pipeline.production_steps import _build_scoring_inputs, _evaluate_security_kwargs
from processing_engine import ProcessingEngine
from settings import settings
from strategy_engine import StrategyEngine
from tests.test_meta_labeler_primary_score_parity import TS, XS, _close, _served, _spread, _trained

OLD_FEATURES = ["momentum", "realized_vol_20d", "dist_sma_50", "vol_ewma", "primary_score"]


def _live_rows(close, asof):
    """The rows a cycle on ``asof`` scores, from the bars it would have been
    served: the batch path, its per-ticker fallback, and the advisory path
    that sizes the Robinhood queue (its own column mapping)."""
    from dto_models import MarketBarDTO

    engine = ProcessingEngine()
    served = _served(close, asof)
    tech = engine.calculate_technical_metrics({"S": served.copy()})
    frame, fundamentals = _build_scoring_inputs(engine.compile_dashboard(tech, {}, {}), {}, {})
    batch = frame.loc["S"]
    px = float(close.loc[asof])
    bar = MarketBarDTO(date=asof.to_pydatetime(), ticker="S", open_price=px, high_price=px,
                       low_price=px, close_price=px, volume=1_000_000)
    build = StrategyEngine.build_signal_row
    single = build(bar, fundamentals["S"], **_evaluate_security_kwargs(batch))
    advisory = build(bar, fundamentals["S"], forecast_price=np.nan,
                     **security_inputs_from_technicals(tech["S"], n_bars=len(served)))
    return batch, single, advisory


# ── Parity ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("signal_id", [TS, XS])
def test_every_training_feature_equals_the_live_row(signal_id):
    panel = {f"S{i}": _close(60 + i) for i in range(4)}
    checked = 0
    for sym, (X, _) in _trained(signal_id, panel).items():
        features = [c for c in X.columns if c != "primary_score"]
        assert features and X[features].notna().all().all()
        for asof in _spread(X.index, k=3):
            for live in _live_rows(panel[sym], asof):
                for name in features:
                    assert X.loc[asof, name] == pytest.approx(live[name], abs=1e-8), (sym, asof, name)
                    checked += 1
    assert checked > 100


@pytest.mark.parametrize("signal_id", [TS, XS])
def test_training_columns_pass_the_live_compatibility_check(signal_id):
    panel = {f"S{i}": _close(70 + i, n=400) for i in range(3)}
    X = next(X for X, _ in _trained(signal_id, panel).values() if not X.empty)
    assert mb.check_feature_compatibility(list(X.columns)) == (True, [])
    # No price-level column: one model is fitted across every name.
    assert not {"Close", "SMA_5", "SMA_200", "MACD", "MACD_Signal"} & set(X.columns)


# ── The shared indicator helper ──────────────────────────────────────────────

def test_live_technicals_are_unchanged_by_sharing_the_helper():
    """Exact equality with the formulas calculate_technical_metrics had inline."""
    close = _close(5)
    df = _served(close, close.index[-1])
    c = df["Close"]
    ret = c.pct_change(fill_method=None)
    want = {
        "RSI": processing_engine.ta.rsi(c, length=14),
        "Vol_20": ret.rolling(window=20).std() * np.sqrt(252),
        "Vol_50": ret.rolling(window=50).std() * np.sqrt(252),
        "ROC_5": c.shift(1) / c.shift(6) - 1.0,
        "ROC_20": c.shift(1) / c.shift(21) - 1.0,
    }
    got = ProcessingEngine().calculate_technical_metrics({"S": df.copy()})["S"]
    shared = processing_engine.close_only_indicators(c)
    for name, series in want.items():
        assert got[name] == series.iloc[-1], name
        pd.testing.assert_series_equal(shared[name], series, check_exact=True, check_names=False)
    assert got["RSI_14"] == got["RSI"]


def test_close_only_indicators_ignore_future_prices():
    close = _close(6, n=300)
    changed = close.copy()
    changed.iloc[200:] *= np.linspace(1.5, 3.0, 100)
    a, b = (processing_engine.close_only_indicators(c) for c in (close, changed))
    pd.testing.assert_frame_equal(a.iloc[:200], b.iloc[:200], check_exact=True)
    assert not a.iloc[200:].equals(b.iloc[200:])


# ── The gate ─────────────────────────────────────────────────────────────────

@pytest.fixture
def _registry(monkeypatch):
    """An empty live registry with every model row reading deployable."""
    saved = dict(global_meta_registry._labelers)
    global_meta_registry._labelers.clear()
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", False)
    monkeypatch.setattr("ml.registry_io.load_registry", lambda *a, **k: {})
    monkeypatch.setattr(mb, "_is_deployable", lambda *a, **k: (True, 0.99, 0.1))
    yield
    global_meta_registry._labelers.clear()
    global_meta_registry._labelers.update(saved)


def _on_disk(monkeypatch, features):
    def load(cls, signal_id, **_):
        labeler = MetaLabeler(signal_id=signal_id)
        labeler._feature_names = list(features)
        return labeler

    monkeypatch.setattr(ml_mod.MetaLabeler, "load_latest", classmethod(load))


@pytest.mark.parametrize("features", [OLD_FEATURES, []])
def test_deployable_but_incompatible_model_is_refused_and_revoked(_registry, monkeypatch, caplog, features):
    _on_disk(monkeypatch, ["ROC_20", "primary_score"])
    assert mb.bootstrap_meta_registry(signal_ids=(TS,)) == [TS]

    _on_disk(monkeypatch, features)
    with caplog.at_level("WARNING", logger=mb.logger.name):
        assert mb.bootstrap_meta_registry(signal_ids=(TS,)) == []
    assert not global_meta_registry.has(TS)
    assert any("incompatible with the live row" in r.getMessage() for r in caplog.records)


def test_a_model_with_no_declared_features_is_incompatible():
    ok, missing = mb.check_feature_compatibility([])
    assert not ok and missing


def test_trainer_refuses_a_non_live_feature_before_any_work(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(trainer, "_LIVE_ROW_FEATURES", ("ROC_20", "momentum"))
    monkeypatch.setattr(trainer, "_build_price_panel", lambda *a, **k: pytest.fail("prices fetched"))
    with caplog.at_level("WARNING"):
        out = trainer.train_signal(
            TS, force_synthetic=True, models_dir=tmp_path, registry_path=tmp_path / "registry.yaml",
        )
    assert out is None and list(tmp_path.iterdir()) == []
    assert any("['momentum'] are not in the live row" in r.getMessage() for r in caplog.records)
