"""One vocabulary for a trade's direction: ``'long'`` / ``'short'`` / unrecognized.

Why this exists: two copies of this mapping drifted apart.
``EvaluationEngine._normalize_trade_side`` accepted ``sell_short`` while
``observability/trade_postmortem.py::_trade_side`` did not, so a ``sell_short``
trade whose excursion was logged as side ``short`` was reported "side not
recognized". Both now delegate here.

Vocabulary:

* ``TransactionsStore`` rows use ``long`` / ``short``.
* Paper/broker rows use ``BUY`` / ``SELL``; ``paper_closed_trades.side`` is the
  ENTRY side, so a ``SELL`` entry is a short position (``sell_short`` is the
  explicit spelling some sources use).
* ``None`` (or an empty string) means "not supplied". Only callers that opt in
  with ``none_means_long=True`` keep the historical long default (the ledger
  predates side tracking and was long-only); everyone else gets ``None`` and
  must treat the side as unknown rather than guess (CONSTRAINT #4).

Anything else returns ``None`` (unrecognized) - never a guessed direction.

Stdlib only: imported by dependency-light readers (``observability/*``), so it
must not pull in pandas, settings or any engine.
"""

from __future__ import annotations

from typing import Any, Optional

_LONG = frozenset({"long", "buy"})
_SHORT = frozenset({"short", "sell", "sell_short"})


def normalize_trade_side(side: Any, *, none_means_long: bool = False) -> Optional[str]:
    """``'long'`` / ``'short'`` for a recognized side, else ``None``.

    ``side`` is stripped and lower-cased. ``None`` or an empty/blank string is
    "not supplied": ``'long'`` when ``none_means_long`` is true, else ``None``.
    """
    if side is None:
        return "long" if none_means_long else None
    s = str(side).strip().lower()
    if not s:
        return "long" if none_means_long else None
    if s in _LONG:
        return "long"
    if s in _SHORT:
        return "short"
    return None
