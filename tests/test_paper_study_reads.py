"""The 12-month edge read, A1's read and O1's read (validation/paper_edge_reads.py, scripts/paper_study_reads.py). Made-up data only."""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest
from sqlalchemy import text

from execution import lab_eligibility as le
from execution import lab_sleeve_store, paper_lab_ledger
from scripts import lab_guards
from scripts import lab_paper_read as pr
from scripts import paper_study_reads as ps
from validation import paper_edge_reads as per
from validation.lab_stats import LAB_GATE_BASIS

GROUP = "l5_short_term_reversal"
ARM, EW = f"lab/{GROUP}/losers", "lab/control/equal_weight"
START, EDGE = date(2027, 1, 4), date(2027, 11, 30)


def weekday(d):
    return d.weekday() < 5


def weekdays(a, b):
    return [a + timedelta(days=i) for i in range((b - a).days + 1) if weekday(a + timedelta(days=i))]


def write(path, rec):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec))


def reader(out, end, **kw):
    kw.setdefault("options_store", lambda: None)
    kw.setdefault("agent_cash", lambda: 25000.0)
    return ps.StudyReader(out, end=end, now_utc=datetime(end.year, end.month, end.day, 23, tzinfo=timezone.utc),
                          is_trading_day=weekday, **kw)


def kinds(events):
    return [(e.kind, e.push) for e in events]


# -- pure rules ---------------------------------------------------------------

def test_a_gap_is_one_observation_over_the_same_sessions():
    days = ["d1", "d2", "d3", "d4"]
    a = {"d1": 100.0, "d2": 110.0, "d4": 121.0}
    b = {"d1": 100.0, "d2": 100.0, "d3": 101.0, "d4": 102.0}
    d, info = per.paired_returns(a, b, days)
    assert list(d.index) == ["d2", "d4"]
    assert list(d) == pytest.approx([0.10, 0.10 - 0.02]) and info == {"gaps": 1, "missing": 1}


def stat(mean, p_worse):
    return {"mean_daily": mean, "p_worse": p_worse}


@pytest.mark.parametrize("paper,flags,outcome", [
    (stat(-0.001, 0.10), {}, "drop"),
    (stat(-0.001, 0.101), {}, "adopt"),
    (stat(0.001, 0.99), {}, "adopt"),
    (stat(0.001, 0.99), {"gate": False}, "inconclusive"),
    (stat(0.001, 0.99), {"backtest": False}, "inconclusive"),
    (stat(0.001, 0.99), {"holm": False}, "inconclusive"),
    (stat(0.001, 0.99), {"lottery": False}, "inconclusive"),
])
def test_the_edge_decision(paper, flags, outcome):
    kw = {"gate": True, "backtest": True, "holm": True, "lottery": True, **flags}
    assert per.edge_decision(fidelity="passed", paper=paper, **kw)[0] == outcome


def test_twice_failed_fidelity_drops_without_paper_data_and_a_pass_needs_it():
    kw = {"gate": True, "backtest": True, "holm": True, "lottery": True}
    assert per.edge_decision(fidelity="failed_twice", paper=None, **kw)[0] == "drop"
    with pytest.raises(ValueError):
        per.edge_decision(fidelity="passed", paper=None, **kw)


@pytest.mark.parametrize("d,passes", [({"mean_daily": 0.001, "p_better": 0.049}, True), ({"mean_daily": 0.001, "p_better": 0.05}, False),
                                      ({"mean_daily": -0.001, "p_better": 0.01}, False), ({"reason": "short"}, False)])
def test_the_backtest_condition(d, passes):
    assert per.backtest_condition({"primary_read": {"d_t": d}})["passes"] is passes


def test_the_backtest_condition_reads_alpha_where_that_is_the_metric():
    rep = {"primary_read": {"metric": "alpha_vs_control", "alpha": {"alpha_daily": 0.001, "p_better": 0.01},
                            "d_t": {"mean_daily": -1.0, "p_better": 0.9}}}
    assert per.backtest_condition(rep)["passes"] is True


# -- the edge read ------------------------------------------------------------

