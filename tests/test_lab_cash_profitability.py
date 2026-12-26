"""Tests for validation/lab_cash_profitability.py: paper lab L18's score from
point-in-time EDGAR facts. Hand-built ``companyfacts`` dicts only; no network,
no database, and no return is computed anywhere."""
from __future__ import annotations

import copy
import math
import random
from datetime import date, timedelta

import pandas as pd
import pytest

from validation import lab_cash_profitability as cp

DAY = pd.Timestamp("2020-06-30")

#: Calendar quarters 2018Q1..2020Q1: (start, end, filed).
QUARTERS = [
    ("2018-01-01", "2018-03-31", "2018-05-01"),
    ("2018-04-01", "2018-06-30", "2018-08-01"),
    ("2018-07-01", "2018-09-30", "2018-11-01"),
    ("2018-10-01", "2018-12-31", "2019-02-15"),
    ("2019-01-01", "2019-03-31", "2019-05-01"),
    ("2019-04-01", "2019-06-30", "2019-08-01"),
    ("2019-07-01", "2019-09-30", "2019-11-01"),
    ("2019-10-01", "2019-12-31", "2020-02-15"),
    ("2020-01-01", "2020-03-31", "2020-05-01"),
]

#: tag -> (balance 2018-12-31, 2019-03-31, 2019-12-31, 2020-03-31)
BALANCES = {
    "Assets": (900.0, 950.0, 1000.0, 2000.0),
    "AccountsReceivableNetCurrent": (90.0, 100.0, 103.0, 107.0),
    "AccountsPayableCurrent": (50.0, 60.0, 61.0, 77.0),
    "InventoryNet": (20.0, 30.0, 32.0, 41.0),
    "PrepaidExpenseCurrent": (5.0, 6.0, 9.0, 19.0),
    "ContractWithCustomerLiabilityCurrent": (10.0, 11.0, 15.0, 30.0),
    "ContractWithCustomerLiabilityNoncurrent": (3.0, 4.0, 10.0, 27.0),
    "AccruedLiabilitiesCurrent": (8.0, 9.0, 16.0, 38.0),
}
BALANCE_DATES = [("2018-12-31", "2019-02-15"), ("2019-03-31", "2019-05-01"),
                 ("2019-12-31", "2020-02-15"), ("2020-03-31", "2020-05-01")]

# Quarterly gross profit 100, 101, ... and SG&A 40, 41, ... from 2018Q1.
GP_TTM, SGA_TTM = 105 + 106 + 107 + 108, 45 + 46 + 47 + 48
GP_FY19, SGA_FY19 = 104 + 105 + 106 + 107, 44 + 45 + 46 + 47
# -receivables 7 -inventory 11 -prepaid 13 +deferred 19+23 +payables 17 +accrued 29
TTM_SCORE = (GP_TTM - SGA_TTM - 7 - 11 - 13 + 19 + 23 + 17 + 29) / 2000
# the same over 2019: -13 -12 -4 +5 +7 +11 +8
FY_SCORE = (GP_FY19 - SGA_FY19 - 13 - 12 - 4 + 5 + 7 + 11 + 8) / 1000


def _dur(start, end, val, filed, form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form}


def _inst(end, val, filed):
    return {"end": end, "val": val, "filed": filed, "form": "10-Q"}


def _quarterly(base, year_totals=True):
    """Discrete quarters base, base+1, ... plus the 10-K totals."""
    pts = [_dur(s, e, base + i, f) for i, (s, e, f) in enumerate(QUARTERS)]
    if year_totals:
        pts.append(_dur("2018-01-01", "2018-12-31", sum(base + i for i in range(4)), "2019-02-15", "10-K"))
        pts.append(_dur("2019-01-01", "2019-12-31", sum(base + i for i in range(4, 8)), "2020-02-15", "10-K"))
    return pts


def _facts(drop=(), **extra):
    tags = {"GrossProfit": _quarterly(100.0), "SellingGeneralAndAdministrativeExpense": _quarterly(40.0)}
    for tag, vals in BALANCES.items():
        tags[tag] = [_inst(e, v, f) for v, (e, f) in zip(vals, BALANCE_DATES)]
    tags.update(extra)
    return {"facts": {"us-gaap": {t: {"units": {"USD": p}} for t, p in tags.items() if t not in drop}}}


def _pts(facts, tag):
    return facts["facts"]["us-gaap"][tag]["units"]["USD"]


def _drop_points(facts, tag, *ends):
    pts = _pts(facts, tag)
    pts[:] = [p for p in pts if p["end"] not in ends]
    return facts


def _score(facts, day=DAY, **kw):
    return cp.cash_profitability_asof(facts, day, **kw)


def _same(a, b):
    """Bit-identical results (NaN equals NaN)."""
    return repr(a) == repr(b)


# --- the score ---------------------------------------------------------------

def test_known_answer_with_every_term_and_sign():
    r = _score(_facts())
    assert (r["status"], r["basis"], r["period_end"]) == ("ok", "ttm", "2020-03-31")
    assert r["score"] == pytest.approx(TTM_SCORE, abs=1e-15)
    assert r["score"] == pytest.approx(297 / 2000, abs=1e-15)
    c = r["components"]
    assert (c["gross_profit"], c["sga"], c["assets"]) == (GP_TTM, SGA_TTM, 2000)
    assert [c[f"{k}_change"] for k in ("receivables", "inventory", "prepaid", "deferred_revenue_current",
                                       "deferred_revenue_noncurrent", "payables", "accrued")] == [
        7, 11, 13, 19, 23, 17, 29]
    assert c["zeros"] == () and not any(r[f] for f in cp.FLAGS)


