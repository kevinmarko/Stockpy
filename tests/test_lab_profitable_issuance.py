"""Tests for validation/lab_profitable_issuance.py (paper lab L20). Synthetic
``companyfacts`` dicts and bars only: no network, no database, no return."""
from __future__ import annotations

import copy
import math

import pandas as pd
import pytest

from validation import lab_books
from validation import lab_issuance as li
from validation import lab_profitable_issuance as lp
from validation import lab_quality

DAY = pd.Timestamp("2021-06-30")
CAL = pd.bdate_range("2013-06-01", "2023-12-29")
NEW_FILED = pd.Timestamp("2021-02-15")


def _iso(d):
    return pd.Timestamp(d).strftime("%Y-%m-%d")


def _sh(filed, val, accn=None):
    filed = pd.Timestamp(filed)
    return {"end": _iso(filed - pd.Timedelta(days=10)), "val": val, "filed": _iso(filed), "form": "10-K",
            "accn": accn or f"sh-{_iso(filed)}"}


def _annual(year, gp, assets, filed=None):
    """A fiscal year's GrossProfit and year-end Assets, filed the next February."""
    filed = filed or f"{year + 1}-02-15"
    return ({"start": f"{year}-01-01", "end": f"{year}-12-31", "val": gp, "filed": filed, "form": "10-K"},
            {"end": f"{year}-12-31", "val": assets, "filed": filed, "form": "10-K"})


def _facts(shares, gp=0.3, years=(2020,), ns="us-gaap"):
    """``shares`` = dei points; ``gp`` = gross profitability of every year in ``years``."""
    flows, assets = zip(*[_annual(y, gp * 1000.0, 1000.0) for y in years]) if years else ((), ())
    out = {"facts": {}}
    if shares:
        out["facts"]["dei"] = {"EntityCommonStockSharesOutstanding": {"units": {"shares": list(shares)}}}
    if years:
        out["facts"][ns] = {"GrossProfit": {"units": {"USD": list(flows)}}, "Assets": {"units": {"USD": list(assets)}}}
    return out


def _co(gp=0.3, ratio=1.0, gap=1826, new_filed=NEW_FILED, **kw):
    """Shares grew by ``ratio`` over ``gap`` days between the two filed dates."""
    return _facts([_sh(new_filed - pd.Timedelta(days=gap), 1e6), _sh(new_filed, 1e6 * ratio)], gp=gp, **kw)


def _split_frame(names, split=None, cal=CAL):
    """A split index from flat bars; ``split`` = {name: (day, raw price factor)}."""
    adj = pd.DataFrame(50.0, index=cal, columns=list(names))
    raw = adj.copy()
    for name, (day, ratio) in (split or {}).items():
        raw.loc[pd.Timestamp(day):, name] *= ratio
    return lab_quality.split_index(raw, adj, li.SPLIT_THRESHOLD)


def _score(facts, groups=None, day=DAY, splits=None, members=None, **kw):
    members = list(facts) if members is None else members
    groups = {"g": list(members)} if groups is None else groups
    splits = _split_frame(members) if splits is None else splits
    return lp.ProfitableIssuanceScorer(facts, splits, **kw)(members, day, groups)


def _status(facts_one, **kw):
    return _score({"A": facts_one}, **kw).at["A", "status"]


# --- constants ---------------------------------------------------------------

def test_constants():
    p = lp.L20Params()
    assert p.issuance == lp.FIVE_YEAR
    assert (lp.FIVE_YEAR.old_min_gap_days, lp.FIVE_YEAR.old_max_gap_days) == (1791, 1916)
    assert (lp.FIVE_YEAR.outlier_abs_ln, lp.FIVE_YEAR.max_input_age_days) == (1.6, 400)
    assert lp.FIVE_YEAR.split_threshold == li.SPLIT_THRESHOLD and p.max_period_age_days == 460
    assert lp.STATUSES == ("error", "fetch_failed", "no_facts", "no_gross_profitability", "multi_class", "no_shares",
                           "stale_shares", "no_prior_shares", "no_split_data", "outlier", "no_group", "ok")
    assert lp.SIDES == ("profitable", "low_issuance")
    assert len(lp.FACT_CONCEPTS) == len(set(lp.FACT_CONCEPTS))
    assert set(li.SHARE_CONCEPTS) <= set(lp.FACT_CONCEPTS)
    assert ("us-gaap", "GrossProfit") in lp.FACT_CONCEPTS and ("ifrs-full", "Revenue") in lp.FACT_CONCEPTS


# --- the score ---------------------------------------------------------------

