"""Tests for study L13 (announcement-return drift, an L7 replication):
validation/lab_announcement.py and ``scripts/lab_backtest.py --study l13
--coverage-only`` (docs/experiments/l13_announcement_return.md, dated note of
2026-12-21). Synthetic events and bars only: no network, no real data, and no
EAR, rank or return is read from real data."""
from __future__ import annotations

import json
import zlib
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts import lab_backtest as bt
from tests.test_lab_backtest import FakeHarness, env  # noqa: F401  (env is a fixture)
from tests.test_lab_backtest_coverage_studies import NAMES, FakeEvents, _main, no_books  # noqa: F401
from validation import lab_announcement as la
from validation import lab_events as le

AS_OF = pd.Timestamp("2021-12-31")


def _row(date, sym="A", actual=1.0, est=0.9, rev=10.0, rev_est=9.0):
    return {"symbol": sym, "event_date": date, "eps_actual": actual, "eps_estimated": est,
            "revenue_actual": rev, "revenue_estimated": rev_est}


# --- usable events ---------------------------------------------------------------

def test_l13_keeps_rows_without_a_usable_estimate_and_l7_still_drops_them():
    rows = [_row("2020-02-10", est=None),                                 # null estimate
            _row("2020-05-11", actual=1.0, est=1.0, rev=5.0, rev_est=5.0),  # filled-in estimate
            _row("2020-08-10")]                                          # normal
    l13 = la.usable_announcements(rows, as_of=AS_OF)
    assert len(l13.usable) == 3 and l13.rows["drop_reason"].isna().all()
    l7 = le.usable_events(rows, as_of=AS_OF)  # L7's default is unchanged
    assert list(l7.rows["drop_reason"]) == ["null_estimate", "filled_estimate", None]


@pytest.mark.parametrize("row,reason", [
    (_row("not a date"), "bad_date"),
    (_row("2022-02-10"), "after_as_of"),
    (_row("1992-11-10"), "before_1993"),
    (_row("2020-03-31"), "quarter_end_date"),
    (_row("2020-02-10", actual=None, est=None), "null_actual"),
])
def test_every_other_l7_rule_still_applies(row, reason):
    assert la.usable_announcements([row], as_of=AS_OF).rows["drop_reason"].iloc[0] == reason


def test_a_duplicate_date_keeps_fmps_first_row_even_without_an_estimate():
    rows = [_row("2020-02-10", est=None, actual=2.0), _row("2020-02-10", actual=3.0)]
    es = la.usable_announcements(rows, as_of=AS_OF)
    assert list(es.rows["drop_reason"]) == [None, "duplicate_date"]
    assert es.usable["eps_actual"].tolist() == [2.0]
    # L7: the first row has no estimate, so the second one is its usable event.
    assert list(le.usable_events(rows, as_of=AS_OF).rows["drop_reason"]) == ["null_estimate", None]


def test_drop_reasons_omit_the_estimate_rules():
    assert "null_estimate" not in la.L13_DROP_REASONS and "filled_estimate" not in la.L13_DROP_REASONS
    assert la.L13_DROP_REASONS[-1] == "split_unadjusted" and "duplicate_date" in la.L13_DROP_REASONS


def test_estimate_rows_kept_counts_by_year():
    rows = [_row("2020-02-10", est=None), _row("2020-05-11", est=1.0, actual=1.0, rev=5.0, rev_est=5.0),
            _row("2021-02-10", est=None), _row("2021-05-10")]
    kept = {r["year"]: r for r in la.estimate_rows_kept(la.usable_announcements(rows, as_of=AS_OF))}
    assert kept[2020] == {"year": 2020, "usable": 2, "null_estimate": 1, "filled_estimate": 1}
    assert kept[2021] == {"year": 2021, "usable": 2, "null_estimate": 1, "filled_estimate": 0}


# --- EAR ------------------------------------------------------------------------

CAL = pd.bdate_range("2020-01-01", periods=200)


def _closes(n=len(CAL), names=("A", "B", "C", "D", "E", "F"), seed=7):
    rng = np.random.default_rng(seed)
    data = {s: 100.0 * np.cumprod(1.0 + rng.normal(0, 0.01, n)) for s in (*names, "SPY")}
    return pd.DataFrame(data, index=CAL[:n])


def _uni(names=("A", "B", "C", "D", "E", "F")):
    return {pd.Timestamp("2019-12-31"): list(names)}


def _events(pairs):
    return la.usable_announcements([_row(str(pd.Timestamp(d).date()), sym=s) for s, d in pairs]).usable


