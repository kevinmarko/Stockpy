"""S3 as registered before amendment 8 (the no-caps re-base, 2026-11-25).

The rule-arm sleeve runner tests were written against S3's earlier arms
(arm A = the live control with a sector cap of 2; B sector cap off; C, F and G
sector cap 2 plus one change; start 2026-11-24, no re-base instant). They test
the runner's mechanics (seeding, sector and daily caps, voids, capacity rows),
which do not depend on which arm letter carries which rule, so they keep that
registry entry as a pinned fixture rather than being recalibrated.

:func:`pin_pre_rebase_s3` swaps it into ``execution.rule_studies.RULE_STUDIES``
(``get_study`` / ``active_studies`` read it at call time). The registered
amendment-8 arms and the re-base itself are pinned in
``tests/test_rule_studies.py`` and ``tests/test_s3_no_caps_rebase.py``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date

from execution.rule_studies import EntryArmProfile as _P
from execution.rule_studies import get_study

PRE_REBASE_PROFILES = {
    "A": _P(None, 2, None, 0.25, False),     # the control as deployed 2026-11-24
    "B": _P(None, None, None, 0.25, False),  # sector cap off
    "C": _P(None, 2, 0.10, 0.25, False),     # run-up cap 0.10 back on
    "D": _P(None, 2, None, 0.50, False),     # regime floor 0.50
    "E": _P(None, 2, None, 1.00, False),     # no regime sizing
    "F": _P(None, 2, None, 0.25, True),      # regime veto applied
    "G": _P(3, 2, None, 0.25, False),        # daily cap 3 back on
}

PRE_REBASE_S3 = replace(
    get_study("s3_entry_rules"), start_date=date(2026, 11, 24), rebased_at=None,
    entry_profiles=PRE_REBASE_PROFILES,
    # Arms A-G only: arm H (the earnings blackout) was added with amendment 8.
    arms={a: 2.5 for a in PRE_REBASE_PROFILES},
)


def pin_pre_rebase_s3(monkeypatch) -> None:
    """Register :data:`PRE_REBASE_S3` in place of the real S3 for one test."""
    import execution.rule_studies as rs

    monkeypatch.setattr(rs, "RULE_STUDIES", tuple(
        PRE_REBASE_S3 if s.study_id == PRE_REBASE_S3.study_id else s for s in rs.RULE_STUDIES))
