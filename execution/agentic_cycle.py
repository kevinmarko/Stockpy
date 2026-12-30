"""Phase 4 of the four-agent Robinhood plan: the unattended cycle's plumbing.

``/rh-agentic-cycle`` (``.claude/commands/rh-agentic-cycle.md``) is an LLM
command that runs the four agents: Portfolio & Risk Manager first (so the
preflight's quotes are fresh and the queue's staleness budget is
not spent on research), then Research Scout and Strategy Analyst (in either
order or in parallel, covering only the preflight-passed orders), then the
Trader. When the preflight passes nothing, ``finish --nothing-passed`` ends
the cycle without the other three. Everything around it that can be
deterministic code lives here, so no "should we run?", "did it finish?" or
"what goes in the push?" decision is left to model judgement:

* :func:`gate` — whether a cycle should run for the current queue at all.
  It skips (cheaply, with no LLM call) when the mode is off, the kill switch
  is on, the US market is closed or closes within 20 minutes, the queue is
  missing/stale (or within 10 minutes of stale, so the cycle can finish
  before the preflight's own staleness veto), has nothing actionable
  (``all_intents_gate_blocked`` with per-check counts when every intent failed
  the daemon's risk gate, ``no_placeable_intents`` with the reasons when
  gate-passed live intents aren't ``allow_place``, ``no_actionable_intents``
  for an empty queue), this queue was
  already handled, or every actionable intent's symbol + side was
  already sent today or was sent today and is still awaiting the operator's
  tap (``all_intents_handled``: a refreshed queue that only repeats orders
  already sent would end in preflight vetoes, after four agents' worth of
  MCP calls). A ``pending`` approval counts only while it is recent (same UTC
  day AND at most :data:`PENDING_HANDLED_MAX_AGE_MINUTES` old): only a
  running cycle refreshes approval states, so a pending row Robinhood has
  since expired would otherwise block that symbol + side for the rest of the
  day (the preflight's live ``APPROVAL_ALREADY_PENDING`` veto still stops a
  duplicate inside the cycle). Another cycle still ``running`` (a manual
  ``/rh-agentic-cycle`` while the timer fires) is a skip
  (``cycle_in_progress``) unless it is a zombie: running for longer than
  :data:`LAUNCH_TIMEOUT_SECONDS` + :data:`RUNNING_CYCLE_ZOMBIE_MARGIN_SECONDS`
  (ignored with a warning, never rewritten).
  Anything unreadable is a skip (CONSTRAINT #6: fail closed), except the
  ledger read behind ``all_intents_handled``: an unreadable ledger never
  skips, because the preflight dedups again. A live agentic dry run
  (``execution/agentic_dryrun.py``'s ``active.json`` marker) is a skip too
  (``dryrun_active``): the project-wide MCP capture hook would file the dry
  run's Robinhood reads into this cycle's ``inputs/raw/``.
  **Burn-in rehearsal** (operator, 2026-11-23): in ``review`` mode only (the
  settings AND the queue), a queue whose every intent the daemon's risk gate
  blocked on ``hmm_regime`` alone runs anyway with ``rehearsal: true`` in
  ``cycle.json``, so the burn-in can count the day: the preflight waives that
  block (and its own regime vetoes) into ``rehearsal_waived`` but keeps
  ``passed`` False, the Scout and Analyst cover the ``rehearsal_selected``
  intents and the Trader only previews them. At most one completed and two
  started rehearsals per UTC day (``rehearsal_done_today``,
  ``rehearsal_attempts_exhausted``); an unreadable count never rehearses.
* **Queue snapshot.** ``begin`` reads ``OUTPUT_DIR/execution_queue.json``
  ONCE, gates on those bytes and copies the same bytes atomically to
  ``OUTPUT_DIR/agentic/<run_id>/execution_queue.json`` before ``cycle.json``
  exists (its sha256 and ``generated_at`` go into ``cycle.json``'s
  ``queue_snapshot``). Every later stage reads the snapshot (the preflight's
  ``--queue``, the Scout/Analyst, the research validator, the Trader, the
  summary), so a daemon rewrite of the live queue mid-cycle cannot make the
  preflight check a different queue than the one this run_id names. The
  snapshot is what is preflighted and what is placed; a newer live queue's
  new intents wait for the next cycle, but a newer queue that downgrades the
  mode or no longer backs an actionable snapshot intent refuses placement
  (see :func:`verify_queue`). If the snapshot cannot be written the cycle never
  starts (``begin`` records a ``begin`` failure and alerts).
  :func:`verify_queue` (``verify-queue``) is the Trader's pre-placement
  identity check; it also re-reads the global kill switch and
  ``settings.ROBINHOOD_EXECUTION_MODE`` (refusing when either stopped
  trading since ``begin``) and reports the soft halt.
* ``cycle.json`` per run (``OUTPUT_DIR/agentic/<run_id>/``) — each stage's
  start, end, status and reason. It is the audit trail and how :func:`gate`
  knows a queue was already handled. Every read-modify-write holds a per-run
  file lock and replaces the file atomically, so the Scout and Analyst can
  record their stages at the same moment. ``OUTPUT_DIR/agentic/cycles.jsonl`` gets
  one line per finished or failed cycle.
* :func:`fail_cycle` — marks a running (or never-started) cycle failed and
  sends ONE push; a cycle already ``completed`` or ``failed`` is left as it is.
* :func:`build_summary` — the push text, built only from files
  (``preflight.json``, the placed ledger, validated theses), never from LLM
  prose. A number in the push is a number in those files.
* :func:`launch` — what the launchd timer runs: take a single-flight lock,
  gate, then run ``claude -p "/rh-agentic-cycle --launched"`` with a hard
  timeout and an explicit tool allowlist parsed from the agent definitions.

This module never calls a Robinhood tool and holds no order logic (the
``_EXECUTION_ZONE_GUARDED_FILES`` AST guard in ``tests/test_pipeline_smoke.py``
covers it). Placing stays the Trader agent's job, and every order still waits
for the operator's tap in the Robinhood app.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from execution.agentic_order_guard import LAUNCHED_ENV
from execution.agentic_preflight import (
    DEFAULT_STALE_AFTER_MINUTES,
    NON_RISK_GATE_REASONS,
    PREFLIGHT_FILENAME,
    REHEARSAL_WAIVABLE_GATE_CHECKS,
    _output_dir,
    _parse_dt,
    covered_verdicts,
    rehearsal_waivable,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = REPO_ROOT / ".claude" / "agents"

CYCLE_FILENAME = "cycle.json"
CYCLE_LOG_FILENAME = "cycles.jsonl"
LOCK_FILENAME = "cycle.lock"
LIVE_QUEUE_FILENAME = "execution_queue.json"
# The run's own copy of the queue it was started for (same file name, inside
# ``agentic/<run_id>/``). Every stage reads this, never the live queue.
QUEUE_SNAPSHOT_FILENAME = "execution_queue.json"
_RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z$")

# Risk runs first: its preflight needs fresh quotes and decides which orders
# the Scout and Analyst must cover. Scout and Analyst need only risk, so they
# may run in either order or concurrently; the Trader needs all three.
STAGES: Tuple[str, ...] = ("risk", "scout", "analyst", "trader")
STAGE_PREREQS: Dict[str, Tuple[str, ...]] = {
    "risk": (),
    "scout": ("risk",),
    "analyst": ("risk",),
    "trader": ("risk", "scout", "analyst"),
}
STAGE_AGENTS: Dict[str, str] = {
    "risk": "rh-risk-manager",
    "scout": "rh-research-scout",
    "analyst": "rh-strategy-analyst",
    "trader": "rh-trader",
}
# Stage statuses that count as "done" when finishing a cycle.
_STAGE_DONE = ("completed", "skipped")
# Reason recorded on the stages ``finish --nothing-passed`` skips.
REASON_NOTHING_PASSED = "nothing_passed"
# The coordinator's own tools, on top of the four agents' allowlists.
# "Agent" is Claude Code's subagent tool ("Task" in older releases).
COORDINATOR_TOOLS: Tuple[str, ...] = ("Agent", "Task", "Read", "Bash", "Glob", "Grep")
# Model for the headless coordinator session (``claude -p ... --model``).
# Operator, 2026-11-16: every Robinhood agent runs on Opus, the coordinator
# included; each agent's own ``model:`` frontmatter is ``opus`` too
# (pinned by tests/test_rh_agent_tool_allowlists.py).
COORDINATOR_MODEL = "opus"

# Hard ceiling on one unattended cycle. A code constant, not a setting (the
# feature freeze forbids new flags): four agents with a handful of MCP calls
# each finish in minutes; 30 min means something is stuck.
LAUNCH_TIMEOUT_SECONDS = 1800
# A ``cycle.json`` still ``running`` this long after its ``started_at`` is a
# zombie (a manual session that died; ``launch`` fails its own timed-out
# cycles): the gate ignores it, with a warning, instead of skipping forever.
# Same 15-minute margin as ``shared/agentic_approvals.STALLED_CYCLE_MARGIN``.
RUNNING_CYCLE_ZOMBIE_MARGIN_SECONDS = 15 * 60
# How many of the newest run folders the gate scans for a running cycle.
RUNNING_CYCLE_SCAN_MAX = 50
# A ``pending`` approval event counts as "handled" for the gate only while it
# is at most this old (and on today's UTC date). After that a cycle runs again,
# the Trader refreshes approval states, and the preflight's live
# ``APPROVAL_ALREADY_PENDING`` veto still stops a duplicate.
PENDING_HANDLED_MAX_AGE_MINUTES = 60
# Gate headroom (code constants, not settings: the feature freeze forbids new
# flags). A cycle takes minutes; starting one with less than this left before
# the preflight's own QUEUE_STALE veto, or this close to the bell, would only
# end in a vetoed or after-hours run.
QUEUE_STALE_HEADROOM_MINUTES = 10.0
CLOSE_BUFFER_MINUTES = 20.0
# Bound on waiting for another writer's cycle.json lock (writes take ms).
STATE_LOCK_TIMEOUT_SECONDS = 30.0
# ntfy accepts 4096 bytes; leave room for the multibyte "…" and headers.
NTFY_MAX_CHARS = 3800

EXIT_RUN = 0
EXIT_ERROR = 2
EXIT_SKIP = 3

# Gate skip reasons (stable codes; the runbook explains each).
SKIP_MODE_OFF = "mode_off"
SKIP_KILL_SWITCH = "kill_switch_active"
SKIP_MARKET_CLOSED = "market_closed"
SKIP_QUEUE_MISSING = "queue_missing"
SKIP_QUEUE_UNREADABLE = "queue_unreadable"
SKIP_QUEUE_TIMESTAMP = "queue_timestamp_unavailable"
SKIP_QUEUE_STALE = "queue_stale"
SKIP_QUEUE_NEAR_STALE = "queue_near_stale"
SKIP_NEAR_CLOSE = "near_market_close"
SKIP_NO_ACTIONABLE = "no_actionable_intents"
# The queue has intents but every one failed the daemon's risk gate
# (``gate_allowed`` is not true). ``GateResult.gate_blocked_checks`` says which
# checks blocked them, so "nothing ran" is never unexplained.
SKIP_ALL_GATE_BLOCKED = "all_intents_gate_blocked"
# A live queue with intents that passed the risk gate but none is
# ``allow_place`` (e.g. ``notional_cap_unset``: no per-order cap configured).
# ``GateResult.not_placeable_reasons`` counts why; ``gate_blocked_checks``
# counts any gate-blocked intents alongside.
SKIP_NO_PLACEABLE = "no_placeable_intents"
SKIP_ALREADY_HANDLED = "already_handled"
# Every actionable intent's (symbol, side) is already in today's placed ledger
# or awaiting the operator's tap (latest approval event ``pending``).
SKIP_ALL_INTENTS_HANDLED = "all_intents_handled"
# Another process holds ``cycle.lock``, or another run's ``cycle.json`` is
# still ``running`` (and not a zombie; ``GateResult.running_run_id`` names it).
SKIP_IN_PROGRESS = "cycle_in_progress"
SKIP_STATE_UNAVAILABLE = "state_unavailable"

# verify-queue refusal reasons added on top of the snapshot ones (stable codes).
VERIFY_KILL_SWITCH_ACTIVE = "kill_switch_active"
VERIFY_KILL_SWITCH_UNREADABLE = "kill_switch_unreadable"
VERIFY_SETTINGS_UNREADABLE = "settings_unreadable"
VERIFY_SETTINGS_MODE_DOWNGRADED = "settings_mode_downgraded"
VERIFY_CYCLE_MODE_UNKNOWN = "cycle_mode_unknown"
# A newer live queue (rewritten mid-cycle) that supersedes the snapshot in a
# way the snapshot must not outlive: its mode is stricter than the cycle's
# (a ``live`` cycle under a ``review`` queue), or an actionable snapshot
# intent is gone from it, flipped side/action, or is no longer actionable.
VERIFY_LIVE_QUEUE_MODE_DOWNGRADED = "live_queue_mode_downgraded"
VERIFY_LIVE_QUEUE_INTENT_SUPERSEDED = "live_queue_intent_superseded"
# An agentic dry run (``/rh-agentic-dryrun``) holds a live ``active.json``
# marker: its Robinhood read calls would be captured into this cycle's inputs.
SKIP_DRYRUN_ACTIVE = "dryrun_active"

# ``NON_RISK_GATE_REASONS`` (imported above from ``agentic_preflight``, its one
# definition): ``gate_reasons`` entries the queue builder appends that are NOT
# risk-gate checks (``notional_cap_unset``, appended to every live intent when
# no per-order cap is configured), so :func:`count_gate_blocked_checks` leaves
# them out.

# Burn-in rehearsal (operator, 2026-11-23;
# .claude/agentic_burnin_rehearsal_implementation_plan.md). In review mode only,
# when every intent is gate-blocked by nothing but the checks in
# ``REHEARSAL_WAIVABLE_GATE_CHECKS`` (``hmm_regime``), the gate runs the cycle
# anyway as a rehearsal: the four agents run, the Trader only previews, and
# nothing is ever placed (the preflight keeps ``passed`` False). At most
# REHEARSAL_MAX_COMPLETED_PER_DAY completed and REHEARSAL_MAX_STARTS_PER_DAY
# started rehearsals per UTC day (the burn-in needs one cycle a day; each is
# four Opus agents). Code constants, not settings.
REHEARSAL_MAX_COMPLETED_PER_DAY = 1
REHEARSAL_MAX_STARTS_PER_DAY = 2
SKIP_REHEARSAL_DONE_TODAY = "rehearsal_done_today"
SKIP_REHEARSAL_ATTEMPTS_EXHAUSTED = "rehearsal_attempts_exhausted"

# Stage name ``begin`` records when the queue snapshot cannot be written.
STAGE_BEGIN = "begin"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def run_id_for_queue(queue: Mapping[str, Any]) -> Optional[str]:
    """Same id the preflight uses (``%Y%m%dT%H%M%SZ`` of ``generated_at``), or None."""
    gen = _parse_dt(queue.get("generated_at"))
    return gen.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") if gen else None


def _agentic_dir(output_dir: Optional[Any]) -> Path:
    return _output_dir(output_dir) / "agentic"


def _read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    """Write via a unique temp file + ``os.replace`` (readers never see a
    partial file, and two writers never share a temp name)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2, sort_keys=True))
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _append_log(output_dir: Optional[Any], record: Mapping[str, Any]) -> None:
    """One line per finished/failed cycle. Never raises."""
    try:
        path = _agentic_dir(output_dir) / CYCLE_LOG_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(record), sort_keys=True) + "\n")
    except Exception as exc:
        logger.warning("agentic_cycle: could not append to cycles.jsonl (%s)", exc)


