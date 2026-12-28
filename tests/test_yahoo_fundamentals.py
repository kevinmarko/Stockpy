"""
tests/test_yahoo_fundamentals.py
================================
Fully-offline unit tests for ``data/yahoo_fundamentals.py`` — the pure,
I/O-free fundamental-metrics computation engine.

The math here is financial and every expected value is HAND-COMPUTED in the
test body (a wrong scale factor silently corrupts position sizing and the
multifactor signal, so we pin the exact numbers, not just "is finite").

No network, no ``yfinance``.  We build synthetic yfinance-shaped statement
frames directly: **rows = line-item labels (index)**, **columns = period dates
in DESCENDING order (newest first)**.

Classes
-------
* ``TestScaleRules``      — the two scale-critical rules + fraction ratios.
* ``TestValuationMath``   — bookValue/priceToBook/EPS/PE/marketCap/currentRatio.
* ``TestPayoutSign``      — the mandatory ``abs()`` on negative Cash Dividends Paid.
* ``TestBeta``            — Cov/Var beta with a known slope + <60-obs NaN guard.
* ``TestNaNDiscipline``   — CONSTRAINT #4: NaN-not-zero, independent degradation.
* ``TestAliasResolver``   — ``_row_latest`` / ``_ttm`` / alias-table fallback.
* ``TestContract``        — emitted keys ⊆ FUNDAMENTAL_KEYS; no leaked keys.
"""

import math

import numpy as np
import pandas as pd
import pytest

from data.yahoo_fundamentals import (
    EQUITY,
    FUNDAMENTAL_KEYS,
    _row_latest,
    _ttm,
    compute_fundamentals,
)


# --------------------------------------------------------------------------- #
# Synthetic-frame helpers.
# --------------------------------------------------------------------------- #
# yfinance convention: index = line-item labels, columns = period dates newest
# first (descending).
_A_DATES = pd.to_datetime(["2025-12-31", "2024-12-31"])          # annual
_Q_DATES = pd.to_datetime(
    ["2025-12-31", "2025-09-30", "2025-06-30", "2025-03-31"]     # quarterly
)


def stmt(rows: dict, dates=_Q_DATES) -> pd.DataFrame:
    """Build a statement frame.

    ``rows`` maps a line-item label -> list of values aligned to ``dates``
    (newest column first).  Returns a DataFrame indexed by the labels with the
    dates as columns.
    """
    cols = {}
    labels = list(rows.keys())
    for i, d in enumerate(dates):
        cols[d] = [rows[label][i] for label in labels]
    return pd.DataFrame(cols, index=labels)


