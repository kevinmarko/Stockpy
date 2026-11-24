"""Auto-adopt a rule study's frozen winner on the paper pipeline (Stage 3).

Default run: for each active rule study, apply the recommended arm's one rule
when its frozen read says ADOPT and every condition in
``execution/rule_study_promotion.py`` holds. Paper only; writes only the
allowlisted ``PAPER_PIPELINE_*`` keys through the runtime-flags store. A
frozen ADOPT read older than 30 ET sessions is not applied: the study is
settled as ``expired`` (decide by hand).

  --dry-run        decide and print; write no setting, no audit row, no alert
  --status         print the audit table (``rule_study_promotions``)
  --rollback <id>  undo one applied promotion (restores the previous override,
                   or removes it); refused if the live value changed since, or
                   if the recorded previous override equals the value written
                   (a no-op restore)
  --json           machine-readable output

Exit code: 0 = ok / nothing to do, 2 = a promotion or rollback was refused or
failed (an unreadable audit table included), or a read expired this run.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from execution import rule_study_promotion as _promo  # noqa: E402


def _fmt(r: "_promo.PromotionResult") -> str:
    change = f" {r.key}: {r.value_before!r} -> {r.value_after!r}" if r.key else ""
    arm = f" arm {r.arm}" if r.arm else ""
    tag = " [dry run]" if r.dry_run else ""
    return f"{r.study_id}{arm}: {r.status}{tag} - {r.reason}{change}"


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="decide and print; write nothing")
    ap.add_argument("--status", action="store_true", help="print the audit table")
    ap.add_argument("--rollback", type=int, default=None, metavar="ID", help="undo promotion ID")
    ap.add_argument("--json", action="store_true", help="JSON output")
    args = ap.parse_args(argv)

    if args.status:
        rows = _promo.status_rows()
        if args.json:
            print(json.dumps({"rows": rows}, indent=2, default=str))
        elif not rows:
            print("no promotion rows")
        else:
            for r in rows:
                print(f"#{r['id']} {r['study_id']} arm {r['arm']} {r['key']}: {r['status']} "
                      f"({r['value_before']} -> {r['value_after']}) {r['reason']} [{r['updated_at']}]")
        return 0

    if args.rollback is not None:
        results = [_promo.rollback(args.rollback, dry_run=args.dry_run)]
    else:
        results = _promo.run_all(dry_run=args.dry_run)

    bad = any(r.status in _promo.BAD_STATUSES for r in results)
    if args.json:
        print(json.dumps({"ok": not bad, "results": [r.as_dict() for r in results]}, indent=2, default=str))
    else:
        for r in results:
            print(_fmt(r))
    return 2 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
