"""Tests for execution/lab_safety_stops.py and the builder's nightly evaluation
(paper lab C1 PR 2). lab_README "Safety stops": drawdown past 25%, more than 15
points worse than its control, tracking error past 5% annualized over 20
sessions; a pause holds and stops orders, never a verdict. No network; the lab
database is the root conftest's per-test file. Nothing here places an order."""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from execution import lab_eligibility as le
from execution import lab_safety_stops as ss
from execution import lab_sleeve_store
from execution import paper_lab_ledger
from scripts import lab_scheduler as ls
from scripts import lab_sleeve_build as sb
from scripts import lab_sleeves as cli

LOSERS = "lab/l5_short_term_reversal/losers"
EW = "lab/control/equal_weight"


def days(n, start="2027-01-04"):
    return [d.date().isoformat() for d in pd.bdate_range(start, periods=n)]


def series(values, start="2027-01-04"):
    return list(zip(days(len(values), start), values))


# ---------------------------------------------------------------------------
# Drawdown
# ---------------------------------------------------------------------------

def test_drawdown_exactly_25_percent_passes_and_just_past_it_stops():
    navs = series([5000.0, 5200.0, 3900.0])  # 3900 / 5200 - 1 = -25.00%
    r = ss.check_drawdown(navs, since="2027-01-04", on=navs[-1][0])
    assert r.measured and r.value == pytest.approx(-0.25) and not r.triggered
    navs[-1] = (navs[-1][0], 3899.0)
    assert ss.check_drawdown(navs, since="2027-01-04", on=navs[-1][0]).triggered


def test_drawdown_not_measured_without_a_mark_on_the_session():
    navs = series([5000.0, 3000.0])
    r = ss.check_drawdown(navs, since="2027-01-04", on="2027-01-06")
    assert not r.measured and not r.triggered and "not measured" in r.reason


def test_drawdown_peak_restarts_at_the_rearm_day():
    navs = series([5000.0, 3500.0, 3600.0])
    assert ss.check_drawdown(navs, since="2027-01-04", on="2027-01-06").triggered
    r = ss.check_drawdown(navs, since="2027-01-05", on="2027-01-06")
    assert r.value == pytest.approx(0.0) and not r.triggered


# ---------------------------------------------------------------------------
# Worse than its control
# ---------------------------------------------------------------------------

def test_exactly_15_points_worse_passes_and_more_stops():
    arm = series([5000.0, 3750.0])    # -25%
    ctrl = series([5000.0, 4500.0])   # -10%
    r = ss.check_worse_than_control(arm, ctrl, since="2027-01-04", on="2027-01-05")
    assert r.measured and r.value == pytest.approx(-0.15) and not r.triggered
    arm[-1] = ("2027-01-05", 3749.0)
    assert ss.check_worse_than_control(arm, ctrl, since="2027-01-04", on="2027-01-05").triggered


def test_worse_than_control_uses_same_day_current_drawdowns():
    # The control's worst point was earlier; today it has recovered. Only today counts.
    arm = series([5000.0, 4000.0, 4000.0])
    ctrl = series([5000.0, 3000.0, 5000.0])
    r = ss.check_worse_than_control(arm, ctrl, since="2027-01-04", on="2027-01-06")
    assert r.value == pytest.approx(-0.20) and r.triggered


def test_worse_than_control_not_measured_without_the_controls_mark():
    arm = series([5000.0, 3000.0])
    ctrl = series([5000.0])
    r = ss.check_worse_than_control(arm, ctrl, since="2027-01-04", on="2027-01-05")
    assert not r.measured and not r.triggered


# ---------------------------------------------------------------------------
# Tracking error
# ---------------------------------------------------------------------------

def _te_case(a, n=21):
    """First fill + ``n - 1`` sessions; live returns alternate +a/-a, replay 0."""
    ds = days(n)
    navs, nav = [], 5000.0
    for i, d in enumerate(ds):
        if i > 0:
            nav *= 1 + (a if i % 2 else -a)
        navs.append((d, nav))
    replay = [(d, 0.0) for d in ds]
    return navs, replay, ds


def _a_for(te):
    # 20 values of +/-a: mean 0, sample sd = a * sqrt(20/19).
    return te / math.sqrt(252) / math.sqrt(20 / 19)


