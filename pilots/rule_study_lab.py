"""pilots/rule_study_lab.py -- the Rule Tests screen's per-study detail and adoption history.
=========================================================================================

Two read-only payloads for the Pilots PWA "Rule Tests" screen:

* :func:`compute_study_detail` (``GET /strategy/rule-studies/{study_id}/detail``): one
  study's arm definitions, its entries (one row per symbol and entry time) and the
  dated amendments in its pre-registration doc.
* :func:`compute_promotions` (``GET /strategy/rule-studies/promotions``): the
  ``rule_study_promotions`` audit rows (Stage 3 auto-adoption), the
  ``RULE_STUDY_AUTO_ADOPT_ENABLED`` value, and the cumulative false-adoption bound
  of the README's adoption ledger.

**No peeking (docs/experiments/README.md "Rules").** Before a study's frozen read,
an entry row says only which arms opened a leg and how many of those legs are
open, closed or lost. It never says *which* arm closed: per-arm outcomes, prices,
returns, close reasons and holding days stay out until ``read_state`` is
``frozen``. After the read, each arm's status and close reason are shown; prices
and returns still are not (the frozen read carries the pre-registered metric).

Honesty: unmeasurable values are null with a reason, never 0 (CONSTRAINT #4).
Never raises: a failure is an honest empty shape with ``error`` set
(CONSTRAINT #6). Read-only: the shadow store opens ``readonly=True`` and the
promotion store is only read when its table already exists (never created).

Dependency-light at import (stdlib only); every project import is lazy, inside
a function (``tests/test_pilots_strategy_matrix.py`` allowlist).
A 30 s in-process TTL cache keyed by ``study_id`` (locked, one computation in
flight, deep copies in and out; a payload with any error is never cached) sits
on :func:`compute_study_detail`; :func:`clear_cache` resets it.
"""
from __future__ import annotations

import copy
import logging
import math
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = ["compute_study_detail", "compute_promotions", "parse_amendments", "UNKNOWN_STUDY",
           "clear_cache", "CACHE_TTL_SECONDS"]

CACHE_TTL_SECONDS = 30.0

_cache_lock = threading.Lock()
# One computation in flight per study_id: requests for the same study that miss the
# cache together wait for it instead of each re-reading every shadow leg, while a
# slow study never blocks another. Locks are created under ``_cache_lock``.
class _StudyLocks:
    """One lock per study_id (a handful of registered studies; never evicted)."""

    def __init__(self) -> None:
        self._locks: Dict[str, threading.Lock] = {}

    def get(self, key: str) -> threading.Lock:
        with _cache_lock:
            return self._locks.setdefault(key, threading.Lock())


_compute_locks = _StudyLocks()
_DEGRADED = "_degraded"  # private marker: a fallback ran; stripped before return
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def clear_cache() -> None:
    """Drop every cached detail payload (tests; also safe in production)."""
    with _cache_lock:
        _cache.clear()

UNKNOWN_STUDY = "unknown_study"
_FROZEN = "frozen"


def _known_read_state(state: Any) -> bool:
    """True when ``state`` is one of the card payload's documented read states."""
    try:
        from pilots.rule_studies import READ_STATES  # noqa: PLC0415

        return state in READ_STATES
    except Exception:  # noqa: BLE001 -- unknown = not trusted enough to cache
        return False

