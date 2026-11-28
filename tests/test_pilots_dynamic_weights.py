"""tests/test_pilots_dynamic_weights.py — pilots/dynamic_weights.py reader and
GET /strategy/dynamic-weights.

The engine writes a ``dynamic_signal_weights`` block into the state snapshot
(contract: .claude/dynamic_signal_weights_implementation_plan.md section 6).
These tests build the snapshot by hand — they do not depend on the engine.
"""
from __future__ import annotations

import ast
import json
import pathlib
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from pilots import dynamic_weights as dw
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))


def _block(**over):
    b = {
        "mode": "shadow",
        "computed_for": "2026-11-21",
        "computed_at": "2026-11-21T14:00:00+00:00",
        "status": "ok",
        "scope_notes": ["IC-only replay", "gate prior is not point-in-time"],
        "modules": [
            {
                "module": "cross_sectional_momentum",
                "base_weight": 15.0,
                "proposed_weight": 9.1,
                "applied_weight": 15.0,
                "multiplier": 0.61,
                "pinned": False,
                "gate": {
                    "verdict": "failed", "strategy_id": "cross_sectional_momentum", "proxy": False,
                    "pbo": 0.867, "dsr": 1.0, "sharpe": 0.986, "max_drawdown": 0.164,
                    "run_date": "2026-11-15", "factor": 0.5,
                },
                "ic": {
                    "status": "ok", "mean_ic": -0.18, "t_nw": -2.4, "n_days": 61,
                    "n_eff": 6.1, "horizon_days": 10, "factor": 0.75,
                },
                "lambda": 0.5,
                "reasons": ["gate failed (PBO 0.867 >= 0.50)"],
            },
            {
                "module": "macro_regime",
                "base_weight": 45.0,
                "proposed_weight": 45.0,
                "applied_weight": 45.0,
                "multiplier": 1.0,
                "pinned": True,
                "gate": None,
                "ic": {"status": "undefined", "mean_ic": None, "t_nw": None, "n_days": 61,
                       "n_eff": None, "horizon_days": 10, "factor": None},
                "lambda": None,
                "reasons": ["pinned at 1.0: cycle-wide"],
            },
        ],
    }
    b.update(over)
    return b


def _write(tmp_path, block, **extra):
    snap = {"as_of": "2026-11-21T14:00:00+00:00", **extra}
    if block is not None:
        snap["dynamic_signal_weights"] = block
    p = tmp_path / "state_snapshot.json"
    p.write_text(json.dumps(snap), encoding="utf-8")
    return str(p)


