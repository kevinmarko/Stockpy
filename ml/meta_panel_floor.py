"""Training-panel floor shared by every meta-labeler trainer.

A meta-labeler must not be fit, pickled or registered from a panel that lost
too much of the universe it was asked to train on (br004, batch review 18,
extended to the forecast backfill by r19-05; operator decision 2026-12-03):

- fewer than ``MIN_PANEL_COVERAGE`` of the REQUESTED symbols survive, or
- the strategy is cross-sectional (its target ranks across the surviving
  names) and fewer than ``MIN_CROSS_SECTIONAL_NAMES`` names survive.

Plain constants, not settings; the 0.80 mirrors
``settings.DATA_FETCH_PARTIAL_MIN_COVERAGE`` without coupling to it. The
function is pure: it only reads its arguments, never raises, and never
substitutes data (CONSTRAINT #4 / #6). Callers decide what a refusal means
(log, record an eligibility reason, skip the write).
"""
from __future__ import annotations

from typing import Iterable, Optional

MIN_PANEL_COVERAGE: float = 0.80
MIN_CROSS_SECTIONAL_NAMES: int = 8

# Strategies whose target is a rank ACROSS every surviving name (a rank over a
# handful of names is a different object from the production signal), so they
# also need MIN_CROSS_SECTIONAL_NAMES. Deliberately NOT every module that
# overrides ``pre_compute``: ``sector_quality_rank`` ranks within sector peer
# groups and carries its own breadth rule (signals/sector_quality_rank.py
# MIN_SECTOR_SIZE = 5 per group), so an 8-name floor is not its natural bound.
# tests/test_meta_panel_floor.py pins both facts against the live registry.
CROSS_SECTIONAL_SIGNAL_IDS: frozenset = frozenset({"cross_sectional_momentum"})


def panel_refusal_reason(
    signal_id: str,  # noqa: ARG001 - kept for call-site readability / future per-signal floors
    requested_symbols: Iterable[str],
    surviving_symbols: Iterable[str],
    *,
    cross_sectional: bool,
) -> Optional[str]:
    """Why ``signal_id`` must not train on its surviving panel, or None when it may.

    ``requested_symbols`` and ``surviving_symbols`` are de-duplicated; a
    surviving symbol that was never requested is ignored (it cannot raise
    coverage). An empty request refuses (fail closed). The 8-name minimum
    applies only when ``cross_sectional`` is true.
    """
    requested = list(dict.fromkeys(requested_symbols))
    requested_set = set(requested)
    n_requested = len(requested)
    n_survived = len({s for s in surviving_symbols if s in requested_set})
    if n_requested == 0 or n_survived / n_requested < MIN_PANEL_COVERAGE - 1e-12:
        return (
            f"only {n_survived}/{n_requested} requested symbols have usable price "
            f"history (floor: {MIN_PANEL_COVERAGE:.0%} of the requested universe)"
        )
    if cross_sectional and n_survived < MIN_CROSS_SECTIONAL_NAMES:
        return (
            f"only {n_survived}/{n_requested} requested symbols have usable price "
            f"history (floor for a cross-sectional signal: "
            f"{MIN_CROSS_SECTIONAL_NAMES} names)"
        )
    return None