_LEG_STATUSES = ("open", "closed", "row_lost")
#: Kinds whose arms are described in words by ``arm_labels``: the arms differ
#: in entry timing (deferral, S4), weight (sizing, S6) or exit rule
#: (exit_rules, S5).
_LABELLED_KINDS = ("deferral", "sizing", "exit_rules")
#: Of those, the kinds whose ``arms`` are one shared exit rule kept for the
#: identity (the legs stop at the LIVE multiple): no ATR multiple is shown. An
#: exit-rules study's multiple is real (every arm stops at k_act), so it stays.
_NO_MULTIPLE_KINDS = ("deferral", "sizing")
#: A deferral study's entry-row fields withheld before the read (:func:`_withheld_fields`).
_DEFERRAL_WITHHELD = ("arms_with_leg", "counts", "per_arm")
#: An exit-rules study's (S5) entry-row fields withheld before the read.
_EXIT_RULES_WITHHELD = ("counts", "per_arm")
#: An exit (ATR-multiple) study's (S2) entry-row fields withheld before the read.
_EXIT_WITHHELD = ("counts", "per_arm")
_WITHHELD_GENERIC = (
    "Before the frozen read, an entry shows only how many of its legs are open, closed "
    "or lost, never which arm closed (pre-registration: no peeking)."
)
_REPO_ROOT = Path(__file__).resolve().parent.parent
# Promotion statuses that count as an adoption in the README's ledger.
_ADOPTED_STATUSES = ("applied", "rolled_back")

_AMEND_HEADING = re.compile(r"^#{2,4}\s+(Amendment\b.*)$", re.IGNORECASE)
_AMEND_SECTION = re.compile(r"^##\s+Amendments\s*$", re.IGNORECASE)
_AMEND_BULLET = re.compile(r"^-\s+\*\*(.+?)\*\*")
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _finite(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        if value != value:  # NaT / NaN
            return None
    except Exception:  # noqa: BLE001
        pass
    # The rule-study tables hold naive UTC; without an offset a browser reads
    # the time as local (an entry at 10:31 ET showed as 3:31 PM).
    if isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    iso = getattr(value, "isoformat", None)
    return iso() if callable(iso) else str(value)


def parse_amendments(text: str) -> List[Dict[str, Optional[str]]]:
    """The dated amendments of a study doc, in file order: every ``## Amendment ...``
    heading, plus every ``- **...**`` bullet directly under a ``## Amendments``
    section. ``date`` is the first YYYY-MM-DD in the title, else None."""
    out: List[Dict[str, Optional[str]]] = []
    in_section = False
    for line in text.splitlines():
        stripped = line.rstrip()
        if stripped.startswith("## ") or stripped.startswith("# "):
            in_section = bool(_AMEND_SECTION.match(stripped))
            if in_section:
                continue
        m = _AMEND_HEADING.match(stripped)
        if m and not _AMEND_SECTION.match(stripped):
            title = m.group(1).strip()
        elif in_section:
            b = _AMEND_BULLET.match(stripped)
            if not b:
                continue
            title = b.group(1).strip().rstrip(".")
        else:
            continue
        d = _DATE.search(title)
        out.append({"title": title, "date": d.group(1) if d else None})
    return out


def _blackout_days(value: Any) -> Optional[int]:
    """An arm's earnings blackout in days; None = off (missing, 0 or unreadable)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        days = int(value)
    except (TypeError, ValueError):
        return None
    return days if days > 0 else None


def _kind(study: Any) -> str:
    return str(getattr(study, "kind", None) or "exit")


def _pending_multiple_note() -> str:
    """What a queued exit-rules study's (S5) arms will stop at: the live ATR
    multiple in force at activation, with today's live value (read from
    settings; "unavailable" when it is unusable, the queue's
    ``control_unavailable`` hold). Never the registration's nominal value."""
    live: Optional[float] = None
    try:
        from execution import rule_studies as _registry  # noqa: PLC0415

        live = _registry.live_deferral_multiple()
    except Exception:  # noqa: BLE001 -- unavailable, never guessed
        logger.warning("rule_study_lab: live multiple unavailable", exc_info=True)
    now = f"now {live:g}" if live is not None else "now unavailable"
    return f"the live PAPER_PIPELINE_ATR_STOP_MULTIPLE at activation ({now})"


