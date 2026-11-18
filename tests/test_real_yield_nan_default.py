"""Regression tests: the real yield is NaN (unmeasured), never a fabricated 2.0.

``MacroEconomicDTO.nominal_10y`` used to default to 4.0 and every construction
site passed ``macro_raw.get('CPIAUCSL_YoY', 2.0)`` / ``.get('DGS10', 4.0)``.
``fetch_macro_raw`` never fetches either series, so ``real_yield`` was always
4.0 - 2.0 = 2.0 -- an invented number (CONSTRAINT #4). Both now default to
NaN, so ``real_yield`` is NaN and the real-yield drag is a no-op.

The old 2.0 sat exactly on the drag threshold (ry = 2.0 / 100 = 0.02, and the
drag only fires when ry > 0.02), so the drag never fired before either: the
fix must leave every Graham Num and Quality Score bit-identical.
"""

import math

import pytest

from dto_models import FundamentalDataDTO, MacroEconomicDTO
from processing_engine import ProcessingEngine
from research_engine import AdvancedResearchEngine


def _dto(ticker, price, eps, bv, dividend_yield=0.02, beta=1.1):
    dto = FundamentalDataDTO(
        ticker=ticker, pe_ratio=price / eps, pb_ratio=price / bv,
        dividend_yield=dividend_yield, book_value=bv, eps_trailing=eps,
        dividend_growth_rate=0.04, payout_ratio=0.2, sector="Technology",
        company_name=f"{ticker} Inc.", market_cap=2e9, price=price, beta=beta,
    )
    dto.raw_info = {"regularMarketPrice": price, "sector": "Technology"}
    return dto


class TestDtoDefaults:
    def test_nominal_10y_defaults_to_nan_so_real_yield_is_nan(self):
        dto = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.0,
                               inflation_rate=float("nan"))
        assert math.isnan(dto.nominal_10y)
        assert math.isnan(dto.real_yield)

    def test_real_yield_still_computed_when_both_inputs_are_real(self):
        # 4.25 - 3.0 = 1.25 percentage points.
        dto = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.0,
                               inflation_rate=3.0, nominal_10y=4.25)
        assert dto.real_yield == pytest.approx(1.25)

    def test_dict_branch_of_process_macro_regime_has_nan_real_yield(self):
        # A macro_raw dict without DGS10/CPIAUCSL_YoY (which is every real one).
        raw = {"T10Y2Y": 1.0, "BAMLH0A0HYM2": 2.0, "VIXCLS": 15.0, "SAHMREALTIME": 0.0}
        pe = ProcessingEngine()
        out = pe.process_macro_regime(raw)
        assert math.isnan(out["Real_Yield"])
        assert math.isnan(out["Inflation"])
        assert math.isnan(pe.research_engine.real_yield)


class TestDragIsNoOpOnNaN:
    @pytest.mark.parametrize("ry", [float("nan"), None])
    def test_unmeasured_real_yield_returns_fair_value_unchanged(self, ry):
        eng = AdvancedResearchEngine(real_yield=ry)
        assert eng.calculate_real_yield_drag(123.45) == 123.45

    def test_measured_real_yield_still_drags(self):
        # 3.0 pp -> ry 0.03 -> factor 1 - (0.03 - 0.02) = 0.99 -> 100 * 0.99.
        eng = AdvancedResearchEngine(real_yield=3.0)
        assert eng.calculate_real_yield_drag(100.0) == pytest.approx(99.0)


class TestScoresIdenticalToOldBehavior:
    """Old real yield 2.0 (no drag, threshold not exceeded) vs new NaN (no drag)."""

    @pytest.fixture(autouse=True)
    def _no_store_overlay(self, monkeypatch):
        # Keep the fundamentals path offline: the HistoricalStore overlay
        # would otherwise reach a live provider for these made-up tickers.
        monkeypatch.setattr("settings.settings.HISTORICAL_STORE_ENABLED", False)

    def _metrics(self, macro):
        pe = ProcessingEngine()
        pe.process_macro_regime(macro)
        # Hand-worked Graham: sqrt(22.5 * eps * bv).
        #  BORDER: eps 5, bv 12 -> sqrt(1350) = 36.7423; price 36.5 -> Graham > price, +10.
        #  BELOW:  same Graham, price 150 -> no +10.
        dtos = {
            "BORDER": _dto("BORDER", price=36.5, eps=5.0, bv=12.0),
            "BELOW": _dto("BELOW", price=150.0, eps=5.0, bv=12.0),
        }
        return pe.calculate_fundamental_metrics(dtos)

    def test_graham_and_quality_score_identical(self):
        old_macro = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.0,
                                     inflation_rate=2.0, nominal_10y=4.0)
        new_macro = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.0,
                                     inflation_rate=float("nan"))
        assert old_macro.real_yield == 2.0
        assert math.isnan(new_macro.real_yield)

        old = self._metrics(old_macro)
        new = self._metrics(new_macro)
        graham = math.sqrt(22.5 * 5.0 * 12.0)
        for sym in ("BORDER", "BELOW"):
            assert new[sym]["Graham Num"] == old[sym]["Graham Num"]
            assert new[sym]["Graham Num"] == pytest.approx(graham)
            assert new[sym]["Quality Score"] == old[sym]["Quality Score"]
        # 50 base + 10 (Graham 36.74 > 36.5); yield 0.02 and beta 1.1 add nothing.
        assert new["BORDER"]["Quality Score"] == 60
        # NaN must not accidentally award the +10 when Graham < price.
        assert new["BELOW"]["Quality Score"] == 50


class TestResearchEngineRealYieldDefault:
    """``AdvancedResearchEngine`` itself defaulted to an invented 0.0215 real
    yield. Any path that computed fundamentals before (or without) the macro
    step -- the advisory per-symbol path -- dragged every Graham value by
    (0.0215 - 0.02) = 0.15%. The default is NaN: no drag until measured."""

    def test_default_engine_applies_no_drag(self):
        from research_engine import AdvancedResearchEngine
        assert AdvancedResearchEngine().calculate_real_yield_drag(100.0) == 100.0

    def test_measured_real_yield_still_drags(self):
        from research_engine import AdvancedResearchEngine
        # 3% real yield -> drag factor 1 - (0.03 - 0.02) = 0.99.
        assert AdvancedResearchEngine(real_yield=0.03).calculate_real_yield_drag(100.0) == pytest.approx(99.0)
