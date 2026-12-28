"""
InvestYo Quant Platform - Point-in-Time (PIT) Fundamentals Audit
=================================================================
Fundamentals (P/E, book value, EPS, dividend yield, ROE, etc.) are fetched
"as of today" by ``data/historical_store.py`` / ``data/market_data.py``. The
platform's existing lookahead tests (``tests/test_indicators_lookahead.py``,
``tests/test_forecasting_lookahead.py``) only verify *price/technical
indicator* causality via ``.shift(1)`` perturbation — they say nothing about
whether a **fundamentals** value used in a historical decision was actually
PUBLIC KNOWLEDGE on that decision date.

THE GAP
-------
Earnings announcements, dividend ex-dates, and stock splits create genuine
look-ahead risk that is invisible to price-based checks: a strategy replaying
history could effectively "know" a just-reported EPS/ROE/P/E before the
market had a chance to react to it, inflating backtested edge with data that
was not knowable at the time.

WHAT THIS MODULE DOES (AND DOES NOT DO)
----------------------------------------
yfinance/FMP `.info`-style snapshots are CURRENT-STATE dumps — they do
not carry a genuine "as-of" date per individual field (no field-level
provenance). What they DO sometimes carry is a coarse company-level
"most recent quarter" / "last fiscal year end" timestamp
(yfinance: ``mostRecentQuarter``, ``lastFiscalYearEnd``; other vendor metrics
payloads may carry no such field — see
``_extract_report_date`` for the exact keys checked).

This module therefore checks ONLY what is honestly derivable:
  1. A report/quarter-end or filing date AFTER the decision date is
     unambiguous look-ahead and FAILS.
  2. A quarter that has ended is not yet public, so a period-end date on or
     before the decision date does not PASS by itself. PASS also needs a
     filing/acceptance date on or before the decision date, or the row having
     been cached (``as_of``) on or before it. Otherwise "unverifiable".
  3. If no such date is present at all, the check FAILS CLOSED as
     "unverifiable" — it never assumes the data was legitimately available
     just because no contradicting evidence was found. This mirrors
     CONSTRAINT #4's spirit ("never fabricate/assume legitimacy") even
     though this isn't itself a numeric-fabrication case.

This is a DIAGNOSTIC/AUDIT tool, not a data-repair tool: it does not mutate
the fundamentals snapshot, it only reports whether the snapshot's timing
claims can be verified against the requested decision date.

Dead-letter resilience (CONSTRAINT #6): any exception during evaluation
is caught and converted into a FAILED ``PITAuditResult`` with the
exception message as the reason — this function must never raise, so a
single bad snapshot never aborts a broader audit sweep.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Provider raw-payload keys that carry a genuine report/quarter-end date.
# Checked in order; the first present (non-None) key wins. Sourced from
# yfinance's Ticker.info schema — a payload with no such per-report date
# field will legitimately fall through to "unverifiable" below.
# ---------------------------------------------------------------------------
REPORT_DATE_KEYS: List[str] = [
    "mostRecentQuarter",   # yfinance: epoch seconds of the most recent 10-Q
    "lastFiscalYearEnd",   # yfinance: epoch seconds of the last fiscal year-end (10-K)
    "report_date",         # platform-added column (see data/historical_store.py)
    "earningsTimestamp",   # yfinance (occasionally present): next/last earnings call
]

# Keys that date the FILING itself, i.e. when the figures became public.
# ``report_date`` is not one: the column holds a period end for live snapshots
# and a filing date for EDGAR rows (whose ``as_of`` already proves them).
FILING_DATE_KEYS: List[str] = ["filingDate", "acceptedDate", "fillingDate"]


@dataclass
class PITAuditResult:
    """Outcome of a single point-in-time fundamentals audit check.

    Mirrors the ``StressResult`` dataclass pattern in
    ``validation/stress_scenarios.py``: a plain dataclass with a ``passed``
    verdict, the fields inspected, and a human-readable reason, so callers
    (the Gravity suite, ad-hoc scripts, tests) can introspect without
    re-deriving the verdict logic.

    Attributes
    ----------
    symbol : str
        Ticker the snapshot belongs to.
    decision_date : str
        ISO date ("YYYY-MM-DD") the fundamentals were being used to inform.
    verdict : str
        One of ``"PASS"``, ``"FAIL"``, ``"UNVERIFIABLE"``. Kept as an
        explicit string (not just a bool) because "unverifiable" is a
        distinct, fail-closed state from either PASS or FAIL — a caller
        that only checks ``passed`` still gets the conservative behavior
        (both FAIL and UNVERIFIABLE evaluate ``passed=False``).
    report_date : Optional[str]
        The report/quarter-end date recovered from the payload (ISO date),
        or ``None`` if no usable date field was found.
    report_date_source_key : Optional[str]
        Which key in ``REPORT_DATE_KEYS`` supplied ``report_date``.
    fields_checked : List[str]
        Names of fundamentals fields this audit run was evaluating
        (informational — the date check is company-level, not per-field,
        since the provider payload does not carry per-field provenance).
    reason : str
        Human-readable explanation of the verdict.
    error : Optional[str]
        Exception message if the check failed closed due to an exception.
    row_as_of : Optional[str]
        ``as_of`` (cache day) of the ``fundamentals_history`` row that was
        audited, when the audit read one from the store; ``None`` otherwise.
    """
    symbol: str
    decision_date: str
    verdict: str
    report_date: Optional[str] = None
    report_date_source_key: Optional[str] = None
    fields_checked: List[str] = field(default_factory=list)
    reason: str = ""
    error: Optional[str] = None
    row_as_of: Optional[str] = None

    @property
    def passed(self) -> bool:
        """True iff the verdict is a clean PASS. Both FAIL and UNVERIFIABLE
        (and any exception-driven degraded result) evaluate to False —
        fail-closed, matching ``StressResult.passed``'s convention."""
        return self.verdict == "PASS"


