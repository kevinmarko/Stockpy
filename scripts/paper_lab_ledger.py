"""scripts/paper_lab_ledger.py -- inspect the paper-lab ledger, or change its
starting cash before the lab has traded (execution/paper_lab_ledger.py).

    python scripts/paper_lab_ledger.py --status
    python scripts/paper_lab_ledger.py --status --live-marks
    python scripts/paper_lab_ledger.py --set-starting-cash 100000 --reason "operator sizing, 2026-11-26"

``--status`` is quote-free: cash from the ``paper_account`` row, the open
positions (count, symbols, cost basis) and the latest stored ``lab_sleeve_marks``
for equity, labelled "as of <date>" (or "unmarked": never 0). Add
``--live-marks`` only when you want current equity: it marks every open
position at a live quote (a ~500-symbol provider pull; do not run it as a
routine check). The JSON always prints; warnings go to stderr only.

``--set-starting-cash`` works only while the lab ledger has no orders,
positions or closed trades. Every change is recorded (who, when, old, new,
why) in the lab database's ``paper_lab_cash_changes`` table and listed by
``--status``. It never re-seeds a ledger that has traded. Paper only: nothing
here touches the main paper account, real money or Robinhood.

Exit codes: 0 ok, 1 refused or failed, 2 bad arguments.
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from execution import paper_lab_ledger as _lab  # noqa: E402


def _stored_equity() -> dict:
    """Equity from the latest stored sleeve marks, pooled, or "unmarked"."""
    from execution import lab_sleeve_store

    marks = lab_sleeve_store.latest_marks_total()
    if marks is None:
        return {"equity": None, "equity_label": "unmarked",
                "marks": {"state": "unmarked", "reason": "no stored lab_sleeve_marks yet"}}
    label = f"as of {marks['as_of']}"
    n_prev = marks.get("n_sleeves_prev")
    partial = n_prev is not None and marks["n_sleeves"] < n_prev
    if partial:
        # Fewer sleeves than the session before: a smaller total, not a loss
        # (batch review 30 br001).
        # Fewer marks can be a missed mark or a sleeve paused/retired since; the
        # label says which question to ask, not which answer (batch review 31).
        label += (f" (PARTIAL?: {marks['n_sleeves']} sleeves marked, {n_prev} on {marks['prev_as_of']}; "
                  "a missed mark, or a sleeve paused or retired since)")
    return {"equity": marks["nav_total"], "equity_label": label,
            "marks": {"state": "stored", "as_of": marks["as_of"], "n_sleeves_marked": marks["n_sleeves"],
                      "n_sleeves_marked_prev_session": n_prev, "partial": partial,
                      "basis": "sum of the marked sleeves' NAV (each sleeve's arm cash plus its P&L) at that "
                               "session's close, from lab_sleeve_marks; not ledger cash + positions. "
                               "A sleeve with no mark that session is left out, not counted as 0. "
                               "Pooled over treatments and controls: no per-sleeve value."}}


def _live_equity(store, cash: Optional[float] = None) -> dict:
    """Current equity at live quotes: a provider pull. Never raises.

    ``cash`` is the stored snapshot's cash: None means the ledger has no
    account row, and then the equity is unknown too (``get_account`` would
    answer 0.0 for a missing table; batch review 30 br002). Positions valued at
    cost because no quote came back are said so in the label, with their value
    (br003)."""
    if cash is None:
        return {"equity": None, "equity_label": "unmarked",
                "marks": {"state": "unmarked", "reason": "lab ledger has no account row"}}
    try:
        acc = store.get_account()
        estimated = bool(getattr(acc, "mark_is_estimated", False))
        unpriced = getattr(acc, "unpriced_value", None)
        label = "live quotes (--live-marks)"
        if estimated:
            label += (", partly estimated at cost: "
                      + ("value not measured" if unpriced is None else f"${float(unpriced):,.2f}")
                      + " unpriced")
        return {"equity": acc.equity, "equity_label": label,
                "marks": {"state": "live", "mark_is_estimated": estimated, "unpriced_value": unpriced,
                          "unpriced_symbols": list(getattr(acc, "unpriced_symbols", ()) or ())}}
    except Exception as exc:  # noqa: BLE001 -- the status JSON must still print
        logging.getLogger(__name__).warning("live marks failed: %s: %s", type(exc).__name__, exc)
        return {"equity": None, "equity_label": "unmarked",
                "marks": {"state": "unmarked", "reason": f"live quotes failed: {type(exc).__name__}"}}


def _status(live_marks: bool = False) -> dict:
    out = dict(_lab.lab_status())
    out["quote_free"] = not live_marks
    store = _lab.open_lab_store(readonly=True)
    if store is None:
        out.update({"cash": None, "positions": None, "equity": None, "equity_label": "unmarked",
                    "marks": {"state": "unmarked", "reason": "lab ledger not available"}})
    else:
        try:
            snap = _lab.stored_snapshot(store)
            out.update({"cash": snap["cash"], "positions": snap["positions"]})
            out.update(_live_equity(store, snap["cash"]) if live_marks else _stored_equity())
        finally:
            store.release()
    out["cash_changes"] = _lab.cash_changes()
    return out


def _route_logging_to_stderr() -> None:
    """Warnings (a provider budget, a failed quote) must never share stdout with
    the status JSON: drop any root handler that writes to stdout, and make sure
    one writes to stderr (``basicConfig`` alone does nothing when the root
    logger already has a handler)."""
    root = logging.getLogger()
    for h in list(root.handlers):
        if isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stdout:
            root.removeHandler(h)
    if not any(isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr
               for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", action="store_true", help="print the lab ledger's status and cash-change log (quote-free)")
    parser.add_argument("--live-marks", action="store_true",
                        help="with --status: mark positions at live quotes (a provider pull; not routine)")
    group.add_argument("--set-starting-cash", type=float, metavar="N",
                       help="set the lab ledger's cash to N (only before the lab has traded)")
    parser.add_argument("--reason", default="", help="why (required with --set-starting-cash)")
    parser.add_argument("--actor", default=None, help="who (default: the OS user name)")
    args = parser.parse_args(argv)
    if args.live_marks and not args.status:
        parser.error("--live-marks only applies to --status")

    if args.status:
        _route_logging_to_stderr()
        print(json.dumps(_status(live_marks=args.live_marks), indent=2, default=str))
        return 0
    actor = args.actor or getpass.getuser()
    result = _lab.set_starting_cash(args.set_starting_cash, actor=actor, reason=args.reason)
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
