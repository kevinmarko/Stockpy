"""Tests for validation/lab_value.py: paper lab L8's earnings yield from
point-in-time EDGAR facts and its coverage-only pass. Hand-built
``companyfacts`` dicts and synthetic bars only; no network, no database."""
from __future__ import annotations

import copy
import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_quality
from validation import lab_value as lv

DAY = pd.Timestamp("2020-06-30")
CAL = pd.bdate_range("2019-06-03", "2021-12-31")


def _annual(year, val, filed, concept="NetIncomeLoss"):
    return concept, {"start": f"{year}-01-01", "end": f"{year}-12-31", "val": val, "filed": filed,
                     "form": "10-K", "accn": f"ni-{year}-{filed}"}


def _shares(end, val, filed, accn=None):
    return {"end": end, "val": val, "filed": filed, "form": "10-K", "accn": accn or f"sh-{filed}"}


BASIC = "WeightedAverageNumberOfSharesOutstandingBasic"


def _avg(end, val, filed, start=None):
    """An average share count over the year to ``end``, as filed."""
    start = start or (pd.Timestamp(end) - pd.Timedelta(days=364)).strftime("%Y-%m-%d")
    return {"start": start, "end": end, "val": val, "filed": filed, "form": "10-K", "accn": f"av-{filed}"}


def _add_avg(facts, points, concept=BASIC):
    facts["facts"].setdefault("us-gaap", {}).setdefault(concept, {"units": {"shares": []}})["units"][
        "shares"].extend(points)
    return facts


def _facts(ni=(), dei=(), gaap_shares=(), ns="us-gaap", averages=True):
    """``averages``: each share point's filing also reports an average equal to
    the count, so the share check passes unless a test says otherwise."""
    facts = {"facts": {}}
    for concept, pt in ni:
        facts["facts"].setdefault(ns, {}).setdefault(concept, {"units": {"USD": []}})["units"]["USD"].append(pt)
    if dei:
        facts["facts"]["dei"] = {"EntityCommonStockSharesOutstanding": {"units": {"shares": list(dei)}}}
    if gaap_shares:
        facts["facts"].setdefault("us-gaap", {})["CommonStockSharesOutstanding"] = {
            "units": {"shares": list(gaap_shares)}}
    if averages and (dei or gaap_shares):
        _add_avg(facts, [_avg(p["end"], p["val"], p["filed"]) for p in list(dei) + list(gaap_shares) if p["val"]])
    return facts


def _base_facts(ni_val=1_000_000.0):
    return _facts(ni=[_annual(2019, ni_val, "2020-02-14")],
                  dei=[_shares("2020-02-01", 1_000_000.0, "2020-02-14")])


def _bars(price=50.0, split_on=None, ratio=0.5):
    adj = pd.Series(price, index=CAL, dtype=float)
    raw = adj.copy()
    if split_on is not None:
        raw.loc[pd.Timestamp(split_on):] *= ratio
    splits = lab_quality.split_index(raw.to_frame("X"), adj.to_frame("X"))["X"]
    return raw, adj, splits


def _ep(facts, day=DAY, **bars):
    raw, _adj, splits = _bars(**bars)
    return lv.earnings_yield_asof(facts, raw, splits, day)


# --- E/P ---------------------------------------------------------------------

def test_earnings_yield_is_ttm_net_income_over_shares_times_the_as_traded_close():
    r = _ep(_base_facts())
    assert r["status"] == "ok"
    assert r["ep"] == pytest.approx(1_000_000.0 / (1_000_000.0 * 50.0))
    assert r["split_factor"] == pytest.approx(1.0)
    assert r["net_income_filed"] == "2020-02-14" and r["shares_filed"] == "2020-02-14"


def test_a_negative_earner_has_a_negative_ep_and_is_still_ok():
    r = _ep(_base_facts(ni_val=-2_000_000.0))
    assert r["status"] == "ok" and r["ep"] == pytest.approx(-0.04)


def test_missing_shares_is_missing_never_zero_shares():
    facts = _facts(ni=[_annual(2019, 1e6, "2020-02-14")])  # no dei, no us-gaap count
    r = _ep(facts)
    assert r["status"] == "no_shares" and math.isnan(r["ep"]) and r["shares"] is None
    # extract_shares' 0.0 for a reported zero is missing too, never a divisor.
    zero = _facts(ni=[_annual(2019, 1e6, "2020-02-14")], dei=[_shares("2020-02-01", 0.0, "2020-02-14")])
    assert _ep(zero)["status"] == "no_shares"


