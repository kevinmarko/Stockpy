"""Tests for validation/lab_issuance.py: paper lab L11's net share issuance from
point-in-time EDGAR share counts, its coverage-only pass and the study file's
STOP rule. Hand-built ``companyfacts`` dicts and synthetic bars only; no
network, no database, and no return is computed anywhere."""
from __future__ import annotations

import copy
import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_issuance as li
from validation import lab_quality

DAY = pd.Timestamp("2020-06-30")
CAL = pd.bdate_range("2018-06-01", "2021-12-31")


def _pt(end, val, filed, accn=None):
    return {"end": end, "val": val, "filed": filed, "form": "10-K", "accn": accn or f"sh-{filed}"}


def _facts(dei=(), gaap=()):
    facts = {"facts": {}}
    if dei:
        facts["facts"]["dei"] = {"EntityCommonStockSharesOutstanding": {"units": {"shares": list(dei)}}}
    if gaap:
        facts["facts"]["us-gaap"] = {"CommonStockSharesOutstanding": {"units": {"shares": list(gaap)}}}
    return facts


def _pair(old=1_000_000.0, new=1_100_000.0):
    """A year-apart pair of cover-page counts: filed 2019-02-14 and 2020-02-14 (365 days)."""
    return _facts(dei=[_pt("2019-02-01", old, "2019-02-14"), _pt("2020-02-01", new, "2020-02-14")])


def _splits(split_on=None, ratio=0.5, cal=CAL):
    adj = pd.Series(50.0, index=cal, dtype=float)
    raw = adj.copy()
    if split_on is not None:
        raw.loc[pd.Timestamp(split_on):] *= ratio
    return lab_quality.split_index(raw.to_frame("X"), adj.to_frame("X"), li.SPLIT_THRESHOLD)["X"]


def _iss(facts, day=DAY, splits="flat", params=li.L11Params(), **kw):
    sp = _splits(**kw) if isinstance(splits, str) else splits
    return li.issuance_asof(facts, sp, day, params)


# --- the measure -------------------------------------------------------------

def test_issuance_is_the_log_of_new_over_old_shares_a_year_apart():
    r = _iss(_pair())
    assert r["status"] == "ok"
    assert r["issuance"] == pytest.approx(math.log(1.1))
    assert r["shares_new_filed"] == "2020-02-14" and r["shares_old_filed"] == "2019-02-14"
    assert r["gap_days"] == 365 and r["split_factor"] == pytest.approx(1.0)


def test_a_buyback_is_negative_issuance():
    r = _iss(_pair(old=1_000_000.0, new=950_000.0))
    assert r["status"] == "ok" and r["issuance"] == pytest.approx(math.log(0.95)) and r["issuance"] < 0


def test_s_old_is_the_latest_filing_filed_at_least_330_days_before_s_new():
    # An in-between quarterly filing (184 days before S_new) must not be S_old.
    facts = _facts(dei=[_pt("2019-02-01", 1_000_000.0, "2019-02-14"), _pt("2019-08-01", 1_050_000.0, "2019-08-14"),
                        _pt("2020-02-01", 1_100_000.0, "2020-02-14")])
    r = _iss(facts)
    assert r["status"] == "ok" and r["shares_old_filed"] == "2019-02-14"
    assert r["issuance"] == pytest.approx(math.log(1.1))


def test_a_prior_filing_older_than_455_days_is_unmeasured_and_one_at_the_edge_is_not():
    # S_new filed 2020-02-14; 455 days earlier is 2018-11-16.
    edge = _facts(dei=[_pt("2018-11-01", 1e6, "2018-11-16"), _pt("2020-02-01", 1.1e6, "2020-02-14")])
    assert _iss(edge)["status"] == "ok"
    too_old = _facts(dei=[_pt("2018-11-01", 1e6, "2018-11-15"), _pt("2020-02-01", 1.1e6, "2020-02-14")])
    assert (pd.Timestamp("2020-02-14") - pd.Timestamp("2018-11-15")).days == 456
    assert _iss(too_old)["status"] == "no_prior_shares"


