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

A symbol missing from a cycle keeps its last record, with ``timestamp`` still
the last time it was seen, and is dropped after 5 trading days.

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
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from settings import settings
from shared import market_hours
from shared.advice_label import is_watch_only

try:  # POSIX only; the cross-process outbox lock degrades to the thread lock without it
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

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

    parsed = parse_watch_rules(raw_rules)
    logger.info("Loaded %d watch rule(s) from '%s'.", len(parsed), p)
    return parsed


def parse_watch_rules(raw_rules: List[Any]) -> List[WatchRule]:
    """Validate raw YAML rule mappings into ``WatchRule``s, skipping (with a
    WARNING) every one the engine could not use. Shared with the MCP
    ``update_watch_rules`` tool, so it never saves a rule this would skip."""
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


def _shown_action(rec: Any) -> str:
    """The headline of a watch-only call, else the upper-cased action."""
    headline = getattr(rec, "headline", None)
    return str(headline) if is_watch_only(headline) else str(rec.action or "").upper()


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
    # The wording shown (shared/advice_label.py): an unproven BUY reads "Watch
    # only: not proven". The watch STATE keeps the raw action, so what counts as
    # a change is unchanged.
    curr_action: str = _shown_action(rec)
    title = f"InvestYo 🔄 {sym}: {prev_action} → {curr_action}"
    body_lines = [
        f"{sym}: Action changed {prev_action} → {curr_action}",
        (
            f"Conviction: {rec.conviction:.2f}  "
            f"|  Position: {rec.suggested_position_pct * 100:.1f}%"
        ),
    ]
    note = str(getattr(rec, "evidence_note", "") or "")
    if note and is_watch_only(getattr(rec, "headline", None)):
        body_lines.append(f"Why: {note}")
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
# Digest: one push for a burst (2026-12-21)
# ---------------------------------------------------------------------------

#: ``WatchAlert.rule_type`` of a digest. No LLM commentary is fetched for it.
DIGEST_RULE_TYPE = "digest"
#: Symbols named per group line before "+N more".
_DIGEST_SYMBOLS_PER_LINE = 15
#: Keep the body well under ntfy's 4,096-byte message limit (longer bodies
#: become an attachment on the phone).
_DIGEST_MAX_CHARS = 3000
#: ntfy priorities, lowest to highest; a digest takes its members' highest.
_PRIORITY_ORDER = ("min", "low", "default", "high", "urgent", "max")
_THRESHOLD_RE = re.compile(r"threshold=([0-9.]+)")


def _priority_rank(priority: str) -> int:
    p = str(priority or "default").strip().lower()
    aliases = {"1": "min", "2": "low", "3": "default", "4": "high", "5": "urgent"}
    p = aliases.get(p, p)
    return _PRIORITY_ORDER.index(p) if p in _PRIORITY_ORDER else _PRIORITY_ORDER.index("default")


def _digest_group(alert: WatchAlert) -> str:
    """The digest line an alert belongs to: its transition or its threshold."""
    if alert.rule_type == "action_change":
        return alert.trigger_detail or "action change"
    m = _THRESHOLD_RE.search(alert.trigger_detail or "")
    thr = m.group(1) if m else "?"
    if alert.rule_type == "conviction_above":
        return f"Conviction ≥ {thr}"
    if alert.rule_type == "conviction_below":
        return f"Conviction < {thr}"
    return alert.rule_type


