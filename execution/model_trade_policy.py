"""Which closed trades count as MODEL outcomes -- one rule for every learner.

Production Kelly sizing (``sizing/kelly.py``), the scoring Edge Ratio
(``evaluation_engine.scoring_edge_ratios``), the ML ``paper_*`` features
(``ml/training_data.py``) and the paper -> ``trades`` bridge
(``data/paper_account_store.py``) all learn from closed trades. They must
agree on which trades are evidence about the model, or a discretionary click,
a hedge leg, a forward-test sleeve or a trade the operator ruled out leaks
into one of them (2026-11-23 paper-feedback review).

The rule (allowlist, not denylist -- a new strategy id is NOT evidence until
it is named here):

* the trade's strategy id is in ``settings.MODEL_TRADE_STRATEGIES``
  (default ``["main_pipeline"]``), case-insensitive;
* it is not an option contract;
* it is not in :data:`EXCLUDED_TRADES` (operator-ruled-out trades, each with
  a dated reason; the feature-freeze count uses the same table);
* it is not an UNVERIFIED close: a row whose ``unverified_reason`` is set
  (an unresolved ``paper_trade_exclusions`` marker, written when a late stock
  split's replay cannot match the close to the order history --
  ``data/paper_account_store.py::_mark_unverified_closes``). The producers
  attach it (``PaperAccountStore.get_full_closed_trades``,
  ``TransactionsStore.closed_trades_df``, the probe gate's SQL) with
  :func:`read_unverified_closes`; resolving the marker counts the trade again.

One position round trip is ONE outcome (:func:`merge_round_trips` /
:func:`group_round_trips_df`): an exit the paper participation cap spread over
several cycles writes one closed-trade row (and one bridged ``trades`` row) per
partial reduction, all with the position's ``entry_ts``. The feature-freeze
count and the production Kelly sample merge them, after the filter above, into
one trade (review of #1461). The ledgers themselves are never rewritten.

Stdlib + pandas only; never raises from the filter helpers (a bad frame
degrades to an empty one, CONSTRAINT #6).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

__all__ = [
    "EXCLUDED_TRADES",
    "model_strategies",
    "is_model_strategy",
    "excluded_trade_reason",
    "filter_model_trades",
    "merge_round_trips",
    "group_round_trips_df",
    "is_partial_close",
    "PARTIAL_CLOSE_NOTE",
    "UNVERIFIED_CLOSES_TABLE",
    "UNVERIFIED_MARKERS_UNREADABLE",
    "UnverifiedMarkersUnreadable",
    "read_unverified_closes",
    "unverified_reason",
    "row_exclusion_reason",
]

#: Pipeline-tagged trades the operator ruled out, keyed by
#: ``(paper_closed_trades.trade_id, symbol, entry_ts in UTC ISO)``. Symbol and
#: entry time guard against a reused id in another DB. Each needs a dated
#: reason; the rows stay in their ledgers and are reported as excluded, never
#: silently dropped. The transactions ``trades`` ledger has its own ids, so a
#: bridged copy is matched on ``(symbol, entry_ts)`` alone.
EXCLUDED_TRADES: Dict[tuple, str] = {
    (2, "SPY", "2026-09-30T14:34:25.398092+00:00"): (
        "2026-10-11 operator: SPY was only fetched as the benchmark and leaked into "
        "the daemon universe (docs/known_issues/daemon_benchmark_spy_leak.md)"
    ),
}


#: Paper-ledger table of closes whose booked result could not be verified
#: (``data/paper_account_store.py::PaperTradeExclusion``). Only rows with
#: ``resolved_at IS NULL`` exclude a trade.
UNVERIFIED_CLOSES_TABLE = "paper_trade_exclusions"

#: The ``unverified_reason`` a producer puts on EVERY row when the marker
#: table exists but cannot be read, where it must fail closed (the Kelly
#: ledger read, ``TransactionsStore.closed_trades_df``): no row is evidence
#: until the markers can be read again. Reports disclose instead
#: (``exclusions_unreadable``).
UNVERIFIED_MARKERS_UNREADABLE = (
    "unverified-close markers (paper_trade_exclusions) could not be read: "
    "not counted until they can be"
)


class UnverifiedMarkersUnreadable(RuntimeError):
    """The ``paper_trade_exclusions`` table exists but could not be read."""


def read_unverified_closes(conn: Any, *, key: str = "paper") -> Dict[int, str]:
    """Unresolved unverified-close markers as ``{trade_id: reason}``.

    ``conn``: a SQLAlchemy Connection (or Engine) on the paper database.
    ``key="paper"`` keys by ``paper_closed_trades.trade_id``; ``key="bridged"``
    by the transactions ``trades.trade_id`` the close was bridged into
    (``paper_closed_trades.bridged_trade_id``, the same database), for the
    Kelly ledger. ``{}`` when the table (or, for ``bridged``,
    ``paper_closed_trades``) does not exist: no marker can have been written.
    Raises :class:`UnverifiedMarkersUnreadable` on any other failure, so each
    caller chooses to fail closed or to disclose (never a silent count)."""
    if key not in ("paper", "bridged"):
        raise ValueError(f"unknown key {key!r}")
    try:
        from sqlalchemy import inspect, text
        from sqlalchemy.engine import Engine

        if isinstance(conn, Engine):
            with conn.connect() as c:
                return read_unverified_closes(c, key=key)
        insp = inspect(conn)
        if not insp.has_table(UNVERIFIED_CLOSES_TABLE):
            return {}
        if key == "paper":
            sql = (f"SELECT trade_id, reason FROM {UNVERIFIED_CLOSES_TABLE} "  # nosec B608 -- constant
                   "WHERE resolved_at IS NULL")
        else:
            if not insp.has_table("paper_closed_trades"):
                return {}
            sql = (f"SELECT c.bridged_trade_id, m.reason FROM {UNVERIFIED_CLOSES_TABLE} m "  # nosec B608
                   "JOIN paper_closed_trades c ON c.trade_id = m.trade_id "
                   "WHERE m.resolved_at IS NULL AND c.bridged_trade_id IS NOT NULL")
        out: Dict[int, str] = {}
        for tid, reason in conn.execute(text(sql)):
            if tid is not None:
                out[int(tid)] = str(reason or "unverified close")
        return out
    except UnverifiedMarkersUnreadable:
        raise
    except Exception as exc:  # noqa: BLE001 -- re-raised as one type for the callers
        raise UnverifiedMarkersUnreadable(f"{type(exc).__name__}: {exc}"[:300]) from exc


def unverified_reason(row: Any) -> Optional[str]:
    """The row's unverified-close reason (``row["unverified_reason"]``) when
    it is a non-blank string, else None. Never raises."""
    try:
        value = row.get("unverified_reason") if hasattr(row, "get") else None
    except Exception:  # noqa: BLE001
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _parse_ts(value: Any) -> Optional[datetime]:
    """ISO string / datetime / Timestamp -> aware UTC datetime (naive = UTC), else None."""
    if value is None:
        return None
    try:
        if isinstance(value, pd.Timestamp):
            if pd.isna(value):
                return None
            value = value.to_pydatetime()
        if isinstance(value, datetime):
            dt = value
        else:
            dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def model_strategies() -> frozenset:
    """Lower-cased ``settings.MODEL_TRADE_STRATEGIES`` (``{"main_pipeline"}`` on any read failure)."""
    try:
        from settings import settings

        raw = getattr(settings, "MODEL_TRADE_STRATEGIES", None)
        if raw:
            return frozenset(str(s).strip().lower() for s in raw if str(s).strip())
    except Exception as exc:  # noqa: BLE001 - a settings read never blocks learning code
        logger.debug("model_strategies: settings unavailable (%s)", exc)
    return frozenset({"main_pipeline"})


def is_model_strategy(strategy_id: Any) -> bool:
    """True when ``strategy_id`` is an allowlisted model strategy. Never raises."""
    if strategy_id is None:
        return False
    sid = str(strategy_id).strip().lower()
    return bool(sid) and sid in model_strategies()


def excluded_trade_reason(
    symbol: Any, entry_ts: Any, trade_id: Any = None, *, match_trade_id: bool = True
) -> Optional[str]:
    """The operator's reason when this trade is in :data:`EXCLUDED_TRADES`, else None.

    ``match_trade_id=False`` matches on ``(symbol, entry_ts)`` only -- for the
    transactions ``trades`` ledger, whose ids are not the paper ledger's.
    """
    sym = str(symbol or "").strip().upper()
    entry = _parse_ts(entry_ts)
    if not sym or entry is None:
        return None
    for (ex_id, ex_symbol, ex_entry), reason in EXCLUDED_TRADES.items():
        if sym != ex_symbol or entry != _parse_ts(ex_entry):
            continue
        if match_trade_id and trade_id != ex_id:
            continue
        return reason
    return None


def row_exclusion_reason(row: Dict[str, Any], *, match_trade_id: bool = True) -> Optional[str]:
    """Why this closed-trade row is not model evidence on its own: its
    :data:`EXCLUDED_TRADES` reason, else its :func:`unverified_reason`, else
    None (round-trip spreading is the callers'). Never raises."""
    try:
        reason = excluded_trade_reason(row.get("symbol"), row.get("entry_ts"), row.get("trade_id"),
                                       match_trade_id=match_trade_id)
    except Exception:  # noqa: BLE001
        reason = None
    return reason if reason is not None else unverified_reason(row)


def _is_option_symbol(symbol: Any) -> bool:
    """Paper option-contract symbol (``"AAPL 2026-12-18 $200 C"`` style) -- the
    same test as ``data/paper_account_store.py::_is_option_symbol``."""
    sym = str(symbol or "")
    return " " in sym and "$" in sym


def filter_model_trades(
    df: Optional[pd.DataFrame],
    *,
    strategy_col: str = "strategy",
    since: Any = None,
    since_col: str = "entry_ts",
    ledger: str = "transactions",
    extra_strategies: Iterable[str] = (),
) -> pd.DataFrame:
    """Rows of ``df`` that are model outcomes (see the module docstring).

    * ``strategy_col``: ``"strategy"`` for the transactions ``trades`` ledger,
      ``"strategy_id"`` for the paper ledgers.
    * ``since``: keep only rows whose ``since_col`` is at or after it (a
      date/ISO string/datetime; naive = UTC). None = no date cut. A row whose
      ``since_col`` cannot be parsed is dropped when ``since`` is set (unknown
      age is not evidence about the current model).
    * ``ledger``: ``"transactions"`` matches :data:`EXCLUDED_TRADES` on
      ``(symbol, entry_ts)``; ``"paper"`` also requires the paper ``trade_id``.
      Either way an exclusion covers the whole position round trip: when the
      excluded row's position merges (:func:`merge_round_trips`), every row
      sharing its ``(strategy, symbol, side, entry_ts)`` is dropped too (a
      partial close and the final close of one position are one trade, kept
      or excluded together).
    * A row whose ``unverified_reason`` column is a non-blank string (an
      unresolved unverified-close marker, attached by the producer) is
      excluded the same way, round trip included.
    * ``extra_strategies``: ids allowed for this call only (tests).

    Returns an empty frame (same columns when known) on a missing column or
    any error; never raises.
    """
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return df if isinstance(df, pd.DataFrame) else pd.DataFrame()
    try:
        if strategy_col not in df.columns:
            return df.iloc[0:0]
        allowed = set(model_strategies()) | {str(s).strip().lower() for s in extra_strategies}
        sid = df[strategy_col].astype(str).str.strip().str.lower()
        keep = sid.isin(allowed) & df[strategy_col].notna()
        if "symbol" in df.columns:
            keep &= ~df["symbol"].map(_is_option_symbol).astype(bool)
        if since is not None:
            cut = _parse_ts(since)
            if cut is None:
                return df.iloc[0:0]
            when = pd.to_datetime(df[since_col], utc=True, errors="coerce", format="ISO8601") \
                if since_col in df.columns \
                else pd.Series(pd.NaT, index=df.index)
            keep &= when.notna() & (when >= pd.Timestamp(cut))
        excl_s = pd.Series(False, index=df.index, dtype=bool)
        if EXCLUDED_TRADES and "symbol" in df.columns and "entry_ts" in df.columns:
            match_id = ledger == "paper" and "trade_id" in df.columns
            excl = [
                excluded_trade_reason(
                    r.get("symbol"), r.get("entry_ts"), r.get("trade_id"), match_trade_id=match_id
                ) is not None
                for r in df[["symbol", "entry_ts"] + (["trade_id"] if match_id else [])].to_dict("records")
            ]
            excl_s = pd.Series(excl, index=df.index, dtype=bool)
        if "unverified_reason" in df.columns:
            # An unresolved unverified-close marker (module docstring), attached
            # by the producer; excluded like an EXCLUDED_TRADES match.
            excl_s |= df["unverified_reason"].map(
                lambda v: isinstance(v, str) and bool(v.strip())).astype(bool)
        if excl_s.any():
            keep &= ~_spread_to_round_trips(df, excl_s, strategy_col)
        return df[keep]
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6: degrade to "no evidence"
        logger.warning("filter_model_trades: unusable frame (%s); treating as no trades", exc)
        return df.iloc[0:0]


def _spread_to_round_trips(df: pd.DataFrame, excl: pd.Series, strategy_col: str) -> pd.Series:
    """``excl`` widened to whole position round trips: when one close of a
    position (same strategy, symbol, side, entry_ts -- :func:`_round_trip_key`)
    is operator-excluded, every close of that position is. Exclusion is a
    property of the round trip, never of one fill, so no reader keeps a
    partial close's P&L as if it were the round trip (CONSTRAINT #4) while
    another drops it (the paper ledger matches ``EXCLUDED_TRADES`` per
    ``trade_id``, the transactions ledger per ``(symbol, entry_ts)``). Only
    a position :func:`merge_round_trips` merges is one round trip (more than
    one row, at least one tagged partial): untagged legacy rows sharing a key
    and a row with no parseable ``entry_ts`` keep their own flag."""
    cols = [c for c in (strategy_col, "symbol", "side", "entry_ts", "partial_close", "notes")
            if c in df.columns]
    records = df[cols].to_dict("records")
    keys = [_round_trip_key(r, strategy_col) for r in records]
    # Only a position merge_round_trips merges (>1 row, one tagged partial)
    # is one round trip; untagged rows sharing a key stay separate trades.
    sizes: Dict[tuple, int] = {}
    tagged: set = set()
    for k, r in zip(keys, records):
        if k is not None:
            sizes[k] = sizes.get(k, 0) + 1
            if is_partial_close(r):
                tagged.add(k)
    hit = {k for k, e in zip(keys, excl.tolist())
           if e and k is not None and k in tagged and sizes[k] > 1}
    if not hit:
        return excl
    return pd.Series(
        [bool(e) or (k is not None and k in hit) for k, e in zip(keys, excl.tolist())],
        index=df.index, dtype=bool,
    )


def excluded_round_trip_flags(
    rows: Iterable[Dict[str, Any]], *, strategy_key: str = "strategy_id", match_trade_id: bool = True,
) -> List[bool]:
    """Per row of ``rows`` (closed-trade dicts), True when it is
    operator-excluded: its own :data:`EXCLUDED_TRADES` match or
    ``unverified_reason`` (:func:`unverified_reason`), or another close
    of the same merged position round trip's -- the rule of
    :func:`filter_model_trades` and the freeze count, for readers that hold
    dict rows rather than a frame. Only a position :func:`merge_round_trips`
    merges (more than one row, one tagged partial) spreads its exclusion.
    ``match_trade_id`` as in :func:`excluded_trade_reason`. Raises on an
    unusable row, so a caller can disclose unreadable exclusions instead of
    silently counting an excluded trade."""
    rows = list(rows or [])
    direct = [
        excluded_trade_reason(r.get("symbol"), r.get("entry_ts"), r.get("trade_id"),
                              match_trade_id=match_trade_id) is not None
        or unverified_reason(r) is not None
        for r in rows
    ]
    if not any(direct):
        return direct
    keys = [_round_trip_key(r, strategy_key) for r in rows]
    sizes: Dict[tuple, int] = {}
    tagged: set = set()
    for k, r in zip(keys, rows):
        if k is not None:
            sizes[k] = sizes.get(k, 0) + 1
            if is_partial_close(r):
                tagged.add(k)
    hit = {k for k, e in zip(keys, direct) if e and k is not None and k in tagged and sizes[k] > 1}
    return [bool(e) or (k is not None and k in hit) for k, e in zip(keys, direct)]


def _finite_float(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


#: Marker the paper -> ``trades`` bridge puts at the start of a partial
#: close's ``notes`` (``data/paper_account_store.py::_record_closed_trade``).
PARTIAL_CLOSE_NOTE = "Paper bridge (partial close)"


def is_partial_close(row: Dict[str, Any]) -> bool:
    """True for a closed-trade row written as a PARTIAL close (it left part of
    the position open): ``paper_closed_trades.partial_close`` is true, or the
    bridged ``trades`` row's notes start with :data:`PARTIAL_CLOSE_NOTE`.
    Rows written before the tag existed are False -- never inferred."""
    flag = row.get("partial_close")
    if isinstance(flag, np.generic):  # a pandas/SQL read hands back numpy scalars
        flag = flag.item()
    if flag is True or (isinstance(flag, (int, float)) and not isinstance(flag, bool) and flag == 1):
        return True
    notes = row.get("notes")
    return isinstance(notes, str) and notes.startswith(PARTIAL_CLOSE_NOTE)


def _round_trip_key(row: Dict[str, Any], strategy_key: str) -> Optional[tuple]:
    entry = _parse_ts(row.get("entry_ts"))
    if entry is None:
        return None  # legacy row of unknown entry time: never merged
    return (
        str(row.get(strategy_key) or "").strip().lower(),
        str(row.get("symbol") or "").strip().upper(),
        str(row.get("side") or "").strip().lower(),
        entry,
    )


def _merge_group(rows: list, qty_key: str) -> Optional[Dict[str, Any]]:
    """One trade from the closed-trade rows of one position, or None when a
    row's qty is unusable (the group is then left unmerged)."""
    qtys = [_finite_float(r.get(qty_key)) for r in rows]
    if any(q is None or q <= 0 for q in qtys):
        return None
    total_q = sum(qtys)

    def _exit_key(i: int):
        ts = _parse_ts(rows[i].get("exit_ts"))
        return (ts is None, ts or datetime.min.replace(tzinfo=timezone.utc), i)

    order = sorted(range(len(rows)), key=_exit_key)
    merged = dict(rows[order[-1]])  # the last close: exit_ts, close_reason, hold
    merged[qty_key] = total_q

    def _weighted(col: str) -> Optional[float]:
        vals = [_finite_float(r.get(col)) for r in rows]
        if any(v is None for v in vals):
            return None
        return sum(v * q for v, q in zip(vals, qtys)) / total_q

    for col in ("entry_price", "exit_price"):
        if col in merged:
            w = _weighted(col)
            merged[col] = w if w is not None else float("nan")
    if "realized_pnl" in merged:
        pnls = [_finite_float(r.get("realized_pnl")) for r in rows]
        merged["realized_pnl"] = None if any(p is None for p in pnls) else sum(pnls)
    if "commission" in merged:
        comms = [_finite_float(r.get("commission")) for r in rows]
        merged["commission"] = None if any(c is None for c in comms) else sum(comms)
    if "realized_pnl_pct" in merged:
        entries = [_finite_float(r.get("entry_price")) for r in rows]
        pnl = merged.get("realized_pnl")
        denom = (
            sum(abs(e) * q for e, q in zip(entries, qtys))
            if all(e is not None for e in entries) else None
        )
        merged["realized_pnl_pct"] = (
            pnl / denom if pnl is not None and denom is not None and denom >= 1e-12 else None
        )
    first = rows[order[0]]
    if "trade_id" in first:
        merged["trade_id"] = first.get("trade_id")
        merged["round_trip_trade_ids"] = [rows[i].get("trade_id") for i in order]
    merged["round_trip_rows"] = len(rows)
    return merged


def merge_round_trips(
    rows: Iterable[Dict[str, Any]], *, strategy_key: str = "strategy_id", qty_key: str = "qty",
) -> list:
    """Closed-trade rows with each multi-fill position round trip merged into
    ONE trade.

    Rows sharing ``(strategy, symbol, side, entry_ts)`` are the closes of one
    position; when at least one of them is tagged as a partial close
    (:func:`is_partial_close`: written since 2026-11-26 by a close that left
    part of the position open -- a participation-capped exit, or a trim) they
    become one row: ``qty_key`` summed, ``entry_price`` / ``exit_price``
    qty-weighted (so the price return is the round trip's), ``realized_pnl``
    and ``commission`` summed (None when any part is unknown, never a partial
    sum), ``realized_pnl_pct`` = total P&L over the total entry notional, and
    the last close's ``exit_ts`` / ``close_reason`` / holding period;
    ``trade_id`` is the first close's, with ``round_trip_trade_ids`` and
    ``round_trip_rows`` for the audit.

    Every other row is returned as the same object, in its place: a position
    closed in one fill, rows written before the tag existed (never inferred,
    so no already-closed trade is regrouped), a row with no parseable
    ``entry_ts``, and a group with an unusable qty. The strategy is part of
    the key, so rows of different strategies (the pipeline vs a sleeve) never
    merge -- filter first (:func:`filter_model_trades` / the freeze's
    main_pipeline rule), then merge. A merged trade sits where its first row
    was. Never raises: on error the rows come back as given.
    """
    rows = list(rows or [])
    try:
        keys = [
            _round_trip_key(r, strategy_key) if isinstance(r, dict) else None for r in rows
        ]
        groups: Dict[tuple, list] = {}
        for k, r in zip(keys, rows):
            if k is not None:
                groups.setdefault(k, []).append(r)
        merged: Dict[tuple, Optional[Dict[str, Any]]] = {}
        for k, members in groups.items():
            if len(members) > 1 and any(is_partial_close(m) for m in members):
                merged[k] = _merge_group(members, qty_key)
        out: list = []
        emitted: set = set()
        for k, r in zip(keys, rows):
            if k is None or merged.get(k) is None:
                out.append(r)
            elif k not in emitted:
                emitted.add(k)
                out.append(merged[k])
        return out
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.warning("merge_round_trips: rows left unmerged (%s)", exc)
        return rows


def group_round_trips_df(
    df: Optional[pd.DataFrame], *, strategy_col: str = "strategy", qty_col: str = "shares",
) -> Optional[pd.DataFrame]:
    """:func:`merge_round_trips` for a closed-trades frame (the transactions
    ``trades`` ledger by default). The frame comes back as the SAME object
    when no position has more than one closed row, so every ledger of full
    closes is byte-for-byte what it was. Never raises."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return df
    try:
        need = {strategy_col, "symbol", "side", "entry_ts", qty_col}
        if need - set(df.columns):
            return df
        records = df.to_dict("records")
        merged = merge_round_trips(records, strategy_key=strategy_col, qty_key=qty_col)
        if len(merged) == len(records):
            return df
        out = pd.DataFrame(merged)
        return out[[c for c in out.columns if c not in ("round_trip_trade_ids",)]]
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.warning("group_round_trips_df: frame left ungrouped (%s)", exc)
        return df