def base_kwargs(**overrides):
    """Reasonable defaults for a fully-populated compute_fundamentals() call.

    Individual tests override just the pieces they exercise.  Numbers are chosen
    so the canonical hand-computed outputs hold:
      equity=1000, shares=100 -> bookValue=10; price=150 -> priceToBook=15
      total_debt=1500 -> debtToEquity=150.0
      net income TTM=200 -> returnOnEquity=0.20
      diluted EPS 0.5*4 -> trailingEps=2.0 -> trailingPE=75.0
    """
    balance_sheet = stmt(
        {
            "Stockholders Equity": [1000.0, 900.0],
            "Total Debt": [1500.0, 1400.0],
            "Current Assets": [800.0, 700.0],
            "Current Liabilities": [400.0, 350.0],
        },
        dates=_A_DATES,
    )
    income_stmt_quarterly = stmt(
        {
            "Net Income": [50.0, 50.0, 50.0, 50.0],
            "Total Revenue": [250.0, 250.0, 250.0, 250.0],
            "Operating Income": [30.0, 30.0, 30.0, 30.0],
            "Gross Profit": [100.0, 100.0, 100.0, 100.0],
            "Diluted EPS": [0.5, 0.5, 0.5, 0.5],
        }
    )
    income_stmt = stmt(
        {
            "Net Income": [200.0, 180.0],
            "Total Revenue": [1000.0, 800.0],
        },
        dates=_A_DATES,
    )
    cashflow_quarterly = stmt(
        {"Cash Dividends Paid": [-20.0, -20.0, -20.0, -20.0]}
    )
    cashflow = stmt(
        {"Cash Dividends Paid": [-80.0, -70.0]}, dates=_A_DATES
    )
    dividends = pd.Series(
        [1.0, 1.0, 1.0, 1.0],
        index=pd.to_datetime(
            ["2025-01-15", "2025-04-15", "2025-07-15", "2025-10-15"]
        ),
    )
    kwargs = dict(
        ticker="TEST",
        price=150.0,
        shares_current=100.0,
        shares_diluted=100.0,
        income_stmt=income_stmt,
        income_stmt_quarterly=income_stmt_quarterly,
        balance_sheet=balance_sheet,
        cashflow=cashflow,
        cashflow_quarterly=cashflow_quarterly,
        dividends=dividends,
        inst_holders=None,
        stock_returns=None,
        market_returns=None,
        sector="Technology",
        company_name="Test Co",
        # Pin the trailing-dividend window's anchor so the 2025 fixture
        # dividends stay inside it regardless of the wall clock.
        now=pd.Timestamp("2025-11-01"),
        # A US filer: EPS and book value are only served when these agree.
        price_currency="USD",
        financial_currency="USD",
    )
    kwargs.update(overrides)
    return kwargs


# --------------------------------------------------------------------------- #
# 1. Scale-critical rules (HIGHEST PRIORITY).
# --------------------------------------------------------------------------- #
class TestScaleRules:
    def test_dividend_yield_is_a_fraction(self):
        """4.00/yr dividends at price 150 -> 0.0267 FRACTION (not 2.67, not 2.67e-4)."""
        res = compute_fundamentals(**base_kwargs())
        assert res["dividendYield"] == pytest.approx(4.0 / 150.0, abs=1e-4)
        assert res["dividendYield"] == pytest.approx(0.026667, abs=1e-4)
        # Guard against the two wrong scalings explicitly.
        assert not res["dividendYield"] == pytest.approx(2.6667, abs=1e-2)
        assert res["dividendYield"] < 1.0

    def test_debt_to_equity_times_100(self):
        """Total Debt 1500 / Equity 1000 -> 150.0 (x100), NOT 1.5."""
        res = compute_fundamentals(**base_kwargs())
        assert res["debtToEquity"] == pytest.approx(150.0, abs=1e-6)
        assert res["debtToEquity"] != pytest.approx(1.5, abs=1e-6)

    @pytest.mark.parametrize(
        "key, expected, also_below_one",
        [
            # TTM Net Income 200 / Equity 1000 -> 0.20 (not 20).
            pytest.param("returnOnEquity", 0.20, False, id="return_on_equity_is_a_fraction"),
            # Operating Income TTM 120 / Revenue TTM 1000 -> 0.12.
            pytest.param("operatingMargins", 0.12, True, id="operating_margin_is_a_fraction"),
            # Gross Profit TTM 400 / Revenue TTM 1000 -> 0.40.
            pytest.param("grossMargins", 0.40, True, id="gross_margin_is_a_fraction"),
        ],
    )
    def test_ratio_is_a_fraction(self, key, expected, also_below_one):
        """Ratios come out as FRACTIONS (0.20, not 20). Merged from
        test_return_on_equity_is_a_fraction, test_operating_margin_is_a_fraction
        and test_gross_margin_is_a_fraction; the margin cases keep their extra
        ``< 1.0`` scale guard."""
        res = compute_fundamentals(**base_kwargs())
        assert res[key] == pytest.approx(expected, abs=1e-9)
        if also_below_one:
            assert res[key] < 1.0