def test_the_us_gaap_share_count_is_the_fallback():
    facts = _facts(ni=[_annual(2019, 1e6, "2020-02-14")],
                   gaap_shares=[_shares("2019-12-31", 2_000_000.0, "2020-02-14")])
    r = _ep(facts)
    assert r["status"] == "ok" and r["ep"] == pytest.approx(1e6 / (2e6 * 50.0))


def test_a_stale_filing_is_missing():
    # Net income filed 2020-02-14 is more than 400 days old by 2021-04-01.
    facts = copy.deepcopy(_base_facts())
    facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"].append(
        _shares("2021-02-01", 1e6, "2021-02-12"))
    assert _ep(facts, day=pd.Timestamp("2021-04-01"))["status"] == "stale_net_income"
    # 400 days exactly is still fresh (2020-02-13 + 400 days is a Friday), 403 is not.
    edge = _facts(ni=[_annual(2019, 1e6, "2020-02-13")], dei=[_shares("2021-02-01", 1e6, "2021-02-12")])
    assert _ep(edge, day=pd.Timestamp("2020-02-13") + pd.Timedelta(days=400))["status"] == "ok"
    assert _ep(edge, day=pd.Timestamp("2020-02-13") + pd.Timedelta(days=403))["status"] == "stale_net_income"
    # Fresh net income but an old share count.
    old_sh = _facts(ni=[_annual(2019, 1e6, "2020-02-14")], dei=[_shares("2018-12-01", 1e6, "2019-01-10")])
    assert _ep(old_sh, day=pd.Timestamp("2020-03-31"))["status"] == "stale_shares"


def test_a_split_after_the_filing_scales_the_share_count():
    # 2-for-1 on 2020-05-01, after the 2020-02-14 filing: the count is doubled
    # and the as-traded price halved, so the market value and E/P are unchanged.
    r = _ep(_base_facts(), split_on="2020-05-01")
    assert r["status"] == "ok"
    assert r["split_factor"] == pytest.approx(2.0) and r["price"] == pytest.approx(25.0)
    assert r["ep"] == pytest.approx(0.02)
    # A split before the filing is already in the filed count: no scaling.
    before = _ep(_base_facts(), split_on="2020-01-15")
    assert before["split_factor"] == pytest.approx(1.0) and before["ep"] == pytest.approx(0.04)
    # A split after the signal day does not touch that day.
    later = _ep(_base_facts(), split_on="2020-08-03")
    assert later["split_factor"] == pytest.approx(1.0) and later["ep"] == pytest.approx(0.02)


def test_no_price_on_the_signal_day_is_not_carried():
    raw, _adj, splits = _bars()
    raw.loc[DAY] = np.nan
    assert lv.earnings_yield_asof(_base_facts(), raw, splits, DAY)["status"] == "no_price"


def test_a_filing_before_the_first_bar_has_no_split_data():
    facts = _facts(ni=[_annual(2018, 1e6, "2019-05-01")], dei=[_shares("2019-04-15", 1e6, "2019-05-01")])
    assert _ep(facts, day=pd.Timestamp("2019-09-30"))["status"] == "no_split_data"


def test_multi_class_filers_are_not_ranked():
    facts = _facts(ni=[_annual(2019, 1e6, "2020-02-14")],
                   dei=[_shares("2020-02-01", 300_000.0, "2020-02-14", accn="a1"),
                        _shares("2020-02-01", 700_000.0, "2020-02-14", accn="a1")])
    assert _ep(facts)["status"] == "multi_class"
    # The same count twice in ONE filing: edgar_shares sums the two records (two
    # classes of 1M, or a doubled count), so it is multi-class and unmeasured,
    # never a single class at twice its count (batch review 30 br019, 2026-12-20).
    one = _facts(ni=[_annual(2019, 1e6, "2020-02-14")],
                 dei=[_shares("2020-02-01", 1e6, "2020-02-14", accn="a1"),
                      _shares("2020-02-01", 1e6, "2020-02-14", accn="a1")])
    assert _ep(one)["status"] == "multi_class"
    # Two counts for the same date in different filings: one class each time.
    two_filings = _facts(ni=[_annual(2019, 1e6, "2020-02-14")],
                         dei=[_shares("2020-02-01", 1e6, "2020-02-10", accn="a1"),
                              _shares("2020-02-01", 1.1e6, "2020-02-14", accn="a2")])
    assert _ep(two_filings)["status"] == "ok"