def test_ear_is_stock_minus_spy_from_the_close_of_d_minus_2_to_d_plus_1():
    px = _closes()
    d = CAL[50]
    ev = la.event_ears(_events([("A", d)]), px, CAL, _uni())
    r = ev.iloc[0]
    assert (r["session"], r["pre"], r["signal"], r["entry"]) == (50, 48, 51, 52)
    want = (px["A"].iloc[51] / px["A"].iloc[48] - 1.0) - (px["SPY"].iloc[51] / px["SPY"].iloc[48] - 1.0)
    assert r["ear"] == pytest.approx(want, rel=1e-12) and r["status"] == "ok"


def test_a_weekend_report_takes_the_session_before_it_as_d():
    px = _closes()
    sat = pd.Timestamp("2020-03-07")  # a Saturday
    fri = CAL.get_loc(pd.Timestamp("2020-03-06"))
    r = la.event_ears(_events([("A", sat)]), px, CAL, _uni()).iloc[0]
    assert r["session"] == fri and r["signal"] == fri + 1  # the Monday after the report


def test_missing_prices_membership_and_entry_set_the_status():
    px = _closes()
    px.loc[CAL[49], "B"] = np.nan  # no close at B's D-2: never carried
    px.loc[CAL[50], "C"] = -1.0    # a non-positive close at C's D+1
    ev = la.event_ears(_events([("A", CAL[50]), ("B", CAL[51]), ("C", CAL[49]), ("Z", CAL[50]),
                                ("D", CAL[198]), ("E", CAL[199]), ("F", CAL[1])]), px, CAL, _uni())
    st = dict(zip(ev["symbol"], ev["status"]))
    assert st == {"A": "ok", "B": "no_ear_price", "C": "no_ear_price", "Z": "not_member",
                  "D": "no_entry_session",  # D+1 is the last bar: an EAR, no session to enter on
                  "E": "no_ear_price",      # D+1 is past the last bar
                  "F": "no_ear_price"}      # D-2 is before the first bar
    assert np.isfinite(ev.loc[ev["symbol"] == "D", "ear"]).all()
    no_spy = la.event_ears(_events([("A", CAL[50])]), px.drop(columns="SPY"), CAL, _uni())
    assert no_spy["status"].iloc[0] == "no_ear_price"


# --- the trailing window -----------------------------------------------------------

def _ev_frame(rows):
    """Hand-built events: (symbol, signal session, ear, status)."""
    return pd.DataFrame([{"symbol": s, "signal": p, "ear": e, "status": st, "entry": p + 1}
                         for s, p, e, st in rows])


def test_top_ear_uses_only_reactions_complete_by_its_own_signal_close():
    # Five events on signal session 100: the 80th percentile (linear) is 0.042, so only E qualifies.
    base = [("A", 100, 0.01, "ok"), ("B", 100, 0.02, "ok"), ("C", 100, 0.03, "ok"), ("D", 100, 0.04, "ok"),
            ("E", 100, 0.05, "ok")]
    f = la.top_ear_flags(_ev_frame(base))
    assert f.tolist() == [False, False, False, False, True]
    # A later, huge reaction (signal 101) must not move session 100's threshold.
    later = la.top_ear_flags(_ev_frame(base + [("F", 101, 9.0, "ok")]))
    assert later.iloc[:5].tolist() == f.tolist()
    # ...but it is in the window of an event signalled on 101 and after.
    assert bool(later.iloc[5]) is True


def test_the_window_is_63_signal_sessions_including_its_own():
    old = [("O", 37, 5.0, "ok")]  # 100 - 63 = 37: just outside session 100's window
    edge = [("P", 38, 5.0, "ok")]  # 100 - 62 = 38: inside
    mine = [("A", 100, 0.10, "ok")]
    assert bool(la.top_ear_flags(_ev_frame(old + mine)).iloc[1]) is True   # alone in its window
    assert bool(la.top_ear_flags(_ev_frame(edge + mine)).iloc[1]) is False  # P's 5.0 sets the bar


def test_non_positive_ear_never_qualifies_and_unpriced_events_are_not_in_the_pool():
    rows = [("A", 10, -0.01, "ok"), ("B", 10, -0.02, "ok"), ("C", 10, np.nan, "no_ear_price"),
            ("D", 10, 0.5, "not_member")]
    f = la.top_ear_flags(_ev_frame(rows))
    assert f.tolist() == [False, False, False, False]
    # An event with an EAR but no entry session is in the pool of same-day signals.
    rows = [("A", 10, 0.01, "ok"), ("B", 10, 0.5, "no_entry_session")]
    assert la.top_ear_flags(_ev_frame(rows)).tolist() == [False, True]


def test_the_window_is_by_signal_date_not_event_date():
    px = _closes()
    # A's D is session 60 (signal 61); B's report is on session 61 (signal 62, after A's signal).
    ev = la.event_ears(_events([("A", CAL[60]), ("B", CAL[61])]), px, CAL, _uni())
    flags = la.top_ear_flags(ev)
    # A is judged before B's reaction is complete: alone in its window, so top_ear iff its EAR > 0.
    a = ev.index[ev["symbol"] == "A"][0]
    assert bool(flags[a]) == bool(ev.loc[a, "ear"] > 0)


