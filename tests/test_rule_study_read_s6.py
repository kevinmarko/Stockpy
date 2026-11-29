"""The S6 (Kelly weight vs flat probe weight, ``kind="sizing"``) read: study
automation D2 S6 PR 2 (``.claude/study_automation_d2_s6_implementation_plan.md``
section 3, ``docs/experiments/s6_sizing.md``).

Synthetic sizing rows and legs in the shapes ``RuleShadowStore.read_sizing`` /
``read_frame`` return; the registered S6 definition with a test start date.
Covers: d = 100k x (w_B - w_A) x r, zeros included; progress shows only the
registered fields (no d); the read point and the 100-entry cohort; the
seeded bootstrap is deterministic; every verdict and their order
(SHADOW_INVALID -> UNDERPOWERED -> pending -> NOT_COMPARABLE -> ADOPT -> KEEP
/ kelly_better); the weight guard; the dollar tail rule; the early
UNDERPOWERED from the weights alone (operator answer 3); the A/B return
mismatch count; marks from stored closes only (bars after the mark session
change nothing); the write-once freeze and the stale check on the sizing
identity; the API path computes nothing.
"""
from __future__ import annotations

import dataclasses
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from execution import rule_studies as rs
from execution import rule_study_read as rsr
from execution.rule_shadow import leg_returns
from scripts import rule_study_report as rpt

ET = ZoneInfo("America/New_York")
START = date(2026, 11, 30)  # Monday: the test activation start date
TODAY = date(2027, 5, 3)  # Monday, 22 weeks in (hard stop 26): last completed session Fri 2027-04-30
LAST_DAY = date(2027, 4, 30)
S6 = dataclasses.replace(
    next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s6_sizing"),
    status=rs.STATUS_ACTIVE, start_date=START,
    activation_controls={"PAPER_PIPELINE_PROBE_WEIGHT": 0.01, "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY": True})
EQ = 100_000.0


def _et(d: date, h: int, mi: int = 0) -> pd.Timestamp:
    return pd.Timestamp(datetime(d.year, d.month, d.day, h, mi, tzinfo=ET)).tz_convert("UTC")