def _actionable(intent: Mapping[str, Any], mode: str) -> bool:
    """Same per-intent gate the preflight applies first (check 1)."""
    if mode == "live":
        return intent.get("allow_place") is True
    return intent.get("gate_allowed") is True


def count_gate_blocked_checks(intents: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """How many gate-blocked intents each risk-gate check blocked. Pure.

    Only intents whose ``gate_allowed`` is not ``True`` count. The check name is
    the text before the first ``:`` of each ``gate_reasons`` entry (the queue
    builder writes ``"<check_name>: <reason>"``); a reason with no colon is its
    own name. Each check counts once per intent. Names in
    :data:`NON_RISK_GATE_REASONS` (``notional_cap_unset``, which the queue
    builder appends on live queues regardless of ``gate_allowed``) are not
    risk-gate checks and are left out. A blocked intent with no readable
    risk-gate reason counts under ``unspecified``, never silently dropped.
    """
    return _count_reason_names((i for i in intents if i.get("gate_allowed") is not True),
                               exclude=NON_RISK_GATE_REASONS)


def count_not_placeable_reasons(intents: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """Why gate-allowed intents are not ``allow_place`` (live queues). Pure.

    Only intents with ``gate_allowed is True`` and ``allow_place`` not ``True``
    count. The queue builder appends the cause to ``gate_reasons`` (today:
    ``notional_cap_unset`` when no per-order cap is configured; a queue-level
    kill switch is skipped earlier by the gate), so the same name rule as
    :func:`count_gate_blocked_checks` applies; no readable reason counts as
    ``unspecified``.
    """
    return _count_reason_names(i for i in intents
                               if i.get("gate_allowed") is True and i.get("allow_place") is not True)


def _count_reason_names(intents: Iterable[Mapping[str, Any]], *,
                        exclude: Iterable[str] = ()) -> Dict[str, int]:
    """Per-name counts over ``intents``' ``gate_reasons``: the text before the
    first ``:``, once per intent; names in ``exclude`` are ignored; an intent
    with no remaining name counts as ``unspecified``."""
    skip = set(exclude)
    counts: Dict[str, int] = {}
    for intent in intents:
        reasons = intent.get("gate_reasons")
        names: Set[str] = set()
        if isinstance(reasons, (list, tuple)):
            for r in reasons:
                name = str(r).split(":", 1)[0].strip() if r is not None else ""
                if name and name not in skip:
                    names.add(name)
        if not names:
            names.add("unspecified")
        for name in names:
            counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items()))


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------

@dataclass
class GateResult:
    run: bool
    reason: Optional[str]
    run_id: Optional[str] = None
    mode: Optional[str] = None
    n_actionable: int = 0
    # Per-check counts of gate-blocked intents (see :func:`count_gate_blocked_checks`),
    # set only on the ``all_intents_gate_blocked`` / ``no_placeable_intents``
    # skips when some intent failed the daemon's risk gate; ``None`` otherwise.
    gate_blocked_checks: Optional[Dict[str, int]] = None
    # Why gate-allowed intents are not placeable (see
    # :func:`count_not_placeable_reasons`), set only on ``no_placeable_intents``.
    not_placeable_reasons: Optional[Dict[str, int]] = None
    # The live dry run that blocked the start (``dryrun_active`` only).
    dryrun_id: Optional[str] = None
    # The other run still running (``cycle_in_progress`` from the gate only).
    running_run_id: Optional[str] = None
    # Burn-in rehearsal: every intent is gate-blocked by hmm_regime alone and the
    # mode is review, so the cycle runs but only previews (see :func:`gate`).
    rehearsal: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def minutes_to_regular_close(now: datetime) -> Optional[float]:
    """Minutes until today's regular 16:00 ET close, or None outside regular
    hours (weekend, before 09:30 or at/after 16:00 ET). Pure.

    Uses ``shared.market_hours``' regular-session clock. Disclosed gap: it has
    no early-close calendar, so on a half day the 20-minute buffer is measured
    from 16:00; :func:`gate`'s ``market_open`` input (FMP's live
    ``isMarketOpen``) still stops a cycle once the half day has closed.
    """
    from shared.market_hours import _ET, _RTH_CLOSE_HM, is_us_market_open

    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if not is_us_market_open(now):
        return None
    now_et = now.astimezone(_ET)
    close_et = now_et.replace(hour=_RTH_CLOSE_HM[0], minute=_RTH_CLOSE_HM[1], second=0, microsecond=0)
    left = (close_et - now_et).total_seconds() / 60.0
    return left if left > 0 else None