# --- holding, restart, cash days ------------------------------------------------------

def test_intervals_restart_and_never_hold_twice():
    ev = _ev_frame([("A", 10, 0.1, "ok"), ("A", 40, 0.1, "ok"), ("B", 10, 0.1, "ok")])
    ivs = la.l13_intervals(ev, pd.Series([True, False, False], index=ev.index), la.L13Params(hold_sessions=60))
    assert ivs["all_reporters_ear"] == [("A", 11, 101), ("B", 11, 71)]  # A's second entry restarts its clock
    assert ivs["top_ear"] == [("A", 11, 71)]  # the second A event does not qualify: no restart in top_ear


def test_cash_days_count_sessions_held_into_with_an_empty_book():
    cal = pd.bdate_range("2020-01-01", periods=30)
    ivs = {"all_reporters_ear": [("A", 2, 20)], "top_ear": [("A", 2, 5), ("B", 10, 12)]}
    t0 = la.comparison_start(cal, ivs, "2020-01-01")
    assert t0 == cal[2]
    out = la.cash_days(cal, ivs, t0)
    assert out["sessions"] == 28
    # all_reporters_ear: held after closes 2..19 -> held into 3..20; cash on 2 and 21..29 = 1 + 9.
    assert out["arms"]["all_reporters_ear"]["cash_days"] == 10
    # top_ear: held into 3..5 and 11..12; cash on 2, 6..10, 13..29 = 1 + 5 + 17.
    assert out["arms"]["top_ear"]["cash_days"] == 23
    assert sum(r["cash_days"] for r in out["arms"]["top_ear"]["by_year"]) == 23


def test_comparison_start_waits_for_both_arms_and_the_floor():
    cal = pd.bdate_range("2020-01-01", periods=30)
    ivs = {"all_reporters_ear": [("A", 2, 20)], "top_ear": [("B", 7, 9)]}
    assert la.comparison_start(cal, ivs, "2020-01-01") == cal[7]
    assert la.comparison_start(cal, ivs, str(cal[12].date())) == cal[12]
    assert la.comparison_start(cal, {"all_reporters_ear": [("A", 2, 20)], "top_ear": []}, "2020-01-01") is None
    assert la.comparison_start(cal, ivs, None) is None


# --- the window rule ----------------------------------------------------------------

def _table(cov):
    return [{"year": y, "coverage": c} for y, c in cov.items()]


def test_l13_uses_l7s_start_unless_its_own_is_later():
    end = pd.Timestamp("2026-12-18")
    w = la.l13_window(_table({y: 0.9 for y in range(2004, 2027)}), end=end)
    assert w["study_start"] == "2005-01-01" and w["start_source"] == "l7_registered"
    cov = {y: 0.9 for y in range(2004, 2027)}
    cov[2008] = 0.7
    w = la.l13_window(_table(cov), end=end)
    assert w["study_start"] == "2009-01-01" and w["own"]["start_date"] == "2009-01-01"
    assert w["years"] == pytest.approx((end - pd.Timestamp("2009-01-01")).days / 365.25)
    cov[2026] = 0.5
    w = la.l13_window(_table(cov), end=end)
    assert w["study_start"] is None and w["years"] is None


# --- the coverage result holds counts only -------------------------------------------

def _coverage_inputs():
    px = _closes()
    pairs = [(s, CAL[k]) for k in range(5, 190, 7) for s in ("A", "B", "C", "D", "E", "F")]
    es = la.usable_announcements([_row(str(d.date()), sym=s) for s, d in pairs], as_of=CAL[-1])
    return es, px