def digest_watch_alerts(
    alerts: List[WatchAlert], threshold: Optional[int] = None
) -> List[WatchAlert]:
    """``alerts`` unchanged when there are at most ``threshold`` of them, else
    ONE digest ``WatchAlert`` naming every member, grouped by transition.

    ``threshold`` defaults to ``settings.WATCH_ALERT_DIGEST_THRESHOLD``; 0
    never digests. The digest goes through the same dispatch, outbox and
    ``[Delayed]`` retry as any alert; it takes its members' highest priority
    and gets no LLM commentary. Every member symbol is named (up to
    ``_DIGEST_SYMBOLS_PER_LINE`` per group, then "+N more"); nothing is
    dropped silently. Never raises: on any error the alerts are returned
    unchanged.
    """
    try:
        if threshold is None:
            threshold = int(getattr(settings, "WATCH_ALERT_DIGEST_THRESHOLD", 0) or 0)
        if threshold <= 0 or len(alerts) <= threshold:
            return list(alerts)
        groups: Dict[str, List[str]] = {}
        group_rank: Dict[str, int] = {}
        kinds: Dict[str, int] = {}
        for a in alerts:
            g = _digest_group(a)
            groups.setdefault(g, []).append(a.symbol)
            group_rank[g] = max(group_rank.get(g, 0), _priority_rank(a.priority))
            kinds[a.rule_type] = kinds.get(a.rule_type, 0) + 1
        n = len(alerts)
        kind_txt = ", ".join(
            f"{c} {k.replace('_', ' ')}" for k, c in sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0]))
        )
        lines = [f"{n} watch alerts this cycle ({kind_txt})."]
        # Highest-priority groups first, then the largest (batch review 32 br017:
        # truncation cuts from the end, so a lone high-priority alert must never
        # sit there); counts are distinct symbols, the names shown (br018).
        uniq_by_group = {g: sorted(dict.fromkeys(syms)) for g, syms in groups.items()}
        for group, uniq in sorted(uniq_by_group.items(),
                                  key=lambda kv: (-group_rank[kv[0]], -len(kv[1]), kv[0])):
            shown = ", ".join(uniq[:_DIGEST_SYMBOLS_PER_LINE])
            more = f" +{len(uniq) - _DIGEST_SYMBOLS_PER_LINE} more" if len(uniq) > _DIGEST_SYMBOLS_PER_LINE else ""
            lines.append(f"{group} ({len(uniq)}): {shown}{more}")
        body = "\n".join(lines)
        if len(body) > _DIGEST_MAX_CHARS:
            body = body[: _DIGEST_MAX_CHARS - 40].rsplit("\n", 1)[0] + "\n(truncated: see the dashboard)"
        priority = max((a.priority for a in alerts), key=_priority_rank)
        detail = "digest of " + str(n) + ": " + "; ".join(
            f"{g}={len(u)}" for g, u in sorted(uniq_by_group.items())
        )
        logger.info("Watch alerts: %d alerts this cycle sent as one digest (threshold %d).", n, threshold)
        return [WatchAlert(
            symbol="*",
            rule_type=DIGEST_RULE_TYPE,
            priority=priority,
            title=f"InvestYo 🔔 {n} watch alerts",
            message=body,
            trigger_detail=detail,
        )]
    except Exception as exc:  # noqa: BLE001 - never lose alerts over a digest bug
        logger.warning("Watch alert digest failed (%s); sending %d alert(s) one by one.", exc, len(alerts))
        return list(alerts)


# ---------------------------------------------------------------------------
# Core evaluation engine
# ---------------------------------------------------------------------------


#: Trading days an absent symbol's last state stays comparable.
_ABSENT_STATE_TRADING_DAYS = 5


def _carry_absent_state(
    prev_state: Dict[str, SymbolWatchState],
    present: Any,
    now: datetime,
) -> Dict[str, SymbolWatchState]:
    """States of symbols missing from this cycle, kept so a change across the
    gap still alerts and a sustained level does not alert twice.

    ``timestamp`` stays the last time the symbol was seen. An entry without a
    readable one starts its clock now. It is dropped after
    ``_ABSENT_STATE_TRADING_DAYS`` NYSE sessions, or when the trading calendar
    is unavailable: an age that cannot be measured must not drive an alert.
    """
    today = market_hours.et_session_date(now)
    carried: Dict[str, SymbolWatchState] = {}
    for sym, state in prev_state.items():
        if sym in present:
            continue
        try:
            seen = datetime.fromisoformat(state.timestamp)
        except (TypeError, ValueError):
            carried[sym] = replace(state, timestamp=now.isoformat())
            continue
        last_day = market_hours.nyse_session_after(
            market_hours.et_session_date(seen), _ABSENT_STATE_TRADING_DAYS
        )
        if last_day is not None and today <= last_day:
            carried[sym] = state
    return carried


