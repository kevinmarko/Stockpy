"""SNEQR raw inputs read every flow fact over ONE twelve-month period.

``data/sneqr_quality_facts.py::fetch_sneqr_quality_facts`` used to take the
latest FILED point of each fact (``extract_latest_fact``), ignoring its
period. A 10-Q tags net income per quarter but operating cash flow only
year-to-date, so the Q3 accrual ratio was a 3-month net income minus a
9-month cash flow -- here it even flipped the sign (a fake "high quality"
reading). The fix reads trailing-twelve-month values over a shared period,
falls back to the 10-K annual totals, and is NaN when no common period
exists. Every number below is worked by hand from the fixture.
"""

import math
from datetime import date
from unittest import mock

import pytest

from data import sneqr_quality_facts as sq

Q3_FILED = "2023-10-25"


def _pt(start, end, val, filed, form="10-Q"):
    p = {"end": end, "val": val, "filed": filed, "form": form}
    if start is not None:
        p["start"] = start
    return p


def _facts(**concepts):
    return {"facts": {"us-gaap": {k: {"units": {"USD": v}} for k, v in concepts.items()}}}


# Net income: discrete quarters every year, plus the 10-K total.
# 2022: Q1 20, Q2 25, Q3 25, FY 100 -> Q4 derived 30. 2023: Q1-Q3 30 each.
# TTM to 2023-09-30 = 30 + 30 + 30 + 30 = 120.
NET_INCOME = [
    _pt("2022-01-01", "2022-03-31", 20, "2022-04-25"),
    _pt("2022-04-01", "2022-06-30", 25, "2022-07-25"),
    _pt("2022-07-01", "2022-09-30", 25, "2022-10-25"),
    _pt("2022-01-01", "2022-12-31", 100, "2023-02-15", "10-K"),
    _pt("2023-01-01", "2023-03-31", 30, "2023-04-25"),
    _pt("2023-04-01", "2023-06-30", 30, "2023-07-25"),
    _pt("2023-07-01", "2023-09-30", 30, Q3_FILED),
]

# Operating cash flow: 10-Qs report YEAR-TO-DATE only (Q1 is also a quarter,
# H1 and 9M are not), plus the 10-K total. No four discrete quarters chain, so
# its twelve-month value is the FY2022 total, 80, ending 2022-12-31.
CASH_FLOW = [
    _pt("2022-01-01", "2022-03-31", 15, "2022-04-25"),
    _pt("2022-01-01", "2022-06-30", 35, "2022-07-25"),
    _pt("2022-01-01", "2022-09-30", 55, "2022-10-25"),
    _pt("2022-01-01", "2022-12-31", 80, "2023-02-15", "10-K"),
    _pt("2023-01-01", "2023-03-31", 20, "2023-04-25"),
    _pt("2023-01-01", "2023-06-30", 45, "2023-07-25"),
    _pt("2023-01-01", "2023-09-30", 70, Q3_FILED),
]

ASSETS = [
    _pt(None, "2022-12-31", 1000, "2023-02-15", "10-K"),
    _pt(None, "2023-09-30", 1200, Q3_FILED),
]

# Gross profit, discrete quarters: 2022 Q1-Q3 90/100/100, FY 400 -> Q4 110;
# 2023 Q1-Q3 110/120/120. TTM to 2023-09-30 = 110 + 110 + 120 + 120 = 460.
GROSS_PROFIT = [
    _pt("2022-01-01", "2022-03-31", 90, "2022-04-25"),
    _pt("2022-04-01", "2022-06-30", 100, "2022-07-25"),
    _pt("2022-07-01", "2022-09-30", 100, "2022-10-25"),
    _pt("2022-01-01", "2022-12-31", 400, "2023-02-15", "10-K"),
    _pt("2023-01-01", "2023-03-31", 110, "2023-04-25"),
    _pt("2023-04-01", "2023-06-30", 120, "2023-07-25"),
    _pt("2023-07-01", "2023-09-30", 120, Q3_FILED),
]