# --------------------------------------------------------------------------- #
# 2. Core valuation math (hand-computed).
# --------------------------------------------------------------------------- #
class TestValuationMath:
    @pytest.mark.parametrize(
        "key, expected, abs_tol",
        [
            # equity 1000 / shares 100 -> 10.0.
            pytest.param("bookValue", 10.0, 1e-9, id="book_value"),
            # price 150 / bookValue 10 -> 15.0.
            pytest.param("priceToBook", 15.0, 1e-9, id="price_to_book"),
            # Diluted EPS 0.5 x 4 -> 2.0.
            pytest.param("trailingEps", 2.0, 1e-9, id="trailing_eps_from_four_quarters"),
            # price 150 / eps 2.0 -> 75.0.
            pytest.param("trailingPE", 75.0, 1e-9, id="trailing_pe"),
            # price 150 x shares 100 -> 15000.
            pytest.param("marketCap", 15000.0, 1e-6, id="market_cap"),
            # Current Assets 800 / Current Liabilities 400 -> 2.0.
            pytest.param("currentRatio", 2.0, 1e-9, id="current_ratio"),
        ],
    )
    def test_hand_computed_value(self, key, expected, abs_tol):
        """Each expected value is hand-computed (see the comment on its case).
        Merged from test_book_value, test_price_to_book,
        test_trailing_eps_from_four_quarters, test_trailing_pe, test_market_cap
        and test_current_ratio."""
        res = compute_fundamentals(**base_kwargs())
        assert res[key] == pytest.approx(expected, abs=abs_tol)

    def test_trailing_pe_nan_when_eps_negative(self):
        """Negative EPS quarters -> trailingPE is NaN (mirrors Yahoo)."""
        neg_q = stmt(
            {
                "Net Income": [-50.0, -50.0, -50.0, -50.0],
                "Total Revenue": [250.0, 250.0, 250.0, 250.0],
                "Diluted EPS": [-0.5, -0.5, -0.5, -0.5],
            }
        )
        res = compute_fundamentals(**base_kwargs(income_stmt_quarterly=neg_q))
        assert math.isnan(res["trailingPE"])
        # trailingEps itself is a real (negative) number, not NaN.
        assert res["trailingEps"] == pytest.approx(-2.0, abs=1e-9)


# --------------------------------------------------------------------------- #
# 3. payoutRatio sign trap — the mandatory abs().
# --------------------------------------------------------------------------- #
class TestPayoutSign:
    def test_payout_ratio_is_positive_from_negative_cash_outflow(self):
        """Cash Dividends Paid is a NEGATIVE outflow (-80); NI TTM 200 -> +0.40."""
        res = compute_fundamentals(**base_kwargs())
        assert res["payoutRatio"] == pytest.approx(0.40, abs=1e-9)
        assert res["payoutRatio"] > 0.0

    def test_payout_ratio_positive_even_with_annual_fallback(self):
        """Empty quarterly cashflow -> annual -80 fallback still yields +0.40."""
        res = compute_fundamentals(
            **base_kwargs(cashflow_quarterly=pd.DataFrame())
        )
        assert res["payoutRatio"] == pytest.approx(0.40, abs=1e-9)
        assert res["payoutRatio"] > 0.0