def evaluate_watch_rules(
    rules: List[WatchRule],
    recommendations: List[Any],
    prev_state: Dict[str, SymbolWatchState],
    *,
    now: Optional[datetime] = None,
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
    now :
        Current time (UTC); defaults to the clock.

    Returns
    -------
    (alerts, new_state)
        ``alerts``    — ``WatchAlert`` list ready for ``dispatch_watch_alerts()``.
        ``new_state`` — Updated per-symbol state for ``save_watch_state()``,
        including recently seen symbols absent from this run.
    """
    now = now or datetime.now(timezone.utc)
    now_ts = now.isoformat()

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

    new_state.update(_carry_absent_state(prev_state, new_state, now))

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
    # A watch-only call (shared/advice_label.py: no proven edge, or sized at 0%)
    # is never "high conviction". It is recorded as NOT above, so the alert
    # still fires once on the day the same call becomes a real BUY.
    is_above: bool = (
        float(rec.conviction) >= rule.threshold  # type: ignore[operator]
        and not is_watch_only(getattr(rec, "headline", None))
    )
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
    if alert.rule_type == DIGEST_RULE_TYPE:
        return None  # a digest is a list, not one call for the LLM to comment on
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
    cannot drift.  Returns False when ``notify`` returned False or raised (``None`` counts as
    sent); on False both the live dispatcher (when a topic is configured) and
    the outbox replay keep the entry.
    """
    try:
        msg = alert.message
        if commentary:
            msg = f"{msg}\n\n\U0001f4dd {commentary}"
        if dashboard_url:
            msg = f"{msg}\n\n\U0001f4ca Dashboard: {dashboard_url}"
        ok = notify(title=alert.title, message=msg, priority=alert.priority)
        logger.info(
            "Watch alert dispatched — symbol=%s rule=%s detail=%s",
            alert.symbol,
            alert.rule_type,
            alert.trigger_detail,
        )
        return ok is not False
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
        if not _send_one_alert(alert, _fetch_alert_commentary(alert), dashboard_url, notify):
            _keep_failed_sync_push(alert, dashboard_url)


def _keep_failed_sync_push(alert: WatchAlert, dashboard_url: Optional[str]) -> None:
    """A push the synchronous path failed (a topic configured, ntfy down) goes
    to the outbox and the dispatcher's kept set, exactly like a failed
    background push: the next cycle retries it as ``[Delayed]`` and a daemon
    restart replays it, within ``WATCH_ALERT_OUTBOX_MAX_AGE_HOURS`` (batch review
    30 br008; the operator's br004 decision of 2026-12-18: a late alert beats a
    lost one, since the watch state is saved and the edge will not fire again).
    Without a topic a push can never succeed, so nothing is kept. Never raises."""
    try:
        if not (getattr(settings, "ALERT_NTFY_TOPIC", "") or "").strip():
            return
        entries = _outbox_entries_for([alert], dashboard_url)
        if not _outbox_add(entries):
            logger.warning("Watch alert for %s (%s) failed and could not be kept: it is lost",
                           alert.symbol, alert.rule_type)
            return
        _get_dispatcher().keep_failed(entries[0]["id"], alert, dashboard_url)
        logger.warning("Watch alert push failed for %s (%s); kept in the outbox and retried, marked Delayed, "
                       "at the next cycle (or replayed at the next daemon start)", alert.symbol, alert.rule_type)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert for %s not kept after a failed push: %s", alert.symbol, exc)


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


# ---------------------------------------------------------------------------
# Durable outbox for the background dispatcher (batch review 28 br007)
# ---------------------------------------------------------------------------
#
# Watch rules are edge-triggered and ``run_watch_engine`` saves the watch state
# right after queueing a batch, so an alert still sitting in the dispatcher's
# in-memory queue when the daemon stops (restart, deploy, crash, SIGKILL) would
# never fire again.  Every queued alert is therefore written to a small JSON
# file BEFORE it is queued and removed AFTER its push was attempted;
# ``replay_watch_alert_outbox`` sends what is left at the next daemon start.
# Delivery is at-least-once: a stop between the ntfy POST and the removal
# resends that one alert, marked "Delayed".  Accepted (a duplicate beats a
# lost edge).

_OUTBOX_FILENAME = "watch_alert_outbox.json"
_OUTBOX_VERSION = 1
_outbox_lock = threading.Lock()


def _outbox_path() -> Path:
    """Outbox location, resolved at call time (tests redirect ``OUTPUT_DIR``)."""
    return Path(settings.OUTPUT_DIR) / _OUTBOX_FILENAME


_OUTBOX_FLOCK_TIMEOUT_SECONDS = 5.0
_OUTBOX_FLOCK_POLL_SECONDS = 0.05


@contextlib.contextmanager
def _outbox_flock(path: Path) -> Iterator[None]:
    """Cross-process lock on a sidecar ``<outbox>.lock`` (a fallback subprocess
    cycle writes the same file).  Held inside ``_outbox_lock``.  Bounded: tries
    without blocking for ``_OUTBOX_FLOCK_TIMEOUT_SECONDS`` then raises
    ``TimeoutError`` (callers treat it as a failed add / skipped remove)."""
    if fcntl is None:  # pragma: no cover - non-POSIX
        yield
        return
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+")  # noqa: SIM115 - closed in the finally below
    try:
        deadline = time.monotonic() + _OUTBOX_FLOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"watch alert outbox lock {lock_path} busy") from None
                time.sleep(_OUTBOX_FLOCK_POLL_SECONDS)
        try:
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        fh.close()


