"""Code-enforced PreToolUse guard for Robinhood order-power tools during an agentic cycle.

Why it exists. ``execution.agentic_cycle.launch`` runs the headless
coordinator (``claude -p "/rh-agentic-cycle --launched" --allowedTools ...``)
with the UNION of the four ``rh-*`` agents' tools, because a subagent can only
use a tool the session allows. So the coordinator itself, not just
``rh-trader``, has ``place_equity_order`` and ``decline_trade_approval``
pre-approved. A prompt injection relayed through an agent's report could make
the coordinator place or decline directly and skip the Trader's checks. This
module re-checks every such call in code, from files, before it runs.

How it runs. ``.claude/hooks/guard_agentic_orders.sh`` (registered in
``.claude/settings.json`` under ``PreToolUse`` for Robinhood MCP tools whose
name contains ``place_`` / ``decline_`` / ``cancel_`` / ``exercise_``) pipes the
hook JSON to ``python -m execution.agentic_order_guard hook``. To deny, the CLI
prints Claude Code's PreToolUse deny JSON
(``{"hookSpecificOutput": {"hookEventName": "PreToolUse",
"permissionDecision": "deny", "permissionDecisionReason": "..."}}``) and exits
0; to allow it prints nothing and exits 0 (no decision: the normal permission
flow applies). The shell hook denies on its own when no interpreter is found or
the Python side fails or times out, and the registration sets
``"onFailure": "block"`` so a hook that cannot start blocks too.

Decision table (:func:`decide`; tool scope is by short name,
``tool_name.split("__")[-1]``, on a Robinhood server):

====================================  ====================  ==========================
tool                                  no running cycle [1]_ running cycle
====================================  ====================  ==========================
not an order-power tool               allow                 allow
``decline_*``                         allow                 deny ``decline_forbidden_in_cycle``
other ``place_*`` / ``cancel_*`` /    allow                 deny ``order_tool_forbidden_in_cycle``
``exercise_*``
``place_equity_order``                allow                 allow only if every check below passes
====================================  ====================  ==========================

.. [1] In the session ``agentic_cycle.launch`` started, every in-scope tool is
   denied while no cycle runs (``launched_session_no_running_cycle``).

``place_equity_order`` during a running cycle is allowed only when ALL hold
(each failure has its own stable reason code): the caller is the ``rh-trader``
subagent (hook input ``agent_type`` ``rh-trader`` or ``…:rh-trader``; a missing
``agent_type`` is the top-level session, where the headless coordinator runs,
and is denied ``not_trader_agent``); ``cycle.json`` is readable and its ``mode`` is ``live``;
``settings.ROBINHOOD_EXECUTION_MODE`` is ``live``; the hard kill switch is off;
``agentic_cycle.verify_queue`` is ``ok``; for a BUY, no soft halt
(``verify_queue``'s ``soft_halt_active``, else the sentinel file; unreadable →
deny); the input carries ``account_number``, ``symbol``, ``side``, ``type``,
``quantity`` and ``ref_id`` and no ``dollar_amount`` / ``stop_price``; its
``account_number`` is the one account this run's account-scoped inputs
(:data:`ACCOUNT_SCOPED_INPUTS`) were read from, taken from the captures of every
such input ``agentic_inputs.assemble`` wrote and ``verify_assembled`` still
re-derives (none, several, unverified → ``agentic_account_unknown``; another
account → ``account_not_agentic``; account numbers are never logged); the
run's ``preflight.json`` is for this cycle's queue with no run blockers and has
a ``passed: true`` verdict whose ``make_ref_id(client_order_id)`` equals
``ref_id``; symbol and side match it; ``quantity`` is positive and at most the
verdict's ``qty``; a limit verdict needs ``type: limit`` with a BUY limit at or
below (SELL: at or above) the verdict's ``limit_price``, a market verdict needs
``type: market``; the US market is open (``is_us_market_open_now`` within
:data:`MARKET_CHECK_BUDGET_S`, else the network-free NYSE calendar
``offline_us_market_open``; both failing → ``market_hours_unavailable``); and today's
dedup key for symbol + side (and this ``ref_id``) is not in the placed ledger,
read with ``read_placed_ledger_checked`` (an error → deny). Any exception inside
the guard denies an in-scope tool (``guard_error: ...``).

What it does NOT cover (stated limits):

* With no running cycle every call in an attended session is allowed: an
  attended ``/rh-execute`` session keeps the skill's in-chat confirmation /
  phone-approval flow, and this guard adds nothing there. The unattended
  session is told apart by :data:`LAUNCHED_ENV`, which ``agentic_cycle.launch``
  sets for it: before its cycle begins, and after it called ``finish`` or
  ``fail``, every in-scope tool is denied (``launched_session_no_running_cycle``)
  although order tools stay pre-approved for that session. This is a safety
  net, not a wall: that session also has a shell. A cycle whose ``cycle.json`` is older than
  ``agentic_inputs.MAX_RUNNING_AGE`` counts as not running. An ``agentic/``
  folder that exists but can't be listed, or a recent run's ``cycle.json`` that
  can't be read, denies every in-scope tool (``cycle_state_unknown``) rather
  than reading as "no cycle".
* While a cycle runs, the hook is project-wide: an operator's concurrent
  attended session can't place (it isn't the ``rh-trader`` subagent) and an
  attended decline or cancel is denied until the cycle ends.
* The account check trusts this run's assembled captures: an agent able to
  write both ``inputs/raw/`` and the assemble manifest could still forge them.
  It does not check ``market_hours`` / ``time_in_force`` / ``tax_lots``, or
  approval-path-vs-in-chat (that is the skill's ``review_equity_order`` step);
  Robinhood's own trade approval (the operator's tap) is still the final gate.
  If the Risk Manager had to hand-write an account-scoped input (``assemble``
  exited 2), the preflight still runs but every placement is denied
  ``agentic_account_unknown``.
* A Claude Code version without ``onFailure`` support lets a hook that cannot
  start through; the shell hook's own fail-closed paths still deny.

This module never calls a Robinhood tool and submits nothing. Every decision is
appended best-effort to ``OUTPUT_DIR/agentic/order_guard.jsonl``.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

PREFLIGHT_FILENAME = "preflight.json"
CYCLE_FILENAME = "cycle.json"
GUARD_LOG_FILENAME = "order_guard.jsonl"
GUARD_LOG_MAX_BYTES = 2_000_000
TRADER_AGENT = "rh-trader"
QTY_TOLERANCE = 1e-9
#: The run's account-scoped inputs the Risk Manager assembles with
#: ``--where account_number=<Agentic>``; the preflight's numbers come from them,
#: so an order must go to the account they were read from.
ACCOUNT_SCOPED_INPUTS = ("portfolio.json", "positions.json", "open_orders.json", "approvals.json")
#: Budget for the FMP-backed market-hours read inside the hook (the shell hook
#: kills the guard at 10 s). Past it the guard uses the network-free NYSE
#: calendar check (``shared.market_hours.offline_us_market_open``).
MARKET_CHECK_BUDGET_S = 4.0

PLACE_EQUITY = "place_equity_order"

#: Set (non-empty) in the environment of the unattended session by
#: ``agentic_cycle.launch``; Claude Code passes its environment on to its hooks.
#: Absent in every attended session.
LAUNCHED_ENV = "STOCKPY_AGENTIC_LAUNCHED"

# Allow reasons.
ALLOW_OUT_OF_SCOPE = "out_of_scope"
ALLOW_NO_CYCLE = "no_running_cycle"
ALLOW_CHECKS_PASSED = "placement_checks_passed"

# Deny reasons (stable codes; the runbook explains them).
DENY_LAUNCHED_NO_CYCLE = "launched_session_no_running_cycle"
DENY_DECLINE_IN_CYCLE = "decline_forbidden_in_cycle"
DENY_TOOL_IN_CYCLE = "order_tool_forbidden_in_cycle"
DENY_NOT_TRADER = "not_trader_agent"
DENY_CYCLE_UNREADABLE = "cycle_state_unreadable"
DENY_CYCLE_MODE = "cycle_mode_not_live"
DENY_SETTINGS_MODE = "settings_mode_not_live"
DENY_KILL_SWITCH = "kill_switch_active"
DENY_QUEUE_VERIFY = "queue_verify_failed"
DENY_SOFT_HALT = "soft_halt_blocks_buy"
DENY_SOFT_HALT_UNREADABLE = "soft_halt_unreadable"
DENY_MISSING_FIELD = "missing_field"
DENY_INVALID_FIELD = "invalid_field"
DENY_UNSUPPORTED_FIELD = "unsupported_field"
DENY_PREFLIGHT_MISSING = "preflight_unavailable"
DENY_PREFLIGHT_OTHER_QUEUE = "preflight_other_queue"
DENY_PREFLIGHT_BLOCKERS = "preflight_run_blockers"
DENY_NO_VERDICT = "ref_id_not_a_passed_verdict"
DENY_VERDICT_NOT_PLACEABLE = "verdict_not_placeable"
DENY_SYMBOL = "symbol_mismatch"
DENY_SIDE = "side_mismatch"
DENY_QTY = "qty_above_verdict"
DENY_ORDER_TYPE = "order_type_mismatch"
DENY_LIMIT_MISSING = "limit_price_missing"
DENY_LIMIT_ABOVE = "limit_price_above_verdict"
DENY_LIMIT_BELOW = "limit_price_below_verdict"
DENY_MARKET_CLOSED = "market_closed"
DENY_MARKET_UNKNOWN = "market_hours_unavailable"
DENY_ALREADY_PLACED = "already_placed_today"
DENY_LEDGER = "ledger_unreadable"
DENY_GUARD_ERROR = "guard_error"
DENY_ACCOUNT_UNKNOWN = "agentic_account_unknown"
DENY_ACCOUNT = "account_not_agentic"
DENY_CYCLE_STATE_UNKNOWN = "cycle_state_unknown"


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------

def short_name(tool_name: Any) -> str:
    return str(tool_name or "").split("__")[-1]


def in_scope(tool_name: Any) -> bool:
    """True for a Robinhood order-power tool (place/cancel/decline/exercise).

    A prefixed name (``mcp__<server>__<tool>``) must name a Robinhood server
    (``robinhood-trading``, ``Robinhood``, ``claude_ai_Robinhood``, ...); a bare
    short name is taken as Robinhood's.
    """
    name = str(tool_name or "")
    short = short_name(name)
    if not short.startswith(("place_", "cancel_", "decline_", "exercise_")):
        return False
    if "__" in name and "robinhood" not in name.lower():
        return False
    return True


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_output_dir(output_dir: Optional[Any]) -> Path:
    if output_dir is not None:
        return Path(output_dir)
    from settings import settings
    return Path(settings.OUTPUT_DIR)


def _num(x: Any) -> Optional[float]:
    """A finite float from a number or numeric string, else None."""
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(str(x).strip()) if isinstance(x, str) else float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _text(x: Any) -> Optional[str]:
    if x is None:
        return None
    s = str(x).strip()
    return s or None


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _deny(code: str, detail: str = "") -> Tuple[bool, str]:
    return False, f"{code}: {detail}" if detail else code


# ---------------------------------------------------------------------------
# place_equity_order checks (running cycle)
# ---------------------------------------------------------------------------

def _placed_records(out: Path) -> Tuple[Optional[list], Optional[str]]:
    """``(records, error)`` from the placed ledger; an unreadable ledger is an error."""
    from execution import receipts_store as rs
    checked = getattr(rs, "read_placed_ledger_checked", None)
    if checked is not None:
        records, err = checked(out)
        return (None, str(err)) if err else (list(records or []), None)
    # Fallback (older receipts_store): read_placed_ledger returns [] for an
    # unreadable file, so check readability first ourselves.
    path = out / rs.PLACED_FILENAME
    if path.exists():
        try:
            path.read_bytes()
        except Exception as exc:  # noqa: BLE001
            return None, f"{type(exc).__name__}: {exc}"
    return list(rs.read_placed_ledger(out)), None


def _agentic_account(run_dir: Path) -> Tuple[Optional[str], str]:
    """``(account, detail)``: the one account this run's account-scoped inputs were read from.

    Only inputs ``agentic_inputs.assemble`` wrote and ``verify_assembled`` still
    re-derives from the raw captures count; the account is each such file's
    captured calls' ``tool_input.account_number`` (and any ``account_number=``
    in its recorded ``--where``). ``account`` is None (with why) when no
    verified input names one, a verified input mixes accounts or omits one, or
    the inputs disagree.
    """
    from execution import agentic_inputs as ai
    inputs = run_dir / ai.INPUTS_DIRNAME
    try:
        manifest = _read_json(inputs / ai.ASSEMBLED_MANIFEST_FILENAME)
    except FileNotFoundError:
        return None, "no assembled inputs (assemble manifest missing)"
    if not isinstance(manifest, Mapping):
        return None, "assemble manifest unreadable"
    accounts: set = set()
    used = []
    for name in ACCOUNT_SCOPED_INPUTS:
        entry = manifest.get(name)
        if not isinstance(entry, Mapping):
            continue
        why = ai.verify_assembled(run_dir, name)
        if why is not None:
            return None, f"{name} {why}"
        found: set = set()
        for item in entry.get("where") or []:
            key, sep, value = str(item).partition("=")
            if sep and key.strip() == "account_number" and value.strip():
                found.add(value.strip())
        for seq in entry.get("seqs") or []:
            raws = sorted((inputs / ai.RAW_DIRNAME).glob(f"{int(seq):04d}_*.json"))
            if len(raws) != 1:
                return None, f"{name}: raw capture {seq} not found once"
            rec = _read_json(raws[0])
            ti = rec.get("tool_input") if isinstance(rec, Mapping) else None
            acct = _text(ti.get("account_number")) if isinstance(ti, Mapping) else None
            if acct is None:
                return None, f"{name}: capture {seq} names no account_number"
            found.add(acct)
        if len(found) != 1:
            return None, f"{name} names {len(found)} accounts"
        accounts |= found
        used.append(name)
    if not used:
        return None, "no assembled account-scoped input (" + ", ".join(ACCOUNT_SCOPED_INPUTS) + ")"
    if len(accounts) != 1:
        return None, f"inputs disagree on the account ({len(accounts)} accounts)"
    return next(iter(accounts)), ",".join(used)


def _market_open(now: datetime) -> Tuple[Optional[bool], str]:
    """``(open, source)``: the FMP-backed check within :data:`MARKET_CHECK_BUDGET_S`,
    else the network-free NYSE calendar. ``open`` is None only when both fail."""
    import threading

    from shared import market_hours
    box: Dict[str, Any] = {}

    def _work() -> None:
        try:
            box["value"] = market_hours.is_us_market_open_now(now)
        except BaseException as exc:  # noqa: BLE001 -- reported below
            box["error"] = exc

    worker = threading.Thread(target=_work, name="order-guard-market-hours", daemon=True)
    worker.start()
    worker.join(MARKET_CHECK_BUDGET_S)
    if not worker.is_alive() and "value" in box:
        return bool(box["value"]), "fmp_or_calendar"
    try:
        return bool(market_hours.offline_us_market_open(now)), "offline_calendar"
    except Exception:  # noqa: BLE001
        return None, "unavailable"


def _running_cycle(out: Path, now: datetime) -> Tuple[Optional[Path], Optional[str]]:
    """``(run_dir, None)`` for the running cycle (or ``(None, None)`` when none),
    or ``(None, why)`` when that can't be told: the ``agentic/`` folder exists but
    can't be listed, or a recent run's ``cycle.json`` exists but can't be read.
    (``agentic_inputs.running_run_dir`` reads both cases as "no cycle".)
    """
    from execution import agentic_inputs as ai
    root = out / "agentic"
    if not root.exists():
        return None, None
    try:
        names = sorted((p.name for p in root.iterdir() if ai._RUN_ID_RE.match(p.name)), reverse=True)
    except Exception as exc:  # noqa: BLE001
        return None, f"agentic folder unlistable ({type(exc).__name__})"
    for name in names[:ai.MAX_RUNS_SCANNED]:
        try:
            started = datetime.strptime(name, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        # The run id is the QUEUE's time, up to the 75-min staleness budget
        # before the cycle's start; 2 h of slack keeps a running cycle in view.
        if now - started > ai.MAX_RUNNING_AGE + timedelta(hours=2):
            break   # newest first: every later name is older still
        path = root / name / CYCLE_FILENAME
        if not path.exists():
            continue
        try:
            state = _read_json(path)
        except Exception as exc:  # noqa: BLE001
            return None, f"{name}/cycle.json unreadable ({type(exc).__name__})"
        if not isinstance(state, Mapping):
            return None, f"{name}/cycle.json is not an object"
    return ai.running_run_dir(out, now=now), None


def _soft_halt(vq: Mapping[str, Any], out: Path) -> Optional[bool]:
    """Soft-halt state: verify_queue's report, else the sentinel file. None = unreadable."""
    val = vq.get("soft_halt_active")
    if isinstance(val, bool):
        return val
    try:
        from execution.kill_switch import GlobalKillSwitch
        return bool(GlobalKillSwitch(sentinel_file=out / "KILL_SWITCH").is_soft_halt_active())
    except Exception:  # noqa: BLE001
        return None


