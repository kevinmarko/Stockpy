"""Strategy-id convention for the paper signal-module sleeves (stdlib only).

``execution/module_sleeves.py`` paper-trades every registered ``SignalModule``
(``signals/registry.py::global_registry``) as its own long-only sleeve in the
main FMP paper account, plus one random-pick control sleeve. Each sleeve's
``strategy_id`` is ``"module/<module name>"``; the control is
``"module/control_random"``.

Like ``execution/forward_test_ids.py`` this leaf has no project imports, so
the paper store, the main pipeline's order path and the freeze tooling can
tell a sleeve apart without import cycles. Module-sleeve trades are kept OUT
of main_pipeline's inputs: they are never bridged into ``transactions_store``
(Kelly sizing, the scoring Edge Ratio), never count toward the feature
freeze, and never enter main_pipeline's risk context.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Optional

from execution.forward_test_ids import is_forward_test_strategy
from execution.rule_arm_ids import is_rule_arm_strategy

MODULE_SLEEVE_PREFIX = "module/"
#: The control sleeve's module name: random picks from the same universe.
CONTROL_MODULE = "control_random"
CONTROL_SLEEVE_ID = MODULE_SLEEVE_PREFIX + CONTROL_MODULE

#: Same width as the forward-test sleeve ids (paper columns are String(100),
#: the never-written transactions column String(50)).
MAX_MODULE_SLEEVE_ID_LEN = 50

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def module_sleeve_id(module: str) -> str:
    """``"module/<module>"``. Raises ValueError for a name that is not a
    lower-case identifier or makes the id longer than the column."""
    if not isinstance(module, str) or not _NAME_RE.fullmatch(module):
        raise ValueError(f"invalid signal module name {module!r}")
    sid = MODULE_SLEEVE_PREFIX + module
    if len(sid) > MAX_MODULE_SLEEVE_ID_LEN:
        raise ValueError(f"module sleeve id too long: {sid!r}")
    return sid


def module_of(strategy_id: Optional[str]) -> Optional[str]:
    """The module name of a module-sleeve ``strategy_id``, else None. Never raises."""
    if not isinstance(strategy_id, str) or not strategy_id.startswith(MODULE_SLEEVE_PREFIX):
        return None
    name = strategy_id[len(MODULE_SLEEVE_PREFIX):]
    return name if _NAME_RE.fullmatch(name) else None


def is_module_sleeve_strategy(strategy_id: Optional[str]) -> bool:
    """True when ``strategy_id`` is a signal-module sleeve (control included)."""
    return module_of(strategy_id) is not None


def is_paper_sleeve_strategy(strategy_id: Optional[str]) -> bool:
    """True for any paper sleeve sharing the account with main_pipeline: a
    forward-test sleeve, a signal-module sleeve or an A/B/C rule-study arm
    (``execution/rule_arm_ids.py``). Never raises."""
    return (
        is_forward_test_strategy(strategy_id)
        or is_module_sleeve_strategy(strategy_id)
        or is_rule_arm_strategy(strategy_id)
    )


def main_pipeline_risk_positions(positions: Iterable[Any]) -> List[Any]:
    """The positions main_pipeline's ``RiskContext.open_positions`` sees: every
    open paper position except the paper sleeves' (forward-test, signal-module
    and rule-arm; :func:`is_paper_sleeve_strategy`). Manual, hedge and untagged
    positions stay in, as before. The one filter ``main_orchestrator`` uses,
    pinned by ``tests/test_paper_track_record_integrity_e2e.py``. Never raises
    on a position without a ``strategy_id`` (it is kept)."""
    return [p for p in positions if not is_paper_sleeve_strategy(getattr(p, "strategy_id", None))]