def _run(facts):
    with mock.patch("data.edgar_fundamentals.get_cik", return_value="0000000001"), \
            mock.patch("data.edgar_fundamentals.fetch_companyfacts_status", return_value=(facts, False)):
        return sq.fetch_sneqr_quality_facts("TEST", since="2022-01-01")


def test_accrual_ratio_uses_one_period_not_quarter_minus_ytd():
    out = _run(_facts(NetIncomeLoss=NET_INCOME,
                      NetCashProvidedByUsedInOperatingActivities=CASH_FLOW,
                      Assets=ASSETS))
    row = out.loc["2023-10-25"]
    # Net income's TTM ends 2023-09-30, cash flow's twelve months end
    # 2022-12-31 -> both fall back to FY2022: -((100 - 80) / 1200).
    assert row["accrual_ratio"] == pytest.approx(-(100 - 80) / 1200)
    # The old latest-filed read: -((30 - 70) / 1200) = +0.0333, the wrong sign.
    assert row["accrual_ratio"] < 0


def test_gross_profitability_uses_trailing_twelve_months():
    out = _run(_facts(GrossProfit=GROSS_PROFIT, Assets=ASSETS))
    # 460 / 1200; the old read took the lone Q3 quarter, 120 / 1200.
    assert out.loc["2023-10-25", "gross_profitability"] == pytest.approx(460 / 1200)


def test_revenue_minus_cost_falls_back_to_matching_annual_totals():
    revenue = [
        _pt("2022-01-01", "2022-03-31", 240, "2022-04-25"),
        _pt("2022-04-01", "2022-06-30", 250, "2022-07-25"),
        _pt("2022-07-01", "2022-09-30", 250, "2022-10-25"),
        _pt("2022-01-01", "2022-12-31", 1000, "2023-02-15", "10-K"),
        _pt("2023-01-01", "2023-03-31", 260, "2023-04-25"),
        _pt("2023-04-01", "2023-06-30", 260, "2023-07-25"),
        _pt("2023-07-01", "2023-09-30", 260, Q3_FILED),
    ]
    cost = [_pt("2022-01-01", "2022-12-31", 600, "2023-02-15", "10-K")]
    out = _run(_facts(Revenues=revenue, CostOfRevenue=cost, Assets=ASSETS))
    # Revenue's TTM ends 2023-09-30 but cost has only FY2022 -> both annual:
    # (1000 - 600) / 1200, never a 2023 TTM revenue minus a 2022 cost.
    assert out.loc["2023-10-25", "gross_profitability"] == pytest.approx(400 / 1200)


ASC606 = "RevenueFromContractWithCustomerExcludingAssessedTax"
FY22 = ("2022-01-01", "2022-12-31")


def _fy(val):
    return [_pt(*FY22, val, "2023-02-15", "10-K")]


def test_asc606_revenue_tag_feeds_the_revenue_minus_cost_fallback():
    # MPC / PBF shape: revenue tagged only under the ASC 606 concept.
    out = _run(_facts(**{ASC606: _fy(1000)}, CostOfRevenue=_fy(700), Assets=ASSETS))
    assert out.loc["2023-10-25", "gross_profitability"] == pytest.approx(300 / 1200)


def test_total_revenues_tag_wins_a_tie_with_the_asc606_tag():
    # Same period: ``Revenues`` (total revenue) is preferred over the
    # contract-revenue subset.
    out = _run(_facts(Revenues=_fy(1100), **{ASC606: _fy(1000)},
                      CostOfGoodsAndServicesSold=_fy(700), Assets=ASSETS))
    assert out.loc["2023-10-25", "gross_profitability"] == pytest.approx(400 / 1200)


def test_total_costs_are_not_used_as_cost_of_revenue():
    # XOM shape: revenue plus only ``CostsAndExpenses`` (total costs). Revenue
    # minus total costs is operating profit, not gross profit -> NaN.
    out = _run(_facts(Revenues=_fy(1000), CostsAndExpenses=_fy(900), Assets=ASSETS))
    assert math.isnan(out.loc["2023-10-25", "gross_profitability"])


