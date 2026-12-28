"""An ADR reports EPS and book value in its home currency but trades in USD.

The mappers must emit per-share values in the price's currency, or NaN.
See docs/known_issues/foreign_company_per_share_currency_2026_12.md.
"""
import math

import pandas as pd
import pytest

from data.fmp_fundamentals import map_fundamentals
from data.yahoo_fundamentals import compute_fundamentals
from dto_models import FundamentalDataDTO

# TSM as FMP returned it: EPS and book value are Taiwan dollars per ADR.
TSM_PRICE, TSM_PE, TSM_PB = 348.11, 21.5754, 7.854
TSM_EPS_TWD, TSM_BV_TWD = 491.33, 1358.22


def _fmp(price=TSM_PRICE, pe=TSM_PE, pb=TSM_PB, eps=TSM_EPS_TWD, bv=TSM_BV_TWD, **profile):
    ratios = {"netIncomePerShareTTM": eps, "bookValuePerShareTTM": bv}
    if pe is not None:
        ratios["priceToEarningsRatioTTM"] = pe
    if pb is not None:
        ratios["priceToBookRatioTTM"] = pb
    return map_fundamentals(
        "X", quote=[{"price": price}], profile=[{"companyName": "X", **profile}],
        key_metrics_ttm=None, ratios_ttm=[ratios], income_statement_ttm=None,
    )


TSM_PROFILE = {"country": "TW", "isAdr": True, "currency": "USD"}


class TestFmp:
    def test_tsm_is_converted_to_the_price_currency(self):
        out = _fmp(**TSM_PROFILE)
        assert out["trailingEps"] == pytest.approx(16.13, abs=0.01)
        assert out["bookValue"] == pytest.approx(44.32, abs=0.01)
        assert out["trailingPE"] == TSM_PE and out["priceToBook"] == TSM_PB
        dto = FundamentalDataDTO.from_raw_dict("TSM", out)
        assert dto.graham_number == pytest.approx(126.8, abs=0.2)

    def test_no_profile_country_still_catches_tsm(self):
        out = _fmp()
        assert out["trailingEps"] == pytest.approx(16.13, abs=0.01)

    @pytest.mark.parametrize("price,pe,pb,eps,bv", [
        (150.0, 15.0, 15.0, 10.0, 10.0),
        # Price moved 20% since the vendor computed its ratios: still raw.
        (180.0, 25.0, 40.0, 6.0, 3.75),
    ])
    def test_us_company_is_byte_identical(self, price, pe, pb, eps, bv):
        out = _fmp(price, pe, pb, eps, bv, country="US", isAdr=False)
        assert out["trailingEps"] == eps and out["bookValue"] == bv

    def test_small_disagreement_keeps_raw_when_currency_unknown(self):
        out = _fmp(150.0, 15.0, 15.0, 10.2, 10.3)
        assert out["trailingEps"] == 10.2 and out["bookValue"] == 10.3

    def test_us_loss_maker_keeps_negative_values(self):
        out = _fmp(50.0, -10.0, -5.0, -5.0, -10.0, country="US")
        assert out["trailingEps"] == -5.0 and out["bookValue"] == -10.0
        assert math.isnan(out["trailingPE"]) and math.isnan(out["priceToBook"])

    def test_foreign_loss_maker_is_unavailable(self):
        out = _fmp(50.0, -10.0, -5.0, -150.0, -300.0, **TSM_PROFILE)
        assert math.isnan(out["trailingEps"]) and math.isnan(out["bookValue"])
        dto = FundamentalDataDTO.from_raw_dict("X", out)
        assert math.isnan(dto.graham_number)

    @pytest.mark.parametrize("pb", [None, 0.0, -2.0])
    def test_missing_or_unusable_pb(self, pb):
        foreign = _fmp(pb=pb, **TSM_PROFILE)
        assert math.isnan(foreign["bookValue"])
        assert foreign["trailingEps"] == pytest.approx(16.13, abs=0.01)
        assert math.isnan(FundamentalDataDTO.from_raw_dict("X", foreign).graham_number)
        assert _fmp(pb=pb, country="US")["bookValue"] == TSM_BV_TWD

    def test_missing_price_on_foreign_name(self):
        out = _fmp(price=None, **TSM_PROFILE)
        assert math.isnan(out["trailingEps"]) and math.isnan(out["bookValue"])

    def test_a_cached_profile_price_never_prices_a_foreign_name(self):
        out = map_fundamentals(
            "X", quote=None, profile=[{"companyName": "X", "price": 250.0, **TSM_PROFILE}], key_metrics_ttm=None,
            ratios_ttm=[{"netIncomePerShareTTM": TSM_EPS_TWD, "bookValuePerShareTTM": TSM_BV_TWD,
                         "priceToEarningsRatioTTM": TSM_PE, "priceToBookRatioTTM": TSM_PB}],
            income_statement_ttm=None)
        assert out["currentPrice"] == 250.0
        assert math.isnan(out["trailingEps"]) and math.isnan(out["bookValue"])

    def test_missing_raw_value_is_not_invented(self):
        out = _fmp(eps=None, bv=None, **TSM_PROFILE)
        assert math.isnan(out["trailingEps"]) and math.isnan(out["bookValue"])