def gate(
    queue: Optional[Mapping[str, Any]],
    *,
    now: datetime,
    settings_mode: str,
    kill_switch_active: bool,
    market_open: bool,
    existing_cycle: Optional[Mapping[str, Any]] = None,
    queue_error: Optional[str] = None,
    handled: Optional[Set[Tuple[str, str]]] = None,
    dryrun_active: Optional[Mapping[str, Any]] = None,
    running_run_id: Optional[str] = None,
    rehearsals_today: Optional[Mapping[str, int]] = None,
    stale_after_minutes: float = DEFAULT_STALE_AFTER_MINUTES,
    stale_headroom_minutes: float = QUEUE_STALE_HEADROOM_MINUTES,
    close_buffer_minutes: float = CLOSE_BUFFER_MINUTES,
) -> GateResult:
    """Decide whether one cycle should run for ``queue``. Pure.

    The checks run cheapest-and-safest first; the first failing one is the
    reason. ``existing_cycle`` is this queue's ``cycle.json`` if one exists:
    any status (running, completed, failed) means the queue was already
    handled, so a failed cycle is never retried automatically every 15
    minutes. A new queue from the daemon gets a fresh run.

    Headroom: a cycle needs time, so it is skipped when ``now`` is outside
    regular hours or within ``close_buffer_minutes`` of the regular close
    (``near_market_close``), and when the queue is older than
    ``stale_after_minutes - stale_headroom_minutes`` (``queue_near_stale``):
    started later, the preflight's own ``queue_stale`` veto would fire
    mid-cycle.

    Nothing actionable, three distinct reasons: the queue has intents and none
    passed the daemon's risk gate (``gate_allowed`` not true) →
    ``all_intents_gate_blocked`` with ``gate_blocked_checks``; some passed the
    gate but none is ``allow_place`` in a live queue →
    ``no_placeable_intents`` with ``not_placeable_reasons`` (and
    ``gate_blocked_checks`` for any gate-blocked ones); the queue has no
    intents at all → ``no_actionable_intents``.

    ``handled`` is the set of ``(SYMBOL, side)`` pairs already dealt with
    today (see :func:`handled_intent_keys`). When every actionable intent is
    in it the cycle is skipped (``all_intents_handled``): the preflight would
    only veto them as duplicates. ``None`` (unknown) never skips.

    ``running_run_id`` is another run whose ``cycle.json`` says ``running``
    and is not a zombie (see :func:`running_cycle_id`). A run other than this
    queue's skips with ``cycle_in_progress`` (``running_run_id`` set on the
    result): two cycles must never run at once (one placed-ledger dedup, one
    capture folder, one Trader). This queue's own running cycle is
    ``already_handled``, reported first.

    ``dryrun_active`` is the live agentic dry-run marker, if any (see
    ``execution.agentic_dryrun.active_dry_run``). It is checked last, so it is
    the reason only when it is what stopped an otherwise runnable cycle
    (``dryrun_active``, a skip, never a failure).

    Burn-in rehearsal: when every intent is gate-blocked, both the settings
    and the queue mode are ``review``, and every intent was blocked ONLY by
    :data:`REHEARSAL_WAIVABLE_GATE_CHECKS` (``agentic_preflight.rehearsal_waivable``),
    the cycle runs with ``rehearsal=True`` instead of skipping
    ``all_intents_gate_blocked``: the agents run and the Trader only previews.
    ``rehearsals_today`` (``{"completed": n, "started": m}`` for today's UTC
    date, see :func:`rehearsals_today`) limits it: a completed rehearsal today
    → ``rehearsal_done_today``; :data:`REHEARSAL_MAX_STARTS_PER_DAY` started →
    ``rehearsal_attempts_exhausted``; ``None`` (unreadable) → no rehearsal,
    the plain ``all_intents_gate_blocked`` skip (fail closed). The later checks
    (already handled, another cycle running, all handled, dry run) still apply.
    """
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    s_mode = str(settings_mode or "off").strip().lower()
    if s_mode not in ("live", "review"):
        return GateResult(False, SKIP_MODE_OFF, mode=s_mode)
    if kill_switch_active:
        return GateResult(False, SKIP_KILL_SWITCH, mode=s_mode)
    if not market_open:
        return GateResult(False, SKIP_MARKET_CLOSED, mode=s_mode)
    to_close = minutes_to_regular_close(now)
    if to_close is None:
        return GateResult(False, SKIP_MARKET_CLOSED, mode=s_mode)
    if to_close <= close_buffer_minutes:
        return GateResult(False, SKIP_NEAR_CLOSE, mode=s_mode)
    if queue_error is not None:
        return GateResult(False, queue_error, mode=s_mode)
    if queue is None:
        return GateResult(False, SKIP_QUEUE_MISSING, mode=s_mode)
    if queue.get("kill_switch_active"):
        return GateResult(False, SKIP_KILL_SWITCH, mode=s_mode)
    q_mode = str(queue.get("mode") or "off").strip().lower()
    if q_mode not in ("live", "review"):
        return GateResult(False, SKIP_MODE_OFF, mode=q_mode)
    # The stricter of the two modes wins: a queue written in live mode is only
    # reviewed if the operator has since switched settings back to review.
    mode = "live" if (q_mode == "live" and s_mode == "live") else "review"
    run_id = run_id_for_queue(queue)
    gen = _parse_dt(queue.get("generated_at"))
    if gen is None or run_id is None:
        return GateResult(False, SKIP_QUEUE_TIMESTAMP, mode=mode)
    age_min = (now - gen).total_seconds() / 60.0
    if age_min > stale_after_minutes:
        return GateResult(False, SKIP_QUEUE_STALE, run_id=run_id, mode=mode)
    if age_min > stale_after_minutes - stale_headroom_minutes:
        return GateResult(False, SKIP_QUEUE_NEAR_STALE, run_id=run_id, mode=mode)
    intents = [i for i in (queue.get("intents") or []) if isinstance(i, Mapping)]
    # Actionability follows the QUEUE's own mode (that is what the daemon's
    # gate fields mean), the same rule the preflight applies.
    actionable = [i for i in intents if _actionable(i, q_mode)]
    n_act = len(actionable)
    rehearsal = False
    blocked: Optional[Dict[str, int]] = None
    if n_act == 0:
        if not intents:
            return GateResult(False, SKIP_NO_ACTIONABLE, run_id=run_id, mode=mode)
        blocked = count_gate_blocked_checks(intents) or None
        if not any(i.get("gate_allowed") is True for i in intents):
            if not _rehearsal_eligible(intents, s_mode=s_mode, q_mode=q_mode, blocked=blocked):
                return GateResult(False, SKIP_ALL_GATE_BLOCKED, run_id=run_id, mode=mode,
                                  gate_blocked_checks=blocked)
            # The cap counts the cycle being gated too, so this queue's own
            # existing cycle is reported as already_handled first.
            if existing_cycle is None:
                if rehearsals_today is None:
                    logger.warning("agentic_cycle: today's rehearsal count is unreadable; "
                                   "no rehearsal (fail closed)")
                    return GateResult(False, SKIP_ALL_GATE_BLOCKED, run_id=run_id, mode=mode,
                                      gate_blocked_checks=blocked)
                if int(rehearsals_today.get("completed") or 0) >= REHEARSAL_MAX_COMPLETED_PER_DAY:
                    return GateResult(False, SKIP_REHEARSAL_DONE_TODAY, run_id=run_id, mode=mode,
                                      gate_blocked_checks=blocked)
                if int(rehearsals_today.get("started") or 0) >= REHEARSAL_MAX_STARTS_PER_DAY:
                    return GateResult(False, SKIP_REHEARSAL_ATTEMPTS_EXHAUSTED, run_id=run_id,
                                      mode=mode, gate_blocked_checks=blocked)
            rehearsal = True
            actionable = list(intents)
            n_act = len(actionable)
    if n_act == 0:
        # Some intent passed the gate, so with nothing actionable this is a live
        # queue (review actionability IS gate_allowed) whose intents aren't placeable.
        return GateResult(False, SKIP_NO_PLACEABLE, run_id=run_id, mode=mode,
                          gate_blocked_checks=blocked,
                          not_placeable_reasons=count_not_placeable_reasons(intents) or None)
    # A rehearsal's results carry its flag and the gate-block counts behind it.
    extra: Dict[str, Any] = {"rehearsal": True, "gate_blocked_checks": blocked} if rehearsal else {}
    if existing_cycle is not None:
        return GateResult(False, SKIP_ALREADY_HANDLED, run_id=run_id, mode=mode, n_actionable=n_act,
                          **extra)
    if running_run_id is not None and running_run_id != run_id:
        return GateResult(False, SKIP_IN_PROGRESS, run_id=run_id, mode=mode, n_actionable=n_act,
                          running_run_id=running_run_id, **extra)
    if handled and all(_intent_key(i) in handled for i in actionable):
        return GateResult(False, SKIP_ALL_INTENTS_HANDLED, run_id=run_id, mode=mode, n_actionable=n_act,
                          **extra)
    if dryrun_active is not None:
        return GateResult(False, SKIP_DRYRUN_ACTIVE, run_id=run_id, mode=mode, n_actionable=n_act,
                          dryrun_id=str(dryrun_active.get("dryrun_id") or "") or None, **extra)
    return GateResult(True, None, run_id=run_id, mode=mode, n_actionable=n_act, **extra)


def _rehearsal_eligible(intents: Sequence[Mapping[str, Any]], *, s_mode: str, q_mode: str,
                        blocked: Optional[Mapping[str, int]]) -> bool:
    """Whether an all-gate-blocked queue may run as a burn-in rehearsal. Pure.

    Both modes ``review`` (a live queue, or live settings, never rehearses),
    and every intent blocked ONLY by :data:`REHEARSAL_WAIVABLE_GATE_CHECKS`
    (``agentic_preflight.rehearsal_waivable``: a blocked intent with no
    readable check name is not waivable). Fail closed on anything else.
    """
    if s_mode != "review" or q_mode != "review" or not intents:
        return False
    if not blocked or not set(blocked) <= REHEARSAL_WAIVABLE_GATE_CHECKS:
        return False
    return all(rehearsal_waivable(i) for i in intents)


def rehearsals_today(output_dir: Optional[Any] = None, *,
                     now: Optional[datetime] = None) -> Optional[Dict[str, int]]:
    """Today's (UTC) burn-in rehearsals, from the run folders' ``cycle.json``.

    ``{"completed": n, "started": m}``: ``started`` counts every rehearsal
    cycle whose run id (the queue's ``generated_at``) or ``started_at`` falls
    on today's UTC date, whatever its status; ``completed`` those of them that
    completed. Scans the newest :data:`RUNNING_CYCLE_SCAN_MAX` run folders
    (the queue refreshes about hourly, so a day is well inside that). No
    ``agentic/`` folder → zero. ``None`` when the folder can't be listed or a
    today's ``cycle.json`` can't be read (the gate then does not rehearse:
    fail closed). Never raises.
    """
    now = now or _now()
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    today = now.astimezone(timezone.utc).date()
    root = _agentic_dir(output_dir)
    counts = {"completed": 0, "started": 0}
    try:
        if not root.exists():
            return counts
        names = sorted((p.name for p in root.iterdir() if _RUN_ID_RE.match(p.name) and p.is_dir()),
                       reverse=True)
    except Exception as exc:  # noqa: BLE001 -- can't tell → no rehearsal
        logger.warning("agentic_cycle: cannot list run folders for the rehearsal count (%s)", exc)
        return None
    for name in names[:RUNNING_CYCLE_SCAN_MAX]:
        path = root / name / CYCLE_FILENAME
        if not path.exists():
            continue
        state = _read_json(path)
        run_time = _run_id_time(name)
        if not isinstance(state, dict):
            if run_time is not None and run_time.date() == today:
                logger.warning("agentic_cycle: today's cycle.json for run %s is unreadable; "
                               "rehearsal count unknown", name)
                return None
            continue
        if state.get("rehearsal") is not True:
            continue
        started = _parse_dt(state.get("started_at"))
        on_today = ((run_time is not None and run_time.date() == today)
                    or (started is not None and started.astimezone(timezone.utc).date() == today))
        if not on_today:
            continue
        counts["started"] += 1
        if state.get("status") == "completed":
            counts["completed"] += 1
    return counts


def _intent_key(intent: Mapping[str, Any]) -> Tuple[str, str]:
    return (str(intent.get("symbol") or "").strip().upper(), str(intent.get("side") or "").strip().lower())


def handled_intent_keys(output_dir: Optional[Any] = None, *,
                        now: Optional[datetime] = None) -> Optional[Set[Tuple[str, str]]]:
    """``(SYMBOL, side)`` pairs already dealt with, from files only.

    A pair is handled when today's placed ledger has it (its ``dedup_key`` is
    today's UTC key for that symbol + side, the preflight's own duplicate
    rule) or the latest approval event for some approval of that symbol +
    side is ``pending`` AND that event's ``ts`` falls on today's UTC date
    (the same day rule as the dedup key) AND is at most
    :data:`PENDING_HANDLED_MAX_AGE_MINUTES` from ``now``. An older pending
    event, or one whose ``ts`` cannot be parsed, is NOT handled: only the
    Trader inside a running cycle refreshes approval states, so a stale
    "pending" (Robinhood may have expired it) must not block re-sending for
    the rest of the day; inside the cycle the preflight's live
    ``APPROVAL_ALREADY_PENDING`` veto still stops a duplicate. Never skip on
    an unknown.

    Returns ``None`` when the ledger or approval log exists but cannot be
    read (``receipts_store.read_*_checked`` report an error), so the gate
    never skips on an unknown: the preflight dedups again inside the cycle
    (fail toward running here, closed there).
    """
    now = now or _now()
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    try:
        from execution import receipts_store as rstore

        out = _output_dir(output_dir)
        placed, err = _read_checked(rstore, "read_placed_ledger_checked", "read_placed_ledger", out)
        if err is not None:
            logger.warning("agentic_cycle: placed ledger unreadable for the gate (%s); "
                           "not skipping on that basis", err)
            return None
        events, err = _read_checked(rstore, "read_approval_events_checked", "read_approval_events", out)
        if err is not None:
            logger.warning("agentic_cycle: approval log unreadable for the gate (%s); "
                           "not skipping on that basis", err)
            return None
        today = now.astimezone(timezone.utc).date()
        max_age_s = PENDING_HANDLED_MAX_AGE_MINUTES * 60.0
        keys: Set[Tuple[str, str]] = set()
        for rec in placed:
            sym = str(rec.get("symbol") or "").strip().upper()
            side = str(rec.get("side") or "").strip().lower()
            if sym and side and rec.get("dedup_key") == rstore.make_dedup_key(sym, side, now):
                keys.add((sym, side))
        # Latest event per approval id (last line wins), as latest_approval_states.
        latest: Dict[str, Mapping[str, Any]] = {}
        for rec in events:
            aid = rec.get("approval_id") if isinstance(rec, Mapping) else None
            aid = str(aid).strip() if aid is not None else ""
            if aid:
                latest[aid] = rec
        for rec in latest.values():
            sym = str(rec.get("symbol") or "").strip().upper()
            side = str(rec.get("side") or "").strip().lower()
            if rec.get("state") != "pending" or not sym or not side:
                continue
            ts = _parse_dt(rec.get("ts"))
            if ts is None or ts.astimezone(timezone.utc).date() != today:
                continue
            if abs((now - ts).total_seconds()) <= max_age_s:
                keys.add((sym, side))
        return keys
    except Exception as exc:
        logger.warning("agentic_cycle: placed ledger / approvals unreadable for the gate (%s); "
                       "not skipping on that basis", exc)
        return None


def _read_checked(module: Any, checked_name: str, plain_name: str,
                  out: Path) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """``(records, error)`` from ``receipts_store``'s ``*_checked`` reader
    (``error`` is None when the file is fine or absent, a string when it exists
    but cannot be read). Falls back to the tolerant plain reader (no error
    signal) when the checked API is not there."""
    checked = getattr(module, checked_name, None)
    if callable(checked):
        records, error = checked(out)
        return list(records or []), (str(error) if error else None)
    return list(getattr(module, plain_name)(out)), None


