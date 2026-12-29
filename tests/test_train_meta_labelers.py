"""
tests/test_train_meta_labelers.py
==================================
Offline tests for the meta-labeler training + runtime-registration wiring:

  scripts/train_meta_labelers.py   — trains + persists + updates registry
  ml/meta_bootstrap.py             — bootstrap_meta_registry() runtime wiring

Coverage
--------
1. train_signal() trains, persists a pickle, and populates the registry row
   (both signals; synthetic offline panel — no network). The registry row
   carries the wired-through CPCV metrics and a gate-derived ``deployable``.
2. bootstrap_meta_registry() registers a saved, DEPLOYABLE model so
   global_meta_registry.has(signal_id) is True afterward -- and refuses to
   register a saved model that fails the DSR>0.95/PBO<0.5 gate, or has no
   registry entry at all (fails closed), even though the pickle exists on
   disk. This check was added after a real gap: previously any saved pickle
   was registered unconditionally, so a meta-labeler proven statistically
   indistinguishable from noise would have silently started dampening live
   position sizing the moment its file existed.
3. bootstrap_meta_registry() is a strict no-op when no model exists (registry
   stays empty — current-behavior preservation).
4. bootstrap_meta_registry() respects settings.META_LABELING_ENABLED=False.
5. With a registered LOW-confidence labeler, SignalAggregator.aggregate() fires
   the meta_hard_gate and forces meta_label_composite to 0.0 (reuses the
   pattern from tests/test_meta_labeler_uplift.py).
6. A REAL CPCV run over the synthetic panel populates non-null numeric
   cpcv_dsr/pbo and ``deployable`` reflects the honest gate
   (registry_io.compute_deployable).
7. HONESTY: a genuinely-bad model (failing metrics) stays deployable:false, and
   the gate is genuinely applied (good metrics CAN flip it true) — it is never
   spoofed or hardcoded.

Most tests monkeypatch ``compute_cpcv_metrics`` to a fast deterministic stub
(``fast_cpcv`` fixture) so the suite stays quick; the dedicated CPCV test
(``test_real_cpcv_populates_metrics_and_gate``) runs the real evaluation once.

All tests reset the global registry between runs (autouse fixture) so state
never bleeds across tests.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import ml.meta_labeling as meta_labeling
from ml.meta_labeling import MetaLabeler, MetaLabelerRegistry
from ml.meta_bootstrap import bootstrap_meta_registry, META_LABELED_SIGNAL_IDS
import scripts.train_meta_labelers as trainer


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_registry():
    """Reset the global meta-registry before and after each test."""
    meta_labeling.global_meta_registry._labelers.clear()
    yield
    meta_labeling.global_meta_registry._labelers.clear()


@pytest.fixture(autouse=True)
def _fast_garch_vol(monkeypatch):
    """20-day realized vol in place of the GJR-GARCH fit.

    Training refits the estimator at every event date (hundreds of ~25 ms fits
    per train_signal() call). These tests cover wiring, not the volatility
    value; tests/test_meta_labeler_primary_score_parity.py runs the real fit.
    """
    from volatility.garch import GarchVolatilityEstimator

    monkeypatch.setattr(
        GarchVolatilityEstimator, "estimate_gjr_garch_volatility",
        lambda self, df: float(df["Close"].iloc[-21:].pct_change().std() * np.sqrt(252)),
    )


@pytest.fixture
def tmp_models_dir(tmp_path, monkeypatch):
    """Redirect all meta-labeler persistence to a temp dir so the real
    ml/models/ tree is never touched by the test suite."""
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    # MetaLabeler.save()/load_latest() read the module-level _MODELS_DIR.
    monkeypatch.setattr(meta_labeling, "_MODELS_DIR", models_dir)
    return models_dir


@pytest.fixture
def tmp_registry(tmp_path, monkeypatch):
    """Point the trainer's registry write at a temp copy of registry.yaml."""
    src = Path(trainer._REGISTRY_PATH)
    dst = tmp_path / "registry.yaml"
    dst.write_text(src.read_text())
    monkeypatch.setattr(trainer, "_REGISTRY_PATH", dst)
    return dst


# Deterministic non-null metrics used by the fast stub. DSR < 0.95 so the gate
# resolves deployable=False — matching the pre-existing "unvalidated" assertion
# while still exercising the real metric-wiring path (values flow through into
# the registry row instead of being hardcoded null).
_STUB_CPCV = {"dsr": 0.30, "pbo": 0.70, "mean_oos_sharpe": 0.42, "mean_oos_max_dd": -0.15}

# A deployable stub (DSR > 0.95 AND PBO < 0.5) for tests that need
# bootstrap_meta_registry() to actually register the model -- since it now
# refuses to register anything that fails the gate (see ml/meta_bootstrap.py),
# testing the "wiring works" path needs a genuinely-deployable registry row,
# not the (deliberately failing) default stub above.
_DEPLOYABLE_STUB_CPCV = {"dsr": 0.99, "pbo": 0.10, "mean_oos_sharpe": 1.2, "mean_oos_max_dd": -0.05}


@pytest.fixture
def fast_cpcv(monkeypatch):
    """Replace the real (slow) CPCV run with a fast deterministic stub.

    Used by the persistence / bootstrap tests that care about WIRING, not the
    exact metric values, so the suite doesn't pay for a full CPCV sweep in every
    train_signal() call. The dedicated CPCV test does NOT use this fixture.
    """
    monkeypatch.setattr(trainer, "compute_cpcv_metrics", lambda *a, **k: dict(_STUB_CPCV))
    return _STUB_CPCV


@pytest.fixture
def deployable_cpcv(monkeypatch):
    """Like ``fast_cpcv``, but the stub metrics clear the deployability gate."""
    monkeypatch.setattr(trainer, "compute_cpcv_metrics", lambda *a, **k: dict(_DEPLOYABLE_STUB_CPCV))
    return _DEPLOYABLE_STUB_CPCV


# ---------------------------------------------------------------------------
# 1. Training + persistence + registry population
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("signal_id", list(META_LABELED_SIGNAL_IDS))
def test_train_signal_persists_and_updates_registry(signal_id, tmp_models_dir, tmp_registry, fast_cpcv):
    """train_signal() trains, saves a pickle, and updates the registry row.

    The CPCV metrics are wired through from ``compute_cpcv_metrics`` (stubbed
    here for speed) into the registry row, and ``deployable`` is derived from
    them by the shared registry writer — never hardcoded.
    """
    path = trainer.train_signal(
        signal_id, force_synthetic=True, seed=3,
        models_dir=tmp_models_dir, registry_path=tmp_registry,
    )

    assert path is not None, f"{signal_id} should have trained on the synthetic panel"
    assert path.exists(), "saved pickle should exist on disk"
    assert path.parent == tmp_models_dir, "must save into the temp models dir"

    # The saved object round-trips as a trained MetaLabeler.
    reloaded = MetaLabeler.load(path)
    assert reloaded.signal_id == signal_id
    assert reloaded._model is not None
    assert reloaded._n_train_samples >= 30

    # Registry row populated (trained_date + n_train) and the CPCV metrics from
    # the stub are wired through; deployable is gate-derived (dsr 0.30 < 0.95).
    import yaml
    from ml.registry_io import compute_deployable
    data = yaml.safe_load(tmp_registry.read_text())
    row = data["models"][f"meta_labeler_{signal_id}"]
    assert row["trained_date"] is not None
    assert isinstance(row["n_train"], int) and row["n_train"] >= 30
    assert row["cpcv_dsr"] == fast_cpcv["dsr"], "CPCV DSR must be wired into the row"
    assert row["pbo"] == fast_cpcv["pbo"], "CPCV PBO must be wired into the row"
    assert row["cpcv_mean_oos_sharpe"] == fast_cpcv["mean_oos_sharpe"], (
        "CPCV mean OOS Sharpe must be wired into the row"
    )
    assert row["cpcv_mean_oos_max_dd"] == fast_cpcv["mean_oos_max_dd"], (
        "CPCV mean OOS max drawdown must be wired into the row"
    )
    assert row["deployable"] is compute_deployable(fast_cpcv["dsr"], fast_cpcv["pbo"])
    assert row["deployable"] is False, "dsr 0.30 fails the >0.95 gate → not deployable"


def test_train_signal_no_registry_flag_skips_yaml(tmp_models_dir, tmp_registry, fast_cpcv):
    """update_registry=False trains + saves but leaves the YAML untouched."""
    before = tmp_registry.read_text()
    path = trainer.train_signal(
        "timeseries_momentum", force_synthetic=True, update_registry=False, seed=5,
        models_dir=tmp_models_dir,
    )
    assert path is not None and path.exists()
    assert tmp_registry.read_text() == before, "registry should be unchanged"


