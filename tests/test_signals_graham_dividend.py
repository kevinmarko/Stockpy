"""tests/test_signals_graham_dividend.py

Missing fundamentals are not negative evidence (plan
``.claude/scoring_parity_and_input_defaults_implementation_plan.md``, Phase 2
item 3; evidence: the scoring-defaults audit, rows #5 and #5b).

Pins, with the OLD behaviour recorded next to each NEW one:

* ``FundamentalDataDTO`` stores an unreported per-share/dividend field as NaN
  (``FundamentalDataDTO.NOT_REPORTED``), never 0.0; an explicit 0.0 stays a
  measured 0.0.
* ``graham_number``: NaN when EPS/book value was not reported; 0.0 only for a
  MEASURED non-positive input. ``graham_value`` scores NaN 0 ("unavailable")
  and keeps -5 for the measured case -- in both the vectorized and the
  per-row path.
* ``is_dividend_sustainable`` is tri-state: a negative payout ratio (a
  loss-making payer such as KRO) is False (-25), not "Sustainable +10";
  an unreported payout ratio is None (0, "unknown").
* ``dividend_quality``: unreported yield -> excluded with a disclosure; a
  measured 0.0 yield is still scored as a non-payer (0, silent).
* ``macro_regime``: an unknown sector gets no sector rotation adjustment
  (score unchanged) and the explanation says so.
* DTO NaN values serialize as JSON null through the snapshot writer's
  ``_json_safe``.
"""
from __future__ import annotations

import json
import math
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from signals.base import SignalContext
from signals.dividend_quality import DividendQualitySignal
from signals.graham_value import GrahamValueSignal
from signals.macro_regime import MacroRegimeSignal

# Scores the pre-2026-11 code produced for the same inputs (old vs new).
OLD_GRAHAM_MISSING_SCORE = -5.0 / 15.0  # "-5 No Intrinsic Graham Value possible"
OLD_DIVIDEND_NEGATIVE_PAYOUT_SCORE = 10.0 / 25.0  # "+10 Sustainable Dividend"
OLD_DIVIDEND_ABSENT_PAYOUT_KEY_SCORE = 10.0 / 25.0  # absent key -> 0.0 -> +10


def _fund(**overrides) -> FundamentalDataDTO:
    kw = dict(
        ticker="TEST", pe_ratio=None, pb_ratio=None, dividend_yield=0.0,
        book_value=20.0, eps_trailing=5.0, dividend_growth_rate=0.02,
        payout_ratio=0.3, sector="Technology", company_name="Test Co",
    )
    kw.update(overrides)
    return FundamentalDataDTO(**kw)


def _ctx(fund: FundamentalDataDTO, regime_macro: MacroEconomicDTO | None = None) -> SignalContext:
    bar = MarketBarDTO(datetime(2026, 11, 17), fund.ticker, 50.0, 51.0, 49.0, 50.0, 1_000)
    macro = regime_macro or MacroEconomicDTO(
        yield_curve_10y_2y=0.5, high_yield_oas=2.0, inflation_rate=0.03, vix_value=15.0,
    )
    return SignalContext(bar=bar, fundamentals=fund, macro=macro)


def _row(price: float = 50.0, sector: str = "Technology") -> pd.Series:
    return pd.Series({"current_price": price, "sector": sector})


# ---------------------------------------------------------------------------
# FundamentalDataDTO
# ---------------------------------------------------------------------------