def test_ifrs_filers_without_a_dei_count_are_not_ranked():
    ifrs_ni = [_annual(2019, 1e6, "2020-04-20", concept="ProfitLoss")]
    no_dei = _facts(ni=ifrs_ni, gaap_shares=[_shares("2019-12-31", 1e6, "2020-04-20")], ns="ifrs-full")
    assert _ep(no_dei)["status"] == "ifrs_no_dei_shares"
    with_dei = _facts(ni=ifrs_ni, dei=[_shares("2020-03-31", 1e6, "2020-04-20")], ns="ifrs-full")
    r = _ep(with_dei)
    assert r["status"] == "ok" and r["ep"] == pytest.approx(0.02)


def test_profit_loss_is_the_fallback_and_a_tie_goes_to_net_income_loss():
    only_pl = _facts(ni=[_annual(2019, 3e6, "2020-02-14", concept="ProfitLoss")],
                     dei=[_shares("2020-02-01", 1e6, "2020-02-14")])
    assert _ep(only_pl)["ep"] == pytest.approx(3e6 / 5e7)
    both = _facts(ni=[_annual(2019, 1e6, "2020-02-14"), _annual(2019, 3e6, "2020-02-14", concept="ProfitLoss")],
                  dei=[_shares("2020-02-01", 1e6, "2020-02-14")])
    assert _ep(both)["ep"] == pytest.approx(1e6 / 5e7)
    # NetIncomeLoss stopped being tagged after 2018: the later ProfitLoss year is used.
    switched = _facts(ni=[_annual(2018, 1e6, "2019-02-14"), _annual(2019, 4e6, "2020-02-14", concept="ProfitLoss")],
                      dei=[_shares("2020-02-01", 1e6, "2020-02-14")])
    assert _ep(switched)["ep"] == pytest.approx(4e6 / 5e7)


def test_no_facts_and_no_net_income():
    assert _ep({})["status"] == "no_facts"
    assert _ep(None)["status"] == "no_facts"
    assert _ep(_facts(dei=[_shares("2020-02-01", 1e6, "2020-02-14")]))["status"] == "no_net_income"


def test_trim_keeps_only_the_concepts_l8_reads():
    full = _base_facts()
    full["facts"]["us-gaap"]["Assets"] = {"units": {"USD": [{"end": "2019-12-31", "val": 1, "filed": "2020-02-14"}]}}
    full["facts"]["srt"] = {"Other": {}}
    trimmed = lv.trim_companyfacts(full)
    assert set(trimmed["facts"]) == {"us-gaap", "dei"}
    assert set(trimmed["facts"]["us-gaap"]) == {"NetIncomeLoss", BASIC}
    assert lv.trim_companyfacts({}) == {} and lv.trim_companyfacts(None) == {}
    assert _ep(trimmed) == _ep(full)


# --- filed-date lookahead -------------------------------------------------------

