"""Tests for validation/lab_events.py: paper lab L7's coverage-only pass
(usable FMP /earnings rows, coverage by year, the 80% window rule, the split
check). Synthetic rows and bars only; no network, no database."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_events as le

AS_OF = pd.Timestamp("2026-11-20")


def _row(date, eps=1.0, est=0.9, rev=100.0, rev_est=95.0, sym="AAA"):
    return {"symbol": sym, "event_date": date, "eps_actual": eps, "eps_estimated": est,
            "revenue_actual": rev, "revenue_estimated": rev_est}


def _reason(row, as_of=AS_OF):
    es = le.usable_events([row], as_of=as_of)
    return es.rows["drop_reason"].iloc[0]


# --- usable rows: each registered drop rule ---------------------------------

def test_a_normal_row_is_usable():
    assert _reason(_row("2024-02-01")) is None


@pytest.mark.parametrize("row,reason", [
    (_row("not a date"), "bad_date"),
    (_row(None), "bad_date"),
    (_row("2026-12-01"), "after_as_of"),
    (_row("1992-11-02"), "before_1993"),
    (_row("2024-03-31"), "quarter_end_date"),
    (_row("2024-06-30"), "quarter_end_date"),
    (_row("2024-09-30"), "quarter_end_date"),
    (_row("2024-12-31"), "quarter_end_date"),
    (_row("2024-02-01", eps=None), "null_actual"),
    (_row("2024-02-01", est=None), "null_estimate"),
    (_row("2024-02-01", eps=1.0, est=1.0, rev=100.0, rev_est=100.0), "filled_estimate"),
])
def test_each_drop_rule(row, reason):
    assert _reason(row) == reason


def test_1993_itself_and_other_month_ends_are_kept():
    assert _reason(_row("1993-01-01")) is None
    assert _reason(_row("2024-04-30")) is None  # a month end, not a quarter end
    assert _reason(_row("2024-03-30")) is None


def test_filled_estimate_needs_both_exact_matches():
    # EPS in line but revenue differs: a real in-line report, kept.
    assert _reason(_row("2024-02-01", eps=1.0, est=1.0, rev=101.0, rev_est=100.0)) is None
    # Revenue in line but EPS differs: kept.
    assert _reason(_row("2024-02-01", eps=1.1, est=1.0, rev=100.0, rev_est=100.0)) is None
    # A missing revenue value is one match only, never read as a second one.
    assert _reason(_row("2024-02-01", eps=1.0, est=1.0, rev=None, rev_est=None)) is None
    # Exact, not approximate.
    assert _reason(_row("2024-02-01", eps=1.0, est=1.0000001, rev=100.0, rev_est=100.0)) is None


def test_no_as_of_keeps_future_rows_with_actuals():
    assert _reason(_row("2026-12-01"), as_of=None) is None


def test_a_null_stays_missing_never_zero():
    es = le.usable_events([_row("2024-02-01", eps=None)], as_of=AS_OF)
    assert math.isnan(es.rows["eps_actual"].iloc[0])


def test_first_failing_rule_wins_so_each_row_counts_once():
    # A pre-1993 quarter-end row with a null actual counts as before_1993 only.
    assert _reason(_row("1992-12-31", eps=None)) == "before_1993"
    # A future scheduled row (null actual) counts as after_as_of.
    assert _reason(_row("2027-02-01", eps=None)) == "after_as_of"


def test_a_duplicate_date_keeps_the_first_usable_row():
    rows = [_row("2024-02-01", eps=None), _row("2024-02-01", eps=1.5), _row("2024-02-01", eps=2.0),
            _row("2024-02-01", eps=3.0, sym="BBB")]
    es = le.usable_events(rows, as_of=AS_OF)
    assert list(es.rows["drop_reason"]) == ["null_actual", None, "duplicate_date", None]
    assert es.usable["eps_actual"].tolist() == [1.5, 3.0]


def test_drops_are_counted_by_reason_and_year():
    rows = [_row("2023-02-01"), _row("2023-03-31"), _row("2023-05-01", eps=None),
            _row("2024-02-01", eps=1.0, est=1.0, rev=5.0, rev_est=5.0), _row("2024-05-01"), _row("bad")]
    table = {r["year"]: r for r in le.usable_events(rows, as_of=AS_OF).drops_by_year()}
    assert set(table) == {2023, 2024, None}
    assert table[2023]["rows"] == 3 and table[2023]["usable"] == 1
    assert table[2023]["quarter_end_date"] == 1 and table[2023]["null_actual"] == 1
    assert table[2024]["filled_estimate"] == 1 and table[2024]["usable"] == 1
    assert table[None]["bad_date"] == 1
    for r in table.values():
        assert r["usable"] + sum(r[k] for k in le.DROP_REASONS) == r["rows"]


def test_events_frame_takes_the_cache_mapping_and_fills_the_symbol():
    frame = le.events_frame({"aaa": [{"event_date": "2024-02-01", "eps_actual": 1, "eps_estimated": 1.1}]})
    assert frame["symbol"].tolist() == ["AAA"]
    assert math.isnan(frame["revenue_actual"].iloc[0])


# --- coverage by year ----------------------------------------------------------

def _universe():
    return {
        pd.Timestamp("2019-12-31"): ("A", "B", "C", "D"),
        pd.Timestamp("2020-01-31"): ("A", "B", "C", "D"),
        pd.Timestamp("2020-06-30"): ("A", "B", "C", "E"),  # D leaves, E joins
    }


def _usable(pairs):
    return le.usable_events([_row(d, sym=s) for s, d in pairs], as_of=AS_OF).usable


def test_coverage_counts_names_with_an_event_while_members():
    ev = _usable([("A", "2020-02-10"), ("B", "2020-07-15"),
                  ("D", "2020-08-01"),   # after D left: not a member then
                  ("E", "2020-03-02"),   # before E joined
                  ("C", "2020-01-05")])  # carried-in December rebuild is in force
    table = {r["year"]: r for r in le.coverage_by_year(ev, _universe())}
    # 2020's names: every member of a rebuild in force in 2020 (Dec 2019 carried in).
    assert table[2020]["names"] == 5
    assert table[2020]["with_event"] == 3  # A, B, C
    assert table[2020]["coverage"] == pytest.approx(3 / 5)
    assert table[2019]["names"] == 4 and table[2019]["with_event"] == 0
    assert table[2019]["coverage"] == 0.0


def test_coverage_years_run_to_the_end_and_a_year_with_no_names_is_none():
    table = le.coverage_by_year(_usable([("A", "2021-02-10")]), _universe(), end=pd.Timestamp("2021-06-30"))
    by = {r["year"]: r for r in table}
    assert sorted(by) == [2019, 2020, 2021]
    assert by[2021]["names"] == 4 and by[2021]["with_event"] == 1  # the June 2020 rebuild carried in
    assert le.coverage_by_year(_usable([]), {}) == []


def test_events_before_the_first_rebuild_are_not_counted():
    table = {r["year"]: r for r in le.coverage_by_year(_usable([("A", "2019-06-01")]), _universe())}
    assert table[2019]["with_event"] == 0


# --- the window rule ---------------------------------------------------------------

def _table(cov):
    return [{"year": y, "coverage": c} for y, c in cov.items()]


def test_window_floor_is_2005_when_every_year_passes():
    t = _table({y: 0.95 for y in range(1995, 2027)})
    w = le.window_start(t, end=pd.Timestamp("2026-11-20"))
    assert w["start_year"] == 2005 and w["start_date"] == "2005-01-01"
    assert w["years"] == pytest.approx((pd.Timestamp("2026-11-20") - pd.Timestamp("2005-01-01")).days / 365.25)
    assert w["paper"] is True and w["reason"] is None


def test_a_dip_year_moves_the_start_past_it():
    cov = {y: 0.9 for y in range(2003, 2027)}
    cov[2009] = 0.79  # one year below 80%
    w = le.window_start(_table(cov), end=pd.Timestamp("2026-11-20"))
    assert w["start_year"] == 2010
    cov[2009] = 0.80  # exactly 80% passes
    assert le.window_start(_table(cov))["start_year"] == 2005


def test_the_start_year_itself_must_pass_and_a_gap_year_fails():
    cov = {y: 0.9 for y in range(2005, 2027)}
    del cov[2012]
    assert le.window_start(_table(cov))["start_year"] == 2013
    cov = {y: 0.9 for y in range(2005, 2027)}
    cov[2014] = None
    assert le.window_start(_table(cov))["start_year"] == 2015


def test_fewer_than_8_years_is_no_paper():
    cov = {y: 0.5 for y in range(2005, 2027)}
    cov.update({2020: 0.85, 2021: 0.85, 2022: 0.9, 2023: 0.9, 2024: 0.9, 2025: 0.9, 2026: 0.9})
    w = le.window_start(_table(cov), end=pd.Timestamp("2026-11-20"))
    assert w["start_year"] == 2020 and w["years"] < 8
    assert w["paper"] is False and "no paper" in w["reason"]
    # Counting whole table years instead when no end is given: 7 years, still no paper.
    assert le.window_start(_table(cov))["years"] == 7.0


def test_no_qualifying_year_gives_no_start():
    cov = {y: 0.9 for y in range(2005, 2026)}
    cov[2026] = 0.5  # the last year fails: nothing after which every year passes
    w = le.window_start(_table(cov))
    assert w["start_year"] is None and w["paper"] is False
    assert le.window_start([])["start_year"] is None


# --- split check -------------------------------------------------------------------

def _bars_with_split(day="2020-06-15", ratio=0.5):
    cal = pd.bdate_range("2019-01-01", "2021-12-31")
    adj = pd.DataFrame({"AAA": 100.0, "BBB": 50.0}, index=cal)
    raw = adj.copy()
    raw.loc[pd.Timestamp(day):, "AAA"] *= ratio  # a 2-for-1 split for ratio 0.5
    return raw, adj


def test_split_days_finds_the_split_and_its_share_factor():
    raw, adj = _bars_with_split()
    days = le.split_days(raw, adj)
    assert list(days) == ["AAA"]
    (day, factor), = days["AAA"]
    assert day == pd.Timestamp("2020-06-15") and factor == pytest.approx(2.0)
    raw2, adj2 = _bars_with_split(ratio=10.0)  # a 1-for-10 reverse split
    assert le.split_days(raw2, adj2)["AAA"][0][1] == pytest.approx(0.1)


def _events_for(pre_eps, post_eps, sym="AAA"):
    return _usable_rows([_row("2020-02-10", eps=pre_eps, sym=sym), _row("2020-05-05", eps=pre_eps, sym=sym),
                         _row("2020-08-04", eps=post_eps, sym=sym), _row("2020-11-03", eps=post_eps, sym=sym)])


def _usable_rows(rows):
    return le.usable_events(rows, as_of=AS_OF)


def test_eps_not_split_adjusted_is_flagged_and_its_pre_split_events_dropped():
    raw, adj = _bars_with_split()
    es = _events_for(2.0, 1.02)  # ratio about 2 against a 2-for-1 split
    rows, cutoffs = le.split_check(es.usable, le.split_days(raw, adj))
    assert len(rows) == 1 and rows[0]["flagged"] and rows[0]["status"] == "not_adjusted"
    assert rows[0]["ratio"] == pytest.approx(2.0 / 1.02)
    assert rows[0]["pre_event"] == "2020-05-05" and rows[0]["post_event"] == "2020-08-04"
    assert cutoffs == {"AAA": pd.Timestamp("2020-06-15")}
    after = le.apply_split_cutoffs(es, cutoffs)
    assert after.usable["event_date"].min() == pd.Timestamp("2020-08-04")
    counts = {r["year"]: r for r in after.drops_by_year()}
    assert counts[2020]["split_unadjusted"] == 2 and counts[2020]["usable"] == 2
    assert es.usable.shape[0] == 4  # the original set is not changed


def test_split_adjusted_eps_is_not_flagged():
    raw, adj = _bars_with_split()
    es = _events_for(1.0, 1.1)
    rows, cutoffs = le.split_check(es.usable, le.split_days(raw, adj))
    assert not rows[0]["flagged"] and rows[0]["status"] == "adjusted" and cutoffs == {}
    assert le.apply_split_cutoffs(es, cutoffs).usable.shape[0] == 4


def test_the_flag_is_whichever_of_factor_and_one_is_nearer_on_a_log_scale():
    raw, adj = _bars_with_split()
    days = le.split_days(raw, adj)
    just_over = math.sqrt(2.0) * 1.01
    just_under = math.sqrt(2.0) * 0.99
    assert le.split_check(_events_for(just_over, 1.0).usable, days)[0][0]["flagged"]
    assert not le.split_check(_events_for(just_under, 1.0).usable, days)[0][0]["flagged"]


def test_undetermined_splits_are_listed_not_flagged():
    raw, adj = _bars_with_split()
    days = le.split_days(raw, adj)
    neg = le.split_check(_events_for(-0.5, 1.0).usable, days)
    assert neg[0][0]["status"] == "undetermined" and not neg[0][0]["flagged"] and neg[1] == {}
    only_pre = _usable_rows([_row("2020-02-10", eps=2.0)])
    rows, cutoffs = le.split_check(only_pre.usable, days)
    assert rows[0]["status"] == "undetermined" and "one side" in rows[0]["note"] and cutoffs == {}
    zero_post = le.split_check(_events_for(1.0, 0.0).usable, days)
    assert zero_post[0][0]["status"] == "undetermined"
    # A name with a split but no events, or events but no split, is not listed.
    assert le.split_check(_events_for(2.0, 1.0, sym="BBB").usable, days) == ([], {})


def test_the_latest_flagged_split_sets_the_cutoff():
    cal = pd.bdate_range("2019-01-01", "2022-12-31")
    adj = pd.DataFrame({"AAA": 100.0}, index=cal)
    raw = adj.copy()
    raw.loc[pd.Timestamp("2020-06-15"):, "AAA"] *= 0.5
    raw.loc[pd.Timestamp("2021-06-15"):, "AAA"] *= 0.5
    es = _usable_rows([_row(d, eps=e) for d, e in [("2020-05-05", 4.0), ("2020-08-04", 2.0),
                                                   ("2021-05-04", 2.0), ("2021-08-03", 1.0)]])
    rows, cutoffs = le.split_check(es.usable, le.split_days(raw, adj))
    assert [r["flagged"] for r in rows] == [True, True]
    assert cutoffs == {"AAA": pd.Timestamp("2021-06-15")}
    assert le.apply_split_cutoffs(es, cutoffs).usable["event_date"].tolist() == [pd.Timestamp("2021-08-03")]


def test_no_split_in_flat_bars():
    cal = pd.bdate_range("2020-01-01", periods=50)
    flat = pd.DataFrame({"AAA": np.linspace(10, 11, 50)}, index=cal)
    assert le.split_days(flat, flat) == {}