def _coerce_decision_date(decision_date) -> date:
    """Normalize a decision date argument (str/date/datetime/Timestamp) to a
    plain ``datetime.date``. Raises ValueError on an unparsable input —
    callers (audit_fundamentals_snapshot) catch this and fail closed."""
    if isinstance(decision_date, date) and not isinstance(decision_date, datetime):
        return decision_date
    if isinstance(decision_date, datetime):
        return decision_date.date()
    if isinstance(decision_date, pd.Timestamp):
        return decision_date.date()
    if isinstance(decision_date, str):
        # Accept "YYYY-MM-DD" (the platform's canonical date string format).
        return datetime.strptime(decision_date[:10], "%Y-%m-%d").date()
    raise ValueError(f"Unparsable decision_date: {decision_date!r}")


def _extract_report_date(
    raw_payload: Dict[str, Any], keys: Optional[List[str]] = None,
) -> tuple[Optional[date], Optional[str]]:
    """Return ``(report_date, source_key)`` recovered from *raw_payload*.

    Checks *keys* (default ``REPORT_DATE_KEYS``) in order; returns the first key present with
    a non-None, parseable value. Handles both epoch-seconds (yfinance's
    convention for ``mostRecentQuarter``/``lastFiscalYearEnd``) and ISO date
    strings (the platform-added ``report_date`` column). Returns
    ``(None, None)`` if no usable key/value is found — this is NOT an error,
    it is the expected "provider doesn't expose this" case that drives the
    UNVERIFIABLE verdict.
    """
    if not raw_payload:
        return None, None

    for key in keys or REPORT_DATE_KEYS:
        val = raw_payload.get(key)
        if val is None:
            continue
        try:
            if isinstance(val, (int, float)):
                # yfinance epoch-seconds convention.
                return datetime.fromtimestamp(float(val), tz=timezone.utc).date(), key
            if isinstance(val, str):
                return datetime.strptime(val[:10], "%Y-%m-%d").date(), key
            if isinstance(val, (date, datetime)):
                d = val.date() if isinstance(val, datetime) else val
                return d, key
        except Exception as exc:  # noqa: BLE001 - malformed value, try next key
            logger.debug(
                "PIT fundamentals: could not parse report-date key %r=%r: %s",
                key, val, exc,
            )
            continue

    return None, None


