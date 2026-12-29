"""
tests/test_model_promotion.py
=============================
Unit tests for ``ml/model_promotion.py``: the champion/challenger rule that
decides whether a retrained model may replace the live one, and its helpers
(registry read, artifact check, challenger path, JSONL log).

The trainer wiring is covered in ``tests/test_train_lgbm.py``
(``TestChampionChallenger``) and ``tests/test_train_meta_labelers.py``
(``TestMetaChampionChallenger``).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from ml import model_promotion as mp
from ml import registry_io

_REPO_ROOT = Path(__file__).resolve().parent.parent

# A champion that passes the deployability gate (DSR > 0.95, PBO < 0.50) and
# one that does not.
_DEPLOYABLE_ROW = {"artifact_file": "lgbm_20260101.pkl", "cpcv_dsr": 0.99, "pbo": 0.10}
_UNDEPLOYABLE_ROW = {"artifact_file": "lgbm_20260101.pkl", "cpcv_dsr": 0.40, "pbo": 0.30}


def _decide(row, challenger_dsr, challenger_pbo, *, exists=True, **kw):
    kw.setdefault("enabled", True)
    kw.setdefault("dsr_tolerance", 0.05)
    kw.setdefault("pbo_tolerance", 0.10)
    return mp.decide_promotion(row, exists, challenger_dsr, challenger_pbo, **kw)


# ──────────────────────────────────────────────────────────────────────────────
# The rule, branch by branch
# ──────────────────────────────────────────────────────────────────────────────


class TestOverrides:
    def test_force_promotes_a_clearly_worse_model(self):
        d = _decide(_DEPLOYABLE_ROW, 0.10, 0.90, force=True)
        assert d.promote is True and d.reason == mp.REASON_FORCED

    def test_check_switched_off_promotes(self):
        d = _decide(_DEPLOYABLE_ROW, 0.10, 0.90, enabled=False)
        assert d.promote is True and d.reason == mp.REASON_DISABLED

    def test_settings_default_is_on(self, monkeypatch):
        from settings import settings

        assert settings.ML_CHAMPION_CHALLENGER_ENABLED is True
        d = mp.decide_promotion(_DEPLOYABLE_ROW, True, 0.10, 0.90)
        assert d.promote is False

    def test_settings_switch_is_read_when_not_passed(self, monkeypatch):
        from settings import settings

        monkeypatch.setattr(settings, "ML_CHAMPION_CHALLENGER_ENABLED", False)
        d = mp.decide_promotion(_DEPLOYABLE_ROW, True, 0.10, 0.90)
        assert d.promote is True and d.reason == mp.REASON_DISABLED


class TestNoChampionToDefend:
    def test_no_row(self):
        d = _decide(None, None, None)
        assert d.promote is True and d.reason == mp.REASON_NO_CHAMPION

    def test_row_without_artifact(self):
        d = _decide({"cpcv_dsr": 0.99, "pbo": 0.1, "artifact_file": None}, 0.1, 0.9)
        assert d.promote is True and d.reason == mp.REASON_NO_CHAMPION

    def test_champion_file_missing(self):
        d = _decide(_DEPLOYABLE_ROW, 0.10, 0.90, exists=False)
        assert d.promote is True and d.reason == mp.REASON_CHAMPION_ARTIFACT_MISSING

    @pytest.mark.parametrize("dsr,pbo", [(None, 0.1), (0.99, None), (float("nan"), 0.1), (0.99, float("inf"))])
    def test_champion_unmeasured(self, dsr, pbo):
        row = {"artifact_file": "x_20260101.pkl", "cpcv_dsr": dsr, "pbo": pbo}
        d = _decide(row, 0.10, 0.90)
        assert d.promote is True and d.reason == mp.REASON_CHAMPION_UNMEASURED


class TestUnmeasuredChallenger:
    @pytest.mark.parametrize("dsr,pbo", [(None, None), (None, 0.1), (0.99, None), (float("nan"), 0.1)])
    def test_unmeasured_never_replaces_measured(self, dsr, pbo):
        d = _decide(_UNDEPLOYABLE_ROW, dsr, pbo)
        assert d.promote is False and d.reason == mp.REASON_CHALLENGER_UNMEASURED

    def test_bool_is_not_a_metric(self):
        d = _decide(_UNDEPLOYABLE_ROW, True, 0.1)
        assert d.promote is False and d.reason == mp.REASON_CHALLENGER_UNMEASURED


class TestDeployabilityFirst:
    def test_only_challenger_deployable(self):
        d = _decide(_UNDEPLOYABLE_ROW, 0.97, 0.45)
        assert d.promote is True and d.reason == mp.REASON_ONLY_CHALLENGER_DEPLOYABLE

    def test_only_champion_deployable(self):
        # Higher DSR does not matter when the challenger fails the PBO gate.
        d = _decide(_DEPLOYABLE_ROW, 1.0, 0.60)
        assert d.promote is False and d.reason == mp.REASON_ONLY_CHAMPION_DEPLOYABLE

    def test_row_deployable_flag_is_not_trusted(self):
        # The flag says true but the metrics fail the gate: the champion is
        # judged on its metrics, so a deployable challenger wins.
        row = dict(_UNDEPLOYABLE_ROW, deployable=True)
        d = _decide(row, 0.97, 0.45)
        assert d.reason == mp.REASON_ONLY_CHALLENGER_DEPLOYABLE


class TestSameSideOfTheGate:
    def test_dsr_drop_beyond_tolerance_keeps_champion(self):
        d = _decide(_UNDEPLOYABLE_ROW, 0.34, 0.30)
        assert d.promote is False and d.reason == mp.REASON_WORSE_DSR
        assert math.isclose(d.details["dsr_drop"], 0.06)

    def test_dsr_drop_within_tolerance_promotes(self):
        d = _decide(_UNDEPLOYABLE_ROW, 0.36, 0.30)
        assert d.promote is True and d.reason == mp.REASON_NOT_CLEARLY_WORSE

    def test_pbo_rise_beyond_tolerance_keeps_champion(self):
        d = _decide(_UNDEPLOYABLE_ROW, 0.40, 0.41)
        assert d.promote is False and d.reason == mp.REASON_WORSE_PBO

    def test_pbo_rise_within_tolerance_promotes(self):
        d = _decide(_UNDEPLOYABLE_ROW, 0.40, 0.39)
        assert d.promote is True

    def test_exactly_at_tolerance_promotes(self):
        # "More than" the tolerance keeps the champion; equal does not.
        d = _decide({"artifact_file": "a.pkl", "cpcv_dsr": 0.5, "pbo": 0.25}, 0.5, 0.25,
                    dsr_tolerance=0.0, pbo_tolerance=0.0)
        assert d.promote is True

    def test_better_on_both_promotes(self):
        d = _decide(_DEPLOYABLE_ROW, 0.995, 0.05)
        assert d.promote is True and d.reason == mp.REASON_NOT_CLEARLY_WORSE

    def test_both_deployable_but_much_worse_dsr_keeps(self):
        d = _decide({"artifact_file": "a.pkl", "cpcv_dsr": 1.0, "pbo": 0.10}, 0.96, 0.10,
                    dsr_tolerance=0.01)
        assert d.promote is False and d.reason == mp.REASON_WORSE_DSR

    @pytest.mark.parametrize("tol", [float("nan"), -1.0, None, "x"])
    def test_bad_tolerance_means_strictest(self, tol, monkeypatch):
        from settings import settings

        # None reads settings; make that strict too so every case is equal.
        monkeypatch.setattr(settings, "ML_PROMOTION_DSR_TOLERANCE", 0.0)
        d = _decide(_UNDEPLOYABLE_ROW, 0.399, 0.30, dsr_tolerance=tol)
        assert d.promote is False and d.reason == mp.REASON_WORSE_DSR

    def test_settings_tolerances_are_used(self, monkeypatch):
        from settings import settings

        monkeypatch.setattr(settings, "ML_PROMOTION_DSR_TOLERANCE", 0.5)
        d = mp.decide_promotion(_UNDEPLOYABLE_ROW, True, 0.0, 0.30, enabled=True)
        assert d.promote is True


def test_decision_as_dict_is_json_serialisable():
    d = _decide(_UNDEPLOYABLE_ROW, 0.20, 0.30, challenger_artifact="lgbm_20261229.pkl")
    payload = json.loads(json.dumps(d.as_dict()))
    assert payload["promote"] is False
    assert payload["champion"]["artifact_file"] == "lgbm_20260101.pkl"
    assert payload["challenger"]["artifact_file"] == "lgbm_20261229.pkl"
    assert payload["challenger"]["deployable"] is False


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def tmp_registry(tmp_path) -> Path:
    dst = tmp_path / "registry.yaml"
    dst.write_text((_REPO_ROOT / "ml" / "registry.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    return dst


def test_champion_artifact_exists(tmp_path):
    (tmp_path / "lgbm_20260101.pkl").write_bytes(b"x")
    assert mp.champion_artifact_exists({"artifact_file": "lgbm_20260101.pkl"}, tmp_path)
    assert not mp.champion_artifact_exists({"artifact_file": "lgbm_20250101.pkl"}, tmp_path)
    assert not mp.champion_artifact_exists({"artifact_file": None}, tmp_path)
    assert not mp.champion_artifact_exists(None, tmp_path)
    # A name carrying a path is never ours, even if it resolves to a file.
    assert not mp.champion_artifact_exists({"artifact_file": "../lgbm_20260101.pkl"}, tmp_path / "sub")


def test_challenger_path_is_outside_the_live_glob(tmp_path):
    from ml.models.base import latest_dated_pickle

    p = mp.challenger_path(tmp_path, "lgbm_20991231.pkl")
    p.parent.mkdir()
    p.write_bytes(b"x")
    (tmp_path / "lgbm_20260101.pkl").write_bytes(b"x")
    assert p.parent.name == mp.CHALLENGER_DIRNAME
    assert latest_dated_pickle(tmp_path, "lgbm").name == "lgbm_20260101.pkl"


def test_read_registry_row(tmp_registry):
    row, err = mp.read_registry_row("lgbm_ranker", tmp_registry)
    assert err is None and isinstance(row, dict) and "cpcv_dsr" in row
    row, err = mp.read_registry_row("no_such_model", tmp_registry)
    assert row is None and err is None


def test_read_registry_row_unreadable_is_no_champion(tmp_path, monkeypatch):
    def _boom(path=None):
        raise OSError("disk gone")

    monkeypatch.setattr(registry_io, "load_registry", _boom)
    row, err = mp.read_registry_row("lgbm_ranker", tmp_path / "r.yaml")
    assert row is None and "disk gone" in err

    d = mp.evaluate(
        "lgbm_ranker", models_dir=tmp_path, registry_path=tmp_path / "r.yaml",
        challenger_dsr=0.1, challenger_pbo=0.9, challenger_artifact="lgbm_20261229.pkl",
    )
    assert d.promote is True and d.reason == mp.REASON_NO_CHAMPION
    assert "disk gone" in d.details["registry_read_error"]


def test_evaluate_reads_the_row_and_the_models_dir(tmp_path, tmp_registry):
    registry_io.update_model_metrics(
        "lgbm_ranker", trained_date="2026-01-01", cpcv_dsr=0.99, pbo=0.10, n_train=10,
        path=tmp_registry, artifact_file="lgbm_20260101.pkl",
    )
    args = dict(models_dir=tmp_path, registry_path=tmp_registry,
                challenger_dsr=0.40, challenger_pbo=0.30, challenger_artifact="lgbm_20261229.pkl")
    # Champion file absent: nothing to defend.
    assert mp.evaluate("lgbm_ranker", **args).reason == mp.REASON_CHAMPION_ARTIFACT_MISSING
    (tmp_path / "lgbm_20260101.pkl").write_bytes(b"champion")
    d = mp.evaluate("lgbm_ranker", **args)
    assert d.promote is False and d.reason == mp.REASON_ONLY_CHAMPION_DEPLOYABLE
    assert mp.evaluate("lgbm_ranker", force=True, **args).promote is True


def test_append_promotion_log(tmp_path):
    d = _decide(_DEPLOYABLE_ROW, 0.20, 0.90, challenger_artifact="lgbm_20261229.pkl")
    assert mp.append_promotion_log(tmp_path, "lgbm_ranker", d, saved_to="/x/challengers/lgbm_20261229.pkl")
    assert mp.append_promotion_log(tmp_path, "lgbm_ranker", d, saved_to=None)
    lines = (tmp_path / mp.PROMOTION_LOG_NAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    rec = json.loads(lines[0])
    assert rec["model_key"] == "lgbm_ranker"
    assert rec["promote"] is False
    assert rec["reason"] == mp.REASON_ONLY_CHAMPION_DEPLOYABLE
    assert rec["saved_to"].endswith("lgbm_20261229.pkl")
    assert rec["champion"]["cpcv_dsr"] == 0.99
    assert rec["challenger"]["pbo"] == 0.90
    assert "logged_at" in rec


def test_append_promotion_log_failure_never_raises(tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file, not a directory")
    d = _decide(None, 0.2, 0.9)
    assert mp.append_promotion_log(blocker, "lgbm_ranker", d, saved_to=None) is False


def test_describe_names_the_outcome():
    assert "KEPT CURRENT MODEL" in mp.describe("m", _decide(_DEPLOYABLE_ROW, 0.1, 0.9))
    assert "PROMOTED" in mp.describe("m", _decide(None, 0.1, 0.9))
