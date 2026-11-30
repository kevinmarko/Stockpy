"""Tests for execution/rule_studies.py (rule-study registry, S2)."""
from __future__ import annotations

import dataclasses
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from execution import rule_studies as rs
from settings import Settings


def test_s2_is_registered_as_pre_registered():
    s2 = rs.get_study("s2_atr_stop")
    assert s2 is not None
    assert s2.start_date == date(2026, 11, 24)
    assert dict(s2.arms) == {"A": 2.5, "B": 2.0, "C": 3.5}
    assert s2.control_arm == "A"
    assert s2.control_value == 2.5
    assert s2.control_setting == "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
    assert (s2.planned_entries, s2.min_divergent, s2.hard_stop_weeks) == (100, 25, 26)
    assert s2.min_shadow_agreement == pytest.approx(0.90)
    assert s2.min_comparable_closes == 10
    assert s2.doc_path == "docs/experiments/s2_atr_stop.md"
    assert s2.treatment_arms == ("B", "C")


def test_s3_restarts_at_the_amendment_8_rebase():
    """Amendment 8 (docs/experiments/s3_entry_rules.md, the no-caps re-base)
    restarts S3 inside ET session 2026-11-25 at the re-base cutoff; its
    60-session read point and 26-week hard stop (2026-11-25 + 26 weeks =
    2027-05-26) count from here."""
    from datetime import datetime, timedelta, timezone

    from execution.rule_arm_voids import S3_REBASE_CUTOFF_UTC

    s3 = rs.get_study("s3_entry_rules")
    assert s3.start_date == date(2026, 11, 25)
    assert s3.rebased_at == S3_REBASE_CUTOFF_UTC and S3_REBASE_CUTOFF_UTC.tzinfo is not None
    assert rs.study_starts_at(s3) == S3_REBASE_CUTOFF_UTC
    assert (s3.planned_days, s3.hard_stop_weeks) == (60, 26)
    assert s3.start_date + timedelta(weeks=26) == date(2027, 5, 26)
    assert rs.is_on_or_after_start(s3, S3_REBASE_CUTOFF_UTC) is True
    assert rs.is_on_or_after_start(s3, S3_REBASE_CUTOFF_UTC - timedelta(seconds=1)) is False
    assert rs.is_on_or_after_start(s3, (S3_REBASE_CUTOFF_UTC - timedelta(seconds=1)).replace(tzinfo=None)) is False
    assert rs.is_on_or_after_start(s3, None) is None
    # S2 has no re-base: it starts at midnight ET of its start date.
    s2 = rs.get_study("s2_atr_stop")
    assert s2.rebased_at is None
    assert rs.study_starts_at(s2) == datetime(2026, 11, 24, 5, 0, tzinfo=timezone.utc)


def test_a_moved_start_date_ignores_the_rebase_instant():
    """A fixture that moves S3's start_date keeps the midnight-ET start (the
    re-base instant is not inside the new session)."""
    from datetime import datetime, timezone

    moved = replace(rs.get_study("s3_entry_rules"), start_date=date(2026, 11, 2))
    assert rs.study_rebased_at(moved) is None
    assert rs.study_starts_at(moved) == datetime(2026, 11, 2, 5, 0, tzinfo=timezone.utc)


def test_registry_rejects_a_rebase_outside_the_start_session():
    from datetime import datetime, timezone

    s3 = rs.get_study("s3_entry_rules")
    with pytest.raises(ValueError, match="rebased_at"):
        rs.validate_registry((replace(s3, rebased_at=datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)),))
    with pytest.raises(ValueError, match="rebased_at"):
        rs.validate_registry((replace(s3, rebased_at=s3.rebased_at.replace(tzinfo=None)),))  # naive


def test_active_studies_within_cap():
    assert len(rs.active_studies()) <= rs.MAX_ACTIVE_STUDIES == 5  # 2 until 2026-11-30
    rs.validate_registry()


