"""
pilots/pit_validation.py
========================
Read helpers for the Pilots API's point-in-time (PIT) fundamentals routes:

* ``GET /validation/pit-coverage`` -> :func:`pit_coverage` -- what the MCP tool
  ``get_pit_coverage_report`` returns: per-symbol count and first/last
  ``report_date`` of the ``fundamentals_history`` rows that carry one
  (``validation.pit_fundamentals.generate_coverage_report``, a ``GROUP BY``),
  plus a probe of the table so an unreadable table is reported as
  unavailable instead of as "0 rows".
* ``GET /validation/pit-audit`` -> :func:`pit_audit` -- the MCP tool
  ``run_pit_audit``: ``validation.pit_fundamentals.audit_from_historical_store``
  on one cached fundamentals row of one symbol versus a decision date. Mode
  ``latest`` (default) checks the newest row; ``as_of`` checks the row that
  was current on the decision date (newest row cached on or before it).
  Offline, a single-row read; the verdict is ``PASS``/``FAIL``/
  ``UNVERIFIABLE`` (missing data is ``UNVERIFIABLE``, never ``PASS``).

Both open ``HistoricalStore(readonly=True)`` (the MCP tools open a writable
store; nothing here writes). Never raise (CONSTRAINT #6); every project import
is lazy, inside a function (``tests/test_pilots_strategy_matrix.py``).
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

__all__ = ["pit_coverage", "pit_audit", "COVERAGE_SOURCE", "PIT_AUDIT_MODES"]

COVERAGE_SOURCE = "fundamentals_history (rows with a report_date)"

# Audit modes -> the ``source`` text a response carries.
PIT_AUDIT_MODES: Dict[str, str] = {
    "latest": "newest cached fundamentals_history row (offline)",
    "as_of": "fundamentals_history row current on the decision date (offline)",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _open_store(db_path: Optional[str]):
    from data.historical_store import HistoricalStore

    kwargs: Dict[str, Any] = {"readonly": True}
    if db_path is not None:
        kwargs["db_path"] = db_path
    return HistoricalStore(**kwargs)


def _int_or_none(x: Any) -> Optional[int]:
    if x is None or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return int(v) if math.isfinite(v) else None


def _str_or_none(x: Any) -> Optional[str]:
    if x is None:
        return None
    if isinstance(x, float) and not math.isfinite(x):
        return None
    s = str(x)
    return s or None


def pit_coverage(*, db_path: Optional[str] = None) -> Dict[str, Any]:
    """``{available, reason, generated_at, source, n_symbols,
    rows_with_report_date, rows_without_report_date, rows: [...]}``.

    ``available`` is False only when the table cannot be read; an empty table
    is a real reading (``rows: []`` with a ``reason``). Never raises."""
    out: Dict[str, Any] = {
        "available": False,
        "reason": None,
        "generated_at": _now_iso(),
        "source": COVERAGE_SOURCE,
        "n_symbols": None,
        "rows_with_report_date": None,
        "rows_without_report_date": None,
        "rows": [],
    }
    try:
        store = _open_store(db_path)
        with store._lock:
            conn = store._get_conn()
            total, with_date = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN report_date IS NOT NULL "
                "THEN 1 ELSE 0 END), 0) FROM fundamentals_history"
            ).fetchone()
    except Exception as exc:  # noqa: BLE001
        logger.warning("pit_coverage: fundamentals_history unreadable: %s", exc)
        out["reason"] = f"fundamentals_history unreadable ({type(exc).__name__}: {exc})"
        return out

    try:
        from validation.pit_fundamentals import generate_coverage_report

        df = generate_coverage_report(store)
        records = df.to_dict(orient="records")
    except Exception as exc:  # noqa: BLE001
        logger.warning("pit_coverage: coverage report failed: %s", exc)
        out["reason"] = f"coverage report failed ({type(exc).__name__}: {exc})"
        return out

    total_i = int(total or 0)
    with_i = int(with_date or 0)
    if with_i > 0 and not records:
        # The probe saw dated rows but the GROUP BY returned nothing: the
        # report's own read failed (it logs and returns an empty frame).
        out["reason"] = "coverage report returned no rows although dated rows exist"
        return out

    rows = sorted(
        (
            {
                "symbol": _str_or_none(r.get("symbol")),
                "pit_rows": _int_or_none(r.get("pit_rows")),
                "earliest_report_date": _str_or_none(r.get("earliest_report_date")),
                "latest_report_date": _str_or_none(r.get("latest_report_date")),
            }
            for r in records
        ),
        key=lambda r: r["symbol"] or "",
    )
    out.update({
        "available": True,
        "n_symbols": len(rows),
        "rows_with_report_date": with_i,
        "rows_without_report_date": total_i - with_i,
        "rows": rows,
    })
    if not rows:
        out["reason"] = "no fundamentals_history rows carry a report_date yet"
    return out


def pit_audit(symbol: str, decision_date: str, *, mode: str = "latest",
              db_path: Optional[str] = None) -> Dict[str, Any]:
    """``{symbol, decision_date, mode, verdict, passed, report_date,
    report_date_source_key, row_as_of, fields_checked, reason, error,
    generated_at, source}`` for one symbol/date. The caller validates the
    inputs; an unknown *mode* is UNVERIFIABLE with ``error`` set.

    Any failure is ``verdict: "UNVERIFIABLE"`` with ``error`` set, never a
    PASS. Never raises."""
    sym = str(symbol or "").upper().strip()
    base: Dict[str, Any] = {
        "symbol": sym,
        "decision_date": str(decision_date),
        "mode": mode,
        "verdict": "UNVERIFIABLE",
        "passed": False,
        "report_date": None,
        "report_date_source_key": None,
        "row_as_of": None,
        "fields_checked": [],
        "reason": "",
        "error": None,
        "generated_at": _now_iso(),
        "source": PIT_AUDIT_MODES.get(mode, PIT_AUDIT_MODES["latest"]),
    }
    if mode not in PIT_AUDIT_MODES:
        base["reason"] = f"unknown audit mode {mode!r} (expected latest or as_of)"
        base["error"] = base["reason"]
        return base
    try:
        from validation.pit_fundamentals import audit_from_historical_store

        store = _open_store(db_path)
        result = audit_from_historical_store(store, sym, decision_date, as_of=(mode == "as_of"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("pit_audit(%s, %s) failed: %s", sym, decision_date, exc)
        base["reason"] = f"audit could not run ({type(exc).__name__}: {exc})"
        base["error"] = str(exc)
        return base

    verdict = str(getattr(result, "verdict", "UNVERIFIABLE") or "UNVERIFIABLE")
    error = _str_or_none(getattr(result, "error", None))
    if verdict == "FAIL" and error is not None:
        # validation.pit_fundamentals fails CLOSED with verdict FAIL when the
        # audit itself errors (unparsable date, unexpected exception) — right
        # for a gate, wrong for a display: an operator reads FAIL as "look-ahead
        # detected". A crashed audit verified nothing either way.
        verdict = "UNVERIFIABLE"
    base.update({
        "symbol": str(getattr(result, "symbol", sym) or sym).upper(),
        "decision_date": str(getattr(result, "decision_date", decision_date)),
        "verdict": verdict,
        "passed": verdict == "PASS",
        "report_date": _str_or_none(getattr(result, "report_date", None)),
        "report_date_source_key": _str_or_none(getattr(result, "report_date_source_key", None)),
        "row_as_of": _str_or_none(getattr(result, "row_as_of", None)),
        "fields_checked": [str(f) for f in (getattr(result, "fields_checked", None) or [])],
        "reason": str(getattr(result, "reason", "") or ""),
        "error": error,
    })
    return base