def audit_fundamentals_snapshot(
    symbol: str,
    decision_date,
    raw_payload: Optional[Dict[str, Any]],
    *,
    fields_checked: Optional[List[str]] = None,
    row_as_of: Optional[str] = None,
) -> PITAuditResult:
    """Audit whether *raw_payload*'s fundamentals were knowable as of
    *decision_date*.

    Parameters
    ----------
    symbol:
        Ticker the snapshot belongs to (used only for reporting).
    decision_date:
        The date the fundamentals were being used to inform a decision.
        Accepts ``str`` ("YYYY-MM-DD"), ``datetime.date``,
        ``datetime.datetime``, or ``pandas.Timestamp``.
    raw_payload:
        The raw provider dict (yfinance ``.info``, an FMP metrics dict, or
        the ``raw_json``-deserialized dict from
        ``HistoricalStore.fundamentals_history``). May be ``None`` or ``{}``.
    fields_checked:
        Optional list of the typed fundamentals field names this call cares
        about (e.g. ``["pe_ratio", "eps"]``) — purely informational, carried
        through to the result for reporting; the date check itself is
        company-level (see module docstring).

    row_as_of:
        Day the payload was cached (``fundamentals_history.as_of``), if known.

    Returns
    -------
    PITAuditResult
        ``verdict="PASS"`` iff no date is after ``decision_date`` AND there is
        public-availability evidence: a filing date in the payload, or
        ``row_as_of`` on or before ``decision_date``.
        ``verdict="FAIL"`` iff a report or filing date is AFTER
        ``decision_date`` (unambiguous look-ahead).
        ``verdict="UNVERIFIABLE"`` otherwise: no usable date field, or only a
        period-end date (fail-closed — never assumes legitimacy).
        Any exception during evaluation degrades to a FAILED result with
        ``error`` set — this function never raises (CONSTRAINT #6).
    """
    fields_checked = list(fields_checked) if fields_checked else []

    try:
        decision_d = _coerce_decision_date(decision_date)
    except Exception as exc:
        logger.warning(
            "PIT fundamentals audit(%s): unparsable decision_date=%r: %s",
            symbol, decision_date, exc,
        )
        return PITAuditResult(
            symbol=symbol,
            decision_date=str(decision_date),
            verdict="FAIL",
            fields_checked=fields_checked,
            reason=f"decision_date could not be parsed: {exc}",
            error=str(exc),
        )

    try:
        payload = raw_payload or {}
        report_d, source_key = _extract_report_date(payload)
        filed_d, filed_key = _extract_report_date(payload, FILING_DATE_KEYS)
        # A filing date after the decision outranks an earlier period end.
        if filed_d is not None and (report_d is None or filed_d > decision_d):
            report_d, source_key = filed_d, filed_key

        if report_d is None:
            return PITAuditResult(
                symbol=symbol,
                decision_date=decision_d.isoformat(),
                verdict="UNVERIFIABLE",
                report_date=None,
                report_date_source_key=None,
                fields_checked=fields_checked,
                reason=(
                    "No report/quarter-end date field found in the provider "
                    f"payload (checked {REPORT_DATE_KEYS}). Cannot verify the "
                    "fundamentals were public knowledge as of the decision "
                    "date — flagged unverifiable rather than assumed safe."
                ),
            )

        cached_d = None
        if row_as_of:
            try:
                cached_d = _coerce_decision_date(str(row_as_of))
            except ValueError:
                cached_d = None  # an unreadable cache day is no evidence

        if report_d <= decision_d:
            if filed_d is not None:
                evidence = f"filed {filed_d.isoformat()}"
            elif cached_d is not None and cached_d <= decision_d:
                evidence = f"cached {cached_d.isoformat()}"
            else:
                return PITAuditResult(
                    symbol=symbol,
                    decision_date=decision_d.isoformat(),
                    verdict="UNVERIFIABLE",
                    report_date=report_d.isoformat(),
                    report_date_source_key=source_key,
                    fields_checked=fields_checked,
                    reason=(
                        f"Report date {report_d.isoformat()} (from {source_key}) is "
                        f"on/before decision date {decision_d.isoformat()}, but no "
                        "filing date and no row cached by then shows the figures "
                        "were public yet."
                    ),
                )
            return PITAuditResult(
                symbol=symbol,
                decision_date=decision_d.isoformat(),
                verdict="PASS",
                report_date=report_d.isoformat(),
                report_date_source_key=source_key,
                fields_checked=fields_checked,
                reason=(
                    f"Report date {report_d.isoformat()} (from {source_key}) is "
                    f"on/before decision date {decision_d.isoformat()} and the "
                    f"figures were {evidence} — no look-ahead detected."
                ),
            )

        return PITAuditResult(
            symbol=symbol,
            decision_date=decision_d.isoformat(),
            verdict="FAIL",
            report_date=report_d.isoformat(),
            report_date_source_key=source_key,
            fields_checked=fields_checked,
            reason=(
                f"Report date {report_d.isoformat()} (from {source_key}) is AFTER "
                f"decision date {decision_d.isoformat()} — fundamentals were "
                "NOT public knowledge at the decision date (look-ahead bias)."
            ),
        )

    except Exception as exc:  # noqa: BLE001 - dead-letter resilience, CONSTRAINT #6
        logger.error(
            "PIT fundamentals audit(%s) raised unexpectedly: %s", symbol, exc,
        )
        return PITAuditResult(
            symbol=symbol,
            decision_date=str(decision_date),
            verdict="FAIL",
            fields_checked=fields_checked,
            reason=f"Audit raised an unexpected exception: {exc}",
            error=str(exc),
        )


