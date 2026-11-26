"""Read helper for ``GET /pilots/paper-broker/corporate-actions`` (C-2).

The paper ledger's applied splits / cash dividends and the effect rows the
operator must look at, read-only, main ledger only. Opens the store exactly
like ``pilots/paper_broker.py::_read_store`` (the process's shared read-only
engine) and reads through ``PaperAccountStore.get_corporate_actions`` and
``.corporate_action_attention``.

Honesty (CONSTRAINT #4): both store methods return ``[]`` for a missing table,
which would read as "no corporate actions". The view checks the table itself:
a missing ``paper_corporate_actions`` table is ``available: false`` with a
reason, an existing empty one is ``available: true`` with empty lists. Store
values pass through unchanged (nulls stay null; non-finite floats become
null). ``detail_json`` is parsed (null when absent, the raw text when it does
not parse), and the effect fields the store method omits (``pilot_id``,
``experiment_arm``, ``created_at``) are filled from one extra read-only query,
null when they cannot be matched to the store's effect rows.

Never raises (CONSTRAINT #6). Every project import is lazy, inside a function.
"""
from __future__ import annotations

import json
import logging
import math
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)

_ACTIONS_TABLE = "paper_corporate_actions"
_NOT_RECORDED = "No corporate actions recorded yet (table not created)."


def _json_safe(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _empty(reason: str) -> Dict[str, Any]:
    return {"available": False, "reason": reason, "actions": [], "attention": []}


def _parse_detail(text: Any) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001 -- keep the raw text rather than drop it
        return text


def _iso(value: Any) -> Any:
    try:
        return value.isoformat() if value is not None else None
    except Exception:  # noqa: BLE001
        return None


def _enrich(store: Any, actions: List[Dict[str, Any]]) -> None:
    """Add ``detail_json`` and the omitted effect fields, in place. Every
    failure leaves the fields null; the store's own values are never altered."""
    for a in actions:
        a.setdefault("detail_json", None)
        for e in a.get("effects", []):
            for k in ("pilot_id", "experiment_arm", "created_at"):
                e.setdefault(k, None)
    if not actions:
        return
    try:
        from data.paper_account_store import (
            PaperCorporateAction,
            PaperCorporateActionEffect,
            session_scope,
        )

        def _k(sym: Any, ex: Any, typ: Any) -> Tuple[Any, Any, Any]:
            return (sym, ex, typ)

        keys = {_k(a["symbol"], a["ex_date"], a["action_type"]) for a in actions}
        symbols = sorted({k[0] for k in keys}, key=str)
        ex_dates = sorted({k[1] for k in keys}, key=str)
        types = sorted({k[2] for k in keys}, key=str)
        with session_scope(store.Session) as session:
            # One IN-style query per table (bound parameters); the exact
            # (symbol, ex_date, action_type) match is applied in Python.
            action_rows: Dict[Tuple[Any, Any, Any], Any] = {}
            for row in (session.query(PaperCorporateAction)
                        .filter(PaperCorporateAction.symbol.in_(symbols),
                                PaperCorporateAction.ex_date.in_(ex_dates),
                                PaperCorporateAction.action_type.in_(types))
                        .all()):
                action_rows.setdefault(_k(row.symbol, row.ex_date, row.action_type), row)
            effect_rows: Dict[Tuple[Any, Any, Any], List[Any]] = {}
            for r in (session.query(PaperCorporateActionEffect)
                      .filter(PaperCorporateActionEffect.symbol.in_(symbols),
                              PaperCorporateActionEffect.ex_date.in_(ex_dates),
                              PaperCorporateActionEffect.action_type.in_(types))
                      .order_by(PaperCorporateActionEffect.id).all()):
                effect_rows.setdefault(_k(r.symbol, r.ex_date, r.action_type), []).append(r)
            for a in actions:
                key = _k(a["symbol"], a["ex_date"], a["action_type"])
                row = action_rows.get(key)
                if row is not None:
                    a["detail_json"] = _parse_detail(row.detail_json)
                rows = effect_rows.get(key, [])
                effects = a.get("effects", [])
                # Same filter and order as the store method: match by position,
                # and only when the rows line up one to one.
                if len(rows) == len(effects) and all(
                        r.strategy_id == e.get("strategy_id") for r, e in zip(rows, effects)):
                    for r, e in zip(rows, effects):
                        e["pilot_id"] = r.pilot_id
                        e["experiment_arm"] = r.experiment_arm
                        e["created_at"] = _iso(r.created_at)
    except Exception as exc:  # noqa: BLE001
        logger.debug("corporate-actions view: enrichment skipped: %s", exc)


def get_corporate_actions_view(limit: int = 100) -> Dict[str, Any]:
    """``{available, reason, actions, attention}``; never raises."""
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 100
    try:
        from pilots.paper_broker import _read_store

        store = _read_store("main")
    except Exception as exc:  # noqa: BLE001
        logger.warning("corporate-actions view: store unavailable: %s", exc)
        return _empty(f"paper account database unavailable ({type(exc).__name__}: {exc})")
    try:
        from sqlalchemy import inspect

        has_table = bool(inspect(store.engine).has_table(_ACTIONS_TABLE))
    except Exception as exc:  # noqa: BLE001
        logger.warning("corporate-actions view: database unreadable: %s", exc)
        return _empty(f"paper account database unreadable ({type(exc).__name__}: {exc})")
    if not has_table:
        return _empty(_NOT_RECORDED)
    try:
        actions = store.get_corporate_actions(limit)
        attention = store.corporate_action_attention(limit=50)
    except Exception as exc:  # noqa: BLE001
        logger.warning("corporate-actions view: read failed: %s", exc)
        return _empty(f"corporate actions unreadable ({type(exc).__name__}: {exc})")
    actions = [dict(a, effects=[dict(e) for e in a.get("effects", [])]) for a in actions]
    _enrich(store, actions)
    return _json_safe({"available": True, "reason": None, "actions": actions,
                       "attention": [dict(r) for r in attention]})
