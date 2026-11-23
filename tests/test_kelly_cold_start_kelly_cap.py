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
from sizing.position_sizer import KELLY_CAP, VOL_TARGET_LEVERAGE, detect_raw_cap_binding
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
    assert weight == pytest.approx(settings.KELLY_CAP)
    assert tag == f"vol_target_fallback(scalein={N_LIVE / MIN_TRADES_REQUIRED:.2f},n={N_LIVE},kelly_cap)"


def test_aggregate_fallback_low_vol_is_capped_at_kelly_cap():
    engine = StrategyEngine(transactions_store=_store_with_closed(N_LIVE))
    raw, clamped, tag = engine._calculate_kelly_sizing_detailed(0.02)
    assert raw == pytest.approx(settings.KELLY_CAP)  # capped before MAX_POSITION_WEIGHT
    assert clamped <= settings.KELLY_CAP + 1e-12
    assert clamped == pytest.approx(settings.KELLY_CAP)
    assert tag.endswith(",kelly_cap)")


def test_per_strategy_path_through_strategy_engine_is_capped():
    engine = StrategyEngine(transactions_store=_store_with_closed(N_LIVE))
    weight, tag = engine._calculate_kelly_sizing(0.02, strategy_id="main_pipeline")
    assert weight == pytest.approx(settings.KELLY_CAP)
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
    assert w == 0.0
    assert tag.endswith(",kelly_cap)")


def test_detect_raw_cap_binding_reads_the_tag():
    assert detect_raw_cap_binding("vol_target_fallback(scalein=0.87,n=26,kelly_cap)", 0.2,
                                  kelly_cap=0.2, max_leverage=2.0) == KELLY_CAP
    # Uncapped fallback below the leverage cap: nothing bound.
    assert detect_raw_cap_binding("vol_target_fallback(scalein=0.87,n=26)", 0.15,
                                  kelly_cap=0.2, max_leverage=2.0) is None
    # Advisory's own (uncapped) vol-target path passes kelly_cap=0.0 and keeps
    # its leverage-cap telemetry.
    assert detect_raw_cap_binding("vol_target_fallback", 2.0, kelly_cap=0.0,
                                  max_leverage=2.0) == VOL_TARGET_LEVERAGE
    assert detect_raw_cap_binding("vol_target_fallback", 0.5, kelly_cap=0.0,
                                  max_leverage=2.0) is None
