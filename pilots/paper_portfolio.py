"""Paper portfolio workbench read helper (``GET /pilots/paper-broker/portfolio``
and ``GET /pilots/paper-broker/positions/{symbol}/detail``).

Dependency-light like ``pilots/paper_broker.py``: stdlib at import time, every
project import lazy inside a function. Nothing here writes, places an order or
reaches a vendor except the same position marking the existing
``/pilots/paper-broker/account`` and ``/positions`` endpoints already do
(``PaperAccountStore.get_account()`` / ``get_open_positions()``, live quotes
through ``pilots.price_provider`` with its TTL cache).

Honesty rules (CONSTRAINT #4 / #6):

* A position the store could not mark (``mark_is_estimated``: it fell back to
  cost basis) has ``current_price``/``market_value``/``unrealized_pl`` = None
  here, is left out of every P&L and exposure sum, and is counted in
  ``unpriced_positions``. ``account.equity`` is the store's own equity (the
  exact number ``/pilots/paper-broker/account`` shows), which -- like that
  endpoint -- carries an unpriced position at cost basis.
* ``unrealized_pl_pct`` is ``unrealized_pl / (|qty| x avg_cost)``, so a short
  that is making money has a positive percentage.
* The ATR stop is shown only for ``main_pipeline`` longs and only from the
  ATR recorded in the position's entry snapshot (``atr_at_entry``). The live
  stop falls back to the cycle's dashboard ATR, which is not persisted per
  symbol, so without an entry ATR the stop is None with the reason -- never a
  guessed level.
* Every public function returns the documented shape and never raises: a
  failure is the empty shape with ``error`` set.

The response shapes are ``PaperPortfolioResponse`` and
``PaperPositionDetailResponse`` in ``webapp/src/api/types.ts``.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PIPELINE_STRATEGY_ID = "main_pipeline"

#: owner_kind -> group label, in the order ``owners`` lists them.
OWNER_LABELS: Dict[str, str] = {
    "main_pipeline": "Main pipeline",
    "pilot": "Pilot sleeves",
    "module": "Module sleeves",
    "rulearm": "Rule-arm sleeves",
    "manual": "Manual trades",
    "other": "Other / untagged",
}
OWNER_ORDER = tuple(OWNER_LABELS)

MOVERS_N = 5
TOP_N_CONCENTRATION = 5
HISTORY_MIN_SESSIONS = 60
DETAIL_ORDERS_LIMIT = 200
DETAIL_CLOSED_LIMIT = 200
# get_full_orders has no symbol filter: read this many recent orders and keep
# the symbol's. A cap far above the ledger's size, not a sample.
_ORDERS_SCAN_LIMIT = 100_000
_ALL_ROWS = 1_000_000

_EPS = 1e-12
_SNAPSHOT_FILENAME = "state_snapshot.json"
ATR_SOURCE_ENTRY = "entry_snapshot"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _iso(ts: Optional[datetime]) -> Optional[str]:
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.isoformat()


def _as_utc(ts: Any) -> Optional[datetime]:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if isinstance(ts, str) and ts:
        try:
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _base_symbol(symbol: str) -> str:
    """The underlying of an option symbol (``"AAPL 2026-12-19 $200 CALL"``), else the symbol."""
    text = str(symbol).upper().strip()
    return text.split()[0] if text else ""


def classify_owner(strategy_id: Optional[str]) -> Tuple[str, str]:
    """``(owner_kind, owner_label)`` from a position's ``strategy_id``.

    ``main_pipeline`` exactly; ``module/<name>``; ``rulearm/<study>/<arm>``;
    ``Manual Trade`` / ``manual...``; any other id containing "/" is a Pilot
    forward-test sleeve (``<pilot>/<variant>``); everything else (None,
    ``untagged``, ``hedge``) is ``other``.
    """
    sid = strategy_id.strip() if isinstance(strategy_id, str) else ""
    if sid == PIPELINE_STRATEGY_ID:
        return "main_pipeline", PIPELINE_STRATEGY_ID
    if sid.startswith("module/"):
        return "module", sid[len("module/"):] or sid
    if sid.startswith("rulearm/"):
        return "rulearm", sid[len("rulearm/"):] or sid
    if sid.lower().startswith("manual"):
        return "manual", sid
    if "/" in sid:
        return "pilot", sid
    return "other", sid or "untagged"


# ---------------------------------------------------------------------------
# positions
# ---------------------------------------------------------------------------

def _position_rows(store: Any, now: datetime) -> Tuple[
        List[Dict[str, Any]], Optional[float], Optional[float], Optional[Dict[Tuple[str, str], Optional[str]]]]:
    """``(positions, equity, cash, snapshot_ids)``: every open position, marked
    by the store. Session fields are NOT added here (``_enrich_positions``
    does it): the detail view needs them for one symbol only. ``snapshot_ids``
    is ``{(strategy_id, SYMBOL): entry_snapshot_id}`` when the entry-time read
    also returned it (one ``paper_positions`` query), else None."""
    both_fn = getattr(store, "get_account_and_positions", None)
    if both_fn is not None:  # one DB read and one live mark for both
        account, snapshots = both_fn()
    else:
        snapshots = store.get_open_positions()
        account = store.get_account()
    equity = _finite(getattr(account, "equity", None))
    cash = _finite(getattr(account, "cash", None))

    ids = sorted({str(p.strategy_id) for p in snapshots if p.strategy_id})
    try:
        info_fn = getattr(store, "open_position_entry_info_by_strategy", None)
        if info_fn is not None:  # (entry_ts, entry_snapshot_id) in the one paper_positions read
            info = info_fn(ids) if ids else {}
            entry_ts_map = {k: v[0] for k, v in info.items()}
            snapshot_ids = {k: v[1] for k, v in info.items()}
        else:  # ts only: enrichment reads the snapshot ids itself
            entry_ts_map = store.open_position_entry_ts_by_strategy(ids) if ids else {}
            snapshot_ids = None
    except Exception as exc:  # noqa: BLE001 -- entry time unknown, never guessed
        logger.warning("paper portfolio: entry_ts read failed: %s", exc)
        entry_ts_map = {}
        snapshot_ids = None

    rows: List[Dict[str, Any]] = []
    for p in snapshots:
        kind, label = classify_owner(p.strategy_id)
        qty = float(p.qty)
        avg = _finite(p.avg_entry_price)
        priced = not bool(getattr(p, "mark_is_estimated", False))
        mv = _finite(p.market_value) if priced else None
        upl = _finite(p.unrealized_pl) if priced else None
        price = (mv / qty) if (mv is not None and abs(qty) > _EPS) else None
        basis = abs(qty) * avg if avg is not None else None
        upl_pct = (upl / basis) if (upl is not None and basis is not None and basis > _EPS) else None
        pct_eq = (abs(mv) / equity) if (mv is not None and equity is not None and equity > _EPS) else None
        entry = _as_utc(entry_ts_map.get((str(p.strategy_id), str(p.symbol).upper())))
        hold = round((now - entry).total_seconds() / 86400.0, 2) if entry is not None else None
        rows.append({
            "symbol": str(p.symbol).upper(),
            "strategy_id": p.strategy_id,
            "owner_kind": kind,
            "owner_label": label,
            "counts_toward_track_record": kind == "main_pipeline",
            "side": "short" if qty < 0 else "long",
            "qty": qty,
            "avg_cost": avg,
            "current_price": price,
            "market_value": mv,
            "unrealized_pl": upl,
            "unrealized_pl_pct": upl_pct,
            "pct_of_equity": pct_eq,
            "entry_ts": _iso(entry),
            "holding_days": hold,
        })
    rows.sort(key=lambda r: (OWNER_ORDER.index(r["owner_kind"]), -abs(r["market_value"] or 0.0), r["symbol"]))
    return rows, equity, cash, snapshot_ids


_SESSION_FIELDS = {
    "enrich_positions": ("entry_session", "entry_session_source", "entry_ext_quote"),
    "enrich_orders": ("session", "session_source", "ext_quote"),
    "enrich_closed_trades": ("entry_session", "entry_session_source", "entry_ext_quote",
                             "exit_session", "exit_session_source", "exit_ext_quote"),
}


def _enrich_positions(rows: List[Dict[str, Any]], store: Any,
                      snapshot_ids: Optional[Dict[Tuple[str, str], Optional[str]]]) -> None:
    """``_enrich`` for open positions, reusing the already-read snapshot ids."""
    _enrich(rows, store, "enrich_positions",
            **({} if snapshot_ids is None else {"snapshot_ids": snapshot_ids}))


def _enrich(rows: List[Dict[str, Any]], store: Any, fn_name: str, **kwargs: Any) -> None:
    """Add the extended-hours session fields (pilots.paper_sessions) in place.
    Never raises: on failure the fields are None and ``session_error`` says why."""
    try:
        from pilots import paper_sessions

        getattr(paper_sessions, fn_name)(rows, store, **kwargs)
    except Exception as exc:  # noqa: BLE001 -- session unknown, never guessed
        logger.warning("paper portfolio: %s failed: %s", fn_name, exc)
        for r in rows:
            for f in _SESSION_FIELDS[fn_name]:
                r[f] = None
            r["session_error"] = f"session lookup failed: {_err(exc)}"


def _exposure(rows: List[Dict[str, Any]]) -> Tuple[float, float]:
    """``(long_value, short_value)`` over priced positions (short_value <= 0)."""
    long_v = sum(r["market_value"] for r in rows if r["market_value"] is not None and r["market_value"] > 0)
    short_v = sum(r["market_value"] for r in rows if r["market_value"] is not None and r["market_value"] < 0)
    return float(long_v), float(short_v)


def _pct(value: Optional[float], equity: Optional[float]) -> Optional[float]:
    if value is None or equity is None or equity <= _EPS:
        return None
    return value / equity


def _sum_or_none(values: List[Optional[float]]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return float(sum(vals)) if vals else None


def _owners(rows: List[Dict[str, Any]], equity: Optional[float]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for kind in OWNER_ORDER:
        group = [r for r in rows if r["owner_kind"] == kind]
        if not group:
            continue
        long_v, short_v = _exposure(group)
        out.append({
            "owner_kind": kind,
            "label": OWNER_LABELS[kind],
            "counts_toward_track_record": kind == "main_pipeline",
            "positions": len(group),
            "strategies": len({r["strategy_id"] for r in group}),
            "long_value": long_v,
            "short_value": short_v,
            "net_value": long_v + short_v,
            # Gross share: |long| + |short| over equity.
            "pct_of_equity": _pct(long_v - short_v, equity),
            "unrealized_pl": _sum_or_none([r["unrealized_pl"] for r in group]),
            "unpriced_positions": sum(1 for r in group if r["market_value"] is None),
        })
    return out


def _mover(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "symbol": r["symbol"],
        "strategy_id": r["strategy_id"],
        "owner_kind": r["owner_kind"],
        "unrealized_pl": r["unrealized_pl"],
        "unrealized_pl_pct": r["unrealized_pl_pct"],
    }


def _movers(rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    gains = sorted((r for r in rows if r["unrealized_pl"] is not None and r["unrealized_pl"] > 0),
                   key=lambda r: -r["unrealized_pl"])
    losses = sorted((r for r in rows if r["unrealized_pl"] is not None and r["unrealized_pl"] < 0),
                    key=lambda r: r["unrealized_pl"])
    return [_mover(r) for r in gains[:MOVERS_N]], [_mover(r) for r in losses[:MOVERS_N]]


def _concentration(rows: List[Dict[str, Any]], equity: Optional[float]) -> Dict[str, Any]:
    priced = sorted((r for r in rows if r["market_value"] is not None), key=lambda r: -abs(r["market_value"]))
    largest = None
    if priced:
        top = priced[0]
        largest = {
            "symbol": top["symbol"],
            "strategy_id": top["strategy_id"],
            "market_value": top["market_value"],
            "pct_of_equity": top["pct_of_equity"],
        }
    top5 = _pct(sum(abs(r["market_value"]) for r in priced[:TOP_N_CONCENTRATION]), equity) if priced else None

    by_symbol: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_symbol.setdefault(r["symbol"], []).append(r)
    multi = []
    for sym, legs in by_symbol.items():
        ids = sorted({str(leg["strategy_id"]) for leg in legs})
        if len(ids) < 2:
            continue
        net = None if any(leg["market_value"] is None for leg in legs) else float(
            sum(leg["market_value"] for leg in legs))
        multi.append({"symbol": sym, "strategy_ids": ids, "net_value": net})
    multi.sort(key=lambda m: (m["net_value"] is None, -abs(m["net_value"] or 0.0), m["symbol"]))
    return {"largest": largest, "top5_pct": top5, "multi_owner_symbols": multi}


# ---------------------------------------------------------------------------
# realized + track record
# ---------------------------------------------------------------------------

def _realized_block(closed: List[Dict[str, Any]]) -> Dict[str, Any]:
    pnls = [_finite(t.get("realized_pnl")) for t in closed]
    measured = [p for p in pnls if p is not None]
    wins = sum(1 for p in measured if p > 0)
    losses = sum(1 for p in measured if p < 0)

    reasons: Dict[str, List[Optional[float]]] = {}
    for t, p in zip(closed, pnls):
        reasons.setdefault(str(t.get("close_reason") or "unknown"), []).append(p)
    by_reason = [
        {"close_reason": k, "trades": len(v), "realized_pnl": _sum_or_none(v)}
        for k, v in reasons.items()
    ]
    by_reason.sort(key=lambda d: (-d["trades"], d["close_reason"]))

    own = [_finite(t.get("realized_pnl")) for t in closed if t.get("strategy_id") == PIPELINE_STRATEGY_ID]
    own_measured = [p for p in own if p is not None]
    return {
        "trades": len(closed),
        "realized_pnl": float(sum(measured)) if measured else None,
        "wins": wins,
        "losses": losses,
        "win_rate": (wins / len(measured)) if measured else None,
        "by_close_reason": by_reason,
        "main_pipeline": {
            "trades": len(own),
            "realized_pnl": float(sum(own_measured)) if own_measured else None,
            "win_rate": (sum(1 for p in own_measured if p > 0) / len(own_measured)) if own_measured else None,
        },
    }


def _track_record(closed: Optional[List[Dict[str, Any]]], closed_error: Optional[str]) -> Dict[str, Any]:
    """Counted closed main_pipeline trades, from the freeze-status tool's own
    ``summarize`` (the one that applies ``EXCLUDED_TRADES``)."""
    if closed is None:
        return {"closed": None, "target": None, "reason": f"closed trades unreadable: {closed_error}"}
    try:
        from scripts.feature_freeze_status import FREEZE_TARGET_TRADES, summarize

        s = summarize(closed, [])
        return {"closed": int(s["closed_pipeline_trades"]),
                "target": int(s.get("target_trades", FREEZE_TARGET_TRADES)),
                "reason": None}
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper portfolio: track record unavailable: %s", exc)
        return {"closed": None, "target": None, "reason": f"track record unavailable: {_err(exc)}"}


# ---------------------------------------------------------------------------
# public: portfolio
# ---------------------------------------------------------------------------

def _unavailable_realized() -> Dict[str, Any]:
    return {
        "trades": 0, "realized_pnl": None, "wins": 0, "losses": 0, "win_rate": None,
        "by_close_reason": [],
        "main_pipeline": {"trades": 0, "realized_pnl": None, "win_rate": None},
    }


def _empty_portfolio(error: Optional[str], now: datetime) -> Dict[str, Any]:
    return {
        "generated_at": _iso(now),
        "error": error,
        "account": None,
        "unrealized_pl": None,
        "unpriced_positions": 0,
        "positions": [],
        "ledgers": None,
        "owners": [],
        "contributors": [],
        "detractors": [],
        "concentration": {"largest": None, "top5_pct": None, "multi_owner_symbols": []},
        "realized": _unavailable_realized(),
        "track_record": {"closed": None, "target": None, "reason": error or "unavailable"},
    }


def _ledger_block(rows: List[Dict[str, Any]], equity: Optional[float], cash: Optional[float],
                  available: bool = True, reason: Optional[str] = None) -> Dict[str, Any]:
    """One ledger's totals, as ``account`` (plus availability)."""
    long_v, short_v = _exposure(rows)
    gross, net = long_v - short_v, long_v + short_v
    return {"available": available, "reason": reason, "equity": equity, "cash": cash,
            "long_value": long_v, "short_value": short_v, "gross_exposure": gross,
            "net_exposure": net, "gross_pct": _pct(gross, equity), "net_pct": _pct(net, equity),
            "positions": len(rows), "unpriced_positions": sum(1 for r in rows if r["market_value"] is None)}


