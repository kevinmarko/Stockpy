"""Rating helpers the orchestrator's state-snapshot writer imports.

This module used to hold ``main.py``'s advisory state-snapshot writer
(``write_state_snapshot``) and Δ-diff loader (``load_snapshot_diff``). Their only
caller was ``reporting/html_publisher.py`` (``daily_report.html``), so both moved
to ``legacy/reporting/state_snapshot.py`` with ``main.py`` in shrink step 5.5.
What stays is imported by ``main_orchestrator.py``, the only snapshot writer now.
"""

from __future__ import annotations

from typing import Optional

from numeric_utils import safe_float as _safe_float_or_none  # noqa: F401 -- re-exported for main_orchestrator
from settings import settings


def _build_rating_store():
    """One read-only ``SymbolRatingStore`` for a whole snapshot write (each
    construction probes the table's columns, so a per-symbol store is wasted
    work). ``None`` on any failure -- the helpers then fall back to building
    their own, which degrades exactly as before (CONSTRAINT #6)."""
    try:
        from rating.symbol_rating_store import SymbolRatingStore

        return SymbolRatingStore(readonly=True)
    except Exception:
        return None


def _rating_consecutive_cycles(symbol: str, *, store=None) -> Optional[int]:
    """Best-effort read of ``rating.symbol_rating_store.SymbolRatingStore
    .get_consecutive_bad_cycles`` for *symbol*. ``None`` (never a fabricated
    0) on any failure -- CONSTRAINT #6, mirrors this module's own
    swallow-all-errors contract; a snapshot write must never fail on it.
    Pass ``store`` (from ``_build_rating_store``) to reuse one store."""
    try:
        if store is None:
            from rating.symbol_rating_store import SymbolRatingStore

            store = SymbolRatingStore(readonly=True)
        return store.get_consecutive_bad_cycles(symbol)
    except Exception:
        return None


def _rating_is_excluded(symbol: str, *, is_held: Optional[bool], store=None) -> bool:
    """Diagnostic-only: would this symbol currently be dropped by
    ``settings.SYMBOL_RATING_AUTO_DROP_ENABLED`` (regardless of whether that
    flag is actually on)? A held symbol is never excluded (see
    ``rating/symbol_rating.py::should_exclude``'s non-negotiable invariant).
    ``is_held=None`` means the holding is UNKNOWN (the Robinhood snapshot
    failed this cycle): never excluded either, the same fail-open rule as
    ``SymbolRatingStore.get_excluded_symbols``
    (docs/known_issues/symbol_rating_unknown_holding_recorded_not_held_2026_11.md).
    Degrades to ``False`` when rating history is unavailable/unknown --
    never fabricates an exclusion."""
    if is_held is None or is_held:
        return False
    cycles = _rating_consecutive_cycles(symbol, store=store)
    if cycles is None:
        return False
    return cycles >= settings.SYMBOL_RATING_DROP_THRESHOLD_CYCLES


def _rating_bulk(symbols, *, store=None):
    """``(cycles_by_symbol, excluded)`` for a whole snapshot write, from TWO
    store reads (``get_consecutive_bad_cycles_bulk`` and
    ``get_excluded_symbols(known_symbols=...)``) instead of two per symbol.

    ``cycles_by_symbol`` maps each rated symbol to its streak (a symbol with
    no history is absent: the caller reads it as 0, the per-symbol helper's
    floor). ``excluded`` is the store's OWN auto-drop set (the newest row's
    measured holding plus the BAD streak), the same rule ``api/data_api.py``
    badges. ``(None, set())`` when no store is available or a read raises:
    the streak is then unknown (``None``, never a fabricated 0) and nobody is
    reported excluded (CONSTRAINT #6)."""
    try:
        if store is None:
            from rating.symbol_rating_store import SymbolRatingStore

            store = SymbolRatingStore(readonly=True)
        wanted = [str(s).upper() for s in symbols if str(s or "").strip()]
        cycles = store.get_consecutive_bad_cycles_bulk(wanted)
        excluded = store.get_excluded_symbols(
            threshold_cycles=settings.SYMBOL_RATING_DROP_THRESHOLD_CYCLES,
            known_symbols=wanted,
        )
        return dict(cycles or {}), {str(s).upper() for s in (excluded or ())}
    except Exception:
        return None, set()


def _rating_excluded_from_bulk(symbol: str, excluded, *, is_held: Optional[bool]) -> bool:
    """``symbol_rating_excluded`` from ``_rating_bulk``'s set: membership in
    the store's auto-drop set, and never when THIS cycle's holding reads as
    held or unknown (``is_held`` True/None). The extra guard only narrows the
    store's answer, so the snapshot never badges a symbol the store keeps."""
    if is_held is None or is_held:
        return False
    return str(symbol).upper() in excluded