def test_profitloss_is_the_net_income_fallback():
    # ABR shape: ``NetIncomeLoss`` last tagged years ago, consolidated
    # ``ProfitLoss`` current -> the accrual reads ProfitLoss.
    stale_ni = [_pt("2019-01-01", "2019-12-31", 999, "2020-02-15", "10-K")]
    out = _run(_facts(NetIncomeLoss=stale_ni, ProfitLoss=_fy(100),
                      NetCashProvidedByUsedInOperatingActivities=_fy(80), Assets=ASSETS))
    assert out.loc["2023-10-25", "accrual_ratio"] == pytest.approx(-(100 - 80) / 1200)


def test_net_income_loss_wins_a_tie_with_profitloss():
    out = _run(_facts(NetIncomeLoss=_fy(100), ProfitLoss=_fy(110),
                      NetCashProvidedByUsedInOperatingActivities=_fy(80), Assets=ASSETS))
    assert out.loc["2023-10-25", "accrual_ratio"] == pytest.approx(-(100 - 80) / 1200)


def test_twelve_month_point_inside_a_10q_is_not_a_fiscal_year():
    # PSEC shape: a 10-Q tags a mis-dated twelve-month net income ending
    # after the real fiscal year. Read as "the latest fiscal year" it ended
    # 2023-08-31 against cash flow's 2022-12-31 and the accrual went NaN.
    ni = NET_INCOME + [_pt("2022-09-01", "2023-08-31", 500, Q3_FILED, "10-Q")]
    out = _run(_facts(NetIncomeLoss=ni,
                      NetCashProvidedByUsedInOperatingActivities=CASH_FLOW,
                      Assets=ASSETS))
    assert out.loc["2023-10-25", "accrual_ratio"] == pytest.approx(-(100 - 80) / 1200)


def _ifrs(**concepts):
    return {"facts": {"ifrs-full": {k: {"units": {"USD": v}} for k, v in concepts.items()}}}


def _fy20f(val):
    return [_pt(*FY22, val, "2023-03-10", "20-F")]


IFRS_ASSETS = [_pt(None, "2022-12-31", 1000, "2023-03-10", "20-F")]


def test_ifrs_filer_gets_an_accrual_ratio():
    # SHEL shape: a 20-F filer with only ifrs-full facts.
    out = _run(_ifrs(ProfitLoss=_fy20f(100), CashFlowsFromUsedInOperatingActivities=_fy20f(80),
                     Assets=IFRS_ASSETS))
    assert out.loc["2023-03-10", "accrual_ratio"] == pytest.approx(-(100 - 80) / 1000)


def test_ifrs_revenue_minus_cost_of_sales_is_gross_profit():
    out = _run(_ifrs(Revenue=_fy20f(1000), CostOfSales=_fy20f(700), Assets=IFRS_ASSETS))
    assert out.loc["2023-03-10", "gross_profitability"] == pytest.approx(300 / 1000)


def test_ifrs_filer_without_cost_of_sales_has_no_gross_profitability():
    # SHEL presents costs by nature: revenue but no CostOfSales / GrossProfit.
    out = _run(_ifrs(Revenue=_fy20f(1000), ProfitLoss=_fy20f(100),
                     CashFlowsFromUsedInOperatingActivities=_fy20f(80), Assets=IFRS_ASSETS))
    assert math.isnan(out.loc["2023-03-10", "gross_profitability"])
    assert not math.isnan(out.loc["2023-03-10", "accrual_ratio"])


def test_a_us_gaap_filer_is_never_mixed_with_ifrs_facts():
    # A filer with us-gaap SNEQR facts is read in us-gaap only; stray
    # ifrs-full points never fill a gap (no cross-taxonomy ratio).
    facts = _facts(NetIncomeLoss=_fy(100), Assets=ASSETS)
    facts["facts"]["ifrs-full"] = {
        "CashFlowsFromUsedInOperatingActivities": {"units": {"USD": _fy(80)}},
    }
    assert sq.sneqr_taxonomy(facts) == "us-gaap"
    assert math.isnan(_run(facts).loc["2023-10-25", "accrual_ratio"])


