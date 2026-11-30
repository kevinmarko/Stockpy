"""Tests for L8's ``cheap`` book and share-class screen in
validation/lab_value.py (lab plan PR 4; ``docs/experiments/l8_value.md`` and
its dated note of 2026-11-30). Hand-built company facts, synthetic bars and
FMP-style market values only; no network, no database. The lookahead test
mutates everything after a cutoff and asserts every earlier fill is
bit-identical."""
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


def facts_for(i):
    ni, sh = [], []
    for y in range(2015, 2020):
        filed = f"{y + 1}-02-14"
        ni.append({"start": f"{y}-01-01", "end": f"{y}-12-31", "val": 1e6 * ((i * 7) % 11 - 2),
                   "filed": filed, "form": "10-K", "accn": f"a{y}"})
        sh.append({"end": f"{y + 1}-02-01", "val": SHARES, "filed": filed, "form": "10-K", "accn": f"a{y}"})
    return {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": ni}}},
                      "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": sh}}}}}


def mcaps(raw, factor=None):
    factor = factor or {}
    return {n: (raw[n] * SHARES * factor.get(n, 1.0)) for n in raw.columns}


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


# --- the share-class screen -------------------------------------------------

def _one(mc, day=pd.Timestamp("2018-06-29"), check=True):
    raw, adj = bars()
    sp = lab_quality.split_index(raw, adj)
    return lv.earnings_yield_asof(FACTS["V01"], raw["V01"], sp["V01"], day, market_cap=mc,
                                  check_market_value=check)


def test_a_market_value_that_agrees_with_fmp_passes():
    raw, _ = bars()
    r = _one(raw["V01"] * SHARES * 1.2)
    assert r["status"] == "ok" and r["mv_ratio"] == pytest.approx(1 / 1.2)


def test_a_one_class_count_is_caught_by_its_market_value():
    raw, _ = bars()
    # FMP's value is the whole company's (both classes): 1,000 times the count's.
    r = _one(raw["V01"] * SHARES * 1000.0)
    assert r["status"] == "mv_mismatch" and math.isnan(r["ep"])
    assert _one(raw["V01"] * SHARES / 1.3)["status"] == "mv_mismatch"


def test_no_fmp_value_or_a_stale_one_is_not_ranked():
    raw, _ = bars()
    assert _one(None)["status"] == "no_mv_check"
    stale = (raw["V01"] * SHARES).loc[:"2018-06-20"]
    assert _one(stale)["status"] == "no_mv_check"           # 9 days old
    recent = (raw["V01"] * SHARES).loc[:"2018-06-25"]
    assert _one(recent)["status"] in ("ok", "mv_mismatch")   # 4 days old: checked
    future_only = (raw["V01"] * SHARES).loc["2018-07-02":]
    assert _one(future_only)["status"] == "no_mv_check"     # never a later value


def test_without_the_check_the_coverage_rules_are_unchanged():
    assert _one(None, check=False)["status"] == "ok"


def test_market_cap_series_keeps_positive_finite_values_only():
    s = lv.market_cap_series([{"date": "2020-01-03", "marketCap": 5.0}, {"date": "2020-01-02", "marketCap": None},
                              {"date": "2020-01-01", "marketCap": -1}, {"date": "bad", "marketCap": 3.0}])
    assert list(s.index) == [pd.Timestamp("2020-01-03")] and s.iloc[0] == 5.0
    assert lv.market_cap_series([]) is None and lv.market_cap_series(None) is None


# --- the book ---------------------------------------------------------------

def test_cheap_is_sector_neutral_equal_weight_and_skips_mismatched_counts():
    raw, adj = bars()
    built = lv.l8_schedules(raw, adj, quarterly_universe(), FACTS, SECTORS, mcaps(raw, {"V04": 1000.0}),
                            peer_groups_fn=groups)
    sched = built["schedules"]["cheap"]
    assert sched
    for f, w in sched.items():
        if not w:
            continue
        assert sum(w.values()) == pytest.approx(1.0) and len(set(w.values())) == 1
        assert {SECTORS[n] for n in w} == {"sec0", "sec1", "sec2"}   # a name from every group
        assert "V04" not in w
    assert any("V04" in r["mv_mismatch"] for r in built["log"])