@pytest.mark.parametrize("tag, sign", [
    ("AccountsReceivableNetCurrent", -1), ("InventoryNet", -1), ("PrepaidExpenseCurrent", -1),
    ("ContractWithCustomerLiabilityCurrent", 1), ("ContractWithCustomerLiabilityNoncurrent", 1),
    ("AccountsPayableCurrent", 1), ("AccruedLiabilitiesCurrent", 1)])
def test_each_balance_moves_the_score_the_registered_way(tag, sign):
    f = _facts()
    _pts(f, tag)[-1]["val"] += 200.0
    assert _score(f)["score"] - TTM_SCORE == pytest.approx(sign * 0.1)


def test_research_and_development_is_ignored():
    f = _facts(ResearchAndDevelopmentExpense=_quarterly(30.0))
    assert _same(_score(f), _score(_facts()))


def test_concepts_are_unique_and_a_trimmed_payload_scores_the_same():
    assert len(set(cp.US_GAAP_CONCEPTS)) == len(cp.US_GAAP_CONCEPTS)
    assert cp.STATUSES[-1] == "ok" and len(set(cp.STATUSES)) == len(cp.STATUSES)
    full = _facts(NetIncomeLoss=_quarterly(5.0))
    trimmed = {"facts": {"us-gaap": {t: v for t, v in full["facts"]["us-gaap"].items() if t in cp.US_GAAP_CONCEPTS}}}
    assert _same(_score(full), _score(trimmed))


def test_gross_profit_falls_back_to_revenue_minus_cost():
    f = _facts(drop=("GrossProfit",), RevenueFromContractWithCustomerExcludingAssessedTax=_quarterly(300.0),
               CostOfGoodsAndServicesSold=_quarterly(200.0))
    # Revenue minus cost is 100 in every quarter.
    assert _score(f)["score"] == pytest.approx(TTM_SCORE + (400 - GP_TTM) / 2000)
    del f["facts"]["us-gaap"]["CostOfGoodsAndServicesSold"]
    r = _score(f)
    assert r["status"] == "missing_gross_profit" and math.isnan(r["score"])


# --- SG&A --------------------------------------------------------------------

@pytest.mark.parametrize("selling", ["SellingAndMarketingExpense", "SellingExpense", "MarketingExpense"])
def test_sga_falls_back_to_a_selling_tag_plus_general_and_administrative(selling):
    f = _facts(drop=("SellingGeneralAndAdministrativeExpense",),
               **{selling: _quarterly(10.0), "GeneralAndAdministrativeExpense": _quarterly(20.0)})
    r = _score(f)
    assert r["status"] == "ok" and r["ga_only"] is False
    assert r["components"]["sga"] == (15 + 16 + 17 + 18) + (25 + 26 + 27 + 28)
    assert r["components"]["tags"]["sga"] == (selling, "GeneralAndAdministrativeExpense")


def test_sga_order_combined_tag_first_and_only_one_selling_tag():
    f = _facts(SellingAndMarketingExpense=_quarterly(10.0), SellingExpense=_quarterly(1000.0),
               GeneralAndAdministrativeExpense=_quarterly(20.0))
    assert _score(f)["components"]["sga"] == SGA_TTM
    del f["facts"]["us-gaap"]["SellingGeneralAndAdministrativeExpense"]
    assert _score(f)["components"]["tags"]["sga"][0] == "SellingAndMarketingExpense"


def test_general_and_administrative_alone_is_flagged_and_selling_alone_is_missing():
    sga = ("SellingGeneralAndAdministrativeExpense",)
    r = _score(_facts(drop=sga, GeneralAndAdministrativeExpense=_quarterly(20.0)))
    assert r["status"] == "ok" and r["ga_only"] is True and r["components"]["sga"] == 25 + 26 + 27 + 28
    assert _score(_facts(drop=sga, SellingExpense=_quarterly(20.0)))["status"] == "missing_sga"
    assert _score(_facts(drop=sga))["status"] == "missing_sga"


# --- balances ----------------------------------------------------------------

def test_the_combined_payables_tag_does_not_add_accrued_again():
    combined = [_inst(e, v, f) for v, (e, f) in zip((60.0, 70.0, 80.0, 170.0), BALANCE_DATES)]
    f = _facts(drop=("AccountsPayableCurrent",), AccountsPayableAndAccruedLiabilitiesCurrent=combined)
    r = _score(f)
    assert r["status"] == "ok" and r["zero_accrued"] is False
    assert r["score"] == pytest.approx(TTM_SCORE + (100 - 17 - 29) / 2000)
    # A one-ended accrued line does not matter then either.
    _drop_points(f, "AccruedLiabilitiesCurrent", "2019-03-31")
    assert _score(f)["score"] == r["score"]
    # With a plain payables tag present, that tag wins and accrued is added.
    both = _facts(AccountsPayableAndAccruedLiabilitiesCurrent=combined)
    assert _score(both)["score"] == pytest.approx(TTM_SCORE)


@pytest.mark.parametrize("tag, flag, change", [
    ("InventoryNet", "zero_inventory", -11), ("PrepaidExpenseCurrent", "zero_prepaid", -13),
    ("ContractWithCustomerLiabilityCurrent", "zero_deferred_revenue", 19),
    ("ContractWithCustomerLiabilityNoncurrent", "zero_deferred_revenue", 23),
    ("AccruedLiabilitiesCurrent", "zero_accrued", 29)])