def _outbox_load_locked(path: Path) -> List[Dict[str, Any]]:
    """Read the outbox (caller holds the locks).  Missing -> ``[]``.  Content
    that is not valid JSON / UTF-8 / the expected shape -> WARNING and the file
    is kept as ``.corrupt-<stamp>``.  An ``OSError`` (could not read) is
    RAISED: a file we could not read is never overwritten."""
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        alerts = raw.get("alerts") if isinstance(raw, dict) else None
        if not isinstance(alerts, list):
            raise ValueError("no 'alerts' list")
        return list(alerts)
    except ValueError as exc:  # JSONDecodeError, UnicodeDecodeError, schema
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        kept = path.with_name(f"{path.name}.corrupt-{stamp}")
        logger.warning(
            "Watch alert outbox %s is unreadable (%s); keeping it as %s and starting empty.",
            path,
            exc,
            kept,
        )
        try:
            os.replace(path, kept)
        except Exception as exc2:  # noqa: BLE001
            logger.warning("Could not set the corrupt watch alert outbox aside: %s", exc2)
        return []


def _outbox_write_locked(path: Path, entries: List[Dict[str, Any]]) -> None:
    """Atomic, durable write (fsynced temp file in the same dir + ``os.replace``);
    an empty outbox removes the file.  Raises on failure; callers catch."""
    if not entries:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"version": _OUTBOX_VERSION, "alerts": entries}, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except Exception:  # noqa: BLE001 - gone after a successful replace
            pass


