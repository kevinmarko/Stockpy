"""execution/lab_registry.py copies the paper-lab docs; these guards keep it so.

Plan: .claude/paper_lab_registry_implementation_plan.md. The docs
(docs/experiments/lab_README.md and l<N>_*.md) are the pre-registration; the
registry may only mirror them. Doc text is compared with whitespace collapsed
(the docs wrap lines mid-sentence) and markdown emphasis removed.
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest

from execution import lab_registry as lr
from execution.lab_sleeve_ids import lab_sleeve_id

REPO = Path(__file__).resolve().parent.parent
EXP = REPO / "docs" / "experiments"
_ID_RE = re.compile(r"lab/[a-z][a-z0-9_]*/[a-z][a-z0-9_]*")


#: Studies whose primary control is another study's arm (lab_README, 2026-12-23, L17 item 4).
CROSS_GROUP_CONTROLS = {"L17": ("lab/l5_short_term_reversal/losers",)}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("**", "")).strip()


def _doc(path: str) -> str:
    return (REPO / path).read_text(encoding="utf-8")


def _study_docs():
    return sorted(EXP.glob("l[0-9]*_*.md"))


def test_every_lab_study_doc_has_a_registry_entry():
    """Adding docs/experiments/l<N>_*.md without registering it fails here: add a
    LabStudy to execution/lab_registry.py::LAB_STUDIES (Experiments then lists it)."""
    registered = {Path(s.doc_path).name for s in lr.LAB_STUDIES}
    docs = {p.name for p in _study_docs()}
    assert docs, "no lab study docs found"
    missing = sorted(docs - registered)
    assert not missing, (
        f"{missing} have no entry in execution/lab_registry.py::LAB_STUDIES; add one so the "
        "Experiments screen lists the study before it trades")
    assert not sorted(registered - docs), "a registry entry points at a doc that does not exist"


@pytest.mark.parametrize("study", lr.LAB_STUDIES, ids=lambda s: s.study_id)
def test_study_header_and_status_match_its_doc(study):
    text = _doc(study.doc_path)
    assert text.splitlines()[0] == f"# {study.study_id}: {study.title}"
    status_line = _norm(text[: 600])
    if study.status == lr.STATUS_PROPOSED:
        assert f"proposed {study.registered_on}, not registered" in status_line
    else:
        assert f"registered {study.registered_on}" in status_line
    if study.status == lr.STATUS_BACKTEST_ONLY:
        assert "Backtest only" in status_line and study.arms == ()


@pytest.mark.parametrize("study", lr.LAB_STUDIES, ids=lambda s: s.study_id)
def test_registered_text_appears_verbatim_in_the_doc(study):
    """Every string the registry carries for a study is the doc's own wording."""
    body = _norm(_doc(study.doc_path))
    for name in ("paper_condition", "needs_operator_ok"):
        v = getattr(study, name)
        if v is not None:
            assert _norm(v) in body, f"{study.study_id}.{name} is not stated in {study.doc_path}: {v!r}"
    if study.planned_n is not None:
        assert f"Planned n: {_norm(study.planned_n)}" in body
    if study.fidelity_read:
        assert f"Fidelity read: {study.fidelity_read}" in body
    if study.edge_read:
        assert f"Edge read: {study.edge_read}" in body
    if study.planned_start and study.planned_start != "2027-01-04":
        assert f"Planned start {study.planned_start}" in body


@pytest.mark.parametrize("study", [s for s in lr.LAB_STUDIES if s.arms], ids=lambda s: s.study_id)
def test_sleeve_ids_are_valid_and_stated_by_the_doc(study):
    text = _doc(study.doc_path)
    for a in study.arms:
        sid = lab_sleeve_id(study.group, a.arm)
        assert sid in text, f"{sid} is not stated in {study.doc_path}"
    assert study.primary_control in study.sleeve_ids() or study.primary_control in {
        c.sleeve_id for c in lr.SHARED_CONTROLS} | set(CROSS_GROUP_CONTROLS.get(study.study_id, ()))
    roles = {a.role for a in study.arms}
    assert lr.ROLE_TREATMENT in roles


