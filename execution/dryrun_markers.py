"""Dry-run markers and the placement guard for the agentic Robinhood path: one stdlib-only place that says whether a queue, an intent or a ledger record belongs to an agentic DRY RUN (`execution/agentic_dryrun.py`), so every placing path can refuse it.

The dry run (``/rh-agentic-dryrun``) writes a synthetic queue whose queue and
intents carry ``dry_run: true``, ``synthetic: true`` and ``agentic_dry_run:
true``, whose ``client_order_id`` starts with :data:`DRY_RUN_COID_PREFIX`, and
which lives under ``OUTPUT_DIR/agentic/dryrun/<run_id>/``. Nothing there may
ever reach Robinhood or the operator's phone. The guards built on this module:

* ``execution/receipts_store.py`` — ``make_ref_id`` returns None for a dry-run
  ``client_order_id`` (the skill never places without a ref_id), and
  ``append_placed`` / ``append_approval_event`` refuse a dry-run record.
* ``execution/order_manager.py`` — ``submit_order_with_idempotency`` returns an
  ERROR result for a dry-run intent before dedup, the risk gate or the broker.
* ``.claude/skills/robinhood-execution/SKILL.md`` — hard stop: the Trader runs
  ``python -m execution.dryrun_markers guard --queue <queue>`` first and places
  nothing on a non-zero exit.

A plain ``dry_run: true`` KEY is a refusal marker only on a queue, intent or
ledger-record **mapping** (:func:`dry_run_reason` / :func:`placement_refusal`),
on purpose, even though ``execution/flatten_proposal.py`` also writes it: that
file is a proposal the operator acts on by hand, never a queue the skill loads.
It is **never** a marker on an ``OrderIntent`` object: ``OrderIntent.dry_run``
is ``OrderManager``'s own simulate-only flag, and :func:`intent_refusal` keys
only on the dry-run strategy id, the ``dryrun-`` coid prefix and a marked
``decision_context`` for those.

Stdlib only (imported by ``receipts_store`` and ``order_manager``). Never
raises: a malformed input reads as "not marked", and only the explicit markers
refuse, so this guard can never block a real queue by accident of a parse error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

DRY_RUN_STRATEGY_ID = "agentic_dryrun"
DRY_RUN_COID_PREFIX = "dryrun-"
DRY_RUN_RUN_ID_PREFIX = "dryrun-"
DRY_RUN_DIRNAME = "dryrun"

#: Boolean keys that mark a queue, intent or record as part of a dry run.
MARKER_KEYS = ("dry_run", "synthetic", "agentic_dry_run")
#: String keys whose value starting with the dry-run prefix marks the object.
_PREFIXED_KEYS = ("client_order_id", "run_id", "dryrun_id")

EXIT_PLACEABLE = 0
EXIT_REFUSED = 3


def is_dry_run_client_order_id(coid: Any) -> bool:
    """True for a ``client_order_id`` minted by the dry run."""
    return isinstance(coid, str) and coid.strip().lower().startswith(DRY_RUN_COID_PREFIX)


def dry_run_reason(obj: Any) -> Optional[str]:
    """Why ``obj`` (a queue, intent or ledger-record mapping) is a dry-run object, or None.

    A queue is also refused when ANY of its intents is marked.
    """
    try:
        if not isinstance(obj, Mapping):
            return None
        for key in MARKER_KEYS:
            if obj.get(key) is True:
                return f"marked_{key}"
        for key in _PREFIXED_KEYS:
            val = obj.get(key)
            if isinstance(val, str) and val.strip().lower().startswith(DRY_RUN_COID_PREFIX):
                return f"dry_run_{key}"
        if str(obj.get("strategy_id") or "") == DRY_RUN_STRATEGY_ID:
            return "dry_run_strategy_id"
        ctx = obj.get("context")
        if isinstance(ctx, Mapping) and any(ctx.get(k) is True for k in MARKER_KEYS):
            return "marked_context"
        intents = obj.get("intents")
        if isinstance(intents, list):
            for intent in intents:
                reason = dry_run_reason(intent)
                if reason:
                    return f"intent_{reason}"
    except Exception:  # noqa: BLE001 -- never raise from a guard; unmarked by default
        return None
    return None


def is_dry_run_path(path: Any) -> bool:
    """True when ``path`` lies inside an ``agentic/dryrun/`` folder."""
    try:
        parts = Path(str(path)).resolve().parts
    except Exception:  # noqa: BLE001
        return False
    return any(a == "agentic" and b == DRY_RUN_DIRNAME for a, b in zip(parts, parts[1:]))


def placement_refusal(queue: Any, queue_path: Any = None) -> Optional[str]:
    """The reason a queue must never be placed from, or None when it is placeable.

    Only the dry-run markers and the dry-run folder refuse; every other check
    (staleness, mode, kill switch, preflight) stays the skill's and the
    preflight's job.
    """
    if queue_path is not None and is_dry_run_path(queue_path):
        return "queue_in_dry_run_folder"
    return dry_run_reason(queue)


def intent_refusal(intent: Any) -> Optional[str]:
    """Like :func:`dry_run_reason` for an ``OrderIntent``-like object or a mapping."""
    if isinstance(intent, Mapping):
        return dry_run_reason(intent)
    try:
        if str(getattr(intent, "strategy_id", "") or "") == DRY_RUN_STRATEGY_ID:
            return "dry_run_strategy_id"
        if is_dry_run_client_order_id(getattr(intent, "client_order_id", None)):
            return "dry_run_client_order_id"
        ctx = getattr(intent, "decision_context", None)
        if isinstance(ctx, Mapping) and any(ctx.get(k) is True for k in MARKER_KEYS):
            return "marked_decision_context"
    except Exception:  # noqa: BLE001
        return None
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Refuse placement from an agentic dry-run queue.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("guard", help="exit 0 if the queue may be placed from, 3 if it is a dry run")
    g.add_argument("--queue", help="queue path (default: $OUTPUT_DIR/execution_queue.json)")
    args = ap.parse_args(argv)

    if args.queue:
        path = Path(args.queue)
    else:
        from settings import settings
        path = Path(settings.OUTPUT_DIR) / "execution_queue.json"
    try:
        queue = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 -- unreadable: nothing to place from either
        print(json.dumps({"placeable": False, "reason": f"queue_unreadable: {exc}", "queue": str(path)}))
        return EXIT_REFUSED
    reason = placement_refusal(queue, path)
    print(json.dumps({"placeable": reason is None, "reason": reason, "queue": str(path)}))
    return EXIT_PLACEABLE if reason is None else EXIT_REFUSED


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
