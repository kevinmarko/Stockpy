"""
Paper corporate actions: stock splits and cash dividends on the paper ledger.

Why
    Paper positions are marked at raw (unadjusted) FMP quotes. Without this,
    a 4-for-1 split shows a -75% loss on a position whose real value did not
    change, and a dividend drops the mark on the ex-date with no cash credit
    (``.claude/paper_fill_realism_audit_2026_11_findings.md`` §5,
    ``docs/known_issues/paper_corporate_actions_2026_11.md``).

When
    ``pipeline/production_steps.py::PaperCorporateActionsStep``, right after
    the data fetch, i.e. before any paper mark or order of the cycle. Each
    symbol is fetched once per ET session: a successful fetch writes a
    ``paper_corporate_action_checks`` marker; a failed one writes nothing, so
    the next cycle retries. Applying is exactly-once per (symbol, ex-date,
    action type) whatever the number of cycles, restarts or retries
    (``PaperAccountStore.apply_split``).

Source
    FMP only, through the shared client and throttle (``data/fmp_client.py``:
    ``splits`` and ``dividends``). There is no yfinance fallback for splits in
    ``data/market_data.py``'s ``CompositeProvider``, and its dividend chain is
    split-adjusted with no pay dates, so it is not used. A split is never
    inferred from a price move. FMP unavailable -> nothing applied, a WARNING,
    retried next cycle (CONSTRAINT #4/#6).

Which symbols
    Open non-option paper positions (every strategy_id: main_pipeline and all
    sleeves share the account) and open rule-shadow legs. An action whose
    ex-date begins at or before the earliest entry booked for the symbol
    cannot have touched it and is ignored, so old history is never written to
    the ledger. Options are out of scope.
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")

Fetcher = Callable[[str], Any]


@dataclass(frozen=True)
class SplitEvent:
    symbol: str
    ex_date: str  # YYYY-MM-DD
    numerator: float
    denominator: float

    @property
    def ratio(self) -> float:
        return self.numerator / self.denominator


@dataclass
class CorporateActionsReport:
    ran: bool = False
    reason: Optional[str] = None
    session_date: Optional[str] = None
    symbols_watched: int = 0
    symbols_fetched: Dict[str, List[str]] = field(default_factory=dict)  # action -> symbols
    fetch_failed: Dict[str, str] = field(default_factory=dict)           # "action:SYM" -> reason
    unknown_entry_ts: List[str] = field(default_factory=list)            # "strategy_id/SYM"
    splits: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def et_session_date(now: Optional[datetime] = None) -> str:
    """The ET calendar date of ``now`` (default: the current instant)."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(_ET).date().isoformat()


def _pos_finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if (math.isfinite(f) and f > 0.0) else None


def _iso_date(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10]).isoformat()
    except ValueError:
        return None


def parse_splits(symbol: str, payload: Any) -> Tuple[Optional[List[SplitEvent]], Optional[str]]:
    """``(events oldest first, None)`` from FMP's ``/splits`` payload, or
    ``(None, reason)`` when the payload is not a list (a malformed answer is
    not "no splits"). Rows without a parseable date or a positive finite
    numerator/denominator are dropped one by one, never guessed."""
    if not isinstance(payload, list):
        return None, f"malformed_payload:{type(payload).__name__}"
    sym = str(symbol).upper().strip()
    out: Dict[str, SplitEvent] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        row_sym = str(row.get("symbol") or sym).upper().strip()
        if row_sym != sym:
            continue
        ex = _iso_date(row.get("date"))
        num, den = _pos_finite(row.get("numerator")), _pos_finite(row.get("denominator"))
        if ex is None or num is None or den is None:
            logger.warning("Paper corporate actions: dropping unusable %s split row %r", sym, row)
            continue
        out[ex] = SplitEvent(sym, ex, num, den)
    return [out[k] for k in sorted(out)], None


def _default_fetch_splits(symbol: str) -> Any:
    from data import fmp_client

    return fmp_client.splits(symbol)


def _fetch(fetcher: Fetcher, symbol: str) -> Tuple[Any, Optional[str]]:
    """``(payload, None)`` or ``(None, reason)``; never raises."""
    try:
        return fetcher(symbol), None
    except Exception as exc:  # noqa: BLE001 -- FMPUnavailable and anything else: retry next cycle
        return None, f"{type(exc).__name__}: {exc}"[:200]


def _apply_splits_for_symbol(store: Any, sym: str, anchor: datetime, today: str,
                             events: List[SplitEvent], may_persist: Callable[[], bool],
                             report: CorporateActionsReport) -> bool:
    """Apply the symbol's due, unapplied splits oldest first. False when the
    cycle stopped persisting mid-way (the caller stops)."""
    for ev in events:
        if ev.ex_date > today:
            continue  # announced, not effective yet
        if store.ex_date_start_utc(ev.ex_date) <= anchor:
            continue  # before anything was booked for the symbol
        if store.corporate_action_applied(sym, ev.ex_date, "split"):
            continue
        if not may_persist():
            return False
        res = store.apply_split(sym, ev.ex_date, ev.numerator, ev.denominator, source="fmp")
        report.splits.append(res)
    return True


def run_paper_corporate_actions(
    store: Any,
    *,
    now: Optional[datetime] = None,
    may_persist: Callable[[], bool] = lambda: True,
    fetch_splits: Optional[Fetcher] = None,
) -> CorporateActionsReport:
    """Fetch and apply due corporate actions for every symbol the paper
    ledger holds. ``may_persist`` is checked before every write (the cycle's
    ``should_persist``). Never raises for a per-symbol problem; a database
    error reading the watchlist propagates to the step, which logs it."""
    fetch_splits = fetch_splits or _default_fetch_splits
    report = CorporateActionsReport(session_date=et_session_date(now))
    today = report.session_date
    anchors, unknown = store.corporate_action_watchlist()
    report.symbols_watched = len(anchors)
    report.unknown_entry_ts = sorted(f"{sid}/{sym}" for sym, sid in unknown)
    if unknown:
        logger.warning(
            "Paper corporate actions: %d open position(s) have no entry_ts, so whether they were "
            "held across a split/ex-date cannot be told; they are never adjusted: %s",
            len(unknown), ", ".join(report.unknown_entry_ts[:20]),
        )
    report.ran = True
    if not anchors:
        report.reason = "no_open_stock_positions"
        return report

    checked = store.corporate_action_checked_symbols(today, "split")
    fetched: List[str] = []
    for sym in sorted(anchors):
        if sym in checked:
            continue
        payload, err = _fetch(fetch_splits, sym)
        events: Optional[List[SplitEvent]] = None
        if err is None:
            events, err = parse_splits(sym, payload)
        if err is not None or events is None:
            report.fetch_failed[f"split:{sym}"] = err or "unknown"
            continue
        if not _apply_splits_for_symbol(store, sym, anchors[sym], today, events, may_persist, report):
            report.reason = "stopped_persisting"
            break
        if not may_persist():
            report.reason = "stopped_persisting"
            break
        store.mark_corporate_action_checked([sym], today, "split")
        fetched.append(sym)
    report.symbols_fetched["split"] = fetched
    if report.fetch_failed:
        logger.warning(
            "Paper corporate actions: FMP fetch failed for %d symbol(s); nothing applied for them, "
            "retried next cycle: %s", len(report.fetch_failed),
            "; ".join(f"{k} ({v})" for k, v in list(report.fetch_failed.items())[:10]),
        )
    return report