def _check_equity_placement(tool_input: Mapping[str, Any], *, run_dir: Path, out: Path,
                            now: datetime) -> Tuple[bool, str]:
    run_id = run_dir.name
    try:
        state = _read_json(run_dir / CYCLE_FILENAME)
    except Exception as exc:  # noqa: BLE001
        return _deny(DENY_CYCLE_UNREADABLE, f"{type(exc).__name__}: {exc}")
    if not isinstance(state, Mapping):
        return _deny(DENY_CYCLE_UNREADABLE, "cycle.json is not an object")
    mode = str(state.get("mode") or "").strip().lower()
    if mode != "live":
        return _deny(DENY_CYCLE_MODE, f"cycle {run_id} mode is {mode or 'unset'!r}")

    from settings import settings
    smode = str(getattr(settings, "ROBINHOOD_EXECUTION_MODE", "") or "").strip().lower()
    if smode != "live":
        return _deny(DENY_SETTINGS_MODE, f"ROBINHOOD_EXECUTION_MODE is {smode or 'unset'!r}")

    from execution.kill_switch import GlobalKillSwitch
    if GlobalKillSwitch(sentinel_file=out / "KILL_SWITCH").is_active():
        return _deny(DENY_KILL_SWITCH, str(out / "KILL_SWITCH"))

    from execution import agentic_cycle
    vq = agentic_cycle.verify_queue(run_id, out)
    if not isinstance(vq, Mapping) or vq.get("ok") is not True:
        why = vq.get("reason") if isinstance(vq, Mapping) else "no result"
        return _deny(DENY_QUEUE_VERIFY, str(why))

    # Fields (the Robinhood MCP's place_equity_order schema).
    for field in ("account_number", "symbol", "side", "type", "quantity", "ref_id"):
        if _text(tool_input.get(field)) is None:
            return _deny(DENY_MISSING_FIELD, field)
    for field in ("dollar_amount", "stop_price"):
        if _text(tool_input.get(field)) is not None:
            return _deny(DENY_UNSUPPORTED_FIELD, field)
    side = str(tool_input["side"]).strip().lower()
    if side not in ("buy", "sell"):
        return _deny(DENY_INVALID_FIELD, f"side {tool_input['side']!r}")
    symbol = str(tool_input["symbol"]).strip().upper()
    order_type = str(tool_input["type"]).strip().lower()
    qty = _num(tool_input["quantity"])
    if qty is None or qty <= 0:
        return _deny(DENY_INVALID_FIELD, f"quantity {tool_input['quantity']!r}")
    ref_id = str(tool_input["ref_id"]).strip()

    # The order must go to the account the preflight's inputs were read from.
    account, detail = _agentic_account(run_dir)
    if account is None:
        return _deny(DENY_ACCOUNT_UNKNOWN, detail)
    if str(tool_input["account_number"]).strip() != account:
        return _deny(DENY_ACCOUNT, f"order account is not the account this run's preflight read ({detail})")

    if side == "buy":
        halted = _soft_halt(vq, out)
        if halted is None:
            return _deny(DENY_SOFT_HALT_UNREADABLE)
        if halted:
            return _deny(DENY_SOFT_HALT)

    # The run's preflight, for this cycle's queue.
    try:
        pf = _read_json(run_dir / PREFLIGHT_FILENAME)
    except Exception as exc:  # noqa: BLE001
        return _deny(DENY_PREFLIGHT_MISSING, f"{type(exc).__name__}: {exc}")
    if not isinstance(pf, Mapping) or not isinstance(pf.get("verdicts"), list):
        return _deny(DENY_PREFLIGHT_MISSING, "preflight.json has no verdicts list")
    if not state.get("queue_generated_at") or pf.get("queue_generated_at") != state.get("queue_generated_at"):
        return _deny(DENY_PREFLIGHT_OTHER_QUEUE,
                     f"{pf.get('queue_generated_at')!r} != {state.get('queue_generated_at')!r}")
    if pf.get("run_blockers"):
        return _deny(DENY_PREFLIGHT_BLOCKERS, ",".join(str(b) for b in pf["run_blockers"]))

    from execution.receipts_store import make_dedup_key, make_ref_id
    verdict: Optional[Mapping[str, Any]] = None
    for v in pf["verdicts"]:
        if isinstance(v, Mapping) and v.get("passed") is True and make_ref_id(v.get("client_order_id")) == ref_id:
            verdict = v
            break
    if verdict is None:
        return _deny(DENY_NO_VERDICT, ref_id)
    if "placeable" in verdict and verdict.get("placeable") is not True:
        return _deny(DENY_VERDICT_NOT_PLACEABLE, str(verdict.get("client_order_id")))
    if str(verdict.get("symbol") or "").strip().upper() != symbol:
        return _deny(DENY_SYMBOL, f"{symbol} != {verdict.get('symbol')}")
    if str(verdict.get("side") or "").strip().lower() != side:
        return _deny(DENY_SIDE, f"{side} != {verdict.get('side')}")
    vqty = _num(verdict.get("qty"))
    if vqty is None:
        return _deny(DENY_QTY, "verdict has no qty")
    if qty > vqty + QTY_TOLERANCE:
        return _deny(DENY_QTY, f"{qty} > {vqty}")

    vlimit = _num(verdict.get("limit_price"))
    if verdict.get("limit_price") is not None and vlimit is None:
        return _deny(DENY_ORDER_TYPE, f"verdict limit_price {verdict.get('limit_price')!r} unreadable")
    if vlimit is not None:
        if order_type != "limit":
            return _deny(DENY_ORDER_TYPE, f"limit verdict, order type {order_type!r}")
        limit = _num(tool_input.get("limit_price"))
        if limit is None or limit <= 0:
            return _deny(DENY_LIMIT_MISSING, f"limit_price {tool_input.get('limit_price')!r}")
        if side == "buy" and limit > vlimit + QTY_TOLERANCE:
            return _deny(DENY_LIMIT_ABOVE, f"{limit} > {vlimit}")
        if side == "sell" and limit < vlimit - QTY_TOLERANCE:
            return _deny(DENY_LIMIT_BELOW, f"{limit} < {vlimit}")
    elif order_type != "market":
        return _deny(DENY_ORDER_TYPE, f"market verdict, order type {order_type!r}")

    is_open, source = _market_open(now)
    if is_open is None:
        return _deny(DENY_MARKET_UNKNOWN, source)
    if is_open is not True:
        return _deny(DENY_MARKET_CLOSED, source if source != "fmp_or_calendar" else "")

    records, err = _placed_records(out)
    if err is not None or records is None:
        return _deny(DENY_LEDGER, str(err))
    key = make_dedup_key(symbol, side, now)
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        if rec.get("dedup_key") == key:
            return _deny(DENY_ALREADY_PLACED, key)
        if _text(rec.get("ref_id")) == ref_id:
            return _deny(DENY_ALREADY_PLACED, f"ref_id {ref_id}")
    return True, ALLOW_CHECKS_PASSED