def _arm_rows(study: Any) -> List[Dict[str, Any]]:
    """One row per arm: its value(s) and what it changes versus the control.

    Exit studies (S2) vary the ATR multiple and entry studies (S3) the entry
    rules, as before. A deferral (S4) or sizing (S6) study's ``arms`` hold one
    shared exit rule kept for the identity (the legs stop at the LIVE multiple),
    so ``atr_stop_multiple`` is null there and ``label`` carries what the arm
    does, from the registry's ``arm_labels`` (null when the registry has none,
    never a guessed description). An exit-rules study (S5) is labelled too,
    and keeps ``atr_stop_multiple``: every arm stops at k_act, the live
    multiple in force at activation. Before activation (a queued definition
    with ``multiple_at_activation``) k_act is not known yet, so it is null and
    ``multiple_note`` says why (never the registration's nominal 2.5)."""
    control = getattr(study, "control_arm", "A")
    kind = _kind(study)
    timing_or_weight = kind in _LABELLED_KINDS
    no_multiple = kind in _NO_MULTIPLE_KINDS
    pending_k = (kind == "exit_rules" and bool(getattr(study, "multiple_at_activation", False))
                 and getattr(study, "start_date", None) is None)
    labels = dict(getattr(study, "arm_labels", {}) or {})
    rows: List[Dict[str, Any]] = []
    profiles = dict(getattr(study, "entry_profiles", {}) or {})
    for arm in sorted(dict(study.arms)):
        label = labels.get(arm)
        row: Dict[str, Any] = {
            "arm": arm,
            "is_control": arm == control,
            "atr_stop_multiple": None if (no_multiple or pending_k) else _finite(study.arms[arm]),
            "label": label if isinstance(label, str) and label.strip() else None,
            "entry_rules": None,
            "differs_by": None,
        }
        if pending_k:
            row["multiple_note"] = _pending_multiple_note()
        prof = profiles.get(arm)
        if prof is not None:
            row["entry_rules"] = {
                "max_new_entries_per_day": prof.max_new_entries_per_day,
                "max_positions_per_sector": prof.max_positions_per_sector,
                "max_runup_20d": _finite(prof.max_runup_20d),
                "regime_size_floor": _finite(prof.regime_size_floor),
                "regime_veto": bool(prof.regime_veto),
                # S3 arm H (2026-11-25): the earnings blackout back on. getattr so a
                # registry without the field (before that merge) reads as off.
                "earnings_blackout_days": _blackout_days(getattr(prof, "earnings_blackout_days", None)),
            }
        rows.append(row)
    by_arm = {r["arm"]: r for r in rows}
    ctrl = by_arm.get(control)
    if timing_or_weight:
        # The one difference is the entry timing (S4), the weight (S6) or the
        # exit rule (S5; every arm shares the multiple), in words.
        for r in rows:
            if not r["is_control"] and r["label"] is not None and ctrl is not None:
                r["differs_by"] = (f"{r['label']} (control: {ctrl['label']})" if ctrl["label"] is not None
                                   else r["label"])
        return rows
    for r in rows:
        if r["is_control"] or ctrl is None:
            continue
        diffs: List[str] = []
        if r["atr_stop_multiple"] != ctrl["atr_stop_multiple"]:
            diffs.append(f"ATR stop {r['atr_stop_multiple']}× (control {ctrl['atr_stop_multiple']}×)")
        a, c = r["entry_rules"] or {}, ctrl["entry_rules"] or {}
        labels = {
            "max_new_entries_per_day": "daily cap",
            "max_positions_per_sector": "sector cap",
            "max_runup_20d": "run-up cap",
            "regime_size_floor": "regime floor",
            "regime_veto": "regime veto",
            "earnings_blackout_days": "earnings blackout days",
        }
        for key, label in labels.items():
            if a.get(key) != c.get(key):
                def fmt(v: Any) -> str:
                    if v is None:
                        return "off"
                    if isinstance(v, bool):
                        return "on" if v else "off"
                    return str(v)
                diffs.append(f"{label} {fmt(a.get(key))} (control {fmt(c.get(key))})")
        r["differs_by"] = "; ".join(diffs) if diffs else None
    return rows


