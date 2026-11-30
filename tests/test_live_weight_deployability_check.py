"""Offline tests for the live-weight deployability check (observability only).

``shared/live_weight_deployability.py`` lists signal modules that carry live
weight but whose latest validation is failed / unknown / never run. It must
never change a weight and never report missing data as deployable.
"""
from __future__ import annotations

import json

import main_orchestrator as mo
import pandas as pd
from settings import settings
from scripts.preflight_check import check_live_weight_deployability
from shared.live_weight_deployability import (
    VERDICT_DEPLOYABLE, VERDICT_FAILED, VERDICT_NEVER_VALIDATED, VERDICT_UNKNOWN,
    live_weight_deployability, module_strategy_map,
)


def _write(tmp_path, sid, **kw):
    d = {"strategy_id": sid, "deployable": False, "pbo": 0.87, "dsr": 0.99,
         "sharpe": 0.98, "max_drawdown": 0.16, "report_date": "2026-11-15"}
    d.update(kw)
    (tmp_path / f"{sid}_validation_summary.json").write_text(json.dumps(d))


def _rows(res):
    return {r["module"]: r for r in res["modules"]}


def test_failed_deployable_unknown_never_validated(tmp_path):
    _write(tmp_path, "cross_sectional_momentum")                       # failed
    _write(tmp_path, "timeseries_momentum", deployable=True)           # deployable
    # rsi14_extremes: no file -> unknown ; news_catalyst: no Pilot join -> never validated
    res = live_weight_deployability(
        tmp_path,
        weights={"cross_sectional_momentum": 15.0, "timeseries_momentum": 15.0,
                 "rsi_extremes": 20.0, "news_catalyst": 10.0},
        disabled=[],
    )
    r = _rows(res)
    assert r["cross_sectional_momentum"]["verdict"] == VERDICT_FAILED
    assert r["cross_sectional_momentum"]["pbo"] == 0.87
    assert r["cross_sectional_momentum"]["report_date"] == "2026-11-15"
    assert r["timeseries_momentum"]["verdict"] == VERDICT_DEPLOYABLE
    assert not r["timeseries_momentum"]["flagged"]
    assert r["rsi_extremes"]["verdict"] == VERDICT_UNKNOWN
    assert r["rsi_extremes"]["deployable"] is None and r["rsi_extremes"]["pbo"] is None
    assert r["news_catalyst"]["verdict"] == VERDICT_NEVER_VALIDATED
    assert res["status"] == "flagged" and res["flagged_count"] == 3
    assert [m["module"] for m in res["modules"]][0] == "rsi_extremes"  # sorted by weight


def test_zero_weight_and_disabled_modules_are_skipped(tmp_path):
    res = live_weight_deployability(
        tmp_path,
        weights={"regime_multiplier": 0.0, "cross_sectional_momentum": 15.0, "news_catalyst": 10.0},
        disabled=["cross_sectional_momentum"],
    )
    assert set(_rows(res)) == {"news_catalyst"}


def test_all_deployable_is_ok(tmp_path):
    _write(tmp_path, "timeseries_momentum", deployable=True)
    res = live_weight_deployability(tmp_path, weights={"timeseries_momentum": 15.0}, disabled=[])
    assert res["status"] == "ok" and res["flagged_count"] == 0


def test_missing_reports_dir_is_unknown_never_deployable(tmp_path):
    res = live_weight_deployability(
        tmp_path / "nope", weights={"timeseries_momentum": 15.0}, disabled=[])
    row = res["modules"][0]
    assert row["verdict"] == VERDICT_UNKNOWN and row["flagged"]
    assert any("reports directory not found" in n for n in res["notes"])


def test_non_boolean_deployable_or_corrupt_summary_is_unknown(tmp_path):
    _write(tmp_path, "timeseries_momentum", deployable="yes")
    (tmp_path / "cross_sectional_momentum_validation_summary.json").write_text("{not json")
    res = live_weight_deployability(
        tmp_path, weights={"timeseries_momentum": 1.0, "cross_sectional_momentum": 1.0},
        disabled=[])
    assert {m["verdict"] for m in res["modules"]} == {VERDICT_UNKNOWN}


def test_nan_metric_is_none_not_zero(tmp_path):
    _write(tmp_path, "cross_sectional_momentum", pbo=float("nan"), sharpe=None)
    res = live_weight_deployability(
        tmp_path, weights={"cross_sectional_momentum": 1.0}, disabled=[])
    row = res["modules"][0]
    assert row["pbo"] is None and row["sharpe"] is None


def test_blend_only_module_is_never_validated_not_guessed():
    exact, notes = module_strategy_map()
    # macd_momentum / aroon_trend only appear in the 2-module macd-trend Pilot
    assert "macd_momentum" not in exact and "aroon_trend" not in exact
    assert "macd-trend" in notes["macd_momentum"]
    assert exact["news_catalyst"] is None
    assert exact["cross_sectional_momentum"] == "cross_sectional_momentum"


def test_every_mapped_strategy_is_a_real_registry_key():
    from scripts.refresh_validations import STRATEGY_REGISTRY
    exact, _ = module_strategy_map()
    assert all(v in STRATEGY_REGISTRY for v in exact.values() if v)


def test_does_not_mutate_settings(tmp_path):
    before = dict(settings.SIGNAL_WEIGHTS), list(settings.DISABLED_SIGNAL_MODULES)
    live_weight_deployability(tmp_path)
    assert (dict(settings.SIGNAL_WEIGHTS), list(settings.DISABLED_SIGNAL_MODULES)) == before


def test_never_raises_on_bad_input(tmp_path):
    res = live_weight_deployability(tmp_path, weights="garbage", disabled=[])  # type: ignore[arg-type]
    assert res["status"] == "unavailable" and res["modules"] == []


def test_preflight_warns_not_fails(tmp_path):
    _write(tmp_path, "cross_sectional_momentum")
    r = check_live_weight_deployability(tmp_path)
    assert r.passed and r.warning
    assert "cross_sectional_momentum" in r.reason and "PBO 0.870" in r.reason
    assert "failed" in r.reason and "never_validated" in r.reason
    assert "2026-11-15" in r.reason


def test_preflight_in_all_checks_and_not_advisory_skipped():
    import scripts.preflight_check as pf
    assert check_live_weight_deployability in pf.ALL_CHECKS
    assert "live_weight_deployability" not in pf._ADVISORY_AUTO_SKIP


def test_snapshot_field_present_and_json_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'r.db'}")
    df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY", "Price": 1.0}])
    mo._write_state_snapshot({}, df, ["AAPL"])
    snap = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
    assert "live_weight_deployability" in snap
    v = snap["live_weight_deployability"]
    assert v is None or v["status"] in {"ok", "flagged"}


def test_snapshot_field_null_when_evaluation_fails(monkeypatch):
    import shared.live_weight_deployability as m
    monkeypatch.setattr(m, "live_weight_deployability", lambda *a, **k: 1 / 0)
    assert mo._live_weight_deployability_for_snapshot() is None


def test_preflight_nan_pbo_is_never_single_trial(tmp_path):
    """Batch review 13 (br012): a single-trial run whose PBO is null failed the
    gate closed on missing data; the preflight line must not call it the
    single-trial convention."""
    _write(tmp_path, "cross_sectional_momentum", pbo=None, n_trials=1, pbo_basis="single_trial")
    r = check_live_weight_deployability(tmp_path)
    assert "single trial" not in r.reason
    assert "PBO n/a" in r.reason
