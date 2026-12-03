"""scripts/paper_sleeves_ledger.py -- inspect the paper-sleeves ledger, or change
its starting cash before it has traded (execution/paper_sleeves_ledger.py).

    python scripts/paper_sleeves_ledger.py --status
    python scripts/paper_sleeves_ledger.py --set-starting-cash 1000000 --reason "operator sizing"

``--status`` reads the databases only (no quote fetch, so no FMP call): whether
the ledger is available, the switch date, whether the switch marker is recorded
and its UTC instant (the honest switch time), whether sleeve entries have moved
off the main account, the sleeves ledger's cash and activity counts, the
sleeve positions per family on each ledger (gross at cost, not marked), and
the cash-change log.

``--set-starting-cash`` works only while the sleeves ledger has no orders,
positions or closed trades. Every change is recorded (who, when, old, new,
why) in the sleeves database's ``paper_sleeves_cash_changes`` table. Paper
only: nothing here touches the main paper account's cash, real money or
Robinhood.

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

from execution import paper_sleeves_ledger as _sleeves  # noqa: E402


def _status() -> dict:
    out = dict(_sleeves.sleeves_status())
    out["cash_changes"] = _sleeves.cash_changes()
    return out


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", action="store_true",
                       help="print the sleeves ledger's status, switch state and cash-change log")
    group.add_argument("--set-starting-cash", type=float, metavar="N",
                       help="set the sleeves ledger's cash to N (only before it has traded)")
    parser.add_argument("--reason", default="", help="why (required with --set-starting-cash)")
    parser.add_argument("--actor", default=None, help="who (default: the OS user name)")
    args = parser.parse_args(argv)

    if args.status:
        print(json.dumps(_status(), indent=2, default=str))
        return 0
    actor = args.actor or getpass.getuser()
    result = _sleeves.set_starting_cash(args.set_starting_cash, actor=actor, reason=args.reason)
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