def _two_groups():
    facts = {
        # group x: gross profitability .1 .3 .3 .5; share ratios 0.9 1.0 1.2 1.1
        "A": _co(0.1, 0.9), "B": _co(0.3, 1.0), "C": _co(0.3, 1.2), "D": _co(0.5, 1.1),
        # group y
        "E": _co(0.9, 1.3), "F": _co(0.2, 0.8),
    }
    return facts, {"x": ["A", "B", "C", "D"], "y": ["E", "F"]}


def test_two_group_known_answer_with_a_tie():
    facts, groups = _two_groups()
    out = _score(facts, groups)
    assert list(out.columns) == ["score", "status", "profitable", "low_issuance"]
    assert list(out.index) == list("ABCDEF") and set(out["status"]) == {"ok"}
    assert out["profitable"].tolist() == pytest.approx([0.25, 0.625, 0.625, 1.0, 1.0, 0.5])
    assert out["low_issuance"].tolist() == pytest.approx([1.0, 0.75, 0.25, 0.5, 0.5, 1.0])
    assert out["score"].tolist() == pytest.approx([0.625, 0.6875, 0.4375, 0.75, 0.75, 0.75])


def test_members_order_and_str_index():
    facts, groups = _two_groups()
    out = _score(facts, groups, members=list("FDBACE"))
    assert list(out.index) == list("FDBACE") and all(isinstance(i, str) for i in out.index)


def test_a_name_with_only_one_figure_changes_nobodys_score():
    facts, groups = _two_groups()
    clean = _score(facts, groups)
    facts["ONLYGP"] = _facts([_sh(NEW_FILED, 1e6)], gp=5.0)
    facts["ONLYSH"] = _co(0.3, 0.5, years=())
    groups["x"] += ["ONLYGP", "ONLYSH"]
    out = _score(facts, groups)
    assert out.at["ONLYGP", "status"] == "no_prior_shares"
    assert out.at["ONLYSH", "status"] == "no_gross_profitability"
    assert out.loc[["ONLYGP", "ONLYSH"], ["score", *lp.SIDES]].isna().all().all()
    pd.testing.assert_frame_equal(out.loc[clean.index], clean, check_exact=True)


def test_a_buyback_beats_an_issuer():
    out = _score({"BUY": _co(0.3, 0.9), "ISS": _co(0.3, 1.1)})
    assert out.at["BUY", "low_issuance"] > out.at["ISS", "low_issuance"]
    assert out.at["BUY", "score"] > out.at["ISS", "score"]


def test_no_group():
    out = _score({"A": _co(), "B": _co()}, {"g": ["A"]})
    assert out.at["B", "status"] == "no_group" and math.isnan(out.at["B", "score"])
    assert out.at["A", "score"] == 1.0


def test_a_name_in_two_groups_raises():
    with pytest.raises(ValueError):
        _score({"A": _co()}, {"g": ["A"], "h": ["A"]})


def test_no_members_gives_an_empty_frame():
    out = _score({}, {}, members=[], splits=_split_frame(["A"]))
    assert out.empty and list(out.columns) == list(lp.COLUMNS)


# --- statuses ----------------------------------------------------------------

def test_missing_facts_and_one_malformed_filer():
    facts = {"NONE": None, "EMPTY": {}, "BAD": {"facts": "nonsense"}, "LIST": [1], "OK": _co()}
    out = _score(facts, members=["NONE", "EMPTY", "BAD", "LIST", "ABSENT", "OK"], splits=_split_frame(["OK"]))
    assert out["status"].tolist() == ["fetch_failed", "no_facts", "error", "error", "fetch_failed", "ok"]
    assert out.loc[out["status"] != "ok", ["score", *lp.SIDES]].isna().all().all()


@pytest.mark.parametrize("gap,expected", [(1790, "no_prior_shares"), (1791, "ok"), (1916, "ok"),
                                          (1917, "no_prior_shares")])
def test_five_year_gap_edges(gap, expected):
    assert _status(_co(gap=gap)) == expected


def test_outlier_edge():
    assert math.log(math.exp(1.6)) == 1.6
    at = _facts([_sh(NEW_FILED - pd.Timedelta(days=1826), 1.0), _sh(NEW_FILED, math.exp(1.6))])
    assert _status(at) == "ok"
    assert _status(_co(ratio=math.exp(1.6001))) == "outlier"
    assert _status(_co(ratio=math.exp(-1.6001))) == "outlier"
    assert _status(_co(ratio=math.exp(1.2))) == "ok"  # past L11's one-year limit of 1.0


