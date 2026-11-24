"""Display-only fundamentals columns report "not measured" honestly (2026-11-18).

* Dividend Payback Horizon (DPH) takes the annual dividend in DOLLARS; it was
  handed the dividend YIELD (a fraction), so a 3% payer on a $100 share
  "earned" 3 cents a year and every payer showed the 40-year cap.
* The dividend growth rate fell back to a fabricated 2% without history; it
  is NaN now, and the Gordon fair value / DPH it feeds are NaN too.
* Missing market cap / price / beta were stored as $0 / $0 / 1.0.
* The short-interest proxy for institutional velocity treated missing fields
  as 0 shares and a missing share count as ONE share.
* P/E "not reported" was written as 0.0.

None of these columns is read by a signal, the aggregator, sizing or
execution (multifactor's microcap filter fills a NaN market cap with 0.0,
exactly as the old value), so scores and decisions are unchanged.
"""
from __future__ import annotations

import math
from datetime import datetime

import pandas as pd
import pytest

from dto_models import FundamentalDataDTO
from processing_engine import ProcessingEngine

from tests._offline_network_guard import block_external_network  # noqa: F401  (fixture)

# Hermetic: this module reaches SEC EDGAR / Yahoo only by accident (see
# tests/_offline_network_guard.py); fail those calls like a blocked network does.
pytestmark = pytest.mark.usefixtures("block_external_network")


@pytest.fixture(autouse=True)
def _no_store(disable_historical_store):
    yield


def _dto(**kw):
    base = dict(ticker="KO", pe_ratio=24.0, pb_ratio=10.0, dividend_yield=0.03,
                book_value=6.0, eps_trailing=2.4, dividend_growth_rate=0.04,
                payout_ratio=0.7, sector="Consumer Defensive", company_name="Coca-Cola",
                market_cap=2.6e11, price=100.0, beta=0.6)
    base.update(kw)
    return FundamentalDataDTO(**base)


def _row(dto, info=None):
    if info is not None:
        dto.raw_info = info
    return ProcessingEngine().calculate_fundamental_metrics({dto.ticker: dto})[dto.ticker]


class TestDividendPaybackHorizon:
    def test_yield_is_converted_to_dollars(self):
        # 3% of $100 = $3/yr growing 4%: cumulative payout passes $100 in year 21.
        row = _row(_dto())
        expected = ProcessingEngine().research_engine.calculate_dividend_payback_horizon(100.0, 3.0, 0.04)
        assert row["DPH"] == expected
        assert row["DPH"] < 40.0  # the old fraction-as-dollars bug always hit the 40-year cap

    def test_missing_growth_is_nan_not_assumed(self):
        assert math.isnan(_row(_dto(dividend_growth_rate=None))["DPH"])

    def test_missing_yield_is_nan(self):
        assert math.isnan(_row(_dto(dividend_yield=None))["DPH"])


class TestDividendGrowthRate:
    def test_no_history_is_nan_not_two_percent(self):
        assert math.isnan(FundamentalDataDTO._calculate_dividend_growth_rate({}, None))
        empty = pd.Series(dtype="float64")
        assert math.isnan(FundamentalDataDTO._calculate_dividend_growth_rate({}, empty))

    def test_real_history_still_measured(self):
        idx = pd.to_datetime(["2019-06-01", "2020-06-01", "2021-06-01", "2022-06-01", "2023-06-01"])
        divs = pd.Series([1.0, 1.05, 1.10, 1.16, 1.22], index=idx)
        # Pinned as_of: measured from today this annual history (last paid
        # 2023-06) is stale and correctly NaN (tests/test_dividend_growth_rate_cagr.py).
        g = FundamentalDataDTO._calculate_dividend_growth_rate(
            {}, divs, as_of=datetime(2024, 1, 15))
        assert g == pytest.approx((1.22 / 1.0) ** (1 / 4) - 1, rel=1e-9)

    def test_gordon_is_nan_when_growth_unmeasured(self):
        assert math.isnan(_row(_dto(dividend_growth_rate=None))["Gordon Fair Value"])
        assert _row(_dto())["Gordon Fair Value"] > 0


class TestNotReportedIdentityFields:
    def test_from_raw_dict_missing_fields_are_nan(self):
        dto = FundamentalDataDTO.from_raw_dict("XYZ", {"shortName": "XYZ"})
        for field in ("market_cap", "price", "beta", "dividend_growth_rate",
                      "held_percent_institutions", "institutional_change", "debt_to_equity"):
            assert math.isnan(getattr(dto, field)), field

    def test_from_raw_dict_reported_fields_kept(self):
        dto = FundamentalDataDTO.from_raw_dict(
            "XYZ", {"marketCap": 5e9, "currentPrice": 42.0, "beta": 1.3, "debtToEquity": 80.0})
        assert (dto.market_cap, dto.price, dto.beta, dto.debt_to_equity) == (5e9, 42.0, 1.3, 80.0)

    def test_explicit_zero_is_kept_as_measured(self):
        dto = _dto(market_cap=0.0, beta=0.0)
        assert dto.market_cap == 0.0 and dto.beta == 0.0

    def test_missing_beta_earns_no_low_beta_points(self):
        assert _row(_dto(beta=None))["Quality Score"] == _row(_dto(beta=1.5))["Quality Score"]
        assert math.isnan(_row(_dto(beta=None))["Beta"])

    def test_missing_market_cap_is_nan_and_log_cap_nan(self):
        row = _row(_dto(market_cap=None))
        assert math.isnan(row["Market Cap"]) and math.isnan(row["log_market_cap"])

    def test_missing_pe_is_nan(self):
        assert math.isnan(_row(_dto(pe_ratio=None))["P/E"])


class TestInstitutionalVelocityProxy:
    INFO = {"heldPercentInstitutions": 0.6}

    def test_missing_share_count_is_nan_not_one_share(self):
        info = {**self.INFO, "sharesShortPriorMonth": 2_000_000, "sharesShort": 1_000_000}
        assert math.isnan(_row(_dto(), info)["Institutional Velocity"])

    def test_missing_short_interest_is_nan(self):
        info = {**self.INFO, "sharesOutstanding": 1e9}
        assert math.isnan(_row(_dto(), info)["Institutional Velocity"])

    def test_measured_proxy_is_computed(self):
        info = {**self.INFO, "sharesShortPriorMonth": 2e7, "sharesShort": 1e7, "sharesOutstanding": 1e9}
        v = _row(_dto(), info)["Institutional Velocity"]
        assert v == pytest.approx(round(0.01 * 1.6, 4))
