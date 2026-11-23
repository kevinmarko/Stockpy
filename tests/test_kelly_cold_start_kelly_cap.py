"""tests/test_kelly_cold_start_kelly_cap.py

Regression for the 2026-11-23 paper-review finding: below MIN_TRADES_REQUIRED
closed trades, the vol-target fallback (``VOL_TARGET / vol x scale_in``) was
bounded only by MAX_LEVERAGE and MAX_POSITION_WEIGHT, never by KELLY_CAP. A
2%-vol name at n=26 sized at the full position limit (CRAC: pre-regime 1.0),
and the daily entry cap, which ranks by Kelly, picked the lowest-vol names
first. Both fallbacks now share ``sizing.vol_target.cold_start_vol_target_weight``
and cap at KELLY_CAP.
"""
from __future__ import annotations

import math

import pandas as pd
import pytest

from settings import settings
from sizing.kelly import MIN_TRADES_REQUIRED, kelly_sizing_for_strategy
from sizing.position_sizer import (
    COLD_START_KELLY_CAP,
    VOL_TARGET_LEVERAGE,
    CapEventSummary,
    detect_raw_cap_binding,
    size_position,
)
from sizing.vol_target import cold_start_vol_target_weight, volatility_target_weight
from strategy_engine import StrategyEngine
from transactions_store import TransactionsStore

N_LIVE = 26  # the live main_pipeline closed-trade count at the review


def _store_with_closed(n: int, strategy: str = "main_pipeline") -> TransactionsStore:
    store = TransactionsStore(db_url="sqlite:///:memory:")
    now = pd.Timestamp.now("UTC")
    for i in range(n):
        tid = store.record_trade(symbol="AAA", side="long", entry_ts=now, entry_price=100.0,
                                 shares=1.0, strategy=strategy)
        store.close_trade(tid, exit_ts=now + pd.Timedelta(days=i), exit_price=101.0 if i % 2 else 99.0)
    return store


@pytest.fixture(autouse=True)
def _live_like_settings(monkeypatch):
    monkeypatch.setattr(settings, "KELLY_CAP", 0.20)
    monkeypatch.setattr(settings, "VOL_TARGET", 0.10)
    monkeypatch.setattr(settings, "MAX_LEVERAGE", 2.0)
    monkeypatch.setattr(settings, "MAX_POSITION_WEIGHT", 1.0)  # the live .env value


def test_per_strategy_fallback_low_vol_is_capped_at_kelly_cap():
    store = _store_with_closed(N_LIVE)
    weight, tag = kelly_sizing_for_strategy(
        store, strategy_id="main_pipeline", realized_vol=0.02,
        cap=settings.KELLY_CAP, target_vol=settings.VOL_TARGET, max_leverage=settings.MAX_LEVERAGE,
    )
    assert weight <= settings.KELLY_CAP + 1e-12
    # Capped first, then ramped: 0.20 x 26/30, not a flat 0.20 (or the old 1.0).
    assert weight == pytest.approx(settings.KELLY_CAP * N_LIVE / MIN_TRADES_REQUIRED)
    assert tag == f"vol_target_fallback(scalein={N_LIVE / MIN_TRADES_REQUIRED:.2f},n={N_LIVE},kelly_cap)"


@pytest.mark.parametrize("n", [3, 12, 20, 29])
def test_ramp_still_scales_capped_names_in(n):
    """The cap must not flatten every low-vol name to 0.20 a few trades in."""
    store = _store_with_closed(n)
    weight, _tag = kelly_sizing_for_strategy(store, strategy_id="main_pipeline", realized_vol=0.02)
    assert weight == pytest.approx(0.20 * n / MIN_TRADES_REQUIRED)


def test_aggregate_fallback_low_vol_is_capped_at_kelly_cap():
    engine = StrategyEngine(transactions_store=_store_with_closed(N_LIVE))
    raw, clamped, tag = engine._calculate_kelly_sizing_detailed(0.02)
    expected = settings.KELLY_CAP * N_LIVE / MIN_TRADES_REQUIRED
    assert raw == pytest.approx(expected)  # capped before MAX_POSITION_WEIGHT
    assert clamped <= settings.KELLY_CAP + 1e-12
    assert clamped == pytest.approx(expected)
    assert tag.endswith(",kelly_cap)")


def test_per_strategy_path_through_strategy_engine_is_capped():
    engine = StrategyEngine(transactions_store=_store_with_closed(N_LIVE))
    weight, tag = engine._calculate_kelly_sizing(0.02, strategy_id="main_pipeline")
    assert weight == pytest.approx(settings.KELLY_CAP * N_LIVE / MIN_TRADES_REQUIRED)
    assert "kelly_cap" in tag


@pytest.mark.parametrize("vol", [0.60, 1.00])
def test_normal_vol_is_unchanged(vol):
    """A weight already under KELLY_CAP is exactly the old ramped vol-target weight."""
    store = _store_with_closed(N_LIVE)
    weight, tag = kelly_sizing_for_strategy(store, strategy_id="main_pipeline", realized_vol=vol)
    scale_in = N_LIVE / MIN_TRADES_REQUIRED
    expected = volatility_target_weight(vol, target_vol=0.10, max_leverage=2.0) * scale_in
    assert expected < 0.20
    assert math.isclose(weight, expected, rel_tol=1e-12)
    assert tag == f"vol_target_fallback(scalein={scale_in:.2f},n={N_LIVE})"


