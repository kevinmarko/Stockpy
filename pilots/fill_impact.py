"""Impact and ADV participation from the stored paper fill contexts.

``FMPPaperBroker`` measures each paper equity fill's participation cap and
square-root market impact (``OrderResult.fill_context``) and stores it as
``paper_orders.fill_context_json`` on the filled row. This module turns a set
of those rows into the figures the fill-realism readers show: the Diagnostics
bench's ``fill_realism`` card (``shared/research_diagnostics.py``) and the
Experiments sleeve drawer (``pilots/experiments.py``).

Honesty rules (CONSTRAINT #4):

* Only a finite, non-negative ``impact_bps`` counts as measured. No impact
  term (an extended-hours fill at the touch, ADV or volatility unknown,
  impact modelling off) is a reason, never 0 bps.
* A row with no stored context (it predates recording, or its JSON cannot be
  read) is "not recorded", never "no impact".
* ADV participation is ``filled_qty / adv_shares`` from the context, only
  when both are finite and positive.

Stdlib only (``json``, ``math``, ``typing``), per the pilots dependency-light
allowlist (``tests/test_pilots_strategy_matrix.py``).

Ledger-agnostic: it summarizes the rows its caller read. Its callers read the
MAIN paper ledger (or the lab's); a paper sleeve's fills on the paper-sleeves
ledger (from PAPER_SLEEVES_LEDGER_SWITCH_DATE) are not in them yet (disclosed;
the experiments detail says so in its ``reason``).
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence

#: Shown when the paper_orders table has no fill_context_json column yet (a
#: ledger the current store version has not opened read-write).
NO_COLUMN_REASON = (
    "this paper ledger has no fill_context_json column yet (it is added the next time "
    "the store opens it read-write); impact is not recorded"
)
NOT_MODELLED_NOTE = "impact not modelled for this order (PAPER_FILL_MARKET_IMPACT_ENABLED off)"


def _pos(x: Any) -> Optional[float]:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def _nonneg(x: Any) -> Optional[float]:
    if isinstance(x, bool):
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f >= 0 else None


def _median(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    v = sorted(values)
    mid = len(v) // 2
    return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2.0


def parse_fill_context(raw: Any) -> Optional[Dict[str, Any]]:
    """The stored context as a dict, or None (missing or unreadable)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        out = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return out if isinstance(out, dict) else None


def summarize_fill_impact(rows: Iterable[Sequence[Any]]) -> Dict[str, Any]:
    """``rows`` are ``(fill_context_json, filled_qty, filled_avg_price)`` for
    filled or partially filled orders. Returns::

        {orders, recorded, impact_measured, impact_bps_weighted,
         impact_bps_median, participation_measured,
         adv_participation_median, adv_participation_max, reason}

    ``impact_bps_weighted`` is the notional-weighted mean over measured
    orders (sum of bps x notional / sum of notional, notional = filled qty x
    fill price); a measured order whose notional is unknown is left out of the
    weighted mean but kept in the median. ``reason`` is None once at least one
    order has a measured impact and a known notional; otherwise it says
    why the weighted figure is missing.
    """
    orders = recorded = 0
    bps_all: List[float] = []
    w_num = w_den = 0.0
    parts: List[float] = []
    notes: Dict[str, int] = {}
    for row in rows:
        orders += 1
        raw = row[0] if len(row) > 0 else None
        fc = parse_fill_context(raw)
        if fc is None:
            continue
        recorded += 1
        qty = _pos(row[1]) if len(row) > 1 else None
        price = _pos(row[2]) if len(row) > 2 else None
        if qty is None:
            qty = _pos(fc.get("filled_qty"))
        adv = _pos(fc.get("adv_shares"))
        if qty is not None and adv is not None:
            parts.append(qty / adv)
        bps = _nonneg(fc.get("impact_bps"))
        if bps is None:
            if "impact_note" not in fc:
                note = NOT_MODELLED_NOTE
            else:
                note = str(fc.get("impact_note") or "impact not measured")
            notes[note] = notes.get(note, 0) + 1
            continue
        bps_all.append(bps)
        if qty is not None and price is not None:
            notional = qty * price
            w_num += bps * notional
            w_den += notional

    measured = len(bps_all)
    if orders == 0:
        reason: Optional[str] = "no filled orders"
    elif recorded == 0:
        reason = (f"none of the {orders} filled orders recorded a fill context "
                  "(only paper-broker fills since fill contexts were stored have one; earlier "
                  "orders and manual Quick Trade orders do not)")
    elif measured == 0:
        top = sorted(notes.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if notes else "impact not measured"
        reason = f"no recorded order had a measured impact ({recorded} recorded; most common: {top})"
    elif w_den <= 1e-12:
        reason = (f"impact measured on {measured} order(s) but their fill notional is unknown, "
                  "so only the median is shown")
    else:
        reason = None
    return {
        "orders": orders,
        "recorded": recorded,
        "impact_measured": measured,
        "impact_bps_weighted": (w_num / w_den) if w_den > 1e-12 else None,
        "impact_bps_median": _median(bps_all),
        "participation_measured": len(parts),
        "adv_participation_median": _median(parts),
        "adv_participation_max": max(parts) if parts else None,
        "reason": reason,
    }


def order_fill_summary(fill_context: Any, filled_qty: Any = None) -> Optional[Dict[str, Any]]:
    """One order's stored fill context (already parsed, e.g. by
    ``PaperAccountStore.get_full_orders``) as the Paper Broker order list shows
    it, or None when the order has no recorded context.

    ``impact_bps`` is set only when measured (finite, >= 0); otherwise
    ``impact_reason`` says why (the broker's ``impact_note``, or impact not
    modelled). ``adv_participation`` is ``filled_qty / adv_shares`` when both
    are known. ``capped`` is True when the participation cap filled less than
    was ordered."""
    if not isinstance(fill_context, dict):
        return None
    fc = fill_context
    bps = _nonneg(fc.get("impact_bps"))
    if bps is not None:
        reason: Optional[str] = None
    elif "impact_note" not in fc:
        reason = NOT_MODELLED_NOTE
    else:
        reason = str(fc.get("impact_note") or "impact not measured")
    qty = _pos(filled_qty)
    if qty is None:
        qty = _pos(fc.get("filled_qty"))
    adv = _pos(fc.get("adv_shares"))
    ordered = _pos(fc.get("ordered_qty"))
    notes = fc.get("notes")
    return {
        "impact_bps": bps,
        "impact_reason": reason,
        "adv_participation": (qty / adv) if (qty is not None and adv is not None) else None,
        "adv_shares": adv,
        "cap_qty": _nonneg(fc.get("cap_qty")),
        "cap_basis": fc.get("cap_basis") if isinstance(fc.get("cap_basis"), str) else None,
        "cap_budget": fc.get("cap_budget") if isinstance(fc.get("cap_budget"), str) else None,
        "capped": (qty < ordered - 1e-9) if (qty is not None and ordered is not None) else None,
        "liquidity_tier": fc.get("liquidity_tier") if isinstance(fc.get("liquidity_tier"), str) else None,
        "notes": [str(n) for n in notes] if isinstance(notes, list) else [],
    }