def test_no_filing_a_year_before_is_no_prior_shares_never_a_zero():
    only_new = _facts(dei=[_pt("2020-02-01", 1.1e6, "2020-02-14")])
    r = _iss(only_new)
    assert r["status"] == "no_prior_shares" and math.isnan(r["issuance"])
    recent = _facts(dei=[_pt("2019-11-01", 1e6, "2019-11-14"), _pt("2020-02-01", 1.1e6, "2020-02-14")])
    assert _iss(recent)["status"] == "no_prior_shares"  # 92 days apart is not a year


def test_stale_and_missing_shares_and_missing_facts():
    # S_new is filed 2020-02-14: 400 days later is still fresh, 401 is stale (L8's limit).
    assert (pd.Timestamp("2021-03-20") - pd.Timestamp("2020-02-14")).days == 400
    assert _iss(_pair(), day=pd.Timestamp("2021-03-20"))["status"] == "ok"
    assert _iss(_pair(), day=pd.Timestamp("2021-03-21"))["status"] == "stale_shares"
    assert _iss(None)["status"] == "fetch_failed" and _iss({})["status"] == "no_facts"  # br010
    assert _iss({"facts": {"us-gaap": {"Assets": {}}}})["status"] == "no_shares"  # facts, but no share count
    zero = _facts(dei=[_pt("2019-02-01", 1e6, "2019-02-14"), _pt("2020-02-01", 0.0, "2020-02-14")])
    assert _iss(zero)["status"] in ("no_shares", "no_prior_shares")  # a reported 0 is missing, never zero shares


def test_a_count_that_moved_more_than_2_7_times_is_an_outlier_and_counted_not_ranked():
    r = _iss(_pair(old=1e6, new=5e6))
    assert r["status"] == "outlier" and r["issuance"] == pytest.approx(math.log(5.0))
    assert _iss(_pair(old=1e6, new=2.7e6))["status"] == "ok"  # ln(2.7) = 0.993 < 1.0
    assert _iss(_pair(old=5e6, new=1e6))["status"] == "outlier"


def test_a_filing_with_two_share_classes_is_multi_class():
    facts = _facts(dei=[_pt("2019-02-01", 1e6, "2019-02-14", "o"), _pt("2020-02-01", 1.1e6, "2020-02-14", "n"),
                        _pt("2020-02-01", 3e5, "2020-02-14", "n")])
    assert _iss(facts)["status"] == "multi_class"
    old_multi = _facts(dei=[_pt("2019-02-01", 1e6, "2019-02-14", "o"), _pt("2019-02-01", 3e5, "2019-02-14", "o"),
                            _pt("2020-02-01", 1.1e6, "2020-02-14", "n")])
    assert _iss(old_multi)["status"] == "multi_class"


def test_mixed_namespaces_are_flagged_but_still_measured():
    facts = _facts(dei=[_pt("2020-02-01", 1.1e6, "2020-02-14")],
                   gaap=[_pt("2019-01-31", 1e6, "2019-02-14")])
    r = _iss(facts)
    assert r["status"] == "ok" and r["mixed_namespace"] is True
    assert _iss(_pair())["mixed_namespace"] is False


# --- splits ------------------------------------------------------------------

def test_a_split_between_the_two_filings_rescales_the_old_count():
    # 2-for-1 on 2019-09-03: S_old (1.0M) is 2.0M in today's units; 2.2M now is +10%.
    r = _iss(_pair(old=1e6, new=2.2e6), split_on="2019-09-03", ratio=0.5)
    assert r["status"] == "ok" and r["split_factor"] == pytest.approx(2.0)
    assert r["issuance"] == pytest.approx(math.log(1.1))
    # Without the rescale the name would read as +79% issuance.
    assert math.log(2.2) > 0.78