def daily_marks(arm_step, ew_step=0.0, end=EDGE, start=START, skip=()):
    rows = []
    for sid, step in ((ARM, arm_step), (EW, ew_step)):
        nav = 5000.0
        for i, d in enumerate(weekdays(start, end)):
            nav *= 1.0 + (step + 0.001 * math.sin(i) if i else 0.0) if sid == ARM else 1.0 + (step if i else 0.0)
            if d not in skip:
                rows.append({"sleeve_id": sid, "session_date": d.isoformat(), "nav": nav, "market_value": 1.0, "cash": 0.0,
                             "realized_pnl": 0.0, "income_pnl": 0.0, "n_positions": 1, "source": "test"})
    lab_sleeve_store.insert_marks(rows)


@pytest.fixture
def out(tmp_path, monkeypatch):
    paper_lab_ledger.ensure_lab_ledger()
    write(le.group_path(tmp_path, GROUP), {"group": GROUP, "trades": True, "start": START.isoformat(),
                                           "sleeves": {"losers": ARM}, "edge_read": EDGE.isoformat()})
    write(pr.read_file(tmp_path, GROUP), {"passes": True, "window_start": START.isoformat()})
    write(tmp_path / le.STUDIES_DIRNAME / f"{GROUP}_backtest.json",
          {"study": GROUP, "gate": {"losers": {"deployable": True, "gate_basis": LAB_GATE_BASIS}},
           "primary_read": {"d_t": {"mean_daily": 0.001, "p_better": 0.001}}})
    monkeypatch.setattr(lab_guards, "guard_report",
                        lambda *a, **k: {"groups": {GROUP: {"holm": {"passes": True}, "lottery": {"passes": True, "measurable": True}}}})
    return tmp_path


def frozen(out, reading=1):
    p = ps.edge_file(out, GROUP, reading)
    return json.loads(p.read_text()) if p.exists() else None


def test_nothing_is_computed_before_the_date(out, monkeypatch):
    daily_marks(0.002)

    def boom(*a, **k):
        raise AssertionError("an arm was compared before the read date")

    monkeypatch.setattr(per, "paired_returns", boom)
    monkeypatch.setattr(ps, "read_navs", boom)
    assert reader(out, EDGE - timedelta(days=1)).run() == [] and frozen(out) is None


def test_a_good_arm_is_adopted_once(out):
    daily_marks(0.002)
    assert kinds(reader(out, EDGE).run()) == [("read_frozen", True)]
    rec = frozen(out)
    assert rec["outcome"] == "adopt" and rec["due"] == EDGE.isoformat() and rec["observations"] == len(weekdays(START, EDGE)) - 1
    assert reader(out, EDGE + timedelta(days=300)).run() == [] and frozen(out, 2) is None


def test_a_bad_paper_arm_is_dropped(out):
    daily_marks(-0.002)
    reader(out, EDGE).run()
    assert frozen(out)["outcome"] == "drop"


def test_inconclusive_is_read_again_a_year_later_on_every_day(out, monkeypatch):
    monkeypatch.setattr(lab_guards, "guard_report",
                        lambda *a, **k: {"groups": {GROUP: {"holm": {"passes": False}, "lottery": {"passes": True, "measurable": True}}}})
    later = EDGE.replace(year=2028)
    daily_marks(0.002, end=later)
    reader(out, EDGE).run()
    assert frozen(out)["outcome"] == "inconclusive"
    assert reader(out, later - timedelta(days=1)).run() == [] and frozen(out, 2) is None
    reader(out, later).run()
    second = frozen(out, 2)
    assert second["due"] == later.isoformat() and second["window_start"] == START.isoformat()
    assert second["observations"] == len(weekdays(START, later)) - 1


def test_it_waits_for_the_fidelity_read_and_for_enough_marks(out):
    pr.read_file(out, GROUP).unlink()
    daily_marks(0.002, skip=set(weekdays(date(2027, 3, 1), date(2027, 6, 1))))
    ev = reader(out, EDGE).run()
    assert kinds(ev) == [("read_waiting", True)] and "fidelity" in ev[0].detail
    write(pr.read_file(out, GROUP), {"passes": True, "window_start": START.isoformat()})
    ev = reader(out, EDGE).run()
    assert kinds(ev) == [("read_waiting", True)] and "of the 200" in ev[0].detail and frozen(out) is None
    assert kinds(reader(out, EDGE).run()) == [("read_waiting", False)]