def _yahoo(price_currency, financial_currency):
    q = [pd.Timestamp(f"2026-{m:02d}-28") for m in (9, 6, 3)] + [pd.Timestamp("2025-12-28")]
    return compute_fundamentals(
        "X", price=150.0, shares_current=100.0, shares_diluted=100.0,
        income_stmt=pd.DataFrame(),
        income_stmt_quarterly=pd.DataFrame([[2.5] * 4], index=["Diluted EPS"], columns=q),
        balance_sheet=pd.DataFrame([[1000.0]], index=["Stockholders Equity"], columns=q[:1]),
        cashflow=pd.DataFrame(), cashflow_quarterly=pd.DataFrame(),
        dividends=None, inst_holders=None, stock_returns=None, market_returns=None,
        price_currency=price_currency, financial_currency=financial_currency,
    )


class TestYahoo:
    def test_same_currency_unchanged(self):
        out = _yahoo("USD", "USD")
        assert out["trailingEps"] == 10.0 and out["bookValue"] == 10.0
        assert out["trailingPE"] == 15.0 and out["priceToBook"] == 15.0

    @pytest.mark.parametrize("price_ccy,fin_ccy", [
        ("USD", "TWD"), ("GBp", "GBP"), ("USD", None), (None, "USD"), (None, None), ("USD", ""),
    ])
    def test_different_or_unknown_currency_is_unavailable(self, price_ccy, fin_ccy):
        out = _yahoo(price_ccy, fin_ccy)
        for key in ("trailingEps", "bookValue", "trailingPE", "priceToBook"):
            assert math.isnan(out[key]), key
        assert out["marketCap"] == 15000.0
        assert math.isnan(FundamentalDataDTO.from_raw_dict("X", out).graham_number)

    def test_provider_passes_info_currencies(self, monkeypatch):
        import yfinance as yf

        from data import market_data

        seen = {}

        class _Ticker:
            info = {"currency": "USD", "financialCurrency": "TWD"}
            fast_info = None

            def __init__(self, symbol):
                pass

        monkeypatch.setattr(yf, "Ticker", _Ticker)
        monkeypatch.setattr(
            "data.yahoo_fundamentals.compute_fundamentals",
            lambda symbol, **kw: seen.update(kw) or {},
        )
        monkeypatch.setattr(market_data.YahooFundamentalsProvider, "_spy_returns", lambda self: None)
        market_data.YahooFundamentalsProvider().get_fundamentals("TSM")
        assert seen["price_currency"] == "USD" and seen["financial_currency"] == "TWD"


@pytest.mark.parametrize("extra,kept", [
    ({"currency": "USD", "financialCurrency": "USD"}, True),
    ({"currency": "USD", "financialCurrency": "TWD"}, False),
    ({"currency": "USD"}, False),
    ({"currency": "USD", "quoteType": "ETF"}, True),
])
def test_last_resort_info_path_follows_the_same_rule(monkeypatch, extra, kept):
    import yfinance as yf

    from data.market_data import YFinanceProvider

    raw = {"trailingEps": 5.0, "bookValue": 40.0, "trailingPE": 20.0, "priceToBook": 2.5}

    class _Ticker:
        def __init__(self, symbol):
            self.info = {**raw, "sector": "Technology", **extra}

    monkeypatch.setattr(yf, "Ticker", _Ticker)
    out = YFinanceProvider().get_fundamentals("X")
    assert out["sector"] == "Technology"
    for key, value in raw.items():
        assert out[key] == value if kept else math.isnan(out[key]), key
