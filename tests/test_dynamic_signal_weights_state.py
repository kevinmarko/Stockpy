"""Daily decision state for dynamic signal weights.

Once-per-ET-day update, EMA smoothing, the synthetic ``persist=False`` path,
evidence-store failure (last good held up to 3 trading days as ``stale``, then
1.0 ``unavailable``, never raising), re-seeding from the last snapshot, and
the resolver in off / shadow / on.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from settings import settings
from signals import dynamic_weights as dw

BASE = {"macro_regime": 45.0, "mod_fail": 20.0, "mod_ok": 10.0, "regime_multiplier": 0.0}


def _at(day: str, hour_utc: int = 22) -> datetime:
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, hour_utc, 0, tzinfo=timezone.utc)


class _Loaders:
    def __init__(self, gate=None):
        self.panel_calls = 0
        self.fail = False
        self.gate = gate or {"mod_fail": {"verdict": "failed"}, "mod_ok": {"verdict": "deployable"},
                             "macro_regime": {"verdict": "deployable"}}

    def panel(self, start, end, modules):
        self.panel_calls += 1
        if self.fail:
            raise RuntimeError("panel store unreadable")
        return pd.DataFrame(columns=["trading_date", "symbol", "module", "raw_score"])

    def gates(self, modules):
        return {m: self.gate.get(m, {"verdict": "unknown"}) for m in modules}


def _refresh(tmp_path, loaders, day, mode="shadow", persist=True, hour=22):
    return dw.refresh_daily_decision(
        pd.DataFrame(), market_regime="NEUTRAL", persist=persist, now=_at(day, hour), mode=mode,
        panel_loader=loaders.panel, gate_loader=loaders.gates, base_weights=BASE, disabled=[],
        path=tmp_path / dw.STATE_FILENAME,
    )


def _mods(block):
    return {r["module"]: r for r in block["modules"]}


@pytest.fixture(autouse=True)
def _flat_regime(monkeypatch):
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {})


def test_off_mode_computes_nothing(tmp_path):
    ld = _Loaders()
    assert _refresh(tmp_path, ld, "2026-11-18", mode="off") is None
    assert ld.panel_calls == 0
    assert not (tmp_path / dw.STATE_FILENAME).exists()


def test_shadow_decision_block_contract(tmp_path):
    block = _refresh(tmp_path, _Loaders(), "2026-11-18")
    assert block["mode"] == "shadow" and block["status"] == "ok" and block["applied"] is False
    assert block["computed_for"] == "2026-11-18"
    assert block["scope_notes"]
    m = _mods(block)
    # First-ever EMA starts from neutral 1.0: 0.3 * 0.5 (raw, failed gate) + 0.7 * 1.0.
    assert m["mod_fail"]["raw_multiplier"] == 0.5
    assert m["mod_fail"]["multiplier"] == pytest.approx(0.85)
    assert m["mod_fail"]["proposed_weight"] == pytest.approx(17.0)
    assert m["mod_fail"]["applied_weight"] == 20.0  # shadow: applied == base
    assert m["mod_fail"]["ic"]["status"] == "unavailable"
    assert m["mod_fail"]["ic"]["mean_ic"] is None  # unmeasured is null, never 0
    assert m["macro_regime"]["pinned"] is True and m["macro_regime"]["multiplier"] == 1.0
    assert m["regime_multiplier"]["pinned"] is True
    json.dumps(block, allow_nan=False)  # strict-JSON serialisable


def test_once_per_et_day_and_ema(tmp_path):
    ld = _Loaders()
    _refresh(tmp_path, ld, "2026-11-18")
    _refresh(tmp_path, ld, "2026-11-18", hour=23)
    assert ld.panel_calls == 1  # second cycle the same ET day reuses the vector
    ld.gate["mod_fail"] = {"verdict": "deployable"}
    block = _refresh(tmp_path, ld, "2026-11-19")
    assert ld.panel_calls == 2
    m = _mods(block)
    assert m["mod_fail"]["raw_multiplier"] == 1.0
    assert m["mod_fail"]["multiplier"] == pytest.approx(0.3 * 1.0 + 0.7 * 0.85)


def test_weekend_keeps_last_trading_day_vector(tmp_path):
    ld = _Loaders()
    _refresh(tmp_path, ld, "2026-11-20")
    block = _refresh(tmp_path, ld, "2026-11-21")  # Saturday
    assert ld.panel_calls == 1
    assert block["computed_for"] == "2026-11-20"


def test_synthetic_cycle_persists_nothing(tmp_path):
    block = _refresh(tmp_path, _Loaders(), "2026-11-18", persist=False)
    assert block["status"] == "ok"
    assert not (tmp_path / dw.STATE_FILENAME).exists()


def test_evidence_failure_holds_last_good_then_unavailable(tmp_path):
    ld = _Loaders()
    _refresh(tmp_path, ld, "2026-11-18")
    ld.fail = True
    path = tmp_path / dw.STATE_FILENAME
    for day in ("2026-11-19", "2026-11-20", "2026-11-23"):  # 1..3 trading days later
        block = _refresh(tmp_path, ld, day)
        assert block["status"] == "stale"
        assert _mods(block)["mod_fail"]["multiplier"] == pytest.approx(0.85)
        w, info = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode="on",
                                               state=dw.load_state(path), today=date.fromisoformat(day))
        assert info["applied"] is True and w["mod_fail"] == pytest.approx(17.0)
    block = _refresh(tmp_path, ld, "2026-11-24")  # 4 trading days: past staleness
    assert block["status"] == "unavailable"
    assert all(r["multiplier"] == 1.0 for r in block["modules"])
    w, info = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode="on",
                                           state=dw.load_state(path), today=date(2026, 11, 24))
    assert w == BASE and info["applied"] is False
    # Recovery ramps from the reset 1.0 memory, never snaps back to the held value.
    ld.fail = False
    block = _refresh(tmp_path, ld, "2026-11-25")
    assert block["status"] == "ok"
    assert _mods(block)["mod_fail"]["multiplier"] == pytest.approx(0.3 * 0.5 + 0.7 * 1.0)


def test_refresh_never_raises_on_broken_inputs(tmp_path):
    def boom(*a, **k):
        raise ValueError("gate store broken")

    block = dw.refresh_daily_decision(
        "not a frame", market_regime=None, now=_at("2026-11-18"), mode="shadow",
        panel_loader=boom, gate_loader=boom, base_weights=BASE, disabled=[], path=tmp_path / "s.json",
    )
    assert block["status"] == "unavailable"


def test_reseed_from_snapshot_when_state_lost(tmp_path):
    _refresh(tmp_path, _Loaders(), "2026-11-18")
    block = json.loads((tmp_path / dw.STATE_FILENAME).read_text())
    snap_block = dw._decision_block(block, mode="shadow", base=BASE, today=date(2026, 11, 18))
    (tmp_path / "state_snapshot.json").write_text(json.dumps({"dynamic_signal_weights": snap_block}))
    (tmp_path / dw.STATE_FILENAME).unlink()
    state = dw.load_state(tmp_path / dw.STATE_FILENAME)
    assert state["reseeded_from_snapshot"] is True
    assert state["multipliers"]["mod_fail"] == pytest.approx(0.85)
    assert state["last_good_for"] == "2026-11-18"
    # A reseeded state is due: the same day's cycle rebuilds the evidence rows...
    ld = _Loaders()
    block = _refresh(tmp_path, ld, "2026-11-18", hour=23)
    assert ld.panel_calls == 1
    assert _mods(block)["mod_fail"]["gate"]["verdict"] == "failed"
    # ...and smooths from the reseeded memory (0.85), not from 1.0.
    assert _mods(block)["mod_fail"]["multiplier"] == pytest.approx(0.3 * 0.5 + 0.7 * 0.85)


def test_resolver_off_and_shadow_return_regime_weights_unchanged(tmp_path):
    _refresh(tmp_path, _Loaders(), "2026-11-18")
    state = dw.load_state(tmp_path / dw.STATE_FILENAME)
    for mode in ("off", "shadow"):
        w, info = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode=mode, state=state,
                                               today=date(2026, 11, 18))
        assert w == BASE and info["applied"] is False


def test_resolver_on_applies_multipliers_and_pins_macro(tmp_path):
    state = {"status": "ok", "last_good_for": "2026-11-18",
             "multipliers": {"mod_fail": 0.5, "mod_ok": 1.2, "macro_regime": 0.3}}
    w, info = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode="on", state=state,
                                           today=date(2026, 11, 18))
    assert w["mod_fail"] == 10.0
    assert w["mod_ok"] == pytest.approx(12.0)
    assert w["macro_regime"] == 45.0  # pinned even if the state says otherwise
    assert w["regime_multiplier"] == 0.0


def test_resolver_on_regime_override_then_multiplier(monkeypatch):
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {"RECESSION": {"mod_fail": 40.0}})
    state = {"status": "ok", "last_good_for": "2026-11-18", "multipliers": {"mod_fail": 0.5}}
    w, _ = dw.resolve_effective_weights("RECESSION", base_weights=BASE, mode="on", state=state,
                                        today=date(2026, 11, 18))
    assert w["mod_fail"] == 20.0  # 40 (regime override) x 0.5


def test_unknown_mode_value_collapses_to_off():
    from settings import Settings

    assert Settings._coerce_dynamic_signal_weights_mode("ON ") == "on"
    assert Settings._coerce_dynamic_signal_weights_mode("yes") == "off"
    assert Settings.model_fields["DYNAMIC_SIGNAL_WEIGHTS_MODE"].default == "shadow"


def test_mode_is_a_dangerous_key():
    from settings_keysets import DANGEROUS_KEYS

    assert "DYNAMIC_SIGNAL_WEIGHTS_MODE" in DANGEROUS_KEYS


# ---------------------------------------------------------------------------
# Review fixes (PR #1261)
# ---------------------------------------------------------------------------
def test_lost_gate_evidence_is_an_evidence_failure_not_a_relaxed_verdict(tmp_path, monkeypatch):
    """validation_runs returning nothing AND no readable report -> raise (stale
    hold), never every failed verdict silently becoming unknown (0.75)."""
    monkeypatch.setattr(dw, "_latest_validation_rows", lambda: ({}, None))
    with pytest.raises(RuntimeError, match="gate evidence unavailable"):
        dw.gate_evidence(["cross_sectional_momentum", "rsi_extremes"], reports_dir=tmp_path, strict=True)
    # Non-strict callers keep the per-module unknown.
    ev = dw.gate_evidence(["cross_sectional_momentum"], reports_dir=tmp_path)
    assert ev["cross_sectional_momentum"]["verdict"] == "unknown"

    import shared.live_weight_deployability as lwd

    monkeypatch.setattr(lwd, "_DEFAULT_REPORTS_DIR", tmp_path)
    ld = _Loaders()
    path = tmp_path / dw.STATE_FILENAME
    _refresh(tmp_path, ld, "2026-11-18")
    held = dw.refresh_daily_decision(
        pd.DataFrame(), market_regime="NEUTRAL", now=_at("2026-11-19"), mode="shadow",
        panel_loader=ld.panel, base_weights={"cross_sectional_momentum": 15.0, "mod_fail": 20.0},
        disabled=[], path=path,
    )
    assert held["status"] == "stale"
    assert "gate evidence unavailable" in held["error"]


def test_unknown_gate_never_raises_a_module_above_its_previous_multiplier(tmp_path):
    ld = _Loaders()
    _refresh(tmp_path, ld, "2026-11-18")
    ld.gate["mod_fail"] = {"verdict": "failed"}
    _refresh(tmp_path, ld, "2026-11-19")
    _refresh(tmp_path, ld, "2026-11-20")  # smoothed now well below 0.75
    prior = _mods(_refresh(tmp_path, ld, "2026-11-20", hour=23))["mod_fail"]["multiplier"]
    assert prior < 0.75
    ld.gate["mod_fail"] = {"verdict": "unknown"}  # raw 0.75 > prior: must not pull it up
    for day in ("2026-11-23", "2026-11-24", "2026-11-25"):
        m = _mods(_refresh(tmp_path, ld, day))["mod_fail"]
        assert m["raw_multiplier"] == 0.75
        assert m["multiplier"] <= prior + 1e-12
        prior = m["multiplier"]


def _panel_and_closes(last_day: str, n_syms: int = 20, n_days: int = 40, seed: int = 1):
    import numpy as np

    rng = np.random.RandomState(seed)
    dates = pd.bdate_range(end=pd.Timestamp(last_day), periods=n_days)
    syms = [f"S{i:02d}" for i in range(n_syms)]
    closes = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (n_days, n_syms)), axis=0)),
                          index=dates, columns=syms)
    scores = pd.DataFrame(rng.uniform(-1, 1, (n_days, n_syms)), index=dates, columns=syms)
    panel = scores.stack().rename("raw_score").reset_index()
    panel.columns = ["trading_date", "symbol", "raw_score"]
    panel["module"] = "mod_ok"
    return panel, closes


def _refresh_with(tmp_path, panel, closes, now, persist=False):
    return dw.refresh_daily_decision(
        closes, market_regime="NEUTRAL", persist=persist, now=now, mode="shadow",
        panel_loader=lambda a, b, m: panel, gate_loader=_Loaders().gates,
        base_weights=BASE, disabled=[], path=tmp_path / "pc_state.json",
    )


def test_degraded_closes_with_panel_rows_hold_instead_of_locking_in_ok(tmp_path):
    panel, closes = _panel_and_closes("2026-11-18")
    assert _refresh_with(tmp_path, panel, closes, _at("2026-11-18"))["status"] == "ok"
    thin = _refresh_with(tmp_path, panel, closes.iloc[:, :10], _at("2026-11-18"))
    assert thin["status"] == "unavailable" and "closes unusable" in thin["error"]
    stale = _refresh_with(tmp_path, panel, closes.iloc[:-3], _at("2026-11-18"))
    assert stale["status"] == "unavailable" and "closes stale" in stale["error"]
    # Monday morning: Friday's bar is the previous trading day -> fine.
    fri_panel, fri_closes = _panel_and_closes("2026-11-20")
    assert _refresh_with(tmp_path, fri_panel, fri_closes, _at("2026-11-23", 13))["status"] == "ok"


def test_pre_close_run_ignores_todays_bar_post_close_uses_it(tmp_path):
    """End to end through refresh_daily_decision: 15:00 ET cuts today's
    (forming) bar, 16:30 ET uses it, and perturbing today's bar before the
    close leaves the decision bit-identical."""
    panel, closes = _panel_and_closes("2026-11-18")
    pre = _at("2026-11-18", 20)  # 15:00 ET
    post = _at("2026-11-18", 21) + pd.Timedelta(minutes=30)  # 16:30 ET
    a = _mods(_refresh_with(tmp_path, panel, closes, pre))["mod_ok"]["ic"]
    b = _mods(_refresh_with(tmp_path, panel, closes, post))["mod_ok"]["ic"]
    assert b["n_days"] == a["n_days"] + 1  # one more panel day matured with today's close
    bumped = closes.copy()
    bumped.iloc[-1] = bumped.iloc[-1].to_numpy()[::-1] * 3.0  # reorders the cross-section
    pre_block = _refresh_with(tmp_path, panel, closes, pre)
    pre_bumped = _refresh_with(tmp_path, panel, bumped, pre)
    for blk in (pre_block, pre_bumped):
        blk.pop("computed_at")
    assert json.dumps(pre_block, sort_keys=True) == json.dumps(pre_bumped, sort_keys=True)
    post_bumped = _mods(_refresh_with(tmp_path, panel, bumped, post))["mod_ok"]["ic"]
    assert post_bumped != b  # after the close today's bar IS evidence


def test_on_block_applied_reflects_the_persisted_state_not_an_unpersisted_one(tmp_path):
    path = tmp_path / dw.STATE_FILENAME
    ld = _Loaders()
    # Synthetic (persist=False) first cycle in "on": nothing on disk -> not applied.
    block = _refresh(tmp_path, ld, "2026-11-18", mode="on", persist=False)
    assert not path.exists()
    assert block["applied"] is False
    assert all(r["applied_weight"] == r["base_weight"] for r in block["modules"])
    assert _mods(block)["mod_fail"]["proposed_weight"] == pytest.approx(17.0)
    # Persisted: applied, and applied_weight == what the resolver returns.
    block = _refresh(tmp_path, ld, "2026-11-18", mode="on", persist=True)
    w, _ = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode="on",
                                        state=dw.load_state(path), today=date(2026, 11, 18))
    assert block["applied"] is True
    assert {r["module"]: r["applied_weight"] for r in block["modules"]} == pytest.approx(w)


def test_outer_failure_never_reports_mode_none(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", "shadow")

    def broken(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(dw, "load_state", broken)
    block = dw.refresh_daily_decision(pd.DataFrame(), now=_at("2026-11-18"), base_weights=BASE,
                                      disabled=[], path=tmp_path / "x.json")
    assert block["status"] == "unavailable" and block["mode"] == "shadow"


def test_atomic_write_fsyncs(tmp_path, monkeypatch):
    import os

    calls = []
    real = os.fsync

    def spy(fd):
        calls.append(fd)
        return real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    dw._atomic_write_json(tmp_path / "s.json", {"a": 1})
    assert calls and json.loads((tmp_path / "s.json").read_text()) == {"a": 1}


def test_default_window_lets_the_ic_mature():
    from settings import Settings

    window = Settings.model_fields["DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS"].default
    horizon = Settings.model_fields["DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS"].default
    assert window == 120 and window / horizon >= dw.MIN_N_EFF