# ---------------------------------------------------------------------------
# Public decision
# ---------------------------------------------------------------------------

def _decide(tool_name: Any, tool_input: Any, *, output_dir: Optional[Any], now: Optional[datetime],
            agent_type: Optional[str]) -> Tuple[bool, str, Optional[str]]:
    if not in_scope(tool_name):
        return True, ALLOW_OUT_OF_SCOPE, None
    now = now or _now()
    out = _resolve_output_dir(output_dir)
    run_dir, unknown = _running_cycle(out, now)
    if unknown is not None:
        return (*_deny(DENY_CYCLE_STATE_UNKNOWN, unknown), None)
    if run_dir is None:
        if os.environ.get(LAUNCHED_ENV):
            return (*_deny(DENY_LAUNCHED_NO_CYCLE, short_name(tool_name)), None)
        return True, ALLOW_NO_CYCLE, None
    short = short_name(tool_name)
    if short.startswith("decline_"):
        return (*_deny(DENY_DECLINE_IN_CYCLE, short), run_dir.name)
    if short != PLACE_EQUITY:
        return (*_deny(DENY_TOOL_IN_CYCLE, short), run_dir.name)
    # Only the rh-trader subagent may place during a cycle. Claude Code sends
    # agent_type "rh-trader" for it (measured 2026-11-18) and none for the
    # top-level session, which is where the headless coordinator runs.
    agent = _text(agent_type)
    if agent is None:
        return (*_deny(DENY_NOT_TRADER, "no agent_type (top-level session, not the rh-trader subagent)"),
                run_dir.name)
    if agent != TRADER_AGENT and not agent.endswith(":" + TRADER_AGENT):
        return (*_deny(DENY_NOT_TRADER, agent), run_dir.name)
    if not isinstance(tool_input, Mapping):
        return (*_deny(DENY_MISSING_FIELD, "tool_input"), run_dir.name)
    allow, reason = _check_equity_placement(tool_input, run_dir=run_dir, out=out, now=now)
    return allow, reason, run_dir.name