def _entry_day(i: int) -> date:
    # Five entries a week (Mon..Fri) from Mon 2026-11-30: 100 entries span 20 ISO weeks.
    return START + timedelta(days=7 * (i // 5) + (i % 5))


def _entry_ts(i: int) -> pd.Timestamp:
    return _et(_entry_day(i), 10, 0)


def _week(i: int) -> str:
    iso = _entry_day(i).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _r(i: int) -> float:
    return 0.02 + 0.01 * ((i * 7) % 5 - 2)  # 0.0 .. +0.04


def _sizing(i, *, w_a=0.01, w_b=0.01, source=None, sym=None, ts=None, path=None, snap="same", probe=0.01):
    ts = ts if ts is not None else _entry_ts(i)
    div = abs(w_b - w_a) > 1e-9 if (w_a is not None and w_b is not None) else False
    return {
        "id": i + 1, "study_id": S6.study_id, "symbol": sym or f"S{i}", "source_entry_ts": ts,
        "decision_id": 1000 + i, "decision_cycle_id": f"c{i}", "decided_at": ts - pd.Timedelta(seconds=1),
        "session": "regular", "kelly_target": w_a if div else 0.0,
        "sizing_source": source or ("kelly" if div else "probe"), "regime_multiplier": 1.0,
        "w_a": w_a, "probe_setting": probe, "w_b": w_b,
        "w_b_reason": None if div else "probe_entry", "floor_on": True,
        "snapshot_weight": w_a if snap == "same" else snap, "atr_multiple_at_open": 2.5,
        "sizing_path": path or ("aggregate_kelly_5th_pct" if div else None), "created_at": ts,
    }


def _leg(i, arm, *, status="closed", net=0.0, sym=None, ts=None, price=100.0, mult=2.5, reason="signal_sell"):
    ts = ts if ts is not None else _entry_ts(i)
    closed = status == "closed"
    return {
        "study_id": S6.study_id, "arm": arm, "symbol": sym or f"S{i}", "source_entry_ts": ts,
        "source_entry_price": price, "qty": 10.0, "market_cap": 3e12, "atr_multiple": mult,
        "entry_atr": 2.0, "atr_source": "entry_snapshot", "opened_at": ts + pd.Timedelta(minutes=1),
        "status": status, "net_ret": net if closed else None, "close_reason": reason if closed else None,
        "exit_cycle_id": f"x{i}" if closed else None,
        "exit_ts": ts + pd.Timedelta(days=3) if closed else None,
        "exit_price": price * (1 + net) if closed else None, "last_price": None,
        "holding_days": 3.0 if closed else None, "weight": None,
    }


def _study(n=100, *, divergent=lambda i: i % 2 == 0, w_a=0.008, w_b=0.01, r=_r):
    """n entries; a divergent entry has w_A=w_a (Kelly), w_B=w_b; the others
    are probe entries (w_A = w_B = 0.01). Both legs close at r(i)."""
    rows, legs = [], []
    for i in range(n):
        if divergent(i):
            rows.append(_sizing(i, w_a=w_a, w_b=w_b))
        else:
            rows.append(_sizing(i))
        legs.append(_leg(i, "A", net=r(i)))
        legs.append(_leg(i, "B", net=r(i)))
    return pd.DataFrame(rows), pd.DataFrame(legs)


def _real(legs, reason=None):
    out = []
    for leg in legs[legs["arm"] == "A"].to_dict("records"):
        if leg["exit_ts"] is None or pd.isna(leg["exit_ts"]):
            continue  # a real position still open has no closed trade
        out.append({"strategy_id": "main_pipeline", "symbol": leg["symbol"],
                    "entry_ts": leg["source_entry_ts"].isoformat(),
                    "exit_ts": leg["exit_ts"].isoformat() if leg["exit_ts"] is not None else None,
                    "close_reason": reason or leg["close_reason"]})
    return out


def _report(sizing, legs, *, real="mirror", today=TODAY, closes=None, compute=True, decisions=None, study=S6,
            **kw):
    real = _real(legs) if real == "mirror" else real
    return rpt.build_report(study, legs, real, today, decisions, sizing=sizing,
                            leg_closes={} if closes is None else closes, compute_results=compute, **kw)


def _series(values):
    return pd.Series(list(values.values()), index=pd.to_datetime(list(values.keys())))


def _expected_d(n=100, *, divergent=lambda i: i % 2 == 0, w_a=0.008, w_b=0.01, r=_r):
    return [EQ * ((w_b - w_a) if divergent(i) else 0.0) * r(i) for i in range(n)]


# -- the registered definition --------------------------------------------------------

def test_the_registered_definition_is_the_plans_table():
    d = next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s6_sizing")
    assert d.kind == rs.KIND_SIZING and d.status == rs.STATUS_QUEUED and d.start_date is None
    assert dict(d.arms) == {"A": 2.5, "B": 2.5} and d.control_arm == "A"
    assert d.control_setting == "PAPER_PIPELINE_PROBE_WEIGHT"
    assert (d.planned_entries, d.min_divergent, d.hard_stop_weeks) == (100, 25, 26)
    assert (d.min_shadow_agreement, d.min_comparable_closes, d.one_sided_alpha) == (0.90, 10, 0.05)
    assert (d.bootstrap_draws, d.bootstrap_seed) == (10_000, 20261127)
    assert (d.reference_equity, d.max_weight_ratio) == (100_000.0, 1.25)
    assert d.extra["record_settings"] == ("PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", "ENTRY_DECISION_LOG_ENABLED",
                                          "PAPER_PIPELINE_ATR_STOP_MULTIPLE", "KELLY_SAMPLE_START_DATE")
    assert dict(d.activation_controls) == {}  # filled from the activation record only


# -- progress before the read point ---------------------------------------------------

PROGRESS_ALLOWED = {
    "kind", "study_id", "title", "doc_path", "start_date", "rebased_at", "entry_profiles", "reference_equity",
    "max_weight_ratio", "today_et", "arms", "control_arm", "planned_entries", "min_divergent", "hard_stop_weeks",
    "hard_stop", "entries", "legs_per_arm", "divergent_pairs_in_cohort", "weeks_elapsed", "sizing_unavailable",
    "read_point", "read_point_reason", "results", "recommended_arm",
}


def test_progress_shows_only_the_registered_fields_and_never_d():
    sizing, legs = _study(60)
    rep = _report(sizing, legs)
    assert rep["read_point"] is False and rep["results"] is None and rep["recommended_arm"] is None
    assert set(rep) <= PROGRESS_ALLOWED, set(rep) - PROGRESS_ALLOWED
    assert rep["entries"] == 60 and rep["divergent_pairs_in_cohort"] == {"B": 30}
    assert rep["legs_per_arm"]["A"]["total"] == 60 and rep["legs_per_arm"]["B"]["total"] == 60
    assert rep["weeks_elapsed"] == round((TODAY - START).days / 7.0, 2)
    blob = json.dumps(rep, default=str)
    for word in ("shadow_agreement", "mean_d", "p_value", "verdict", "lower_bound", "sum_w", "dollars"):
        assert word not in blob, word
    text = rpt.format_report(rep)
    assert "progress only" in text and "mean d" not in text and "sum w" not in text


def test_unreadable_sizing_rows_give_no_counts_and_no_read():
    _sizing_rows, legs = _study(100)
    rep = _report(None, legs, sizing_error="sizing rows unreadable: OperationalError: boom")
    assert rep["entries"] is None and rep["divergent_pairs_in_cohort"] is None and rep["read_point"] is False
    assert "boom" in rep["sizing_unavailable"]
    assert "UNAVAILABLE" in rpt.format_report(rep)
    assert rsr.read_pending_reason(dict(rep, read_point=True)).startswith("sizing rows unavailable")


def test_load_sizing_is_strict_and_reports_failures():
    class Boom:
        def read_sizing(self, study_id, *, strict=False):
            assert strict is True
            raise RuntimeError("db locked")

    df, err = rsr._load_sizing(Boom(), S6)
    assert df is None and "db locked" in err
    assert rsr._load_sizing(None, S6)[0] is None


# -- the read point and the cohort ------------------------------------------------------

def test_read_point_is_the_100th_entry_and_the_cohort_is_the_first_100():
    sizing, legs = _study(99)
    assert _report(sizing, legs)["read_point"] is False
    sizing, legs = _study(105)
    rep = _report(sizing, legs)
    assert rep["read_point"] is True and rep["cohort_entries"] == 100 and rep["entries"] == 105
    assert rep["read_point_reason"] == "planned entries and divergent pairs reached"
    assert rep["results"]["B"]["pairs"] == 100 and rep["divergent_pairs_in_cohort"] == {"B": 50}


# -- d arithmetic ---------------------------------------------------------------------

def test_d_is_reference_equity_times_the_weight_gap_times_r_zeros_included():
    sizing, legs = _study(100)
    r = _report(sizing, legs)["results"]["B"]
    exp = _expected_d()
    assert r["pairs"] == 100 and r["mean_d"] == pytest.approx(sum(exp) / 100)
    assert all(exp[i] == 0.0 for i in range(1, 100, 2))  # the probe entries: d = 0, in the mean
    assert r["divergent"] == 50 and r["b_return_mismatch"] == 0
    assert r["weights"]["sum_w_a"] == pytest.approx(50 * 0.008 + 50 * 0.01)
    assert r["weights"]["sum_w_b"] == pytest.approx(1.0)


def test_a_b_return_mismatch_is_counted_and_as_return_is_kept():
    sizing, legs = _study(100)
    ref = _report(sizing, legs)["results"]["B"]
    for i in (0, 2, 4):
        legs.loc[(legs["symbol"] == f"S{i}") & (legs["arm"] == "B"), "net_ret"] = 0.9
    r = _report(sizing, legs)["results"]["B"]
    assert r["b_return_mismatch"] == 3 and r["mean_d"] == ref["mean_d"]


def test_drops_count_toward_the_cohort():
    sizing, legs = _study(100)
    sizing.loc[sizing["symbol"] == "S0", "w_a"] = float("nan")
    legs.loc[(legs["symbol"] == "S1") & (legs["arm"] == "B"), "status"] = "row_lost"
    legs = legs[~((legs["symbol"] == "S2") & (legs["arm"] == "A"))]
    rep = _report(sizing, legs)
    r = rep["results"]["B"]
    assert rep["cohort_entries"] == 100
    assert (r["dropped"]["weight_unreadable"], r["dropped"]["row_lost"], r["dropped"]["missing_leg"]) == (1, 1, 1)
    assert r["pairs"] == 97 and r["weights"]["unreadable"] == 1


# -- inference and verdicts -------------------------------------------------------------

def test_bootstrap_is_seeded_and_deterministic():
    sizing, legs = _study(100)
    r1, r2 = _report(sizing, legs)["results"]["B"], _report(sizing, legs)["results"]["B"]
    assert r1["lower_bound"] == r2["lower_bound"] and r1["p_value"] == r2["p_value"]
    d = _expected_d()
    wk = [_week(i) for i in range(100)]
    ref = rsr.sign_flip_lower_bound(d, wk, alpha=0.05, draws=10_000, seed=20261127)
    assert r1["lower_bound"] == pytest.approx(ref["lower_bound"]) and r1["clusters"] == 20
    mirror = rsr.sign_flip_lower_bound([-x for x in d], wk, alpha=0.05, draws=10_000, seed=20261127)
    assert r1["lower_bound_kelly"] == pytest.approx(mirror["lower_bound"])


def test_adopt_recommends_b_and_names_the_adoption_key():
    sizing, legs = _study(100)  # w_A 0.008 < w_B 0.01 on divergent entries, r >= 0
    rep = _report(sizing, legs)
    r = rep["results"]["B"]
    assert rep["shadow_agreement"]["rate"] == 1.0
    assert r["lower_bound"] > 0 and r["tail_no_worse"] is True
    assert r["verdict"] == rsr.VERDICT_ADOPT and rep["recommended_arm"] == "B"
    assert "PAPER_PIPELINE_FLAT_PROBE_SIZING" in rep["adoption_note"]
    assert rsr.read_pending_reason(rep) is None
    text = rpt.format_report(rep)
    assert "verdict: ADOPT" in text and "Recommended arm: B" in text


def test_keep_kelly_better_when_the_mirrored_bound_is_positive():
    sizing, legs = _study(100, w_a=0.012)  # Kelly above the probe, r >= 0: d <= 0
    rep = _report(sizing, legs)
    r = rep["results"]["B"]
    assert r["verdict"] == rsr.VERDICT_KEEP and r["verdict_sub_reason"] == "kelly_better"
    assert r["lower_bound_kelly"] > 0 and rep["recommended_arm"] is None
    assert "[kelly_better]" in rpt.format_report(rep)


def test_keep_when_the_dollar_tail_is_worse():
    sizing, legs = _study(100)

    def lb(d, clusters, **kw):  # isolate the tail rule: the bound says adopt
        return {"n": len(d), "mean": 1.0, "lower_bound": 0.5, "clusters": 20, "reason": None, "p_value": 0.01}

    for i in range(0, 20, 2):  # divergent, B bigger: a big loss hurts B's dollars more
        legs.loc[legs["symbol"] == f"S{i}", "net_ret"] = -0.3
    rep = rsr.build_report(S6, legs, _real(legs), TODAY, sizing=sizing, leg_closes={}, lower_bound_fn=lb)
    r = rep["results"]["B"]
    assert r["p5_arm"] < r["p5_control"] and r["tail_no_worse"] is False
    assert r["verdict"] == rsr.VERDICT_KEEP and rep["recommended_arm"] is None


def test_keep_when_inference_is_unavailable():
    sizing, legs = _study(100, divergent=lambda i: i % 4 == 0, r=lambda i: 0.02)

    def lb(d, clusters, **kw):
        return {"n": len(d), "mean": 0.0, "lower_bound": None, "clusters": 1, "reason": "degenerate",
                "p_value": None}

    rep = rsr.build_report(S6, legs, _real(legs), TODAY, sizing=sizing, leg_closes={}, lower_bound_fn=lb)
    r = rep["results"]["B"]
    assert r["verdict"] == rsr.VERDICT_KEEP and "inference unavailable" in r["verdict_reason"]


def test_not_comparable_when_b_carries_more_than_125_percent_of_a():
    sizing, legs = _study(100, w_a=0.005)  # sum w_B 1.0 > 1.25 x sum w_A 0.75
    rep = _report(sizing, legs)
    r = rep["results"]["B"]
    assert r["verdict"] == rsr.VERDICT_NOT_COMPARABLE and rep["recommended_arm"] is None
    assert r["weights"]["ratio"] == pytest.approx(1.0 / 0.75)
    assert r["mean_d"] is None  # decided from the recorded weights, no return read
    assert rsr.read_pending_reason(rep) is None


def test_the_guard_runs_over_every_cohort_entrys_weights_not_only_usable_pairs():
    sizing, legs = _study(100, w_a=0.005)
    # Drop half the divergent pairs from the usable set (row_lost): the guard still trips.
    for i in range(0, 50, 2):
        legs.loc[(legs["symbol"] == f"S{i}") & (legs["arm"] == "B"), "status"] = "row_lost"
    assert _report(sizing, legs)["results"]["B"]["verdict"] == rsr.VERDICT_NOT_COMPARABLE


def test_early_underpowered_from_the_weights_alone_even_without_agreement_or_marks():
    sizing, legs = _study(100, divergent=lambda i: i % 5 == 0)  # 20 < 25 divergent
    legs["status"], legs["net_ret"], legs["exit_ts"] = "open", None, None  # nothing marked
    rep = _report(sizing, legs, real=None, closes=None)
    r = rep["results"]["B"]
    assert rep["read_point"] is True and "underpowered from the weights" in rep["read_point_reason"]
    assert r["verdict"] == rsr.VERDICT_UNDERPOWERED and r["divergent"] == 20
    assert "shadow agreement unavailable" in r["verdict_reason"]
    assert r["mean_d"] is None and r["pairs"] is None and "marks_pending" not in rep
    assert rsr.read_pending_reason(rep) is None  # operator answer 3: it freezes
    # Never from returns: changing every return changes nothing.
    legs2 = legs.copy()
    legs2["last_price"] = 1.0
    rep2 = _report(sizing, legs2, real=None, closes={f"S{i}": _series({"2027-04-30": 5.0}) for i in range(100)})
    assert rep2["results"] == rep["results"]


def test_underpowered_at_the_hard_stop_with_fewer_than_100_entries():
    sizing, legs = _study(60)
    rep = _report(sizing, legs, today=START + timedelta(weeks=26, days=1))
    assert rep["read_point"] is True and rep["read_point_reason"] == "hard stop reached"
    r = rep["results"]["B"]
    assert r["verdict"] == rsr.VERDICT_UNDERPOWERED and "at the hard stop" in r["verdict_reason"]


def test_post_stop_entries_never_complete_a_cohort_the_hard_stop_left_short():
    """Batch review 11: at the hard stop (START + 26 weeks = Mon 2027-05-31,
    00:00 ET) the cohort is the entries made by then ("UNDERPOWERED: the hard
    stop came short of n"). 60 entries before it and 45 after: a late read is
    still UNDERPOWERED at 60, never a complete 100 measured on returns."""
    stop_day = rs.hard_stop_date(S6)
    assert stop_day == START + timedelta(weeks=26) == date(2027, 5, 31)
    sizing, legs = _study(60)
    late_s, late_l = [], []
    for k in range(45):
        ts = _et(stop_day + timedelta(days=1 + k // 5), 10, k % 5)
        late_s.append(_sizing(200 + k, w_a=0.008, w_b=0.01, sym=f"L{k}", ts=ts))
        late_l += [_leg(200 + k, "A", sym=f"L{k}", ts=ts), _leg(200 + k, "B", sym=f"L{k}", ts=ts)]
    sizing = pd.DataFrame(sizing.to_dict("records") + late_s)
    legs = pd.DataFrame(legs.to_dict("records") + late_l)
    rep = _report(sizing, legs, today=stop_day + timedelta(days=14))
    assert rep["entries"] == 105 and rep["cohort_entries"] == 60
    assert rep["post_stop_entries_excluded"] == 45 and rep["hard_stop_at"] == _et(stop_day, 0, 0).isoformat()
    assert rep["read_point_reason"] == "hard stop reached"
    r = rep["results"]["B"]
    assert r["verdict"] == rsr.VERDICT_UNDERPOWERED and r["verdict_reason"].startswith("60 entries")
    assert r["exploratory"]["coverage"]["study_entries"] == 60
    assert "45 entries made after it excluded" in rpt.format_report(rep)


def test_a_post_stop_entry_never_holds_the_freeze_with_marks_pending():
    """99 entries by the stop, the 100th after it and still unmarked: the old
    read completed the cohort with it and pended on its marks."""
    sizing, legs = _study(99)
    stop_day = rs.hard_stop_date(S6)
    ts = _et(stop_day + timedelta(days=1), 15, 0)  # Tue 06-01, open; read Wed 06-02: no later close
    sizing = pd.DataFrame(sizing.to_dict("records") + [_sizing(300, w_a=0.008, w_b=0.01, sym="LATE", ts=ts)])
    legs = pd.DataFrame(legs.to_dict("records") + [_leg(300, "A", status="open", sym="LATE", ts=ts),
                                                   _leg(300, "B", status="open", sym="LATE", ts=ts)])
    rep = _report(sizing, legs, today=stop_day + timedelta(days=2), closes={"LATE": _series({"2027-05-28": 99.0})})
    assert rep["cohort_entries"] == 99 and rep["post_stop_entries_excluded"] == 1
    assert "marks_pending" not in rep and rsr.read_pending_reason(rep) is None
    assert rep["results"]["B"]["verdict"] == rsr.VERDICT_UNDERPOWERED


def test_shadow_invalid_comes_first():
    sizing, legs = _study(100, divergent=lambda i: i % 5 == 0)  # would be UNDERPOWERED
    rep = _report(sizing, legs, real=_real(legs, reason="stop_atr"))
    assert rep["shadow_agreement"]["rate"] == 0.0
    assert rep["results"]["B"]["verdict"] == rsr.VERDICT_SHADOW_INVALID and rep["recommended_arm"] is None


def test_agreement_unavailable_on_a_powered_cohort_pends_before_the_guard(tmp_path):
    sizing, legs = _study(100, w_a=0.005)  # would be NOT_COMPARABLE
    rep = _report(sizing, legs, real=None)
    assert rep["results"]["B"]["verdict"] is None
    path = tmp_path / "s6_read.json"
    out = rsr.freeze_or_load_read(S6, rep, path)
    assert out["read_pending"].startswith("arm B verdict unavailable") and not path.exists()
    assert out["results"] is None and out["recommended_arm"] is None


# -- marks ---------------------------------------------------------------------------

def test_marks_use_stored_closes_only_and_bars_after_the_mark_session_change_nothing():
    sizing, legs = _study(100)
    open_syms = [f"S{i}" for i in range(0, 100, 9)]
    sel = legs["symbol"].isin(open_syms)
    legs.loc[sel, ["status", "net_ret", "exit_ts"]] = ["open", None, None]
    legs.loc[sel, "last_price"] = 50.0

    def closes(after):
        out = {}
        for k, s in enumerate(open_syms):
            vals = {"2027-04-28": 100.0, "2027-04-29": 101.0, "2027-04-30": 100.0 + k}
            vals.update({d: after for d in ("2027-05-03", "2027-05-04", "2027-06-01")})
            out[s] = _series(vals)
        return out

    r1 = _report(sizing, legs, closes=closes(1.0))
    legs2 = legs.copy()
    legs2.loc[legs2["symbol"].isin(open_syms), "last_price"] = 999.0
    r2 = _report(sizing, legs2, closes=closes(5000.0))
    assert json.dumps(r1, default=str, sort_keys=True) == json.dumps(r2, default=str, sort_keys=True)
    assert r1["results"]["B"]["marked_to_market"] == len(open_syms)
    a = legs[(legs["symbol"] == open_syms[1]) & (legs["arm"] == "A")].iloc[0]
    _g, net = leg_returns(a["source_entry_price"], 101.0, qty=a["qty"], market_cap=a["market_cap"])
    assert net is not None


def test_a_missing_mark_pends_then_a_gap_drops_the_pair():
    sizing, legs = _study(100)
    legs.loc[legs["symbol"] == "S3", ["status", "net_ret", "exit_ts"]] = ["open", None, None]
    rep = _report(sizing, legs, closes={"S3": _series({"2027-04-29": 100.0})})
    assert "marks_pending" in rep and rep["results"] is None
    assert rsr.read_pending_reason(rep).startswith("marks pending")
    r = _report(sizing, legs, closes={})["results"]["B"]
    assert r["dropped"]["mark_gap"] == 1 and r["pairs"] == 99


def test_leg_closes_unavailable_makes_a_powered_read_pend():
    sizing, legs = _study(100)
    rep = rpt.build_report(S6, legs, _real(legs), TODAY, sizing=sizing, leg_closes=None)
    assert rep["results"] is None and "marks_unavailable" in rep
    assert rsr.read_pending_reason(rep).startswith("marks unavailable")


# -- exploratory ------------------------------------------------------------------------

def test_exploratory_appears_only_at_the_read():
    sizing, legs = _study(100)
    sizing.loc[sizing["symbol"] == "S0", "snapshot_weight"] = 0.5
    sizing.loc[sizing["symbol"] == "S1", "snapshot_weight"] = None
    sizing.loc[sizing["symbol"] == "S2", "sizing_path"] = "vol_target_postcut_ramp"
    legs.loc[(legs["symbol"] == "S4") & (legs["arm"] == "B"), "atr_multiple"] = 2.0
    x = _report(sizing, legs)["results"]["B"]["exploratory"]
    assert x["snapshot_weight_mismatches"] == 1 and x["snapshot_weight_unknown"] == 1
    assert x["sizing_source"] == {"kelly": 50, "probe": 50}
    assert x["sizing_path"]["vol_target_postcut_ramp"]["pairs"] == 1
    assert x["sizing_path"]["aggregate_kelly_5th_pct"]["divergent"] == 49
    assert x["pairs_opened_under_different_multiples"] == 1
    assert x["divergent_share"] == pytest.approx(0.5)
    assert x["entries_per_probe_setting"] == {"0.01": 100}
    assert x["coverage"]["taken_decisions"] is None and "unreadable" in x["coverage"]["reason"]
    dec = pd.DataFrame([{"strategy_id": "main_pipeline", "outcome": "taken", "session": "regular",
                         "trading_date": "2026-12-01"},
                        {"strategy_id": "main_pipeline", "outcome": "skipped", "session": "regular",
                         "trading_date": "2026-12-01"}])
    cov = _report(sizing, legs, decisions=dec)["results"]["B"]["exploratory"]["coverage"]
    assert cov == {"study_entries": 100, "taken_decisions": 1, "reason": None}


# -- freeze ---------------------------------------------------------------------------

def test_write_once_freeze_and_stale_on_a_sizing_identity_change(tmp_path):
    sizing, legs = _study(100)
    rep = _report(sizing, legs)
    path = tmp_path / "rule_studies" / "s6_sizing_read.json"
    path.parent.mkdir()
    out = rsr.freeze_or_load_read(S6, rep, path)
    assert out["frozen_read_path"] == str(path) and path.exists()
    frozen = json.loads(path.read_text())
    assert frozen["kind"] == "sizing" and frozen["reference_equity"] == EQ and frozen["max_weight_ratio"] == 1.25
    # Write-once: a later (different) report prints the frozen read.
    sizing2, legs2 = _study(100, w_a=0.012)
    again = rsr.freeze_or_load_read(S6, _report(sizing2, legs2), path)
    assert again["results"]["B"]["verdict"] == rsr.VERDICT_ADOPT and json.loads(path.read_text()) == frozen
    # A changed sizing identity key retires it and freezes anew.
    changed = dataclasses.replace(S6, max_weight_ratio=1.5)
    assert rsr._frozen_is_stale(changed, frozen) == "max_weight_ratio"
    new = rsr.freeze_or_load_read(changed, _report(sizing2, legs2, study=changed), path)
    assert new["frozen_read_path"] == str(path)
    assert len(list(path.parent.glob("*.stale-*"))) == 1
    assert json.loads(path.read_text())["max_weight_ratio"] == 1.5
    assert rsr._frozen_is_stale(S6, {k: v for k, v in frozen.items() if k != "reference_equity"}) == \
        "reference_equity"
    assert "reference_equity" not in rsr.freeze_identity(rs.get_study("s2_atr_stop"))


def test_an_underpowered_read_freezes_with_agreement_unavailable(tmp_path):
    sizing, legs = _study(100, divergent=lambda i: i % 5 == 0)
    path = tmp_path / "r.json"
    out = rsr.freeze_or_load_read(S6, _report(sizing, legs, real=None), path)
    assert path.exists() and out["results"]["B"]["verdict"] == rsr.VERDICT_UNDERPOWERED


def test_marks_pending_is_never_frozen(tmp_path):
    sizing, legs = _study(100)
    legs.loc[legs["symbol"] == "S3", ["status", "net_ret", "exit_ts"]] = ["open", None, None]
    rep = _report(sizing, legs, closes={"S3": _series({"2027-04-29": 100.0})})
    path = tmp_path / "r.json"
    out = rsr.freeze_or_load_read(S6, rep, path)
    assert not path.exists() and out["read_pending"].startswith("marks pending") and out["results"] is None


# -- the API path ----------------------------------------------------------------------

def test_the_api_path_computes_nothing():
    def never(*a, **k):
        raise AssertionError("compute_results=False must never run the bootstrap")

    sizing, legs = _study(100)
    rep = rsr.build_report(S6, legs, _real(legs), TODAY, sizing=sizing, compute_results=False,
                           lower_bound_fn=never)
    assert rep["read_point"] is True and rep["results_computed"] is False
    assert rep["results"] is None and rep["recommended_arm"] is None
    assert "marks_pending" not in rep and "mark_session" not in rep
    assert rsr.read_pending_reason(rep) is None
    rep = rsr.build_report(S6, legs, None, TODAY, sizing=sizing, compute_results=False, lower_bound_fn=never)
    assert rsr.read_pending_reason(rep).startswith("shadow agreement unavailable")
    # An underpowered cohort is final even then (operator answer 3).
    sizing_u, legs_u = _study(100, divergent=lambda i: i % 5 == 0)
    rep = rsr.build_report(S6, legs_u, None, TODAY, sizing=sizing_u, compute_results=False, lower_bound_fn=never)
    assert rsr.read_pending_reason(rep) is None