def test_absent_at_both_ends_is_a_flagged_zero_but_one_end_is_unknown(tag, flag, change):
    r = _score(_facts(drop=(tag,)))
    assert r["status"] == "ok" and [f for f in cp.FLAGS if r[f]] == [flag]
    assert r["score"] == pytest.approx(TTM_SCORE - change / 2000)
    # One end only, in the TTM and in the fiscal year: not ranked, no zero.
    for gone in (("2019-03-31", "2018-12-31"), ("2020-03-31", "2019-12-31")):
        r = _score(_drop_points(_facts(), tag, *gone))
        assert r["status"] == "one_ended_balance" and math.isnan(r["score"])
        assert not any(r[f] for f in cp.FLAGS)


@pytest.mark.parametrize("tag, status", [
    ("Assets", "missing_assets"), ("AccountsReceivableNetCurrent", "missing_receivables"),
    ("AccountsPayableCurrent", "missing_payables")])
def test_required_balances_are_never_zero(tag, status):
    r = _score(_facts(drop=(tag,)))
    assert r["status"] == status and math.isnan(r["score"])


def test_required_balance_at_one_end_is_one_ended():
    f = _drop_points(_facts(), "AccountsReceivableNetCurrent", "2019-03-31", "2018-12-31")
    assert _score(f)["status"] == "one_ended_balance"


@pytest.mark.parametrize("bad", [0.0, 1e-13, -5.0, float("nan"), None, "n/a"])
def test_degenerate_assets_are_missing(bad):
    f = _facts()
    for p in _pts(f, "Assets"):
        p["val"] = bad
    r = _score(f)
    assert r["status"] == "missing_assets" and math.isnan(r["score"])


def test_a_tag_switched_between_the_ends_is_not_ranked_for_that_period():
    """New tag at the TTM end only, old tag a year before only. The fiscal year,
    all in the old tag, is still measurable."""
    f = _facts(DeferredRevenueCurrent=[_inst("2018-12-31", 10.0, "2019-02-15"), _inst("2019-03-31", 11.0, "2019-05-01"),
                                       _inst("2019-12-31", 15.0, "2020-02-15")])
    _drop_points(f, "ContractWithCustomerLiabilityCurrent", "2018-12-31", "2019-03-31", "2019-12-31")
    r = _score(f)
    assert (r["status"], r["basis"], r["period_end"]) == ("ok", "annual", "2019-12-31")
    assert r["score"] == pytest.approx(FY_SCORE)
    _drop_points(f, "DeferredRevenueCurrent", "2019-12-31")
    assert _score(f)["status"] == "one_ended_balance"


def test_the_second_tag_is_used_when_only_it_has_both_ends():
    f = _facts(PrepaidExpenseAndOtherAssetsCurrent=[_inst("2019-03-31", 50.0, "2019-05-01"),
                                                    _inst("2020-03-31", 52.0, "2020-05-01")])
    _drop_points(f, "PrepaidExpenseCurrent", "2019-03-31")
    r = _score(f)
    assert r["basis"] == "ttm" and r["components"]["prepaid_change"] == 2.0


def test_balance_window_is_ten_days_nearest_wins():
    f = _facts()
    _pts(f, "InventoryNet")[-1]["end"] = "2020-04-10"
    assert _score(f)["components"]["inventory_change"] == 11.0
    _pts(f, "InventoryNet").append(_inst("2020-03-28", 35.0, "2020-05-01"))
    assert _score(f)["components"]["inventory_change"] == 5.0
    g = _facts()
    _pts(g, "InventoryNet")[-1]["end"] = "2020-04-11"
    assert _score(g)["basis"] == "annual"       # one-ended for the TTM


# --- which twelve months -----------------------------------------------------

def test_an_incomplete_ttm_falls_back_to_the_fiscal_year():
    f = _facts(SellingGeneralAndAdministrativeExpense=[
        p for p in _quarterly(40.0) if p["form"] == "10-K"])
    r = _score(f)
    assert (r["status"], r["basis"], r["period_end"]) == ("ok", "annual", "2019-12-31")
    assert r["score"] == pytest.approx(FY_SCORE)


def test_ttm_without_its_balances_falls_back_to_the_fiscal_year():
    r = _score(_drop_points(_facts(), "AccountsReceivableNetCurrent", "2020-03-31"))
    assert r["basis"] == "annual" and r["score"] == pytest.approx(FY_SCORE)


def test_no_fiscal_year_reports_how_far_the_ttm_got():
    f = _facts(drop=("AccountsPayableCurrent",), GrossProfit=_quarterly(100.0, year_totals=False),
               SellingGeneralAndAdministrativeExpense=_quarterly(40.0, year_totals=False))
    r = _score(f)
    assert (r["status"], r["period_end"]) == ("missing_payables", "2020-03-31")


def test_periods_that_never_match_are_not_mixed():
    """Gross profit stops a year before SG&A does: no shared latest period."""
    f = _facts(GrossProfit=[p for p in _quarterly(100.0) if p["end"] <= "2018-12-31"])
    r = _score(f)
    assert r["status"] == "missing_gross_profit" and math.isnan(r["score"])
    g = _facts(SellingGeneralAndAdministrativeExpense=[p for p in _quarterly(40.0) if p["end"] <= "2018-12-31"])
    assert _score(g)["status"] == "missing_sga"


def test_a_fourth_quarter_tagged_by_one_item_and_derived_for_the_other_is_the_same_period():
    f = _facts()
    _pts(f, "SellingGeneralAndAdministrativeExpense")[:] = [
        p for p in _quarterly(40.0) if (p["start"], p["end"]) not in (("2019-10-01", "2019-12-31"),
                                                                      ("2018-10-01", "2018-12-31"))]
    r = _score(f)
    assert r["basis"] == "ttm" and r["score"] == pytest.approx(TTM_SCORE)
    # When the *oldest* quarter of the chain is the derived one, the starts differ by a day.
    for tag in BALANCES:
        _pts(f, tag).extend([_inst("2018-09-30", 10.0, "2018-11-01"), _inst("2019-09-30", 10.0, "2019-11-01")])
    r = _score(f, "2019-11-15")
    assert (r["status"], r["basis"], r["period_end"]) == ("ok", "ttm", "2019-09-30")
    assert r["score"] == pytest.approx((103 + 104 + 105 + 106 - 43 - 44 - 45 - 46) / 10)