def decide(tool_name: Any, tool_input: Any, *, output_dir: Optional[Any] = None,
           now: Optional[datetime] = None, agent_type: Optional[str] = None) -> Tuple[bool, str]:
    """``(allow, reason)`` for one tool call. Never raises.

    Any exception denies an in-scope tool (fail closed) and allows anything
    else (this guard has no say over other tools).
    """
    return _decide_logged(tool_name, tool_input, output_dir=output_dir, now=now,
                          agent_type=agent_type, log=False)[:2]


def _decide_logged(tool_name: Any, tool_input: Any, *, output_dir: Optional[Any], now: Optional[datetime],
                   agent_type: Optional[str], log: bool) -> Tuple[bool, str, Optional[str]]:
    try:
        allow, reason, run_id = _decide(tool_name, tool_input, output_dir=output_dir, now=now,
                                        agent_type=agent_type)
    except Exception as exc:  # noqa: BLE001 -- fail closed
        try:
            scoped = in_scope(tool_name)
        except Exception:  # noqa: BLE001
            scoped = True
        if not scoped:
            return True, ALLOW_OUT_OF_SCOPE, None
        allow, reason, run_id = False, f"{DENY_GUARD_ERROR}: {type(exc).__name__}: {exc}", None
    if log and reason != ALLOW_OUT_OF_SCOPE:
        _log_decision(tool_name, allow, reason, run_id, output_dir, agent_type)
    return allow, reason, run_id