@pytest.mark.parametrize("ratio,new", [(0.8, 1.25e6), (5 / 6, 1.2e6), (0.75, 4 / 3 * 1e6)])
def test_small_forward_splits_are_caught_5_for_4_6_for_5_and_4_for_3(ratio, new):
    r = _iss(_pair(old=1e6, new=new), split_on="2019-09-03", ratio=ratio)
    assert r["status"] == "ok" and r["issuance"] == pytest.approx(0.0, abs=1e-9)


def test_the_old_25_percent_threshold_missed_a_5_for_4_split():
    # The reason for the dated note of 2026-12-08: at 1.25 the split is not seen.
    adj = pd.Series(50.0, index=CAL, dtype=float)
    raw = adj.copy()
    raw.loc[pd.Timestamp("2019-09-03"):] *= 0.8
    old = lab_quality.split_index(raw.to_frame("X"), adj.to_frame("X"), 1.25)["X"]
    new = lab_quality.split_index(raw.to_frame("X"), adj.to_frame("X"), li.SPLIT_THRESHOLD)["X"]
    assert old.iloc[-1] == pytest.approx(1.0) and new.iloc[-1] == pytest.approx(0.8)


def test_a_reverse_split_rescales_down():
    # 1-for-4 reverse split: S_old 4.0M is 1.0M in today's units.
    r = _iss(_pair(old=4e6, new=1.1e6), split_on="2019-09-03", ratio=4.0)
    assert r["status"] == "ok" and r["issuance"] == pytest.approx(math.log(1.1))


def test_a_prior_filing_before_the_first_bar_cannot_be_split_checked():
    short = pd.bdate_range("2019-06-03", "2021-12-31")  # S_old is filed 2019-02-14
    r = _iss(_pair(), splits=_splits(cal=short))
    assert r["status"] == "no_split_data" and math.isnan(r["issuance"])
    assert _iss(_pair(), splits=None)["status"] == "no_split_data"
    assert _iss(_pair(), splits=pd.Series(dtype=float))["status"] == "no_split_data"


# --- one bad filer -----------------------------------------------------------

class _Boom(dict):
    def get(self, *a, **k):
        raise RuntimeError("bad filer")


def test_one_bad_filer_is_an_error_row_not_a_crash():
    sp = pd.DataFrame({"A": _splits(), "B": _splits()})
    out = li.issuance_inputs_asof({"A": _Boom({"facts": {"dei": {}}}), "B": _pair()}, sp, ["A", "B"], DAY)
    assert out.loc["A", "status"] == "error" and math.isnan(out.loc["A", "issuance"])
    assert out.loc["B", "status"] == "ok"


def test_trim_keeps_only_the_share_concepts():
    full = {"facts": {"dei": {"EntityCommonStockSharesOutstanding": {"units": {}}, "EntityPublicFloat": {}},
                      "us-gaap": {"Assets": {}, "CommonStockSharesOutstanding": {"units": {}}}}}
    trimmed = li.trim_companyfacts(full)
    assert set(trimmed["facts"]["dei"]) == {"EntityCommonStockSharesOutstanding"}
    assert set(trimmed["facts"]["us-gaap"]) == {"CommonStockSharesOutstanding"}
    assert li.trim_companyfacts({"facts": {"us-gaap": {"Assets": {}}}}) == {}
    assert li.trim_companyfacts(None) == {} and li.trim_companyfacts("x") == {}  # type: ignore[arg-type]


# --- coverage ----------------------------------------------------------------

SIGNALS = [pd.Timestamp(d) for d in ("2020-03-31", "2020-06-30", "2020-09-30", "2020-12-31",
                                     "2021-03-31", "2021-06-30", "2021-09-30", "2021-12-31")]


def _panel(n=12):
    adj = pd.DataFrame(50.0, index=CAL, columns=[f"N{i:02d}" for i in range(n)])
    return adj.copy(), adj


def _name_facts(growth=1.05):
    return _facts(dei=[_pt("2018-02-01", 1e6, "2018-02-14"), _pt("2019-02-01", 1e6 * growth, "2019-02-14"),
                       _pt("2020-02-01", 1e6 * growth ** 2, "2020-02-14"),
                       _pt("2021-02-01", 1e6 * growth ** 3, "2021-02-14")])


