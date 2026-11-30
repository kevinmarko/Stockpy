"""Tests for the rule-study queue (execution/rule_study_queue.py, the queue
half of execution/rule_studies.py, scripts/rule_study_queue.py).

Slots held until a shadow read freezes (an unreadable, stale or pending read
never frees one), strict order with a head lacking collection code holding the
queue, waits_for, write-once activation records and what they hold, the
resolution every runner reads (start date from the record; unreadable, stale
and orphan records hold a slot and collect nothing), the over-cap stop, the
setting off, a lost race, and that the step writes no setting.
"""
from __future__ import annotations

import ast
import importlib
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from execution import rule_study_queue as rq
from execution import rule_studies as rs

REPO = Path(__file__).resolve().parents[1]
S2 = rs.get_study("s2_atr_stop")
S3 = rs.get_study("s3_entry_rules")
# Friday 2027-05-07 18:15 ET (22:15 UTC): the timer's slot.
NOW = datetime(2027, 5, 7, 22, 15, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _out(tmp_path, monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED", True)
    return tmp_path


def write_frozen(study, *, recommended_arm=None, **extra):
    """A frozen shadow read the registry accepts (not stale) for ``study``."""
    from execution import rule_study_read as rsr

    path = Path(rsr.frozen_read_path(study))
    path.parent.mkdir(parents=True, exist_ok=True)
    rd = {"study_id": study.study_id, "start_date": study.start_date.isoformat(), "arms": dict(study.arms),
          **rsr.freeze_identity(study), "read_point": True, "today_et": "2027-05-07",
          "recommended_arm": recommended_arm, **extra}
    path.write_text(json.dumps(rd))
    return path


@pytest.fixture
def cap_two(monkeypatch):
    """The 2026-11-27 cap of 2 (``MAX_ACTIVE_STUDIES`` is 5 since 2026-11-30): the slot mechanism,
    strict order and over-cap tests need a queue that is actually slot-limited."""
    monkeypatch.setattr(rs, "MAX_ACTIVE_STUDIES", 2)


def exit_definition(study_id):
    """A buildable queued definition (kind exit, S2's arms)."""
    return replace(S2, study_id=study_id, title=study_id, status=rs.STATUS_QUEUED, start_date=None)


def queue_with(monkeypatch, *defs, waits=None):
    """STUDY_QUEUE with the real ids and the given definitions (None = not built)."""
    waits = waits or {}
    qs = []
    for q, d in zip(sorted(rs.STUDY_QUEUE, key=lambda x: x.position), list(defs) + [None] * 3):
        qs.append(replace(q, definition=d(q.study_id) if callable(d) else d,
                          waits_for=waits.get(q.study_id, q.waits_for)))
    monkeypatch.setattr(rs, "STUDY_QUEUE", tuple(qs))
    rs.validate_registry()
    return qs


class _Push:
    def __init__(self):
        self.sent = []

    def __call__(self, title, message, priority="default"):
        self.sent.append((title, message, priority))


class _Store:
    def __init__(self, rows=None):
        self.rows = rows or {}

    def terminal_row(self, sid):
        return self.rows.get(sid)


def _rows(out):
    return {r["study_id"]: r for r in out["rows"]}


# ---------------------------------------------------------------------------
# The registered queue
# ---------------------------------------------------------------------------

def test_the_queue_is_s4_s6_s5_in_order_and_all_three_are_built():
    qs = sorted(rs.STUDY_QUEUE, key=lambda q: q.position)
    assert [(q.study_id, q.position) for q in qs] == [
        ("s4_extended_hours_entries", 1), ("s6_sizing", 2), ("s5_exit_rules", 3)]
    for q in qs:
        doc = (REPO / q.doc_path).read_text(encoding="utf-8")
        assert f"OUTPUT_DIR/rule_studies/{q.study_id}_read.json" in doc  # the id is the registered stem
        assert "QUEUED" in doc
        # D2 builds each study's collection code: S4's (D2 PR 2), S6's (D2 S6 PR 2)
        # and S5's (D2 S5 PR 2).
        assert q.definition is not None and rs.collection_ready(q)
        assert q.registered_on == date(2026, 11, 27)
    # 2026-11-30 (operator): S5 no longer waits for S2; the waits_for mechanism remains (tests below).
    assert dict((q.study_id, q.waits_for) for q in qs) == {
        "s4_extended_hours_entries": (), "s6_sizing": (), "s5_exit_rules": ()}


def test_queued_entries_never_count_toward_the_import_time_cap():
    assert rs.MAX_ACTIVE_STUDIES == 5
    assert len([s for s in rs.RULE_STUDIES if s.status == rs.STATUS_ACTIVE]) <= rs.MAX_ACTIVE_STUDIES
    rs.validate_registry()


def test_s4_s6_s5_all_activate_in_one_pass_beside_s2_and_s3(monkeypatch):
    """2026-11-30: S2 and S3 hold two of five slots, so S4, S6 and S5 (all built, no waits_for) are due
    together, in order, with one start date, at the live 2.5 multiple. Old code (cap 2) activated nothing."""
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.5)
    push = _Push()
    out = rq.activate_due(now=NOW, notifier=push)
    assert out["activated"] == ["s4_extended_hours_entries", "s6_sizing", "s5_exit_rules"]
    assert out["max"] == 5 and out["ok"] is True and out["over_cap"] is False
    recs = {sid: json.loads(rs.activation_path(sid).read_text()) for sid in out["activated"]}
    assert {r["start_date"] for r in recs.values()} == {"2027-05-08"}  # the next ET day, for all three
    assert [len(r["slots"]["held_before"]) for r in recs.values()] == [2, 3, 4]
    assert all(r["slots"]["max"] == 5 for r in recs.values())
    assert recs["s5_exit_rules"]["controls_in_force"]["PAPER_PIPELINE_ATR_STOP_MULTIPLE"] == 2.5
    assert dict(rs.get_study("s5_exit_rules").arms) == {"A": 2.5, "B": 2.5, "C": 2.5}
    assert len(rq.slot_holders()) == 5 and len(push.sent) == 3
    assert rq.activate_due(now=NOW, notifier=push)["activated"] == []  # a second pass changes nothing


def test_s5_no_longer_waits_for_s2_on_the_real_queue(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.5)
    rows = {r["study_id"]: r for r in rq.plan()["rows"]}
    assert rows["s5_exit_rules"]["state"] == rq.ROW_DUE and rows["s5_exit_rules"]["reason"] is None
    assert rs.get_queued("s5_exit_rules").waits_for == ()


def test_the_queues_own_control_keys_still_record_the_atr_multiple_for_s5():
    # rule_study_queue.control_keys is what the activation record stores (k_act): a different
    # function from rule_study_promotion.control_keys, which no longer lists the multiple for S5.
    assert "PAPER_PIPELINE_ATR_STOP_MULTIPLE" in rq.control_keys(rs.get_queued("s5_exit_rules").definition)


def test_registry_rejects_a_malformed_queue():
    q = rs.STUDY_QUEUE
    with pytest.raises(ValueError, match="duplicate"):
        rs.validate_registry(rs.RULE_STUDIES, (replace(q[0], study_id="s2_atr_stop"),) + q[1:])
    with pytest.raises(ValueError, match="duplicate"):
        rs.validate_registry(rs.RULE_STUDIES, (q[0], q[0]))
    with pytest.raises(ValueError, match="positions"):
        rs.validate_registry(rs.RULE_STUDIES, (q[0], replace(q[1], position=1), q[2]))
    with pytest.raises(ValueError, match="positions"):
        rs.validate_registry(rs.RULE_STUDIES, (q[0], q[2]))
    with pytest.raises(ValueError, match="waits_for"):
        rs.validate_registry(rs.RULE_STUDIES, (q[0], q[1], replace(q[2], waits_for=("nope",))))
    good = exit_definition(q[0].study_id)
    for bad, match in ((replace(good, status=rs.STATUS_ACTIVE), "status"),
                       (replace(good, start_date=date(2027, 1, 4)), "start_date"),
                       (replace(good, study_id="other"), "study_id"),
                       (replace(good, arms={"A": 2.5}), "treatment")):
        with pytest.raises(ValueError, match=match):
            rs.validate_registry(rs.RULE_STUDIES, (replace(q[0], definition=bad),) + q[1:])
    # An unbuilt kind stays queued, unvalidated (never activated).
    rs.validate_registry(rs.RULE_STUDIES, (replace(q[0], definition=replace(good, kind="deferred_entry")),) + q[1:])


def test_rule_studies_holds_only_active_or_closed_studies_with_a_start_date():
    with pytest.raises(ValueError, match="STUDY_QUEUE"):
        rs.validate_registry((replace(S2, status=rs.STATUS_QUEUED),), ())
    with pytest.raises(ValueError, match="start_date"):
        rs.validate_registry((replace(S2, start_date=None),), ())


# ---------------------------------------------------------------------------
# Resolution (what every runner reads)
# ---------------------------------------------------------------------------

def test_no_record_means_not_active_and_no_file_is_read_without_a_definition(monkeypatch):
    assert [s.study_id for s in rs.active_studies()] == ["s2_atr_stop", "s3_entry_rules"]
    assert rs.get_study("s4_extended_hours_entries") is None
    assert rs.get_queued("s4_extended_hours_entries") is not None
    assert [r["reason"] for r in rs.resolved_queue()] == [None, None, None]
    # Every queue entry has a definition, so each record is looked up (none: not active).
    looked = []
    real = rs.read_activation

    def spy(study_id, *a, **k):
        looked.append(study_id)
        return real(study_id, *a, **k)

    monkeypatch.setattr(rs, "read_activation", spy)
    assert rs.activated_studies() == ()
    assert looked == ["s4_extended_hours_entries", "s6_sizing", "s5_exit_rules"]


def test_no_file_is_read_for_a_queue_entry_without_a_definition(monkeypatch):
    queue_with(monkeypatch, rs.STUDY_QUEUE[0].definition, rs.STUDY_QUEUE[1].definition)  # S5: None
    assert [r["reason"] for r in rs.resolved_queue()] == [None, None, "collection_not_built"]
    looked = []
    real = rs.read_activation

    def spy(study_id, *a, **k):
        looked.append(study_id)
        return real(study_id, *a, **k)

    monkeypatch.setattr(rs, "read_activation", spy)
    assert rs.activated_studies() == ()
    assert looked == ["s4_extended_hours_entries", "s6_sizing"]


def test_a_valid_record_activates_with_its_start_date(monkeypatch):
    queue_with(monkeypatch, exit_definition)
    write_frozen(S3)
    out = rq.activate_due(now=NOW, notifier=_Push())
    assert out["activated"] == ["s4_extended_hours_entries"]
    st = rs.get_study("s4_extended_hours_entries")
    assert st is not None and st.status == rs.STATUS_ACTIVE and st.start_date == date(2027, 5, 8)
    assert [s.study_id for s in rs.active_studies()] == ["s2_atr_stop", "s3_entry_rules",
                                                          "s4_extended_hours_entries"]
    assert "s4_extended_hours_entries" in [s.study_id for s in rs.registered_studies()]
    assert rs.study_starts_at(st) == datetime(2027, 5, 8, 4, 0, tzinfo=timezone.utc)  # 00:00 ET (EDT)


@pytest.mark.parametrize("content, state", [
    ("{broken", rs.QSTATE_UNREADABLE),
    (json.dumps({"study_id": "someone_else"}), rs.QSTATE_UNREADABLE),
    (json.dumps({"study_id": "s4_extended_hours_entries", "start_date": "2027-05-08",
                 "definition_identity": {"kind": "exit"}}), rs.QSTATE_STALE),
])
def test_an_unusable_record_collects_nothing_and_holds_a_slot(monkeypatch, content, state):
    queue_with(monkeypatch, exit_definition)
    path = rs.activation_path("s4_extended_hours_entries")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    write_frozen(S2)
    write_frozen(S3)
    r = rs.resolved_queue()[0]
    assert r["state"] == state and r["study"] is None
    assert rs.get_study("s4_extended_hours_entries") is None
    holders = rq.slot_holders()
    assert [h["study_id"] for h in holders] == ["s4_extended_hours_entries"]
    out = rq.activate_due(now=NOW, notifier=_Push())
    assert out["ok"] is False and out["activated"] == []
    assert path.read_text() == content  # never written over
    # Two slots, one held by the bad record: S6 is not built, so nothing else moves.
    assert _rows(out)["s6_sizing"]["state"] == rs.QSTATE_QUEUED


def test_a_record_for_a_study_without_a_definition_is_an_orphan(monkeypatch):
    queue_with(monkeypatch, rs.STUDY_QUEUE[0].definition, rs.STUDY_QUEUE[1].definition)  # S5: None
    path = rs.activation_path("s5_exit_rules")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": "s5_exit_rules", "start_date": "2027-05-08"}))
    states = {r["queued"].study_id: r["state"] for r in rs.resolved_queue()}
    assert states["s5_exit_rules"] == rs.QSTATE_ORPHAN
    assert "s5_exit_rules" in [h["study_id"] for h in rq.slot_holders()]
    assert rs.get_study("s5_exit_rules") is None


def test_a_changed_definition_makes_the_record_stale(monkeypatch):
    queue_with(monkeypatch, exit_definition)
    write_frozen(S3)
    rq.activate_due(now=NOW, notifier=_Push())
    queue_with(monkeypatch, lambda sid: replace(exit_definition(sid), planned_entries=80))
    r = rs.resolved_queue()[0]
    assert r["state"] == rs.QSTATE_STALE and rs.get_study("s4_extended_hours_entries") is None


# ---------------------------------------------------------------------------
# Slots and settling
# ---------------------------------------------------------------------------

def test_two_collecting_studies_fill_both_slots_at_cap_two(cap_two):
    out = rq.activate_due(now=NOW, notifier=_Push())
    assert [h["study_id"] for h in out["holders"]] == ["s2_atr_stop", "s3_entry_rules"]
    assert out["activated"] == [] and out["ok"] is True
    rows = _rows(out)
    # S4 (D2 PR 2) and S6 (D2 S6 PR 2) are built: only the slots and the order hold them back.
    assert rows["s4_extended_hours_entries"]["reason"] == "waiting_for_slot"
    assert rows["s6_sizing"]["reason"].startswith("queued_behind:s4_extended_hours_entries")
    assert "collection_not_built" not in rows["s6_sizing"]["reason"]
    assert rows["s5_exit_rules"]["reason"].startswith("queued_behind:s4_extended_hours_entries")


def test_a_frozen_read_frees_the_slot_but_an_unbuilt_head_holds_the_queue(monkeypatch):
    write_frozen(S3)
    assert [h["study_id"] for h in rq.slot_holders()] == ["s2_atr_stop"]
    assert rq.read_is_frozen(S3) and not rq.read_is_frozen(S2)
    # Strict order: S6 is built, S4 is not -> nothing activates, the slot stays empty.
    queue_with(monkeypatch, None, exit_definition)
    push = _Push()
    out = rq.activate_due(now=NOW, notifier=push)
    assert out["activated"] == [] and push.sent == []
    rows = _rows(out)
    assert rows["s4_extended_hours_entries"]["reason"] == "collection_not_built"
    assert rows["s6_sizing"]["reason"] == "queued_behind:s4_extended_hours_entries"
    assert not rs.activation_path("s6_sizing").exists()
    assert len(out["holders"]) == 1


@pytest.mark.parametrize("damage", ["unparseable", "stale", "pending", "other_study"])
def test_an_unusable_frozen_read_never_frees_a_slot(monkeypatch, cap_two, damage):
    queue_with(monkeypatch, exit_definition)
    path = write_frozen(S3)
    if damage == "unparseable":
        path.write_text("{oops")
    elif damage == "stale":
        write_frozen(S3, start_date="2026-11-02")
    elif damage == "pending":
        write_frozen(S3, read_pending="agreement unavailable")
    else:
        write_frozen(S3, study_id="s2_atr_stop")
    assert not rq.read_is_frozen(S3)
    out = rq.activate_due(now=NOW, notifier=_Push())
    assert out["activated"] == [] and len(out["holders"]) == 2


def test_two_free_slots_activate_two_in_order(monkeypatch, cap_two):
    queue_with(monkeypatch, exit_definition, exit_definition)
    write_frozen(S2)
    write_frozen(S3)
    push = _Push()
    out = rq.activate_due(now=NOW, notifier=push)
    assert out["activated"] == ["s4_extended_hours_entries", "s6_sizing"]
    assert [p[0] for p in push.sent] == ["Rule study s4_extended_hours_entries activated",
                                         "Rule study s6_sizing activated"]
    rows = _rows(out)
    assert rows["s5_exit_rules"]["reason"] == "collection_not_built; waiting_for_slot"
    assert len(rq.slot_holders()) == 2
    # A second pass changes nothing.
    again = rq.activate_due(now=NOW, notifier=push)
    assert again["activated"] == [] and len(push.sent) == 2


def test_waits_for_holds_a_study_until_its_dependency_settles(monkeypatch):
    queue_with(monkeypatch, exit_definition, waits={"s4_extended_hours_entries": ("s2_atr_stop",)})
    write_frozen(S3)
    out = rq.activate_due(now=NOW, notifier=_Push(), store=_Store())
    assert out["activated"] == []
    assert "waiting_for:s2_atr_stop (its read is not frozen" in _rows(out)["s4_extended_hours_entries"]["reason"]
    write_frozen(S2, recommended_arm="B")
    out = rq.activate_due(now=NOW, notifier=_Push(), store=_Store())
    assert out["activated"] == []
    assert "its promotion is still pending" in _rows(out)["s4_extended_hours_entries"]["reason"]
    out = rq.activate_due(now=NOW, notifier=_Push(), store=_Store({"s2_atr_stop": {"status": "applied"}}))
    assert out["activated"] == ["s4_extended_hours_entries"]


def test_settled_with_nothing_to_adopt_and_an_unreadable_promotion_store():
    write_frozen(S2)
    assert rq.is_settled("s2_atr_stop", store=_Store()) == (True, "read frozen, nothing to adopt")
    write_frozen(S2, recommended_arm="C")

    class _Broken:
        def terminal_row(self, sid):
            raise RuntimeError("locked")

    ok, why = rq.is_settled("s2_atr_stop", store=_Broken())
    assert ok is False and "unreadable" in why
    assert rq.is_settled("no_such_study")[0] is False


# ---------------------------------------------------------------------------
# The activation record
# ---------------------------------------------------------------------------

def test_the_record_holds_what_the_audit_needs(monkeypatch):
    from settings import settings

    queue_with(monkeypatch, exit_definition)
    frozen = write_frozen(S3)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.5)
    rq.activate_due(now=NOW, notifier=_Push())
    rec = json.loads(rs.activation_path("s4_extended_hours_entries").read_text())
    assert rec["activated_at"] == NOW.isoformat() and rec["activated_by"] == "scripts/rule_study_queue.py"
    assert rec["start_date"] == "2027-05-08"  # Friday 18:15 ET -> the next ET day
    assert rec["position"] == 1 and rec["registered_on"] == "2026-11-27"
    import hashlib

    assert rec["frozen_reads"] == [{"study_id": "s3_entry_rules", "read_path": str(frozen),
                                    "sha256": hashlib.sha256(frozen.read_bytes()).hexdigest(),
                                    "today_et": "2027-05-07"}]
    assert [h["study_id"] for h in rec["slots"]["held_before"]] == ["s2_atr_stop"]
    assert [h["study_id"] for h in rec["slots"]["held_after"]] == ["s2_atr_stop", "s4_extended_hours_entries"]
    assert rec["controls_in_force"] == {"PAPER_PIPELINE_ATR_STOP_MULTIPLE": 2.5}
    assert rec["definition_identity"] == rs.definition_identity(exit_definition("s4_extended_hours_entries"))
    assert rec["doc_sha256"] and len(rec["doc_sha256"]) == 64
    note = rs.activation_path("s4_extended_hours_entries").with_name(
        "s4_extended_hours_entries_activation_note.md").read_text()
    assert "Collection starts 2027-05-08" in note and "Nothing above is edited" in note