def test_non_usd_ifrs_filer_stays_nan():
    eur = {"facts": {"ifrs-full": {
        "ProfitLoss": {"units": {"EUR": _fy20f(100)}},
        "CashFlowsFromUsedInOperatingActivities": {"units": {"EUR": _fy20f(80)}},
        "Assets": {"units": {"EUR": IFRS_ASSETS}},
    }}}
    r = sq.sneqr_quality_ratios_asof(eur, date(2023, 6, 1))
    assert math.isnan(r["accrual_ratio"]) and math.isnan(r["gross_profitability"])


def test_taxonomy_selection():
    assert sq.sneqr_taxonomy({"facts": {"dei": {"x": {}}}}) is None
    assert sq.sneqr_taxonomy({}) is None
    assert sq.sneqr_taxonomy(_ifrs(Assets=IFRS_ASSETS)) == "ifrs-full"
    assert sq.sneqr_taxonomy(_facts(Assets=ASSETS)) == "us-gaap"


def test_ifrs_no_lookahead_into_later_filings():
    facts = _ifrs(ProfitLoss=_fy20f(100), CashFlowsFromUsedInOperatingActivities=_fy20f(80),
                  Assets=IFRS_ASSETS)
    before = sq.sneqr_quality_ratios_asof(facts, date(2023, 6, 1))
    later = [_pt("2023-01-01", "2023-12-31", 5000, "2024-03-10", "20-F")]
    facts["facts"]["ifrs-full"]["ProfitLoss"]["units"]["USD"] += later
    facts["facts"]["ifrs-full"]["Assets"]["units"]["USD"].append(
        _pt(None, "2023-12-31", 9999, "2024-03-10", "20-F"))
    after = sq.sneqr_quality_ratios_asof(facts, date(2023, 6, 1))
    assert before["accrual_ratio"] == pytest.approx(-(100 - 80) / 1000)
    assert after["accrual_ratio"] == before["accrual_ratio"]
    assert math.isnan(after["gross_profitability"]) and math.isnan(before["gross_profitability"])
    # Non-vacuous: once filed, the later points do change the answer.
    assert sq.sneqr_quality_ratios_asof(facts, date(2024, 6, 1))["accrual_ratio"] != before["accrual_ratio"]


def test_no_common_period_is_nan():
    ni = [_pt("2022-01-01", "2022-12-31", 100, "2023-02-15", "10-K")]
    cfo = [_pt("2021-01-01", "2021-12-31", 80, "2022-02-15", "10-K")]
    out = _run(_facts(NetIncomeLoss=ni,
                      NetCashProvidedByUsedInOperatingActivities=cfo,
                      Assets=ASSETS))
    assert math.isnan(out.loc["2023-10-25", "accrual_ratio"])


def test_no_lookahead_into_later_filings():
    facts = _facts(NetIncomeLoss=NET_INCOME,
                   NetCashProvidedByUsedInOperatingActivities=CASH_FLOW,
                   Assets=ASSETS)
    before = _run(facts).loc["2023-07-25"]
    later = [_pt("2023-01-01", "2023-12-31", 999, "2024-02-15", "10-K")]
    facts2 = _facts(NetIncomeLoss=NET_INCOME + later,
                    NetCashProvidedByUsedInOperatingActivities=CASH_FLOW + later,
                    Assets=ASSETS)
    after = _run(facts2).loc["2023-07-25"]
    assert before.equals(after)


