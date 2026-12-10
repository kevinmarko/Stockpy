"""
watch_engine.py — Symbol Watch with Threshold Alerts (Tier 1.4)
===============================================================
Configuration-driven rule engine that evaluates ``watch_rules.yaml`` rules
against the advisory pipeline output at the end of every ``run_once()`` cycle
and dispatches ntfy push notifications for matched rules.

Design principles
-----------------
* **Shift-adjusted / no-lookahead** (Gravity constraint): prior-run state is
  loaded BEFORE comparing against the just-completed run's output.  Alert
  decisions compare "previous action/conviction" vs. "current action/conviction".
  No market-data fetching, forecasting, or future-dated computation happens
  inside this module — it is pure comparison logic over already-computed
  advisory outputs.
* **Edge-triggered conviction alerts**: ``conviction_above`` and
  ``conviction_below`` fire only on the first run where the condition becomes
  true (the "rising" or "falling" edge), NOT on subsequent runs where the
  condition is already sustained.  This prevents ntfy notification spam when a
  symbol stays above a threshold for a week.
* **Dead-letter resilience** (CONSTRAINT #6): every per-rule evaluation is
  wrapped in try/except; one bad rule never aborts the rest.  No rules, missing
  YAML, or a fully empty recommendation list are all silent no-ops.
* **ntfy integration**: ``dispatch_watch_alerts`` calls ``alerting.notify()``,
  which is itself a no-op when ``ALERT_NTFY_TOPIC`` is unset — so the entire engine
  is silently inert with zero configuration.
* **Secrets are never embedded in alert bodies** (CONSTRAINT #3).

Alert types
-----------
``action_change``
    Fires when the advisory action for a symbol changes between runs, e.g.
    HOLD → BUY or BUY → SELL.  Uses an edge trigger on the action string:
    fires exactly once per flip.  Does NOT fire on the very first run (no
    prior state to compare against).

``conviction_above``
    Fires on the first run where ``conviction ≥ threshold``, after the
    conviction was below it.  Subsequent runs where conviction stays above
    do NOT re-fire.  Resets (allows re-fire) when conviction drops back below.

``conviction_below``
    Mirror image — fires on the first run where ``conviction < threshold``
    after having been at or above it.

State file
----------
``output/watch_state.json`` — per-symbol JSON record written atomically
(write-then-rename) at the end of every pipeline cycle::

    {
      "AAPL": {
        "action": "BUY",
        "conviction": 0.82,
        "alerted_conviction_above": {"0.85": true},
        "alerted_conviction_below": {"0.50": false},
        "timestamp": "2026-06-26T10:00:00+00:00"
      }
    }

``alerted_conviction_above[tkey] = True`` means "conviction WAS ≥ threshold
on the most recent run".  The next run compares against this to detect the
rising edge (and prevents re-firing while the condition persists).
Missing file = first run with clean (empty) state.  Corrupt file = logged
at WARNING, clean state used, never aborts the pipeline.

watch_rules.yaml schema
-----------------------
::

    rules:
      - symbol: "*"            # ticker or "*" for all symbols in the universe
        alert_on: conviction_above
        threshold: 0.85        # required for conviction_above / conviction_below
        priority: high         # ntfy priority: min|low|default|high|urgent|max
        label: "High Conviction Alert"   # optional, used in notification title

      - symbol: AAPL
        alert_on: action_change
        priority: default
        label: "AAPL Action Change"

Integration (daemon: pipeline/agentic_queue.py::run_watch_engine)
-----------------------------------------------------------------
Called once per cycle with the cycle's recommendations (the archived main.py did the same)::

    rules  = load_watch_rules(settings.WATCH_RULES_FILE)
    prev   = load_watch_state(settings.OUTPUT_DIR / "watch_state.json")
    alerts, new_state = evaluate_watch_rules(rules, result.recommendations, prev)
    dispatch_watch_alerts(alerts, dashboard_url=settings.NTFY_DASHBOARD_URL)
    save_watch_state(new_state, settings.OUTPUT_DIR / "watch_state.json")

The state update (``save_watch_state``) ALWAYS runs, even when no alerts fire,
so edge-trigger tracking advances correctly on quiet runs.

Delivery guarantee (batch review 28, br007)
-------------------------------------------
``watch_state.json`` records the CONDITION that was observed, not that its
alert was delivered: once it is saved, the edge is consumed and never fires
again. On the synchronous path (no LLM commentary) the alerts are pushed first
and the state saved after, so that is the whole story. On the background path
(``background_alerts_active()``: LLM commentary on) the pushes happen later, on
dispatcher threads, so ``run_watch_engine`` saves the state first and the alerts
need a durable home in the meantime:

1. **Write-ahead.** ``run_watch_engine`` writes every queued alert to the spool
   (``watch_alert_spool.py``, one file per alert under
   ``OUTPUT_DIR/watch_alert_spool/``) in the same ``commit_guard`` hold as the
   state save, BEFORE handing the batch to the dispatcher.
2. **Remove after push.** The dispatcher deletes an alert's spool file right
   after it attempted that alert's push (at-least-once: a crash between the push
   and the delete duplicates at most that one alert; a failing ntfy push is not
   retried, as before).
3. **Replay.** ``replay_spooled_alerts`` (daemon start, and the top of every
   ``run_watch_engine``) sends whatever a stopped process left behind, as
   template text (no LLM) with a "Delayed" line saying when it was queued. Entries
   a live dispatcher still holds are skipped, so replay never double-sends.

Covers a clean shutdown whose flush timed out, SIGKILL, a crash and a standalone
``main_orchestrator.py`` run alike; ``flush_watch_alerts`` only shortens the
delay, it is no longer what guarantees delivery.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import watch_alert_spool
from settings import settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal constants
# ---------------------------------------------------------------------------

_VALID_PRIORITIES: frozenset[str] = frozenset(
    {"min", "low", "default", "high", "urgent", "max"}
)
_VALID_ALERT_TYPES: frozenset[str] = frozenset(
    {"action_change", "conviction_above", "conviction_below"}
)

# Maximum characters of rationale text to include in notification bodies.
_RATIONALE_MAX_CHARS: int = 100


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WatchRule:
    """One rule loaded from ``watch_rules.yaml``.

    Attributes
    ----------
    symbol :
        Ticker symbol (e.g. ``"AAPL"``) or ``"*"`` to match every symbol in
        the current recommendation universe.
    alert_on :
        Rule type: ``"action_change"``, ``"conviction_above"``, or
        ``"conviction_below"``.
    threshold :
        Required for conviction rules.  Ignored for ``action_change``.
        Must be in [0.0, 1.0].
    priority :
        ntfy push priority string.  Defaults to ``"default"``.
    label :
        Optional human-readable label used in the notification title.  Falls
        back to a sensible default when empty.
    """

    symbol: str
    alert_on: str
    threshold: Optional[float] = None
    priority: str = "default"
    label: str = ""


@dataclass(frozen=True)
class WatchAlert:
    """One fired alert, ready for dispatch via ``dispatch_watch_alerts()``.

    Attributes
    ----------
    symbol :       Ticker that triggered the rule.
    rule_type :    Same as ``WatchRule.alert_on``.
    priority :     ntfy priority string.
    title :        Short notification heading shown as the push title on mobile.
    message :      Notification body (kept under ~512 characters).
    trigger_detail : Machine-readable summary of the triggering condition.
    """

    symbol: str
    rule_type: str
    priority: str
    title: str
    message: str
    trigger_detail: str


@dataclass
class SymbolWatchState:
    """Per-symbol state persisted between pipeline runs.

    The edge-trigger logic depends on comparing current conviction/action
    against the values recorded here at the end of the **previous** run.

    Attributes
    ----------
    action :
        Last known advisory action (``"BUY"``, ``"HOLD"``, ``"SELL"``).
    conviction :
        Last known conviction score in [0, 1].
    alerted_conviction_above :
        Maps ``str(threshold)`` → bool.  ``True`` means conviction WAS ≥
        threshold on the most recent run (i.e. the condition was met last time).
        The next run uses this to determine whether the edge has already fired.
    alerted_conviction_below :
        Maps ``str(threshold)`` → bool.  ``True`` means conviction WAS <
        threshold on the most recent run.
    timestamp :
        ISO-8601 UTC string of the last update.
    """

    action: str = ""
    conviction: float = 0.0
    alerted_conviction_above: Dict[str, bool] = field(default_factory=dict)
    alerted_conviction_below: Dict[str, bool] = field(default_factory=dict)
    timestamp: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """Serialise to a JSON-compatible dict."""
        return {
            "action": self.action,
            "conviction": self.conviction,
            "alerted_conviction_above": dict(self.alerted_conviction_above),
            "alerted_conviction_below": dict(self.alerted_conviction_below),
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SymbolWatchState":
        """Deserialise from a raw dict (e.g. parsed from JSON)."""
        return cls(
            action=str(d.get("action", "")),
            conviction=float(d.get("conviction", 0.0)),
            alerted_conviction_above=dict(d.get("alerted_conviction_above", {})),
            alerted_conviction_below=dict(d.get("alerted_conviction_below", {})),
            timestamp=str(d.get("timestamp", "")),
        )


# ---------------------------------------------------------------------------
# Rule loading
# ---------------------------------------------------------------------------


def load_watch_rules(path: "str | Path" = "watch_rules.yaml") -> List[WatchRule]:
    """Load watch rules from a YAML configuration file.

    Parameters
    ----------
    path :
        Path to the YAML file.  Defaults to ``"watch_rules.yaml"`` in the
        current working directory (matching ``settings.WATCH_RULES_FILE``).

    Returns
    -------
    list[WatchRule]
        Parsed, validated rules.  Returns ``[]`` when the file is missing,
        empty, or malformed — never raises.  Individual rules with unknown
        ``alert_on`` values or missing required fields are skipped with a
        WARNING log; all other rules in the file are still loaded.

    Notes
    -----
    Symbol values are normalised to uppercase.  Unknown ``priority`` strings
    fall back to ``"default"`` with a WARNING log.  Thresholds outside [0, 1]
    are rejected.
    """
    p = Path(path)
    if not p.exists():
        logger.debug(
            "watch_rules.yaml not found at '%s' — no watch rules active.", p
        )
        return []

    try:
        import yaml  # PyYAML — already in requirements.txt

        with p.open("r", encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
    except Exception as exc:
        logger.warning(
            "Failed to parse '%s': %s — no watch rules active.", p, exc
        )
        return []

    if not isinstance(doc, dict):
        logger.warning(
            "'%s' root is not a YAML mapping — no watch rules active.", p
        )
        return []

    raw_rules = doc.get("rules", [])
    if not isinstance(raw_rules, list):
        logger.warning(
            "'%s' top-level 'rules' key is not a list — no watch rules active.", p
        )
        return []

    parsed: List[WatchRule] = []
    for idx, r in enumerate(raw_rules):
        if not isinstance(r, dict):
            logger.warning("Rule #%d is not a mapping — skipped.", idx)
            continue

        # --- symbol (required) ---
        symbol_raw = str(r.get("symbol", "")).strip()
        if not symbol_raw:
            logger.warning("Rule #%d has no 'symbol' key — skipped.", idx)
            continue
        symbol = symbol_raw.upper()

        # --- alert_on (required, must be a known type) ---
        alert_on = str(r.get("alert_on", "")).strip().lower()
        if alert_on not in _VALID_ALERT_TYPES:
            logger.warning(
                "Rule #%d (symbol=%s) unknown alert_on=%r — valid values: %s — skipped.",
                idx, symbol, alert_on, sorted(_VALID_ALERT_TYPES),
            )
            continue

        # --- threshold (required for conviction rules) ---
        threshold: Optional[float] = None
        if alert_on in ("conviction_above", "conviction_below"):
            raw_t = r.get("threshold")
            if raw_t is None:
                logger.warning(
                    "Rule #%d (symbol=%s alert_on=%s) missing 'threshold' — skipped.",
                    idx, symbol, alert_on,
                )
                continue
            try:
                threshold = float(raw_t)
            except (TypeError, ValueError):
                logger.warning(
                    "Rule #%d (symbol=%s alert_on=%s) threshold=%r is not a "
                    "number — skipped.",
                    idx, symbol, alert_on, raw_t,
                )
                continue
            if not 0.0 <= threshold <= 1.0:
                logger.warning(
                    "Rule #%d (symbol=%s alert_on=%s) threshold=%.3f is outside "
                    "[0, 1] — skipped.",
                    idx, symbol, alert_on, threshold,
                )
                continue

        # --- priority (optional, defaults to "default") ---
        priority = str(r.get("priority", "default")).strip().lower()
        if priority not in _VALID_PRIORITIES:
            logger.warning(
                "Rule #%d (symbol=%s) unknown priority=%r; using 'default'.",
                idx, symbol, priority,
            )
            priority = "default"

        # --- label (optional) ---
        label = str(r.get("label", "")).strip()

        parsed.append(
            WatchRule(
                symbol=symbol,
                alert_on=alert_on,
                threshold=threshold,
                priority=priority,
                label=label,
            )
        )

    logger.info("Loaded %d watch rule(s) from '%s'.", len(parsed), p)
    return parsed


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------


def load_watch_state(path: Path) -> Dict[str, SymbolWatchState]:
    """Load per-symbol watch state from ``output/watch_state.json``.

    Parameters
    ----------
    path :
        Path to the state JSON file (typically
        ``settings.OUTPUT_DIR / "watch_state.json"``).

    Returns
    -------
    dict[str, SymbolWatchState]
        Per-symbol state, keyed by uppercase ticker.  Returns ``{}`` when the
        file is missing, empty, or corrupt — never raises (CONSTRAINT #6).
    """
    if not path.exists():
        logger.debug(
            "watch_state.json not found at '%s' — using empty initial state.", path
        )
        return {}

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            logger.warning(
                "watch_state.json root is not a JSON object — using empty state."
            )
            return {}
        state: Dict[str, SymbolWatchState] = {}
        for sym, val in raw.items():
            if isinstance(val, dict):
                state[sym.upper()] = SymbolWatchState.from_dict(val)
        return state
    except Exception as exc:
        logger.warning(
            "Failed to load watch_state.json (%s) — using empty state.", exc
        )
        return {}


def save_watch_state(
    state: Dict[str, SymbolWatchState],
    path: Path,
) -> None:
    """Persist per-symbol watch state to disk atomically.

    Parameters
    ----------
    state :
        Dict mapping uppercase ticker → ``SymbolWatchState``.
    path :
        Destination file path.  Written via write-to-temp-then-rename so
        that a crash mid-write leaves the previous state intact.  Parent
        directory is created if absent.  Any write failure is logged as
        WARNING and silently ignored (CONSTRAINT #6 — the pipeline must
        never crash over a failed state write).
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {sym: st.to_dict() for sym, st in state.items()}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.rename(path)
        logger.debug("watch_state.json written to '%s' (%d symbols).", path, len(state))
    except Exception as exc:
        logger.warning(
            "Failed to save watch_state.json to '%s' (%s) — state not persisted.",
            path, exc,
        )


# ---------------------------------------------------------------------------
# Alert body helpers
# ---------------------------------------------------------------------------


def _short_rationale(rationale: str, max_chars: int = _RATIONALE_MAX_CHARS) -> str:
    """Return the first sentence of a rationale string, capped at max_chars.

    Looks for the first sentence-terminal punctuation (``.``, ``!``, ``?``)
    within the first ``max_chars`` characters.  Falls back to truncation with
    a ``…`` suffix when none is found.
    """
    if not rationale:
        return ""
    for i, ch in enumerate(rationale[:max_chars]):
        if ch in ".!?":
            return rationale[: i + 1]
    if len(rationale) <= max_chars:
        return rationale
    return rationale[:max_chars].rstrip() + "…"


def _build_action_change_alert(
    rec: Any,
    prev_action: str,
    rule: WatchRule,
) -> WatchAlert:
    """Construct a ``WatchAlert`` for an ``action_change`` trigger.

    The alert body includes the symbol, the action transition, conviction
    score, suggested position size, and a brief rationale excerpt.
    """
    sym: str = rec.symbol
    curr_action: str = str(rec.action or "").upper()
    title = f"InvestYo 🔄 {sym}: {prev_action} → {curr_action}"
    body_lines = [
        f"{sym}: Action changed {prev_action} → {curr_action}",
        (
            f"Conviction: {rec.conviction:.2f}  "
            f"|  Position: {rec.suggested_position_pct * 100:.1f}%"
        ),
    ]
    rat = _short_rationale(getattr(rec, "rationale", "") or "")
    if rat:
        body_lines.append(f"Rationale: {rat}")
    return WatchAlert(
        symbol=sym,
        rule_type="action_change",
        priority=rule.priority,
        title=title,
        message="\n".join(body_lines),
        trigger_detail=f"{prev_action} → {curr_action}",
    )


def _build_conviction_alert(
    rec: Any,
    threshold: float,
    direction: str,
    rule: WatchRule,
) -> WatchAlert:
    """Construct a ``WatchAlert`` for a ``conviction_above`` or ``conviction_below`` trigger.

    Parameters
    ----------
    direction : ``"above"`` or ``"below"``.
    """
    sym: str = rec.symbol
    emoji = "🎯" if direction == "above" else "⬇"
    cmp_str = "≥" if direction == "above" else "<"
    title = (
        f"InvestYo {emoji} {sym}: "
        f"Conviction {rec.conviction:.2f} {cmp_str} {threshold}"
    )
    body_lines = [
        f"{sym}: Conviction {rec.conviction:.3f} {cmp_str} threshold {threshold}",
        (
            f"Action: {rec.action}  "
            f"|  Position: {rec.suggested_position_pct * 100:.1f}%"
        ),
    ]
    rat = _short_rationale(getattr(rec, "rationale", "") or "")
    if rat:
        body_lines.append(f"Rationale: {rat}")
    return WatchAlert(
        symbol=sym,
        rule_type=f"conviction_{direction}",
        priority=rule.priority,
        title=title,
        message="\n".join(body_lines),
        trigger_detail=(
            f"conviction={rec.conviction:.3f} {cmp_str} threshold={threshold}"
        ),
    )


# ---------------------------------------------------------------------------
# Core evaluation engine
# ---------------------------------------------------------------------------


def evaluate_watch_rules(
    rules: List[WatchRule],
    recommendations: List[Any],
    prev_state: Dict[str, SymbolWatchState],
) -> Tuple[List[WatchAlert], Dict[str, SymbolWatchState]]:
    """Evaluate all watch rules against the current run's recommendations.

    This function embodies the no-lookahead contract:

    * ``prev_state`` contains data from the END of the **previous** run.
    * ``recommendations`` is the advisory output from the **just-completed**
      run (already causal — all indicator/forecast computation is finished).
    * The resulting ``new_state`` is derived solely from ``recommendations``
      and is saved AFTER alerts fire, becoming ``prev_state`` on the next call.
    * No market-data fetching, model inference, or future-dated computation
      occurs here — this is pure comparison logic over already-computed outputs.

    Parameters
    ----------
    rules :
        Parsed ``WatchRule`` objects from ``load_watch_rules()``.
    recommendations :
        Current run's advisory outputs, duck-typed: each object must expose
        ``.symbol``, ``.action``, ``.conviction``, ``.suggested_position_pct``,
        and ``.rationale`` attributes.
    prev_state :
        Per-symbol state from the previous run.  Pass ``{}`` on the first run.

    Returns
    -------
    (alerts, new_state)
        ``alerts``    — ``WatchAlert`` list ready for ``dispatch_watch_alerts()``.
        ``new_state`` — Updated per-symbol state for ``save_watch_state()``.
    """
    now_ts = datetime.now(timezone.utc).isoformat()

    # Build base new_state from current recommendations.
    # alerted_conviction_above/below are populated below as rules are evaluated.
    new_state: Dict[str, SymbolWatchState] = {}
    for rec in recommendations:
        sym = rec.symbol.upper()
        new_state[sym] = SymbolWatchState(
            action=str(rec.action or "").upper(),
            conviction=float(rec.conviction),
            alerted_conviction_above={},
            alerted_conviction_below={},
            timestamp=now_ts,
        )

    if not rules:
        # No rules configured → nothing to evaluate; still return updated state
        # so the file advances on every run (keeps timestamps fresh).
        return [], new_state

    # Index current recommendations by uppercase symbol for O(1) lookup.
    rec_by_sym: Dict[str, Any] = {r.symbol.upper(): r for r in recommendations}

    alerts: List[WatchAlert] = []

    for rule in rules:
        try:
            # Determine which symbols this rule applies to.
            if rule.symbol == "*":
                target_symbols: List[str] = list(rec_by_sym.keys())
            else:
                target_symbols = [rule.symbol] if rule.symbol in rec_by_sym else []

            for sym in target_symbols:
                rec = rec_by_sym[sym]
                ps: SymbolWatchState = prev_state.get(sym, SymbolWatchState())
                ns: SymbolWatchState = new_state[sym]

                if rule.alert_on == "action_change":
                    _evaluate_action_change(rec, ps, rule, alerts)

                elif rule.alert_on == "conviction_above":
                    # threshold is guaranteed non-None by load_watch_rules validation
                    assert rule.threshold is not None
                    _evaluate_conviction_above(rec, ps, rule, ns, alerts)

                elif rule.alert_on == "conviction_below":
                    assert rule.threshold is not None
                    _evaluate_conviction_below(rec, ps, rule, ns, alerts)

        except Exception as exc:
            # Dead-letter pattern (CONSTRAINT #6): one broken rule must not
            # prevent other rules from firing or the pipeline from continuing.
            logger.warning(
                "Watch rule evaluation error (symbol=%s alert_on=%s): %s — skipped.",
                rule.symbol,
                rule.alert_on,
                exc,
            )

    return alerts, new_state


def _evaluate_action_change(
    rec: Any,
    ps: SymbolWatchState,
    rule: WatchRule,
    alerts: List[WatchAlert],
) -> None:
    """Append an action_change alert if the advisory action flipped since last run.

    No alert is emitted on the very first run for a symbol (``ps.action == ""``)
    because there is no prior action to compare against.
    """
    curr_action = str(rec.action or "").upper()
    prev_action = str(ps.action or "").upper()
    if prev_action and curr_action != prev_action:
        alerts.append(_build_action_change_alert(rec, prev_action, rule))


def _evaluate_conviction_above(
    rec: Any,
    ps: SymbolWatchState,
    rule: WatchRule,
    ns: SymbolWatchState,
    alerts: List[WatchAlert],
) -> None:
    """Edge-trigger: fires once when conviction crosses ABOVE threshold.

    Updates ``ns.alerted_conviction_above[tkey]`` to reflect the current
    state so the next call can detect the edge correctly.
    """
    tkey = str(rule.threshold)
    was_above: bool = ps.alerted_conviction_above.get(tkey, False)
    is_above: bool = float(rec.conviction) >= rule.threshold  # type: ignore[arg-type]
    if is_above and not was_above:
        alerts.append(_build_conviction_alert(rec, rule.threshold, "above", rule))  # type: ignore[arg-type]
    # Update new state regardless — tracks the current condition for next run.
    ns.alerted_conviction_above[tkey] = is_above


def _evaluate_conviction_below(
    rec: Any,
    ps: SymbolWatchState,
    rule: WatchRule,
    ns: SymbolWatchState,
    alerts: List[WatchAlert],
) -> None:
    """Edge-trigger: fires once when conviction crosses BELOW threshold.

    Updates ``ns.alerted_conviction_below[tkey]`` to reflect the current
    state so the next call can detect the edge correctly.
    """
    tkey = str(rule.threshold)
    was_below: bool = ps.alerted_conviction_below.get(tkey, False)
    is_below: bool = float(rec.conviction) < rule.threshold  # type: ignore[arg-type]
    if is_below and not was_below:
        alerts.append(_build_conviction_alert(rec, rule.threshold, "below", rule))  # type: ignore[arg-type]
    ns.alerted_conviction_below[tkey] = is_below


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def _fetch_alert_commentary(alert: WatchAlert, provider: Any = None) -> Optional[str]:
    """Return the LLM commentary body for ``alert``, or ``None``.

    ``provider`` is an already-built alert provider (the dispatcher builds one
    per batch); ``None`` leaves the per-call resolution to the generator.

    ``None`` means "send the template text alone": the master switch is off,
    no provider is configured, the call failed or the answer was malformed.
    Never raises (CONSTRAINT #6).  Lazy import keeps the SDK reach off the
    module's top level.
    """
    if not getattr(settings, "LLM_COMMENTARY_ENABLED", False):
        return None
    try:
        from llm.commentary import generate_alert_commentary  # noqa: PLC0415

        extra: Dict[str, Any] = {} if provider is None else {"provider": provider}
        enrich = generate_alert_commentary(
            alert_skeleton={
                "symbol": alert.symbol,
                "rule_type": alert.rule_type,
                "priority": alert.priority,
                "trigger_detail": alert.trigger_detail,
                "template": alert.message,
            },
            context={},
            **extra,
        )
        return None if enrich is None else str(enrich.body)
    except Exception as exc:
        logger.debug(
            "LLM watch-alert augmentation soft-failed for %s: %s",
            alert.symbol,
            exc,
        )
        return None


def _send_one_alert(
    alert: WatchAlert,
    commentary: Optional[str],
    dashboard_url: Optional[str],
    notify: Any,
) -> bool:
    """Push one alert: template, then (append-only) commentary, then the
    dashboard link.  Shared by the synchronous and background paths so they
    cannot drift.  Returns True when the push call was made without raising.
    """
    try:
        msg = alert.message
        if commentary:
            msg = f"{msg}\n\n\U0001f4dd {commentary}"
        if dashboard_url:
            msg = f"{msg}\n\n\U0001f4ca Dashboard: {dashboard_url}"
        notify(title=alert.title, message=msg, priority=alert.priority)
        logger.info(
            "Watch alert dispatched — symbol=%s rule=%s detail=%s",
            alert.symbol,
            alert.rule_type,
            alert.trigger_detail,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to dispatch watch alert for %s (%s): %s",
            alert.symbol,
            alert.rule_type,
            exc,
        )
        return False


def dispatch_watch_alerts(
    alerts: List[WatchAlert],
    *,
    dashboard_url: Optional[str] = None,
) -> None:
    """Dispatch fired alerts as ntfy push notifications, synchronously.

    Calls ``alerting.notify()`` for each alert.  When ``ALERT_NTFY_TOPIC`` is unset
    ``notify()`` is already a no-op, so this function is silently inert with
    no ntfy configuration.  Each per-alert dispatch is individually wrapped in
    try/except — a network failure on one alert never blocks the rest
    (CONSTRAINT #6).  LLM commentary (when on) is fetched serially here; the
    daemon uses :func:`submit_watch_alerts` instead so a cycle never waits on it.

    Parameters
    ----------
    alerts :
        ``WatchAlert`` objects to dispatch; empty list is a silent no-op.
    dashboard_url :
        Optional deep-link URL (e.g. ``"http://localhost:8501"``) appended to
        each notification body so the operator can jump to the dashboard.
        Secrets must NOT be embedded here.
    """
    if not alerts:
        return

    # Import inline to avoid a module-level circular dependency and to allow
    # tests to monkeypatch alerting.notify cleanly (the import happens fresh
    # on every call so the mock is resolved at dispatch time).
    from alerting import notify  # noqa: PLC0415

    for alert in alerts:
        _send_one_alert(alert, _fetch_alert_commentary(alert), dashboard_url, notify)


# ---------------------------------------------------------------------------
# Background dispatch (alerts with LLM commentary, off the cycle)
# ---------------------------------------------------------------------------


def alert_commentary_configured() -> bool:
    """True when watch alerts would actually call an LLM: the commentary
    master switch is on and the alert provider's key is set.  Cheap (no SDK
    import, no client built); never raises."""
    try:
        if not getattr(settings, "LLM_COMMENTARY_ENABLED", False):
            return False
        choice = (getattr(settings, "LLM_COMMENTARY_ALERT_PROVIDER", "") or "").lower()
        if choice == "claude":
            return bool(getattr(settings, "ANTHROPIC_API_KEY", None))
        if choice == "gemini":
            return bool(getattr(settings, "GEMINI_API_KEY", None))
        return False
    except Exception:
        return False


def background_alerts_active() -> bool:
    """True when ``run_watch_engine`` should submit alerts to the background
    dispatcher instead of dispatching them in the cycle."""
    try:
        return bool(
            getattr(settings, "LLM_COMMENTARY_ALERT_BACKGROUND", True)
            and alert_commentary_configured()
        )
    except Exception:
        return False


_STOP = object()


class _AlertDispatcher:
    """One daemon thread that turns queued alert batches into pushes.

    For each batch it fetches commentary for every alert concurrently, waits at
    most ``LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS``, then pushes every alert
    in its original order: with commentary when it arrived in time, else as the
    template alone.  Every wait is bounded; all shared state is lock-guarded.

    * The concurrency cap is one dispatcher-wide semaphore, so a straggler call
      from a batch that hit its deadline still counts against the next batch.
      It is resized at the start of a batch when the (live-applied) setting
      changed; see ``_resize_slots``.
    * ``_unsent`` is changed in exactly two places: ``submit`` adds a batch,
      ``_finish_batch`` releases it, and only AFTER the batch's summary line is
      logged, so ``drain``/``flush`` never return before the summary exists.
    * ``close`` (shutdown flush) is terminal: a later ``submit`` sends the
      template text synchronously instead of queueing onto a dying thread.
    """

    def __init__(self) -> None:
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._cond = threading.Condition()
        self._unsent = 0  # alerts in submitted, not-yet-finished batches (guarded by _cond)
        # Spool entries of submitted, not-yet-finished batches (guarded by _cond): a
        # replay must never push an alert this dispatcher is already sending.
        self._inflight: "set[Path]" = set()
        self.replay_lock = threading.Lock()  # one replay at a time; see replay_spooled_alerts
        self._abort = threading.Event()  # flush / stop: stop waiting on the LLM
        self._thread: Optional[threading.Thread] = None
        self._thread_lock = threading.Lock()  # guards _thread, _stopped, _closed and the put
        self._stopped = False
        self._closed = False
        try:
            slots = int(getattr(settings, "LLM_COMMENTARY_ALERT_MAX_CONCURRENCY", 4) or 1)
        except Exception:
            slots = 4
        self._slots_lock = threading.Lock()
        self._slots_size = max(1, slots)
        self._slots = threading.BoundedSemaphore(self._slots_size)

    # -- lifecycle ---------------------------------------------------------

    def submit(
        self,
        alerts: List[WatchAlert],
        dashboard_url: Optional[str],
        spool_paths: Optional[List[Path]] = None,
        template_only: bool = False,
    ) -> None:
        """Queue a batch.  After ``close``/``stop`` the alerts are sent at once
        as template text on the calling thread (logged): never lost, never
        queued onto a thread that is about to die.

        ``spool_paths`` (one per alert, see ``watch_alert_spool``) are the batch's
        write-ahead entries: each is removed right after its alert is pushed, and
        the paths count as in flight until the batch is finished.  ``template_only``
        skips the commentary phase (a replay)."""
        paths: Optional[List[Path]] = list(spool_paths) if spool_paths else None
        if paths is not None and len(paths) != len(alerts):
            logger.warning(
                "Watch alert dispatcher: %d spool path(s) for %d alert(s); spool entries ignored.",
                len(paths), len(alerts),
            )
            paths = None
        with self._thread_lock:
            queued = not (self._stopped or self._closed)
            if queued:
                if self._thread is None or not self._thread.is_alive():
                    thread = threading.Thread(
                        target=self._run, name="WatchAlertDispatcher", daemon=True
                    )
                    thread.start()
                    self._thread = thread
                with self._cond:
                    self._unsent += len(alerts)
                    if paths:
                        self._inflight.update(paths)
                self._queue.put((list(alerts), dashboard_url, paths, template_only))
        if not queued:
            logger.warning(
                "Watch alert dispatcher is closed; sending %d alert(s) now as template text.",
                len(alerts),
            )
            dispatch_watch_alerts_template_only(alerts, dashboard_url, spool_paths=paths)

    def is_inflight(self, path: Path) -> bool:
        """Whether ``path`` belongs to a submitted batch that is not finished."""
        with self._cond:
            return path in self._inflight

    def _finish_batch(self, n: int, paths: Optional[List[Path]] = None) -> None:
        with self._cond:
            self._unsent = max(0, self._unsent - n)
            if paths:
                # Entries that survived (the batch failed before pushing them) are no
                # longer being sent: the next replay may take them.
                self._inflight.difference_update(paths)
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            alerts, dashboard_url, paths, template_only = item
            try:
                self._process(alerts, dashboard_url, paths, template_only)
            except Exception as exc:  # noqa: BLE001 - a bug here must not kill the thread
                logger.warning("Watch alert dispatcher batch failed: %s", exc)
            finally:
                self._finish_batch(len(alerts), paths)

    # -- one batch ---------------------------------------------------------

    def _process(
        self,
        alerts: List[WatchAlert],
        dashboard_url: Optional[str],
        spool_paths: Optional[List[Path]] = None,
        template_only: bool = False,
    ) -> None:
        started = time.monotonic()
        n = len(alerts)
        try:
            from alerting import notify  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Watch alerts NOT sent (%d): alerting unavailable: %s%s", n, exc,
                " (they stay in the spool and are replayed later)" if spool_paths else "",
            )
            return
        results: List[Optional[str]] = [None] * n
        finished = [threading.Event() for _ in range(n)]
        failed = [False] * n
        if template_only:
            for ev in finished:
                ev.set()  # a replay carries no commentary: nothing to wait for
        elif alert_commentary_configured() and not self._abort.is_set():
            try:
                self._fetch_all(alerts, results, finished, failed)
            except Exception as exc:  # noqa: BLE001 - degrade to template text for the whole batch
                logger.warning(
                    "Watch alert commentary phase failed (%s); sending %d alert(s) as template text.",
                    exc,
                    n,
                )
                for idx in range(n):
                    results[idx] = None
                    failed[idx] = True
                    finished[idx].set()
        with_commentary = deadline_n = failed_n = 0
        for idx, alert in enumerate(alerts):
            # Read the flag once: a straggler may set it between two reads, which
            # would count the alert as neither deadline nor failed.
            done = finished[idx].is_set()
            body = results[idx] if done else None
            if body:
                with_commentary += 1
            elif not done:
                deadline_n += 1
            elif failed[idx]:
                failed_n += 1
            _send_one_alert(alert, body, dashboard_url, notify)
            if spool_paths:
                # The push was made: its write-ahead entry has done its job.  Done per
                # alert, so a stop mid-batch leaves exactly the alerts not yet pushed.
                watch_alert_spool.remove(spool_paths[idx])
        if template_only:
            logger.warning(
                "Watch alerts replayed from the spool: %d (queued before the last stop), %.1fs",
                n, time.monotonic() - started,
            )
            return
        logger.info(
            "Watch alerts sent: %d (%d with commentary, %d template-only: %d deadline, %d failed), %.1fs",
            n,
            with_commentary,
            n - with_commentary,
            deadline_n,
            failed_n,
            time.monotonic() - started,
        )

    def _resize_slots(self, workers: int) -> threading.BoundedSemaphore:
        """Return the semaphore for this batch, replacing it when the live
        ``LLM_COMMENTARY_ALERT_MAX_CONCURRENCY`` differs from its size.  Workers
        of an earlier batch still hold (and release) the OLD semaphore, so during
        the switch the old stragglers plus the new cap can briefly overlap,
        bounded by old + new."""
        with self._slots_lock:
            if workers != self._slots_size:
                self._slots = threading.BoundedSemaphore(workers)
                self._slots_size = workers
            return self._slots

    @staticmethod
    def _resolve_batch_provider() -> Any:
        """Build the alert provider once for a whole batch (``None`` when it
        cannot be built: each call then resolves, and degrades, on its own)."""
        try:
            from llm.router import get_alert_provider  # noqa: PLC0415

            return get_alert_provider()
        except Exception as exc:  # noqa: BLE001 - template text is the fallback
            logger.debug("Watch alert provider could not be built for the batch: %s", exc)
            return None

    def _fetch_all(
        self,
        alerts: List[WatchAlert],
        results: List[Optional[str]],
        finished: List[threading.Event],
        failed: List[bool],
    ) -> None:
        workers = max(1, int(getattr(settings, "LLM_COMMENTARY_ALERT_MAX_CONCURRENCY", 4) or 1))
        slots = self._resize_slots(workers)
        provider = self._resolve_batch_provider()
        deadline = time.monotonic() + float(
            getattr(settings, "LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS", 60.0) or 60.0
        )
        work: "queue.Queue[int]" = queue.Queue()
        for idx in range(len(alerts)):
            work.put(idx)
        cancelled = threading.Event()

        def _worker() -> None:
            while not cancelled.is_set() and not self._abort.is_set():
                try:
                    idx = work.get_nowait()
                except queue.Empty:
                    return
                # Global slot, bounded by the batch deadline: no slot in time = template.
                if not slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    return
                try:
                    if cancelled.is_set() or self._abort.is_set():
                        return
                    body = _fetch_alert_commentary(alerts[idx], provider)
                    results[idx] = body
                    failed[idx] = body is None
                except Exception:  # noqa: BLE001 - _fetch already never raises
                    failed[idx] = True
                finally:
                    slots.release()
                finished[idx].set()

        try:
            for k in range(min(workers, len(alerts))):
                threading.Thread(
                    target=_worker, name=f"WatchAlertCommentary-{k}", daemon=True
                ).start()
            # Bounded wait, in slices so a flush can cut it short.  Alerts whose
            # commentary is not done when we stop waiting go out as the template
            # (an alert nobody started is counted as "deadline" too).
            while time.monotonic() < deadline and not self._abort.is_set():
                if all(ev.is_set() for ev in finished):
                    break
                time.sleep(0.02)
        finally:
            cancelled.set()

    # -- test / shutdown hooks --------------------------------------------

    def unsent(self) -> int:
        with self._cond:
            return self._unsent

    def wait_idle(self, timeout: float) -> bool:
        end = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._unsent > 0:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(timeout=left)
            return True

    def close(self) -> None:
        """Terminal (shutdown): stop waiting on the LLM and refuse new batches."""
        with self._thread_lock:
            self._closed = True
        self._abort.set()

    def stop(self, timeout: float = 2.0) -> None:
        with self._thread_lock:
            self._stopped = True
            thread = self._thread
        self._abort.set()
        self._queue.put(_STOP)
        if thread is not None:
            thread.join(timeout=timeout)