def _run_id_time(run_id: str) -> Optional[datetime]:
    try:
        return datetime.strptime(run_id, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class RunningCycleUnknown(RuntimeError):
    """Whether another cycle is running cannot be told (the gate fails closed)."""


def running_cycle_id(output_dir: Optional[Any] = None, *, now: Optional[datetime] = None,
                     exclude_run_id: Optional[str] = None) -> Optional[str]:
    """The newest OTHER run whose ``cycle.json`` says ``running``, or None.

    Scans the newest :data:`RUNNING_CYCLE_SCAN_MAX` run folders (names that
    match ``_RUN_ID_RE``), skipping ``exclude_run_id`` (the queue being gated:
    its own cycle is ``already_handled``) and folders with no ``cycle.json``.

    A ``running`` cycle started more than :data:`LAUNCH_TIMEOUT_SECONDS` +
    :data:`RUNNING_CYCLE_ZOMBIE_MARGIN_SECONDS` ago is a zombie (``launch``
    fails its own timed-out cycles, so only a dead manual session leaves one):
    it is ignored with a warning and never rewritten, so it cannot block every
    later cycle. A ``cycle.json`` that exists but can't be read, or a running
    one with no parseable ``started_at``, is aged by its run id (the queue's
    ``generated_at``, which precedes ``started_at`` by at most the queue's
    staleness budget): past that horizon it is ignored with a warning,
    otherwise :class:`RunningCycleUnknown` is raised (the gate's
    ``state_unavailable``). A missing/unlistable ``agentic/`` folder: none
    running when it does not exist; raises when it exists but can't be listed.
    """
    now = now or _now()
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    root = _agentic_dir(output_dir)
    if not root.exists():
        return None
    try:
        names = sorted((p.name for p in root.iterdir() if _RUN_ID_RE.match(p.name) and p.is_dir()),
                       reverse=True)
    except Exception as exc:
        raise RunningCycleUnknown(f"cannot list {root} ({exc})") from exc
    zombie_after = timedelta(seconds=LAUNCH_TIMEOUT_SECONDS + RUNNING_CYCLE_ZOMBIE_MARGIN_SECONDS)
    # Latest moment a cycle for a queue generated at the run id's time can still be live.
    run_id_horizon = zombie_after + timedelta(minutes=DEFAULT_STALE_AFTER_MINUTES)
    for name in names[:RUNNING_CYCLE_SCAN_MAX]:
        if name == exclude_run_id:
            continue
        path = root / name / CYCLE_FILENAME
        if not path.exists():
            continue
        state = _read_json(path)
        started = _parse_dt(state.get("started_at")) if isinstance(state, dict) else None
        if isinstance(state, dict) and state.get("status") != "running":
            continue
        if started is None:
            # Unreadable cycle.json, or running with no usable started_at.
            gen = _run_id_time(name)
            if gen is not None and now - gen > run_id_horizon:
                logger.warning("agentic_cycle: run %s has an unreadable or undated cycle.json older "
                               "than any live cycle; ignoring it for the gate", name)
                continue
            raise RunningCycleUnknown(f"cycle.json for run {name} is unreadable or has no started_at")
        if now - started > zombie_after:
            logger.warning("agentic_cycle: run %s still says running %.0f min after it started "
                           "(past the %d s launch timeout + %d s margin); treating it as a zombie "
                           "and not blocking on it (cycle.json left as it is)", name,
                           (now - started).total_seconds() / 60.0, LAUNCH_TIMEOUT_SECONDS,
                           RUNNING_CYCLE_ZOMBIE_MARGIN_SECONDS)
            continue
        return name
    return None


@dataclass
class QueueRead:
    """One read of the live queue: the exact bytes and what they parse to."""
    queue: Optional[Dict[str, Any]]
    raw: Optional[bytes]
    error: Optional[str]


def live_queue_path(output_dir: Optional[Any] = None) -> Path:
    return _output_dir(output_dir) / LIVE_QUEUE_FILENAME


def read_live_queue(output_dir: Optional[Any] = None) -> QueueRead:
    """Read ``OUTPUT_DIR/execution_queue.json`` once. Never raises.

    Missing → ``QueueRead(None, None, None)`` (the gate's ``queue_missing``);
    unreadable or not a JSON object → error ``queue_unreadable``.
    """
    path = live_queue_path(output_dir)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return QueueRead(None, None, None)
    except Exception:
        return QueueRead(None, None, SKIP_QUEUE_UNREADABLE)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return QueueRead(None, raw, SKIP_QUEUE_UNREADABLE)
    if not isinstance(data, dict):
        return QueueRead(None, raw, SKIP_QUEUE_UNREADABLE)
    return QueueRead(data, raw, None)


def _load_queue(output_dir: Optional[Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    r = read_live_queue(output_dir)
    return r.queue, r.error


def _active_dry_run(output_dir: Optional[Any], now: datetime) -> Optional[Dict[str, Any]]:
    """The live agentic dry-run marker, or None. Raises when it can't be told
    (the gate's caller turns that into a ``state_unavailable`` skip)."""
    from execution.agentic_dryrun import active_dry_run
    return active_dry_run(output_dir, now=now)


def evaluate_gate(output_dir: Optional[Any] = None, *, now: Optional[datetime] = None,
                  queue_read: Optional[QueueRead] = None) -> GateResult:
    """:func:`gate` fed from live state. Any failure reading state → skip.

    ``queue_read`` is a queue already read by the caller (``begin`` passes the
    read it then snapshots, so the gate and the snapshot see the same bytes).
    """
    now = now or _now()
    try:
        from settings import settings
        from execution.kill_switch import GlobalKillSwitch
        from shared.market_hours import is_us_market_open_now

        qr = queue_read if queue_read is not None else read_live_queue(output_dir)
        queue, q_err = qr.queue, qr.error
        existing = None
        rid = run_id_for_queue(queue) if queue is not None else None
        if rid is not None:
            existing = read_cycle(rid, output_dir)
        handled = handled_intent_keys(output_dir, now=now) if queue is not None else None
        # Raises RunningCycleUnknown when it can't be told → state_unavailable below.
        running = running_cycle_id(output_dir, now=now, exclude_run_id=rid)
        return gate(
            queue,
            now=now,
            settings_mode=settings.ROBINHOOD_EXECUTION_MODE,
            kill_switch_active=GlobalKillSwitch().is_active(),
            market_open=is_us_market_open_now(now),
            existing_cycle=existing,
            queue_error=q_err,
            handled=handled,
            dryrun_active=_active_dry_run(output_dir, now),
            running_run_id=running,
            rehearsals_today=rehearsals_today(output_dir, now=now),
        )
    except Exception as exc:
        logger.warning("agentic_cycle: gate state unavailable (%s); skipping", exc)
        return GateResult(False, SKIP_STATE_UNAVAILABLE)


# ---------------------------------------------------------------------------
# Single-flight lock
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def cycle_lock(output_dir: Optional[Any] = None) -> Iterator[bool]:
    """Non-blocking exclusive lock on ``agentic/cycle.lock``.

    Yields True when held, False when another process holds it or locking is
    unavailable (no ``fcntl``): fail closed, the caller must not run.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX
        yield False
        return
    path = _agentic_dir(output_dir) / LOCK_FILENAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.open("a+")
    except Exception as exc:
        logger.warning("agentic_cycle: cannot open lock file (%s)", exc)
        yield False
        return
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def lock_is_free(output_dir: Optional[Any] = None) -> bool:
    with cycle_lock(output_dir) as held:
        return held


# ---------------------------------------------------------------------------
# cycle.json
# ---------------------------------------------------------------------------

def cycle_path(run_id: str, output_dir: Optional[Any] = None) -> Path:
    return _agentic_dir(output_dir) / run_id / CYCLE_FILENAME


def read_cycle(run_id: str, output_dir: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    data = _read_json(cycle_path(run_id, output_dir))
    return data if isinstance(data, dict) else None


@contextlib.contextmanager
def _state_lock(run_id: str, output_dir: Optional[Any] = None,
                timeout: float = STATE_LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Exclusive lock on ``<run>/cycle.json.lock`` around a read-modify-write.

    Separate from :func:`cycle_lock` (which ``launch`` holds for the whole
    cycle). Waits up to ``timeout`` seconds, then raises ``TimeoutError``.
    Without ``fcntl`` (non-POSIX) it does not lock.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX
        yield
        return
    path = cycle_path(run_id, output_dir).with_name(CYCLE_FILENAME + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as fh:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"cycle.json for run {run_id} is locked by another writer")
                time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _new_stage_entry() -> Dict[str, Any]:
    return {"status": "pending", "started_at": None, "finished_at": None, "reason": None}


def _stage_entry(state: Dict[str, Any], stage: str) -> Dict[str, Any]:
    """``state['stages'][stage]``, created pending if absent (a cycle.json
    written before a stage existed must not crash the update)."""
    stages = state.setdefault("stages", {})
    if not isinstance(stages.get(stage), dict):
        stages[stage] = _new_stage_entry()
    return stages[stage]


class QueueSnapshotError(RuntimeError):
    """The run's queue snapshot could not be written or verified (the cycle must not start)."""


def queue_snapshot_path(run_id: str, output_dir: Optional[Any] = None) -> Path:
    return _agentic_dir(output_dir) / run_id / QUEUE_SNAPSHOT_FILENAME


def _sha256(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    """Unique temp file in the same folder, fsync, ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def snapshot_queue(run_id: str, raw: bytes, *, now: Optional[datetime] = None,
                   output_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Copy the queue bytes the gate evaluated into ``agentic/<run_id>/``.

    Atomic (temp + fsync + ``os.replace``), then read back and checked: the
    bytes' sha256, that they parse to a queue object, and that its
    ``generated_at`` maps to ``run_id``. Returns the ``queue_snapshot`` record
    for ``cycle.json``. Raises :class:`QueueSnapshotError` on any failure (the
    caller must not start the cycle).
    """
    path = queue_snapshot_path(run_id, output_dir)
    try:
        queue = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise QueueSnapshotError(f"queue bytes are not JSON ({exc})") from exc
    if not isinstance(queue, dict):
        raise QueueSnapshotError("queue is not a JSON object")
    if run_id_for_queue(queue) != run_id:
        raise QueueSnapshotError(f"queue generated_at {queue.get('generated_at')!r} is not run {run_id}")
    digest = _sha256(raw)
    try:
        _write_bytes_atomic(path, raw)
        back = path.read_bytes()
    except Exception as exc:
        raise QueueSnapshotError(f"could not write the queue snapshot {path} ({exc})") from exc
    if _sha256(back) != digest:
        raise QueueSnapshotError(f"queue snapshot {path} reads back different bytes")
    return {
        "path": str(path),
        "sha256": digest,
        "generated_at": queue.get("generated_at"),
        "source": str(live_queue_path(output_dir)),
        "captured_at": _iso(now or _now()),
    }


def load_queue_snapshot(run_id: str, output_dir: Optional[Any] = None,
                        state: Optional[Mapping[str, Any]] = None
                        ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The run's verified queue snapshot, or ``(None, reason)``. Never raises.

    Verified = ``cycle.json`` records a ``queue_snapshot``, the file's sha256
    matches it, and its ``generated_at`` is the cycle's ``queue_generated_at``.
    Reasons: ``no_cycle``, ``no_queue_snapshot`` (a cycle started before
    snapshots existed), ``snapshot_unreadable``, ``snapshot_modified``,
    ``snapshot_queue_mismatch``.
    """
    state = state if state is not None else read_cycle(run_id, output_dir)
    if not isinstance(state, Mapping):
        return None, "no_cycle"
    rec = state.get("queue_snapshot")
    if not isinstance(rec, Mapping) or not rec.get("sha256"):
        return None, "no_queue_snapshot"
    try:
        raw = queue_snapshot_path(run_id, output_dir).read_bytes()
        queue = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, "snapshot_unreadable"
    if _sha256(raw) != rec.get("sha256"):
        return None, "snapshot_modified"
    if not isinstance(queue, dict) or queue.get("generated_at") != state.get("queue_generated_at"):
        return None, "snapshot_queue_mismatch"
    return queue, None


def _kill_switch_for(output_dir: Optional[Any]) -> Any:
    """The global kill switch whose sentinel lives in ``output_dir`` (the
    canonical ``OUTPUT_DIR/KILL_SWITCH`` when ``output_dir`` is None)."""
    from execution.kill_switch import GlobalKillSwitch
    if output_dir is None:
        return GlobalKillSwitch()
    return GlobalKillSwitch(sentinel_file=_output_dir(output_dir) / "KILL_SWITCH")


def verify_queue(run_id: str, output_dir: Optional[Any] = None) -> Dict[str, Any]:
    """The Trader's last check before placing. Pure read; never raises.

    ``ok`` only when, in this order: the run's snapshot verifies
    (:func:`load_queue_snapshot`) and is not a dry-run queue; the global HARD
    kill switch is off (``kill_switch_active``; unreadable →
    ``kill_switch_unreadable``); ``settings.ROBINHOOD_EXECUTION_MODE`` still
    allows the cycle's mode (a ``live`` cycle needs ``live``, a ``review``
    cycle ``live`` or ``review``; otherwise ``settings_mode_downgraded``;
    unreadable → ``settings_unreadable``; a cycle with no known mode →
    ``cycle_mode_unknown``). The operator may stop trading after ``begin``,
    so these are re-read here, never taken from the gate.

    The live queue is read for information: the daemon rewriting it mid-cycle
    is expected and NOT a failure by itself (the snapshot is what the
    preflight checked and what is placed; the newer queue's new intents wait
    for the next cycle). A newer live queue that differs from the snapshot
    refuses (fail closed, whole queue) when: it says the platform is paused
    (``live_queue_kill_switch_active``); its mode is ``off``
    (``live_queue_mode_off``); its mode is stricter than the cycle's -- the
    gate's "stricter of the two modes wins" rule, so a ``live`` cycle under a
    ``review`` queue places nothing (``live_queue_mode_downgraded``); or any
    snapshot intent actionable in the snapshot's own mode has no counterpart
    in it with the same ``(SYMBOL, side)`` and action that is still
    actionable in the newer queue's mode (dropped, flipped BUY→SELL / RISK
    REDUCE, or now gate-blocked: ``live_queue_intent_superseded``, the
    offending pairs in ``superseded_intents``). ``client_order_id`` and
    sizes are not compared: the id embeds the queue's timestamp and the
    preflight sizes from live quotes. A live queue that is missing or
    unreadable is not a refusal (nothing newer is known).

    ``soft_halt_active`` is reported, never a refusal: SELLs stay allowed
    under a soft halt (BUY placement under it is denied by the Trader's
    PreToolUse guard). It is ``True`` when it can't be read.
    Output keys: ``ok``, ``run_id``, ``queue``, ``generated_at``, ``sha256``,
    ``reason``, ``live_queue``, ``cycle_mode``, ``settings_mode``,
    ``kill_switch_active``, ``soft_halt_active``, ``superseded_intents``.
    """
    out: Dict[str, Any] = {"ok": False, "run_id": run_id,
                           "queue": str(queue_snapshot_path(run_id, output_dir)),
                           "generated_at": None, "sha256": None, "reason": None, "live_queue": None,
                           "cycle_mode": None, "settings_mode": None, "kill_switch_active": None,
                           "soft_halt_active": True, "superseded_intents": None}
    try:
        out["soft_halt_active"] = bool(_kill_switch_for(output_dir).is_soft_halt_active())
    except Exception as exc:  # noqa: BLE001 -- can't tell → report it as on
        logger.warning("agentic_cycle: soft halt unreadable for verify-queue (%s); reporting it active", exc)
        out["soft_halt_active"] = True
    state = read_cycle(run_id, output_dir)
    queue, why = load_queue_snapshot(run_id, output_dir, state=state)
    if queue is None:
        out["reason"] = why
        return out
    out.update(generated_at=queue.get("generated_at"),
               sha256=(state or {}).get("queue_snapshot", {}).get("sha256"))
    try:
        from execution.dryrun_markers import placement_refusal
        refusal = placement_refusal(queue, out["queue"])
    except Exception as exc:  # noqa: BLE001 -- can't tell → refuse
        refusal = f"dry_run_guard_error: {exc}"
    if refusal:
        out["reason"] = f"dry_run_queue: {refusal}"
        return out
    try:
        kill = bool(_kill_switch_for(output_dir).is_active())
    except Exception as exc:  # noqa: BLE001 -- can't tell → refuse
        logger.warning("agentic_cycle: kill switch unreadable for verify-queue (%s); refusing", exc)
        out["reason"] = VERIFY_KILL_SWITCH_UNREADABLE
        return out
    out["kill_switch_active"] = kill
    if kill:
        out["reason"] = VERIFY_KILL_SWITCH_ACTIVE
        return out
    c_mode = str((state or {}).get("mode") or "").strip().lower()
    out["cycle_mode"] = c_mode or None
    if c_mode not in ("live", "review"):
        out["reason"] = VERIFY_CYCLE_MODE_UNKNOWN
        return out
    try:
        from settings import settings
        s_mode = str(settings.ROBINHOOD_EXECUTION_MODE or "").strip().lower()
    except Exception as exc:  # noqa: BLE001 -- can't tell → refuse
        logger.warning("agentic_cycle: settings unreadable for verify-queue (%s); refusing", exc)
        out["reason"] = VERIFY_SETTINGS_UNREADABLE
        return out
    out["settings_mode"] = s_mode
    allowed = ("live",) if c_mode == "live" else ("live", "review")
    if s_mode not in allowed:
        out["reason"] = VERIFY_SETTINGS_MODE_DOWNGRADED
        return out
    live = read_live_queue(output_dir)
    info: Dict[str, Any] = {"path": str(live_queue_path(output_dir)), "readable": live.queue is not None,
                            "generated_at": None, "same_as_snapshot": None}
    if live.queue is not None:
        info["generated_at"] = live.queue.get("generated_at")
        info["same_as_snapshot"] = live.raw is not None and _sha256(live.raw) == out["sha256"]
        if not info["same_as_snapshot"]:
            if live.queue.get("kill_switch_active"):
                out.update(live_queue=info, reason="live_queue_kill_switch_active")
                return out
            new_mode = str(live.queue.get("mode") or "off").strip().lower()
            if new_mode not in ("live", "review"):
                out.update(live_queue=info, reason="live_queue_mode_off")
                return out
            if c_mode == "live" and new_mode != "live":
                out.update(live_queue=info, reason=VERIFY_LIVE_QUEUE_MODE_DOWNGRADED)
                return out
            superseded = superseded_intents(queue, live.queue)
            if superseded:
                out.update(live_queue=info, reason=VERIFY_LIVE_QUEUE_INTENT_SUPERSEDED,
                           superseded_intents=superseded)
                return out
    out.update(ok=True, live_queue=info)
    return out


def _intent_action(intent: Mapping[str, Any]) -> str:
    return " ".join(str(intent.get("action") or "").strip().upper().split())


def superseded_intents(snapshot: Mapping[str, Any], newer: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Snapshot intents a newer queue no longer stands behind. Pure.

    Every snapshot intent actionable in the snapshot's own mode needs a
    counterpart in ``newer`` with the same ``(SYMBOL, side)`` and action that
    is actionable in ``newer``'s mode; each one without is returned as
    ``{"symbol", "side", "action", "why"}`` with ``why`` one of
    ``dropped`` (no intent for that symbol at all), ``flipped`` (the symbol
    is there with another side/action) or ``not_actionable`` (same side and
    action, but the daemon's gate no longer allows it). An empty list means
    the newer queue still backs every actionable snapshot intent.
    """
    s_mode = str(snapshot.get("mode") or "off").strip().lower()
    n_mode = str(newer.get("mode") or "off").strip().lower()
    newer_intents = [i for i in (newer.get("intents") or []) if isinstance(i, Mapping)]
    by_symbol: Dict[str, List[Mapping[str, Any]]] = {}
    for i in newer_intents:
        by_symbol.setdefault(_intent_key(i)[0], []).append(i)
    out: List[Dict[str, Any]] = []
    for intent in (snapshot.get("intents") or []):
        if not isinstance(intent, Mapping) or not _actionable(intent, s_mode):
            continue
        sym, side = _intent_key(intent)
        action = _intent_action(intent)
        same_symbol = by_symbol.get(sym, [])
        same = [i for i in same_symbol if _intent_key(i)[1] == side and _intent_action(i) == action]
        if any(_actionable(i, n_mode) for i in same):
            continue
        why = "not_actionable" if same else ("flipped" if same_symbol else "dropped")
        out.append({"symbol": sym, "side": side, "action": action or None, "why": why})
    return out


def start_cycle(gate_result: GateResult, queue: Mapping[str, Any], *, now: Optional[datetime] = None,
                output_dir: Optional[Any] = None, launched: bool = False,
                raw: Optional[bytes] = None) -> Dict[str, Any]:
    """Snapshot the queue into the run folder, then write ``cycle.json`` (running).

    ``raw`` is the exact bytes the gate evaluated (``begin`` passes them);
    without it the ``queue`` mapping is serialised. The snapshot is written
    first, so a running ``cycle.json`` never exists without one; a snapshot
    failure raises :class:`QueueSnapshotError` and no ``cycle.json`` is written.
    """
    now = now or _now()
    run_id = str(gate_result.run_id)
    if raw is None:
        raw = json.dumps(dict(queue), indent=2, sort_keys=True).encode("utf-8")
    snap = snapshot_queue(run_id, raw, now=now, output_dir=output_dir)
    if snap["generated_at"] != queue.get("generated_at"):
        raise QueueSnapshotError("queue snapshot does not match the queue the gate evaluated")
    state = {
        "run_id": gate_result.run_id,
        "queue_generated_at": snap["generated_at"],
        "queue_snapshot": snap,
        "mode": gate_result.mode,
        # Decided by the gate (never by an agent): the preflight CLI reads it
        # from here, and a rehearsal is only ever previewed.
        "rehearsal": bool(gate_result.rehearsal and gate_result.mode == "review"),
        "launched_by": "timer" if launched else "manual",
        "status": "running",
        "started_at": _iso(now),
        "finished_at": None,
        "failed_stage": None,
        "reason": None,
        "stages": {s: _new_stage_entry() for s in STAGES},
    }
    with _state_lock(str(gate_result.run_id), output_dir):
        _write_json_atomic(cycle_path(str(gate_result.run_id), output_dir), state)
    return state


def record_stage(run_id: str, stage: str, status: str, *, reason: Optional[str] = None,
                 now: Optional[datetime] = None, output_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Mark ``stage`` as ``started`` or ``completed``.

    A stage may start only once its prerequisites (:data:`STAGE_PREREQS`) have
    completed: ``risk`` first, then ``scout`` and ``analyst`` in either order
    or at the same time, then ``trader``. Concurrent calls are serialised by
    a per-run file lock, so neither update is lost.
    """
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}; expected one of {STAGES}")
    if status not in ("started", "completed"):
        raise ValueError("status must be 'started' or 'completed' (use fail for failures)")
    with _state_lock(run_id, output_dir):
        state = read_cycle(run_id, output_dir)
        if state is None:
            raise ValueError(f"no cycle.json for run {run_id}")
        if state.get("status") != "running":
            raise ValueError(f"cycle {run_id} is {state.get('status')}, not running")
        for earlier in STAGE_PREREQS[stage]:
            if _stage_entry(state, earlier).get("status") != "completed":
                raise ValueError(f"stage {stage!r} cannot start before {earlier!r} completed")
        entry = _stage_entry(state, stage)
        if entry.get("status") in ("completed", "skipped", "failed"):
            raise ValueError(f"stage {stage!r} is already {entry.get('status')}")
        now = now or _now()
        if status == "started":
            entry.update(status="running", started_at=_iso(now))
        else:
            entry.update(status="completed", finished_at=_iso(now), reason=reason)
        _write_json_atomic(cycle_path(run_id, output_dir), state)
    return state


def _current_stage(state: Mapping[str, Any]) -> str:
    """The stage a failure belongs to: the first one running, else the first
    one not done yet, else ``finish``."""
    stages = state.get("stages", {}) if isinstance(state.get("stages"), Mapping) else {}
    for s in STAGES:
        if (stages.get(s) or {}).get("status") == "running":
            return s
    for s in STAGES:
        if (stages.get(s) or {}).get("status") not in _STAGE_DONE:
            return s
    return "finish"


def preflight_passed(run_id: str, output_dir: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """What this run's preflight passed, read from files only, or None.

    ``{"n_passed", "passed_client_order_ids", "symbols", "run_blockers"}``,
    plus ``"rehearsal": True`` for a rehearsal cycle. None when ``cycle.json``
    or ``preflight.json`` is missing/unreadable or the preflight is for another
    queue (fail closed: unknown is not "zero").

    Burn-in rehearsal (``cycle.json`` says ``rehearsal: true``): the listed
    intents are the preflight's ``rehearsal_selected`` ones, which the Scout,
    Analyst and Trader cover exactly as passed ones, except that the Trader
    only previews them. Their verdicts' own ``passed`` stays False, so nothing
    downstream that gates placement on ``passed`` ever sees them. A
    rehearsal cycle whose preflight is not a rehearsal report (or the other way
    round) lists nothing (fail closed).
    """
    state = read_cycle(run_id, output_dir)
    pf = _read_json(_agentic_dir(output_dir) / run_id / PREFLIGHT_FILENAME)
    if state is None or not isinstance(pf, dict) or not isinstance(pf.get("verdicts"), list):
        return None
    if pf.get("queue_generated_at") != state.get("queue_generated_at"):
        return None
    rehearsal = state.get("rehearsal") is True
    if rehearsal != (pf.get("rehearsal") is True):
        logger.warning("agentic_cycle: run %s cycle.json rehearsal=%s but preflight.json rehearsal=%s; "
                       "covering nothing", run_id, rehearsal, pf.get("rehearsal"))
        covered: List[Mapping[str, Any]] = []
    else:
        covered = covered_verdicts(pf)
    out: Dict[str, Any] = {
        "n_passed": len(covered),
        "passed_client_order_ids": sorted(str(v.get("client_order_id")) for v in covered),
        "symbols": sorted({str(v.get("symbol") or "").upper() for v in covered if v.get("symbol")}),
        "run_blockers": list(pf.get("run_blockers") or []),
    }
    if rehearsal:
        out["rehearsal"] = True   # only a rehearsal adds the key (normal output unchanged)
    return out


def finish_cycle(run_id: str, *, now: Optional[datetime] = None,
                 output_dir: Optional[Any] = None, nothing_passed: bool = False) -> Dict[str, Any]:
    """Mark the cycle completed.

    Normally every stage must have completed. With ``nothing_passed`` the
    cycle may end right after ``risk``: this run's ``preflight.json`` must
    exist, be for this queue and pass zero intents (checked here, from the
    file, not taken on the coordinator's word); every stage not yet done is
    then recorded ``skipped`` with reason ``nothing_passed``.
    """
    with _state_lock(run_id, output_dir):
        state = read_cycle(run_id, output_dir)
        if state is None:
            raise ValueError(f"no cycle.json for run {run_id}")
        if state.get("status") != "running":
            raise ValueError(f"cycle {run_id} is {state.get('status')}, not running")
        now = now or _now()
        if nothing_passed:
            if _stage_entry(state, "risk").get("status") != "completed":
                raise ValueError("cannot finish with nothing passed: the risk stage has not completed")
            facts = preflight_passed(run_id, output_dir)
            if facts is None:
                raise ValueError("cannot finish with nothing passed: no readable preflight for this queue")
            if facts["n_passed"]:
                raise ValueError(f"cannot finish with nothing passed: the preflight passed "
                                 f"{facts['n_passed']} intent(s)")
            for s in STAGES:
                entry = _stage_entry(state, s)
                if entry.get("status") not in _STAGE_DONE:
                    entry.update(status="skipped", finished_at=_iso(now), reason=REASON_NOTHING_PASSED)
        missing = [s for s in STAGES if _stage_entry(state, s).get("status") not in _STAGE_DONE]
        if missing:
            raise ValueError(f"cannot finish: stages not completed: {missing}")
        state.update(status="completed", finished_at=_iso(now))
        if nothing_passed:
            state["reason"] = REASON_NOTHING_PASSED
        _write_json_atomic(cycle_path(run_id, output_dir), state)
    record = {"run_id": run_id, "status": "completed", "mode": state.get("mode"),
              "finished_at": state["finished_at"]}
    if nothing_passed:
        record["reason"] = REASON_NOTHING_PASSED
    if state.get("rehearsal") is True:
        record["rehearsal"] = True
    _append_log(output_dir, record)
    return state


def fail_cycle(run_id: Optional[str], stage: Optional[str], reason: str, *,
               now: Optional[datetime] = None, output_dir: Optional[Any] = None,
               notify: bool = True,
               notifier: Optional[Callable[..., bool]] = None) -> Dict[str, Any]:
    """Mark the cycle failed (creating ``cycle.json`` if needed), log it, push once.

    Only a ``running`` cycle, or a run with no readable ``cycle.json`` yet
    (``begin``/``launch`` failures), is transitioned. A cycle already
    ``completed`` or ``failed`` is left exactly as it is: no rewrite, no
    ``cycles.jsonl`` line, no push (a warning is logged and the existing state
    returned), so a late error (e.g. a second ``finish``) can never demote a
    finished cycle or send a false "stopped" alert.

    Never raises: a failure path that crashed would hide the failure.
    """
    now = now or _now()
    state: Dict[str, Any] = {}
    final = False  # the cycle already ended: leave it alone

    def _record() -> None:
        nonlocal state, stage, final
        if run_id:
            state = read_cycle(run_id, output_dir) or {}
        if state.get("status") in ("completed", "failed"):
            final = True
            return
        stage = stage or (_current_stage(state) if state else "launch")
        if stage in STAGES and isinstance(state.get("stages"), dict):
            _stage_entry(state, stage).update(status="failed", finished_at=_iso(now), reason=reason)
        state.update(run_id=run_id, status="failed", failed_stage=stage, reason=reason,
                     finished_at=_iso(now))
        state.setdefault("started_at", _iso(now))
        if run_id:
            _write_json_atomic(cycle_path(run_id, output_dir), state)

    try:
        try:
            if run_id:
                with _state_lock(run_id, output_dir):
                    _record()
            else:
                _record()
        except TimeoutError as exc:
            # Recording the failure matters more than the lock: write anyway.
            logger.warning("agentic_cycle: %s; recording the failure without the lock", exc)
            _record()
        if not final:
            rec = {"run_id": run_id, "status": "failed", "failed_stage": stage,
                   "reason": reason, "finished_at": state["finished_at"]}
            if state.get("rehearsal") is True:
                rec["rehearsal"] = True
            _append_log(output_dir, rec)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("agentic_cycle: could not record failure (%s)", exc)
    if final:
        logger.warning("agentic_cycle: not failing run %s (%s): the cycle is already %s; "
                       "left unchanged, no alert sent", run_id, reason, state.get("status"))
        return state
    if notify:
        try:
            send = notifier or _default_notifier()
            send(
                "Agentic cycle stopped",
                f"Stage '{state.get('failed_stage') or stage}' failed: {reason}. "
                f"No further orders were sent this cycle (run {run_id or 'unknown'}).",
                priority="high",
            )
        except Exception as exc:
            logger.warning("agentic_cycle: failure push not sent (%s)", exc)
    return state


def latest_cycle(output_dir: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """The most recent run folder's ``cycle.json`` (run ids sort by time), or None."""
    root = _agentic_dir(output_dir)
    try:
        runs = sorted((p for p in root.iterdir() if p.is_dir() and (p / CYCLE_FILENAME).exists()),
                      key=lambda p: p.name, reverse=True)
    except Exception:
        return None
    for p in runs:
        data = _read_json(p / CYCLE_FILENAME)
        if isinstance(data, dict):
            return data
    return None


# ---------------------------------------------------------------------------
# Summary push (built from files only)
# ---------------------------------------------------------------------------

def _default_notifier() -> Callable[..., bool]:
    from alerting import notify
    return notify


def _fmt_qty(q: Any) -> str:
    try:
        f = float(q)
    except (TypeError, ValueError):
        return "?"
    return f"{f:g}"


def _trim(text: str, limit: int = NTFY_MAX_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _clip(text: str, limit: Optional[int]) -> str:
    if limit is None or len(text) <= limit:
        return text
    if limit <= 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def _flags_of(t: Any) -> List[str]:
    """The Analyst's flags on a thesis: short strings only, at most five."""
    raw = t.get("flags") if isinstance(t, Mapping) else None
    if not isinstance(raw, list):
        return []
    out = [str(f).strip()[:_FLAG_MAX_CHARS] for f in raw if isinstance(f, (str, int, float)) and str(f).strip()]
    return out[:_FLAGS_MAX]


_FLAG_MAX_CHARS = 40
_FLAGS_MAX = 5
# Thesis/invalidation length caps tried in turn until the push fits; the
# per-order warnings (flags, earnings) and the veto/pending lists are never
# shortened before the theses are.
_THESIS_CAPS: Tuple[Optional[int], ...] = (None, 160, 100, 60, 30, 0)


def build_summary(
    *,
    mode: str,
    preflight: Optional[Mapping[str, Any]],
    placed_records: Sequence[Mapping[str, Any]],
    valid_theses: Mapping[str, Mapping[str, Any]],
    stale_pending: Sequence[Mapping[str, Any]] = (),
    earnings: Optional[Mapping[str, Any]] = None,
    not_sent_notes: Optional[Mapping[str, str]] = None,
    rehearsal: bool = False,
) -> Tuple[str, str]:
    """``(title, body)`` for the end-of-cycle push. Pure.

    Every number comes from ``preflight`` (qty, limit price), the placed
    records or the research file's ``next_earnings`` date (``earnings``:
    ``{SYMBOL: "YYYY-MM-DD"}``, validated entries only); every thesis,
    invalidation and flag list is from a thesis the validator accepted. An
    order without a valid thesis says "thesis unavailable". In live mode a
    preflight-passed order the Trader did not send is listed too, with the
    Trader's skip note when ``not_sent_notes`` has one, so it never vanishes
    from the push. Nothing here is model prose the validator did not see.

    To fit ntfy's limit the theses and invalidations are shortened first;
    only if that is not enough is the tail cut.

    A burn-in rehearsal (``rehearsal=True``, review mode only) lists the
    preflight's ``rehearsal_selected`` orders as previewed, each tagged
    "rehearsal, not placed", under a title that says the regime gate blocked
    them; every other verdict is listed as vetoed.
    """
    rehearsal = bool(rehearsal) and mode != "live"
    verdicts = [v for v in (preflight or {}).get("verdicts") or [] if isinstance(v, Mapping)]
    by_coid = {str(v.get("client_order_id")): v for v in verdicts}
    blockers = list((preflight or {}).get("run_blockers") or [])
    earnings = earnings or {}
    not_sent_notes = not_sent_notes or {}

    def order_line(sym: str, side: str, qty: Any, coid: str, cap: Optional[int]) -> str:
        v = by_coid.get(coid) or {}
        limit = v.get("limit_price")
        price = f", limit ${float(limit):.2f}" if isinstance(limit, (int, float)) and not isinstance(limit, bool) else ""
        t = valid_theses.get(coid)
        thesis = str(t.get("thesis") or "").strip() if isinstance(t, Mapping) else ""
        invalid = str(t.get("invalidation") or "").strip() if isinstance(t, Mapping) else ""
        if not thesis:
            text = "thesis unavailable"
        elif cap == 0:
            text = "thesis omitted for length"
        else:
            text = _clip(thesis, cap)
        parts = [f"{side.upper()} {_fmt_qty(qty)} {sym}{price}: {text}"]
        if thesis and invalid and cap != 0:
            parts.append(f"Invalid if: {_clip(invalid, cap)}")
        flags = _flags_of(t)
        if flags:
            parts.append("Flags: " + ", ".join(flags))
        ne = earnings.get(sym.upper())
        if ne:
            parts.append(f"Next earnings {ne}")
        return " | ".join(parts)

    passed = [v for v in verdicts if v.get("passed")]
    # The orders the cycle worked on: passed ones, or a rehearsal's selected ones.
    covered = ([v for v in verdicts if v.get("rehearsal_selected") is True] if rehearsal else passed)
    covered_ids = {id(v) for v in covered}
    placed_coids = {str(r.get("client_order_id") or "") for r in placed_records}
    if mode == "live":
        n = len(placed_records)
        title = (f"{n} trade{'s' if n != 1 else ''} awaiting your approval in Robinhood"
                 if n else "Agentic cycle: no orders sent")
    elif rehearsal:
        title = (f"Rehearsal: {len(covered)} previewed (blocked by the regime gate), "
                 f"{len(verdicts) - len(covered)} vetoed")
    else:
        title = f"Review run: {len(passed)} would pass, {len(verdicts) - len(passed)} vetoed"

    def render(cap: Optional[int]) -> str:
        lines: List[str] = []
        if preflight is None:
            lines.append("No preflight for this queue, so nothing was checked against the account.")
        if blockers:
            lines.append("Blocked for the whole cycle: " + ", ".join(blockers) + ".")
        if mode == "live":
            for r in placed_records:
                lines.append(order_line(str(r.get("symbol") or "?"), str(r.get("side") or "?"),
                                        r.get("qty"), str(r.get("client_order_id") or ""), cap))
            not_sent = [v for v in passed if str(v.get("client_order_id") or "") not in placed_coids]
            for v in not_sent:
                coid = str(v.get("client_order_id") or "")
                note = not_sent_notes.get(coid)
                lines.append(f"Passed but not sent: {str(v.get('side') or '?').upper()} {_fmt_qty(v.get('qty'))} "
                             f"{v.get('symbol') or '?'} ({note or 'no send recorded by the Trader'}).")
        elif rehearsal:
            for v in covered:
                lines.append("Previewed (rehearsal, not placed) "
                             + order_line(str(v.get("symbol") or "?"), str(v.get("side") or "?"),
                                          v.get("qty"), str(v.get("client_order_id") or ""), cap))
        else:
            for v in passed:
                lines.append("Would send " + order_line(str(v.get("symbol") or "?"), str(v.get("side") or "?"),
                                                        v.get("qty"), str(v.get("client_order_id") or ""), cap))
        vetoed = [v for v in verdicts if id(v) not in covered_ids] if rehearsal else \
            [v for v in verdicts if not v.get("passed")]
        if vetoed:
            lines.append("Vetoed: " + "; ".join(
                f"{v.get('symbol')} {str(v.get('side') or '').upper()} "
                f"({', '.join(v.get('reasons') or []) or 'no reason recorded'})"
                for v in vetoed) + ".")
        for p in stale_pending:
            lines.append(f"Still pending from earlier: {p.get('side', '?')} {p.get('symbol', '?')}. "
                         "It is no longer in the queue; decline it in the Robinhood app if you don't want it.")
        return "\n".join(lines) or "Nothing to report."

    body = render(None)
    for cap in _THESIS_CAPS[1:]:
        if len(body) <= NTFY_MAX_CHARS:
            break
        body = render(cap)
    return title, _trim(body)


def _skip_notes(output_dir: Optional[Any], verdicts: Sequence[Mapping[str, Any]],
                since: Optional[datetime]) -> Dict[str, str]:
    """``{client_order_id: note}`` from this cycle's ``skipped`` receipts.

    Receipts carry no client_order_id, so a passed verdict is matched on
    symbol + side, newest receipt since the cycle started. Never raises.
    """
    try:
        from execution.receipts_store import read_receipts
        receipts = read_receipts(output_dir)
    except Exception as exc:
        logger.warning("agentic_cycle: receipts unavailable for summary (%s)", exc)
        return {}
    latest: Dict[Tuple[str, str], str] = {}
    for r in receipts:
        if not isinstance(r, Mapping) or str(r.get("action") or "").lower() != "skipped":
            continue
        ts = _parse_dt(r.get("ts"))
        if since is not None and (ts is None or ts < since):
            continue
        note = str(r.get("note") or "").strip()[:120]
        latest[(str(r.get("symbol") or "").upper(), str(r.get("side") or "").lower())] = (
            f"skipped: {note}" if note else "skipped")
    out: Dict[str, str] = {}
    for v in verdicts:
        key = (str(v.get("symbol") or "").upper(), str(v.get("side") or "").lower())
        if key in latest:
            out[str(v.get("client_order_id") or "")] = latest[key]
    return out


def summary_for_run(run_id: str, output_dir: Optional[Any] = None) -> Tuple[str, str, Dict[str, Any]]:
    """Load the files for ``run_id`` and build the push. Returns (title, body, facts)."""
    from execution.agentic_research import earnings_dates_from_research, load_run_artifacts
    from execution.receipts_store import latest_approval_states, read_placed_ledger

    state = read_cycle(run_id, output_dir) or {}
    mode = str(state.get("mode") or "review")
    # The run's own queue snapshot; only a cycle started before snapshots
    # existed falls back to the live queue (and only while it is still this
    # run's queue).
    if state.get("queue_snapshot"):
        queue, snap_err = load_queue_snapshot(run_id, output_dir, state=state)
        if snap_err:
            logger.warning("agentic_cycle: queue snapshot for run %s unusable (%s)", run_id, snap_err)
    else:
        queue, _ = _load_queue(output_dir)
    same_queue = queue is not None and run_id_for_queue(queue) == run_id
    preflight = _read_json(_agentic_dir(output_dir) / run_id / PREFLIGHT_FILENAME)
    if not isinstance(preflight, dict) or (
            same_queue and preflight.get("queue_generated_at") != queue.get("generated_at")):
        preflight = None

    valid: Dict[str, Mapping[str, Any]] = {}
    earnings: Dict[str, str] = {}
    coids: Set[str] = set()
    if same_queue:
        coids = {str(i.get("client_order_id")) for i in queue.get("intents") or [] if isinstance(i, Mapping)}
        try:
            art = load_run_artifacts(queue, _output_dir(output_dir), preflight=preflight)
            doc = (art.get("theses") or {}).get("theses") or {}
            valid = {c: doc[c] for c in art.get("valid_thesis_ids") or [] if c in doc}
            ok_syms = set(art.get("valid_research_symbols") or [])
            earnings = {sym: d.isoformat() for sym, d in earnings_dates_from_research(art.get("research")).items()
                        if d is not None and sym in ok_syms}
        except Exception as exc:
            logger.warning("agentic_cycle: theses/research unavailable for summary (%s)", exc)
    elif preflight is not None:
        coids = {str(v.get("client_order_id")) for v in preflight.get("verdicts") or []}

    placed = [r for r in read_placed_ledger(output_dir)
              if str(r.get("client_order_id") or "") in coids and coids]

    queue_keys = set()
    if queue is not None:
        queue_keys = {(str(i.get("symbol") or "").upper(), str(i.get("side") or "").lower())
                      for i in queue.get("intents") or [] if isinstance(i, Mapping)}
    stale = [rec for rec in latest_approval_states(output_dir).values()
             if rec.get("state") == "pending"
             and (str(rec.get("symbol") or "").upper(), str(rec.get("side") or "").lower()) not in queue_keys]

    notes: Dict[str, str] = {}
    n_not_sent = 0
    if mode == "live" and preflight is not None:
        placed_coids = {str(r.get("client_order_id") or "") for r in placed}
        not_sent = [v for v in preflight.get("verdicts") or [] if isinstance(v, Mapping)
                    and v.get("passed") and str(v.get("client_order_id") or "") not in placed_coids]
        n_not_sent = len(not_sent)
        if not_sent:
            notes = _skip_notes(output_dir, not_sent, _parse_dt(state.get("started_at")))

    rehearsal = state.get("rehearsal") is True
    title, body = build_summary(mode=mode, preflight=preflight, placed_records=placed,
                                valid_theses=valid, stale_pending=stale, earnings=earnings,
                                not_sent_notes=notes, rehearsal=rehearsal)
    facts = {"run_id": run_id, "mode": mode, "rehearsal": rehearsal, "n_placed": len(placed),
             "has_preflight": preflight is not None, "n_valid_theses": len(valid),
             "valid_thesis_ids": sorted(valid), "n_stale_pending": len(stale),
             "n_passed_not_sent": n_not_sent}
    return title, body, facts


def record_summary(run_id: str, title: str, body: str, facts: Mapping[str, Any],
                   output_dir: Optional[Any] = None) -> None:
    """Keep the push text and the validated thesis ids in ``cycle.json``.

    The webapp's pending-approvals card quotes a thesis only when its id is in
    ``valid_thesis_ids`` here, so it never re-validates against a queue that
    has since been replaced. Never raises.
    """
    try:
        with _state_lock(run_id, output_dir):
            state = read_cycle(run_id, output_dir)
            if state is None:
                return
            state["summary"] = {"title": title, "body": body}
            state["valid_thesis_ids"] = list(facts.get("valid_thesis_ids") or [])
            _write_json_atomic(cycle_path(run_id, output_dir), state)
    except Exception as exc:
        logger.warning("agentic_cycle: could not record summary (%s)", exc)


# ---------------------------------------------------------------------------
# Tool allowlist (parsed from the agent definitions, never hand-copied)
# ---------------------------------------------------------------------------

_TOOLS_LINE = re.compile(r"^tools:\s*(.+)$", re.MULTILINE)


def agent_tools(agent_name: str, agents_dir: Path = AGENTS_DIR) -> List[str]:
    text = (agents_dir / f"{agent_name}.md").read_text(encoding="utf-8")
    front = text.split("---", 2)[1] if text.startswith("---") else ""
    m = _TOOLS_LINE.search(front)
    if not m:
        raise ValueError(f"{agent_name}.md has no tools: line")
    return [t.strip() for t in m.group(1).split(",") if t.strip()]


def allowed_tools(agents_dir: Path = AGENTS_DIR) -> List[str]:
    tools = set(COORDINATOR_TOOLS)
    for name in STAGE_AGENTS.values():
        tools.update(agent_tools(name, agents_dir))
    return sorted(tools)


# ---------------------------------------------------------------------------
# Launcher (what the launchd timer runs)
# ---------------------------------------------------------------------------

def _output_tail(proc: Any, limit: int = 500) -> str:
    """Last ``limit`` characters of a finished (or timed-out) subprocess's
    stdout + stderr, stripped. ``""`` when nothing was captured. Never raises.

    The launchers run ``claude -p`` with ``capture_output=True``, so without
    this an error like "Failed to authenticate: OAuth session expired" is
    swallowed and the alert can only say "exited with code 1".
    """
    parts: List[str] = []
    for attr in ("stdout", "stderr"):
        val = getattr(proc, attr, None)
        if isinstance(val, bytes):
            val = val.decode("utf-8", errors="replace")
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    return "\n".join(parts)[-limit:].strip()


def _last_line(text: str, limit: int = 300) -> str:
    """The last non-empty line of ``text``, trimmed to ``limit`` characters."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:limit] if lines else ""


def _said(proc: Any, limit: int = 300) -> str:
    """What ``claude`` itself last said: the last line of stdout (its final
    message, or an error like "Failed to authenticate"), falling back to
    stderr only when stdout is empty. stderr is mostly library warnings
    (e.g. the MCP SDK's), which would otherwise bury the real message."""
    for attr in ("stdout", "stderr"):
        val = getattr(proc, attr, None)
        if isinstance(val, bytes):
            val = val.decode("utf-8", errors="replace")
        line = _last_line(val if isinstance(val, str) else "", limit)
        if line:
            return line
    return ""


def _cycle_started_since(output_dir: Optional[Any], since: datetime, *, slack_s: float = 5.0,
                         max_scan: int = 10) -> Optional[Tuple[str, Dict[str, Any]]]:
    """The newest timer-launched ``cycle.json`` started at/after ``since``. Never raises."""
    try:
        root = _agentic_dir(output_dir)
        names = sorted((p.name for p in root.iterdir() if _RUN_ID_RE.match(p.name)), reverse=True)
    except Exception:
        return None
    for name in names[:max_scan]:
        state = read_cycle(name, output_dir)
        if not state or state.get("launched_by") != "timer":
            continue
        started = _parse_dt(state.get("started_at"))
        if started is not None and (started - since).total_seconds() >= -slack_s:
            return name, state
    return None


def launch(*, output_dir: Optional[Any] = None, now: Optional[datetime] = None,
           runner: Callable[..., Any] = subprocess.run, claude_bin: str = "claude",
           notifier: Optional[Callable[..., bool]] = None) -> int:
    """Lock, gate, run the coordinator headless with a hard timeout. Never raises."""
    with cycle_lock(output_dir) as held:
        if not held:
            print(json.dumps({"run": False, "reason": SKIP_IN_PROGRESS}))
            return EXIT_SKIP
        g = evaluate_gate(output_dir, now=now)
        if not g.run:
            print(json.dumps(g.to_dict()))
            return EXIT_SKIP
        try:
            tools = allowed_tools()
        except Exception as exc:
            fail_cycle(g.run_id, "launch", f"agent definitions unreadable: {exc}",
                       output_dir=output_dir, notifier=notifier)
            return EXIT_ERROR
        cmd = [claude_bin, "-p", "/rh-agentic-cycle --launched", "--allowedTools", ",".join(tools),
               "--model", COORDINATOR_MODEL]
        launch_started = _now()
        reason: Optional[str] = None
        proc: Any = None
        try:
            # Marks the session as unattended for the order guard, which then
            # denies order tools whenever no cycle of it is running.
            proc = runner(cmd, cwd=str(REPO_ROOT), timeout=LAUNCH_TIMEOUT_SECONDS,
                          capture_output=True, text=True, env={**os.environ, LAUNCHED_ENV: "1"})
            if getattr(proc, "returncode", 1) != 0:
                reason = f"coordinator exited with code {getattr(proc, 'returncode', '?')}"
                said = _said(proc)
                if said:
                    reason = f"{reason}: {said}"
        except subprocess.TimeoutExpired as exc:
            reason = f"timed out after {LAUNCH_TIMEOUT_SECONDS} s"
            said = _said(exc)
            if said:
                reason = f"{reason}: {said}"
        except FileNotFoundError:
            reason = f"'{claude_bin}' CLI not found on PATH"
        except Exception as exc:
            reason = f"launch error: {exc}"

        state = read_cycle(str(g.run_id), output_dir)
        if state is None:
            # The daemon may have rewritten the queue between this gate and the
            # coordinator's `begin`, which then started the NEWER queue's run.
            # This launch holds the lock, so a timer-started cycle begun since
            # it started is ours: track that one.
            other = _cycle_started_since(output_dir, launch_started)
            if other is not None:
                logger.info("agentic_cycle: gate saw run %s, coordinator started run %s", g.run_id, other[0])
                g = GateResult(True, None, run_id=other[0], mode=g.mode, n_actionable=g.n_actionable)
                state = other[1]
        if state is None:
            if reason:  # it never got as far as starting the cycle
                fail_cycle(g.run_id, "launch", reason, output_dir=output_dir, notifier=notifier)
                return EXIT_ERROR
            # claude exited 0 without a cycle.json. Legitimate only if the
            # coordinator's own `begin` gate skipped because state changed in
            # between; re-gate to tell that apart from a coordinator that
            # never started the cycle (which must alert, not stay silent).
            g2 = evaluate_gate(output_dir, now=now)
            if g2.run:
                said = _said(proc) if proc is not None else ""
                why = "coordinator exited without starting the cycle although the gate still allows it"
                if said:
                    why = f"{why}: {said}"
                logger.warning("agentic_cycle: %s (run %s)", why, g.run_id)
                fail_cycle(g.run_id, "launch", why, output_dir=output_dir, notifier=notifier)
                return EXIT_ERROR
            logger.info("agentic_cycle: coordinator skipped run %s; gate now says %s", g.run_id, g2.reason)
            print(json.dumps(g2.to_dict()))
            return EXIT_SKIP
        if state.get("status") == "running":
            fail_cycle(g.run_id, None, reason or "coordinator ended without finishing the cycle",
                       output_dir=output_dir, notifier=notifier)
            return EXIT_ERROR
        return EXIT_RUN if state.get("status") == "completed" else EXIT_ERROR


# ---------------------------------------------------------------------------
# CLI (called by the coordinator command)
# ---------------------------------------------------------------------------

def _abandon_start(run_id: str, output_dir: Optional[Any]) -> None:
    """Undo a :func:`start_cycle` nothing has run under yet (dry-run race)."""
    run_dir = _agentic_dir(output_dir) / run_id
    for name in (CYCLE_FILENAME, QUEUE_SNAPSHOT_FILENAME, CYCLE_FILENAME + ".lock"):
        with contextlib.suppress(OSError):
            (run_dir / name).unlink()
    with contextlib.suppress(OSError):
        run_dir.rmdir()  # only when empty: never removes anything else


def _cmd_begin(args: argparse.Namespace) -> int:
    # A manual begin HOLDS cycle.lock (non-blocking) around gate + start, so two
    # manual begins, or a manual begin and a timer `launch`, serialise; once it
    # returns, the running cycle.json is what every later gate sees
    # (cycle_in_progress). `begin --launched` runs as a CHILD of `launch`, which
    # already holds the flock on the same file for the whole cycle: flock is per
    # open file description, so the child's own attempt would fail. It must not
    # take the lock.
    lock = contextlib.nullcontext(True) if args.launched else cycle_lock(args.output_dir)
    with lock as held:
        if not held:
            print(json.dumps({"run": False, "reason": SKIP_IN_PROGRESS}))
            return EXIT_SKIP
        return _begin_locked(args)


def _begin_locked(args: argparse.Namespace) -> int:
    # ONE read of the live queue: the gate decides on these bytes and the
    # snapshot is these bytes, so a daemon rewrite in between cannot split them.
    qr = read_live_queue(args.output_dir)
    g = evaluate_gate(args.output_dir, queue_read=qr)
    if not g.run:
        print(json.dumps(g.to_dict()))
        return EXIT_SKIP
    run_id = str(g.run_id)
    try:
        start_cycle(g, qr.queue or {}, output_dir=args.output_dir, launched=args.launched, raw=qr.raw)
    except (QueueSnapshotError, OSError, TimeoutError) as exc:
        reason = f"queue snapshot not written, cycle not started: {exc}"
        fail_cycle(run_id, STAGE_BEGIN, reason, output_dir=args.output_dir)
        print(json.dumps({"run": False, "run_id": run_id, "error": reason}))
        return EXIT_ERROR
    # Set-then-check against a dry run starting at the same moment: the dry run
    # writes its marker and then looks for a running cycle; this side writes
    # cycle.json and then looks for a marker. At least one side sees the other.
    try:
        dry = _active_dry_run(args.output_dir, _now())
    except Exception as exc:  # noqa: BLE001 -- can't tell → back out (fail closed)
        dry = {"dryrun_id": None, "error": str(exc)}
    if dry is not None:
        _abandon_start(run_id, args.output_dir)
        g = GateResult(False, SKIP_DRYRUN_ACTIVE, run_id=run_id, mode=g.mode, n_actionable=g.n_actionable,
                       dryrun_id=dry.get("dryrun_id"))
        print(json.dumps(g.to_dict()))
        return EXIT_SKIP
    out = g.to_dict()
    out["queue"] = str(queue_snapshot_path(run_id, args.output_dir))
    print(json.dumps(out))
    return EXIT_RUN


def _cmd_verify_queue(args: argparse.Namespace) -> int:
    res = verify_queue(args.run_id, args.output_dir)
    print(json.dumps(res, indent=2, sort_keys=True))
    return EXIT_RUN if res["ok"] else EXIT_ERROR


def _cmd_stage(args: argparse.Namespace) -> int:
    try:
        record_stage(args.run_id, args.stage, args.status, reason=args.reason, output_dir=args.output_dir)
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return EXIT_ERROR
    print(json.dumps({"run_id": args.run_id, "stage": args.stage, "status": args.status}))
    return EXIT_RUN


def _cmd_fail(args: argparse.Namespace) -> int:
    state = fail_cycle(args.run_id, args.stage, args.reason, output_dir=args.output_dir)
    print(json.dumps({"run_id": args.run_id, "status": state.get("status"),
                      "failed_stage": state.get("failed_stage")}))
    return EXIT_RUN


def _cmd_finish(args: argparse.Namespace) -> int:
    try:
        finish_cycle(args.run_id, output_dir=args.output_dir, nothing_passed=args.nothing_passed)
    except (ValueError, OSError) as exc:
        state = read_cycle(args.run_id, args.output_dir) or {}
        status = state.get("status")
        if status in ("completed", "failed"):
            # e.g. a second `finish`: report it, never demote the ended cycle.
            print(json.dumps({"error": str(exc), "status": status}))
            return EXIT_ERROR
        fail_cycle(args.run_id, None, str(exc), output_dir=args.output_dir)
        print(json.dumps({"error": str(exc)}))
        return EXIT_ERROR
    return _cmd_summary(args)


def _cmd_summary(args: argparse.Namespace) -> int:
    title, body, facts = summary_for_run(args.run_id, args.output_dir)
    record_summary(args.run_id, title, body, facts, args.output_dir)
    sent = None
    if args.notify:
        sent = bool(_default_notifier()(title, body))
    print(json.dumps({"title": title, "body": body, "facts": facts, "notified": sent}, indent=2))
    return EXIT_RUN


def _cmd_passed(args: argparse.Namespace) -> int:
    facts = preflight_passed(args.run_id, args.output_dir)
    if facts is None:
        print(json.dumps({"error": f"no readable preflight for this queue in run {args.run_id}"}))
        return EXIT_ERROR
    print(json.dumps(facts))
    return EXIT_RUN


def _cmd_gate(args: argparse.Namespace) -> int:
    g = evaluate_gate(args.output_dir)
    print(json.dumps(g.to_dict()))
    return EXIT_RUN if g.run else EXIT_SKIP


def _cmd_launch(args: argparse.Namespace) -> int:
    return launch(output_dir=args.output_dir)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Unattended four-agent Robinhood cycle (Phase 4).")
    ap.add_argument("--output-dir", help="override $OUTPUT_DIR")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("gate", help="print whether a cycle would run now (exit 0 run, 3 skip)")
    b = sub.add_parser("begin", help="gate and, if it passes, start this queue's cycle.json")
    b.add_argument("--launched", action="store_true", help="started by `launch` (which holds the lock)")
    s = sub.add_parser("stage", help="record a stage as started or completed")
    s.add_argument("run_id")
    s.add_argument("stage", choices=STAGES)
    s.add_argument("status", choices=("started", "completed"))
    s.add_argument("--reason")
    f = sub.add_parser("fail", help="mark the cycle failed and push one alert")
    f.add_argument("run_id")
    f.add_argument("stage")
    f.add_argument("--reason", required=True)
    pa = sub.add_parser("passed", help="print what this run's preflight passed (n_passed, ids, symbols)")
    pa.add_argument("run_id")
    vq = sub.add_parser("verify-queue",
                        help="check the run's queue snapshot before placing (exit 0 ok, 2 refuse)")
    vq.add_argument("run_id")
    fi = sub.add_parser("finish", help="mark the cycle completed, then print (and push) the summary")
    fi.add_argument("run_id")
    fi.add_argument("--notify", action="store_true")
    fi.add_argument("--nothing-passed", action="store_true",
                    help="end right after `risk` when the preflight passed zero intents "
                         "(scout/analyst/trader are recorded skipped: nothing_passed)")
    su = sub.add_parser("summary", help="print the summary push for a run")
    su.add_argument("run_id")
    su.add_argument("--notify", action="store_true")
    sub.add_parser("launch", help="lock + gate + run the coordinator headless (the timer's entry point)")
    sub.add_parser("allowed-tools", help="print the tool allowlist the launcher passes to claude")

    args = ap.parse_args(argv)
    if args.cmd == "allowed-tools":
        print("\n".join(allowed_tools()))
        return EXIT_RUN
    handlers = {"gate": _cmd_gate, "begin": _cmd_begin, "stage": _cmd_stage, "fail": _cmd_fail,
                "passed": _cmd_passed, "finish": _cmd_finish, "summary": _cmd_summary,
                "launch": _cmd_launch, "verify-queue": _cmd_verify_queue}
    return handlers[args.cmd](args)


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
