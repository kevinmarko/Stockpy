"""What a BUY / SELL / HOLD call is CALLED on screen, given the evidence behind it.

The stored action never changes: ``Recommendation.action`` (and the snapshot's
``advisory_action``) stays ``BUY`` / ``SELL`` / ``HOLD``, because the Robinhood
queue, the paper pipeline, the watch state, the discovery watchlist and the
paper studies all read it. This module only decides the display text beside it
(``Recommendation.headline``, snapshot ``advisory_headline``).

A BUY keeps the word BUY only when BOTH hold:

* **the edge is proven**: the same number the sizing uses
  (``sizing.kelly.aggregate_kelly_lower_bound``: the 5th-percentile Kelly
  weight of the model's own closed paper trades) is above zero. A lower bound of
  zero or less is :data:`EVIDENCE_NO_EDGE`; no estimate at all (too few trades,
  no losing trade yet, unreadable ledger) is :data:`EVIDENCE_UNMEASURED`. "Not
  measured" is not "proven", so both read "not proven" and only the reason differs;
* **the call has a size**: a proven edge sized at 0% this cycle (a regime cut, an
  unmeasured risk input) is something to watch, not to buy.

SELL and HOLD keep their words. A SELL lowers risk, so hiding it behind "not
proven" would be the unsafe direction; its track record is the scorecard's job.

Stdlib only, so ``pilots/*``, ``watch_engine`` and ``alerting`` can import it.
"""
from __future__ import annotations

import math
from typing import Any, Optional

EVIDENCE_PROVEN = "proven"
EVIDENCE_NO_EDGE = "no_edge"
EVIDENCE_UNMEASURED = "unmeasured"

HEADLINE_NOT_PROVEN = "Watch only: not proven"
HEADLINE_NO_SIZE = "Watch only: sized at 0%"
WATCH_ONLY_PREFIX = "Watch only"

#: A weight below this is no position (same order as the repo's degenerate guards).
_ZERO_WEIGHT = 1e-9


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def is_buy(action: Any) -> bool:
    """BUY and STRONG BUY."""
    return "BUY" in str(action or "").upper()


def classify_edge(lower_bound: Any) -> str:
    """Evidence status of the measured edge's lower bound (None/NaN = unmeasured)."""
    f = _finite(lower_bound)
    if f is None:
        return EVIDENCE_UNMEASURED
    return EVIDENCE_PROVEN if f > _ZERO_WEIGHT else EVIDENCE_NO_EDGE


def advice_headline(action: Any, evidence_status: Optional[str], position_pct: Any = None) -> str:
    """The words to show for ``action``. ``evidence_status`` None (an older
    snapshot, or a caller that never measured it) leaves the action as it is.
    ``position_pct`` None means "size not known here" and is not checked."""
    text = str(action or "").strip()
    if not is_buy(text) or evidence_status is None:
        return text
    if evidence_status != EVIDENCE_PROVEN:
        return HEADLINE_NOT_PROVEN
    size = _finite(position_pct)
    if size is not None and size <= _ZERO_WEIGHT:
        return HEADLINE_NO_SIZE
    return text


def is_watch_only(headline: Any) -> bool:
    """True for either "Watch only" headline."""
    return isinstance(headline, str) and headline.startswith(WATCH_ONLY_PREFIX)


NO_SIZE_NOTE = "Stockpy's own paper trades show an edge, but this cycle's risk checks size the call at 0%."


def evidence_note(evidence_status: Optional[str], n_trades: Any = None, min_trades: Any = None) -> str:
    """One plain sentence saying why a call is, or isn't, proven ("" when unknown)."""
    n = _finite(n_trades)
    need = _finite(min_trades)
    if evidence_status == EVIDENCE_PROVEN:
        return (f"Stockpy's own last {int(n)} paper trades show an edge even after allowing for luck."
                if n else "Stockpy's own paper trades show an edge even after allowing for luck.")
    if evidence_status == EVIDENCE_NO_EDGE:
        return (f"Stockpy's own last {int(n)} paper trades don't show an edge once luck is allowed for."
                if n else "Stockpy's own paper trades don't show an edge once luck is allowed for.")
    if evidence_status == EVIDENCE_UNMEASURED:
        if n is not None and need is not None and n < need:
            return (f"Not enough finished paper trades to tell: {int(n)} of the {int(need)} needed.")
        return "Stockpy's own paper trades can't be measured yet, so the edge is unknown."
    return ""