def dispatch_watch_alerts_template_only(
    alerts: List[WatchAlert],
    dashboard_url: Optional[str],
    spool_paths: Optional[List[Path]] = None,
) -> None:
    """Push ``alerts`` now, on the calling thread, as template text (no LLM).
    ``spool_paths`` (one per alert) are removed after each push, as the dispatcher does."""
    try:
        from alerting import notify  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        logger.error("Watch alerts NOT sent (%d): alerting unavailable: %s", len(alerts), exc)
        return
    for idx, alert in enumerate(alerts):
        _send_one_alert(alert, None, dashboard_url, notify)
        if spool_paths and idx < len(spool_paths):
            watch_alert_spool.remove(spool_paths[idx])


_dispatcher_lock = threading.Lock()
_DISPATCHER: Optional[_AlertDispatcher] = None


def _get_dispatcher() -> _AlertDispatcher:
    global _DISPATCHER
    with _dispatcher_lock:
        if _DISPATCHER is None:
            _DISPATCHER = _AlertDispatcher()
        return _DISPATCHER


def submit_watch_alerts(
    alerts: List[WatchAlert],
    *,
    dashboard_url: Optional[str] = None,
    spool_paths: Optional[List[Path]] = None,
) -> None:
    """Queue ``alerts`` for background dispatch and return at once.

    The dispatcher fetches commentary off the calling thread and pushes the
    alerts in order.  If it cannot be started, or has been closed by the
    shutdown flush, the alerts go out synchronously instead.  ``spool_paths``
    are the alerts' write-ahead entries (``watch_alert_spool.write_batch``),
    removed as each alert is pushed; an alert still in the spool when the
    process stops is replayed at the next start.  Never raises.
    """
    if not alerts:
        return
    try:
        _get_dispatcher().submit(alerts, dashboard_url, spool_paths=spool_paths)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert dispatcher unavailable (%s); sending synchronously.", exc)
        try:
            dispatch_watch_alerts(alerts, dashboard_url=dashboard_url)
            for path in spool_paths or ():
                watch_alert_spool.remove(path)
        except Exception as exc2:  # noqa: BLE001
            logger.warning("Synchronous watch alert fallback failed: %s", exc2)