def test_a_restarted_clock_moves_the_read_and_the_window(out):
    fix = date(2027, 4, 5)
    write(pr.read_file(out, GROUP), {"passes": False, "window_start": START.isoformat()})
    write(pr.restart_file(out, GROUP), {"from": fix.isoformat()})
    due = EDGE + (fix - START)
    daily_marks(0.002, end=due)
    ev = reader(out, EDGE).run()  # the second fidelity read is not there yet
    assert frozen(out) is None and all(e.kind != "read_frozen" for e in ev)
    write(pr.read_file(out, GROUP, 2), {"passes": True, "window_start": fix.isoformat()})
    assert reader(out, due - timedelta(days=1)).run() == []
    reader(out, due).run()
    rec = frozen(out)
    assert rec["window_start"] == fix.isoformat() and rec["observations"] == len(weekdays(fix, due)) - 1


def test_a_twice_failed_group_is_dropped_with_no_marks(out):
    write(pr.read_file(out, GROUP), {"passes": False, "window_start": START.isoformat()})
    write(pr.restart_file(out, GROUP), {"from": START.isoformat()})
    write(pr.read_file(out, GROUP, 2), {"passes": False, "window_start": START.isoformat()})
    reader(out, EDGE).run()
    assert frozen(out)["outcome"] == "drop" and frozen(out)["paper"] is None


def test_a_missing_backtest_read_waits(out):
    daily_marks(0.002)
    (out / le.STUDIES_DIRNAME / f"{GROUP}_backtest.json").unlink()
    ev = reader(out, EDGE).run()
    assert kinds(ev) == [("read_waiting", True)] and frozen(out) is None


# -- the window and what is reported beside a read --------------------------------

def test_a_late_run_gives_the_same_read(out):
    later = EDGE + timedelta(days=90)
    daily_marks(0.002, end=EDGE)
    daily_marks(-0.02, end=later, start=EDGE + timedelta(days=1))  # a crash after the due date
    reader(out, later).run()
    rec = frozen(out)
    assert rec["outcome"] == "adopt" and rec["window_end"] == EDGE.isoformat()
    assert rec["observations"] == len(weekdays(START, EDGE)) - 1 and rec["paper"]["n"] == rec["observations"]


def test_a_window_short_of_200_ends_at_the_200th(out):
    later = EDGE + timedelta(days=200)
    gap = set(weekdays(date(2027, 3, 1), date(2027, 5, 14)))  # 55 sessions unmarked
    daily_marks(0.002, end=later, skip=gap)
    reader(out, later).run()
    rec = frozen(out)
    marked = [d for d in weekdays(START, later) if d not in gap]
    assert rec["observations"] == 200 and rec["window_end"] == marked[200].isoformat() > EDGE.isoformat()


def ledger(sql, **kw):
    store = paper_lab_ledger.open_lab_store()
    try:
        with store.engine.begin() as conn:
            conn.execute(text(sql), kw)
    finally:
        store.release()


def fill(oid, side, qty, day, source="fmp_quote"):
    store = paper_lab_ledger.open_lab_store()
    try:
        assert store.apply_fill(oid, "AAA", side, qty, 10.0, 0.0, strategy_id=ARM)
    finally:
        store.release()
    ledger("UPDATE paper_orders SET timestamp = :t, fill_context_json = :c WHERE client_order_id = :o",
           t=f"{day.isoformat()} 16:00:00.000000", c=json.dumps({"quote_source": source}), o=oid)


def test_what_is_reported_beside_the_read(out):
    from execution import lab_sleeve_store

    daily_marks(0.002)
    buy, sell = date(2027, 2, 1), date(2027, 3, 1)
    for i, source in enumerate(("fmp_quote", "yahoo_fmp_unavailable")):  # one clean round trip, one with a Yahoo entry
        entry, leave = buy + timedelta(days=60 * i), sell + timedelta(days=60 * i)
        fill(f"b{i}", "buy", 10.0, entry, source)
        fill(f"s{i}", "sell", 10.0, leave)
        ledger("UPDATE paper_closed_trades SET entry_ts = :a, exit_ts = :b WHERE trade_id = :i",
               a=f"{entry.isoformat()} 16:00:00.000000", b=f"{leave.isoformat()} 16:00:00.000000", i=i + 1)
    store = paper_lab_ledger.open_lab_store()
    lab_sleeve_store.ensure_tables(store.engine)
    store.release()
    ledger("INSERT INTO lab_sleeve_pauses (sleeve_id, stop, session_date, value, threshold, evidence, paused_at, unpaused_at) "
           "VALUES (:s, 'drawdown', '2027-06-01', -0.3, -0.25, '{}', '2027-06-02 06:30:00.000000', '2027-06-04 16:00:00.000000')", s=ARM)

    reader(out, EDGE).run()
    beside = frozen(out)["beside"]["sleeves"]
    assert beside[ARM]["paused_sessions"] == 3 and beside[EW]["paused_sessions"] == 0  # 2, 3 and 4 June
    assert beside[ARM]["yahoo_fills"] == 1 and beside[ARM]["yahoo_days"] == ["2027-04-02"]
    assert beside[ARM]["closed_trades"]["n"] == 2 and beside[ARM]["closed_trades_without_yahoo"]["n"] == 1
    assert beside[EW]["closed_trades"] == {"n": 0, "mean_realized_pnl_pct": None, "realized_pnl": None}


