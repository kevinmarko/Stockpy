"""Activate the next queued rule study when a slot frees (paper shadow only).

The queue and its rules: ``execution/rule_study_queue.py`` and
``execution/rule_studies.py::STUDY_QUEUE`` (S4, then S6, then S5). Runs on the
weekday 18:15 ET timer ``scripts/com.investyo.daily-rule-evidence.plist``,
after the promotion. A study holds a slot until its shadow read freezes; the
first queued study activates (a write-once activation record, a push and a
draft dated note) only when its collection code exists, every study it waits
for has settled, and a slot is free. Strict order: a head that cannot activate
holds the queue. It writes no setting, places no order and never deactivates a
study. ``RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED`` off: report only.

  --status    print the queue and the slots; write nothing
  --dry-run   decide and print; write nothing, push nothing
  --json      machine-readable output

Exit code: 0 = ok; 2 = more studies hold slots than MAX_ACTIVE_STUDIES, an
activation record is unreadable, stale or orphaned, or a write failed.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from execution import rule_study_queue as rq  # noqa: E402
from execution import rule_studies as rs  # noqa: E402


def format_queue(out: Dict[str, Any]) -> str:
    holders = out.get("holders") or []
    lines = [f"Rule-study slots: {len(holders)} of {out.get('max')} held"
             + (" (OVER THE CAP: nothing activates)" if out.get("over_cap") else "")]
    for h in holders:
        lines.append(f"  {h['study_id']}: {h['why']}")
    lines.append("Queue (strict order):")
    for r in out.get("rows") or []:
        extra = ""
        if r.get("activated_at"):
            extra = f", activated {r['activated_at']}, collecting from {r.get('start_date')}"
        lines.append(f"  {r['position']}. {r['study_id']}: {r['state']}"
                     + (f" ({r['reason']})" if r.get("reason") else "") + extra)
    if out.get("activated"):
        lines.append("Activated now: " + ", ".join(out["activated"]))
    if not out.get("enabled", True):
        lines.append("RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED is off: report only.")
    for e in out.get("errors") or []:
        lines.append(f"ERROR: {e}")
    return "\n".join(lines)


def status() -> Dict[str, Any]:
    p = rq.plan()
    rows: List[Dict[str, Any]] = p["rows"]
    ok = not p["over_cap"] and not any(r["state"] in rs.SLOT_HOLDING_BAD_STATES for r in rows)
    from settings import settings  # noqa: PLC0415

    enabled = bool(getattr(settings, "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED", False))
    return {"ok": ok, "enabled": enabled, "dry_run": True, "activated": [], "rows": rows,
            "holders": p["holders"], "max": p["max"], "over_cap": p["over_cap"], "errors": []}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--status", action="store_true", help="print the queue and the slots; write nothing")
    ap.add_argument("--dry-run", action="store_true", help="decide and print; write and push nothing")
    ap.add_argument("--json", action="store_true", help="JSON output")
    args = ap.parse_args(argv)
    out = status() if args.status else rq.activate_due(dry_run=args.dry_run)
    if args.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        print(format_queue(out))
    return 0 if out.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