def test_tracking_error_exactly_5_percent_passes_and_more_stops():
    navs, replay, ds = _te_case(_a_for(0.05))
    r = ss.check_tracking_error(navs, replay, since=ds[0], first_fill=ds[0], on=ds[-1])
    assert r.measured and r.value == pytest.approx(0.05, abs=1e-13) and not r.triggered
    navs, replay, ds = _te_case(_a_for(0.0501))
    assert ss.check_tracking_error(navs, replay, since=ds[0], first_fill=ds[0], on=ds[-1]).triggered


def test_tracking_error_needs_20_sessions_after_the_first_fill():
    navs, replay, ds = _te_case(_a_for(0.2), n=20)  # the fill day + 19 sessions
    r = ss.check_tracking_error(navs, replay, since=ds[0], first_fill=ds[0], on=ds[-1])
    assert not r.measured and not r.triggered and "19 of 20" in r.reason


def test_tracking_error_a_gap_is_not_measured_never_filled():
    navs, replay, ds = _te_case(_a_for(0.2), n=25)
    del navs[10]
    r = ss.check_tracking_error(navs, replay, since=ds[0], first_fill=ds[0], on=ds[-1])
    assert not r.measured and "missing" in r.reason


def test_tracking_error_identical_series_is_zero():
    ds = days(22)
    navs = [(d, 5000.0 * (1.001 ** i)) for i, d in enumerate(ds)]
    replay = [(d, 0.0 if i == 0 else 0.001) for i, d in enumerate(ds)]
    r = ss.check_tracking_error(navs, replay, since=ds[0], first_fill=ds[0], on=ds[-1])
    assert r.measured and r.value == 0.0 and not r.triggered


def test_tracking_error_window_restarts_after_a_rearm():
    navs, replay, ds = _te_case(_a_for(0.2), n=30)
    assert ss.check_tracking_error(navs, replay, since=ds[0], first_fill=ds[0], on=ds[-1]).triggered
    r = ss.check_tracking_error(navs, replay, since=ds[15], first_fill=ds[0], on=ds[-1])
    assert not r.measured


def test_a_control_has_no_worse_than_control_stop():
    res = ss.evaluate(series([5000.0]), series([0.0]), on="2027-01-04", first_fill="2027-01-04")
    assert [r.stop for r in res] == list(ss.STOP_ORDER)
    assert not res[1].measured and "not applicable" in res[1].reason


def test_constants_are_lab_readmes():
    text = (Path(__file__).resolve().parent.parent / "docs" / "experiments" / "lab_README.md").read_text()
    assert "its drawdown from peak passes 25%" in text
    assert "more than 15 points worse than its control's" in text
    assert "passes 5% annualized over any\n  20 trading days" in text
    assert (ss.DRAWDOWN_STOP, ss.WORSE_THAN_CONTROL_POINTS, ss.TRACKING_ERROR_STOP,
            ss.TRACKING_ERROR_WINDOW) == (-0.25, 0.15, 0.05, 20)


# ---------------------------------------------------------------------------
# Pauses, un-pause, the trading flag
# ---------------------------------------------------------------------------

def _tripped():
    return ss.StopResult(ss.STOP_DRAWDOWN, True, True, -0.3, -0.25, "2027-01-04", "2027-01-20", "x")


def test_one_open_pause_per_sleeve_and_unpause_needs_actor_and_reason():
    pid = ss.insert_pause(LOSERS, _tripped(), session_date="2027-01-20", evidence={"a": 1})
    assert pid and ss.insert_pause(LOSERS, _tripped(), session_date="2027-01-21", evidence={}) == 0
    assert ss.unpause(LOSERS, actor="", reason="r")["ok"] is False
    assert ss.unpause(LOSERS, actor="op", reason=" ")["ok"] is False
    now = datetime(2027, 1, 22, 15, tzinfo=timezone.utc)
    res = ss.unpause(LOSERS, actor="op", reason="checked", now=now)
    assert res["ok"] and res["rearmed_from"] == "2027-01-22"
    assert ss.unpause(LOSERS, actor="op", reason="again")["ok"] is False  # nothing open
    rows = ss.read_pauses([LOSERS])
    assert len(rows) == 1 and rows[0]["unpaused_by"] == "op" and rows[0]["stop"] == "drawdown"
    assert ss.rearm_since(rows, LOSERS) == "2027-01-22"
    with pytest.raises(ValueError):
        ss.insert_pause("main_pipeline", _tripped(), session_date="2027-01-20", evidence={})