@pytest.mark.parametrize("weeks", [52, 53])
def test_52_and_53_week_fiscal_years(weeks):
    end = date(2020, 2, 1)
    start = end - timedelta(weeks=weeks) + timedelta(days=1)
    prior = start - timedelta(days=1)
    filed = "2020-03-20"

    def flow(v):
        return [_dur(start.isoformat(), end.isoformat(), v, filed, "10-K")]

    def bal(a, b):
        return [_inst(prior.isoformat(), a, filed), _inst(end.isoformat(), b, filed)]

    f = {"facts": {"us-gaap": {t: {"units": {"USD": p}} for t, p in {
        "GrossProfit": flow(500.0), "SellingGeneralAndAdministrativeExpense": flow(300.0), "Assets": bal(900.0, 1000.0),
        "AccountsReceivableNetCurrent": bal(10.0, 30.0), "AccountsPayableCurrent": bal(10.0, 15.0)}.items()}}}
    r = _score(f)
    assert (r["status"], r["basis"]) == ("ok", "annual")
    assert r["score"] == pytest.approx((500 - 300 - 20 + 5) / 1000)
    assert r["zero_inventory"] and r["zero_prepaid"] and r["zero_deferred_revenue"] and r["zero_accrued"]


def test_age_limit_is_460_days_after_the_period_end():
    end = pd.Timestamp("2020-03-31")
    assert _score(_facts(), end + timedelta(days=460))["status"] == "ok"
    r = _score(_facts(), end + timedelta(days=461))
    assert r["status"] == "stale_period" and math.isnan(r["score"]) and r["period_end"] == "2020-03-31"


# --- point in time -----------------------------------------------------------

def test_a_restatement_counts_only_from_its_filed_date():
    f = _facts()
    _pts(f, "GrossProfit").append(_dur("2020-01-01", "2020-03-31", 208.0, "2020-06-15"))
    _pts(f, "InventoryNet").append(_inst("2019-03-31", 20.0, "2020-06-15"))
    assert _score(f, "2020-06-14")["score"] == pytest.approx(TTM_SCORE)
    assert _score(f, "2020-06-15")["score"] == pytest.approx(TTM_SCORE + (100 - 10) / 2000)


def test_a_restated_fiscal_year_total_beats_the_old_quarters():
    f = _facts()
    _pts(f, "GrossProfit").append(_dur("2019-01-01", "2019-12-31", GP_FY19 - 50.0, "2020-03-10", "10-K/A"))
    r = _score(f, "2020-04-15")
    assert r["basis"] == "annual" and r["score"] == pytest.approx(FY_SCORE - 0.05)


def _perturb_after(facts, day):
    """Wreck every point filed after ``day`` and add new filings of every tag."""
    out = copy.deepcopy(facts)
    cut = pd.Timestamp(day).strftime("%Y-%m-%d")
    later = (pd.Timestamp(day) + timedelta(days=1)).strftime("%Y-%m-%d")
    for tag in cp.US_GAAP_CONCEPTS:
        pts = out["facts"]["us-gaap"].setdefault(tag, {"units": {"USD": []}})["units"]["USD"]
        for p in pts:
            if p["filed"] > cut:
                p["val"] = p["val"] * -7.0 + 1e6
        if tag in cp._FLOW_CONCEPTS:
            pts += [_dur(s, e, 9e5 + i, later) for i, (s, e, _f) in enumerate(QUARTERS)]
            pts.append(_dur("2019-01-01", "2019-12-31", 8e5, later, "10-K"))
        else:
            pts += [_inst(e, 7e5 + 1000 * i, later) for i, (e, _f) in enumerate(BALANCE_DATES)]
    return out


def _leaky(facts, day):
    """A deliberately leaky variant: reads everything ever filed."""
    return cp._choose(cp._attempts(cp._prepare(facts), date(2100, 1, 1), cp.L18Params()),
                      pd.Timestamp(day).date(), cp.L18Params())


PERTURB_DAYS = ["2018-04-01", "2019-03-29", "2020-02-14", "2020-02-15", "2020-03-31", "2020-05-01", "2020-06-30"]


@pytest.mark.parametrize("day", PERTURB_DAYS)
@pytest.mark.parametrize("drop", [(), ("InventoryNet",), ("GrossProfit",)])
def test_nothing_filed_after_the_day_changes_the_result(day, drop):
    facts = _facts(drop=drop)
    assert _same(_score(facts, day), _score(_perturb_after(facts, day), day))


def test_the_perturbation_check_catches_a_leaky_reader():
    facts = _facts()
    for day in PERTURB_DAYS:
        assert not _same(_leaky(facts, day), _leaky(_perturb_after(facts, day), day))


# --- statuses and the scorer -------------------------------------------------

def test_failed_fetch_and_no_facts_are_different():
    assert _score(None)["status"] == "fetch_failed"
    assert _score({})["status"] == "no_facts"
    assert _score({"facts": {"ifrs-full": {"GrossProfit": {"units": {"USD": _quarterly(1.0)}}}}})["status"] == "no_facts"
    assert _score(_facts(), "2018-01-31")["status"] == "no_facts"       # nothing filed yet


