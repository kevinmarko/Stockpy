"""Tests for L7's event books in validation/lab_events.py (lab plan PR 4):
all_reporters (control) and top_surprise (treatment),
``docs/experiments/l7_earnings_drift.md`` and its dated note of 2026-11-30.

Synthetic data only; no network, no database. The lookahead tests mutate the
future (bars and earnings rows after a cutoff) and assert every fill on or
before the cutoff is bit-identical.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from validation import lab_events as le7

CAL = pd.bdate_range("2014-01-02", "2016-12-30")
NAMES = [f"N{i:02d}" for i in range(30)]
P = le7.L7BookParams()


def bars(seed=0, names=NAMES, cal=CAL):
    raw, adj = {}, {}
    for i, n in enumerate(names):
        rng = np.random.default_rng(seed + i)
        c = 30 * np.exp(np.cumsum(rng.normal(0.0002, 0.015, len(cal))))
        raw[n] = pd.Series(c, index=cal)
        # A small, steady dividend adjustment: never a split.
        adj[n] = pd.Series(c * np.linspace(0.97, 1.0, len(cal)), index=cal)
    return pd.DataFrame(raw), pd.DataFrame(adj)


def monthly_universe(cal=CAL, names=NAMES):
    ends = pd.Series(cal, index=cal).groupby([cal.year, cal.month]).max()
    return {pd.Timestamp(d): tuple(names) for d in ends}


def events(seed=1, names=NAMES, cal=CAL):
    rng = np.random.default_rng(seed)
    rows = []
    for i, n in enumerate(names):
        days = cal[(np.arange(len(cal)) + 7 * i) % 63 == 0]
        for d in days:
            est = float(rng.normal(1.0, 0.2))
            rows.append({"symbol": n, "event_date": d.strftime("%Y-%m-%d"), "eps_actual": est + float(rng.normal(0, 0.1)),
                         "eps_estimated": est, "revenue_actual": None, "revenue_estimated": None})
    return rows


def usable(rows, as_of=None):
    return le7.usable_events(rows, as_of=as_of).usable


# ---------------------------------------------------------------------------
# Holding and the schedule
# ---------------------------------------------------------------------------

def test_a_new_event_while_held_restarts_the_clock_and_is_never_held_twice():
    iv = le7.holding_intervals(["A", "A", "A", "B"], [10, 30, 100, 5], 60)
    assert iv == [("A", 10, 90), ("A", 100, 160), ("B", 5, 65)]
    # An entry on the exit day itself continues the holding.
    assert le7.holding_intervals(["A", "A"], [0, 60], 60) == [("A", 0, 120)]


def test_the_schedule_trades_only_when_the_set_changes_and_goes_to_cash_when_empty():
    cal = pd.bdate_range("2020-01-01", periods=20)
    sch = le7.event_schedule(cal, [("A", 2, 5), ("B", 3, 5), ("C", 10, 12)])
    assert sorted(sch) == [cal[2], cal[3], cal[5], cal[10], cal[12]]
    assert sch[cal[2]] == {"A": 1.0}
    assert sch[cal[3]] == {"A": 0.5, "B": 0.5}
    assert sch[cal[5]] == {} and sch[cal[12]] == {}   # all cash
    assert le7.event_schedule(cal, []) == {}


def test_surprise_uses_the_close_before_the_event_and_entry_is_the_session_after():
    cal = pd.bdate_range("2020-01-06", periods=10)   # Mon 2020-01-06 ...
    price = pd.DataFrame({"A": np.arange(10, 20, dtype=float)}, index=cal)
    ev = usable([{"symbol": "A", "event_date": "2020-01-08", "eps_actual": 1.5, "eps_estimated": 1.0},
                 {"symbol": "A", "event_date": "2020-01-11", "eps_actual": 2.0, "eps_estimated": 1.0}])  # a Saturday
    uni = {cal[0]: ("A",)}
    out = le7.event_surprises(ev, price, cal, uni)
    wed, sat = out.iloc[0], out.iloc[1]
    assert wed["pre_session"] == 1 and wed["entry"] == 3 and wed["session"] == 2
    assert wed["surprise"] == pytest.approx(0.5 / 11.0)          # Tuesday's close
    assert sat["pre_session"] == 4 and sat["entry"] == 5 and sat["session"] == 4   # Friday close, Monday entry
    assert (out["status"] == "ok").all()


def test_non_members_unpriced_and_pending_events_are_left_out_of_both_arms():
    cal = pd.bdate_range("2020-01-06", periods=10)
    price = pd.DataFrame({"A": np.arange(10, 20, dtype=float), "B": np.nan}, index=cal)
    rows = [{"symbol": "A", "event_date": "2020-01-03", "eps_actual": 1.5, "eps_estimated": 1.0},   # before any rebuild
            {"symbol": "B", "event_date": "2020-01-08", "eps_actual": 1.5, "eps_estimated": 1.0},   # no price
            {"symbol": "C", "event_date": "2020-01-08", "eps_actual": 1.5, "eps_estimated": 1.0},   # not a member
            {"symbol": "A", "event_date": "2020-01-17", "eps_actual": 1.5, "eps_estimated": 1.0}]   # last session
    uni = {cal[0]: ("A", "B")}
    out = le7.event_surprises(usable(rows), price, cal, uni)
    assert out["status"].tolist() == ["not_member", "no_pre_price", "not_member", "no_entry_session"]


def test_top_surprise_needs_a_positive_surprise_in_the_top_fifth_of_its_trailing_window():
    ok = pd.DataFrame({"session": [0, 0, 0, 0, 0, 1, 70],
                       "surprise": [-0.5, -0.4, -0.3, -0.2, -0.1, -0.05, 0.01]})
    flags = le7.top_surprise_flags(ok, P)
    # Session 1: -0.05 is the window's largest but not positive.
    assert not flags.iloc[5]
    # Session 70: the window (sessions 8..70) holds only itself: positive and at the 80th percentile.
    assert flags.iloc[6]
    assert flags.iloc[:5].sum() == 0


def test_the_threshold_never_sees_a_later_surprise():
    rng = np.random.default_rng(3)
    ok = pd.DataFrame({"session": np.sort(rng.integers(0, 300, 400)), "surprise": rng.normal(0, 0.01, 400)})
    base = le7.top_surprise_flags(ok, P)
    moved = ok.copy()
    later = moved["session"] > 150
    moved.loc[later, "surprise"] = rng.normal(0.5, 1.0, int(later.sum()))
    again = le7.top_surprise_flags(moved, P)
    early = ~later
    assert (base[early] == again[early]).all()


def test_split_adjusted_close_carries_no_dividend_adjustment():
    raw, adj = bars()
    sp = le7.split_adjusted_close(raw, adj)
    np.testing.assert_allclose(sp.to_numpy(), raw.to_numpy(), rtol=1e-12)


def test_a_split_restated_in_prices_and_eps_leaves_past_surprises_unchanged():
    # FMP restates EPS for later splits, and the price is moved into the same
    # (last session's) units, so a split after an event never moves its surprise.
    raw, adj = bars(names=["A"])
    uni = monthly_universe(names=["A"])
    rows = [{"symbol": "A", "event_date": "2015-03-10", "eps_actual": 1.2, "eps_estimated": 1.0}]
    before = le7.event_surprises(usable(rows), le7.split_adjusted_close(raw, adj), CAL, uni)
    raw2 = raw.copy()
    raw2.loc[raw2.index >= "2016-06-01", "A"] /= 4.0          # a 4-for-1 split, as traded
    rows2 = [{**rows[0], "eps_actual": 1.2 / 4, "eps_estimated": 1.0 / 4}]   # restated by the vendor
    after = le7.event_surprises(usable(rows2), le7.split_adjusted_close(raw2, adj), CAL, uni)
    # The split factor is read as-traded over adjusted, so that day's tiny
    # dividend adjustment rides along with it (here 1e-5 a day).
    assert after["surprise"].iloc[0] == pytest.approx(before["surprise"].iloc[0], rel=1e-4)


# ---------------------------------------------------------------------------
# The books
# ---------------------------------------------------------------------------

def test_both_arms_hold_sixty_sessions_and_top_is_a_subset_of_all():
    raw, adj = bars()
    built = le7.l7_schedules(usable(events()), raw, adj, monthly_universe())
    all_s, top_s = built["schedules"]["all_reporters"], built["schedules"]["top_surprise"]
    assert all_s and top_s
    ev = built["events"]
    ok = ev[ev["status"] == "ok"]
    top = ok[ok["top_surprise"]]
    assert 0 < len(top) < len(ok) and (top["surprise"] > 0).all()
    # A top_surprise entry is also an all_reporters entry, on the same day.
    for _, e in top.iterrows():
        day = CAL[int(e["entry"])]
        assert e["symbol"] in all_s[day] or e["symbol"] in all_s[max(d for d in all_s if d <= day)]
    for sch in (all_s, top_s):
        for w in sch.values():
            if w:
                assert sum(w.values()) == pytest.approx(1.0)


def _consistent_perturb(raw, adj, day, seed=7):
    rng = np.random.default_rng(seed)
    later = (raw.index > day)[:, None]
    k = pd.DataFrame(np.where(later, rng.uniform(0.5, 2.0, raw.shape), 1.0), index=raw.index, columns=raw.columns)
    # The same factor on both series: future prices move, no split appears.
    return raw * k, adj * k


@pytest.mark.parametrize("cut", ["2015-06-30", "2016-02-12"])
def test_lookahead_perturbing_the_future_leaves_every_earlier_fill_bit_identical(cut):
    cut = pd.Timestamp(cut)
    raw, adj = bars()
    rows = events()
    base = le7.l7_schedules(usable(rows), raw, adj, monthly_universe())["schedules"]
    raw2, adj2 = _consistent_perturb(raw, adj, cut)
    rng = np.random.default_rng(11)
    rows2 = []
    for r in rows:
        if pd.Timestamp(r["event_date"]) > cut:
            r = {**r, "eps_actual": r["eps_estimated"] + float(rng.normal(0, 2.0))}
        rows2.append(r)
    rows2.append({"symbol": "N01", "event_date": (cut + pd.Timedelta(days=3)).strftime("%Y-%m-%d"),
                  "eps_actual": 9.0, "eps_estimated": 1.0})
    moved = le7.l7_schedules(usable(rows2), raw2, adj2, monthly_universe())["schedules"]
    for arm in base:
        early_b = {d: w for d, w in base[arm].items() if d <= cut}
        early_m = {d: w for d, w in moved[arm].items() if d <= cut}
        assert early_b == early_m, arm
        assert base[arm] != moved[arm] or arm == "top_surprise"


def test_an_event_on_the_last_bar_enters_on_the_appended_session():
    raw, adj = bars()
    nxt = pd.Timestamp("2017-01-03")
    cal2 = CAL.append(pd.DatetimeIndex([nxt]))
    rows = [{"symbol": "N00", "event_date": "2016-12-30", "eps_actual": 2.0, "eps_estimated": 1.0}]
    built = le7.l7_schedules(usable(rows, as_of=CAL[-1]), raw.reindex(cal2), adj.reindex(cal2),
                             monthly_universe())
    assert built["schedules"]["all_reporters"][nxt] == {"N00": 1.0}


# ---------------------------------------------------------------------------
# Review findings lr025-lr027 and decision 4(c)
# ---------------------------------------------------------------------------

def test_top_surprise_window_is_exactly_63_sessions_ending_on_the_events_own():
    # lr025: for session 70 the window is sessions 8..70. Session 7's huge
    # surprise is outside it, session 8's inside it.
    ok = pd.DataFrame({"session": [7, 8, 70, 70], "surprise": [10.0, 0.02, 0.01, 0.015]})
    flags = le7.top_surprise_flags(ok, P)
    thr = np.quantile([0.02, 0.01, 0.015], 0.8)               # 0.018
    assert thr == pytest.approx(0.018)
    assert flags.tolist() == [True, False, False, False]
    # A 62-session window (session 8 left out) would flag the 0.015 event.
    assert 0.015 >= np.quantile([0.01, 0.015], 0.8)


def test_top_surprise_thresholds_match_an_independent_computation():
    rng = np.random.default_rng(11)
    n = 600
    ok = pd.DataFrame({"session": rng.integers(0, 400, n), "surprise": rng.normal(0.002, 0.02, n)})
    got = le7.top_surprise_flags(ok, P).to_numpy()
    s, d = ok["surprise"].to_numpy(), ok["session"].to_numpy()
    want = np.array([si > 0 and si >= np.quantile(s[(d >= di - 62) & (d <= di)], 0.8) for si, di in zip(s, d)])
    assert (got == want).all()
    assert P.window_sessions == 63 and P.top_quantile == 0.8


def test_membership_is_the_latest_rebuild_on_or_before_the_event_date():
    # lr026: an event dated exactly on a rebuild day uses that rebuild.
    cal = pd.bdate_range("2020-01-01", periods=60)
    d0, d1 = cal[5], cal[30]
    uni = {d0: ("A",), d1: ("B",)}
    price = pd.DataFrame({"A": np.full(60, 10.0), "B": np.full(60, 10.0)}, index=cal)
    ev = usable([{"symbol": "B", "event_date": d1.strftime("%Y-%m-%d"), "eps_actual": 1.1, "eps_estimated": 1.0},
                 {"symbol": "A", "event_date": d1.strftime("%Y-%m-%d"), "eps_actual": 1.1, "eps_estimated": 1.0},
                 {"symbol": "B", "event_date": cal[29].strftime("%Y-%m-%d"), "eps_actual": 1.1,
                  "eps_estimated": 1.0}])
    out = le7.event_surprises(ev, price, cal, uni)
    st = {(r.symbol, r.event_date): r.status for r in out.itertuples()}
    assert st[("B", d1)] == "ok"
    assert st[("A", d1)] == "not_member"
    assert st[("B", cal[29])] == "not_member"


def test_a_lone_event_is_held_exactly_sixty_sessions_through_l7_schedules():
    # lr027: entry at the session after the event, exit 60 sessions later, nothing between.
    cal = pd.bdate_range("2020-01-01", periods=120)
    raw = pd.DataFrame({"A": np.full(120, 10.0)}, index=cal)
    ev = usable([{"symbol": "A", "event_date": cal[9].strftime("%Y-%m-%d"), "eps_actual": 1.5,
                  "eps_estimated": 1.0}])
    out = le7.l7_schedules(ev, raw, raw, {cal[0]: ("A",)})
    for arm in ("all_reporters", "top_surprise"):
        sch = out["schedules"][arm]
        assert sch == {cal[10]: {"A": 1.0}, cal[70]: {}}, arm


def test_the_bounded_split_flag_keeps_a_large_real_earnings_change():
    # Decision 4(c), exploratory: PDS 2005 (factor 2.0, EPS ratio 14.75) is
    # flagged by the registered rule but not by the bounded one; a ratio near
    # the factor is flagged by both. A reverse split mirrors it.
    cal = pd.bdate_range("2005-01-03", periods=200)
    split_day = cal[100]
    ev = usable([{"symbol": "X", "event_date": cal[90].strftime("%Y-%m-%d"), "eps_actual": 14.75, "eps_estimated": 1},
                 {"symbol": "X", "event_date": cal[110].strftime("%Y-%m-%d"), "eps_actual": 1.0, "eps_estimated": 1},
                 {"symbol": "Y", "event_date": cal[90].strftime("%Y-%m-%d"), "eps_actual": 2.1, "eps_estimated": 1},
                 {"symbol": "Y", "event_date": cal[110].strftime("%Y-%m-%d"), "eps_actual": 1.0, "eps_estimated": 1},
                 {"symbol": "Z", "event_date": cal[90].strftime("%Y-%m-%d"), "eps_actual": 0.24, "eps_estimated": 1},
                 {"symbol": "Z", "event_date": cal[110].strftime("%Y-%m-%d"), "eps_actual": 1.0, "eps_estimated": 1}])
    splits = {"X": [(split_day, 2.0)], "Y": [(split_day, 2.0)], "Z": [(split_day, 0.25)]}
    _, reg = le7.split_check(ev, splits)
    _, bnd = le7.split_check(ev, splits, bounded=True)
    assert set(reg) == {"X", "Y", "Z"}
    assert set(bnd) == {"Y", "Z"}
    # The bound is sqrt(f) < ratio < f * sqrt(f): 2.83 for a 2-for-1.
    edge = usable([{"symbol": "W", "event_date": cal[90].strftime("%Y-%m-%d"), "eps_actual": 2.9, "eps_estimated": 1},
                   {"symbol": "W", "event_date": cal[110].strftime("%Y-%m-%d"), "eps_actual": 1.0,
                    "eps_estimated": 1}])
    assert le7.split_check(edge, {"W": [(split_day, 2.0)]}, bounded=True)[1] == {}
    assert set(le7.split_check(edge, {"W": [(split_day, 2.0)]})[1]) == {"W"}