def test_registry_rejects_too_many_active_studies():
    base = rs.RULE_STUDIES[0]
    many = tuple(replace(base, study_id=f"s{i}_x") for i in range(rs.MAX_ACTIVE_STUDIES + 1))
    with pytest.raises(ValueError, match="MAX_ACTIVE_STUDIES"):
        rs.validate_registry(many)


def test_registry_rejects_bad_arms():
    base = rs.RULE_STUDIES[0]
    with pytest.raises(ValueError):
        rs.validate_registry((replace(base, arms={"A": 2.5, "B": 0.0}),))
    with pytest.raises(ValueError):
        rs.validate_registry((replace(base, control_arm="Z"),))
    with pytest.raises(ValueError):
        rs.validate_registry((base, base))


def test_arms_mapping_is_immutable():
    with pytest.raises(TypeError):
        rs.RULE_STUDIES[0].arms["B"] = 9.9  # type: ignore[index]


def test_paused_follows_live_control_setting():
    s2 = rs.get_study("s2_atr_stop")
    assert rs.pause_reason(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5)) is None
    assert not rs.is_paused(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5))
    assert rs.is_paused(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=3.0))
    assert rs.is_paused(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=0.0))
    assert rs.is_paused(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=float("nan")))
    assert rs.pause_reason(s2, SimpleNamespace()) == rs.PAUSE_CONTROL_UNAVAILABLE


def test_paused_reads_the_settings_singleton_by_default(monkeypatch):
    from settings import settings

    s2 = rs.get_study("s2_atr_stop")
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.5)
    assert not rs.is_paused(s2)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.0)
    assert rs.is_paused(s2)


def test_registered_control_matches_the_shipped_default():
    assert Settings.model_fields["PAPER_PIPELINE_ATR_STOP_MULTIPLE"].default == rs.get_study("s2_atr_stop").control_value


def test_rule_study_settings_ship_on():
    # conftest's features-off baseline turns these off for other tests; the
    # shipped defaults stay ON (default-value policy).
    assert Settings.model_fields["RULE_STUDIES_ENABLED"].default is True
    assert Settings.model_fields["RULE_STUDY_MAX_UNIVERSE_SYMBOLS"].default == 25


# -- S3 (kind="entry") ---------------------------------------------------------

