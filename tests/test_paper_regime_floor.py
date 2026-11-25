"""The paper-only regime size floor (Stage 3 of the rule-study loop):
``settings.PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`` re-sizes main_pipeline's
paper BUY rows (``main_orchestrator._paper_regime_floor_rows``) without touching
``HMM_BEAR_MIN_SIZE_MULTIPLIER``, which the advisory path and the Robinhood
queue share; ``execution.rule_studies.paper_regime_floor`` is the value S3's
control check and shadow compare against."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import main_orchestrator as mo
from execution import rule_studies as rs
from settings import settings


def _buy(mult, kelly=0.06, post=None, signal="BUY"):
    row = {"Symbol": "AAA", "Action Signal": signal, "Regime_Multiplier": mult, "Kelly Target": kelly}
    if post is not None:
        row["Kelly_Target_Post_Regime"] = post
    return row


@pytest.fixture
def size_down(monkeypatch):
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
    monkeypatch.setattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25)
    monkeypatch.setattr(settings, "MAX_POSITION_WEIGHT", 0.20)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", None)


def _dto(p):
    return SimpleNamespace(hmm_risk_on_probability=p)


def test_unset_floor_returns_the_same_rows(size_down):
    records = [_buy(0.3), _buy(0.25, signal="SELL")]
    assert mo._paper_regime_floor_rows(records, _dto(0.3)) is records


def test_floor_equal_to_the_shared_one_changes_nothing(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.25)
    records = [_buy(0.3)]
    assert mo._paper_regime_floor_rows(records, _dto(0.3)) is records


def test_higher_floor_rescales_buy_kelly_by_the_multiplier_ratio(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.50)
    src = _buy(0.25, kelly=0.04, post=0.05)  # p = 0.10 -> live floor 0.25
    out = mo._paper_regime_floor_rows([src], _dto(0.10))[0]
    assert out["Regime_Multiplier"] == pytest.approx(0.50)
    assert out["Kelly Target"] == pytest.approx(0.08)
    assert out["Kelly_Target_Post_Regime"] == pytest.approx(0.10)
    assert src["Kelly Target"] == 0.04  # the source row is not mutated


def test_p_above_both_floors_leaves_the_size(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.50)
    out = mo._paper_regime_floor_rows([_buy(0.7, kelly=0.05)], _dto(0.7))[0]
    assert out["Regime_Multiplier"] == pytest.approx(0.7)
    assert out["Kelly Target"] == pytest.approx(0.05)


def test_no_regime_sizing_floor_one_and_the_position_cap(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 1.0)
    out = mo._paper_regime_floor_rows([_buy(0.25, kelly=0.08)], _dto(0.05))[0]
    assert out["Regime_Multiplier"] == pytest.approx(1.0)
    assert out["Kelly Target"] == pytest.approx(0.20)  # 0.32 clamped to MAX_POSITION_WEIGHT


def test_unknown_p_uses_the_row_multiplier_or_withholds(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.50)
    above = mo._paper_regime_floor_rows([_buy(0.6, kelly=0.06)], _dto(None))[0]
    assert above["Regime_Multiplier"] == pytest.approx(0.6)
    at_floor = mo._paper_regime_floor_rows([_buy(0.25, kelly=0.04)], _dto(None))[0]
    assert at_floor["Regime_Multiplier"] == pytest.approx(0.50)
    assert at_floor["Kelly Target"] == pytest.approx(0.08)
    # A LOWER paper floor with p unknown cannot tell how far below 0.25 p was.
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.10)
    held = mo._paper_regime_floor_rows([_buy(0.25, kelly=0.04)], _dto(None))[0]
    assert held["Regime_Multiplier"] == 0.0 and held["Kelly Target"] == 0.0
    ok, why = mo._probe_weight_for_row(held, 0.02)
    assert ok == 0.0 and why == "regime_multiplier_not_positive"


def test_non_buys_block_mode_and_unmeasured_rows_are_untouched(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.50)
    sell = _buy(0.25, signal="SELL")
    nan_row = _buy(float("nan"))
    out = mo._paper_regime_floor_rows([sell, nan_row], _dto(0.1))
    assert out[0] is sell and out[1] is nan_row
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block")
    records = [_buy(0.25)]
    assert mo._paper_regime_floor_rows(records, _dto(0.1)) is records


def test_the_shared_floor_is_never_changed(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.50)
    mo._paper_regime_floor_rows([_buy(0.25)], _dto(0.1))
    from signals.regime_multiplier import bear_sizing_multiplier

    assert settings.HMM_BEAR_MIN_SIZE_MULTIPLIER == 0.25
    assert bear_sizing_multiplier(0.1) == pytest.approx(0.25)  # advisory / Robinhood sizing


def test_paper_regime_floor_falls_back_to_the_shared_floor():
    ns = SimpleNamespace(PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER=None, HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25)
    assert rs.paper_regime_floor(ns) == 0.25
    ns.PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER = 0.5
    assert rs.paper_regime_floor(ns) == 0.5
    ns.PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER = float("nan")
    assert rs.paper_regime_floor(ns) is None
    assert rs.paper_regime_floor(SimpleNamespace()) is None


def _live_like(**kw):
    base = dict(
        ENTRY_DECISION_LOG_ENABLED=True,
        PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=0, PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=0,  # amendment 8: no caps
        PAPER_PIPELINE_MAX_RUNUP_20D=0.0, PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0, HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25,
        PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER=None, PAPER_PIPELINE_SKIP_REGIME_GATES=True,
        HMM_REGIME_GATE_MODE="size_down", PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5,
        HMM_RISK_OFF_BLOCK_THRESHOLD=0.8, MACRO_REGIME_GATE_ENABLED=False, MAX_POSITION_WEIGHT=1.0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_s3_control_check_reads_the_effective_paper_floor():
    s3 = rs.get_study("s3_entry_rules")
    assert rs.pause_reason(s3, _live_like()) is None
    why = rs.pause_reason(s3, _live_like(PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER=0.5))
    assert why and why.startswith(rs.PAUSE_ENTRY_CONTROL_MISMATCH) and rs.PAPER_REGIME_FLOOR_KEY in why
    # The shared floor changing alone no longer matters once the paper floor is set.
    assert rs.pause_reason(s3, _live_like(PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER=0.25,
                                          HMM_BEAR_MIN_SIZE_MULTIPLIER=0.4)) is None


def test_higher_floor_never_pushes_buys_past_the_gross_cap(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 1.0)
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 0.5)
    rows = [dict(_buy(0.25, kelly=0.04, post=0.04), Symbol=f"S{i}") for i in range(5)]  # 0.20 total
    out = mo._paper_regime_floor_rows(rows, _dto(0.05))
    total = sum(r["Kelly Target"] for r in out)
    assert total == pytest.approx(0.5)  # 5 x 0.16 = 0.80 scaled down to the cap
    assert all(r["Kelly Target"] == pytest.approx(0.10) for r in out)
    # The pre-gross-cap weight keeps its meaning: rescaled, not gross-shrunk.
    assert all(r["Kelly_Target_Post_Regime"] == pytest.approx(0.16) for r in out)


def test_non_finite_position_cap_withholds_buys(size_down, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.5)
    monkeypatch.setattr(settings, "MAX_POSITION_WEIGHT", float("nan"), raising=False)
    out = mo._paper_regime_floor_rows([_buy(0.25), _buy(0.25, signal="SELL")], _dto(0.1))
    assert out[0]["Kelly Target"] == 0.0 and out[1]["Action Signal"] == "SELL"
