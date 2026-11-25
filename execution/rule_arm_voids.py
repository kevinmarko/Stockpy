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
Those buys came from the seeding bug, not from the arms' rules. The fix
deployed after that session's close, so only an entry made before
:data:`VOIDED_ENTRY_CUTOFF_UTC` (16:00 ET) can match: a later re-buy of the
same name is never voided.

2026-11-25, S3 amendment 8 (the no-caps re-base): S3's arms were re-defined
(arm A has no entry caps; each other arm puts ONE rule back) and the study
restarts at :data:`S3_REBASE_CUTOFF_UTC` (``RuleStudy.rebased_at``). Every S3
sleeve entry made before it -- any arm, any symbol -- was made under the old
arm definitions and is voided (close reason :data:`VOIDED_REBASE_CLOSE_REASON`),
by a rule written before any of those outcomes was read
(:func:`is_rebase_voided`; the runner and the sleeve read apply it from the
study's ``rebased_at``).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, FrozenSet, Mapping, Optional, Tuple

#: ``paper_closed_trades.close_reason`` of a voided entry's sell. The column
#: is String(20) and the store's vocabulary guard
#: (``^[a-z][a-z0-9_]{0,19}$``) replaces a longer value with ``flatten``.
VOIDED_CLOSE_REASON = "voided_pre_fix_seed"

#: ``close_reason`` of an entry voided by a study re-base (``RuleStudy.rebased_at``).
VOIDED_REBASE_CLOSE_REASON = "voided_rebase"

#: Every close reason a voided entry's sell carries.
VOIDED_CLOSE_REASONS: FrozenSet[str] = frozenset({VOIDED_CLOSE_REASON, VOIDED_REBASE_CLOSE_REASON})

#: S3 amendment 8: the instant (UTC) the re-based S3 starts, inside ET session
#: 2026-11-25 (``execution/rule_studies.py`` registers it as S3's
#: ``rebased_at``): 2026-11-25 20:20 UTC, 15:20 ET, inside the regular
#: session and before after-hours (operator, set at deploy; the daemon restarts
#: on the new code before it). Moved forward from 20:45 UTC the same day, before
#: either instant was reached, so the study starts collecting sooner. Entries, shadow legs, run markers, capacity rows
#: and live decisions stamped before it belong to the old arms.
S3_REBASE_CUTOFF_UTC = datetime(2026, 11, 25, 20, 20, tzinfo=timezone.utc)

#: ``(study_id, arm, SYMBOL, entry ET session "YYYY-MM-DD")``. A position
#: matches only when all four do: the same symbol entered by another arm or
#: in another session is not voided.
VOIDED_SLEEVE_ENTRIES: FrozenSet[Tuple[str, str, str, str]] = frozenset(
    ("s3_entry_rules", arm, sym, "2026-11-24")
    for arm in ("C", "F", "G")
    for sym in ("CBOE", "RNR", "CVX")
)

#: Per ``(study_id, entry session)``: a voided entry must have been entered
#: strictly before this instant (UTC). 2026-11-24 21:00 UTC = the 16:00 ET
#: close, before the fixed seeding deployed.
VOIDED_ENTRY_CUTOFF_UTC: Mapping[Tuple[str, str], datetime] = {
    ("s3_entry_rules", "2026-11-24"): datetime(2026, 11, 24, 21, 0, tzinfo=timezone.utc),
}


def _as_utc(ts: Any) -> Optional[datetime]:
    """A ``datetime`` (naive = UTC, as the paper store keeps it) or an ISO
    string as an aware UTC datetime; None when unreadable."""
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(ts, datetime):
        return None
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


def is_rebase_voided(rebased_at: Optional[datetime], entry_session: Any,
                     entry_ts: Any = None) -> bool:
    """Whether a sleeve entry of a study re-based at ``rebased_at`` (aware
    UTC; None = never re-based) was made before the re-base, under the old
    arm definitions: ``entry_ts`` (a ``datetime``, naive = UTC, or an ISO
    string) before ``rebased_at``. Without ``entry_ts`` (None) the ET
    ``entry_session`` decides: a session up to and including the re-base's
    own session is voided (the stricter reading: it cannot tell which side of
    the cutoff the entry was), a later one is not. An unreadable
    ``entry_ts`` or an unknown session is never voided. Never raises."""
    if rebased_at is None:
        return False
    try:
        if entry_ts is not None:
            ts = _as_utc(entry_ts)
            return ts is not None and ts < _as_utc(rebased_at)
        if entry_session is None:
            return False
        sess = entry_session.isoformat() if hasattr(entry_session, "isoformat") else str(entry_session)
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        cut_sess = _as_utc(rebased_at).astimezone(ZoneInfo("America/New_York")).date().isoformat()
        return sess[:10] <= cut_sess
    except Exception:  # noqa: BLE001 -- unreadable: not voided
        return False


def is_voided_entry(study_id: Any, arm: Any, symbol: Any, entry_session: Any,
                    entry_ts: Any = None) -> bool:
    """Whether the sleeve entry ``(study_id, arm, symbol)`` opened in ET
    session ``entry_session`` (a ``date`` or ``"YYYY-MM-DD"``) is voided.

    ``entry_ts`` (the entry time: a ``datetime``, naive = UTC, or an ISO
    string) must be before the session's :data:`VOIDED_ENTRY_CUTOFF_UTC`;
    an unreadable one is never voided. Pass it whenever it is known (the
    runner always does): without it (None) only the session is checked, which
    cannot tell a pre-fix entry from a later same-session re-buy. An unknown
    session (None) is never voided. Never raises."""
    if entry_session is None:
        return False
    try:
        sess = entry_session.isoformat() if hasattr(entry_session, "isoformat") else str(entry_session)
        sess = sess[:10]
        key = (str(study_id), str(arm), str(symbol or "").strip().upper(), sess)
        if key not in VOIDED_SLEEVE_ENTRIES:
            return False
        if entry_ts is None:
            return True
        ts = _as_utc(entry_ts)
        cutoff = VOIDED_ENTRY_CUTOFF_UTC.get((str(study_id), sess))
        return ts is not None and cutoff is not None and ts < cutoff
    except Exception:  # noqa: BLE001 -- unreadable: not voided
        return False