def _outbox_load() -> List[Dict[str, Any]]:
    """All outbox entries.  Never raises."""
    try:
        path = _outbox_path()
        if not path.exists():
            return []
        with _outbox_lock, _outbox_flock(path):
            return _outbox_load_locked(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert outbox read failed: %s", exc)
        return []


def _outbox_add(entries: List[Dict[str, Any]]) -> bool:
    """Append ``entries``.  True when persisted; never raises."""
    if not entries:
        return True
    try:
        path = _outbox_path()
        with _outbox_lock, _outbox_flock(path):
            current = _outbox_load_locked(path)
            _outbox_write_locked(path, current + list(entries))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert outbox write failed: %s", exc)
        return False


def _outbox_remove(ids: "List[Optional[str]] | set[Optional[str]]") -> None:
    """Drop the entries whose id is in ``ids`` (``None`` ids are ignored).
    Never raises."""
    wanted = {i for i in ids if i}
    if not wanted:
        return
    try:
        path = _outbox_path()
        if not path.exists():
            return
        with _outbox_lock, _outbox_flock(path):
            current = _outbox_load_locked(path)
            keep = [e for e in current if not (isinstance(e, dict) and e.get("id") in wanted)]
            if len(keep) != len(current):
                _outbox_write_locked(path, keep)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert outbox update failed: %s", exc)


def _outbox_entries_for(
    alerts: List[WatchAlert], dashboard_url: Optional[str]
) -> List[Dict[str, Any]]:
    queued_at = datetime.now(timezone.utc).isoformat()
    return [
        {
            "id": uuid.uuid4().hex,
            "queued_at": queued_at,
            "dashboard_url": dashboard_url,
            "alert": {
                "symbol": a.symbol,
                "rule_type": a.rule_type,
                "priority": a.priority,
                "title": a.title,
                "message": a.message,
                "trigger_detail": a.trigger_detail,
            },
        }
        for a in alerts
    ]


_STOP = object()
_RETRY = object()  # queue item: retry this process's failed pushes (once per cycle)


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
        # Pushes THIS process failed (with a topic configured), by outbox id:
        # {"alert", "url", "queued_at"}. Retried once per cycle (``request_retry``);
        # only these, never another process's outbox entries. Guarded by _kept_lock.
        self._kept: Dict[str, Dict[str, Any]] = {}
        self._kept_lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------

    def submit(self, alerts: List[WatchAlert], dashboard_url: Optional[str]) -> None:
        """Queue a batch.  After ``close``/``stop`` the alerts are sent at once
        as template text on the calling thread (logged): never lost, never
        queued onto a thread that is about to die."""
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
                # Persist BEFORE queueing: the watch state is saved right after
                # this call, so a stop before the push must not lose the edge.
                entries = _outbox_entries_for(alerts, dashboard_url)
                ids = [e["id"] for e in entries]
                if not _outbox_add(entries):
                    logger.warning(
                        "Watch alerts not persisted; %d alert(s) are lost if the "
                        "daemon stops before they are sent.",
                        len(alerts),
                    )
                    ids = []
                self._queue.put((list(alerts), dashboard_url, ids))
        if not queued:
            logger.warning(
                "Watch alert dispatcher is closed; sending %d alert(s) now as template text.",
                len(alerts),
            )
            dispatch_watch_alerts_template_only(alerts, dashboard_url)

    def _finish_batch(self, n: int) -> None:
        with self._cond:
            self._unsent = max(0, self._unsent - n)
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            if item is _RETRY:
                try:
                    self._retry_kept()
                except Exception as exc:  # noqa: BLE001 - a bug here must not kill the thread
                    logger.warning("Watch alert retry failed: %s", exc)
                finally:
                    self._finish_batch(1)
                continue
            alerts, dashboard_url, ids = item
            try:
                self._process(alerts, dashboard_url, ids)
            except Exception as exc:  # noqa: BLE001 - a bug here must not kill the thread
                logger.warning("Watch alert dispatcher batch failed: %s", exc)
            finally:
                self._finish_batch(len(alerts))

    # -- one batch ---------------------------------------------------------

    def _process(
        self,
        alerts: List[WatchAlert],
        dashboard_url: Optional[str],
        ids: Optional[List[str]] = None,
    ) -> None:
        ids = list(ids or [])
        started = time.monotonic()
        n = len(alerts)
        try:
            from alerting import notify  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Watch alerts NOT sent (%d): alerting unavailable: %s "
                "(left in the outbox, sent at the next start)",
                n,
                exc,
            )
            return
        results: List[Optional[str]] = [None] * n
        finished = [threading.Event() for _ in range(n)]
        failed = [False] * n
        if alert_commentary_configured() and not self._abort.is_set():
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
        with_commentary = deadline_n = failed_n = kept_n = 0
        # Read once per batch: with no push channel configured ``notify`` always
        # returns False, and keeping those entries would only replay to nowhere.
        topic_set = bool((getattr(settings, "ALERT_NTFY_TOPIC", "") or "").strip())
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
            sent = _send_one_alert(alert, body, dashboard_url, notify)
            # Per alert: a stop mid-batch leaves exactly the unsent ones. A push
            # that failed with a topic configured (ntfy down, a network error)
            # stays too: the next cycle retries it as [Delayed] (``_retry_kept``)
            # and, if the daemon stops first, the next start replays it, both
            # within WATCH_ALERT_OUTBOX_MAX_AGE_HOURS (batch review 29 br004,
            # operator 2026-12-18: a late alert beats a lost one, since the
            # watch state is already saved and the edge will not fire again).
            if idx < len(ids):
                if sent or not topic_set:
                    _outbox_remove([ids[idx]])
                else:
                    kept_n += 1
                    with self._kept_lock:
                        # The failure time stands in for the queue time: they
                        # differ by at most the commentary deadline (seconds).
                        self._kept[ids[idx]] = {
                            "alert": alert,
                            "url": dashboard_url,
                            "queued_at": datetime.now(timezone.utc),
                        }
        logger.info(
            "Watch alerts sent: %d (%d with commentary, %d template-only: %d deadline, %d failed), %.1fs",
            n,
            with_commentary,
            n - with_commentary,
            deadline_n,
            failed_n,
            time.monotonic() - started,
        )
        if kept_n:
            logger.warning(
                "Watch alerts: %d push(es) failed; kept in the outbox and retried, marked Delayed, "
                "at the next cycle (or replayed at the next daemon start)",
                kept_n,
            )

    def keep_failed(self, entry_id: str, alert: WatchAlert, dashboard_url: Optional[str]) -> None:
        """Track a failed push that is already in the outbox (the synchronous
        path's, br008) so ``request_retry`` retries it with the rest."""
        with self._kept_lock:
            self._kept[entry_id] = {"alert": alert, "url": dashboard_url,
                                    "queued_at": datetime.now(timezone.utc)}

    def request_retry(self) -> None:
        """Queue one retry of this process's failed pushes. Non-blocking; a
        no-op when nothing is kept or the dispatcher is closing (the kept
        entries stay in the outbox file for the next start's replay)."""
        with self._kept_lock:
            if not self._kept:
                return
        with self._thread_lock:
            if self._stopped or self._closed:
                return
            if self._thread is None or not self._thread.is_alive():
                thread = threading.Thread(target=self._run, name="WatchAlertDispatcher", daemon=True)
                thread.start()
                self._thread = thread
            with self._cond:
                self._unsent += 1  # so drain/flush wait for the retry too
            self._queue.put(_RETRY)

    def _retry_kept(self) -> None:
        """Send each kept failed push again as ``[Delayed] ...`` (template text,
        no LLM). Sent: removed from the outbox. Failed again: kept for the next
        cycle. Older than ``WATCH_ALERT_OUTBOX_MAX_AGE_HOURS``: dropped with a
        WARNING (the same bound the startup replay applies). No topic: all
        dropped (a push could never succeed). Stops early on shutdown; what is
        left stays in the outbox file for the next start."""
        with self._kept_lock:
            items = list(self._kept.items())
        if not items:
            return
        if not (getattr(settings, "ALERT_NTFY_TOPIC", "") or "").strip():
            ids = [eid for eid, _ in items]
            _outbox_remove(ids)
            with self._kept_lock:
                for eid in ids:
                    self._kept.pop(eid, None)
            logger.info("Watch alerts: %d failed push(es) dropped: no push topic configured", len(ids))
            return
        try:
            from alerting import notify  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            logger.warning("Watch alert retry skipped: alerting unavailable: %s", exc)
            return
        try:
            max_age = float(getattr(settings, "WATCH_ALERT_OUTBOX_MAX_AGE_HOURS", 24.0))
        except Exception:  # noqa: BLE001
            max_age = 24.0
        now = datetime.now(timezone.utc)
        sent_n = failed_n = expired_n = 0
        for eid, item in items:
            if self._abort.is_set():
                break
            alert = item["alert"]
            age_h = (now - item["queued_at"]).total_seconds() / 3600.0
            if not age_h <= max_age:  # a NaN/garbage age expires, never sends
                _outbox_remove([eid])
                with self._kept_lock:
                    self._kept.pop(eid, None)
                expired_n += 1
                logger.warning(
                    "Watch alert dropped, never delivered: %s (%s), first push failed %.1fh ago "
                    "(> WATCH_ALERT_OUTBOX_MAX_AGE_HOURS=%g)",
                    alert.symbol, alert.rule_type, age_h, max_age,
                )
                continue
            stamp = _et_stamp(item["queued_at"].isoformat())
            delayed = WatchAlert(
                symbol=alert.symbol,
                rule_type=alert.rule_type,
                priority=alert.priority,
                title=f"[Delayed] {alert.title}",
                message=f"(Delayed: queued {stamp}; the first push failed)\n{alert.message}",
                trigger_detail=alert.trigger_detail,
            )
            if _send_one_alert(delayed, None, item["url"], notify):
                _outbox_remove([eid])
                with self._kept_lock:
                    self._kept.pop(eid, None)
                sent_n += 1
            else:
                failed_n += 1
        logger.info(
            "Watch alert retry: %d sent, %d still failing (kept), %d expired",
            sent_n, failed_n, expired_n,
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
                    if alerts[idx].rule_type == DIGEST_RULE_TYPE:
                        # No LLM call for a digest; not a failure either.
                        results[idx] = None
                        failed[idx] = False
                        finished[idx].set()
                        continue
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
    alerts: List[WatchAlert], dashboard_url: Optional[str]
) -> None:
    """Push ``alerts`` now, on the calling thread, as template text (no LLM)."""
    try:
        from alerting import notify  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        logger.error("Watch alerts NOT sent (%d): alerting unavailable: %s", len(alerts), exc)
        return
    for alert in alerts:
        _send_one_alert(alert, None, dashboard_url, notify)