def _delayed_alert(entry: "watch_alert_spool.SpoolEntry") -> WatchAlert:
    """The spooled alert with a closing line saying it is late.  The text is as of
    the time it was queued and is never refreshed: it says so instead."""
    try:
        when = datetime.fromisoformat(entry.queued_at).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        when = entry.queued_at
    note = f"Delayed: queued {when} and not sent before the daemon stopped."
    return replace(entry.alert, message=f"{entry.alert.message}\n\n{note}")


def replay_spooled_alerts() -> int:
    """Push the alerts a stopped process queued but did not push (br007).

    Reads the spool (``watch_alert_spool``), skips entries this process's
    dispatcher is already sending, and hands the rest to the dispatcher as a
    template-only batch (no commentary, labelled "Delayed"), so the caller never
    waits on a push.  Each entry is removed after its push, so a second replay
    finds nothing; one replay at a time per process.  Returns how many alerts it
    handed over.  Called at daemon start and at every watch evaluation (which
    also catches what a standalone process left behind).  Never raises."""
    try:
        d = _DISPATCHER
        if d is None and watch_alert_spool.pending_count() == 0:
            return 0  # the common case: nothing spooled, and no dispatcher thread to start
        d = _get_dispatcher()
        with d.replay_lock:
            # Entries are read INSIDE the lock, and "not in flight" is checked before
            # "still on disk": a batch removes its file before it stops being in flight,
            # so an entry that passes both is really orphaned, never mid-push.
            fresh = [
                e for e in watch_alert_spool.load_entries()
                if not d.is_inflight(e.path) and e.path.exists()
            ]
            if not fresh:
                return 0
            by_url: Dict[Optional[str], List["watch_alert_spool.SpoolEntry"]] = {}
            for entry in fresh:
                by_url.setdefault(entry.dashboard_url, []).append(entry)
            for url, group in by_url.items():
                d.submit(
                    [_delayed_alert(e) for e in group], url,
                    spool_paths=[e.path for e in group], template_only=True,
                )
            logger.warning(
                "Watch alert spool: replaying %d alert(s) that were queued but not pushed "
                "before the last stop.", len(fresh),
            )
            return len(fresh)
    except Exception as exc:  # noqa: BLE001 - never fail a cycle or a daemon start
        logger.warning("Watch alert spool replay failed (non-critical): %s", exc)
        return 0