# ---------------------------------------------------------------------------
# 1b. The two signals must train on genuinely different primary-signal
# definitions, not the same per-symbol momentum sign under two names.
# ---------------------------------------------------------------------------

def test_cross_sectional_signal_is_genuinely_cross_sectional_not_per_symbol():
    """Regression test for a real bug: cross_sectional_momentum's primary
    signal used to be computed identically to timeseries_momentum's (plain
    per-symbol momentum sign) -- the two meta-labelers only ever looked
    different because of an RNG seed that solely affected the synthetic-data
    fallback. On a live-data run the seed is irrelevant, so both labelers
    silently trained on the SAME primary signal under two different names.

    Construct a small deterministic panel where the cross-sectional ranking
    diverges from each symbol's own trailing-momentum sign, and assert the
    two signal definitions actually disagree somewhere -- not just happen to
    produce different floats.
    """
    dates = pd.date_range("2020-01-01", periods=300, freq="B")
    # Symbol A: strong uptrend (positive time-series momentum), but weaker
    # than B and C on average -- so cross-sectionally it can rank LOW even
    # though its own trailing return is positive.
    n = np.arange(300)
    a = pd.Series(100 * (1.0015 ** n), index=dates, name="A")
    b = pd.Series(100 * (1.004 ** n), index=dates, name="B")
    c = pd.Series(100 * (1.006 ** n), index=dates, name="C")
    panel = {"A": a, "B": b, "C": c}

    tsmom = trainer._build_primary_signal_series("timeseries_momentum", panel)
    csmom = trainer._build_primary_signal_series("cross_sectional_momentum", panel)

    # Time-series definition: every symbol here has positive trailing return
    # for the whole history, so its sign is always +1 (once the 252d window
    # is available).
    tsmom_a = tsmom["A"].dropna()
    assert (np.sign(tsmom_a) > 0).all()

    # Cross-sectional definition: A is the weakest performer of the three, so
    # its centered rank must be negative (bottom of the pack) on dates where
    # all three have a valid 12-1m return -- i.e. the two definitions
    # DISAGREE on A's sign, proving cross_sectional_momentum isn't just a
    # relabeled copy of timeseries_momentum.
    csmom_a = csmom["A"].dropna()
    assert len(csmom_a) > 0, "cross-sectional series should have valid dates once the panel warms up"
    assert (csmom_a < 0).all(), "A is the weakest of the three names and must rank in the bottom half"
    assert not tsmom_a.equals(csmom_a)


# ---------------------------------------------------------------------------
# 2. Runtime registration wires the model into the global registry
# ---------------------------------------------------------------------------

def test_bootstrap_registers_saved_model(tmp_models_dir, tmp_registry, deployable_cpcv):
    """After a DEPLOYABLE model is saved, bootstrap_meta_registry() registers it."""
    # Train + save into the temp models dir.
    labeler = trainer.train_signal(
        "timeseries_momentum", force_synthetic=True, seed=1,
        models_dir=tmp_models_dir, registry_path=tmp_registry,
    )
    assert labeler is not None

    # Registry starts empty (autouse fixture reset).
    assert not meta_labeling.global_meta_registry.has("timeseries_momentum")

    registered = bootstrap_meta_registry(
        signal_ids=("timeseries_momentum",), registry_path=tmp_registry
    )

    assert registered == ["timeseries_momentum"]
    assert meta_labeling.global_meta_registry.has("timeseries_momentum")


def test_bootstrap_skips_non_deployable_model(tmp_models_dir, tmp_registry, fast_cpcv):
    """A saved model that FAILS the DSR>0.95/PBO<0.5 gate must NOT be
    registered -- a pickle existing on disk is necessary but not sufficient.

    Regression test for a real gap: before this check existed,
    bootstrap_meta_registry() registered any saved pickle unconditionally,
    so a meta-labeler that was honestly evaluated as statistically
    indistinguishable from noise (this fixture's stub: dsr=0.30, pbo=0.70)
    would have silently started dampening live position sizing the moment
    its file existed, regardless of how badly it failed CPCV.
    """
    labeler = trainer.train_signal(
        "timeseries_momentum", force_synthetic=True, seed=1,
        models_dir=tmp_models_dir, registry_path=tmp_registry,
    )
    assert labeler is not None

    registered = bootstrap_meta_registry(
        signal_ids=("timeseries_momentum",), registry_path=tmp_registry
    )

    assert registered == [], "a non-deployable model must not be registered"
    assert not meta_labeling.global_meta_registry.has("timeseries_momentum")


def test_bootstrap_fails_closed_on_missing_registry(tmp_models_dir, fast_cpcv, tmp_path):
    """A saved model with NO accompanying registry entry (or an unreadable
    registry) must be treated as non-deployable, not assumed fine -- the
    absence of a deployability record is not evidence of quality."""
    labeler = trainer.train_signal(
        "timeseries_momentum", force_synthetic=True, update_registry=False, seed=1,
        models_dir=tmp_models_dir,
    )
    assert labeler is not None

    missing_registry_path = tmp_path / "does_not_exist.yaml"
    registered = bootstrap_meta_registry(
        signal_ids=("timeseries_momentum",), registry_path=missing_registry_path
    )

    assert registered == []
    assert not meta_labeling.global_meta_registry.has("timeseries_momentum")


def test_bootstrap_noop_when_no_model(tmp_models_dir):
    """Strict no-op: with no saved model, nothing is registered (current behavior)."""
    assert list(tmp_models_dir.glob("*.pkl")) == [], "temp dir must be empty"

    registered = bootstrap_meta_registry()

    assert registered == [], "no models → nothing registered"
    for sid in META_LABELED_SIGNAL_IDS:
        assert not meta_labeling.global_meta_registry.has(sid), (
            f"{sid} must NOT be registered when no model exists"
        )


def test_bootstrap_respects_disabled_setting(tmp_models_dir, tmp_registry, monkeypatch, deployable_cpcv):
    """META_LABELING_ENABLED=False disables registration even with a saved,
    deployable model (deployable so this test genuinely exercises the
    ENABLED flag rather than incidentally being blocked by the gate)."""
    trainer.train_signal(
        "timeseries_momentum", force_synthetic=True, seed=1,
        models_dir=tmp_models_dir, registry_path=tmp_registry,
    )

    from settings import settings
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", False)

    registered = bootstrap_meta_registry(
        signal_ids=("timeseries_momentum",), registry_path=tmp_registry
    )

    assert registered == []
    assert not meta_labeling.global_meta_registry.has("timeseries_momentum")



def _save_dummy_backfill_model(tmp_models_dir, signal_id, feature_names=None):
    from ml.meta_labeling import FEATURE_DEFINITIONS, MetaLabeler
    from sklearn.ensemble import RandomForestClassifier
    from datetime import datetime
    
    if feature_names is None:
        from ml.meta_bootstrap import LIVE_ROW_FEATURE_WHITELIST
        feature_names = list(LIVE_ROW_FEATURE_WHITELIST)
        
    labeler = MetaLabeler(signal_id=signal_id)
    labeler._model = RandomForestClassifier()
    labeler._feature_names = feature_names
    labeler._feature_definitions = FEATURE_DEFINITIONS
    labeler._n_train_samples = 100
    labeler._last_trained = datetime(2025, 1, 1)
    
    path = tmp_models_dir / f"backfill_meta_{signal_id}_20250101_130000.pkl"
    labeler.save(path)
    return path

def _save_dummy_afml_model(tmp_models_dir, signal_id, feature_names=None):
    from ml.meta_labeling import MetaLabeler
    from sklearn.ensemble import RandomForestClassifier
    from datetime import datetime
    
    if feature_names is None:
        from ml.meta_bootstrap import LIVE_ROW_FEATURE_WHITELIST
        feature_names = list(LIVE_ROW_FEATURE_WHITELIST)
        
    labeler = MetaLabeler(signal_id=signal_id)
    labeler._model = RandomForestClassifier()
    labeler._feature_names = feature_names
    labeler._n_train_samples = 100
    labeler._last_trained = datetime(2025, 1, 1)
    
    path = tmp_models_dir / f"meta_{signal_id}_20250101_130000.pkl"
    labeler.save(path)
    return path

