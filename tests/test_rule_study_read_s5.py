"""The S5 (trailing stop and time stop, ``kind="exit_rules"``) read: study
automation D2 S5 PR 2 (``.claude/study_automation_d2_s5_implementation_plan.md``
sections 4 and 8 "PR 2", ``docs/experiments/s5_exit_rules.md``).

Synthetic legs in the shape ``RuleShadowStore.read_frame`` returns; the
registered S5 definition resolved as ``resolve_queued`` does at activation
(every arm at k_act, ``activation_controls`` from the record). Covers: the
progress allowlist before the read point; the read point (120 entries AND 25
divergent pairs per arm, or the hard stop; no early read with a complete
cohort short of 25 for an arm, operator answer 5); the hard-stop cut and its
disclosure (#1553's helpers); every verdict and their order (SHADOW_INVALID ->
UNDERPOWERED, which freezes even with the agreement unavailable -> pending ->
ADOPT -> KEEP), two ADOPT arms; the tail rule; the row_lost warning; open legs
marked at ``last_price``; the registered alpha and seed; the exploratory block
at the read only; the frozen read's identity (a changed profile, k_act or the
activation decision is stale); a pending read hides its results; legs added
after the freeze change nothing; the API path computes nothing; the CLI text.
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
from scripts import rule_study_report as rpt

ET = ZoneInfo("America/New_York")
ATR_KEY = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
START = date(2027, 8, 2)  # Monday: the test activation start date
TODAY = START + timedelta(weeks=14)  # 14 of 30 weeks: before the hard stop
HARD_STOP_DAY = START + timedelta(days=210)  # 30 weeks
LATE = HARD_STOP_DAY + timedelta(days=10)
K_ACT = 2.0  # the live multiple at activation (not the registration's 2.5)
DEFN = rs.get_queued("s5_exit_rules").definition


def resolved(k_act=K_ACT, **kw):
    """The definition as ``resolve_queued`` returns it at activation with k_act."""
    return dataclasses.replace(DEFN, status=rs.STATUS_ACTIVE, start_date=START,
                               arms={a: k_act for a in DEFN.arms}, activation_controls={ATR_KEY: k_act}, **kw)


S5 = resolved()


def _et(d: date, h: int, mi: int = 0) -> pd.Timestamp:
    return pd.Timestamp(datetime(d.year, d.month, d.day, h, mi, tzinfo=ET)).tz_convert("UTC")


def _entry_day(i: int) -> date:
    # Ten entries a week, two each weekday, from Mon 2027-08-02: 120 entries span 12 ISO weeks.
    return START + timedelta(days=7 * (i // 10) + (i % 10) // 2)


def _entry_ts(i: int) -> pd.Timestamp:
    return _et(_entry_day(i), 10 + (i % 2), 0)


def _a_net(i: int) -> float:
    return 0.01 * ((i * 7) % 5 - 2)  # -0.02 .. +0.02, varied


def _leg(arm, i, *, status="closed", net=0.0, reason="signal_sell", cycle=None, ts=None, session="regular",
         hw=103.0, waits=0, skips=0, last_price=None, hold=5.0, study=S5, sym=None):
    ts = ts if ts is not None else _entry_ts(i)
    closed = status == "closed"
    return {
        "study_id": study.study_id, "arm": arm, "symbol": sym or f"S{i}", "source_entry_ts": ts,
        "source_entry_price": 100.0, "qty": 2.0, "market_cap": 3e12, "atr_multiple": study.arms[arm],
        "entry_atr": 2.0, "atr_source": "entry_snapshot", "opened_at": ts + pd.Timedelta(minutes=1),
        "status": status, "net_ret": net if closed else None, "close_reason": reason if closed else None,
        "exit_cycle_id": (cycle or f"a{i}") if closed else None,
        "exit_ts": ts + pd.Timedelta(days=5) if closed else None,
        "exit_price": 100.0 * (1 + net) if closed else None, "last_price": last_price,
        "holding_days": hold if closed else None, "guard_blocked_cycles": None,
        "high_water_price": hw, "high_water_at": ts + pd.Timedelta(days=1), "high_water_guard_skips": skips,
        "time_stop_due_date": None, "time_stop_wait_cycles": waits, "exit_session": session if closed else None,
    }


def _legs(idxs, *, b_div=lambda i: True, c_div=lambda i: True, b_shift=0.01, c_shift=-0.01, noise=0.004,
          study=S5, b_net=None, c_net=None):
    """A signal-closes; a divergent B leg trails out (``stop_trailing``) and a
    divergent C leg time-stops, each in another cycle; a non-divergent leg
    exits exactly as A does (same reason, cycle and mark)."""
    rows = []
    for i in idxs:
        a = _a_net(i)
        rows.append(_leg("A", i, net=a, study=study))
        if b_div(i):
            net = b_net(i) if b_net else a + b_shift + noise * ((i % 3) - 1)
            rows.append(_leg("B", i, net=net, reason="stop_trailing", cycle=f"b{i}", hw=101.0, study=study,
                             session="post" if i % 4 == 0 else "regular", skips=1 if i % 5 == 0 else 0))
        else:
            rows.append(_leg("B", i, net=a, study=study))
        if c_div(i):
            net = c_net(i) if c_net else a + c_shift + noise * ((i % 3) - 1)
            rows.append(_leg("C", i, net=net, reason="time_stop", cycle=f"c{i}", hw=102.0, study=study,
                             waits=2 if i % 3 == 0 else 0))
        else:
            rows.append(_leg("C", i, net=a, study=study))
    return pd.DataFrame(rows)


def _real(legs, *, reason=None):
    out = []
    for leg in legs[legs["arm"] == "A"].to_dict("records"):
        if leg["exit_ts"] is None or pd.isna(leg["exit_ts"]):
            continue
        out.append({"strategy_id": "main_pipeline", "symbol": leg["symbol"],
                    "entry_ts": leg["source_entry_ts"].isoformat(), "exit_ts": leg["exit_ts"].isoformat(),
                    "close_reason": reason or leg["close_reason"]})
    return out


def _report(legs, *, real="mirror", today=TODAY, study=S5, compute=True):
    real = _real(legs) if real == "mirror" else real
    return rpt.build_report(study, legs, real, today, compute_results=compute)


#: The registry facts every S5 report carries, besides its progress keys.
REGISTRY_FACTS = {
    "kind", "study_id", "title", "doc_path", "start_date", "rebased_at", "entry_profiles", "exit_profiles",
    "multiple_at_activation", "today_et", "arms", "control_arm", "planned_entries",
    "min_divergent", "hard_stop_weeks", "report_only",
}


# -- the registered definition -------------------------------------------------------

def test_the_registered_definition_is_pr1s_plan_table_and_is_switched_on():
    from tests.test_rule_shadow_s5_exit_rules import s5_definition

    assert DEFN == s5_definition()  # PR 1's test definition, moved into the registry unchanged
    assert DEFN.kind == rs.KIND_EXIT_RULES in rs.SUPPORTED_KINDS
    assert rs.collection_ready(rs.get_queued("s5_exit_rules"))
    assert DEFN.exit_profiles["C"].time_stop_sessions == rs.S5_TIME_STOP_SESSIONS == 20
    assert (DEFN.one_sided_alpha, DEFN.bootstrap_draws, DEFN.bootstrap_seed) == (0.025, 10_000, 20261127)
    # The labels name the rule, never a multiple: k_act comes from the payload.
    assert dict(DEFN.arm_labels) == {"A": "fixed ATR stop", "B": "fixed ATR stop + trailing stop",
                                     "C": f"fixed ATR stop + {rs.S5_TIME_STOP_SESSIONS}-session time stop"}
    assert not any("2.5" in v or "×" in v for v in DEFN.arm_labels.values())


# -- before the read point: the progress allowlist -------------------------------------

def test_progress_only_before_the_read_point_holds_exactly_the_registered_fields():
    legs = _legs(range(40))
    rep = _report(legs)
    assert rep["read_point"] is False and rep["results"] is None and rep["recommended_arm"] is None
    assert set(rep) == REGISTRY_FACTS | set(rsr.EXIT_RULES_PROGRESS_KEYS) | {"results", "recommended_arm"}
    assert rep["entries"] == 40 and rep["divergent_pairs_in_cohort"] == {"B": 40, "C": 40}
    assert rep["legs_per_arm"]["B"] == {"total": 40, "open": 0, "closed": 40, "row_lost": 0}
    assert rep["activation_multiple"] == K_ACT and rep["arms"] == {"A": K_ACT, "B": K_ACT, "C": K_ACT}
    assert rep["hard_stop"] is False
    blob = json.dumps(rep, default=str)
    for forbidden in ("stop_trailing", '"time_stop"', "high_water", "net_ret", "mean_d", "lower_bound",
                      "verdict", "close_reasons", "time_stop_wait", "exit_price", "exploratory"):
        assert forbidden not in blob, forbidden
    text = rpt.format_report(rep)
    assert "progress only" in text and "verdict:" not in text and "mean d" not in text
    assert f"k_act {K_ACT:g}" in text


def test_the_read_point_needs_120_entries_and_25_divergent_pairs_per_arm():
    full = _legs(range(120))
    rep = _report(full)
    assert rep["read_point"] is True and rep["read_point_reason"] == "planned entries and divergent pairs reached"
    assert rep["cohort_entries"] == 120 and "hard_stop_at" not in rep
    assert _report(_legs(range(119)))["read_point"] is False


def test_no_early_read_with_a_complete_cohort_short_of_25_divergent_for_one_arm():
    """Operator answer 5: 120 entries, every leg closed, B divergent 60 times
    but C only 24: no read (and no verdict for B either) until the hard stop."""
    legs = _legs(range(120), c_div=lambda i: i < 24)
    rep = _report(legs)
    assert rep["divergent_pairs_in_cohort"] == {"B": 120, "C": 24}
    assert rep["read_point"] is False and rep["results"] is None
    assert (rep["legs_per_arm"]["C"]["open"], rep["legs_per_arm"]["C"]["closed"]) == (0, 120)
    # At the hard stop it reads: B is measured, C UNDERPOWERED.
    late = _report(legs, today=LATE)
    assert late["read_point"] is True and late["read_point_reason"] == "hard stop reached"
    assert late["results"]["B"]["verdict"] == rsr.VERDICT_ADOPT
    assert late["results"]["C"]["verdict"] == rsr.VERDICT_UNDERPOWERED
    assert "24 divergent" in late["results"]["C"]["verdict_reason"]


# -- the hard stop ---------------------------------------------------------------------

def test_the_hard_stop_cuts_the_cohort_at_its_instant_with_the_shared_helpers():
    stop_at = rs.hard_stop_instant(S5)
    assert rs.hard_stop_date(S5) == HARD_STOP_DAY
    assert stop_at.isoformat() == "2028-02-28T05:00:00+00:00"
    pre = list(range(60))
    legs = _legs(pre)
    # 70 more entries after the instant (their own symbols): they would fill the cohort.
    post = []
    for j in range(70):
        ts = pd.Timestamp(stop_at) + pd.Timedelta(seconds=1 + 3600 * j)
        for arm, reason, cyc in (("A", "signal_sell", f"pa{j}"), ("B", "stop_trailing", f"pb{j}"),
                                 ("C", "time_stop", f"pc{j}")):
            post.append(_leg(arm, 1000 + j, ts=ts, net=0.05 if arm != "A" else 0.0, reason=reason, cycle=cyc,
                             sym=f"P{j}"))
    legs = pd.concat([legs, pd.DataFrame(post)], ignore_index=True)
    rep = _report(legs, today=LATE)
    assert rep["entries"] == 130 and rep["cohort_entries"] == 60
    assert rep["hard_stop_at"] == stop_at.isoformat() and rep["post_stop_entries_excluded"] == 70
    assert "never measured" in rep["post_stop_note"]
    assert {r["verdict"] for r in rep["results"].values()} == {rsr.VERDICT_UNDERPOWERED}
    assert all(r["pairs"] == 60 for r in rep["results"].values())
    # Exactly the shared helpers' output.
    entries = rsr.entry_table(legs, S5)
    kept, n_post = rsr._cut_at_hard_stop(entries, pd.Timestamp(stop_at))
    assert (len(kept), n_post) == (60, 70)
    assert {k: rep[k] for k in ("hard_stop_at", "post_stop_entries_excluded", "post_stop_note")} == \
        rsr._hard_stop_disclosure(pd.Timestamp(stop_at), 70)
    text = rpt.format_report(rep)
    assert f"Hard stop at {stop_at.isoformat()}: 70 entries made after it excluded" in text


def test_an_entry_at_the_hard_stop_instant_is_in_and_one_second_later_is_out():
    stop_at = pd.Timestamp(rs.hard_stop_instant(S5))
    legs = pd.DataFrame([_leg(a, 0, ts=stop_at, sym="IN") for a in "ABC"]
                        + [_leg(a, 1, ts=stop_at + pd.Timedelta(seconds=1), sym="OUT") for a in "ABC"])
    rep = _report(legs, today=LATE)
    assert rep["cohort_entries"] == 1 and rep["post_stop_entries_excluded"] == 1


# -- verdicts ----------------------------------------------------------------------------

def test_adopt_and_keep_with_the_recommended_arm():
    legs = _legs(range(120), c_shift=-0.01)
    rep = _report(legs)
    b, c = rep["results"]["B"], rep["results"]["C"]
    assert b["verdict"] == rsr.VERDICT_ADOPT and b["lower_bound"] > 0 and b["tail_no_worse"] is True
    assert c["verdict"] == rsr.VERDICT_KEEP and c["mean_d"] < 0
    assert rep["recommended_arm"] == "B"
    assert b["multiple"] == K_ACT and b["exit_profile"] == {"trailing": True, "time_stop_sessions": None}
    assert b["lower_bound_level"] == pytest.approx(0.975) and b["pairs"] == 120
    # S5's ADOPT writes one paper-only key since D2 S5 PR 3 (#1559): the note names them (batch review #12, F5).
    note = rep["adoption_note"]
    assert "report-only" not in note
    assert "PAPER_PIPELINE_TRAILING_STOP_ENABLED=True" in note and "PAPER_PIPELINE_TIME_STOP_SESSIONS=20" in note
    assert "paper only" in note and "--rollback" in note
    text = rpt.format_report(rep)
    assert "verdict: ADOPT" in text and "Recommended arm: B" in text and "report-only" not in text
    assert "PAPER_PIPELINE_TRAILING_STOP_ENABLED=True" in text


def test_two_adopt_arms_recommend_the_higher_lower_bound():
    legs = _legs(range(120), b_shift=0.01, c_shift=0.03)
    rep = _report(legs)
    assert {r["verdict"] for r in rep["results"].values()} == {rsr.VERDICT_ADOPT}
    assert rep["results"]["C"]["lower_bound"] > rep["results"]["B"]["lower_bound"]
    assert rep["recommended_arm"] == "C"


def test_a_worse_5th_percentile_trade_keeps_the_live_exits():
    # B: higher mean, but its worst trades are far worse than A's.
    legs = _legs(range(120), b_net=lambda i: _a_net(i) + (-0.2 if i % 10 == 0 else 0.03))
    rep = _report(legs)
    b = rep["results"]["B"]
    assert b["mean_d"] > 0 and b["tail_no_worse"] is False and b["verdict"] == rsr.VERDICT_KEEP


def test_shadow_invalid_on_low_agreement_for_every_arm():
    legs = _legs(range(120))
    real = _real(legs, reason="stop_atr")  # every real close a stop, every shadow A close a signal
    rep = _report(legs, real=real)
    assert rep["shadow_agreement"]["rate"] == 0.0
    assert {r["verdict"] for r in rep["results"].values()} == {rsr.VERDICT_SHADOW_INVALID}
    assert rep["recommended_arm"] is None


def test_underpowered_freezes_even_with_the_agreement_unavailable(tmp_path):
    legs = _legs(range(60))
    rep = _report(legs, real=None, today=LATE)
    assert rep["shadow_agreement"]["rate"] is None
    assert {r["verdict"] for r in rep["results"].values()} == {rsr.VERDICT_UNDERPOWERED}
    assert "shadow agreement unavailable" in rep["results"]["B"]["verdict_reason"]
    assert rsr.read_pending_reason(rep) is None
    path = tmp_path / "s5_read.json"
    out = rsr.freeze_or_load_read(S5, rep, path)
    assert path.exists() and out["frozen_read_path"] == str(path)
    # The API path agrees: the counts alone make every arm UNDERPOWERED, so it is not pending.
    api = _report(legs, real=None, today=LATE, compute=False)
    assert api["results"] is None and api["results_computed"] is False and rsr.read_pending_reason(api) is None


def test_a_powered_arm_with_the_agreement_unavailable_pends_and_hides_every_result(tmp_path):
    legs = _legs(range(120), c_div=lambda i: i < 24)
    rep = _report(legs, real=None, today=LATE)
    assert rep["results"]["B"]["verdict"] is None and rep["results"]["C"]["verdict"] == rsr.VERDICT_UNDERPOWERED
    assert rsr.read_pending_reason(rep).startswith("arm B verdict unavailable: shadow agreement unavailable")
    path = tmp_path / "s5_read.json"
    out = rsr.freeze_or_load_read(S5, rep, path)
    assert not path.exists()
    assert out["read_pending"] and out["results"] is None and out["recommended_arm"] is None
    assert out["exploratory"] is None
    api = _report(legs, real=None, today=LATE, compute=False)
    assert rsr.read_pending_reason(api).startswith("shadow agreement unavailable")


def test_the_row_lost_warning_above_10_percent():
    legs = _legs(range(120))
    lost = (legs["arm"] == "C") & legs["symbol"].isin([f"S{i}" for i in range(13)])
    legs.loc[lost, "status"] = "row_lost"
    rep = _report(legs)
    assert rep["row_lost_share"]["C"] == pytest.approx(13 / 120)
    assert rep["results"]["C"]["row_lost_warning"] is True and rep["results"]["B"]["row_lost_warning"] is False
    assert rep["results"]["C"]["dropped"]["row_lost"] == 13


def test_open_legs_are_marked_at_their_last_price_and_never_wait_on_bars():
    legs = _legs(range(120))
    # Ten entries still open in every arm (no divergence change: all three open).
    for i in range(110, 120):
        m = legs["symbol"] == f"S{i}"
        legs.loc[m, ["status", "net_ret", "close_reason", "exit_cycle_id", "exit_ts"]] = ["open", None, None,
                                                                                          None, None]
    legs.loc[(legs["symbol"] == "S110") & (legs["arm"] == "B"), "last_price"] = 120.0
    legs.loc[(legs["symbol"] == "S110") & (legs["arm"] == "A"), "last_price"] = 100.0
    rep = rpt.build_report(S5, legs, _real(legs), TODAY)  # no leg_closes: never read
    assert rep["divergent_pairs_in_cohort"] == {"B": 110, "C": 110}
    b = rep["results"]["B"]
    assert b["marked_to_market"] == 10 and b["dropped"]["unpriced"] == 0
    legs2 = legs.copy()
    legs2.loc[(legs2["symbol"] == "S110") & (legs2["arm"] == "B"), "last_price"] = 90.0
    assert _report(legs2)["results"]["B"]["mean_d"] < b["mean_d"]


def test_the_registered_alpha_draws_and_seed_reach_the_bootstrap(monkeypatch):
    calls = []

    def spy(d, clusters, *, alpha, draws, seed):
        calls.append((alpha, draws, seed, len(d)))
        return rsr.sign_flip_lower_bound(d, clusters, alpha=alpha, draws=draws, seed=seed)

    monkeypatch.setattr(rpt, "sign_flip_lower_bound", spy)
    rep = _report(_legs(range(120)))
    assert calls == [(0.025, 10_000, 20261127, 120)] * 2
    again = _report(_legs(range(120)))
    assert again["results"] == rep["results"]  # seeded: deterministic


def test_the_exploratory_block_is_at_the_read_only():
    legs = _legs(range(120))
    rep = _report(legs)
    x = rep["exploratory"]
    assert x["per_arm"]["C"]["time_stops"] == 120 and x["per_arm"]["A"]["time_stops"] == 0
    assert x["per_arm"]["C"]["time_stop_wait_cycles"] == 2 * 40
    assert x["per_arm"]["B"]["closes_by_exit_session"] == {"post": 30, "regular": 90}
    assert x["per_arm"]["B"]["mark_guard_skips"] == 24
    assert x["per_arm"]["B"]["close_reasons"] == {"stop_trailing": 120}
    # Every pair here diverges, so no mark is compared; plant non-divergent pairs.
    assert x["non_divergent_pairs_marks_differ"]["B"] == {"compared": 0, "differ": 0, "unknown": 0}
    same = _legs(range(120), b_div=lambda i: i >= 30)
    assert _report(same)["exploratory"]["non_divergent_pairs_marks_differ"]["B"] == \
        {"compared": 30, "differ": 0, "unknown": 0}
    same.loc[(same["symbol"] == "S3") & (same["arm"] == "B"), "high_water_price"] = 110.0
    same.loc[(same["symbol"] == "S4") & (same["arm"] == "B"), "high_water_price"] = None
    assert _report(same)["exploratory"]["non_divergent_pairs_marks_differ"]["B"] == \
        {"compared": 29, "differ": 1, "unknown": 1}
    r = rep["results"]["B"]["exploratory"]
    assert r["divergence_rate"] == 1.0 and r["mean_holding_days_arm"] == 5.0
    assert r["net_per_capital_day_control"] is not None


# -- the freeze ------------------------------------------------------------------------

def test_the_first_read_is_frozen_and_legs_added_later_change_nothing(tmp_path):
    path = tmp_path / "s5_read.json"
    legs = _legs(range(120))
    first = rsr.freeze_or_load_read(S5, _report(legs), path)
    assert path.exists() and first["frozen_read_path"] == str(path)
    frozen = json.loads(path.read_text())
    for k in rsr.EXIT_RULES_IDENTITY_KEYS:
        assert k in frozen
    assert frozen["activation_multiple"] == K_ACT and frozen["kind"] == rs.KIND_EXIT_RULES
    more = pd.concat([legs, _legs(range(120, 160), b_net=lambda i: -0.5)], ignore_index=True)
    again = rsr.freeze_or_load_read(S5, _report(more), path)
    assert again["results"] == first["results"] and again["entries"] == 120
    assert again["recommended_arm"] == first["recommended_arm"] == "B"


@pytest.mark.parametrize("change", ["profile", "k_act", "decision", "missing"])
def test_a_frozen_read_is_stale_on_a_changed_identity(tmp_path, change):
    path = tmp_path / "s5_read.json"
    rsr.freeze_or_load_read(S5, _report(_legs(range(120))), path)
    frozen = json.loads(path.read_text())
    if change == "profile":
        study = dataclasses.replace(S5, exit_profiles={**S5.exit_profiles,
                                                       "C": rs.ExitArmProfile(time_stop_sessions=15)})
        assert rsr._frozen_is_stale(study, frozen) == "exit_profiles"
    elif change == "k_act":
        study = resolved(k_act=3.0)
        assert rsr._frozen_is_stale(study, frozen) == "arms"
        # Even with the arms forged to match, the recorded k_act differs.
        assert rsr._frozen_is_stale(study, dict(frozen, arms=dict(study.arms))) == "activation_multiple"
    elif change == "decision":
        study = dataclasses.replace(S5, multiple_at_activation=False)
        assert rsr._frozen_is_stale(study, frozen) == "multiple_at_activation"
    else:
        study = S5
        for k in rsr.EXIT_RULES_IDENTITY_KEYS:
            assert rsr._frozen_is_stale(study, {kk: v for kk, v in frozen.items() if kk != k}) == k
    assert rsr._frozen_is_stale(S5, frozen) is None


def test_the_identity_keys_are_for_the_exit_rules_kind_only():
    s2 = rs.get_study("s2_atr_stop")
    ident = rsr.freeze_identity(s2)
    assert not set(rsr.EXIT_RULES_IDENTITY_KEYS) & set(ident)
    assert rsr.activation_multiple(s2) is None
    # An unusable recorded value is never k_act.
    for bad in (None, True, "2.0", float("nan"), 0.0, -1.0):
        assert rsr.activation_multiple(dataclasses.replace(S5, activation_controls={ATR_KEY: bad})) is None


# -- the API path ----------------------------------------------------------------------

def test_the_api_path_computes_nothing(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the API path must never bootstrap")

    monkeypatch.setattr(rsr, "sign_flip_lower_bound", boom)
    legs = _legs(range(120))
    rep = rsr.build_report(S5, legs, _real(legs), TODAY, compute_results=False)
    assert rep["read_point"] is True and rep["results"] is None and rep["results_computed"] is False
    assert "exploratory" not in rep and rsr.read_pending_reason(rep) is None


def test_a_queued_study_is_never_read():
    # resolve_queued never makes an unresolved definition active; the report needs a start date.
    out = rs.resolve_queued(rs.get_queued("s5_exit_rules"), output_dir="/nonexistent-dir")
    assert out["state"] == rs.QSTATE_QUEUED and out["study"] is None and out["reason"] is None