def test_every_sleeve_id_a_study_doc_states_is_registered():
    known = {p.sleeve_id for p in lr.planned_sleeves()}
    for path in _study_docs():
        for sid in set(_ID_RE.findall(path.read_text(encoding="utf-8"))):
            assert sid in known, f"{path.name} states {sid}, which execution/lab_registry.py does not register"


def test_shared_controls_match_the_code_and_the_docs_that_use_them():
    from validation import lab_books, lab_price_books

    assert lr.RANDOM_CONTROL_SLEEVE_ID == lab_books.CONTROL_SLEEVE_ID
    assert lr.EQUAL_WEIGHT_SLEEVE_ID == lab_price_books.EQUAL_WEIGHT_SLEEVE_ID
    by_id = {s.study_id: s for s in lr.LAB_STUDIES}
    for c in lr.SHARED_CONTROLS:
        for sid in c.primary_for:
            assert by_id[sid].primary_control == c.sleeve_id
        for sid in set(c.primary_for) | set(c.secondary_for):
            assert c.sleeve_id in _doc(by_id[sid].doc_path), f"{sid}'s doc does not mention {c.sleeve_id}"


@pytest.mark.parametrize("study_id", ["L11", "L12", "L13", "L14", "L15", "L16", "L17", "L18", "L19", "L20"])
def test_later_groups_are_listed_by_the_shared_controls_their_docs_read_against(study_id):
    """Batch review 27 br004: L11's primary d_t reads against the equal-weight
    book, and L11-L13 each pre-register comparisons against both shared
    controls, but the controls' lists (the Experiments screen's "used by")
    missed them. A plain "the doc mentions it" check is too broad for the older
    groups: L1, L3 and L4 name the equal-weight book only for guard B, the
    lab-wide lottery check, and L4's doc rules the random control out."""
    by_id = {c.sleeve_id: set(c.primary_for) | set(c.secondary_for) for c in lr.SHARED_CONTROLS}
    doc = _doc(next(s for s in lr.LAB_STUDIES if s.study_id == study_id).doc_path)
    for control in (lr.EQUAL_WEIGHT_SLEEVE_ID, lr.RANDOM_CONTROL_SLEEVE_ID):
        assert control in doc
        assert study_id in by_id[control], f"{control} does not list {study_id}"


def test_planned_sleeves_match_the_lab_readme_cash_table():
    """lab_README's cash table counts 16 arms that could get paper cash (15 until L17, 2026-12-23);
    L9 gets none."""
    planned = lr.planned_sleeves()
    assert len(planned) == 16
    assert "**16 arms**" in _doc(lr.LAB_README)
    assert not [p for p in planned if p.study_id == "L9"]
    assert len({p.sleeve_id for p in planned}) == len(planned)
    eq = next(p for p in planned if p.sleeve_id == lr.EQUAL_WEIGHT_SLEEVE_ID)
    assert eq.group == "control" and eq.role == lr.ROLE_CONTROL and "L5" in eq.used_by


@pytest.mark.parametrize("study", [s for s in lr.LAB_STUDIES if s.arms], ids=lambda s: s.study_id)
def test_paper_condition_requires_the_primary_control_to_pass(study):
    """lab_README rule 4: a group whose control fails does not paper trade
    (settled for L5, L6 and L8 by the 2026-11-27 "six places" note). A study read
    against its own arm says "both arms"; one read against a shared control names it."""
    own_control = any(a.role == lr.ROLE_CONTROL for a in study.arms)
    cond = study.paper_condition or ""
    if "gate" not in cond:
        # L2's file gives only its later start; rule 4 governs it. (L4 states "both
        # arms" since its registration on 2026-11-30.)
        assert study.study_id == "L2", (study.study_id, cond)
        return
    if own_control:
        assert "both arms pass the gate" in cond, (study.study_id, cond)
    else:
        assert study.primary_control in cond and "both pass the gate" in cond, (study.study_id, cond)
        assert lr.RANDOM_CONTROL_SLEEVE_ID not in cond


def test_a_cross_group_control_is_a_real_arm_of_another_study():
    for study_id, controls in CROSS_GROUP_CONTROLS.items():
        st = next(s for s in lr.LAB_STUDIES if s.study_id == study_id)
        assert (st.primary_control,) == controls
        owner = lr.study_for_sleeve(st.primary_control)
        assert owner is not None and owner.study_id != study_id