def test_result_shape():
    keys = {"score", "status", "period_end", "basis", "components", *cp.FLAGS}
    for r in (_score(_facts()), _score(None), _score("junk"), _score(_facts(drop=("Assets",)))):
        assert set(r) == keys and r["status"] in cp.STATUSES
        assert all(type(r[f]) is bool for f in cp.FLAGS)
        assert math.isfinite(r["score"]) == (r["status"] == "ok")


def test_a_malformed_filer_does_not_break_the_others():
    junk_rows = _facts()
    _pts(junk_rows, "GrossProfit")[:] = [None, "x", {"val": "abc"}, {"start": "bad", "end": 3, "val": 1, "filed": "?"}]
    huge = _facts()
    for p in _pts(huge, "GrossProfit"):
        p["val"] = 1.7e308
    for p in _pts(huge, "Assets"):
        p["val"] = 1e-3                     # the ratio overflows
    scorer = cp.CashProfitabilityScorer({
        "STR": "not a dict", "NS": {"facts": {"us-gaap": [1, 2]}}, "UNITS": {"facts": {"us-gaap": {"Assets": "x"}}},
        "ROWS": junk_rows, "HUGE": huge, "NONE": None, "EMPTY": {}, "GOOD": _facts()})
    members = ["GOOD", "STR", "NS", "UNITS", "ROWS", "HUGE", "NONE", "ABSENT", "EMPTY"]
    out = scorer(members, DAY, {})
    assert list(out.index) == members and list(out.columns) == ["score", "status", *cp.FLAGS]
    assert out["status"].to_dict() == {
        "GOOD": "ok", "STR": "error", "NS": "error", "UNITS": "error", "ROWS": "missing_gross_profit",
        "HUGE": "error", "NONE": "fetch_failed", "ABSENT": "fetch_failed", "EMPTY": "no_facts"}
    assert out.at["GOOD", "score"] == pytest.approx(TTM_SCORE) and out["score"].notna().sum() == 1
    assert out["score"].dtype == float and all(out[f].dtype == bool for f in cp.FLAGS)


def test_no_members_is_an_empty_frame():
    out = cp.CashProfitabilityScorer({})([], DAY, None)
    assert out.empty and list(out.columns) == ["score", "status", *cp.FLAGS]


def test_the_memo_equals_no_memo_on_a_grid_of_days():
    facts = {"A": _facts(), "B": _facts(drop=("InventoryNet",)),
             "C": _drop_points(_facts(), "AccountsReceivableNetCurrent", "2020-03-31"), "D": _facts(drop=("Assets",))}
    scorer = cp.CashProfitabilityScorer(facts)
    days = list(pd.date_range("2018-01-15", "2021-12-31", freq="17D"))
    seen = set()
    for day in days + days[::-1]:
        table = scorer(list(facts), day, {})
        for sym, f in facts.items():
            fresh = _score(f, day)
            assert _same(scorer.one(sym, day), fresh)
            assert _same(table.at[sym, "score"], table["score"].dtype.type(fresh["score"]))
            assert table.at[sym, "status"] == fresh["status"]
            seen.add(fresh["status"])
    assert {"ok", "stale_period", "no_facts", "missing_assets"} <= seen
    assert scorer.misses <= 4 * len({f for _s, _e, f in QUARTERS}) and scorer.hits > scorer.misses


def test_a_memoised_result_cannot_be_changed_by_a_caller():
    scorer = cp.CashProfitabilityScorer({"A": _facts()})
    first = scorer.one("A", DAY)
    first["components"].clear()
    assert scorer.one("A", DAY)["components"]["assets"] == 2000


# --- amendment of 2026-12-26: lines reported only once a year ------------------

def test_accrued_tagged_only_at_fiscal_year_ends_uses_the_fiscal_year_at_a_june_signal():
    """Neither end of the year to March shows the line; December 2019, inside it, does."""
    f = _facts(AccruedLiabilitiesCurrent=[_inst("2018-12-31", 8.0, "2019-02-15"),
                                          _inst("2019-12-31", 16.0, "2020-02-15")])
    r = _score(f, "2020-06-30")
    assert (r["status"], r["basis"], r["period_end"]) == ("ok", "annual", "2019-12-31")
    assert r["components"]["accrued_change"] == 8.0 and r["zero_accrued"] is False
    assert r["score"] == pytest.approx(FY_SCORE)


@pytest.mark.parametrize("end, partial", [
    ("2019-03-20", False), ("2019-03-21", True), ("2019-09-30", True), ("2020-04-10", True), ("2020-04-11", False)])
def test_an_optional_line_is_zero_only_with_no_balance_in_the_twelve_months(end, partial):
    f = _facts(InventoryNet=[_inst(end, 25.0, "2020-05-01")])
    filer = cp._prepare(f)
    value, tag, state = cp._change(filer, cp._INVENTORY, date(2020, 3, 31), date(2019, 3, 31), date(2020, 6, 30), 10)
    assert (value, tag, state) == (None, None, "one_ended" if partial else "none")


def test_a_required_line_seen_only_inside_the_year_is_an_unknown_change():
    f = _facts(
               AccountsReceivableNetCurrent=[_inst("2019-09-30", 1.0, "2019-11-01")])
    assert _score(f)["status"] == "one_ended_balance"


def test_sga_once_a_year_is_not_replaced_by_quarterly_general_and_administrative():
    annual_only = [p for p in _quarterly(40.0) if p["form"] == "10-K"]
    f = _facts(SellingGeneralAndAdministrativeExpense=annual_only, GeneralAndAdministrativeExpense=_quarterly(20.0))
    r = _score(f)
    assert (r["status"], r["basis"], r["period_end"], r["ga_only"]) == ("ok", "annual", "2019-12-31", False)
    assert r["score"] == pytest.approx(FY_SCORE)


