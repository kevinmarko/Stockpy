"""Realized paper evidence as the third dynamic-weights input.

factor = 1 + 0.25 * clip(shrunk_excess / 0.01, -1, 1), shrunk_excess = excess * n / (n + prior_n),
blended with fixed weight 0.4; a missing/below-min-n sleeve excludes the input (the blend is then
exactly the gate/IC blend); shadow mode records it but applies nothing.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from pilots import dynamic_weights as pdw
from settings import settings
from signals import dynamic_weights as dw

BASE = {"macro_regime": 45.0, "mod_a": 20.0, "mod_b": 10.0, "regime_multiplier": 0.0}


def _ev(paper=None, verdict="deployable"):
    ev = {"gate": {"verdict": verdict}, "ic": {"status": "immature"}}
    if paper is not None:
        ev["paper"] = paper
    return ev


def _mult(ev, **kw):
    return dw.compute_weight_multipliers({"a": ev}, {"a": 1.0}, **kw)["a"]


# ---- paper_factor ---------------------------------------------------------
def test_paper_factor_mapping_and_shrinkage():
    f, _ = dw.paper_factor({"excess_vs_control_pct": 0.02, "n_closed": 30}, 30)
    # shrunk = 0.02 * 30/60 = 0.01 -> saturates at +1 -> 1.25
    assert f == pytest.approx(1.25)
    f, _ = dw.paper_factor({"excess_vs_control_pct": 0.01, "n_closed": 10}, 30)
    # shrunk = 0.01 * 10/40 = 0.0025 -> 1 + 0.25 * 0.25
    assert f == pytest.approx(1.0625)
    f, _ = dw.paper_factor({"excess_vs_control_pct": -0.05, "n_closed": 1000}, 30)
    assert f == pytest.approx(0.75)  # clipped at the floor of the factor
    f, _ = dw.paper_factor({"excess_vs_control_pct": 0.0, "n_closed": 40}, 30)
    assert f == pytest.approx(1.0)


def test_more_trades_move_the_factor_further_from_neutral():
    small, _ = dw.paper_factor({"excess_vs_control_pct": 0.004, "n_closed": 6}, 30)
    big, _ = dw.paper_factor({"excess_vs_control_pct": 0.004, "n_closed": 120}, 30)
    assert 1.0 < small < big <= 1.25


@pytest.mark.parametrize("paper", [
    None, {}, {"excess_vs_control_pct": None, "n_closed": 3, "reason": "sleeve n=3 below min 5"},
    {"excess_vs_control_pct": float("nan"), "n_closed": 9}, {"excess_vs_control_pct": 0.01, "n_closed": 0},
    "garbage",
])
def test_paper_factor_missing_is_none_never_one(paper):
    f, why = dw.paper_factor(paper, 30)
    assert f is None and "unavailable" in why


# ---- compute_weight_multipliers: blend + renormalization --------------------
def test_missing_paper_is_exactly_the_gate_ic_blend():
    base = _mult(_ev(None, verdict="failed"))
    with_empty = _mult(_ev({"excess_vs_control_pct": None, "n_closed": 2}, verdict="failed"))
    assert with_empty["multiplier"] == base["multiplier"] == 0.5
    assert with_empty["paper_factor"] is None
    assert any("paper evidence unavailable" in r for r in with_empty["reasons"])
    assert not any("paper" in r for r in base["reasons"])  # no input offered -> no note


def test_paper_blend_weight_and_reason():
    out = _mult(_ev({"excess_vs_control_pct": 0.02, "n_closed": 30}, verdict="failed"))
    assert out["paper_factor"] == pytest.approx(1.25)
    assert out["multiplier"] == pytest.approx(0.6 * 0.5 + 0.4 * 1.25)  # 0.8; the failed gate still dominates
    assert any("paper sleeve excess" in r for r in out["reasons"])


def test_negative_paper_downweights_and_only_positive_evidence_upweights():
    neg = _mult(_ev({"excess_vs_control_pct": -0.02, "n_closed": 60}))
    assert neg["multiplier"] == pytest.approx(0.6 * 1.0 + 0.4 * neg["paper_factor"])
    assert neg["multiplier"] < 1.0
    pos = _mult(_ev({"excess_vs_control_pct": 0.03, "n_closed": 60}))
    assert 1.0 < pos["multiplier"] <= dw.MAX_MULTIPLIER
    none = _mult(_ev(None, verdict="never_validated"))
    assert none["multiplier"] == 0.75  # unknown/neutral evidence cannot upweight


def test_paper_respects_min_multiplier_bound_and_pins():
    out = dw.compute_weight_multipliers(
        {"a": _ev({"excess_vs_control_pct": -1.0, "n_closed": 500}, verdict="failed"),
         "macro_regime": _ev({"excess_vs_control_pct": 1.0, "n_closed": 500})},
        {"a": 1.0, "macro_regime": 45.0}, min_multiplier=0.6,
    )
    assert out["a"]["multiplier"] == pytest.approx(0.6)
    assert out["macro_regime"]["multiplier"] == 1.0 and out["macro_regime"]["pinned"]


def test_prior_n_setting_is_respected():
    paper = {"excess_vs_control_pct": 0.01, "n_closed": 30}
    soft = _mult(_ev(paper), paper_prior_n=300.0)["paper_factor"]
    firm = _mult(_ev(paper), paper_prior_n=3.0)["paper_factor"]
    assert 1.0 < soft < firm


# ---- state / payload ------------------------------------------------------
def _at(day, hour=22):
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, hour, 0, tzinfo=timezone.utc)


def _empty_panel(start, end, modules):
    return pd.DataFrame(columns=["trading_date", "symbol", "module", "raw_score"])


def _gates(ms):
    return {m: {"verdict": "deployable"} for m in ms}


def _refresh(tmp_path, paper, mode="shadow", day="2026-11-18", persist=True):
    return dw.refresh_daily_decision(
        pd.DataFrame(), market_regime="NEUTRAL", persist=persist, now=_at(day), mode=mode,
        panel_loader=_empty_panel, gate_loader=_gates, paper_loader=paper,
        base_weights=BASE, disabled=[], path=tmp_path / dw.STATE_FILENAME,
    )


@pytest.fixture(autouse=True)
def _flat_regime(monkeypatch):
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {})


def test_block_exposes_paper_component_per_module(tmp_path):
    paper = {"mod_a": {"strategy_id": "module/mod_a", "n_closed": 30, "excess_vs_control_pct": 0.02,
                       "reason": None}}
    block = _refresh(tmp_path, lambda ms: paper)
    rows = {r["module"]: r for r in block["modules"]}
    assert rows["mod_a"]["paper"]["strategy_id"] == "module/mod_a"
    assert rows["mod_a"]["paper"]["n_closed"] == 30
    assert rows["mod_a"]["paper"]["factor"] == pytest.approx(1.25)
    assert rows["mod_a"]["paper"]["prior_n"] == 30.0
    assert rows["mod_b"]["paper"] is None  # no sleeve -> component excluded
    assert rows["macro_regime"]["paper"] is None  # pinned
    assert rows["mod_a"]["raw_multiplier"] == pytest.approx(0.6 + 0.4 * 1.25)
    assert rows["mod_b"]["raw_multiplier"] == pytest.approx(1.0)


def test_a_failing_paper_loader_degrades_to_gate_ic_only(tmp_path):
    def boom(_ms):
        raise RuntimeError("paper store down")

    block = _refresh(tmp_path, boom, persist=False)
    assert block["status"] in ("ok", "partial")
    assert all(r["paper"] is None for r in block["modules"])
    assert {r["module"]: r for r in block["modules"]}["mod_a"]["raw_multiplier"] == pytest.approx(1.0)


def test_shadow_records_paper_but_applies_nothing(tmp_path):
    paper = {"mod_a": {"strategy_id": "module/mod_a", "n_closed": 90, "excess_vs_control_pct": -0.05,
                       "reason": None}}
    block = _refresh(tmp_path, lambda ms: paper, mode="shadow")
    a = {r["module"]: r for r in block["modules"]}["mod_a"]
    assert a["multiplier"] < 1.0  # recorded / proposed ...
    assert a["applied_weight"] == a["base_weight"] == 20.0  # ... never applied
    assert block["applied"] is False
    state = dw.load_state(tmp_path / dw.STATE_FILENAME)
    w, info = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode="shadow", state=state,
                                           today=date(2026, 11, 18))
    assert w == BASE and info["applied"] is False
    on, _ = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode="on", state=state,
                                         today=date(2026, 11, 18))
    assert on["mod_a"] < BASE["mod_a"]  # it WOULD bite in `on`, which proves shadow suppressed it


def test_defaults_mode_shadow_and_prior_n_30():
    from settings import Settings

    assert Settings.model_fields["DYNAMIC_SIGNAL_WEIGHTS_MODE"].default == "shadow"
    assert Settings.model_fields["DYNAMIC_WEIGHTS_PAPER_PRIOR_N"].default == 30


def test_default_paper_loader_maps_sleeves_and_fails_soft(monkeypatch):
    from pilots import paper_outcomes as po

    monkeypatch.setattr(po, "compute_paper_outcomes", lambda *a, **k: {
        "modules": [
            {"module": "mod_a", "sleeve": {"strategy_id": "module/mod_a", "n_closed": 8,
                                           "excess_vs_control_pct": 0.004, "reason": None}},
            {"module": "mod_b", "sleeve": None},
            {"module": "not_asked", "sleeve": {"strategy_id": "module/not_asked", "n_closed": 9}},
        ]})
    got = dw._default_paper_loader(["mod_a", "mod_b"])
    assert list(got) == ["mod_a"] and got["mod_a"]["excess_vs_control_pct"] == 0.004
    monkeypatch.setattr(po, "compute_paper_outcomes", lambda *a, **k: {"error": "db down", "modules": []})
    assert dw._default_paper_loader(["mod_a"]) == {}

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(po, "compute_paper_outcomes", boom)
    assert dw._default_paper_loader(["mod_a"]) == {}


# ---- /strategy/dynamic-weights reader ---------------------------------------
def test_pilots_reader_passes_paper_through_additively(tmp_path, monkeypatch):
    # Once M1's read is frozen the reader passes the paper block through; before it the
    # excess and factor are hidden (tests/test_m1_blinding.py covers that side).
    monkeypatch.setattr(pdw, "_m1_blinding", lambda: {"blinded": False, "basis": "all_trips"})
    snap = {"dynamic_signal_weights": {
        "mode": "shadow", "status": "ok", "modules": [
            {"module": "mod_a", "paper": {"strategy_id": "module/mod_a", "n_closed": 12,
                                          "excess_vs_control_pct": 0.003, "prior_n": 30, "factor": 1.04,
                                          "reason": None}},
            {"module": "mod_b"},
            {"module": "mod_c", "paper": {"excess_vs_control_pct": None, "n_closed": "x"}},
        ]}}
    p = tmp_path / "state_snapshot.json"
    p.write_text(json.dumps(snap), encoding="utf-8")
    rows = {m["module"]: m for m in pdw.dynamic_weights(str(p))["modules"]}
    assert rows["mod_a"]["paper"]["n_closed"] == 12 and rows["mod_a"]["paper"]["factor"] == 1.04
    assert rows["mod_b"]["paper"] is None
    assert rows["mod_c"]["paper"]["excess_vs_control_pct"] is None and rows["mod_c"]["paper"]["n_closed"] is None
    monkeypatch.setattr(pdw, "_m1_blinding", lambda: {"blinded": True, "basis": "seen_before_m1"})
    blinded = {m["module"]: m for m in pdw.dynamic_weights(str(p))["modules"]}
    assert blinded["mod_a"]["paper"]["factor"] is None and blinded["mod_a"]["paper"]["n_closed"] == 12


def test_positive_paper_never_lifts_a_module_with_negative_live_ic():
    ev = {"gate": {"verdict": "deployable"},
          "ic": {"status": "ok", "t_nw": -1.5, "n_eff": 200.0},
          "paper": {"excess_vs_control_pct": 0.03, "n_closed": 200}}
    out = _mult(ev)
    assert out["ic_factor"] < 1.0 < out["paper_factor"]
    assert out["multiplier"] <= 1.0


def test_negative_paper_never_lets_positive_ic_upweight():
    ev = {"gate": {"verdict": "deployable"},
          "ic": {"status": "ok", "t_nw": 2.0, "n_eff": 200.0},
          "paper": {"excess_vs_control_pct": -0.03, "n_closed": 200}}
    out = _mult(ev)
    assert out["paper_factor"] < 1.0 < out["ic_factor"]
    assert out["multiplier"] <= 1.0