class TestFundamentalDtoNotReported:
    def test_from_raw_dict_absent_keys_are_nan_not_zero(self):
        dto = FundamentalDataDTO.from_raw_dict("MS", {"sector": "Financial Services"})
        for field in ("book_value", "eps_trailing", "dividend_yield", "payout_ratio"):
            assert math.isnan(getattr(dto, field)), field  # was 0.0
        assert math.isnan(dto.graham_number)  # was 0.0 -> -5
        assert dto.is_dividend_sustainable is None  # was True (+10)

    @pytest.mark.parametrize("missing", [None, float("nan"), "N/A", "", "garbage"])
    def test_unreported_inputs_all_normalize_to_nan(self, missing):
        dto = FundamentalDataDTO.from_raw_dict(
            "AMAT", {"trailingEps": missing, "bookValue": 25.0, "payoutRatio": missing,
                     "dividendYield": missing},
        )
        assert math.isnan(dto.eps_trailing)
        assert math.isnan(dto.graham_number)
        assert math.isnan(dto.dividend_yield)
        assert dto.is_dividend_sustainable is None

    def test_explicit_zero_is_a_measured_zero(self):
        dto = _fund(dividend_yield=0.0, eps_trailing=0.0, payout_ratio=0.0)
        assert dto.dividend_yield == 0.0
        assert dto.eps_trailing == 0.0
        assert dto.graham_number == 0.0  # measured non-positive EPS
        assert dto.is_dividend_sustainable is True  # non-payer, nothing to fund

    def test_unavailable_factory(self):
        dto = FundamentalDataDTO.unavailable("SITM")
        assert dto.ticker == "SITM"
        assert dto.sector == "Unknown"
        assert dto.pe_ratio is None and dto.pb_ratio is None
        for field in ("book_value", "eps_trailing", "dividend_yield",
                      "dividend_growth_rate", "payout_ratio"):
            assert math.isnan(getattr(dto, field)), field
        assert math.isnan(dto.graham_number)
        assert dto.is_dividend_sustainable is None
        assert "nan" in repr(dto)  # __repr__ must not raise on NaN graham

    def test_is_reported(self):
        assert FundamentalDataDTO.is_reported(0.0)
        assert FundamentalDataDTO.is_reported(-1.5)
        for v in (None, float("nan"), float("inf"), "x", True):
            assert not FundamentalDataDTO.is_reported(v)


class TestGrahamNumberStates:
    def test_positive(self):
        assert _fund(eps_trailing=5.0, book_value=20.0).graham_number == pytest.approx(
            math.sqrt(22.5 * 5.0 * 20.0))

    @pytest.mark.parametrize("eps,bv", [(-2.0, 20.0), (5.0, -1.0), (0.0, 20.0)])
    def test_measured_non_positive_is_zero(self, eps, bv):
        assert _fund(eps_trailing=eps, book_value=bv).graham_number == 0.0

    def test_measured_negative_eps_decides_even_with_book_missing(self):
        # No positive Graham value can exist with a measured loss.
        assert _fund(eps_trailing=-1.0, book_value=None).graham_number == 0.0

    @pytest.mark.parametrize("eps,bv", [(None, 20.0), (5.0, None), (None, None)])
    def test_unreported_input_is_nan(self, eps, bv):
        assert math.isnan(_fund(eps_trailing=eps, book_value=bv).graham_number)


class TestIsDividendSustainable:
    def test_negative_payout_is_not_sustainable(self):
        # KRO-like loss-making payer: old `payout < 0.75` -> True ("+10").
        assert _fund(dividend_yield=0.05, payout_ratio=-0.8).is_dividend_sustainable is False

    @pytest.mark.parametrize("sector", ["Real Estate", "Financial Services", "REIT - Mortgage"])
    def test_negative_payout_reit_financial_also_not_sustainable(self, sector):
        # ARR/DX/MFA/RWT-like mREITs.
        dto = _fund(dividend_yield=0.12, payout_ratio=-1.3, sector=sector)
        assert dto.is_dividend_sustainable is False

    def test_missing_payout_is_unknown(self):
        assert _fund(dividend_yield=0.05, payout_ratio=None).is_dividend_sustainable is None
        assert _fund(dividend_yield=0.05, payout_ratio=float("nan")).is_dividend_sustainable is None

    def test_zero_payout_with_reported_yield_is_unknown(self):
        # Contradictory vendor data (a payer cannot have a 0 payout): unknown,
        # never the -25 "Yield Trap" penalty (CONSTRAINT #4).
        assert _fund(dividend_yield=0.04, payout_ratio=0.0).is_dividend_sustainable is None
        row_out, vec = _dividend_both_paths(_fund(dividend_yield=0.04, payout_ratio=0.0))
        assert row_out.score == 0.0 and vec["score"] == 0.0
        assert "Yield Trap" not in row_out.explanation

    @pytest.mark.parametrize("payout,sector,expected", [
        (0.5, "Technology", True), (0.74, "Technology", True), (0.75, "Technology", False),
        (0.9, "Technology", False), (0.9, "Real Estate", True), (0.95, "Real Estate", False),
        (1.4, "Financial Services", False),
    ])
    def test_thresholds_unchanged_for_measured_non_negative_payout(self, payout, sector, expected):
        dto = _fund(dividend_yield=0.03, payout_ratio=payout, sector=sector)
        assert dto.is_dividend_sustainable is expected


