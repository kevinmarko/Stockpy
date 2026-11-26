"""scripts/paper_lab_ledger.py -- inspect the paper-lab ledger, or change its
starting cash before the lab has traded (execution/paper_lab_ledger.py).

    python scripts/paper_lab_ledger.py --status
    python scripts/paper_lab_ledger.py --set-starting-cash 100000 --reason "operator sizing, 2026-11-26"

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
import sys
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from execution import paper_lab_ledger as _lab  # noqa: E402


def _status() -> dict:
    out = dict(_lab.lab_status())
    store = _lab.open_lab_store(readonly=True)
    if store is None:
        out.update({"cash": None, "equity": None})
    else:
        try:
            acc = store.get_account()
            out.update({"cash": acc.cash, "equity": acc.equity})
        finally:
            store.release()
    out["cash_changes"] = _lab.cash_changes()
    return out


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", action="store_true", help="print the lab ledger's status and cash-change log")
    group.add_argument("--set-starting-cash", type=float, metavar="N",
                       help="set the lab ledger's cash to N (only before the lab has traded)")
    parser.add_argument("--reason", default="", help="why (required with --set-starting-cash)")
    parser.add_argument("--actor", default=None, help="who (default: the OS user name)")
    args = parser.parse_args(argv)

    if args.status:
        print(json.dumps(_status(), indent=2, default=str))
        return 0
    actor = args.actor or getpass.getuser()
    result = _lab.set_starting_cash(args.set_starting_cash, actor=actor, reason=args.reason)
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
