"""execution/options_shadow_status.py -- progress of study O1 (``docs/experiments/o1_options_shadow.md``).

Counts, unfinished trades, missing sessions, missed outcomes and trades that need an operator
decision. Never a P&L or a difference between an arm and its control: the study is not read
before its date. Reads only. Used by ``scripts/options_shadow_status.py`` and the app's
scoreboard (``pilots/lab_scoreboard.py``).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from data import options_snapshot_store as snapshot_store
from data.options_snapshot_store import (
    OUTCOME_MISSED,
    STATUS_CLOSED,
    STATUS_EXITED,
    STATUS_OPEN,
    OptionsSnapshotStore,
)
from execution.options_shadow_rules import ARMS, START_DATE, UNDERLYING
from shared.market_hours import et_session_date, has_regular_session_closed, is_nyse_trading_day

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


def status(store: Optional[OptionsSnapshotStore], now: Optional[datetime] = None) -> Dict[str, Any]:
    """``store=None`` means nothing has been recorded yet (no database)."""
    now = now or datetime.now(timezone.utc)
    sessions = store.snapshot_sessions(UNDERLYING) if store else []
    trades = store.trades() if store else []
    runs = store.runs() if store else []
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
                    "reason": r["reason"]} for r in runs if r["outcome"] == OUTCOME_MISSED],
        # The holiday calendar is unavailable: missing_sessions cannot be known.
        "calendar_unknown": is_nyse_trading_day(et_session_date(now)) is None,
    }


def read_status(now: Optional[datetime] = None) -> Dict[str, Any]:
    """:func:`status` of the configured store, read-only. A database file that does not exist
    yet is "nothing recorded"; one that cannot be read raises."""
    from db_config import sqlite_file_path

    url, _reason = snapshot_store.resolve_options_snapshot_database_url()
    path = sqlite_file_path(url) if url else None
    if path is not None and not Path(path).exists():
        return status(None, now)
    store = OptionsSnapshotStore(readonly=True)
    try:
        return status(store, now)
    finally:
        store.engine.dispose()
