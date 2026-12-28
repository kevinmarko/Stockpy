"""What a meta-labeler trains on equals what live gives it.

* Every feature ``ml/forecast_backfill.py`` trains on equals the live column of
  the same name (``check_feature_compatibility`` compares names only), sees no
  future price and does not change when a later split re-adjusts history.
* An unmeasured RSI is NaN in the live row, never a 50 stand-in.
* A backfill model trained on other formulas or windows never goes live.

Missing inputs inside the model and the aggregator:
``tests/test_meta_labeler_missing_inputs.py``.
"""

from __future__ import annotations

import pickle

import numpy as np
import pandas as pd
import pytest

import ml.meta_bootstrap as mb
import signals.aggregator as agg_mod
from data.bars_window import serving_lookback_days
from engine.advisory import security_inputs_from_technicals
from ml.forecast_backfill import AgenticForecastBackfiller
from ml.forecast_backfill_registry_bridge import BACKFILL_ELIGIBLE_SIGNAL_IDS
from ml.meta_labeling import MetaLabeler, MetaLabelerRegistry, global_meta_registry
from pipeline.production_steps import _build_scoring_inputs, _evaluate_security_kwargs
from processing_engine import ProcessingEngine
from settings import settings
from signals import SignalAggregator, global_registry
from strategy_engine import StrategyEngine
from tests.test_aggregator_nan_guard import _aggregator, _Const, _ctx, _universe
from tests.test_meta_labeler_primary_score_parity import _close


@pytest.fixture(autouse=True)
def _all_modules_on(monkeypatch):
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {})


class _Recorder:
    """A classifier that returns P = its first column and records every row it is given."""

    def __init__(self):
        self.seen = []

    def predict_proba(self, X):
        self.seen.append(X.copy())
        p = X.iloc[:, 0].to_numpy(dtype=float)
        return np.column_stack([1 - p, p])

    def predict(self, X):
        return (self.predict_proba(X)[:, 1] >= 0.5).astype(int)


def test_the_model_reads_the_signed_primary_score(monkeypatch):
    frame = _universe("LONG", "SHORT").assign(a=1.0, b=1.0)
    scores = {"LONG": 0.9, "SHORT": -0.5}
    lab = MetaLabeler.from_fitted("good", _Recorder(), ["primary_score"], 100)
    reg = MetaLabelerRegistry()
    reg.register(lab)
    monkeypatch.setattr(agg_mod, "_get_meta_registry", lambda: reg)
    agg = _aggregator(_Const("good", scores=scores), weights={"good": 10.0})
    agg.aggregate_vectorized(frame, _ctx())
    for ticker in frame.index:
        agg.aggregate(frame.loc[ticker], _ctx())
    seen = [s for X in lab._model.seen for s in X["primary_score"]]
    assert seen == [0.9, -0.5, 0.9, -0.5]


# ── Live rows: nothing invented ──────────────────────────────────────────────

def _ohlcv(close, volume=None):
    vol = pd.Series(1e6, index=close.index) if volume is None else volume
    return pd.DataFrame({"Open": close * 0.999, "High": close * 1.01, "Low": close * 0.99,
                         "Close": close, "Volume": vol})


def _live_rows(df):
    """The batch, per-ticker and advisory rows for one symbol's served bars.
    Below 30 bars the engine computes no technicals at all, and the symbol's
    dashboard row carries only its price."""
    from datetime import datetime

    from dto_models import MarketBarDTO

    engine = ProcessingEngine()
    tech = engine.calculate_technical_metrics({"S": df.copy()})
    px = float(df["Close"].dropna().iloc[-1])
    dashboard = (engine.compile_dashboard(tech, {}, {}) if tech
                 else pd.DataFrame({"Symbol": ["S"], "Price": [px]}))
    frame, fundamentals = _build_scoring_inputs(dashboard, {}, {})
    bar = MarketBarDTO(date=datetime(2026, 6, 30), ticker="S", open_price=px, high_price=px,
                       low_price=px, close_price=px, volume=1_000_000)
    build = StrategyEngine.build_signal_row
    return {
        "batch": frame.loc["S"],
        "per_ticker": build(bar, fundamentals["S"], **_evaluate_security_kwargs(frame.loc["S"])),
        "advisory": build(bar, fundamentals["S"], forecast_price=np.nan,
                          **security_inputs_from_technicals(tech.get("S", {}), n_bars=len(df))),
    }


def _model_features():
    from scripts.train_meta_labelers import _LIVE_ROW_FEATURES

    out = {s: list(global_registry.get(s).meta_label_features) for s in BACKFILL_ELIGIBLE_SIGNAL_IDS
           if s in global_registry.get_all()}
    out["afml"] = list(_LIVE_ROW_FEATURES)
    return out