def _read_state(study_id: str) -> Optional[str]:
    """The study's ``read_state`` from the card payload (cached 30 s), or None."""
    try:
        from pilots import rule_studies as _rs  # noqa: PLC0415

        for card in _rs.compute_rule_studies().get("studies", []):
            if card.get("study_id") == study_id:
                return card.get("read_state")
    except Exception:  # noqa: BLE001
        logger.warning("rule_study_lab: read_state lookup failed", exc_info=True)
    return None


def _legs_from_start(df: Any, study: Any) -> Any:
    """The study's legs without those entered before its start instant: the
    registry's ``rule_study_read.legs_from_start`` when this checkout has it,
    else the same predicate (an unparseable entry time is kept)."""
    try:
        from execution import rule_study_read as _rsr  # noqa: PLC0415

        fn = getattr(_rsr, "legs_from_start", None)
    except Exception:  # noqa: BLE001 -- the fallback below is the same predicate
        fn = None
    if callable(fn):
        return fn(df, study)
    from pilots.rule_studies import study_start  # noqa: PLC0415

    # Same predicate as the registry's legs_from_start: filter ONLY a re-based
    # study, cutting at the re-base instant (never 00:00 ET of start_date).
    rebased, _starts = study_start(study)
    if rebased is None or df is None or len(df) == 0 or "source_entry_ts" not in df.columns:
        return df
    import pandas as pd  # noqa: PLC0415

    ts = pd.to_datetime(df["source_entry_ts"], utc=True, errors="coerce")
    before = ts.notna() & (ts < pd.Timestamp(rebased))  # unparseable timestamps are kept
    if "study_id" in df.columns:
        before = before & (df["study_id"] == study.study_id)
    return df[~before] if bool(before.any()) else df


def _entries(study: Any, frozen: bool) -> Dict[str, Any]:
    """Group the study's legs by (symbol, source_entry_ts), after dropping the
    legs entered before the study's start instant (a re-base): those ran the
    earlier arm definitions and never show under the current arm letters.
    ``excluded_before_start`` counts the dropped LEGS (shadow-ledger rows)."""
    try:
        from data.rule_shadow_store import RuleShadowStore  # noqa: PLC0415
        from pilots.rule_studies import (  # noqa: PLC0415
            _read_frame_pushdown_supported, count_legs_before_start, read_study_legs)

        store = RuleShadowStore(readonly=True)
        pushdown = _read_frame_pushdown_supported(store)
        # With the pushdown the pre-re-base legs are filtered in SQL (only
        # this study's legs, from its start instant); without it, the whole
        # study is read and filtered below, as before.
        df = (read_study_legs(store, [study], strict=True) if pushdown
              else store.read_frame(study_id=study.study_id, strict=True))
    except Exception as exc:  # noqa: BLE001 -- reported, never an empty ledger
        return {"entries": None, "entries_error": f"shadow legs unreadable: {type(exc).__name__}: {exc}",
                "excluded_before_start": None}
    excluded: Optional[int]
    try:
        kept = _legs_from_start(df, study)
        # The SQL filter dropped most pre-re-base legs before they loaded, so
        # count them in SQL too (None = unavailable, never 0).
        excluded = (count_legs_before_start(store, study) if pushdown
                    else int(len(df) - len(kept)))
        df = kept
    except Exception as exc:  # noqa: BLE001 -- never show unfiltered legs under new arm letters
        logger.warning("rule_study_lab: start filter failed", exc_info=True)
        return {"entries": None,
                "entries_error": f"study start filter failed: {type(exc).__name__}: {exc}",
                "excluded_before_start": None}
    arms = sorted(dict(study.arms))
    groups: Dict[tuple, Dict[str, Any]] = {}
    for rec in df.to_dict("records") if len(df) else []:
        key = (str(rec.get("symbol")), _iso(rec.get("source_entry_ts")))
        g = groups.setdefault(key, {
            "symbol": key[0],
            "entry_ts": key[1],
            "arms_with_leg": [],
            "counts": {s: 0 for s in _LEG_STATUSES},
            "per_arm": {} if frozen else None,
        })
        arm = str(rec.get("arm"))
        status = str(rec.get("status"))
        if arm not in g["arms_with_leg"]:
            g["arms_with_leg"].append(arm)
        if status in g["counts"]:
            g["counts"][status] += 1
        if frozen:
            g["per_arm"][arm] = {"status": status, "close_reason": rec.get("close_reason")}
    rows = sorted(groups.values(), key=lambda g: (g["entry_ts"] or "", g["symbol"]))
    for g in rows:
        g["arms_with_leg"] = [a for a in arms if a in g["arms_with_leg"]]
    for name in _withheld_fields(study, frozen):
        for g in rows:  # nulled AFTER grouping: never derived from a partial view
            g[name] = None
    return {"entries": rows, "entries_error": None, "excluded_before_start": excluded}


