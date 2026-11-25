"""
scripts/sleeve_ic_crosscheck.py
===============================
Read-only weekly cross-check: each signal module's paper sleeve return
(``module/<name>``, ``execution/module_sleeves.py``) vs its live panel IC
(``signals/dynamic_weights.py::module_ic_stats`` on ``signal_module_scores_daily``)
over the same trailing window, with the rank correlation across modules and
flags where the two disagree strongly. Logic: ``signals/sleeve_ic_crosscheck.py``;
how to read it: ``docs/signals/README.md`` ("Sleeve vs IC cross-check").

Usage::

    python scripts/sleeve_ic_crosscheck.py              # last 4 weeks, table
    python scripts/sleeve_ic_crosscheck.py --weeks 8
    python scripts/sleeve_ic_crosscheck.py --json
    python scripts/sleeve_ic_crosscheck.py --end 2026-11-21

Never writes and never changes weights or sleeves. Exit code 0 on success
(flags are information, not failure), 1 when the read itself failed.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def main(argv: Optional[List[str]] = None) -> int:
    from signals.sleeve_ic_crosscheck import DEFAULT_WEEKS, collect_crosscheck, render

    ap = argparse.ArgumentParser(description="Module sleeve return vs panel IC cross-check (read-only).")
    ap.add_argument("--weeks", type=int, default=DEFAULT_WEEKS, help="trailing window in weeks")
    ap.add_argument("--end", default=None, help="window end (ISO date/datetime, UTC); default now")
    ap.add_argument("--json", action="store_true", help="machine-readable JSON")
    args = ap.parse_args(argv)
    out = collect_crosscheck(weeks=args.weeks, end=args.end)
    print(json.dumps(out, indent=2, allow_nan=False, default=str) if args.json else "\n".join(render(out)))
    return 1 if out.get("error") else 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