def test_the_start_date_is_the_next_et_day_across_midnight_utc(monkeypatch):
    queue_with(monkeypatch, exit_definition)
    write_frozen(S3)
    # 2027-05-08 02:30 UTC is still Friday 22:30 ET.
    rq.activate_due(now=datetime(2027, 5, 8, 2, 30, tzinfo=timezone.utc), notifier=_Push())
    assert rs.get_study("s4_extended_hours_entries").start_date == date(2027, 5, 8)


def test_record_settings_from_a_definition_are_recorded(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01)
    queue_with(monkeypatch, lambda sid: replace(exit_definition(sid),
                                                extra={"record_settings": ("PAPER_PIPELINE_PROBE_WEIGHT",)}))
    write_frozen(S3)
    rq.activate_due(now=NOW, notifier=_Push())
    rec = json.loads(rs.activation_path("s4_extended_hours_entries").read_text())
    assert rec["controls_in_force"]["PAPER_PIPELINE_PROBE_WEIGHT"] == 0.01


def test_a_lost_race_never_writes_a_second_record(monkeypatch):
    queue_with(monkeypatch, exit_definition)
    write_frozen(S3)
    real = rq._publish_once
    state = {"raced": False}

    def racing(path, text):
        if path.name.endswith("_activation.json") and not state["raced"]:
            state["raced"] = True
            rec = json.loads(text)
            rec["activated_by"] = "the other run"
            real(path, json.dumps(rec))  # another run wins
            return False
        return real(path, text)

    monkeypatch.setattr(rq, "_publish_once", racing)
    push = _Push()
    out = rq.activate_due(now=NOW, notifier=push)
    assert out["activated"] == [] and push.sent == []
    rec = json.loads(rs.activation_path("s4_extended_hours_entries").read_text())
    assert rec["activated_by"] == "the other run"
    assert rs.get_study("s4_extended_hours_entries") is not None  # the winner's record is used