def _set_registry_deployable(yaml_path, key, deployable=True, artifact_file=None):
    """Mark ``key`` deployable for the dummy pickle the helpers above save
    (sw074: the row's artifact_file must name the pickle bootstrap loads)."""
    import yaml
    with open(yaml_path, "r") as f:
        data = yaml.safe_load(f)
    if "models" not in data:
        data["models"] = {}
    if key not in data["models"]:
        data["models"][key] = {}
    if artifact_file is None:
        if key.startswith("meta_labeler_backfill_"):
            artifact_file = f"backfill_meta_{key[len('meta_labeler_backfill_'):]}_20250101_130000.pkl"
        elif key.startswith("meta_labeler_"):
            artifact_file = f"meta_{key[len('meta_labeler_'):]}_20250101_130000.pkl"
    data["models"][key]["artifact_file"] = artifact_file
    data["models"][key]["deployable"] = deployable
    data["models"][key]["cpcv_dsr"] = 0.99
    data["models"][key]["pbo"] = 0.01
    with open(yaml_path, "w") as f:
        yaml.safe_dump(data, f)

def test_bootstrap_backfill_bridge_disabled_by_default(tmp_models_dir, tmp_registry, monkeypatch):
    from settings import settings
    # even if enabled, if bridge disabled (default), no backfill
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", False)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
    
    _save_dummy_backfill_model(tmp_models_dir, "timeseries_momentum")
    _set_registry_deployable(tmp_registry, "meta_labeler_backfill_timeseries_momentum", True)
    
    from ml.meta_bootstrap import bootstrap_meta_registry
    registered = bootstrap_meta_registry(signal_ids=("timeseries_momentum",), registry_path=tmp_registry)
    assert registered == []