def test_a_split_inside_the_five_years_is_adjusted():
    facts = {"A": _co(ratio=2.2), "B": _co(ratio=1.0)}
    split = _split_frame(["A", "B"], {"A": ("2018-05-01", 0.5)})
    out = _score(facts, splits=split)
    # A's 2.2x is a 2-for-1 split and 10% issuance, so B (none) still ranks above it.
    assert out["status"].tolist() == ["ok", "ok"]
    assert out.at["B", "low_issuance"] > out.at["A", "low_issuance"]
    flat = _score(facts, splits=_split_frame(["A", "B"]))
    assert flat.at["A", "status"] == "ok" and flat.at["A", "low_issuance"] == out.at["A", "low_issuance"]
    big = {"A": _co(ratio=8.0)}
    assert _status(big["A"]) == "outlier"
    assert _score(big, splits=_split_frame(["A"], {"A": ("2018-05-01", 0.125)})).at["A", "status"] == "ok"


def test_no_split_column_is_no_split_data():
    assert _status(_co(), splits=_split_frame(["Z"])) == "no_split_data"


def test_stale_share_count():
    assert _status(_co(new_filed=DAY - pd.Timedelta(days=400))) == "ok"
    assert _status(_co(new_filed=DAY - pd.Timedelta(days=401))) == "stale_shares"


def test_stale_profitability():
    facts = {"A": _co(new_filed=pd.Timestamp("2022-02-15"))}  # fiscal 2020 is the latest statement
    end = pd.Timestamp("2020-12-31")
    fresh = _score(facts, day=end + pd.Timedelta(days=460))
    assert fresh.at["A", "status"] == "ok"
    stale = _score(facts, day=end + pd.Timedelta(days=461))
    assert stale.at["A", "status"] == "no_gross_profitability"


def test_multi_class():
    facts = _co()
    pts = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
    pts.append(dict(pts[-1]))
    assert _status(facts) == "multi_class"


def test_no_shares():
    assert _status(_facts([])) == "no_shares"


def test_ifrs_filer_is_read():
    assert _status(_co(ns="ifrs-full")) == "ok"


def test_trimming_to_fact_concepts_changes_nothing():
    facts, groups = _two_groups()
    noisy = copy.deepcopy(facts)
    for f in noisy.values():
        f["facts"]["us-gaap"]["Goodwill"] = {"units": {"USD": [{"end": "2020-12-31", "val": 1, "filed": "2021-02-15"}]}}
    trimmed = {s: {"facts": {ns: {c: v for c, v in body.items() if (ns, c) in lp.FACT_CONCEPTS}
                             for ns, body in f["facts"].items()}} for s, f in noisy.items()}
    pd.testing.assert_frame_equal(_score(trimmed, groups), _score(noisy, groups), check_exact=True)


# --- no lookahead ------------------------------------------------------------

NAMES = ["A", "B", "C", "IFRS"]
GROUPS = {"g": NAMES}


def _history(gp, ratio, ns="us-gaap"):
    """Yearly counts and statements 2014..2021, so early days have a five-year pair."""
    shares = [_sh(f"{y}-02-15", 1e6 * ratio ** (y - 2014)) for y in range(2014, 2022)]
    return _facts(shares, gp=gp, years=tuple(range(2013, 2021)), ns=ns)


def _world():
    facts = {"A": _history(0.1, 1.02), "B": _history(0.3, 0.97), "C": _history(0.5, 1.05),
             "IFRS": _history(0.2, 1.0, ns="ifrs-full")}
    adj = pd.DataFrame(50.0, index=CAL, columns=NAMES)
    raw = adj.copy()
    raw.loc["2016-05-02":, "A"] *= 0.5
    return facts, raw, adj


def _perturb(facts, raw, adj, day):
    """Mutate and append every fact filed after ``day`` and every bar after it."""
    facts = copy.deepcopy(facts)
    later = _iso(day + pd.Timedelta(days=1))
    for sym, f in facts.items():
        for body in f["facts"].values():
            for concept in body.values():
                for points in concept["units"].values():
                    for p in points:
                        if p["filed"] > _iso(day):
                            p["val"] = p["val"] * 7.0 + 3.0
                    # restatements of everything already public, filed later
                    points += [{**p, "val": p["val"] * 11.0, "filed": later, "accn": "late"} for p in list(points)]
        if sym == "IFRS":  # a later switch of taxonomy
            flow, assets = _annual(2020, 900.0, 1000.0, filed=later)
            f["facts"]["us-gaap"] = {"GrossProfit": {"units": {"USD": [flow]}},
                                     "Assets": {"units": {"USD": [assets]}}}
    raw, adj = raw.copy(), adj.copy()
    after = raw.index > day
    raw.loc[after] *= 0.25
    adj.loc[after] *= 3.0
    return facts, raw, adj