def audit_from_historical_store(
    store,
    symbol: str,
    decision_date,
    *,
    fields_checked: Optional[List[str]] = None,
    as_of: bool = False,
) -> PITAuditResult:
    """Convenience wrapper: pull a cached raw payload for *symbol* out of a
    ``data.historical_store.HistoricalStore`` instance and audit it against
    *decision_date*.

    ``as_of=False`` (default) audits the NEWEST cached row. For a past
    decision date that row usually carries a later report, so it can FAIL
    although the data held back then was fine. ``as_of=True`` audits the row
    that was current on the decision date (newest ``as_of`` day on or before
    it, ``HistoricalStore.read_fundamentals_row_as_of``); there a FAIL means a
    row the platform already held carried a report dated after the decision.
    Rows cached after the decision date never affect an ``as_of`` result.

    Uses the store's private ``_read_fundamentals_row`` helper (returns
    ``(as_of_str, typed_dict, raw_json_str)``) rather than the public
    ``get_fundamentals()`` because the public method may trigger a live
    refetch — this audit is meant to run purely against whatever is already
    cached, offline. Dead-letter resilient: any failure (missing row,
    corrupt JSON, DB error) degrades to an UNVERIFIABLE/FAILED result rather
    than raising.
    """
    if as_of:
        return _audit_row_current_on(store, symbol, decision_date, fields_checked)

    try:
        row = store._read_fundamentals_row(symbol.upper())
    except Exception as exc:
        logger.warning(
            "audit_from_historical_store(%s): DB read failed: %s", symbol, exc,
        )
        return PITAuditResult(
            symbol=symbol,
            decision_date=str(decision_date),
            verdict="UNVERIFIABLE",
            fields_checked=list(fields_checked) if fields_checked else [],
            reason=f"Could not read cached fundamentals row: {exc}",
            error=str(exc),
        )

    if row is None:
        return PITAuditResult(
            symbol=symbol,
            decision_date=str(decision_date),
            verdict="UNVERIFIABLE",
            fields_checked=list(fields_checked) if fields_checked else [],
            reason=f"No cached fundamentals_history row found for {symbol.upper()}.",
        )

    row_as_of_str, _typed_dict, raw_json_str = row

    # Prefer the dedicated report_date column (persisted by
    # HistoricalStore._upsert_fundamentals) when available — avoids
    # re-parsing raw_json on every audit call. Fall back to raw_json
    # directly (e.g. rows written before this column existed).
    stored_report_date: Optional[str] = None
    try:
        stored_report_date = store._read_fundamentals_report_date(symbol.upper())
    except Exception as exc:
        logger.debug(
            "audit_from_historical_store(%s): report_date column read failed: %s",
            symbol, exc,
        )

    row_as_of = _str_day(row_as_of_str)
    result = audit_fundamentals_snapshot(
        symbol, decision_date,
        _payload_from_row(symbol, stored_report_date, raw_json_str),
        fields_checked=fields_checked, row_as_of=row_as_of,
    )
    result.row_as_of = row_as_of
    return result


def _str_day(value: Any) -> Optional[str]:
    return str(value)[:10] if value else None


