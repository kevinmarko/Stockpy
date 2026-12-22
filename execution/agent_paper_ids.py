"""Strategy-id convention for the agent paper test (study A1; stdlib only).

The test runs two arms on their own paper ledger
(``execution/paper_agent_ledger.py``): ``agent/picks`` (the AI agent's picks)
and ``agent/twin`` (the no-agent control). The paper stores check these ids to
keep the arms off every other ledger, and everything else off theirs.

Like ``execution/lab_sleeve_ids.py`` this leaf has no project imports.
"""
from __future__ import annotations

from typing import Any

PREFIX = "agent/"
PICKS = "agent/picks"
TWIN = "agent/twin"
ARMS = (PICKS, TWIN)


def is_agent_paper_id(s: Any) -> bool:
    """True for any id that starts with ``agent/`` (case-insensitive,
    surrounding spaces ignored). Deliberately broad: anything that LOOKS like
    an agent-test id is kept off the other ledgers."""
    if not isinstance(s, str):
        return False
    return s.strip().lower().startswith(PREFIX)