def test_no_marks_at_all_names_the_ledger(out):
    ev = reader(out, EDGE).run()
    assert kinds(ev) == [("read_waiting", True)] and "no marks" in ev[0].detail


def test_pooled_drawdown_ignores_a_sleeve_joining_and_correlation_needs_days():
    days = [f"d{i:02d}" for i in range(30)]
    a = {d: 100.0 for d in days}
    a["d10"] = 90.0
    late = {d: 100.0 for d in days[15:]}
    assert per.pooled_max_drawdown({"a": a, "late": late}, days) == pytest.approx(-0.10)
    assert per.pooled_max_drawdown({"a": {}}, days) is None
    r = per.daily_returns(a, days)
    assert per.correlation(r, r) == pytest.approx(1.0) and per.correlation(r, {"d01": 0.0}) is None


def test_l4_exploratory_has_correlations_and_drawdown(out):
    daily_marks(0.002)
    got = reader(out, EDGE)._l4_exploratory(ARM, [d.isoformat() for d in weekdays(START, EDGE)])
    assert set(got) == {"trend_correlation", "pooled_max_drawdown"}


# -- A1 ------------------------------------------------------------------------

def a1_marks(out, n, step_picks=0.0, step_twin=0.0, planned=True, nulls=()):
    from execution import agent_paper as ap

    days, d = [], ap.START_DATE
    while len(days) < n + len(nulls):
        if weekday(d):
            days.append(d)
        d += timedelta(days=1)
    path = ap.root_dir(out) / ap.MARKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    navs = {ap.PICKS: 25000.0, ap.TWIN: 25000.0}
    lines = []
    for i, day in enumerate(days):
        arms = {}
        for arm, step in ((ap.PICKS, step_picks), (ap.TWIN, step_twin)):
            navs[arm] *= 1.0 + step + (0.001 * math.sin(i) if arm == ap.PICKS else 0.0)
            arms[arm] = {"nav": None if i in nulls else navs[arm], "cash": 0.5 * navs[arm], "accrued_dividends": 0.0}
        lines.append(json.dumps({"date": day.isoformat(), "arms": arms}))
        if planned:
            write(ap.session_dir(day, out) / "plan.json", {})
    path.write_text("\n".join(lines) + "\n")
    return days


def a1_exposed(out, n, twin_cash_share=0.55, picks_multiple=2.0, extra=0.0, thin_days=0):
    """Picks invested 90%, the twin less; picks' return is a multiple of the twin's, so exposure explains the difference."""
    from execution import agent_paper as ap

    days, d = [], ap.START_DATE
    while len(days) < n:
        if weekday(d):
            days.append(d)
        d += timedelta(days=1)
    navs, lines = {ap.PICKS: 25000.0, ap.TWIN: 25000.0}, []
    for i, day in enumerate(days):
        r = 0.002 + 0.001 * math.sin(i)
        navs[ap.PICKS] *= 1.0 + picks_multiple * r + extra
        navs[ap.TWIN] *= 1.0 + r
        arms = {a: {"nav": navs[a], "cash": share * navs[a], "accrued_dividends": 0.0}
                for a, share in ((ap.PICKS, 0.10), (ap.TWIN, 0.80 if i < thin_days else twin_cash_share))}
        lines.append(json.dumps({"date": day.isoformat(), "arms": arms}))
        write(ap.session_dir(day, out) / "plan.json", {})
    path = ap.root_dir(out) / ap.MARKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return days


def a1_rec(out, look=1):
    p = ps.a1_file(out, look)
    return json.loads(p.read_text()) if p.exists() else None