def _live(**over):
    base = dict(
        PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5,
        PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=0,  # deployed live control: daily cap off
        PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=0,  # sector cap off (amendment 8)
        PAPER_PIPELINE_MAX_RUNUP_20D=0.0,  # run-up cap off
        PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0,  # earnings blackout off (arm H tests it)
        HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25,
        PAPER_PIPELINE_SKIP_REGIME_GATES=True,
        HMM_REGIME_GATE_MODE="size_down",
        ENTRY_DECISION_LOG_ENABLED=True,  # the arms are fed from the decision log
        HMM_RISK_OFF_BLOCK_THRESHOLD=0.8, MACRO_REGIME_GATE_ENABLED=False, MAX_POSITION_WEIGHT=1.0,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _s3():
    return rs.get_study("s3_entry_rules")


def test_s3_registered_values():
    s3 = _s3()
    assert s3.kind == rs.KIND_ENTRY and s3.treatment_arms == ("B", "C", "D", "E", "F", "G", "H")
    assert (s3.planned_days, s3.min_divergent_weeks, s3.one_sided_alpha) == (60, 8, 0.05)
    assert (s3.min_agreement_entries, s3.max_row_lost_share, s3.benchmark_symbol) == (30, 0.10, "SPY")
    assert not hasattr(s3, "min_divergent_days")
    P = rs.EntryArmProfile
    # Amendment 8: arm A has no entry caps; each other arm puts back ONE rule.
    assert dict(s3.entry_profiles) == {
        "A": P(None, None, None, 0.25, False), "B": P(None, 2, None, 0.25, False),
        "C": P(None, None, 0.10, 0.25, False), "D": P(None, None, None, 0.50, False),
        "E": P(None, None, None, 1.00, False), "F": P(None, None, None, 0.25, True),
        "G": P(3, None, None, 0.25, False),
        "H": P(None, None, None, 0.25, False, earnings_blackout_days=5),  # earnings blackout 5 back on
    }
    a = s3.entry_profiles["A"]
    fields = [f.name for f in dataclasses.fields(rs.EntryArmProfile)]
    assert "earnings_blackout_days" in fields
    for arm in s3.treatment_arms:
        p = s3.entry_profiles[arm]
        # Every profile field, so a field added later is covered too.
        diffs = [f for f in fields if getattr(p, f) != getattr(a, f)]
        assert len(diffs) == 1, (arm, diffs)  # one rule per arm: no arm tests two things
    assert [f for f in fields if getattr(s3.entry_profiles["H"], f) != getattr(a, f)] == [
        "earnings_blackout_days"]


def test_earnings_observation_days_is_arm_hs_window():
    assert rs.earnings_observation_days() == 5
    assert rs.earnings_observation_days(()) == 0
    no_h = replace(_s3(), entry_profiles={k: v for k, v in _s3().entry_profiles.items() if k != "H"},
                   arms={k: v for k, v in _s3().arms.items() if k != "H"})
    assert rs.earnings_observation_days((no_h,)) == 0


def test_registry_rejects_a_bad_or_second_earnings_window():
    prof = dict(_s3().entry_profiles)
    for bad in (0, -1, True, 2.5):
        with pytest.raises(ValueError, match="earnings_blackout_days"):
            rs.validate_registry((replace(_s3(), entry_profiles={
                **prof, "H": rs.EntryArmProfile(None, None, None, 0.25, False, earnings_blackout_days=bad)}),))
    with pytest.raises(ValueError, match="one earnings_blackout_days window"):
        rs.validate_registry((replace(_s3(), entry_profiles={
            **prof, "G": rs.EntryArmProfile(None, None, None, 0.25, False, earnings_blackout_days=3)}),))


def test_s3_pauses_when_the_live_earnings_blackout_is_on():
    reason = rs.pause_reason(_s3(), _live(PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=5))
    assert reason is not None and "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS" in reason
    assert rs.pause_reason(_s3(), _live(PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0)) is None


def test_s3_not_paused_when_live_equals_arm_a():
    assert rs.pause_reason(_s3(), _live()) is None


def test_s3_shipped_defaults_match_arm_a_except_the_macro_gate():
    # Amendment 8: the shipped entry-cap defaults are arm A's (all off), so a
    # fresh deployment's entry rules equal the control. Only the macro gate's
    # shipped default (on) differs from the registered baseline (off, as
    # deployed), so a checkout without that .env setting still pauses S3.
    live = SimpleNamespace(**{
        f: Settings.model_fields[f].default
        for f in (
            "PAPER_PIPELINE_ATR_STOP_MULTIPLE", "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
            "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", "PAPER_PIPELINE_MAX_RUNUP_20D",
            "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", "HMM_BEAR_MIN_SIZE_MULTIPLIER", "PAPER_PIPELINE_SKIP_REGIME_GATES", "HMM_REGIME_GATE_MODE",
            "ENTRY_DECISION_LOG_ENABLED", "HMM_RISK_OFF_BLOCK_THRESHOLD", "MACRO_REGIME_GATE_ENABLED",
            "MAX_POSITION_WEIGHT",
        )
    })
    assert live.ENTRY_DECISION_LOG_ENABLED is True  # ships on
    assert (live.PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY, live.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR,
            live.PAPER_PIPELINE_MAX_RUNUP_20D) == (0, 0, 0.0)  # no caps (operator, 2026-11-25)
    reason = rs.pause_reason(_s3(), live)
    assert reason is not None and reason.startswith(rs.PAUSE_ENTRY_CONTROL_MISMATCH)
    assert "MACRO_REGIME_GATE_ENABLED" in reason
    assert rs.pause_reason(_s3(), SimpleNamespace(**{**vars(live), "MACRO_REGIME_GATE_ENABLED": False})) is None


@pytest.mark.parametrize("field,value", [
    ("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 4),
    ("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 3),  # live 3 != arm A's off
    ("PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 3),
    ("PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 2),  # live 2 != arm A's off (that is arm B)
    ("PAPER_PIPELINE_MAX_RUNUP_20D", 0.20),
    ("PAPER_PIPELINE_MAX_RUNUP_20D", 0.10),
    ("HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.5),
    ("PAPER_PIPELINE_SKIP_REGIME_GATES", False),
    ("HMM_REGIME_GATE_MODE", "block"),
    ("PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.0),
])
def test_s3_paused_when_a_live_entry_rule_differs(field, value):
    reason = rs.pause_reason(_s3(), _live(**{field: value}))
    assert reason is not None and reason.startswith(
        (rs.PAUSE_ENTRY_CONTROL_MISMATCH, rs.PAUSE_CONTROL_MISMATCH))
    assert rs.is_paused(_s3(), _live(**{field: value}))


@pytest.mark.parametrize("field", [
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
    "PAPER_PIPELINE_MAX_RUNUP_20D", "HMM_BEAR_MIN_SIZE_MULTIPLIER", "PAPER_PIPELINE_SKIP_REGIME_GATES",
])
def test_s3_paused_when_a_setting_is_missing_or_bad(field):
    live = _live()
    delattr(live, field)
    assert rs.pause_reason(_s3(), live).startswith(rs.PAUSE_ENTRY_CONTROL_UNAVAILABLE)
    if field != "PAPER_PIPELINE_SKIP_REGIME_GATES":
        assert rs.is_paused(_s3(), _live(**{field: "x"}))
        assert rs.is_paused(_s3(), _live(**{field: float("nan")}))
        assert rs.is_paused(_s3(), _live(**{field: True}))
    assert rs.is_paused(_s3(), _live(PAPER_PIPELINE_SKIP_REGIME_GATES=None))


def test_s3_none_in_profile_matches_live_zero_or_none():
    st = _s3()  # arm A: daily cap None (off)
    assert rs.pause_reason(st, _live(PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=0)) is None
    assert rs.pause_reason(st, _live(PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=None)) is None
    assert rs.is_paused(st, _live(PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=3))


def test_s3_regime_veto_control_needs_gates_not_skipped():
    base = _s3()
    prof = dict(base.entry_profiles)
    prof["A"] = rs.EntryArmProfile(None, None, None, 0.25, True)
    st = replace(base, entry_profiles=prof)
    # The full veto: the paper-only switch, or the gates not skipped in block mode.
    assert rs.pause_reason(st, _live(PAPER_PIPELINE_REGIME_VETO_ENABLED=True)) is None
    assert rs.pause_reason(st, _live(PAPER_PIPELINE_SKIP_REGIME_GATES=False,
                                     HMM_REGIME_GATE_MODE="block")) is None
    # Skip off in size_down mode restores only the macro veto: not arm F's rule.
    assert rs.is_paused(st, _live(PAPER_PIPELINE_SKIP_REGIME_GATES=False))
    assert rs.is_paused(st, _live(PAPER_PIPELINE_SKIP_REGIME_GATES=True))


def test_s3_no_veto_control_pauses_when_the_paper_veto_is_on():
    assert rs.is_paused(_s3(), _live(PAPER_PIPELINE_REGIME_VETO_ENABLED=True))


def test_exit_study_pause_ignores_entry_settings():
    # S2 behavior is unchanged: only the ATR multiple matters.
    s2 = rs.get_study("s2_atr_stop")
    assert rs.pause_reason(s2, SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5)) is None


def _bad_entry_study(**changes):
    return replace(_s3(), **changes)


def test_validate_entry_study_rules():
    base = _s3()
    rs.validate_registry((base,))
    prof = dict(base.entry_profiles)
    with pytest.raises(ValueError, match="cover exactly"):
        rs.validate_registry((_bad_entry_study(entry_profiles={k: v for k, v in prof.items() if k != "F"}),))
    with pytest.raises(ValueError, match="share one exit rule"):
        rs.validate_registry((_bad_entry_study(arms={**dict(base.arms), "B": 2.0}),))
    with pytest.raises(ValueError, match="planned_days"):
        rs.validate_registry((_bad_entry_study(planned_days=None),))
    for name, bad in (("planned_days", 0), ("min_divergent_weeks", None), ("min_divergent_weeks", 0),
                      ("min_divergent_weeks", 2.5), ("min_divergent_weeks", True),
                      ("min_agreement_entries", None), ("min_agreement_entries", -1)):
        with pytest.raises(ValueError, match=name):
            rs.validate_registry((_bad_entry_study(**{name: bad}),))
    for bad in (None, 0.0, 1.5, float("nan"), True):
        with pytest.raises(ValueError, match="max_row_lost_share"):
            rs.validate_registry((_bad_entry_study(max_row_lost_share=bad),))
    for bad in (None, "", "  "):
        with pytest.raises(ValueError, match="benchmark_symbol"):
            rs.validate_registry((_bad_entry_study(benchmark_symbol=bad),))
    for bad in (0, -1, 2.5, True):
        with pytest.raises(ValueError, match="caps"):
            rs.validate_registry((_bad_entry_study(
                entry_profiles={**prof, "B": rs.EntryArmProfile(bad, 2, 0.1, 0.25, False)}),))
    for bad in (0.0, -0.1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="max_runup_20d"):
            rs.validate_registry((_bad_entry_study(
                entry_profiles={**prof, "C": rs.EntryArmProfile(3, 2, bad, 0.25, False)}),))
    for bad in (-0.1, 1.5, float("nan")):
        with pytest.raises(ValueError, match="regime_size_floor"):
            rs.validate_registry((_bad_entry_study(
                entry_profiles={**prof, "D": rs.EntryArmProfile(3, 2, 0.1, bad, False)}),))
    with pytest.raises(ValueError, match="regime_veto"):
        rs.validate_registry((_bad_entry_study(
            entry_profiles={**prof, "F": rs.EntryArmProfile(3, 2, 0.1, 0.25, 1)}),))


def test_entry_profiles_only_for_entry_studies():
    s2 = rs.get_study("s2_atr_stop")
    with pytest.raises(ValueError, match="entry_profiles only apply"):
        rs.validate_registry((replace(s2, entry_profiles={"A": rs.EntryArmProfile(3, 2, 0.1, 0.25, False)}),))


@pytest.mark.parametrize("field,value", [
    ("planned_days", 60), ("min_divergent_weeks", 8), ("min_agreement_entries", 30),
    ("max_row_lost_share", 0.1), ("benchmark_symbol", "SPY"),
])
def test_entry_only_fields_are_rejected_on_exit_studies(field, value):
    s2 = rs.get_study("s2_atr_stop")
    assert getattr(s2, field) is None
    with pytest.raises(ValueError, match=f"{field} only applies"):
        rs.validate_registry((replace(s2, **{field: value}),))


def test_s3_pauses_when_the_entry_decision_log_is_off():
    """The arms are fed from the decision recorder; with the log off nothing is
    published, so the study reports paused instead of looking like it collects."""
    from types import SimpleNamespace

    s3 = next(st for st in rs.RULE_STUDIES if st.study_id == "s3_entry_rules")
    live = dict(
        PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=0, PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=0,
        PAPER_PIPELINE_MAX_RUNUP_20D=0, PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0, HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25,
        PAPER_PIPELINE_SKIP_REGIME_GATES=True, HMM_REGIME_GATE_MODE="size_down",
        PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5, HMM_RISK_OFF_BLOCK_THRESHOLD=0.8, MACRO_REGIME_GATE_ENABLED=False, MAX_POSITION_WEIGHT=1.0,
    )
    assert rs._entry_pause_reason(s3, SimpleNamespace(ENTRY_DECISION_LOG_ENABLED=True, **live)) is None
    assert rs._entry_pause_reason(s3, SimpleNamespace(ENTRY_DECISION_LOG_ENABLED=False, **live)) == (
        rs.PAUSE_ENTRY_DECISION_LOG_OFF)
    assert rs._entry_pause_reason(s3, SimpleNamespace(**live)) == rs.PAUSE_ENTRY_DECISION_LOG_OFF


@pytest.mark.parametrize("name,value", [
    ("HMM_RISK_OFF_BLOCK_THRESHOLD", 0.6), ("MACRO_REGIME_GATE_ENABLED", True), ("MAX_POSITION_WEIGHT", 0.2),
])
def test_s3_pauses_when_a_registered_baseline_setting_changes(name, value):
    """Arm F's veto threshold / macro gate and the D/E clamp are registered:
    a change mid-study pauses S3 so an adopted arm does what was measured."""
    why = rs.pause_reason(_s3(), _live(**{name: value}))
    assert why and why.startswith(rs.PAUSE_ENTRY_CONTROL_MISMATCH) and name in why
    assert rs.pause_reason(_s3(), _live()) is None


def test_baseline_settings_are_entry_only():
    with pytest.raises(ValueError, match="baseline_settings"):
        rs.validate_registry((replace(rs.get_study("s2_atr_stop"), baseline_settings={"X": 1}),))


# ── deferral kind (rule study S4, D2 PR 1) ────────────────────────────────────

def test_deferral_kind_is_supported_with_its_read_and_s4_is_built():
    """D2 PR 2: the kind is in SUPPORTED_KINDS (collection, read and promotion
    exist) and S4's registered definition is on the queue entry."""
    import execution.rule_studies as rs_mod

    assert rs_mod.KIND_DEFERRAL == "deferral"
    assert rs_mod.KIND_DEFERRAL in rs_mod.SUPPORTED_KINDS
    q = rs_mod.get_queued("s4_extended_hours_entries")
    assert q.definition is not None and q.definition.kind == rs_mod.KIND_DEFERRAL
    assert rs_mod.collection_ready(q) and rs_mod.resolve_queued(q)["reason"] is None
    # S6 is built since D2 S6 PR 2, S5 since D2 S5 PR 2.
    assert rs_mod.resolve_queued(rs_mod.get_queued("s5_exit_rules"))["reason"] is None


def test_a_queued_deferral_definition_is_validated_now_that_it_is_supported():
    import dataclasses

    import execution.rule_studies as rs_mod

    bad = rs_mod.RuleStudy(study_id="s4_extended_hours_entries", title="t", doc_path="d", start_date=None,
                           status=rs_mod.STATUS_QUEUED, kind=rs_mod.KIND_DEFERRAL, arms={"A": 2.5, "B": 2.0})
    q = dataclasses.replace(rs_mod.STUDY_QUEUE[0], definition=bad)
    with pytest.raises(ValueError, match="equal multiples"):
        rs_mod._validate_queue((q, *rs_mod.STUDY_QUEUE[1:]), {s.study_id for s in rs_mod.RULE_STUDIES})
    # The registered one passes (it also passed at import).
    rs_mod._validate_queue(rs_mod.STUDY_QUEUE, {s.study_id for s in rs_mod.RULE_STUDIES})


def test_exit_and_entry_identities_are_unchanged_by_the_deferral_fields():
    import execution.rule_studies as rs_mod

    for st in rs_mod.RULE_STUDIES:
        ident = rs_mod.definition_identity(st)
        assert "min_usable_pairs" not in ident and "min_effect" not in ident
        assert st.min_usable_pairs is None and st.min_effect is None


def test_live_deferral_multiple():
    from types import SimpleNamespace

    import execution.rule_studies as rs_mod

    assert rs_mod.live_deferral_multiple(SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.0)) == 2.0
    for bad in (None, 0, -1, float("inf"), "2", False):
        assert rs_mod.live_deferral_multiple(SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=bad)) is None


# ── sizing kind (rule study S6, D2 S6 PR 1) ───────────────────────────────────

def test_sizing_kind_is_supported_with_its_read_and_s6_is_built():
    """D2 S6 PR 2: the kind is in SUPPORTED_KINDS (collection, read and the
    adoption key exist) and S6's registered definition is on the queue entry."""
    import execution.rule_studies as rs_mod

    assert rs_mod.KIND_SIZING == "sizing"
    assert rs_mod.KIND_SIZING in rs_mod.SUPPORTED_KINDS
    q = rs_mod.get_queued("s6_sizing")
    assert q.definition is not None and q.definition.kind == rs_mod.KIND_SIZING
    assert rs_mod.collection_ready(q) and rs_mod.resolve_queued(q)["reason"] is None


def test_a_queued_sizing_definition_is_validated_now_that_it_is_supported():
    import dataclasses

    import execution.rule_studies as rs_mod

    bad = dataclasses.replace(rs_mod.STUDY_QUEUE[1].definition, arms={"A": 2.5, "B": 2.0})
    q = dataclasses.replace(rs_mod.STUDY_QUEUE[1], definition=bad)
    with pytest.raises(ValueError, match="equal multiples"):
        rs_mod._validate_queue((rs_mod.STUDY_QUEUE[0], q, *rs_mod.STUDY_QUEUE[2:]),
                               {s.study_id for s in rs_mod.RULE_STUDIES})
    # The registered one passes (it also passed at import).
    rs_mod._validate_queue(rs_mod.STUDY_QUEUE, {s.study_id for s in rs_mod.RULE_STUDIES})


def test_existing_identities_are_unchanged_by_the_sizing_fields():
    import execution.rule_studies as rs_mod

    for st in (*rs_mod.RULE_STUDIES, rs_mod.STUDY_QUEUE[0].definition):
        ident = rs_mod.definition_identity(st)
        assert "reference_equity" not in ident and "max_weight_ratio" not in ident
        assert "activation_controls" not in ident


def test_live_probe_weight():
    from types import SimpleNamespace

    from execution.rule_studies import live_probe_weight

    assert live_probe_weight(SimpleNamespace(PAPER_PIPELINE_PROBE_WEIGHT=0.01)) == 0.01
    for bad in (None, 0, 0.0, -0.01, float("nan"), float("inf"), True, "0.01"):
        assert live_probe_weight(SimpleNamespace(PAPER_PIPELINE_PROBE_WEIGHT=bad)) is None, bad
    assert live_probe_weight(SimpleNamespace()) is None


# ── exit-rules kind (rule study S5, D2 S5 PR 1) ───────────────────────────────

def test_exit_rules_kind_is_supported_with_its_read_and_s5_is_built():
    """D2 S5 PR 2: the kind is in SUPPORTED_KINDS (collection and the read
    exist; adoption is report-only until PR 3) and S5's registered definition
    is on the queue entry. Every D2 kind is now built."""
    import execution.rule_studies as rs_mod

    assert rs_mod.KIND_EXIT_RULES == "exit_rules"
    assert rs_mod.SUPPORTED_KINDS == frozenset({rs_mod.KIND_EXIT, rs_mod.KIND_ENTRY, rs_mod.KIND_DEFERRAL,
                                                rs_mod.KIND_SIZING, rs_mod.KIND_EXIT_RULES})
    q = rs_mod.get_queued("s5_exit_rules")
    assert q.definition is not None and q.definition.kind == rs_mod.KIND_EXIT_RULES
    assert q.definition.multiple_at_activation is True and q.definition.status == rs_mod.STATUS_QUEUED
    assert rs_mod.collection_ready(q) and rs_mod.resolve_queued(q)["reason"] is None
    # Still queued (no activation record): never active, so nothing collects yet.
    assert all(st.kind != rs_mod.KIND_EXIT_RULES for st in rs_mod.active_studies())


def test_a_queued_exit_rules_definition_is_validated_now_that_it_is_supported():
    import dataclasses

    import execution.rule_studies as rs_mod

    good = rs_mod.STUDY_QUEUE[2].definition
    bad = dataclasses.replace(good, arms={"A": 2.5, "B": 2.0, "C": 2.5})
    q = dataclasses.replace(rs_mod.STUDY_QUEUE[2], definition=bad)
    with pytest.raises(ValueError, match="equal multiples"):
        rs_mod._validate_queue((*rs_mod.STUDY_QUEUE[:2], q), {s.study_id for s in rs_mod.RULE_STUDIES})
    two = dataclasses.replace(good, exit_profiles={**good.exit_profiles,
                                                   "B": rs_mod.ExitArmProfile(trailing=True, time_stop_sessions=20)})
    q = dataclasses.replace(rs_mod.STUDY_QUEUE[2], definition=two)
    with pytest.raises(ValueError, match="exactly one exit rule"):
        rs_mod._validate_queue((*rs_mod.STUDY_QUEUE[:2], q), {s.study_id for s in rs_mod.RULE_STUDIES})
    rs_mod._validate_queue(rs_mod.STUDY_QUEUE, {s.study_id for s in rs_mod.RULE_STUDIES})


def test_the_s5_arm_labels_carry_no_tunable_number():
    """Display only: the rule in words. The only number is C's registered
    session count, taken from the definition's own constant; never a multiple
    (k_act is shown from the payload)."""
    import re

    import execution.rule_studies as rs_mod

    d = rs_mod.STUDY_QUEUE[2].definition
    assert set(d.arm_labels) == set(d.arms)
    nums = {m for v in d.arm_labels.values() for m in re.findall(r"\d+(?:\.\d+)?", v)}
    assert nums == {str(rs_mod.S5_TIME_STOP_SESSIONS)}
    assert d.exit_profiles["C"].time_stop_sessions == rs_mod.S5_TIME_STOP_SESSIONS
    # Labels are not part of the identity.
    assert rs_mod.definition_identity(d) == rs_mod.definition_identity(dataclasses_replace_labels(d))


def dataclasses_replace_labels(d):
    import dataclasses

    return dataclasses.replace(d, arm_labels={})


def test_existing_identities_are_unchanged_by_the_exit_rules_fields():
    import execution.rule_studies as rs_mod

    for st in (*rs_mod.RULE_STUDIES, rs_mod.STUDY_QUEUE[0].definition, rs_mod.STUDY_QUEUE[1].definition):
        ident = rs_mod.definition_identity(st)
        assert "exit_profiles" not in ident and "multiple_at_activation" not in ident
        assert dict(st.exit_profiles) == {} and st.multiple_at_activation is False


def test_exit_profiles_mapping_is_immutable_and_profiles_are_frozen():
    import dataclasses

    import execution.rule_studies as rs_mod

    st = dataclasses.replace(rs_mod.RULE_STUDIES[0], exit_profiles={"A": rs_mod.ExitArmProfile()})
    with pytest.raises(TypeError):
        st.exit_profiles["B"] = rs_mod.ExitArmProfile()  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        rs_mod.ExitArmProfile().trailing = True  # type: ignore[misc]
    assert rs_mod.ExitArmProfile() == rs_mod.ExitArmProfile(trailing=False, time_stop_sessions=None)


@pytest.mark.parametrize("field,value", [("exit_profiles", {"A": None}), ("multiple_at_activation", True)])
def test_exit_rules_only_fields_are_rejected_on_other_kinds(field, value):
    import dataclasses

    import execution.rule_studies as rs_mod

    assert field in rs_mod.EXIT_RULES_ONLY_FIELDS
    for st in rs_mod.RULE_STUDIES:
        with pytest.raises(ValueError, match="only appl"):
            rs_mod._validate_study(dataclasses.replace(st, **{field: value}))
