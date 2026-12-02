"""
scripts/lab_sleeves.py
======================
The operator's tool for the paper lab's sleeves (C1 PR 2): see which sleeves
trade, their latest safety-stop evaluation and any pause, and **un-pause** a
sleeve a safety stop paused.

A safety stop (``execution/lab_safety_stops.py``; lab_README "Safety stops")
holds a sleeve's positions and stops its orders; it keeps being marked. Only
the operator un-pauses it, here, with who and why. The stops re-arm from that
day and the sleeve trades again at its next scheduled rebalance. The pause row
is never deleted; the un-pause fills its ``unpaused_*`` fields. An agent never
runs ``--unpause`` on its own judgment: it is the operator's decision.

Paper lab only: no order is placed, no real money, no Robinhood.

Usage::

    python scripts/lab_sleeves.py --status [--json]
    python scripts/lab_sleeves.py --preview [--json]   # the orders the next fill day would send
    python scripts/lab_sleeves.py --unpause lab/l5_short_term_reversal/losers --actor kevin \\
        --reason "checked the fills: a vendor gap, not a bug"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from execution import lab_eligibility as le  # noqa: E402
from execution import lab_safety_stops as ss  # noqa: E402
from execution import lab_sleeve_ids  # noqa: E402


#: lab_README "Before a read date": no treatment-versus-control difference is
#: shown before a read. The worse-than-control stop's value IS that difference,
#: so the status shows only whether it was measured and whether it tripped,
#: unless the sleeve has a pause row (then the evidence is the point). The value
#: stays in the stored evaluation row (lr043).
_REDACTED = "hidden before a read date (lab_README no-peeking rule); measured and tripped are shown"


def _no_peek(results: list, has_pause: bool) -> list:
    if has_pause:
        return results
    out = []
    for r in results:
        if isinstance(r, dict) and r.get("stop") == ss.STOP_WORSE_THAN_CONTROL and r.get("measured"):
            r = {**r, "value": None, "reason": _REDACTED}
        out.append(r)
    return out


def status(output_dir: Path) -> Dict[str, Any]:
    trading = le.trading_sleeves(output_dir)
    ids = sorted(trading)
    pauses = ss.read_pauses(None)
    evals = ss.read_evaluations(ids) if ids else []
    out: Dict[str, Any] = {"trading": {}, "pauses": pauses if pauses is not None else "unreadable",
                           "open_pauses": []}
    for sid in ids:
        latest = None
        for r in evals or []:
            if r.get("sleeve_id") == sid:
                latest = r
        # Unreadable pause table: show nothing that could be a difference.
        has_pause = pauses is not None and any(p.get("sleeve_id") == sid for p in pauses)
        out["trading"][sid] = {
            "start": trading[sid].start.isoformat(),
            "paused": bool(pauses is not None and ss.open_pause(pauses, sid) is not None),
            "last_evaluation": ({"session_date": latest.get("session_date"), "current": latest.get("current"),
                                 "results": _no_peek(json.loads(latest.get("results") or "[]"), has_pause)}
                                if latest else None),
        }
    if pauses:
        out["open_pauses"] = [p for p in pauses if p.get("unpaused_at") is None]
    return out


def _lines(st: Dict[str, Any]) -> list:
    lines = []
    if not st["trading"]:
        lines.append("No lab sleeve trades yet (see scripts/lab_sleeve_build.py --status).")
    for sid, row in st["trading"].items():
        ev = row["last_evaluation"]
        head = f"{sid}: from {row['start']}" + (" -- PAUSED" if row["paused"] else "")
        lines.append(head)
        if ev is None:
            lines.append("    no stop evaluation yet")
            continue
        lines.append(f"    stops evaluated for {ev['session_date']} ({'current' if ev['current'] else 'NOT current'})")
        for r in ev["results"]:
            lines.append(f"      {r['stop']}: {'TRIPPED' if r['triggered'] else 'ok'} -- {r['reason']}")
    if st["pauses"] == "unreadable":
        lines.append("The pause table cannot be read (every lab sleeve is held: fail closed).")
    for p in st["open_pauses"]:
        lines.append(f"OPEN PAUSE #{p['id']} {p['sleeve_id']}: {p['stop']} on {p['session_date']} "
                     f"(value {p['value']}, threshold {p['threshold']})")
    return lines


def preview(output_dir: Path, **kw: Any) -> Dict[str, Any]:
    """``execution/lab_sleeves.py::run_lab_sleeves`` with ``preview=True``: each
    trading sleeve's latest target (a fill day ahead included) planned at live
    quotes against its lab positions. No plan file, no order, no push."""
    import asyncio

    from execution.lab_sleeves import run_lab_sleeves

    return asyncio.run(run_lab_sleeves(output_dir=output_dir, preview=True, **kw)).to_dict()


def _preview_lines(rep: Dict[str, Any]) -> list:
    lines = [f"Preview for {rep.get('session_date')} (nothing written, ordered or pushed)"]
    if rep.get("reason"):
        lines.append(f"  {rep['reason']}")
    for s in rep.get("sleeves") or []:
        orders = s.get("orders") or []
        head = f"{s['strategy_id']}: " + (s.get("skip") or f"fill {s.get('fill_day')}, NAV {s.get('nav')}, "
                                          f"{len(orders)} orders")
        lines.append(head)
        for o in orders[:10]:
            lines.append(f"    {o['side']} {o['qty']} {o['symbol']}")
        if len(orders) > 10:
            lines.append(f"    ... {len(orders) - 10} more")
    return lines


def default_output_dir() -> Path:
    from settings import settings

    return Path(settings.OUTPUT_DIR)


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="lab_sleeves", description="Paper lab sleeves: status and un-pause.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="print the sleeves, stops and pauses (default)")
    mode.add_argument("--unpause", metavar="SLEEVE_ID", default=None, help="un-pause one paused sleeve")
    mode.add_argument("--preview", action="store_true",
                      help="plan each trading sleeve's latest target at live quotes; writes, orders and "
                           "pushes nothing")
    p.add_argument("--actor", default=None, help="--unpause: who is un-pausing")
    p.add_argument("--reason", default=None, help="--unpause: why")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    if args.unpause:
        if not lab_sleeve_ids.is_lab_strategy(args.unpause):
            print(f"{args.unpause!r} is not a lab sleeve id (lab/<group>/<arm>)", file=sys.stderr)
            return 1
        res = ss.unpause(args.unpause.strip().lower(), actor=args.actor, reason=args.reason)
        print(json.dumps(res, indent=2, default=str) if args.json else res["reason"])
        return 0 if res.get("ok") else 1
    if args.preview:
        rep = preview(args.output_dir or default_output_dir())
        print(json.dumps(rep, indent=2, default=str) if args.json else "\n".join(_preview_lines(rep)))
        return 0 if rep.get("ran") else 1
    st = status(args.output_dir or default_output_dir())
    print(json.dumps(st, indent=2, default=str) if args.json else "\n".join(_lines(st)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    from scripts._bootstrap import bootstrap

    bootstrap()
    raise SystemExit(main())