def test_a_failed_write_is_reported_and_nothing_activates(monkeypatch):
    queue_with(monkeypatch, exit_definition)
    write_frozen(S3)

    def boom(path, text):
        raise OSError("disk full")

    monkeypatch.setattr(rq, "_publish_once", boom)
    out = rq.activate_due(now=NOW, notifier=_Push())
    assert out["ok"] is False and "disk full" in out["errors"][0] and out["activated"] == []


def test_over_the_cap_activates_nothing_and_alerts(monkeypatch, cap_two):
    queue_with(monkeypatch, exit_definition, exit_definition)
    write_frozen(S3)
    rq.activate_due(now=NOW, notifier=_Push())  # S4 takes S3's slot
    # A code change makes S3 collect again (its frozen read goes stale).
    write_frozen(S3, start_date="2027-01-04")
    push = _Push()
    out = rq.activate_due(now=NOW, notifier=push)
    assert out["over_cap"] is True and out["ok"] is False and out["activated"] == []
    assert push.sent and push.sent[0][2] == "high"
    assert rs.get_study("s4_extended_hours_entries") is not None  # never deactivated


@pytest.mark.parametrize("dry_run, enabled", [(True, True), (False, False)])
def test_dry_run_and_the_setting_off_write_nothing(monkeypatch, dry_run, enabled):
    from settings import settings

    monkeypatch.setattr(settings, "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED", enabled)
    queue_with(monkeypatch, exit_definition)
    write_frozen(S3)
    push = _Push()
    out = rq.activate_due(now=NOW, dry_run=dry_run, notifier=push)
    assert out["activated"] == [] and push.sent == []
    assert _rows(out)["s4_extended_hours_entries"]["state"] == rq.ROW_WOULD_ACTIVATE
    assert not rs.activation_path("s4_extended_hours_entries").exists()