# ---------------------------------------------------------------------------
# graham_value -- both paths
# ---------------------------------------------------------------------------

def _graham_both_paths(fund: FundamentalDataDTO, price: float = 50.0):
    mod = GrahamValueSignal()
    row_out = mod.compute(_row(price), _ctx(fund))
    vec = mod.compute_vectorized(
        pd.DataFrame({"current_price": [price], "graham_number": [fund.graham_number]}),
        _ctx(fund),
    )
    return row_out, vec.iloc[0]


class TestGrahamValueSignal:
    def test_missing_graham_no_longer_minus_5(self):
        fund = FundamentalDataDTO.from_raw_dict("MS", {"sector": "Financial Services"})
        row_out, vec = _graham_both_paths(fund)
        assert row_out.score == 0.0 != OLD_GRAHAM_MISSING_SCORE
        assert vec["score"] == 0.0
        assert "unavailable" in row_out.explanation
        assert row_out.explanation == vec["explanation"]

    def test_measured_negative_eps_still_minus_5(self):
        row_out, vec = _graham_both_paths(_fund(eps_trailing=-3.0))
        assert row_out.score == pytest.approx(-5.0 / 15.0)
        assert vec["score"] == pytest.approx(-5.0 / 15.0)
        assert "No Intrinsic Graham Value possible" in row_out.explanation

    @pytest.mark.parametrize("price,expected", [(10.0, 15.0 / 15.0), (100.0, -10.0 / 15.0)])
    def test_measured_positive_unchanged(self, price, expected):
        row_out, vec = _graham_both_paths(_fund(eps_trailing=5.0, book_value=20.0), price)
        assert row_out.score == pytest.approx(expected)
        assert vec["score"] == pytest.approx(expected)

    def test_vectorized_absent_column_is_unavailable_not_minus_5(self):
        out = GrahamValueSignal().compute_vectorized(
            pd.DataFrame({"current_price": [10.0, 20.0]}), _ctx(_fund()))
        assert (out["score"] == 0.0).all()
        assert out["explanation"].str.contains("unavailable").all()

    def test_vectorized_none_and_nan_cells_are_unavailable(self):
        df = pd.DataFrame({"current_price": [10.0, 10.0, 10.0],
                           "graham_number": pd.Series([None, np.nan, 0.0], dtype=object)})
        out = GrahamValueSignal().compute_vectorized(df, _ctx(_fund()))
        assert out["score"].tolist() == [0.0, 0.0, pytest.approx(-5.0 / 15.0)]

    def test_no_fundamentals_object_is_unavailable(self):
        ctx = _ctx(_fund())
        ctx.fundamentals = None
        out = GrahamValueSignal().compute(_row(), ctx)
        assert out.score == 0.0 and "unavailable" in out.explanation


# ---------------------------------------------------------------------------
# dividend_quality -- both paths
# ---------------------------------------------------------------------------

def _dividend_both_paths(fund: FundamentalDataDTO):
    mod = DividendQualitySignal()
    row_out = mod.compute(_row(), _ctx(fund))
    vec = mod.compute_vectorized(
        pd.DataFrame({
            "dividend_yield": [fund.dividend_yield],
            "is_dividend_sustainable": pd.Series([fund.is_dividend_sustainable], dtype=object),
        }),
        _ctx(fund),
    )
    return row_out, vec.iloc[0]


