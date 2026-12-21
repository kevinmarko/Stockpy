"""Tests for L11's books in validation/lab_issuance.py (``low_issuance`` and the
exploratory ``high_issuance``; docs/experiments/l11_net_issuance.md, the
operator's go-ahead of 2026-12-21). Hand-built EDGAR share counts and synthetic
bars only: no network, no database. The lookahead test mutates every fact and
bar after a cutoff and asserts every earlier fill is bit-identical."""
from __future__ import annotations

import copy

import numpy as np
import pandas as pd
import pytest

from validation import lab_issuance as li

CAL = pd.bdate_range("2013-01-02", "2019-12-31")
NAMES = [f"N{i:02d}" for i in range(30)]
SECTORS = {n: f"sec{i % 3}" for i, n in enumerate(NAMES)}
SEC0 = [n for n in NAMES if SECTORS[n] == "sec0"]  # N00, N03, ... N27 (10 names)
FIRST_YEAR, LAST_YEAR = 2013, 2019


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
    return raw, raw * 0.99  # adjusted: a constant dividend factor, no split


def default_growth(name, year):
    """A year's share growth: rank inside the sector, low to high, -5% to +4%."""
    k = NAMES.index(name) // 3
    return -0.05 + 0.01 * k


def facts_for(name, growth):
    """One dei cover-page count filed each 14 February, growing by ``growth(name, year)``."""
    shares, count = [], 1_000_000.0
    for y in range(FIRST_YEAR, LAST_YEAR + 2):
        if y > FIRST_YEAR:
            count *= 1.0 + growth(name, y)
        shares.append({"end": f"{y}-02-01", "val": count, "filed": f"{y}-02-14", "form": "10-K",
                       "accn": f"{name}-{y}"})
    return {"facts": {"dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": shares}}}}}


def all_facts(growth=default_growth):
    return {n: facts_for(n, growth) for n in NAMES}


def quarterly_universe():
    ends = pd.Series(CAL, index=CAL).groupby([CAL.year, CAL.month]).max()
    return {pd.Timestamp(d): tuple(NAMES) for d in ends if pd.Timestamp(d).month in (3, 6, 9, 12)}


def schedules(facts, raw=None, adj=None, params=li.L11Params()):
    if raw is None:
        raw, adj = bars()
    return li.l11_schedules(raw, adj, quarterly_universe(), facts, SECTORS, params=params, peer_groups_fn=groups)


def fill_after(day):
    """The first session after ``day`` (the study's next-session fill)."""
    return CAL[CAL.searchsorted(pd.Timestamp(day), side="right")]


def held_at(built, arm, signal_day):
    return sorted(built["schedules"][arm][fill_after(signal_day)])


# --- selection ---------------------------------------------------------------