@pytest.mark.parametrize("n", [10, 60, 310])
def test_rsi_is_nan_until_measured_on_every_live_route(n):
    for route, row in _live_rows(_ohlcv(_close(1, n=n))).items():
        for name in ("RSI_14", "RSI_2"):
            value = np.nan if row[name] is None else float(row[name])
            assert np.isfinite(value) == (n >= 30), (route, name, value)


def _flat(n=310):
    """A halted stock: no gains and no losses, so RSI is undefined."""
    return pd.Series(50.0, index=pd.bdate_range(end="2026-06-30", periods=n))


def test_rsi_of_a_flat_price_is_unmeasured_on_every_live_route():
    for route, row in _live_rows(_ohlcv(_flat())).items():
        for name in ("RSI_14", "RSI_2"):
            assert np.isnan(float(row[name])), (route, name, row[name])


def _with_gap(close, back):
    close = close.copy()
    close.iloc[-1 - back] = np.nan
    return close


@pytest.mark.parametrize("bars", [
    lambda: _close(2, n=10), lambda: _close(2, n=30), lambda: _close(2, n=100),
    lambda: _with_gap(_close(3, n=310), 0), lambda: _with_gap(_close(3, n=310), 3),
], ids=["10 bars", "30 bars", "100 bars", "last close missing", "close missing 3 back"])
def test_no_model_scores_a_row_with_an_unmeasured_input(bars):
    """A close missing in the window unmeasures Vol_20, which every model reads.
    On short history only the RSI(2) model has all its inputs, all measured."""
    close = bars()
    rows = _live_rows(_ohlcv(close))
    for signal_id, features in _model_features().items():
        lab = MetaLabeler.from_fitted(signal_id, _Recorder(), features, 100)
        for route, row in rows.items():
            scored = np.isfinite(lab.predict_proba(pd.DataFrame([row.to_dict()]))).all()
            all_measured = signal_id == "rsi2_mean_reversion" and close.notna().all() and len(close) >= 30
            assert scored == all_measured, (signal_id, route)


@pytest.mark.parametrize("bars", [lambda: _close(4, n=10), _flat], ids=["10 bars", "flat price"])
def test_final_scores_do_not_depend_on_how_a_missing_rsi_is_written(bars):
    agg = SignalAggregator(global_registry)
    for route, row in _live_rows(_ohlcv(bars())).items():
        filled = row.copy()
        assert all(pd.isna(filled[name]) for name in ("RSI_14", "RSI_2")), route
        filled[["rsi", "RSI_14", "RSI_2"]] = 50.0
        assert agg.aggregate(row, _ctx())[0] == agg.aggregate(filled, _ctx())[0], route


# ── The backfill trainer ─────────────────────────────────────────────────────

def _backfill_features(closes, volumes):
    engine = AgenticForecastBackfiller(tickers=list(closes), start_date="2024-01-01", use_fmp=False)
    engine.prices, engine.volumes = pd.DataFrame(closes), pd.DataFrame(volumes)
    return engine, engine.step_2_calculate_technical_features()


def _panel(n=620):
    closes = {f"S{i}": _close(30 + i, n=n) for i in range(2)}
    rng = np.random.default_rng(7)
    return closes, {s: pd.Series(rng.integers(1e6, 5e6, n).astype(float), c.index) for s, c in closes.items()}


def test_every_backfill_feature_equals_the_live_column():
    closes, volumes = _panel()
    engine, trained = _backfill_features(closes, volumes)
    declared = sorted({f for s, fs in _model_features().items() if s != "afml" for f in fs})
    assert {"RSI_14", "RSI_2", "Vol_20", "ROC_12M"} <= set(declared)
    # GARCH_Vol trains on an EWMA, live is a GJR-GARCH fit. Vol_Ratio is a
    # full day's volume in training, the volume so far today live.
    assert not {"GARCH_Vol", "Vol_Ratio"} & set(declared)
    checked = 0
    for sym, close in closes.items():
        full = _ohlcv(close, volumes[sym])
        for t in (320, 450, 619):
            asof = close.index[t]
            served = full.loc[asof - pd.Timedelta(days=serving_lookback_days()):asof]
            for route, row in _live_rows(served).items():
                for name in engine._resolve_meta_features("timeseries_momentum", declared):
                    assert trained.loc[(asof, sym), name] == pytest.approx(float(row[name]), abs=1e-6), (
                        route, sym, asof, name)
                    checked += 1
    assert checked > 100


def test_backfill_features_ignore_future_prices():
    closes, volumes = _panel(n=400)
    _, before = _backfill_features(closes, volumes)
    cut = closes["S0"].index[300]
    changed = {s: c.where(c.index < cut, c * 1.7) for s, c in closes.items()}
    _, after = _backfill_features(changed, volumes)
    past = before.index.get_level_values("Date") < cut
    pd.testing.assert_frame_equal(before[past], after[past], check_exact=True)
    assert not before[~past].equals(after[~past])