def _cov(facts, sectors=None, signals=SIGNALS, n=12, params=li.L11Params()):
    raw, adj = _panel(n)
    names = list(adj.columns)
    sectors = sectors or {m: "tech" for m in names}
    uni = {s: names for s in signals}
    groups = lambda sec: {"tech": [m for m, v in sec.items() if v == "tech"]}  # noqa: E731
    return li.l11_coverage(raw, adj, uni, facts, sectors, params=params, peer_groups_fn=groups)


def test_every_status_column_adds_up_to_the_members():
    facts = {f"N{i:02d}": _name_facts() for i in range(12)}
    facts["N00"] = None
    facts["N01"] = _pair(old=1e6, new=9e6)
    facts["N02"] = _facts(dei=[_pt("2020-02-01", 1.1e6, "2020-02-14")])
    rows = _cov(facts)
    for r in rows:
        assert sum(r[s] for s in li.STATUSES) == r["members"] == 12
        assert r["measured"] == r["ok"]
    first = rows[1]  # 2020-06-30
    assert first["fetch_failed"] == 1 and first["no_facts"] == 0 and first["outlier"] == 1 and first["no_prior_shares"] == 1
    assert first["measured"] == 9 and first["ranked"] == 9 and first["outlier_names"] == ["N01"]
    assert first["issuance_median"] == pytest.approx(math.log(1.05))


def test_ranked_needs_a_sector_peer_group():
    facts = {f"N{i:02d}": _name_facts() for i in range(12)}
    sectors = {f"N{i:02d}": ("tech" if i < 9 else None) for i in range(12)}
    row = _cov(facts, sectors)[1]
    assert row["measured"] == 12 and row["with_sector"] == 9 and row["ranked"] == 9
    assert row["by_sector"]["(no label)"] == {"members": 3, "ranked": 0, "outlier": 0}


def test_a_year_is_usable_only_if_every_signal_in_it_measures_half_the_members():
    facts = {f"N{i:02d}": _name_facts() for i in range(12)}
    # 2021: from 2021-09-30 every name's newest filing is more than 400 days old for N00..N06.
    for i in range(7):
        facts[f"N{i:02d}"] = _facts(dei=[_pt("2019-02-01", 1e6, "2019-02-14"), _pt("2020-02-01", 1.05e6, "2020-02-14")])
    rows = _cov(facts)
    by = {r["year"]: r for r in li.coverage_by_year(rows)}
    assert by[2020]["usable"] is True and by[2020]["min_measured_share"] == pytest.approx(1.0)
    # 2021-03-31 and 06-30 have 100% measured? (the stale names go at 2021-03-31+: 400-day limit)
    assert by[2021]["usable"] is False and by[2021]["min_measured_share"] < 0.5
    assert li.usable_years(rows) == [2020]


def test_coverage_by_sector_pools_the_rebalances():
    facts = {f"N{i:02d}": _name_facts() for i in range(12)}
    rows = _cov(facts, {f"N{i:02d}": ("tech" if i < 9 else None) for i in range(12)})
    pooled = {r["sector"]: r for r in li.coverage_by_sector(rows)}
    assert pooled["tech"]["member_rebalances"] == 9 * len(SIGNALS) and pooled["tech"]["ranked"] == pytest.approx(1.0)
    assert pooled["(no label)"]["ranked"] == 0.0


# --- the STOP rule -----------------------------------------------------------

def _row(year, month, members, measured, ranked):
    row = {st: 0 for st in li.STATUSES}
    row.update({"signal_day": f"{year}-{month:02d}-28", "members": members, "measured": measured, "ok": measured,
                "with_sector": ranked, "ranked": ranked, "issuance_median": 0.02})
    return row


def _years(n_years, members=100, measured=80, ranked=70, first=2012):
    return [_row(y, m, members, measured, ranked) for y in range(first, first + n_years) for m in (3, 6, 9, 12)]