def test_lookahead_perturbing_the_future_leaves_every_earlier_fill_bit_identical():
    cut = pd.Timestamp("2018-03-30")   # a signal day (the calendar's last session of March)
    raw, adj = bars()
    base = lv.l8_schedules(raw, adj, quarterly_universe(), FACTS, SECTORS, mcaps(raw), peer_groups_fn=groups)
    rng = np.random.default_rng(5)
    later = (raw.index > cut)[:, None]
    raw2 = raw * np.where(later, rng.uniform(0.3, 3.0, raw.shape), 1.0)
    adj2 = adj * np.where(later, rng.uniform(0.3, 3.0, raw.shape), 1.0)   # splits may appear: still the future
    facts2 = {}
    for n, f in FACTS.items():
        g = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
            {**p, "val": -9e9} if p["filed"] > str(cut.date()) else p
            for p in f["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]]}}},
            "dei": f["facts"]["dei"]}}
        facts2[n] = g
    mc2 = {n: s.where(s.index <= cut, s * 50.0) for n, s in mcaps(raw).items()}
    moved = lv.l8_schedules(raw2, adj2, quarterly_universe(), facts2, SECTORS, mc2, peer_groups_fn=groups)
    b, m = base["schedules"]["cheap"], moved["schedules"]["cheap"]
    first_after = min(d for d in b if d > cut)   # the cutoff's own fill (the session after it)
    early_b = {d: w for d, w in b.items() if d <= first_after}
    early_m = {d: w for d, w in m.items() if d <= first_after}
    assert early_b == early_m and b != m


def test_the_comparison_starts_at_the_first_fill_on_or_after_the_study_start():
    from execution.cost_model import TieredCostModel

    raw, adj = bars()
    built = lv.build_l8_books(raw, adj, quarterly_universe(), FACTS, SECTORS, mcaps(raw), TieredCostModel(),
                              params=lv.L8Params(study_start="2017-01-01"), peer_groups_fn=groups)
    # The synthetic calendar is every weekday, so 2017-01-02 is a session.
    assert built["comparison_start"] == pd.Timestamp("2017-01-02")
    assert built["books"]["cheap"].returns.loc["2017-01-03":].notna().all()


# ---------------------------------------------------------------------------
# The point-in-time check of FMP's market value history (operator decision
# 4(b), 2026-11-30; thresholds pre-registered in l8_value.md before any run).
# ---------------------------------------------------------------------------

def _cov_rows(spec):
    """spec: {year: (abs_log_list, ok, mismatch, no_mv)} -> coverage rows (one rebalance a year)."""
    return [{"signal_day": f"{y}-12-31", "ok": ok, "mv_mismatch": mm, "no_mv_check": nm,
             "abs_log_mv_ratios": list(logs)} for y, (logs, ok, mm, nm) in sorted(spec.items())]


def _flat(level, n=100):
    return [level] * n


def test_pit_thresholds_are_the_pre_registered_numbers():
    assert lv.PIT_EARLY_YEARS == (2010, 2014) and lv.PIT_LATE_FROM == 2021
    assert lv.PIT_MEDIAN_RATIO_MAX == 2.0 and lv.PIT_MEDIAN_FLOOR == 0.02
    assert lv.PIT_MISMATCH_RATE_MAX == 0.05 and lv.PIT_NO_MV_RATE_MAX == 0.10


def test_a_flat_gap_passes_the_pit_check():
    rows = _cov_rows({y: (_flat(0.03), 100, 1, 2) for y in range(2010, 2027)})
    v = lv.pit_verdict(rows)
    assert v["verdict"] == "pass" and v["early_median"] == pytest.approx(0.03)
    table = lv.mv_check_by_year(rows)
    assert [r["year"] for r in table] == list(range(2010, 2027))
    r = table[0]
    assert r["checked"] == 101 and r["mismatch_rate"] == pytest.approx(1 / 101)
    assert r["no_mv_check_rate"] == pytest.approx(2 / 103) and r["median_abs_log_mv"] == pytest.approx(0.03)


