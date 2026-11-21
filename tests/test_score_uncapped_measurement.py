"""Score_Uncapped: the pre-clamp entry score, a measurement-only column.

``Score`` is clamped to 0-100 by ``SignalAggregator``; names the cap pins at 100
were indistinguishable. ``Score_Uncapped`` = 50 + the finite module contributions
(pre-clamp, pre-coverage-floor), NaN when unmeasurable. Nothing reads it for a
decision: these tests pin that ``Score`` / ``Action Signal`` are unchanged.
"""
from __future__ import annotations

import json
import math
from datetime import datetime

import pandas as pd
import pytest

from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from settings import settings
from strategy_engine import StrategyEngine, uncapped_score_from_components
from transactions_store import TransactionsStore
from execution import trade_context as tc


@pytest.fixture(autouse=True)
def _defaults(monkeypatch, disable_historical_store):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", type(settings)(_env_file=None).SIGNAL_WEIGHTS)
    yield


def _eval(weight_scale: float = 1.0, monkeypatch=None, **kw):
    if weight_scale != 1.0:
        base = dict(type(settings)(_env_file=None).SIGNAL_WEIGHTS)
        monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {k: v * weight_scale for k, v in base.items()})
    eng = StrategyEngine(transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))
    bar = MarketBarDTO(datetime.now(), "JNJ", 155.0, 158.0, 154.5, 157.5, 4_500_000)
    fund = FundamentalDataDTO(
        ticker="JNJ", company_name="J&J", sector="Healthcare", pe_ratio=16.5, pb_ratio=1.45,
        book_value=110.0, eps_trailing=9.5, dividend_yield=0.031, dividend_growth_rate=0.065,
        payout_ratio=0.52,
    )
    macro = MacroEconomicDTO(
        yield_curve_10y_2y=0.45, high_yield_oas=2.5, inflation_rate=2.1, nominal_10y=4.0, vix_value=15.0,
    )
    return eng.evaluate_security(
        bar=bar, fundamentals=fund, macro=macro, forecast_price=168.0,
        trend_strength=72.0, atr=2.5, garch_vol=0.2, **kw,
    )


class TestHelper:
    def test_base_plus_finite_contributions(self):
        assert uncapped_score_from_components({"a": 30.0, "b": -5.0}) == pytest.approx(75.0)

    def test_nan_entries_ignored(self):
        got = uncapped_score_from_components({"a": 10.0, "b": float("nan")})
        assert got == pytest.approx(60.0)

    def test_floored_row_has_no_uncapped_score(self):
        # The coverage floor replaced the score ("HOLD (insufficient data)"):
        # reporting the modules' raw sum would misstate the decision.
        got = uncapped_score_from_components({"a": 70.0, "coverage_floor": -70.0})
        assert math.isnan(got)

    @pytest.mark.parametrize("comps", [{}, None, {"a": float("nan")}, {"coverage_floor": 5.0}])
    def test_unmeasurable_is_nan_not_base_or_capped(self, comps):
        assert math.isnan(uncapped_score_from_components(comps))


class TestEvaluateSecurity:
    def test_equals_capped_when_cap_does_not_bind(self):
        out = _eval()
        assert 0 < out["Score"] < 100
        assert out["Score_Uncapped"] == pytest.approx(out["Score"], abs=0.5 + 1e-9)

    def test_exceeds_capped_when_cap_binds(self, monkeypatch):
        out = _eval(weight_scale=6.0, monkeypatch=monkeypatch)
        assert out["Score"] == 100
        assert out["Score_Uncapped"] > 100

    def test_capped_score_is_clamp_of_uncapped(self, monkeypatch):
        out = _eval(weight_scale=6.0, monkeypatch=monkeypatch)
        assert out["Score"] == int(round(max(0.0, min(100.0, out["Score_Uncapped"]))))
        assert out["Action Signal"] in {"STRONG BUY", "BUY"}

    def test_nan_path_leaves_score_and_action_unchanged(self):
        out = _eval()
        base_score, base_action = out["Score"], out["Action Signal"]
        # Precomputed aggregation with no module outputs: nothing measurable.
        out2 = _eval(precomputed_signal_tuple=(float(base_score), [], [], [], {}, 1.0))
        assert math.isnan(out2["Score_Uncapped"])
        assert out2["Score"] == base_score
        assert out2["Action Signal"] == base_action


class TestEntryContext:
    def _row(self, **kw):
        row = {"Symbol": "AAPL", "Action Signal": "BUY", "Score": 100, "Kelly Target": 0.05, "Price": 100.0}
        row.update(kw)
        return pd.Series(row)

    def _ind(self, row):
        ctx = tc.build_entry_context(row, sizing_source="kelly", effective_weight=0.05, equity=1e5, price=100.0)
        return json.loads(ctx["key_indicators_json"])

    def test_recorded_alongside_capped_score(self):
        ind = self._ind(self._row(Score_Uncapped=118.4))
        assert ind["score_uncapped"] == pytest.approx(118.4)

    def test_nan_or_missing_is_null(self):
        assert self._ind(self._row(Score_Uncapped=float("nan")))["score_uncapped"] is None
        assert self._ind(self._row())["score_uncapped"] is None
