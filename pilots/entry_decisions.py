"""pilots/entry_decisions.py -- the ``GET /strategy/entry-decisions`` payload.
==========================================================================

The entry-decision log report (skipped vs taken forward excess returns),
exactly what ``python scripts/entry_decision_report.py --study s1
--all-reasons --json`` prints: ``execution.entry_decision_read.build_report(df,
study="s1", all_reasons=True, sessions=<stored SPY bars>)``. Stored bars only,
no network. Plus:

* ``fill_freshness`` -- ``last_filled_at`` (latest ``filled_at``),
  ``pending_rows`` (``fill_status`` NULL or ``pending``), ``no_bars_rows`` and
  ``filled_rows``; all null when the log could not be read.
* ``registered_studies`` -- the read-only S1 floor
  (``execution.entry_decision_stats.REGISTERED_STUDIES``).
* ``generated_at``, ``since``, ``today_et`` and ``error``.

No peeking, same as the CLI: a registered study's own comparison (S1: its
skip reason vs taken, and ``rule_runup``) carries only ``withheld`` until that
study's gate is met, and ``study`` carries no ``pooled`` result before then.
Stricter than the CLI's ``--since``: ``study`` is always evaluated on the FULL
log (``study_scope``), and with ``since`` set the registered study's own groups
are always ``withheld`` -- the gate is not monotone in ``since``, so a filter
must not be a way to open it, nor a second look once it is open.

Unreadable is never empty: the log is read ``strict``, so a DB error is
``error``; a genuinely empty log carries ``empty_reason``; fill counts are null
on a table without the fill columns.
Every other reason comes under ``exploratory_header``.

Honesty: NaN/inf -> null through a JSON sanitizer, nothing coerced to 0
(CONSTRAINT #4). Never raises: a failure returns the same top-level keys with
``error`` set (CONSTRAINT #6). Read-only store. Dependency-light at import
(stdlib only; project imports are lazy). 60 s in-process TTL cache (locked);
:func:`clear_cache` resets it.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from pilots.rule_studies import _jsonable

logger = logging.getLogger(__name__)

__all__ = ["compute_entry_decisions", "clear_cache", "CACHE_TTL_SECONDS"]

CACHE_TTL_SECONDS = 60.0

_cache_lock = threading.Lock()
_cache: Dict[Tuple[Optional[str]], Tuple[float, Dict[str, Any]]] = {}

_NULL_FRESHNESS = {"last_filled_at": None, "pending_rows": None, "no_bars_rows": None, "filled_rows": None}


def clear_cache() -> None:
    """Drop every cached payload (tests; also safe in production)."""
    with _cache_lock:
        _cache.clear()


def _registered_studies() -> Dict[str, Any]:
    from execution.entry_decision_stats import REGISTERED_STUDIES

    keys = ("reason", "rule_column", "horizon", "min_dates", "min_rows", "max_no_bars_share", "doc",
            "retired_on", "retired_reason")
    return {name: {k: cfg.get(k) for k in keys} for name, cfg in REGISTERED_STUDIES.items()}


def _fill_freshness(df: Any) -> Dict[str, Any]:
    import pandas as pd

    if df is None:
        return dict(_NULL_FRESHNESS)
    if "fill_status" not in df.columns or "filled_at" not in df.columns:
        return dict(_NULL_FRESHNESS)  # unmigrated table: fill state unmeasured, not 0
    status = df["fill_status"]
    filled_at = (pd.to_datetime(df["filled_at"], errors="coerce", utc=True)
                 if "filled_at" in df.columns else pd.Series(dtype="datetime64[ns, UTC]"))
    last = filled_at.max() if filled_at.notna().any() else None
    return {
        "last_filled_at": last.isoformat() if last is not None and not pd.isna(last) else None,
        "pending_rows": int((status.isna() | (status == "pending")).sum()),
        "no_bars_rows": int((status == "no_bars").sum()),
        "filled_rows": int((status == "filled").sum()),
    }


def _protected_group_names() -> Dict[str, str]:
    """Group name -> registered study, for every registered study's own comparison."""
    from execution.entry_decision_stats import REGISTERED_STUDIES

    out: Dict[str, str] = {}
    for name, cfg in REGISTERED_STUDIES.items():
        out[f"reason={cfg['reason']}"] = name
        out[f"{cfg['rule_column']}: would withhold vs pass"] = name
    return out