def test_low_issuance_holds_each_sectors_lowest_fifth_not_the_markets():
    built = schedules(all_facts())
    held = held_at(built, "low_issuance", "2016-03-31")
    # 10 names per sector: round(0.2 * 10) = 2 from each, the two lowest growth rates (k = 0 and 1).
    assert held == sorted(n for n in NAMES if NAMES.index(n) // 3 in (0, 1))
    assert len(held) == 6 and {SECTORS[n] for n in held} == {"sec0", "sec1", "sec2"}


def test_equal_weight_across_held_names_and_fully_invested():
    built = schedules(all_facts())
    weights = built["schedules"]["low_issuance"][fill_after("2016-03-31")]
    assert all(w == pytest.approx(1 / 6) for w in weights.values()) and len(weights) == 6
    assert sum(weights.values()) == pytest.approx(1.0)


def test_high_issuance_is_the_mirror_tail_and_never_overlaps_low():
    built = schedules(all_facts())
    high = held_at(built, "high_issuance", "2016-03-31")
    assert high == sorted(n for n in NAMES if NAMES.index(n) // 3 in (8, 9))
    assert not set(high) & set(held_at(built, "low_issuance", "2016-03-31"))


def test_a_buyback_is_not_filtered_out_and_negative_issuance_ranks_first():
    built = schedules(all_facts())
    # Every k = 0 name shrank its count 5% a year: the lowest issuance, so held.
    assert {n for n in NAMES if NAMES.index(n) // 3 == 0} <= set(held_at(built, "low_issuance", "2016-03-31"))


def test_outlier_and_multi_class_and_missing_names_are_never_ranked_or_held():
    facts = all_facts()
    # N00 would be the lowest, but its count fell 5x in 2016 (an artifact): unmeasured.
    facts["N00"] = facts_for("N00", lambda n, y: -0.8 if y == 2016 else default_growth(n, y))
    # N03 reports two classes in the 2016 filing: unmeasured.
    f = copy.deepcopy(facts["N03"])
    f["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"].append(
        {"end": "2016-02-01", "val": 3e5, "filed": "2016-02-14", "form": "10-K", "accn": "N03-2016"})
    facts["N03"] = f
    facts["N06"] = None  # a failed fetch
    facts["N09"] = {}  # EDGAR has nothing
    built = schedules(facts)
    row = next(r for r in built["log"] if r["signal_day"] == "2016-03-31")
    assert row["outlier"] == 1 and row["multi_class"] == 1 and row["fetch_failed"] == 1 and row["no_facts"] == 1
    assert row["measured"] == 26 and row["ranked"] == 26
    held = held_at(built, "low_issuance", "2016-03-31")
    assert not {"N00", "N03", "N06", "N09"} & set(held)
    # sec0 has 6 measured names (N12 ... N27) after the four exclusions: 20% rounds to 1, the lowest, N12.
    sec0_held = [n for n in held if SECTORS[n] == "sec0"]
    assert sec0_held == ["N12"]


def test_a_sector_below_five_names_is_not_ranked_and_a_name_without_a_sector_never_held():
    sector_of = dict(SECTORS)
    sector_of["N01"] = None
    raw, adj = bars()
    built = li.l11_schedules(raw, adj, quarterly_universe(), all_facts(), sector_of, params=li.L11Params(),
                             peer_groups_fn=groups)
    assert "N01" not in sorted(built["schedules"]["low_issuance"][fill_after("2016-03-31")])


def test_nothing_ranked_means_cash_never_a_filler():
    built = schedules({n: {} for n in NAMES})  # EDGAR has nothing for anyone
    assert all(w == {} for w in built["schedules"]["low_issuance"].values())
    assert all(r["ranked"] == 0 and r["held_low_issuance"] == 0 for r in built["log"])


# --- the buy/hold band -------------------------------------------------------

def test_a_held_name_stays_inside_the_lowest_40_percent_and_leaves_beyond():
    # Re-rank sec0 in the February 2017 filing: this order is lowest issuance first.
    ranked = ["N12", "N15", "N06", "N00", "N09", "N03", "N18", "N21", "N24", "N27"]
    assert set(ranked) == set(SEC0)

    def growth(name, year):
        if year == 2017 and name in ranked:
            return -0.05 + 0.01 * ranked.index(name)
        return default_growth(name, year)

    built = schedules(all_facts(growth))
    first = [n for n in held_at(built, "low_issuance", "2016-12-30") if SECTORS[n] == "sec0"]
    assert first == ["N00", "N03"]  # k = 0 and 1 at the 2016 filings
    second = [n for n in held_at(built, "low_issuance", "2017-03-31") if SECTORS[n] == "sec0"]
    # N12 and N15 enter (top 2); N00 sits 4th of 10 (inside the lowest 40%): stays; N03 is 6th: sold.
    assert second == ["N00", "N12", "N15"]


# --- no lookahead ------------------------------------------------------------

def test_perturbing_every_fact_and_bar_after_a_signal_leaves_earlier_fills_unchanged():
    raw, adj = bars()
    base = schedules(all_facts(), raw, adj)
    cut = pd.Timestamp("2016-06-30")
    raw2, adj2 = raw.copy(), adj.copy()
    raw2.loc[raw2.index > cut] *= 3.0
    adj2.loc[adj2.index > cut] *= 3.0
    moved = schedules(all_facts(lambda n, y: default_growth(n, y) if y <= 2016 else 0.9 - default_growth(n, y)),
                      raw2, adj2)
    first_after = fill_after(cut)
    for arm in li.ARMS:
        early_b = {d: w for d, w in base["schedules"][arm].items() if d <= first_after}
        early_m = {d: w for d, w in moved["schedules"][arm].items() if d <= first_after}
        assert early_b == early_m and early_b
        assert base["schedules"][arm] != moved["schedules"][arm]  # the perturbation did reach later fills


# --- the comparison start ----------------------------------------------------

def _row(day, members=100, measured=100, ranked=None):
    row = {"signal_day": day, "fill_day": day, "members": members, "measured": measured,
           "with_sector": members, "ranked": measured if ranked is None else ranked, "issuance_median": 0.0}
    for st in li.STATUSES:
        row[st] = 0
    row["ok"] = measured
    row["no_prior_shares"] = members - measured
    return row


def _log(measured_by_year):
    out = []
    for y, share in measured_by_year.items():
        for m, d in ((3, 31), (6, 30), (9, 30), (12, 31)):
            out.append(_row(f"{y}-{m:02d}-{d:02d}", measured=share))
    return out


def test_primary_start_is_the_first_fill_of_the_first_usable_year_and_the_registered_one_is_earlier():
    log = _log({2010: 30, 2011: 60, 2012: 80, 2013: 90})
    for r in log:  # the fill is the next day, here
        r["fill_day"] = (pd.Timestamp(r["signal_day"]) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    sched = {pd.Timestamp(r["fill_day"]): {"A": 1.0} for r in log}
    starts = li.comparison_starts(sched, log)
    assert starts["usable_years"] == [2011, 2012, 2013] and starts["first_usable_year"] == 2011
    assert starts["registered"] == pd.Timestamp("2010-04-01")
    assert starts["primary"] == pd.Timestamp("2011-04-01")


def test_a_book_in_cash_at_the_start_moves_both_starts_to_its_first_invested_fill():
    log = _log({2011: 90, 2012: 90})
    for r in log:
        r["fill_day"] = (pd.Timestamp(r["signal_day"]) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    sched = {pd.Timestamp(r["fill_day"]): ({} if r["signal_day"] < "2012-06-30" else {"A": 1.0}) for r in log}
    starts = li.comparison_starts(sched, log)
    assert starts["registered"] == pd.Timestamp("2012-07-01") == starts["primary"]


def test_no_usable_year_or_no_invested_fill_gives_none_never_a_filler_date():
    log = _log({2011: 20, 2012: 30})
    sched = {pd.Timestamp(r["signal_day"]) + pd.Timedelta(days=1): {"A": 1.0} for r in log}
    assert li.comparison_starts(sched, log)["primary"] is None
    assert li.comparison_starts({}, _log({2011: 90}))["registered"] is None


# --- the books ---------------------------------------------------------------

def test_the_books_are_net_of_costs_and_start_at_the_first_usable_year():
    from execution.cost_model import TieredCostModel

    raw, adj = bars()
    built = li.build_l11_books(raw, adj, quarterly_universe(), all_facts(), SECTORS, TieredCostModel(),
                               peer_groups_fn=groups)
    assert set(built["books"]) == {"low_issuance", "high_issuance"}
    # Pairs a year apart exist from the February 2014 filing; 2013 quarters measure nothing.
    assert built["registered_start"] >= pd.Timestamp("2014-01-01")
    assert built["usable_years"][0] == 2014 and built["comparison_start"] >= built["registered_start"]
    low = built["books"]["low_issuance"]
    assert low.returns.loc[built["comparison_start"]:].notna().all()
    assert built["params"] == li.L11Params()
    gross = low.gross_returns.loc[built["comparison_start"]:]
    net = low.returns.loc[built["comparison_start"]:]
    assert float(net.sum()) < float(gross.sum())  # costs were charged
