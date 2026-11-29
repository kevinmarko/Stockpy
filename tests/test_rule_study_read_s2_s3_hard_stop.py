"""S2 (exit kind) and S3 (entry kind) cut their read at the hard stop.

Operator decision 2026-11-29, as S4/S6 in kevinmarko/Stockpy#1552: at the hard
stop the S2 cohort is the entries made at or before the hard-stop instant
(00:00 ET on the hard-stop date) and the S3 read covers only the observed
sessions dated before the hard-stop date. Later ones are excluded and disclosed
(``hard_stop_at``, ``post_stop_entries_excluded``, ``post_stop_note``), so a
read still pending past the hard stop can never fill a cohort the stop left
short and turn UNDERPOWERED / NOT_MEASURED into a measured verdict.

Before the hard stop nothing changes: the report is the one the uncut code
gives (pinned here against the cut switched off, and by the exact key sets).
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta

import pandas as pd
import pytest

from execution import rule_study_read as rsr
from execution import rule_studies as rs
from tests.test_rule_study_report import (
    CASH, DAYS, ENT, ENT_TODAY, SMALL, TODAY, _a_net, _coverage, _decisions, _e_report, _entry_legs,
    _flat_spy, _frozen_shadow, _leg, _obs, _real, _sleeve_legs, _winning_b, rpt,
)

DISCLOSURE_KEYS = {"hard_stop_at", "post_stop_entries_excluded", "post_stop_note"}

# The S2 report's keys before this change (7a02915d), progress and read point alike.
S2_KEYS = {
    "study_id", "title", "doc_path", "start_date", "rebased_at", "entry_profiles", "today_et", "arms",
    "control_arm", "entries", "planned_entries", "min_divergent", "legs_per_arm",
    "divergent_pairs_in_cohort", "guard_blocked_per_arm", "weeks_elapsed", "hard_stop_weeks",
    "row_lost_share", "shadow_agreement", "read_point", "read_point_reason", "results", "recommended_arm",
}
# The S3 shadow report's keys at a computed read point before this change.
S3_KEYS = {
    "kind", "study_id", "title", "doc_path", "start_date", "rebased_at", "entry_profiles", "today_et",
    "arms", "control_arm", "differences", "entries", "sessions", "read_sessions", "read_window",
    "sessions_unavailable", "unobserved_sessions", "legs_outside_observed_sessions", "planned_days",
    "min_divergent_weeks", "legs_per_arm", "divergent_days_per_arm", "divergent_weeks_per_arm",
    "legs_entered_today_excluded", "weeks_elapsed", "hard_stop_weeks", "hard_stop", "row_lost_share",
    "max_row_lost_share", "benchmark_symbol", "shadow_agreement", "read_point", "read_point_reason",
    "results", "recommended_arm", "book", "recommendation_note",
}


def _blob(obj) -> str:
    return json.dumps(obj, default=str, sort_keys=True)


def _uncut(monkeypatch, fn, *args, **kwargs):
    """``fn(*args, **kwargs)`` with the hard-stop instant unknown: the cut is
    then a no-op and no disclosure is written, i.e. the code before the cut."""
    with monkeypatch.context() as m:
        m.setattr(rsr, "hard_stop_instant", lambda study: None)
        return fn(*args, **kwargs)


# ---------------------------------------------------------------------------
# S2 (exit kind). SMALL = S2's rules with planned 24, min divergent 6.
# Start Tue 2026-11-24, hard stop 26 weeks later: Tue 2027-05-25, instant
# 00:00 ET = 04:00 UTC. ``_entry_ts(i)`` puts entry i at 2026-11-24 15:00 UTC
# + 7 x (i // 2) + (i % 2) days: i <= 51 is before the stop, i >= 52 after it.
# ---------------------------------------------------------------------------
S2_STOP_DAY = date(2027, 5, 25)
S2_STOP_AT = "2027-05-25T04:00:00+00:00"
S2_LATE = date(2027, 6, 30)


def _s2_legs(idxs, *, study=SMALL, b_shift=0.01, c_shift=-0.01, b_noise=0.004):
    """``_cohort`` over the given entry indices: A signal-closes; B and C stop
    out in other cycles (every pair divergent)."""
    rows = []
    for i in idxs:
        a = _a_net(i)
        rows.append(_leg(study, "A", i, net=a))
        rows.append(_leg(study, "B", i, net=a + b_shift + b_noise * ((i % 3) - 1), reason="stop_atr",
                         cycle=f"b{i}"))
        rows.append(_leg(study, "C", i, net=a + c_shift, reason="stop_atr", cycle=f"x{i}"))
    return pd.DataFrame(rows)


def test_s2_hard_stop_instant_is_the_reads_hard_stop():
    assert rs.hard_stop_date(SMALL) == S2_STOP_DAY
    assert rs.hard_stop_instant(SMALL).isoformat() == S2_STOP_AT
    legs = _s2_legs(range(12))
    assert rpt.build_report(SMALL, legs, _real(legs), S2_STOP_DAY - timedelta(days=1))["read_point"] is False
    assert rpt.build_report(SMALL, legs, _real(legs), S2_STOP_DAY)["read_point"] is True


@pytest.mark.parametrize("today", [TODAY, S2_STOP_DAY - timedelta(days=1)])
@pytest.mark.parametrize("n", [10, 30])  # progress only; read point with more entries than planned
def test_s2_report_before_the_hard_stop_is_unchanged(monkeypatch, today, n):
    legs = _s2_legs(range(n))
    rep = rpt.build_report(SMALL, legs, _real(legs), today)
    assert rep["read_point"] is (n >= SMALL.planned_entries)
    assert set(rep) == S2_KEYS and not (DISCLOSURE_KEYS | {"cohort_entries"}) & set(rep)
    assert _blob(rep) == _blob(_uncut(monkeypatch, rpt.build_report, SMALL, legs, _real(legs), today))
    # The cohort is still the first planned entries (every one divergent here).
    k = min(n, SMALL.planned_entries)
    assert rep["divergent_pairs_in_cohort"] == {"B": k, "C": k}
    text = rpt.format_report(rep)
    assert "Hard stop at" not in text and "Cohort " not in text
    if rep["read_point"]:
        assert rep["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT and rep["results"]["B"]["pairs"] == 24


def test_s2_post_stop_entries_never_fill_a_cohort_the_hard_stop_left_short(monkeypatch):
    """12 entries by the hard stop, then 14 after it. The uncut read took 24
    of the 26 and measured them (ADOPT for B); cut, the cohort is the 12 made
    by the stop and every arm is UNDERPOWERED."""
    legs = _s2_legs(list(range(12)) + list(range(52, 66)))
    uncut = _uncut(monkeypatch, rpt.build_report, SMALL, legs, _real(legs), S2_LATE)
    assert uncut["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT  # what the post-stop entries did
    rep = rpt.build_report(SMALL, legs, _real(legs), S2_LATE)
    assert rep["read_point"] and rep["read_point_reason"] == "hard stop reached"
    assert rep["entries"] == 26 and rep["cohort_entries"] == 12
    assert rep["hard_stop_at"] == S2_STOP_AT and rep["post_stop_entries_excluded"] == 14
    assert "never measured" in rep["post_stop_note"]
    assert rep["divergent_pairs_in_cohort"] == {"B": 12, "C": 12}
    assert {r["verdict"] for r in rep["results"].values()} == {rpt.VERDICT_UNDERPOWERED}
    assert all(r["pairs"] == 12 for r in rep["results"].values())
    assert "hard stop with 12 entries" in rep["results"]["B"]["verdict_reason"]
    text = rpt.format_report(rep)
    assert "Cohort 12 entries." in text
    assert f"Hard stop at {S2_STOP_AT}: 14 entries made after it excluded" in text


def test_s2_a_read_pending_past_the_hard_stop_stays_underpowered(tmp_path):
    """The read is pending at the hard stop (real closes unreadable, so no
    agreement and no verdict). Entries keep arriving after the stop; when the
    closes are readable again the read freezes UNDERPOWERED on the 12."""
    path = tmp_path / "s2_read.json"
    pre = _s2_legs(range(12))
    rep = rpt.build_report(SMALL, pre, None, S2_STOP_DAY + timedelta(days=1))
    assert rep["read_point"] and rep["shadow_agreement"]["rate"] is None
    out = rpt.freeze_or_load_read(SMALL, rep, path)
    assert not path.exists() and "shadow agreement unavailable" in out["read_pending"]
    legs = _s2_legs(list(range(12)) + list(range(52, 66)))
    later = rpt.freeze_or_load_read(SMALL, rpt.build_report(SMALL, legs, _real(legs), S2_LATE), path)
    assert path.exists() and "read_pending" not in later
    frozen = json.loads(path.read_text())
    assert {r["verdict"] for r in frozen["results"].values()} == {rpt.VERDICT_UNDERPOWERED}
    assert frozen["cohort_entries"] == 12 and frozen["post_stop_entries_excluded"] == 14


def test_s2_the_planned_read_point_still_wins_and_matches_the_pre_stop_read():
    pre = _s2_legs(range(24))
    before = rpt.build_report(SMALL, pre, _real(pre), TODAY)
    legs = _s2_legs(list(range(24)) + list(range(52, 58)))
    rep = rpt.build_report(SMALL, legs, _real(legs), S2_LATE)
    assert rep["read_point_reason"] == "planned entries and divergent pairs reached"
    assert rep["cohort_entries"] == 24 and rep["post_stop_entries_excluded"] == 6
    assert rep["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT and rep["recommended_arm"] == "B"
    assert _blob(rep["results"]) == _blob(before["results"])


def test_s2_an_entry_at_the_instant_is_in_one_a_second_later_is_not():
    legs = _s2_legs(range(13))
    edge = pd.Timestamp(S2_STOP_AT)
    legs.loc[legs["symbol"] == "S12", "source_entry_ts"] = edge
    late = _s2_legs([12]).assign(symbol="LATE", source_entry_ts=edge + pd.Timedelta(seconds=1))
    legs = pd.concat([legs, late], ignore_index=True)
    rep = rpt.build_report(SMALL, legs, _real(legs), S2_LATE)
    assert rep["cohort_entries"] == 13 and rep["post_stop_entries_excluded"] == 1


# ---------------------------------------------------------------------------
# S3 (entry kind). ENT = S3 (start Wed 2026-11-25) with planned_days = the 43
# sessions of DAYS (2026-11-25 .. 2027-01-28) and min 2 divergent weeks.
# ---------------------------------------------------------------------------

def _s3_cut(study):
    stop = rs.hard_stop_date(study)
    return [d for d in DAYS if d < stop], [d for d in DAYS if d >= stop]


def test_s3_hard_stop_instant_is_the_reads_hard_stop():
    assert rs.hard_stop_date(ENT) == date(2027, 5, 26)
    two = replace(ENT, hard_stop_weeks=2)
    assert rs.hard_stop_date(two) == date(2026, 12, 9)
    assert rs.hard_stop_instant(two).isoformat() == "2026-12-09T05:00:00+00:00"
    legs = _entry_legs(two)
    assert _e_report(legs, study=two, today=date(2026, 12, 8))["hard_stop"] is False
    assert _e_report(legs, study=two, today=date(2026, 12, 9))["hard_stop"] is True


def test_s3_report_before_the_hard_stop_is_unchanged(monkeypatch):
    legs = _entry_legs()
    rep = _e_report(legs)
    assert rep["hard_stop"] is False and rep["read_point_reason"] == "planned observed sessions reached"
    assert set(rep) == S3_KEYS and not DISCLOSURE_KEYS & set(rep)
    assert _blob(rep) == _blob(_uncut(monkeypatch, _e_report, legs))
    assert rep["read_sessions"] == len(DAYS) and rep["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT
    # Progress (before the read point) carries no disclosure either.
    early = _e_report(legs, study=replace(ENT, planned_days=len(DAYS) + 5))
    assert early["read_point"] is False and not DISCLOSURE_KEYS & set(early)
    assert _blob(early) == _blob(_uncut(monkeypatch, _e_report, legs, study=replace(ENT, planned_days=len(DAYS) + 5)))
    assert "Hard stop at" not in rpt.format_report(rep)


def test_s3_post_stop_sessions_never_fill_a_window_the_hard_stop_left_short(monkeypatch):
    """Hard stop after 2 weeks (Wed 2026-12-09): 3 ISO weeks of sessions by
    then, so B's smallest attainable p cannot reach its Holm threshold
    (NOT_MEASURED). The uncut read took all 43 sessions and adopted B."""
    study = replace(ENT, hard_stop_weeks=2)
    pre, post = _s3_cut(study)
    legs = _entry_legs(study)
    dec = _decisions(legs, study)
    uncut = _uncut(monkeypatch, _e_report, legs, study=study, decisions=dec)
    assert uncut["read_sessions"] == len(DAYS) and uncut["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT
    rep = _e_report(legs, study=study, decisions=dec)
    assert rep["read_point_reason"] == "hard stop reached"
    assert rep["read_sessions"] == len(pre) and rep["read_window"] == [pre[0].isoformat(), "2026-12-08"]
    assert rep["sessions"] == len(DAYS)  # a collection count: every observed session so far
    assert rep["hard_stop_at"] == "2026-12-09T05:00:00+00:00"
    assert rep["post_stop_entries_excluded"] == len(post) and "observed sessions" in rep["post_stop_note"]
    assert rep["entries"] == len(pre)  # arm A's entries, one a day, read sessions only
    assert rep["shadow_agreement"]["live_taken"] == len(pre)
    assert max(rep["divergent_weeks_per_arm"].values()) == 3
    assert {r["verdict"] for r in rep["results"].values()} == {rpt.VERDICT_NOT_MEASURED}
    assert rep["recommended_arm"] is None
    text = rpt.format_report(rep)
    assert f"Hard stop at 2026-12-09T05:00:00+00:00: {len(post)} observed sessions after it excluded" in text


def test_s3_a_read_pending_past_the_hard_stop_stays_not_measured(tmp_path):
    """Pending at the hard stop (the live decisions unreadable); when they are
    readable again later sessions still do not enter, and the read freezes
    NOT_MEASURED on the sessions before the stop."""
    study = replace(ENT, hard_stop_weeks=2)
    pre, post = _s3_cut(study)
    legs = _entry_legs(study)
    path = tmp_path / "s3_read.json"
    rep = _e_report(legs, study=study, decisions=None)
    out = rpt.freeze_or_load_read(study, rep, path)
    assert not path.exists() and out["read_pending"]
    ok = rpt.freeze_or_load_read(study, _e_report(legs, study=study, decisions=_decisions(legs, study)), path)
    assert path.exists() and ok.get("read_pending") is None
    frozen = json.loads(path.read_text())
    assert {r["verdict"] for r in frozen["results"].values()} == {rpt.VERDICT_NOT_MEASURED}
    assert frozen["read_sessions"] == len(pre) and frozen["post_stop_entries_excluded"] == len(post)


def test_s3_the_planned_read_point_still_wins_and_matches_the_pre_stop_read():
    planned = replace(ENT, planned_days=10)
    legs = _entry_legs(planned)
    before = _e_report(legs, study=planned)
    study = replace(planned, hard_stop_weeks=4)  # stop Wed 2026-12-23: after the 10th session
    pre, post = _s3_cut(study)
    assert len(pre) > 10
    rep = _e_report(legs, study=study)
    assert rep["read_point_reason"] == "planned observed sessions reached"
    assert rep["read_window"] == before["read_window"] and rep["read_sessions"] == 10
    assert rep["post_stop_entries_excluded"] == len(post)
    assert _blob(rep["results"]) == _blob(before["results"])


def test_s3_sleeve_read_uses_the_same_cut_window():
    """The sleeve read checks its window against the frozen shadow's: cut on
    one side only it would pend forever ("read window ... differs")."""
    study = replace(ENT, hard_stop_weeks=2)
    pre, post = _s3_cut(study)
    window = [pre[0].isoformat(), pre[-1].isoformat()]
    shadow = _frozen_shadow({"B": 0.001}, window=window)
    blk = rpt.build_sleeve_read(study, shadow, ENT_TODAY, sleeve_legs=_sleeve_legs(_winning_b()),
                                observed_sessions=_obs(), benchmark=_flat_spy(), leg_closes={},
                                capacity=_coverage(), sleeve_cash=CASH)
    assert blk["read_window"] == window and blk["read_sessions"] == len(pre)
    assert "differs" not in (blk["pending"] or "")
    assert blk["hard_stop_at"] == "2026-12-09T05:00:00+00:00"
    assert blk["post_stop_entries_excluded"] == len(post)
    text = "\n".join(rpt._format_sleeves({"sleeves": blk, "control_arm": "A"}))
    assert f"Hard stop at 2026-12-09T05:00:00+00:00: {len(post)} observed sessions after it excluded" in text


def test_s3_sleeve_read_before_the_hard_stop_is_unchanged(monkeypatch):
    shadow = _frozen_shadow({"B": 0.001})

    def _blk():
        return rpt.build_sleeve_read(ENT, shadow, ENT_TODAY, sleeve_legs=_sleeve_legs(_winning_b()),
                                     observed_sessions=_obs(), benchmark=_flat_spy(), leg_closes={},
                                     capacity=_coverage(), sleeve_cash=CASH)

    blk = _blk()
    assert not DISCLOSURE_KEYS & set(blk) and blk["read_sessions"] == len(DAYS)
    assert _blob(blk) == _blob(_uncut(monkeypatch, _blk))