@pytest.mark.parametrize("vol", [None, float("nan"), float("inf"), 0.0, -0.1, "x"])
def test_unusable_vol_sizes_zero(vol):
    w, tag = cold_start_vol_target_weight(vol, 10, min_trades=30, target_vol=0.1,
                                          max_leverage=2.0, kelly_cap=0.2)
    assert (w, tag) == (0.0, "cold_start_no_vol")


@pytest.mark.parametrize("cap", [float("nan"), float("inf"), -0.1, None])
def test_unusable_kelly_cap_fails_closed(cap):
    w, tag = cold_start_vol_target_weight(0.02, 26, min_trades=30, target_vol=0.1,
                                          max_leverage=2.0, kelly_cap=cap)
    assert (w, tag) == (0.0, "cold_start_bad_cap")
    # Not a cap binding: never counted toward escalation.
    assert detect_raw_cap_binding(tag, w, kelly_cap=0.2, max_leverage=2.0) is None


def test_detect_raw_cap_binding_reads_the_tag():
    assert detect_raw_cap_binding("vol_target_fallback(scalein=0.87,n=26,kelly_cap)", 0.2,
                                  kelly_cap=0.2, max_leverage=2.0) == COLD_START_KELLY_CAP
    # Uncapped fallback below the leverage cap: nothing bound.
    assert detect_raw_cap_binding("vol_target_fallback(scalein=0.87,n=26)", 0.15,
                                  kelly_cap=0.2, max_leverage=2.0) is None
    # Advisory's own (uncapped) vol-target path passes kelly_cap=0.0 and keeps
    # its leverage-cap telemetry.
    assert detect_raw_cap_binding("vol_target_fallback", 2.0, kelly_cap=0.0,
                                  max_leverage=2.0) == VOL_TARGET_LEVERAGE
    assert detect_raw_cap_binding("vol_target_fallback", 0.5, kelly_cap=0.0,
                                  max_leverage=2.0) is None


def test_cold_start_cap_is_reported_but_not_a_capped_event():
    """Not was_capped, so the default-on cap escalation and the capped-fraction
    alert never fire on the near-universal cold-start cap."""
    d = size_position(
        0.20, regime_multiplier=1.0, meta_label_composite=1.0, max_position_weight=1.0,
        path_tag="vol_target_fallback(scalein=0.87,n=26,kelly_cap)", raw_weight=0.20,
        kelly_cap=0.20, max_leverage=2.0,
        recent_cap_events=CapEventSummary(consecutive_capped_cycles=0), escalation_threshold=5,
        escalation_factor=0.5,
    )
    assert d.final_weight == pytest.approx(0.20)
    assert d.binding_constraint == COLD_START_KELLY_CAP
    assert d.was_capped is False
    assert d.escalation_applied is False


def test_max_position_weight_below_the_cold_start_cap_is_still_a_capped_event():
    d = size_position(
        0.10, regime_multiplier=1.0, meta_label_composite=1.0, max_position_weight=0.10,
        path_tag="vol_target_fallback(scalein=0.87,n=26,kelly_cap)", raw_weight=0.20,
        kelly_cap=0.20, max_leverage=2.0,
    )
    assert d.binding_constraint == "max_position_weight"
    assert d.was_capped is True


def test_six_capped_cold_start_cycles_never_escalate(tmp_path):
    """End to end through the durable audit log: the cold-start cap binds
    every cycle, but is recorded as was_capped=False (as the pipeline's
    audit writer does from Sizing_Was_Capped), so the consecutive-capped
    count stays 0 and the default-on escalation (5 cycles, x0.5) never halves
    the weight."""
    from sizing.cap_audit_store import CapAuditStore

    store = CapAuditStore(f"sqlite:///{tmp_path / 'cap.db'}")
    tag = "vol_target_fallback(scalein=0.87,n=26,kelly_cap)"
    weights = []
    for cycle in range(8):
        history = store.get_consecutive_capped_cycles("CRAC", strategy_id="main_pipeline")
        d = size_position(
            0.20 * 26 / 30, regime_multiplier=1.0, meta_label_composite=1.0, max_position_weight=1.0,
            path_tag=tag, raw_weight=0.20 * 26 / 30, kelly_cap=0.20, max_leverage=2.0,
            recent_cap_events=history, escalation_threshold=5, escalation_factor=0.5,
        )
        weights.append(d.final_weight)
        store.record_cap_events([{
            "symbol": "CRAC", "strategy_id": "main_pipeline", "raw_weight": None,
            "final_weight": d.final_weight, "binding_constraint": d.binding_constraint,
            "was_capped": d.was_capped, "cycle_id": f"c{cycle}",
        }], cycle_id=f"c{cycle}")
        assert d.escalation_applied is False
    assert store.get_consecutive_capped_cycles("CRAC", strategy_id="main_pipeline").consecutive_capped_cycles == 0
    assert weights == [pytest.approx(0.20 * 26 / 30)] * 8