def test_the_first_return_has_no_exposure_match(tmp_path):
    from execution import agent_paper as ap

    a1_marks(tmp_path, 3, 0.01, 0.0)
    rows = per.a1_series(ap.latest_marks(tmp_path), 25000.0, ap.PICKS, ap.TWIN)
    assert len(rows) == 3 and rows[0]["a"] is None and rows[0]["d"] == pytest.approx(0.01)
    assert rows[1]["ratio"] == pytest.approx(1.0) and rows[1]["a"] == pytest.approx(rows[1]["d"])


def test_a1_shows_nothing_before_its_count_and_one_health_check(tmp_path, monkeypatch):
    days = a1_marks(tmp_path, 251, 0.01, 0.0)
    monkeypatch.setattr(per, "a1_series", lambda *a, **k: pytest.fail("A1 was compared before the read"))
    ev = reader(tmp_path, days[-1]).run()
    assert kinds(ev) == [("read_health_check", True)] and "251" in ev[0].detail and a1_rec(tmp_path) is None
    assert reader(tmp_path, days[-1]).run() == []


def test_a1_is_read_on_exactly_the_first_252_returns(tmp_path):
    days = a1_marks(tmp_path, 260, 0.01, 0.0, nulls={5})
    reader(tmp_path, days[-1]).run()
    rec = a1_rec(tmp_path)
    assert rec["n"] == 252 and rec["final"] is True and rec["outcome"] == "the agent picks better than the score"
    assert rec["spans_over_one_session"] == 1 and len(rec["null_sessions"]) == 1 and rec["sessions"] == 253


def test_a1_without_enough_decisions_is_inconclusive_then_read_at_504(tmp_path):
    days = a1_marks(tmp_path, 252, 0.01, 0.0, planned=False)
    reader(tmp_path, days[-1]).run()
    assert a1_rec(tmp_path)["final"] is False
    days = a1_marks(tmp_path, 504, 0.01, 0.0, planned=False)
    reader(tmp_path, days[-1]).run()
    assert a1_rec(tmp_path, 2)["final"] is True and a1_rec(tmp_path, 2)["outcome"].startswith("inconclusive")


def test_a1_waits_without_the_seeded_cash(tmp_path):
    days = a1_marks(tmp_path, 252)
    ev = reader(tmp_path, days[-1], agent_cash=lambda: None).run()
    assert ("read_waiting", True) in kinds(ev) and a1_rec(tmp_path) is None


def test_a1_exposure_alone_is_not_picking(tmp_path):
    days = a1_exposed(tmp_path, 252)
    reader(tmp_path, days[-1]).run()
    rec = a1_rec(tmp_path)
    assert rec["outcome"].startswith("the agent did better, not shown") and rec["final"] is True
    assert rec["a"]["mean_daily"] == pytest.approx(0.0, abs=2e-4) and rec["largest_ratio"] == pytest.approx(2.0)


def test_a1_without_a_comparable_twin_cannot_show_picking(tmp_path):
    days = a1_exposed(tmp_path, 252, twin_cash_share=0.80, picks_multiple=5.0)  # the twin under 30% invested: no a_k at all
    reader(tmp_path, days[-1]).run()
    rec = a1_rec(tmp_path)
    assert rec["a_missing_share"] == 1.0 and rec["outcome"].startswith("the agent did better, not shown")
    assert rec["largest_ratio"] is None


@pytest.mark.parametrize("thin_days,outcome", [(20, "the agent picks better than the score"),
                                              (80, "the agent did better, not shown")])
def test_a1_drops_a_missing_exposure_match_only_up_to_a_fifth(tmp_path, thin_days, outcome):
    days = a1_exposed(tmp_path, 252, extra=0.004, thin_days=thin_days)
    reader(tmp_path, days[-1]).run()
    rec = a1_rec(tmp_path)
    assert rec["outcome"].startswith(outcome) and rec["a"]["p_better"] < per.A1_P  # a_k alone would pass both times
    assert rec["a_missing_share"] == pytest.approx((thin_days) / 252, abs=2 / 252)


def test_a1_worse_is_reported_once_and_a_final_look_is_the_last(tmp_path):
    days = a1_marks(tmp_path, 252, -0.01, 0.0)
    ev = reader(tmp_path, days[-1]).run()
    assert a1_rec(tmp_path)["outcome"] == "the agent picks worse than the score"
    assert [e.kind for e in ev if e.subject == "a1_agent_picks"].count("read_frozen") == 1
    days = a1_marks(tmp_path, 504, 0.01, 0.0)
    assert reader(tmp_path, days[-1]).run() == [] and a1_rec(tmp_path, 2) is None
    assert a1_rec(tmp_path)["outcome"] == "the agent picks worse than the score"