def test_the_setting_ships_on():
    from settings import Settings

    assert Settings.model_fields["RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED"].default is True
    from shared.env_io import ALLOWED_KEYS
    from settings_keysets import DANGEROUS_KEYS

    assert "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED" in ALLOWED_KEYS
    assert "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED" not in DANGEROUS_KEYS  # paper shadow only


def test_the_step_writes_no_setting(monkeypatch, tmp_path):
    import runtime_flags_writer
    import shared.env_io as env_io
    from settings import settings

    calls = []
    for mod, names in ((runtime_flags_writer, ("write_override", "delete_override")),
                       (env_io, ("write_setting", "write_many", "write_many_atomic"))):
        for name in names:
            if hasattr(mod, name):
                monkeypatch.setattr(mod, name, lambda *a, _n=name, **k: calls.append(_n))
    queue_with(monkeypatch, exit_definition)
    write_frozen(S3)
    before = settings.model_dump()
    out = rq.activate_due(now=NOW, notifier=_Push())
    assert out["activated"] == ["s4_extended_hours_entries"]
    assert calls == [] and settings.model_dump() == before
    files = sorted(p.name for p in (tmp_path / "rule_studies").iterdir())
    assert files == [".queue.lock", "s3_entry_rules_read.json", "s4_extended_hours_entries_activation.json",
                     "s4_extended_hours_entries_activation_note.md"]
    tree = ast.parse((REPO / "execution/rule_study_queue.py").read_text())
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    mods |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not mods & {"runtime_flags_writer", "shared.env_io", "execution.rule_study_promotion",
                       "execution.order_manager"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_status_writes_nothing_and_exit_codes(monkeypatch, capsys, tmp_path):
    cli = importlib.import_module("scripts.rule_study_queue")
    assert cli.main(["--status"]) == 0
    text = capsys.readouterr().out
    assert "2 of 5 held" in text and "s5_exit_rules" in text and "due" in text
    assert "queued_behind" not in text and "waiting_for" not in text  # three free slots, nothing waits (2026-11-30)
    assert "collection_not_built" not in text  # every queued study is built (D2 S5 PR 2)
    assert not (tmp_path / "rule_studies").exists()
    path = rs.activation_path("s6_sizing")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{bad")
    assert cli.main(["--status", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False


# ---------------------------------------------------------------------------
# S4 switched on (study automation D2 PR 2)
# ---------------------------------------------------------------------------

def test_s4_activates_from_the_real_queue_and_its_first_shadow_cycle_collects(tmp_path, cap_two):
    """The registered S4 definition: a free slot activates it (write-once
    record with its definition identity); the resolved study, with the
    record's start date, runs one pre-market shadow cycle that opens arm A
    and a pending B deferral."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from tests.test_rule_shadow_s4_deferral import Env

    write_frozen(S3)  # one slot frees
    out = rq.activate_due(now=NOW, notifier=_Push())
    assert out["activated"] == ["s4_extended_hours_entries"]
    rec = json.loads(rs.activation_path("s4_extended_hours_entries").read_text())
    q = rs.get_queued("s4_extended_hours_entries")
    assert rec["definition_identity"] == rs.definition_identity(q.definition)
    assert rec["start_date"] == "2027-05-08"
    assert "ENTRY_DECISION_LOG_ENABLED" in rec["controls_in_force"]
    st = rs.get_study("s4_extended_hours_entries")
    assert st.kind == rs.KIND_DEFERRAL and st.start_date == date(2027, 5, 8) and rs.is_supported_kind(st)
    assert "s4_extended_hours_entries" in [s.study_id for s in rs.active_studies()]

    et = ZoneInfo("America/New_York")
    at = datetime(2027, 5, 10, 8, 0, tzinfo=et).astimezone(timezone.utc)  # Mon pre-market
    (tmp_path / "db").mkdir()
    env = Env(tmp_path / "db")
    env.entry("AAPL", at, "pre")
    res = env.cycle(at + timedelta(minutes=1), "pre", studies=[st])
    assert res["error"] is None and res["opened"] == 1
    assert list(env.legs(st.study_id).index) == ["A"]
    d = env.deferrals()
    assert len(d) == 1 and d.iloc[0]["status"] == "pending" and d.iloc[0]["target_session_date"] == "2027-05-10"


def test_s4_adopt_never_settles_and_nothing_waits_on_it():
    """An S4 ADOPT is report-only: no terminal promotion row is ever written,
    so ``is_settled`` stays False; harmless because no queued study waits for
    S4, and its slot frees once its read is frozen."""
    write_frozen(S3)
    rq.activate_due(now=NOW, notifier=_Push())
    st = rs.get_study("s4_extended_hours_entries")
    write_frozen(st, recommended_arm="B", results={"B": {"verdict": "ADOPT"}})
    ok, why = rq.is_settled(st.study_id, store=_Store())
    assert ok is False and "still pending" in why
    assert all("s4_extended_hours_entries" not in q.waits_for for q in rs.STUDY_QUEUE)
    assert "s4_extended_hours_entries" not in [h["study_id"] for h in rq.slot_holders()]


# ---------------------------------------------------------------------------
# S6 switched on (study automation D2 S6 PR 2)
# ---------------------------------------------------------------------------

def test_s6_activates_behind_s4_and_its_first_shadow_cycle_collects(tmp_path, monkeypatch, cap_two):
    """The registered S6 definition: with two free slots S4 then S6 activate
    (strict order); S6's record holds the probe weight and floor flag in force
    (its pause and adoption baseline); the resolved study runs one regular
    shadow cycle that opens both legs and a sizing row."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from settings import settings
    from tests.test_rule_shadow_s6_sizing import Env, row

    monkeypatch.setattr(settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", True)
    write_frozen(S2)
    write_frozen(S3)  # both slots free
    out = rq.activate_due(now=NOW, notifier=_Push())
    assert out["activated"] == ["s4_extended_hours_entries", "s6_sizing"]
    rec = json.loads(rs.activation_path("s6_sizing").read_text())
    q = rs.get_queued("s6_sizing")
    assert rec["definition_identity"] == rs.definition_identity(q.definition)
    assert rec["definition_identity"]["reference_equity"] == 100_000.0
    assert rec["start_date"] == "2027-05-08"
    ctl = rec["controls_in_force"]
    assert ctl["PAPER_PIPELINE_PROBE_WEIGHT"] == 0.01 and ctl["PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY"] is True
    st = rs.get_study("s6_sizing")
    assert st.kind == rs.KIND_SIZING and st.start_date == date(2027, 5, 8) and rs.is_supported_kind(st)
    assert st.activation_controls["PAPER_PIPELINE_PROBE_WEIGHT"] == 0.01
    assert rs.pause_reason(st, Env(tmp_path).live) is None
    assert "s5_exit_rules" in _rows(out) and len(rq.slot_holders()) == 2

    et = ZoneInfo("America/New_York")
    decided = datetime(2027, 5, 10, 10, 0, tzinfo=et).astimezone(timezone.utc)  # Mon regular session
    (tmp_path / "db").mkdir()
    env = Env(tmp_path / "db")
    env.entry("AAPL", decided, "regular", weight=0.03, regime=0.8)
    res = env.cycle(decided + timedelta(seconds=30), "regular", rows=[row("AAPL", regime=0.8)],
                    started=decided - timedelta(seconds=30), studies=[st])
    assert res["error"] is None and res["opened"] == 2
    legs = env.legs(st.study_id)
    assert sorted(legs.index) == ["A", "B"]
    sz = env.store.read_sizing(st.study_id)
    assert len(sz) == 1 and sz.iloc[0]["w_a"] == 0.03 and abs(sz.iloc[0]["w_b"] - 0.008) < 1e-12


# ---------------------------------------------------------------------------
# S5 switched on (study automation D2 S5 PR 2)
# ---------------------------------------------------------------------------

#: The day after S4 and S6 activated, once both their reads froze: S5 is the head.
LATER = datetime(2028, 3, 3, 23, 15, tzinfo=timezone.utc)


def _s5_head(monkeypatch, *, k=2.0):
    """S4 and S6 activate (S2's and S3's reads frozen), then their reads
    freeze too: every slot is free and S5 heads the queue. The live ATR
    multiple is ``k``."""
    from settings import settings

    monkeypatch.setattr(rs, "MAX_ACTIVE_STUDIES", 2)  # the cap-2 sequence: S4 and S6 first, then S5
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", k)
    write_frozen(S2)
    write_frozen(S3)
    assert rq.activate_due(now=NOW, notifier=_Push())["activated"] == ["s4_extended_hours_entries", "s6_sizing"]
    write_frozen(rs.get_study("s4_extended_hours_entries"))
    write_frozen(rs.get_study("s6_sizing"))
    assert rq.slot_holders() == []


def test_s5_is_reported_queued_behind_s4_at_cap_two(cap_two):
    rows = {r["study_id"]: r for r in rq.plan()["rows"]}
    assert rows["s5_exit_rules"]["state"] == rs.QSTATE_QUEUED
    assert rows["s5_exit_rules"]["reason"] == "queued_behind:s4_extended_hours_entries"


@pytest.mark.parametrize("s2_state,terminal,settled", [
    ("not_frozen", None, False),
    ("adopt_pending", None, False),
    ("nothing_to_adopt", None, True),
    ("adopt_pending", "applied", True),
    ("adopt_pending", "rolled_back", True),
    ("adopt_pending", "expired", True),
])
def test_a_waits_for_s2_dependency_settles_in_each_state(monkeypatch, s2_state, terminal, settled):
    _s5_head(monkeypatch)
    # No registered study waits for another since 2026-11-30, so the waits_for mechanism is exercised
    # with S5 given its old dependency on S2 (the mechanism is kept; see also
    # test_waits_for_holds_a_study_until_its_dependency_settles).
    monkeypatch.setattr(rs, "STUDY_QUEUE", tuple(
        replace(q, waits_for=("s2_atr_stop",)) if q.study_id == "s5_exit_rules" else q for q in rs.STUDY_QUEUE))
    path = Path(__import__("execution.rule_study_read", fromlist=["x"]).frozen_read_path(S2))
    if s2_state == "not_frozen":
        path.unlink()
    elif s2_state == "adopt_pending":
        write_frozen(S2, recommended_arm="B")
    store = _Store({"s2_atr_stop": {"id": 7, "status": terminal}} if terminal else {})
    out = rq.activate_due(now=LATER, notifier=_Push(), store=store)
    row = _rows(out)["s5_exit_rules"]
    if settled:
        assert out["activated"] == ["s5_exit_rules"] and row["state"] == rq.ROW_ACTIVATED_NOW
    else:
        assert out["activated"] == [] and not rs.activation_path("s5_exit_rules").exists()
        assert row["reason"].startswith("waiting_for:s2_atr_stop (")
        assert ("its read is not frozen" if s2_state == "not_frozen" else "its promotion is still pending") \
            in row["reason"]


def test_s5_activates_at_the_live_multiple_and_its_legs_open_at_it(tmp_path, monkeypatch):
    """Operator answer 1: the live multiple in force at activation (2.0 here,
    not the registration's 2.5) is recorded, every resolved arm takes it, and
    the first shadow cycle opens all three legs at it."""
    from tests.test_rule_shadow_s5_exit_rules import ENTRY, SHADOW, Env, _live, row

    _s5_head(monkeypatch, k=2.0)
    out = rq.activate_due(now=LATER, notifier=_Push())
    assert out["activated"] == ["s5_exit_rules"]
    rec = json.loads(rs.activation_path("s5_exit_rules").read_text())
    q = rs.get_queued("s5_exit_rules")
    assert rec["definition_identity"] == rs.definition_identity(q.definition)
    assert rec["definition_identity"]["arms"] == {"A": 2.5, "B": 2.5, "C": 2.5}  # nominal: the identity
    assert rec["controls_in_force"]["PAPER_PIPELINE_ATR_STOP_MULTIPLE"] == 2.0
    assert "k_act" not in rec  # k_act IS the recorded control value, nothing new is written
    st = rs.get_study("s5_exit_rules")
    assert st.kind == rs.KIND_EXIT_RULES and st.start_date == date(2028, 3, 4) and rs.is_supported_kind(st)
    assert dict(st.arms) == {"A": 2.0, "B": 2.0, "C": 2.0}
    assert st.activation_controls["PAPER_PIPELINE_ATR_STOP_MULTIPLE"] == 2.0
    assert rs.pause_reason(st, _live(mult=2.0)) is None
    assert rs.pause_reason(st, _live(mult=2.5)).startswith("control_setting_changed")
    assert len(rq.slot_holders()) == 1
    # The draft note carries k_act too (written before any data).
    note = rs.activation_path("s5_exit_rules").with_name("s5_exit_rules_activation_note.md").read_text()
    assert "`PAPER_PIPELINE_ATR_STOP_MULTIPLE` = 2.0" in note

    st = replace(st, start_date=date(2026, 12, 1))  # the collection fixture's calendar
    (tmp_path / "db").mkdir()
    env = Env(tmp_path / "db", live=_live(mult=2.0))
    env.entry("AAPL", ENTRY)
    res = env.cycle(SHADOW, rows=[row("AAPL")], studies=[st])
    assert res["studies"][st.study_id]["opened"] == 3
    legs = env.legs(st.study_id)
    assert sorted(legs.index) == ["A", "B", "C"] and set(legs["atr_multiple"]) == {2.0}


@pytest.mark.parametrize("bad", [0, 0.0, -1.0, None, float("nan"), True])
def test_control_unavailable_holds_s5_while_the_live_multiple_is_unusable(monkeypatch, bad):
    """Operator answer N4: never activated with nothing to take. Any usable
    value is taken (there is no "differs from 2.5" hold)."""
    from settings import settings

    _s5_head(monkeypatch)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", bad)
    out = rq.activate_due(now=LATER, notifier=_Push())
    row = _rows(out)["s5_exit_rules"]
    assert out["activated"] == [] and row["state"] == rs.QSTATE_QUEUED
    assert row["reason"] == f"control_unavailable:PAPER_PIPELINE_ATR_STOP_MULTIPLE={bad!r}"
    assert not rs.activation_path("s5_exit_rules").exists()
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 3.5)
    assert rq.activate_due(now=LATER, notifier=_Push())["activated"] == ["s5_exit_rules"]
    assert dict(rs.get_study("s5_exit_rules").arms) == {"A": 3.5, "B": 3.5, "C": 3.5}


def test_control_unavailable_is_for_the_exit_rules_kind_only(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0)
    out = rq.activate_due(now=NOW, notifier=_Push())
    # S4 (deferral) and S6 (sizing) are due: their own pauses handle the multiple. S5 is held.
    assert out["activated"] == ["s4_extended_hours_entries", "s6_sizing"]
    assert "control_unavailable" not in (_rows(out)["s6_sizing"]["reason"] or "")
    assert _rows(out)["s5_exit_rules"]["reason"].startswith("control_unavailable:")
    assert rq._control_unavailable(rs.get_queued("s6_sizing"), settings) is None
    assert rq._control_unavailable(rs.get_queued("s5_exit_rules"), settings).startswith("control_unavailable:")


def test_the_activation_record_with_an_unusable_multiple_is_unreadable_not_guessed(monkeypatch):
    """A hand-made record whose recorded multiple is unusable (the queue
    never writes one): the entry holds a slot and collects nothing."""
    _s5_head(monkeypatch)
    rq.activate_due(now=LATER, notifier=_Push())
    path = rs.activation_path("s5_exit_rules")
    rec = json.loads(path.read_text())
    rec["controls_in_force"]["PAPER_PIPELINE_ATR_STOP_MULTIPLE"] = 0.0
    path.write_text(json.dumps(rec))
    r = next(e for e in rs.resolved_queue() if e["queued"].study_id == "s5_exit_rules")
    assert r["state"] == rs.QSTATE_UNREADABLE and "unusable" in r["reason"]
    assert rs.get_study("s5_exit_rules") is None
    assert "s5_exit_rules" in [h["study_id"] for h in rq.slot_holders()]
