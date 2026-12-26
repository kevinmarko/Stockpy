"""scripts/options_shadow_status.py -- progress of study O1 (the options
recorder and no-cash shadow book, ``docs/experiments/o1_options_shadow.md``).

    python scripts/options_shadow_status.py [--json]

Prints counts, trades not yet closed, missing sessions, missed outcomes, and
trades that need an operator decision. It prints no P&L and no
difference between an arm and its control: the study is not read before its
date. Reads only. Exit 0, or 1 when the store cannot be read.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from data.options_snapshot_store import OptionsSnapshotStore  # noqa: E402
from execution.options_shadow_status import status  # noqa: E402


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        out = status(OptionsSnapshotStore(readonly=True))
    except Exception as exc:  # noqa: BLE001 -- unavailable, never an invented zero
        print(f"options shadow status unavailable: {type(exc).__name__}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"Study O1: entries from {out['start_date']}")
    print(f"Snapshots: {out['snapshots']} ({out['first_session']} to {out['last_session']})")
    print(f"Missing sessions ({len(out['missing_sessions'])}): {', '.join(out['missing_sessions']) or 'none'}")
    for arm, counts in out["arms"].items():
        print(f"{arm}: {counts['open']} open, {counts['exited']} exited (P&L pending), {counts['closed']} closed")
    for trade in out["unfinished_trades"]:
        print("  " + ", ".join(f"{k}={v}" for k, v in trade.items() if v is not None))
    for trade in out["needs_operator"]:
        print(f"Needs an operator decision: {trade['arm']} expired {trade['expiry']} and has no close "
              "(unscheduled market closure?)")
    print(f"Missed outcomes: {len(out['missed'])}")
    for row in out["missed"]:
        print(f"  {row['session']} {row['arm']} {row['phase']}: {row['reason']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