def test_every_frame_row_equals_the_single_date_function():
    """fetch_sneqr_quality_facts is sneqr_quality_ratios_asof evaluated at
    each filed date -- the one function the live per-cycle path
    (data/sneqr_live_quality_facts.py) also calls."""
    from datetime import date

    facts = _facts(NetIncomeLoss=NET_INCOME,
                   NetCashProvidedByUsedInOperatingActivities=CASH_FLOW,
                   GrossProfit=GROSS_PROFIT, Assets=ASSETS)
    out = _run(facts)
    assert len(out) > 3
    for ts in out.index:
        single = sq.sneqr_quality_ratios_asof(facts, date(ts.year, ts.month, ts.day))
        for col in ("accrual_ratio", "gross_profitability"):
            a, b = out.loc[ts, col], single[col]
            assert (math.isnan(a) and math.isnan(b)) or a == b


def test_concept_tuple_covers_every_tag_the_ratios_read():
    assert set(sq.SNEQR_US_GAAP_CONCEPTS) == {
        "Assets", "NetIncomeLoss", "ProfitLoss",
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        "GrossProfit", "Revenues", "SalesRevenueNet",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "CostOfRevenue", "CostOfGoodsAndServicesSold",
    }
    assert set(sq.SNEQR_IFRS_CONCEPTS) == {
        "Assets", "ProfitLoss", "CashFlowsFromUsedInOperatingActivities",
        "GrossProfit", "Revenue", "CostOfSales",
    }


@pytest.mark.parametrize("assets_val", [-1200.0, 1e-15, 0.0])
def test_non_positive_or_degenerate_assets_give_nan_ratios(assets_val):
    """Bug sweep 2026-11 (data layer, P16): ``assets != 0.0`` is an exact-zero
    check, so a negative Assets value (a bad tag or sign error) or a
    near-zero one produced a sign-flipped or exploding ratio. Assets is a
    positive balance; anything below the 1e-12 degenerate guard is missing."""
    assets = [_pt(None, "2023-09-30", assets_val, Q3_FILED)]
    out = sq.sneqr_quality_ratios_asof(
        _facts(NetIncomeLoss=_fy(100), NetCashProvidedByUsedInOperatingActivities=_fy(80),
               GrossProfit=_fy(400), Assets=assets),
        date(2023, 11, 1),
    )
    assert math.isnan(out["accrual_ratio"])
    assert math.isnan(out["gross_profitability"])


def test_positive_assets_still_divide():
    out = sq.sneqr_quality_ratios_asof(
        _facts(NetIncomeLoss=_fy(100), NetCashProvidedByUsedInOperatingActivities=_fy(80),
               GrossProfit=_fy(400), Assets=ASSETS),
        date(2023, 11, 1),
    )
    assert out["accrual_ratio"] == pytest.approx(-(100 - 80) / 1200)
    assert out["gross_profitability"] == pytest.approx(400 / 1200)


def test_fresher_revenue_minus_cost_beats_a_stale_gross_profit_tag():
    """f0536: with no max_period_age_days (backfill/harness) any old GrossProfit
    used to beat a newer revenue-minus-cost period."""
    stale_gp = [_pt("2020-01-01", "2020-12-31", 999, "2021-02-15", "10-K")]
    revenue = [_pt("2022-01-01", "2022-12-31", 1000, "2023-02-15", "10-K")]
    cost = [_pt("2022-01-01", "2022-12-31", 700, "2023-02-15", "10-K")]
    facts = _facts(GrossProfit=stale_gp, Revenues=revenue, CostOfRevenue=cost, Assets=ASSETS)
    r = sq.sneqr_quality_ratios_asof(facts, date(2023, 10, 25))
    assert r["gross_profitability"] == pytest.approx(300 / 1200)


def test_same_period_gross_profit_tag_still_wins_the_tie():
    gp = [_pt("2022-01-01", "2022-12-31", 400, "2023-02-15", "10-K")]
    revenue = [_pt("2022-01-01", "2022-12-31", 1000, "2023-02-15", "10-K")]
    cost = [_pt("2022-01-01", "2022-12-31", 700, "2023-02-15", "10-K")]
    facts = _facts(GrossProfit=gp, Revenues=revenue, CostOfRevenue=cost, Assets=ASSETS)
    r = sq.sneqr_quality_ratios_asof(facts, date(2023, 10, 25))
    assert r["gross_profitability"] == pytest.approx(400 / 1200)