def test_pause_tables_live_in_the_lab_db_only():
    from sqlalchemy import inspect

    from data.paper_account_store import PaperAccountStore

    ss.insert_pause(LOSERS, _tripped(), session_date="2027-01-20", evidence={})
    ss.record_evaluation(LOSERS, "2027-01-20", [], current=True, paused=True)
    lab = paper_lab_ledger.open_lab_store(readonly=True)
    try:
        assert {"lab_sleeve_pauses", "lab_stop_evaluations"} <= set(inspect(lab.engine).get_table_names())
    finally:
        lab.release()
    main = PaperAccountStore()
    try:
        assert not {"lab_sleeve_pauses", "lab_stop_evaluations"} & set(inspect(main.engine).get_table_names())
    finally:
        main.release()


def test_trading_status_flag():
    last = date(2027, 1, 20)
    # Before the first fill: nothing to evaluate.
    assert ss.trading_status(LOSERS, last_session=last, first_fill=date(2027, 1, 25)).ok
    # Filled, no evaluation for the last session: fail closed.
    st = ss.trading_status(LOSERS, last_session=last, first_fill=date(2027, 1, 4))
    assert not st.ok and "not evaluated" in st.reason
    # An evaluation without that day's mark is not current.
    ss.record_evaluation(LOSERS, "2027-01-20", [], current=False, paused=False)
    assert not ss.trading_status(LOSERS, last_session=last, first_fill=date(2027, 1, 4)).ok
    ss.record_evaluation(LOSERS, "2027-01-20", [], current=True, paused=False)
    assert ss.trading_status(LOSERS, last_session=last, first_fill=date(2027, 1, 4)).ok
    # Paused: no.
    ss.insert_pause(LOSERS, _tripped(), session_date="2027-01-20", evidence={})
    st = ss.trading_status(LOSERS, last_session=last, first_fill=date(2027, 1, 4))
    assert not st.ok and "paused" in st.reason
    # Un-paused on Jan 22: a target signalled before that is not traded; the next one is.
    ss.unpause(LOSERS, actor="op", reason="ok", now=datetime(2027, 1, 22, 15, tzinfo=timezone.utc))
    assert not ss.trading_status(LOSERS, last_session=last, first_fill=date(2027, 1, 4),
                                 signal_day=date(2027, 1, 15)).ok
    assert ss.trading_status(LOSERS, last_session=last, first_fill=date(2027, 1, 4),
                             signal_day=date(2027, 1, 22)).ok


def test_unreadable_pause_table_fails_closed(monkeypatch):
    monkeypatch.setattr(ss, "read_pauses", lambda *a, **k: None)
    st = ss.trading_status(LOSERS, last_session=date(2027, 1, 20), first_fill=date(2027, 1, 25))
    assert not st.ok and "fail closed" in st.reason


# ---------------------------------------------------------------------------
# The nightly evaluation in the builder stage
# ---------------------------------------------------------------------------

@pytest.fixture()
def started(tmp_path):
    """L5 (losers) and its equal-weight control trading since 2027-01-04, with
    targets for that fill day; marks and replay rows are added by each test."""
    paper_lab_ledger.ensure_lab_ledger()
    out = tmp_path / "out"
    edir = le.eligibility_dir(out)
    edir.mkdir(parents=True)
    (edir / "l5_short_term_reversal.json").write_text(json.dumps({
        "group": "l5_short_term_reversal", "trades": True, "start": "2027-01-04",
        "sleeves": {"losers": LOSERS}}))
    (edir / le.EQUAL_WEIGHT_FILE).write_text(json.dumps({"sleeve_id": EW, "gate_passes": True}))
    for sid in (LOSERS, EW):
        p = sb.target_path(out, sid, "2026-12-31")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"fill_day": "2027-01-04", "weights": {"AAA": 1.0}}))

    def builder(now):
        return sb.SleeveBuilder(output_dir=out, cache_dir=tmp_path / "c", now_utc=now,
                                candidates_file=lambda: None, exclusions_file=lambda: None,
                                fetch=lambda *a: {}, guards_fn=lambda _o: {})

    return {"out": out, "builder": builder}