def _future_facts():
    """Everything a later day could know: a new fiscal year, a restatement
    of the one in use, and a new share count, all filed after DAY."""
    f = copy.deepcopy(_base_facts())
    ni = f["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]
    ni.append({"start": "2020-01-01", "end": "2020-12-31", "val": 9e9, "filed": "2020-07-01", "form": "10-K"})
    ni.append({"start": "2019-01-01", "end": "2019-12-31", "val": -7e7, "filed": "2020-07-15", "form": "10-K/A"})
    f["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"].append(
        _shares("2020-07-20", 5e9, "2020-07-21"))
    _add_avg(f, [_avg("2020-07-20", 5e9, "2020-07-21")])
    return f


def _changes_when_the_future_is_filed(fn) -> bool:
    raw, _adj, splits = _bars()
    base = fn(_base_facts(), raw, splits, DAY)
    # A later split and later prices too.
    raw2, _a, splits2 = _bars(split_on="2020-08-03")
    raw2.loc[pd.Timestamp("2020-07-01"):] *= 3.0
    later = fn(_future_facts(), raw2, splits2, DAY)
    return not (base["status"] == later["status"] == "ok" and base["ep"] == later["ep"])


def test_a_filing_dated_after_the_signal_day_never_changes_that_day():
    assert not _changes_when_the_future_is_filed(lv.earnings_yield_asof)
    # The same facts do move a later day (the perturbation is not a no-op).
    raw, _adj, splits = _bars()
    assert lv.earnings_yield_asof(_future_facts(), raw, splits, pd.Timestamp("2020-08-31"))["ep"] != \
        lv.earnings_yield_asof(_base_facts(), raw, splits, pd.Timestamp("2020-08-31"))["ep"]


@pytest.mark.parametrize("target", ["ttm_net_income", "share_count_one_filing"])
def test_the_lookahead_check_catches_a_planted_peek(monkeypatch, target):
    real = getattr(lv, target)

    def peek(facts, as_of, *a, **k):
        return real(facts, as_of + pd.Timedelta(days=60).to_pytimedelta(), *a, **k)

    monkeypatch.setattr(lv, target, peek)
    assert _changes_when_the_future_is_filed(lv.earnings_yield_asof)


# --- coverage ------------------------------------------------------------------------

def _groups(sector_by):
    by = {}
    for t, s in sector_by.items():
        if s:
            by.setdefault(s, []).append(t)
    return {s: m for s, m in by.items() if len(m) >= 2}


def test_coverage_counts_each_status_and_ranks_only_names_in_a_peer_group():
    cal = CAL
    names = ["OK1", "OK2", "NEG", "MC", "IFRS", "NOSH", "NOSEC"]
    adj = pd.DataFrame(50.0, index=cal, columns=names)
    raw = adj.copy()
    base = _base_facts()
    facts = {
        "OK1": base, "OK2": base, "NEG": _base_facts(ni_val=-1e6), "NOSEC": base,
        "MC": _facts(ni=[_annual(2019, 1e6, "2020-02-14")],
                     dei=[_shares("2020-02-01", 1.0, "2020-02-14", "x"), _shares("2020-02-01", 2.0, "2020-02-14", "x")]),
        "IFRS": _facts(ni=[_annual(2019, 1e6, "2020-04-20", concept="ProfitLoss")], ns="ifrs-full"),
        "NOSH": _facts(ni=[_annual(2019, 1e6, "2020-02-14")]),
    }
    sector_of = {"OK1": "Tech", "OK2": "Tech", "NEG": "Tech", "MC": "Tech", "IFRS": "Energy",
                 "NOSH": "Energy", "NOSEC": None}
    universe = {DAY: tuple(names), pd.Timestamp("2020-09-30"): tuple(names)}
    rows = lv.l8_coverage(raw, adj, universe, facts, sector_of, peer_groups_fn=_groups)
    r = rows[0]
    assert r["members"] == 7 and r["ok"] == 4 and r["ranked"] == 3 and r["negative_ep"] == 1
    assert r["multi_class"] == 1 and r["ifrs_no_dei_shares"] == 1 and r["no_shares"] == 1
    assert sum(r[s] for s in lv.STATUSES) == r["members"]
    assert r["with_sector"] == 6
    assert r["multi_class_names"] == ["MC"] and r["ifrs_no_dei_names"] == ["IFRS"]
    assert r["by_sector"]["Tech"] == {"members": 4, "ranked": 3, "multi_class": 1, "ifrs_no_dei_shares": 0}
    assert r["by_sector"]["(no label)"]["ranked"] == 0

    year = lv.coverage_by_year(rows)
    assert len(year) == 1 and year[0]["year"] == 2020 and year[0]["rebalances"] == 2
    assert year[0]["ranked"] == pytest.approx(3 / 7)
    assert year[0]["multi_class_names"] == 1 and year[0]["ifrs_no_dei_names"] == 1
    sec = {s["sector"]: s for s in lv.coverage_by_sector(rows)}
    assert sec["Tech"]["member_rebalances"] == 8 and sec["Tech"]["ranked"] == pytest.approx(0.75)
    assert sec["Energy"]["ifrs_no_dei_shares"] == 2
    assert lv.coverage_by_year([]) == []


def test_a_filer_that_raises_is_counted_not_fatal(monkeypatch):
    def boom(*a, **k):
        raise ValueError("bad XBRL")

    monkeypatch.setattr(lv, "earnings_yield_asof", boom)
    frame = lv.value_inputs_asof({"A": _base_facts()}, pd.DataFrame({"A": [50.0]}, index=[DAY]),
                                 pd.DataFrame({"A": [1.0]}, index=[DAY]), ["A"], DAY)
    assert frame.loc["A", "status"] == "error" and math.isnan(frame.loc["A", "ep"])


# --- one filing for the count and its dates (batch review 30 br016, 2026-12-20) ---

def test_br016_l8_takes_the_share_count_and_its_filed_date_from_one_filing():
    # A 10-K/A filed 2020-03-10 carries an older cover date than the 10-K filed
    # 2020-02-14. The count edgar_shares picks (the amendment's) must come with
    # the amendment's filed date, which is what the age and split checks read.
    facts = _facts(ni=[_annual(2019, 1e6, "2020-02-14")],
                   dei=[_shares("2020-02-01", 1.1e6, "2020-02-14", accn="k"),
                        _shares("2019-02-01", 1.0e6, "2020-03-10", accn="amend")])
    sc = lv.share_count_one_filing(facts, pd.Timestamp("2020-06-30").date())
    assert (sc["value"], sc["filed"], sc["cover"]) == (pytest.approx(1.0e6), "2020-03-10", "2019-02-01")
    r = _ep(facts)
    assert r["shares"] == pytest.approx(1.0e6) and r["shares_filed"] == "2020-03-10"


def test_a_split_between_the_cover_date_and_the_filing_scales_the_count():
    # 2-for-1 on 2020-02-07: after the count's cover date (2020-02-01), before its
    # filing (2020-02-14). The count is in pre-split units, so it is doubled to
    # the signal day's units and the market value is unchanged (dated note of
    # 2026-12-20). From the filed date the split would have been missed: E/P x2.
    r = _ep(_base_facts(), split_on="2020-02-07")
    assert r["status"] == "ok" and r["shares_cover"] == "2020-02-01"
    assert r["split_factor"] == pytest.approx(2.0) and r["price"] == pytest.approx(25.0)
    assert r["ep"] == pytest.approx(0.02)


# --- a cover date after the filed date is capped at the filed date (batch review 31) ---

def test_a_dei_cover_date_after_its_filed_date_is_capped_at_the_filed_date():
    facts = _facts(dei=[_shares("2020-03-01", 1.0e6, "2020-02-14")])
    sc = lv.share_count_one_filing(facts, DAY.date())
    assert sc["namespace"] == "dei" and sc["filed"] == "2020-02-14"
    assert sc["cover"] == "2020-02-14"


def test_a_us_gaap_cover_date_after_its_filed_date_is_capped_at_the_filed_date():
    facts = _facts(gaap_shares=[_shares("2020-03-01", 1.0e6, "2020-02-14")])
    sc = lv.share_count_one_filing(facts, DAY.date())
    assert sc["namespace"] == "us-gaap" and sc["filed"] == "2020-02-14"
    assert sc["cover"] == "2020-02-14"


def test_a_normal_cover_date_is_kept():
    sc = lv.share_count_one_filing(_base_facts(), DAY.date())
    assert (sc["filed"], sc["cover"]) == ("2020-02-14", "2020-02-01")


# --- the share check (study file, dated note of 2026-12-22) --------------------

def _one_filing(count=1e6, average=1e6, filed="2020-02-14", end="2019-12-31", concept=BASIC):
    facts = _facts(ni=[_annual(2019, 1e6, "2020-02-14")], dei=[_shares("2020-02-01", count, filed)], averages=False)
    if average is not None:
        _add_avg(facts, [_avg(end, average, filed)], concept=concept)
    return facts


def _check(facts, day=DAY):
    shares = lv.share_count_one_filing(facts, day.date())
    return lv.share_count_check(facts, shares)


@pytest.mark.parametrize("average, status", [
    (1e6, "ok"), (1.2e6, "ok"), (8.1e5, "ok"), (1.25e6, "ok"), (8e5, "ok"),
    (1.3e6, "share_mismatch"), (7.6e5, "share_mismatch"), (2e6, "share_mismatch"), (5e5, "share_mismatch"),
])
def test_the_count_must_be_within_a_factor_of_1_25_of_the_filings_average(average, status):
    r = _ep(_one_filing(average=average))
    assert r["status"] == status and math.isnan(r["ep"]) == (status != "ok")
    assert r["share_ratio"] == pytest.approx(1e6 / average) and r["share_excused"] is False


def test_a_filing_with_no_average_of_its_own_fails_closed():
    assert _ep(_one_filing(average=None))["status"] == "no_share_check"
    # An average that exists only in another filing is not used.
    other = _one_filing(average=None)
    _add_avg(other, [_avg("2018-12-31", 1e6, "2019-02-14")])
    assert _ep(other)["status"] == "no_share_check"


def test_the_closest_of_several_average_concepts_is_used():
    facts = _one_filing(average=3e6)
    _add_avg(facts, [_avg("2019-12-31", 1.1e6, "2020-02-14")],
             concept="WeightedAverageNumberOfDilutedSharesOutstanding")
    r = _ep(facts)
    assert r["status"] == "ok" and r["share_ratio"] == pytest.approx(1 / 1.1)


def test_limited_partnership_units_count_as_an_average():
    r = _ep(_one_filing(concept="WeightedAverageLimitedPartnershipUnitsOutstanding"))
    assert r["status"] == "ok"


def test_the_latest_period_and_then_the_shortest_one_is_read():
    facts = _facts(averages=False, dei=[_shares("2020-02-01", 1e6, "2020-02-14")])
    _add_avg(facts, [_avg("2018-12-31", 9e6, "2020-02-14"),                        # the prior year's column
                     _avg("2019-12-31", 8e6, "2020-02-14", start="2019-01-01"),   # the full year
                     _avg("2019-12-31", 1e6, "2020-02-14", start="2019-10-01")])  # the fourth quarter
    assert lv.average_shares_in_filing(facts, "2020-02-14") == [1e6]


def _history(current_average, *, count=1e6, prior_count=1e6, prior_average=1e6):
    """Three earlier 10-Ks and the current one. The current filing's average is
    ``current_average``."""
    dei = [_shares(f"{y + 1}-02-01", prior_count, f"{y + 1}-02-14") for y in range(2016, 2019)]
    dei.append(_shares("2020-02-01", count, "2020-02-14"))
    facts = _facts(ni=[_annual(2019, 1e6, "2020-02-14")], dei=dei, averages=False)
    _add_avg(facts, [_avg(f"{y}-12-31", prior_average, f"{y + 1}-02-14") for y in range(2016, 2019)])
    _add_avg(facts, [_avg("2019-12-31", current_average, "2020-02-14")])
    return facts


@pytest.mark.parametrize("scale", [1e-6, 1e-3, 1e3, 1e6])
def test_a_mis_scaled_average_is_excused_when_the_count_matches_the_filers_history(scale):
    r = _ep(_history(1e6 * scale))
    assert r["status"] == "ok" and r["share_excused"] is True
    assert r["ep"] == pytest.approx(0.02)


def test_the_excuse_needs_a_count_that_matches_the_history():
    # The count itself is 1000 times the earlier ones: a unit error in the
    # count, not in the average.
    r = _ep(_history(1e6, count=1e9))
    assert r["status"] == "share_mismatch" and r["share_excused"] is False


def test_a_factor_that_is_not_a_unit_scale_is_never_excused():
    assert _ep(_history(2e6))["status"] == "share_mismatch"


def test_without_a_directly_passing_earlier_filing_nothing_is_excused():
    # No earlier filing at all.
    assert _ep(_one_filing(average=1e9))["status"] == "share_mismatch"
    # Every earlier filing has the same scale error, so none passes directly.
    assert _ep(_history(1e9, prior_average=1e9))["status"] == "share_mismatch"


def _leaky_averages(facts, filed):
    """A deliberately wrong reader: it takes the average from ANY filing."""
    out = []
    for p in facts["facts"]["us-gaap"][BASIC]["units"]["shares"]:
        out.append(float(p["val"]))
    return out


def _share_check_changes_when_later_averages_are_filed() -> bool:
    facts = _one_filing(average=2e6)                       # share_mismatch on DAY
    later = copy.deepcopy(facts)
    _add_avg(later, [_avg("2020-06-30", 1e6, "2020-08-14")])   # a matching average, filed after DAY
    return _ep(facts)["status"] != _ep(later)["status"]


def test_an_average_filed_later_never_changes_the_signal_days_check(monkeypatch):
    assert not _share_check_changes_when_later_averages_are_filed()
    monkeypatch.setattr(lv, "average_shares_in_filing", _leaky_averages)
    assert _share_check_changes_when_later_averages_are_filed()   # the test can see a leak
