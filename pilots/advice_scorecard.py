"""The advice scorecard payload: how often past BUY / SELL / HOLD calls were right.

``GET /calibration/advice-scorecard`` and the MCP tools both read
:func:`advice_scorecard_view`, so the web app and Claude quote the same record.
The scoring rules live in ``shared/advice_scorecard.py``; the log in
``data/advice_call_store.py``.

``calls_logged`` null means the log could not be read; 0 means nothing is saved
yet. Either way ``reason`` says so and no rate is invented (CONSTRAINT #4). Never
raises (CONSTRAINT #6). Read-only store, stdlib-only at import, 5-minute
in-process cache (the outcomes change once a day); a failure is not cached.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 300.0

_cache_lock = threading.Lock()
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

REASON_EMPTY = "No calls are saved yet. They are logged from the next full pipeline run."
REASON_NONE_SCORED = "No saved call is old enough to score yet. The first results come 5 trading days after a call is saved."
REASON_UNREADABLE = "The advice log could not be read."


def clear_cache() -> None:
    """Drop the cached payload."""
    with _cache_lock:
        _cache.clear()


def _compute() -> Dict[str, Any]:
    from sqlalchemy import inspect

    from data.advice_call_store import SCORE_COLUMNS, AdviceCallRow, AdviceCallStore
    from shared.advice_scorecard import build_scorecard

    store = AdviceCallStore(readonly=True)
    if inspect(store.engine).has_table(AdviceCallRow.__tablename__):
        frame = store.score_frame(strict=True)
    else:  # created by the first cycle that logs a call
        import pandas as pd

        frame = pd.DataFrame(columns=SCORE_COLUMNS)
    card = build_scorecard(frame)
    scored = any(h["calls_scored"] for a in card["actions"].values() for h in a["by_horizon"].values())
    card["reason"] = None if scored else (REASON_NONE_SCORED if card["calls_logged"] else REASON_EMPTY)
    return card


def advice_scorecard_view() -> Dict[str, Any]:
    """``shared.advice_scorecard.build_scorecard`` plus ``reason`` and
    ``generated_at``; ``{"calls_logged": None, "actions": None, "reason": ...}``
    when the log can't be read."""
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get("card")
        if hit is not None and now - hit[0] < CACHE_TTL_SECONDS:
            return copy.deepcopy(hit[1])
    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        card = _compute()
    except Exception as exc:  # noqa: BLE001 -- never raises (CONSTRAINT #6)
        logger.warning("advice scorecard unavailable: %s", exc)
        return {"calls_logged": None, "actions": None, "reason": REASON_UNREADABLE, "generated_at": generated_at}
    card["generated_at"] = generated_at
    with _cache_lock:
        _cache["card"] = (now, card)
    return copy.deepcopy(card)


def track_record_line(action: Any) -> Optional[str]:
    """The past record of ``action`` calls in one sentence, or None when the log
    can't be read or the action isn't BUY / SELL / HOLD."""
    actions = advice_scorecard_view().get("actions") or {}
    block = actions.get(str(action or "").strip().upper())
    return block["summary"] if block else None
