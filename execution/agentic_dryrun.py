"""Agentic dry-run mode: exercise the Robinhood agentic preflight, Scout and Analyst paths on a clearly-marked SYNTHETIC queue in a sandbox folder, with no order ever reaching Robinhood or the operator's phone.

Why
---
During the burn-in every queued intent was risk-gate blocked, so the unattended
cycle (``/rh-agentic-cycle``) never ran its Risk Manager → Scout ∥ Analyst
stages on a real intent. ``/rh-agentic-dryrun`` (``.claude/commands/``) runs
those stages against a synthetic intent this module creates. The Trader is
never part of it.

Isolation (every path below is the SANDBOX, never the real one)
---------------------------------------------------------------
``create`` makes ``OUTPUT_DIR/agentic/dryrun/<dryrun_id>/`` and treats it as a
private OUTPUT_DIR:

* ``execution_queue.json`` — the synthetic queue. The queue and every intent
  carry ``dry_run``/``synthetic``/``agentic_dry_run: true``; ``mode`` is
  ``review``; ``allow_place`` is false; each ``client_order_id`` is
  ``dryrun-`` + ``make_client_order_id("agentic_dryrun", ...)`` (deterministic).
* ``agentic/<queue run id>/`` — the run folder the real preflight / research
  validators derive from the queue timestamp: ``inputs/``, ``preflight.json``,
  ``research.json``, ``theses.json``.
* ``dryrun.json`` — the manifest (what was run, with which inputs).
* ``active.json`` — the "dry run in progress" marker (below).

Running-cycle exclusion (both directions)
-----------------------------------------
The project-wide MCP capture hook (``execution/agentic_inputs.py``) files every
Robinhood/investyo call made while a REAL cycle is running into that cycle's
``inputs/raw/``, and the cycle's ``assemble`` merges them. So a dry run and a
real cycle must never overlap:

* the dry run refuses to start, and every step re-checks, while a real cycle
  runs (:func:`ensure_no_running_cycle`; ``guard`` is the re-check the
  ``/rh-agentic-dryrun`` coordinator runs before and after each step whose
  agents make live read calls);
* the dry run holds ``<sandbox>/active.json`` from ``create`` until ``end``,
  and the real cycle's gate (``execution.agentic_cycle``) skips with
  ``dryrun_active`` while a live marker exists (:func:`active_dry_run`).

Both sides set their own flag first and then check the other's (``create``
writes the marker, then looks for a running cycle; the cycle's ``begin``
writes ``cycle.json``, then looks for a marker and backs out), so a start at
the same moment cannot slip both past each other.

Staleness: each step is a separate short-lived CLI process, so a pid says
nothing about whether the dry run is still going (the pid is recorded for
the audit trail only). A marker is live while its ``heartbeat_at`` (refreshed
by ``create``, ``guard``, ``preflight`` and ``validate``) is within
:data:`ACTIVE_STALE_AFTER_MINUTES` and its ``started_at`` within
:data:`ACTIVE_MAX_LIFETIME_MINUTES`; a crashed dry run blocks real cycles for
at most that long. An unreadable marker counts from its file mtime (live while
fresh: fail closed toward skipping the real cycle, never forever).

Nothing here writes the real queue, the real placed/receipts/approvals
ledgers, a ``cycle.json``, ``agentic_holdings.json`` or a push. The burn-in
review (``execution/agentic_review.py::_run_dirs``) reads only direct
``agentic/<YYYYmmddTHHMMSSZ>`` folders, so ``agentic/dryrun/...`` never enters
its counts. Every placing path also refuses a dry-run object outright
(``execution/dryrun_markers.py``).

Inputs (``--inputs``)
---------------------
* ``fixture`` — a synthetic Agentic account (``--price`` is required: the
  quote and decision price are the operator's number, never a guessed one;
  ``--fixture-cash`` is a stated synthetic constant). Every file carries
  ``"synthetic": true``.
* ``live`` — the folder is left empty for the read-only Risk Manager to fill
  from the real Agentic account (``/rh-agentic-dryrun`` step 2).
* ``--inputs-from DIR`` — copies saved input files (e.g. an earlier real run's
  ``inputs/``) with their original mtimes, so the preflight's staleness checks
  still see the data's real age.

CLI (exit codes: 0 ok, 1 the wrapped check failed, 2 unusable input, 3 refused)::

    python -m execution.agentic_dryrun create --symbol AAPL --inputs fixture --price 190.5
    python -m execution.agentic_dryrun preflight <dryrun_id> [--assume-market-open]
    python -m execution.agentic_dryrun validate <dryrun_id>
    python -m execution.agentic_dryrun guard <dryrun_id>     # re-check + heartbeat
    python -m execution.agentic_dryrun end <dryrun_id>       # release the marker
    python -m execution.agentic_dryrun paths <dryrun_id>

This module calls no Robinhood tool and defines no order symbol
(``tests/test_pipeline_smoke.py::_EXECUTION_ZONE_GUARDED_FILES``).
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from execution.dryrun_markers import (
    DRY_RUN_COID_PREFIX, DRY_RUN_DIRNAME, DRY_RUN_RUN_ID_PREFIX, DRY_RUN_STRATEGY_ID, MARKER_KEYS)

logger = logging.getLogger(__name__)

MANIFEST_FILENAME = "dryrun.json"
ACTIVE_FILENAME = "active.json"
#: A dry-run marker whose last heartbeat is older than this is stale (a crashed
#: dry run). Generous against one step (the live Risk Manager, or the Scout and
#: Analyst together, take minutes); the coordinator heartbeats around each.
ACTIVE_STALE_AFTER_MINUTES = 30.0
#: Hard ceiling on one dry run holding the marker, however often it heartbeats.
ACTIVE_MAX_LIFETIME_MINUTES = 90.0
QUEUE_FILENAME = "execution_queue.json"
INPUTS_DIRNAME = "inputs"
#: Input files the preflight reads (``--<name>`` → ``inputs/<name>.json``).
INPUT_FILES = ("portfolio", "positions", "quotes", "approvals", "open_orders", "earnings")
INPUT_MODES = ("fixture", "live")
#: Synthetic Agentic-account cash for ``--inputs fixture`` (a stated dry-run constant).
DEFAULT_FIXTURE_CASH = 1000.0
DEFAULT_NOTIONAL = 25.0
BLACKOUT_DAYS = 2  # the same earnings blackout /rh-agentic-cycle passes the preflight

EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_UNUSABLE = 2
EXIT_REFUSED = 3

_ID_RE = re.compile(r"^" + re.escape(DRY_RUN_RUN_ID_PREFIX) + r"\d{8}T\d{6}Z$")
_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")

#: The never-list the coordinator and the manifest repeat verbatim.
NEVER = (
    "never invoke rh-trader",
    "never call place_equity_order",
    "never call decline_trade_approval",
    "never run execution.agentic_cycle or execution.agentic_holdings save",
    "never write $OUTPUT_DIR/execution_queue.json or the real ledgers",
)

#: Preflight vetoes a dry run can NEVER trigger, whatever its inputs: the
#: preflight reads the placed and approvals ledgers from ``--output-dir``, which
#: is the sandbox, and the sandbox's ledgers are always empty. A "passed" dry-run
#: verdict says nothing about these.
LEDGER_UNEXERCISED_VETOES = (
    {"code": "already_submitted_today",
     "why": "same-day dedup reads the placed ledger; the sandbox ledger is empty"},
    {"code": "declined_recently",
     "why": "the decline cooldown reads the approvals ledger (empty in the sandbox); only declines "
            "inside the saved get_trade_approvals payload are seen"},
    {"code": "pending_notional_unavailable",
     "why": "a pending BUY approval's dollar amount is filled from the placed ledger, which is empty, "
            "so the ledger fallback is never exercised"},
)

#: Vetoes that ``--inputs fixture`` cannot trigger either: the synthetic account
#: is built to be clean (no approvals, no open orders, no holdings, no earnings
#: date, bid == ask == decision price, flat day, fresh timestamps).
FIXTURE_UNEXERCISED_VETOES = (
    {"code": "approval_already_pending", "why": "fixture approvals list is empty"},
    {"code": "pending_approval_unidentified", "why": "fixture approvals list is empty"},
    {"code": "approvals_unreadable", "why": "fixture approvals payload is well-formed"},
    {"code": "open_buy_order_exists", "why": "fixture open-orders list is empty"},
    {"code": "open_orders_unavailable", "why": "fixture open-orders payload is well-formed"},
    {"code": "earnings_within_blackout", "why": "fixture earnings map has no date"},
    {"code": "earnings_date_unavailable", "why": "fixture earnings map covers the symbol"},
    {"code": "spread_too_wide", "why": "fixture bid == ask"},
    {"code": "price_ran_up", "why": "fixture quote == decision price"},
    {"code": "sector_limit", "why": "fixture account holds no positions"},
    {"code": "daily_loss_limit", "why": "fixture previous close == price (flat day)"},
    {"code": "portfolio_heat_over_limit", "why": "fixture account holds no positions"},
    {"code": "quote_stale", "why": "fixture quote timestamp is the creation time"},
    {"code": "inputs_stale", "why": "fixture files are written at creation time"},
)


def unexercised_vetoes(inputs_mode: str, *, market_open_assumed: bool = False) -> List[Dict[str, str]]:
    """The preflight vetoes this dry run structurally could not trigger (for the report)."""
    out = [dict(v) for v in LEDGER_UNEXERCISED_VETOES]
    if inputs_mode == "fixture":
        out += [dict(v) for v in FIXTURE_UNEXERCISED_VETOES]
    if market_open_assumed:
        out.append({"code": "market_closed", "why": "--assume-market-open read the market as open"})
    return out


def _parse_ts(ts: Any) -> Optional[datetime]:
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _id_time(dryrun_id: str) -> Optional[datetime]:
    try:
        return datetime.strptime(dryrun_id[len(DRY_RUN_RUN_ID_PREFIX):], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _marker_live(marker: Optional[Mapping[str, Any]], mtime: Optional[datetime], now: datetime) -> bool:
    """Live = heartbeat (else file mtime) within the stale bound, start within the lifetime."""
    m = marker if isinstance(marker, Mapping) else {}
    beat = _parse_ts(m.get("heartbeat_at")) or mtime
    start = _parse_ts(m.get("started_at")) or beat
    if beat is None or start is None:
        return False
    return ((now - beat).total_seconds() <= ACTIVE_STALE_AFTER_MINUTES * 60
            and (now - start).total_seconds() <= ACTIVE_MAX_LIFETIME_MINUTES * 60)


def active_dry_run(output_dir: Optional[Any] = None, *, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The live dry-run marker (newest first), or None.

    Only sandboxes whose id time is within :data:`ACTIVE_MAX_LIFETIME_MINUTES`
    (plus the stale bound) are read, so old sandboxes cost nothing. A marker
    that exists but can't be parsed counts from its mtime and is returned as
    ``{"dryrun_id", "unreadable": True}`` while fresh. Raises when the dry-run
    folder exists but can't be listed (the caller fails closed).
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    root = dryrun_root(output_dir)
    if not root.exists():
        return None
    horizon = (ACTIVE_MAX_LIFETIME_MINUTES + ACTIVE_STALE_AFTER_MINUTES) * 60
    for entry in sorted((p for p in root.iterdir() if _ID_RE.match(p.name)), key=lambda p: p.name, reverse=True):
        created = _id_time(entry.name)
        if created is None or (now - created).total_seconds() > horizon:
            continue
        path = entry / ACTIVE_FILENAME
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        marker = _read_json(path)
        if not isinstance(marker, dict):
            if _marker_live(None, mtime, now):
                return {"dryrun_id": entry.name, "unreadable": True, "path": str(path)}
            continue
        if _marker_live(marker, mtime, now):
            return {**marker, "dryrun_id": marker.get("dryrun_id") or entry.name, "path": str(path)}
    return None


def heartbeat(dryrun_id: str, output_dir: Optional[Any] = None, *, now: Optional[datetime] = None,
              create: bool = False) -> Dict[str, Any]:
    """Write/refresh this dry run's ``active.json``. Returns the marker.

    Raises ``RuntimeError`` (refused) when the dry run has ended (``end``
    ran). A missing marker is re-created for a dry run that never ended. The
    original ``started_at`` is kept, so heartbeats never extend the
    :data:`ACTIVE_MAX_LIFETIME_MINUTES` ceiling.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    sandbox = sandbox_dir(dryrun_id, output_dir)
    path = sandbox / ACTIVE_FILENAME
    old = _read_json(path) if path.exists() else None
    if not create:
        manifest = _read_json(sandbox / MANIFEST_FILENAME)
        if isinstance(manifest, dict) and manifest.get("ended_at"):
            raise RuntimeError(f"dry run {dryrun_id} already ended at {manifest['ended_at']}; start a new one")
    started = _parse_ts((old or {}).get("started_at")) if isinstance(old, dict) else None
    if started is None and not create:
        started = _id_time(dryrun_id)
    started = started or now
    marker = {
        **_markers(),
        "dryrun_id": dryrun_id,
        "pid": os.getpid(),       # audit only: every step is its own short-lived process
        "ppid": os.getppid(),
        "started_at": started.isoformat(),
        "heartbeat_at": now.isoformat(),
        "stale_after_minutes": ACTIVE_STALE_AFTER_MINUTES,
        "max_lifetime_minutes": ACTIVE_MAX_LIFETIME_MINUTES,
    }
    _write_json_atomic(path, marker)
    return marker