def _sleeves_ledger_rows(store: Any, now: datetime, sleeves_store: Any
                         ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """The paper-sleeves ledger's positions (rows tagged ``ledger`` "sleeves")
    and its totals block. Before the switch there is nothing (an empty,
    available block, or not created yet); a ledger that must be read but
    cannot be is an unavailable block, never a silent zero."""
    try:
        if sleeves_store is None:
            from execution.paper_sleeves_ledger import sleeves_reader_store

            sleeves_store = sleeves_reader_store(main_engine=getattr(store, "engine", None))
        if sleeves_store is None:
            return [], _ledger_block([], None, None, False, "paper-sleeves ledger not created yet")
        rows, equity, cash, snapshot_ids = _position_rows(sleeves_store, now)
        _enrich_positions(rows, sleeves_store, snapshot_ids)
        for r in rows:
            r["ledger"] = "sleeves"
        return rows, _ledger_block(rows, equity, cash)
    except Exception as exc:  # noqa: BLE001 -- the main book is still shown
        logger.warning("paper portfolio: sleeves ledger unreadable: %s", exc)
        return [], _ledger_block([], None, None, False, f"paper-sleeves ledger unreadable: {_err(exc)}")


def compute_portfolio(*, store: Any = None, now: Optional[datetime] = None,
                      sleeves_store: Any = None) -> Dict[str, Any]:
    """``PaperPortfolioResponse``. Never raises.

    ``positions`` also lists the paper-sleeves ledger's positions (from the
    switch the paper sleeves open there; ``execution/paper_sleeves_ledger.py``),
    each row tagged ``ledger``. ``account``, ``owners``, ``concentration``,
    ``unrealized_pl`` and the realized block stay the MAIN account's (unchanged
    by the switch); ``ledgers`` holds each ledger's own totals."""
    now = now or _now()
    try:
        if store is None:
            from data.paper_account_store import PaperAccountStore

            store = PaperAccountStore(readonly=True, shared_engine=True)
        rows, equity, cash, snapshot_ids = _position_rows(store, now)
        _enrich_positions(rows, store, snapshot_ids)
        for r in rows:
            r["ledger"] = "main"
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper portfolio: positions unreadable: %s", exc)
        return _empty_portfolio(f"paper positions unreadable: {_err(exc)}", now)
    s_rows, s_block = _sleeves_ledger_rows(store, now, sleeves_store)

    try:
        error: Optional[str] = None
        closed: Optional[List[Dict[str, Any]]]
        closed_error: Optional[str] = None
        try:
            closed = store.get_full_closed_trades(limit=_ALL_ROWS)
        except Exception as exc:  # noqa: BLE001 -- realized block unavailable, positions still shown
            logger.warning("paper portfolio: closed trades unreadable: %s", exc)
            closed, closed_error = None, _err(exc)
            error = f"closed trades unreadable (realized figures unavailable): {closed_error}"

        long_v, short_v = _exposure(rows)
        gross, net = long_v - short_v, long_v + short_v
        contributors, detractors = _movers(rows)
        return {
            "generated_at": _iso(now),
            "error": error,
            "account": {
                "equity": equity,
                "cash": cash,
                "long_value": long_v,
                "short_value": short_v,
                "gross_exposure": gross,
                "net_exposure": net,
                "gross_pct": _pct(gross, equity),
                "net_pct": _pct(net, equity),
            },
            "unrealized_pl": _sum_or_none([r["unrealized_pl"] for r in rows]),
            "unpriced_positions": sum(1 for r in rows if r["market_value"] is None),
            "positions": rows + s_rows,
            "ledgers": {"main": _ledger_block(rows, equity, cash), "sleeves": s_block},
            "owners": _owners(rows, equity),
            "contributors": contributors,
            "detractors": detractors,
            "concentration": _concentration(rows, equity),
            "realized": _realized_block(closed) if closed is not None else _unavailable_realized(),
            "track_record": _track_record(closed, closed_error),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper portfolio: summary failed: %s", exc)
        return _empty_portfolio(f"paper portfolio summary failed: {_err(exc)}", now)


# ---------------------------------------------------------------------------
# public: position detail
# ---------------------------------------------------------------------------

_DASHBOARD_ATR_NOTE = "the live stop falls back to the cycle's dashboard ATR, which is not stored"


def _stop_for_leg(leg: Dict[str, Any], entry_indicators: Dict[str, Any], indicators_error: Optional[str],
                  multiple: Optional[float]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if leg["owner_kind"] != "main_pipeline":
        return None, "the ATR stop applies to main_pipeline positions only"
    if leg["side"] != "long":
        return None, "the ATR stop applies to main_pipeline longs only"
    if indicators_error is not None:
        return None, f"entry snapshot unreadable: {indicators_error}"
    if multiple is None or multiple <= 0:
        return None, "the ATR stop is off (PAPER_PIPELINE_ATR_STOP_MULTIPLE is 0)"
    indicators = entry_indicators.get(leg["symbol"])
    if not isinstance(indicators, dict):
        return None, f"no entry ATR: this position has no entry snapshot indicators ({_DASHBOARD_ATR_NOTE})"
    from execution.paper_entry_rules import ENTRY_ATR_KEY, entry_atr_from_indicators

    atr = entry_atr_from_indicators(indicators)
    if atr is None:
        return None, f"no entry ATR: the entry snapshot has no usable {ENTRY_ATR_KEY} ({_DASHBOARD_ATR_NOTE})"
    avg = leg["avg_cost"]
    if avg is None or avg <= 0:
        return None, "entry price unavailable"
    level = avg - float(multiple) * atr
    if level <= _EPS:
        return None, f"stop level is not positive (entry {avg:.4f} - {multiple:g} x ATR {atr:.4f})"
    price = leg["current_price"]
    distance = (price / level - 1.0) if price is not None else None
    return {"level": level, "distance_pct": distance, "multiple": float(multiple),
            "atr": atr, "atr_source": ATR_SOURCE_ENTRY}, None


def _snapshot_sector(symbol: str) -> Optional[str]:
    """The symbol's sector in the latest ``state_snapshot.json`` signals, or None."""
    from settings import settings
    from execution.paper_entry_rules import UNKNOWN_SECTOR, row_sector

    path = Path(settings.OUTPUT_DIR) / _SNAPSHOT_FILENAME
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    signals = data.get("signals") if isinstance(data, dict) else None
    for row in signals or []:
        if isinstance(row, dict) and str(row.get("symbol", "")).upper() == symbol:
            sec = row_sector(row)
            return None if sec == UNKNOWN_SECTOR else sec
    return None


def _sector(symbol: str, store: Any) -> Tuple[Optional[str], Optional[str]]:
    base = _base_symbol(symbol)
    try:
        sec = _snapshot_sector(base)
        if sec:
            return sec, None
    except Exception as exc:  # noqa: BLE001 -- try the stored fundamentals next
        logger.debug("paper detail: state snapshot sector read failed: %s", exc)
    try:
        from scripts.feature_freeze_status import _read_sectors

        sec = _read_sectors(store.engine, [base]).get(base)
        if sec:
            return sec, None
    except Exception as exc:  # noqa: BLE001
        return None, f"sector unavailable: {_err(exc)}"
    return None, f"no sector stored for {base} (not in the latest state snapshot or stored fundamentals)"


def _price_history(symbol: str, legs: List[Dict[str, Any]], today: date) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Stored daily closes, oldest first: since the earliest leg's entry or the
    last 60 sessions, whichever reaches further back. Database only."""
    base = _base_symbol(symbol)
    entries = [e for e in (_as_utc(leg["entry_ts"]) for leg in legs) if e is not None]
    start = min(entries).date() if entries else None
    # 60 sessions is ~90 calendar days; read more so holidays never cut it short.
    lookback = max(130, ((today - start).days + 5) if start else 0)
    try:
        from data.historical_store import HistoricalStore

        bars = HistoricalStore(readonly=True).read_stored_bars(base, lookback_days=lookback)
    except Exception as exc:  # noqa: BLE001
        return None, f"stored bars unreadable: {_err(exc)}"
    if bars is None or len(bars) == 0 or "Close" not in getattr(bars, "columns", []):
        return None, f"no stored daily bars for {base}"
    points = []
    for idx, close in zip(bars.index, bars["Close"]):
        c = _finite(close)
        if c is None or c <= 0:
            continue
        points.append({"date": str(idx)[:10], "close": c})
    if not points:
        return None, f"no stored daily closes for {base}"
    cut = len(points) - HISTORY_MIN_SESSIONS
    if start is not None:
        since_entry = next((i for i, p in enumerate(points) if p["date"] >= start.isoformat()), len(points))
        cut = min(cut, since_entry)
    return {"points": points[max(cut, 0):], "source": "price_bars (stored daily closes)"}, None


def _empty_detail(symbol: str, error: Optional[str], now: datetime) -> Dict[str, Any]:
    return {
        "generated_at": _iso(now),
        "symbol": symbol,
        "error": error,
        "legs": [],
        "net_qty": 0.0,
        "net_value": None,
        "sector": None,
        "sector_reason": error or "unavailable",
        "price_history": None,
        "price_history_reason": error or "unavailable",
        "orders": [],
        "closed_trades": [],
    }


def compute_position_detail(symbol: str, *, store: Any = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """``PaperPositionDetailResponse`` for ``symbol``. A symbol that is not
    held now gets ``legs: []`` (still with its history, orders and closed
    trades). Never raises."""
    now = now or _now()
    sym = str(symbol or "").upper().strip()
    if not sym:
        return _empty_detail(sym, "symbol is required", now)
    try:
        if store is None:
            from data.paper_account_store import PaperAccountStore

            store = PaperAccountStore(readonly=True, shared_engine=True)
        rows, _equity, _cash, snapshot_ids = _position_rows(store, now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper detail: positions unreadable: %s", exc)
        return _empty_detail(sym, f"paper positions unreadable: {_err(exc)}", now)

    try:
        errors: List[str] = []
        legs_raw = [r for r in rows if r["symbol"] == sym]
        _enrich_positions(legs_raw, store, snapshot_ids)  # this symbol's legs only

        entry_indicators: Dict[str, Any] = {}
        indicators_error: Optional[str] = None
        multiple: Optional[float] = None
        if any(r["owner_kind"] == "main_pipeline" and r["side"] == "long" for r in legs_raw):
            try:
                from settings import settings

                multiple = _finite(getattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", None))
                entry_indicators = store.open_position_entry_indicators(PIPELINE_STRATEGY_ID)
            except Exception as exc:  # noqa: BLE001
                indicators_error = _err(exc)

        legs = []
        for r in legs_raw:
            stop, reason = _stop_for_leg(r, entry_indicators, indicators_error, multiple)
            legs.append({**r, "stop": stop, "stop_reason": reason})

        net_qty = float(sum(r["qty"] for r in legs))
        net_value = (None if (not legs or any(r["market_value"] is None for r in legs))
                     else float(sum(r["market_value"] for r in legs)))

        sector, sector_reason = _sector(sym, store)
        history, history_reason = _price_history(sym, legs, now.date())

        try:
            orders = [o for o in store.get_full_orders(limit=_ORDERS_SCAN_LIMIT)
                      if str(o.get("symbol", "")).upper() == sym][:DETAIL_ORDERS_LIMIT]
            _enrich(orders, store, "enrich_orders")
            # Same order shape as GET /pilots/paper-broker/orders: the stored
            # fill context summarized as ``fill`` (pilots.fill_impact).
            from pilots.fill_impact import order_fill_summary

            for o in orders:
                o["fill"] = order_fill_summary(o.pop("fill_context", None), o.get("filled_qty"))
        except Exception as exc:  # noqa: BLE001
            orders = []
            errors.append(f"orders unreadable: {_err(exc)}")
        try:
            closed = store.get_full_closed_trades(symbol=sym, limit=DETAIL_CLOSED_LIMIT)
            _enrich(closed, store, "enrich_closed_trades")  # reads exit_context_json before it is dropped
            closed = [{k: v for k, v in t.items() if k != "exit_context_json"} for t in closed]
            # M1 blinding (operator answer 5): a module-sleeve trip entered after
            # M1's cutoff is listed without its outcome until the read is frozen.
            from pilots.paper_broker import blind_m1_closed_trades

            closed = blind_m1_closed_trades(closed)
        except Exception as exc:  # noqa: BLE001
            closed = []
            errors.append(f"closed trades unreadable: {_err(exc)}")

        return {
            "generated_at": _iso(now),
            "symbol": sym,
            "error": "; ".join(errors) if errors else None,
            "legs": legs,
            "net_qty": net_qty,
            "net_value": net_value,
            "sector": sector,
            "sector_reason": sector_reason,
            "price_history": history,
            "price_history_reason": history_reason,
            "orders": orders,
            "closed_trades": closed,
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper detail: summary failed: %s", exc)
        return _empty_detail(sym, f"position detail failed: {_err(exc)}", now)


def portfolio_fallback(exc: BaseException) -> Dict[str, Any]:
    """The honest empty portfolio shape for an endpoint-level failure."""
    return _empty_portfolio(f"paper portfolio unavailable: {_err(exc)}", _now())


def detail_fallback(symbol: str, exc: BaseException) -> Dict[str, Any]:
    """The honest empty detail shape for an endpoint-level failure."""
    return _empty_detail(str(symbol or "").upper().strip(), f"position detail unavailable: {_err(exc)}", _now())
