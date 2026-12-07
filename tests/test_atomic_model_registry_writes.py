"""The retrain's persistence writes are atomic (power loss on 2026-12-07).

``ml/registry.yaml`` used to be written with ``open(path, "w")`` (which empties
the file first) and the model pickles with ``open(path, "wb")`` in place. A
crash or power loss during either write left an empty or cut-off file. These
tests simulate that crash at the final rename and check the previous file is
byte-identical afterwards and nothing else was left in the directory.
"""
from __future__ import annotations

import pickle
import shutil
from pathlib import Path

import pytest

from reporting import atomic_write as aw

REPO_REGISTRY = Path(__file__).resolve().parent.parent / "ml" / "registry.yaml"


def _crash(*_a, **_k):
    raise OSError("simulated power loss")


def test_registry_update_crash_leaves_the_old_registry(tmp_path, monkeypatch):
    from ml.registry_io import update_model_metrics

    reg = tmp_path / "registry.yaml"
    shutil.copy(REPO_REGISTRY, reg)
    before = reg.read_bytes()

    monkeypatch.setattr(aw.os, "replace", _crash)
    with pytest.raises(OSError, match="simulated"):
        update_model_metrics("lgbm_ranker", trained_date="2026-12-08", cpcv_dsr=0.5, pbo=0.2, path=reg)

    assert reg.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["registry.yaml"]


def test_registry_update_still_writes_when_nothing_crashes(tmp_path):
    from ml.registry_io import load_registry, update_model_metrics

    reg = tmp_path / "registry.yaml"
    shutil.copy(REPO_REGISTRY, reg)
    update_model_metrics("lgbm_ranker", trained_date="2026-12-08", cpcv_dsr=0.5, pbo=0.2, path=reg)

    assert load_registry(reg)["models"]["lgbm_ranker"]["trained_date"] == "2026-12-08"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["registry.yaml"]


def test_lgbm_ranker_save_crash_leaves_the_previous_pickle(tmp_path, monkeypatch):
    from ml.lgbm_ranker import LGBMCrossSectionalRanker

    path = tmp_path / "lgbm_20261208.pkl"
    path.write_bytes(b"previous model")

    monkeypatch.setattr(aw.os, "replace", _crash)
    with pytest.raises(OSError, match="simulated"):
        LGBMCrossSectionalRanker().save(path)

    assert path.read_bytes() == b"previous model"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["lgbm_20261208.pkl"]


def test_lgbm_ranker_save_round_trips(tmp_path):
    from ml.lgbm_ranker import LGBMCrossSectionalRanker

    path = LGBMCrossSectionalRanker().save(tmp_path / "lgbm_20261208.pkl")
    assert isinstance(pickle.loads(path.read_bytes()), LGBMCrossSectionalRanker)


def test_meta_labeler_save_crash_leaves_the_previous_pickle(tmp_path, monkeypatch):
    from ml.meta_labeling import MetaLabeler

    path = tmp_path / "meta_x_20261208.pkl"
    path.write_bytes(b"previous meta")

    monkeypatch.setattr(aw.os, "replace", _crash)
    with pytest.raises(OSError, match="simulated"):
        MetaLabeler(signal_id="x").save(path)

    assert path.read_bytes() == b"previous meta"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["meta_x_20261208.pkl"]