def test_bootstrap_registers_backfill_when_afml_absent_and_gate_clears(tmp_models_dir, tmp_registry, monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
    
    _save_dummy_backfill_model(tmp_models_dir, "timeseries_momentum")
    _set_registry_deployable(tmp_registry, "meta_labeler_backfill_timeseries_momentum", True)
    
    from ml.meta_bootstrap import bootstrap_meta_registry
    registered = bootstrap_meta_registry(signal_ids=("timeseries_momentum",), registry_path=tmp_registry)
    assert registered == ["timeseries_momentum"]

def test_bootstrap_prefers_afml_over_backfill_when_both_deployable(tmp_models_dir, tmp_registry, monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
    
    _save_dummy_afml_model(tmp_models_dir, "timeseries_momentum", ["ROC_20"])
    _save_dummy_backfill_model(tmp_models_dir, "timeseries_momentum", ["Vol_20"])
    _set_registry_deployable(tmp_registry, "meta_labeler_timeseries_momentum", True)
    _set_registry_deployable(tmp_registry, "meta_labeler_backfill_timeseries_momentum", True)
    
    from ml.meta_bootstrap import bootstrap_meta_registry
    registered = bootstrap_meta_registry(signal_ids=("timeseries_momentum",), registry_path=tmp_registry)
    assert registered == ["timeseries_momentum"]
    
    from ml.meta_labeling import global_meta_registry
    assert global_meta_registry.has("timeseries_momentum")
    # Actually wait, global_meta_registry.get_proba just returns a number. We need to check labeler object.
    # It's better to just check the loaded instance.
    labeler_obj = global_meta_registry._labelers["timeseries_momentum"]
    assert labeler_obj._feature_names == ["ROC_20"]

def test_bootstrap_falls_back_to_backfill_when_afml_not_deployable(tmp_models_dir, tmp_registry, monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
    
    _save_dummy_afml_model(tmp_models_dir, "timeseries_momentum", ["f_afml"])
    _save_dummy_backfill_model(tmp_models_dir, "timeseries_momentum") # features matching whitelist
    
    _set_registry_deployable(tmp_registry, "meta_labeler_timeseries_momentum", False)
    _set_registry_deployable(tmp_registry, "meta_labeler_backfill_timeseries_momentum", True)
    
    from ml.meta_bootstrap import bootstrap_meta_registry
    registered = bootstrap_meta_registry(signal_ids=("timeseries_momentum",), registry_path=tmp_registry)
    assert registered == ["timeseries_momentum"]
    
    from ml.meta_labeling import global_meta_registry
    labeler_obj = global_meta_registry._labelers["timeseries_momentum"]
    # Should be backfill model since backfill was deployable and AFML was not
    assert getattr(labeler_obj, "_feature_names", None) != ["f_afml"]

def test_bootstrap_refuses_registration_on_feature_incompatible_model(tmp_models_dir, tmp_registry, monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])
    
    # Save backfill model with incompatible features (e.g., 'not_a_whitelist_feature')
    _save_dummy_backfill_model(tmp_models_dir, "timeseries_momentum", ["not_a_whitelist_feature"])
    _set_registry_deployable(tmp_registry, "meta_labeler_backfill_timeseries_momentum", True)
    
    from ml.meta_bootstrap import bootstrap_meta_registry
    registered = bootstrap_meta_registry(signal_ids=("timeseries_momentum",), registry_path=tmp_registry)
    assert registered == []

def test_bootstrap_ignores_signal_not_in_eligible_list(tmp_models_dir, tmp_registry, monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", [])
    
    _save_dummy_backfill_model(tmp_models_dir, "timeseries_momentum")
    _set_registry_deployable(tmp_registry, "meta_labeler_backfill_timeseries_momentum", True)
    
    from ml.meta_bootstrap import bootstrap_meta_registry
    registered = bootstrap_meta_registry(signal_ids=("timeseries_momentum",), registry_path=tmp_registry)
    assert registered == []


def test_live_row_feature_whitelist_matches_the_real_live_row():
    """LIVE_ROW_FEATURE_WHITELIST is hand-copied from strategy_engine.py's
    real per-ticker `row` construction (plus the aggregator's own appended
    "primary_score" key) since there's no dynamic introspection path without
    executing the strategy engine. This is the drift-detection test the
    whitelist's own module comment promises: a future edit to either site
    that isn't mirrored to the other fails here, loudly, instead of silently
    letting the feature-compatibility gate wrongly admit or refuse a model."""
    import re

    from ml.meta_bootstrap import LIVE_ROW_FEATURE_WHITELIST

    src = Path(__file__).resolve().parent.parent / "strategy_engine.py"
    text = src.read_text()
    # The live row is built by StrategyEngine.build_signal_row() (shared by
    # evaluate_security and api/metrics_api.py since scoring-parity Phase 1).
    start = text.find("def build_signal_row(")
    assert start != -1, "Could not locate strategy_engine.py's build_signal_row()"
    match = re.search(r"return pd\.Series\(\{(.*?)\}\)", text[start:], re.DOTALL)
    assert match, "Could not locate build_signal_row()'s `return pd.Series({...})` construction"
    keys = set(re.findall(r'"([A-Za-z_0-9]+)":', match.group(1)))
    # The aggregator appends this key itself (signals/aggregator.py) before
    # querying the meta-labeler -- it's a real part of the live row shape.
    keys.add("primary_score")

    assert keys == set(LIVE_ROW_FEATURE_WHITELIST), (
        "ml/meta_bootstrap.py::LIVE_ROW_FEATURE_WHITELIST has drifted from "
        "strategy_engine.py's real live `row` construction -- update the "
        f"whitelist to match. Live row keys: {sorted(keys)}; "
        f"whitelist: {sorted(LIVE_ROW_FEATURE_WHITELIST)}"
    )


# ---------------------------------------------------------------------------
# 2b. ml/forecast_backfill_registry_bridge.py -- real, unmocked coverage
# ---------------------------------------------------------------------------
# Every step_7_register_live_meta_labelers() test in test_forecast_backfill.py
# monkeypatches compute_backfill_cpcv_metrics/register_backfill_model away
# (correctly, to keep that file's tests fast and focused on wiring) -- these
# tests call the REAL functions with real data so the CPCV/registry-write
# internals themselves are actually exercised, not just their return-value
# threading. This is the exact coverage gap the 6-agent audit found: prior to
# this test, nothing in the suite ever called these two functions unmocked.

def _synthetic_backfill_panel(n=220, seed=7):
    """A synthetic (X, signal_sign, target, dates) panel with genuine
    separable signal, sized comfortably above compute_backfill_cpcv_metrics's
    default min_events=100."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    f1 = rng.normal(size=n)
    f2 = rng.normal(size=n)
    X = pd.DataFrame({"RSI_2": f1, "SMA_5": f2})
    signal_sign = pd.Series(rng.choice([-1, 1], size=n), index=X.index)
    # Genuine (not pure-noise) relationship: target correlates with f1 so a
    # real classifier has something to learn, and DSR/PBO are measuring a
    # real (if modest) edge rather than an undefined degenerate case.
    prob_correct = 1.0 / (1.0 + np.exp(-f1))
    target = pd.Series((rng.random(n) < prob_correct).astype(int), index=X.index)
    return X, signal_sign, target, pd.Series(dates)


class TestComputeBackfillCpcvMetricsReal:
    def test_real_cpcv_run_returns_finite_metrics_not_none(self):
        from ml.forecast_backfill_registry_bridge import compute_backfill_cpcv_metrics

        X, signal_sign, target, dates = _synthetic_backfill_panel()
        result = compute_backfill_cpcv_metrics(
            X, signal_sign, target, dates, horizon_days=10, min_events=100,
        )
        assert result["cpcv_dsr"] is not None
        assert result["pbo"] is not None
        assert np.isfinite(result["cpcv_dsr"])
        assert np.isfinite(result["pbo"])
        assert 0.0 <= result["pbo"] <= 1.0
        # Audit w295: the metrics name the one candidate they describe.
        from ml.forecast_backfill_registry_bridge import _CANDIDATE_PARAMS
        assert result["selected_params"] in _CANDIDATE_PARAMS

    def test_selected_params_is_the_dsr_selected_candidate(self, monkeypatch):
        """selected_params is the candidate with the best MEAN in-sample
        Sharpe across paths -- the trial every DSR input describes."""
        import validation.metrics as metrics_module
        from ml.forecast_backfill_registry_bridge import (
            _CANDIDATE_PARAMS, compute_backfill_cpcv_metrics,
        )

        seen = {}
        real = metrics_module.run_cpcv_evaluation

        def _spy(**kwargs):
            inner = kwargs["strategy_fn"]
            is_sr = {}

            def _wrapped(*a):
                trials = inner(*a)
                for t in trials:
                    is_sr.setdefault(t["params"], []).append(
                        metrics_module.sharpe_ratio(t["train_returns"], freq=kwargs["freq"]))
                return trials

            out = real(**{**kwargs, "strategy_fn": _wrapped})
            seen["is_sr"], seen["out"] = is_sr, out
            return out

        monkeypatch.setattr(metrics_module, "run_cpcv_evaluation", _spy)
        X, signal_sign, target, dates = _synthetic_backfill_panel()
        result = compute_backfill_cpcv_metrics(
            X, signal_sign, target, dates, horizon_days=10, min_events=100,
        )
        best_label = max(seen["is_sr"], key=lambda k: np.nanmean(seen["is_sr"][k]))
        assert seen["out"]["selected_params"] == best_label
        assert str(result["selected_params"]) == best_label
        assert result["selected_params"] in _CANDIDATE_PARAMS

    def test_below_min_events_returns_honest_none(self):
        from ml.forecast_backfill_registry_bridge import compute_backfill_cpcv_metrics

        X, signal_sign, target, dates = _synthetic_backfill_panel(n=50)
        result = compute_backfill_cpcv_metrics(
            X, signal_sign, target, dates, horizon_days=10, min_events=100,
        )
        assert result == {"cpcv_dsr": None, "pbo": None, "mean_oos_sharpe": None, "selected_params": None}


class TestRegisterBackfillModelReal:
    def test_real_registration_writes_pickle_loadable_via_load_latest(self, tmp_models_dir, tmp_registry, monkeypatch):
        """End-to-end: a real fitted classifier, saved via the real
        register_backfill_model, must be loadable back via the exact same
        MetaLabeler.load_latest(signal_id, prefix="backfill_meta") call
        bootstrap_meta_registry()'s second loop uses -- proving the
        MODELS_DIR fix actually points at the directory the loader globs."""
        from sklearn.ensemble import RandomForestClassifier

        from ml.forecast_backfill_registry_bridge import register_backfill_model
        from ml.meta_labeling import MetaLabeler

        rng = np.random.default_rng(3)
        X = pd.DataFrame({"RSI_2": rng.normal(size=60), "SMA_5": rng.normal(size=60)})
        y = pd.Series(rng.integers(0, 2, size=60))
        clf = RandomForestClassifier(n_estimators=10, random_state=1).fit(X, y)

        registered, skip_reason = register_backfill_model(
            signal_id="rsi2_mean_reversion",
            horizon_days=10,
            model=clf,
            feature_names=["RSI_2", "SMA_5"],
            n_train=60,
            cpcv_result={"cpcv_dsr": 0.97, "pbo": 0.10, "mean_oos_sharpe": 1.2},
            hyperparameters={"n_estimators": 10},
            train_window={"start": "2024-01-01", "end": "2024-03-01", "n_dates": 42},
            registry_path=tmp_registry,
        )
        assert registered is True
        assert skip_reason is None

        loaded = MetaLabeler.load_latest("rsi2_mean_reversion", prefix="backfill_meta")
        assert loaded is not None
        assert loaded._feature_names == ["RSI_2", "SMA_5"]

        import yaml
        data = yaml.safe_load(tmp_registry.read_text())
        row = data["models"]["meta_labeler_backfill_rsi2_mean_reversion"]
        assert row["cpcv_dsr"] == 0.97
        assert row["pbo"] == 0.10
        assert row["n_train"] == 60
        assert row["deployable"] is True  # re-derived from cpcv_dsr/pbo, not passed in
        assert row["train_window"] == {"start": "2024-01-01", "end": "2024-03-01", "n_dates": 42}

    def test_feature_incompatible_model_never_writes_pickle_or_registry(self, tmp_models_dir, tmp_registry):
        from sklearn.ensemble import RandomForestClassifier

        from ml.forecast_backfill_registry_bridge import register_backfill_model

        clf = RandomForestClassifier().fit([[1, 2]], [1])
        before = list(tmp_models_dir.glob("*.pkl"))

        registered, skip_reason = register_backfill_model(
            signal_id="sector_quality_rank",
            horizon_days=10,
            model=clf,
            feature_names=["Totally_Fake_Feature_Not_In_Whitelist", "Another_Fake_One"],  # not in LIVE_ROW_FEATURE_WHITELIST
            n_train=1,
            cpcv_result={"cpcv_dsr": 0.99, "pbo": 0.01, "mean_oos_sharpe": 2.0},
            hyperparameters={},
            train_window={"start": "2024-01-01", "end": "2024-01-02", "n_dates": 1},
            registry_path=tmp_registry,
        )
        assert registered is False
        assert skip_reason is not None and "incompatible_features" in skip_reason
        after = list(tmp_models_dir.glob("*.pkl"))
        assert before == after  # no pickle was ever written

        import yaml
        data = yaml.safe_load(tmp_registry.read_text())
        row = data["models"]["meta_labeler_backfill_sector_quality_rank"]
        assert row["cpcv_dsr"] is None  # stub untouched


class TestSixEligibleSignalsFeatureCompatibility:
    """The actual deliverable: LIVE_ROW_FEATURE_WHITELIST now genuinely
    resolves every Forecast-Backfill-eligible signal's real,
    currently-declared meta_label_features -- previously this always failed
    for all of them, by construction, regardless of DSR/PBO. Features are
    imported directly from the real signal modules (not hand-copied
    literals) so this test can never silently go stale. (6 -> 4 eligible
    signals in 2026-09, step 3d': vrp_premium_selling and
    options_flow_sentiment were retired from live scoring.)"""

    @pytest.mark.parametrize("module_path,class_name", [
        ("signals.timeseries_momentum", "TimeSeriesMomentumSignal"),
        ("signals.cross_sectional_momentum", "CrossSectionalMomentumSignal"),
        ("signals.rsi2_mean_reversion", "RSI2MeanReversionSignal"),
        ("signals.sector_quality_rank", "SectorNeutralQualitySignal"),
    ])
    def test_eligible_signal_features_are_now_compatible(self, module_path, class_name):
        import importlib

        from ml.meta_bootstrap import check_feature_compatibility

        module = importlib.import_module(module_path)
        cls = getattr(module, class_name)
        features = getattr(cls, "meta_label_features", [])
        assert features, f"{class_name} has no meta_label_features declared"

        is_compat, missing = check_feature_compatibility(features)
        assert is_compat, f"{class_name}'s declared features still incompatible: {missing}"


# ---------------------------------------------------------------------------
# 3. End-to-end: registered LOW-confidence labeler fires the aggregator gate
# ---------------------------------------------------------------------------

def test_registered_low_confidence_fires_hard_gate(tmp_models_dir, monkeypatch):
    """A registered MetaLabeler returning P < 0.4 forces meta_label_composite=0.

    Reuses the aggregator wiring pattern from tests/test_meta_labeler_uplift.py.
    We register the low-confidence labeler directly into the (real) global
    registry — the bootstrap→save→load round-trip is exercised separately in
    ``test_bootstrap_registers_saved_model``; a locally-defined MetaLabeler
    subclass cannot be pickled, so we register the instance directly here while
    still driving the REAL global registry the aggregator queries.
    """
    from datetime import datetime as _dt
    from signals.aggregator import SignalAggregator
    from signals.registry import global_registry
    from signals.base import SignalContext
    from dto_models import MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO
    from settings import settings

    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    monkeypatch.setattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.4)

    # A MetaLabeler subclass that always returns P=0.1 (< META_LABEL_MIN_CONFIDENCE).
    class AlwaysLowMetaLabeler(MetaLabeler):
        def predict_proba_scalar(self, X):  # noqa: D401
            return 0.1

    low = AlwaysLowMetaLabeler(signal_id="timeseries_momentum")
    low._model = object()  # mark as "trained" so predict paths engage
    low._n_train_samples = 100
    try:
        meta_labeling.global_meta_registry.register(low)
        assert meta_labeling.global_meta_registry.has("timeseries_momentum")

        aggregator = SignalAggregator(global_registry)

        bar = MarketBarDTO(
            date=_dt(2024, 1, 1), ticker="AAPL",
            open_price=149.0, high_price=151.0, low_price=148.0,
            close_price=150.0, volume=1_000_000,
        )
        fundamentals = FundamentalDataDTO(
            ticker="AAPL", pe_ratio=25.0, pb_ratio=5.0, dividend_yield=0.01,
            book_value=30.0, eps_trailing=6.0, dividend_growth_rate=0.05,
            payout_ratio=0.3, sector="Technology", company_name="Apple Inc",
            market_cap=2_500_000_000_000.0,
        )
        macro = MacroEconomicDTO(
            yield_curve_10y_2y=0.5, vix_value=15.0, sahm_rule_indicator=0.1,
            high_yield_oas=300.0, inflation_rate=0.03,
        )
        context = SignalContext(bar=bar, fundamentals=fundamentals, macro=macro)
        row = pd.Series({
            "current_price": 150.0, "Close": 150.0, "RSI_2": 50.0, "SMA_5": 149.0,
            "SMA_200": 140.0, "ROC_12M": 0.1, "GARCH_Vol": 0.15, "garch_vol": 0.15,
            "sector": "Technology", "ticker": "AAPL",
            "forecast_price": 155.0, "trend_strength": 60.0, "atr": 2.0,
            "macd_line": 0.5, "macd_signal": 0.3, "aroon_osc": 40.0,
            "rsi": 55.0, "sortino_ratio": 1.0, "max_drawdown": 0.1,
            "relative_strength": 0.8, "edge_ratio": 1.2,
            "chandelier_long": 145.0, "chandelier_short": 155.0,
        })

        _, _, _, _, _, composite = aggregator.aggregate(row, context)

        assert composite == 0.0, (
            f"Expected meta_label_composite=0.0 when registered MetaLabeler P=0.1 "
            f"< 0.4, got {composite}"
        )
    finally:
        meta_labeling.global_meta_registry.unregister("timeseries_momentum")


# ---------------------------------------------------------------------------
# 4. Real CPCV populates non-null numeric metrics + honest deployability gate
# ---------------------------------------------------------------------------

def test_real_cpcv_populates_metrics_and_gate(tmp_models_dir, tmp_registry):
    """A REAL CPCV run writes non-null numeric cpcv_dsr/pbo and a gate-derived
    deployable flag (NOT the fast stub — this is the end-to-end honesty check).

    Uses a small universe to keep the single real CPCV sweep bounded.
    """
    import yaml
    from ml.registry_io import compute_deployable

    small_universe = ("AAPL", "MSFT", "SPY", "JPM")
    path = trainer.train_signal(
        "timeseries_momentum",
        force_synthetic=True,
        seed=3,
        universe=small_universe,
        models_dir=tmp_models_dir,
        registry_path=tmp_registry,
    )
    assert path is not None and path.exists()

    data = yaml.safe_load(tmp_registry.read_text())
    row = data["models"]["meta_labeler_timeseries_momentum"]

    # Non-null numeric metrics (no fabrication, but no longer structurally null).
    assert row["cpcv_dsr"] is not None, "CPCV DSR must be populated by a real run"
    assert row["pbo"] is not None, "CPCV PBO must be populated by a real run"
    assert isinstance(row["cpcv_dsr"], float)
    assert isinstance(row["pbo"], float)
    assert 0.0 <= row["pbo"] <= 1.0, "PBO is a probability in [0, 1]"
    # The real CPCV mean OOS Sharpe also reaches the row now (previously
    # silently discarded before reaching update_model_metrics).
    assert row["cpcv_mean_oos_sharpe"] is not None
    assert isinstance(row["cpcv_mean_oos_sharpe"], float)
    # mean_oos_max_dd is honestly None (CONSTRAINT #4), never passed through
    # from run_cpcv_evaluation: _meta_gated_returns produces a discrete
    # per-event +-1 R-multiple-of-barrier-width outcome, not a compoundable
    # fractional-of-capital return, so a compounded-equity-curve drawdown is
    # not a meaningful statistic here (see compute_cpcv_metrics' docstring —
    # this used to silently read exactly 1.0 for almost any realistic
    # win/loss mix, regardless of the model's actual OOS quality).
    assert row["cpcv_mean_oos_max_dd"] is None

    # deployable is the HONEST gate applied to the real metrics — never spoofed.
    assert row["deployable"] is compute_deployable(row["cpcv_dsr"], row["pbo"])


def test_compute_cpcv_metrics_never_passes_through_a_fabricated_max_dd(monkeypatch):
    """Regression test for a real bug: ``compute_cpcv_metrics`` used to pass
    ``run_cpcv_evaluation``'s ``mean_oos_max_dd`` straight through, even though
    ``_meta_gated_returns`` feeds it a discrete per-event +-1 R-multiple-of-
    barrier-width outcome (win/flat/loss), not a compoundable fractional-of-
    capital return. Compounding that series -- ``(1 + returns).cumprod()`` --
    either explodes (a win doubles "equity") or, more commonly, permanently
    zeroes equity the moment any single event loses (a -1 outcome reads as a
    total, un-recoverable capital wipeout). With any realistic mix of gated
    wins/losses this pinned the reported drawdown at *exactly* 1.0 regardless
    of the model's real OOS quality -- confirmed live for both
    ``meta_labeler_timeseries_momentum`` (mean OOS Sharpe -0.73) and
    ``meta_labeler_cross_sectional_momentum`` (mean OOS Sharpe +0.30): opposite
    Sharpe signs, identical fabricated-looking 1.0 drawdown.

    Stubs ``run_cpcv_evaluation`` itself (isolating this from any real LightGBM
    fit/CPCV sweep) with a fake result whose ``mean_oos_max_dd`` is the exact
    degenerate value the real bug produced, and asserts ``compute_cpcv_metrics``
    reports ``None`` (CONSTRAINT #4 — honest, not a coerced 1.0) while still
    passing through the perfectly legitimate ``dsr``/``pbo``/``mean_oos_sharpe``.
    """
    n = 200
    idx = pd.RangeIndex(n)
    X = pd.DataFrame({"feat_a": np.linspace(0.0, 1.0, n)}, index=idx)
    y_primary = pd.Series(np.resize([1.0, -1.0, 1.0], n), index=idx)
    y_barrier = pd.Series(np.resize([1.0, 1.0, -1.0], n), index=idx)

    fake_result = {
        "paths": [{"path_id": (0, 1), "sharpe": 0.3, "returns": [0.0], "params": "x"}],
        "dsr": 0.005,
        "pbo": 0.2,
        "mean_oos_sharpe": 0.30,
        # The exact degenerate value the real bug produced for BOTH flagged
        # models, despite their opposite-signed mean_oos_sharpe.
        "mean_oos_max_dd": 1.0,
    }
    monkeypatch.setattr(trainer, "run_cpcv_evaluation", lambda *a, **k: dict(fake_result))

    event_dates = pd.bdate_range("2023-01-02", periods=n)
    result = trainer.compute_cpcv_metrics(
        X, y_primary, y_barrier,
        event_dates=event_dates, t1=event_dates + pd.offsets.BDay(21), min_events=60,
    )

    assert result["dsr"] == pytest.approx(0.005)
    assert result["pbo"] == pytest.approx(0.2)
    assert result["mean_oos_sharpe"] == pytest.approx(0.30)
    assert result["mean_oos_max_dd"] is None, (
        "mean_oos_max_dd must never be coerced from run_cpcv_evaluation's "
        "compounded-equity-curve drawdown -- it is not a valid statistic for "
        "_meta_gated_returns' discrete +-1 R-multiple outcome series."
    )


def test_bad_model_stays_non_deployable_gate_is_genuine(tmp_models_dir, tmp_registry, monkeypatch):
    """HONESTY: metrics failing the gate → deployable:false; passing → true.

    Proves ``deployable`` is derived from the CPCV metrics (via
    registry_io.compute_deployable), not hardcoded — a genuinely-bad model is
    honestly non-deployable, and the gate CAN flip true only when the metrics
    actually clear DSR>0.95 AND PBO<0.5.
    """
    import yaml
    from settings import settings

    # Each case retrains over the previous one; this test is about the gate's
    # honesty, not the champion/challenger check (tests/test_model_promotion.py),
    # which would otherwise keep the (0.99, 0.90) model over (0.40, 0.10).
    monkeypatch.setattr(settings, "ML_CHAMPION_CHALLENGER_ENABLED", False)

    # (dsr, pbo, expected_deployable)
    cases = [
        (0.40, 0.90, False),   # bad DSR + bad PBO
        (0.99, 0.90, False),   # good DSR but overfit (PBO ≥ 0.5)
        (0.40, 0.10, False),   # low overfit but DSR fails
        (0.99, 0.10, True),    # only this clears BOTH gates
    ]
    for i, (dsr, pbo, expected) in enumerate(cases):
        monkeypatch.setattr(
            trainer, "compute_cpcv_metrics",
            lambda *a, _d=dsr, _p=pbo, **k: {"dsr": _d, "pbo": _p, "mean_oos_sharpe": 0.5},
        )
        path = trainer.train_signal(
            "timeseries_momentum", force_synthetic=True, seed=10 + i,
            models_dir=tmp_models_dir, registry_path=tmp_registry,
        )
        assert path is not None

        data = yaml.safe_load(tmp_registry.read_text())
        row = data["models"]["meta_labeler_timeseries_momentum"]
        assert row["cpcv_dsr"] == dsr and row["pbo"] == pbo
        assert row["deployable"] is expected, (
            f"dsr={dsr}, pbo={pbo} should give deployable={expected}, "
            f"got {row['deployable']}"
        )


def test_update_registry_row_dual_persists_when_unoverridden(tmp_path, monkeypatch):
    """When _REGISTRY_PATH is default and registry_path=None, _update_registry_row
    passes path=None to update_model_metrics, dual-writing to LOCAL_DATA_ROOT."""
    from settings import settings
    import ml.registry_io as reg_io
    import yaml

    fake_local = tmp_path / "stockpy_local"
    local_reg = fake_local / "ml_models" / "registry.yaml"
    local_reg.parent.mkdir(parents=True)
    local_reg.write_text("""
models:
  meta_labeler_timeseries_momentum:
    role: meta_labeler
    trained_date: '2026-08-01'
    cpcv_dsr: 0.1
    pbo: 0.8
    deployable: false
""", encoding="utf-8")

    fake_repo_reg = tmp_path / "repo_ml" / "registry.yaml"
    fake_repo_reg.parent.mkdir(parents=True)
    fake_repo_reg.write_text(local_reg.read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", fake_local)
    monkeypatch.setattr(reg_io, "_DEFAULT_REGISTRY_PATH", fake_repo_reg)
    monkeypatch.setattr(trainer, "_DEFAULT_REGISTRY_PATH", fake_repo_reg)
    monkeypatch.setattr(trainer, "_REGISTRY_PATH", fake_repo_reg)

    # Call _update_registry_row with default registry_path=None and default _REGISTRY_PATH
    success = trainer._update_registry_row(
        "timeseries_momentum",
        trained_date="2026-08-15",
        cpcv_dsr=0.99,
        pbo=0.1,
        n_train=500,
        registry_path=None,
    )
    assert success is True

    # Assert that LOCAL_DATA_ROOT's registry was updated!
    data = yaml.safe_load(local_reg.read_text(encoding="utf-8"))
    row = data["models"]["meta_labeler_timeseries_momentum"]
    assert row["trained_date"] == "2026-08-15"
    assert row["cpcv_dsr"] == 0.99
    assert row["deployable"] is True



# ---------------------------------------------------------------------------
# Audit w010 (2026-11-30): meta-labeler CPCV purges in TIME, on the real t1
# ---------------------------------------------------------------------------

def _synthetic_event_set(universe=("AAPL", "MSFT", "JPM", "XOM"), seed=3):
    panel = trainer._build_price_panel(universe, force_synthetic=True, seed=seed)
    primary = trainer._build_primary_signal_series("timeseries_momentum", panel)
    return panel, trainer._assemble_training_set(panel, primary)


def _cross_block_leaks(dates, t1, n_splits=6, n_test_splits=2, purge_t1="same"):
    """Count training events whose [date, t1] window overlaps a test event's
    window, for the REAL CombinatorialPurgedCV split on (dates, t1)."""
    from validation.purged_cv import CombinatorialPurgedCV

    X = pd.DataFrame({"f": np.zeros(len(dates))}, index=pd.DatetimeIndex(dates))
    split_t1 = pd.Series(pd.DatetimeIndex(t1), index=X.index) if purge_t1 == "same" else None
    start = pd.DatetimeIndex(dates).to_numpy()
    end = pd.DatetimeIndex(t1).to_numpy()
    leaks = 0
    cv = CombinatorialPurgedCV(n_splits=n_splits, n_test_splits=n_test_splits)
    for train_idx, test_idx, _ in cv.split(X, None, split_t1):
        te_s, te_e = start[test_idx], end[test_idx]
        for tr in train_idx:
            if ((start[tr] <= te_e) & (te_s <= end[tr])).any():
                leaks += 1
    return leaks


def test_assembled_events_are_date_sorted_with_barrier_t1():
    _, (X, yp, yb, times) = _synthetic_event_set()
    assert len(X) == len(yp) == len(yb) == len(times) > 60
    assert list(times.columns) == ["date", "t1"]
    dates = pd.DatetimeIndex(times["date"])
    assert dates.is_monotonic_increasing, "events must be in DATE order, not symbol-stacked"
    t1 = pd.DatetimeIndex(times["t1"])
    assert (t1 >= dates).all()
    # Labels span real windows (the 21-business-day vertical barrier), not 0 days.
    assert ((t1 - dates) > pd.Timedelta(days=7)).any()


def test_train_signal_cpcv_gets_date_index_and_real_t1(tmp_models_dir, tmp_registry, monkeypatch):
    """train_signal must hand run_cpcv_evaluation the events in DATE order
    with their barrier ends as t1 (it used to pass a symbol-stacked
    RangeIndex and t1=None, so CPCV blocks were symbols and nothing purged)."""
    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return {"paths": []}

    monkeypatch.setattr(trainer, "run_cpcv_evaluation", _capture)
    trainer.train_signal(
        "timeseries_momentum", force_synthetic=True, seed=3,
        universe=("AAPL", "MSFT", "JPM", "XOM"),
        models_dir=tmp_models_dir, registry_path=tmp_registry,
    )
    X, t1 = captured["X"], captured["t1"]
    assert t1 is not None
    assert isinstance(X.index, pd.DatetimeIndex) and X.index.is_monotonic_increasing
    assert len(t1) == len(X) and (t1.to_numpy() >= X.index.to_numpy()).all()
    assert _cross_block_leaks(X.index, t1.to_numpy()) == 0


def test_cpcv_split_on_the_real_t1_leaves_no_overlapping_training_event():
    _, (_X, _yp, _yb, times) = _synthetic_event_set()
    assert _cross_block_leaks(times["date"], times["t1"]) == 0


def test_the_old_unpurged_split_did_leak():
    """Pins the failure mode: the same date-ordered events split without t1
    (the pre-fix call) keep training events whose barrier windows overlap the
    test blocks."""
    _, (_X, _yp, _yb, times) = _synthetic_event_set()
    assert _cross_block_leaks(times["date"], times["t1"], purge_t1=None) > 0


def test_compute_cpcv_metrics_fails_closed_without_event_times(monkeypatch):
    called = []
    monkeypatch.setattr(trainer, "run_cpcv_evaluation", lambda **k: called.append(k) or {"paths": []})
    n = 120
    X = pd.DataFrame({"feat_a": np.linspace(0.0, 1.0, n)})
    yp = pd.Series(np.resize([1.0, -1.0], n))
    yb = pd.Series(np.resize([1.0, -1.0, 0.0], n))
    result = trainer.compute_cpcv_metrics(X, yp, yb, min_events=60)
    assert result == {"dsr": None, "pbo": None, "mean_oos_sharpe": None, "mean_oos_max_dd": None}
    assert called == [], "an un-purged CPCV must never run"


def test_cusum_event_sampling_is_lookahead_free():
    """Perturbation proof for the trailing CUSUM threshold: a huge volatility
    burst after a cut must not change which dates before the cut become
    events, or their features. (The old full-sample median vol threshold
    moved with future volatility.)"""
    close = trainer._synthetic_price_series("AAPL", n_days=900, seed=1)
    primary = close.pct_change(252)
    cut = close.index[600]
    rng = np.random.default_rng(9)
    log_ret = np.log(close / close.shift(1)).fillna(0.0).to_numpy().copy()
    log_ret[601:] = rng.normal(0.0, 0.10, len(log_ret) - 601)
    mutated = pd.Series(close.iloc[0] * np.exp(np.cumsum(log_ret)), index=close.index)
    mutated.iloc[0] = close.iloc[0]
    mutated_primary = mutated.pct_change(252)

    Xa, _, _, _ = trainer._events_features_labels_for_symbol(close, primary_signal=primary)
    Xb, _, _, _ = trainer._events_features_labels_for_symbol(mutated, primary_signal=mutated_primary)
    before_a = Xa.loc[Xa.index <= cut]
    before_b = Xb.loc[Xb.index <= cut]
    assert len(before_a) > 5
    assert before_a.index.equals(before_b.index)
    pd.testing.assert_frame_equal(before_a, before_b)



# ---------------------------------------------------------------------------
# Audit w137 (2026-11-30): synthetic-data runs never write shared state
# ---------------------------------------------------------------------------

class TestSyntheticRunNeverWritesSharedState:
    def test_force_synthetic_without_isolated_paths_refuses_before_any_work(self, monkeypatch):
        def _boom(*a, **k):
            raise AssertionError("must refuse before building a panel")

        monkeypatch.setattr(trainer, "_build_price_panel", _boom)
        with pytest.raises(ValueError, match="synthetic"):
            trainer.train_signal("timeseries_momentum", force_synthetic=True)

    def test_force_synthetic_with_models_dir_but_shared_registry_refuses(self, tmp_path, monkeypatch):
        monkeypatch.setattr(trainer, "_build_price_panel", lambda *a, **k: pytest.fail("ran"))
        with pytest.raises(ValueError, match="synthetic"):
            trainer.train_signal(
                "timeseries_momentum", force_synthetic=True, models_dir=tmp_path,
            )

    def test_force_synthetic_no_registry_needs_only_models_dir(self, tmp_path, fast_cpcv):
        path = trainer.train_signal(
            "timeseries_momentum", force_synthetic=True, update_registry=False,
            seed=2, models_dir=tmp_path,
        )
        assert path is not None and path.parent == tmp_path


# ---------------------------------------------------------------------------
# sw199 (2026-11): CPCV declares the 21-day triple-barrier horizon
# ---------------------------------------------------------------------------

def test_cpcv_declares_the_triple_barrier_horizon(tmp_models_dir, tmp_registry, monkeypatch):
    """The CPCV over 21-day barrier outcomes must annualize at 252/21 and
    deflate the DSR sample count for the overlap. Before sw199 no horizon,
    step or freq was passed, so the outcomes were annualized as if daily and
    counted as independent, overstating the Sharpe/DSR behind ``deployable``."""
    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return {"paths": []}

    monkeypatch.setattr(trainer, "run_cpcv_evaluation", _capture)
    trainer.train_signal(
        "timeseries_momentum", force_synthetic=True, seed=3,
        universe=("AAPL", "MSFT", "JPM", "XOM"),
        models_dir=tmp_models_dir, registry_path=tmp_registry,
    )
    assert captured["return_horizon_days"] == 21
    assert captured["freq"] == pytest.approx(252 / 21)
    assert captured["sampling_step_days"] is not None
    assert 0 < captured["sampling_step_days"] <= 21


# ---------------------------------------------------------------------------
# sw198 (2026-11): a live run never trains on synthetic substitutes
# ---------------------------------------------------------------------------

def _fake_store_closes(universe, lookback_days, force=False):
    """``_load_store_closes`` stand-in (live closes now come from the FMP bar
    store): real-looking bars for some symbols, nothing for ``FAIL`` (the
    store could not serve it) and a too-short history for ``SHORT``."""
    out = {}
    for symbol in universe:
        if symbol == "FAIL":
            continue
        n = 50 if symbol == "SHORT" else 400
        idx = pd.bdate_range("2020-01-01", periods=n)
        out[symbol] = pd.Series(100.0 + np.cumsum(np.resize([0.5, -0.3, 0.2], n)), index=idx)
    return out


def test_live_panel_drops_failed_and_short_symbols_instead_of_synthesizing(monkeypatch):
    monkeypatch.setattr(trainer, "_load_store_closes", _fake_store_closes)
    synth_calls = []
    monkeypatch.setattr(
        trainer, "_synthetic_price_series",
        lambda *a, **k: synth_calls.append(a) or pytest.fail("synthetic fallback on a live run"),
    )
    panel = trainer._build_price_panel(("AAPL", "FAIL", "SHORT", "MSFT"), force_synthetic=False)
    assert set(panel) == {"AAPL", "MSFT"}
    assert synth_calls == []


def test_live_run_with_no_data_writes_nothing(tmp_path, monkeypatch):
    """The store serves nothing: nothing is trained, no pickle and no registry
    row are written (it used to train on an all-synthetic panel and save it)."""
    monkeypatch.setattr(trainer, "_load_store_closes", lambda *a, **k: {})
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    registry = tmp_path / "registry.yaml"
    path = trainer.train_signal(
        "timeseries_momentum", force_synthetic=False,
        universe=("AAPL", "MSFT"), models_dir=models_dir, registry_path=registry,
    )
    assert path is None
    assert list(models_dir.iterdir()) == []
    assert not registry.exists()


# ---------------------------------------------------------------------------
# sw074 (2026-11): a deployable verdict covers only its own artifact
# ---------------------------------------------------------------------------

def _bridge_enabled(monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", ["timeseries_momentum"])


def test_bootstrap_refuses_a_pickle_the_deployable_row_does_not_name(tmp_models_dir, tmp_registry, monkeypatch):
    """A newer backfill pickle whose registry update never landed sits next
    to the previous run's deployable:true row naming an OLDER artifact. The
    verdict does not cover the newer model: bootstrap must not register it."""
    _bridge_enabled(monkeypatch)
    _save_dummy_backfill_model(tmp_models_dir, "timeseries_momentum")
    _set_registry_deployable(
        tmp_registry, "meta_labeler_backfill_timeseries_momentum", True,
        artifact_file="backfill_meta_timeseries_momentum_20240101_120000.pkl",
    )
    from ml.meta_bootstrap import bootstrap_meta_registry
    assert bootstrap_meta_registry(signal_ids=("timeseries_momentum",), registry_path=tmp_registry) == []


def test_bootstrap_refuses_a_deployable_row_with_no_artifact_file(tmp_models_dir, tmp_registry, monkeypatch):
    _bridge_enabled(monkeypatch)
    _save_dummy_backfill_model(tmp_models_dir, "timeseries_momentum")
    import yaml
    data = yaml.safe_load(tmp_registry.read_text())
    row = data["models"].setdefault("meta_labeler_backfill_timeseries_momentum", {})
    row.update({"deployable": True, "cpcv_dsr": 0.99, "pbo": 0.01, "artifact_file": None})
    tmp_registry.write_text(yaml.safe_dump(data))
    from ml.meta_bootstrap import bootstrap_meta_registry
    assert bootstrap_meta_registry(signal_ids=("timeseries_momentum",), registry_path=tmp_registry) == []


def test_failed_registry_update_removes_the_new_backfill_pickle(tmp_models_dir, tmp_registry, monkeypatch):
    """register_backfill_model saves the pickle before the row update; when
    the update fails the pickle must be removed (it used to stay, newest on
    disk, under the previous run's deployable verdict)."""
    from sklearn.ensemble import RandomForestClassifier

    import ml.registry_io as registry_io
    from ml.forecast_backfill_registry_bridge import register_backfill_model

    def _boom(*a, **k):
        raise OSError("registry.yaml not writable")

    monkeypatch.setattr(registry_io, "update_model_metrics", _boom)
    rng = np.random.default_rng(3)
    X = pd.DataFrame({"RSI_2": rng.normal(size=60), "SMA_5": rng.normal(size=60)})
    clf = RandomForestClassifier(n_estimators=5, random_state=1).fit(X, rng.integers(0, 2, size=60))
    registered, reason = register_backfill_model(
        signal_id="rsi2_mean_reversion", horizon_days=10, model=clf,
        feature_names=["RSI_2", "SMA_5"], n_train=60,
        cpcv_result={"cpcv_dsr": 0.97, "pbo": 0.10, "mean_oos_sharpe": 1.2},
        hyperparameters={}, train_window={"start": "2024-01-01", "end": "2024-03-01", "n_dates": 42},
        registry_path=tmp_registry,
    )
    assert registered is False and "not writable" in reason
    assert list(tmp_models_dir.glob("*.pkl")) == []


# ---------------------------------------------------------------------------
# br004 (batch review 18, 2026-12): a thin price panel is refused before any write
# ---------------------------------------------------------------------------

_PANEL_UNIVERSE_10 = tuple(f"S{i:02d}" for i in range(10))


def _serve_first(n_served):
    """``_load_store_closes`` stand-in serving long random-walk bars for only
    the first ``n_served`` requested symbols (the rest come back missing)."""
    def _load(universe, lookback_days, force=False):
        return {
            sym: trainer._synthetic_price_series(sym, n_days=900, seed=i)
            for i, sym in enumerate(universe) if i < n_served
        }
    return _load


def test_thin_panel_5_of_10_is_refused_and_writes_nothing(
    tmp_path, tmp_registry, monkeypatch, deployable_cpcv, caplog,
):
    monkeypatch.setattr(trainer, "_load_store_closes", _serve_first(5))
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    registry = tmp_registry
    registry_before = registry.read_bytes()
    with caplog.at_level("WARNING"):
        path = trainer.train_signal(
            "timeseries_momentum", universe=_PANEL_UNIVERSE_10,
            models_dir=models_dir, registry_path=registry,
        )
    assert path is None
    assert list(models_dir.iterdir()) == []
    assert registry.read_bytes() == registry_before
    msgs = [r.getMessage() for r in caplog.records if "timeseries_momentum" in r.getMessage()]
    assert any("5/10" in m and "80%" in m for m in msgs)


def test_panel_9_of_10_still_trains(tmp_path, tmp_registry, monkeypatch, deployable_cpcv):
    monkeypatch.setattr(trainer, "_load_store_closes", _serve_first(9))
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    registry = tmp_registry
    registry_before = registry.read_bytes()
    path = trainer.train_signal(
        "timeseries_momentum", universe=_PANEL_UNIVERSE_10,
        models_dir=models_dir, registry_path=registry,
    )
    assert path is not None and path.exists()
    assert registry.read_bytes() != registry_before, "the registry row was written"


def test_thin_panel_leaves_existing_model_and_registry_row_byte_identical(
    tmp_path, tmp_registry, monkeypatch, deployable_cpcv,
):
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    registry = tmp_registry
    # A good prior run on a full panel.
    monkeypatch.setattr(trainer, "_load_store_closes", _serve_first(10))
    first = trainer.train_signal(
        "timeseries_momentum", universe=_PANEL_UNIVERSE_10,
        models_dir=models_dir, registry_path=registry,
    )
    assert first is not None
    before_files = {p.name: p.read_bytes() for p in models_dir.iterdir()}
    before_registry = registry.read_bytes()

    monkeypatch.setattr(trainer, "_load_store_closes", _serve_first(4))
    again = trainer.train_signal(
        "timeseries_momentum", universe=_PANEL_UNIVERSE_10,
        models_dir=models_dir, registry_path=registry,
    )
    assert again is None
    assert {p.name: p.read_bytes() for p in models_dir.iterdir()} == before_files
    assert registry.read_bytes() == before_registry


def test_cross_sectional_signal_needs_eight_names_even_at_full_coverage(
    tmp_path, tmp_registry, monkeypatch, deployable_cpcv,
):
    universe6 = _PANEL_UNIVERSE_10[:6]
    monkeypatch.setattr(trainer, "_load_store_closes", _serve_first(6))

    xs_models = tmp_path / "xs_models"
    xs_models.mkdir()
    xs_registry = tmp_registry
    xs_before = xs_registry.read_bytes()
    assert trainer.train_signal(
        "cross_sectional_momentum", universe=universe6,
        models_dir=xs_models, registry_path=xs_registry,
    ) is None
    assert list(xs_models.iterdir()) == []
    assert xs_registry.read_bytes() == xs_before

    # The same 6 names are fine for a non-cross-sectional signal.
    ts_models = tmp_path / "ts_models"
    ts_models.mkdir()
    ts_path = trainer.train_signal(
        "timeseries_momentum", universe=universe6,
        models_dir=ts_models, registry_path=tmp_registry,
    )
    assert ts_path is not None and ts_path.exists()


# ---------------------------------------------------------------------------
# Champion/challenger check (ml/model_promotion.py) wired into train_signal
# ---------------------------------------------------------------------------


class TestMetaChampionChallenger:
    """A retrained meta-labeler replaces the live one only when it is not
    clearly worse; a loser goes to ``challengers/`` and the row is untouched."""

    _CHAMPION_FILE = "meta_timeseries_momentum_20260101.pkl"

    @pytest.fixture
    def champion(self, tmp_models_dir, tmp_registry):
        from ml import registry_io

        (tmp_models_dir / self._CHAMPION_FILE).write_bytes(b"champion-pickle")
        registry_io.update_model_metrics(
            "meta_labeler_timeseries_momentum", trained_date="2026-01-01",
            cpcv_dsr=0.99, pbo=0.10, n_train=100, path=tmp_registry,
            artifact_file=self._CHAMPION_FILE,
        )
        return {"models_dir": tmp_models_dir, "registry": tmp_registry,
                "registry_bytes": tmp_registry.read_bytes()}

    @staticmethod
    def _cpcv(monkeypatch, stub):
        monkeypatch.setattr(trainer, "compute_cpcv_metrics", lambda *a, **k: dict(stub))

    def _train(self, champion, **kw):
        return trainer.train_signal(
            "timeseries_momentum", force_synthetic=True, seed=3,
            models_dir=champion["models_dir"], registry_path=champion["registry"], **kw,
        )

    def test_worse_challenger_is_kept_out_of_the_live_dir(self, champion, monkeypatch):
        import json
        from ml.model_promotion import PROMOTION_LOG_NAME

        self._cpcv(monkeypatch, _STUB_CPCV)  # DSR 0.30 / PBO 0.70: not deployable
        path = self._train(champion)
        assert path is not None and path.parent.name == "challengers"
        assert path.is_file()
        # Only the champion is in the live dir, so load_latest still picks it.
        live = sorted(p.name for p in champion["models_dir"].glob("meta_*.pkl"))
        assert live == [self._CHAMPION_FILE]
        assert champion["registry"].read_bytes() == champion["registry_bytes"]
        rec = json.loads((champion["models_dir"] / PROMOTION_LOG_NAME).read_text().splitlines()[0])
        assert rec["model_key"] == "meta_labeler_timeseries_momentum"
        assert rec["promote"] is False and rec["reason"] == "only_champion_deployable"

    def test_better_challenger_is_promoted(self, champion, monkeypatch):
        import yaml

        self._cpcv(monkeypatch, {"dsr": 0.995, "pbo": 0.05, "mean_oos_sharpe": 1.3,
                                 "mean_oos_max_dd": None})
        path = self._train(champion)
        assert path is not None and path.parent == champion["models_dir"]
        row = yaml.safe_load(champion["registry"].read_text())["models"]["meta_labeler_timeseries_momentum"]
        assert row["artifact_file"] == path.name and row["deployable"] is True

    def test_force_promote_overrides_the_check(self, champion, monkeypatch):
        self._cpcv(monkeypatch, _STUB_CPCV)
        path = self._train(champion, force_promote=True)
        assert path is not None and path.parent == champion["models_dir"]

    def test_no_registry_run_is_not_checked(self, champion, monkeypatch):
        self._cpcv(monkeypatch, _STUB_CPCV)
        path = self._train(champion, update_registry=False)
        assert path is not None and path.parent == champion["models_dir"]
        assert champion["registry"].read_bytes() == champion["registry_bytes"]


def test_retrain_all_reports_a_kept_meta_labeler(tmp_path, monkeypatch):
    """retrain_models marks a challenger saved under challengers/ as not promoted."""
    import scripts.retrain_models as rm

    monkeypatch.setattr(rm, "run_training", lambda *a, **k: {
        "dsr": None, "pbo": None, "n_train": 0, "model_path": None, "promoted": False,
    })
    kept = tmp_path / "challengers" / "meta_x_20261229.pkl"
    monkeypatch.setattr(rm, "train_signal", lambda *a, **k: kept)
    report = rm.retrain_all(signals=["timeseries_momentum"], registry_path=tmp_path / "r.yaml",
                            save_dir=tmp_path)
    by_key = {r.model_key: r for r in report.results}
    assert by_key["lgbm_ranker"].promoted is None
    assert by_key["meta_labeler_timeseries_momentum"].promoted is False