def _withheld_fields(study: Any, frozen: bool) -> List[str]:
    """The entry-row fields nulled before the frozen read (none after it).

    Every kind: ``per_arm`` (which arm closed, and why). A deferral study (S4)
    also ``arms_with_leg`` and ``counts``: arm B opens only when the BUY still
    stands at the regular session and A has not exited first, so whether an
    entry has a B leg, or how many of its legs exist or closed, says which
    deferrals were cancelled and, with one leg, that A closed -- an arm
    outcome. Its registration shows only aggregates before the read
    (``docs/experiments/s4_extended_hours_entries.md`` reading 14). A sizing
    study's (S6) two legs are the same shadow leg (same entry, exits and
    status), so their counts say nothing arm-specific; its weights and
    per-entry divergence are never in this payload. An exit-rules study (S5)
    also withholds ``counts``: B's trailing stop and C's time stop can only
    close a leg at or before A's exit, so an entry with some legs closed and
    some open names a divergent pair and which way it went before the read
    (its registration shows only the aggregate per-arm counts and divergent
    totals before the read, line 133). Every entry opens all three legs at
    once, so ``arms_with_leg`` says nothing arm-specific and stays. An exit
    study (S2) withholds ``counts`` for the same reason: its arms are nested
    ATR stops (B 2.0 inside A 2.5 inside C 3.5) off one entry price, ATR and
    row, and a SELL signal closes all three in one cycle, so an entry with one
    leg closed and two open can only mean B stopped out -- an arm outcome
    (``docs/experiments/s2_atr_stop.md``: only aggregates before the read).
    An entry study (S3) keeps ``counts``: each arm opens its own legs under its
    own entry rules, so the counts are arm-agnostic leg totals."""
    if frozen:
        return []
    if _kind(study) == "deferral":
        return list(_DEFERRAL_WITHHELD)
    if _kind(study) == "exit_rules":
        return list(_EXIT_RULES_WITHHELD)
    if _kind(study) == "exit":
        return list(_EXIT_WITHHELD)
    return ["per_arm"]


def _withheld_reason(study: Any) -> str:
    if _kind(study) == "deferral":
        return ("Before the frozen read, an entry shows only its symbol and entry time. Which arms have a "
                "leg and how many are open or closed would show which deferrals were cancelled at the "
                "open, so they stay withheld with every per-arm status (pre-registration: no peeking; "
                "progress shows only the registered counts).")
    if _kind(study) == "sizing":
        return ("Before the frozen read, an entry shows only how many of its legs are open, closed or lost, "
                "never which arm closed. Both arms are the same leg at different weights; the weights and "
                "each entry's divergence stay out until the read (pre-registration: no peeking; progress "
                "shows only the divergent count).")
    if _kind(study) == "exit_rules":
        return ("Before the frozen read, an entry shows only its symbol, entry time and that every arm has a "
                "leg. A trailing or time stop can only close a leg at or before the control's exit, so how many "
                "of an entry's legs are open or closed would show which entries diverged and how, before the "
                "read; those counts stay withheld with every per-arm status (pre-registration: no peeking; "
                "progress shows only the registered per-arm counts and divergent totals).")
    if _kind(study) == "exit":
        return ("Before the frozen read, an entry shows only its symbol, entry time and that every arm has a "
                "leg. The arms are nested ATR stops off the same entry, so how many of an entry's legs are "
                "open or closed would show which of an entry's legs stopped out first, before the read; those "
                "counts stay withheld with every per-arm status (pre-registration: no peeking; progress shows "
                "only the registered aggregates).")
    return _WITHHELD_GENERIC


