"""
pilots/agentic_holdings.py
==========================
Read helper for the Pilots API's ``GET /agentic/holdings``: the Agentic
account's holdings file (``OUTPUT_DIR/agentic/agentic_holdings.json``) that the
``rh-*`` agents save and the daemon reads (``execution/agentic_holdings.py``).

Unlike the daemon's reader (``load_agentic_positions``), which returns ``{}``
for a stale file and silently skips positions it cannot evaluate, this view
shows everything in the file and SAYS what the daemon will do with it:

* ``stale`` -- ``age_hours >= MAX_AGE_HOURS`` (96 h). A stale file is still
  shown (``available: true``), with ``used_by_daemon: false``.
* each position's ``evaluable`` / ``skip_reason`` follow the reader's own
  rules (quantity, cost basis and price must all be positive); a
  non-evaluable position is listed, never hidden.
* a missing, unparseable or future-dated file is ``available: false`` with a
  ``reason``. A missing value is ``null``, never ``0`` (CONSTRAINT #4).

Never raises (CONSTRAINT #6). The only project import is the stdlib-only
``execution.agentic_holdings`` (lazy, inside the function).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

__all__ = ["agentic_holdings_view"]


def _skip_reason(qty: Optional[float], cost: Optional[float], price: Optional[float]) -> Optional[str]:
    """Mirror of ``load_agentic_positions``' skip rules (pinned by a parity test)."""
    if qty is None or qty <= 0:
        return "quantity missing or not positive"
    if cost is None or cost <= 0:
        return "no average_cost"
    if price is None or price <= 0:
        return "no current_price"
    return None


def agentic_holdings_view(
    output_dir: Optional[Any] = None, *, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """``{available, reason, source, fetched_at, age_hours, stale,
    max_age_hours, used_by_daemon, n_positions, n_evaluable, positions}``.

    ``output_dir`` / ``now`` are test-only injection. Never raises."""
    try:
        from execution import agentic_holdings as ah
    except Exception as exc:  # noqa: BLE001
        logger.warning("agentic_holdings_view: reader unavailable: %s", exc)
        return _unavailable(f"agentic holdings reader unavailable ({type(exc).__name__})", None)

    max_age = float(ah.MAX_AGE_HOURS)
    out = _unavailable(None, max_age)
    try:
        path = ah.holdings_path(output_dir)
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"output directory unresolvable ({type(exc).__name__})"
        return out

    try:
        if not path.exists():
            out["reason"] = (
                "no Agentic holdings file yet (the rh-* agents write it each cycle "
                "and the Reviewer daily)"
            )
            return out
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("agentic_holdings_view: %s unreadable: %s", path, exc)
        out["reason"] = f"holdings file unreadable ({type(exc).__name__})"
        return out

    if not isinstance(doc, Mapping):
        out["reason"] = "holdings file is not a JSON object"
        return out
    fetched = ah._parse_dt(doc.get("fetched_at"))
    if fetched is None:
        out["reason"] = "holdings file has no readable fetched_at"
        return out
    rows = doc.get("positions")
    if not isinstance(rows, Mapping):
        out["reason"] = "holdings file positions is not an object"
        return out

    now_dt = now or datetime.now(timezone.utc)
    now_dt = now_dt if now_dt.tzinfo else now_dt.replace(tzinfo=timezone.utc)
    age = now_dt - fetched
    out["fetched_at"] = fetched.astimezone(timezone.utc).isoformat()
    src = doc.get("source")
    out["source"] = src if isinstance(src, str) and src else None
    if age < -ah._FUTURE_SKEW:
        out["reason"] = (
            f"fetched_at {out['fetched_at']} is in the future; the daemon ignores this file"
        )
        return out

    age_hours = age.total_seconds() / 3600.0
    stale = age_hours >= max_age

    positions: List[Dict[str, Any]] = []
    for raw_sym in sorted(rows, key=lambda s: str(s)):
        row = rows[raw_sym]
        sym = str(raw_sym or "").upper().strip()
        if not isinstance(row, Mapping):
            positions.append({
                "symbol": sym or str(raw_sym), "quantity": None, "sellable": None,
                "average_cost": None, "current_price": None, "market_value": None,
                "evaluable": False, "skip_reason": "malformed position entry",
            })
            continue
        qty = ah._finite(row.get("quantity"))
        sellable = ah._finite(row.get("sellable"))
        cost = ah._finite(row.get("average_cost"))
        price = ah._finite(row.get("current_price"))
        reason = "empty symbol" if not sym else _skip_reason(qty, cost, price)
        positions.append({
            "symbol": sym,
            "quantity": qty,
            "sellable": sellable,
            "average_cost": cost,
            "current_price": price,
            "market_value": qty * price if qty is not None and price is not None else None,
            "evaluable": reason is None,
            "skip_reason": reason,
        })

    # The daemon's reader drops the file only when it is OLDER than the limit.
    used = age_hours <= max_age
    if not stale:
        reason = None
    elif used:
        reason = f"holdings are {age_hours:.1f} h old: at the {max_age:.0f} h limit"
    else:
        reason = (
            f"holdings are {age_hours:.1f} h old (> {max_age:.0f} h): the daemon "
            "ignores them until the agents save a fresh file"
        )
    out.update({
        "available": True,
        "reason": reason,
        "age_hours": round(age_hours, 3),
        "stale": stale,
        "used_by_daemon": used,
        "n_positions": len(positions),
        "n_evaluable": sum(1 for p in positions if p["evaluable"]),
        "positions": positions,
    })
    return out


def _unavailable(reason: Optional[str], max_age: Optional[float]) -> Dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "source": None,
        "fetched_at": None,
        "age_hours": None,
        "stale": None,
        "max_age_hours": max_age,
        "used_by_daemon": False,
        "n_positions": None,
        "n_evaluable": None,
        "positions": [],
    }