def test_one_untagged_selling_quarter_falls_back_to_the_fiscal_year():
    selling = [p for p in _quarterly(10.0) if p["end"] != "2019-06-30"]
    f = _facts(drop=("SellingGeneralAndAdministrativeExpense",), SellingAndMarketingExpense=selling,
               GeneralAndAdministrativeExpense=_quarterly(20.0))
    r = _score(f)
    assert (r["status"], r["basis"], r["ga_only"]) == ("ok", "annual", False)
    assert r["components"]["sga"] == (14 + 15 + 16 + 17) + (24 + 25 + 26 + 27)


def test_only_figures_ending_inside_the_year_and_already_filed_bar_general_and_administrative():
    drop = ("SellingGeneralAndAdministrativeExpense",)
    old = [_dur("2018-01-01", "2018-12-31", 5.0, "2019-02-15", "10-K")]
    f = _facts(drop=drop, GeneralAndAdministrativeExpense=_quarterly(20.0), SellingExpense=old)
    assert _score(f)["ga_only"] is True      # ended before the year to 2020-03-31 began
    old.append(_dur("2019-10-01", "2019-12-31", 5.0, "2020-06-15"))
    assert _score(f, "2020-06-14")["ga_only"] is True
    assert _score(f, "2020-06-15")["status"] == "missing_sga"
    for day in ("2020-06-14", "2020-06-15"):
        assert _same(_score(f, day), _score(_perturb_after(f, day), day))


# --- only the rows the readers can use ------------------------------------------

def _messy_rows(seed):
    """Comparatives, restatements, nulls, 10-Q twelve-month points and two starts for one end."""
    rnd = random.Random(seed)
    spans = [(s, e) for s, e, _f in QUARTERS] + [("2018-01-01", "2018-12-31"), ("2019-01-01", "2019-12-31"),
                                                  ("2018-04-01", "2019-03-31"), ("2019-01-03", "2019-03-31"),
                                                  ("2019-01-01", "2019-06-30")]
    filed = [f for _s, _e, f in QUARTERS] + ["2020-06-15"]
    rows = []
    for _ in range(120):
        s, e = rnd.choice(spans)
        rows.append(_dur(s, e, rnd.choice([None, *range(1, 9)]), rnd.choice(filed), rnd.choice(["10-Q", "10-K"])))
    return rows


@pytest.mark.parametrize("seed", range(8))
def test_the_readers_answer_the_same_on_the_latest_rows_as_on_every_row(seed):
    def facts(rows):
        return {"facts": {"us-gaap": {"X": {"units": {"USD": rows}}}}}

    rows = _messy_rows(seed)
    if seed % 2:                    # one form per filing day, so rows are really dropped
        for r in rows:
            r["form"] = "10-K" if r["filed"].startswith(("2019-02", "2020-02")) else "10-Q"
    indexed = cp._index_rows(rows)
    for day in [date(2018, 1, 1) + timedelta(days=17 * i) for i in range(60)]:
        few = cp._latest_rows(indexed, day)
        assert _same(cp.edgar_ttm(facts(rows), "X", day), cp.edgar_ttm(facts(few), "X", day))
        assert _same(cp.edgar_latest_annual(facts(rows), "X", day), cp.edgar_latest_annual(facts(few), "X", day))
    if seed % 2:
        assert len(few) < sum(r["val"] is not None for r in rows)


def test_the_cached_path_equals_reading_every_row(monkeypatch):
    f = _facts(GeneralAndAdministrativeExpense=_quarterly(20.0))
    for tag in ("GrossProfit", "SellingGeneralAndAdministrativeExpense"):
        pts = _pts(f, tag)
        pts += [{**p, "filed": "2020-06-15", "val": p["val"] + 1.0} for p in pts[::2]]
    retired = _facts(Revenues=_quarterly(9.0)[:3])     # a tag that stops changing
    facts = {"A": f, "B": retired}
    days = list(pd.date_range("2018-01-15", "2021-06-30", freq="11D"))
    fast = [cp.CashProfitabilityScorer(facts).one(s, d) for d in days for s in facts]
    scorer = cp.CashProfitabilityScorer(facts)
    again = [scorer.one(s, d) for d in days for s in facts]
    filer = scorer._filers["B"]
    assert len(filer.reads) < len(filer.filed) * len(filer.flow_tags)

    def every_row(filer, tag, as_of):
        fy = cp._flow(cp.edgar_latest_annual(filer.flows, tag, as_of), tag, True)
        return cp._freshest([fy, cp._flow(cp.edgar_ttm(filer.flows, tag, as_of)[0], tag, False)]), fy

    monkeypatch.setattr(cp, "_tag_flows", every_row)
    plain = [cp.CashProfitabilityScorer(facts).one(s, d) for d in days for s in facts]
    assert _same(fast, plain) and _same(again, plain)


def test_last_years_sga_of_a_52_week_filer_does_not_bar_this_years_ga_alone():
    """The 2022 year ends on 2022-12-31, one day after 2023-12-30 less a year, yet before the 2023 year starts."""
    def flow(start, end, val, filed):
        return {"units": {"USD": [_dur(start, end, val, filed, "10-K")]}}

    def bal(old, new):
        return {"units": {"USD": [_inst("2022-12-31", old, "2023-02-20"), _inst("2023-12-30", new, "2024-02-20")]}}

    tags = {"GrossProfit": flow("2023-01-01", "2023-12-30", 100.0, "2024-02-20"),
            "GeneralAndAdministrativeExpense": flow("2023-01-01", "2023-12-30", 20.0, "2024-02-20"),
            "SellingGeneralAndAdministrativeExpense": flow("2022-01-02", "2022-12-31", 30.0, "2023-02-20"),
            **{t: bal(50.0, 55.0) for t in ("Assets", "AccountsReceivableNetCurrent", "AccountsPayableCurrent")}}
    out = _score({"facts": {"us-gaap": tags}}, day="2024-03-28")
    assert out["status"] == "ok" and out["ga_only"]
    assert out["score"] == pytest.approx(80.0 / 55.0)