_dispatcher_lock = threading.Lock()
_DISPATCHER: Optional[_AlertDispatcher] = None


def _get_dispatcher() -> _AlertDispatcher:
    global _DISPATCHER
    with _dispatcher_lock:
        if _DISPATCHER is None:
            _DISPATCHER = _AlertDispatcher()
        return _DISPATCHER


def retry_kept_watch_alerts() -> None:
    """Retry, in the background, the pushes this process failed (batch review
    29 br004). Called once per cycle by the symbol watch step after its
    ownership check; a no-op when no dispatcher exists or nothing is kept.
    Non-blocking; never raises."""
    try:
        d = _DISPATCHER
        if d is not None:
            d.request_retry()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert retry not queued: %s", exc)


def submit_watch_alerts(
    alerts: List[WatchAlert],
    *,
    dashboard_url: Optional[str] = None,
) -> None:
    """Queue ``alerts`` for background dispatch and return at once.

    The dispatcher fetches commentary off the calling thread and pushes the
    alerts in order.  If it cannot be started, or has been closed by the
    shutdown flush, the alerts go out synchronously instead: an alert is never
    lost.  Never raises.
    """
    if not alerts:
        return
    try:
        _get_dispatcher().submit(alerts, dashboard_url)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert dispatcher unavailable (%s); sending synchronously.", exc)
        try:
            dispatch_watch_alerts(alerts, dashboard_url=dashboard_url)
        except Exception as exc2:  # noqa: BLE001
            logger.warning("Synchronous watch alert fallback failed: %s", exc2)