def _marks(sid, navs):
    rows = [{"sleeve_id": sid, "session_date": d, "nav": v, "market_value": v, "cash": 0.0, "realized_pnl": 0.0,
             "income_pnl": 0.0, "n_positions": 1, "source": "test"} for d, v in navs]
    assert lab_sleeve_store.insert_marks(rows) == len(rows)


def _replay(sid, ds):
    assert lab_sleeve_store.insert_replay_days(
        [{"sleeve_id": sid, "session_date": d, "net_return": 0.0} for d in ds]) == len(ds)


def _run(started, on: str):
    b = started["builder"](datetime.fromisoformat(on + "T07:00:00+00:00") + timedelta(days=1))
    b.evaluate_stops(le.trading_sleeves(started["out"]), date.fromisoformat(on))
    return b.events


def test_a_tripped_stop_pauses_once_pushes_once_and_holds(started):
    _marks(LOSERS, series([5000.0, 5000.0, 3700.0]))     # -26%
    _marks(EW, series([5000.0, 5000.0, 4900.0]))
    _replay(LOSERS, days(3))
    _replay(EW, days(3))
    ev = _run(started, "2027-01-06")
    paused = [e for e in ev if e.kind == "paused"]
    assert [e.subject for e in paused] == [LOSERS] and paused[0].push
    rows = ss.read_pauses(None)
    assert len(rows) == 1 and rows[0]["stop"] == "drawdown"
    evidence = json.loads(rows[0]["evidence"])
    assert set(evidence["triggered"]) == {"drawdown", "worse_than_control"}
    # The same night again: no second row, no second push.
    again = _run(started, "2027-01-06")
    assert not [e for e in again if e.kind == "paused"] and len(ss.read_pauses(None)) == 1
    st = ss.trading_status(LOSERS, last_session=date(2027, 1, 6), first_fill=date(2027, 1, 4))
    assert not st.ok
    # The control is unaffected.
    assert ss.trading_status(EW, last_session=date(2027, 1, 6), first_fill=date(2027, 1, 4)).ok


def test_unpause_rearms_from_that_day(started):
    _marks(LOSERS, series([5000.0, 5000.0, 3700.0]))
    _marks(EW, series([5000.0, 5000.0, 3700.0]))
    _replay(LOSERS, days(3))
    _replay(EW, days(3))
    _run(started, "2027-01-06")
    assert {p["sleeve_id"] for p in ss.read_pauses(None)} == {LOSERS, EW}
    for sid in (LOSERS, EW):
        assert ss.unpause(sid, actor="op", reason="reviewed",
                          now=datetime(2027, 1, 7, 1, tzinfo=timezone.utc))["ok"]  # Jan 6, 20:00 ET
    _marks(LOSERS, [("2027-01-07", 3650.0)])
    _marks(EW, [("2027-01-07", 3650.0)])
    _replay(LOSERS, ["2027-01-07"])
    _replay(EW, ["2027-01-07"])
    ev = _run(started, "2027-01-07")
    # Still -27% from the first peak, but the stops re-armed on Jan 6: no new pause.
    assert not [e for e in ev if e.kind == "paused"]
    assert all(p["unpaused_at"] is not None for p in ss.read_pauses(None))


def test_no_mark_for_the_session_is_not_current_and_pushes_once(started):
    _marks(LOSERS, series([5000.0]))
    _marks(EW, series([5000.0]))
    ev = _run(started, "2027-01-05")
    nc = [e for e in ev if e.kind == "stops_not_current"]
    assert nc and nc[0].push
    again = [e for e in _run(started, "2027-01-05") if e.kind == "stops_not_current"]
    assert again and not again[0].push
    st = ss.trading_status(LOSERS, last_session=date(2027, 1, 5), first_fill=date(2027, 1, 4))
    assert not st.ok and "not evaluated" in st.reason


def test_a_healthy_night_records_a_current_evaluation(started):
    _marks(LOSERS, series([5000.0, 5010.0]))
    _marks(EW, series([5000.0, 5005.0]))
    _replay(LOSERS, days(2))
    _replay(EW, days(2))
    ev = _run(started, "2027-01-05")
    assert not [e for e in ev if e.push]
    assert ss.trading_status(LOSERS, last_session=date(2027, 1, 5), first_fill=date(2027, 1, 4)).ok
    rows = ss.read_evaluations([LOSERS])
    res = {r["stop"]: r for r in json.loads(rows[-1]["results"])}
    assert res["drawdown"]["measured"] and res["worse_than_control"]["measured"]
    assert not res["tracking_error"]["measured"]  # 1 of 20 sessions


