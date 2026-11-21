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
    assert m["mod_fail"]["multiplier"] == 0.5
    assert m["mod_fail"]["proposed_weight"] == 10.0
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
    assert m["mod_fail"]["multiplier"] == pytest.approx(0.3 * 1.0 + 0.7 * 0.5)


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
        assert _mods(block)["mod_fail"]["multiplier"] == 0.5
        w, info = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode="on",
                                               state=dw.load_state(path), today=date.fromisoformat(day))
        assert info["applied"] is True and w["mod_fail"] == 10.0
    block = _refresh(tmp_path, ld, "2026-11-24")  # 4 trading days: past staleness
    assert block["status"] == "unavailable"
    assert all(r["multiplier"] == 1.0 for r in block["modules"])
    w, info = dw.resolve_effective_weights("NEUTRAL", base_weights=BASE, mode="on",
                                           state=dw.load_state(path), today=date(2026, 11, 24))
    assert w == BASE and info["applied"] is False
    # Recovery ramps from the reset 1.0 memory, never snaps back to 0.5.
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
    assert state["multipliers"]["mod_fail"] == 0.5
    assert state["last_good_for"] == "2026-11-18"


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