def compute_study_detail(study_id: str) -> Dict[str, Any]:
    """The detail payload for one registered study (``error`` = ``unknown_study``
    when the id is not registered). Never raises.

    Cached for :data:`CACHE_TTL_SECONDS` per ``study_id``; a payload with
    ``error``, ``entries_error`` or ``amendments_error`` set, or one where a
    start-field, arm-row or read-state lookup fell back, is not cached, so the
    next request retries."""
    key = str(study_id)
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > time.monotonic():
            return copy.deepcopy(hit[1])
    with _compute_locks.get(key):
        with _cache_lock:  # filled while this request waited for the lock?
            hit = _cache.get(key)
            if hit is not None and hit[0] > time.monotonic():
                return copy.deepcopy(hit[1])
        try:
            payload = _compute_study_detail(study_id)
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6; never cached
            logger.warning("compute_study_detail failed: %s", exc)
            return dict(_base_payload(study_id),
                        error=f"study detail unavailable: {type(exc).__name__}: {exc}")
        degraded = bool(payload.pop(_DEGRADED, False))
        if not (degraded or payload.get("error") or payload.get("entries_error")
                or payload.get("amendments_error")):
            with _cache_lock:
                _cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, copy.deepcopy(payload))
        return payload


def _base_payload(study_id: str) -> Dict[str, Any]:
    """Every key of the detail payload, unknown (null / empty) until filled."""
    return {
        "generated_at": _now_iso(),
        "study_id": study_id,
        "error": None,
        "title": None,
        "kind": None,
        "status": None,
        "queue_entry": None,
        "not_collecting_reason": None,
        "arms_unavailable_reason": None,
        "read_state": None,
        "per_arm_outcomes_visible": False,
        "withheld_reason": None,
        "withheld_fields": [],
        "arms": [],
        "entries": None,
        "entries_error": None,
        "amendments": None,
        "amendments_error": None,
        "doc_path": None,
        "rebased_at": None,
        "starts_at": None,
        "excluded_before_start": None,
    }