def test_a1_ignores_marks_after_the_pass(tmp_path):
    days = a1_marks(tmp_path, 260, 0.01, 0.0)
    reader(tmp_path, days[240]).run()
    assert a1_rec(tmp_path) is None


# -- O1 -------------------------------------------------------------------------

class Store:
    def __init__(self, rows):
        self.rows = rows

    def trades(self, status=None):
        return self.rows


def trade(i, arm="put", status="closed", exit_day=None):
    exit_day = exit_day or date(2027, 1, 15) + timedelta(days=28 * i)
    return {"id": i, "arm": arm, "status": status, "entry_session": exit_day - timedelta(days=20), "expiry": exit_day,
            "exit_session": exit_day, "exit_reason": "expiry", "d_pct": float(i % 3 - 1), "d_raw_pct": float(i % 3)}


def o1_rec(out):
    p = ps.o1_file(out)
    return json.loads(p.read_text()) if p.exists() else None


def test_o1_waits_for_24_closed_puts(tmp_path):
    rows = [trade(i) for i in range(23)]
    assert reader(tmp_path, date(2028, 12, 1), options_store=lambda: Store(rows)).run() == [] and o1_rec(tmp_path) is None
    rows += [trade(23), trade(24), trade(99, "spread", exit_day=date(2027, 2, 1))]
    ev = reader(tmp_path, date(2028, 12, 1), options_store=lambda: Store(rows)).run()
    rec = o1_rec(tmp_path)
    assert kinds(ev) == [("read_frozen", True)] and rec["verdict"] is None and rec["arms"]["put"]["closed"] == 24
    assert rec["arms"]["spread"]["closed"] == 1 and rec["through"] == trade(23)["exit_session"].isoformat()


def test_o1_is_read_on_the_last_date_and_waits_for_pending_pnl(tmp_path):
    rows = [trade(1), trade(2, status="exited")]
    ev = reader(tmp_path, ps.O1_LAST_DATE, options_store=lambda: Store(rows)).run()
    assert kinds(ev) == [("read_waiting", True)] and o1_rec(tmp_path) is None
    rows[1]["status"] = "closed"
    rows.append(trade(3, status="open", exit_day=date(2029, 1, 19)))  # expired, no close captured yet
    ev = reader(tmp_path, ps.O1_LAST_DATE, options_store=lambda: Store(rows)).run()
    assert all(e.kind == "read_waiting" for e in ev) and o1_rec(tmp_path) is None
    rows.pop()
    reader(tmp_path, ps.O1_LAST_DATE, options_store=lambda: Store(rows)).run()
    assert o1_rec(tmp_path)["trigger"] == "the last read date" and o1_rec(tmp_path)["arms"]["put"]["d_pct"]["n"] == 2


def test_o1_summary_of_no_trades_is_empty_not_zero():
    s = per.o1_summary([])
    assert s["closed"] == 0 and s["d_pct"]["mean"] is None


def test_o1_ignores_a_24th_put_after_the_pass_and_never_recomputes(tmp_path):
    rows = [trade(i) for i in range(24)]
    end = trade(23)["exit_session"] - timedelta(days=1)
    assert reader(tmp_path, end, options_store=lambda: Store(rows)).run() == [] and o1_rec(tmp_path) is None
    reader(tmp_path, end + timedelta(days=1), options_store=lambda: Store(rows)).run()
    first = o1_rec(tmp_path)
    reader(tmp_path, end + timedelta(days=400), options_store=lambda: Store(rows + [trade(30)])).run()
    assert o1_rec(tmp_path) == first


# -- stale marks, guards, errors, the real openers and the scheduler stage ----------

def test_stale_marks_never_decide_a_read(out, monkeypatch):
    daily_marks(0.002, end=EDGE - timedelta(days=30))
    ev = reader(out, EDGE).run()
    assert kinds(ev) == [("read_waiting", True)] and "reaching the due date" in ev[0].detail and frozen(out) is None
    daily_marks(0.002, start=EDGE - timedelta(days=29), end=EDGE)
    monkeypatch.setattr(lab_guards, "guard_report",
                        lambda *a, **k: {"groups": {GROUP: {"holm": {"passes": False}, "lottery": {"passes": True, "measurable": True}}}})
    reader(out, EDGE).run()
    assert frozen(out)["outcome"] == "inconclusive"
    later = EDGE.replace(year=2028)  # no marks at all in the second year
    assert all(e.kind == "read_waiting" for e in reader(out, later).run()) and frozen(out, 2) is None