def test_a_later_split_does_not_change_a_training_feature():
    """The trainer reads today's adjusted closes: a 10:1 split after the
    training date rescales every earlier bar, which live never saw."""
    closes, volumes = _panel(n=400)
    engine, before = _backfill_features(closes, volumes)
    _, after = _backfill_features({s: c / 10 for s, c in closes.items()},
                                  {s: v * 10 for s, v in volumes.items()})
    declared = sorted({f for s, fs in _model_features().items() if s != "afml" for f in fs})
    pd.testing.assert_frame_equal(before[declared], after[declared], rtol=1e-9)


def test_the_backfill_trains_only_on_bets_with_every_input_measured(monkeypatch):
    sid = "rsi2_mean_reversion"
    engine, _ = _backfill_features(*_panel())
    engine.active_strategies = [sid]
    engine.step_3_generate_primary_signals()
    engine.step_4_create_meta_targets()
    monkeypatch.setattr("ml.meta_panel_floor.panel_refusal_reason", lambda *a, **k: None)
    X, _, _, features = engine._build_training_set(sid, 10)
    bet = engine.data["Close"] > engine.data["SMA_200"]  # its trend filter
    assert bet[X.index].all() and len(X) < bet.sum()

    dropped = X.index[:5]
    engine.data.loc[dropped, features[0]] = np.nan
    again = engine._build_training_set(sid, 10)[0]
    assert len(again) == len(X) - 5 and not again.index.isin(dropped).any()


@pytest.mark.parametrize("window", ["rsi_window", "vol_short_window", "vol_long_window"])
def test_a_model_trained_on_other_windows_is_not_registered(monkeypatch, window):
    import ml.forecast_backfill_registry_bridge as bridge

    sid, key = "timeseries_momentum", "timeseries_momentum_10d"
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", [sid])
    monkeypatch.setattr(bridge, "register_backfill_model", lambda *a, **k: pytest.fail("registered"))
    engine = AgenticForecastBackfiller(tickers=["S"], use_fmp=False, **{window: 21})
    engine.active_strategies, engine.models, engine._training_sets = [sid], {key: None}, {key: None}
    got = engine.step_7_register_live_meta_labelers()[key]
    assert got["registered"] is False and f"{window}=21" in got["skip_reason"]


def test_the_trainers_own_vol_estimate_cannot_change_a_momentum_side():
    """step 3 trains on the sign of the score only, so the EWMA GARCH_Vol it
    feeds the momentum module picks the same side as any other positive vol."""
    module = global_registry.get("timeseries_momentum")
    roc = np.linspace(-0.6, 0.6, 41)
    sides = [np.sign(module.compute_vectorized(
        pd.DataFrame({"ROC_12M": roc, "GARCH_Vol": vol}), _ctx())["score"]) for vol in (0.05, 0.3, 1.5)]
    assert sides[0].equals(sides[1]) and sides[0].equals(sides[2])


# ── Backfill models trained on the old formulas ──────────────────────────────

def test_a_backfill_model_from_older_formulas_is_refused_and_revoked(monkeypatch, caplog):
    """Its feature NAMES are all live, so only the stamp can tell."""
    sid = "timeseries_momentum"
    current = MetaLabeler.from_fitted(sid, None, ["RSI_14", "Vol_20"], 100)
    unstamped = MetaLabeler.from_fitted(sid, None, ["RSI_14", "Vol_20"], 100)
    del unstamped.__dict__["_feature_definitions"]
    unstamped = pickle.loads(pickle.dumps(unstamped))
    outdated = MetaLabeler.from_fitted(sid, None, ["RSI_14", "Vol_20"], 100)
    outdated._feature_definitions = "older"

    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", [sid])
    monkeypatch.setattr("ml.registry_io.load_registry", lambda *a, **k: {})
    monkeypatch.setattr(mb, "_is_deployable", lambda *a, **k: (True, 0.99, 0.1))
    on_disk = {}
    monkeypatch.setattr(MetaLabeler, "load_latest", classmethod(
        lambda cls, signal_id, prefix="meta", **_: on_disk["m"] if prefix == "backfill_meta" else None))

    for old in (unstamped, outdated):
        on_disk["m"] = current
        assert mb.bootstrap_meta_registry(signal_ids=(sid,)) == [sid]
        on_disk["m"] = old
        with caplog.at_level("WARNING", logger=mb.logger.name):
            assert mb.bootstrap_meta_registry(signal_ids=(sid,)) == []
        assert not global_meta_registry.has(sid)
        assert "feature definitions" in caplog.text
        caplog.clear()
