"""Regression: MetaLabeler.load_latest must ignore per-horizon pickles.

The models dir holds dated MetaLabeler pickles (``meta_<id>_<YYYYMMDD>.pkl``)
AND per-horizon diagnostic pickles (``meta_<id>_<N>d.pkl``, bare sklearn
classifiers). ``..._90d.pkl`` sorts after any date lexically, so the old
glob-and-sort picked it and ``load()`` raised TypeError every cycle.
"""
from __future__ import annotations

import logging
import pickle
from datetime import datetime

import pytest
from sklearn.ensemble import RandomForestClassifier

import ml.meta_bootstrap as meta_bootstrap
from ml import meta_labeling
from ml.meta_labeling import MetaLabeler
from ml.models.base import latest_dated_pickle

SIG = "timeseries_momentum"
HORIZONS = ("5d", "10d", "30d", "60d", "90d")


@pytest.fixture
def models_dir(tmp_path, monkeypatch):
    d = tmp_path / "ml_models"
    d.mkdir()
    monkeypatch.setattr(meta_labeling, "_MODELS_DIR", d)
    return d


def _save_labeler(path, marker):
    lab = MetaLabeler(signal_id=SIG)
    lab._model = RandomForestClassifier()
    lab._feature_names = [marker]
    lab._n_train_samples = 10
    lab._last_trained = datetime(2026, 8, 1)
    lab.save(path)


def _save_horizon_files(d, signal_id=SIG):
    for h in HORIZONS:
        with open(d / f"meta_{signal_id}_{h}.pkl", "wb") as f:
            pickle.dump(RandomForestClassifier(), f)


def test_loads_newest_dated_pickle_despite_horizon_files(models_dir):
    _save_labeler(models_dir / f"meta_{SIG}_20260727.pkl", "old")
    _save_labeler(models_dir / f"meta_{SIG}_20260811.pkl", "newest")
    _save_labeler(models_dir / f"meta_{SIG}_20260801.pkl", "mid")
    _save_horizon_files(models_dir)
    loaded = MetaLabeler.load_latest(SIG)
    assert isinstance(loaded, MetaLabeler)
    assert loaded._feature_names == ["newest"]


def test_only_horizon_files_returns_none(models_dir):
    _save_horizon_files(models_dir)
    assert MetaLabeler.load_latest(SIG) is None


def test_missing_dir_and_stray_names_never_raise(models_dir, tmp_path, monkeypatch):
    for name in (f"meta_{SIG}_latest.pkl", f"meta_{SIG}_2026081.pkl",
                 f"meta_{SIG}_202608111.pkl", f"meta_{SIG}_20260811.pkl.bak",
                 f"meta_{SIG}_.pkl", f"meta_{SIG}_abcdefgh.pkl"):
        (models_dir / name).write_bytes(b"junk")
    assert MetaLabeler.load_latest(SIG) is None
    monkeypatch.setattr(meta_labeling, "_MODELS_DIR", tmp_path / "does_not_exist")
    assert MetaLabeler.load_latest(SIG) is None


def test_other_signal_id_sharing_prefix_is_not_matched(models_dir):
    # signal "timeseries" must not pick up "timeseries_momentum" files.
    _save_labeler(models_dir / f"meta_{SIG}_20260811.pkl", "other")
    assert MetaLabeler.load_latest("timeseries") is None


def test_newest_chosen_by_parsed_date_including_time_suffix(models_dir):
    _save_labeler(models_dir / f"meta_{SIG}_20260811.pkl", "date_only")
    _save_labeler(models_dir / f"meta_{SIG}_20260811_130000.pkl", "same_day_later")
    _save_labeler(models_dir / f"meta_{SIG}_20260810_235959.pkl", "earlier_day")
    assert MetaLabeler.load_latest(SIG)._feature_names == ["same_day_later"]


def test_backfill_prefix_with_horizon_infix_still_loads(models_dir):
    _save_labeler(models_dir / f"backfill_meta_{SIG}_5d_20260811_130000.pkl", "bf")
    _save_horizon_files(models_dir)
    loaded = MetaLabeler.load_latest(SIG, prefix="backfill_meta")
    assert loaded is not None and loaded._feature_names == ["bf"]


def test_latest_dated_pickle_helper_is_lexical_order_independent(tmp_path):
    for n in ("lgbm_20260101.pkl", "lgbm_latest.pkl", "lgbm_20260301.pkl"):
        (tmp_path / n).write_bytes(b"x")
    assert latest_dated_pickle(tmp_path, "lgbm").name == "lgbm_20260301.pkl"


def test_bootstrap_registers_real_labeler_without_type_error(
    models_dir, tmp_path, monkeypatch, caplog
):
    import yaml

    from settings import settings

    _save_labeler(models_dir / f"meta_{SIG}_20260811.pkl", "primary_score")
    _save_horizon_files(models_dir)
    reg = tmp_path / "registry.yaml"
    reg.write_text(yaml.safe_dump({"models": {f"meta_labeler_{SIG}": {
        "deployable": True, "cpcv_dsr": 0.99, "pbo": 0.1,
        # sw074: the verdict must name the pickle bootstrap loads.
        "artifact_file": f"meta_{SIG}_20260811.pkl"}}}))
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", False)
    meta_labeling.global_meta_registry._labelers.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="ML.MetaBootstrap"):
            registered = meta_bootstrap.bootstrap_meta_registry(
                signal_ids=[SIG], registry_path=reg
            )
        assert registered == [SIG]
        assert meta_labeling.global_meta_registry.has(SIG)
        assert not [r for r in caplog.records if "not MetaLabeler" in r.getMessage()]
    finally:
        meta_labeling.global_meta_registry._labelers.clear()