def _withhold_retired(rep: Dict[str, Any]) -> None:
    """A retired study is never read, so its comparison stays out even if its gate were met."""
    from execution.entry_decision_stats import REGISTERED_STUDIES

    retired = {n: c["retired_on"] for n, c in REGISTERED_STUDIES.items() if c.get("retired_on")}
    study = rep.get("study")
    if isinstance(study, dict) and study.get("study") in retired:
        study.pop("pooled", None)
    protected = _protected_group_names()
    for g in rep.get("groups") or []:
        name = protected.get(g.get("name"))
        if name in retired:
            g.pop("by_horizon", None)
            g["withheld"] = f"{name.upper()} was retired on {retired[name]}: its comparison will not be read"


def _compute(since: Optional[str]) -> Dict[str, Any]:
    from data.entry_decision_store import EntryDecisionStore
    from execution import entry_decision_read as edr

    store = EntryDecisionStore(readonly=True)
    if store._table_columns() is None:
        raise RuntimeError("entry_decisions table missing or unreadable")
    # strict: a DB error raises (-> ``error``), never an empty log of real-looking zeros.
    df_full = store.read_frame(strict=True)
    if since is not None:
        td = df_full["trading_date"]
        # Same semantics as the store's SQL ``trading_date >= since``: NULL never matches.
        df = df_full[td.notna() & (td.astype(str) >= str(since))].reset_index(drop=True)
    else:
        df = df_full
    today = edr._today_et()
    sessions = edr._load_sessions(df_full, today)  # stored SPY bars only; None -> NYSE business days
    rep = edr.build_report(df, study="s1", all_reasons=True, sessions=sessions, today=today)
    if since is not None:
        # The registered gate is not monotone in ``since`` (dropping early rows can drop
        # the attrition that fails it), and each ``since`` would be another look. So a
        # registered study is read on the FULL log only, and its own comparison is
        # withheld from any ``since`` view.
        full = edr.build_report(df_full, study="s1", all_reasons=False, sessions=sessions, today=today)
        rep["study"] = full.get("study")
        protected = _protected_group_names()
        for g in rep.get("groups") or []:
            prot = protected.get(g.get("name"))
            if prot is not None:
                g.pop("by_horizon", None)
                g["withheld"] = (f"{prot.upper()} is read on the full log only: its comparison is "
                                 "withheld while a since filter is set")
    _withhold_retired(rep)
    rep["study_scope"] = "full_log"
    rep["fill_freshness"] = _fill_freshness(df)
    rep["today_et"] = today.date().isoformat()
    if not rep.get("raw_rows"):
        rep["empty_reason"] = ("no main_pipeline entry decisions logged" +
                               (f" since {since}" if since else " yet"))
    return rep


def compute_entry_decisions(since: Optional[str] = None) -> Dict[str, Any]:
    """The ``GET /strategy/entry-decisions`` payload (see the module docstring).
    ``since`` is a ``YYYY-MM-DD`` trading-date floor (validated by the route).
    Never raises, never writes."""
    key = (since,)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            return copy.deepcopy(hit[1])
    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        registered = _registered_studies()
    except Exception as exc:  # noqa: BLE001
        logger.warning("entry decisions: registered studies unreadable: %s", exc)
        registered = None
    try:
        rep = _compute(since)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("compute_entry_decisions failed: %s", exc)
        return _jsonable({
            "generated_at": generated_at, "since": since, "today_et": None,
            "error": f"entry decisions unavailable: {type(exc).__name__}: {exc}",
            "label": None, "raw_rows": None, "collapsed_rows": None, "groups": [], "study": None,
            "fill_freshness": dict(_NULL_FRESHNESS), "registered_studies": registered,
            "registered_studies_error": None if registered is not None else "registered studies unreadable",
        })  # a failure is not cached: the next request retries
    rep.update(generated_at=generated_at, since=since, error=None, registered_studies=registered,
               registered_studies_error=None if registered is not None else "registered studies unreadable")
    payload = _jsonable(rep)
    with _cache_lock:
        _cache[key] = (now + CACHE_TTL_SECONDS, copy.deepcopy(payload))
    return payload