def test_an_unreadable_filer_is_named_in_the_log_once(caplog):
    from validation.lab_cash_profitability import CashProfitabilityScorer

    scorer = CashProfitabilityScorer({"BAD": {"facts": {"us-gaap": [1]}}})
    for day in ("2020-03-31", "2020-06-30"):
        assert scorer(["BAD"], day)["status"].tolist() == ["error"]
    assert [r.getMessage().split(" could")[0] for r in caplog.records] == ["L18: BAD"]


# --- more gross-profit labels (dated note, 2026-12-26) -----------------------

GOODS, SERVICES = "CostOfGoodsSold", "CostOfServices"
EX_DDA = "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization"
CLAIMS = "PolicyholderBenefitsAndClaimsIncurredNet"


def _labels(total=240.0, **tags):
    """No gross-profit tag; revenue and cost only under the given labels. Total costs are 240 a quarter: a
    cost of 200 plus SG&A of 40."""
    if total is not None:
        tags["CostsAndExpenses"] = total
    f = _facts(drop=("GrossProfit",), **{t: _quarterly(v) for t, v in tags.items()})
    return f


def _expect(gross_quarter):
    return pytest.approx(TTM_SCORE + (4 * gross_quarter - GP_TTM) / 2000)


@pytest.mark.parametrize("tags", [
    {"Revenues": 300.0, GOODS: 200.0},
    {"Revenues": 300.0, "CostOfGoodsSoldExcludingDepreciationDepletionAndAmortization": 200.0},
    {"Revenues": 300.0, EX_DDA: 200.0},
    {"RevenueFromContractWithCustomerIncludingAssessedTax": 300.0, "CostOfRevenue": 200.0},
    {"SalesRevenueGoodsNet": 300.0, GOODS: 200.0},
])
def test_each_new_label_gives_revenue_minus_cost_and_is_flagged(tags):
    r = _score(_labels(**tags))
    assert r["status"] == "ok" and r["more_labels"]
    assert r["score"] == _expect(100.0)


def test_goods_and_services_are_added_on_both_sides():
    # Each quarter i adds i to every line, so 180 + 120 - 130 - 70 keeps a constant 100.
    r = _score(_labels(SalesRevenueGoodsNet=180.0, SalesRevenueServicesNet=120.0, **{GOODS: 130.0, SERVICES: 70.0}))
    assert r["score"] == _expect(100.0)


@pytest.mark.parametrize("tags", [
    {"Revenues": 300.0, SERVICES: 200.0},                                      # a services cost alone
    {"Revenues": 300.0, GOODS: 200.0, "SalesRevenueServicesNet": 50.0},        # services sold, their cost unknown
    {"SalesRevenueGoodsNet": 250.0, "SalesRevenueServicesNet": 50.0, GOODS: 200.0},
    {"Revenues": 300.0, GOODS: 20.0, CLAIMS: 180.0},                           # an insurer's pharmacy line
    {"Revenues": 300.0, EX_DDA: 20.0, CLAIMS: 180.0},
])
def test_a_partial_cost_line_is_never_taken_for_the_whole(tags):
    r = _score(_labels(total=30.0, **tags))      # the cost check alone would let every one through
    assert r["status"] == "missing_gross_profit" and math.isnan(r["score"]) and not r["more_labels"]


@pytest.mark.parametrize("SERVICES", ["CostOfServices", "CostOfServicesExcludingDepreciationDepletionAndAmortization"])
def test_a_yearly_services_cost_bars_the_goods_cost_alone_for_later_quarters(SERVICES):
    f = _labels(Revenues=300.0, **{GOODS: 200.0})
    f["facts"]["us-gaap"][SERVICES] = {"units": {"USD": [
        _dur("2019-01-01", "2019-12-31", 40.0, "2020-02-15", "10-K")]}}
    r = _score(f)       # the twelve months to March 2020 fail; the fiscal year has both
    assert (r["status"], r["basis"], r["period_end"]) == ("ok", "annual", "2019-12-31")
    assert r["components"]["gross_profit"] == pytest.approx(4 * 100.0 - 40.0)


@pytest.mark.parametrize("start, end, barred", [
    ("2020-04-01", "2020-04-30", False),      # after the twelve months to March 2020
    ("2018-04-03", "2019-04-03", False),      # the year before, ending inside the one-week margin
    ("2019-01-01", "2019-12-31", True),
])
def test_only_a_services_figure_inside_the_twelve_months_bars_a_goods_cost(start, end, barred):
    f = _labels(Revenues=300.0, **{GOODS: 200.0})
    f["facts"]["us-gaap"][SERVICES] = {"units": {"USD": [_dur(start, end, 40.0, "2020-05-05", "10-Q")]}}
    r = _score(f)
    assert ((r["status"], r["basis"]) == ("ok", "ttm")) is not barred


