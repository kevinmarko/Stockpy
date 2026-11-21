"""``compute_weight_multipliers`` (pure) and the gate-prior evidence.

Gate factors, proxy midpoint, the decaying prior lam = 6/(6+n_eff), bounds,
"unknown / immature / negative evidence never upweights", and the pins
(macro_regime, regime_multiplier, disabled, weight 0).
"""
from __future__ import annotations

import pytest

from signals.dynamic_weights import (
    MAX_MULTIPLIER,
    compute_weight_multipliers,
    gate_evidence,
    gate_factor,
)


def _ev(verdict="deployable", proxy=False, status="immature", t=None, n_eff=None):
    return {"gate": {"verdict": verdict, "proxy": proxy},
            "ic": {"status": status, "t_nw": t, "n_eff": n_eff}}


def test_gate_factors_and_proxy_midpoint():
    assert gate_factor("deployable") == 1.0
    assert gate_factor("failed") == 0.5
    assert gate_factor("never_validated") == 0.75
    assert gate_factor("unknown") == 0.75
    assert gate_factor(None) == 0.75
    assert gate_factor("failed", proxy=True) == pytest.approx(0.625)
    assert gate_factor("deployable", proxy=True) == pytest.approx(0.875)


def test_immature_ic_uses_gate_prior_only():
    out = compute_weight_multipliers(
        {"a": _ev("failed"), "b": _ev("deployable"), "c": _ev("never_validated")},
        {"a": 10.0, "b": 10.0, "c": 10.0},
    )
    assert out["a"]["multiplier"] == 0.5
    assert out["b"]["multiplier"] == 1.0
    assert out["c"]["multiplier"] == 0.75
    assert out["a"]["lambda"] == 1.0 and out["a"]["ic_factor"] is None
    assert any("immature" in r for r in out["a"]["reasons"])


def test_decaying_prior_mixes_gate_and_ic():
    out = compute_weight_multipliers({"a": _ev("failed", status="ok", t=-2.4, n_eff=6.0)}, {"a": 15.0})
    lam = 6 / 12
    ic_f = 1 + 0.5 * -1.0
    assert out["a"]["lambda"] == pytest.approx(lam)
    assert out["a"]["ic_factor"] == pytest.approx(ic_f)
    assert out["a"]["multiplier"] == pytest.approx(max(0.25, lam * 0.5 + (1 - lam) * ic_f))


def test_prior_fades_as_evidence_matures():
    weak = compute_weight_multipliers({"a": _ev("failed", status="ok", t=2.0, n_eff=6.0)}, {"a": 1.0})["a"]
    strong = compute_weight_multipliers({"a": _ev("failed", status="ok", t=2.0, n_eff=60.0)}, {"a": 1.0})["a"]
    assert strong["lambda"] < weak["lambda"]
    assert strong["multiplier"] > weak["multiplier"]


def test_only_mature_positive_ic_upweights_and_bounds_hold():
    up = compute_weight_multipliers({"a": _ev("deployable", status="ok", t=10.0, n_eff=1000.0)}, {"a": 1.0})["a"]
    assert 1.0 < up["multiplier"] <= MAX_MULTIPLIER
    # Unknown gate, unavailable IC: never above 1.
    unk = compute_weight_multipliers({}, {"a": 1.0})["a"]
    assert unk["multiplier"] == 0.75
    # Immature IC with a huge t: never above 1 (immature does not count).
    imm = compute_weight_multipliers({"a": _ev("deployable", status="immature", t=50.0, n_eff=2.0)}, {"a": 1.0})["a"]
    assert imm["multiplier"] == 1.0
    # Undefined IC: gate only.
    und = compute_weight_multipliers({"a": _ev("unknown", status="undefined")}, {"a": 1.0})["a"]
    assert und["multiplier"] == 0.75
    # Very negative evidence: both factors bottom out at 0.5, so with the
    # plan's formulas the default 0.25 floor is never binding (a defensive
    # bound); a higher operator floor does clip.
    low = compute_weight_multipliers({"a": _ev("failed", status="ok", t=-50.0, n_eff=10_000.0)}, {"a": 1.0},
                                     min_multiplier=0.25)["a"]
    assert low["multiplier"] == pytest.approx(0.5)
    floored = compute_weight_multipliers({"a": _ev("failed", status="ok", t=-50.0, n_eff=10_000.0)}, {"a": 1.0},
                                         min_multiplier=0.6)["a"]
    assert floored["multiplier"] == 0.6


def test_pins():
    out = compute_weight_multipliers(
        {"macro_regime": _ev("failed"), "regime_multiplier": _ev("failed"),
         "off_mod": _ev("failed"), "zero": _ev("failed")},
        {"macro_regime": 45.0, "regime_multiplier": 0.0, "off_mod": 10.0, "zero": 0.0},
        disabled=["off_mod"],
    )
    for m in out.values():
        assert m["multiplier"] == 1.0 and m["pinned"] is True and m["reasons"]


def test_pure_and_deterministic():
    ev = {"a": _ev("failed", status="ok", t=1.3, n_eff=7.0)}
    assert compute_weight_multipliers(ev, {"a": 2.0}) == compute_weight_multipliers(ev, {"a": 2.0})


def test_gate_evidence_maps_verdicts_from_injected_rows(tmp_path):
    latest = {
        "cross_sectional_momentum": {"deployable": False, "pbo": 0.867, "dsr": 1.0, "sharpe": 0.99,
                                     "max_drawdown": 0.16, "report_date": "2026-11-15"},
        "timeseries_momentum": {"deployable": True, "pbo": 0.0, "report_date": "2026-11-15"},
        "macd_trend": {"deployable": False, "pbo": 0.04, "sharpe": 0.56, "dsr": 0.949},
    }
    ev = gate_evidence(
        ["cross_sectional_momentum", "timeseries_momentum", "macd_momentum", "news_catalyst", "rsi_extremes"],
        latest=latest, reports_dir=tmp_path,
    )
    assert ev["cross_sectional_momentum"]["verdict"] == "failed"
    assert any("PBO 0.867" in f for f in ev["cross_sectional_momentum"]["failures"])
    assert ev["timeseries_momentum"]["verdict"] == "deployable"
    assert ev["timeseries_momentum"]["source"] == "validation_runs"
    # Validated only inside the macd-trend blend Pilot -> proxy verdict.
    assert ev["macd_momentum"]["verdict"] == "failed" and ev["macd_momentum"]["proxy"] is True
    assert ev["news_catalyst"]["verdict"] == "never_validated"
    # Mapped strategy with no row and no report: unknown, never deployable.
    assert ev["rsi_extremes"]["verdict"] == "unknown"


def test_gate_evidence_falls_back_to_reports(tmp_path):
    import json

    (tmp_path / "rsi14_extremes_validation_summary.json").write_text(
        json.dumps({"deployable": False, "pbo": 0.0, "sharpe": 0.42, "report_date": "2026-11-15"}))
    ev = gate_evidence(["rsi_extremes"], latest={}, reports_dir=tmp_path)
    assert ev["rsi_extremes"]["verdict"] == "failed"
    assert ev["rsi_extremes"]["source"] == "reports"