def test_eight_usable_years_and_enough_ranked_names_do_not_stop():
    v = li.stop_verdict(_years(8))
    assert v["stop"] is False and v["n_usable_years"] == 8 and v["reasons"] == []
    assert v["median_ranked_in_usable_quarters"] == 70


def test_seven_usable_years_stop_the_group():
    v = li.stop_verdict(_years(7))
    assert v["stop"] is True and "7 usable years" in v["reasons"][0]


def test_one_thin_quarter_makes_a_year_unusable():
    rows = _years(9)
    rows[0] = _row(2012, 3, 100, 49, 49)  # 49% at one signal in 2012
    v = li.stop_verdict(rows)
    assert 2012 not in v["usable_years"] and v["n_usable_years"] == 8 and v["stop"] is False
    rows[1] = _row(2012, 6, 100, 50, 50)  # exactly 50% passes the rule on its own
    assert li.stop_verdict(_years(8, measured=50, ranked=50))["stop"] is False


def test_fewer_than_25_ranked_in_the_median_quarter_stops_the_group():
    v = li.stop_verdict(_years(10, measured=80, ranked=24))
    assert v["stop"] is True and "24 names ranked" in v["reasons"][0]
    assert li.stop_verdict(_years(10, measured=80, ranked=25))["stop"] is False


def test_the_median_is_over_usable_years_not_pre_xbrl_quarters():
    # Four empty pre-XBRL years would drag a median over every quarter to zero.
    rows = _years(4, measured=0, ranked=0, first=2006) + _years(9, first=2012)
    v = li.stop_verdict(rows)
    assert v["stop"] is False and v["median_ranked_in_usable_quarters"] == 70


def test_no_usable_quarter_at_all_is_a_stop_with_an_unavailable_median():
    v = li.stop_verdict(_years(10, measured=10, ranked=10))
    assert v["stop"] is True and v["median_ranked_in_usable_quarters"] is None
    assert any("no usable quarter" in r for r in v["reasons"])
    assert li.stop_verdict([])["stop"] is True


# --- no lookahead ------------------------------------------------------------

def _leaky_issuance(facts, splits, day, params=li.L11Params()):
    """A deliberately leaky variant: reads the newest filing whatever the signal day."""
    return li.issuance_asof(facts, splits, day + pd.Timedelta(days=700), params)


def _perturb_after(facts, day):
    out = copy.deepcopy(facts)
    for ns in out["facts"].values():
        for c in ns.values():
            for p in c["units"]["shares"]:
                if p["filed"] > day.strftime("%Y-%m-%d"):
                    p["val"] = p["val"] * 7.0 + 123.0
    out["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"].append(
        _pt("2021-05-01", 9e9, "2021-05-14", "future"))
    return out


def test_perturbing_every_fact_and_bar_after_the_signal_leaves_the_result_bit_identical():
    facts = {f"N{i:02d}": _name_facts() for i in range(12)}
    base = _cov(facts, signals=SIGNALS[:2])
    perturbed_facts = {k: _perturb_after(v, SIGNALS[1]) for k, v in facts.items()}
    rng = np.random.default_rng(0)
    raw, adj = _panel()
    late = raw.index > SIGNALS[1]
    noise = pd.DataFrame(rng.uniform(0.3, 3.0, size=(int(late.sum()), raw.shape[1])), index=raw.index[late],
                         columns=raw.columns)
    raw2 = raw.copy()
    raw2.loc[late] = raw.loc[late] * noise  # as-traded jumps after the signal: fake "splits" in the future
    names = list(adj.columns)
    uni = {s: names for s in SIGNALS[:2]}
    groups = lambda sec: {"tech": list(sec)}  # noqa: E731
    again = li.l11_coverage(raw2, adj, uni, perturbed_facts, {m: "tech" for m in names}, peer_groups_fn=groups)
    assert again == base


