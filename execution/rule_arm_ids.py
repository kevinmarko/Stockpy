"""Strategy-id convention for the A/B/C exit-rule study arms (stdlib only).

A rule study (``execution/rule_studies.py``) paper-trades extra arms of one
exit rule beside ``main_pipeline`` (arm A, the control). Each arm's
``strategy_id`` is ``"rulearm/<study>/<arm>"`` (e.g. ``rulearm/s2_atr_stop/B``)
and its orders carry ``experiment_arm = "<study>:<arm>"``.

Like ``execution/module_sleeve_ids.py`` this leaf has no project imports, so
the paper store, the order path and the freeze tooling can tell an arm apart
without import cycles. Rule-arm trades are kept OUT of main_pipeline's inputs:
never bridged into ``transactions_store`` (Kelly), never counted toward the
feature freeze, never part of main_pipeline's risk context.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

RULE_ARM_PREFIX = "rulearm/"

#: Same width as the other sleeve ids (the never-written transactions column
#: is String(50)).
MAX_RULE_ARM_ID_LEN = 50

_STUDY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_ARM_RE = re.compile(r"^[A-Z]$")


def _validate(study: object, arm: object) -> None:
    if not isinstance(study, str) or not _STUDY_RE.fullmatch(study):
        raise ValueError(f"invalid rule study name {study!r}")
    if not isinstance(arm, str) or not _ARM_RE.fullmatch(arm):
        raise ValueError(f"invalid rule arm {arm!r}")


def rule_arm_id(study: str, arm: str) -> str:
    """``"rulearm/<study>/<arm>"``. Raises ValueError for an invalid study or
    arm name, or an id longer than the column."""
    _validate(study, arm)
    sid = f"{RULE_ARM_PREFIX}{study}/{arm}"
    if len(sid) > MAX_RULE_ARM_ID_LEN:
        raise ValueError(f"rule arm id too long: {sid!r}")
    return sid


def parse_rule_arm_id(strategy_id: Optional[str]) -> Optional[Tuple[str, str]]:
    """``(study, arm)`` of a rule-arm ``strategy_id``, else None. Never raises."""
    if not isinstance(strategy_id, str) or not strategy_id.startswith(RULE_ARM_PREFIX):
        return None
    parts = strategy_id[len(RULE_ARM_PREFIX):].split("/")
    if len(parts) != 2:
        return None
    study, arm = parts
    if not _STUDY_RE.fullmatch(study) or not _ARM_RE.fullmatch(arm):
        return None
    if len(strategy_id) > MAX_RULE_ARM_ID_LEN:
        return None
    return study, arm


def is_rule_arm_strategy(strategy_id: Optional[str]) -> bool:
    """True when ``strategy_id`` is a valid rule-arm id. Never raises."""
    return parse_rule_arm_id(strategy_id) is not None


def experiment_arm_tag(study: str, arm: str) -> str:
    """``"<study>:<arm>"``, the ``experiment_arm`` value of an arm's orders."""
    _validate(study, arm)
    return f"{study}:{arm}"