class TestReader:
    def test_good_block_round_trips(self, tmp_path):
        out = dw.dynamic_weights(_write(tmp_path, _block()))
        assert out["status"] == "ok" and out["reason"] is None
        assert out["mode"] == "shadow"
        assert out["computed_for"] == "2026-11-21"
        assert len(out["scope_notes"]) == 2
        row = out["modules"][0]
        assert row["multiplier"] == 0.61 and row["applied_weight"] == 15.0
        assert row["gate"]["verdict"] == "failed" and row["gate"]["pbo"] == 0.867
        assert row["ic"]["t_nw"] == -2.4 and row["ic"]["n_days"] == 61
        assert row["lambda"] == 0.5

    def test_nulls_stay_null_never_zero(self, tmp_path):
        out = dw.dynamic_weights(_write(tmp_path, _block()))
        macro = out["modules"][1]
        assert macro["gate"] is None
        assert macro["ic"]["mean_ic"] is None and macro["ic"]["t_nw"] is None
        assert macro["ic"]["n_eff"] is None
        assert macro["lambda"] is None

    def test_bad_numbers_dropped_to_null(self, tmp_path):
        blk = _block()
        blk["modules"][0]["multiplier"] = "0.5"      # string, not a number
        blk["modules"][0]["proposed_weight"] = True  # bool is not a number
        blk["modules"][0]["base_weight"] = float("nan")
        path = _write(tmp_path, blk)
        # json.dumps wrote NaN literal; the reader must still normalize it
        row = dw.dynamic_weights(path)["modules"][0]
        assert row["multiplier"] is None
        assert row["proposed_weight"] is None
        assert row["base_weight"] is None

    def test_missing_snapshot_is_unavailable(self, tmp_path):
        out = dw.dynamic_weights(str(tmp_path / "nope.json"))
        assert out["status"] == "unavailable" and out["reason"]
        assert out["modules"] == [] and out["mode"] is None

    def test_corrupt_snapshot_is_unavailable(self, tmp_path):
        p = tmp_path / "state_snapshot.json"
        p.write_text("{not json", encoding="utf-8")
        out = dw.dynamic_weights(str(p))
        assert out["status"] == "unavailable" and "corrupt" in out["reason"]

    def test_non_object_snapshot_is_unavailable(self, tmp_path):
        p = tmp_path / "state_snapshot.json"
        p.write_text("[1, 2]", encoding="utf-8")
        assert dw.dynamic_weights(str(p))["status"] == "unavailable"

    def test_missing_block_is_unavailable_with_reason(self, tmp_path):
        out = dw.dynamic_weights(_write(tmp_path, None))
        assert out["status"] == "unavailable"
        assert "dynamic_signal_weights" in out["reason"]

    @pytest.mark.parametrize("bad", ["str", 3, [1], {"mode": "shadow", "status": "ok"}])
    def test_malformed_block_is_unavailable(self, tmp_path, bad):
        out = dw.dynamic_weights(_write(tmp_path, bad))
        assert out["status"] == "unavailable" and out["reason"]
        assert out["modules"] == []

    def test_invalid_status_is_not_ok(self, tmp_path):
        out = dw.dynamic_weights(_write(tmp_path, _block(status="great")))
        assert out["status"] == "unavailable" and out["reason"]

    def test_invalid_mode_becomes_null(self, tmp_path):
        out = dw.dynamic_weights(_write(tmp_path, _block(mode="yolo")))
        assert out["mode"] is None

    def test_module_without_name_is_dropped(self, tmp_path):
        blk = _block()
        blk["modules"].append({"base_weight": 5.0})
        blk["modules"].append("junk")
        out = dw.dynamic_weights(_write(tmp_path, blk))
        assert [m["module"] for m in out["modules"]] == ["cross_sectional_momentum", "macro_regime"]

    @pytest.mark.parametrize("status", ["partial", "stale"])
    def test_degraded_statuses_pass_through(self, tmp_path, status):
        out = dw.dynamic_weights(_write(tmp_path, _block(status=status, reason="evidence 2d old")))
        assert out["status"] == status and out["reason"] == "evidence 2d old"

    def test_reader_imports_stay_stdlib_only(self):
        tree = ast.parse(pathlib.Path(dw.__file__).read_text(encoding="utf-8"))
        roots = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                roots.update(a.name.split(".")[0] for a in n.names)
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                roots.add(n.module.split(".")[0])
        assert roots <= {"__future__", "json", "logging", "math", "pathlib", "typing", "execution"}
        # execution is only the lazy, function-local M1 blinding helper.
        top = {(n.module or "").split(".")[0] for n in tree.body if isinstance(n, ast.ImportFrom)}
        top |= {a.name.split(".")[0] for n in tree.body if isinstance(n, ast.Import) for a in n.names}
        assert "execution" not in top


class TestEndpoint:
    @pytest.fixture(autouse=True)
    def _no_token(self, monkeypatch):
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_200_shape(self, tmp_path):
        _write(tmp_path, _block())
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/dynamic-weights")
        assert resp.status_code == 200
        body = resp.json()
        for k in ("status", "reason", "mode", "computed_for", "computed_at", "scope_notes", "modules"):
            assert k in body
        assert body["modules"][0]["module"] == "cross_sectional_momentum"

    def test_cold_start_is_200_unavailable(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/dynamic-weights")
        assert resp.status_code == 200
        assert resp.json()["status"] == "unavailable" and resp.json()["reason"]

    def test_corrupt_snapshot_never_500(self, tmp_path):
        (tmp_path / "state_snapshot.json").write_text("\x00\x01 garbage", encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/dynamic-weights")
        assert resp.status_code == 200 and resp.json()["status"] == "unavailable"

    def test_fail_open_with_no_token(self, tmp_path):
        _write(tmp_path, _block())
        with mock.patch.object(settings, "STATE_API_TOKEN", None), mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            assert client.get("/strategy/dynamic-weights").status_code == 200

    def test_401_on_wrong_read_token(self, tmp_path):
        _write(tmp_path, _block())
        with mock.patch.object(settings, "STATE_API_TOKEN", "right-token"), mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/dynamic-weights", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401
        with mock.patch.object(settings, "STATE_API_TOKEN", "right-token"), mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            ok = client.get("/strategy/dynamic-weights", headers={"Authorization": "Bearer right-token"})
        assert ok.status_code == 200