def _log_decision(tool_name: Any, allow: bool, reason: str, run_id: Optional[str],
                  output_dir: Optional[Any], agent_type: Optional[str]) -> None:
    """Append one line to ``agentic/order_guard.jsonl``. Best effort, never raises."""
    try:
        path = _resolve_output_dir(output_dir) / "agentic" / GUARD_LOG_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > GUARD_LOG_MAX_BYTES:
            return
        rec = {"ts": _now().isoformat(), "tool": str(tool_name), "allow": allow, "reason": reason,
               "run_id": run_id, "agent_type": agent_type}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    except Exception:  # noqa: BLE001
        pass


def deny_payload(reason: str) -> Dict[str, Any]:
    """Claude Code's PreToolUse deny output."""
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"agentic order guard: {reason}",
    }}


# ---------------------------------------------------------------------------
# Hook CLI
# ---------------------------------------------------------------------------

def run_hook(stdin_text: str, *, output_dir: Optional[Any] = None, now: Optional[datetime] = None) -> str:
    """The hook's stdout for one PreToolUse event: deny JSON, or ``""`` to allow."""
    try:
        event = json.loads(stdin_text)
        if not isinstance(event, Mapping):
            raise ValueError("hook input is not a JSON object")
    except Exception as exc:  # noqa: BLE001 -- the hook only fires for in-scope tools
        return json.dumps(deny_payload(f"{DENY_GUARD_ERROR}: unreadable hook input ({exc})"))
    allow, reason, _ = _decide_logged(event.get("tool_name"), event.get("tool_input"),
                                      output_dir=output_dir, now=now,
                                      agent_type=event.get("agent_type"), log=True)
    return "" if allow else json.dumps(deny_payload(reason))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m execution.agentic_order_guard",
                                     description=__doc__.split("\n", 1)[0])
    parser.add_argument("--output-dir", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hook", help="read a PreToolUse event on stdin; print deny JSON or nothing")
    args = parser.parse_args(argv)
    try:
        text = sys.stdin.read()
    except Exception as exc:  # noqa: BLE001
        text = ""
        out = json.dumps(deny_payload(f"{DENY_GUARD_ERROR}: stdin unreadable ({exc})"))
    else:
        out = run_hook(text, output_dir=args.output_dir)
    if out:
        sys.stdout.write(out + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
