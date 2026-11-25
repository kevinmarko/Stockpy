"""Strategy-id convention for the paper-lab sleeves (stdlib only).

The paper lab (``docs/experiments/lab_README.md``) runs each pre-registered
arm as a basket sleeve with ``strategy_id`` ``"lab/<group>/<arm>"``, for
example ``lab/l1_momentum/managed`` or ``lab/control/equal_weight``.

Lab sleeves trade a SEPARATE paper ledger (``execution/paper_lab_ledger.py``:
its own database file and its own cash), never the main FMP paper account.
The ids are what the two stores check to keep that true:

* the main ``PaperAccountStore`` rejects every ``lab/`` id, so a lab step
  wired to the main database by mistake cannot spend main cash;
* the lab store (``ledger="lab"``) accepts ONLY ``lab/`` ids, so main_pipeline
  or another sleeve wired to the lab database cannot spend lab cash;
* ``PaperAccountStore._bridge_exclusion_reason`` refuses ``lab/`` ids, so a lab
  trade never reaches ``transactions_store`` (Kelly).

Like ``execution/module_sleeve_ids.py`` this leaf has no project imports, so
the paper store, the API and the freeze tooling can all use it without import
cycles.
"""
from __future__ import annotations

import re
from typing import Any

LAB_PREFIX = "lab/"

#: Same width as the other sleeve ids (paper columns are String(100); the
#: never-written transactions column is String(50)).
MAX_LAB_ID_LEN = 50

_PART_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def lab_sleeve_id(group: str, arm: str) -> str:
    """``"lab/<group>/<arm>"``. Raises ValueError for a part that is not a
    lower-case identifier, or an id longer than :data:`MAX_LAB_ID_LEN`."""
    for name, part in (("group", group), ("arm", arm)):
        if not isinstance(part, str) or not _PART_RE.fullmatch(part):
            raise ValueError(f"invalid lab {name} {part!r}: lower-case identifier required")
    sid = f"{LAB_PREFIX}{group}/{arm}"
    if len(sid) > MAX_LAB_ID_LEN:
        raise ValueError(f"lab sleeve id {sid!r} is longer than {MAX_LAB_ID_LEN} characters")
    return sid


def is_lab_strategy(strategy_id: Any) -> bool:
    """True for any id that starts with ``lab/`` (case-insensitive, surrounding
    spaces ignored). Deliberately broad: anything that LOOKS like a lab id is
    treated as one, so a malformed lab id is still kept off the main ledger."""
    if not isinstance(strategy_id, str):
        return False
    return strategy_id.strip().lower().startswith(LAB_PREFIX)