def test_dates_move_rule_is_lab_readme_text():
    assert _norm(lr.DATES_MOVE_RULE) in _norm(_doc(lr.LAB_README))


def test_study_for_sleeve_and_next_read():
    assert lr.study_for_sleeve("lab/l1_momentum/managed").study_id == "L1"
    assert lr.study_for_sleeve(lr.EQUAL_WEIGHT_SLEEVE_ID) is None
    assert lr.study_for_sleeve("lab/nope/x") is None
    p = next(x for x in lr.planned_sleeves() if x.sleeve_id == "lab/l1_momentum/managed")
    assert p.primary_control == "lab/l1_momentum/raw"
    assert lr.next_read(p, date(2026, 12, 1)) == ("2027-02-26", "fidelity read")
    assert lr.next_read(p, date(2027, 2, 27)) == ("2027-11-30", "edge read")
    assert lr.next_read(p, date(2027, 12, 1)) is None
    raw = next(x for x in lr.planned_sleeves() if x.sleeve_id == "lab/l1_momentum/raw")
    assert raw.primary_control is None  # this row is the control


def test_l7_and_l8_start_at_the_first_fill_after_their_read_freezes():
    # Operator decision 3, 2026-11-30: no planned date; the start and the reads are
    # set when eligibility decides the group, from the actual start.
    for sid in ("L7", "L8"):
        st = next(s for s in lr.LAB_STUDIES if s.study_id == sid)
        assert st.start_rule == lr.START_AFTER_FREEZE_RULE
        assert (st.planned_start, st.fidelity_read, st.edge_read) == (None, None, None)
        assert _norm(lr.START_AFTER_FREEZE_RULE) in _norm(_doc(st.doc_path)), st.doc_path
    for st in lr.LAB_STUDIES:
        if st.study_id not in ("L7", "L8"):
            assert st.start_rule is None, st.study_id
    p = next(x for x in lr.planned_sleeves() if x.sleeve_id == "lab/l8_value/cheap")
    assert p.start_rule == lr.START_AFTER_FREEZE_RULE and p.planned_start is None
    # The dates-move rule from the actual start: the registered 2027-01-04 / 2027-04-01 / 2028-01-03.
    assert lr.reads_from_start(date(2027, 1, 4)) == ("2027-04-01", "2028-01-03")
    assert lr.reads_from_start(date(2026, 12, 3)) == ("2027-02-28", "2027-12-02")


def test_registry_is_a_stdlib_leaf():
    import ast

    tree = ast.parse((REPO / "execution" / "lab_registry.py").read_text(encoding="utf-8"))
    roots = {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    roots |= {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert roots <= {"__future__", "dataclasses", "datetime", "typing"}


def test_l3_reads_count_from_its_first_fill_per_the_2026_11_30_amendment():
    """Operator, 2026-11-30 (l3_quality.md and lab_README.md dated notes): L3's
    fidelity and edge reads count from its first paper fill. It rebalances
    quarterly, so the first fill is 2027-01-04 and the registered 2027-04-01 /
    2028-01-03 reads are restored. L1, L5 and L6 (first fills 12-01, and 12-07
    for weekly L5) keep 2027-02-26 / 2027-11-30."""
    by_id = {s.study_id: s for s in lr.LAB_STUDIES}
    l3 = by_id["L3"]
    assert (l3.planned_start, l3.fidelity_read, l3.edge_read) == ("2026-12-01", "2027-04-01", "2028-01-03")
    assert lr._L3_FIRST_FILL == "2027-01-04"
    for sid in ("L1", "L5", "L6"):
        st = by_id[sid]
        assert (st.planned_start, st.fidelity_read, st.edge_read) == ("2026-12-01", "2027-02-26", "2027-11-30")
    q = next(x for x in lr.planned_sleeves() if x.sleeve_id == "lab/l3_quality/quality")
    assert lr.next_read(q, date(2026, 12, 1)) == ("2027-04-01", "fidelity read")
    assert lr.next_read(q, date(2027, 4, 2)) == ("2028-01-03", "edge read")
    text = _norm(_doc(l3.doc_path))
    assert "count from its first paper fill" in text and "2027-01-04" in text
    readme = _norm(_doc(lr.LAB_README))
    assert "L3's fidelity and edge reads count from its first paper fill" in readme
    assert "L5's first weekly fill is 2026-12-07" in readme