# --------------------------------------------------------------------------- #
# 4. beta = Cov(stock, mkt) / Var(mkt).
# --------------------------------------------------------------------------- #
class TestBeta:
    def _returns(self, n=80, slope=1.5, seed=7, noise=0.0):
        rng = np.random.default_rng(seed)
        idx = pd.date_range("2024-01-01", periods=n, freq="B")
        m = pd.Series(rng.normal(0.0, 0.01, size=n), index=idx)
        s = slope * m
        if noise:
            s = s + pd.Series(rng.normal(0.0, noise, size=n), index=idx)
        return s, m

    def test_beta_recovers_known_slope(self):
        """stock = 1.5 * market (>=60 obs) -> beta == 1.5."""
        s, m = self._returns(n=80, slope=1.5)
        res = compute_fundamentals(
            **base_kwargs(stock_returns=s, market_returns=m)
        )
        assert res["beta"] == pytest.approx(1.5, abs=1e-6)

    def test_beta_recovers_slope_with_small_noise(self):
        """A small idiosyncratic noise term keeps beta near the 1.5 slope."""
        s, m = self._returns(n=120, slope=1.5, noise=1e-5)
        res = compute_fundamentals(
            **base_kwargs(stock_returns=s, market_returns=m)
        )
        assert res["beta"] == pytest.approx(1.5, abs=0.05)

    def test_beta_nan_when_fewer_than_60_overlaps(self):
        """<60 overlapping observations -> beta is NaN (never fabricated)."""
        s, m = self._returns(n=59, slope=1.5)
        res = compute_fundamentals(
            **base_kwargs(stock_returns=s, market_returns=m)
        )
        assert math.isnan(res["beta"])

    def test_beta_nan_when_returns_missing(self):
        res = compute_fundamentals(
            **base_kwargs(stock_returns=None, market_returns=None)
        )
        assert math.isnan(res["beta"])


# --------------------------------------------------------------------------- #
# 5. NaN discipline (CONSTRAINT #4).
# --------------------------------------------------------------------------- #
class TestNaNDiscipline:
    _STATEMENT_METRICS = [
        "trailingEps",
        "trailingPE",
        "bookValue",
        "priceToBook",
        "dividendYield",
        "payoutRatio",
        "beta",
        "returnOnEquity",
        "debtToEquity",
        "grossMargins",
        "operatingMargins",
        "currentRatio",
        "heldPercentInstitutions",
    ]

    def test_empty_frames_etf_style_does_not_raise_and_nans_out(self):
        """All-empty statements (an ETF): no raise, price/marketCap set, rest NaN."""
        empty = pd.DataFrame()
        res = compute_fundamentals(
            ticker="SPY",
            price=150.0,
            shares_current=100.0,
            shares_diluted=100.0,
            income_stmt=empty,
            income_stmt_quarterly=empty,
            balance_sheet=empty,
            cashflow=empty,
            cashflow_quarterly=empty,
            dividends=None,
            inst_holders=None,
            stock_returns=None,
            market_returns=None,
        )
        assert isinstance(res, dict)
        # The two market-data-only fields still compute.
        assert res["currentPrice"] == pytest.approx(150.0, abs=1e-9)
        assert res["marketCap"] == pytest.approx(15000.0, abs=1e-6)
        # Every statement-derived metric is NaN — NEVER 0.0.
        for key in self._STATEMENT_METRICS:
            assert math.isnan(res[key]), f"{key} should be NaN for an empty-statement ETF"
            assert res[key] != 0.0

    def test_metrics_degrade_independently(self):
        """Missing equity row NaNs the equity-derived metrics but leaves margins."""
        # Balance sheet has debt / current items but NO equity row.
        bs_no_equity = stmt(
            {
                "Total Debt": [1500.0, 1400.0],
                "Current Assets": [800.0, 700.0],
                "Current Liabilities": [400.0, 350.0],
            },
            dates=_A_DATES,
        )
        res = compute_fundamentals(**base_kwargs(balance_sheet=bs_no_equity))
        # Equity-derived metrics NaN out.
        for key in ("bookValue", "priceToBook", "returnOnEquity", "debtToEquity"):
            assert math.isnan(res[key]), f"{key} should be NaN without an equity row"
        # Revenue/margin metrics still compute from the income statement.
        assert res["grossMargins"] == pytest.approx(0.40, abs=1e-9)
        assert res["operatingMargins"] == pytest.approx(0.12, abs=1e-9)
        assert res["currentRatio"] == pytest.approx(2.0, abs=1e-9)

    def test_dividend_yield_nan_when_no_dividends(self):
        res = compute_fundamentals(**base_kwargs(dividends=None))
        assert math.isnan(res["dividendYield"])
        assert res["dividendYield"] != 0.0

    def test_dividend_yield_nan_when_dividend_series_is_empty(self):
        res = compute_fundamentals(**base_kwargs(dividends=pd.Series(dtype=float)))
        assert math.isnan(res["dividendYield"])