class TestDividendQualitySignal:
    def test_kro_negative_payout_no_longer_plus_10(self):
        fund = _fund(dividend_yield=0.06, payout_ratio=-0.45, sector="Basic Materials")
        row_out, vec = _dividend_both_paths(fund)
        assert row_out.score == pytest.approx(-25.0 / 25.0)
        assert row_out.score != OLD_DIVIDEND_NEGATIVE_PAYOUT_SCORE
        assert vec["score"] == pytest.approx(-25.0 / 25.0)
        assert "Yield Trap Warning" in row_out.explanation
        assert row_out.explanation == vec["explanation"]

    def test_missing_payout_is_excluded_not_plus_10(self):
        fund = FundamentalDataDTO.from_raw_dict("PACH", {"dividendYield": 0.03})
        row_out, vec = _dividend_both_paths(fund)
        assert row_out.score == 0.0 != OLD_DIVIDEND_ABSENT_PAYOUT_KEY_SCORE
        assert vec["score"] == 0.0
        assert "sustainability unknown" in row_out.explanation
        assert row_out.explanation == vec["explanation"]

    def test_missing_yield_is_excluded_with_disclosure(self):
        fund = _fund(dividend_yield=None, payout_ratio=0.3)
        row_out, vec = _dividend_both_paths(fund)
        assert row_out.score == 0.0 and vec["score"] == 0.0
        assert "yield not reported" in row_out.explanation
        assert row_out.explanation == vec["explanation"]

    def test_measured_zero_yield_still_scored_as_non_payer(self):
        row_out, vec = _dividend_both_paths(_fund(dividend_yield=0.0, payout_ratio=0.0))
        assert row_out.score == 0.0 and vec["score"] == 0.0
        assert row_out.explanation == "" and vec["explanation"] == ""

    def test_sustainable_payer_unchanged(self):
        row_out, vec = _dividend_both_paths(_fund(dividend_yield=0.03, payout_ratio=0.4))
        assert row_out.score == pytest.approx(10.0 / 25.0)
        assert vec["score"] == pytest.approx(10.0 / 25.0)

    def test_high_payout_trap_unchanged(self):
        row_out, vec = _dividend_both_paths(_fund(dividend_yield=0.08, payout_ratio=1.2))
        assert row_out.score == pytest.approx(-1.0)
        assert vec["score"] == pytest.approx(-1.0)

    def test_vectorized_absent_columns_exclude_instead_of_trap(self):
        out = DividendQualitySignal().compute_vectorized(
            pd.DataFrame({"x": [1, 2]}), _ctx(_fund()))
        assert (out["score"] == 0.0).all()

    def test_vectorized_bool_and_int_sustainability_columns(self):
        # Bool dtype (old producer) and 0/1 ints (the int() eval_results form).
        for col in ([True, False], [1, 0]):
            out = DividendQualitySignal().compute_vectorized(
                pd.DataFrame({"dividend_yield": [0.05, 0.05], "is_dividend_sustainable": col}),
                _ctx(_fund()))
            assert out["score"].tolist() == [pytest.approx(0.4), pytest.approx(-1.0)]


# ---------------------------------------------------------------------------
# macro_regime -- unknown sector
# ---------------------------------------------------------------------------

def _recession_macro() -> MacroEconomicDTO:
    # Inverted curve + wide HY OAS -> RECESSION (same inputs as
    # tests/test_signal_module_contracts.py::TestMacroRegime).
    macro = MacroEconomicDTO(
        yield_curve_10y_2y=-0.5, high_yield_oas=7.0, inflation_rate=0.02, vix_value=15.0,
    )
    assert macro.market_regime == "RECESSION" and not macro.killSwitch
    return macro


class TestMacroRegimeUnknownSector:
    @pytest.fixture
    def recession_ctx(self):
        return _ctx(_fund(), _recession_macro())

    @pytest.mark.parametrize("sector", ["Unknown", "N/A", "", None, float("nan")])
    def test_unknown_sector_no_adjustment_and_disclosed(self, recession_ctx, sector):
        out = MacroRegimeSignal().compute(pd.Series({"sector": sector}), recession_ctx)
        assert out.score == pytest.approx(-15.0 / 45.0)  # regime penalty only, as before
        assert "Sector unknown" in out.explanation

    def test_known_financial_still_penalized(self, recession_ctx):
        out = MacroRegimeSignal().compute(pd.Series({"sector": "Financial Services"}), recession_ctx)
        assert out.score == pytest.approx(-30.0 / 45.0)
        assert "Sector unknown" not in out.explanation

    def test_unknown_sector_outside_recession_says_nothing(self):
        out = MacroRegimeSignal().compute(pd.Series({"sector": "Unknown"}), _ctx(_fund()))
        assert "Sector unknown" not in out.explanation


# ---------------------------------------------------------------------------
# Serialization: NaN DTO fields -> JSON null
# ---------------------------------------------------------------------------

def test_unreported_dto_fields_serialize_as_json_null():
    from main_orchestrator import _json_safe

    dto = FundamentalDataDTO.unavailable("AMD")
    payload = {
        "eps_trailing": dto.eps_trailing,
        "book_value": dto.book_value,
        "graham_number": dto.graham_number,
        "dividend_yield": dto.dividend_yield,
        "is_dividend_sustainable": dto.is_dividend_sustainable,
    }
    text = json.dumps(_json_safe(payload), allow_nan=False)
    assert json.loads(text) == {k: None for k in payload}
