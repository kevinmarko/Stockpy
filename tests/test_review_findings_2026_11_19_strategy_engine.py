"""Review findings 8 & 9 (2026-11-19): Score_Components floor invariant and
NaN-safe STRONG BUY advice wording."""
from __future__ import annotations

import math
from datetime import datetime

import pytest

from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from settings import settings
from strategy_engine import StrategyEngine
from transactions_store import TransactionsStore


@pytest.fixture(autouse=True)
def _pin(monkeypatch, disable_historical_store):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", type(settings)(_env_file=None).SIGNAL_WEIGHTS)
    yield


def _engine():
    return StrategyEngine(transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))


def _bar():
    return MarketBarDTO(datetime.now(), "JNJ", 155.0, 158.0, 154.5, 157.5, 4_500_000)


def _fund(eps=9.5, bv=110.0):
    return FundamentalDataDTO(
        ticker="JNJ", company_name="J", sector="Healthcare", pe_ratio=16.5, pb_ratio=1.45,
        book_value=bv, eps_trailing=eps, dividend_yield=0.031, dividend_growth_rate=0.065,
        payout_ratio=0.52,
    )


def _macro():
    return MacroEconomicDTO(
        yield_curve_10y_2y=0.45, high_yield_oas=2.5, inflation_rate=2.1, nominal_10y=4.0,
        vix_value=15.0,
    )


def _tuple(score, log):
    from signals.base import SignalOutput
    outs = {"macd_momentum": SignalOutput(score=0.4, confidence=1.0, explanation="x", meta_label_proba=1.0)}
    return (score, log, [], {}, outs, 1.0)


def _run(tup, fund=None):
    return _engine().evaluate_security(
        bar=_bar(), fundamentals=fund or _fund(), macro=_macro(), forecast_price=168.0,
        trend_strength=72.0, atr=2.5, garch_vol=0.2, precomputed_signal_tuple=tup,
    )


def test_coverage_floor_keeps_score_components_sum_invariant(monkeypatch):
    from signals.aggregator import INSUFFICIENT_DATA_TEXT
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    tup = _tuple(50.0, [f"{INSUFFICIENT_DATA_TEXT}: 1/3 core inputs"])
    out = _run(tup)
    comps = out["Score_Components"]
    assert "macd_momentum" in comps and "coverage_floor" in comps
    assert sum(comps.values()) + 50.0 == pytest.approx(50.0)
    assert comps["coverage_floor"] == pytest.approx(-comps["macd_momentum"])


def test_unfloored_ticker_has_no_coverage_floor_entry(monkeypatch):
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [])
    out = _run(_tuple(62.0, ["normal"]))
    assert "coverage_floor" not in out["Score_Components"]


def test_strong_buy_advice_never_prints_nan_graham():
    nan_fund = _fund(eps=float("nan"))
    assert math.isnan(nan_fund.graham_number)
    out = _run(_tuple(90.0, []), fund=nan_fund)
    if out["Action Signal"] == "STRONG BUY":
        assert "nan" not in out["Advice"].lower()
        assert "unavailable" in out["Advice"]
    assert "nan" not in out["Advice"].lower()


def test_strong_buy_advice_with_finite_graham_keeps_value():
    out = _run(_tuple(90.0, []))
    if out["Action Signal"] == "STRONG BUY":
        assert "Intrinsic value ($" in out["Advice"]


def test_strong_buy_advice_never_calls_a_zero_graham_confirmation():
    """graham_number 0.0 is a measured non-positive EPS/book value; the advice
    must not say "Intrinsic value ($0.00) ... confirm accumulation"."""
    neg_fund = _fund(eps=-1.5)
    assert neg_fund.graham_number == 0.0
    out = _run(_tuple(90.0, []), fund=neg_fund)
    assert "$0.00" not in out["Advice"]
    assert "confirm accumulation" not in out["Advice"]
    if out["Action Signal"] == "STRONG BUY":
        assert "no positive intrinsic value" in out["Advice"]
