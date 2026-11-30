"""Tests for ml/lgbm_ranker_panel_registry.py: every L2 fit recorded write-once
in the ML model registry as ``lgbm_ranker_panel`` (docs/experiments/l2_ml_ranker.md,
amendment of 2026-11-30, item 4). Files only, under pytest's tmp dirs; the
repo's ``ml/registry.yaml`` is never written.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from ml import lgbm_ranker_panel_registry as reg

REPO = Path(__file__).resolve().parent.parent
PARAMS = {"objective": "regression", "max_depth": 3, "random_state": 42}
FEATURES = ["a", "b"]


def fit(day: str, text: str, **kw):
    f = {"retrain_day": day, "first_month": "2010-01-29", "last_month": "2016-10-31", "max_t1": "2016-12-01",
         "train_rows": 2400, "train_months": 82, "importance_gain": {"a": 0.6, "b": 0.4}, "pred_sd": 0.02,
         "lightgbm_version": "4.7.0", "seed": 42,
         "model_sha256": hashlib.sha256(text.encode()).hexdigest()}
    f.update(kw)
    return f


def record(tmp_path, fits, strings, source="read", cv_dsr=0.4):
    return reg.record_fits(fits, strings, params=PARAMS, features=FEATURES, source=source, bars_end="2026-12-04",
                           recorded_at="2026-12-05T07:00:00+00:00", cv_dsr=cv_dsr,
                           records_dir=tmp_path / "records", registry_path=tmp_path / "registry.yaml")


def test_the_repo_registry_has_the_registered_entry_never_deployable():
    data = yaml.safe_load((REPO / "ml" / "registry.yaml").read_text())
    e = data["models"][reg.MODEL_KEY]
    assert reg.MODEL_KEY == "lgbm_ranker_panel"           # the name the registration gives
    assert e["deployable"] is False and e["pbo"] is None and e["materiality_tier"] == "experimental"
    assert "lgbm_ranker" in data["models"]                # the existing model is untouched


def test_each_fit_is_recorded_once_with_its_model_window_counts_and_version(tmp_path):
    fits = [fit("2016-12-30", "model-A"), fit("2017-03-31", "model-B", max_t1="2017-03-01")]
    strings = {"2016-12-30": "model-A", "2017-03-31": "model-B"}
    repo_before = (REPO / "ml" / "registry.yaml").read_bytes()
    out = record(tmp_path, fits, strings)
    assert sorted(out["written"]) == sorted(reg.record_name(f["retrain_day"], f["model_sha256"], "read")
                                            for f in fits)
    rec = json.loads((tmp_path / "records" / out["written"][0]).read_text())
    assert rec["model_string"] in ("model-A", "model-B")
    assert rec["model_sha256"] == hashlib.sha256(rec["model_string"].encode()).hexdigest()
    assert rec["train_window"]["last_t1"] in ("2016-12-01", "2017-03-01")
    assert rec["train_rows"] == 2400 and rec["train_months"] == 82 and rec["importance_gain"] == {"a": 0.6, "b": 0.4}
    assert rec["lightgbm_version"] == "4.7.0" and rec["seed"] == 42 and rec["source"] == "read"
    # Write-once: a second identical call writes nothing and changes no byte.
    snap = {p.name: p.read_bytes() for p in (tmp_path / "records").iterdir()}
    again = record(tmp_path, fits, strings)
    assert again["written"] == [] and sorted(again["existing"]) == sorted(out["written"])
    assert {p.name: p.read_bytes() for p in (tmp_path / "records").iterdir()} == snap
    # The registry entry points at the latest fit; never deployable (pbo is null).
    e = yaml.safe_load((tmp_path / "registry.yaml").read_text())["models"][reg.MODEL_KEY]
    assert e["trained_date"] == "2017-03-31" and e["deployable"] is False and e["pbo"] is None
    assert e["cpcv_dsr"] == 0.4 and e["n_train"] == 2400
    assert e["artifact_file"].startswith("lgbm_ranker_panel/2017-03-31_read_")
    assert e["hyperparameters"]["lightgbm_version"] == "4.7.0" and e["train_window"]["last_t1"] == "2017-03-01"
    assert (REPO / "ml" / "registry.yaml").read_bytes() == repo_before    # the checkout is never written


def test_a_different_model_for_the_same_day_is_kept_beside_and_reported_as_drift(tmp_path):
    record(tmp_path, [fit("2016-12-30", "model-A")], {"2016-12-30": "model-A"})
    out = record(tmp_path, [fit("2016-12-30", "model-A2")], {"2016-12-30": "model-A2"}, source="live")
    assert out["drift"] and out["drift"][0]["retrain_day"] == "2016-12-30"
    assert len(list((tmp_path / "records").glob("2016-12-30_*.json"))) == 2


def test_the_entry_never_moves_back_to_an_older_retrain_day(tmp_path):
    record(tmp_path, [fit("2017-03-31", "B")], {"2017-03-31": "B"})
    record(tmp_path, [fit("2016-12-30", "A")], {"2016-12-30": "A"}, source="live")
    e = yaml.safe_load((tmp_path / "registry.yaml").read_text())["models"][reg.MODEL_KEY]
    assert e["trained_date"] == "2017-03-31"


def test_bad_inputs_fail_closed(tmp_path):
    with pytest.raises(reg.RegistryWriteError, match="no model string"):
        record(tmp_path, [fit("2016-12-30", "A")], {})
    with pytest.raises(reg.RegistryWriteError, match="does not match"):
        record(tmp_path, [fit("2016-12-30", "A")], {"2016-12-30": "tampered"})
    (tmp_path / "ro").mkdir()
    (tmp_path / "ro" / "registry.yaml").write_text("models: [not, a, mapping]\n")
    with pytest.raises(reg.RegistryWriteError):
        reg.record_fits([fit("2016-12-30", "A")], {"2016-12-30": "A"}, params=PARAMS, features=FEATURES,
                        source="read", bars_end=None, recorded_at="x", records_dir=tmp_path / "r",
                        registry_path=tmp_path / "ro" / "registry.yaml")


def test_the_fidelity_overlap_check_compares_the_read_and_live_records(tmp_path):
    record(tmp_path, [fit("2016-12-30", "A")], {"2016-12-30": "A"})
    assert reg.compare_overlap(reg.read_records(tmp_path / "records"), "2016-12-30")["same_model"] is None
    record(tmp_path, [fit("2016-12-30", "A")], {"2016-12-30": "A"}, source="live")
    assert reg.compare_overlap(reg.read_records(tmp_path / "records"), "2016-12-30")["same_model"] is True
    record(tmp_path, [fit("2016-12-30", "A9", train_rows=2399)], {"2016-12-30": "A9"}, source="live")
    cmp = reg.compare_overlap(reg.read_records(tmp_path / "records"), "2016-12-30")
    assert cmp["same_model"] is False and {r["train_rows"] for r in cmp["side_by_side"]} == {2400, 2399}


def test_default_paths_live_under_local_data_root():
    from settings import settings

    records, registry = reg.default_paths()
    root = Path(settings.LOCAL_DATA_ROOT)
    assert records == root / "ml_models" / "lgbm_ranker_panel" and registry == root / "ml_models" / "registry.yaml"