def drain_watch_alerts(timeout: float = 10.0) -> bool:
    """Wait (bounded) until every submitted batch has been pushed and its summary
    logged.  Test hook and operational helper; True when nothing is left."""
    d = _DISPATCHER
    return True if d is None else d.wait_idle(timeout)


def flush_watch_alerts(timeout: float) -> int:
    """Shutdown flush (terminal): stop waiting on the LLM, push the queued alerts
    as template text, and wait at most ``timeout`` seconds.  The dispatcher stays
    closed afterwards: a later submit is sent synchronously as template text.
    Returns how many alerts of unfinished batches were left (logged as a
    WARNING, never hidden; a batch counts until it is fully sent).  Never raises."""
    d = _DISPATCHER
    if d is None:
        return 0
    try:
        d.close()
        d.wait_idle(timeout)
        left = d.unsent()
        if left:
            spooled = watch_alert_spool.pending_count()
            logger.warning(
                "Watch alert flush: %d queued alert(s) not sent within %.1fs of shutdown; "
                "%s alert(s) are in the spool and replay at the next start.",
                left,
                max(0.0, timeout),
                "an unknown number of" if spooled is None else spooled,
            )
        return left
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert flush failed: %s", exc)
        return 0


def reset_watch_alert_dispatcher() -> None:
    """Stop and forget the dispatcher (tests): no live thread or queued batch
    is left behind, and nothing can start a new thread on it afterwards."""
    global _DISPATCHER
    with _dispatcher_lock:
        d, _DISPATCHER = _DISPATCHER, None
    if d is not None:
        d.stop()
