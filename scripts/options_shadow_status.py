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
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from data.options_snapshot_store import (  # noqa: E402
    OUTCOME_MISSED,
    STATUS_CLOSED,
    STATUS_EXITED,
    STATUS_OPEN,
    OptionsSnapshotStore,
)
from execution.options_shadow_rules import ARMS, START_DATE, UNDERLYING  # noqa: E402
from shared.market_hours import et_session_date, has_regular_session_closed, is_nyse_trading_day  # noqa: E402

#: An expired trade without a close after this many days will not get one by
#: waiting (a long weekend is four): the expiry session probably never traded.
SETTLEMENT_OVERDUE_DAYS = 4
_TRADE_KEYS = ("arm", "status", "entry_session", "expiry", "short_strike", "long_strike", "pending_reason")


def _public(trade: Dict[str, Any]) -> Dict[str, Any]:
    return {k: (v.isoformat() if isinstance(v := trade[k], date) else v) for k in _TRADE_KEYS}


def _missing_sessions(sessions: List[date], now: datetime) -> List[str]:
    if not sessions:
        return []
    last = et_session_date(now)
    if not has_regular_session_closed(now):
        last -= timedelta(days=1)
    have = set(sessions)
    days = (sessions[0] + timedelta(days=i) for i in range((last - sessions[0]).days + 1))
    return [d.isoformat() for d in days if is_nyse_trading_day(d) is True and d not in have]


def status(store: OptionsSnapshotStore, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    sessions = store.snapshot_sessions(UNDERLYING)
    trades = store.trades()
    overdue = et_session_date(now) - timedelta(days=SETTLEMENT_OVERDUE_DAYS)
    return {
        "start_date": START_DATE.isoformat(),
        "snapshots": len(sessions),
        "first_session": sessions[0].isoformat() if sessions else None,
        "last_session": sessions[-1].isoformat() if sessions else None,
        "missing_sessions": _missing_sessions(sessions, now),
        "arms": {arm: {s: sum(1 for t in trades if t["arm"] == arm and t["status"] == s)
                       for s in (STATUS_OPEN, STATUS_EXITED, STATUS_CLOSED)} for arm in ARMS},
        "unfinished_trades": [_public(t) for t in trades if t["status"] != STATUS_CLOSED],
        "needs_operator": [_public(t) for t in trades
                           if t["status"] == STATUS_OPEN and t["expiry"] < overdue],
        "missed": [{"session": r["session_date"].isoformat(), "arm": r["arm"], "phase": r["phase"],
                    "reason": r["reason"]} for r in store.runs() if r["outcome"] == OUTCOME_MISSED],
    }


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