# --------------------------------------------------------------------------- #
# 5b. Trailing dividend window is anchored at NOW, not at the last payment.
# --------------------------------------------------------------------------- #
class TestDividendWindowAnchoredAtNow:
    # Quarterly 0.50 paid through March 2024, then suspended: 2.00 in the
    # year ending at the LAST payment. The bug anchored the 365-day window
    # there, so at a $20 price in Nov 2026 it reported 2.00 / 20 = 10%.
    _SUSPENDED = pd.Series(
        [0.5, 0.5, 0.5, 0.5],
        index=pd.to_datetime(["2023-06-15", "2023-09-15", "2023-12-15", "2024-03-15"]),
    )

    def test_suspended_dividend_is_measured_zero_not_stale_ten_percent(self):
        res = compute_fundamentals(**base_kwargs(
            price=20.0, dividends=self._SUSPENDED, now=pd.Timestamp("2026-11-18"),
        ))
        assert res["dividendYield"] == 0.0
        assert not math.isnan(res["dividendYield"])

    def test_same_history_inside_window_still_yields(self):
        # Anchored at 2024-04-01 all four payments are inside the window:
        # 2.00 / 20 = 0.10 (a fraction).
        res = compute_fundamentals(**base_kwargs(
            price=20.0, dividends=self._SUSPENDED, now=pd.Timestamp("2024-04-01"),
        ))
        assert res["dividendYield"] == pytest.approx(0.10)

    def test_partial_window_counts_only_recent_payments(self):
        # Anchored at 2024-10-01 the window is (2023-10-02, 2024-10-01]:
        # Dec-2023 + Mar-2024 = 1.00 -> 1.00 / 20 = 0.05.
        res = compute_fundamentals(**base_kwargs(
            price=20.0, dividends=self._SUSPENDED, now=pd.Timestamp("2024-10-01"),
        ))
        assert res["dividendYield"] == pytest.approx(0.05)

    def test_future_dated_rows_are_excluded(self):
        # A row dated after `now` must not count (window is (now-365d, now]).
        div = pd.Series([1.0, 9.0], index=pd.to_datetime(["2025-06-01", "2026-01-01"]))
        res = compute_fundamentals(**base_kwargs(
            price=100.0, dividends=div, now=pd.Timestamp("2025-11-01"),
        ))
        assert res["dividendYield"] == pytest.approx(0.01)

    def test_tz_aware_index_like_yfinance(self):
        # yfinance dividend indexes are tz-aware (America/New_York).
        div = self._SUSPENDED.copy()
        div.index = div.index.tz_localize("America/New_York")
        res = compute_fundamentals(**base_kwargs(
            price=20.0, dividends=div, now=pd.Timestamp("2026-11-18", tz="UTC"),
        ))
        assert res["dividendYield"] == 0.0
        res = compute_fundamentals(**base_kwargs(
            price=20.0, dividends=div, now=pd.Timestamp("2024-04-01"),
        ))
        assert res["dividendYield"] == pytest.approx(0.10)

    def test_default_now_is_wall_clock(self):
        # No `now` passed: a series whose last payment is >1y ago reads 0.0.
        kwargs = base_kwargs(price=20.0, dividends=self._SUSPENDED)
        kwargs.pop("now")
        assert compute_fundamentals(**kwargs)["dividendYield"] == 0.0