def _lookahead_clean(cls, day):
    """The one check: is ``cls``'s answer on ``day`` bit-identical after perturbing the future?"""
    facts, raw, adj = _world()
    out = []
    for f, r, a in ((facts, raw, adj), _perturb(facts, raw, adj, day)):
        out.append(cls(f, lab_quality.split_index(r, a, li.SPLIT_THRESHOLD))(NAMES, day, GROUPS))
    try:
        pd.testing.assert_frame_equal(out[0], out[1], check_exact=True)
    except AssertionError:
        return False
    return True


PERTURB_DAYS = [pd.Timestamp(d) for d in ("2019-06-28", "2020-03-31")]


@pytest.mark.parametrize("day", PERTURB_DAYS)
def test_perturbing_the_future_leaves_the_result_bit_identical(day):
    facts, raw, adj = _world()
    base = lp.ProfitableIssuanceScorer(facts, lab_quality.split_index(raw, adj, li.SPLIT_THRESHOLD))
    assert set(base(NAMES, day, GROUPS)["status"]) == {"ok"}  # the check is not vacuous
    assert _lookahead_clean(lp.ProfitableIssuanceScorer, day)


class _LeakyProfitability(lp.ProfitableIssuanceScorer):
    def _gross_profitability(self, symbol, facts, day):
        return super()._gross_profitability(symbol, facts, day + pd.Timedelta(days=400))


class _LeakyTaxonomy(lp.ProfitableIssuanceScorer):
    def _visible(self, facts, day):
        return facts


class _LeakySplits(lp.ProfitableIssuanceScorer):
    def __init__(self, facts, splits):
        super().__init__(facts, splits.shift(-400).ffill())  # reads bars 400 sessions ahead


@pytest.mark.parametrize("leaky", [_LeakyProfitability, _LeakyTaxonomy, _LeakySplits])
def test_the_perturbation_check_catches_a_leaky_variant(leaky):
    assert not _lookahead_clean(leaky, PERTURB_DAYS[0])


# --- memo --------------------------------------------------------------------

def test_memo_equals_no_memo_over_many_days():
    facts, raw, adj = _world()
    # C stops filing statements and shares, so the age limits bite between filings.
    facts["C"]["facts"]["us-gaap"] = {k: {"units": {"USD": v["units"]["USD"][:6]}}
                                      for k, v in facts["C"]["facts"]["us-gaap"].items()}
    # B's 2019 statement is filed very late: its period passes the age limit with no new filing.
    for concept in facts["B"]["facts"]["us-gaap"].values():
        concept["units"]["USD"][-2]["filed"] = "2020-11-02"
    splits = lab_quality.split_index(raw, adj, li.SPLIT_THRESHOLD)
    with_memo = lp.ProfitableIssuanceScorer(facts, splits)
    without = lp.ProfitableIssuanceScorer(facts, splits, memo=False)
    days = list(pd.date_range("2013-07-01", "2023-06-30", freq="9D"))
    seen = set()
    for day in days + days[::-7]:
        a, b = with_memo(NAMES, day, GROUPS), without(NAMES, day, GROUPS)
        pd.testing.assert_frame_equal(a, b, check_exact=True)
        seen.update(a["status"])
    assert {"ok", "no_gross_profitability", "no_prior_shares"} <= seen
    assert with_memo._share_memo.hits > 0 and len(with_memo._gp) < len(days) * len(NAMES)


# --- ties --------------------------------------------------------------------

def test_equal_rank_sums_are_the_same_float_and_order_by_symbol():
    """Ranks (1, 5) and (2, 4) of five: (.2 + 1.0) / 2 and (.4 + .8) / 2 differ in floating point."""
    facts = {"A": _co(0.1, 0.80), "B": _co(0.2, 0.85), "C": _co(0.3, 0.90), "D": _co(0.4, 0.95),
             "E": _co(0.5, 1.00)}
    out = _score(facts)
    assert out["profitable"].tolist() == [0.2, 0.4, 0.6, 0.8, 1.0]
    assert out["low_issuance"].tolist() == [1.0, 0.8, 0.6, 0.4, 0.2]
    assert out["score"].tolist() == [0.6] * 5
    assert lab_books.rank_members(out["score"][::-1], out.index) == list("ABCDE")


# --- the name's own first bar ------------------------------------------------

def _listed_2017():
    """OLD is listed 2017-06-01: the 4-for-1 between its two counts cannot be seen. NEW has every bar."""
    counts = [_sh("2015-10-30", 100e6), _sh("2020-10-30", 400e6)]
    facts = {"OLD": _facts(counts), "NEW": _facts(counts)}
    adj = pd.DataFrame(50.0, index=CAL, columns=["OLD", "NEW"])
    adj.loc[:"2017-05-31", "OLD"] = float("nan")
    return facts, adj.copy(), adj