def _et_stamp(queued_at: Any) -> str:
    """``queued_at`` (UTC ISO) as ``YYYY-MM-DD HH:MM ET``; raises on garbage."""
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    dt = datetime.fromisoformat(str(queued_at))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M ET")


def _outbox_parse(entry: Any) -> Dict[str, Any]:
    """One well-formed outbox entry as a replay item; raises on a malformed one."""
    if not isinstance(entry, dict):
        raise ValueError("entry is not an object")
    eid = entry.get("id")
    if not isinstance(eid, str) or not eid:
        raise ValueError("missing id")
    a = entry["alert"]
    alert = WatchAlert(
        symbol=str(a["symbol"]),
        rule_type=str(a["rule_type"]),
        priority=str(a["priority"]),
        title=str(a["title"]),
        message=str(a["message"]),
        trigger_detail=str(a["trigger_detail"]),
    )
    queued_at = datetime.fromisoformat(str(entry["queued_at"]))
    if queued_at.tzinfo is None:
        queued_at = queued_at.replace(tzinfo=timezone.utc)
    stamp = _et_stamp(entry["queued_at"])
    delayed = WatchAlert(
        symbol=alert.symbol,
        rule_type=alert.rule_type,
        priority=alert.priority,
        title=f"[Delayed] {alert.title}",
        message=f"(Delayed: queued {stamp}; not sent before the daemon stopped)\n{alert.message}",
        trigger_detail=alert.trigger_detail,
    )
    return {
        "id": eid,
        "alert": alert,
        "delayed": delayed,
        "queued_at": queued_at,
        "queued_at_raw": entry["queued_at"],
        "url": entry.get("dashboard_url"),
    }


def load_watch_alert_outbox_snapshot(max_age_hours: Optional[float] = None) -> Dict[str, Any]:
    """Read the outbox once and prune it: expired and malformed entries (any
    shape, with or without an id) are dropped from the file with a WARNING and
    counted; the rest come back as ``entries`` for :func:`replay_watch_alert_outbox`.

    Cheap local read, meant for the daemon's main thread at startup (after the
    single-instance guard has passed).  Never raises; no file is created and no
    lock taken when the outbox does not exist.
    """
    result: Dict[str, Any] = {"entries": [], "expired": 0, "malformed": 0}
    try:
        path = _outbox_path()
        if not path.exists():
            return result
        if max_age_hours is None:
            max_age_hours = float(getattr(settings, "WATCH_ALERT_OUTBOX_MAX_AGE_HOURS", 24.0))
        now = datetime.now(timezone.utc)
        with _outbox_lock, _outbox_flock(path):
            current = _outbox_load_locked(path)
            keep: List[Dict[str, Any]] = []
            for entry in current:
                try:
                    item = _outbox_parse(entry)
                except Exception as exc:  # noqa: BLE001
                    result["malformed"] += 1
                    logger.warning("Watch alert outbox: dropping a malformed entry (%s): %r", exc, entry)
                    continue
                age_h = (now - item["queued_at"]).total_seconds() / 3600.0
                if age_h > max_age_hours:
                    result["expired"] += 1
                    logger.warning(
                        "Watch alert outbox: dropping an expired alert (%.1fh old, max %.1fh) "
                        "symbol=%s rule=%s queued_at=%s",
                        age_h,
                        max_age_hours,
                        item["alert"].symbol,
                        item["alert"].rule_type,
                        item["queued_at_raw"],
                    )
                    continue
                keep.append(entry)
                result["entries"].append(item)
            if len(keep) != len(current):
                _outbox_write_locked(path, keep)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert outbox snapshot failed: %s", exc)
    return result