def end(dryrun_id: str, output_dir: Optional[Any] = None, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Release the marker and record ``ended_at``. Idempotent."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    sandbox = sandbox_dir(dryrun_id, output_dir)
    try:
        (sandbox / ACTIVE_FILENAME).unlink()
        released = True
    except FileNotFoundError:
        released = False
    path = sandbox / MANIFEST_FILENAME
    manifest = _read_json(path)
    if isinstance(manifest, dict):
        manifest.setdefault("ended_at", now.isoformat())
        _write_json_atomic(path, manifest)
    return {"dryrun_id": dryrun_id, "released": released}


def guard(dryrun_id: str, output_dir: Optional[Any] = None, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Heartbeat, then re-check that no real cycle runs (set-then-check).

    The coordinator runs it before and after every step whose agents make live
    Robinhood/investyo read calls. Raises ``RuntimeError`` (refused) when a
    real cycle is running or that can't be told, when the dry run has ended,
    or when it has held the marker past :data:`ACTIVE_MAX_LIFETIME_MINUTES`
    (its marker no longer holds real cycles off, so a live step could mix
    captures with one).
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    _load(dryrun_id, output_dir)
    marker = heartbeat(dryrun_id, output_dir, now=now)
    started = _parse_ts(marker.get("started_at")) or now
    if (now - started).total_seconds() > ACTIVE_MAX_LIFETIME_MINUTES * 60:
        raise RuntimeError(f"dry run {dryrun_id} has run longer than {ACTIVE_MAX_LIFETIME_MINUTES:g} minutes, so "
                           "its marker no longer holds real cycles off; end it and start a new one")
    ensure_no_running_cycle(output_dir)
    return {"dryrun_id": dryrun_id, "ok": True, "heartbeat_at": marker["heartbeat_at"]}


def _touch(dryrun_id: str, output_dir: Optional[Any]) -> None:
    """Best-effort heartbeat for the local-only steps (preflight, validate make no
    MCP calls, so a missed heartbeat there can't mix captures). Never re-creates
    the marker of an ended dry run; never raises."""
    try:
        heartbeat(dryrun_id, output_dir)
    except Exception as exc:  # noqa: BLE001
        logger.info("agentic_dryrun: no heartbeat for %s (%s)", dryrun_id, exc)


def ensure_no_running_cycle(output_dir: Optional[Any] = None) -> None:
    """Raise ``RuntimeError`` if a real cycle is running, or if that can't be told.

    The MCP capture hook files every Robinhood call made while a real cycle is
    running into that cycle's folder, so a dry run must not run beside one.
    ``agentic_inputs.running_run_dir`` reads an unlistable folder as "nothing
    running"; here that is "can't tell" and refuses (fail closed).
    """
    root = _output_dir(output_dir) / "agentic"
    try:
        if root.exists():
            next(iter(root.iterdir()), None)  # can the run folders be listed at all?
        from execution.agentic_inputs import running_run_dir
        running = running_run_dir(output_dir)
    except Exception as exc:  # noqa: BLE001 -- unknown cycle state -> refuse
        raise RuntimeError(f"cannot tell whether a real agentic cycle is running ({exc}); refusing") from exc
    if running is not None:
        raise RuntimeError(f"a real agentic cycle is running ({running.name}); try the dry run after it ends")


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _output_dir(output_dir: Optional[Any]) -> Path:
    if output_dir is not None:
        return Path(output_dir)
    from settings import settings
    return Path(settings.OUTPUT_DIR)


def dryrun_root(output_dir: Optional[Any] = None) -> Path:
    """``OUTPUT_DIR/agentic/dryrun`` — the only folder the dry run writes in."""
    return _output_dir(output_dir) / "agentic" / DRY_RUN_DIRNAME


def sandbox_dir(dryrun_id: str, output_dir: Optional[Any] = None) -> Path:
    """The sandbox OUTPUT_DIR of one dry run. Refuses anything but a dry-run id."""
    if not _ID_RE.match(str(dryrun_id)):
        raise ValueError(f"not a dry-run id: {dryrun_id!r} (expected {DRY_RUN_RUN_ID_PREFIX}YYYYmmddTHHMMSSZ)")
    root = dryrun_root(output_dir).resolve()
    path = (root / dryrun_id).resolve()
    if path.parent != root:  # defensive: never escape agentic/dryrun/
        raise ValueError(f"dry-run folder {path} is outside {root}")
    return path


def _queue_run_id(generated_at: str) -> str:
    """The real preflight's run id for a queue timestamp (same format, one source)."""
    from execution.agentic_preflight import PreflightReport, run_id_for
    return run_id_for(PreflightReport(generated_at, "", "", [], [], {}))


def paths_for(dryrun_id: str, output_dir: Optional[Any] = None) -> Dict[str, str]:
    sandbox = sandbox_dir(dryrun_id, output_dir)
    manifest = _read_json(sandbox / MANIFEST_FILENAME) or {}
    run_dir = sandbox / "agentic" / str(manifest.get("queue_run_id") or "")
    return {
        "dryrun_id": dryrun_id,
        "sandbox": str(sandbox),
        "queue": str(sandbox / QUEUE_FILENAME),
        "run_dir": str(run_dir),
        "inputs_dir": str(run_dir / INPUTS_DIRNAME),
        "manifest": str(sandbox / MANIFEST_FILENAME),
    }


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _markers() -> Dict[str, bool]:
    return {k: True for k in MARKER_KEYS}


# ---------------------------------------------------------------------------
# Synthetic queue
# ---------------------------------------------------------------------------

def dry_run_client_order_id(symbol: str, side: str, size: float, now: datetime) -> str:
    """``dryrun-`` + the platform's deterministic id under the dry-run strategy namespace."""
    from execution.order_manager import make_client_order_id
    return DRY_RUN_COID_PREFIX + make_client_order_id(DRY_RUN_STRATEGY_ID, symbol, side, float(size), timestamp=now)


def build_synthetic_queue(symbol: str, *, side: str = "buy", notional: float = DEFAULT_NOTIONAL,
                          qty: Optional[float] = None, decision_price: Optional[float] = None,
                          sector: Optional[str] = None, now: datetime, dryrun_id: str) -> Dict[str, Any]:
    """A queue in the daemon's shape with ONE synthetic intent, marked on every level."""
    symbol = symbol.upper()
    side = side.lower()
    intent: Dict[str, Any] = {
        **_markers(),
        "client_order_id": dry_run_client_order_id(symbol, side, notional if side == "buy" else (qty or 0.0), now),
        "strategy_id": DRY_RUN_STRATEGY_ID,
        "dryrun_id": dryrun_id,
        "symbol": symbol,
        "action": "BUY" if side == "buy" else "SELL",
        "side": side,
        "qty": None if side == "buy" else qty,
        "target_notional": notional if side == "buy" else None,
        "order_type": "market",
        "limit_price": None,
        "conviction": None,
        "gate_allowed": True,
        "gate_reasons": [],
        # Never placeable: review mode, and the dry run has no Trader stage.
        "allow_place": False,
        "rationale": "SYNTHETIC DRY-RUN INTENT — not a recommendation; nothing is ever placed.",
        "strategy": "agentic_dryrun",
        "sources": [],
        "overridden": [],
        "context": {
            **_markers(),
            "decision_price": decision_price,
            "data_quality": None,
            "synthetic_inputs": True,
            "forecast_30d_pct": None,
            "forecast_is_fallback": None,
            "forecast_effects": None,
            "score_components": None,
            "buy_range": None,
            "sell_range": None,
            "suggested_exit_pct": None,
            "sector": sector,
            "sizing_binding_constraint": None,
            "regime": None,
            "news_sentiment": None,
        },
    }
    if side == "sell":
        intent["exit_kind"] = "full"
    queue: Dict[str, Any] = {
        **_markers(),
        "dryrun_id": dryrun_id,
        "generated_at": now.isoformat(),
        "mode": "review",
        "kill_switch_active": False,
        "max_notional_per_order": None,
        "n_intents": 1,
        "n_placeable": 0,
        "intents": [intent],
        "note": "AGENTIC DRY RUN — synthetic queue in a sandbox folder; never placed, never sent for approval.",
    }
    if sector:
        # Same top-level map the daemon writes (the preflight's sector limit reads it).
        queue["symbol_sectors"] = {symbol: sector}
    return queue


def fixture_inputs(symbol: str, *, side: str, price: float, cash: float, qty: Optional[float],
                   now: datetime) -> Dict[str, Any]:
    """Synthetic Agentic-account inputs in the real MCP response shapes, each marked ``synthetic``."""
    ts = now.isoformat().replace("+00:00", "Z")
    held = []
    equity = 0.0
    if side == "sell" and qty:
        held = [{"symbol": symbol, "quantity": str(qty), "shares_available_for_sells": str(qty),
                 "average_buy_price": str(price)}]
        equity = float(qty) * price
    p = str(price)
    return {
        "portfolio": {"synthetic": True, "data": {
            "total_value": str(cash + equity), "equity_value": str(equity), "cash": str(cash),
            "buying_power": {"buying_power": str(cash), "display_currency": "USD"}}},
        "positions": {"synthetic": True, "data": {"positions": held}},
        "quotes": {"synthetic": True, "data": {"results": [{"quote": {
            "symbol": symbol, "bid_price": p, "ask_price": p, "last_trade_price": p,
            "previous_close": p, "state": "active", "has_traded": True,
            "venue_last_trade_time": ts}}]}},
        "approvals": {"synthetic": True, "data": {"approvals": []}},
        "open_orders": {"synthetic": True, "data": {"orders": []}},
        # A {SYM: date|null} map (null = checked, nothing scheduled); no marker key,
        # since every key here is read as a symbol.
        "earnings": {symbol: None},
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def create(symbol: str, *, side: str = "buy", notional: float = DEFAULT_NOTIONAL,
           qty: Optional[float] = None, inputs: str = "fixture", inputs_from: Optional[str] = None,
           price: Optional[float] = None, fixture_cash: float = DEFAULT_FIXTURE_CASH,
           sector: Optional[str] = None, output_dir: Optional[Any] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Create one dry-run sandbox. Raises ``ValueError`` (unusable) / ``RuntimeError`` (refused)."""
    symbol = str(symbol or "").strip().upper()
    side = str(side or "").strip().lower()
    if not _SYMBOL_RE.match(symbol):
        raise ValueError(f"invalid symbol {symbol!r}")
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    if side == "buy" and not (notional and notional > 0):
        raise ValueError("a BUY needs --notional > 0")
    if side == "sell" and not (qty and qty > 0):
        raise ValueError("a SELL needs --qty > 0")
    if inputs_from is None and inputs not in INPUT_MODES:
        raise ValueError(f"--inputs must be one of {INPUT_MODES}")
    if inputs_from is None and inputs == "fixture" and not (price and price > 0):
        raise ValueError("--inputs fixture needs --price > 0 (the synthetic quote is your number, never a guess)")
    # Every input is validated BEFORE anything is written: a bad --inputs-from
    # used to raise only after the sandbox folder and the marked queue existed,
    # leaving an orphan folder that a same-second retry then hit as "already
    # exists" (exit 3, which /rh-agentic-dryrun reads as a real cycle running).
    src: Optional[Path] = None
    if inputs_from is not None:
        src = Path(inputs_from)
        if not src.is_dir():
            raise ValueError(f"--inputs-from {src} is not a folder")

    ensure_no_running_cycle(output_dir)

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    dryrun_id = DRY_RUN_RUN_ID_PREFIX + now.strftime("%Y%m%dT%H%M%SZ")
    sandbox = sandbox_dir(dryrun_id, output_dir)
    if sandbox.exists():
        raise RuntimeError(f"dry-run folder already exists: {sandbox}")

    queue = build_synthetic_queue(symbol, side=side, notional=notional, qty=qty,
                                  decision_price=price, sector=sector, now=now, dryrun_id=dryrun_id)
    queue_run_id = _queue_run_id(queue["generated_at"])
    run_dir = sandbox / "agentic" / queue_run_id
    inputs_dir = run_dir / INPUTS_DIRNAME
    inputs_dir.mkdir(parents=True, exist_ok=False)
    try:
        # Marker first, THEN the running-cycle check (set-then-check): a real
        # cycle starting this instant either sees the marker or is seen here.
        heartbeat(dryrun_id, output_dir, now=now, create=True)
        ensure_no_running_cycle(output_dir)
        return _populate_sandbox(
            sandbox, inputs_dir, queue, queue_run_id, dryrun_id=dryrun_id, symbol=symbol, side=side,
            notional=notional, qty=qty, inputs=inputs, inputs_from=inputs_from, src=src, price=price,
            fixture_cash=fixture_cash, sector=sector, output_dir=output_dir, now=now)
    except BaseException:
        # Never leave a half-written sandbox behind (it would block a retry in
        # the same second and look like a dry run that exists). This folder
        # did not exist before this call (checked above), so it is ours.
        shutil.rmtree(sandbox, ignore_errors=True)
        raise


def _populate_sandbox(sandbox: Path, inputs_dir: Path, queue: Dict[str, Any], queue_run_id: str, *,
                      dryrun_id: str, symbol: str, side: str, notional: float, qty: Optional[float],
                      inputs: str, inputs_from: Optional[str], src: Optional[Path],
                      price: Optional[float], fixture_cash: float, sector: Optional[str],
                      output_dir: Optional[Any], now: datetime) -> Dict[str, Any]:
    """Write the queue, inputs and manifest into a freshly created sandbox."""
    _write_json_atomic(sandbox / QUEUE_FILENAME, queue)

    copied: List[str] = []
    if src is not None:
        for name in INPUT_FILES:
            f = src / f"{name}.json"
            if f.is_file():
                shutil.copy2(f, inputs_dir / f.name)  # keeps the mtime: staleness stays honest
                copied.append(f.name)
        mode = "copied"
    elif inputs == "fixture":
        for name, payload in fixture_inputs(symbol, side=side, price=float(price), cash=float(fixture_cash),
                                            qty=qty, now=now).items():
            _write_json_atomic(inputs_dir / f"{name}.json", payload)
            copied.append(f"{name}.json")
        mode = "fixture"
    else:
        mode = "live"

    manifest = {
        **_markers(),
        "dryrun_id": dryrun_id,
        "created_at": now.isoformat(),
        "symbol": symbol,
        "side": side,
        "notional": notional if side == "buy" else None,
        "qty": qty if side == "sell" else None,
        "inputs_mode": mode,
        "inputs_from": str(inputs_from) if inputs_from else None,
        "input_files": copied,
        "fixture_price": price if mode == "fixture" else None,
        "fixture_cash": fixture_cash if mode == "fixture" else None,
        "sector": sector,
        # The sandbox ledgers are empty (and fixture inputs are clean by
        # construction), so some vetoes can never fire here. Say which.
        "ledger_checks_exercised": False,
        "unexercised_vetoes": unexercised_vetoes(mode),
        "queue_generated_at": queue["generated_at"],
        "queue_run_id": queue_run_id,
        "never": list(NEVER),
        "steps": {},
    }
    _write_json_atomic(sandbox / MANIFEST_FILENAME, manifest)
    return {**paths_for(dryrun_id, output_dir), "inputs_mode": mode, "input_files": copied}


def _record_step(dryrun_id: str, step: str, result: Mapping[str, Any], output_dir: Optional[Any]) -> None:
    path = sandbox_dir(dryrun_id, output_dir) / MANIFEST_FILENAME
    manifest = _read_json(path)
    if not isinstance(manifest, dict):
        return
    manifest.setdefault("steps", {})[step] = {"at": datetime.now(timezone.utc).isoformat(), **result}
    _write_json_atomic(path, manifest)


def _load(dryrun_id: str, output_dir: Optional[Any]) -> Dict[str, Any]:
    p = paths_for(dryrun_id, output_dir)
    manifest = _read_json(Path(p["manifest"]))
    queue = _read_json(Path(p["queue"]))
    if not isinstance(manifest, dict) or manifest.get("agentic_dry_run") is not True:
        raise ValueError(f"no dry-run manifest at {p['manifest']}")
    if not isinstance(queue, dict) or queue.get("agentic_dry_run") is not True:
        raise ValueError(f"no dry-run queue at {p['queue']}")
    return {"paths": p, "manifest": manifest, "queue": queue}


@contextlib.contextmanager
def _market_open_forced(force: bool):
    """Temporarily read the preflight's market-hours check as OPEN (dry run only)."""
    if not force:
        yield
        return
    from execution import agentic_preflight as ap
    original = ap._market_open_now
    ap._market_open_now = lambda now: True
    try:
        yield
    finally:
        ap._market_open_now = original


def run_preflight(dryrun_id: str, *, assume_market_open: bool = False,
                  output_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Run the REAL ``execution.agentic_preflight`` CLI against the sandbox only.

    ``--output-dir`` is the sandbox, so ``preflight.json`` lands in the sandbox
    run folder and the placed/approvals ledgers it reads are the sandbox's own
    (empty) ones. Returns ``{"exit_code", "report" | "error", ...}``.
    """
    loaded = _load(dryrun_id, output_dir)
    _touch(dryrun_id, output_dir)
    ensure_no_running_cycle(output_dir)
    p = loaded["paths"]
    inputs_mode = str(loaded["manifest"].get("inputs_mode") or "")
    caveat = {"ledger_checks_exercised": False,
              "unexercised_vetoes": unexercised_vetoes(inputs_mode, market_open_assumed=assume_market_open)}
    inputs = Path(p["inputs_dir"])
    missing = [f"{n}.json" for n in INPUT_FILES if not (inputs / f"{n}.json").is_file()]
    if missing:
        result = {"exit_code": EXIT_UNUSABLE, "error": f"missing input files in {inputs}: {missing}", **caveat}
        _record_step(dryrun_id, "preflight", result, output_dir)
        return result
    argv = ["--output-dir", p["sandbox"], "--queue", p["queue"],
            "--blackout-days", str(BLACKOUT_DAYS)]
    for n in INPUT_FILES:
        argv += [f"--{n.replace('_', '-')}", str(inputs / f"{n}.json")]
    from execution import agentic_preflight as ap
    buf = io.StringIO()
    with _market_open_forced(assume_market_open), contextlib.redirect_stdout(buf):
        code = ap.main(argv)
    try:
        report = json.loads(buf.getvalue())
    except ValueError:
        report = None
    written = (report or {}).get("written_to") if isinstance(report, dict) else None
    if written:
        # Mark the sandbox preflight itself, so any reader of the file sees it.
        doc = _read_json(Path(written))
        if isinstance(doc, dict):
            doc.update(_markers(), dryrun_id=dryrun_id, market_open_assumed=bool(assume_market_open), **caveat)
            _write_json_atomic(Path(written), doc)
    n_passed = None
    if isinstance(report, dict) and isinstance(report.get("verdicts"), list):
        n_passed = sum(1 for v in report["verdicts"] if isinstance(v, dict) and v.get("passed") is True)
    result = {
        "exit_code": code,
        "written_to": written,
        "market_open_assumed": bool(assume_market_open),
        "n_passed": n_passed,
        "run_blockers": (report or {}).get("run_blockers") if isinstance(report, dict) else None,
        **caveat,
    }
    _record_step(dryrun_id, "preflight", result, output_dir)
    return {**result, "report": report}


def run_validate(dryrun_id: str, *, output_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Run the REAL ``execution.agentic_research validate`` against the sandbox."""
    loaded = _load(dryrun_id, output_dir)
    _touch(dryrun_id, output_dir)
    ensure_no_running_cycle(output_dir)
    p = loaded["paths"]
    from execution import agentic_research as ar
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ar.main(["validate", "--queue", p["queue"], "--output-dir", p["sandbox"]])
    try:
        out = json.loads(buf.getvalue())
    except ValueError:
        out = None
    result = {"exit_code": code, "ok": (out or {}).get("ok") if isinstance(out, dict) else None}
    _record_step(dryrun_id, "validate", result, output_dir)
    return {**result, "validation": out}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Agentic dry run: synthetic queue in a sandbox; never placed.")
    ap.add_argument("--output-dir", help="override $OUTPUT_DIR (the sandbox goes under <it>/agentic/dryrun/)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="create a dry-run sandbox with one synthetic intent")
    c.add_argument("--symbol", required=True)
    c.add_argument("--side", default="buy", choices=("buy", "sell"))
    c.add_argument("--notional", type=float, default=DEFAULT_NOTIONAL, help="BUY target notional (USD)")
    c.add_argument("--qty", type=float, help="SELL quantity (a full exit of a synthetic holding)")
    c.add_argument("--inputs", default="fixture", choices=INPUT_MODES)
    c.add_argument("--inputs-from", help="copy saved input files from this folder (mtimes kept)")
    c.add_argument("--price", type=float, help="synthetic quote + decision price (required for --inputs fixture)")
    c.add_argument("--fixture-cash", type=float, default=DEFAULT_FIXTURE_CASH)
    c.add_argument("--sector", help="synthetic sector for the intent (without one the preflight vetoes a BUY "
                                    "as sector_unavailable, exactly as for a real intent)")
    pf = sub.add_parser("preflight", help="run the real preflight against the sandbox")
    pf.add_argument("dryrun_id")
    pf.add_argument("--assume-market-open", action="store_true",
                    help="read the market-hours check as open (recorded in the manifest and preflight.json)")
    v = sub.add_parser("validate", help="run the real research/thesis validator against the sandbox")
    v.add_argument("dryrun_id")
    gd = sub.add_parser("guard", help="refresh the active marker and re-check no real cycle runs "
                                      "(exit 0 ok, 3 refused); run before and after each live-input step")
    gd.add_argument("dryrun_id")
    en = sub.add_parser("end", help="release the active marker (real cycles may start again)")
    en.add_argument("dryrun_id")
    pa = sub.add_parser("paths", help="print the sandbox paths")
    pa.add_argument("dryrun_id")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "create":
            out = create(args.symbol, side=args.side, notional=args.notional, qty=args.qty,
                         inputs=args.inputs, inputs_from=args.inputs_from, price=args.price,
                         fixture_cash=args.fixture_cash, sector=args.sector, output_dir=args.output_dir)
            print(json.dumps(out, indent=2, sort_keys=True))
            return EXIT_OK
        if args.cmd == "preflight":
            out = run_preflight(args.dryrun_id, assume_market_open=args.assume_market_open,
                                output_dir=args.output_dir)
            print(json.dumps(out, indent=2, sort_keys=True, default=str))
            return EXIT_OK if out["exit_code"] == 0 else EXIT_UNUSABLE
        if args.cmd == "validate":
            out = run_validate(args.dryrun_id, output_dir=args.output_dir)
            print(json.dumps(out, indent=2, sort_keys=True, default=str))
            return EXIT_OK if out["exit_code"] == 0 else (EXIT_CHECK_FAILED if out["exit_code"] == 1 else EXIT_UNUSABLE)
        if args.cmd == "guard":
            print(json.dumps(guard(args.dryrun_id, output_dir=args.output_dir), sort_keys=True))
            return EXIT_OK
        if args.cmd == "end":
            print(json.dumps(end(args.dryrun_id, output_dir=args.output_dir), sort_keys=True))
            return EXIT_OK
        print(json.dumps(paths_for(args.dryrun_id, args.output_dir), indent=2, sort_keys=True))
        return EXIT_OK
    except RuntimeError as exc:
        print(json.dumps({"refused": str(exc)}))
        return EXIT_REFUSED
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return EXIT_UNUSABLE


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