def test_a_count_from_before_the_first_bar_is_no_split_data():
    facts, raw, adj = _listed_2017()
    splits = lab_quality.split_index(raw, adj, li.SPLIT_THRESHOLD)
    groups = {"x": ["OLD"], "y": ["NEW"]}
    blind = lp.ProfitableIssuanceScorer(facts, splits)(["OLD", "NEW"], DAY, groups)
    assert blind["status"].tolist() == ["ok", "ok"]          # the defect, without first_bar
    first = lp.first_bars(raw, adj)
    assert first == {"OLD": pd.Timestamp("2017-06-01"), "NEW": CAL[0]}
    out = lp.ProfitableIssuanceScorer(facts, splits, first_bar=first)(["OLD", "NEW"], DAY, groups)
    assert out["status"].tolist() == ["no_split_data", "ok"]
    pd.testing.assert_series_equal(out.loc["NEW"], blind.loc["NEW"], check_exact=True)
    for none in ({"NEW": CAL[0]}, {"NEW": CAL[0], "OLD": pd.NaT}):
        got = lp.ProfitableIssuanceScorer(facts, splits, first_bar=none)(["OLD", "NEW"], DAY, groups)
        assert got["status"].tolist() == ["no_split_data", "ok"]


@pytest.mark.parametrize("first, expected", [("2015-10-20", "ok"), ("2015-10-21", "no_split_data")])
def test_the_first_bar_edge_is_the_cover_date(first, expected):
    facts, _raw, _adj = _listed_2017()
    out = _score({"A": facts["NEW"]}, splits=_split_frame(["A"]), first_bar={"A": pd.Timestamp(first)})
    assert out.at["A", "status"] == expected


def test_first_bars_needs_both_closes_above_zero():
    cal = pd.bdate_range("2020-01-01", periods=4)
    raw = pd.DataFrame({"A": [float("nan"), 0.0, 1.0, 1.0], "B": [1.0] * 4, "C": [1.0] * 4}, index=cal)
    adj = pd.DataFrame({"A": [1.0] * 4, "B": [float("nan"), 1.0, 1.0, 1.0], "C": [-1.0] * 4}, index=cal)
    assert lp.first_bars(raw, adj) == {"A": cal[2], "B": cal[1]}


@pytest.mark.parametrize("day", PERTURB_DAYS)
def test_first_bar_adds_no_lookahead(day):
    facts, raw, adj = _world()
    out = []
    for f, r, a in ((facts, raw, adj), _perturb(facts, raw, adj, day)):
        scorer = lp.ProfitableIssuanceScorer(f, lab_quality.split_index(r, a, li.SPLIT_THRESHOLD),
                                             first_bar=lp.first_bars(r, a))
        out.append(scorer(NAMES, day, GROUPS))
    assert set(out[0]["status"]) == {"ok"}
    pd.testing.assert_frame_equal(out[0], out[1], check_exact=True)


# --- only the rows SNEQR's reader can use ------------------------------------

class _EveryRow(lp.ProfitableIssuanceScorer):
    """The plain path: every point filed by the day."""

    def _visible(self, facts, day):
        out = {}
        for ns, concept, unit, p in self._sneqr_points(facts):
            if lp._day(p.get("filed")) is not None and lp._day(p.get("filed")) <= day:
                out.setdefault(ns, {}).setdefault(concept, {"units": {}})["units"].setdefault(unit, []).append(p)
        return {"facts": out}


def test_the_latest_rows_give_the_same_answers_as_every_row():
    facts, raw, adj = _world()
    for f in facts.values():
        for body in f["facts"].values():
            for concept in body.values():
                for points in concept["units"].values():
                    points += [{**p, "val": p["val"] * 1.5, "filed": "2020-03-02"} for p in points[::2]]
                    points += [{**p, "val": None, "filed": "2020-09-01"} for p in points[:3]]
    splits = lab_quality.split_index(raw, adj, li.SPLIT_THRESHOLD)
    fast, plain = lp.ProfitableIssuanceScorer(facts, splits), _EveryRow(facts, splits)
    seen = set()
    for day in pd.date_range("2013-07-01", "2023-06-30", freq="23D"):
        a = fast(NAMES, day, GROUPS)
        pd.testing.assert_frame_equal(a, plain(NAMES, day, GROUPS), check_exact=True)
        seen.update(a["status"])
    assert "ok" in seen
