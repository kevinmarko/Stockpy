"""
scripts/preflight_check.py
==========================
Programmatic pre-live readiness gate for the InvestYo platform.

Purpose
-------
This script is the machine-enforceable complement to ``docs/GO_LIVE_CHECKLIST.md``.
It encodes the subset of checklist items that can be verified programmatically
and exits with code **0** only when ALL checks pass, making it safe to wire as
a CI gate or a git pre-commit hook on the ``prod`` branch.

Design principles
-----------------
* **Fail-closed.**  A check that *errors* internally produces a FAIL result,
  not a PASS.  An exception inside ``check_*()`` is caught by ``run_checks()``
  and becomes ``CheckResult(name, passed=False, reason="Check raised: …")``.
  This means a misconfigured environment (e.g. broken Python path) surfaces as
  a failing gate, not a silently passing one.

* **Warning vs blocking.**  ``CheckResult.warning=True`` means the check is
  informational: it surfaces prominently in the output table but does NOT count
  toward the overall fail count.  ``check_paper_trading_mode`` is the classic
  example: ``PAPER_TRADING=False`` is a deliberate operator decision for live
  trading, not a mistake, so it warns rather than blocks (as does
  ``check_live_order_routing``, which says the pipeline then places no orders).

* **Skippable.**  Any check can be excluded via ``--skip <name>`` for CI
  environments that legitimately cannot satisfy a particular check (e.g. a
  fresh clone has no heartbeat file).  Skipped checks are marked as PASS with
  reason "(skipped via --skip)" so the result set always has one entry per
  check regardless.

* **Advisory-mode auto-skip.**  When ``settings.ADVISORY_ONLY=True`` the checks
  listed in ``_ADVISORY_AUTO_SKIP`` are automatically marked PASS (with a clear
  "skipped: ADVISORY_ONLY" reason) because they are either broker-dependent or
  have no meaningful signal when no orders are submitted.  This prevents false-
  positive failures on a correctly-running advisory deployment:
    - Broker-dependent checks (3): paper_trading_mode, dry_run_disabled,
      paper_trading_duration.
    - Advisory false-positives (3): heartbeat_fresh (the orchestrator daemon
      does not write the heartbeat file — only a standalone
      main_orchestrator.py run does), validation_reports
      (strategy validation reports are a go-live gate, not advisory health),
      no_unexpected_risk_blocks (risk-gate blocks only occur on order submission,
      which never happens in advisory mode).

* **No side effects.**  Checks are read-only.  They inspect files, environment
  variables, and database state but never write, modify, or delete anything.

Usage
-----
    python scripts/preflight_check.py                     # full check (human-readable table)
    python scripts/preflight_check.py --json              # machine-readable JSON array
    python scripts/preflight_check.py --skip heartbeat_fresh paper_trading_duration

Checks (numbered subset; see the note below)
------
 1. fred_key_configured         — FRED_API_KEY is set and is not the known-
                                  compromised value (detected via settings.fred_key_is_leaked).
 2. key_rotation_recent         — FRED_API_KEY was rotated within the last 90
                                  days (FRED_KEY_ROTATED_DATE in .env).
                                  Warning-only; never blocking.
   robinhood_execution_mode     — ROBINHOOD_EXECUTION_MODE is one of off/review/
                                  live; when live, ROBINHOOD_MAX_NOTIONAL_PER_ORDER
                                  must be > 0.  Invalid mode → FAIL.  Orthogonal to
                                  the pipeline's ADVISORY_ONLY quarantine (never
                                  auto-skipped).
   robinhood_kill_switch_clear  — when mode=live, the global kill switch must be
                                  inactive (else the queue can never place).
                                  Non-live → pass.  Never auto-skipped.
   robinhood_queue_fresh        — when mode=live, output/execution_queue.json must
                                  exist and its generated_at be within the agentic
                                  cycle's staleness budget (agentic_preflight.
                                  DEFAULT_STALE_AFTER_MINUTES, 75 min).
                                  Non-live → pass.  Never auto-skipped.
   robinhood_session_present    — WARNING-only: a cached Robinhood device-
                                  approval session (~/.tokens/robinhood.pickle)
                                  exists and is non-empty (else the next login
                                  needs a fresh device approval).  Any mode.
                                  Never auto-skipped.
 3. advisory_only_active        — settings.ADVISORY_ONLY=True (Tier 5.1
                                  quarantine).  When True, the broker-readiness
                                  checks (paper_trading_mode / dry_run_disabled
                                  / paper_trading_duration) and advisory
                                  false-positive checks (heartbeat_fresh /
                                  validation_reports / no_unexpected_risk_blocks)
                                  are auto-skipped.  Warning-only when False
                                  (live broker stack is in scope).
 4. macro_regime_gate_enabled   — MACRO_REGIME_GATE_ENABLED=True when live trading.
                                  Warning-only in paper mode; blocking when
                                  PAPER_TRADING=False + gate disabled.
 5. live_order_routing          — WARNING-only when going live (ADVISORY_ONLY=False
                                  and PAPER_TRADING=False): Alpaca was removed
                                  2026-09-30, so the automated pipeline then places
                                  NO orders and real trades go only through the
                                  Robinhood execution queue.  Plain PASS otherwise
                                  (paper → FMP paper ledger; advisory → no orders).
 6. paper_trading_mode          — PAPER_TRADING=True.  Warning-only when False.
                                  SKIPPED when ADVISORY_ONLY=True.
 7. dry_run_disabled            — DRY_RUN=False (orders reach the broker).
                                  SKIPPED when ADVISORY_ONLY=True.
 8. env_not_committed           — .env file is git-untracked (``git ls-files``).
   env_no_duplicate_keys        — .env has no repeated top-level KEY= (last-wins
                                  shadowing).  Warning-only; reports KEY NAMES
                                  (never values).
 9. kill_switch_inactive        — The KILL_SWITCH sentinel file does not exist.
10. state_snapshot_fresh        — output/state_snapshot.json exists and its
                                  embedded timestamp is < 2 hours old.  The
                                  orchestrator daemon and a standalone
                                  main_orchestrator.py run both write this
                                  file, making it the cross-mode liveness
                                  indicator.  NOT auto-skipped in
                                  advisory mode (it IS the advisory liveness
                                  check).
11. heartbeat_fresh             — output/heartbeat.txt was updated within 2 hours.
                                  SKIPPED when ADVISORY_ONLY=True — the heartbeat
                                  is written only by a standalone
                                  main_orchestrator.py run (never by the daemon);
                                  advisory deployments do not require it.
                                  Independently of that,
                                  DEGRADES a stale/missing reading to a warning
                                  (never a hard FAIL) whenever the persistent
                                  orchestrator daemon is independently confirmed
                                  alive via its pid — see check_daemon_pid_alive
                                  below for why heartbeat.txt is permanently
                                  absent under that deployment even when healthy.
    daemon_pid_alive             — WARNING-only cross-check: is the persistent
                                  orchestrator daemon's pid (from
                                  OUTPUT_DIR/daemon.json) externally verified
                                  alive right now. Answers the question a stale
                                  heartbeat_fresh reading can't on its own.
12. db_exists                   — quant_platform.db exists and is non-empty.
13. paper_trading_duration      — Paper-trading started ≥ 90 days ago
                                  (requires PAPER_TRADING_START_DATE in .env).
                                  SKIPPED when ADVISORY_ONLY=True (no broker
                                  → no paper-trading clock).
14. validation_reports          — Every *_validation_summary.json in reports/ is
                                  deployable=True and dated within 30 days.
                                  SKIPPED when ADVISORY_ONLY=True — validation
                                  reports gate live order submission; advisory mode
                                  produces signals only (no orders submitted).
15. no_unexpected_risk_blocks   — No "minimum_validation" risk gate blocks in the
                                  last 24 hours.  SKIPPED when ADVISORY_ONLY=True
                                  (no order submissions → no risk-gate blocks).
16. calibration_drift           — WARNING-ONLY (never blocking).  Runs the
                                  CUSUM/Page-Hinkley sequential change-point
                                  detector (validation/drift.py, Task B3) over
                                  the Tier 4.1 live-vs-recommendation tracking
                                  data.  Passes with a note when there is not
                                  yet enough tracking history.  NOT auto-skipped
                                  in advisory mode — the decision log this reads
                                  is itself an advisory-mode feature.
17. alert_channels_reachable    — WARNING-ONLY (never blocking).  Probes every
                                  currently-active observability.alerts channel
                                  (docs/plans/OBSERVABILITY_PLAN.md Phase O4) via
                                  observability.alerts.check_channel_health()
                                  and reports which, if any, are unreachable —
                                  so a broken Discord/Slack webhook or SMTP
                                  relay is discovered here rather than during
                                  a real incident.  NOT auto-skipped in
                                  advisory mode (alert channels matter
                                  regardless of broker mode).

Note: the numbered list above is historical and has drifted from ALL_CHECKS as checks were added over time (27 entries as
of this writing, most recently robinhood_execution_mode /
robinhood_kill_switch_clear / robinhood_queue_fresh / robinhood_session_present
/ env_no_duplicate_keys / alert_channels_reachable / no_stray_database_files /
output_dir_matches_local_data_root / daemon_pid_alive /
prompt_registry_signing_key_configured, none of which carry a number above).
ALL_CHECKS is the single source of truth for the actual set and order of
checks that run.

prompt_registry_signing_key_configured — BLOCKING (not warning-only). Fails
                                        if PROMPT_REGISTRY_ENABLED=True with
                                        PROMPT_REGISTRY_BACKEND in {http,
                                        firestore} but no
                                        PROMPT_REGISTRY_SIGNING_KEY is set —
                                        that combination fetches prompt bodies
                                        over the network with signature
                                        verification silently skipped, so an
                                        attacker or compromised endpoint could
                                        inject unverified instructions into
                                        every live LLM call site. Passes
                                        (no-op) when the registry is disabled,
                                        or backend=local (no network fetch).
                                        See
                                        docs/known_issues/prompt_registry_unsigned_remote_adoption.md.

no_stray_database_files              — WARNING-ONLY diagnostic tripwire (never
                                        blocking). Resolves the canonical DB
                                        location via db_config.resolve_database_url()
                                        and flags a same-named quant_platform.db
                                        file found elsewhere (repo root) that was
                                        modified within the last 24h — i.e.
                                        something is actively writing to a stale,
                                        non-canonical DB file. Skipped as a no-op
                                        when DATABASE_URL is not sqlite-backed.

output_dir_matches_local_data_root   — WARNING-ONLY diagnostic tripwire (never
                                        blocking). Compares settings.OUTPUT_DIR
                                        against settings.LOCAL_DATA_ROOT / "output"
                                        (what it would be if nothing overrode it)
                                        and flags a mismatch — i.e. a stale/legacy
                                        OUTPUT_DIR= line in .env is keeping output
                                        artifacts (state_snapshot.json, daemon.json,
                                        heartbeat.txt, decision_log.jsonl,
                                        execution_queue.json) outside the shared,
                                        cross-worktree LOCAL_DATA_ROOT location.

daemon_pid_alive                     — WARNING-ONLY diagnostic cross-check (never
                                        blocking). Sits right next to heartbeat_fresh:
                                        reads OUTPUT_DIR/daemon.json and reports
                                        whether the persistent orchestrator daemon
                                        process is ACTUALLY alive right now
                                        (externally-verified via os.kill(pid, 0), the
                                        same probe GET /automation/status and
                                        `python -m desktop.daemon_status` use) — since
                                        heartbeat.txt is never written under a daemon
                                        deployment, a stale/missing heartbeat_fresh
                                        result alone is ambiguous ("pipeline down" vs.
                                        "expected under this deployment shape"); this
                                        check resolves that ambiguity.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# Resolve repo root so this script can be ``python scripts/preflight_check.py``-ed
# from any working directory without requiring the venv to be on PYTHONPATH.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from settings import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class CheckResult:
    """Outcome of a single preflight check.

    Attributes
    ----------
    name:
        Machine-readable check identifier (matches the ``check_*`` function
        name with the ``check_`` prefix stripped).
    passed:
        True = PASS (or skipped), False = FAIL.
    reason:
        Human-readable explanation shown in the output table and included in
        the JSON output.  Should be a complete sentence with enough context to
        fix the problem without needing to read this script.
    warning:
        When True, the check is informational only: it is shown in the table
        with a ⚠️ icon but does NOT contribute to the overall fail count.
        The overall exit code is still 0 if ``warning=True`` checks are the
        only non-PASS entries.
    """
    name: str
    passed: bool
    reason: str
    warning: bool = False


# ---------------------------------------------------------------------------
# Individual check functions
# ---------------------------------------------------------------------------
# Each function returns a single ``CheckResult``.  The convention is:
#   * One ``name`` variable at the top (avoids typos in the return values).
#   * Returns immediately on the first problem found (no multiple-issue
#     accumulation within a single check — that belongs in separate checks).
#   * Never raises; if a sub-operation can fail, wrap it in try/except.

def check_fred_key_configured() -> CheckResult:
    """Verify that FRED_API_KEY is set and has not been compromised.

    ``settings.fred_key_is_leaked`` is a property that compares the configured
    key against a set of known-compromised values (e.g. keys that appeared in
    public GitHub repositories).  It is NOT a connectivity test — that would
    require a live FRED API call which is too slow for a preflight gate.
    """
    name = "fred_key_configured"
    key = settings.FRED_API_KEY
    if not key:
        return CheckResult(name, False, "FRED_API_KEY is not set in .env")
    if settings.fred_key_is_leaked:
        return CheckResult(
            name, False,
            "FRED_API_KEY matches the known-compromised leaked value — rotate immediately",
        )
    return CheckResult(name, True, "FRED_API_KEY is configured and not the leaked value")


def check_key_rotation_recent(max_age_days: int = 90) -> CheckResult:
    """Warn if FRED_API_KEY has not been rotated within the recommended window.

    Advisory-only operators rely on FRED for macroeconomic regime data even when
    no orders are submitted.  Rotating credentials every 90 days limits the blast
    radius if a key leaks from logs or a shared ``.env`` file.

    This check is **warning-only** (never blocking) because a stale rotation date
    does not prevent the platform from running; it is a hygiene reminder.

    If ``FRED_KEY_ROTATED_DATE`` is unset the check still passes with a warning so
    the operator is prompted to start tracking the rotation date — it does NOT fail
    because the field is optional and not set in existing deployments.
    """
    name = "key_rotation_recent"
    rotated_str = getattr(settings, "FRED_KEY_ROTATED_DATE", None)
    if not rotated_str:
        return CheckResult(
            name, True,
            "⚠️  FRED_KEY_ROTATED_DATE not set in .env — consider adding it after "
            "your next key rotation so the 90-day reminder can track age. "
            "Set at https://fred.stlouisfed.org/docs/api/api_key.html",
            warning=True,
        )
    try:
        rotated = date.fromisoformat(rotated_str)
    except ValueError:
        return CheckResult(
            name, True,
            f"⚠️  FRED_KEY_ROTATED_DATE has invalid format {rotated_str!r} "
            "(expected YYYY-MM-DD). Cannot check rotation age.",
            warning=True,
        )
    age_days = (date.today() - rotated).days
    if age_days > max_age_days:
        return CheckResult(
            name, True,
            f"⚠️  FRED_API_KEY was last rotated {age_days} days ago "
            f"(limit {max_age_days} days). Consider rotating at "
            "https://fred.stlouisfed.org/docs/api/api_key.html and updating "
            "FRED_KEY_ROTATED_DATE in .env.",
            warning=True,
        )
    return CheckResult(
        name, True,
        f"FRED_API_KEY rotated {age_days} days ago (within {max_age_days}-day window)",
    )


def check_advisory_only_active() -> CheckResult:
    """Verify that ADVISORY_ONLY mode is active (Tier 5.1 quarantine).

    When ``settings.ADVISORY_ONLY`` is True (the project default), the broker
    surface is quarantined: ``main_orchestrator._execute_broker_orders`` is a
    no-op, the GUI mode toggle is disabled, and broker credentials need not be
    configured.  This check passes loudly so the operator sees the quarantine
    in the readiness table.

    When ``ADVISORY_ONLY`` is False the broker stack is live; we emit a
    *warning-level* PASS so the operator confirms they intentionally lifted
    the quarantine.  Other broker-readiness checks (``paper_trading_mode``,
    ``dry_run_disabled``, ``paper_trading_duration``) then run; under ADVISORY_ONLY=True they are skipped by ``run_checks``.
    """
    name = "advisory_only_active"
    if getattr(settings, "ADVISORY_ONLY", True):
        return CheckResult(
            name, True,
            "ADVISORY_ONLY=True — broker execution surface is quarantined. "
            "Pipeline produces signals + reports only.",
        )
    return CheckResult(
        name, True,
        "⚠️  ADVISORY_ONLY=False — broker execution surface is LIVE. "
        "Confirm this is intentional and that downstream broker checks pass.",
        warning=True,
    )


def _robinhood_mode() -> str:
    """Return the normalized Robinhood execution mode (``off``/``review``/``live``).

    Centralizes the read + lower-casing so every Robinhood check agrees on the
    active mode.  Defaults to ``off`` when the setting is unset/empty.  Unknown
    values are returned as-is (lower-cased) so callers can treat them as ``off``
    — the settings validator already coerces unknown values, but each check
    guards defensively regardless.
    """
    return str(getattr(settings, "ROBINHOOD_EXECUTION_MODE", "off") or "off").lower()


def check_robinhood_execution_mode() -> CheckResult:
    """Verify the Robinhood execution-bridge mode is valid + safely configured (Tier 8).

    Independent of ADVISORY_ONLY (which gates the pipeline's broker surface).  Recognized
    modes:
      * ``off``    — (default) the bridge emits nothing; PASS, no warning.
      * ``review`` — paper/dry-run; the queue is emitted but only
        ``review_equity_order`` simulations run downstream; PASS, no warning.
      * ``live``   — real placement is possible via the Claude Code agent; PASS
        with a WARNING so the operator confirms it is intentional, and a FAIL
        only when ``live`` is set without a per-order notional cap configured
        (``ROBINHOOD_MAX_NOTIONAL_PER_ORDER<=0``) — going live with no dollar
        ceiling is unsafe.

    Any value that is not one of ``off``/``review``/``live`` is a **FAIL**: an
    unrecognized mode is a configuration typo and must not silently degrade to a
    surprising behavior.

    Never auto-skipped under ADVISORY_ONLY — the Robinhood path is orthogonal to
    the pipeline's ADVISORY_ONLY quarantine.
    """
    name = "robinhood_execution_mode"
    try:
        mode = _robinhood_mode()
        cap = float(getattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 0.0) or 0.0)
    except Exception as exc:
        return CheckResult(name, False, f"Check raised: {exc}")
    if mode in ("off", "review"):
        return CheckResult(
            name, True,
            f"ROBINHOOD_EXECUTION_MODE={mode} — "
            + ("bridge inert (no queue emitted)." if mode == "off"
               else "paper/dry-run; review_equity_order only, no placement."),
        )
    if mode == "live":
        if cap <= 0:
            return CheckResult(
                name, False,
                "ROBINHOOD_EXECUTION_MODE=live but ROBINHOOD_MAX_NOTIONAL_PER_ORDER "
                "is unset (<=0). Configure a per-order dollar ceiling before going live.",
            )
        return CheckResult(
            name, True,
            f"⚠️  ROBINHOOD_EXECUTION_MODE=live — real Robinhood placement is "
            f"possible (cap ${cap:,.0f}/order, agentic account, per-trade human "
            f"confirm). Confirm this is intentional.",
            warning=True,
        )
    # Any other value is an invalid mode — fail loudly rather than degrade silently.
    return CheckResult(
        name, False,
        f"ROBINHOOD_EXECUTION_MODE={mode!r} is invalid — must be one of "
        "'off', 'review', or 'live'. Fix the value in .env.",
    )


def check_bear_regime_size_down_disclosed() -> CheckResult:
    """WARNING-ONLY: say that bear-regime BUYs reach the phone when going live.

    ``HMM_REGIME_GATE_MODE="size_down"`` (default since 2026-11-23) lets BUYs
    through a high HMM risk-off regime at reduced size instead of blocking
    them, in the paper pipeline and the agentic preflight alike. With
    ``ROBINHOOD_EXECUTION_MODE=live`` that means bear-regime BUYs are sent to
    the operator's phone for approval. This is the operator's choice, so it
    warns (discloses) rather than blocks. Any other combination passes quietly.
    """
    name = "bear_regime_size_down_disclosed"
    try:
        mode = _robinhood_mode()
        gate_mode = str(getattr(settings, "HMM_REGIME_GATE_MODE", "block"))
        floor = getattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", None)
    except Exception as exc:
        return CheckResult(name, False, f"Check raised: {exc}")
    if gate_mode == "size_down" and mode == "live":
        try:
            floor_txt = f"{float(floor):.2f}"
        except (TypeError, ValueError):
            floor_txt = "unset"
        return CheckResult(
            name, True,
            "⚠️  HMM_REGIME_GATE_MODE=size_down with ROBINHOOD_EXECUTION_MODE=live — "
            "BUYs in a bear (HMM risk-off) regime are sent to the phone at reduced "
            f"size (regime multiplier floor {floor_txt}) instead of being blocked. "
            "Set HMM_REGIME_GATE_MODE=block to restore the veto.",
            warning=True,
        )
    return CheckResult(
        name, True,
        f"HMM_REGIME_GATE_MODE={gate_mode}, ROBINHOOD_EXECUTION_MODE={mode} — "
        "no live bear-regime BUYs to disclose.",
    )

def check_robinhood_kill_switch_clear() -> CheckResult:
    """When Robinhood is live, verify the global kill switch is inactive.

    The Robinhood execution bridge (``execution/queue_builder.py``) computes
    ``allow_place`` as False whenever the kill switch is active, so a live-mode
    launch with an active kill switch would emit a queue that can never place.
    This is a distinct, Robinhood-scoped kill-switch gate (separate from the
    general ``kill_switch_inactive`` check) so the failure reason points the
    operator directly at the Robinhood path.

    Non-live modes (``off``/``review``) → PASS (no real placement possible, so
    the kill switch is irrelevant to the Robinhood bridge).

    ``GlobalKillSwitch`` is imported lazily (inside the function) so tests can
    patch ``execution.kill_switch.KILL_SWITCH_FILE`` before the import resolves.

    Never auto-skipped under ADVISORY_ONLY — the Robinhood path is orthogonal to
    the pipeline's ADVISORY_ONLY quarantine.
    """
    name = "robinhood_kill_switch_clear"
    try:
        mode = _robinhood_mode()
        if mode != "live":
            return CheckResult(
                name, True,
                f"ROBINHOOD_EXECUTION_MODE={mode} — kill switch not relevant to the "
                "Robinhood bridge (no real placement possible).",
            )
        from execution.kill_switch import GlobalKillSwitch
        ks = GlobalKillSwitch()
        if ks.is_active():
            return CheckResult(
                name, False,
                "ROBINHOOD_EXECUTION_MODE=live but the kill switch is ACTIVE — the "
                "Robinhood queue will refuse to place orders. Deactivate with: "
                "python -m execution.kill_switch --deactivate  "
                f"(reason: {ks.reason() or '(none)'})",
            )
        return CheckResult(
            name, True,
            "ROBINHOOD_EXECUTION_MODE=live and kill switch is inactive — bridge may place orders.",
        )
    except Exception as exc:
        return CheckResult(name, False, f"Check raised: {exc}")


def check_robinhood_queue_fresh(max_age_minutes: Optional[float] = None) -> CheckResult:
    """When Robinhood is live, verify the proposed-order queue is present + fresh.

    ``execution/queue_builder.emit_execution_queue`` writes
    ``OUTPUT_DIR/execution_queue.json`` with a ``generated_at`` ISO-8601 UTC
    timestamp.  Before placing real orders the operator (or the Claude Code
    agent that consumes the queue) must be working from a recently-generated
    queue — a stale queue reflects prices/signals that may have moved.

    FAILs in live mode when the queue file is missing OR its ``generated_at`` is
    older than ``max_age_minutes``.  Non-live modes → PASS.

    The default is the agentic cycle's own budget,
    ``execution.agentic_preflight.DEFAULT_STALE_AFTER_MINUTES`` (75 min since
    2026-11-16; the daemon rewrites the queue hourly), so this readiness check
    and the unattended cycle's gate + preflight agree on what "fresh" means.
    The attended ``/rh-execute`` skill keeps its stricter ~30-minute hard stop
    (it can refresh the queue first); that is a placement rule, not this
    readiness check.

    Uses ``datetime.now(timezone.utc)`` (this module standardizes on tz-aware
    UTC).  ``max_age_minutes`` is parameterized for testing without datetime
    patching.

    Never auto-skipped under ADVISORY_ONLY — the Robinhood path is orthogonal to
    the pipeline's ADVISORY_ONLY quarantine.
    """
    name = "robinhood_queue_fresh"
    try:
        if max_age_minutes is None:
            from execution.agentic_preflight import DEFAULT_STALE_AFTER_MINUTES
            max_age_minutes = float(DEFAULT_STALE_AFTER_MINUTES)
        mode = _robinhood_mode()
    except Exception as exc:
        return CheckResult(name, False, f"Check raised: {exc}")
    if mode != "live":
        return CheckResult(
            name, True,
            f"ROBINHOOD_EXECUTION_MODE={mode} — no live queue freshness requirement.",
        )
    queue_path = settings.OUTPUT_DIR / "execution_queue.json"
    if not queue_path.exists():
        return CheckResult(
            name, False,
            "ROBINHOOD_EXECUTION_MODE=live but output/execution_queue.json not found — "
            "run the pipeline to emit a proposed-order queue before placing orders.",
        )
    try:
        data = json.loads(queue_path.read_text(encoding="utf-8"))
        ts_str = data.get("generated_at", "")
        if not ts_str:
            return CheckResult(
                name, False,
                "output/execution_queue.json has no 'generated_at' timestamp — "
                "cannot verify freshness; regenerate the queue.",
            )
        ts = datetime.fromisoformat(ts_str)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - ts
        if age > timedelta(minutes=max_age_minutes):
            return CheckResult(
                name, False,
                f"Execution queue is {age.total_seconds()/60:.0f} min old "
                f"(limit {max_age_minutes:.0f} min) — regenerate before placing orders.",
            )
        return CheckResult(
            name, True,
            f"Execution queue is {age.total_seconds()/60:.0f} min old "
            f"(within {max_age_minutes:.0f} min window).",
        )
    except Exception as exc:
        return CheckResult(name, False, f"Could not read execution queue: {exc}")


def check_robinhood_session_present() -> CheckResult:
    """WARNING-ONLY: flag when no cached Robinhood device-approval session
    exists.

    Robinhood login is device-approval push (the operator taps "approve" in
    the Robinhood app) rather than a typed TOTP/SMS code, so a login attempt
    can never complete unattended — it always needs a human watching their
    phone at the moment of the request. A cached session pickle
    (``~/.tokens/robinhood.pickle``, guarded by ``data/robinhood_session.py``)
    means the device Robinhood already trusts is being reused, which
    typically avoids a fresh device-approval prompt on the next login
    (subject to Robinhood's own device-token lifetime — this check cannot
    promise a login will be silent, only that one isn't obviously needed).
    This is a hygiene reminder, not a hard gate, so it is **warning-only**
    (never blocking) and applies in every mode.

    Never auto-skipped under ADVISORY_ONLY — the Robinhood path is orthogonal
    to the pipeline's ADVISORY_ONLY quarantine.
    """
    name = "robinhood_session_present"
    try:
        from data import robinhood_session
        present = robinhood_session._is_loadable_session(robinhood_session._PICKLE_PATH)
    except Exception as exc:
        return CheckResult(
            name, True,
            f"⚠️  Could not check for a cached Robinhood session ({exc}) — skipping check.",
            warning=True,
        )
    if not present:
        return CheckResult(
            name, True,
            "⚠️  No cached Robinhood session found — the next login will need "
            "a fresh device approval (tap 'approve' in the Robinhood app). "
            "Open Settings → Brokers and press Refresh (approve the device "
            "prompt on your phone), or enable ROBINHOOD_SCHEDULED_LOGIN_ENABLED "
            "for the daemon's weekday-morning login.",
            warning=True,
        )
    return CheckResult(
        name, True,
        "A cached Robinhood session is present — the next login may not "
        "require a fresh device approval.",
    )


def check_live_order_routing() -> CheckResult:
    """Say where orders go for the configured mode; WARN when going live.

    Alpaca was removed on 2026-09-30, so the automated pipeline has no live
    broker. ``execution.broker_selection.resolve_broker_backend()`` -- the SAME
    predicate ``main_orchestrator._execute_broker_orders`` and
    ``broker_live_execution_mcp._get_broker()`` use -- returns ``None`` when
    ``is_going_live()`` (``ADVISORY_ONLY=False`` and ``PAPER_TRADING=False``),
    and the pipeline then places NO orders: real trades go only through the
    Robinhood execution queue (per-trade human confirmation).

    That is a deliberate, safe outcome rather than a misconfiguration, so this
    check never blocks. It PASSES WITH A WARNING when going live so an operator
    who expected the pipeline to trade real money learns here that it will
    not, and PASSES plainly otherwise (paper -> FMP paper ledger; advisory ->
    no orders at all).
    """
    name = "live_order_routing"
    from execution.broker_selection import is_going_live

    if is_going_live():
        return CheckResult(
            name, True,
            "⚠️  Going live (ADVISORY_ONLY=False and PAPER_TRADING=False): the "
            "automated pipeline will place NO orders (there is no live pipeline "
            "broker since Alpaca was removed). Real trades go only through the "
            "Robinhood execution queue (ROBINHOOD_EXECUTION_MODE).",
            warning=True,
        )
    if getattr(settings, "ADVISORY_ONLY", True):
        return CheckResult(
            name, True,
            "ADVISORY_ONLY=True — the pipeline places no orders.",
        )
    return CheckResult(
        name, True,
        "PAPER_TRADING=True — the pipeline's orders go to the FMP paper ledger "
        "(BROKER_BACKEND='fmp_paper'); no real money.",
    )


def check_macro_regime_gate_enabled() -> CheckResult:
    """Fail if the macro regime gate is disabled while live trading is configured.

    ``MACRO_REGIME_GATE_ENABLED=false`` is an operator override for hybrid mode
    (technical signals run without macro veto) and is acceptable in paper trading.
    It is a **blocking** failure if both live trading (``PAPER_TRADING=false``) and
    ``MACRO_REGIME_GATE_ENABLED=false`` are active simultaneously — that combination
    exposes the live account to unprotected BUY orders during a recession.
    """
    name = "macro_regime_gate_enabled"
    try:
        gate_enabled = settings.MACRO_REGIME_GATE_ENABLED
        paper_trading = settings.PAPER_TRADING
    except Exception as exc:
        return CheckResult(name, False, f"Check raised: {exc}")
    if not gate_enabled and not paper_trading:
        return CheckResult(
            name, False,
            "MACRO_REGIME_GATE_ENABLED=false AND PAPER_TRADING=false — live trading "
            "without the macro regime veto is not allowed.  Re-enable the gate "
            "in .env or switch back to paper mode.",
        )
    if not gate_enabled:
        return CheckResult(
            name, True,
            "⚠️  MACRO_REGIME_GATE_ENABLED=false — macro regime veto is disabled "
            "(hybrid mode).  Acceptable in paper trading; re-enable before going live.",
            warning=True,
        )
    return CheckResult(name, True, "Macro regime gate is enabled (autonomous mode)")


def check_paper_trading_mode() -> CheckResult:
    """Warn (do not fail) if live trading mode is detected.

    ``PAPER_TRADING=False`` is the intentional configuration for live trading,
    so it must not block the gate — but it warrants a loud banner so the
    operator can confirm it was set deliberately rather than accidentally.

    With no live pipeline broker (Alpaca was removed 2026-09-30) a False value
    means the pipeline places no orders; ``live_order_routing`` says so.
    """
    name = "paper_trading_mode"
    if not settings.PAPER_TRADING:
        return CheckResult(
            name, True,
            "⚠️  PAPER_TRADING=False — you are configured for LIVE TRADING. "
            "Confirm this is intentional.",
            warning=True,
        )
    return CheckResult(name, True, "PAPER_TRADING=True (paper-trading mode)")


def check_dry_run_disabled() -> CheckResult:
    """Verify that DRY_RUN is False so orders reach the broker.

    ``DRY_RUN=True`` is set during development and integration testing to
    exercise the order pipeline without submitting to the broker.  It must be
    False before going live; leaving it True silently produces no fills.
    """
    name = "dry_run_disabled"
    if settings.DRY_RUN:
        return CheckResult(
            name, False,
            "DRY_RUN=True — orders will NOT be submitted to the broker. "
            "Set DRY_RUN=false in .env for live operation.",
        )
    return CheckResult(name, True, "DRY_RUN=False")


def check_env_not_committed() -> CheckResult:
    """Verify that .env is not tracked by git.

    Uses ``git ls-files --error-unmatch .env`` rather than parsing
    ``.gitignore`` because ``.gitignore`` rules can be overridden by
    ``git add -f`` and do not account for global gitignore files.  The
    ``git ls-files`` output is authoritative: it reflects what git currently
    knows, regardless of how .gitignore is configured.

    ``FileNotFoundError`` from ``subprocess.run`` means ``git`` is not on
    PATH (unusual but possible in minimal CI containers); the sub-check is
    skipped silently in that case since we cannot make a definitive
    determination.
    """
    name = "env_not_committed"
    env_file = _REPO_ROOT / ".env"
    if not env_file.exists():
        return CheckResult(
            name, False,
            ".env file not found — create it from .env.example and populate secrets",
        )
    import subprocess
    try:
        result = subprocess.run(
            ["git", "ls-files", "--error-unmatch", ".env"],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            # Exit 0 means git found .env in the index — it is tracked.
            return CheckResult(
                name, False,
                ".env is tracked by git — remove it with `git rm --cached .env` "
                "and add to .gitignore immediately",
            )
    except FileNotFoundError:
        pass  # git not available — cannot determine tracking status; skip sub-check
    except subprocess.TimeoutExpired:
        pass  # git hung — cannot determine tracking status; skip sub-check rather than block preflight
    return CheckResult(name, True, ".env exists and is not git-tracked")


def check_env_no_duplicate_keys() -> CheckResult:
    """Warn if ``.env`` defines the same top-level key more than once.

    ``python-dotenv`` and ``pydantic-settings`` both resolve a repeated key to
    its **last** occurrence, so a duplicate silently shadows the earlier line.
    That makes it ambiguous which value is live and is a common source of
    "I changed it but nothing happened" confusion (the operator edits the first
    occurrence while the second one wins).

    This check parses ``.env`` line-by-line for ``KEY=`` assignments (ignoring
    comments and blank lines) and reports any KEY NAMES that appear more than
    once.  It is **warning-only** (never blocking) — a duplicate is a hygiene
    problem, not a go/no-go gate, and the file still loads with a deterministic
    (last-wins) value.

    Locates ``.env`` the same way as :func:`check_env_not_committed`
    (``_REPO_ROOT / ".env"``).  A missing ``.env`` is a PASS (nothing to check);
    :func:`check_env_not_committed` already fails when ``.env`` is absent, so we
    do not double-report here.

    IMPORTANT: the ``reason`` string reports only KEY NAMES, never values —
    ``.env`` contains secrets and this check must never surface them.
    """
    name = "env_no_duplicate_keys"
    env_file = _REPO_ROOT / ".env"
    if not env_file.exists():
        # Absent .env is handled by check_env_not_committed; nothing to dedupe.
        return CheckResult(name, True, "No .env file present — nothing to check for duplicates")
    try:
        seen: dict[str, int] = {}
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.lstrip()
            if not line or line.startswith("#"):
                continue
            # Only treat KEY=... assignment lines as keys (env var name syntax).
            eq = line.find("=")
            if eq <= 0:
                continue
            key = line[:eq].strip()
            if not key or not all(c.isalnum() or c == "_" for c in key):
                continue
            seen[key] = seen.get(key, 0) + 1
        dupes = sorted(k for k, count in seen.items() if count > 1)
        if dupes:
            # KEY NAMES only — never values.
            return CheckResult(
                name, True,
                "⚠️  .env has duplicate keys (last occurrence wins, earlier lines are "
                f"silently shadowed): {', '.join(dupes)}. Remove the earlier "
                "duplicate line(s) so the live value is unambiguous.",
                warning=True,
            )
        return CheckResult(name, True, "No duplicate keys in .env")
    except Exception as exc:
        # Never blocking: a parse error here must not gate go-live.
        return CheckResult(
            name, True,
            f"⚠️  Could not scan .env for duplicate keys ({exc}) — skipping check.",
            warning=True,
        )


def check_kill_switch_inactive() -> CheckResult:
    """Verify that the global kill switch is not active.

    An active kill switch means ``OrderManager.submit_order_with_idempotency``
    will raise ``KillSwitchActiveError`` before contacting the broker.
    The orchestrator must not be started while the kill switch is active, as it
    will fail immediately on the first order submission.

    ``GlobalKillSwitch()`` is imported lazily (inside the function) so that
    tests can patch ``execution.kill_switch.KILL_SWITCH_FILE`` without
    importing the module at the module level here.
    """
    name = "kill_switch_inactive"
    from execution.kill_switch import GlobalKillSwitch
    ks = GlobalKillSwitch()
    if ks.is_active():
        return CheckResult(
            name, False,
            f"Kill switch is ACTIVE — deactivate with: "
            f"python -m execution.kill_switch --deactivate  "
            f"(reason: {ks.reason() or '(none)'})",
        )
    return CheckResult(name, True, "Kill switch is inactive")


def _paused_for_market_hours() -> bool:
    """True when settings.ORCHESTRATOR_EXTENDED_HOURS_ONLY (see
    desktop/daemon_runtime.py's automatic-trigger gate) fully explains why
    state_snapshot.json hasn't been refreshed recently -- i.e. we're currently
    outside the 4am-8pm ET weekday window, so the daemon timer is
    legitimately skipping cycles rather than being down. Lazy
    imports keep this module's own import graph unchanged for every caller
    that never hits this branch; dead-letter by design (CONSTRAINT #6) -- any
    failure here must never turn a real staleness failure into a falsely-
    reassuring pass, so it degrades to False on any error."""
    try:
        from shared.market_hours import is_extended_hours

        return bool(settings.ORCHESTRATOR_EXTENDED_HOURS_ONLY) and not is_extended_hours(
            datetime.now(timezone.utc)
        )
    except Exception:
        return False


def check_state_snapshot_fresh(max_age_hours: float = 2.0) -> CheckResult:
    """Verify that the pipeline state snapshot was written recently.

    The orchestrator daemon and a standalone ``main_orchestrator.py`` run
    (main.py, the old advisory writer, was archived in step 5.5) write
    ``OUTPUT_DIR/state_snapshot.json`` at the end of every run.  The file
    carries an ISO 8601 UTC ``timestamp`` field that this check reads to compute
    the snapshot age.  File mtime is used as a fallback when the ``timestamp``
    field is absent (e.g., written by an older version of the platform).

    This is the cross-mode liveness indicator: it is meaningful in advisory mode
    and under the daemon (neither of which writes ``heartbeat.txt``) AND in
    one-shot full-pipeline mode (where ``main_orchestrator.py`` writes both).  It is therefore NOT in
    ``_ADVISORY_AUTO_SKIP`` — it is the one check that replaces ``heartbeat_fresh``
    as the liveness gate when running in advisory mode.

    ``settings.ORCHESTRATOR_EXTENDED_HOURS_ONLY`` (default ``True``) makes
    the daemon timer skip automatic cycles outside the
    4am-8pm ET weekday window, so a stale snapshot found outside that window is
    expected, not a sign the pipeline is down. When ``_paused_for_market_hours()``
    confirms that's the case, staleness beyond ``max_age_hours`` degrades to a
    warning-only PASS instead of a blocking failure.
    """
    name = "state_snapshot_fresh"
    snapshot_path = settings.OUTPUT_DIR / "state_snapshot.json"
    if not snapshot_path.exists():
        return CheckResult(
            name, False,
            "output/state_snapshot.json not found — has the pipeline been run recently? "
            "Trigger a cycle with POST /run or the Pipeline Dashboard's 'Run "
            "full advisory pipeline' button (daemon: python -m "
            "desktop.orchestrator_daemon); a one-shot without the daemon is "
            "python3 main_orchestrator.py.",
        )
    try:
        data = json.loads(snapshot_path.read_text(encoding="utf-8"))
        ts_str = data.get("timestamp", "")
        if ts_str:
            ts = datetime.fromisoformat(ts_str)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age = datetime.now(timezone.utc) - ts
        else:
            mtime = snapshot_path.stat().st_mtime
            age = datetime.now(timezone.utc) - datetime.fromtimestamp(mtime, tz=timezone.utc)
        if age > timedelta(hours=max_age_hours):
            if _paused_for_market_hours():
                return CheckResult(
                    name, True,
                    f"State snapshot is {age.total_seconds()/3600:.1f}h old (limit {max_age_hours}h) — "
                    "automatic runs are currently paused outside market hours "
                    "(ORCHESTRATOR_EXTENDED_HOURS_ONLY=True); not treated as a failure.",
                    warning=True,
                )
            return CheckResult(
                name, False,
                f"State snapshot is {age.total_seconds()/3600:.1f}h old (limit {max_age_hours}h) — "
                "pipeline may be down; trigger a cycle with POST /run or the "
                "Pipeline Dashboard's 'Run full advisory pipeline' button "
                "(daemon: python -m desktop.orchestrator_daemon) to refresh",
            )
        return CheckResult(
            name, True,
            f"State snapshot is {age.total_seconds()/60:.0f} min old",
        )
    except Exception as exc:
        return CheckResult(name, False, f"Could not read state snapshot: {exc}")


def _daemon_confirmed_alive() -> bool:
    """True only if ``OUTPUT_DIR/daemon.json`` exists, parses, and its pid is
    externally verified alive right now (``os.kill(pid, 0)`` via
    ``pilots.run_status._pid_alive``). False for every other case (missing
    file, parse failure, dead pid, or an inconclusive probe) — deliberately
    conservative, since this gates whether a heartbeat-staleness FAIL
    degrades to a warning; only a genuinely confirmed-alive daemon should
    soften that gate, an unknown/inconclusive state should not. Never raises.

    A small, standalone tri-state-collapsing helper — deliberately NOT a
    refactor of ``check_daemon_pid_alive`` below, which needs the full
    pid/state detail for its own richer, user-facing reason strings and
    already has its own dedicated, shipped test coverage; duplicating this
    one small read here keeps that function's tested shape untouched.
    """
    daemon_path = settings.OUTPUT_DIR / "daemon.json"
    if not daemon_path.exists():
        return False
    try:
        data = json.loads(daemon_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        from pilots.run_status import _pid_alive
        return _pid_alive(data.get("pid")) is True
    except Exception:
        return False


def check_heartbeat_fresh(max_age_hours: float = 2.0) -> CheckResult:
    """Verify that the orchestrator heartbeat file was updated recently.

    ``main_orchestrator._heartbeat()`` writes ``OUTPUT_DIR/heartbeat.txt``
    every 60 seconds as an ISO UTC timestamp.  A stale heartbeat indicates the
    orchestrator is not running (crashed, killed, or never started) and the
    pipeline is producing no new signals.

    A missing heartbeat file is treated as a failure rather than a warning
    because it means either the orchestrator has never been run (go-live
    requires at least one successful run to confirm the pipeline works end-to-end)
    or the output directory is misconfigured.

    The ``max_age_hours`` parameter is exposed for testing purposes; the
    default 2-hour window is conservative enough to survive a scheduled
    maintenance window while tight enough to catch a genuine crash.

    Daemon-deployment softening
    ----------------------------
    ``desktop/orchestrator_daemon.py`` runs ``main_orchestrator._main_body()``
    directly and deliberately bypasses ``main_orchestrator.main()``'s own
    heartbeat-writing lifecycle, so ``heartbeat.txt`` is PERMANENTLY
    absent/stale under a daemon deployment even when the daemon is perfectly
    healthy (see ``check_daemon_pid_alive``'s docstring for the real operator
    confusion this was found from). When ``_daemon_confirmed_alive()``
    independently verifies the daemon process really is alive right now, a
    missing/stale heartbeat degrades to a warning-only PASS instead of a
    blocking FAIL — mirroring ``check_state_snapshot_fresh``'s own
    market-hours-pause degradation precedent. This only ever SOFTENS a FAIL
    into a warning-PASS, never the reverse, and never masks a genuine
    outage: a daemon confirmed NOT alive (or no ``daemon.json`` at all)
    leaves this check's original hard-FAIL behavior completely untouched.
    Orthogonal to, and independent of, the existing ``ADVISORY_ONLY``-based
    auto-skip in ``_ADVISORY_AUTO_SKIP`` — that one requires
    ``ADVISORY_ONLY=True``; this one requires a confirmed-alive daemon
    regardless of ``ADVISORY_ONLY``, since a live daemon deployment is not
    necessarily advisory-only.
    """
    name = "heartbeat_fresh"
    hb_path = settings.OUTPUT_DIR / "heartbeat.txt"
    daemon_alive = _daemon_confirmed_alive()
    daemon_note = (
        " The persistent orchestrator daemon is confirmed alive right now, "
        "though — expected under a daemon deployment (heartbeat.txt is only "
        "written by main_orchestrator.py's own main() lifecycle, never by "
        "the daemon), not evidence of an outage. See daemon_pid_alive below "
        "for the live confirmation."
    )
    if not hb_path.exists():
        if daemon_alive:
            return CheckResult(
                name, True,
                "output/heartbeat.txt not found." + daemon_note,
                warning=True,
            )
        return CheckResult(
            name, False,
            "output/heartbeat.txt not found — has the orchestrator been run recently? "
            "Run: python3 main_orchestrator.py",
        )
    try:
        ts_str = hb_path.read_text(encoding="utf-8").strip()
        ts = datetime.fromisoformat(ts_str)
        # The heartbeat writer always uses UTC; strip naive timestamps defensively.
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - ts
        if age > timedelta(hours=max_age_hours):
            if daemon_alive:
                return CheckResult(
                    name, True,
                    f"Heartbeat is {age.total_seconds()/3600:.1f}h old "
                    f"(limit {max_age_hours}h)." + daemon_note,
                    warning=True,
                )
            return CheckResult(
                name, False,
                f"Heartbeat is {age.total_seconds()/3600:.1f}h old (limit {max_age_hours}h) — "
                "orchestrator may be down",
            )
        return CheckResult(name, True, f"Heartbeat is {age.total_seconds()/60:.0f} min old")
    except Exception as exc:
        return CheckResult(name, False, f"Could not parse heartbeat timestamp: {exc}")


def check_daemon_pid_alive() -> CheckResult:
    """WARNING-ONLY cross-check: is the persistent orchestrator daemon
    process actually alive right now, per ``OUTPUT_DIR/daemon.json``?

    Why this sits right next to ``check_heartbeat_fresh``
    -------------------------------------------------------
    ``heartbeat_fresh`` above answers "when did ``main_orchestrator.py``'s
    per-cycle heartbeat last update" -- but ``heartbeat.txt`` is written
    ONLY by ``main_orchestrator.main()``'s own lifecycle. The persistent
    orchestrator daemon (``desktop/orchestrator_daemon.py``) runs
    ``main_orchestrator._main_body()`` directly and deliberately bypasses
    that lifecycle, so ``heartbeat.txt`` is **permanently absent under a
    daemon deployment** (see ``pilots/run_status.py``'s module docstring) --
    meaning ``heartbeat_fresh`` routinely, misleadingly reads as
    stale/missing for an operator running the daemon, even when the daemon
    itself is perfectly healthy. That exact ambiguity ("heartbeat looks
    alarming — is the pipeline actually down, or is this expected?")
    confused a real operator in practice. This check exists to sit right
    next to that reading and answer the question a stale heartbeat can't:
    is the daemon process itself alive on this host, right now. Read
    together: "heartbeat stale" + "daemon pid alive" means "expected under
    a daemon deployment, not an outage"; "heartbeat stale" + "daemon pid
    NOT alive" (or no ``daemon.json`` at all) means the pipeline really is
    down. For a faster, dedicated version of just this question, see
    ``python -m desktop.daemon_status``.

    Severity
    --------
    Always ``warning=True`` (mirrors ``check_no_stray_database_files`` /
    ``check_output_dir_matches_local_data_root``'s severity precedent) --
    never a blocking FAIL. A fresh clone, CI, or an advisory-only deployment
    that never runs the persistent daemon at all legitimately has no
    ``daemon.json``, and that alone is not evidence anything is wrong; this
    check is informational cross-check telemetry, not a deployability gate.
    Additive and backward-compatible with ``check_heartbeat_fresh`` --
    a wholly separate ``CheckResult`` under its own name, so
    ``heartbeat_fresh``'s own existing pass/fail contract and reason-string
    format are completely untouched.

    Implementation note: reuses ``pilots.run_status._pid_alive`` -- the same
    externally-verified (``os.kill(pid, 0)``) probe ``GET /automation/status``'s
    ``daemon.pid_alive`` and ``python -m desktop.daemon_status`` both use --
    for the actual liveness check, rather than re-deriving that logic here.
    Deliberately reads ``OUTPUT_DIR/daemon.json`` directly instead of calling
    ``pilots.run_status.read_daemon_json()`` outright: that function resolves
    ``OUTPUT_DIR`` via its own top-level ``from settings import settings``
    import, which is a DIFFERENT reference than this module's own
    (separately mockable) ``settings`` name -- calling it directly would
    silently read the real, unpatched global settings singleton in this
    file's tests instead of the ``tmp_path``-scoped fixture every other check
    here uses. ``_pid_alive`` itself takes a bare pid and touches no
    settings, so reusing it carries none of that risk.

    Never raises (CONSTRAINT #6) -- any read/parse failure degrades to an
    informational warning-PASS, never a new failure mode for the go-live gate.
    """
    name = "daemon_pid_alive"
    daemon_path = settings.OUTPUT_DIR / "daemon.json"
    if not daemon_path.exists():
        return CheckResult(
            name, True,
            "No daemon.json found under OUTPUT_DIR — the persistent orchestrator "
            "daemon (desktop/orchestrator_daemon.py) has never been started here, "
            "or this deployment runs main_orchestrator.py directly without "
            "it. Not a failure; informational only.",
        )
    try:
        data = json.loads(daemon_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("daemon.json did not contain a JSON object")
    except Exception as exc:
        return CheckResult(
            name, True,
            f"⚠️  Could not read/parse daemon.json ({exc}) — cannot cross-check "
            "daemon liveness. Not a failure; informational only.",
            warning=True,
        )

    pid = data.get("pid")
    state = data.get("state")
    try:
        from pilots.run_status import _pid_alive
        alive = _pid_alive(pid)
    except Exception as exc:  # noqa: BLE001 - diagnostic must never fail the gate
        return CheckResult(
            name, True,
            f"⚠️  Could not probe daemon pid liveness ({exc}). Not a failure; "
            "informational only.",
            warning=True,
        )

    if alive is True:
        return CheckResult(
            name, True,
            f"Daemon process pid {pid} IS alive right now (self-reported "
            f"state='{state}'). If heartbeat_fresh above reads stale/missing, "
            "that is EXPECTED under a daemon deployment (heartbeat.txt is only "
            "written by main_orchestrator.py's own main() lifecycle, never by "
            "the persistent daemon) — not evidence of an outage.",
        )
    if alive is False:
        return CheckResult(
            name, True,
            f"⚠️  Daemon process pid {pid} is NOT alive (self-reported "
            f"state='{state}') — daemon.json is stale. If a daemon deployment "
            "is expected to be running here, restart it: "
            "python -m desktop.orchestrator_daemon --interval N",
            warning=True,
        )
    return CheckResult(
        name, True,
        f"⚠️  Could not determine whether daemon pid {pid!r} (self-reported "
        f"state='{state}') is alive on this host — pid value in daemon.json is "
        "missing or unusable.",
        warning=True,
    )


def _list_daemon_pids() -> list:
    """PIDs of running ``python -m desktop.orchestrator_daemon`` processes.

    Matches on argv shape (``-m desktop.orchestrator_daemon`` or a script path
    ending in ``orchestrator_daemon.py``), never on a bare substring, so a
    pytest/editor/grep command line that merely mentions the module is not
    counted. Processes whose cmdline cannot be read (access denied, exited
    mid-scan) are skipped. Raises if the process listing itself fails -- the
    caller turns that into a "could not determine" warning.
    """
    import psutil

    own = os.getpid()
    pids = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        info = proc.info
        argv = info.get("cmdline") or []
        pid = info.get("pid")
        if pid is None or pid == own or not argv:
            continue
        is_module = any(
            argv[i] == "-m" and argv[i + 1] == "desktop.orchestrator_daemon"
            for i in range(len(argv) - 1)
        )
        is_script = os.path.basename(argv[1]) == "orchestrator_daemon.py" if len(argv) > 1 and "python" in os.path.basename(argv[0]).lower() else False
        if is_module or is_script:
            pids.append(int(pid))
    return pids


def check_single_daemon_process() -> CheckResult:
    """WARNING-ONLY: is exactly one ``desktop.orchestrator_daemon`` running?

    Two daemons against one database mean overlapping SQLite writers and
    duplicate order-sizing passes (docs/known_issues/
    duplicate_orchestrator_daemon_processes.md, incidents 2026-08-19 and
    2026-08-24). ``daemon_pid_alive`` only probes the single pid recorded in
    daemon.json, so it cannot see a second, unrecorded daemon -- this counts
    the processes themselves.

    1 -> PASS. 0 -> informational PASS (same convention as a missing
    daemon.json: a deployment may legitimately run main_orchestrator.py
    directly). 2+ -> WARN naming the PIDs. Listing failure -> WARN "could not
    determine", never a clean PASS (CONSTRAINT #4). Never raises (#6).
    """
    name = "single_daemon_process"
    try:
        pids = sorted(_list_daemon_pids())
    except Exception as exc:  # noqa: BLE001 - diagnostic must never fail the gate
        return CheckResult(
            name, True,
            f"⚠️  Could not determine how many orchestrator daemon processes are "
            f"running ({type(exc).__name__}: {exc}). Not a failure; informational only.",
            warning=True,
        )
    if len(pids) == 1:
        return CheckResult(
            name, True,
            f"Exactly one desktop.orchestrator_daemon process is running (pid {pids[0]}).",
        )
    if not pids:
        return CheckResult(
            name, True,
            "No desktop.orchestrator_daemon process is running on this host. Not a "
            "failure; informational only (start it with: python -m "
            "desktop.orchestrator_daemon).",
        )
    return CheckResult(
        name, True,
        f"⚠️  {len(pids)} desktop.orchestrator_daemon processes are running at "
        f"once (pids {', '.join(str(p) for p in pids)}). Two daemons write the same "
        "database and can double-submit orders; stop all but one. See "
        "docs/known_issues/duplicate_orchestrator_daemon_processes.md.",
        warning=True,
    )


def check_db_exists() -> CheckResult:
    """Verify that the local SQLite database exists and is non-empty.

    An empty file (0 bytes) indicates that ``database_setup.py`` was not run
    after cloning the repository.  A missing file indicates the same.

    ``settings.LOCAL_DATA_ROOT`` (PR #718) moved the canonical location of
    ``quant_platform.db`` from the repo root to a machine-global root shared
    across every worktree/checkout (see ``db_config.py``). This check
    resolves the SAME canonical path every real store uses --
    ``db_config.resolve_database_url()`` -- rather than a hardcoded
    ``_REPO_ROOT``-relative literal, which previously made this check FAIL
    in every worktree even when the (220MB+, actively-written) database was
    present and healthy at its real location. A legacy repo-root file is
    still accepted as a fallback for setups that predate the migration or
    that hand-set ``DATABASE_URL`` to point there.
    """
    name = "db_exists"
    candidates: list[Path] = []
    try:
        from sqlalchemy.engine import make_url

        from db_config import resolve_database_url

        url = make_url(resolve_database_url())
        if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
            candidates.append(Path(url.database))
    except Exception as exc:
        logger.debug(f"check_db_exists: could not resolve the canonical DB path ({exc}); "
                     "falling back to the legacy repo-root candidate.")

    legacy = _REPO_ROOT / "quant_platform.db"
    if legacy not in candidates:
        candidates.append(legacy)

    for db in candidates:
        if db.exists() and db.stat().st_size > 0:
            return CheckResult(name, True, f"Database found: {db}")

    checked = ", ".join(str(c) for c in candidates)
    return CheckResult(
        name, False,
        f"quant_platform.db not found or empty (checked: {checked}) — run: python3 database_setup.py",
    )


def check_no_stray_database_files(max_age_hours: float = 24.0) -> CheckResult:
    """WARNING-ONLY tripwire: detect a stray ``quant_platform.db`` file being
    actively written OUTSIDE the canonical location (Defense-in-depth for the
    2026-08 forecast_tracker.py incident).

    Background
    ----------
    ``settings.LOCAL_DATA_ROOT`` (PR #718) moved every store's default SQLite
    file to a machine-global root shared across worktrees. A hardcoded
    CWD-relative default in ``forecasting/forecast_tracker.py`` bypassed
    ``db_config.resolve_database_url()`` -- the single source of truth every
    store is supposed to use -- and kept writing to a STALE, non-canonical
    ``quant_platform.db`` at the repo root for hours after the live daemon
    restarted onto the new code, silently accumulating ~2 million rows in the
    wrong file while every other table correctly moved to the canonical path.
    That was caught only by manual ``lsof`` + mtime/row-count inspection; this
    check automates the same signal going forward.

    What it checks
    ---------------
    Resolves the canonical database path via ``db_config.resolve_database_url()``
    and looks for a file with the SAME BASENAME (in case an operator renamed
    the canonical DB) at a small, explicit set of candidate locations --
    NOT an unbounded filesystem walk. Currently just the repo root
    (``_REPO_ROOT``), since that is exactly where the real incident's stray
    file lived and is the one place a hardcoded CWD-relative default would
    plausibly write to.

    Severity
    --------
    This is a diagnostic tripwire, not a go/no-go gate -- mirrors
    ``check_state_snapshot_fresh``'s "warning-only PASS under an explained
    condition" precedent:
      * No stray file found -> clean PASS, no noise.
      * A stray file exists but its mtime is older than ``max_age_hours``
        (default 24h -- long enough that a leftover nobody has touched in a
        while doesn't false-alarm, short enough to still catch a process that
        is actively writing to it within roughly one operating day; this
        doesn't need to be precisely tuned, only to separate "being written
        right now" from "abandoned months ago") -> clean PASS. A genuinely
        stale leftover (e.g. pre-``LOCAL_DATA_ROOT`` migration) is not itself
        a problem worth flagging every run.
      * A stray file exists AND was modified within ``max_age_hours`` ->
        WARNING (never a blocking FAIL) naming the exact stray path, its
        last-modified time, and the canonical path it should be at instead,
        so the operator knows to go find and kill whichever process has it
        open (e.g. ``lsof <path>``).

    Degrades gracefully to a no-op PASS (never raises, per this module's
    fail-closed-but-never-crash convention for diagnostic checks) when
    ``resolve_database_url()`` doesn't return a sqlite-shaped URL (e.g. an
    operator running on Postgres) or any other resolution step fails --
    this check only makes sense for the sqlite-default deployment shape.
    """
    name = "no_stray_database_files"
    try:
        from db_config import resolve_database_url
        from sqlalchemy.engine import make_url

        db_url = resolve_database_url()
        url = make_url(db_url)
    except Exception as exc:
        return CheckResult(
            name, True,
            f"⚠️  Could not resolve the canonical database URL ({exc}) — skipping "
            "stray-file check.",
            warning=True,
        )

    if url.get_backend_name() != "sqlite":
        return CheckResult(
            name, True,
            "DATABASE_URL is not sqlite-backed — stray-file check only applies to "
            "the default local SQLite deployment.",
        )

    db_database = url.database
    if not db_database or db_database == ":memory:":
        return CheckResult(
            name, True,
            "Canonical database is in-memory sqlite — stray-file check not applicable.",
        )

    try:
        canonical_path = Path(db_database).resolve()
        filename = canonical_path.name

        # Bounded, explicit search scope -- NOT an unbounded filesystem walk.
        # The real incident's stray file was always at the repo root of
        # whichever checkout was running the pre-fix code, so that is the
        # one candidate location this check looks at.
        candidate_dirs = [_REPO_ROOT]
        stray_files: list[Path] = []
        for d in candidate_dirs:
            candidate = d / filename
            if not candidate.exists():
                continue
            try:
                if candidate.resolve() == canonical_path:
                    continue  # same physical file (e.g. LOCAL_DATA_ROOT == repo root)
            except OSError:
                continue
            stray_files.append(candidate)

        if not stray_files:
            return CheckResult(
                name, True,
                f"No stray '{filename}' found outside the canonical location "
                f"({canonical_path}).",
            )

        now = datetime.now(timezone.utc)
        for stray in stray_files:
            try:
                mtime = datetime.fromtimestamp(stray.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            age = now - mtime
            if age <= timedelta(hours=max_age_hours):
                return CheckResult(
                    name, True,
                    f"⚠️  Stray database file {stray} was last modified "
                    f"{age.total_seconds() / 3600:.1f}h ago (within the "
                    f"{max_age_hours:.0f}h freshness window) — something appears to "
                    f"be ACTIVELY WRITING to it instead of the canonical location "
                    f"{canonical_path}. Investigate which process has it open (e.g. "
                    f"`lsof {stray}`) before more data accumulates at the wrong path "
                    "— this is the exact failure mode that hit forecast_tracker.py "
                    "(a hardcoded CWD-relative default that bypassed "
                    "db_config.resolve_database_url()).",
                    warning=True,
                )

        # Stray file(s) exist but none were touched recently -- a stale
        # leftover, not an active split-brain write target. Clean PASS.
        return CheckResult(
            name, True,
            "Stray database file(s) found ("
            + ", ".join(str(s) for s in stray_files)
            + f") but none modified within the last {max_age_hours:.0f}h — likely a "
            "stale leftover, not an active write target.",
        )
    except Exception as exc:
        return CheckResult(
            name, True,
            f"⚠️  no_stray_database_files check could not run ({exc}).",
            warning=True,
        )


def check_output_dir_matches_local_data_root() -> CheckResult:
    """WARNING-ONLY tripwire: detect ``settings.OUTPUT_DIR`` pinned away from
    the ``settings.LOCAL_DATA_ROOT``-derived default by a stale/legacy
    ``.env`` override (Defense-in-depth for the 2026-08 OUTPUT_DIR-migration
    incident, sibling to ``check_no_stray_database_files`` above).

    Background
    ----------
    ``settings.LOCAL_DATA_ROOT`` (PR #718) is an external, machine-global
    root (default ``~/.stockpy_local``) meant to hold every locally-generated
    model/data/output artifact, shared across every git worktree and the
    live production daemon. ``settings.OUTPUT_DIR`` is supposed to derive its
    default from ``LOCAL_DATA_ROOT / "output"`` via a ``model_validator`` --
    BUT an operator's explicit ``OUTPUT_DIR=...`` in ``.env`` always wins
    over that derived default (intentional design, so the migration never
    silently changes behavior for someone who deliberately customized it).

    A real incident showed the failure mode this check exists to catch: an
    operator's ``.env`` had ``OUTPUT_DIR=./output`` set since before
    ``LOCAL_DATA_ROOT`` ever existed -- a leftover/legacy value, not a
    deliberate recent customization. This silently and completely defeated
    the entire ``OUTPUT_DIR`` half of the ``LOCAL_DATA_ROOT`` migration:
    ``state_snapshot.json``, ``daemon.json``, ``decision_log.jsonl``,
    ``execution_queue.json``, ``heartbeat.txt``, and everything else routed
    through ``settings.OUTPUT_DIR`` kept writing to the old repo-relative
    ``./output`` directory, while everything anchored *directly* to
    ``LOCAL_DATA_ROOT`` (the DB, models, caches, logs -- none of which go
    through ``OUTPUT_DIR``) correctly moved. ``daemon.json`` looked "stuck at
    the old path" and ``heartbeat.txt`` looked impossibly stale even though
    the daemon was actually running fine -- because the check/tooling was
    implicitly looking in the wrong place relative to what the operator
    expected after the ``LOCAL_DATA_ROOT`` rollout.

    What it checks
    ---------------
    Compares the resolved ``settings.OUTPUT_DIR`` against what it WOULD be
    if nothing overrode it (``settings.LOCAL_DATA_ROOT / "output"``).

    Severity
    --------
    Mirrors ``check_no_stray_database_files``'s severity precedent -- this
    is a diagnostic tripwire, never a blocking gate, since an explicit
    ``OUTPUT_DIR`` override can be a deliberate, valid operator choice (e.g.
    a dedicated output volume):
      * Resolved paths match (no override, or an override that happens to
        coincidentally point at the exact same resolved path) -> clean
        PASS, no noise.
      * Resolved paths differ -> WARNING (never a blocking FAIL) naming both
        the actual resolved ``OUTPUT_DIR`` and the ``LOCAL_DATA_ROOT``-derived
        path it would otherwise be, explaining that
        ``state_snapshot.json``/``daemon.json``/``heartbeat.txt``/
        ``decision_log.jsonl``/``execution_queue.json`` are NOT in the
        shared cross-worktree location, and giving the exact fix: remove or
        comment out the ``OUTPUT_DIR=`` line in ``.env`` to let it derive
        from ``LOCAL_DATA_ROOT`` automatically.

    Degrades gracefully to a clean PASS (never raises, per this module's
    fail-closed-but-never-crash convention for diagnostic checks) when
    ``settings.LOCAL_DATA_ROOT``/``settings.OUTPUT_DIR`` are unavailable,
    ``None``, or malformed -- this check's job is purely diagnostic and must
    never become a new failure mode for the go-live gate.
    """
    name = "output_dir_matches_local_data_root"
    try:
        output_dir = getattr(settings, "OUTPUT_DIR", None)
        local_data_root = getattr(settings, "LOCAL_DATA_ROOT", None)
        if output_dir is None or local_data_root is None:
            return CheckResult(
                name, True,
                "settings.OUTPUT_DIR or settings.LOCAL_DATA_ROOT is unavailable -- "
                "skipping the OUTPUT_DIR/LOCAL_DATA_ROOT parity check.",
            )
        actual = Path(output_dir).resolve()
        expected = (Path(local_data_root) / "output").resolve()
    except Exception as exc:
        return CheckResult(
            name, True,
            f"⚠️  output_dir_matches_local_data_root check could not run ({exc}) -- "
            "skipping.",
            warning=True,
        )

    if actual == expected:
        return CheckResult(
            name, True,
            f"settings.OUTPUT_DIR ({actual}) matches the LOCAL_DATA_ROOT-derived "
            "default -- output artifacts are in the shared, cross-worktree location.",
        )

    return CheckResult(
        name, True,
        f"⚠️  settings.OUTPUT_DIR is pinned to {actual}, which differs from the "
        f"LOCAL_DATA_ROOT-derived default of {expected}. An explicit OUTPUT_DIR= "
        "override in .env is keeping output artifacts -- including "
        "state_snapshot.json, daemon.json, heartbeat.txt, decision_log.jsonl, and "
        "execution_queue.json -- OUTSIDE the shared, cross-worktree LOCAL_DATA_ROOT "
        "location, so tooling and other worktrees/checkouts expecting the "
        "LOCAL_DATA_ROOT path will see stale or missing data even though the "
        "pipeline itself may be running fine. Fix: remove or comment out the "
        "OUTPUT_DIR= line in .env to let it derive from LOCAL_DATA_ROOT automatically.",
        warning=True,
    )


def check_paper_trading_duration(min_days: int = 90) -> CheckResult:
    """Verify that paper trading has run for at least ``min_days`` days.

    The 90-day default reflects a standard recommendation: three calendar
    months of paper trading across different market conditions (quiet periods,
    vol spikes, earnings seasons) before risking real capital.

    This check requires ``PAPER_TRADING_START_DATE`` (ISO format, YYYY-MM-DD)
    to be set in ``.env``.  The check FAILs if the variable is missing rather
    than skipping silently, because an unset date could mean paper trading
    never started — a pre-condition for go-live that must be acknowledged.

    Passing ``min_days`` as a parameter lets tests use a shorter threshold
    without patching ``date.today()``.
    """
    name = "paper_trading_duration"
    start_str = settings.PAPER_TRADING_START_DATE
    if not start_str:
        return CheckResult(
            name, False,
            "PAPER_TRADING_START_DATE not set in .env — set it to the date paper "
            "trading began (ISO format YYYY-MM-DD) to enable this check",
        )
    try:
        start = date.fromisoformat(start_str)
    except ValueError:
        return CheckResult(name, False, f"Invalid date format: {start_str!r} — use YYYY-MM-DD")
    elapsed = (date.today() - start).days
    if elapsed < min_days:
        return CheckResult(
            name, False,
            f"Paper-trading has run {elapsed} days (< required {min_days} days). "
            f"Go-live eligible on {(start + timedelta(days=min_days)).isoformat()}",
        )
    return CheckResult(
        name, True, f"Paper-trading has run {elapsed} days (≥ {min_days} days)"
    )


_VALIDATION_SUMMARY_SUFFIX = "_validation_summary.json"


def _summary_file_strategy_id(path: Path) -> str:
    """Strategy id implied by a ``<id>_validation_summary.json`` file name.

    Strips the whole ``_validation_summary.json`` suffix (``Path.stem`` would
    keep ``_validation_summary``). A name without the suffix is returned as is.
    """
    name = path.name
    if name.endswith(_VALIDATION_SUMMARY_SUFFIX):
        return name[: -len(_VALIDATION_SUMMARY_SUFFIX)]
    return name


#: Order sources with no backtest behind them, disclosed on every preflight
#: (execution/validation_owner.py::UNOWNED_ORDER_SOURCES).
_UNOWNED_ORDER_SOURCES_NOTE = (
    "Order sources with no validation owner (disclosed, not judged): the Robinhood "
    "queue (advisory/composed), flatten_on_kill, mcp-agent."
)


def check_validation_reports(
    max_age_days: int = 30,
    *,
    fire_alert: bool = False,
    send_alert_fn=None,
) -> CheckResult:
    """Verify that the strategy that places orders has a passing, current validation.

    Only ``main_pipeline`` places orders automatically (paper orders on the
    FMP paper ledger). Its validation is the paper-rules family replay, and
    the family's ``deployable=True`` only says SOME of its variants survives
    the multiple-testing correction, so ``execution/validation_owner.py``
    matches the LIVE settings to one pre-registered variant and passes only
    when the family is deployable and at most ``max_age_days`` old AND that
    variant clears the single-variant gates on its own (family-deflated DSR,
    Sharpe, MaxDD). Missing, stale, unreadable or unmatched -> FAIL (fail
    closed); the reason names exactly which.

    Before 2026-11-21 this check required EVERY ``STRATEGY_REGISTRY`` entry
    to be deployable, which failed forever on research candidates, control
    variants and non-authoritative per-variant entries that never route an
    order (docs/known_issues/validation_gate_wrong_population_2026_11.md).
    Those are still reported, as a non-blocking warning, by
    ``check_validation_reports_research``.

    The registry must still import and still register ``paper_rules_family``:
    otherwise FAIL (the owning validation can no longer be refreshed).

    Parameters
    ----------
    fire_alert:
        When True AND the check fails, also dispatch a CRITICAL alert via
        ``observability.alerts.send_alert`` (``dedup_key=
        "validation_reports_missing"``). Off by default so an interactive
        run never pages anyone; ``--fire-alerts`` and
        ``--validation-staleness-only`` turn it on.
    send_alert_fn:
        Injectable for tests. Defaults to ``observability.alerts.send_alert``.
    """
    name = "validation_reports"
    from execution import validation_owner as _vo  # noqa: PLC0415 -- lazy, stdlib-light

    def fail(reason: str) -> CheckResult:
        return _validation_reports_result(name, False, reason, fire_alert=fire_alert,
                                          send_alert_fn=send_alert_fn)

    try:
        from scripts.refresh_validations import STRATEGY_REGISTRY  # noqa: PLC0415
        registered = set(STRATEGY_REGISTRY)
    except Exception as exc:
        return fail(f"strategy registry unavailable ({str(exc) or type(exc).__name__}); "
                    f"cannot confirm the validation that owns {_vo.MAIN_PIPELINE_STRATEGY_ID}")
    if _vo.PAPER_RULES_FAMILY_ID not in registered:
        return fail(f"{_vo.PAPER_RULES_FAMILY_ID} (the validation that owns "
                    f"{_vo.MAIN_PIPELINE_STRATEGY_ID}) is not in STRATEGY_REGISTRY")
    verdict = _vo.resolve_validation(
        _vo.MAIN_PIPELINE_STRATEGY_ID,
        settings_obj=settings,
        reports_dir=_REPO_ROOT / "reports",
        max_age_days=max_age_days,
    )
    if verdict.deployable is not True:
        return fail(f"{_vo.MAIN_PIPELINE_STRATEGY_ID} (places the automated paper orders): {verdict.reason}")
    return CheckResult(name, True, f"{_vo.MAIN_PIPELINE_STRATEGY_ID}: {verdict.reason}")


def _sparse_oos_paths_note(data: dict) -> str:
    """`` (OOS paths valid 17/45)`` when a summary records that some CPCV paths had no
    measurable OOS Sharpe (the strategy was flat in them), else ``""``.

    The harness's OOS-gate Sharpe / MaxDD average only the valid paths, so a strategy
    that traded in a few time blocks reads better than its full-sample numbers. Counts
    only: an older summary without them, or non-integer values, adds nothing."""
    total, valid = data.get("oos_paths_total"), data.get("oos_paths_valid")
    if (isinstance(total, int) and isinstance(valid, int)
            and not isinstance(total, bool) and not isinstance(valid, bool)
            and 0 <= valid < total):
        return f" (OOS paths valid {valid}/{total})"
    return ""


def check_validation_reports_research(
    max_age_days: int = 30,
    *,
    fire_alert: bool = False,
    send_alert_fn=None,
    registered_only: bool = True,
) -> CheckResult:
    """WARNING-ONLY: every other registered validation, shown so nothing is hidden.

    Judges every ``STRATEGY_REGISTRY`` summary exactly as the pre-2026-11-21
    ``validation_reports`` check did (see ``_judge_validation_summaries_detail``),
    but never blocks: research candidates that honestly FAIL, control
    variants and per-variant replay entries do not route orders. Any problem
    is a ⚠️ line listing each strategy; the reason always ends with the
    order sources that have no validation owner.

    ``fire_alert``: a WARNING alert (``dedup_key=
    "validation_reports_research_upkeep"``) only for upkeep problems (stale,
    missing, unparseable, registry unavailable), so a stopped monthly
    refresh is still noticed; an honest ``deployable=False`` never alerts.
    """
    inner, upkeep = _judge_validation_summaries_detail(max_age_days, registered_only=registered_only)
    if fire_alert and upkeep:
        try:
            if send_alert_fn is None:
                from observability.alerts import send_alert as send_alert_fn  # noqa: PLC0415
            joined = "; ".join(upkeep)
            send_alert_fn(
                "WARNING",
                f"Preflight: research validations not kept up — {joined}",
                extra={"type": "validation_reports_research_upkeep", "reason": joined},
                dedup_key="validation_reports_research_upkeep",
            )
        except Exception as exc:
            logger.debug("check_validation_reports_research: send_alert failed (%s)", exc)
    if inner.passed:
        return CheckResult(inner.name, True, f"{inner.reason}. {_UNOWNED_ORDER_SOURCES_NOTE}")
    # No count: problems are only available joined into one reason string,
    # and parse errors embed exception text, so counting separators could
    # print a wrong number (CONSTRAINT #4). Every problem is listed by name.
    return CheckResult(
        inner.name, True,
        f"research/reference validation problems (these strategies route no orders; "
        f"not blocking): {inner.reason}. {_UNOWNED_ORDER_SOURCES_NOTE}",
        warning=True,
    )


def _judge_validation_summaries(max_age_days: int = 30, *, registered_only: bool = True) -> CheckResult:
    """``_judge_validation_summaries_detail`` without the upkeep list."""
    return _judge_validation_summaries_detail(max_age_days, registered_only=registered_only)[0]


def _judge_validation_summaries_detail(
    max_age_days: int = 30,
    *,
    registered_only: bool = True,
) -> tuple[CheckResult, list[str]]:
    """Judge every registered strategy's validation summary (research view).

    Returns ``(result, upkeep_problems)``: ``result.passed`` is False when any
    problem was found (the semantics ``check_validation_reports`` had before
    2026-11-21, kept so the registry rules below stay tested as they were);
    ``upkeep_problems`` is the subset that means the validation job itself is
    not being kept up (stale, missing, unparseable, registry unavailable), as
    opposed to an honest ``deployable=False`` research result.

    ``check_validation_reports_research`` presents this as a non-blocking
    warning; the blocking go-live check is ``check_validation_reports``, which
    judges only the strategy that places orders.

    Reads the ``*_validation_summary.json`` files in ``reports/``, written by
    ``validation.harness.StrategyValidationHarness._write_json_summary()``.
    By default (``registered_only=True``) only the strategies in
    ``scripts.refresh_validations.STRATEGY_REGISTRY`` are judged; summaries
    left behind by archived strategies are ignored.

    Two conditions cause a FAIL:
    * ``deployable=False`` — the strategy failed one or more gates (PBO ≥ 0.5,
      DSR ≤ 0.95, Sharpe ≤ 0.5, MaxDD ≥ 30%, or stress gate for options-selling).
    * ``report_date < today - max_age_days`` — the report is stale.  30 days is
      the default because markets change and an out-of-date walk-forward can
      mask deterioration that happened after the last run.

    All problems are accumulated into a single FAIL message rather than
    short-circuiting after the first, so the operator sees all issues in one
    run rather than fixing them one by one.

    Parameters
    ----------
    registered_only:
        When True (the default), only strategies in
        ``scripts.refresh_validations.STRATEGY_REGISTRY`` are judged, and a
        registered strategy with no report is a problem. ``reports/`` also
        holds summaries of strategies archived out of the registry (the
        options desk); they are never refreshed again, so counting them would
        fail the gate forever. A summary's id is its ``strategy_id`` field,
        or, when that is missing or not a non-empty string, the id in its
        file name. An unparseable summary is a problem only when its file-name
        id is registered; an unparseable unregistered file is skipped so a
        corrupt orphan can never keep the gate red.
        If the registry cannot be imported, or is empty, the check FAILS
        closed regardless of the files (the problem is listed first) and
        every summary file is judged instead. ``False`` judges every summary
        file and ignores the registry.
    """
    name = "validation_reports_research"
    upkeep: list[str] = []
    reports_dir = _REPO_ROOT / "reports"
    if not reports_dir.exists():
        reason = "reports/ directory not found. Run validation harness for all active strategies."
        return CheckResult(name, False, reason), [reason]
    summaries = list(reports_dir.glob("*_validation_summary.json"))
    if not summaries:
        reason = ("No validation summary JSON files found in reports/. "
                  "Run: python -m validation.harness --strategy <name> --start ... --end ...")
        return CheckResult(name, False, reason), [reason]
    problems: list[str] = []
    registered: set[str] | None = None
    if registered_only:
        registry_problem: str | None = None
        try:
            from scripts.refresh_validations import STRATEGY_REGISTRY  # noqa: PLC0415
            registered = set(STRATEGY_REGISTRY)
            if not registered:
                registry_problem = "STRATEGY_REGISTRY is empty"
        except Exception as exc:
            registry_problem = str(exc) or type(exc).__name__
        if registry_problem is not None:
            # Fail closed: an unreadable/empty registry means we cannot tell
            # which summaries are archived, so judge every file AND fail.
            registered = None
            logger.warning(
                "check_validation_reports: strategy registry unavailable (%s); "
                "judging every summary file", registry_problem,
            )
            problems.append(
                f"strategy registry unavailable ({registry_problem}); "
                "judged every summary file instead"
            )
            upkeep.append(problems[-1])
    seen: set[str] = set()
    judged = 0
    ignored = 0
    # ISO date strings compare lexicographically, so string < string is correct
    # for YYYY-MM-DD format without parsing — an efficient and dependency-free
    # staleness check.
    cutoff = (date.today() - timedelta(days=max_age_days)).isoformat()
    for f in summaries:
        file_id = _summary_file_strategy_id(f)
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise TypeError(f"expected a JSON object, got {type(data).__name__}")
            strat = data.get("strategy_id")
            if not isinstance(strat, str) or not strat:
                strat = file_id
            if registered is not None and strat not in registered:
                ignored += 1
                continue  # archived strategy: no longer validated, not judged
            if not data.get("deployable"):
                problems.append(f"{strat}: deployable=False{_sparse_oos_paths_note(data)}")
            report_date = data.get("report_date", "")
            if report_date < cutoff:
                problems.append(f"{strat}: report is {report_date} (older than {max_age_days}d)")
                upkeep.append(problems[-1])
            judged += 1
            seen.add(strat)
        except Exception as exc:
            if registered is None:
                problems.append(f"{f.name}: could not parse — {exc}")
                upkeep.append(problems[-1])
            elif file_id in registered:
                problems.append(f"{file_id}: could not parse — {exc}")
                upkeep.append(problems[-1])
                seen.add(file_id)  # reported here, not also as "no validation report"
            else:
                ignored += 1
                logger.debug(
                    "check_validation_reports: skipping unparseable unregistered "
                    "summary %s (%s)", f.name, exc,
                )
    if registered is not None:
        for missing in sorted(registered - seen):
            problems.append(f"{missing}: no validation report")
            upkeep.append(problems[-1])
    if problems:
        return CheckResult(name, False, "; ".join(problems)), upkeep
    if registered is not None:
        return CheckResult(
            name, True,
            f"All {judged} registered strategy report(s) are deployable and recent "
            f"({ignored} unregistered summary file(s) ignored)",
        ), upkeep
    return CheckResult(
        name, True,
        f"All {judged} strategy report(s) are deployable and recent",
    ), upkeep


def _validation_reports_result(
    name: str,
    passed: bool,
    reason: str,
    *,
    fire_alert: bool,
    send_alert_fn,
) -> CheckResult:
    """Build the FAIL ``CheckResult`` for ``check_validation_reports`` and,
    when ``fire_alert`` is True, dispatch the matching CRITICAL alert.

    Factored out of ``check_validation_reports`` because its FAIL sites
    (registry unavailable, owner not registered, verdict not deployable)
    must all alert identically when gated on.
    Dead-letter safe: an alert-dispatch failure never changes the returned
    ``CheckResult`` (CONSTRAINT #6).
    """
    if fire_alert:
        try:
            if send_alert_fn is None:
                from observability.alerts import send_alert as send_alert_fn  # noqa: PLC0415
            send_alert_fn(
                "CRITICAL",
                f"Preflight: validation_reports check FAILED — {reason}",
                extra={"type": "validation_reports_missing", "reason": reason},
                dedup_key="validation_reports_missing",
            )
        except Exception as exc:
            logger.debug("check_validation_reports: send_alert failed (%s)", exc)
    return CheckResult(name, passed, reason)


def check_live_weight_deployability(reports_dir: Optional[Path] = None) -> CheckResult:
    """WARN when a signal module with live weight is not deployable.

    Lists every module with non-zero live weight (``settings.SIGNAL_WEIGHTS``
    minus ``DISABLED_SIGNAL_MODULES``) whose latest validation is
    ``deployable=False`` ("failed"), whose summary is missing/unreadable
    ("unknown"), or that has no validated strategy in the Pilot catalog
    ("never_validated"). Never a FAIL and never changes a weight: observability
    only (``shared/live_weight_deployability.py``). Missing verdict data is
    reported as unknown, never as deployable. Not auto-skipped in advisory
    mode: the live score uses these weights regardless of broker mode.
    """
    name = "live_weight_deployability"
    try:
        from shared.live_weight_deployability import live_weight_deployability  # noqa: PLC0415
        res = live_weight_deployability(
            reports_dir if reports_dir is not None else _REPO_ROOT / "reports"
        )
    except Exception as exc:
        return CheckResult(name, True, f"could not evaluate live-weight deployability: {exc}", warning=True)
    if res["status"] == "unavailable":
        return CheckResult(name, True, f"live-weight deployability unavailable: {res['reason']}", warning=True)
    flagged = [r for r in res["modules"] if r["flagged"]]
    if not flagged:
        return CheckResult(
            name, True,
            f"All {res['n_live_weighted']} live-weighted signal module(s) have a deployable validation",
        )

    def _f(v, spec):
        return "n/a" if v is None else format(v, spec)

    def _pbo(r):
        # A single-trial PBO is the 0.0 convention, not a measurement. A
        # null/NaN PBO is checked first: it failed the gate closed and is
        # never that label (batch review 13, br012).
        from validation.pbo_basis import is_finite_pbo  # noqa: PLC0415

        if not is_finite_pbo(r.get("pbo")):
            return "n/a"
        if r.get("pbo_basis") == "single_trial":
            return "unmeasured (single trial)"
        return _f(r["pbo"], ".3f")

    parts = []
    for r in flagged:
        detail = r["note"] or ""
        if r["verdict"] == "failed":
            detail = (
                f"PBO {_pbo(r)}, DSR {_f(r['dsr'], '.3f')}, "
                f"Sharpe {_f(r['sharpe'], '.2f')}, MaxDD {_f(r['max_drawdown'], '.1%')}, "
                f"run {r['report_date'] or 'n/a'}"
            )
        sid = f" [{r['strategy_id']}]" if r["strategy_id"] else ""
        parts.append(f"{r['module']} (weight {r['weight']:g}): {r['verdict']}{sid} - {detail}")
    return CheckResult(
        name, True,
        f"{len(flagged)}/{res['n_live_weighted']} live-weighted module(s) not confirmed deployable "
        "(weights unchanged; informational): " + "; ".join(parts),
        warning=True,
    )


def check_dynamic_signal_weights() -> CheckResult:
    """WARN when DYNAMIC_SIGNAL_WEIGHTS_MODE is ``on`` but the dynamic weight
    state is stale or unavailable.

    In ``on`` mode the live score multiplies each module's weight by the
    smoothed multiplier persisted in ``OUTPUT_DIR/dynamic_signal_weights_state.json``
    (``signals/dynamic_weights.py``). When the evidence could not be read the
    last good vector is held for up to 3 trading days (``stale``), then every
    multiplier is 1.0 (``unavailable``): the platform still scores, but not
    with the weights the operator switched on. ``off`` / ``shadow`` PASS
    (shadow changes no score). Never a FAIL.
    """
    name = "dynamic_signal_weights"
    try:
        from signals.dynamic_weights import (  # noqa: PLC0415
            MODE_ON, _et_date, _usable_multipliers, current_mode, load_state,
        )

        from settings import settings  # noqa: PLC0415
        from signals.dynamic_weights import MIN_N_EFF  # noqa: PLC0415

        mode = current_mode()
        window = int(settings.DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS)
        horizon = int(settings.DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS)
        if mode != "off" and window / horizon < MIN_N_EFF:
            # n_eff = days / horizon can never reach the maturity threshold:
            # the live IC would stay "immature" forever (gate prior only).
            return CheckResult(
                name, True,
                f"DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS / IC_HORIZON_DAYS = {window}/{horizon} "
                f"< {MIN_N_EFF:g}: the live IC can never mature, so the dynamic weights stay "
                "gate-prior only. Raise the window or shorten the horizon.",
                warning=True,
            )
        if mode != MODE_ON:
            return CheckResult(name, True, f"DYNAMIC_SIGNAL_WEIGHTS_MODE={mode}: no weight is changed")
        state = load_state()
        status = (state or {}).get("status")
        usable = _usable_multipliers(state, _et_date(datetime.now(timezone.utc)))
    except Exception as exc:
        return CheckResult(name, True, f"could not evaluate dynamic signal weights: {exc}", warning=True)
    if state is None or usable is None:
        return CheckResult(
            name, True,
            "DYNAMIC_SIGNAL_WEIGHTS_MODE=on but no usable dynamic weight state "
            f"(status {status or 'missing'}, last good {(state or {}).get('last_good_for') or 'never'}): "
            "every multiplier is 1.0 (static weights) until the evidence is readable again",
            warning=True,
        )
    if status == "stale":
        return CheckResult(
            name, True,
            f"DYNAMIC_SIGNAL_WEIGHTS_MODE=on with STALE evidence (last good {state.get('last_good_for')}, "
            f"error: {state.get('error') or 'n/a'}); holding the last good multipliers for up to 3 trading days",
            warning=True,
        )
    return CheckResult(
        name, True,
        f"DYNAMIC_SIGNAL_WEIGHTS_MODE=on, status {status}, computed for {state.get('computed_for')}",
    )


def check_no_unexpected_risk_blocks(hours: float = 24.0) -> CheckResult:
    """Verify that no ``minimum_validation`` risk gate blocks occurred recently.

    ``minimum_validation`` is check #9 in ``execution.risk_gate.PreTradeRiskGate``.
    It blocks a BUY only when ``RiskContext.validation_reports`` names the
    order's strategy with ``False`` (a strategy absent from that dict passes;
    exits are never blocked). Production fills that dict only for
    ``main_pipeline`` and only when ``RISK_GATE_VALIDATION_OWNER_ENABLED`` is
    on (``main_orchestrator._pipeline_validation_reports``), from the same
    resolver the ``validation_reports`` check uses -- so a block here means
    that check should already be FAILing, and this is a secondary safety net.

    We specifically filter for ``minimum_validation`` rather than ALL blocks
    because other block types (e.g. ``portfolio_heat``, ``hmm_regime``) are
    expected during normal operation and should not flag a preflight failure.

    ``hours`` is parameterised for testing without requiring datetime patching.
    """
    name = "no_unexpected_risk_blocks"
    log_path = settings.OUTPUT_DIR / "risk_gate_blocks.jsonl"
    if not log_path.exists():
        # No file = no blocks ever recorded.  Treat as a PASS rather than FAIL
        # because the file is created lazily on first block.
        return CheckResult(name, True, "No risk gate block log found (no blocks ever recorded)")
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        val_blocks: list[dict] = []
        for line in log_path.read_text(encoding="utf-8").strip().splitlines():
            try:
                entry = json.loads(line)
                ts = datetime.fromisoformat(entry.get("ts", ""))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff and entry.get("check") == "minimum_validation":
                    val_blocks.append(entry)
            except Exception:
                # Skip malformed lines; a corrupt entry should not hide real blocks.
                continue
        if val_blocks:
            syms = ", ".join(set(b.get("strategy_id", "?") for b in val_blocks))
            return CheckResult(
                name, False,
                f"{len(val_blocks)} 'minimum_validation' risk gate block(s) in last {hours:.0f}h "
                f"for strategy: {syms} — ensure validation reports are deployable",
            )
        return CheckResult(
            name, True,
            f"No 'minimum_validation' blocks in the last {hours:.0f}h",
        )
    except Exception as exc:
        # Fail closed: if we cannot read the log we cannot confirm the gate is
        # working, so treat as a failure rather than assuming all is well.
        return CheckResult(name, False, f"Could not read block log: {exc}")


#: Fewest signals with a real result before "no drift" means anything. With the
#: default CUSUM threshold even a perfect step change cannot raise an alarm on
#: fewer than 34 values, so a shorter stream is "not enough data", never a pass.
_CALIBRATION_DRIFT_MIN_RESULTS = 40


def check_calibration_drift() -> CheckResult:
    """WARNING-ONLY: run the CUSUM/Page-Hinkley drift detector over the most
    recent live-vs-recommendation tracking data (Tier 4.1) and flag when the
    operator-vs-model judgment edge (or the model's own return stream) has
    drifted out of the distribution it was validated against.

    This is deliberately **never blocking** (``CheckResult.warning=True``
    unconditionally): drift detection is inherently a soft, statistical
    signal, not a hard go/no-go gate — a real drift alarm should prompt the
    operator to re-run validation (``validation/harness.py``) or investigate,
    not halt the platform outright.

    Degrades gracefully (never FAILs) in four cases, all treated as PASS with a
    warning:
      * Fewer than ``_CALIBRATION_DRIFT_MIN_RESULTS`` signals have a closed trade
        to compare: the detector could not have alarmed, so this is reported as
        insufficient history, never as "no drift".
      * ``OUTPUT_DIR/decision_log.jsonl`` (the Tier 1.3 decision log that feeds
        Tier 4.1 tracking) does not exist yet — a fresh deployment has no
        history to test, which is expected and not a problem.
      * ``evaluation_engine.recommendation_tracking_report()`` returns zero
        rows (no BUY signals logged yet, or none old enough to have a
        resolvable model/actual comparison).
      * Any exception while building the report or running the detector —
        this check's job is to surface an early-warning signal, not to add
        a new failure mode to the go-live gate.

    When drift IS detected, an alert is also dispatched via
    ``validation.drift.check_and_alert_recommendation_drift`` (WARNING level,
    ``observability.alerts.send_alert``) so the same signal reaches the
    operator's configured alert channels, not just the preflight table.
    """
    name = "calibration_drift"
    try:
        # The same file the decision journal is written to (api/pilots_api.py,
        # shared/decision_log.py) and the Calibration screen reads. It used to
        # be a literal "output/decision_log.jsonl" under the current folder,
        # which on a default install does not exist.
        #
        # Fast path: a missing log gives recommendation_tracking_report() zero
        # rows (the common state on a fresh deployment), so check for the file
        # first and skip importing evaluation_engine (pandas, ~300-400ms cold)
        # just to reach the same answer.
        log_path = settings.OUTPUT_DIR / "decision_log.jsonl"
        no_rows = CheckResult(
            name, True,
            "Insufficient history — no live-vs-recommendation tracking rows "
            f"available yet ({log_path} empty or missing). "
            "This is expected on a fresh deployment.",
            warning=True,
        )
        if not log_path.exists():
            return no_rows

        from evaluation_engine import recommendation_tracking_report
        from transactions_store import TransactionsStore
        from validation.drift import check_and_alert_recommendation_drift

        # Without a trade store every actual return is NaN and the detector
        # gets an empty stream: it could never warn.
        report = recommendation_tracking_report(
            log_path=log_path, transactions_store=TransactionsStore(readonly=True))
        rows = report.get("rows", [])
        if not rows:
            return no_rows

        result = check_and_alert_recommendation_drift(rows, metric="calibration_error", method="cusum")
        if result.drift_detected:
            return CheckResult(
                name, True,
                f"⚠️  Calibration drift detected (method={result.method}, "
                f"drift_index={result.drift_index}, n_samples={result.details.get('n_samples')}) "
                "in the operator-vs-model judgment edge. A WARNING alert has been "
                "dispatched via observability.alerts. Consider re-running "
                "validation/harness.py for the affected strategy.",
                warning=True,
            )
        n_results = int(result.details.get("n_samples") or 0)
        if n_results < _CALIBRATION_DRIFT_MIN_RESULTS:
            return CheckResult(
                name, True,
                f"Insufficient history — {n_results} of {len(rows)} tracked signal(s) have a "
                f"closed trade to compare; a drift verdict needs at least "
                f"{_CALIBRATION_DRIFT_MIN_RESULTS}. Not a clean result.",
                warning=True,
            )
        return CheckResult(
            name, True,
            f"No calibration drift detected across {n_results} signal(s) with a result.",
        )
    except Exception as exc:
        # Never a blocking failure — a broken drift check must not gate go-live.
        return CheckResult(
            name, True,
            f"⚠️  calibration_drift check could not run ({exc}) — treating as "
            "insufficient history rather than a failure.",
            warning=True,
        )


def check_alert_channels_reachable() -> CheckResult:
    """WARNING-ONLY: probe every currently-active alert channel and report
    reachability via ``observability.alerts.check_channel_health()``.

    This is deliberately **never blocking** (``CheckResult.warning=True``
    unconditionally) — a broken Discord webhook or unreachable SMTP relay is
    an operational annoyance an operator should fix, not a reason to refuse
    go-live. The value of this check is purely diagnostic: without it, a
    broken channel is discovered only when a REAL alert silently fails (see
    ``observability/alerts.py``'s "Failure isolation invariant"), which is
    easy to miss in normal log volume and especially costly to discover for
    the first time during an actual incident.

    Degrades gracefully to PASS (with a note, never a FAIL) if the health
    check itself raises — a broken diagnostic must not become a new failure
    mode for the go-live gate.
    """
    name = "alert_channels_reachable"
    try:
        from observability.alerts import check_channel_health

        results = check_channel_health()
        if not results:
            return CheckResult(
                name, True, "No alert channels configured (console-only).", warning=True,
            )
        broken = {ch: r for ch, r in results.items() if not r.get("ok")}
        if broken:
            detail = "; ".join(f"{ch}: {r.get('error')}" for ch, r in broken.items())
            return CheckResult(
                name, True,
                f"⚠️  {len(broken)}/{len(results)} alert channel(s) unreachable — {detail}. "
                "Fix before relying on this channel during an incident.",
                warning=True,
            )
        return CheckResult(
            name, True,
            f"All {len(results)} active alert channel(s) reachable: {', '.join(results)}.",
            warning=True,
        )
    except Exception as exc:
        # Never a blocking failure — a broken health-check must not gate go-live.
        return CheckResult(
            name, True,
            f"⚠️  alert_channels_reachable check could not run ({exc}).",
            warning=True,
        )


def check_prompt_registry_signing_key_configured() -> CheckResult:
    """Fail if a remote-fetching Prompt Registry backend is enabled with no signing key.

    ``PROMPT_REGISTRY_ENABLED=True`` with ``PROMPT_REGISTRY_BACKEND`` set to
    ``"http"`` or ``"firestore"`` fetches prompt bodies over the network.
    ``prompt_registry.registry.PromptRegistry._safe_adopt``'s Gate 1 (HMAC-SHA256
    signature verification) is a no-op whenever ``PROMPT_REGISTRY_SIGNING_KEY``
    is unset — every fetched version then only has to clear the guardrails
    deny-list (``prompt_registry/guardrails.py``) to be adopted and reach every
    live LLM call site (Gravity, chart insight, commentary, research, portfolio
    context). ``prompt_registry.registry.PromptRegistry.__init__`` and
    ``_build_registry_from_settings`` both now refuse this combination at
    runtime (raising / falling back to cache-baseline-only respectively) — this
    check exists so the misconfiguration is caught at go-live time too, not
    only discovered via a CRITICAL log line after the fact. ``"local"`` backend
    is exempt: it reads a local file, never the network, so there is nothing in
    transit for an attacker to forge. See
    ``docs/known_issues/prompt_registry_unsigned_remote_adoption.md``.

    Blocking (not warning-only) — this risk is independent of trading mode or
    ``ADVISORY_ONLY``; the LLM call sites it protects run in every deployment
    shape, not just when submitting broker orders.
    """
    name = "prompt_registry_signing_key_configured"
    try:
        enabled = settings.PROMPT_REGISTRY_ENABLED
        backend = (settings.PROMPT_REGISTRY_BACKEND or "http").strip().lower()
        signing_key = settings.PROMPT_REGISTRY_SIGNING_KEY
    except Exception as exc:
        return CheckResult(name, False, f"Check raised: {exc}")
    if not enabled:
        return CheckResult(name, True, "PROMPT_REGISTRY_ENABLED=False — remote registry inactive")
    if backend not in ("http", "firestore"):
        return CheckResult(
            name, True,
            f"PROMPT_REGISTRY_BACKEND={backend!r} — no network fetch; signing not required",
        )
    if not signing_key:
        return CheckResult(
            name, False,
            f"PROMPT_REGISTRY_ENABLED=True with PROMPT_REGISTRY_BACKEND={backend!r} "
            "but PROMPT_REGISTRY_SIGNING_KEY is not set — every fetched prompt "
            "version would skip signature verification, letting a compromised or "
            "malicious endpoint inject unverified instructions into every live LLM "
            "call site. Set PROMPT_REGISTRY_SIGNING_KEY in .env, or switch "
            "PROMPT_REGISTRY_BACKEND=local for offline dev.",
        )
    return CheckResult(
        name, True, f"PROMPT_REGISTRY_SIGNING_KEY is configured for backend={backend!r}",
    )


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

# ``ALL_CHECKS`` is an ordered list (not a dict) because the execution order
# matters for reporting clarity: credentials checks first, then runtime state,
# then business-logic gates.  Order is also what ``run_checks``'s ``skip``
# matching relies on (strip ``check_`` prefix → name).
def check_feature_drift() -> CheckResult:
    """WARNING-ONLY: run PSI drift detection on a real, causally-computed
    technical feature (RSI(2), matching ``processing_engine.py``'s own
    ``ta.rsi(df['Close'], length=2)`` computation) over a fixed reference
    symbol's price history.

    Gated on ``settings.FEATURE_DRIFT_PSI_ENABLED`` (default ``True`` since 2026-11-21) --
    when disabled this returns a plain PASS with no warning flag, so
    ``preflight_check.py``'s output is byte-identical to before this check
    existed, matching the disabled-branch precedent set by
    ``check_prompt_registry_signing_key_configured`` above (a bare PASS,
    not a ``warning=True`` "check skipped" line every existing deployment
    would otherwise see for a feature it never opted into).

    Reads bars via ``data.historical_store.HistoricalStore`` (readonly) --
    this is the codebase's one DB-access path that already resolves
    ``settings.LOCAL_DATA_ROOT`` correctly. A hand-rolled
    ``sqlite3.connect("quant_platform.db")`` bare relative-path literal (an
    earlier version of this function had exactly that, querying a "signals"
    table with lowercase columns that don't exist anywhere in this schema --
    a confirmed recurring bug class, see CLAUDE.md's ``LOCAL_DATA_ROOT``
    section) would silently miss the real DB and never actually check
    anything.

    Never blocking -- drift detection is a soft statistical signal, not a
    go/no-go gate (mirrors ``check_calibration_drift``'s own framing).
    Degrades to a warning-only PASS on any missing/insufficient data or
    exception rather than failing the whole preflight gate.
    """
    name = "feature_drift"
    try:
        from settings import settings
        if not getattr(settings, "FEATURE_DRIFT_PSI_ENABLED", False):
            return CheckResult(
                name, True,
                "FEATURE_DRIFT_PSI_ENABLED=False -- feature-drift check inactive",
            )

        from validation.covariate_drift import check_and_alert_feature_drift
        import pandas_ta as ta
        from data.historical_store import HistoricalStore

        reference_symbol = "SPY"
        try:
            bars = HistoricalStore(readonly=True).get_bars(reference_symbol, lookback_days=150)
        except Exception as exc:
            return CheckResult(
                name, True,
                f"Could not load {reference_symbol} bar history for feature-drift check: {exc}",
                warning=True,
            )

        if bars is None or bars.empty or "Close" not in bars.columns:
            return CheckResult(
                name, True,
                f"Insufficient {reference_symbol} price history for feature-drift check "
                "(expected on a fresh deployment/sandbox with no market-data network access).",
                warning=True,
            )

        bars = bars.copy()
        bars["RSI_2"] = ta.rsi(bars["Close"], length=2)

        results = check_and_alert_feature_drift(bars, ["RSI_2"])
        drifted = [r for r in results if r.drift_detected]
        if drifted:
            detail = ", ".join(
                f"{r.feature} (PSI={r.psi:.4f})" if r.psi is not None else r.feature
                for r in drifted
            )
            return CheckResult(
                name, True,
                f"⚠️  Feature drift detected on {reference_symbol}: {detail}. "
                "Consider re-running validation/harness.py for affected strategies.",
                warning=True,
            )
        return CheckResult(
            name, True,
            f"No feature drift detected across {len(results)} tracked feature(s) on {reference_symbol}.",
        )
    except Exception as exc:
        return CheckResult(
            name, True,
            f"⚠️  feature_drift check could not run ({exc}) -- treating as insufficient "
            "data rather than a failure.",
            warning=True,
        )

def check_fmp_frozen_quotes() -> CheckResult:
    """WARNING-ONLY: list symbols whose FMP ``/quote`` timestamp is older than
    the last completed NYSE session (``data/frozen_quote_detector.py``'s report).
    Never blocking; an absent report means nothing has been observed yet."""
    name = "fmp_frozen_quotes"
    try:
        from data.frozen_quote_detector import load_report

        report = load_report()
        if report is None:
            return CheckResult(name, True, "No FMP frozen-quote report yet (nothing observed).")
        syms = report.get("symbols") or {}
        frozen = sorted(s for s, e in syms.items() if e.get("status") == "frozen")
        unknown = sorted(s for s, e in syms.items() if e.get("status") == "unknown")
        if not frozen and not unknown:
            return CheckResult(name, True, "No frozen FMP quotes in the last report.")
        parts = []
        if frozen:
            parts.append("frozen: " + ", ".join(f"{s} (quote date {syms[s].get('quote_date')})" for s in frozen))
        if unknown:
            parts.append("timestamp unknown: " + ", ".join(unknown))
        return CheckResult(
            name, True,
            "FMP has stopped updating some quotes (" + "; ".join(parts)
            + f"; report generated {report.get('generated_at')}).",
            warning=True,
        )
    except Exception as exc:  # noqa: BLE001
        return CheckResult(name, True, f"fmp_frozen_quotes check could not run ({exc}).", warning=True)


ALL_CHECKS = [
    check_fred_key_configured,
    check_key_rotation_recent,
    check_advisory_only_active,
    check_robinhood_execution_mode,
    check_bear_regime_size_down_disclosed,
    check_robinhood_kill_switch_clear,
    check_robinhood_queue_fresh,
    check_robinhood_session_present,
    check_macro_regime_gate_enabled,
    check_live_order_routing,
    check_paper_trading_mode,
    check_dry_run_disabled,
    check_env_not_committed,
    check_env_no_duplicate_keys,
    check_kill_switch_inactive,
    check_state_snapshot_fresh,
    check_heartbeat_fresh,
    check_daemon_pid_alive,
    check_single_daemon_process,
    check_db_exists,
    check_no_stray_database_files,
    check_output_dir_matches_local_data_root,
    check_paper_trading_duration,
    check_validation_reports,
    check_validation_reports_research,
    check_live_weight_deployability,
    check_dynamic_signal_weights,
    check_no_unexpected_risk_blocks,
    check_calibration_drift,
    check_feature_drift,
    check_fmp_frozen_quotes,
    check_alert_channels_reachable,
    check_prompt_registry_signing_key_configured,
]


# Checks that are auto-skipped when ADVISORY_ONLY=True.
# Two categories:
#   (a) Broker-dependent (3): no broker stack means these have no meaning.
#   (b) Advisory false-positives (3): checks that require the full async
#       orchestrator pipeline or broker execution to produce a meaningful signal;
#       in advisory mode they would always fail even on a healthy platform.
#
#       - heartbeat_fresh: written by a standalone main_orchestrator.py run only;
#         the daemon does not write heartbeat.txt, so this always
#         fails in advisory mode.
#       - validation_reports: strategy validation reports are a pre-live deployment
#         gate, not an advisory health signal.
#       - no_unexpected_risk_blocks: risk-gate blocks occur only on order
#         submission; advisory mode never submits orders.
#
# Note: state_snapshot_fresh is deliberately NOT in this list — it is the
# advisory-mode liveness check (both entry points write state_snapshot.json).
_ADVISORY_AUTO_SKIP: dict[str, str] = {
    "paper_trading_mode": (
        "ADVISORY_ONLY=True — paper/live mode flag is irrelevant "
        "when no orders are submitted"
    ),
    "dry_run_disabled": (
        "ADVISORY_ONLY=True — DRY_RUN flag is superseded by "
        "execution surface quarantine"
    ),
    "paper_trading_duration": (
        "ADVISORY_ONLY=True — paper-trading clock does not apply "
        "when no orders are submitted"
    ),
    "heartbeat_fresh": (
        "ADVISORY_ONLY=True — heartbeat is written only by a "
        "standalone main_orchestrator.py run (never by the daemon); "
        "advisory deployments do not require it"
    ),
    "validation_reports": (
        "ADVISORY_ONLY=True — validation reports gate live order "
        "submission; advisory mode produces signals only "
        "(no orders submitted to brokers)"
    ),
    "validation_reports_research": (
        "ADVISORY_ONLY=True — research validations are shown beside the "
        "order-placing strategy's check, which is itself skipped in advisory mode"
    ),
    "no_unexpected_risk_blocks": (
        "ADVISORY_ONLY=True — risk-gate blocks occur only on order "
        "submission; advisory mode never submits orders"
    ),
}


def run_checks(skip: list[str] | None = None, fire_alerts: bool = False) -> list[CheckResult]:
    """Execute all checks and return one ``CheckResult`` per check.

    Parameters
    ----------
    skip:
        List of check names (without the ``check_`` prefix) to skip.
        Skipped checks produce a PASS result with reason "(skipped via --skip)"
        so the result list always has ``len(ALL_CHECKS)`` entries.
    fire_alerts:
        When True, threaded through to ``check_validation_reports(fire_alert=...)``
        so a FAILing validation_reports check also dispatches a CRITICAL alert
        via ``observability.alerts.send_alert``. Defaults to False — an
        interactive, ad-hoc preflight run should not page anyone; only a
        scheduled/CI invocation (``--fire-alerts`` on the CLI) opts in. See
        ``check_validation_reports``'s own docstring for the full rationale.

    Notes
    -----
    Each check is wrapped in a broad ``try/except`` so that a bug inside one
    check function (e.g. an unexpected attribute error in a new version of
    ``settings``) produces a FAIL result rather than aborting the remaining
    checks.  The exception message is included in the reason string.

    Tier 5.1 — When ``settings.ADVISORY_ONLY`` is True the broker-dependent
    checks in ``_ADVISORY_AUTO_SKIP`` are auto-skipped (PASS with a clear
    reason) so the gate does not require PAPER_TRADING, DRY_RUN=False, or
    PAPER_TRADING_START_DATE while the broker surface is quarantined.
    """
    skip = list(skip or [])
    advisory_only = bool(getattr(settings, "ADVISORY_ONLY", True))
    results: list[CheckResult] = []
    for fn in ALL_CHECKS:
        check_name = fn.__name__.replace("check_", "")
        if check_name in skip:
            results.append(CheckResult(check_name, True, "(skipped via --skip)"))
            continue
        if advisory_only and check_name in _ADVISORY_AUTO_SKIP:
            results.append(CheckResult(
                check_name, True,
                "(skipped: ADVISORY_ONLY=True — broker check not applicable)",
            ))
            continue
        try:
            if check_name in ("validation_reports", "validation_reports_research"):
                results.append(fn(fire_alert=fire_alerts))
            else:
                results.append(fn())
        except Exception as exc:
            results.append(CheckResult(check_name, False, f"Check raised exception: {exc}"))
    return results


def _print_table(results: list[CheckResult]) -> None:
    """Render a human-readable ASCII table of check results to stdout."""
    width = 80
    print("=" * width)
    print("  InvestYo Pre-Live Preflight Check")
    print("=" * width)
    for r in results:
        if r.warning and r.passed:
            icon = "⚠️ "
        elif r.passed:
            icon = "✅ "
        else:
            icon = "❌ "
        print(f"  {icon} {r.name}")
        print(f"        {r.reason}")
    print("=" * width)
    passes = sum(r.passed for r in results)
    fails = len(results) - passes
    if fails == 0:
        print(f"  ✅ ALL {passes} CHECKS PASSED — go-live gate is OPEN")
    else:
        print(f"  ❌ {fails}/{len(results)} CHECKS FAILED — do NOT go live yet")
    print("=" * width)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.  Returns the exit code (0 = all pass, 1 = any fail).

    Parameters
    ----------
    argv:
        Argument list.  ``None`` uses ``sys.argv[1:]`` (normal CLI invocation).
        Pass an explicit list to call ``main()`` from tests without spawning a
        subprocess.
    """
    parser = argparse.ArgumentParser(description="InvestYo pre-live readiness check")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON array instead of a human-readable table",
    )
    parser.add_argument(
        "--skip",
        nargs="*",
        default=[],
        metavar="CHECK",
        help=(
            "Skip named checks (e.g. --skip heartbeat_fresh paper_trading_duration). "
            "Useful in CI where certain checks are contextually inapplicable."
        ),
    )
    parser.add_argument(
        "--fire-alerts",
        action="store_true",
        help=(
            "Dispatch a CRITICAL alert via observability.alerts.send_alert when "
            "validation_reports fails. Off by default so an interactive run "
            "never pages anyone; intended for a scheduled/CI invocation of "
            "this script."
        ),
    )
    parser.add_argument(
        "--validation-staleness-only",
        action="store_true",
        help=(
            "Run ONLY the validation_reports check (the order-placing "
            "strategy's validation: staleness and deployability) plus the "
            "warning-only validation_reports_research line, bypassing the "
            "ADVISORY_ONLY auto-skip that applies to the full go-live gate, and "
            "always firing an alert on FAIL (fire_alert=True). The exit code "
            "follows validation_reports only. Intended for a daily scheduled cron "
            "invocation independent of the go-live gate below — strategy "
            "health is worth monitoring whether or not the platform is "
            "submitting live orders. Ignores --skip and --fire-alerts."
        ),
    )
    args = parser.parse_args(argv)

    if args.validation_staleness_only:
        result = check_validation_reports(fire_alert=True)
        research = check_validation_reports_research(fire_alert=True)
        if args.json:
            # Single object, the shape this mode has always printed; the
            # research line rides along as a nested field.
            print(json.dumps({
                "name": result.name,
                "passed": result.passed,
                "warning": result.warning,
                "reason": result.reason,
                "research": {"name": research.name, "passed": research.passed,
                             "warning": research.warning, "reason": research.reason},
            }, indent=2))
        else:
            _print_table([result, research])
        # Only the order-placing strategy's check decides the exit code.
        return 0 if result.passed else 1

    results = run_checks(skip=args.skip, fire_alerts=args.fire_alerts)

    if args.json:
        print(json.dumps(
            [
                {
                    "name": r.name,
                    "passed": r.passed,
                    "warning": r.warning,
                    "reason": r.reason,
                }
                for r in results
            ],
            indent=2,
        ))
    else:
        _print_table(results)

    # Exit 0 only when EVERY check passes (warnings count as pass).
    # This makes the script safe to use as a pre-commit hook or CI step.
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    # Venv re-exec + .env loading -- placed here (not at module top)
    # because this module is also imported as a library by
    # Gravity AI Review Suite.py; a module-top call would fire the
    # re-exec check on every such import, not just when this file is
    # the actual entry point. See scripts/_bootstrap.py's module
    # docstring for the full rationale.
    from scripts._bootstrap import bootstrap
    bootstrap()
    sys.exit(main())