def test_dry_run_writes_no_pause(started):
    _marks(LOSERS, series([5000.0, 3000.0]))
    _marks(EW, series([5000.0, 5000.0]))
    b = started["builder"](datetime(2027, 1, 6, 7, tzinfo=timezone.utc))
    b.dry_run = True
    b.evaluate_stops(le.trading_sleeves(started["out"]), date(2027, 1, 5))
    assert ss.read_pauses(None) == []
    assert ss.read_evaluations([LOSERS]) == []


def test_the_scheduler_pushes_a_pause_at_high_priority(tmp_path):
    pushes = []

    def stage(sched):
        return [le.Event("paused", LOSERS, "PAUSED")]

    s = ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "c",
                     now_utc=datetime(2026, 12, 1, 7, tzinfo=timezone.utc), runner=lambda argv: 1,
                     notifier=lambda t, m, p: pushes.append((t, p)), candidates_reader=lambda: ["AAA"],
                     sleeve_stage=stage)
    s.run_pass()
    assert ("Lab SLEEVES: sleeves paused", "high") in pushes


# ---------------------------------------------------------------------------
# The operator CLI
# ---------------------------------------------------------------------------

def test_cli_status_and_unpause(started, capsys):
    _marks(LOSERS, series([5000.0, 3000.0]))
    _marks(EW, series([5000.0, 5000.0]))
    _replay(LOSERS, days(2))
    _replay(EW, days(2))
    _run(started, "2027-01-05")
    assert cli.main(["--status", "--output-dir", str(started["out"])]) == 0
    out = capsys.readouterr().out
    assert f"{LOSERS}: from 2027-01-04 -- PAUSED" in out and "OPEN PAUSE" in out
    assert cli.main(["--unpause", LOSERS, "--actor", "op"]) == 1  # no reason
    assert cli.main(["--unpause", "main_pipeline", "--actor", "op", "--reason", "x"]) == 1
    assert cli.main(["--unpause", LOSERS, "--actor", "op", "--reason", "looked at it"]) == 0
    capsys.readouterr()
    cli.main(["--status", "--output-dir", str(started["out"])])
    assert "PAUSED" not in capsys.readouterr().out


def test_nothing_here_places_an_order():
    import ast

    for mod in (ss, cli):
        tree = ast.parse(Path(mod.__file__).read_text())
        calls = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
                 for n in ast.walk(tree) if isinstance(n, ast.Call)}
        assert not calls & {"PaperAccountStore", "FMPPaperBroker", "OrderManager", "open_lab_broker",
                            "submit_order_with_idempotency", "submit_order"}


# ---------------------------------------------------------------------------
# lr037 (review 2026-11-30): L1 and L3 read against their OWN control arm
# ---------------------------------------------------------------------------

@pytest.fixture(params=[("l1_momentum", "managed", "raw"), ("l3_quality", "quality", "multifactor")],
                ids=["L1", "L3"])
def own_control(request, tmp_path):
    """A group whose primary control is one of its own arms (not a shared
    control): both arms trade from 2027-01-04 with targets for that fill day."""
    group, treat, ctrl = request.param
    paper_lab_ledger.ensure_lab_ledger()
    out = tmp_path / "out"
    edir = le.eligibility_dir(out)
    edir.mkdir(parents=True)
    t_id, c_id = f"lab/{group}/{treat}", f"lab/{group}/{ctrl}"
    (edir / f"{group}.json").write_text(json.dumps({
        "group": group, "trades": True, "start": "2027-01-04", "sleeves": {treat: t_id, ctrl: c_id}}))
    for sid in (t_id, c_id):
        p = sb.target_path(out, sid, "2026-12-31")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"fill_day": "2027-01-04", "weights": {"AAA": 1.0}}))

    def builder(now):
        return sb.SleeveBuilder(output_dir=out, cache_dir=tmp_path / "c", now_utc=now,
                                candidates_file=lambda: None, exclusions_file=lambda: None,
                                fetch=lambda *a: {}, guards_fn=lambda _o: {})

    return {"out": out, "builder": builder, "treatment": t_id, "control": c_id}