_REPLAY_ATTEMPTS = 3
_REPLAY_RETRY_WAITS_SECONDS = (30.0, 60.0)  # before attempt 2 and 3 (tests patch to 0)


def replay_watch_alert_outbox(
    max_age_hours: Optional[float] = None,
    snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    """Send the alerts a previous daemon run queued but never pushed.

    Called once at daemon start, after the single-instance guard: the daemon
    takes ``snapshot`` (:func:`load_watch_alert_outbox_snapshot`) on its main
    thread and runs this in a thread so a slow ntfy cannot delay startup.
    Entries older than ``max_age_hours`` (default
    ``settings.WATCH_ALERT_OUTBOX_MAX_AGE_HOURS``; 0 drops every leftover) and
    malformed ones were already dropped with a WARNING.  The rest are sent as
    template text (no LLM at startup), titled ``[Delayed] ...`` with a first
    message line saying when they were queued, so a late alert is never
    presented as fresh.  A successful push removes the entry; a failed one
    keeps it and is retried up to ``_REPLAY_ATTEMPTS`` times in all (waits in
    ``_REPLAY_RETRY_WAITS_SECONDS``); what still fails stays for the next start
    (the max age still bounds it).  Delivery is at-least-once: a stop between
    the ntfy POST and the removal resends that alert.  Returns ``{"replayed",
    "failed", "expired", "malformed"}``.  Never raises; a no-op when the outbox
    is missing or empty.
    """
    counts = {"replayed": 0, "failed": 0, "expired": 0, "malformed": 0}
    try:
        snap = snapshot if snapshot is not None else load_watch_alert_outbox_snapshot(max_age_hours)
        counts["expired"] = int(snap.get("expired", 0))
        counts["malformed"] = int(snap.get("malformed", 0))
        pending = list(snap.get("entries", []))
        if pending:
            try:
                from alerting import notify  # noqa: PLC0415
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Watch alert outbox NOT replayed (%d): alerting unavailable: %s", len(pending), exc
                )
                counts["failed"] = len(pending)
                pending = []
            for attempt in range(_REPLAY_ATTEMPTS):
                if not pending:
                    break
                failed = []
                for item in pending:
                    if _send_one_alert(item["delayed"], None, item["url"], notify):
                        counts["replayed"] += 1
                        _outbox_remove([item["id"]])
                    else:
                        failed.append(item)
                pending = failed
                if not pending or attempt == _REPLAY_ATTEMPTS - 1:
                    break
                if not (getattr(settings, "ALERT_NTFY_TOPIC", "") or "").strip():
                    break  # no push channel configured: waiting cannot help
                waits = _REPLAY_RETRY_WAITS_SECONDS
                wait = waits[min(attempt, len(waits) - 1)] if waits else 0.0
                if wait > 0:
                    time.sleep(wait)
            counts["failed"] += len(pending)
        if any(counts.values()):
            logger.info(
                "Watch alert outbox: replayed %d sent, %d failed (kept for the next start), "
                "%d expired, %d malformed",
                counts["replayed"],
                counts["failed"],
                counts["expired"],
                counts["malformed"],
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watch alert outbox replay failed: %s", exc)
    return counts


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
            logger.warning(
                "Watch alert flush: %d queued alert(s) not sent within %.1fs of shutdown; "
                "those still in the outbox are sent at the next start.",
                left,
                max(0.0, timeout),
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