def test_the_perturbation_test_catches_a_leaky_reader():
    facts = _name_facts()
    day = SIGNALS[1]
    clean = li.issuance_asof(facts, _splits(), day)
    perturbed = _perturb_after(facts, day)
    assert li.issuance_asof(perturbed, _splits(), day)["issuance"] == clean["issuance"]
    # The same mutation moves a reader that looks past the signal day, so the check above can fail.
    assert _leaky_issuance(perturbed, _splits(), day)["issuance"] != _leaky_issuance(facts, _splits(), day)["issuance"]


# --- batch review 30 br010: a failed EDGAR fetch is its own status -----------

def test_a_failed_fetch_is_not_no_facts_and_sits_right_after_error():
    assert _iss(None)["status"] == "fetch_failed"
    assert _iss({})["status"] == "no_facts"
    assert li.STATUSES[:3] == ("error", "fetch_failed", "no_facts")


def test_a_stop_verdict_with_failed_fetches_is_provisional():
    rows = _years(8)
    rows[0]["fetch_failed"] = 3
    rows[5]["fetch_failed"] = 2
    v = li.stop_verdict(rows)
    assert v["provisional"] is True and v["fetch_failed_member_quarters"] == 5
    assert v["stop"] is False  # the rule and its thresholds are unchanged


def test_a_stop_verdict_without_failed_fetches_is_not_provisional():
    v = li.stop_verdict(_years(8))
    assert v["provisional"] is False and v["fetch_failed_member_quarters"] == 0


def test_coverage_rows_count_failed_fetches_and_still_add_up():
    facts = {f"N{i:02d}": _name_facts() for i in range(12)}
    facts["N00"] = None
    facts["N01"] = None
    for r in _cov(facts):
        assert r["fetch_failed"] == 2 and r["no_facts"] == 0
        assert sum(r[s] for s in li.STATUSES) == r["members"] == 12


# --- share counts from one filing (batch review 30 br015, br016, br019) -------

def test_br019_two_classes_with_equal_counts_are_multi_class():
    # One filing, two cover-page records with the same value: the sum doubles the
    # count, so it is two classes, not one (L8's distinct-value count said 1).
    a = [_pt("2019-02-01", 500_000.0, "2019-02-14", accn="old"), _pt("2019-02-01", 500_000.0, "2019-02-14", accn="old")]
    b = [_pt("2020-02-01", 550_000.0, "2020-02-14", accn="new"), _pt("2020-02-01", 550_000.0, "2020-02-14", accn="new")]
    sc = li.share_count_one_filing(_facts(dei=b), DAY.date())
    assert sc["classes"] == 2 and sc["value"] == pytest.approx(1_100_000.0)
    assert _iss(_facts(dei=a + b))["status"] == "multi_class"


def test_br016_count_and_dates_come_from_the_same_filing():
    # A 10-K/A filed 2020-03-10 carries an OLDER cover date (2019-02-01) than the
    # 10-K filed 2020-02-14. edgar_shares takes the latest-filed record; its filed
    # and cover dates must be that record's, not the 10-K's.
    facts = _facts(dei=[_pt("2019-02-01", 1_000_000.0, "2019-02-14"), _pt("2020-02-01", 1_100_000.0, "2020-02-14"),
                        _pt("2019-02-01", 1_000_000.0, "2020-03-10", accn="amend")])
    sc = li.share_count_one_filing(facts, DAY.date())
    assert (sc["value"], sc["filed"], sc["cover"]) == (pytest.approx(1_000_000.0), "2020-03-10", "2019-02-01")
    r = _iss(facts)
    assert r["shares_new_filed"] == "2020-03-10" and r["shares_new_cover"] == "2019-02-01"


def test_br015_a_split_between_a_cover_date_and_its_filing_is_not_applied():
    # Both counts are as of cover dates before a 2-for-1 that went ex 2020-02-07,
    # between S_new's cover date (02-01) and its filing (02-14): both are in the
    # same pre-split units, so no split factor applies.
    r = _iss(_pair(), split_on="2020-02-07", ratio=0.5)
    assert r["status"] == "ok"
    assert r["split_factor"] == pytest.approx(1.0)
    assert r["issuance"] == pytest.approx(math.log(1.1))
    assert (r["shares_old_cover"], r["shares_new_cover"]) == ("2019-02-01", "2020-02-01")


