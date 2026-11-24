"""Registered, outcome-blind voids of rule-arm sleeve entries (S3 Stage 2).

A leaf module (stdlib only) so ``execution/rule_arm_sleeves.py`` (which sells
a voided position) and ``execution/rule_study_read.py`` (which leaves voided
entries out of the sleeve read) share one list without heavy imports.

An entry is voided only for a defect in how it was decided, never for how it
turned out: each one is listed with the defect before its outcome is looked
at, and the runner sells a still-open voided position in full at its next
cycle regardless of P&L (close reason :data:`VOIDED_CLOSE_REASON`).

2026-11-24 (ET session): under the pre-fix seeding only sleeve A counted
main_pipeline's pre-study book in its sector cap, so sleeves C, F and G (which
keep A's sector cap of 2) bought CBOE, RNR and CVX, names live and A skipped at
``sector_cap`` because main_pipeline's pre-study names filled those sectors.
Those buys came from the seeding bug, not from the arms' rules.
"""
from __future__ import annotations

from typing import Any, FrozenSet, Tuple

#: ``paper_closed_trades.close_reason`` of a voided entry's sell. The column
#: is String(20) and the store's vocabulary guard
#: (``^[a-z][a-z0-9_]{0,19}$``) replaces a longer value with ``flatten``.
VOIDED_CLOSE_REASON = "voided_pre_fix_seed"

#: ``(study_id, arm, SYMBOL, entry ET session "YYYY-MM-DD")``. A position
#: matches only when all four do: the same symbol entered by another arm or
#: in another session is not voided.
VOIDED_SLEEVE_ENTRIES: FrozenSet[Tuple[str, str, str, str]] = frozenset(
    ("s3_entry_rules", arm, sym, "2026-11-24")
    for arm in ("C", "F", "G")
    for sym in ("CBOE", "RNR", "CVX")
)


def is_voided_entry(study_id: Any, arm: Any, symbol: Any, entry_session: Any) -> bool:
    """Whether the sleeve entry ``(study_id, arm, symbol)`` opened in ET
    session ``entry_session`` (a ``date`` or ``"YYYY-MM-DD"``) is voided.
    An unknown session (None) is never voided. Never raises."""
    if entry_session is None:
        return False
    try:
        sess = entry_session.isoformat() if hasattr(entry_session, "isoformat") else str(entry_session)
        key = (str(study_id), str(arm), str(symbol or "").strip().upper(), sess[:10])
    except Exception:  # noqa: BLE001 -- unreadable: not voided
        return False
    return key in VOIDED_SLEEVE_ENTRIES
