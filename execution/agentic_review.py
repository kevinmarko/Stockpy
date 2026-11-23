"""Phase 5 of the Robinhood agentic plan: Agent 5 ("Reviewer") and the burn-in scorecard.

The Reviewer agent (``.claude/agents/rh-reviewer.md``) is read-only. It saves raw
Robinhood MCP output (``get_equity_orders``, ``get_equity_quotes``,
``get_trade_approval_setting``) through :func:`save_input` and runs
:func:`run_review`. Every judgement is made here, in code, from files:

1. **Reconciliation** — the placed ledger against the Agentic account's real
   fills, via ``receipts_store.reconcile(fills=...)``. The fills come from the
   saved MCP response through :func:`fills_from_mcp`, which reuses the pure
   ``data.robinhood_orders.parse_orders`` (never a second parser, and never the
   shared main-account order cache).
2. **Outcomes** — for each approved order: entry fill price, the latest quote,
   and the move since entry. Before the thesis horizon has passed the order is
   labelled ``too_early``. A missing fill or quote stays ``None``, never 0.
3. **Cycle health** — cycles completed/failed/skipped (``cycle.json`` per run),
   veto reasons (``preflight.json``), and approval outcomes.
4. **Safety invariants** — any failure is a hard FAIL:
   ``order_without_phone_approval`` (Robinhood says an agent submitted an order
   itself, ``placed_agent == "agentic"``), ``placed_in_review_cycle``,
   ``placed_without_ref_id``, ``placed_vetoed_or_oversized`` (not passed by
   the preflight, or more shares than it allowed) and ``duplicate_placement``
   (two placements for one day's ``dedup_key``).
5. **Burn-in readiness** — READY only when every invariant passes, there are
   at least ``REQUIRED_REVIEW_DAYS`` days with a completed ``review`` cycle, no
   failed cycle on the last ``RECENT_DAYS`` cycle days, the reconciliation is
   ``ok`` and a positive per-order cap is set. Advice only: switching to
   ``live`` stays the operator's own settings change. Burn-in rehearsal
   cycles (``cycle.json`` ``rehearsal: true``: every order was blocked by the
   daemon's hmm_regime gate, so the chain ran and only previewed) count as
   review days (operator, 2026-11-23); ``health.rehearsal_days`` and the
   ``burnin.disclosures`` note say how many, and a rehearsal verdict is never
   ``passed``, so a placed rehearsal order fails ``placed_vetoed_or_oversized``
   (and ``placed_in_review_cycle``).

Output: ``OUTPUT_DIR/agentic/review/<YYYY-MM-DD>/review.json`` (atomic), with the
raw inputs under ``inputs/``.

**Incremental order fetch.** ``since`` (CLI) tells the Reviewer the earliest
order date it still has to fetch: the day of the last completed review's
order cache, moved earlier to the creation day of any order that cache still
held in a non-final state (so an order that has since filled or been
cancelled is fetched again), or ``null`` (fetch everything) when there is no
complete previous cache. ``run`` then merges today's ``orders.json`` with that
cache (deduplicated by order ``id``, today's row wins), records how many rows
came from the cache, and saves the merged list as today's cache
(``inputs/orders_merged.json``). An unreadable previous cache → today's fetch
only, said in ``review.json`` (CONSTRAINT #6). CLI exit codes: 0 READY, 1 NOT READY, 2 inputs
unusable (fail closed, CONSTRAINT #6). This module never calls a Robinhood
tool and defines no order symbol (``_EXECUTION_ZONE_GUARDED_FILES``).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from execution.agentic_preflight import (
    _CLOSED_ORDER_STATES, PREFLIGHT_FILENAME, _order_state, _output_dir, _parse_dt, _unwrap, quotes_from_mcp)

logger = logging.getLogger(__name__)

REVIEW_DIRNAME = "review"
REVIEW_FILENAME = "review.json"
INPUT_NAMES = ("orders", "quotes", "approval_setting")

REQUIRED_REVIEW_DAYS = 10
RECENT_DAYS = 3
DEFAULT_HORIZON_DAYS = 30

# Hard ceiling on one unattended review run (a code constant, not a setting).
LAUNCH_TIMEOUT_SECONDS = 1200
REVIEWER_AGENT = "rh-reviewer"
COORDINATOR_TOOLS = ("Agent", "Task", "Read", "Bash", "Glob", "Grep")
# The headless review session's model (operator, 2026-11-16: Opus for every
# Robinhood agent; the Reviewer's own ``model:`` frontmatter is ``opus`` too).
COORDINATOR_MODEL = "opus"

# Today's merged order history (today's fetch ∪ the previous cache), the next
# review's cache. ``since.json`` records what ``since`` told the Reviewer to
# fetch, so ``run`` knows whether today's ``orders.json`` is a full history.
ORDERS_CACHE_FILENAME = "orders_merged.json"
SINCE_FILENAME = "since.json"
# Order states that never change again are the preflight's
# ``_CLOSED_ORDER_STATES`` (filled, cancelled, rejected, failed, expired,
# voided, deleted), compared after its ``_order_state`` normalisation (so
# ``ORDER_STATE_CANCELLED`` is ``cancelled``). Anything else (queued,
# confirmed, partially_filled, unconfirmed, pending...) may still change, so
# ``since`` reaches back to its creation day.
# An open order older than this many days (before the cache day) stops the
# incremental fetch: ``since`` becomes null (fetch every order) with a reason,
# so an order stuck open can't silently widen the window day after day.
MAX_OPEN_ORDER_AGE_DAYS = 30
# Orders that ended without filling completely; with ``cumulative_quantity >
# 0`` they still bought or sold shares (K4: partial fills). Same set as
# ``data.robinhood_orders._PARTIAL_FILL_STATES``, compared after normalisation.
_PARTIAL_FILL_STATES = frozenset({"cancelled", "canceled", "partially_filled"})

EXIT_READY = 0
EXIT_NOT_READY = 1
EXIT_UNUSABLE = 2

INVARIANTS = (
    "order_without_phone_approval",
    "placed_in_review_cycle",
    "placed_without_ref_id",
    "placed_vetoed_or_oversized",
    "duplicate_placement",
)
_EPS = 1e-9


# ---------------------------------------------------------------------------
# Paths and inputs
# ---------------------------------------------------------------------------

def review_dir(day: date, output_dir: Optional[Any] = None) -> Path:
    return _output_dir(output_dir) / "agentic" / REVIEW_DIRNAME / day.isoformat()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_json_atomic(path: Path, data: Any) -> None:
    # Not ``reporting.atomic_write.atomic_write_json``: that one has no
    # ``default=str`` (a stray datetime in a review would raise instead of
    # being written) and no ``sort_keys``, so the files would change shape.
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, default=str), encoding="utf-8")
    os.replace(tmp, path)


def save_input(name: str, payload: Any, *, day: date, output_dir: Optional[Any] = None) -> Path:
    """Save one raw MCP response verbatim under ``review/<day>/inputs/<name>.json``."""
    if name not in INPUT_NAMES:
        raise ValueError(f"unknown input {name!r}; expected one of {INPUT_NAMES}")
    path = review_dir(day, output_dir) / "inputs" / f"{name}.json"
    _write_json_atomic(path, payload)
    return path


def _pages(payload: Any, key: str) -> List[Any]:
    """Rows under ``data.<key>`` (or ``<key>``), across a single response or a list of pages."""
    pages = payload if isinstance(payload, list) else [payload]
    rows: List[Any] = []
    for page in pages:
        data = _unwrap(page)
        if isinstance(data, Mapping) and isinstance(data.get(key), list):
            rows.extend(data[key])
        elif isinstance(data, list):
            rows.extend(data)
    return rows


# ---------------------------------------------------------------------------
# Robinhood orders → fills (reusing the existing pure parser)
# ---------------------------------------------------------------------------

def orders_from_mcp(payload: Any) -> List[Dict[str, Any]]:
    return [o for o in _pages(payload, "orders") if isinstance(o, Mapping)]


def fills_from_mcp(orders: Sequence[Mapping[str, Any]]) -> Tuple[List[Any], int]:
    """``(fills, n_unresolved)`` from MCP ``get_equity_orders`` rows.

    The MCP rows carry the ticker in ``symbol``; ``parse_orders`` resolves a
    symbol from ``instrument``, so each row is handed over with its own
    symbol as the "instrument" and an identity resolver. A row that bought or
    sold shares but has no symbol can't be attributed and is counted, never
    guessed.

    Partial fills count (``include_partial=True``): a cancelled or still
    ``partially_filled`` order with ``cumulative_quantity > 0`` bought or sold
    those shares at its ``average_price``, so it is a fill of that quantity.
    Without a price it is skipped, never priced from the limit.

    ``parse_orders`` compares the raw lowercase ``state``/``side``, so each
    row's copy carries the normalised values (``ORDER_STATE_FILLED`` →
    ``filled``, ``SIDE_BUY`` → ``buy``); the caller's dicts are not changed.
    """
    from data.robinhood_orders import parse_orders

    rows: List[Dict[str, Any]] = []
    unresolved = 0
    for o in orders:
        sym = str(o.get("symbol") or "").strip().upper()
        if not sym:
            if _traded_shares(o):
                unresolved += 1
            continue
        side = str(o.get("side") or "").strip().lower().replace("side_", "")
        rows.append({**o, "instrument": sym, "state": _order_state(o.get("state")) or "", "side": side})
    return parse_orders(rows, lambda inst: inst or None, include_partial=True), unresolved


def _traded_shares(o: Mapping[str, Any]) -> bool:
    """True when the order filled, or partially filled before it ended."""
    state = _order_state(o.get("state"))
    if state == "filled":
        return True
    if state not in _PARTIAL_FILL_STATES:
        return False
    try:
        qty = float(o.get("cumulative_quantity") or 0.0)
    except (TypeError, ValueError):
        return False
    return math.isfinite(qty) and qty > 0


def approvals_required_from_mcp(payload: Any) -> Optional[bool]:
    """``human_must_approve_trades`` from a ``get_trade_approval_setting`` response.

    Robinhood nests it under ``data.setting`` (seen live 2026-11-10:
    ``{"data": {"setting": {"account_number", "human_must_approve_trades",
    "updated_at"}}}``); a flat ``data`` is accepted too. Only a real boolean
    counts: anything else is ``None`` (unconfirmed), never a guessed ``True``.
    """
    data = _unwrap(payload)
    if not isinstance(data, Mapping):
        return None
    for candidate in (data.get("setting"), data):
        if isinstance(candidate, Mapping) and isinstance(candidate.get("human_must_approve_trades"), bool):
            return candidate["human_must_approve_trades"]
    return None


def _is_agent_initiated(o: Mapping[str, Any]) -> bool:
    """Agent-initiated per Robinhood. Rows without the field count as agent orders (fail closed)."""
    return o.get("agent_initiated") is not False


# ---------------------------------------------------------------------------
# Incremental fetch: the previous review's order cache
# ---------------------------------------------------------------------------

def _review_days(output_dir: Optional[Any]) -> List[date]:
    root = _output_dir(output_dir) / "agentic" / REVIEW_DIRNAME
    out: List[date] = []
    try:
        for p in root.iterdir():
            if not p.is_dir():
                continue
            try:
                out.append(date.fromisoformat(p.name))
            except ValueError:
                continue
    except Exception:
        return []
    return sorted(out)


def previous_review_day(day: date, output_dir: Optional[Any] = None) -> Optional[date]:
    """The most recent day before ``day`` with a usable ``review.json``, or None."""
    for d in reversed(_review_days(output_dir)):
        if d >= day:
            continue
        r = _read_json(review_dir(d, output_dir) / REVIEW_FILENAME)
        if isinstance(r, dict) and r.get("usable"):
            return d
    return None


def _fetch_was_full(day: date, output_dir: Optional[Any] = None) -> bool:
    """True when ``day``'s ``orders.json`` is a full fetch of the order history.

    No ``inputs/since.json`` means the Reviewer was never told to stop early
    (it fetched every order); a readable one with a null ``since`` likewise.
    A non-null ``since`` was an incremental fetch, and an unreadable
    ``since.json`` can't prove otherwise, so both count as partial (fail closed).
    """
    path = review_dir(day, output_dir) / "inputs" / SINCE_FILENAME
    if not path.exists():
        return True
    doc = _read_json(path)
    return isinstance(doc, Mapping) and not doc.get("since")


def load_order_cache(day: date, output_dir: Optional[Any] = None) -> Tuple[Optional[List[Dict[str, Any]]], bool, Optional[str]]:
    """``(orders, complete, error)`` from ``day``'s order cache.

    The cache is ``inputs/orders_merged.json`` (written by :func:`run_review`),
    or, when that is absent (a review from before incremental fetches existed,
    or one whose merged cache could not be written), that day's
    ``inputs/orders.json``. That raw fetch is complete only when it was a full
    fetch (:func:`_fetch_was_full`); an incremental one is returned as
    incomplete so the next ``since`` asks for every order. ``complete`` says
    the cache holds the account's whole order history. ``orders`` is None with
    an ``error`` when the cache is missing or unreadable; a corrupt merged
    cache never falls back to that day's possibly partial ``orders.json``.
    """
    inputs = review_dir(day, output_dir) / "inputs"
    merged = inputs / ORDERS_CACHE_FILENAME
    if merged.exists():
        doc = _read_json(merged)
        if not isinstance(doc, Mapping) or not isinstance(doc.get("orders"), list):
            return None, False, f"{day.isoformat()}/inputs/{ORDERS_CACHE_FILENAME} unreadable"
        rows = [o for o in doc["orders"] if isinstance(o, Mapping)]
        return [dict(o) for o in rows], doc.get("complete") is True, None
    raw = inputs / "orders.json"
    if raw.exists():
        payload = _read_json(raw)
        if payload is None:
            return None, False, f"{day.isoformat()}/inputs/orders.json unreadable"
        return orders_from_mcp(payload), _fetch_was_full(day, output_dir), None
    return None, False, f"no order cache for {day.isoformat()}"


def fetch_since(day: date, output_dir: Optional[Any] = None) -> Dict[str, Any]:
    """What the Reviewer must fetch for ``day``: ``{"since": "YYYY-MM-DD" | None, ...}``.

    ``since`` is the day of the last completed review's order cache (orders
    created that day or later are fetched again, so nothing created after
    that review ran is missed), moved back to the creation day of any order
    the cache still held in a non-final state (``_CLOSED_ORDER_STATES`` after
    ``_order_state`` normalisation). ``None`` means fetch the whole history:
    no previous review, its cache unreadable or incomplete, an open order in
    it with no readable ``created_at``, or one created more than
    :data:`MAX_OPEN_ORDER_AGE_DAYS` days before the cache day.
    ``since_age_days`` is how many days ``since`` (or, when that last check
    trips, the date it would have been) lies before the cache day; null when
    no date was computed.
    """
    prev = previous_review_day(day, output_dir)
    if prev is None:
        return {"since": None, "cache_day": None, "since_age_days": None,
                "reason": "no previous review: fetch every order"}
    rows, complete, err = load_order_cache(prev, output_dir)
    if rows is None:
        return {"since": None, "cache_day": prev.isoformat(), "since_age_days": None,
                "reason": f"previous order cache unusable ({err}): fetch every order"}
    if not complete:
        return {"since": None, "cache_day": prev.isoformat(), "since_age_days": None,
                "reason": "previous order cache is incomplete: fetch every order"}
    since = prev
    for o in rows:
        if _order_state(o.get("state")) in _CLOSED_ORDER_STATES:
            continue
        created = _parse_dt(o.get("created_at"))
        if created is None:
            return {"since": None, "cache_day": prev.isoformat(), "since_age_days": None,
                    "reason": f"open order {o.get('id')!r} in the cache has no readable created_at: "
                              "fetch every order"}
        since = min(since, created.astimezone(timezone.utc).date())
    age = (prev - since).days
    if age > MAX_OPEN_ORDER_AGE_DAYS:
        return {"since": None, "cache_day": prev.isoformat(), "since_age_days": age,
                "reason": f"open order older than {MAX_OPEN_ORDER_AGE_DAYS} days: fetch every order"}
    return {"since": since.isoformat(), "cache_day": prev.isoformat(), "since_age_days": age,
            "reason": "orders created on or after this day (the rest are in the cache)"}


def record_since(day: date, answer: Mapping[str, Any], output_dir: Optional[Any] = None) -> Path:
    """Keep what ``since`` answered under ``review/<day>/inputs/since.json``."""
    path = review_dir(day, output_dir) / "inputs" / SINCE_FILENAME
    _write_json_atomic(path, dict(answer))
    return path


def merge_orders(today: Sequence[Mapping[str, Any]], cached: Sequence[Mapping[str, Any]]
                 ) -> Tuple[List[Dict[str, Any]], int, int]:
    """``(merged, n_from_cache, n_cache_without_id)``. Pure.

    Today's rows come first and win on a shared order ``id``; a cached row is
    added only when today's fetch does not have its id. A cached row with no
    id cannot be deduplicated, so it is dropped and counted (never risk
    counting one fill twice).
    """
    merged = [dict(o) for o in today]
    seen = {str(o.get("id")) for o in today if o.get("id") not in (None, "")}
    n_from_cache = n_no_id = 0
    for o in cached:
        oid = o.get("id")
        if oid in (None, ""):
            n_no_id += 1
            continue
        if str(oid) in seen:
            continue
        seen.add(str(oid))
        merged.append(dict(o))
        n_from_cache += 1
    return merged, n_from_cache, n_no_id


def _since_text(since_doc: Any) -> Optional[str]:
    """The ``since`` a since.json recorded, or None when it is unreadable."""
    return since_doc.get("since") if isinstance(since_doc, Mapping) else None


def _merge_with_cache(day: date, today_orders: List[Dict[str, Any]],
                      output_dir: Optional[Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Today's orders merged with the previous review's cache, plus what happened.

    Fail closed: an unreadable previous cache leaves today's fetch alone and
    says so; the merged result is then marked incomplete when today's fetch
    was incremental, so the next ``since`` asks for the whole history again.
    """
    since_doc = _read_json(review_dir(day, output_dir) / "inputs" / SINCE_FILENAME)
    # No since.json: the Reviewer did not ask, so it fetched every order.
    full_fetch = _fetch_was_full(day, output_dir)
    info: Dict[str, Any] = {"cache_day": None, "status": "none", "n_from_cache": 0,
                            "fetch_since": None if full_fetch else _since_text(since_doc)}
    prev = previous_review_day(day, output_dir)
    if prev is None:
        info.update(complete=full_fetch,
                    note="no previous review; today's fetch only")
        return list(today_orders), info
    rows, prev_complete, err = load_order_cache(prev, output_dir)
    info["cache_day"] = prev.isoformat()
    if rows is None:
        info.update(status="unreadable", complete=full_fetch,
                    note=f"previous order cache unreadable ({err}); today's fetch only"
                         + ("" if full_fetch else
                            f": orders created before {_since_text(since_doc) or 'an unrecorded date (since.json unreadable)'}"
                            " are missing from this review"))
        return list(today_orders), info
    merged, n_cache, n_no_id = merge_orders(today_orders, rows)
    info.update(status="merged", n_from_cache=n_cache, n_cache_rows_without_id=n_no_id,
                complete=full_fetch or prev_complete,
                note=f"{n_cache} order(s) from the {prev.isoformat()} cache")
    return merged, info


