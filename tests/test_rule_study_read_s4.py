"""The S4 (extended-hours entries, ``kind="deferral"``) read: study automation
D2 PR 2 (``.claude/study_automation_d2_s4_implementation_plan.md`` section 3,
``docs/experiments/s4_extended_hours_entries.md``).

Synthetic deferral rows and legs in the shapes ``RuleShadowStore.read_deferrals``
/ ``read_frame`` return; the registered S4 definition with a test start date.
Covers: progress shows only the registered fields; the read point (incl. a
post-entry mark that must wait); cancelled / exited-first pairs give B 0;
drops counted; marks from stored closes only (perturbing bars after the mark
session changes nothing); the seeded bootstrap is deterministic; ADOPT / KEEP /
extended_better / UNDERPOWERED (incl. agreement unavailable) / SHADOW_INVALID;
the write-once freeze and the stale check on the deferral identity; the API
path computes nothing.
"""
from __future__ import annotations

import dataclasses
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from execution import rule_studies as rs
from execution import rule_study_read as rsr
from execution.rule_shadow import leg_returns
from scripts import rule_study_report as rpt

ET = ZoneInfo("America/New_York")
START = date(2026, 11, 30)  # Monday: the test activation start date
TODAY = date(2027, 5, 3)  # Monday, 22 weeks in (hard stop 40): last completed session Fri 2027-04-30
LAST_DAY = date(2027, 4, 30)
S4 = dataclasses.replace(
    next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s4_extended_hours_entries"),
    status=rs.STATUS_ACTIVE, start_date=START)


def _et(d: date, h: int, mi: int = 0) -> pd.Timestamp:
    return pd.Timestamp(datetime(d.year, d.month, d.day, h, mi, tzinfo=ET)).tz_convert("UTC")


