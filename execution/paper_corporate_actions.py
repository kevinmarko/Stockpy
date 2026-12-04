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

Split calendar gate (paper-LAB ledger only, 2026-12-03)
    The lab ledger watches ~500 names, so its once-per-session per-symbol
    ``/splits`` calls dominated the FMP ledger. For a lab symbol whose
    ``"split"`` marker is missing today the runner may instead use the day's
    ``/splits-calendar`` (``data/split_calendar.py``, already fetched once per
    ET day) as a NEGATIVE filter: it skips the symbol's call when the calendar
    is known, the symbol was fully checked within the calendar window with an
    anchor no later than today's, the calendar lists no unapplied split for it
    and it is not its weekly full-check day (``_SplitCalendarGate``). A split is
    never applied from a calendar row, and any unknown means the full per-symbol
    check below. Main and sleeves ledgers never use the gate.

Dividend calendar gate (paper-LAB ledger only, 2026-12-04)
    Same idea for ``/dividends`` (``data/dividend_calendar.py``, one
    ``/dividends-calendar`` request per ET day for ``[today - 8, today]``),
    scope ``_DIVIDEND_GATE_LEDGERS`` = the lab ledger only; main and sleeves keep
    the daily per-symbol call. After a lab symbol's splits are done, its dividend
    call is skipped only when the calendar is known AND the symbol has a dividend
    full-check record that is not stale (its date is not before
    ``max(window_start, today - 7)``, not after today; the window is 8 days so
    every ex-date after the last full check is inside it, with one day of slack)
    AND its anchor is no later than the record's AND the calendar lists no
    unbooked ex-date for it in (anchor, today] (presence alone triggers; the
    calendar's amount is never read) AND it is not its weekly phase day AND the
    cycle memo does not already hold a covering payload (a free full check).
    Anything unknown is a full per-symbol check. NOTHING is ever booked from a
    calendar row: amounts, pay dates and the raw-``dividend`` basis come only from
    ``/dividends`` through ``parse_dividends``. Accepted residual risk (operator,
    2026-12-04): a dividend the calendar misses is booked by the weekly phase-day
    full check, up to 5 sessions late, once, with order-history eligibility.
    ``pay_due_dividends`` never depends on a fetch, so booked dividends are paid
    on their pay date whatever the gate does.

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
import threading
import zlib
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from data.dividend_calendar import _STALE_DAYS as _DIVIDEND_STALE_DAYS
from data.paper_account_store import LEDGER_LAB
from data.split_calendar import canonical_symbol as _calendar_canonical_symbol

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")

Fetcher = Callable[[str], Any]

#: (canonical symbol, ex-date) calendar/``/splits`` disagreements already logged at WARNING this
#: process: a row ``/splits`` never lists (a stock-dividend row) stays in the calendar window for
#: days, so later sessions log it at DEBUG. The per-run report still carries every one.
_WARNED_DISAGREEMENTS: set = set()
_WARNED_LOCK = threading.Lock()
#: Same for dividends: (canonical symbol, ex-date) a calendar row listed that ``/dividends`` did not.
_WARNED_DIV_DISAGREEMENTS: set = set()

#: Above this many requested rows a ``limit`` buys nothing (a monthly payer's
#: full history is about 100 rows); the full history is asked for instead.
_DIVIDENDS_MAX_LIMITED_ROWS = 40


@dataclass(frozen=True)
class SplitEvent:
    symbol: str
    ex_date: str  # YYYY-MM-DD
    numerator: float
    denominator: float
    #: FMP ``splitType`` ("stock-split", "stock-dividend", "bonus-issue",
    #: "adr-change", "spin-off", or None when FMP leaves it blank).
    split_type: Optional[str] = None

    @property
    def ratio(self) -> float:
        return self.numerator / self.denominator


@dataclass(frozen=True)
class DividendEvent:
    symbol: str
    ex_date: str                 # YYYY-MM-DD
    amount_per_share: float      # raw declared amount (FMP ``dividend``), not split-adjusted
    pay_date: Optional[str]      # FMP ``paymentDate``; None -> paid on the ex-date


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
    dividends: List[Dict[str, Any]] = field(default_factory=list)
    payments: List[Dict[str, Any]] = field(default_factory=list)
    #: Outstanding operator items from the ledger (None = unreadable).
    attention: Optional[List[Dict[str, Any]]] = field(default_factory=list)
    #: Items this cycle newly found (alerted once).
    new_attention: List[str] = field(default_factory=list)
    #: Lab split calendar gate: symbols whose per-symbol /splits call was skipped.
    split_calendar_skipped: List[str] = field(default_factory=list)
    #: Lab split calendar gate: a calendar row triggered a full check and /splits did
    #: not list it ("SYM ex-date"): nothing applied, marker written.
    calendar_disagreements: List[str] = field(default_factory=list)
    #: Lab dividend calendar gate: symbols whose per-symbol /dividends call was skipped.
    dividend_calendar_skipped: List[str] = field(default_factory=list)
    #: Lab dividend calendar gate: a calendar row triggered a full check and /dividends did
    #: not list that ex-date ("SYM ex-date"): nothing booked, marker written.
    dividend_calendar_disagreements: List[str] = field(default_factory=list)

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
        st = row.get("splitType")
        out[ex] = SplitEvent(sym, ex, num, den, str(st).strip().lower() if st else None)
    return [out[k] for k in sorted(out)], None


def parse_dividends(symbol: str, payload: Any) -> Tuple[Optional[List[DividendEvent]], Optional[str]]:
    """``(events oldest first, None)`` from FMP's ``/dividends`` payload, or
    ``(None, reason)`` when it is not a list. The amount is the raw declared
    ``dividend`` (per share as of that ex-date: verified live 2026-11-18 on
    NVDA, ``dividend=0.04, adjDividend=0.004`` across the 10:1 split), since
    the eligible qty is reconstructed in that date's share basis. A row
    without a parseable ex-date or a positive finite ``dividend`` is dropped,
    never guessed (no fallback to ``adjDividend``: wrong basis)."""
    if not isinstance(payload, list):
        return None, f"malformed_payload:{type(payload).__name__}"
    sym = str(symbol).upper().strip()
    out: Dict[str, DividendEvent] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        if str(row.get("symbol") or sym).upper().strip() != sym:
            continue
        ex = _iso_date(row.get("date"))
        dps = _pos_finite(row.get("dividend"))
        if ex is None or dps is None:
            logger.warning("Paper corporate actions: dropping unusable %s dividend row %r", sym, row)
            continue
        out[ex] = DividendEvent(sym, ex, dps, _iso_date(row.get("paymentDate")))
    return [out[k] for k in sorted(out)], None


def _default_fetch_dividends(symbol: str, limit: Optional[int] = None) -> Any:
    from data import fmp_client

    return fmp_client.dividends(symbol, limit=limit)


# A fetcher that accepts ``limit=`` says so; plain one-argument fakes stay
# unchanged and are always asked for the full history.
_default_fetch_dividends.supports_limit = True  # type: ignore[attr-defined]


def _default_fetch_splits(symbol: str) -> Any:
    from data import fmp_client

    return fmp_client.splits(symbol)


class FetchMemo:
    """One FMP split/dividend fetch per symbol per memo, shared by every paper
    ledger a cycle runs corporate actions for (main, sleeves, lab):
    ``PaperCorporateActionsStep`` builds one per step run (2026-12-01,
    ``execution/paper_sleeves_ledger.py``). A failed fetch is memoised too
    (its exception is raised again), so a symbol FMP refused is not asked
    for again by the next ledger in the same cycle; each ledger still records
    the failure and retries next cycle. Thread-safe."""

    def __init__(self, fetch_splits: Optional[Fetcher] = None,
                 fetch_dividends: Optional[Fetcher] = None) -> None:
        import threading

        self._fetchers = {"split": fetch_splits or _default_fetch_splits,
                          "dividend": fetch_dividends or _default_fetch_dividends}
        self._memo: Dict[Tuple[str, str], Tuple[bool, Any]] = {}
        # Dividends keep the WIDEST payload per symbol: (value, rows requested
        # or None for the full history, complete). A ledger with an older
        # anchor widens it at most once; one with a younger anchor reuses it.
        self._div_memo: Dict[str, Tuple[Any, Optional[int], bool]] = {}
        self._lock = threading.Lock()
        self.calls: Dict[str, int] = {"split": 0, "dividend": 0}
        self._calendar: Dict[str, Any] = {}
        self._div_calendar: Dict[Any, Any] = {}

    def holds_dividends(self, symbol: str, rows_needed: int) -> bool:
        """Whether this memo already holds a dividends answer that makes a full
        check free for ``rows_needed`` newest rows: a complete payload, one at
        least that wide, or a memoised full-history failure."""
        sym = str(symbol).upper()
        with self._lock:
            failed = self._memo.get(("dividend", sym))
            if failed is not None and not failed[0]:
                return True
            hit = self._div_memo.get(sym)
            if hit is None:
                return False
            _value, got, complete = hit
            return bool(complete or (got is not None and got >= rows_needed))

    def dividend_calendar(self, today: date) -> Optional["DividendCalendarView"]:
        """The day's ``/dividends-calendar`` as a :class:`DividendCalendarView`, or
        None when unknown (memoised for this memo's cycle; the fetch itself is the
        single shared one in ``data/dividend_calendar.py``). Never raises."""
        with self._lock:
            if today in self._div_calendar:
                return self._div_calendar[today]
        view: Optional[DividendCalendarView] = None
        try:
            from data import dividend_calendar as _dc

            got = _dc.day_rows(today, allow_fetch=True)
            if got is not None:
                view = DividendCalendarView(got[0], got[1])
        except Exception as exc:  # noqa: BLE001 -- unknown means the full per-symbol path
            logger.warning("Paper corporate actions: dividend calendar unavailable (%s)", exc)
        with self._lock:
            self._div_calendar[today] = view
        return view

    def holds_splits(self, symbol: str) -> bool:
        """Whether this memo already holds the symbol's ``/splits`` answer (a
        success or a memoised failure): asking for it again costs no call."""
        with self._lock:
            return ("split", str(symbol).upper()) in self._memo

    def split_calendar(self, today: date) -> Optional["SplitCalendarView"]:
        """The day's ``/splits-calendar`` as a :class:`SplitCalendarView`, or None
        when unknown (memoised for this memo's cycle; the fetch itself is the
        single shared one in ``data/split_calendar.py``). Never raises."""
        with self._lock:
            if today in self._calendar:
                return self._calendar[today]
        view: Optional[SplitCalendarView] = None
        try:
            from data import split_calendar as _sc

            got = _sc.day_rows(today, allow_fetch=True)
            if got is not None:
                view = SplitCalendarView(got[0], got[1])
        except Exception as exc:  # noqa: BLE001 -- unknown means the full per-symbol path
            logger.warning("Paper corporate actions: split calendar unavailable (%s)", exc)
        with self._lock:
            self._calendar[today] = view
        return view

    def _get(self, kind: str, symbol: str) -> Any:
        key = (kind, str(symbol).upper())
        with self._lock:
            hit = self._memo.get(key)
            if hit is None:
                self.calls[kind] += 1
                try:
                    hit = (True, self._fetchers[kind](symbol))
                except Exception as exc:  # noqa: BLE001 -- memoised and re-raised below
                    hit = (False, exc)
                self._memo[key] = hit
        ok, value = hit
        if not ok:
            raise value
        return value

    def splits(self, symbol: str) -> Any:
        return self._get("split", symbol)

    def dividends(self, symbol: str, limit: Optional[int] = None) -> Any:
        """The symbol's dividend payload, at least ``limit`` rows wide (``None``
        = the full history). A fetcher without ``supports_limit`` is always
        called with the symbol alone and its payload counts as the full
        history. A failed FULL-history fetch is memoised for every width and
        re-raised; a failed limited fetch is only re-raised (not memoised)."""
        fetcher = self._fetchers["dividend"]
        if not getattr(fetcher, "supports_limit", False):
            limit = None
        key = ("dividend", str(symbol).upper())
        with self._lock:
            failed = self._memo.get(key)
            if failed is not None and not failed[0]:
                raise failed[1]
            hit = self._div_memo.get(key[1])
            if hit is not None:
                value, got, complete = hit
                if complete or (limit is not None and got is not None and got >= limit):
                    return value
            self.calls["dividend"] += 1
            try:
                value = fetcher(symbol, limit=limit) if limit is not None else fetcher(symbol)
            except Exception as exc:  # noqa: BLE001 -- re-raised
                if limit is None:
                    # Only the full-history outcome is final. A failed limited
                    # request is not memoised: the caller falls back to the
                    # full history, and a later width may still succeed.
                    self._memo[key] = (False, exc)
                raise
            complete = limit is None or not isinstance(value, list) or len(value) < limit
            self._div_memo[key[1]] = (value, limit, complete)
            return value

    dividends.supports_limit = True  # type: ignore[attr-defined]


canonical_symbol = _calendar_canonical_symbol  # one shared helper (data/split_calendar.py)


class SplitCalendarView:
    """The day's split calendar indexed by canonical symbol: the window it
    covers and, per symbol, its ``(ex_date ISO, ratio)`` rows."""

    def __init__(self, window_start: date, rows: List[Dict[str, Any]]) -> None:
        self.window_start = window_start
        self.by_symbol: Dict[str, List[Tuple[str, float]]] = {}
        for r in rows:
            try:
                self.by_symbol.setdefault(canonical_symbol(r["symbol"]), []).append(
                    (str(r["date"])[:10], float(r["ratio"])))
            except (KeyError, TypeError, ValueError):
                continue  # an unreadable row is just not a trigger; the weekly full check covers it

    def rows_for(self, symbol: str) -> List[Tuple[str, float]]:
        return self.by_symbol.get(canonical_symbol(symbol), [])


#: Weekly full-check cycle length for the lab split gate: five ET weekdays (Mon-Fri), so each
#: symbol is fully checked on one fixed weekday whatever the gate says (a fixed algorithm
#: constant: it bounds how long a split FMP lists late can wait).
_PHASE_DAYS = 5


def _phase_day(symbol: str) -> int:
    return zlib.crc32(canonical_symbol(symbol).encode()) % _PHASE_DAYS


class _SplitCalendarGate:
    """Decides, for a lab symbol with no split marker today, whether the
    per-symbol ``/splits`` call can be skipped (see the module docstring).
    ``decide`` returns ``(True, trigger_rows)`` for a full check (the rows are
    the calendar splits that triggered it, possibly empty) and ``(False, [])``
    for the calendar path. It only ever skips a call, never applies anything."""

    def __init__(self, store: Any, view: SplitCalendarView, today: str,
                 anchors: Dict[str, datetime], memo_holds: Optional[Callable[[str], bool]]) -> None:
        self.store, self.view, self.today, self.memo_holds = store, view, today, memo_holds
        self.today_d = date.fromisoformat(today)
        self.records = store.split_full_checks(list(anchors))
        self.weekday = self.today_d.weekday()

    def decide(self, sym: str, anchor: datetime) -> Tuple[bool, List[Tuple[str, float]]]:
        rec = self.records.get(sym.upper())
        if rec is None:
            return True, []                       # 2: never fully checked here
        last_day, last_anchor = rec
        try:
            if anchor < last_anchor:
                return True, []                   # 3: the anchor moved earlier
            if date.fromisoformat(str(last_day)[:10]) < self.view.window_start:
                return True, []                   # 4: the last full check is older than the calendar window
        except (TypeError, ValueError):
            return True, []
        if self.memo_holds is not None and self.memo_holds(sym):
            return True, []                       # 7: free, another ledger already fetched it
        triggers: List[Tuple[str, float]] = []
        for ex, ratio in self.view.rows_for(sym):
            if abs(ratio - 1.0) < 1e-9:
                continue
            if self.store.ex_date_start_utc(ex) <= anchor:
                continue
            if self.store.corporate_action_applied(sym, ex, "split"):
                continue
            triggers.append((ex, ratio))          # 5: a calendar split not applied here
        if triggers:
            return True, triggers
        if self.weekday < 5 and self.weekday == _phase_day(sym):
            return True, []                       # 6: this symbol's weekly full-check day
        return False, []


#: Ledgers whose dividend fetches may be gated by the calendar (operator, 2026-12-04: the lab only;
#: main holds the paper track record, and sleeves are a separate decision).
_DIVIDEND_GATE_LEDGERS = frozenset({LEDGER_LAB})


class DividendCalendarView:
    """The day's dividend calendar indexed by canonical symbol: the window it
    covers and, per symbol, its ex-date ISO strings (``None`` = a row whose date
    could not be read, which triggers a full check)."""

    def __init__(self, window_start: date, rows: List[Dict[str, Any]]) -> None:
        self.window_start = window_start
        self.by_symbol: Dict[str, List[Optional[str]]] = {}
        for r in rows:
            try:
                ex = r.get("date")
                self.by_symbol.setdefault(canonical_symbol(r["symbol"]), []).append(
                    None if ex is None else str(ex)[:10])
            except (KeyError, TypeError, AttributeError):
                continue  # a row with no symbol is not attributable; the weekly check covers it

    def rows_for(self, symbol: str) -> List[Optional[str]]:
        return self.by_symbol.get(canonical_symbol(symbol), [])


class _DividendCalendarGate:
    """Decides, for a lab symbol that is held, has no dividend marker today and
    whose splits are done, whether its per-symbol ``/dividends`` call can be
    skipped (see the module docstring). ``decide`` returns ``(True, triggers)``
    for a full check (``triggers`` are the calendar ex-dates that caused it, a
    ``None`` entry being a row with an unreadable date) and ``(False, [])`` for
    the calendar path. It only ever skips a call, never books anything."""

    def __init__(self, store: Any, view: DividendCalendarView, today: str,
                 records: Dict[str, Tuple[str, datetime]],
                 memo_holds: Optional[Callable[[str, int], bool]]) -> None:
        self.store, self.view, self.today, self.memo_holds = store, view, today, memo_holds
        self.today_d = date.fromisoformat(today)
        self.records = records
        self.weekday = self.today_d.weekday()
        # Last full check must be no older than this. The window starts 8 days back, so the
        # 7-day bound is the binding one and every ex-date after the record is inside the window.
        self.stale_before = max(view.window_start, self.today_d - timedelta(days=_DIVIDEND_STALE_DAYS))

    def decide(self, sym: str, anchor: datetime) -> Tuple[bool, List[Optional[str]]]:
        rec = self.records.get(sym.upper())
        if rec is None:
            return True, []                       # 2: never fully checked here
        last_day, last_anchor = rec
        try:
            if anchor < last_anchor:
                return True, []                   # 3: the anchor moved earlier
            last_d = date.fromisoformat(str(last_day)[:10])
            if last_d < self.stale_before or last_d > self.today_d:
                return True, []                   # 4: stale (or future-dated) record
        except (TypeError, ValueError):
            return True, []
        triggers: List[Optional[str]] = []
        for ex in self.view.rows_for(sym):
            if ex is None:
                triggers.append(None)             # 6: unreadable date, fail closed
                continue
            if ex > self.today or self.store.ex_date_start_utc(ex) <= anchor:
                continue
            if self.store.corporate_action_applied(sym, ex, "dividend"):
                continue
            triggers.append(ex)                   # 5: listed and not booked here
        if triggers:
            return True, triggers
        if self.weekday < 5 and self.weekday == _phase_day(sym):
            return True, []                       # 7: this symbol's weekly full-check day
        if self.memo_holds is not None and self.memo_holds(sym, _dividends_rows_needed(anchor, self.today)):
            return True, []                       # 8: free, the memo already holds a covering payload
        return False, []


def _fetch(fetcher: Fetcher, symbol: str) -> Tuple[Any, Optional[str]]:
    """``(payload, None)`` or ``(None, reason)``; never raises."""
    try:
        return fetcher(symbol), None
    except Exception as exc:  # noqa: BLE001 -- FMPUnavailable and anything else: retry next cycle
        return None, f"{type(exc).__name__}: {exc}"[:200]


def _dividends_rows_needed(anchor: datetime, today: str) -> int:
    """Rows of newest-first dividend history that cover ``[anchor, today]``:
    one a month at most (25 days per row), four spare for announced future
    dates and a shifted ex-date, never fewer than six."""
    try:
        days = max(0, (date.fromisoformat(today) - anchor.date()).days)
    except (TypeError, ValueError):
        return _DIVIDENDS_MAX_LIMITED_ROWS
    return max(6, math.ceil(days / 25) + 4)


def _dividends_cover_window(store: Any, payload: Any, n: int, anchor: datetime) -> Optional[bool]:
    """Whether a payload fetched with ``limit=n`` holds every row the loop can
    use. ``True``: a short page (FMP returned its whole history) or a
    newest-first page whose oldest ex-date is at or before the anchor (older
    rows are ignored anyway). ``False``: a full page that stops short of the
    anchor. ``None``: the page is oldest-first, so the newest rows are missing
    and widening cannot help (only the full history will)."""
    from data.fmp_recent_rows import newest_first

    if not isinstance(payload, list) or len(payload) < n:
        return True  # complete, or malformed (parse_dividends reports it)
    order = newest_first(payload)
    if order is False:
        return None
    dated = [ex for ex in (_iso_date(r.get("date")) for r in payload if isinstance(r, dict)) if ex]
    if not dated:
        return False
    return store.ex_date_start_utc(min(dated)) <= anchor


def _fetch_dividends_covering(store: Any, fetcher: Fetcher, sym: str, anchor: datetime,
                              today: str) -> Tuple[Any, Optional[str]]:
    """``(payload, None)`` or ``(None, reason)``: the dividend history asked for
    only as far back as the position needs (FMP PR 6).

    The loop reads only ex-dates after the symbol's earliest booked entry, so a
    held-40-days position needs about six newest rows, not about 95. A page is
    accepted only when it covers the window; otherwise the width doubles once
    and then the full history is requested, so a short page can never lose an
    ex-date. Exactly-once booking is untouched (the applied-marker and anchor
    filters run on whatever rows arrive). Off, or for a fetcher without
    ``supports_limit``: the single full-history call as before."""
    from settings import settings

    if not (getattr(fetcher, "supports_limit", False)
            and getattr(settings, "FMP_DIVIDENDS_RECENT_LIMIT_ENABLED", True)):
        return _fetch(fetcher, sym)
    n = _dividends_rows_needed(anchor, today)
    for width in (n, n * 2):
        if width >= _DIVIDENDS_MAX_LIMITED_ROWS:
            break
        payload, err = _fetch(lambda s, _w=width: fetcher(s, limit=_w), sym)
        if err is not None:
            # FMP refusing or failing a limited request must not stop dividends
            # being booked: try the full history once before reporting failure.
            logger.warning(
                "Paper corporate actions: FMP /dividends for %s with limit=%d failed (%s); "
                "trying the full history.", sym, width, err)
            break
        covered = _dividends_cover_window(store, payload, width, anchor)
        if covered:
            return payload, None
        if covered is False:
            oldest = min((ex for ex in (_iso_date(r.get("date")) for r in payload
                                        if isinstance(r, dict)) if ex), default=None)
            logger.info(
                "Paper corporate actions: FMP /dividends for %s with limit=%d did not reach the "
                "anchor (oldest ex-date %s); widening.", sym, width, oldest)
        if covered is None:
            logger.warning(
                "Paper corporate actions: FMP /dividends for %s with limit=%d is oldest-first; "
                "fetching the full history instead.", sym, width)
            break
    return _fetch(fetcher, sym)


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
        res = store.apply_split(sym, ev.ex_date, ev.numerator, ev.denominator, source="fmp",
                                split_type=ev.split_type)
        report.splits.append(res)
    return True


def _accrue_dividends_for_symbol(store: Any, sym: str, anchor: datetime, today: str,
                                 events: List[DividendEvent], may_persist: Callable[[], bool],
                                 report: CorporateActionsReport) -> bool:
    for ev in events:
        if ev.ex_date > today:
            continue
        if store.ex_date_start_utc(ev.ex_date) <= anchor:
            continue
        if store.corporate_action_applied(sym, ev.ex_date, "dividend"):
            continue
        if not may_persist():
            return False
        report.dividends.append(
            store.accrue_dividend(sym, ev.ex_date, ev.amount_per_share, ev.pay_date, source="fmp"))
    return True


def run_paper_corporate_actions(
    store: Any,
    *,
    now: Optional[datetime] = None,
    may_persist: Callable[[], bool] = lambda: True,
    fetch_splits: Optional[Fetcher] = None,
    fetch_dividends: Optional[Fetcher] = None,
    split_calendar: Optional[Callable[[date], Optional[SplitCalendarView]]] = None,
    memo_holds_splits: Optional[Callable[[str], bool]] = None,
    dividend_calendar: Optional[Callable[[date], Optional[DividendCalendarView]]] = None,
    memo_holds_dividends: Optional[Callable[[str, int], bool]] = None,
) -> CorporateActionsReport:
    """Fetch and apply due corporate actions for every symbol the paper
    ledger holds. ``may_persist`` is checked before every write (the cycle's
    ``should_persist``). Never raises for a per-symbol problem; a database
    error reading the watchlist propagates to the step, which logs it.

    ``split_calendar`` (``today -> SplitCalendarView | None``) turns on the
    split calendar gate, and only for the paper-LAB ledger (``store.ledger``):
    a main or sleeves store ignores it, as does ``None`` (today's behavior) and
    ``PAPER_CA_SPLIT_CALENDAR_ENABLED=False``. ``memo_holds_splits`` says
    whether the cycle's memo already holds a symbol's ``/splits`` answer.
    ``dividend_calendar`` / ``memo_holds_dividends`` do the same for the dividend
    calendar gate (ledgers in ``_DIVIDEND_GATE_LEDGERS`` only, setting
    ``PAPER_CA_DIVIDEND_CALENDAR_ENABLED``); ``None`` is today's behavior."""
    fetch_splits = fetch_splits or _default_fetch_splits
    fetch_dividends = fetch_dividends or _default_fetch_dividends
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
        # Dividends booked while a position was open are still paid on their
        # pay date after it closes.
        if may_persist():
            report.payments = store.pay_due_dividends(today)
        _finish_report(store, report, may_persist)
        return report

    checked_splits = store.corporate_action_checked_symbols(today, "split")
    checked_divs = store.corporate_action_checked_symbols(today, "dividend")
    # Dividends: open positions and recently closed holdings (never shadow legs).
    held = store.corporate_action_ledger_symbols()
    fetched: Dict[str, List[str]] = {"split": [], "dividend": []}
    stopped = False
    gate = _build_gate(store, split_calendar, memo_holds_splits, today, anchors)
    div_candidates = [s for s in anchors if s in held and s not in checked_divs]
    # No symbol needs a dividend decision: do not ask the calendar (it may fetch, metered).
    div_gate = (_build_dividend_gate(store, dividend_calendar, memo_holds_dividends, today,
                                     div_candidates) if div_candidates else None)
    for sym in sorted(anchors):
        # One symbol's failure (a "database is locked", a bad row) never skips
        # the rest (CONSTRAINT #6): it is recorded and retried next cycle,
        # since its check marker is only written after its work succeeded.
        try:
            splits_done = sym in checked_splits
            triggers: List[Tuple[str, float]] = []
            if gate is not None and not splits_done:
                full, triggers = gate.decide(sym, anchors[sym])
                if not full:
                    # Calendar path: no FMP call. The marker means what it always did
                    # ("nothing unapplied is known for this symbol today"); dividends go on.
                    if not may_persist():
                        stopped = True
                        break
                    store.mark_corporate_action_checked([sym], today, "split")
                    report.split_calendar_skipped.append(sym)
                    splits_done = True
            stopped = not _process_symbol(
                store, sym, anchors[sym], today, sym in held, splits_done,
                sym in checked_divs, fetch_splits, fetch_dividends, may_persist, report, fetched,
                triggers=triggers, track_full_check=gate is not None, div_gate=div_gate)
        except Exception as exc:  # noqa: BLE001
            report.fetch_failed[f"error:{sym}"] = f"{type(exc).__name__}: {exc}"[:200]
            logger.error("Paper corporate actions: %s failed (%s); retried next cycle.", sym, exc)
        if stopped:
            break
    report.symbols_fetched = fetched
    # 3. Pay every booked dividend whose pay date has come (no FMP call).
    if not stopped and may_persist():
        try:
            report.payments = store.pay_due_dividends(today)
        except Exception as exc:  # noqa: BLE001
            report.fetch_failed["error:pay_due_dividends"] = f"{type(exc).__name__}: {exc}"[:200]
            logger.error("Paper corporate actions: dividend payments failed (%s); retried next cycle.", exc)
    if stopped:
        report.reason = "stopped_persisting"
    if report.fetch_failed:
        logger.warning(
            "Paper corporate actions: %d symbol step(s) failed; nothing applied for them, "
            "retried next cycle: %s", len(report.fetch_failed),
            "; ".join(f"{k} ({v})" for k, v in list(report.fetch_failed.items())[:10]),
        )
    _finish_report(store, report, may_persist)
    return report


def _process_symbol(store: Any, sym: str, anchor: datetime, today: str, is_held: bool,
                    splits_checked: bool, divs_checked: bool, fetch_splits: Fetcher,
                    fetch_dividends: Fetcher, may_persist: Callable[[], bool],
                    report: CorporateActionsReport, fetched: Dict[str, List[str]],
                    triggers: Optional[List[Tuple[str, float]]] = None,
                    track_full_check: bool = False,
                    div_gate: Optional[_DividendCalendarGate] = None) -> bool:
    """Splits then dividends for one symbol. False = the cycle stopped
    persisting (the caller stops). ``triggers`` are calendar splits that
    caused this full check (lab gate): one ``/splits`` does not list is reported
    as a disagreement and applied never. ``track_full_check`` records the
    successful full check for the gate. ``div_gate`` (lab ledger) may replace the
    ``/dividends`` call with the calendar path, never a booking."""
    # 1. Splits first: a dividend's eligible qty is walked back through them.
    if not splits_checked:
        payload, err = _fetch(fetch_splits, sym)
        events: Optional[List[SplitEvent]] = None
        if err is None:
            events, err = parse_splits(sym, payload)
        if err is not None or events is None:
            report.fetch_failed[f"split:{sym}"] = err or "unknown"
            return True  # no dividends either until the split history is known
        listed = {e.ex_date for e in events}
        for ex, ratio in triggers or []:
            if ex not in listed:
                note = f"{sym} {ex} (calendar ratio {ratio:g})"
                report.calendar_disagreements.append(note)
                key = (canonical_symbol(sym), ex)
                with _WARNED_LOCK:
                    first = key not in _WARNED_DISAGREEMENTS
                    _WARNED_DISAGREEMENTS.add(key)
                logger.log(
                    logging.WARNING if first else logging.DEBUG,
                    "Paper corporate actions: the split calendar lists %s but /splits does not; "
                    "nothing applied (a split is only applied from /splits).", note)
        if not _apply_splits_for_symbol(store, sym, anchor, today, events, may_persist, report):
            return False
        if not may_persist():
            return False
        store.mark_corporate_action_checked([sym], today, "split")
        fetched["split"].append(sym)
        if track_full_check:
            try:
                store.mark_split_full_check(sym, today, anchor)
            except Exception as exc:  # noqa: BLE001 -- no record = a full check next time
                logger.warning("Paper corporate actions: full-check record for %s not written (%s)", sym, exc)
    # 2. Dividends.
    if is_held and not divs_checked:
        div_triggers: List[Optional[str]] = []
        if div_gate is not None:
            full, div_triggers = div_gate.decide(sym, anchor)
            if not full:
                # Calendar path: no FMP call. The marker means what it always did
                # ("nothing unbooked is known for this symbol today").
                if not may_persist():
                    return False
                store.mark_corporate_action_checked([sym], today, "dividend")
                report.dividend_calendar_skipped.append(sym)
                return True
        payload, err = _fetch_dividends_covering(store, fetch_dividends, sym, anchor, today)
        divs: Optional[List[DividendEvent]] = None
        if err is None:
            divs, err = parse_dividends(sym, payload)
        if err is not None or divs is None:
            report.fetch_failed[f"dividend:{sym}"] = err or "unknown"
            return True
        listed_ex = {e.ex_date for e in divs}
        for ex in div_triggers:
            if ex is None or ex in listed_ex:
                continue
            note = f"{sym} {ex}"
            report.dividend_calendar_disagreements.append(note)
            key = (canonical_symbol(sym), ex)
            with _WARNED_LOCK:
                first = key not in _WARNED_DIV_DISAGREEMENTS
                _WARNED_DIV_DISAGREEMENTS.add(key)
            logger.log(
                logging.WARNING if first else logging.DEBUG,
                "Paper corporate actions: the dividend calendar lists %s but /dividends does not; "
                "nothing booked (a dividend is only booked from /dividends).", note)
        if not _accrue_dividends_for_symbol(store, sym, anchor, today, divs, may_persist, report):
            return False
        if not may_persist():
            return False
        store.mark_corporate_action_checked([sym], today, "dividend")
        fetched["dividend"].append(sym)
        if div_gate is not None:
            try:
                store.mark_corporate_action_full_check(sym, today, anchor, "dividend")
            except Exception as exc:  # noqa: BLE001 -- no record = a full check next time
                logger.warning("Paper corporate actions: dividend full-check record for %s "
                               "not written (%s)", sym, exc)
    return True


def _build_gate(store: Any, split_calendar: Optional[Callable[[date], Optional[SplitCalendarView]]],
                memo_holds: Optional[Callable[[str], bool]], today: str,
                anchors: Dict[str, datetime]) -> Optional[_SplitCalendarGate]:
    """The split calendar gate, or None (the full per-symbol path for every
    symbol): not the lab ledger, no calendar provider, the setting off, the
    calendar unknown today, or anything failing while building it."""
    from data.paper_account_store import LEDGER_LAB
    from settings import settings

    if split_calendar is None or getattr(store, "ledger", None) != LEDGER_LAB:
        return None
    if not getattr(settings, "PAPER_CA_SPLIT_CALENDAR_ENABLED", True):
        return None
    try:
        view = split_calendar(date.fromisoformat(today))
        if view is None:
            return None
        return _SplitCalendarGate(store, view, today, anchors, memo_holds)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: fail closed to the per-symbol path
        logger.warning("Paper corporate actions: split calendar gate unavailable (%s); "
                       "checking every symbol", exc)
        return None


def _build_dividend_gate(store: Any,
                         dividend_calendar: Optional[Callable[[date], Optional[DividendCalendarView]]],
                         memo_holds: Optional[Callable[[str, int], bool]], today: str,
                         candidates: List[str]) -> Optional[_DividendCalendarGate]:
    """The dividend calendar gate, or None (the full per-symbol path for every
    symbol): a ledger outside ``_DIVIDEND_GATE_LEDGERS``, no calendar provider,
    the setting off, the calendar unknown today, or anything failing while
    building it. An unreadable full-check table gives no records, so every
    symbol is checked in full."""
    from settings import settings

    if dividend_calendar is None or getattr(store, "ledger", None) not in _DIVIDEND_GATE_LEDGERS:
        return None
    if not getattr(settings, "PAPER_CA_DIVIDEND_CALENDAR_ENABLED", True):
        return None
    try:
        view = dividend_calendar(date.fromisoformat(today))
        if view is None:
            return None
        records = store.corporate_action_full_checks(candidates, "dividend")
        return _DividendCalendarGate(store, view, today, records, memo_holds)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: fail closed to the per-symbol path
        logger.warning("Paper corporate actions: dividend calendar gate unavailable (%s); "
                       "checking every symbol", exc)
        return None


def _finish_report(store: Any, report: CorporateActionsReport, may_persist: Callable[[], bool]) -> None:
    """Attach the ledger's outstanding operator items and push one alert for
    what THIS cycle newly skipped or applied on a broken basis (each action
    is applied once, so each problem alerts once; the snapshot keeps showing
    it every cycle until it is fixed)."""
    try:
        report.attention = store.corporate_action_attention()
    except Exception as exc:  # noqa: BLE001
        report.attention = None
        logger.warning("Paper corporate actions: attention list unreadable (%s)", exc)
    new_items: List[str] = []
    for res in list(report.splits) + list(report.dividends):
        for sk in res.get("skipped") or []:
            new_items.append(f"{res.get('symbol')} {res.get('ex_date')} {sk.get('strategy_id')}: "
                             f"{sk.get('reason')}")
        for ap in res.get("applied") or []:
            note = str(ap.get("note") or "")
            for flag in ("closed_trades_unmatched", "kelly_ledger_rows_correction_failed", "split_type_blank"):
                if flag in note:
                    new_items.append(f"{res.get('symbol')} {res.get('ex_date')} "
                                     f"{ap.get('strategy_id')}: {note}")
                    break
    report.new_attention = new_items
    if new_items and may_persist():
        try:
            from alerting import notify

            notify("Paper corporate actions need review",
                   "; ".join(new_items[:5]) + (f" (+{len(new_items) - 5} more)" if len(new_items) > 5 else ""),
                   "high")
        except Exception as exc:  # noqa: BLE001 -- fire-and-forget
            logger.warning("Paper corporate actions: alert not sent (%s)", exc)


def snapshot_summary(report: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The ``paper_corporate_actions`` state-snapshot block from a report
    dict (``CorporateActionsReport.to_dict``). None when the step did not run
    this cycle (never a fabricated "all clear")."""
    if not isinstance(report, dict) or not report.get("ran"):
        return None
    splits = report.get("splits") or []
    divs = report.get("dividends") or []
    return {
        "session_date": report.get("session_date"),
        "reason": report.get("reason"),
        "symbols_watched": report.get("symbols_watched"),
        "splits_applied": sum(1 for x in splits if x.get("status") == "applied"),
        "split_positions_skipped": sum(len(x.get("skipped") or []) for x in splits),
        "dividends_booked": sum(1 for x in divs if x.get("status") == "applied"),
        "dividend_positions_skipped": sum(len(x.get("skipped") or []) for x in divs),
        "payments": len(report.get("payments") or []),
        "fetch_failed": dict(report.get("fetch_failed") or {}),
        "unknown_entry_ts": list(report.get("unknown_entry_ts") or []),
        "new_attention": list(report.get("new_attention") or []),
        # None = the ledger could not be read (not "nothing outstanding").
        "attention": report.get("attention"),
    }