def _queue_row(study_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(row, error)``: the study's row of the card payload's queue block
    (``pilots/rule_studies.py::queue_block``, read from
    ``execution.rule_study_queue.plan``: state, reasons, activation time and
    start date), or ``(None, why)`` when the queue cannot be read."""
    try:
        from pilots.rule_studies import queue_block  # noqa: PLC0415

        block = queue_block()
        rows = block.get("queue")
        if rows is None:
            return None, block.get("queue_error") or "queue unavailable"
        return next((dict(r) for r in rows if r.get("study_id") == study_id), None), None
    except Exception as exc:  # noqa: BLE001
        return None, f"queue unavailable: {type(exc).__name__}: {exc}"


def _read_doc(payload: Dict[str, Any], doc_path: Any) -> None:
    try:
        text = (_REPO_ROOT / str(doc_path)).read_text(encoding="utf-8")
        payload["amendments"] = parse_amendments(text)
    except Exception as exc:  # noqa: BLE001
        payload["amendments_error"] = f"doc unreadable: {type(exc).__name__}"


def _queued_detail(payload: Dict[str, Any], q: Any) -> Dict[str, Any]:
    """A queue entry that is not collecting (queued, due, or an activation
    record that cannot be used): its registered arms and doc, its queue row,
    and no entries (null: nothing has been collected, never an empty ledger).
    The state comes from the queue (``queue_block``); when that cannot be read,
    from the registry's own resolver (``rule_studies.resolve_queued``)."""
    from execution import rule_studies as _registry  # noqa: PLC0415

    defn = getattr(q, "definition", None)
    payload.update(title=q.title, doc_path=q.doc_path, status=_registry.STATUS_QUEUED,
                   kind=_kind(defn) if defn is not None else None)
    row, queue_error = _queue_row(q.study_id)
    if row is None:
        payload[_DEGRADED] = True
        entry = _registry.resolve_queued(q)
        reason = entry.get("reason")
        row = {"study_id": q.study_id, "title": q.title, "doc_path": q.doc_path, "position": q.position,
               "state": entry.get("state"), "reason": reason, "reasons": [reason] if reason else [],
               "waits_for": list(q.waits_for), "activated_at": None, "start_date": None,
               "controls_in_force": None, "queue_error": queue_error}
    payload["queue_entry"] = row
    state = row.get("state")
    if state == _registry.QSTATE_ACTIVE:  # activated between the two reads: retry, never cached
        payload[_DEGRADED] = True
        payload["not_collecting_reason"] = "Activated just now: reload for its entries."
    elif state in _registry.SLOT_HOLDING_BAD_STATES:
        payload["not_collecting_reason"] = (f"{state}: the activation record cannot be used, so this study "
                                            "holds a slot and collects nothing until the operator resolves it "
                                            "(docs/RUNBOOK.md).")
    else:
        payload["not_collecting_reason"] = (f"Queued at position {q.position}: not collecting. No shadow legs "
                                            "exist until the daily rule-evidence run activates it.")
    if defn is None:
        payload["arms_unavailable_reason"] = "collection_not_built: the study has no registered definition yet"
    else:
        try:
            payload["arms"] = _arm_rows(defn)
        except Exception as exc:  # noqa: BLE001
            logger.warning("rule_study_lab: queued arm rows failed", exc_info=True)
            payload[_DEGRADED] = True
            payload["error"] = f"arms unavailable: {type(exc).__name__}: {exc}"
    _read_doc(payload, q.doc_path)
    return payload


def _compute_study_detail(study_id: str) -> Dict[str, Any]:
    payload = _base_payload(study_id)
    try:
        from execution import rule_studies as _registry  # noqa: PLC0415

        # The same source as the cards (pilots/rule_studies.py): RULE_STUDIES
        # plus every queued study the queue has activated, resolved with its
        # activation start date.
        study = next((s for s in _registry.registered_studies() if s.study_id == study_id), None)
        queued = _registry.get_queued(study_id)
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"registry unavailable: {type(exc).__name__}: {exc}"
        return payload
    if study is None and queued is not None:
        return _queued_detail(payload, queued)
    if study is None:
        payload["error"] = UNKNOWN_STUDY
        return payload
    payload.update(doc_path=study.doc_path, title=study.title, kind=_kind(study), status=study.status)
    if queued is not None:  # an activated queued study: its queue row (activation time, start date)
        row, _queue_error = _queue_row(study_id)
        if row is None:
            payload[_DEGRADED] = True
        payload["queue_entry"] = row
    try:
        from pilots.rule_studies import _start_fields  # noqa: PLC0415

        payload.update(_start_fields(study))
    except Exception:  # noqa: BLE001 -- null = unknown, never a guessed instant
        logger.warning("rule_study_lab: study start unavailable", exc_info=True)
        payload[_DEGRADED] = True
    try:
        payload["arms"] = _arm_rows(study)
    except Exception as exc:  # noqa: BLE001
        logger.warning("rule_study_lab: arm rows failed", exc_info=True)
        payload["arms"] = []
        payload[_DEGRADED] = True
        payload["error"] = f"arms unavailable: {type(exc).__name__}: {exc}"
    state = _read_state(study_id)
    payload["read_state"] = state
    if not _known_read_state(state):  # None (lookup failed) or an unknown state
        payload[_DEGRADED] = True
    frozen = state == _FROZEN
    payload["per_arm_outcomes_visible"] = frozen
    payload["withheld_fields"] = _withheld_fields(study, frozen)
    if not frozen:
        payload["withheld_reason"] = _withheld_reason(study)
    payload.update(_entries(study, frozen))
    _read_doc(payload, study.doc_path)
    return payload


def _dec(text: Any) -> Any:
    if text is None:
        return None
    try:
        import json  # noqa: PLC0415

        return json.loads(text)
    except Exception:  # noqa: BLE001
        return text


def compute_promotions(limit: int = 100) -> Dict[str, Any]:
    """The adoption audit rows, newest first, plus the auto-adopt flag and the
    cumulative false-adoption bound. Never raises."""
    payload: Dict[str, Any] = {
        "generated_at": _now_iso(),
        "error": None,
        "auto_adopt_enabled": None,
        "rollback_writes_enabled": None,
        "rows": [],
        "adoptions": None,
        "cumulative_false_adoption_bound": None,
        "bound_note": None,
    }
    try:
        from settings import settings as _settings  # noqa: PLC0415

        payload["auto_adopt_enabled"] = bool(_settings.RULE_STUDY_AUTO_ADOPT_ENABLED)
        payload["rollback_writes_enabled"] = bool(_settings.GENERAL_SETTINGS_WRITES_ENABLED)
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"settings unavailable: {type(exc).__name__}"
    try:
        from data.rule_study_promotion_store import RuleStudyPromotionStore  # noqa: PLC0415

        raw = RuleStudyPromotionStore().list_rows(limit)  # read only; never creates the table
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"promotion audit unreadable: {type(exc).__name__}: {exc}"
        return payload
    alphas: Dict[str, float] = {}
    try:
        from execution import rule_studies as _registry  # noqa: PLC0415

        alphas = {s.study_id: float(s.one_sided_alpha) for s in _registry.RULE_STUDIES}
    except Exception:  # noqa: BLE001
        logger.warning("rule_study_lab: registry alphas unavailable", exc_info=True)
    rows = []
    for r in raw:
        rows.append({
            "id": r.get("id"),
            "study_id": r.get("study_id"),
            "arm": r.get("arm"),
            "key": r.get("key"),
            "value_before": _dec(r.get("value_before")),
            "value_after": _dec(r.get("value_after")),
            "status": r.get("status"),
            "reason": r.get("reason"),
            "actor": r.get("actor"),
            "status_since": _iso(r.get("status_since")),
            "created_at": _iso(r.get("created_at")),
            "updated_at": _iso(r.get("updated_at")),
        })
    payload["rows"] = rows
    adopted = [r for r in rows if r["status"] in _ADOPTED_STATUSES]
    payload["adoptions"] = len(adopted)
    # Σα capped at 1 (the union bound): valid whether or not the studies'
    # samples are independent. Since 2026-11-30 S2, S4, S5 and S6 read the
    # same main_pipeline entries concurrently, so the independence-only
    # 1 − Π(1 − α) understated it (docs/experiments/README.md adoption
    # ledger; batch review 13, br018).
    total_alpha = 0.0
    missing = []
    for r in adopted:
        a = alphas.get(r["study_id"])
        if a is None:
            missing.append(r["study_id"])
            continue
        total_alpha += a
    if missing:
        payload["bound_note"] = f"alpha unknown for {', '.join(sorted(set(missing)))}: bound unavailable"
    else:
        payload["cumulative_false_adoption_bound"] = min(1.0, total_alpha)
        payload["bound_note"] = (
            "Σα over every adoption so far, capped at 1 (README adoption ledger): the bound holds "
            "whether or not the studies' samples are independent; 0 while nothing has been adopted."
        )
    return payload