def _entry_day(i: int) -> date:
    # Four entries a week (Tue..Fri), weeks from Tue 2026-12-01: 80 entries span 20 ISO weeks.
    return date(2026, 12, 1) + timedelta(days=7 * (i // 4) + (i % 4))


def _session(i: int) -> str:
    return "pre" if i % 2 == 0 else "post"


def _entry_ts(i: int) -> pd.Timestamp:
    return _et(_entry_day(i), 8, 0) if _session(i) == "pre" else _et(_entry_day(i), 16, 30)


def _a_net(i: int) -> float:
    return 0.01 * ((i * 7) % 5 - 2)  # -0.02 .. +0.02


def _deferral(i, status="opened", *, sym=None, ts=None, session=None, spread=None, pre_macro="BUY"):
    ts = ts if ts is not None else _entry_ts(i)
    return {
        "id": i + 1, "study_id": S4.study_id, "symbol": sym or f"S{i}", "source_entry_ts": ts,
        "decision_session": session or _session(i), "decided_at": ts - pd.Timedelta(milliseconds=500),
        "decision_cycle_id": f"d{i}", "decision_price": 100.0,
        "ext_spread_bps": (10.0 + i % 7) if spread is None else spread,
        "target_session_date": None, "status": status, "b_unpriced_cycles": 0,
        "resolved_at": None if status == "pending" else ts + pd.Timedelta(hours=18),
        "resolved_cycle_id": None, "b_action_signal": "HOLD" if status == "deferred_cancelled" else "BUY",
        "b_pre_macro_signal": pre_macro, "b_price": None, "b_cycle_started_at": None, "created_at": ts,
    }


def _leg(i, arm, *, status="closed", net=0.0, sym=None, ts=None, opened_at=None, exit_ts=None,
         price=100.0, mult=2.5, reason="signal_sell"):
    ts = ts if ts is not None else _entry_ts(i)
    if opened_at is None:
        opened_at = ts + pd.Timedelta(minutes=1) if arm == "A" else _et((ts.tz_convert(ET) + pd.Timedelta(
            days=1)).date(), 9, 47)
    closed = status == "closed"
    return {
        "study_id": S4.study_id, "arm": arm, "symbol": sym or f"S{i}", "source_entry_ts": ts,
        "source_entry_price": price, "qty": 2.0, "market_cap": 3e12, "atr_multiple": mult,
        "entry_atr": 2.0, "atr_source": "entry_snapshot", "opened_at": opened_at,
        "status": status, "net_ret": net if closed else None, "close_reason": reason if closed else None,
        "exit_cycle_id": f"x{arm}{i}" if closed else None,
        "exit_ts": (exit_ts if exit_ts is not None else ts + pd.Timedelta(days=3)) if closed else None,
        "exit_price": price * (1 + net) if closed else None, "last_price": None,
        "holding_days": 3.0 if closed else None,
    }


def _study(n=80, *, shift=0.01, noise=0.004, status=lambda i: "opened"):
    """n entries; an ``opened`` pair's B closes at A + shift + noise."""
    defs, legs = [], []
    for i in range(n):
        st = status(i)
        defs.append(_deferral(i, st))
        a = _a_net(i)
        legs.append(_leg(i, "A", net=a))
        if st == "opened":
            legs.append(_leg(i, "B", net=a + shift + noise * ((i % 3) - 1), price=100.5))
    return pd.DataFrame(defs), pd.DataFrame(legs)


def _real(legs, reason=None):
    out = []
    for leg in legs[legs["arm"] == "A"].to_dict("records"):
        out.append({"strategy_id": "main_pipeline", "symbol": leg["symbol"],
                    "entry_ts": leg["source_entry_ts"].isoformat(),
                    "exit_ts": leg["exit_ts"].isoformat() if leg["exit_ts"] is not None else None,
                    "close_reason": reason or leg["close_reason"]})
    return out


def _report(defs, legs, *, real="mirror", today=TODAY, closes=None, compute=True, decisions=None, study=S4,
            **kw):
    real = _real(legs) if real == "mirror" else real
    return rpt.build_report(study, legs, real, today, decisions, deferrals=defs,
                            leg_closes={} if closes is None else closes, compute_results=compute, **kw)


def _series(values):
    """{date: close} -> a close series on a naive DatetimeIndex."""
    return pd.Series(list(values.values()), index=pd.to_datetime(list(values.keys())))


# -- progress before the read point ---------------------------------------------------

PROGRESS_ALLOWED = {
    "kind", "study_id", "title", "doc_path", "start_date", "rebased_at", "entry_profiles", "min_usable_pairs",
    "min_effect", "today_et", "arms", "control_arm", "planned_entries", "hard_stop_weeks", "hard_stop",
    "report_only", "entries", "legs_per_arm", "weeks_elapsed", "pending_b", "deferrals_unavailable",
    "read_point", "read_point_reason", "results", "recommended_arm",
}


def test_progress_shows_only_the_registered_fields():
    defs, legs = _study(30, status=lambda i: ["opened", "deferred_cancelled", "a_exited_first",
                                              "a_lost", "pending"][i % 5])
    rep = _report(defs, legs)
    assert rep["read_point"] is False and rep["results"] is None and rep["recommended_arm"] is None
    assert set(rep) <= PROGRESS_ALLOWED, set(rep) - PROGRESS_ALLOWED
    assert rep["entries"] == 30 and rep["pending_b"] == 6
    assert rep["legs_per_arm"]["A"]["total"] == 30 and rep["legs_per_arm"]["B"]["total"] == 6
    assert rep["weeks_elapsed"] == round((TODAY - START).days / 7.0, 2)
    blob = json.dumps(rep, default=str)
    for word in ("shadow_agreement", "mean_d", "p_value", "cancel", "exited", "verdict", "lower_bound"):
        assert word not in blob, word
    text = rpt.format_report(rep)
    assert "progress only" in text and "mean d" not in text and "cancel" not in text


def test_unreadable_deferral_rows_give_no_counts_and_no_read():
    _defs, legs = _study(80)
    rep = _report(None, legs, deferrals_error="deferral rows unreadable: OperationalError: boom")
    assert rep["entries"] is None and rep["pending_b"] is None and rep["read_point"] is False
    assert "boom" in rep["deferrals_unavailable"]
    assert "UNAVAILABLE" in rpt.format_report(rep)


# -- the read point --------------------------------------------------------------------

def test_read_point_needs_the_80th_entry_resolved():
    defs, legs = _study(80, status=lambda i: "pending" if i == 79 else "opened")
    assert _report(defs, legs)["read_point"] is False
    defs, legs = _study(79)
    assert _report(defs, legs)["read_point"] is False
    defs, legs = _study(80)
    rep = _report(defs, legs)
    assert rep["read_point"] is True and rep["cohort_entries"] == 80
    assert rep["read_point_reason"] == "planned entries reached and every cohort deferral resolved"


def test_only_the_first_80_entries_are_the_cohort():
    defs, legs = _study(85, status=lambda i: "pending" if i >= 80 else "opened")
    rep = _report(defs, legs)
    assert rep["read_point"] is True and rep["cohort_entries"] == 80 and rep["pending_b"] == 5
    assert rep["results"]["B"]["pairs"] == 80


def test_hard_stop_reads_every_resolved_entry_and_drops_pending():
    defs, legs = _study(50, status=lambda i: "pending" if i % 10 == 0 else "opened")
    rep = _report(defs, legs, today=START + timedelta(weeks=40, days=1))
    assert rep["read_point"] is True and rep["read_point_reason"] == "hard stop reached"
    r = rep["results"]["B"]
    assert r["dropped"]["pending_at_hard_stop"] == 5 and r["pairs"] == 45


# -- the hard-stop cohort (batch review 11) ---------------------------------------------
# Hard stop: START + 40 weeks = Mon 2027-09-06 (Labor Day), instant 00:00 ET.
STOP_DAY = date(2027, 9, 6)
AFTER_STOP_READ = date(2027, 9, 8)  # Wed: last completed session Tue 2027-09-07


def _with(defs, legs, extra_defs, extra_legs):
    return (pd.DataFrame(defs.to_dict("records") + list(extra_defs)),
            pd.DataFrame(legs.to_dict("records") + list(extra_legs)))


def test_hard_stop_instant_is_the_reads_hard_stop():
    assert rs.hard_stop_date(S4) == STOP_DAY
    assert rs.hard_stop_instant(S4) == _et(STOP_DAY, 0, 0).to_pydatetime()
    assert _report(*_study(5), today=STOP_DAY)["hard_stop"] is True
    assert _report(*_study(5), today=STOP_DAY - timedelta(days=1))["hard_stop"] is False


def test_a_post_stop_entry_never_joins_the_cohort_nor_holds_the_freeze():
    """The reviewer's repro: 45 resolved entries, then a post entry on Tue
    2027-09-07 (after the stop) whose B opened Wed 09:47. The old read took
    it into the cohort (46) and pended on its marks; each new extended entry
    would push the freeze back again."""
    defs, legs = _study(45)
    ts = _et(date(2027, 9, 7), 16, 30)
    defs, legs = _with(defs, legs, [_deferral(99, "opened", sym="LATE", ts=ts, session="post")], [
        _leg(99, "A", status="open", sym="LATE", ts=ts),
        _leg(99, "B", status="open", sym="LATE", ts=ts, opened_at=_et(AFTER_STOP_READ, 9, 47)),
    ])
    rep = _report(defs, legs, today=AFTER_STOP_READ, closes={"LATE": {"2027-09-07": 100.0}})
    assert rep["read_point"] is True and rep["read_point_reason"] == "hard stop reached"
    assert rep["entries"] == 46 and rep["cohort_entries"] == 45
    assert rep["post_stop_entries_excluded"] == 1 and rep["resolved_after_hard_stop"] == 0
    assert rep["hard_stop_at"] == _et(STOP_DAY, 0, 0).isoformat()
    assert "marks_pending" not in rep and rsr.read_pending_reason(rep) is None
    assert rep["results"]["B"]["pairs"] == 45
    assert rep["results"]["B"]["exploratory"]["coverage"]["study_entries"] == 45
    text = rpt.format_report(rep)
    assert "Hard stop at" in text and "1 entries made after it excluded" in text


def test_more_post_stop_entries_change_nothing():
    defs, legs = _study(45)
    base = _report(defs, legs, today=AFTER_STOP_READ)
    for k, day in enumerate((date(2027, 9, 7), date(2027, 9, 8))):
        ts = _et(day, 8, 0)
        defs, legs = _with(defs, legs, [_deferral(90 + k, "pending", sym=f"P{k}", ts=ts, session="pre")],
                           [_leg(90 + k, "A", status="open", sym=f"P{k}", ts=ts)])
    rep = _report(defs, legs, today=AFTER_STOP_READ)
    assert rep["post_stop_entries_excluded"] == 2 and rep["cohort_entries"] == 45
    assert rep["results"]["B"]["mean_d"] == base["results"]["B"]["mean_d"]
    assert rep["results"]["B"]["dropped"] == base["results"]["B"]["dropped"]


def test_a_pre_stop_entry_whose_b_resolved_after_the_stop_is_dropped_as_pending():
    """Registration: at the hard stop "the cohort is every entry resolved by
    then; those still pending are dropped and counted". A Fri 2027-09-03 post
    entry (before the stop) whose B opened Tue 09-07 (after it) was still
    pending at the stop."""
    defs, legs = _study(45)
    ts = _et(date(2027, 9, 3), 16, 30)
    late = dict(_deferral(98, "opened", sym="EDGE", ts=ts, session="post"),
                resolved_at=_et(date(2027, 9, 7), 9, 47))
    defs, legs = _with(defs, legs, [late], [
        _leg(98, "A", sym="EDGE", ts=ts, net=0.01),
        _leg(98, "B", sym="EDGE", ts=ts, net=0.03, opened_at=_et(date(2027, 9, 7), 9, 47)),
    ])
    rep = _report(defs, legs, today=AFTER_STOP_READ)
    assert rep["cohort_entries"] == 46 and rep["post_stop_entries_excluded"] == 0
    assert rep["resolved_after_hard_stop"] == 1
    r = rep["results"]["B"]
    assert r["dropped"]["pending_at_hard_stop"] == 1 and r["pairs"] == 45
    # Resolved before the stop instant: an ordinary pair.
    defs.loc[defs["symbol"] == "EDGE", "resolved_at"] = _et(date(2027, 9, 3), 23, 0)
    rep = _report(defs, legs, today=AFTER_STOP_READ)
    assert rep["resolved_after_hard_stop"] == 0 and rep["results"]["B"]["pairs"] == 46


def test_an_unreadable_resolution_time_at_the_hard_stop_is_pending_fail_closed():
    defs, legs = _study(45)
    defs.loc[0, "resolved_at"] = pd.NaT
    rep = _report(defs, legs, today=AFTER_STOP_READ)
    assert rep["results"]["B"]["dropped"]["pending_at_hard_stop"] == 1 and rep["results"]["B"]["pairs"] == 44
    # Before the hard stop the planned read point never reads the time.
    defs80, legs80 = _study(80)
    defs80.loc[0, "resolved_at"] = pd.NaT
    assert _report(defs80, legs80)["results"]["B"]["pairs"] == 80


def test_80_entries_resolved_before_the_stop_is_still_the_planned_read():
    defs, legs = _study(80)
    ts = _et(date(2027, 9, 7), 8, 0)
    defs, legs = _with(defs, legs, [_deferral(99, "pending", sym="LATE", ts=ts, session="pre")],
                       [_leg(99, "A", status="open", sym="LATE", ts=ts)])
    rep = _report(defs, legs, today=AFTER_STOP_READ)
    assert rep["read_point_reason"] == "planned entries reached and every cohort deferral resolved"
    assert rep["cohort_entries"] == 80 and rep["post_stop_entries_excluded"] == 1


def test_before_the_hard_stop_nothing_is_cut():
    defs, legs = _study(80)
    rep = _report(defs, legs)
    assert "post_stop_entries_excluded" not in rep and "hard_stop_at" not in rep


def test_a_post_entry_mark_must_wait_for_the_next_sessions_close():
    """The 80th entry is a post entry on Fri 04-30 (16:30 ET), still open, its B
    opened Mon 05-03 09:47. On the Monday read neither leg has a close later
    than its entry: the read pends (nothing measured shown). On Tuesday the
    Monday close marks both."""
    defs, legs = _study(79)
    ts = _et(LAST_DAY, 16, 30)
    defs = pd.DataFrame(defs.to_dict("records") + [_deferral(79, sym="LATE", ts=ts, session="post")])
    legs = pd.DataFrame(legs.to_dict("records") + [
        _leg(79, "A", status="open", sym="LATE", ts=ts),
        _leg(79, "B", status="open", sym="LATE", ts=ts, opened_at=_et(TODAY, 9, 47), price=101.0),
    ])
    closes = {"LATE": _series({"2027-04-29": 99.0, "2027-04-30": 100.0})}
    rep = _report(defs, legs, closes=closes)
    assert rep["read_point"] is True and rep["results"] is None
    assert "2 legs need a close later than their entry" in rep["marks_pending"]
    assert rsr.read_pending_reason(rep).startswith("marks pending")
    tue = TODAY + timedelta(days=1)
    closes = {"LATE": _series({"2027-04-30": 100.0, "2027-05-03": 102.0})}
    rep2 = _report(defs, legs, closes=closes, today=tue)
    assert rep2.get("marks_pending") is None and rep2["results"]["B"]["pairs"] == 80
    assert rep2["mark_session"] == "2027-05-03"


def test_a_missing_mark_close_pends_then_drops_as_a_gap(monkeypatch):
    defs, legs = _study(80)
    legs.loc[(legs["symbol"] == "S3") & (legs["arm"] == "A"), ["status", "net_ret", "exit_ts"]] = ["open", None, None]
    # The last stored bar is 04-29: 04-30 may still be stored (pending) ...
    rep = _report(defs, legs, closes={"S3": _series({"2027-04-29": 100.0})})
    assert "marks_pending" in rep and rep["results"] is None
    # ... but a symbol with no stored closes, or whose bars stopped more than
    # CLOSE_PENDING_GRACE_SESSIONS sessions ago, is a gap: the pair drops, counted.
    for closes in ({}, {"S3": _series({"2027-04-19": 100.0, "2027-04-20": 100.0})}):
        r = _report(defs, legs, closes=closes)["results"]["B"]
        assert r["dropped"]["mark_gap"] == 1 and r["pairs"] == 79


def test_leg_closes_unavailable_makes_the_read_pend():
    defs, legs = _study(80)
    rep = rpt.build_report(S4, legs, _real(legs), TODAY, deferrals=defs, leg_closes=None)
    assert rep["results"] is None and "marks_unavailable" in rep
    assert rsr.read_pending_reason(rep).startswith("marks unavailable")


# -- pairs ---------------------------------------------------------------------------

def test_cancelled_and_exited_first_pairs_give_b_zero():
    status = lambda i: ["opened", "deferred_cancelled", "a_exited_first", "opened"][i % 4]  # noqa: E731
    defs, legs = _study(80, shift=0.01, noise=0.0, status=status)
    rep = _report(defs, legs)
    r = rep["results"]["B"]
    expected = []
    for i in range(80):
        expected.append(0.01 if status(i) == "opened" else -_a_net(i))
    assert r["pairs"] == 80
    assert r["mean_d"] == pytest.approx(sum(expected) / 80)
    x = r["exploratory"]
    assert x["cancelled"] == 20 and x["exited_first"] == 20 and x["cancelled_share"] == pytest.approx(0.25)
    assert r["disclosures"]["cancelled_with_pre_macro_buy"] == 20


def test_drops_are_counted_by_reason():
    status = lambda i: {0: "a_lost", 1: "b_unpriced", 2: "b_missed_session"}.get(i, "opened")  # noqa: E731
    defs, legs = _study(80, status=status)
    legs.loc[(legs["symbol"] == "S3") & (legs["arm"] == "B"), "status"] = "row_lost"
    legs = legs[~((legs["symbol"] == "S4") & (legs["arm"] == "B"))]  # opened, but its B leg is missing
    defs.loc[defs["symbol"] == "S5", "status"] = "something_new"
    r = _report(defs, legs)["results"]["B"]
    d = r["dropped"]
    assert (d["a_lost"], d["b_unpriced"], d["b_missed_session"], d["row_lost"], d["missing_leg"],
            d["unknown_status"]) == (1, 1, 1, 1, 1, 1)
    assert r["pairs"] == 74


def test_marks_use_stored_closes_only_and_bars_after_the_mark_session_change_nothing():
    """Open legs are marked at the stored close of the last completed session
    before the read day, never at ``last_price``; perturbing every bar dated
    after the mark session (and ``last_price``) leaves the read byte-identical."""
    defs, legs = _study(80)
    open_syms = [f"S{i}" for i in range(0, 80, 9)]
    legs.loc[legs["symbol"].isin(open_syms), ["status", "net_ret", "exit_ts"]] = ["open", None, None]
    legs.loc[legs["symbol"].isin(open_syms), "last_price"] = 50.0

    def closes(after):
        out = {}
        for k, s in enumerate(open_syms):
            vals = {"2027-04-28": 100.0, "2027-04-29": 101.0, "2027-04-30": 100.0 + k}
            vals.update({d: after for d in ("2027-05-03", "2027-05-04", "2027-06-01")})
            out[s] = _series(vals)
        return out

    r1 = _report(defs, legs, closes=closes(1.0))
    legs2 = legs.copy()
    legs2.loc[legs2["symbol"].isin(open_syms), "last_price"] = 999.0
    r2 = _report(defs, legs2, closes=closes(5000.0))
    assert json.dumps(r1, default=str, sort_keys=True) == json.dumps(r2, default=str, sort_keys=True)
    # The mark is the 04-30 close, with the exit cost.
    k = 1
    a = legs[(legs["symbol"] == open_syms[k]) & (legs["arm"] == "A")].iloc[0]
    _g, net = leg_returns(a["source_entry_price"], 100.0 + k, qty=a["qty"], market_cap=a["market_cap"])
    assert r1["results"]["B"]["marked_to_market"] == len(open_syms)
    assert net is not None


def test_a_leg_closed_on_the_read_day_is_marked_by_the_s3_rule():
    defs, legs = _study(80)
    sel = (legs["symbol"] == "S1") & (legs["arm"] == "A")
    legs.loc[sel, "exit_ts"] = _et(TODAY, 11, 0)
    legs.loc[sel, "net_ret"] = 0.5  # its stored return is not used today
    rep = _report(defs, legs, closes={"S1": _series({"2027-04-29": 99.0, "2027-04-30": 100.0})})
    a = legs[sel].iloc[0]
    _g, net_a = leg_returns(a["source_entry_price"], 100.0, qty=a["qty"], market_cap=a["market_cap"])
    defs2, legs2 = _study(80)
    rep_ref = _report(defs2, legs2)
    b = legs[(legs["symbol"] == "S1") & (legs["arm"] == "B")].iloc[0]["net_ret"]
    old_d = b - _a_net(1)
    new_d = b - net_a
    assert rep["results"]["B"]["mean_d"] == pytest.approx(rep_ref["results"]["B"]["mean_d"] + (new_d - old_d) / 80)


def test_b_opened_at_the_prior_close_is_disclosed():
    defs, legs = _study(80)
    # S2's B opened on 2026-12-04 09:47 at exactly the 12-03 stored close.
    b_day = (_entry_ts(2).tz_convert(ET) + pd.Timedelta(days=1)).date()
    legs.loc[(legs["symbol"] == "S2") & (legs["arm"] == "B"), "source_entry_price"] = 97.25
    closes = {"S2": _series({(b_day - timedelta(days=1)).isoformat(): 97.25, b_day.isoformat(): 98.0}),
              "S6": _series({"2026-12-01": 10.0})}
    r = _report(defs, legs, closes=closes)["results"]["B"]
    assert r["disclosures"]["b_opened_at_prior_close"] == 1
    # S6's prior close (10.0) is checked and differs; the other 78 have no stored closes.
    assert r["disclosures"]["b_prior_close_unchecked"] == 78


# -- inference and verdicts -------------------------------------------------------------

def test_bootstrap_is_seeded_and_deterministic():
    defs, legs = _study(80, shift=0.003, noise=0.01)
    r1, r2 = _report(defs, legs)["results"]["B"], _report(defs, legs)["results"]["B"]
    assert r1["p_value"] == r2["p_value"] and r1["p_value_lower"] == r2["p_value_lower"]
    assert r1["lower_bound"] == r2["lower_bound"]
    d = [(_a_net(i) + 0.003 + 0.01 * ((i % 3) - 1)) - _a_net(i) for i in range(80)]
    wk = [f"{_entry_ts(i).tz_convert(ET).isocalendar()[0]}-W{_entry_ts(i).tz_convert(ET).isocalendar()[1]:02d}"
          for i in range(80)]
    ref = rsr.sign_flip_lower_bound(d, wk, alpha=0.05, draws=10_000, seed=20261127)
    assert r1["p_value"] == ref["p_value"] and r1["clusters"] == 20
    mirror = rsr.sign_flip_lower_bound([-x for x in d], wk, alpha=0.05, draws=10_000, seed=20261127)
    assert r1["p_value_lower"] == mirror["p_value"]


def test_adopt_is_report_only_with_recommended_arm_b():
    defs, legs = _study(80, shift=0.01, noise=0.004)
    rep = _report(defs, legs)
    r = rep["results"]["B"]
    assert rep["shadow_agreement"]["rate"] == 1.0
    assert r["verdict"] == rsr.VERDICT_ADOPT and r["p_value"] < 0.05 and r["mean_d"] >= 0.005
    assert r["tail_no_worse"] is True and rep["recommended_arm"] == "B"
    assert rep["report_only"] is True and "report-only" in rep["adoption_note"]
    assert rsr.read_pending_reason(rep) is None
    text = rpt.format_report(rep)
    assert "verdict: ADOPT" in text and "report-only" in text


def test_keep_when_the_effect_is_below_the_threshold():
    defs, legs = _study(80, shift=0.003, noise=0.001)
    rep = _report(defs, legs)
    r = rep["results"]["B"]
    assert r["verdict"] == rsr.VERDICT_KEEP and r["verdict_sub_reason"] is None
    assert rep["recommended_arm"] is None


def test_keep_when_the_tail_is_worse():
    defs, legs = _study(80, shift=0.012, noise=0.0)
    legs.loc[(legs["arm"] == "B") & legs["symbol"].isin(["S0", "S10", "S20", "S30", "S40"]), "net_ret"] = -0.30
    r = _report(defs, legs)["results"]["B"]
    assert r["tail_no_worse"] is False and r["verdict"] == rsr.VERDICT_KEEP


def test_keep_extended_better_with_the_mirrored_p():
    defs, legs = _study(80, shift=-0.01, noise=0.004)
    r = _report(defs, legs)["results"]["B"]
    assert r["verdict"] == rsr.VERDICT_KEEP and r["verdict_sub_reason"] == "extended_better"
    assert r["p_value_lower"] < 0.05 and r["mean_d"] <= -0.005
    assert "[extended_better]" in rpt.format_report(_report(defs, legs))


def test_underpowered_below_40_usable_pairs_even_with_agreement_unavailable():
    status = lambda i: "a_lost" if i < 45 else "opened"  # noqa: E731
    defs, legs = _study(80, status=status)
    rep = _report(defs, legs, real=None)  # real closes unreadable: agreement unavailable
    r = rep["results"]["B"]
    assert rep["shadow_agreement"]["rate"] is None
    assert r["pairs"] == 35 and r["verdict"] == rsr.VERDICT_UNDERPOWERED
    assert "shadow agreement unavailable" in r["verdict_reason"]
    assert rsr.read_pending_reason(rep) is None  # operator answer 3: it freezes


def test_agreement_unavailable_with_enough_pairs_pends_and_shows_nothing(tmp_path):
    defs, legs = _study(80)
    rep = _report(defs, legs, real=None)
    assert rep["results"]["B"]["verdict"] is None
    path = tmp_path / "s4_read.json"
    out = rsr.freeze_or_load_read(S4, rep, path)
    assert out["read_pending"].startswith("arm B verdict unavailable") and not path.exists()
    assert out["results"] is None and out["recommended_arm"] is None


def test_shadow_invalid_when_agreement_is_below_90_percent():
    defs, legs = _study(80, shift=0.01)
    rep = _report(defs, legs, real=_real(legs, reason="stop_atr"))
    assert rep["shadow_agreement"]["rate"] == 0.0
    assert rep["results"]["B"]["verdict"] == rsr.VERDICT_SHADOW_INVALID and rep["recommended_arm"] is None


def test_exploratory_splits_appear_only_at_the_read():
    defs, legs = _study(80)
    defs.loc[defs.index[:5], "ext_spread_bps"] = None
    legs.loc[(legs["symbol"] == "S7") & (legs["arm"] == "B"), "atr_multiple"] = 2.0  # live changed before B opened
    x = _report(defs, legs)["results"]["B"]["exploratory"]
    assert x["pairs_opened_under_different_multiples"] == 1 and x["legs_opened_off_registered_multiple"] == 1
    assert x["d_by_session"]["pre"]["pairs"] == 40 and x["d_by_session"]["post"]["pairs"] == 40
    assert x["d_by_spread"]["unknown_spread"] == 5
    assert x["d_by_spread"]["below_median"]["pairs"] + x["d_by_spread"]["at_or_above_median"]["pairs"] == 75
    assert x["b_open_lag_hours"]["n"] == 80 and x["b_open_lag_hours"]["median"] > 0
    assert x["coverage"]["extended_taken_decisions"] is None and "unreadable" in x["coverage"]["reason"]
    dec = pd.DataFrame([{"strategy_id": "main_pipeline", "outcome": "taken", "session": "pre",
                         "trading_date": "2026-12-01"},
                        {"strategy_id": "main_pipeline", "outcome": "taken", "session": "regular",
                         "trading_date": "2026-12-01"}])
    cov = _report(defs, legs, decisions=dec)["results"]["B"]["exploratory"]["coverage"]
    assert cov == {"study_entries": 80, "extended_taken_decisions": 1, "reason": None}


# -- freeze ---------------------------------------------------------------------------

def test_write_once_freeze_and_stale_on_a_deferral_identity_change(tmp_path):
    defs, legs = _study(80)
    rep = _report(defs, legs)
    path = tmp_path / "rule_studies" / "s4_extended_hours_entries_read.json"
    path.parent.mkdir()
    out = rsr.freeze_or_load_read(S4, rep, path)
    assert out["frozen_read_path"] == str(path) and path.exists()
    frozen = json.loads(path.read_text())
    assert frozen["kind"] == "deferral" and frozen["min_usable_pairs"] == 40 and frozen["min_effect"] == 0.005
    # Write-once: a later (different) report prints the frozen read.
    defs2, legs2 = _study(80, shift=-0.01)
    again = rsr.freeze_or_load_read(S4, _report(defs2, legs2), path)
    assert again["results"]["B"]["verdict"] == rsr.VERDICT_ADOPT and json.loads(path.read_text()) == frozen
    # A changed deferral identity key retires it and freezes anew.
    changed = dataclasses.replace(S4, min_effect=0.006)
    assert rsr._frozen_is_stale(changed, frozen) == "min_effect"
    new = rsr.freeze_or_load_read(changed, _report(defs2, legs2, study=changed), path)
    assert new["frozen_read_path"] == str(path)
    assert len(list(path.parent.glob("*.stale-*"))) == 1
    assert json.loads(path.read_text())["min_effect"] == 0.006
    # A deferral read without its identity keys is stale (fail closed); S2's is unaffected.
    assert rsr._frozen_is_stale(S4, {k: v for k, v in frozen.items() if k != "kind"}) == "kind"
    assert "kind" not in rsr.freeze_identity(rs.get_study("s2_atr_stop"))


def test_marks_pending_is_never_frozen(tmp_path):
    defs, legs = _study(80)
    legs.loc[(legs["symbol"] == "S3") & (legs["arm"] == "A"), ["status", "net_ret", "exit_ts"]] = ["open", None, None]
    rep = _report(defs, legs, closes={"S3": _series({"2027-04-29": 100.0})})
    path = tmp_path / "r.json"
    out = rsr.freeze_or_load_read(S4, rep, path)
    assert not path.exists() and out["read_pending"].startswith("marks pending") and out["results"] is None


# -- the API path ----------------------------------------------------------------------

def test_the_api_path_computes_nothing(monkeypatch):
    def never(*a, **k):
        raise AssertionError("compute_results=False must never run the bootstrap")

    defs, legs = _study(80)
    rep = rsr.build_report(S4, legs, _real(legs), TODAY, deferrals=defs, compute_results=False,
                           lower_bound_fn=never)
    assert rep["read_point"] is True and rep["results_computed"] is False
    assert rep["results"] is None and rep["recommended_arm"] is None
    assert "marks_pending" not in rep and "mark_session" not in rep
    assert rsr.read_pending_reason(rep) is None
    rep = rsr.build_report(S4, legs, None, TODAY, deferrals=defs, compute_results=False, lower_bound_fn=never)
    assert rsr.read_pending_reason(rep).startswith("shadow agreement unavailable")


def test_store_status_names_match_the_read():
    from data import rule_shadow_store as rss

    assert rsr.DEFERRAL_STATUS_PENDING == rss.DEFERRAL_PENDING
    assert rsr.DEFERRAL_STATUS_OPENED == rss.DEFERRAL_OPENED
    assert set(rsr.DEFERRAL_B_ZERO_STATUSES) == {rss.DEFERRAL_CANCELLED, rss.DEFERRAL_A_EXITED_FIRST}
    assert set(rsr.DEFERRAL_DROPPED_STATUSES) == {rss.DEFERRAL_A_LOST, rss.DEFERRAL_B_UNPRICED,
                                                  rss.DEFERRAL_B_MISSED_SESSION,
                                                  rss.DEFERRAL_B_MULTIPLE_UNAVAILABLE}
    assert rsr.DEFERRAL_KNOWN_STATUSES == rss.DEFERRAL_STATUSES


def test_load_deferrals_is_strict_and_reports_failures():
    class Boom:
        def read_deferrals(self, study_id, *, strict=False):
            assert strict is True
            raise RuntimeError("db locked")

    df, err = rsr._load_deferrals(Boom(), S4)
    assert df is None and "db locked" in err
    assert rsr._load_deferrals(None, S4)[0] is None