def test_the_treatment_is_stopped_against_its_own_control_arm(own_control):
    t, c = own_control["treatment"], own_control["control"]
    _marks(t, series([5000.0, 5000.0, 4000.0]))   # -20%: inside the 25% drawdown stop
    _marks(c, series([5000.0, 5000.0, 5050.0]))   # its control is at a new peak: 20 points worse
    _replay(t, days(3))
    _replay(c, days(3))
    ev = _run(own_control, "2027-01-06")
    paused = [e for e in ev if e.kind == "paused"]
    assert [e.subject for e in paused] == [t]
    rows = ss.read_pauses(None)
    assert len(rows) == 1 and rows[0]["stop"] == "worse_than_control"
    evidence = json.loads(rows[0]["evidence"])
    assert evidence["primary_control"] == c and evidence["triggered"] == ["worse_than_control"]
    wtc = {r["stop"]: r for r in evidence["results"]}["worse_than_control"]
    assert wtc["measured"] and wtc["value"] == pytest.approx(-0.20)
    # The control arm itself has no control: not applicable, never paused.
    ctrl_eval = json.loads(ss.read_evaluations([c])[-1]["results"])
    assert {r["stop"]: r for r in ctrl_eval}["worse_than_control"]["reason"].startswith("not applicable")
    assert ss.trading_status(c, last_session=date(2027, 1, 6), first_fill=date(2027, 1, 4)).ok


def test_exactly_15_points_worse_than_its_own_control_does_not_stop(own_control):
    t, c = own_control["treatment"], own_control["control"]
    _marks(t, series([5000.0, 4250.0]))           # -15%
    _marks(c, series([5000.0, 5000.0]))
    _replay(t, days(2))
    _replay(c, days(2))
    ev = _run(own_control, "2027-01-05")
    assert not [e for e in ev if e.kind == "paused"]
    res = {r["stop"]: r for r in json.loads(ss.read_evaluations([t])[-1]["results"])}
    assert res["worse_than_control"]["measured"] and not res["worse_than_control"]["triggered"]


# ---------------------------------------------------------------------------
# lr043 (review 2026-11-30): --status shows no treatment-vs-control difference
# ---------------------------------------------------------------------------

def test_status_hides_the_worse_than_control_value_before_a_read(started, capsys):
    """lab_README "Before a read date": no treatment-versus-control difference.
    The worse-than-control stop's value is exactly that, so --status shows only
    measured / tripped; the stored evaluation row keeps the value."""
    _marks(LOSERS, series([5000.0, 4600.0]))      # -8%
    _marks(EW, series([5000.0, 5100.0]))          # control at a new peak: 8 points worse, no stop
    _replay(LOSERS, days(2))
    _replay(EW, days(2))
    _run(started, "2027-01-05")
    stored = {r["stop"]: r for r in json.loads(ss.read_evaluations([LOSERS])[-1]["results"])}
    assert stored["worse_than_control"]["value"] == pytest.approx(-0.08)     # kept in the row
    st = cli.status(started["out"])
    shown = {r["stop"]: r for r in st["trading"][LOSERS]["last_evaluation"]["results"]}
    assert shown["worse_than_control"]["value"] is None
    assert shown["worse_than_control"]["measured"] and not shown["worse_than_control"]["triggered"]
    assert "points" not in shown["worse_than_control"]["reason"]
    assert cli.main(["--status", "--output-dir", str(started["out"])]) == 0
    text = capsys.readouterr().out
    assert "worse_than_control: ok" in text and "-8.00 points" not in text and "vs its control" not in text
    assert cli.main(["--status", "--json", "--output-dir", str(started["out"])]) == 0
    assert "vs its control" not in capsys.readouterr().out


def test_status_shows_the_evidence_once_a_pause_row_exists(started, capsys):
    _marks(LOSERS, series([5000.0, 5000.0, 3700.0]))
    _marks(EW, series([5000.0, 5000.0, 4900.0]))
    _replay(LOSERS, days(3))
    _replay(EW, days(3))
    _run(started, "2027-01-06")
    assert ss.read_pauses(None)
    st = cli.status(started["out"])
    shown = {r["stop"]: r for r in st["trading"][LOSERS]["last_evaluation"]["results"]}
    assert shown["worse_than_control"]["value"] == pytest.approx(-0.24)
    assert "vs its control" in shown["worse_than_control"]["reason"]