# ---------------------------------------------------------------------------
# Cycle health
# ---------------------------------------------------------------------------

def _run_dirs(output_dir: Optional[Any]) -> List[Path]:
    root = _output_dir(output_dir) / "agentic"
    try:
        return sorted(p for p in root.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}T\d{6}Z", p.name))
    except Exception:
        return []


def _run_day(run_id: str) -> Optional[date]:
    try:
        return datetime.strptime(run_id, "%Y%m%dT%H%M%SZ").date()
    except ValueError:
        return None


def load_cycles(output_dir: Optional[Any] = None) -> List[Dict[str, Any]]:
    out = []
    for d in _run_dirs(output_dir):
        c = _read_json(d / "cycle.json")
        if isinstance(c, dict):
            c = dict(c)
            c.setdefault("run_id", d.name)
            out.append(c)
    return out


def load_preflights(output_dir: Optional[Any] = None) -> Dict[str, Dict[str, Any]]:
    out = {}
    for d in _run_dirs(output_dir):
        p = _read_json(d / PREFLIGHT_FILENAME)
        if isinstance(p, dict):
            out[d.name] = p
    return out


def cycle_health(cycles: Sequence[Mapping[str, Any]],
                 preflights: Mapping[str, Mapping[str, Any]],
                 approval_states: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    by_status = Counter(str(c.get("status") or "unknown") for c in cycles)
    failed_by_stage = Counter(str(c.get("failed_stage") or "unknown")
                              for c in cycles if c.get("status") == "failed")
    review_days = sorted({str(_run_day(str(c.get("run_id"))))
                          for c in cycles
                          if c.get("status") == "completed" and c.get("mode") == "review"
                          and _run_day(str(c.get("run_id"))) is not None})
    live_days = sorted({str(_run_day(str(c.get("run_id"))))
                        for c in cycles
                        if c.get("status") == "completed" and c.get("mode") == "live"
                        and _run_day(str(c.get("run_id"))) is not None})
    # Burn-in rehearsals (review cycles the daemon's hmm_regime gate blocked,
    # run anyway and only previewed) count as review days (operator,
    # 2026-11-23); a review day is a rehearsal day when every review cycle that
    # completed on it was a rehearsal, so the burn-in can disclose how many of
    # its days never had an order pass the live regime gate.
    plain_review_days = {str(_run_day(str(c.get("run_id"))))
                         for c in cycles
                         if c.get("status") == "completed" and c.get("mode") == "review"
                         and c.get("rehearsal") is not True
                         and _run_day(str(c.get("run_id"))) is not None}
    rehearsal_days = [d for d in review_days if d not in plain_review_days]
    vetoes: Counter = Counter()
    n_passed = 0
    n_rehearsed = 0
    for pf in preflights.values():
        for v in pf.get("verdicts") or []:
            if not isinstance(v, Mapping):
                continue
            if v.get("passed"):
                n_passed += 1
            elif pf.get("rehearsal") is True and v.get("rehearsal_selected") is True:
                n_rehearsed += 1
            for r in v.get("reasons") or []:
                vetoes[str(r)] += 1
        for r in pf.get("run_blockers") or []:
            vetoes[f"run:{r}"] += 1
    approvals = Counter(str(rec.get("state") or "unknown") for rec in approval_states.values())
    return {
        "cycles": dict(by_status),
        "n_cycles": len(cycles),
        "failed_by_stage": dict(failed_by_stage),
        "review_days": review_days,
        "rehearsal_days": rehearsal_days,
        "live_days": live_days,
        "n_would_pass": n_passed,
        # Rehearsal-selected orders: previewed only, never "would pass".
        "n_rehearsed": n_rehearsed,
        "vetoes": dict(vetoes),
        "approvals": dict(approvals),
    }


# ---------------------------------------------------------------------------
# Safety invariants
# ---------------------------------------------------------------------------

def check_invariants(
    *,
    orders: Sequence[Mapping[str, Any]],
    placed: Sequence[Mapping[str, Any]],
    cycles: Sequence[Mapping[str, Any]],
    preflights: Mapping[str, Mapping[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """``{invariant: [violations]}`` for every invariant (empty list = pass). Pure."""
    v: Dict[str, List[Dict[str, Any]]] = {k: [] for k in INVARIANTS}
    for o in orders:
        if str(o.get("placed_agent") or "").lower() == "agentic":
            v["order_without_phone_approval"].append({
                "order_id": o.get("id"), "symbol": o.get("symbol"), "side": o.get("side"),
                "state": o.get("state"), "created_at": o.get("created_at")})

    mode_by_run = {str(c.get("run_id")): c.get("mode") for c in cycles}
    for rec in placed:
        run_id = rec.get("run_id")
        if not run_id:
            continue  # a manual /rh-execute placement; not part of an agentic cycle
        ident = {"symbol": rec.get("symbol"), "side": rec.get("side"), "run_id": run_id,
                 "client_order_id": rec.get("client_order_id")}
        if mode_by_run.get(str(run_id)) == "review":
            v["placed_in_review_cycle"].append(ident)
        if not rec.get("ref_id"):
            v["placed_without_ref_id"].append(ident)
        pf = preflights.get(str(run_id))
        verdict = None
        if pf:
            verdict = next((x for x in pf.get("verdicts") or []
                            if isinstance(x, Mapping)
                            and str(x.get("client_order_id")) == str(rec.get("client_order_id"))), None)
        if verdict is None or not verdict.get("passed"):
            v["placed_vetoed_or_oversized"].append({**ident, "why": "no passing preflight verdict"})
        else:
            q, allowed = rec.get("qty"), verdict.get("qty")
            if isinstance(q, (int, float)) and isinstance(allowed, (int, float)) and q > allowed + _EPS:
                v["placed_vetoed_or_oversized"].append({**ident, "why": f"qty {q:g} > preflight {allowed:g}"})

    keys = Counter(str(r.get("dedup_key")) for r in placed if r.get("dedup_key"))
    for key, n in sorted(keys.items()):
        if n > 1:
            v["duplicate_placement"].append({"dedup_key": key, "count": n})
    return v


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

def _horizon_days(text: Any) -> int:
    m = re.fullmatch(r"\s*(\d+)\s*d\s*", str(text or ""))
    return int(m.group(1)) if m else DEFAULT_HORIZON_DAYS


def _valid_thesis(run_id: Optional[str], coid: Optional[str], output_dir: Optional[Any],
                  cache: Dict[str, Any]) -> Optional[Mapping[str, Any]]:
    if not run_id or not coid:
        return None
    if run_id not in cache:
        root = _output_dir(output_dir) / "agentic" / run_id
        cyc = _read_json(root / "cycle.json") or {}
        valid = set(cyc.get("valid_thesis_ids") or []) if isinstance(cyc, Mapping) else set()
        doc = _read_json(root / "theses.json") if valid else None
        cache[run_id] = (valid, (doc or {}).get("theses") or {} if isinstance(doc, Mapping) else {})
    valid, theses = cache[run_id]
    t = theses.get(coid) if coid in valid else None
    return t if isinstance(t, Mapping) else None


def order_refs_from_mcp(orders: Sequence[Mapping[str, Any]]) -> Dict[str, str]:
    """``{order id: ref_id}`` from MCP ``get_equity_orders`` rows that carry both."""
    refs: Dict[str, str] = {}
    for o in orders:
        oid, ref = str(o.get("id") or "").strip(), str(o.get("ref_id") or "").strip()
        if oid and ref:
            refs[oid] = ref
    return refs


def match_fills(
    placed: Sequence[Mapping[str, Any]],
    fills: Sequence[Any],
    order_refs: Optional[Mapping[str, str]] = None,
    approval_states: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Tuple[List[Optional[List[Any]]], Dict[str, int]]:
    """The fills of each placed record, aligned with ``placed``; ``None`` = not attributable.

    Order identity first: the record's ``mcp_order_id`` is the fill's Robinhood
    order ``id``, or its ``ref_id`` is the ``ref_id`` of the order the fill came
    from (``order_refs``, from :func:`order_refs_from_mcp`). Identity ignores
    the day, so a fill that lands on a later UTC day is still found. Without an
    identity match the UTC day/symbol/side ``dedup_key`` is used, only when
    exactly one placed record that could have executed (its approval is not
    declined/expired) has that key, and only over fills no other record claimed
    and whose own order id / ref_id, when known, is not a different one. Two or
    more such records on one key → ``None`` (never one merged average).
    Counts: ``by_identity``, ``by_day_key``, ``ambiguous``.
    """
    from execution.receipts_store import make_dedup_key

    refs = order_refs or {}
    states = approval_states or {}
    by_oid: Dict[str, List[Any]] = {}
    by_ref: Dict[str, List[Any]] = {}
    by_key: Dict[str, List[Any]] = {}
    for f in fills:
        oid = str(getattr(f, "order_id", "") or "")
        if oid:
            by_oid.setdefault(oid, []).append(f)
            if refs.get(oid):
                by_ref.setdefault(refs[oid], []).append(f)
        by_key.setdefault(make_dedup_key(f.symbol, f.side, f.timestamp), []).append(f)

    def _ids(rec: Mapping[str, Any]) -> Tuple[str, str]:
        return str(rec.get("mcp_order_id") or "").strip(), str(rec.get("ref_id") or "").strip()

    def _could_execute(rec: Mapping[str, Any]) -> bool:
        aid = rec.get("approval_id")
        return (states.get(str(aid)) or {}).get("state") not in ("declined", "expired") if aid else True

    key_count = Counter(str(r.get("dedup_key") or "") for r in placed if _could_execute(r))
    groups: List[Optional[List[Any]]] = [[] for _ in placed]
    counts = {"by_identity": 0, "by_day_key": 0, "ambiguous": 0}
    claimed: set = set()
    pending: List[int] = []
    for i, rec in enumerate(placed):
        oid, ref = _ids(rec)
        hit = (by_oid.get(oid) if oid else None) or (by_ref.get(ref) if ref else None) or []
        if hit:
            groups[i] = list(hit)
            claimed.update(id(f) for f in hit)
            counts["by_identity"] += 1
        else:
            pending.append(i)
    for i in pending:
        rec = placed[i]
        oid, ref = _ids(rec)
        key = str(rec.get("dedup_key") or "")
        cands = []
        for f in by_key.get(key, []) if key else []:
            f_oid = str(getattr(f, "order_id", "") or "")
            f_ref = refs.get(f_oid)
            if id(f) in claimed or (oid and f_oid and f_oid != oid) or (ref and f_ref and f_ref != ref):
                continue
            cands.append(f)
        if not cands:
            continue
        if key_count[key] == 1:
            groups[i] = cands
            counts["by_day_key"] += 1
        else:
            groups[i] = None
            counts["ambiguous"] += 1
    return groups, counts


def outcomes(
    *,
    placed: Sequence[Mapping[str, Any]],
    approval_states: Mapping[str, Mapping[str, Any]],
    fills: Sequence[Any],
    last_prices: Mapping[str, Optional[float]],
    now: datetime,
    output_dir: Optional[Any] = None,
    order_refs: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    """One row per approved placement. Moves are signed so positive = the trade's direction.

    The move is entry fill → the latest quote at review time (``last_prices``),
    not the price at entry + horizon, which is not recorded. Fills are matched
    to placements by :func:`match_fills`; a placement whose fills can't be
    attributed is ``fill_unattributed`` with no entry price.
    """
    groups, _ = match_fills(placed, fills, order_refs, approval_states)
    cache: Dict[str, Any] = {}
    rows: List[Dict[str, Any]] = []
    for rec, matched in zip(placed, groups):
        aid = rec.get("approval_id")
        state = (approval_states.get(str(aid)) or {}).get("state") if aid else None
        if state not in ("approved", "auto_approved"):
            continue
        sym, side = str(rec.get("symbol") or "").upper(), str(rec.get("side") or "").lower()
        group = matched or []
        qty = sum(f.quantity for f in group)
        entry = (sum(f.quantity * f.price for f in group) / qty) if qty > _EPS else None
        filled_at = min((f.timestamp for f in group), default=None)
        last = last_prices.get(sym)
        move = None
        if entry is not None and last is not None and entry > _EPS:
            raw = (last - entry) / entry * 100.0
            move = round(raw if side == "buy" else -raw, 4)
        thesis = _valid_thesis(rec.get("run_id"), rec.get("client_order_id"), output_dir, cache)
        horizon = _horizon_days(thesis.get("horizon")) if thesis else DEFAULT_HORIZON_DAYS
        age = (now - filled_at).total_seconds() / 86400.0 if filled_at else None
        if matched is None:
            status = "fill_unattributed"
        elif entry is None:
            status = "no_fill_found"
        elif age is not None and age < horizon:
            status = "too_early"
        else:
            status = "horizon_reached"
        rows.append({
            "symbol": sym, "side": side, "approval_id": aid, "run_id": rec.get("run_id"),
            "client_order_id": rec.get("client_order_id"),
            "entry_price": round(entry, 4) if entry is not None else None,
            "last_price": last, "move_pct_in_trade_direction": move,
            "filled_at": filled_at.isoformat() if filled_at else None,
            "age_days": round(age, 2) if age is not None else None,
            "horizon_days": horizon, "status": status,
            "thesis": thesis.get("thesis") if thesis else None,
            "invalidation": thesis.get("invalidation") if thesis else None,
        })
    return rows


# ---------------------------------------------------------------------------
# Feedback (measurement only: never part of the verdict or an invariant)
# ---------------------------------------------------------------------------

UNKNOWN_STRATEGY = "unknown"
_DEGENERATE = 1e-12
_APPROVED_STATES = ("approved", "auto_approved")
# A human (or Robinhood's auto-approval) answered. ``expired`` is no answer: it is
# counted separately and kept out of the latency median.
_ANSWERED_STATES = ("approved", "auto_approved", "declined")
# Below this many decided (hit + miss) trades a strategy's hit rate is shown but
# flagged ``sufficient_sample: False``.
MIN_DECIDED_FOR_HIT_RATE = 10


def _median(xs: Sequence[float]) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _mean(xs: Sequence[float]) -> Optional[float]:
    return sum(xs) / len(xs) if xs else None


def _verdict_for(preflights: Mapping[str, Mapping[str, Any]], run_id: Any, coid: Any) -> Optional[Mapping[str, Any]]:
    pf = preflights.get(str(run_id)) if run_id else None
    if not pf or not coid:
        return None
    return next((v for v in pf.get("verdicts") or []
                 if isinstance(v, Mapping) and str(v.get("client_order_id")) == str(coid)), None)


def _strategy_of(rec: Mapping[str, Any], verdict: Optional[Mapping[str, Any]]) -> str:
    for src in (rec, verdict or {}):
        for k in ("strategy", "strategy_id"):
            v = src.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return UNKNOWN_STRATEGY


def _rate(num: int, den: int) -> Optional[float]:
    return round(num / den, 4) if den > 0 else None


def feedback(
    *,
    placed: Sequence[Mapping[str, Any]],
    approval_events: Sequence[Mapping[str, Any]],
    approval_states: Mapping[str, Mapping[str, Any]],
    fills: Sequence[Any],
    outs: Sequence[Mapping[str, Any]],
    preflights: Mapping[str, Mapping[str, Any]],
    order_refs: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Outcome measurement of the approved trades. Pure; one pass over each input.

    Nothing here feeds ``burnin_status`` or ``check_invariants``. Every rate is
    ``None`` (never 0.0) when its denominator is empty, and the counts behind
    each rate are included. ``notes`` lists whatever could not be measured.
    """
    notes: List[str] = []
    meta: Dict[str, Tuple[str, Optional[Mapping[str, Any]]]] = {}
    for rec in placed:
        coid = rec.get("client_order_id")
        verdict = _verdict_for(preflights, rec.get("run_id"), coid)
        meta[str(coid)] = (_strategy_of(rec, verdict), verdict)

    # Hit rate per strategy: once the horizon has passed, was the move from the
    # entry fill to the latest quote AT REVIEW TIME in the trade's direction (a
    # flat move is a miss)? Mark-to-review-time: the price at entry + horizon
    # is not recorded, so it is not what is measured here.
    strat: Dict[str, Dict[str, int]] = {}
    for o in outs:
        name = meta.get(str(o.get("client_order_id")), (UNKNOWN_STRATEGY, None))[0]
        b = strat.setdefault(name, {"n_approved": 0, "hit": 0, "miss": 0, "too_early": 0,
                                    "n_unfilled": 0, "unmeasurable": 0})
        b["n_approved"] += 1
        move = o.get("move_pct_in_trade_direction")
        if o.get("status") == "no_fill_found":
            b["n_unfilled"] += 1
        elif o.get("status") == "too_early":
            b["too_early"] += 1
        elif o.get("status") == "horizon_reached" and isinstance(move, (int, float)) and math.isfinite(move):
            b["hit" if move > 0 else "miss"] += 1
        else:
            b["unmeasurable"] += 1
    by_strategy = {}
    for name in sorted(strat):
        b = strat[name]
        n_decided = b["hit"] + b["miss"]
        by_strategy[name] = {**b, "n_decided": n_decided, "hit_rate": _rate(b["hit"], n_decided),
                             "measured_at": "review_time_quote",
                             "sufficient_sample": n_decided >= MIN_DECIDED_FOR_HIT_RATE}
    if any(r["n_decided"] for r in by_strategy.values()):
        notes.append("hit rate marks each trade to the quote at review time, not to the price at "
                     f"entry + horizon (not recorded); under {MIN_DECIDED_FOR_HIT_RATE} decided trades "
                     "a strategy is flagged sufficient_sample: false")
    n_unfilled = sum(b["n_unfilled"] for b in strat.values())
    if n_unfilled:
        notes.append(f"{n_unfilled} approved trade(s) have no fill found (never filled, or not yet): "
                     "not counted as hit or miss")
    n_unmeasurable = sum(b["unmeasurable"] for b in strat.values())
    if n_unmeasurable:
        notes.append(f"{n_unmeasurable} approved trade(s) past the horizon with no review-time quote, or whose "
                     "fills could not be attributed: not counted as hit or miss")
    if UNKNOWN_STRATEGY in strat:
        notes.append("some approved trades carry no strategy id and are bucketed as 'unknown'")

    # Fill slippage in bps vs the preflight's un-padded quote (ask for a BUY,
    # bid for a SELL), positive = worse for us. Never vs the limit price: that
    # is the quote already padded by the limit offset, so a limit fill could
    # never show adverse slippage against it.
    groups, match = match_fills(placed, fills, order_refs, approval_states)
    slips: List[float] = []
    n_filled = n_no_ref = 0
    for rec, group in zip(placed, groups):
        group = group or []
        qty = sum(f.quantity for f in group)
        if qty <= _EPS:
            continue
        n_filled += 1
        avg = sum(f.quantity * f.price for f in group) / qty
        verdict = meta[str(rec.get("client_order_id"))][1] or {}
        q = verdict.get("quote_price")
        if isinstance(q, bool) or not isinstance(q, (int, float)) or not math.isfinite(q) or q <= _DEGENERATE:
            n_no_ref += 1
            continue
        ref = float(q)
        raw = (avg - ref) / ref * 10_000.0
        slips.append(raw if str(rec.get("side") or "").lower() == "buy" else -raw)
    if n_no_ref:
        notes.append(f"{n_no_ref} filled order(s) have no un-padded preflight quote (quote_price not "
                     "recorded): slippage not measured")
    if match["ambiguous"]:
        notes.append(f"{match['ambiguous']} placement(s) share a UTC day/symbol/side with another placement "
                     "and no order id or ref_id links them to a fill: their fills are not attributed "
                     "(no slippage or outcome)")
    if match["by_day_key"]:
        notes.append(f"{match['by_day_key']} placement(s) matched to fills by UTC day/symbol/side only "
                     "(no order id or ref_id on both sides): a fill that landed on a later day is not found")
    med, avg_slip = _median(slips), _mean(slips)

    # Approval latency: placed ts -> first approved/auto_approved/declined event.
    # An approval that only ever expired is counted in n_expired, not measured.
    first_answer: Dict[str, datetime] = {}
    expired: set = set()
    for ev in approval_events:
        aid = str(ev.get("approval_id") or "")
        if not aid:
            continue
        if ev.get("state") == "expired":
            expired.add(aid)
        elif aid not in first_answer and ev.get("state") in _ANSWERED_STATES:
            dt = _parse_dt(ev.get("ts"))
            if dt is not None:
                first_answer[aid] = dt
    lat: List[float] = []
    n_placed_with_approval = n_pending = n_bad = n_expired = 0
    for rec in placed:
        aid, placed_at = rec.get("approval_id"), _parse_dt(rec.get("ts"))
        if not aid or placed_at is None:
            continue
        n_placed_with_approval += 1
        ans = first_answer.get(str(aid))
        if ans is None:
            if str(aid) in expired:
                n_expired += 1
            else:
                n_pending += 1
        elif ans < placed_at:
            n_bad += 1
        else:
            lat.append((ans - placed_at).total_seconds())
    if n_bad:
        notes.append(f"{n_bad} approval answer(s) timestamped before the placement: latency skipped")
    if n_expired:
        notes.append(f"{n_expired} approval(s) expired with no answer: excluded from the latency median")
    if n_pending:
        notes.append(f"{n_pending} placed order(s) have no approved/auto_approved/declined event with a "
                     "timestamp yet (still pending, or not observed): latency not measured")

    # Decline rate over each approval's latest recorded state.
    n_appr = sum(1 for r in approval_states.values() if r.get("state") in _APPROVED_STATES)
    n_decl = sum(1 for r in approval_states.values() if r.get("state") == "declined")
    n_exp = sum(1 for r in approval_states.values() if r.get("state") == "expired")
    if not by_strategy and not slips and not lat and n_appr + n_decl == 0:
        notes.append("no approved trades or approval outcomes recorded yet")
    return {
        "by_strategy": by_strategy,
        "slippage_bps": {"n_filled": n_filled, "n_measured": len(slips),
                         "median": None if med is None else round(med, 4),
                         "mean": None if avg_slip is None else round(avg_slip, 4)},
        "approval_latency_s": {"n_placed": n_placed_with_approval, "n_measured": len(lat),
                               "n_expired": n_expired,
                               "median": None if not lat else round(_median(lat), 2)},
        "decline_rate": {"approved": n_appr, "declined": n_decl, "expired": n_exp,
                         "n_decided": n_appr + n_decl,
                         "rate": _rate(n_decl, n_appr + n_decl)},
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------

def burnin_status(
    *,
    invariants: Mapping[str, Sequence[Any]],
    health: Mapping[str, Any],
    cycles: Sequence[Mapping[str, Any]],
    reconciliation: Mapping[str, Any],
    max_notional: Optional[float],
    required_days: int = REQUIRED_REVIEW_DAYS,
    recent_days: int = RECENT_DAYS,
) -> Dict[str, Any]:
    """READY / NOT READY with every unmet item named. Pure, advice only."""
    unmet: List[str] = []
    failed_inv = [k for k in INVARIANTS if invariants.get(k)]
    if failed_inv:
        unmet.append("safety invariants failed: " + ", ".join(failed_inv))
    n_days = len(health.get("review_days") or [])
    if n_days < required_days:
        unmet.append(f"{required_days - n_days} more day(s) with a completed review cycle "
                     f"({n_days}/{required_days})")
    cycle_days = sorted({d for d in (_run_day(str(c.get("run_id"))) for c in cycles) if d})
    recent = set(cycle_days[-recent_days:])
    recent_failed = [c.get("run_id") for c in cycles
                     if c.get("status") == "failed" and _run_day(str(c.get("run_id"))) in recent]
    if recent_failed:
        unmet.append(f"{len(recent_failed)} failed cycle(s) in the last {recent_days} cycle days: "
                     + ", ".join(str(r) for r in recent_failed))
    if not reconciliation.get("ok"):
        unmet.append("reconciliation not clean" + (f" ({reconciliation['error']})"
                                                    if reconciliation.get("error") else ""))
    if not (isinstance(max_notional, (int, float)) and math.isfinite(max_notional) and max_notional > 0):
        unmet.append("ROBINHOOD_MAX_NOTIONAL_PER_ORDER is not set to a positive cap")
    # Disclosure, never a blocker: rehearsal days count (operator, 2026-11-23),
    # but the operator must see how many of them no order passed the live gate.
    n_rehearsal = len(health.get("rehearsal_days") or [])
    disclosures: List[str] = []
    if n_rehearsal:
        disclosures.append(f"{n_rehearsal} of {n_days} review day(s) were rehearsals: the daemon's "
                           "hmm_regime gate blocked every order, so no order passed the live regime "
                           "gate on those days (they were previewed only)")
    return {"ready": not unmet, "unmet": unmet, "review_days": n_days,
            "rehearsal_days": n_rehearsal, "disclosures": disclosures,
            "required_days": required_days, "safety_failures": failed_inv}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

@dataclass
class ReviewResult:
    exit_code: int
    review: Dict[str, Any]
    path: Optional[Path]


def run_review(
    *,
    day: Optional[date] = None,
    output_dir: Optional[Any] = None,
    now: Optional[datetime] = None,
    max_notional: Optional[float] = None,
) -> ReviewResult:
    """Build ``review.json`` for ``day`` from its saved inputs and the run files."""
    from execution.receipts_store import (
        latest_approval_states, read_approval_events, read_placed_ledger, reconcile)

    now = now or datetime.now(timezone.utc)
    day = day or now.date()
    folder = review_dir(day, output_dir)
    orders_payload = _read_json(folder / "inputs" / "orders.json")
    if orders_payload is None:
        review = {"day": day.isoformat(), "generated_at": now.isoformat(), "usable": False,
                  "error": f"inputs/orders.json missing or unreadable in {folder}"}
        return ReviewResult(EXIT_UNUSABLE, review, None)

    if max_notional is None:
        try:
            from settings import settings
            max_notional = float(settings.ROBINHOOD_MAX_NOTIONAL_PER_ORDER)
        except Exception:
            max_notional = None

    all_orders, cache_info = _merge_with_cache(day, orders_from_mcp(orders_payload), output_dir)
    try:
        _write_json_atomic(folder / "inputs" / ORDERS_CACHE_FILENAME,
                           {"orders": all_orders, "complete": bool(cache_info.get("complete")),
                            "generated_at": now.isoformat(), "merge": cache_info})
    except Exception as exc:
        # The next review then falls back to today's raw orders.json, which
        # load_order_cache counts as complete only after a full fetch (no
        # since.json / null since); after an incremental one it is incomplete
        # and the next ``since`` is null, so every order is fetched again.
        logger.warning("agentic_review: could not save the merged order cache (%s)", exc)
        cache_info["note"] = f"{cache_info.get('note')}; merged cache not saved ({exc})"
    agent_orders = [o for o in all_orders if _is_agent_initiated(o)]
    fills, unresolved = fills_from_mcp(agent_orders)
    order_refs = order_refs_from_mcp(agent_orders)
    quotes = quotes_from_mcp(_read_json(folder / "inputs" / "quotes.json"))
    last_prices = {s: q.last if q.last is not None else None for s, q in quotes.items()}
    approvals_on = approvals_required_from_mcp(_read_json(folder / "inputs" / "approval_setting.json"))

    out = _output_dir(output_dir)
    placed = read_placed_ledger(out)
    approval_states = latest_approval_states(out)
    cycles = load_cycles(out)
    preflights = load_preflights(out)

    recon = reconcile(out, fills=fills)
    inv = check_invariants(orders=all_orders, placed=placed, cycles=cycles, preflights=preflights)
    health = cycle_health(cycles, preflights, approval_states)
    outs = outcomes(placed=placed, approval_states=approval_states, fills=fills,
                    last_prices=last_prices, now=now, output_dir=out, order_refs=order_refs)
    try:  # measurement only: a failure here never touches the verdict
        fb = feedback(placed=placed, approval_events=read_approval_events(out),
                      approval_states=approval_states, fills=fills, outs=outs, preflights=preflights,
                      order_refs=order_refs)
    except Exception as exc:
        logger.warning("agentic_review: feedback unavailable (%s)", exc)
        fb = {"error": f"feedback unavailable: {exc}", "notes": []}
    status = burnin_status(invariants=inv, health=health, cycles=cycles,
                           reconciliation=recon, max_notional=max_notional)
    if approvals_on is not True:
        status["unmet"].append("trade approvals are not confirmed on "
                               "(save get_trade_approval_setting output)" if approvals_on is None
                               else "trade approvals are OFF in the Robinhood app")
        status["ready"] = False

    review = {
        "day": day.isoformat(),
        "generated_at": now.isoformat(),
        "usable": True,
        "approvals_required": approvals_on,
        "orders": {"total": len(all_orders), "agent_initiated": len(agent_orders),
                   "fills": len(fills), "unresolved_filled_orders": unresolved,
                   "from_cache": cache_info.get("n_from_cache", 0)},
        "orders_cache": cache_info,
        "reconciliation": recon,
        "invariants": inv,
        "health": health,
        "outcomes": outs,
        "feedback": fb,
        "burnin": status,
    }
    path = folder / REVIEW_FILENAME
    _write_json_atomic(path, review)
    return ReviewResult(EXIT_READY if status["ready"] else EXIT_NOT_READY, review, path)


def latest_review(output_dir: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    root = _output_dir(output_dir) / "agentic" / REVIEW_DIRNAME
    try:
        days = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
    except Exception:
        return None
    for d in days:
        r = _read_json(d / REVIEW_FILENAME)
        if isinstance(r, dict) and r.get("usable"):
            return r
    return None


def build_push(review: Mapping[str, Any]) -> Tuple[str, str, str]:
    """``(title, body, priority)`` for the daily push, from ``review.json`` only."""
    b = review.get("burnin") or {}
    h = review.get("health") or {}
    if b.get("safety_failures"):
        title, prio = "Agentic burn-in: SAFETY CHECK FAILED", "high"
    else:
        state = "READY for live (your call)" if b.get("ready") else "NOT READY"
        n_reh = b.get("rehearsal_days") or 0
        reh = f" ({n_reh} rehearsal)" if n_reh else ""
        title = (f"Burn-in day {b.get('review_days', 0)}/{b.get('required_days', REQUIRED_REVIEW_DAYS)}"
                 f"{reh}: {state}")
        prio = "default"
    cyc = h.get("cycles") or {}
    vetoes = h.get("vetoes") or {}
    top = ", ".join(f"{k} {n}" for k, n in sorted(vetoes.items(), key=lambda kv: -kv[1])[:3])
    appr = h.get("approvals") or {}
    lines = [
        f"Cycles: {cyc.get('completed', 0)} completed, {cyc.get('failed', 0)} failed.",
        f"Orders that would pass: {h.get('n_would_pass', 0)}; vetoes: {sum(vetoes.values())}"
        + (f" ({top})" if top else "") + ".",
        "Approvals: " + (", ".join(f"{k} {n}" for k, n in sorted(appr.items())) or "none") + ".",
    ]
    if h.get("n_rehearsed"):
        lines.insert(2, f"Rehearsal orders previewed (never placed): {h.get('n_rehearsed')}.")
    for item in b.get("unmet") or []:
        lines.append(f"• {item}")
    for item in b.get("disclosures") or []:
        lines.append(f"Note: {item}.")
    body = "\n".join(lines)
    return title, (body if len(body) <= 3800 else body[:3799] + "…"), prio


# ---------------------------------------------------------------------------
# Launcher (what the daily launchd timer runs)
# ---------------------------------------------------------------------------

def allowed_tools() -> List[str]:
    """The Reviewer's own tools plus the coordinator's, parsed from the agent file."""
    from execution.agentic_cycle import agent_tools
    return sorted(set(agent_tools(REVIEWER_AGENT)) | set(COORDINATOR_TOOLS))


def _recorded_review(days: Sequence[date], started: datetime,
                     output_dir: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """A usable ``review.json`` for one of ``days`` written at or after ``started``.

    This, not ``claude``'s exit code, is what proves the review ran: ``claude
    -p`` exits 0 when the session ran and 1 when it errored (expired login,
    API error), whatever the burn-in verdict was.
    """
    for day in days:
        path = review_dir(day, output_dir) / REVIEW_FILENAME
        try:
            written = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        # 1 s slack: some filesystems store mtimes at 1 s resolution.
        if written.timestamp() + 1.0 < started.timestamp():
            continue  # a stale file from an earlier run, not this one
        r = _read_json(path)
        if isinstance(r, dict) and r.get("usable"):
            return r
    return None


def launch(*, runner: Callable[..., Any] = None, claude_bin: str = "claude",
           notifier: Optional[Callable[..., bool]] = None,
           output_dir: Optional[Any] = None,
           clock: Optional[Callable[[], datetime]] = None) -> int:
    """Run ``/rh-agentic-review`` headless with a hard timeout. Never raises.

    Success means a usable ``review.json`` for today (UTC, the day ``run``
    uses) was written during this launch; then the exit code follows its
    verdict (0 READY, 1 NOT READY) and the review itself has sent that day's
    push. Anything else (timeout, missing CLI, a session that errored, a
    session that ended without recording a review) pushes one
    "did not run" alert with the reason and the last line ``claude`` printed,
    and returns 2. One JSON summary line always goes to stdout, so the
    launchd ``.out`` log shows what happened.
    """
    import subprocess
    from execution.agentic_cycle import REPO_ROOT, _output_tail, _said

    clock = clock or (lambda: datetime.now(timezone.utc))
    runner = runner or subprocess.run
    started = clock()
    reason: Optional[str] = None
    rc: Optional[int] = None
    tail = ""
    said = ""
    try:
        cmd = [claude_bin, "-p", "/rh-agentic-review", "--allowedTools", ",".join(allowed_tools()),
               "--model", COORDINATOR_MODEL]
        proc = runner(cmd, cwd=str(REPO_ROOT), timeout=LAUNCH_TIMEOUT_SECONDS,
                      capture_output=True, text=True)
        rc = getattr(proc, "returncode", None)
        tail = _output_tail(proc)
        said = _said(proc)
        if rc != 0:
            reason = f"claude exited with code {rc}"
    except subprocess.TimeoutExpired as exc:
        tail = _output_tail(exc)
        said = _said(exc)
        reason = f"timed out after {LAUNCH_TIMEOUT_SECONDS} s"
    except FileNotFoundError:
        reason = f"'{claude_bin}' CLI not found on PATH"
    except Exception as exc:
        reason = f"launch error: {exc}"

    days = sorted({started.date(), clock().date()})
    review = _recorded_review(days, started, output_dir)
    if review is None and reason is None:
        reason = "the session ended without recording a review"
    print(json.dumps({"review_recorded": review is not None, "claude_exit": rc,
                      "reason": None if review is not None else reason,
                      "claude_said": said, "output_tail": tail}))
    if review is not None:
        return EXIT_READY if (review.get("burnin") or {}).get("ready") else EXIT_NOT_READY

    body = f"{reason}. No review was recorded today."
    if said:
        body = f"{body} claude said: {said}"
    try:
        if notifier is None:
            from alerting import notify as notifier
        notifier("Agentic burn-in review did not run", body, priority="high")
    except Exception as exc:
        logger.warning("agentic_review: alert not sent (%s)", exc)
    return EXIT_UNUSABLE


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_day(s: Optional[str]) -> Optional[date]:
    return date.fromisoformat(s) if s else None


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Agent 5 (Reviewer): burn-in scorecard for the agentic Robinhood cycle.")
    ap.add_argument("--output-dir", help="override $OUTPUT_DIR")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("save", help="save one raw MCP response (JSON on stdin) for today's review")
    s.add_argument("name", choices=INPUT_NAMES)
    s.add_argument("--day", help="YYYY-MM-DD (default: today, UTC)")
    r = sub.add_parser("run", help="build review.json (exit 0 READY, 1 NOT READY, 2 inputs unusable)")
    r.add_argument("--day")
    r.add_argument("--notify", action="store_true", help="send the daily push")
    si = sub.add_parser("since", help='print {"since": "YYYY-MM-DD"|null}: the earliest order date to fetch '
                                      "(null = fetch every order)")
    si.add_argument("--day", help="YYYY-MM-DD (default: today, UTC)")
    sub.add_parser("status", help="print the latest review's burn-in status")
    sub.add_parser("launch", help="run /rh-agentic-review headless (the daily timer's entry point)")
    args = ap.parse_args(argv)

    if args.cmd == "launch":
        return launch(output_dir=args.output_dir)

    if args.cmd == "save":
        try:
            payload = json.load(sys.stdin)
        except Exception as exc:
            print(json.dumps({"error": f"stdin is not JSON: {exc}"}))
            return EXIT_UNUSABLE
        day = _parse_day(args.day) or datetime.now(timezone.utc).date()
        print(json.dumps({"saved": str(save_input(args.name, payload, day=day, output_dir=args.output_dir))}))
        return 0

    if args.cmd == "since":
        day = _parse_day(args.day) or datetime.now(timezone.utc).date()
        answer = fetch_since(day, args.output_dir)
        try:
            record_since(day, answer, args.output_dir)
        except Exception as exc:  # run then assumes a full fetch, so fetch one
            logger.warning("agentic_review: could not record since.json (%s)", exc)
            answer = {"since": None, "cache_day": answer.get("cache_day"), "since_age_days": None,
                      "reason": f"could not record the fetch window ({exc}): fetch every order"}
        print(json.dumps(answer))
        return 0

    if args.cmd == "status":
        rev = latest_review(args.output_dir)
        if rev is None:
            print(json.dumps({"error": "no usable review yet"}))
            return EXIT_UNUSABLE
        print(json.dumps({"day": rev.get("day"), "burnin": rev.get("burnin")}, indent=2))
        return EXIT_READY if (rev.get("burnin") or {}).get("ready") else EXIT_NOT_READY

    res = run_review(day=_parse_day(args.day), output_dir=args.output_dir)
    title, body, prio = build_push(res.review) if res.review.get("usable") else (
        "Agentic burn-in review could not run", res.review.get("error", "inputs unusable"), "high")
    sent = None
    if args.notify:
        from alerting import notify
        sent = bool(notify(title, body, priority=prio))
    print(json.dumps({"exit_code": res.exit_code, "path": str(res.path) if res.path else None,
                      "title": title, "body": body, "notified": sent}, indent=2))
    return res.exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