def test_new_labels_are_never_combined_with_g_and_a_alone():
    f = _labels(Revenues=300.0, **{GOODS: 200.0, "GeneralAndAdministrativeExpense": 10.0})
    del f["facts"]["us-gaap"]["SellingGeneralAndAdministrativeExpense"]
    assert _score(f)["status"] == "missing_gross_profit"
    f["facts"]["us-gaap"]["CostOfRevenue"] = {"units": {"USD": _quarterly(200.0)}}
    r = _score(f)       # a registered cost label still works with it
    assert r["status"] == "ok" and r["ga_only"] and not r["more_labels"]


def test_registered_labels_keep_their_score_even_when_a_new_label_is_fresher():
    base = _facts()
    more = _facts(Revenues=_quarterly(300.0), CostsAndExpenses=_quarterly(240.0), **{GOODS: _quarterly(200.0)})
    assert _same(_score(more), _score(base))
    # The registered cost line only once a year, a new one every quarter.
    yearly = _labels(Revenues=300.0, **{GOODS: 200.0})
    yearly["facts"]["us-gaap"]["CostOfRevenue"] = {"units": {"USD": [
        p for p in _quarterly(210.0) if p["form"] == "10-K"]}}
    r = _score(yearly)
    assert (r["status"], r["basis"], r["more_labels"]) == ("ok", "annual", False)
    del yearly["facts"]["us-gaap"][GOODS]
    assert _same(_score(yearly), r)


def test_a_new_label_takes_over_only_once_the_registered_figures_are_too_old():
    f = _labels(Revenues=300.0, **{GOODS: 200.0})
    f["facts"]["us-gaap"]["CostOfRevenue"] = {"units": {"USD": [
        p for p in _quarterly(210.0) if p["end"] == "2018-12-31" and p["form"] == "10-K"]}}
    r = _score(f)
    assert r["status"] == "ok" and r["more_labels"] and r["period_end"] == "2020-03-31"


def test_a_name_nothing_ranks_keeps_the_registered_reason():
    f = _drop_points(_labels(Revenues=300.0, **{GOODS: 200.0}), "AccountsPayableCurrent", "2019-03-31", "2018-12-31")
    assert _score(f)["status"] == "missing_gross_profit"
    late = _labels(Revenues=300.0, **{GOODS: 200.0})
    assert _score(late, day="2021-12-31")["status"] == "missing_gross_profit"      # not stale_period


@pytest.mark.parametrize("total, ok", [(240.0, True), (260.0, True), (280.0, False), (None, False)])
def test_the_costs_must_explain_ninety_percent_of_the_total(total, ok):
    # 240 a quarter is explained: over 0.9 x 260 = 234, under 0.9 x 280 = 252 (the quarterly steps are small).
    r = _score(_labels(total=total, Revenues=300.0, **{GOODS: 200.0}))
    assert (r["status"] == "ok") is ok and r["more_labels"] is ok


def test_operating_income_gives_the_total_when_costs_and_expenses_is_not_tagged():
    good = _labels(total=None, Revenues=300.0, OperatingIncomeLoss=55.0, **{GOODS: 200.0})
    assert _score(good)["score"] == _expect(100.0)
    partial = _labels(total=None, Revenues=300.0, OperatingIncomeLoss=10.0, **{GOODS: 200.0})
    assert _score(partial)["status"] == "missing_gross_profit"
    # Where both exist, both must hold.
    both = _labels(total=240.0, Revenues=300.0, OperatingIncomeLoss=10.0, **{GOODS: 200.0})
    assert _score(both)["status"] == "missing_gross_profit"


@pytest.mark.parametrize("dep", ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
                                 "DepreciationAmortizationAndAccretionNet"])
def test_research_and_depreciation_count_in_the_check_but_never_in_the_score(dep):
    assert _score(_labels(total=300.0, Revenues=300.0, **{GOODS: 200.0}))["status"] == "missing_gross_profit"
    r = _score(_labels(total=300.0, Revenues=300.0, ResearchAndDevelopmentExpense=60.0, **{GOODS: 200.0}))
    assert r["score"] == _expect(100.0)
    r = _score(_labels(total=300.0, Revenues=300.0, **{EX_DDA: 200.0, dep: 60.0}))
    assert r["score"] == _expect(100.0)
    # Depreciation is added only where the cost label leaves it out.
    r = _score(_labels(total=300.0, Revenues=300.0, **{GOODS: 200.0, dep: 60.0}))
    assert r["status"] == "missing_gross_profit"


@pytest.mark.parametrize("tags", [
    {"Revenues": 300.0, GOODS: 80.0, "MarketingExpense": 6.0, "GeneralAndAdministrativeExpense": 20.0},  # food only
    {"Revenues": 300.0, EX_DDA: 120.0, SERVICES: 80.0},
    {"RevenueFromContractWithCustomerIncludingAssessedTax": 380.0, GOODS: 150.0, "OperatingIncomeLoss": 60.0},
    {"Revenues": 300.0, GOODS: 20.0, "PolicyholderBenefitsAndClaimsIncurredHealthCare": 180.0},
])
def test_partial_lines_the_named_guards_miss_do_not_add_up(tags):
    f = _labels(**tags)
    if "MarketingExpense" in tags:
        del f["facts"]["us-gaap"]["SellingGeneralAndAdministrativeExpense"]
    assert _score(f)["status"] == "missing_gross_profit"


def test_a_new_label_filed_later_changes_no_earlier_answer():
    f = _labels(Revenues=300.0, **{GOODS: 200.0})
    before = _score(f)
    for tag, val in ((SERVICES, 90.0), (CLAIMS, 90.0), (EX_DDA, 1.0)):
        f["facts"]["us-gaap"][tag] = {"units": {"USD": [
            _dur("2019-04-01", "2020-03-31", val, "2030-01-01", "10-K")]}}
    assert _same(_score(f), before)