def test_an_unavailable_lottery_waits_but_does_not_delay_a_drop(out, monkeypatch):
    monkeypatch.setattr(lab_guards, "guard_report", lambda *a, **k: {"groups": {GROUP: {
        "holm": {"passes": True}, "lottery": {"passes": False, "measurable": False, "reason": "no window"}}}})
    daily_marks(0.002)
    ev = reader(out, EDGE).run()
    assert kinds(ev) == [("read_waiting", True)] and "lottery" in ev[0].detail and frozen(out) is None


def test_an_unavailable_lottery_still_drops_a_bad_arm(out, monkeypatch):
    monkeypatch.setattr(lab_guards, "guard_report", lambda *a, **k: {"groups": {GROUP: {
        "holm": {"passes": True}, "lottery": {"passes": False, "measurable": False}}}})
    daily_marks(-0.002)
    reader(out, EDGE).run()
    assert frozen(out)["outcome"] == "drop"


def test_a_bug_is_an_error_not_a_wait(out, monkeypatch):
    daily_marks(0.002)
    monkeypatch.setattr(per, "edge_decision", lambda **k: (_ for _ in ()).throw(TypeError("bug")))
    ev = reader(out, EDGE).run()
    assert kinds(ev) == [("error", True)] and "TypeError" in ev[0].detail and frozen(out) is None


def test_a_group_that_does_not_trade_is_not_read(out):
    write(le.group_path(out, GROUP), {"group": GROUP, "trades": False, "edge_read": EDGE.isoformat()})
    daily_marks(0.002)
    assert reader(out, EDGE).run() == [] and frozen(out) is None


def test_the_real_options_and_agent_openers_read_only_and_create_nothing():
    from data import options_snapshot_store as oss
    from db_config import sqlite_file_path
    from execution import paper_agent_ledger as pal
    from pathlib import Path

    options = Path(sqlite_file_path(oss.resolve_options_snapshot_database_url()[0]))
    agent = Path(sqlite_file_path(pal.agent_ledger_url()[0]))
    assert ps._open_options_store() is None and ps._seeded_agent_cash() is None
    assert not options.exists() and not agent.exists()
    oss.OptionsSnapshotStore()
    store = pal.open_agent_store()
    seeded = pal.seeded_arm_cash(store)
    store.release()
    assert ps._seeded_agent_cash() == seeded == pytest.approx(25000.0)
    readonly = ps._open_options_store()
    assert readonly.trades() == []
    with pytest.raises(Exception):
        readonly.record_decision(date(2027, 1, 4), "put", "entry", "no_trade", "x")


def test_the_scheduler_stage_is_silent_on_a_dry_run_and_reports_a_real_one(out, monkeypatch):
    from types import SimpleNamespace

    from scripts import lab_scheduler

    daily_marks(0.002, end=EDGE)
    monkeypatch.setattr(lab_scheduler, "pinned_end", lambda now: EDGE)
    now = datetime(2027, 12, 3, 7, tzinfo=timezone.utc)
    assert ps.scheduler_stage(SimpleNamespace(dry_run=True, output_dir=out, now_utc=now)) == [] and frozen(out) is None
    events = ps.scheduler_stage(SimpleNamespace(dry_run=False, output_dir=out, now_utc=now))
    assert [(e.study, e.kind, e.push) for e in events] == [(GROUP, "read_frozen", True)]
    assert frozen(out)["pinned_end"] == EDGE.isoformat()


# -- the stage -------------------------------------------------------------------

def test_one_broken_study_does_not_stop_the_others(out):
    daily_marks(0.002)
    ps.a1_file(out, 1).write_text("{")
    ev = reader(out, EDGE).run()
    assert sorted((e.subject, e.kind) for e in ev) == [("a1_agent_picks", "read_waiting"), (GROUP, "read_frozen")]


def test_status_prints_only_frozen_reads(out):
    assert ps.status(out) == {}
    daily_marks(0.002)
    reader(out, EDGE).run()
    assert list(ps.status(out)) == [f"{GROUP}_edge"]
