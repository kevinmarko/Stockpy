"""sizing/kelly_pace.py -- how fast the Kelly sample is filling, and when it may be full.

Read-only observability (backlog F5, ``.claude/improvement_backlog_2026_11.md``).
Production Kelly (``sizing/kelly.py::aggregate_kelly_lower_bound``) stays disabled
until its sample holds ``sizing.kelly.MIN_TRADES_REQUIRED`` clean model trades
entered on or after ``settings.KELLY_SAMPLE_START_DATE``. This module counts that
sample the SAME way (same ledger, same allowlist filter, same row cleaning, same
constants -- read from the code, never re-typed) and reports:

* ``n_sample`` -- qualifying closed trades now (what Kelly counts);
* ``kelly_min_trades`` -- ``sizing.kelly.MIN_TRADES_REQUIRED``;
* ``trades_needed`` -- ``max(0, kelly_min_trades - n_sample)``;
* ``trades_per_week`` -- qualifying closes per week over a trailing window
  (default 4 weeks, clipped to start at ``KELLY_SAMPLE_START_DATE``);
* ``projected_date`` -- ``now + trades_needed / trades_per_week`` weeks.

Honesty (CONSTRAINT #4): ``projected_date`` is ``None`` with ``status:
"unavailable"`` and a ``reason`` whenever it cannot be projected honestly -- a
pace of 0, fewer than ``min_weeks`` (default 2) weeks of data in the window, or a
sample start in the future. ``status: "reached"`` when nothing is needed. A
straight-line projection assumes the recent pace continues; it is a planning aid,
not a forecast.

Nothing here changes what Kelly reads or how it sizes. Never raises
(CONSTRAINT #6): a failed read is ``status: "unavailable"`` with the error.
Imports are lazy so importing this module costs nothing.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Optional

logger = logging.getLogger(__name__)

__all__ = ["pace_and_eta", "collect_kelly_pace", "DEFAULT_WINDOW_WEEKS", "DEFAULT_MIN_WEEKS"]

#: Trailing window over which the pace is measured.
DEFAULT_WINDOW_WEEKS = 4
#: A projection needs at least this many weeks of observed window (a pace read
#: off a few days is noise, so no date is shown below it).
DEFAULT_MIN_WEEKS = 2.0
#: Kelly's lookback (``aggregate_kelly_lower_bound(lookback_trades=100)``).
#: ``n_sample`` is capped at it exactly as Kelly caps its sample.
_KELLY_LOOKBACK_TRADES = 100

BASIS = (
    "transactions `trades` ledger (what production Kelly reads), allowlisted model "
    "strategies, no option contracts or EXCLUDED_TRADES, entered on/after "
    "KELLY_SAMPLE_START_DATE, rows with unusable prices dropped; pace = qualifying "
    "closes (by exit time) per week over the trailing window; straight-line projection"
)


def _utc(value: Any) -> Optional[datetime]:
    """ISO string / datetime / pandas Timestamp -> aware UTC datetime (naive = UTC)."""
    if value is None:
        return None
    try:
        if hasattr(value, "to_pydatetime"):
            try:
                if value != value:  # NaT
                    return None
            except Exception:  # noqa: BLE001
                pass
            value = value.to_pydatetime()
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _unavailable(base: Dict[str, Any], reason: str) -> Dict[str, Any]:
    base.update(status="unavailable", reason=reason, projected_date=None)
    return base


def pace_and_eta(
    exit_times: Iterable[Any],
    n_sample: int,
    *,
    min_required: int,
    since: Any,
    now: datetime,
    window_weeks: int = DEFAULT_WINDOW_WEEKS,
    min_weeks: float = DEFAULT_MIN_WEEKS,
) -> Dict[str, Any]:
    """Pure pace / ETA math (see the module docstring).

    ``exit_times``: exit timestamps of the qualifying sample trades (any order;
    unparseable ones are counted in ``n_exit_unknown`` and left out of the pace;
    ones after ``now`` are ignored). ``since``: the Kelly sample start (None = no
    cut). ``now`` must be timezone-aware or is taken as UTC.
    """
    now = _utc(now) or datetime.now(timezone.utc)
    since_dt = _utc(since) if since not in (None, "") else None
    n_sample = max(0, int(n_sample))
    min_required = max(0, int(min_required))
    needed = max(0, min_required - n_sample)
    window_weeks = max(1, int(window_weeks))

    start = now - timedelta(weeks=window_weeks)
    if since_dt is not None and since_dt > start:
        start = since_dt
    observed_weeks = (now - start).total_seconds() / (7 * 86400.0)

    exits = [_utc(t) for t in exit_times]
    n_unknown = sum(1 for t in exits if t is None)
    n_window = sum(1 for t in exits if t is not None and start <= t <= now)

    out: Dict[str, Any] = {
        "status": None,
        "reason": None,
        "kelly_min_trades": min_required,
        "kelly_sample_start_date": None if since_dt is None else since_dt.date().isoformat(),
        "n_sample": n_sample,
        "trades_needed": needed,
        "window_weeks": window_weeks,
        "window_start": start.isoformat(),
        "window_end": now.isoformat(),
        "observed_weeks": round(observed_weeks, 3) if observed_weeks > 0 else 0.0,
        "n_closed_in_window": n_window,
        "n_exit_unknown": n_unknown,
        "trades_per_week": None,
        "projected_date": None,
        "basis": BASIS,
    }
    if observed_weeks <= 0:
        return _unavailable(out, f"the Kelly sample starts {out['kelly_sample_start_date']}, "
                                 "after now: no data yet")
    pace = n_window / observed_weeks
    out["trades_per_week"] = pace
    if needed == 0:
        out.update(status="reached",
                   reason=f"the sample already holds {n_sample} >= {min_required} trades")
        return out
    if observed_weeks < float(min_weeks):
        return _unavailable(out, f"only {observed_weeks:.1f} weeks of data in the window "
                                 f"(projection needs >= {float(min_weeks):g})")
    if n_window == 0:
        return _unavailable(out, f"pace is 0: no qualifying trade closed in the last "
                                 f"{observed_weeks:.1f} weeks")
    eta = now + timedelta(weeks=needed / pace)
    out.update(status="projected", projected_date=eta.date().isoformat(),
               reason=f"{needed} more trades at {pace:.2f}/week (straight line from the "
                      f"last {observed_weeks:.1f} weeks)")
    return out


def collect_kelly_pace(
    closed_df: Any = None,
    *,
    now: Optional[datetime] = None,
    window_weeks: int = DEFAULT_WINDOW_WEEKS,
    min_weeks: float = DEFAULT_MIN_WEEKS,
) -> Dict[str, Any]:
    """Read the ledger Kelly reads and return :func:`pace_and_eta`. Never raises.

    ``closed_df`` (tests): a transactions ``closed_trades_df()``-shaped frame;
    default reads ``TransactionsStore(readonly=True)``. That store returns an
    empty frame on a read error, so an unreadable ledger reads as "no trades"
    (pace 0 -> unavailable), never as a projected date.
    """
    try:
        from execution.model_trade_policy import filter_model_trades, group_round_trips_df
        from settings import settings
        from sizing.kelly import MIN_TRADES_REQUIRED, _recent_clean_returns

        since = str(getattr(settings, "KELLY_SAMPLE_START_DATE", "") or "").strip() or None
        if closed_df is None:
            from transactions_store import TransactionsStore

            closed_df = TransactionsStore(readonly=True).closed_trades_df()
        exit_times: list = []
        n_sample = 0
        if closed_df is not None and not getattr(closed_df, "empty", True):
            required = {"entry_price", "exit_price", "side", "exit_ts"}
            missing = required - set(closed_df.columns)
            if missing:
                raise ValueError(f"closed trades missing columns {sorted(missing)}")
            # The same sample Kelly counts (sizing/kelly.py): the model-trade
            # filter, then the partial closes of one position merged into one
            # trade, so 12 positions closed over 3 fills each read as 12.
            sample = group_round_trips_df(
                filter_model_trades(closed_df, strategy_col="strategy", since=since)
            )
            if sample is not None and not sample.empty:
                # The same cleaning Kelly applies before counting (all rows, then
                # Kelly's own lookback cap for the count).
                clean = _recent_clean_returns(sample, len(sample))
                exit_times = list(sample.loc[clean.index, "exit_ts"])
                n_sample = min(len(clean), _KELLY_LOOKBACK_TRADES)
        return pace_and_eta(
            exit_times, n_sample, min_required=MIN_TRADES_REQUIRED, since=since,
            now=now or datetime.now(timezone.utc), window_weeks=window_weeks, min_weeks=min_weeks,
        )
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("kelly pace unavailable: %s", exc)
        return {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"[:300],
                "projected_date": None, "trades_per_week": None, "n_sample": None,
                "trades_needed": None, "kelly_min_trades": None, "basis": BASIS}