# --------------------------------------------------------------------------- #
# 6. Alias resolver unit tests (_row_latest, _ttm, alias fallback).
# --------------------------------------------------------------------------- #
class TestAliasResolver:
    def test_row_latest_case_and_whitespace_insensitive(self):
        df = stmt(
            {"stockholders   EQUITY": [1000.0, 900.0]}, dates=_A_DATES
        )
        assert _row_latest(df, ["Stockholders Equity"]) == pytest.approx(1000.0)

    def test_row_latest_returns_newest_non_nan(self):
        # Newest column is NaN; should return the older, real value.
        df = stmt(
            {"Stockholders Equity": [float("nan"), 500.0]}, dates=_A_DATES
        )
        assert _row_latest(df, ["Stockholders Equity"]) == pytest.approx(500.0)

    def test_row_latest_missing_label_is_nan(self):
        df = stmt({"Total Revenue": [1000.0, 900.0]}, dates=_A_DATES)
        assert math.isnan(_row_latest(df, ["Stockholders Equity"]))

    def test_row_latest_all_nan_row_is_nan(self):
        df = stmt(
            {"Stockholders Equity": [float("nan"), float("nan")]}, dates=_A_DATES
        )
        assert math.isnan(_row_latest(df, ["Stockholders Equity"]))

    def test_row_latest_none_df_is_nan(self):
        assert math.isnan(_row_latest(None, ["Stockholders Equity"]))

    def test_ttm_sums_trailing_four_quarters(self):
        q = stmt({"Net Income": [50.0, 50.0, 50.0, 50.0]})
        assert _ttm(q, ["Net Income"], None) == pytest.approx(200.0, abs=1e-9)

    def test_ttm_falls_back_to_latest_annual_when_quarterly_empty(self):
        annual = stmt({"Net Income": [180.0, 160.0]}, dates=_A_DATES)
        assert _ttm(pd.DataFrame(), ["Net Income"], annual) == pytest.approx(180.0)

    def test_ttm_falls_back_to_annual_when_insufficient_quarters(self):
        # Only 3 real quarters -> < 4 -> annual fallback.
        q = stmt(
            {"Net Income": [50.0, 50.0, 50.0]},
            dates=pd.to_datetime(["2025-12-31", "2025-09-30", "2025-06-30"]),
        )
        annual = stmt({"Net Income": [180.0, 160.0]}, dates=_A_DATES)
        assert _ttm(q, ["Net Income"], annual) == pytest.approx(180.0)

    def test_alias_fallback_uses_second_alias(self):
        """Equity present under the 2nd EQUITY alias still resolves."""
        second_alias = EQUITY[1]  # "Total Equity Gross Minority Interest"
        assert second_alias != EQUITY[0]
        df = stmt({second_alias: [1234.0, 1000.0]}, dates=_A_DATES)
        assert _row_latest(df, EQUITY) == pytest.approx(1234.0)

    def test_alias_fallback_end_to_end_book_value(self):
        """bookValue computes when equity lives under a non-primary alias."""
        bs = stmt(
            {EQUITY[1]: [1000.0, 900.0]}, dates=_A_DATES
        )
        res = compute_fundamentals(**base_kwargs(balance_sheet=bs))
        assert res["bookValue"] == pytest.approx(10.0, abs=1e-9)


# --------------------------------------------------------------------------- #
# 7. Output contract.
# --------------------------------------------------------------------------- #
class TestContract:
    def test_keys_are_subset_of_fundamental_keys(self):
        res = compute_fundamentals(**base_kwargs())
        assert set(res).issubset(set(FUNDAMENTAL_KEYS))

    def test_leaked_short_interest_key_not_emitted(self):
        res = compute_fundamentals(**base_kwargs())
        assert "netPercentInstitutionsSharesOut" not in res

    def test_straight_through_fields_present(self):
        res = compute_fundamentals(**base_kwargs(sector="Energy", company_name="Acme"))
        assert res["sector"] == "Energy"
        assert res["shortName"] == "Acme"
        assert res["currentPrice"] == pytest.approx(150.0, abs=1e-9)