def test_a_gap_growing_into_earlier_years_aborts():
    spec = {y: (_flat(0.10 if y <= 2014 else 0.03), 100, 1, 0) for y in range(2010, 2027)}
    v = lv.pit_verdict(_cov_rows(spec))
    assert v["verdict"] == "abort" and any(r.startswith("A:") for r in v["reasons"])


def test_the_floor_keeps_tiny_medians_from_tripping_the_ratio_test():
    spec = {y: (_flat(0.015 if y <= 2014 else 0.005), 100, 0, 0) for y in range(2010, 2027)}
    assert lv.pit_verdict(_cov_rows(spec))["verdict"] == "pass"


def test_one_years_mismatch_rate_above_five_percent_aborts():
    spec = {y: (_flat(0.03), 100, (6 if y == 2012 else 1), 0) for y in range(2010, 2027)}
    v = lv.pit_verdict(_cov_rows(spec))
    assert v["verdict"] == "abort" and any(r.startswith("B: 2012") for r in v["reasons"])
    spec[2012] = (_flat(0.03), 100, 5, 0)      # 5 / 105 = 4.8%: under the bar
    assert lv.pit_verdict(_cov_rows(spec))["verdict"] == "pass"


def test_thin_fmp_coverage_alone_is_brought_to_the_operator_not_aborted():
    spec = {y: (_flat(0.03), 100, 1, (20 if y == 2011 else 0)) for y in range(2010, 2027)}
    v = lv.pit_verdict(_cov_rows(spec))
    assert v["verdict"] == "bring_to_operator" and v["reasons"][0].startswith("C: 2011")


def test_no_market_values_in_a_period_is_unmeasurable_never_a_pass():
    spec = {y: (_flat(0.03), 100, 1, 0) for y in range(2021, 2027)}
    assert lv.pit_verdict(_cov_rows(spec))["verdict"] == "unmeasurable"
    assert lv.pit_verdict([])["verdict"] == "unmeasurable"


def test_l8_coverage_carries_each_checked_names_log_ratio():
    cal = pd.bdate_range("2014-01-02", "2016-12-30")
    names = [f"N{i}" for i in range(6)]
    raw = pd.DataFrame({n: np.full(len(cal), 10.0) for n in names}, index=cal)
    facts = {}
    for n in names:
        ni = [{"start": f"{y}-01-01", "end": f"{y}-12-31", "val": 1e6, "filed": f"{y + 1}-02-14",
               "form": "10-K", "accn": f"a{y}"} for y in range(2013, 2016)]
        sh = [{"end": f"{y + 1}-02-01", "val": 1e6, "filed": f"{y + 1}-02-14", "form": "10-K",
               "accn": f"a{y}"} for y in range(2013, 2016)]
        facts[n] = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": ni}}},
                              "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": sh}}}}}
    # FMP's value is 1.1x the filing value for every name: |ln| = ln(1.1).
    mc = {n: pd.Series(1.1e7, index=cal) for n in names}
    uni = {pd.Timestamp("2015-12-31"): tuple(names)}
    rows = lv.l8_coverage(raw, raw, uni, facts, {n: "s" for n in names}, market_caps=mc,
                                 peer_groups_fn=lambda m: {"s": list(m)})
    assert rows[0]["abs_log_mv_ratios"] == [pytest.approx(np.log(1.1), abs=1e-6)] * 6
    assert lv.mv_check_by_year(rows)[0]["median_abs_log_mv"] == pytest.approx(np.log(1.1), abs=1e-6)
    # Without market values there is no ratio list (and no screen).
    assert "abs_log_mv_ratios" not in lv.l8_coverage(raw, raw, uni, facts, {n: "s" for n in names},
                                                            peer_groups_fn=lambda m: {"s": list(m)})[0]
