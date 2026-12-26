"""Tests for L8's ``cheap`` book and share-class screen in
validation/lab_value.py (lab plan PR 4; ``docs/experiments/l8_value.md`` and
its dated note of 2026-12-22). Hand-built company facts and synthetic bars
only; no network, no database. The lookahead test mutates everything after a
cutoff and asserts every earlier fill is bit-identical."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_quality
from validation import lab_value as lv

CAL = pd.bdate_range("2016-01-04", "2019-12-31")
NAMES = [f"V{i:02d}" for i in range(24)]
SECTORS = {n: f"sec{i % 3}" for i, n in enumerate(NAMES)}
SHARES = 1_000_000.0


def groups(sector_of):
    by = {}
    for t, s in sector_of.items():
        if s:
            by.setdefault(s, []).append(t)
    return {s: m for s, m in by.items() if len(m) >= 5}


def bars(seed=0):
    raw = {}
    for i, n in enumerate(NAMES):
        rng = np.random.default_rng(seed + i)
        raw[n] = pd.Series(40 * np.exp(np.cumsum(rng.normal(0.0002, 0.012, len(CAL)))), index=CAL)
    raw = pd.DataFrame(raw)
    return raw, raw * 0.99   # adjusted: a constant dividend factor, no split


BASIC = "WeightedAverageNumberOfSharesOutstandingBasic"


def facts_for(i, average=SHARES):
    """``average``: the average share count each filing reports (the count is
    SHARES); ``None`` reports none."""
    ni, sh, av = [], [], []
    for y in range(2015, 2020):
        filed = f"{y + 1}-02-14"
        ni.append({"start": f"{y}-01-01", "end": f"{y}-12-31", "val": 1e6 * ((i * 7) % 11 - 2),
                   "filed": filed, "form": "10-K", "accn": f"a{y}"})
        sh.append({"end": f"{y + 1}-02-01", "val": SHARES, "filed": filed, "form": "10-K", "accn": f"a{y}"})
        if average is not None:
            av.append({"start": f"{y}-01-01", "end": f"{y}-12-31", "val": average, "filed": filed,
                       "form": "10-K", "accn": f"a{y}"})
    out = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": ni}}},
                     "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": sh}}}}}
    if av:
        out["facts"]["us-gaap"][BASIC] = {"units": {"shares": av}}
    return out


def quarterly_universe():
    ends = pd.Series(CAL, index=CAL).groupby([CAL.year, CAL.month]).max()
    return {pd.Timestamp(d): tuple(NAMES) for d in ends if pd.Timestamp(d).month in (3, 6, 9, 12)}


FACTS = {n: facts_for(i) for i, n in enumerate(NAMES)}


# --- counts and the band -----------------------------------------------------

@pytest.mark.parametrize("frac, n, want", [(0.2, 0, 0), (0.2, 1, 1), (0.2, 3, 1), (0.2, 7, 1), (0.2, 8, 2),
                                           (0.2, 12, 2), (0.2, 13, 3), (0.4, 8, 3), (0.4, 7, 3)])
def test_counts_are_rounded_half_up_with_at_least_one(frac, n, want):
    assert lv.round_count(frac, n) == want


def test_the_band_works_within_each_group():
    ranked = {"a": ["A1", "A2", "A3", "A4", "A5"], "b": ["B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B9", "B10"]}
    first = lv.group_banded_selection(ranked, [])
    assert first == ["A1", "B1", "B2"]   # 1 of 5, 2 of 10
    # A held name stays while in its group's top 40% (2 of 5, 4 of 10), else leaves.
    ranked2 = {"a": ["A2", "A1", "A3", "A4", "A5"], "b": ["B3", "B4", "B1", "B2", "B5", "B6", "B7", "B8", "B9", "B10"]}
    assert lv.group_banded_selection(ranked2, first) == ["A1", "A2", "B1", "B2", "B3", "B4"]
    ranked3 = {"a": ["A2", "A3", "A1", "A4", "A5"], "b": ranked2["b"]}
    assert "A1" not in lv.group_banded_selection(ranked3, ["A1"])
    # A held name that lost its rank (no E/P, left the universe) is sold.
    assert lv.group_banded_selection({"a": ["A2"]}, ["A1"]) == ["A2"]


# --- the book ---------------------------------------------------------------

def test_cheap_is_sector_neutral_equal_weight_and_skips_mismatched_counts():
    raw, adj = bars()
    facts = dict(FACTS)
    facts["V04"] = facts_for(4, average=2 * SHARES)    # the count is half the average: two classes
    facts["V07"] = facts_for(7, average=None)          # no average: fail closed
    built = lv.l8_schedules(raw, adj, quarterly_universe(), facts, SECTORS, peer_groups_fn=groups)
    sched = built["schedules"]["cheap"]
    assert sched
    for f, w in sched.items():
        if not w:
            continue
        assert sum(w.values()) == pytest.approx(1.0) and len(set(w.values())) == 1
        assert {SECTORS[n] for n in w} == {"sec0", "sec1", "sec2"}   # a name from every group
        assert "V04" not in w and "V07" not in w
    assert any("V04" in r["share_mismatch"] for r in built["log"])
    assert any(r["no_share_check"] >= 1 for r in built["log"])


def test_lookahead_perturbing_the_future_leaves_every_earlier_fill_bit_identical():
    cut = pd.Timestamp("2018-03-30")   # a signal day (the calendar's last session of March)
    raw, adj = bars()
    base = lv.l8_schedules(raw, adj, quarterly_universe(), FACTS, SECTORS, peer_groups_fn=groups)
    rng = np.random.default_rng(5)
    later = (raw.index > cut)[:, None]
    raw2 = raw * np.where(later, rng.uniform(0.3, 3.0, raw.shape), 1.0)
    adj2 = adj * np.where(later, rng.uniform(0.3, 3.0, raw.shape), 1.0)   # splits may appear: still the future
    facts2 = {}
    for n, f in FACTS.items():
        g = {"facts": {"us-gaap": {
            "NetIncomeLoss": {"units": {"USD": [
                {**p, "val": -9e9} if p["filed"] > str(cut.date()) else p
                for p in f["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]]}},
            BASIC: {"units": {"shares": [
                {**p, "val": p["val"] * 50} if p["filed"] > str(cut.date()) else p
                for p in f["facts"]["us-gaap"][BASIC]["units"]["shares"]]}}},
            "dei": f["facts"]["dei"]}}
        facts2[n] = g
    moved = lv.l8_schedules(raw2, adj2, quarterly_universe(), facts2, SECTORS, peer_groups_fn=groups)
    b, m = base["schedules"]["cheap"], moved["schedules"]["cheap"]
    first_after = min(d for d in b if d > cut)   # the cutoff's own fill (the session after it)
    early_b = {d: w for d, w in b.items() if d <= first_after}
    early_m = {d: w for d, w in m.items() if d <= first_after}
    assert early_b == early_m and b != m


def test_the_comparison_starts_at_the_first_fill_on_or_after_the_study_start():
    from execution.cost_model import TieredCostModel

    raw, adj = bars()
    built = lv.build_l8_books(raw, adj, quarterly_universe(), FACTS, SECTORS, TieredCostModel(),
                              params=lv.L8Params(study_start="2017-01-01"), peer_groups_fn=groups)
    # The synthetic calendar is every weekday, so 2017-01-02 is a session.
    assert built["comparison_start"] == pd.Timestamp("2017-01-02")
    assert built["books"]["cheap"].returns.loc["2017-01-03":].notna().all()


# ---------------------------------------------------------------------------
# The share check's coverage check (dated note of 2026-12-22, item 3;
# thresholds fixed there before the coverage run).
# ---------------------------------------------------------------------------

def _cov_rows(spec):
    """spec: {year: (ok, mismatch, no_check)} -> coverage rows (one rebalance a year)."""
    return [{"signal_day": f"{y}-12-31", "ok": ok, "share_mismatch": mm, "no_share_check": nc,
             "share_excused": 0} for y, (ok, mm, nc) in sorted(spec.items())]


def test_pit_thresholds_are_the_registered_numbers():
    assert lv.PIT_FROM_YEAR == 2010
    assert lv.PIT_MISMATCH_RATE_MAX == 0.05 and lv.PIT_NO_CHECK_RATE_MAX == 0.10


def test_the_by_year_table_and_a_pass():
    rows = _cov_rows({y: (100, 1, 2) for y in range(2010, 2027)})
    assert lv.pit_verdict(rows)["verdict"] == "pass"
    table = lv.share_check_by_year(rows)
    assert [r["year"] for r in table] == list(range(2010, 2027))
    r = table[0]
    assert r["checked"] == 101 and r["mismatch_rate"] == pytest.approx(1 / 101)
    assert r["no_check_rate"] == pytest.approx(2 / 103) and r["share_excused"] == 0


def test_a_year_of_high_mismatch_goes_to_the_operator_never_aborts():
    spec = {y: (100, (6 if y == 2012 else 1), 0) for y in range(2010, 2027)}
    v = lv.pit_verdict(_cov_rows(spec))
    assert v["verdict"] == "bring_to_operator" and v["reasons"][0].startswith("B: 2012")
    spec[2012] = (100, 5, 0)      # 5 / 105 = 4.8%: under the bar
    assert lv.pit_verdict(_cov_rows(spec))["verdict"] == "pass"


def test_thin_average_coverage_goes_to_the_operator():
    spec = {y: (100, 1, (20 if y == 2011 else 0)) for y in range(2010, 2027)}
    v = lv.pit_verdict(_cov_rows(spec))
    assert v["verdict"] == "bring_to_operator" and v["reasons"][0].startswith("C: 2011")


def test_years_before_2010_are_not_judged():
    spec = {y: (100, 1, 0) for y in range(2010, 2015)}
    spec[2009] = (10, 90, 90)
    assert lv.pit_verdict(_cov_rows(spec))["verdict"] == "pass"


def test_no_checked_name_is_unmeasurable_never_a_pass():
    assert lv.pit_verdict(_cov_rows({y: (0, 0, 50) for y in range(2010, 2027)}))["verdict"] == "unmeasurable"
    assert lv.pit_verdict([])["verdict"] == "unmeasurable"


def test_l8_coverage_counts_the_share_check_outcomes():
    cal = pd.bdate_range("2014-01-02", "2016-12-30")
    names = [f"N{i}" for i in range(6)]
    raw = pd.DataFrame({n: np.full(len(cal), 10.0) for n in names}, index=cal)
    averages = {"N0": None, "N1": 2 * SHARES}
    facts = {n: facts_for(1, average=averages.get(n, SHARES)) for n in names}
    uni = {pd.Timestamp("2016-06-30"): tuple(names)}
    rows = lv.l8_coverage(raw, raw, uni, facts, {n: "s" for n in names}, peer_groups_fn=lambda m: {"s": list(m)})
    r = rows[0]
    assert r["ok"] == 4 and r["share_mismatch"] == 1 and r["no_share_check"] == 1
    assert r["share_mismatch_names"] == ["N1"] and r["share_excused"] == 0
    assert lv.share_check_by_year(rows)[0]["mismatch_rate"] == pytest.approx(1 / 5)