def _payload_from_row(symbol: str, report_date: Optional[str],
                      raw_json_str: Optional[str]) -> Dict[str, Any]:
    """The payload to audit for one stored row: its decoded ``raw_json``, with
    the ``report_date`` column taking the place of its date keys when set.
    Filing-date keys are kept either way. ``{}`` is UNVERIFIABLE downstream."""
    decoded: Dict[str, Any] = {}
    if raw_json_str:
        try:
            import json
            loaded = json.loads(raw_json_str)
            decoded = loaded if isinstance(loaded, dict) else {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("PIT audit(%s): raw_json decode failed: %s", symbol, exc)
    if not report_date:
        return decoded
    filing = {k: decoded[k] for k in FILING_DATE_KEYS if k in decoded}
    return {"report_date": report_date, **filing}


def _audit_row_current_on(store, symbol: str, decision_date,
                          fields_checked: Optional[List[str]]) -> PITAuditResult:
    """``audit_from_historical_store(..., as_of=True)``. Never raises."""
    checked = list(fields_checked) if fields_checked else []
    try:
        decision_d = _coerce_decision_date(decision_date)
    except Exception as exc:  # noqa: BLE001 - fail closed, same as the snapshot audit
        return PITAuditResult(
            symbol=symbol, decision_date=str(decision_date), verdict="FAIL",
            fields_checked=checked,
            reason=f"decision_date could not be parsed: {exc}", error=str(exc),
        )
    day = decision_d.isoformat()
    try:
        row = store.read_fundamentals_row_as_of(symbol.upper(), day)
    except Exception as exc:  # noqa: BLE001
        logger.warning("PIT as-of audit(%s, %s): DB read failed: %s", symbol, day, exc)
        return PITAuditResult(
            symbol=symbol, decision_date=day, verdict="UNVERIFIABLE",
            fields_checked=checked,
            reason=f"Could not read the fundamentals row current on {day}: {exc}",
            error=str(exc),
        )
    if row is None:
        return PITAuditResult(
            symbol=symbol, decision_date=day, verdict="UNVERIFIABLE",
            fields_checked=checked,
            reason=(f"No fundamentals_history row for {symbol.upper()} was cached on "
                    f"or before {day}, so there is nothing that was current then to check."),
        )
    row_as_of, report_date, raw_json_str = row
    result = audit_fundamentals_snapshot(
        symbol, day, _payload_from_row(symbol, report_date, raw_json_str),
        fields_checked=fields_checked, row_as_of=_str_day(row_as_of),
    )
    result.row_as_of = _str_day(row_as_of)
    return result


def format_pit_audit_summary(results: List[PITAuditResult]) -> str:
    """Human-readable summary block for a batch of PIT audit results,
    intended for the Gravity suite / CLI reporting — mirrors
    ``format_stress_summary()`` in ``validation/stress_scenarios.py``.
    """
    lines: List[str] = []
    lines.append("=" * 64)
    lines.append(" POINT-IN-TIME (PIT) FUNDAMENTALS AUDIT")
    lines.append("=" * 64)

    if not results:
        lines.append(" NO RESULTS — nothing was audited.")
        lines.append("=" * 64)
        return "\n".join(lines)

    n_pass = sum(1 for r in results if r.verdict == "PASS")
    n_fail = sum(1 for r in results if r.verdict == "FAIL")
    n_unverifiable = sum(1 for r in results if r.verdict == "UNVERIFIABLE")
    lines.append(
        f" {len(results)} snapshot(s) audited: {n_pass} PASS, {n_fail} FAIL, "
        f"{n_unverifiable} UNVERIFIABLE"
    )
    lines.append("-" * 64)
    header = f" {'Symbol':<8} {'Decision':>10} {'ReportDate':>12} {'Verdict':>13}"
    lines.append(header)
    for r in results:
        lines.append(
            f" {r.symbol:<8} {r.decision_date:>10} "
            f"{(r.report_date or 'n/a'):>12} {r.verdict:>13}"
        )
    lines.append("=" * 64)
    return "\n".join(lines)


def generate_coverage_report(store) -> pd.DataFrame:
    """Returns a DataFrame summarizing PIT fundamental history coverage per symbol.
    
    Columns: symbol, pit_rows, earliest_report_date, latest_report_date.
    """
    try:
        with store._lock:
            conn = store._get_conn()
            rows = conn.execute(
                """
                SELECT symbol, COUNT(*) as pit_rows, 
                       MIN(report_date) as earliest_report_date, 
                       MAX(report_date) as latest_report_date
                FROM fundamentals_history
                WHERE report_date IS NOT NULL
                GROUP BY symbol
                """
            ).fetchall()
        
        return pd.DataFrame(
            rows, 
            columns=["symbol", "pit_rows", "earliest_report_date", "latest_report_date"]
        )
    except Exception as exc:
        logger.warning("generate_coverage_report failed: %s", exc)
        return pd.DataFrame(columns=["symbol", "pit_rows", "earliest_report_date", "latest_report_date"])

_AUDIT_INJECTION_SOURCE = "audit_injection"
_AUDIT_INJECTION_OFFSET_DAYS = 30
# How many consecutive days past the default offset to try before giving up on
# finding a date with no existing row. A real symbol has at most a handful of
# filings per quarter, so 60 free-slot probes is far more than ever needed.
_AUDIT_INJECTION_MAX_PROBES = 60


def _pick_free_injection_date(store, symbol: str, decision_dt: pd.Timestamp) -> str:
    """Return a YYYY-MM-DD after *decision_dt* with NO existing fundamentals row.

    ``fundamentals_history`` is keyed on ``(symbol, as_of)`` and
    ``upsert_fundamentals_pit`` is an INSERT OR REPLACE with ``as_of =
    report_date``. Injecting on a date that already holds a real filing would
    therefore silently overwrite that filing, and the cleanup would then delete
    it. Probing for a free date first makes the injection purely additive.
    """
    with store._lock:
        conn = store._get_conn()
        taken = {
            row[0]
            for row in conn.execute(
                "SELECT as_of FROM fundamentals_history WHERE symbol = ?",
                (symbol.upper(),),
            ).fetchall()
        }
    for extra in range(_AUDIT_INJECTION_MAX_PROBES):
        candidate = (
            decision_dt + pd.Timedelta(days=_AUDIT_INJECTION_OFFSET_DAYS + extra)
        ).strftime("%Y-%m-%d")
        if candidate not in taken:
            return candidate
    raise RuntimeError(
        f"no free injection date for {symbol.upper()} within "
        f"{_AUDIT_INJECTION_MAX_PROBES} days after the default offset"
    )


def _delete_injection_committed(store, symbol: str, injection_date: str) -> None:
    """Delete the audit's injected row and COMMIT the delete.

    The store's cached connection is a plain sqlite3 connection in its default
    (deferred) transaction mode: a bare ``DELETE`` opens a write transaction
    that stays open until someone commits. Without the explicit ``commit()``
    the connection keeps the database write lock (other writers get
    "database is locked") and, when the connection is closed, the DELETE is
    rolled back, leaving the fake ``pe_ratio=999`` row in the table for good.
    """
    with store._lock:
        conn = store._get_conn()
        try:
            conn.execute(
                "DELETE FROM fundamentals_history "
                "WHERE symbol = ? AND as_of = ? AND source = ?",
                (symbol.upper(), injection_date, _AUDIT_INJECTION_SOURCE),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def audit_no_lookahead_sample(store, symbol: str, decision_date: str) -> bool:
    """Verify that querying get_fundamentals_asof at decision_date is strictly
    unaffected by injecting a later report_date filing. Returns True if isolated.

    The injected row is placed on a date with no existing row (so a real
    filing is never overwritten) and is deleted with a committed DELETE (so it
    never survives the audit). If the injection itself does not land, the
    audit raises instead of reporting a vacuous "isolated".
    """
    import math
    decision_dt = pd.to_datetime(decision_date)

    # 1. Baseline query
    before = store.get_fundamentals_asof(symbol, decision_dt)

    # 2. Inject future look-ahead data on a date that holds no real filing
    future_date = _pick_free_injection_date(store, symbol, decision_dt)
    store.upsert_fundamentals_pit(
        symbol,
        {"pe_ratio": 999.0},
        {},
        report_date=future_date,
        source=_AUDIT_INJECTION_SOURCE,
    )

    try:
        # upsert_fundamentals_pit swallows its own errors (logs a warning). If
        # the row never landed, comparing before/after would trivially "pass"
        # without having tested anything, so fail closed instead.
        with store._lock:
            conn = store._get_conn()
            landed = conn.execute(
                "SELECT 1 FROM fundamentals_history "
                "WHERE symbol = ? AND as_of = ? AND source = ?",
                (symbol.upper(), future_date, _AUDIT_INJECTION_SOURCE),
            ).fetchone()
        if landed is None:
            raise RuntimeError(
                f"lookahead injection for {symbol.upper()} on {future_date} did not "
                "land; the audit is inconclusive"
            )

        # 3. Post-injection query
        after = store.get_fundamentals_asof(symbol, decision_dt)

        # 4. Compare
        def _is_same(a, b):
            if isinstance(a, float) and math.isnan(a) and isinstance(b, float) and math.isnan(b):
                return True
            return a == b

        for k in before:
            if not _is_same(before[k], after.get(k, float('nan'))):
                return False
        return True
    finally:
        # 5. Cleanup (committed, so the fake row can never persist)
        _delete_injection_committed(store, symbol, future_date)