# --------------------------------------------------------------------------- #
# 8. currentRatio -> FundamentalDataDTO.current_ratio wiring.
# --------------------------------------------------------------------------- #
class TestCurrentRatioDTOWiring:
    def test_current_ratio_carried_into_dto(self):
        from dto_models import FundamentalDataDTO

        dto = FundamentalDataDTO.from_raw_dict("XYZ", {"currentRatio": 1.8})
        assert dto.current_ratio == pytest.approx(1.8, abs=1e-9)

    def test_missing_current_ratio_is_nan_not_zero(self):
        from dto_models import FundamentalDataDTO

        dto = FundamentalDataDTO.from_raw_dict("XYZ", {})
        assert math.isnan(dto.current_ratio)

    def test_directly_constructed_dto_has_current_ratio(self):
        """A DTO built via __init__ (not from_raw_dict) must still expose the attr."""
        from dto_models import FundamentalDataDTO

        dto = FundamentalDataDTO(
            ticker="XYZ",
            company_name="X",
            sector="Tech",
            pe_ratio=10.0,
            pb_ratio=1.0,
            book_value=5.0,
            eps_trailing=1.0,
            dividend_yield=0.0,
            dividend_growth_rate=0.02,
            payout_ratio=0.0,
            market_cap=1.0,
            price=10.0,
            beta=1.0,
        )
        assert math.isnan(dto.current_ratio)


# --------------------------------------------------------------------------- #
# Data-layer sweep 2026-11 (docs/known_issues/data_sweep_quotes_and_fmp_feeds_2026_11.md)
# --------------------------------------------------------------------------- #
def _balance_sheet(rows: dict) -> pd.DataFrame:
    base = {
        "Stockholders Equity": [1000.0, 900.0],
        "Current Assets": [800.0, 700.0],
        "Current Liabilities": [400.0, 350.0],
    }
    base.update(rows)
    return stmt(base, dates=_A_DATES)


class TestDebtToEquityNeverFromTotalLiabilities:
    """P15b: total liabilities is not debt (it includes payables, deferred
    revenue, ...). With no debt row, debtToEquity is NaN, not liabilities/equity."""

    def test_only_total_liabilities_gives_nan(self):
        bs = _balance_sheet({"Total Liabilities Net Minority Interest": [2500.0, 2400.0]})
        res = compute_fundamentals(**base_kwargs(balance_sheet=bs))
        assert math.isnan(res["debtToEquity"])

    def test_long_term_plus_current_debt_still_used(self):
        bs = _balance_sheet({
            "Long Term Debt": [1200.0, 1100.0],
            "Current Debt": [300.0, 250.0],
            "Total Liabilities Net Minority Interest": [2500.0, 2400.0],
        })
        res = compute_fundamentals(**base_kwargs(balance_sheet=bs))
        assert res["debtToEquity"] == pytest.approx(150.0, abs=1e-6)


class TestBetaDegenerateMarketVariance:
    """P16: a near-zero market variance is degenerate (``< 1e-12``), so beta is
    NaN instead of a huge ratio of noise."""

    def _series(self, m_values, seed=3):
        n = len(m_values)
        idx = pd.date_range("2024-01-01", periods=n, freq="B")
        rng = np.random.default_rng(seed)
        m = pd.Series(m_values, index=idx)
        s = pd.Series(rng.normal(0.0, 0.01, size=n), index=idx)
        return s, m

    def test_near_constant_market_gives_nan(self):
        rng = np.random.default_rng(11)
        s, m = self._series(0.001 + rng.normal(0.0, 1e-9, size=80))
        res = compute_fundamentals(**base_kwargs(stock_returns=s, market_returns=m))
        assert math.isnan(res["beta"])

    def test_constant_market_gives_nan(self):
        s, m = self._series(np.full(80, 0.001))
        res = compute_fundamentals(**base_kwargs(stock_returns=s, market_returns=m))
        assert math.isnan(res["beta"])

    def test_non_finite_market_variance_gives_nan(self):
        vals = np.random.default_rng(5).normal(0.0, 0.01, size=80)
        vals[10] = np.inf
        s, m = self._series(vals)
        res = compute_fundamentals(**base_kwargs(stock_returns=s, market_returns=m))
        assert math.isnan(res["beta"])