def test_coverage_result_has_counts_and_no_ear_or_threshold():
    es, px = _coverage_inputs()
    out = la.l13_coverage(es, px, CAL, _uni(), end=CAL[-1],
                          params=la.L13Params(l7_study_start="2020-01-01"),
                          l7_params=le.L7Params(floor_year=2020))
    assert out["arm_events"]["all_reporters_ear"] > out["arm_events"]["top_ear"] > 0
    assert out["comparison_start"] is not None
    for arm in la.ARMS:
        assert isinstance(out["cash_days"]["arms"][arm]["cash_days"], int)

    def walk(obj, path=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert "ear" != k and "threshold" not in str(k) and "return" not in str(k), path + str(k)
                walk(v, f"{path}{k}.")
        elif isinstance(obj, list):
            for v in obj:
                walk(v, path)
        elif isinstance(obj, float):
            # Only coverage shares and window years are floats; never an EAR.
            assert path.split(".")[-2] in ("coverage", "years") or path.endswith(("coverage.", "years.")), path

    walk(out)


def test_coverage_counts_ignore_bars_after_the_last_signal_day():
    # Lookahead check on the coverage logic: changing every close after a cutoff leaves
    # each event signalled on or before the cutoff with the same EAR and flag.
    es, px = _coverage_inputs()
    cut = 120
    ev0 = la.event_ears(es.usable, px, CAL, _uni())
    f0 = la.top_ear_flags(ev0)
    bumped = px.copy()
    bumped.iloc[cut + 1:] *= np.linspace(0.5, 3.0, len(px) - cut - 1)[:, None]
    ev1 = la.event_ears(es.usable, bumped, CAL, _uni())
    f1 = la.top_ear_flags(ev1)
    early = ev0["signal"] <= cut
    assert early.sum() > 0
    np.testing.assert_array_equal(ev0.loc[early, "ear"].to_numpy(), ev1.loc[early, "ear"].to_numpy())
    assert f0[early].tolist() == f1[early].tolist()


# --- the runner -----------------------------------------------------------------------

def test_l13_is_registered_for_coverage_read_freeze_and_the_scheduler():  # noqa: F811
    from scripts import lab_scheduler

    assert "l13" in bt.COVERAGE_STUDIES and bt.STUDY_FILES["l13"] == "l13_announcement_return"
    assert "l13" not in bt.COVERAGE_ONLY_STUDIES and bt.FETCHED_INPUTS["l13"] == ("events",)
    assert "l13" in lab_scheduler.GROUP_ORDER and lab_scheduler.BARS_FAMILY["l13"] == "from2004"
    assert lab_scheduler.EXTRA_CACHES["l13"] == ("--events-cache", "l13_events")
    assert lab_scheduler.STORE_FILES["l13"] == (("--events-store", "l7_events_store.json"),)
    from scripts import lab_guards

    assert lab_guards.family_of("l13_announcement_return") == "wave2"
    from execution import lab_eligibility

    assert "l13_announcement_return" not in lab_eligibility.LIVE_GROUPS  # backtest only: never a sleeve


def test_l13_coverage_report_shape_and_no_return(env, capsys, no_books):  # noqa: F811
    events = FakeEvents()
    code = _main(env, "l13", "--coverage-only", "--json", events_fetch=events)
    rep = json.loads(capsys.readouterr().out)
    assert code == 2 and rep["study"] == "l13_announcement_return" and rep["coverage_only"] is True
    assert rep["data"]["start"] == "2004-01-01"
    assert set(events.calls) <= NAMES and events.calls  # members only, never SPY
    cov = {r["year"]: r for r in rep["announcement_coverage"]}
    assert cov[2016]["coverage"] == pytest.approx(1.0)
    # FakeEvents' quarter-end row has a filled estimate and no revenue, so it is a quarter-end drop either way.
    drops = {r["year"]: r for r in rep["drops_by_year"]}
    assert drops[2016]["quarter_end_date"] == rep["events"]["symbols_fetched"]
    assert "null_estimate" not in drops[2016] or drops[2016]["null_estimate"] == 0
    # The fake bars cover 2015 to mid-2018: L13's own 80% start is later than L7's 2005-01-01.
    assert rep["window"]["l7_registered_start"] == "2005-01-01"
    assert rep["window"]["study_start"] == rep["window"]["own"]["start_date"]
    assert rep["arm_events"]["all_reporters_ear"] > 0
    for arm in ("top_ear", "all_reporters_ear"):
        assert isinstance(rep["cash_days"]["arms"][arm]["cash_days"], int)
    for absent in ("primary_read", "arms", "gate", "guards", "d_t", "exploratory"):
        assert absent not in rep
    assert all(isinstance(v, int) for r in rep["events_by_year"] for v in r.values())  # counts only
    assert rep["fetch"]["events"]["failed"] == 0


def test_l13_text_lines_print_counts_only(env, capsys, no_books):  # noqa: F811
    _main(env, "l13", "--coverage-only")
    out = capsys.readouterr().out
    assert "usable-event coverage by year (no returns computed; no EAR printed)" in out
    assert "Study start:" in out and "Cash days top_ear:" in out and "Cash days all_reporters_ear:" in out
    assert "Usable L13 events L7's estimate rules would drop" in out
    assert "Primary" not in out and "Gate" not in out and "Sharpe" not in out


@pytest.fixture()
def few_draws(monkeypatch):
    """Three registered wave-2 strategies stand in for the 200 (speed): the guard is then unavailable."""
    from validation import lab_lottery

    few = lab_lottery.draw_wave2_strategies()[:3]
    real = bt.wave2_lottery_books
    monkeypatch.setattr(bt, "wave2_lottery_books", lambda *a, **k: real(*a, **{**k, "strategies": few}))


def test_l13_read_scores_raw_d_t_gates_both_arms_and_carries_the_wave2_guards(env, capsys, few_draws):  # noqa: F811
    code = _main(env, "l13", "--json", harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    assert code == 2  # a 30-name universe is short of 500
    assert rep["study"] == "l13_announcement_return" and rep["wave"] == 2 and not rep.get("coverage_only")
    assert rep["labels"] == {"treatment": "top_ear", "control": "all_reporters_ear"}
    assert "raw d_t" in rep["primary"] and rep["primary_read"].get("metric") != "alpha_vs_control"
    assert set(rep["gate"]) == {"top_ear", "all_reporters_ear"}
    assert rep["registered_start"] == "2005-01-01"
    ex = rep["exploratory"]
    for key in ("gross_d_t", "top_ear_vs_control", "all_reporters_ear_vs_equal_weight",
                "overlap_with_l7_top_surprise", "cash_days",
                "disagreement_top_ear_not_top_surprise_vs_all_reporters_ear"):
        assert key in ex
    ov = ex["overlap_with_l7_top_surprise"]
    assert ov["both"] <= min(ov["top_ear_in_common"], ov["top_surprise_in_common"])
    # Guard B: the shared wave-2 lottery (three registered strategies stand in for the 200 here, so it is
    # unavailable, never a fail) with the table's provenance; no per-strategy alphas are kept.
    lot = rep["guard_inputs"]["wave2_lottery"]
    assert lot["metric"] == "alpha_vs_equal_weight" and "alphas" not in lot
    assert lot["status"] == "unavailable" and lot["measurable"] is False and lot["n_strategies"] == 3
    assert lot["table"]["n_strategies"] == 3 and lot["table"]["table_registered"] is False
    assert len(lot["table"]["strategy_ids_sha256"]) == 16
    g = rep["guards"]
    assert g["wave"] == "wave2" and g["m"] == 3 and "l13_announcement_return" in g["groups"]
    mine = g["groups"]["l13_announcement_return"]
    assert mine["lottery_status"] == "unavailable" and mine["lottery"]["measurable"] is False


def test_l13_freeze_is_refused_on_a_failed_events_fetch(env, capsys, few_draws):  # noqa: F811
    argv = ["--study", "l13", "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze", "--json"]
    FakeHarness.instances.clear()
    code = bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness, events_fetch=FakeEvents(fail={"S03"}))
    out = capsys.readouterr()
    assert code == bt.FREEZE_REFUSED_EXIT and json.loads(out.out)["freeze_refused"] is True
    assert FakeHarness.instances == []  # no return and no gate was computed
    assert not (env["out"] / "lab_studies" / "l13_announcement_return_backtest.json").exists()


def test_l13_reads_l7s_events_cache_kind(env, capsys, tmp_path):  # noqa: F811
    cache = tmp_path / "events.pkl"
    _main(env, "l7", "--coverage-only", "--events-cache", str(cache))
    capsys.readouterr()
    again = FakeEvents()
    _main(env, "l13", "--coverage-only", "--events-cache", str(cache), events_fetch=again)
    assert again.calls == []  # the same rows and cache kind as L7: nothing refetched


# --- stage 2: the books --------------------------------------------------------------

def _many_events(cal=CAL, names=("A", "B", "C", "D", "E", "F"), step=7, last=190):
    return [_row(str(cal[k].date()), sym=s, actual=1.0 + 0.01 * i)
            for i, (k, s) in enumerate((k, s) for k in range(5, last, step) for s in names)]


def test_schedules_are_equal_weight_change_only_and_never_hold_a_name_twice():
    px = _closes()
    rows = _many_events()
    built = la.l13_schedules(la.usable_announcements(rows).usable, px, _uni())
    for arm in ("top_ear", "all_reporters_ear"):
        sch = built["schedules"][arm]
        assert sch, arm
        prev = None
        for day, book in sorted(sch.items()):
            if book:
                w = set(book.values())
                assert len(w) == 1 and abs(sum(book.values()) - 1.0) < 1e-12
            assert prev is None or set(book) != set(prev)  # a fill only when the set changes
            prev = book
    # Every name's events in all_reporters_ear restart its clock: one interval per name here,
    # since each name reports every 7 sessions (well inside a 60-session hold).
    assert built["interval_counts"]["all_reporters_ear"] == 6
    ev = built["events"]
    assert ev["top_ear"].sum() == built["events_by_year"][0]["top_ear"]


def test_cash_days_in_the_books_follow_the_schedule():
    px = _closes()
    rows = [_row(str(CAL[10].date()), sym="A"), _row(str(CAL[150].date()), sym="B")]
    built = la.l13_schedules(la.usable_announcements(rows).usable, px, _uni())
    sch = built["schedules"]["all_reporters_ear"]
    # A enters at D+2 = 12, leaves at 72 (all cash); B enters at 152.
    assert sorted(sch) == [CAL[12], CAL[72], CAL[152]]
    assert sch[CAL[72]] == {} and sch[CAL[152]] == {"B": 1.0}
    cash = la.cash_days(CAL, built["intervals"], CAL[12])
    # Held into 13..72 and 153..199: cash on 12, 73..152 = 1 + 80.
    assert cash["arms"]["all_reporters_ear"]["cash_days"] == 81


def _perturb(px, rows, cut):
    """Every close after session ``cut`` scaled, and every earnings row dated after it
    changed, dropped or added."""
    bumped = px.copy()
    bumped.iloc[cut + 1:] *= np.linspace(0.3, 4.0, len(px) - cut - 1)[:, None]
    out = []
    for r in rows:
        if pd.Timestamp(r["event_date"]) > CAL[cut]:
            if zlib.crc32((r["symbol"] + r["event_date"]).encode()) % 3 == 0:
                continue  # dropped
            r = {**r, "eps_actual": -5.0}
        out.append(r)
    out += [_row(str(CAL[k].date()), sym=s) for k in range(cut + 1, 199, 3) for s in ("A", "C")]
    return bumped, out


def _books_upto(px, rows, cut, schedules_fn=la.l13_schedules):
    built = schedules_fn(la.usable_announcements(rows).usable, px, _uni())
    return {arm: {d: b for d, b in sch.items() if d <= CAL[cut + 1]} for arm, sch in built["schedules"].items()}


@pytest.mark.parametrize("cut", [60, 101, 150])
def test_lookahead_perturbation_after_a_signal_day_leaves_everything_before_it_identical(cut):
    from execution.cost_model import TieredCostModel
    from validation import lab_books

    px = _closes()
    rows = _many_events()
    bumped, rows2 = _perturb(px, rows, cut)
    a, b = _books_upto(px, rows, cut), _books_upto(bumped, rows2, cut)
    assert a == b and any(a.values())  # every fill up to the session after the cutoff, bit-identical
    # The books' net returns through the cutoff are bit-identical too.
    cm = TieredCostModel()
    for arm in a:
        ra = lab_books.simulate_book(arm, px, la.l13_schedules(la.usable_announcements(rows).usable, px,
                                                               _uni())["schedules"][arm], cm).returns
        rb = lab_books.simulate_book(arm, bumped, la.l13_schedules(la.usable_announcements(rows2).usable, bumped,
                                                                   _uni())["schedules"][arm], cm).returns
        np.testing.assert_array_equal(ra.iloc[:cut + 1].to_numpy(), rb.iloc[:cut + 1].to_numpy())


def test_the_perturbation_test_catches_a_leaky_threshold(monkeypatch):
    # Mutation check: a top_ear threshold taken over the whole sample (later reactions
    # included) must fail the same assertion.
    def leaky(ev, params=la.L13Params()):
        pool = ev[ev["status"].isin(("no_entry_session", "ok"))]
        thr = float(np.quantile(pool["ear"], params.top_quantile))
        return ((ev["status"] == "ok") & (ev["ear"] > 0) & (ev["ear"] >= thr)).reindex(ev.index, fill_value=False)

    monkeypatch.setattr(la, "top_ear_flags", leaky)
    px = _closes()
    rows = _many_events()
    bumped, rows2 = _perturb(px, rows, 101)
    assert _books_upto(px, rows, 101) != _books_upto(bumped, rows2, 101)


def test_l7_overlap_counts_and_disagreement_sets():
    d = [pd.Timestamp("2020-02-10"), pd.Timestamp("2020-02-11"), pd.Timestamp("2020-02-12")]
    l13 = pd.DataFrame({"symbol": ["A", "B", "C"], "event_date": d, "status": ["ok", "ok", "ok"],
                        "top_ear": [True, True, False]})
    l7 = pd.DataFrame({"symbol": ["A", "B", "C"], "event_date": d, "status": ["ok", "no_pre_price", "ok"],
                       "top_surprise": [True, True, True]})
    ov = la.l7_overlap(l13, l7)
    assert ov["common_candidates"] == 2  # B is not an L7 candidate
    assert ov["top_ear_in_common"] == 1 and ov["top_surprise_in_common"] == 2 and ov["both"] == 1
    assert ov["share_of_top_ear_also_top_surprise"] == 1.0 and ov["share_of_top_surprise_also_top_ear"] == 0.5
    assert ov["top_ear_not_top_surprise"] == set() and ov["top_surprise_not_top_ear"] == {("C", d[2])}


def test_subset_schedule_uses_l13_timing():
    ev = pd.DataFrame({"symbol": ["A", "B"], "event_date": [CAL[10], CAL[20]], "status": ["ok", "ok"],
                       "entry": [12, 22]})
    sch = la.subset_schedule(ev, {("B", CAL[20])}, CAL)
    assert sch == {CAL[22]: {"B": 1.0}, CAL[82]: {}}
    assert la.subset_schedule(ev, set(), CAL) == {}



# --- the wave-2 lottery and the events loader (review of #1748) ------------------------

def _freeze_argv(env, *extra):  # noqa: F811
    return ["--study", "l13", "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze", "--json", *extra]


def test_a_failed_200_book_build_errors_and_never_freezes(env, capsys, monkeypatch):  # noqa: F811
    def boom(*a, **k):
        raise RuntimeError("lottery build failed")

    monkeypatch.setattr(bt, "wave2_lottery_books", boom)
    code = bt.main(_freeze_argv(env), fetch=env["fetch"], harness_cls=FakeHarness, events_fetch=FakeEvents())
    assert code == 1
    assert not (env["out"] / "lab_studies" / "l13_announcement_return_backtest.json").exists()


def _store(path, items):
    from scripts import lab_sleeve_build as lsb

    path.write_text(json.dumps({"kind": lsb.L7_STORE_KIND, "version": lsb.L7_STORE_VERSION, "items": items}))
    return path


def _old_rows(sym):
    """Rows whose latest report is long past (> 200 days before the pinned session): reusable."""
    return [{"symbol": sym, "event_date": "2017-02-10", "eps_actual": 1.0, "eps_estimated": 0.9,
             "revenue_actual": 1.0, "revenue_estimated": 1.0}]


def test_events_come_from_the_store_first_and_only_the_rest_is_fetched_in_a_job(tmp_path):
    store = _store(tmp_path / "l7_events_store.json",
                   {"A": {"fetched_on": "2018-06-25", "rows": _old_rows("A")},
                    "B": {"fetched_on": "2018-06-01", "rows": _old_rows("B")}})  # past its age cap: refetched
    before = store.read_bytes()
    calls = []

    def fetch(sym, job=None):
        calls.append((sym, job is not None))
        return [] if sym != "C" else None  # C's fetch fails

    cache = tmp_path / "l13_events_2018-06-29.pkl"
    out = bt.load_l13_events(["A", "B", "C"], "2018-06-29", fetch=fetch, cache=cache, store=store)
    assert out["rows"]["A"] == _old_rows("A") and out["rows"]["B"] == [] and out["rows"]["C"] is None
    assert sorted(c[0] for c in calls) == ["B", "C"]
    st = out["stats"]
    assert st["reused_from_store"] == 1 and st["fetched"] == 2 and st["failed"] == 1
    assert st["reasons"] == {"max_age": 1, "no_entry": 1}
    assert store.read_bytes() == before  # the sleeve builder's store is never written
    payload = pd.read_pickle(cache)
    assert payload["kind"] == "fmp_earnings_rows" and set(payload["items"]) == {"B"}  # a failure is not cached
    # A second run for the same end reads its own cache, reuses the store, refetches only the failure.
    calls.clear()
    bt.load_l13_events(["A", "B", "C"], "2018-06-29", fetch=fetch, cache=cache, store=store)
    assert [c[0] for c in calls] == ["C"]


def test_a_refused_fmp_job_exits_75_with_nothing_fetched_written_or_frozen(env, capsys, monkeypatch, tmp_path):  # noqa: F811
    from data import fmp_usage

    class Refused:
        metered, complete = True, False

        def describe(self):
            return "FMP job 'lab_backtest:l13_events': admitted 0 symbols. Refused: test"

        def require_complete(self):
            raise fmp_usage.NotAdmitted(self)

        def close(self):
            pass

    monkeypatch.setattr(fmp_usage, "admit", lambda *a, **k: Refused())
    events = FakeEvents()
    cache = tmp_path / "l13_events.pkl"
    code = bt.main(_freeze_argv(env, "--events-cache", str(cache)), fetch=env["fetch"], harness_cls=FakeHarness,
                   events_fetch=events)
    assert code == fmp_usage.EXIT_NOT_ADMITTED == 75
    assert events.calls == [] and not cache.exists()
    assert not (env["out"] / "lab_studies" / "l13_announcement_return_backtest.json").exists()


def test_events_store_flag_is_for_l13_only(env, capsys, tmp_path):  # noqa: F811
    assert _main(env, "l7", "--coverage-only", "--events-store", str(tmp_path / "s.json")) == 1
    assert "--events-store is for --study l13" in capsys.readouterr().err


def test_the_scheduler_passes_l13_its_own_cache_and_the_store():
    from datetime import date as _d

    from scripts import lab_scheduler as ls

    s = ls.Scheduler(output_dir=Path("/nonexistent/out"), cache_dir=Path("/c"), now_utc=None, runner=None,
                     notifier=None, candidates_reader=lambda: [])
    s.candidates_file = lambda: Path("/c/cands.txt")
    s.exclusions_file = lambda: Path("/c/ex.txt")
    argv = s.argv("l13", _d(2026, 12, 18))
    assert argv[argv.index("--events-cache") + 1] == "/c/l13_events_2026-12-18.pkl"
    assert argv[argv.index("--events-store") + 1] == "/c/l7_events_store.json"
    assert "--events-store" not in s.argv("l7", _d(2026, 12, 18))


def test_l13_read_carries_the_exploratory_block_and_nothing_reads_it(env, capsys, few_draws, tmp_path):  # noqa: F811
    # Operator request 2026-12-21 (design review): no-split-cutoff pair, beta/alpha and the alpha
    # bootstrap, lottery-null diagnostics. Exploratory: the primary, gate and guards are unchanged.
    from tests.test_lab_wave2_exploratory import assert_block_is_inert

    _main(env, "l13", "--json", harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    blk = rep["exploratory_design_review"]
    ba, boot = blk["beta_alpha_top_ear_on_all_reporters_ear"], blk["alpha_vs_control_bootstrap"]
    assert boot["metric"] == "alpha_vs_control"
    assert ba["alpha_annualized"] is not None and boot["alpha_annualized"] is not None
    assert boot["alpha_annualized"] == pytest.approx(ba["alpha_annualized"], rel=1e-9)  # the same point estimate
    assert boot["beta"] == pytest.approx(ba["beta"], rel=1e-9)
    nc = blk["no_split_cutoff"]
    assert "d_t" in nc and "beta_alpha_top_ear_on_all_reporters_ear" in nc and "split_flagged_kept" in nc
    assert nc["usable_events"] >= rep["events"]["usable"]  # no event is cut
    assert set(rep["gate"]) == {"top_ear", "all_reporters_ear"}
    assert "lottery_null_diagnostics" in blk
    assert_block_is_inert("l13", rep, tmp_path)


def test_l13_exploratory_failures_leave_the_read_identical(env, capsys, few_draws, monkeypatch, tmp_path):  # noqa: F811
    from tests import test_lab_wave2_exploratory as wx

    code = _main(env, "l13", "--json", harness_cls=FakeHarness)
    normal = json.loads(capsys.readouterr().out)
    for name, msg in (("wave2_lottery_diagnostics", "diag"), ("l13_no_split_cutoff_schedules", "pair"),
                      ("l13_alpha_bootstrap", "boot")):
        monkeypatch.setattr(bt, name, wx.raiser(msg))
    assert _main(env, "l13", "--json", harness_cls=FakeHarness) == code
    broken = json.loads(capsys.readouterr().out)
    wx.assert_only_the_block_differs(normal, broken)
    assert set(normal["gate"]) == {"top_ear", "all_reporters_ear"}
    blk = broken[wx.KEY]
    assert blk["lottery_null_diagnostics"] == wx.unavailable("diag")
    assert blk["no_split_cutoff"] == wx.unavailable("pair")
    assert blk["alpha_vs_control_bootstrap"] == wx.unavailable("boot")
    # Each computation is isolated on its own: the one that did not fail is still reported.
    key = "beta_alpha_top_ear_on_all_reporters_ear"
    assert blk[key] == normal[wx.KEY][key] and blk[key]["alpha_annualized"] is not None
    wx.assert_block_is_inert("l13", broken, tmp_path)


def test_l13_builds_the_exploratory_pair_before_the_lottery_books(env, capsys, few_draws, monkeypatch):  # noqa: F811
    # Memory: the 200 lottery books are not held while the no-cutoff pair is built.
    order = []
    for name in ("l13_no_split_cutoff_schedules", "wave2_lottery_books"):
        real = getattr(bt, name)
        monkeypatch.setattr(bt, name, lambda *a, _n=name, _r=real, **k: (order.append(_n), _r(*a, **k))[1])
    _main(env, "l13", "--json", "--no-gate")
    capsys.readouterr()
    assert order == ["l13_no_split_cutoff_schedules", "wave2_lottery_books"]


def test_a_failed_wave2_guard_still_errors_and_never_freezes(env, capsys, few_draws, monkeypatch):  # noqa: F811
    # The registered guard is not isolated, only the exploratory code is.
    from tests import test_lab_wave2_exploratory as wx

    monkeypatch.setattr(bt, "wave2_lottery_block", wx.raiser("guard"))
    code = bt.main(_freeze_argv(env), fetch=env["fetch"], harness_cls=FakeHarness, events_fetch=FakeEvents())
    assert code == 1
    assert not (env["out"] / "lab_studies" / "l13_announcement_return_backtest.json").exists()