def test_a_split_between_the_two_cover_dates_still_scales_s_old():
    # Split 2019-08-01: between S_old's cover date and S_new's, so S_old is
    # rescaled into S_new's units (2.2M after a 2-for-1 against 1.0M before is ln 1.1).
    facts = _facts(dei=[_pt("2019-02-01", 1_000_000.0, "2019-02-14"), _pt("2020-02-01", 2_200_000.0, "2020-02-14")])
    r = _iss(facts, split_on="2019-08-01", ratio=0.5)
    assert r["status"] == "ok" and r["issuance"] == pytest.approx(math.log(1.1))


def test_us_gaap_fallback_takes_value_and_dates_from_one_point():
    facts = _facts(gaap=[_pt("2019-12-31", 900_000.0, "2020-02-20"), _pt("2019-09-30", 880_000.0, "2020-04-01")])
    sc = li.share_count_one_filing(facts, DAY.date())
    # The latest cover date wins (a comparative restated later does not), and
    # value, filed and cover are that point's.
    assert (sc["value"], sc["filed"], sc["cover"], sc["namespace"], sc["classes"]) == (
        pytest.approx(900_000.0), "2020-02-20", "2019-12-31", "us-gaap", 0)


def test_no_share_count_is_none_never_zero():
    sc = li.share_count_one_filing(_facts(dei=[_pt("2020-02-01", 0.0, "2020-02-14")]), DAY.date())
    assert sc["value"] is None
    assert li.share_count_one_filing({"facts": {}}, DAY.date())["value"] is None


def test_filings_after_the_signal_day_never_change_it():
    # Lookahead: mutate the future (a later filing, a later amendment of an old
    # cover date, a later class record) and the result through DAY is identical.
    base = _pair()
    later = copy.deepcopy(base)
    pts = later["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
    pts += [_pt("2020-06-01", 9e9, "2020-07-15"), _pt("2020-02-01", 7e7, "2020-07-01", accn="sh-2020-02-14"),
            _pt("2019-02-01", 3e3, "2020-08-01", accn="amend")]
    assert li.share_count_one_filing(base, DAY.date()) == li.share_count_one_filing(later, DAY.date())
    a, b = _iss(base), _iss(later)
    assert a["status"] == b["status"] and a["issuance"] == b["issuance"]


# --- the per-pass share-count memo (batch review 30 br018) ------------------

def test_br018_the_memo_gives_identical_coverage_with_fewer_reads():
    facts = {f"N{i:02d}": _name_facts(1.0 + i / 100) for i in range(12)}
    facts["N03"] = _pair()
    facts["N04"] = None
    raw, adj = _panel()
    splits = lab_quality.split_index(raw, adj, li.SPLIT_THRESHOLD)
    memo = li.ShareCountMemo()
    for s in SIGNALS:
        plain = li.issuance_inputs_asof(facts, splits, list(adj.columns), s)
        got = li.issuance_inputs_asof(facts, splits, list(adj.columns), s, memo=memo)
        pd.testing.assert_frame_equal(got, plain)
    # Up to 8 quarters x 11 names with facts x 2 reads (a name that stops early reads
    # once); most repeat a filing set already parsed this pass.
    assert memo.hits + memo.misses > 150
    assert memo.misses * 4 < memo.hits
    # The coverage pass uses a memo and gives the same rows as before.
    assert _cov(facts)


def test_br018_memo_keys_on_the_filings_known_at_as_of():
    facts = _name_facts()
    memo = li.ShareCountMemo()
    for d in pd.date_range("2018-01-01", "2021-12-31", freq="17D"):
        assert memo.get("X", facts, d.date()) == li.share_count_one_filing(facts, d.date())
    assert memo.hits > memo.misses
