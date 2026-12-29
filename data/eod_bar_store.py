"""
data/eod_bar_store.py
=====================
The one store for FMP daily-bar HISTORY used by studies and bulk jobs (plan
``.claude/fmp_bar_store_implementation_plan.md`` section 3, PR 2b).

Who uses it: the paper lab (``scripts/lab_backtest.py``, ``lab_sleeve_build.py``,
``lab_scheduler.py``), ``scripts/refresh_validations.py``, the harness's SPY
overlay (``validation/harness.py``), the forecast backfill
(``ml/forecast_backfill.py``) and the SEC filings backfill
(``scripts/backfill_edgar_fundamentals.py``). The daemon's own bars stay in ``price_bars``
(``data/historical_store.py``); this store is a separate SQLite file,
``LOCAL_DATA_ROOT/fmp_eod_bars.db`` (``db_config.resolve_eod_bar_store_url``),
never the trading database.

The contract, in short:

* **Only FMP answers are stored**, one row per ``(variant, symbol, date)``, and
  only FINAL bars (the ``historical_store`` finality rule: a session's bar is
  final once its ET date has passed, or at/after 16:30 ET on the day). Seeded
  rows (``import-pickle``) carry Close (and the as-traded Volume) only; OHLC is
  never filled from Close.
* **Two dates per symbol-variant.** ``last_bar`` is the newest final bar FMP
  returned; ``checked_through`` is the latest ``end`` a complete, successful FMP
  answer covered. A halted or delisted name therefore becomes complete without a
  bar on ``end`` (B3).
* **Fetches run only inside an admitted job** (``data.fmp_usage``, PR 2a) and go
  through one adapter, :func:`_fetch_eod_rows` (strict pages: a failed page
  raises, and a raised window writes nothing for that symbol).
* **Top-ups compare exactly.** A mismatch on the newest stored bar alone is a
  late revision and is upserted (rule 1); any other mismatch is a full refetch of
  that symbol-variant in one transaction, within the job's refetch allowance
  (rule 2), else the symbol goes ``rescale_pending``.
* **Reads are offline.** :meth:`EodBarStore.read` / :meth:`EodBarStore.read_wide`
  serve stored final bars and raise :class:`EodBarsUnavailable` only when
  ``checked_through < end`` (or SPY has no bar on ``end``). They never fetch
  unless asked to, and nothing here ever falls back to yfinance.
* **Manifest.** :meth:`EodBarStore.run_job` / :meth:`EodBarStore.ensure` return a
  :class:`Manifest`; studies build nothing from an incomplete one.

CLI::

    python -m data.eod_bar_store import-pickle <path> [<path> ...] [--dry-run]
    python -m data.eod_bar_store status [--json]
    python -m data.eod_bar_store seed --symbols-file F --start YYYY-MM-DD [--end ...] [--variant V ...] [--force]
    python -m data.eod_bar_store audit [--force]
    python -m data.eod_bar_store jump-report [--since YYYY-MM-DD] [--all] [--json]
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import math
import random
import re
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):  # pragma: no cover - direct script run
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants (plan section 4.5: fixed, commented, not settings)
# ---------------------------------------------------------------------------

#: The lab's two variants (``scripts/lab_backtest.py``): returns and as-traded.
RETURNS_VARIANT = "dividend-adjusted"
UNIVERSE_VARIANT = "non-split-adjusted"
#: Variants the store accepts. ``light`` is close-only (no OHLC) and is refused.
STORE_VARIANTS = frozenset({"dividend-adjusted", "non-split-adjusted", "full"})
#: The calendar symbol: a read through ``end`` needs SPY's bar ON ``end``.
CALENDAR_SYMBOL = "SPY"
#: Budget per bar row and the per-job refetch allowance come from the usage
#: ledger (``data/fmp_usage.py``, PR 2a), so admission and the store agree:
#: 140 B a row [measured, guide section 3.2]; a job may spend 300 MB on full
#: refetches (rule 2) before a symbol goes ``rescale_pending``.
from data.fmp_usage import BYTES_PER_BAR_ROW as ROW_BYTES_ESTIMATE  # noqa: E402
from data.fmp_usage import DEFAULT_REFETCH_ALLOWANCE_MB as REFETCH_ALLOWANCE_MB  # noqa: E402
from data import eod_jump_check  # noqa: E402
#: Sessions of overlap a top-up / seam check re-reads (plan I6).
OVERLAP_SESSIONS = 5
#: A series with more than this many sessions missing has stopped, rather than
#: published late (about a week; the same span ``historical_store`` alerts on for
#: a frozen primary). See ``stopped_updating``.
STOPPED_AFTER_SESSIONS = 5
#: Bars in one weekly audit window (~2.8 KB).
AUDIT_WINDOW_BARS = 20
#: How often each symbol-variant is audited.
AUDIT_INTERVAL = timedelta(days=7)
#: "Exact" comparison: |a - b| <= 1e-12 * max(|a|, |b|). Only FMP rows are
#: stored, so an unchanged answer compares equal bit for bit; the tolerance only
#: absorbs float round-tripping.
EXACT_REL_TOL = 1e-12
#: Measure, before each top-up full refetch of a ``dividend-adjusted`` history,
#: whether the rescale could have been reproduced locally (no behaviour change;
#: ``data/eod_rescale_shadow.py``, plan ``.claude/eod_bar_store_dividend_rescale_implementation_plan.md``).
RESCALE_SHADOW_ENABLED = True
#: How long a second fetcher of the same symbol-variant waits for the first.
LOCK_WAIT_SECONDS = 5.0
#: SQLite busy timeout and WAL journal cap (plan section 3.1).
BUSY_TIMEOUT_MS = 5000
JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024
#: Share of a job's compares that needed a full refetch (FMP revised stored
#: history beyond the newest bar) above which the job alerts: rule 1 is then too
#: narrow (plan section 3.2). A newest-bar-only revision (rule 1's upsert) is
#: expected and not counted: on 2026-12-06..12 it was ~99% of all mismatches
#: and alone pushed the raw rate to 28-69% every night
#: (``docs/known_issues/eod_mismatch_alert_counts_newest_bar_2026_12.md``).
MISMATCH_ALERT_RATE = 0.20
#: A rate is only alerted on once this many symbol-variants were compared.
MISMATCH_ALERT_MIN_COMPARED = 20
#: Calendar days searched around a date for N sessions (covers any holiday run).
_SESSION_SEARCH_DAYS = 20
#: Lock files live next to the database.
LOCKS_DIRNAME = "fmp_eod_bars.locks"
#: Exit code of a job that was refused before any request (plan section 4.3).
EXIT_REFUSED = 75
#: Pickles that must never be imported (plan section 3.5): rehearsal and
#: quarantine caches, and lab_2005_bars.pkl, whose last bar is mid-session.
REFUSED_PICKLE_PARTS = ("rehearsal", "quarantine")
REFUSED_PICKLE_NAMES = frozenset({"lab_2005_bars.pkl"})
#: The pickle shape ``scripts/lab_backtest.py::load_bars`` writes.
PICKLE_VARIANTS = [RETURNS_VARIANT, UNIVERSE_VARIANT]

STATUS_OK = "ok"
STATUS_RESCALE_PENDING = "rescale_pending"
STATUS_VENDOR_TRUNCATED = "vendor_truncated"

#: ``FMPRequestSkipped`` causes that concern one symbol only (a refused
#: parameter value); every other skip stops the job.
_PER_SYMBOL_SKIP_CAUSES = frozenset({"dead_param_value"})
#: ``FMPUnavailable.kind`` values that concern one symbol only.
#: ``incomplete_pages`` is ``fmp_client.FMPIncompletePages`` (a failed or
#: looping follow-up page under ``strict=True``): that symbol is not fetched.
_PER_SYMBOL_KINDS = frozenset({"http_404", "param_value_refused", "http_400", "unparseable",
                               "incomplete_pages"})

#: Other ``_SymbolFailed`` causes (a malformed answer, missing OHLC, no
#: window): that symbol only. ``error:<type>`` is per symbol too.
_PER_SYMBOL_FIXED_CAUSES = frozenset({"unparseable", "ohlc_incomplete", "no_window"})

_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]
_PRICE_COLUMNS = ["Open", "High", "Low", "Close"]

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS eod_bars (
        variant    TEXT NOT NULL,
        symbol     TEXT NOT NULL,
        date       TEXT NOT NULL,
        open       REAL,
        high       REAL,
        low        REAL,
        close      REAL NOT NULL,
        volume     REAL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (variant, symbol, date)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS eod_coverage (
        variant           TEXT NOT NULL,
        symbol            TEXT NOT NULL,
        covered_from      TEXT,
        last_bar          TEXT,
        checked_through   TEXT,
        earliest_returned TEXT,
        history_exhausted TEXT,
        ohlc_from         TEXT,
        adjustment_epoch  TEXT,
        last_audit_utc    TEXT,
        status            TEXT NOT NULL DEFAULT 'ok',
        source            TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        PRIMARY KEY (variant, symbol)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS eod_mismatch_log (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_utc     TEXT NOT NULL,
        job        TEXT,
        variant    TEXT NOT NULL,
        symbol     TEXT NOT NULL,
        step       TEXT NOT NULL,
        pattern    TEXT NOT NULL,
        n_compared INTEGER NOT NULL,
        n_mismatch INTEGER NOT NULL,
        action     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eod_compare_log (
        day_utc   TEXT NOT NULL,
        compared  INTEGER NOT NULL,
        mismatched INTEGER NOT NULL,
        PRIMARY KEY (day_utc)
    ) WITHOUT ROWID
    """,
    *eod_jump_check.DDL,
)

#: Database paths whose schema this process has already ensured.
_SCHEMA_READY: set = set()
_SCHEMA_READY_LOCK = threading.Lock()
#: Per-(path, variant, symbol) thread locks (``fcntl`` does not exclude threads).
_THREAD_LOCKS: Dict[Tuple[str, str, str], threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()
#: The process singleton (:func:`get_store`), rebuilt when the resolved path moves.
_STORE: Optional["EodBarStore"] = None
_STORE_LOCK = threading.Lock()


class EodBarsUnavailable(RuntimeError):
    """A read the store cannot serve honestly (not covered through ``end``, or
    SPY has no bar on ``end``). Callers report "unavailable"; never a yfinance
    fallback (plan I7)."""


class AdmissionRefused(RuntimeError):
    """The usage ledger refused the whole job before any request. ``job`` is the
    refused ``data.fmp_usage.Job`` (callers raise ``fmp_usage.NotAdmitted(job)``
    for exit 75)."""

    def __init__(self, message: str, cause: str = "refused", job: Any = None) -> None:
        super().__init__(message)
        self.cause = cause
        self.job = job


class PartialAdmission(RuntimeError):
    """The ledger admitted only a prefix of the job's symbols (budget). What the
    prefix fetched is kept in the store; the job runner builds nothing from a
    partial set and is not a refusal (``fmp_usage.NotAdmitted``, exit 75, is
    only for ``job.refused``)."""

    def __init__(self, job: Any) -> None:
        n, k = len(getattr(job, "requested", []) or []), len(getattr(job, "admitted", []) or [])
        super().__init__(f"FMP bulk budget admitted only {k} of {n} symbols "
                         f"({getattr(job, 'reason', None) or 'budget'}); the fetched prefix is kept in the bar "
                         "store and the rest waits for a later pass")
        self.job = job


class JobStopped(RuntimeError):
    """An admitted job STOPPED part-way (an outage, a local refusal or a store
    error: ``_StopJob``), so the symbols after the stop were never asked.
    ``job.complete`` is about admission only and stays True. A job runner that
    must not build on a partial set raises this from :func:`job_stop_cause`
    (FMP PR 4 review). ``cause`` is the stop cause."""

    def __init__(self, cause: str, unavailable: Optional[Mapping[str, str]] = None) -> None:
        n = len(unavailable or {})
        super().__init__(f"FMP bar store job stopped ({cause}); {n} symbol(s) not served; "
                         "nothing is built from a partial set")
        self.cause = cause
        self.unavailable = dict(unavailable or {})


class _StopJob(Exception):
    """Internal: an outage or a refusal; the rest of the job is not fetched."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class _SymbolFailed(Exception):
    """Internal: this symbol-variant could not be served; the job goes on."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


# ---------------------------------------------------------------------------
# Seams: clock, store location, admission (PR 2a) and the one FMP call
# ---------------------------------------------------------------------------

def _now_et() -> datetime:
    """The store's clock seam (tz-aware ET). Tests patch
    ``data.eod_bar_store._now_et``."""
    from data.historical_store import _now_et as hs_now_et

    return hs_now_et()


def _now_utc_iso() -> str:
    return _now_et().astimezone(timezone.utc).isoformat()


def _resolve_store_url() -> Tuple[Optional[str], Optional[str]]:
    """``(url, None)`` or ``(None, reason)``; the root ``conftest.py`` redirects
    this per test (``_isolate_eod_bar_store_in_tests``)."""
    import db_config

    return db_config.resolve_eod_bar_store_url()


@dataclass
class JobHandle:
    """One admitted job: ``job`` is the ``data.fmp_usage`` job object passed to
    every FMP call as ``job=``; ``admitted`` the admitted prefix of the symbol
    list."""

    name: str
    job: Any
    admitted: List[str]
    requested: int
    reserved_bytes: Optional[int] = None

    def close(self) -> None:
        closer = getattr(self.job, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception as exc:  # noqa: BLE001 -- a close failure never loses the job's writes
                logger.warning("eod bar store: closing job %s failed: %s", self.name, exc)


def _admit_job(name: str, estimates: Sequence[Tuple[str, int]], *, force: bool = False,
               echo: Any = None) -> JobHandle:
    """Admit a bulk job through the usage ledger (``data.fmp_usage.admit``,
    PR 2a, plan section 4.3).

    ``estimates`` is the ordered ``(symbol, bytes)`` list; the ledger admits its
    largest prefix that fits (``Job.admitted``) and never raises for budget. This
    is the ONE place the store talks to the ledger. The job's reservation and
    remaining budget (``Job.describe()``) are logged and echoed before anything
    is fetched. Raises :class:`AdmissionRefused` (with the job and its reason)
    when the whole list is refused: no request is ever sent for it.
    """
    from data import fmp_usage

    job = fmp_usage.admit(name, list(estimates), refetch_allowance_mb=REFETCH_ALLOWANCE_MB, force=force)
    _echo(echo, job.describe())
    if job.refused or not job.admitted:
        job.close()
        reason = job.reason or "the ledger admitted no symbol"
        raise AdmissionRefused(f"job {name}: {reason}", reason, job=job)
    return JobHandle(name=name, job=job, admitted=list(job.admitted), requested=len(job.requested),
                     reserved_bytes=int(job.reserved_bytes))


def _fetch_eod_rows(job: Any, symbol: str, variant: str, from_date: str, to_date: str) -> List[Dict[str, Any]]:
    """The store's ONLY FMP call (plan section 3.2 step 1).

    ``strict=True`` (PR 2a): any page after the first that fails, or comes back
    empty while the window is still open, raises, so a partial window is never
    stored. ``job=`` carries the admitted job to ``_fmp_get`` (the ledger's job
    accounting). ``[]`` is FMP's explicit "nothing in this window"."""
    from data import fmp_client

    return fmp_client.historical_eod_full_range(
        symbol, variant=variant, from_date=from_date, to_date=to_date, strict=True, job=job,
    )


# ---------------------------------------------------------------------------
# Calendar helpers (historical_store's NYSE calendar and finality rule)
# ---------------------------------------------------------------------------

def _d(x: Any) -> str:
    return pd.Timestamp(x).date().isoformat()


def _sessions(start: Any, end: Any) -> pd.DatetimeIndex:
    from data.historical_store import _nyse_sessions

    return _nyse_sessions(pd.Timestamp(start), pd.Timestamp(end))


def last_final_session(now_et: Optional[datetime] = None) -> date:
    """The newest NYSE session whose bar is FINAL at ``now_et``: today once
    past 16:30 ET (``historical_store._BAR_FINAL_CUTOFF_ET``; also on a half
    day), else the session before."""
    from data.historical_store import _past_bar_final_cutoff

    now = now_et or _now_et()
    today = pd.Timestamp(now.date())
    sess = _sessions(today - pd.Timedelta(days=_SESSION_SEARCH_DAYS), today)
    if len(sess) and sess[-1] == today and not _past_bar_final_cutoff(now):
        sess = sess[:-1]
    if not len(sess):
        raise EodBarsUnavailable("no NYSE session in the last 20 days; the calendar is unavailable")
    return sess[-1].date()


def _shift_sessions(day: str, n: int) -> str:
    """The session ``n`` sessions after (n > 0) or before (n < 0) ``day``;
    ``day`` itself need not be a session."""
    d = pd.Timestamp(day)
    if n >= 0:
        sess = _sessions(d, d + pd.Timedelta(days=_SESSION_SEARCH_DAYS + 2 * n))
        sess = sess[sess > d]
        return _d(sess[min(n, len(sess)) - 1]) if n and len(sess) else _d(d)
    sess = _sessions(d - pd.Timedelta(days=_SESSION_SEARCH_DAYS + 2 * -n), d)
    sess = sess[sess < d]
    return _d(sess[max(0, len(sess) + n)]) if len(sess) else _d(d)


def session_on_or_before(day: Any) -> str:
    """The last NYSE session on or before ``day``."""
    d = pd.Timestamp(day).normalize()
    sess = _sessions(d - pd.Timedelta(days=_SESSION_SEARCH_DAYS), d)
    if not len(sess):
        raise EodBarsUnavailable(f"no NYSE session in the 20 days before {_d(d)}; the calendar is unavailable")
    return _d(sess[-1])


def effective_end(end: Any, now_et: Optional[datetime] = None) -> str:
    """``end`` clamped to the last final session, then to a session."""
    return session_on_or_before(min(_d(end), last_final_session(now_et).isoformat()))


def stopped_updating(newest_bar: Any, end: str) -> bool:
    """True when more than ``STOPPED_AFTER_SESSIONS`` sessions up to ``end``
    have no bar: a series that stopped (a halt, a delisting, a frozen vendor
    feed), not one whose latest bar is merely late."""
    return _d(newest_bar) < _shift_sessions(end, -STOPPED_AFTER_SESSIONS)


def _covered_through(end: str, frame: pd.DataFrame, now_et: datetime, *, newest: Optional[str] = None) -> str:
    """How far a successful answer for a window ending on ``end`` definitively
    reaches. A past ``end`` with no bar is a definite answer (a halted or
    delisted name, B3). But ``end`` = today's session at/after 16:30 ET may
    simply not be published yet: without the bar, coverage stops at the
    previous session, so a later run retries (review finding d). That wait
    does not apply to a series that stopped weeks ago (``stopped_updating``,
    judged on the newest bar in the answer or ``newest``, the newest one
    already stored): it would fail every run ending today."""
    if end == now_et.date().isoformat() and pd.Timestamp(end) not in frame.index:
        known = [_d(x) for x in (frame.index.max() if not frame.empty else None, newest) if x is not None]
        if known and stopped_updating(max(known), end):
            return end
        return _shift_sessions(end, -1)
    return end


def _estimate_bytes(start: Optional[str], end: Optional[str]) -> int:
    """The usage ledger's estimate for one window (``fmp_usage.estimate_eod_bytes``)."""
    from data import fmp_usage

    if not start or not end or start > end:
        return 0
    return int(fmp_usage.estimate_eod_bytes(start, end))


def _n_sessions(start: Optional[str], end: Optional[str]) -> int:
    if not start or not end or start > end:
        return 0
    return int(len(_sessions(start, end)))


def _day_before(day: str) -> str:
    return (pd.Timestamp(day) - pd.Timedelta(days=1)).date().isoformat()


# ---------------------------------------------------------------------------
# Rows, parsing and the exact comparison
# ---------------------------------------------------------------------------

def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype="float64") for c in _COLUMNS},
                        index=pd.DatetimeIndex([], name="date"))


def _non_session_dates(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """The dates in ``index`` that are not NYSE sessions: Saturdays, Sundays and
    full-day NYSE closures (``holidays.NYSE``, the calendar
    ``data/historical_store.py::_market_holidays`` uses). FMP has answered
    phantom weekend bars (a copy of the next or previous session's bar); no
    reader may ever see one. If ``holidays`` cannot be imported only weekends
    are dropped: pandas' federal calendar would wrongly close Columbus Day and
    Veterans Day and delete real bars."""
    idx = pd.DatetimeIndex(index).normalize()
    if len(idx) == 0:
        return idx[:0]
    # The closure list is tz-naive: match on the local wall date, or a
    # tz-aware index would never equal a holiday and keep it (batch review 29
    # br003). The returned dates keep ``index``'s own tz so callers' ``isin``
    # against their index still matches.
    wall = idx.tz_localize(None) if idx.tz is not None else idx
    bad = wall.dayofweek >= 5
    closed = _nyse_closures(int(wall.min().year), int(wall.max().year))
    if closed is not None:
        bad = bad | wall.isin(closed)
    return idx[bad]


def _nyse_closures(first_year: int, last_year: int) -> Optional[pd.DatetimeIndex]:
    """Full-day NYSE closures in ``[first_year, last_year]``, or ``None`` when the
    ``holidays`` package is unavailable (the caller then drops weekends only).
    Reuses ``historical_store._market_holidays`` (cached per year range), whose
    own fallback calendar is wrong on Columbus/Veterans Day, so it is called
    only once ``holidays`` has imported."""
    try:
        import holidays as _holidays_pkg  # noqa: F401 - availability check only
        from data.historical_store import _market_holidays

        return _market_holidays(first_year, last_year)
    except Exception:  # noqa: BLE001 - no calendar: weekends only, never a wrong closure
        global _NYSE_CALENDAR_WARNED
        if not _NYSE_CALENDAR_WARNED:
            # Once per process: holiday phantoms are served again until the
            # calendar is back, and nothing else would say so (batch review 29 br001).
            _NYSE_CALENDAR_WARNED = True
            logger.warning("eod bar store: NYSE holiday calendar unavailable; only weekend bars are "
                           "dropped (holiday phantom bars are NOT filtered)", exc_info=True)
        return None


_NYSE_CALENDAR_WARNED = False


def _drop_non_session(frame: pd.DataFrame) -> pd.DataFrame:
    """``frame`` without its non-session dates (the same object when none)."""
    if frame.empty:
        return frame
    bad = _non_session_dates(frame.index)
    if len(bad) == 0:
        return frame
    return frame[~frame.index.normalize().isin(bad)]


def _parse_payload(payload: Any, end: str) -> pd.DataFrame:
    """FMP rows -> the bar frame (the shared parser, with a missing volume kept
    as NaN). ``[]`` is an empty frame (a definite "no data"); a non-list, or a
    list in which any dated row fails to parse, raises ``_SymbolFailed`` (a
    malformed answer is never "no data"). Bars after ``end`` (not final) are
    dropped."""
    from data.market_data import _fmp_bars_payload_to_df

    if isinstance(payload, list) and not payload:
        return _empty_frame()
    if not isinstance(payload, list):
        raise _SymbolFailed("unparseable")
    dated = sum(1 for r in payload if isinstance(r, dict) and r.get("date") is not None)
    df = _fmp_bars_payload_to_df(payload, missing_volume=None)
    if df is None or len(df) != dated:
        raise _SymbolFailed("unparseable")
    df.index = pd.DatetimeIndex(df.index).normalize()
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df.index.name = "date"
    # After the unparseable check, so a phantom never fails a symbol.
    phantom = _non_session_dates(df.index)
    if len(phantom):
        logger.warning("eod bar store: dropped %d non-session bar(s) FMP returned (%s)", len(phantom),
                       ", ".join(_d(t) for t in phantom[:5]))
        df = df[~df.index.isin(phantom)]
    df = df[df.index <= pd.Timestamp(end)]
    closes = df["Close"]
    if not bool((closes.notna() & (closes.abs() < float("inf"))).all()):
        raise _SymbolFailed("unparseable")
    return df


def _close_enough(a: float, b: float) -> bool:
    return abs(a - b) <= EXACT_REL_TOL * max(abs(a), abs(b))


def _mismatched_dates(stored: pd.DataFrame, fetched: pd.DataFrame) -> Tuple[List[str], int]:
    """Stored dates whose bar FMP now answers differently, and how many stored
    dates were compared. A stored date FMP no longer returns counts as a
    mismatch. Close and OHLC are compared where both sides hold a value; Volume
    is not compared (consolidated volume settles late)."""
    if stored.empty:
        return [], 0
    common = stored.index.intersection(fetched.index)
    gone = stored.index.difference(fetched.index)
    a = stored.loc[common, _PRICE_COLUMNS].to_numpy(dtype="float64")
    b = fetched.loc[common, _PRICE_COLUMNS].to_numpy(dtype="float64")
    both = ~np.isnan(a) & ~np.isnan(b)
    with np.errstate(invalid="ignore"):
        differs = np.abs(a - b) > EXACT_REL_TOL * np.maximum(np.abs(a), np.abs(b))
    close_col = _PRICE_COLUMNS.index("Close")
    bad_rows = (both & differs).any(axis=1) | np.isnan(a[:, close_col]) | np.isnan(b[:, close_col])
    bad = {_d(t) for t in common[bad_rows]} | {_d(t) for t in gone}
    return sorted(bad), int(len(stored))


def _pattern(bad: Sequence[str], compared: int, newest: Optional[str]) -> str:
    if not bad:
        return "none"
    if newest is not None and list(bad) == [newest]:
        return "newest_only"
    if len(bad) == compared:
        return "every_bar"
    return "scattered"


def _ohlc_complete(frame: pd.DataFrame) -> pd.Series:
    return frame[_PRICE_COLUMNS].notna().all(axis=1)


# ---------------------------------------------------------------------------
# Coverage, outcomes and the manifest
# ---------------------------------------------------------------------------

@dataclass
class Coverage:
    variant: str
    symbol: str
    covered_from: Optional[str] = None
    last_bar: Optional[str] = None
    checked_through: Optional[str] = None
    earliest_returned: Optional[str] = None
    history_exhausted: Optional[str] = None
    ohlc_from: Optional[str] = None
    adjustment_epoch: Optional[str] = None
    last_audit_utc: Optional[str] = None
    status: str = STATUS_OK
    source: str = "fmp"

    FIELDS = ("covered_from", "last_bar", "checked_through", "earliest_returned", "history_exhausted",
              "ohlc_from", "adjustment_epoch", "last_audit_utc", "status", "source")

    def exhausted_for(self, start: Optional[str]) -> bool:
        """FMP explicitly answered "nothing" for ``[start, covered_from)``."""
        return bool(start and self.history_exhausted and self.history_exhausted <= start)

    def incomplete_reason(self, start: Optional[str], end: str, need_ohlc: bool, *,
                          ohlc_missing: Optional[bool] = None) -> Optional[str]:
        """None when this symbol-variant is complete for ``[start, end]``.

        ``ohlc_missing`` is the store's row-level answer
        (``EodBarStore._ohlc_missing``); None keeps the strict comparison of
        ``ohlc_from`` with the window's first day, which can only err toward
        "missing" (fail closed) when ``start`` is not a bar date."""
        if self.status != STATUS_OK:
            return self.status
        if not self.checked_through or self.checked_through < end:
            return f"checked_through {self.checked_through or 'never'} < {end}"
        if self.last_bar is None:
            return None if (not start or self.exhausted_for(start)) else "history_not_checked"
        if start and self.covered_from and self.covered_from > start and not self.exhausted_for(start):
            return "history_not_checked"
        if need_ohlc:
            if ohlc_missing is None:
                lo = max(start or self.covered_from or "", self.covered_from or "")
                ohlc_missing = self.ohlc_from is None or self.ohlc_from > lo
            if ohlc_missing:
                return "ohlc_missing"
        if self.symbol == CALENDAR_SYMBOL and self.last_bar < end:
            return f"SPY has no bar on {end} (last {self.last_bar})"
        return None


@dataclass
class Outcome:
    variant: str
    symbol: str
    ok: bool
    cause: str = "ok"
    requests: int = 0


@dataclass
class Manifest:
    """What a job delivered (plan section 3.4)."""

    symbols: Tuple[str, ...]
    variants: Tuple[str, ...]
    start: Optional[str]
    end: str
    universe_sha: str
    last_bars: Dict[str, Dict[str, Optional[str]]]
    epoch_sha: str
    complete: bool
    incomplete: Dict[str, str] = field(default_factory=dict)
    admitted: Optional[int] = None
    requests: int = 0
    refused: Optional[str] = None
    outcomes: List[Outcome] = field(default_factory=list)
    #: The ``data.fmp_usage.Job`` this manifest's fetches ran in (or the refused
    #: one); None when nothing needed fetching. Not part of ``manifest_sha``.
    job: Any = None

    @property
    def manifest_sha(self) -> str:
        body = {"universe_sha": self.universe_sha, "variants": list(self.variants), "start": self.start,
                "end": self.end, "last_bars": self.last_bars, "epoch_sha": self.epoch_sha,
                "complete": self.complete}
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    def summary(self, limit: int = 8) -> str:
        if self.complete:
            return (f"complete: {len(self.symbols)} symbols x {len(self.variants)} variants through {self.end} "
                    f"({self.requests} requests)")
        items = sorted(self.incomplete.items())
        shown = "; ".join(f"{k}: {v}" for k, v in items[:limit])
        more = f" (+{len(items) - limit} more)" if len(items) > limit else ""
        head = f"refused ({self.refused}); " if self.refused else ""
        return f"incomplete: {head}{len(items)} of {len(self.symbols) * len(self.variants)} symbol-variants: {shown}{more}"

    def to_dict(self) -> Dict[str, Any]:
        return {"symbols": len(self.symbols), "variants": list(self.variants), "start": self.start,
                "end": self.end, "universe_sha": self.universe_sha, "epoch_sha": self.epoch_sha,
                "manifest_sha": self.manifest_sha, "complete": self.complete,
                "incomplete": dict(sorted(self.incomplete.items())), "admitted": self.admitted,
                "requests": self.requests, "refused": self.refused}


def universe_sha(symbols: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted({str(s).upper() for s in symbols})).encode()).hexdigest()


@dataclass
class _JobContext:
    job: Any
    name: str
    now_et: datetime
    end: str
    refetch_allowance: int
    refetch_used: int = 0
    requests: int = 0
    compared: int = 0
    mismatched: int = 0
    #: Mismatches beyond rule 1's newest-bar upsert (the ones the alert counts).
    history_revised: int = 0
    #: Largest relative Close change among rule 1's newest-bar upserts, and its
    #: symbol-variant (``None`` until one is measured). Measured, not alerted on.
    newest_max_rel: Optional[float] = None
    newest_max_at: Optional[str] = None
    #: Symbols whose stored bars this job may have changed, in order (the
    #: price-jump check looks at these; how much of each is stored).
    jump_touched: Dict[str, None] = field(default_factory=dict)

    def touch(self, symbol: str) -> None:
        self.jump_touched[symbol] = None


def _note_newest_revision(ctx: "_JobContext", cov: "Coverage", stored: pd.DataFrame,
                          fetched: pd.DataFrame) -> None:
    """Record the relative Close change of a rule-1 newest-bar upsert when both
    closes are finite and the stored one is not ~0 (else nothing: no number is
    made up)."""
    day = pd.Timestamp(cov.last_bar)
    try:
        old = float(stored.loc[day, "Close"])
        new = float(fetched.loc[day, "Close"])
    except (KeyError, TypeError, ValueError):
        return
    if not (math.isfinite(old) and math.isfinite(new)) or abs(old) < 1e-12:
        return
    rel = abs(new - old) / abs(old)
    if ctx.newest_max_rel is None or rel > ctx.newest_max_rel:
        ctx.newest_max_rel = rel
        ctx.newest_max_at = f"{cov.symbol} {cov.variant} {cov.last_bar}"


def _fetch_frame(ctx: "_JobContext", variant: str, symbol: str, lo: str, hi: str) -> pd.DataFrame:
    """One strict-window answer for ``[lo, hi]`` as a frame. An outage or a
    refusal raises ``_StopJob`` (the job stops); a per-symbol failure raises
    ``_SymbolFailed``."""
    if ctx.job is None:
        raise _StopJob("not_admitted")
    from data import fmp_client

    ctx.requests += 1
    try:
        payload = _fetch_eod_rows(ctx.job, symbol, variant, lo, hi)
    except fmp_client.FMPRequestSkipped as exc:
        cause = f"skipped:{getattr(exc, 'cause', None)}"
        if getattr(exc, "cause", None) in _PER_SYMBOL_SKIP_CAUSES:
            raise _SymbolFailed(cause) from exc
        raise _StopJob(cause) from exc
    except fmp_client.FMPUnavailable as exc:
        page_error = getattr(exc, "page_error", None)
        if isinstance(exc, fmp_client.FMPIncompletePages) and page_error is not None:
            # A follow-up page failed: its own cause decides. An outage or a
            # local refusal on that page stops the job with that cause; any other
            # failure is per symbol (review round 3, item 4).
            if isinstance(page_error, fmp_client.FMPRequestSkipped):
                cause = f"skipped:{getattr(page_error, 'cause', None)}"
                if getattr(page_error, "cause", None) not in _PER_SYMBOL_SKIP_CAUSES:
                    raise _StopJob(cause) from exc
                raise _SymbolFailed(cause) from exc
            if fmp_client.is_outage(page_error):
                raise _StopJob(f"incomplete_pages:{getattr(page_error, 'kind', None)}") from exc
        kind = getattr(exc, "kind", None) or "unavailable"
        if fmp_client.is_outage(exc) or kind not in _PER_SYMBOL_KINDS:
            raise _StopJob(str(kind)) from exc
        raise _SymbolFailed(str(kind)) from exc
    except Exception as exc:  # noqa: BLE001 -- one symbol's error never stops the others
        raise _SymbolFailed(f"error:{type(exc).__name__}") from exc
    try:
        frame = _parse_payload(payload, hi)
    except _SymbolFailed:
        raise
    except Exception as exc:  # noqa: BLE001 -- a malformed answer is that symbol's failure
        raise _SymbolFailed("unparseable") from exc
    return frame[frame.index >= pd.Timestamp(lo)]


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

class EodBarStore:
    """The FMP daily-bar store. ``db_path`` / ``locks_dir`` default to the
    resolved ``LOCAL_DATA_ROOT/fmp_eod_bars.db`` and its sibling lock folder."""

    def __init__(self, db_path: Optional[Path] = None, locks_dir: Optional[Path] = None,
                 lock_wait_seconds: float = LOCK_WAIT_SECONDS) -> None:
        self.unavailable_reason: Optional[str] = None
        if db_path is None:
            import db_config

            url, reason = _resolve_store_url()
            path = db_config.sqlite_file_path(url) if url else None
            if path is None:
                self.unavailable_reason = reason or "bar store unavailable: no SQLite file resolved"
            db_path = Path(path) if path else None
        self.db_path: Optional[Path] = Path(db_path) if db_path is not None else None
        self.locks_dir = Path(locks_dir) if locks_dir is not None else (
            self.db_path.parent / LOCKS_DIRNAME if self.db_path is not None else None)
        self.lock_wait_seconds = float(lock_wait_seconds)

    # -- connections -------------------------------------------------------
    def _require(self) -> Path:
        if self.db_path is None:
            raise EodBarsUnavailable(self.unavailable_reason or "bar store unavailable")
        return self.db_path

    def _connect(self) -> sqlite3.Connection:
        path = self._require()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}")
        key = str(path.resolve())
        with _SCHEMA_READY_LOCK:
            ready = key in _SCHEMA_READY
        if not ready:
            for ddl in _DDL:
                conn.execute(ddl)
            with _SCHEMA_READY_LOCK:
                _SCHEMA_READY.add(key)
        return conn

    def _connect_ro(self) -> sqlite3.Connection:
        """A ``mode=ro`` connection. ``as_uri()`` percent-encodes the path, so a
        '?', '#' or '%' in it cannot change which file opens (batch review 30 br007)."""
        return sqlite3.connect(f"{self._require().resolve().as_uri()}?mode=ro", uri=True,
                               timeout=BUSY_TIMEOUT_MS / 1000.0)

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _tx(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def checkpoint(self) -> None:
        """TRUNCATE checkpoint (a job closing); never raises."""
        try:
            with self._conn() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception as exc:  # noqa: BLE001
            logger.debug("eod bar store checkpoint failed: %s", exc)

    # -- locks -------------------------------------------------------------
    @contextlib.contextmanager
    def _symbol_lock(self, variant: str, symbol: str) -> Iterator[bool]:
        """Hold the (variant, symbol) lock: a process-wide thread lock plus an
        ``fcntl.flock`` file. Yields False when it could not be taken within
        ``lock_wait_seconds`` (the caller then serves stored rows and leaves
        ``checked_through`` unchanged)."""
        self._require()
        deadline = time.monotonic() + self.lock_wait_seconds
        key = (str(self.db_path), variant, symbol)
        with _THREAD_LOCKS_GUARD:
            tlock = _THREAD_LOCKS.setdefault(key, threading.Lock())
        if not tlock.acquire(timeout=max(0.0, self.lock_wait_seconds)):
            yield False
            return
        try:
            assert self.locks_dir is not None
            self.locks_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{variant}__{symbol}")
            digest = hashlib.sha1(f"{variant}|{symbol}".encode()).hexdigest()[:8]  # nosec B324 - a file name, not security
            fh = open(self.locks_dir / f"{safe}.{digest}.lock", "a+")
            try:
                got = False
                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        got = True
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)
                try:
                    yield got
                finally:
                    if got:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()
        finally:
            tlock.release()

    # -- coverage ----------------------------------------------------------
    @staticmethod
    def _row_to_cov(variant: str, symbol: str, row: Sequence[Any]) -> Coverage:
        return Coverage(variant, symbol, *row)

    def _read_cov(self, conn: sqlite3.Connection, variant: str, symbol: str) -> Optional[Coverage]:
        row = conn.execute(
            f"SELECT {', '.join(Coverage.FIELDS)} FROM eod_coverage WHERE variant = ? AND symbol = ?",  # nosec B608 - column names are the Coverage.FIELDS constant
            (variant, symbol)).fetchone()
        return self._row_to_cov(variant, symbol, row) if row else None

    def coverage(self, variant: str, symbol: str) -> Optional[Coverage]:
        with self._conn() as conn:
            return self._read_cov(conn, variant, _sym(symbol))

    def coverage_many(self, variant: str, symbols: Optional[Iterable[str]] = None) -> Dict[str, Coverage]:
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT symbol, {', '.join(Coverage.FIELDS)} FROM eod_coverage WHERE variant = ?",  # nosec B608 - column names are the Coverage.FIELDS constant
                (variant,)).fetchall()
        out = {r[0]: self._row_to_cov(variant, r[0], r[1:]) for r in rows}
        if symbols is None:
            return out
        wanted = {_sym(s) for s in symbols}
        return {s: c for s, c in out.items() if s in wanted}

    @staticmethod
    def _honest_ohlc_from(conn: sqlite3.Connection, variant: str, symbol: str) -> Optional[str]:
        """The earliest stored date from which EVERY stored row through the last
        bar has full OHLC; None when the newest row lacks it (or no rows). Never
        skips a Close-only gap (review round 3, item 5)."""
        gap = conn.execute(
            "SELECT MAX(date) FROM eod_bars WHERE variant = ? AND symbol = ? "
            "AND (open IS NULL OR high IS NULL OR low IS NULL)", (variant, symbol)).fetchone()[0]
        if gap is None:
            return conn.execute("SELECT MIN(date) FROM eod_bars WHERE variant = ? AND symbol = ?",
                                (variant, symbol)).fetchone()[0]
        return conn.execute("SELECT MIN(date) FROM eod_bars WHERE variant = ? AND symbol = ? AND date > ?",
                            (variant, symbol, gap)).fetchone()[0]

    def _write_cov(self, conn: sqlite3.Connection, cov: Coverage) -> None:
        cov.ohlc_from = self._honest_ohlc_from(conn, cov.variant, cov.symbol)
        cols = ("variant", "symbol") + Coverage.FIELDS + ("updated_at",)
        vals = (cov.variant, cov.symbol) + tuple(getattr(cov, f) for f in Coverage.FIELDS) + (_now_utc_iso(),)
        conn.execute(
            f"INSERT INTO eod_coverage ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT(variant, symbol) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in cols[2:]), vals)

    # -- rows --------------------------------------------------------------
    def _stored(self, conn: sqlite3.Connection, variant: str, symbol: str,
                start: Optional[str] = None, end: Optional[str] = None) -> pd.DataFrame:
        sql = "SELECT date, open, high, low, close, volume FROM eod_bars WHERE variant = ? AND symbol = ?"
        args: List[Any] = [variant, symbol]
        if start:
            sql += " AND date >= ?"
            args.append(start)
        if end:
            sql += " AND date <= ?"
            args.append(end)
        rows = conn.execute(sql + " ORDER BY date", args).fetchall()
        if not rows:
            return _empty_frame()
        df = pd.DataFrame(rows, columns=["date"] + _COLUMNS)
        df.index = pd.DatetimeIndex(pd.to_datetime(df.pop("date")), name="date")
        return _drop_non_session(df.astype("float64"))

    @staticmethod
    def _rows(variant: str, symbol: str, frame: pd.DataFrame, fetched_at: str) -> List[Tuple[Any, ...]]:
        out = []
        for ts, o, h, l, c, v in zip(frame.index, frame["Open"], frame["High"], frame["Low"],
                                     frame["Close"], frame["Volume"]):
            out.append((variant, symbol, _d(ts), _num(o), _num(h), _num(l), float(c), _num(v), fetched_at))
        return out

    def _insert_new(self, conn: sqlite3.Connection, variant: str, symbol: str, frame: pd.DataFrame,
                    fetched_at: str) -> int:
        rows = self._rows(variant, symbol, frame, fetched_at)
        cur = conn.executemany(
            "INSERT OR IGNORE INTO eod_bars (variant, symbol, date, open, high, low, close, volume, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        return int(cur.rowcount or 0)

    def _upsert(self, conn: sqlite3.Connection, variant: str, symbol: str, frame: pd.DataFrame,
                fetched_at: str) -> None:
        conn.executemany(
            "INSERT INTO eod_bars (variant, symbol, date, open, high, low, close, volume, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(variant, symbol, date) DO UPDATE SET "
            "open = excluded.open, high = excluded.high, low = excluded.low, close = excluded.close, "
            "volume = excluded.volume, fetched_at = excluded.fetched_at",
            self._rows(variant, symbol, frame, fetched_at))

    def _bounds(self, conn: sqlite3.Connection, variant: str, symbol: str) -> Tuple[Optional[str], Optional[str]]:
        row = conn.execute("SELECT MIN(date), MAX(date) FROM eod_bars WHERE variant = ? AND symbol = ?",
                           (variant, symbol)).fetchone()
        return (row[0], row[1]) if row else (None, None)

    # -- logging -----------------------------------------------------------
    def _log_compare(self, conn: sqlite3.Connection, ctx: _JobContext, variant: str, symbol: str, step: str,
                     bad: Sequence[str], compared: int, newest: Optional[str], action: str) -> None:
        if compared <= 0:
            return
        ctx.compared += 1
        day = ctx.now_et.astimezone(timezone.utc).date().isoformat()
        conn.execute("INSERT INTO eod_compare_log (day_utc, compared, mismatched) VALUES (?, 1, ?) "
                     "ON CONFLICT(day_utc) DO UPDATE SET compared = compared + 1, "
                     "mismatched = mismatched + excluded.mismatched", (day, 1 if bad else 0))
        if not bad:
            return
        ctx.mismatched += 1
        if action != "upsert_newest":
            ctx.history_revised += 1
        pattern = _pattern(bad, compared, newest)
        conn.execute(
            "INSERT INTO eod_mismatch_log (ts_utc, job, variant, symbol, step, pattern, n_compared, n_mismatch, "
            "action) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (_now_utc_iso(), ctx.name, variant, symbol, step, pattern, compared, len(bad), action))
        logger.info("eod bar store: %s %s %s mismatch (%s, %d of %d bars): %s", symbol, variant, step,
                    pattern, len(bad), compared, action)

    # -- the fetch ---------------------------------------------------------
    def _fetch(self, ctx: _JobContext, variant: str, symbol: str, lo: str, hi: str) -> pd.DataFrame:
        return _fetch_frame(ctx, variant, symbol, lo, hi)

    # -- ensure ------------------------------------------------------------
    def ensure(self, job: Any, symbols: Sequence[str], variants: Sequence[str], start: Optional[str], end: str,
               need_ohlc: bool = False, *, name: str = "job", now_et: Optional[datetime] = None,
               refetch_allowance_bytes: Optional[int] = None, audit_all: bool = False) -> Manifest:
        """Bring every (variant, symbol) up to date through ``end`` (clamped to
        the last final session) inside the admitted ``job`` (plan section 3.2).

        ``job=None`` is allowed only for work that needs no request: anything
        that would fetch is reported ``not_fetched`` (``not_admitted``). Stops
        on the first outage or refusal; the remaining symbols are reported
        ``not_fetched`` with the cause."""
        outcomes, requests, end_eff = self._ensure_outcomes(
            job, symbols, variants, start, end, need_ohlc, name=name, now_et=now_et,
            refetch_allowance_bytes=refetch_allowance_bytes, audit_all=audit_all)
        try:
            manifest = self.manifest(symbols, variants, start, end_eff, need_ohlc, outcomes=outcomes)
        except sqlite3.Error as exc:
            raise EodBarsUnavailable(f"bar store unreadable ({type(exc).__name__}: {exc})") from exc
        manifest.requests = requests
        manifest.outcomes = outcomes
        return manifest

    def _ensure_outcomes(self, job: Any, symbols: Sequence[str], variants: Sequence[str], start: Optional[str],
                         end: str, need_ohlc: bool = False, *, name: str = "job",
                         now_et: Optional[datetime] = None, refetch_allowance_bytes: Optional[int] = None,
                         audit_all: bool = False) -> Tuple[List[Outcome], int, str]:
        """The fetch loop of :meth:`ensure` without its closing manifest:
        ``(outcomes, requests, effective_end)``. ``run_job`` builds the one
        manifest it needs itself, so the store is not scanned twice."""
        for v in variants:
            if v not in STORE_VARIANTS:
                raise ValueError(f"variant {v!r} is not stored (one of {sorted(STORE_VARIANTS)})")
        now = now_et or _now_et()
        end_eff = effective_end(end, now)
        if start and start > end_eff:
            raise ValueError(f"start {start} is after the last final session {end_eff}")
        ctx = _JobContext(job=job, name=name, now_et=now, end=end_eff,
                          refetch_allowance=int(REFETCH_ALLOWANCE_MB * 1_000_000
                                                if refetch_allowance_bytes is None else refetch_allowance_bytes))
        outcomes: List[Outcome] = []
        stop: Optional[str] = None
        for sym in [_sym(s) for s in symbols]:
            for variant in variants:
                if stop is not None:
                    outcomes.append(Outcome(variant, sym, False, f"not_fetched:{stop}"))
                    continue
                before = ctx.requests
                try:
                    cause = self._ensure_one(ctx, variant, sym, start, end_eff, need_ohlc, audit_all)
                    outcomes.append(Outcome(variant, sym, cause == "ok", cause, ctx.requests - before))
                except _StopJob as exc:
                    stop = exc.cause
                    outcomes.append(Outcome(variant, sym, False, f"not_fetched:{stop}", ctx.requests - before))
                    logger.warning("eod bar store: job %s stopped at %s %s (%s); the rest is not fetched",
                                   name, sym, variant, stop)
                except _SymbolFailed as exc:
                    outcomes.append(Outcome(variant, sym, False, f"not_fetched:{exc.cause}", ctx.requests - before))
                    logger.warning("eod bar store: %s %s not fetched: %s", sym, variant, exc.cause)
                except sqlite3.Error as exc:
                    # A busy or broken store (e.g. BEGIN IMMEDIATE past the busy
                    # timeout) stops the job: an incomplete manifest, never a raise.
                    stop = f"store_error:{type(exc).__name__}"
                    outcomes.append(Outcome(variant, sym, False, f"not_fetched:{stop}", ctx.requests - before))
                    logger.error("eod bar store: job %s stopped at %s %s by a store error: %s", name, sym,
                                 variant, exc)
                except Exception as exc:  # noqa: BLE001 -- a lock-file OSError, a calendar gap, a parse bug:
                    # that symbol only, never the whole job and never a raise.
                    outcomes.append(Outcome(variant, sym, False, f"not_fetched:error:{type(exc).__name__}",
                                            ctx.requests - before))
                    logger.warning("eod bar store: %s %s not fetched (%s: %s)", sym, variant,
                                   type(exc).__name__, exc)
        self._alert_on_mismatch_rate(ctx)
        self._check_price_jumps(ctx)
        return outcomes, ctx.requests, end_eff

    def _ensure_one(self, ctx: _JobContext, variant: str, sym: str, start: Optional[str], end: str,
                    need_ohlc: bool, audit_all: bool) -> str:
        with self._symbol_lock(variant, sym) as got:
            if not got:
                return "lock_busy"
            with self._conn() as conn:
                cov = self._read_cov(conn, variant, sym)
                if cov is not None and cov.status == STATUS_VENDOR_TRUNCATED:
                    return STATUS_VENDOR_TRUNCATED
                if _needs_cold(cov, start, end):
                    if start is None:
                        return "uncovered"
                    self._cold(conn, ctx, variant, sym, start, end)
                    cov = self._read_cov(conn, variant, sym)
                if cov is None:
                    return "uncovered"
                if cov.status == STATUS_RESCALE_PENDING:
                    if not self._full_refetch(conn, ctx, cov, start, end, "rescale_pending"):
                        return STATUS_RESCALE_PENDING
                    cov = self._read_cov(conn, variant, sym)
                if cov.last_bar is not None and start and cov.covered_from and start < cov.covered_from \
                        and not cov.exhausted_for(start):
                    self._extend_back(conn, ctx, cov, start, end)
                    cov = self._read_cov(conn, variant, sym)
                if cov.status != STATUS_OK:
                    return cov.status
                if need_ohlc and cov.last_bar is not None:
                    lo = max(start or cov.covered_from, cov.covered_from)
                    if self._ohlc_missing(cov, start, conn):
                        self._fill_ohlc(conn, ctx, cov, lo, end)
                        cov = self._read_cov(conn, variant, sym)
                if cov.status != STATUS_OK:
                    return cov.status
                if cov.last_bar is not None and (not cov.checked_through or cov.checked_through < end):
                    self._top_up(conn, ctx, cov, start, end)
                    cov = self._read_cov(conn, variant, sym)
                if cov.status == STATUS_OK and cov.last_bar is not None and self._audit_due(cov, ctx, audit_all):
                    self._audit(conn, ctx, cov, start, end)
                    cov = self._read_cov(conn, variant, sym)
                if cov.status != STATUS_OK:
                    return cov.status
                if not cov.checked_through or cov.checked_through < end:
                    return "not_checked"
                return "ok"

    def _cold(self, conn: sqlite3.Connection, ctx: _JobContext, variant: str, sym: str, start: str, end: str) -> None:
        frame = self._fetch(ctx, variant, sym, start, end)
        now = _now_utc_iso()
        cov = Coverage(variant, sym, checked_through=_covered_through(end, frame, ctx.now_et),
                       adjustment_epoch=now, last_audit_utc=now, source="fmp")
        self._floor_from_answer(cov, start, frame)
        if not frame.empty:
            cov.covered_from, cov.last_bar = _d(frame.index.min()), _d(frame.index.max())
            cov.earliest_returned = cov.covered_from
            complete = _ohlc_complete(frame)
            cov.ohlc_from = cov.covered_from if bool(complete.all()) else None
        with self._tx(conn):
            if not frame.empty:
                self._upsert(conn, variant, sym, frame, now)
                eod_jump_check.mark_pending(conn, sym, cold=True)
            self._write_cov(conn, cov)
        if not frame.empty:
            ctx.touch(sym)

    @staticmethod
    def _floor_from_answer(cov: Coverage, lo: str, frame: pd.DataFrame) -> None:
        """B5 with PR 2a's strict paginator: a window answered from ``lo`` whose
        earliest bar is later than ``lo`` ended on FMP's explicit empty answer to
        ``[lo, earliest - 1]`` (strict mode returns only then; a failed page
        raises ``FMPIncompletePages`` and nothing is written). That is the only
        thing that sets ``history_exhausted``."""
        if frame.empty or _d(frame.index.min()) > lo:
            if not cov.history_exhausted or lo < cov.history_exhausted:
                cov.history_exhausted = lo

    def _extend_back(self, conn: sqlite3.Connection, ctx: _JobContext, cov: Coverage, start: str, end: str) -> None:
        """``start < covered_from``: ask FMP for ``[start, covered_from - 1]``; an
        empty answer (or one whose strict pages ended early) sets the history
        floor. When FMP has older bars, the seam ``[covered_from, covered_from +
        5 sessions]`` must match exactly before they are inserted, else a full
        refetch (older data comes on today's scale)."""
        assert cov.covered_from is not None
        hi = _day_before(cov.covered_from)
        older = self._fetch(ctx, cov.variant, cov.symbol, start, hi) if hi >= start else _empty_frame()
        if older.empty:
            with self._tx(conn):
                self._floor_from_answer(cov, start, older)
                cov.earliest_returned = cov.earliest_returned or cov.covered_from
                self._write_cov(conn, cov)
            return
        seam_hi = min(_shift_sessions(cov.covered_from, OVERLAP_SESSIONS), cov.last_bar or cov.covered_from)
        seam = self._fetch(ctx, cov.variant, cov.symbol, cov.covered_from, seam_hi)
        stored = self._stored(conn, cov.variant, cov.symbol, cov.covered_from, seam_hi)
        bad, n = _mismatched_dates(stored, seam)
        action = "full_refetch" if bad else "extended"
        self._log_compare(conn, ctx, cov.variant, cov.symbol, "seam", bad, n, None, action)
        if bad:
            self._full_refetch(conn, ctx, cov, start, end, "seam")
            return
        now = _now_utc_iso()
        with self._tx(conn):
            self._insert_new(conn, cov.variant, cov.symbol, older, now)
            cov.covered_from = _d(older.index.min())
            cov.earliest_returned = cov.covered_from
            if cov.ohlc_from is not None and bool(_ohlc_complete(older).all()):
                cov.ohlc_from = cov.covered_from
            self._floor_from_answer(cov, start, older)
            self._write_cov(conn, cov)
            eod_jump_check.mark_pending(conn, cov.symbol, cold=False)
        ctx.touch(cov.symbol)

    def _ohlc_missing(self, cov: Coverage, start: Optional[str],
                      conn: Optional[sqlite3.Connection] = None) -> bool:
        """``need_ohlc``: True when a stored row on or after the window's first
        day ``lo`` lacks OHLC, i.e. when ``read`` would serve a Close-only row.

        ``lo`` comes from the caller's ``start``, a calendar date that need not
        be a bar date (a weekend, a holiday, a halt). ``ohlc_from`` is a stored
        bar date (``_honest_ohlc_from``: the first row after the newest
        Close-only one), so ``ohlc_from > lo`` alone does not mean a row is
        missing OHLC; whether any stored row sits in ``[lo, ohlc_from)`` does.
        2026-12-08: a Saturday ``start`` marked eight freshly filled symbols
        ``ohlc_missing`` and they were refetched and dropped on every run
        (``docs/known_issues/eod_bar_store_ohlc_non_session_start_2026_12.md``).
        ``ohlc_from <= lo`` (a session ``start``) never touches the database; a
        non-session ``start`` probes every filled symbol, so a caller looping
        over symbols passes one shared ``conn`` (``manifest``, ``estimate``)."""
        lo = max(start or cov.covered_from or "", cov.covered_from or "")
        if cov.ohlc_from is not None and cov.ohlc_from <= lo:
            return False
        sql = "SELECT 1 FROM eod_bars WHERE variant = ? AND symbol = ? AND date >= ?"
        args: Tuple[Any, ...] = (cov.variant, cov.symbol, lo)
        if cov.ohlc_from is not None:
            sql += " AND date < ?"
            args += (cov.ohlc_from,)
        sql += " LIMIT 1"
        if conn is not None:
            return conn.execute(sql, args).fetchone() is not None
        with self._conn() as own:
            return own.execute(sql, args).fetchone() is not None

    def _fill_ohlc(self, conn: sqlite3.Connection, ctx: _JobContext, cov: Coverage, lo: str, end: str) -> None:
        """``need_ohlc``: fetch ``[lo, ohlc_from + 5 sessions]`` (the whole
        stored span when no OHLC is held) and fill OHLC and Volume; Close must
        match exactly, else a full refetch."""
        assert cov.last_bar is not None
        hi = cov.last_bar if cov.ohlc_from is None else min(_shift_sessions(cov.ohlc_from, OVERLAP_SESSIONS),
                                                            cov.last_bar)
        fetched = self._fetch(ctx, cov.variant, cov.symbol, lo, hi)
        stored = self._stored(conn, cov.variant, cov.symbol, lo, hi)
        bad, n = _mismatched_dates(stored[["Close"]].assign(Open=float("nan"), High=float("nan"),
                                                            Low=float("nan"), Volume=float("nan")), fetched)
        self._log_compare(conn, ctx, cov.variant, cov.symbol, "ohlc_fill", bad, n, None,
                          "full_refetch" if bad else "filled")
        if bad:
            self._full_refetch(conn, ctx, cov, lo, end, "ohlc_fill")
            return
        complete = _ohlc_complete(fetched)
        if not bool(complete.all()):
            raise _SymbolFailed("ohlc_incomplete")
        now = _now_utc_iso()
        with self._tx(conn):
            self._upsert(conn, cov.variant, cov.symbol, fetched, now)
            first, _ = self._bounds(conn, cov.variant, cov.symbol)
            cov.covered_from = first
            cov.ohlc_from = _d(fetched.index.min()) if not fetched.empty else cov.ohlc_from
            self._write_cov(conn, cov)
            # Replaces old rows' Volume and may add dates: check the whole history.
            eod_jump_check.mark_pending(conn, cov.symbol, cold=False)
        ctx.touch(cov.symbol)

    def _top_up(self, conn: sqlite3.Connection, ctx: _JobContext, cov: Coverage, start: Optional[str],
                end: str) -> None:
        """Rule 1 / rule 2 (plan section 3.2 step 5)."""
        assert cov.last_bar is not None
        lo = _shift_sessions(cov.last_bar, -OVERLAP_SESSIONS)
        fetched = self._fetch(ctx, cov.variant, cov.symbol, lo, end)
        if fetched.empty:
            # FMP's definite "nothing in this window" for a symbol we hold (a
            # delisted name FMP no longer serves): keep the stored rows; it is a
            # definite "no newer data" answer through ``end`` (review finding b).
            logger.info("eod bar store: %s %s: FMP answered no bars for %s..%s; stored rows kept, checked "
                        "through %s", cov.symbol, cov.variant, lo, end, end)
            with self._tx(conn):
                cov.checked_through = _covered_through(end, fetched, ctx.now_et, newest=cov.last_bar)
                self._write_cov(conn, cov)
            return
        stored = self._stored(conn, cov.variant, cov.symbol, lo, cov.last_bar)
        bad, n = _mismatched_dates(stored, fetched)
        pattern = _pattern(bad, n, cov.last_bar)
        # A one-bar overlap cannot tell a late revision from a rescale of the
        # whole history (every compared bar differs either way), so with older
        # bars stored a lone newest-bar mismatch is a full refetch, not an
        # upsert that would leave the older bars on the old scale.
        late_revision = (pattern == "newest_only" and pd.Timestamp(cov.last_bar) in fetched.index
                         and (n >= 2 or cov.covered_from == cov.last_bar))
        if bad and not late_revision:
            self._log_compare(conn, ctx, cov.variant, cov.symbol, "top_up", bad, n, cov.last_bar, "full_refetch")
            shadow = self._rescale_shadow_predict(conn, ctx, cov, fetched, start, end)
            refetched = self._full_refetch(conn, ctx, cov, start, end, "top_up")
            if shadow is not None and refetched:
                self._rescale_shadow_record(conn, ctx, cov, pattern, shadow, fetched)
            return
        self._log_compare(conn, ctx, cov.variant, cov.symbol, "top_up", bad, n, cov.last_bar,
                          "upsert_newest" if bad else "append")
        if bad:
            _note_newest_revision(ctx, cov, stored, fetched)
        now = _now_utc_iso()
        with self._tx(conn):
            if bad:
                self._upsert(conn, cov.variant, cov.symbol, fetched.loc[[pd.Timestamp(cov.last_bar)]], now)
            # Consolidated volume settles after the close: refresh Volume, and
            # only Volume, on the overlap dates the answer repeats (prices move
            # only through rule 1 / rule 2). Review round 3, item 7.
            overlap = fetched.loc[(fetched.index >= pd.Timestamp(lo)) & (fetched.index <= pd.Timestamp(cov.last_bar))]
            conn.executemany(
                "UPDATE eod_bars SET volume = ?, fetched_at = ? WHERE variant = ? AND symbol = ? AND date = ? "
                "AND (volume IS NULL OR volume != ?)",
                [(_num(v), now, cov.variant, cov.symbol, _d(t), _num(v))
                 for t, v in overlap["Volume"].items() if _num(v) is not None])
            self._insert_new(conn, cov.variant, cov.symbol, fetched, now)
            first, last = self._bounds(conn, cov.variant, cov.symbol)
            cov.covered_from, cov.last_bar = first, last
            cov.checked_through = _covered_through(end, fetched, ctx.now_et)
            self._write_cov(conn, cov)
        ctx.touch(cov.symbol)

    def _audit_due(self, cov: Coverage, ctx: _JobContext, audit_all: bool) -> bool:
        if audit_all:
            return True
        if not cov.last_audit_utc:
            return True
        try:
            last = datetime.fromisoformat(cov.last_audit_utc)
        except ValueError:
            return True
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return ctx.now_et.astimezone(timezone.utc) - last >= AUDIT_INTERVAL

    # -- dividend-rescale shadow (measurement only; plan phase 1) ----------
    def _rescale_shadow_predict(self, conn: sqlite3.Connection, ctx: _JobContext, cov: Coverage,
                                fetched: pd.DataFrame, start: Optional[str] = None, end: Optional[str] = None) -> Optional[Tuple[pd.DataFrame, pd.DataFrame, Dict[str, Any]]]:
        """Before a top-up's full refetch of a ``dividend-adjusted`` history:
        predict the refetched history from local rows (``data.eod_rescale_shadow``).
        Reads only; any failure is logged and returns ``None`` (the refetch is
        never affected)."""
        if not RESCALE_SHADOW_ENABLED or cov.variant != RETURNS_VARIANT:
            return None
        # The refetch's own admission test (``_full_refetch``): when it would be
        # refused, there is nothing to score (batch review 30 br005; review 31:
        # the same estimate, not only "allowance already spent").
        lo = min(x for x in (start, cov.covered_from) if x) if (start or cov.covered_from) else None
        if lo is None or ctx.refetch_used + _estimate_bytes(lo, end) > ctx.refetch_allowance:
            return None
        try:
            from data import eod_rescale_shadow as shadow

            old = self._stored(conn, cov.variant, cov.symbol)
            if old.empty:
                return None
            raw = self._stored(conn, UNIVERSE_VARIANT, cov.symbol, None, cov.last_bar)
            return old, raw, shadow.predict(old, raw, fetched)
        except Exception as exc:  # noqa: BLE001 -- measurement only (CONSTRAINT #6)
            logger.warning("eod bar store: rescale shadow prediction for %s skipped (%s)", cov.symbol, exc)
            return None

    def _rescale_shadow_record(self, conn: sqlite3.Connection, ctx: _JobContext, cov: Coverage, pattern: str,
                               shadow_state: Tuple[pd.DataFrame, pd.DataFrame, Dict[str, Any]],
                               fetched: pd.DataFrame) -> None:
        """After the refetch: score each prediction against the stored new history
        and write one ``eod_rescale_shadow`` row per estimator. Never raises."""
        try:
            from data import eod_rescale_shadow as shadow

            old, raw, preds = shadow_state
            new = self._stored(conn, cov.variant, cov.symbol)
            if new.equals(old):
                # FMP answered the refetch with nothing and the stored rows were
                # kept: no new history to score (batch review 30 br004).
                return
            results = shadow.score(preds, old, new, fetched, raw)
            with self._tx(conn):
                shadow.write_rows(conn, _now_utc_iso(), ctx.name, cov.variant, cov.symbol, pattern, results)
        except Exception as exc:  # noqa: BLE001 -- measurement only (CONSTRAINT #6)
            logger.warning("eod bar store: rescale shadow record for %s skipped (%s)", cov.symbol, exc)

    def _audit(self, conn: sqlite3.Connection, ctx: _JobContext, cov: Coverage, start: Optional[str],
               end: str) -> None:
        """One random 20-bar window of old history, compared exactly; a mismatch
        is a full refetch."""
        assert cov.last_bar is not None
        cutoff = _shift_sessions(cov.last_bar, -OVERLAP_SESSIONS)
        dates = [r[0] for r in conn.execute(
            "SELECT date FROM eod_bars WHERE variant = ? AND symbol = ? AND date < ? ORDER BY date",
            (cov.variant, cov.symbol, cutoff)).fetchall()]
        now = _now_utc_iso()
        if len(dates) >= AUDIT_WINDOW_BARS:
            rng = random.Random(f"{cov.variant}|{cov.symbol}|{ctx.now_et.date().isoformat()}")  # nosec B311 - window choice, not security
            i = rng.randrange(0, len(dates) - AUDIT_WINDOW_BARS + 1)
            lo, hi = dates[i], dates[i + AUDIT_WINDOW_BARS - 1]
            fetched = self._fetch(ctx, cov.variant, cov.symbol, lo, hi)
            stored = self._stored(conn, cov.variant, cov.symbol, lo, hi)
            # An empty answer (a delisted name FMP no longer serves) cannot be
            # compared and is not a re-adjustment: the stored rows stand.
            bad, n = _mismatched_dates(stored, fetched) if not fetched.empty else ([], 0)
            self._log_compare(conn, ctx, cov.variant, cov.symbol, "audit", bad, n, None,
                              "full_refetch" if bad else "ok")
            if bad:
                self._full_refetch(conn, ctx, cov, start, end, "audit")
                return
        with self._tx(conn):
            fresh = self._read_cov(conn, cov.variant, cov.symbol) or cov
            fresh.last_audit_utc = now
            self._write_cov(conn, fresh)

    def _full_refetch(self, conn: sqlite3.Connection, ctx: _JobContext, cov: Coverage, start: Optional[str],
                      end: str, reason: str) -> bool:
        """Replace the symbol-variant's whole history with one FMP answer, in
        one transaction, recording a new ``adjustment_epoch``. False (nothing
        appended, ``rescale_pending``) once the job's refetch allowance is used
        up, and (``vendor_truncated``, nothing written, an alert) when FMP no
        longer serves history we hold.

        A job whose ``end`` is older than what the store already answers (a
        read pinned to a past date) still refetches through ``checked_through``:
        the replacement deletes every row, so stopping at ``end`` would drop
        the newer bars other readers rely on."""
        end = max(end, cov.checked_through or end)
        lo = min(x for x in (start, cov.covered_from) if x) if (start or cov.covered_from) else None
        if lo is None:
            raise _SymbolFailed("no_window")
        estimate = _estimate_bytes(lo, end)
        if ctx.refetch_used + estimate > ctx.refetch_allowance:
            with self._tx(conn):
                cov.status = STATUS_RESCALE_PENDING
                self._write_cov(conn, cov)
            logger.warning("eod bar store: %s %s needs a full refetch (%s) but the job's %d MB refetch "
                           "allowance is used up: rescale_pending, nothing appended", cov.symbol, cov.variant,
                           reason, REFETCH_ALLOWANCE_MB)
            return False
        ctx.refetch_used += estimate
        frame = self._fetch(ctx, cov.variant, cov.symbol, lo, end)
        if frame.empty:
            # A definite empty answer for a symbol we hold: FMP no longer serves
            # it (delisted). Keep the stored rows, no newer data through ``end``
            # (review finding b); never vendor_truncated on this alone.
            logger.warning("eod bar store: %s %s: a full refetch (%s) came back empty; stored rows kept",
                           cov.symbol, cov.variant, reason)
            with self._tx(conn):
                cov.status = STATUS_OK
                cov.checked_through = _covered_through(end, frame, ctx.now_et)
                self._write_cov(conn, cov)
            return True
        if cov.covered_from and _d(frame.index.min()) > cov.covered_from:
            with self._tx(conn):
                cov.status = STATUS_VENDOR_TRUNCATED
                self._write_cov(conn, cov)
            _alert("FMP history truncated",
                   f"{cov.symbol} {cov.variant}: a full refetch from {lo} starts at {_d(frame.index.min())}, after "
                   f"the stored {cov.covered_from}. Nothing was written; the symbol is vendor_truncated (plan D4) "
                   "and every manifest naming it stays incomplete. Remedy: decide D4, then `python -m "
                   f"data.eod_bar_store clear-truncated {cov.symbol} --variant {cov.variant}` (keep the stored "
                   "rows and resume top-ups), or add the symbol to the lab exclusion list.")
            return False
        now = _now_utc_iso()
        new = Coverage(cov.variant, cov.symbol, covered_from=_d(frame.index.min()), last_bar=_d(frame.index.max()),
                       checked_through=_covered_through(end, frame, ctx.now_et),
                       earliest_returned=_d(frame.index.min()),
                       history_exhausted=cov.history_exhausted, adjustment_epoch=now, last_audit_utc=now,
                       status=STATUS_OK, source="fmp")
        new.ohlc_from = new.covered_from if bool(_ohlc_complete(frame).all()) else None
        self._floor_from_answer(new, lo, frame)
        with self._tx(conn):
            conn.execute("DELETE FROM eod_bars WHERE variant = ? AND symbol = ?", (cov.variant, cov.symbol))
            self._upsert(conn, cov.variant, cov.symbol, frame, now)
            self._write_cov(conn, new)
            eod_jump_check.mark_pending(conn, cov.symbol, cold=False)
        ctx.touch(cov.symbol)
        logger.info("eod bar store: %s %s refetched in full (%s): %d bars from %s", cov.symbol, cov.variant,
                    reason, len(frame), new.covered_from)
        return True

    def _alert_on_mismatch_rate(self, ctx: _JobContext) -> None:
        """Alert when FMP revised stored history beyond the newest bar for too
        many symbol-variants. Newest-bar-only revisions (rule 1's upsert) are
        expected and left out of the rate; they are reported for context."""
        newest = ctx.mismatched - ctx.history_revised
        if newest:
            biggest = ("not measurable" if ctx.newest_max_rel is None
                       else f"largest Close change {ctx.newest_max_rel:.4%} ({ctx.newest_max_at})")
            logger.info("eod bar store: job %s: %d newest-bar revisions upserted (rule 1); %s", ctx.name,
                        newest, biggest)
        if ctx.compared < MISMATCH_ALERT_MIN_COMPARED:
            return
        rate = ctx.history_revised / ctx.compared
        if rate > MISMATCH_ALERT_RATE:
            _alert("FMP bar mismatch rate high",
                   f"job {ctx.name}: {ctx.history_revised} of {ctx.compared} compares needed a full refetch "
                   f"(history revised beyond the newest bar, or the newest bar withdrawn) ({rate:.0%} > "
                   f"{MISMATCH_ALERT_RATE:.0%}; {newest} newest-bar-only revisions not counted): FMP revises "
                   "more than the newest bar (review rule 1, RUNBOOK).")

    # -- adjusted vs as-traded prices (warn only) --------------------------
    def _check_price_jumps(self, ctx: _JobContext) -> None:
        """Log, and alert once on, days where the adjusted and as-traded closes
        of a symbol this job updated disagree (``data/eod_jump_check.py``,
        ``docs/FMP_INTEGRATION.md`` section 33). Changes no bar, coverage record
        or outcome, sends no request and never raises: a failure is one warning."""
        try:
            failed: List[str] = []
            new: List[Dict[str, Any]] = []
            baseline: List[Dict[str, Any]] = []
            n_baseline = 0
            recent = _shift_sessions(ctx.end, 1 - eod_jump_check.RECENT_SESSIONS)
            symbols = list(ctx.jump_touched)
            with self._conn() as conn:
                for i, sym in enumerate(symbols):
                    try:
                        found, first = self._check_symbol_jumps(conn, ctx, sym, recent)
                    except sqlite3.Error as exc:
                        # A held lock would cost the busy timeout on every symbol.
                        logger.warning("eod bar store: price-jump check stopped by a store error (%s: %s); %d "
                                       "symbol(s) left for a later job", type(exc).__name__, exc, len(symbols) - i)
                        break
                    except Exception as exc:  # noqa: BLE001 -- one symbol never stops the others
                        failed.append(f"{sym} ({type(exc).__name__}: {exc})")
                        continue
                    n_baseline += first
                    (baseline if first else new).extend(found)
            if n_baseline:
                logger.info("eod bar store: price-jump baseline: %d symbol(s) checked for the first time, %d "
                            "case(s) recorded without an alert (%d liquid)", n_baseline, len(baseline),
                            sum(c["liquid"] == 1 for c in baseline))
            if new:
                new.sort(key=lambda c: c["date"], reverse=True)
                logger.info("eod bar store: %d new day(s) where adjusted and as-traded prices disagree: %s",
                            len(new), eod_jump_check.list_text(new))
            if failed:
                logger.warning("eod bar store: price-jump check skipped for %d symbol(s): %s", len(failed),
                               "; ".join(failed[:3]))
            self._push_due_jumps(ctx)
        except Exception as exc:  # noqa: BLE001 -- a warning must never cost the job (CONSTRAINT #6)
            logger.warning("eod bar store: price-jump check skipped (%s: %s)", type(exc).__name__, exc)

    def _push_due_jumps(self, ctx: _JobContext) -> None:
        """One push for every case still due, this job's and any an interrupted
        job left. Marked after the push, so a crash in between can repeat an
        alert but never lose one. (``_alert`` does not report a failed push.)"""
        with self._conn() as conn:
            due = eod_jump_check.due_alerts(conn)
            if not due:
                return
            _alert("Check prices: adjusted and as-traded disagree",
                   f"{len(due)} new day(s), job {ctx.name}: {eod_jump_check.list_text(due)}. FMP's "
                   "adjusted history may hold a false jump (spin-off, merger or special payout), or the "
                   "as-traded print may be bad. Nothing was changed. RUNBOOK 3.35, `python -m "
                   "data.eod_bar_store jump-report`.")
            with self._tx(conn):
                eod_jump_check.mark_alerted(conn, due)

    def _check_symbol_jumps(self, conn: sqlite3.Connection, ctx: _JobContext, sym: str,
                            recent: str) -> Tuple[List[Dict[str, Any]], bool]:
        """One symbol: ``(new cases, whether this was a silent baseline)``. No
        state row: the whole history, nothing alerts. 'new': the whole history,
        only a case in the last 30 sessions alerts. 'whole': the whole history,
        any date alerts. Otherwise the tail.

        One write transaction covers reading the state and bars and recording:
        another process marks ``pending`` inside its own write transaction, so
        it cannot land in between and be cleared unseen."""
        with self._tx(conn):
            state = eod_jump_check.check_state(conn, sym)
            through, pending = state or (None, "")
            lo: Optional[str] = None
            load_from: Optional[str] = None
            if through is not None and not pending:
                lo = min(recent, through)
                # Enough bars before ``lo`` for the liquidity window; counted in
                # stored bars, so a long halt cannot hide the previous close.
                row = conn.execute(
                    "SELECT date FROM eod_bars WHERE variant = ? AND symbol = ? AND date < ? ORDER BY date DESC "
                    "LIMIT 1 OFFSET ?",
                    (UNIVERSE_VARIANT, sym, lo, eod_jump_check.LIQUIDITY_SESSIONS + 5)).fetchone()
                load_from = row[0] if row else None
            adj = self._stored(conn, RETURNS_VARIANT, sym, load_from)
            raw = self._stored(conn, UNIVERSE_VARIANT, sym, load_from)
            if adj.empty or raw.empty:
                return [], False  # the state stays as it is
            days = eod_jump_check.find_mismatches(adj["Close"], raw["Close"], raw["Volume"])
            if lo is not None:
                days = days[days.index >= pd.Timestamp(lo)]
            baseline = state is None
            alert_from = None if baseline else (recent if pending == "new" else "")
            found = eod_jump_check.record(
                conn, sym, days, through=_d(min(adj.index.max(), raw.index.max())), now_utc=_now_utc_iso(),
                job=ctx.name, alert_from=alert_from)
        return found, baseline

    def price_jump_cases(self, *, since: Optional[str] = None, open_liquid_only: bool = True,
                         symbols: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        """Recorded price-jump cases, read with ``mode=ro``: never creates the
        database or a table. Raises when the store cannot be opened."""
        with contextlib.closing(self._connect_ro()) as conn:
            return eod_jump_check.cases(conn, since=since, open_liquid_only=open_liquid_only, symbols=symbols)

    def price_jump_coverage(self) -> Dict[str, Any]:
        """:func:`data.eod_jump_check.coverage`, read with ``mode=ro``."""
        with contextlib.closing(self._connect_ro()) as conn:
            return eod_jump_check.coverage(conn)

    # -- the manifest ------------------------------------------------------
    def last_bars_through(self, variant: str, end: str) -> Dict[str, str]:
        with self._conn() as conn:
            return {r[0]: r[1] for r in conn.execute(
                "SELECT symbol, MAX(date) FROM eod_bars WHERE variant = ? AND date <= ? GROUP BY symbol",
                (variant, end)).fetchall()}

    def _has_bar(self, variant: str, symbol: str, day: str) -> bool:
        with self._conn() as conn:
            return conn.execute("SELECT 1 FROM eod_bars WHERE variant = ? AND symbol = ? AND date = ?",
                                (variant, symbol, day)).fetchone() is not None

    def manifest(self, symbols: Sequence[str], variants: Sequence[str], start: Optional[str], end: str,
                 need_ohlc: bool = False, *, outcomes: Sequence[Outcome] = ()) -> Manifest:
        syms = tuple(_sym(s) for s in symbols)
        # One connection for the OHLC row probes (``_ohlc_missing``), opened
        # only when OHLC is asked for; most probes never query it.
        probe = self._conn() if need_ohlc else contextlib.nullcontext(None)
        with probe as conn:
            return self._manifest(syms, variants, start, end, need_ohlc, outcomes, conn)

    def _manifest(self, syms: Tuple[str, ...], variants: Sequence[str], start: Optional[str], end: str,
                  need_ohlc: bool, outcomes: Sequence[Outcome], conn: Optional[sqlite3.Connection]) -> Manifest:
        last_bars: Dict[str, Dict[str, Optional[str]]] = {}
        epochs: List[str] = []
        incomplete: Dict[str, str] = {}
        failed = {(o.variant, o.symbol): o.cause for o in outcomes if not o.ok}
        for v in variants:
            covs = self.coverage_many(v, syms)
            served = self.last_bars_through(v, end)
            last_bars[v] = {}
            for s in syms:
                cov = covs.get(s)
                # The newest bar on or before ``end`` (the data served), never a
                # later stored bar: manifest_sha is a function of what is read.
                last_bars[v][s] = served.get(s) if cov else None
                epochs.append(f"{v}|{s}|{cov.adjustment_epoch if cov else None}")
                if cov is None:
                    reason = "uncovered"
                else:
                    missing = self._ohlc_missing(cov, start, conn) if need_ohlc and conn is not None else None
                    reason = cov.incomplete_reason(start, end, need_ohlc, ohlc_missing=missing)
                if reason is None and s == CALENDAR_SYMBOL and not self._has_bar(v, s, end):
                    reason = f"SPY has no bar on {end}"
                if reason is not None:
                    why = failed.get((v, s))
                    incomplete[f"{v}:{s}"] = f"{why} ({reason})" if why and why != reason else reason
        return Manifest(symbols=syms, variants=tuple(variants), start=start, end=end,
                        universe_sha=universe_sha(syms), last_bars=last_bars,
                        epoch_sha=hashlib.sha256("\n".join(sorted(epochs)).encode()).hexdigest(),
                        complete=not incomplete, incomplete=incomplete)

    # -- planning and the job ----------------------------------------------
    def estimate(self, symbols: Sequence[str], variants: Sequence[str], start: Optional[str], end: str,
                 need_ohlc: bool = False, *, now_et: Optional[datetime] = None,
                 audit_all: bool = False) -> List[Tuple[str, int]]:
        """``(symbol, estimated bytes)`` in admission order: SPY first, then
        ``rescale_pending`` symbols, then symbols with no work, then the rest
        (plan section 3.2: pending symbols go first next pass)."""
        now = now_et or _now_et()
        ctx = _JobContext(job=None, name="estimate", now_et=now, end=end, refetch_allowance=0)
        covs = {v: self.coverage_many(v, symbols) for v in variants}
        first: List[Tuple[str, int]] = []
        pending: List[Tuple[str, int]] = []
        free: List[Tuple[str, int]] = []
        rest: List[Tuple[str, int]] = []
        # One connection for the OHLC row probes, as in ``manifest``: a weekend
        # or holiday ``start`` probes every filled symbol, and a connection per
        # symbol-variant re-ran the connect PRAGMAs thousands of times per job
        # (batch review 27 br003/br005).
        probe = self._conn() if need_ohlc else contextlib.nullcontext(None)
        with probe as conn:
            for sym in dict.fromkeys(_sym(s) for s in symbols):
                nbytes = 0
                is_pending = False
                for v in variants:
                    cov = covs[v].get(sym)
                    nbytes += self._bytes_needed(cov, ctx, start, end, need_ohlc, audit_all, conn)
                    is_pending = is_pending or bool(cov and cov.status == STATUS_RESCALE_PENDING)
                item = (sym, int(nbytes))
                if sym == CALENDAR_SYMBOL:
                    first.append(item)
                elif is_pending:
                    pending.append(item)
                elif nbytes == 0:
                    free.append(item)
                else:
                    rest.append(item)
        return first + pending + free + rest

    def _bytes_needed(self, cov: Optional[Coverage], ctx: _JobContext, start: Optional[str], end: str,
                      need_ohlc: bool, audit_all: bool,
                      conn: Optional[sqlite3.Connection] = None) -> int:
        """Estimated FMP bytes to bring one symbol-variant up to date, from the
        ledger's own estimator (``fmp_usage.estimate_eod_bytes``) for each window
        the store will ask for."""
        if _needs_cold(cov, start, end):
            return _estimate_bytes(start, end) if start else 0
        assert cov is not None
        if cov.status == STATUS_VENDOR_TRUNCATED:
            return 0
        if cov.status == STATUS_RESCALE_PENDING:
            lo = min(x for x in (start, cov.covered_from) if x) if (start or cov.covered_from) else None
            return _estimate_bytes(lo, end) if lo else 0
        if cov.last_bar is None:
            return 0
        total = 0
        if start and cov.covered_from and start < cov.covered_from and not cov.exhausted_for(start):
            total += _estimate_bytes(start, cov.covered_from) + OVERLAP_SESSIONS * ROW_BYTES_ESTIMATE
        if need_ohlc:
            lo = max(start or cov.covered_from, cov.covered_from)
            if self._ohlc_missing(cov, start, conn):
                total += _estimate_bytes(lo, cov.ohlc_from or cov.last_bar) + OVERLAP_SESSIONS * ROW_BYTES_ESTIMATE
        if not cov.checked_through or cov.checked_through < end:
            # A symbol FMP already answered past its last bar (halted, delisted)
            # returns only the overlap plus any new days, so its reservation is
            # sized from checked_through, not from a years-old last_bar (item 6).
            since = max(cov.last_bar, cov.checked_through) if cov.checked_through else cov.last_bar
            total += _estimate_bytes(since, end) + OVERLAP_SESSIONS * ROW_BYTES_ESTIMATE
        if self._audit_due(cov, ctx, audit_all):
            total += AUDIT_WINDOW_BARS * ROW_BYTES_ESTIMATE
        return int(total)

    def run_job(self, name: str, symbols: Sequence[str], variants: Sequence[str], start: Optional[str], end: str,
                need_ohlc: bool = False, *, force: bool = False, now_et: Optional[datetime] = None,
                audit_all: bool = False, echo: Any = None) -> Manifest:
        """Estimate, admit (the largest prefix that fits), ensure, close: the
        one way a job runner fetches (plan sections 3.2 and 4.3). A job with no
        work needs no admission. Never raises for a refusal: the manifest says
        what is missing."""
        now = now_et or _now_et()
        end_eff = effective_end(end, now)
        syms = [_sym(s) for s in dict.fromkeys(symbols)]
        estimates = self.estimate(syms, variants, start, end_eff, need_ohlc, now_et=now, audit_all=audit_all)
        total = sum(b for _, b in estimates)
        if total == 0:
            manifest = self.manifest(syms, variants, start, end_eff, need_ohlc)
            manifest.admitted = len(syms)
            return manifest
        try:
            handle = _admit_job(name, estimates, force=force, echo=echo)
        except AdmissionRefused as exc:
            manifest = self.manifest(syms, variants, start, end_eff, need_ohlc)
            manifest.refused = exc.cause
            manifest.admitted = 0
            manifest.job = exc.job
            logger.warning("eod bar store: job %s refused before any request: %s", name, exc.cause)
            return manifest
        admitted = [s for s in handle.admitted if s in set(syms)]
        try:
            outcomes, _, _ = self._ensure_outcomes(handle.job, admitted, variants, start, end_eff, need_ohlc,
                                                   name=name, now_et=now, audit_all=audit_all)
        finally:
            handle.close()
            self.checkpoint()
        skipped = [Outcome(v, s, False, "not_fetched:not_admitted_prefix") for s in syms if s not in set(admitted)
                   for v in variants]
        try:
            # The job's one manifest; an unreadable store maps as ``ensure`` maps it.
            manifest = self.manifest(syms, variants, start, end_eff, need_ohlc, outcomes=list(outcomes) + skipped)
        except sqlite3.Error as exc:
            raise EodBarsUnavailable(f"bar store unreadable ({type(exc).__name__}: {exc})") from exc
        manifest.admitted = len(admitted)
        manifest.requests = sum(o.requests for o in outcomes)
        manifest.outcomes = list(outcomes) + skipped
        manifest.job = handle.job
        return manifest

    # -- reads (offline) ---------------------------------------------------
    def _check_readable(self, conn: sqlite3.Connection, cov: Optional[Coverage], symbol: str, end: str) -> None:
        """Raise unless ``symbol`` is answered through ``end`` (a session); SPY
        must also hold its bar ON ``end``."""
        if cov is None:
            raise EodBarsUnavailable(f"{symbol}: not in the bar store")
        if not cov.checked_through or cov.checked_through < end:
            raise EodBarsUnavailable(f"{symbol} {cov.variant}: checked only through {cov.checked_through}, "
                                     f"not {end}")
        if symbol == CALENDAR_SYMBOL:
            row = conn.execute("SELECT 1 FROM eod_bars WHERE variant = ? AND symbol = ? AND date = ?",
                               (cov.variant, symbol, end)).fetchone()
            if row is None:
                raise EodBarsUnavailable(f"SPY {cov.variant}: no bar on {end} (last {cov.last_bar})")

    def read(self, symbol: str, variant: str, start: Optional[str], end: str, *, allow_fetch: bool = False,
             job: Any = None, need_ohlc: bool = False) -> pd.DataFrame:
        """Final bars of one symbol dated in ``[start, end]`` (columns Open, High,
        Low, Close, Volume; NaN where not stored). Raises
        :class:`EodBarsUnavailable` only when ``checked_through < end`` or SPY has
        no bar on ``end``. ``allow_fetch=False`` makes zero calls."""
        sym = _sym(symbol)
        if allow_fetch:
            if job is None:
                raise ValueError("read(allow_fetch=True) needs an admitted job")
            self.ensure(job, [sym], [variant], start, end, need_ohlc)
        end = session_on_or_before(end)
        with self._conn() as conn:
            self._check_readable(conn, self._read_cov(conn, variant, sym), sym, end)
            return self._stored(conn, variant, sym, start, end)

    def read_wide(self, symbols: Sequence[str], variant: str, start: Optional[str], end: str,
                  column: str = "Close") -> pd.DataFrame:
        """Dates by symbols for one column, from stored final bars only. Every
        symbol must be readable through ``end``; a symbol with no bar in the
        window has no column (as the legacy ``wide`` did)."""
        if column not in _COLUMNS:
            raise ValueError(f"unknown column {column!r}")
        syms = [_sym(s) for s in dict.fromkeys(symbols)]
        end = session_on_or_before(end)
        covs = self.coverage_many(variant, syms)
        missing = []
        with self._conn() as conn:
            for s in syms:
                try:
                    self._check_readable(conn, covs.get(s), s, end)
                except EodBarsUnavailable as exc:
                    missing.append(str(exc))
        if missing:
            more = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
            raise EodBarsUnavailable("; ".join(missing[:5]) + more)
        col = column.lower()
        pieces: List[pd.DataFrame] = []
        # Small symbol chunks, each pivoted at once: ~1,400 symbols x 20 years
        # never sits in memory as one long table of Python tuples.
        with self._conn() as conn:
            for i in range(0, len(syms), 50):
                chunk = syms[i:i + 50]
                sql = (f"SELECT date, symbol, {col} FROM eod_bars WHERE variant = ? AND symbol IN "
                       f"({', '.join('?' * len(chunk))}) AND date <= ?")
                args: List[Any] = [variant, *chunk, end]
                if start:
                    sql += " AND date >= ?"
                    args.append(start)
                rows = conn.execute(sql, args).fetchall()
                if rows:
                    long = pd.DataFrame(rows, columns=["date", "symbol", "value"])
                    pieces.append(long.pivot(index="date", columns="symbol", values="value"))
        if not pieces:
            return pd.DataFrame()
        out = pd.concat(pieces, axis=1, join="outer") if len(pieces) > 1 else pieces[0]
        out.index = pd.DatetimeIndex(pd.to_datetime(out.index))
        out.columns.name = None
        out = _drop_non_session(out)
        present = [s for s in syms if s in out.columns]
        return out[present].sort_index().astype("float64")

    # -- seeding -----------------------------------------------------------
    def import_pickles(self, paths: Sequence[Path], *, dry_run: bool = False) -> Dict[str, Any]:
        return import_pickles(self, paths, dry_run=dry_run)

    def clear_truncated(self, symbol: str, variants: Optional[Sequence[str]] = None) -> int:
        """Operator decision (plan D4): set ``vendor_truncated`` back to ``ok`` for
        one symbol, keeping its stored rows; the next job tops it up. Returns the
        rows changed."""
        sym = _sym(symbol)
        with self._conn() as conn, self._tx(conn):
            sql = "UPDATE eod_coverage SET status = 'ok', updated_at = ? WHERE symbol = ? AND status = ?"
            args: List[Any] = [_now_utc_iso(), sym, STATUS_VENDOR_TRUNCATED]
            if variants:
                sql += f" AND variant IN ({', '.join('?' * len(variants))})"
                args += list(variants)
            return int(conn.execute(sql, args).rowcount or 0)

    # -- status ------------------------------------------------------------
    def status(self, days: int = 7) -> Dict[str, Any]:
        out: Dict[str, Any] = {"db_path": str(self.db_path), "variants": {}}
        with self._conn() as conn:
            for v, st, n, lo, hi in conn.execute(
                    "SELECT variant, status, COUNT(*), MIN(checked_through), MAX(checked_through) "
                    "FROM eod_coverage GROUP BY variant, status ORDER BY variant, status").fetchall():
                out["variants"].setdefault(v, {})[st] = {"symbols": n, "checked_through_min": lo,
                                                         "checked_through_max": hi}
            out["not_ok"] = [{"variant": v, "symbol": s, "status": st} for v, s, st in conn.execute(
                "SELECT variant, symbol, status FROM eod_coverage WHERE status != 'ok' ORDER BY variant, symbol"
            ).fetchall()]
            out["rows"] = int(conn.execute("SELECT COUNT(*) FROM eod_bars").fetchone()[0])
            since = (_now_et().astimezone(timezone.utc).date() - timedelta(days=days)).isoformat()
            out["mismatch_rate"] = [{"day_utc": d, "compared": c, "mismatched": m,
                                     "rate": (m / c) if c else None} for d, c, m in conn.execute(
                "SELECT day_utc, compared, mismatched FROM eod_compare_log WHERE day_utc >= ? ORDER BY day_utc",
                (since,)).fetchall()]
            out["mismatch_patterns"] = {p: n for p, n in conn.execute(
                "SELECT pattern, COUNT(*) FROM eod_mismatch_log WHERE ts_utc >= ? GROUP BY pattern",
                (since,)).fetchall()}
            out["mismatch_actions"] = {a: n for a, n in conn.execute(
                "SELECT action, COUNT(*) FROM eod_mismatch_log WHERE ts_utc >= ? GROUP BY action",
                (since,)).fetchall()}
        return out


def _needs_cold(cov: Optional[Coverage], start: Optional[str], end: str) -> bool:
    """No coverage, or coverage with no bars that does not answer ``[start, end]``."""
    if cov is None:
        return True
    if cov.last_bar is not None or cov.status != STATUS_OK:
        return False
    return (not cov.checked_through or cov.checked_through < end) or bool(start and not cov.exhausted_for(start))


def _sym(symbol: Any) -> str:
    return str(symbol).strip().upper()


def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _echo(echo: Any, text: str) -> None:
    if echo is not None:
        try:
            echo(text)
        except Exception:  # noqa: BLE001
            pass


def _alert(title: str, message: str) -> None:
    """ERROR log plus a push; never raises."""
    logger.error("%s: %s", title, message)
    try:
        import alerting

        alerting.notify(title, message, "high")
    except Exception as exc:  # noqa: BLE001
        logger.debug("eod bar store alert push failed: %s", exc)


def get_store() -> EodBarStore:
    """The process store at the resolved path (rebuilt when it moves)."""
    global _STORE
    import db_config

    url, _ = _resolve_store_url()
    path = db_config.sqlite_file_path(url) if url else None
    with _STORE_LOCK:
        cur = _STORE
        if cur is None or str(cur.db_path) != str(path):
            cur = EodBarStore()
            _STORE = cur
        return cur


def store_enabled() -> bool:
    from settings import settings

    return bool(getattr(settings, "EOD_BAR_STORE_ENABLED", True))


# ---------------------------------------------------------------------------
# Seeding from the lab's bars pickles (plan section 3.5), no network
# ---------------------------------------------------------------------------

@dataclass
class _PickleSeries:
    path: Path
    end: str
    order: Tuple[str, float]
    closes: pd.Series
    volumes: Optional[pd.Series]


def _refuse_pickle(path: Path) -> Optional[str]:
    if path.name in REFUSED_PICKLE_NAMES:
        return f"{path.name} is never imported (its last bar is mid-session)"
    lowered = [p.lower() for p in path.parts]
    for marker in REFUSED_PICKLE_PARTS:
        if any(marker in p for p in lowered):
            return f"{path} is a {marker} cache; never imported"
    return None


def _load_pickle(path: Path) -> Dict[str, Any]:
    payload = pd.read_pickle(path)  # nosec B301 - the operator's own lab cache, written by scripts/lab_backtest.py
    if not isinstance(payload, dict) or not isinstance(payload.get("key"), dict) or not isinstance(
            payload.get("data"), dict):
        raise ValueError(f"{path}: not a scripts/lab_backtest.py bars pickle")
    key, data = payload["key"], payload["data"]
    if list(key.get("variants") or []) != PICKLE_VARIANTS:
        raise ValueError(f"{path}: variants {key.get('variants')} are not {PICKLE_VARIANTS}")
    for col in ("adj_close", "raw_close", "raw_volume"):
        if not isinstance(data.get(col), pd.DataFrame):
            raise ValueError(f"{path}: data[{col!r}] is missing")
    end = str(key.get("end") or data.get("end") or "")[:10]
    if not end:
        raise ValueError(f"{path}: the key has no end date")
    return {"key": key, "data": data, "end": end}


def _end_row_is_final(path: Path, end: str) -> bool:
    """The file was written at/after 16:30 ET on ``end`` (or on a later day)."""
    from data.historical_store import _SENTIMENT_ET, _bar_was_final

    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return _bar_was_final(end, mtime.astimezone(_SENTIMENT_ET).isoformat())


def import_pickles(store: EodBarStore, paths: Sequence[Path], *, dry_run: bool = False) -> Dict[str, Any]:
    """Seed the store from ``scripts/lab_backtest.py`` bars pickles with no
    network. Checks and row mapping: plan section 3.5. Returns a report; raises
    ``ValueError`` (nothing written) on a refused file, mismatched variants or
    SPY missing in either variant."""
    paths = [Path(p).expanduser() for p in paths]
    report: Dict[str, Any] = {"dry_run": dry_run, "files": [], "imported": {}, "skipped_covered": {},
                              "missing": {}, "overlap_mismatch": [], "rows": 0, "volume_zero_as_null": 0}
    loaded = []
    for p in paths:
        why = _refuse_pickle(p)
        if why:
            raise ValueError(why)
        info = _load_pickle(p)
        data = info["data"]
        for col in ("adj_close", "raw_close"):
            if CALENDAR_SYMBOL not in data[col].columns or data[col][CALENDAR_SYMBOL].dropna().empty:
                raise ValueError(f"{p}: SPY is missing from {col}; nothing imported")
        final = _end_row_is_final(p, info["end"])
        info.update(path=p, final=final, mtime=p.stat().st_mtime)
        loaded.append(info)
        counts = {c: int(data[c].notna().any().sum()) for c in ("adj_close", "raw_close")}
        report["files"].append({"path": str(p), "end": info["end"], "symbols": len(info["key"].get("symbols") or []),
                                "with_returns_bars": counts["adj_close"], "with_universe_bars": counts["raw_close"],
                                "end_row_dropped": not final})
    # Newer file last: by end date, then mtime.
    loaded.sort(key=lambda i: (i["end"], i["mtime"]))
    series: Dict[Tuple[str, str], List[_PickleSeries]] = {}
    for info in loaded:
        data, end = info["data"], info["end"]
        cutoff = end if info["final"] else _day_before(end)
        for variant, ccol, vcol in ((RETURNS_VARIANT, "adj_close", None), (UNIVERSE_VARIANT, "raw_close", "raw_volume")):
            frame = data[ccol]
            for sym in frame.columns:
                s = pd.to_numeric(frame[sym], errors="coerce")
                s.index = pd.DatetimeIndex(pd.to_datetime(s.index)).normalize()
                s = s[(s.index <= pd.Timestamp(cutoff)) & s.notna() & (s.abs() < float("inf"))]
                if s.empty:
                    continue
                vols = None
                if vcol is not None and sym in data[vcol].columns:
                    vols = pd.to_numeric(data[vcol][sym], errors="coerce")
                    vols.index = pd.DatetimeIndex(pd.to_datetime(vols.index)).normalize()
                series.setdefault((variant, _sym(sym)), []).append(
                    _PickleSeries(info["path"], cutoff, (info["end"], info["mtime"]), s.sort_index(), vols))
        for sym in info["key"].get("symbols") or []:
            for variant, ccol in ((RETURNS_VARIANT, "adj_close"), (UNIVERSE_VARIANT, "raw_close")):
                if sym not in data[ccol].columns or data[ccol][sym].dropna().empty:
                    report["missing"].setdefault(variant, set()).add(_sym(sym))
    covered: Dict[str, Dict[str, Coverage]] = {v: store.coverage_many(v) for v in PICKLE_VARIANTS}
    writes: List[Tuple[str, str, pd.DataFrame, Coverage, str]] = []
    for (variant, sym), parts in sorted(series.items()):
        if sym in covered[variant]:
            report["skipped_covered"].setdefault(variant, []).append(sym)
            continue
        chosen = parts[-1]
        closes = chosen.closes
        used = [chosen]
        if len(parts) > 1:
            merged = parts[0].closes
            ok = True
            for nxt in parts[1:]:
                common = merged.index.intersection(nxt.closes.index)
                a, b = merged.loc[common].to_numpy(), nxt.closes.loc[common].to_numpy()
                if any(not _close_enough(float(x), float(y)) for x, y in zip(a, b)):
                    ok = False
                    break
                merged = pd.concat([merged[~merged.index.isin(nxt.closes.index)], nxt.closes]).sort_index()
            if ok:
                closes = merged
                used = list(reversed(parts))  # newest first: its volumes win
            else:
                report["overlap_mismatch"].append(f"{variant}:{sym}")
        frame = pd.DataFrame({"Open": float("nan"), "High": float("nan"), "Low": float("nan"),
                              "Close": closes.astype("float64"), "Volume": float("nan")}, index=closes.index)
        if variant == UNIVERSE_VARIANT:
            vol = pd.Series(float("nan"), index=closes.index)
            for part in used:
                if part.volumes is not None:
                    v = part.volumes.reindex(closes.index)
                    vol = vol.where(vol.notna(), v)
            zero = int((vol == 0).sum())
            report["volume_zero_as_null"] += zero
            frame["Volume"] = vol.where(vol != 0)
        frame.index.name = "date"
        epoch = datetime.fromtimestamp(chosen.order[1], tz=timezone.utc).isoformat()
        cov = Coverage(variant, sym, covered_from=_d(frame.index.min()), last_bar=_d(frame.index.max()),
                       checked_through=_d(frame.index.max()), earliest_returned=None, history_exhausted=None,
                       ohlc_from=None, adjustment_epoch=epoch, last_audit_utc=None, status=STATUS_OK,
                       source=f"pickle:{chosen.path.name}")
        writes.append((variant, sym, frame, cov, epoch))
        report["imported"].setdefault(variant, []).append(sym)
        report["rows"] += int(len(frame))
    report["missing"] = {v: sorted(s) for v, s in report["missing"].items()}
    report["imported_counts"] = {v: len(s) for v, s in report["imported"].items()}
    report["skipped_counts"] = {v: len(s) for v, s in report["skipped_covered"].items()}
    if dry_run:
        return report
    with store._conn() as conn:
        for variant, sym, frame, cov, epoch in writes:
            with store._tx(conn):
                if store._read_cov(conn, variant, sym) is not None:
                    continue  # never overwrite FMP rows (or a concurrent import)
                store._insert_new(conn, variant, sym, frame, epoch)
                store._write_cov(conn, cov)
    store.checkpoint()
    return report


# ---------------------------------------------------------------------------
# Convenience for job runners that want frames, not a wide table
# ---------------------------------------------------------------------------

@dataclass
class LoadResult:
    frames: Dict[str, pd.DataFrame]
    unavailable: Dict[str, str]
    served_through: Optional[str]
    manifest: Optional[Manifest]
    passthrough: bool = False
    #: The ``data.fmp_usage.Job`` (refused, partial or complete); None when
    #: nothing needed fetching.
    job: Any = None


def _is_per_symbol_cause(cause: str) -> bool:
    """True for a ``not_fetched:`` cause that concerns one symbol only
    (``_SymbolFailed``); any other cause is a ``_StopJob`` stop."""
    return (cause in _PER_SYMBOL_KINDS or cause in _PER_SYMBOL_FIXED_CAUSES
            or cause in {f"skipped:{c}" for c in _PER_SYMBOL_SKIP_CAUSES}
            or cause.startswith("error:"))


def job_stop_cause(unavailable: Mapping[str, str]) -> Optional[str]:
    """The cause the job STOPPED on, read from ``LoadResult.unavailable``, or
    None when every unavailable symbol failed on its own (an isolated
    per-symbol failure the caller may drop). A reason is
    ``not_fetched:<cause>``, optionally followed by `` (<coverage reason>)``;
    a ``store_unavailable:`` or ``refused:`` reason (the whole store or job)
    counts as a stop too. Never raises."""
    for reason in (unavailable or {}).values():
        text = str(reason)
        if text.startswith(("store_unavailable:", "refused:")):
            return text
        if text.startswith("not_fetched:"):
            cause = text[len("not_fetched:"):].split(" (", 1)[0]
            if not _is_per_symbol_cause(cause):
                return cause
    return None


def load_frames(name: str, symbols: Sequence[str], variant: str, start: str, end: str, *,
                need_ohlc: bool = False, force: bool = False, echo: Any = None) -> LoadResult:
    """For ``refresh_validations`` and the forecast backfill: run the admitted
    job and read each symbol's frame. ``served_through`` is the last final
    session actually served (an unfinished ``end`` bar is never served).

    With ``EOD_BAR_STORE_ENABLED`` off this is a metered pass-through: the same
    admitted job and the same strict fetch, nothing stored."""
    syms = [_sym(s) for s in dict.fromkeys(symbols)]
    now = _now_et()
    try:
        end_eff = effective_end(end, now)
    except EodBarsUnavailable as exc:
        return LoadResult({}, {s: f"store_unavailable:{exc}" for s in syms}, None, None)
    if not store_enabled():
        return _passthrough(name, syms, variant, start, end_eff, force=force, echo=echo)
    store = get_store()
    try:
        manifest = store.run_job(name, syms, [variant], start, end_eff, need_ohlc, force=force, now_et=now, echo=echo)
    except (EodBarsUnavailable, sqlite3.Error) as exc:
        return LoadResult({}, {s: f"store_unavailable:{exc}" for s in syms}, None, None)
    job = manifest.job
    frames: Dict[str, pd.DataFrame] = {}
    unavailable: Dict[str, str] = {}
    for s in syms:
        why = manifest.incomplete.get(f"{variant}:{s}")
        if why is not None:
            unavailable[s] = why
            continue
        try:
            frame = store.read(s, variant, start, end_eff)
        except (EodBarsUnavailable, sqlite3.Error) as exc:
            unavailable[s] = str(exc)
            continue
        if not frame.empty:
            frames[s] = frame
    return LoadResult(frames, unavailable, end_eff, manifest, job=job)


def _passthrough(name: str, syms: Sequence[str], variant: str, start: str, end: str, *, force: bool,
                 echo: Any) -> LoadResult:
    """``EOD_BAR_STORE_ENABLED`` off: PR 2a's metered pass-through. The whole
    list must be admitted (a prefix could not be kept without the store), the
    same strict fetch runs inside the job, and nothing is stored."""
    estimates = [(s, _estimate_bytes(start, end)) for s in syms]
    try:
        handle = _admit_job(name, estimates, force=force, echo=echo)
    except AdmissionRefused as exc:
        return LoadResult({}, {s: f"refused:{exc.cause}" for s in syms}, None, None, passthrough=True,
                          job=exc.job)
    if len(handle.admitted) < len(syms):
        handle.close()
        return LoadResult({}, {s: "not_fetched:not_admitted_prefix" for s in syms}, None, None,
                          passthrough=True, job=handle.job)
    ctx = _JobContext(job=handle.job, name=name, now_et=_now_et(), end=end, refetch_allowance=0)
    frames: Dict[str, pd.DataFrame] = {}
    unavailable: Dict[str, str] = {}
    stop: Optional[str] = None
    try:
        for s in syms:
            if stop is not None:
                unavailable[s] = f"not_fetched:{stop}"
                continue
            try:
                frame = _fetch_frame(ctx, variant, s, start, end)
            except _StopJob as exc:
                stop = exc.cause
                unavailable[s] = f"not_fetched:{stop}"
                continue
            except _SymbolFailed as exc:
                unavailable[s] = f"not_fetched:{exc.cause}"
                continue
            if not frame.empty:
                frames[s] = frame
    finally:
        handle.close()
    return LoadResult(frames, unavailable, end, None, passthrough=True, job=handle.job)


# ---------------------------------------------------------------------------
# Daemon reads of a few symbols' history (FMP PR 4)
# ---------------------------------------------------------------------------

#: ``(caller name, SYMBOL, variant) -> ET date`` of a refused or failed top-up:
#: not retried (and not re-logged) until the next ET day. Process-global and
#: RESETTABLE in tests/_process_global_caches.py.
_DAEMON_READ_FAILED: Dict[Tuple[str, str, str], date] = {}
_DAEMON_READ_LOCK = threading.Lock()


def daemon_read(name: str, symbol: str, start: Any, end: Any, *,
                variant: str = RETURNS_VARIANT) -> Optional[pd.DataFrame]:
    """One symbol's final daily bars over ``[start, end]`` for a daemon-cycle
    caller that used to download the whole window from FMP every cycle or
    session (the forward-test sleeves' SPY, the dual-momentum proxies; FMP PR 4).

    1. When the store already covers ``[start, last final session]`` the bars
       are read offline: no ledger touch, no request.
    2. Otherwise ONE single-symbol job tops the store up with only what it
       lacks (:func:`load_frames` with ``force=True``: the ledger still admits
       it against the budget; ``force`` lifts only the 20:00-04:00 bulk-hours
       rule, since these are a few KB the daemon needs during the day), then
       the bars are read.
    3. A refusal or failure is latched per ``(name, symbol, variant)`` for the
       rest of the ET day, so it is not retried every cycle.

    ``None`` when the store is disabled, the variant is not stored, the store
    cannot serve the window, or anything fails: the caller then uses its own
    fallback. ``end`` is clamped to the last final session (an unfinished bar
    is never served). Never raises (CONSTRAINT #6)."""
    try:
        if not store_enabled() or variant not in STORE_VARIANTS:
            return None
        sym = _sym(symbol)
        now = _now_et()
        end_eff = effective_end(end, now)
        start_s = _d(start)
        if start_s > end_eff:
            return None
        store = get_store()
        cov = store.coverage(variant, sym)
        if cov is not None and cov.incomplete_reason(start_s, end_eff, False) is None:
            return store.read(sym, variant, start_s, end_eff)
        key = (str(name), sym, str(variant))
        today = now.date()
        with _DAEMON_READ_LOCK:
            if _DAEMON_READ_FAILED.get(key) == today:
                return None
        res = load_frames(name, [sym], variant, start_s, end_eff, force=True)
        frame = res.frames.get(sym)
        if frame is not None and not frame.empty:
            return frame
        why = res.unavailable.get(sym) or "no bars in the window"
        logger.warning("eod bar store: %s could not serve %s %s %s..%s (%s); the caller falls back "
                       "and this is not retried until the next ET day.", name, sym, variant, start_s,
                       end_eff, why)
        _latch_daemon_read_failure(key, today)
        return None
    except Exception as exc:  # noqa: BLE001 - the caller's fallback, never a crash
        logger.warning("eod bar store: daemon_read(%s, %s) failed: %s", name, symbol, exc)
        try:
            _latch_daemon_read_failure((str(name), _sym(symbol), str(variant)), _now_et().date())
        except Exception:  # noqa: BLE001
            pass
        return None


def _latch_daemon_read_failure(key: Tuple[str, str, str], today: date) -> None:
    with _DAEMON_READ_LOCK:
        for stale in [k for k, d in _DAEMON_READ_FAILED.items() if d != today]:
            _DAEMON_READ_FAILED.pop(stale, None)
        _DAEMON_READ_FAILED[key] = today


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _read_symbols_file(path: Path) -> List[str]:
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        token = line.split("#", 1)[0].strip().upper()
        if token:
            out.append(token)
    return sorted(set(out))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m data.eod_bar_store",
                                description="The FMP daily-bar store for studies and bulk jobs.")
    sub = p.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import-pickle", help="seed from scripts/lab_backtest.py bars pickles (no network)")
    imp.add_argument("paths", nargs="+", type=Path)
    imp.add_argument("--dry-run", action="store_true")
    st = sub.add_parser("status", help="coverage, statuses and the mismatch rate")
    st.add_argument("--json", action="store_true")
    seed = sub.add_parser("seed", help="an admitted job over a symbols file (prints its estimate first)")
    seed.add_argument("--symbols-file", type=Path, required=True)
    seed.add_argument("--start", required=True)
    seed.add_argument("--end", default=None)
    seed.add_argument("--variant", action="append", default=None)
    seed.add_argument("--need-ohlc", action="store_true")
    seed.add_argument("--force", action="store_true", help="run outside bulk hours (logged by the ledger)")
    ct = sub.add_parser("clear-truncated", help="operator decision: set a vendor_truncated symbol back to ok "
                                                "(stored rows kept; top-ups resume)")
    ct.add_argument("symbol")
    ct.add_argument("--variant", action="append", default=None, help="default: every variant")
    au = sub.add_parser("audit", help="an admitted job that audits every stored symbol-variant now")
    au.add_argument("--force", action="store_true")
    rs = sub.add_parser("rescale-shadow-report",
                        help="read-only: could the dividend rescales the store refetched have been reproduced "
                             "locally? (data/eod_rescale_shadow.py)")
    rs.add_argument("--since", default=None, help="ISO time; only events at or after it")
    rs.add_argument("--json", action="store_true")
    jr = sub.add_parser("jump-report",
                        help="read-only: days where a symbol's adjusted and as-traded prices disagree "
                             "(data/eod_jump_check.py); open, liquid cases unless --all")
    jr.add_argument("--since", default=None, help="YYYY-MM-DD; only days on or after it")
    jr.add_argument("--all", action="store_true", help="also cases that are not liquid or were resolved")
    jr.add_argument("--json", action="store_true")
    return p


def _jump_report(store: "EodBarStore", since: Optional[str], everything: bool, as_json: bool) -> int:
    try:
        found = store.price_jump_cases(since=since, open_liquid_only=not everything)
        cov = store.price_jump_coverage()
    except (EodBarsUnavailable, sqlite3.Error) as exc:
        print(f"unavailable: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"coverage": cov, "cases": found}, indent=2, sort_keys=True) if as_json
          else eod_jump_check.report_text(found, cov, everything=everything))
    return 0


def _rescale_shadow_report(store: "EodBarStore", since: Optional[str], as_json: bool) -> int:
    """Read-only (``mode=ro``): never creates the database or a table."""
    from data import eod_rescale_shadow as shadow

    try:
        conn = store._connect_ro()
    except (EodBarsUnavailable, sqlite3.Error) as exc:
        print(f"unavailable: {exc}", file=sys.stderr)
        return 1
    try:
        rep = shadow.report(conn, since)
    finally:
        conn.close()
    print(json.dumps(rep, indent=2, sort_keys=True) if as_json else shadow.report_text(rep))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    store = get_store()
    if args.cmd == "rescale-shadow-report":
        return _rescale_shadow_report(store, args.since, args.json)
    if args.cmd == "jump-report":
        return _jump_report(store, args.since, args.all, args.json)
    if args.cmd == "import-pickle":
        try:
            report = store.import_pickles(args.paths, dry_run=args.dry_run)
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
        return 0
    if args.cmd == "status":
        report = store.status()
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True, default=str))
        else:
            for v, by in sorted(report["variants"].items()):
                for st_name, info in sorted(by.items()):
                    print(f"{v:20s} {st_name:16s} {info['symbols']:6d} symbols, checked through "
                          f"{info['checked_through_min']}..{info['checked_through_max']}")
            print(f"rows: {report['rows']}; not ok: {len(report['not_ok'])}")
            for r in report["mismatch_rate"]:
                rate = "n/a" if r["rate"] is None else f"{r['rate']:.1%}"
                print(f"{r['day_utc']}: {r['mismatched']} of {r['compared']} compared mismatched ({rate})")
            # The raw rate above includes rule 1's newest-bar upserts (expected).
            # The actions say what the alert counts: everything but
            # ``upsert_newest`` (a full refetch). Patterns describe the shape.
            for label, key in (("actions", "mismatch_actions"), ("patterns", "mismatch_patterns")):
                counts = report.get(key) or {}
                if counts:
                    print(f"mismatch {label} (7 days): " + ", ".join(f"{k} {n}" for k, n in sorted(counts.items())))
        return 0
    if args.cmd == "seed":
        symbols = _read_symbols_file(args.symbols_file)
        variants = args.variant or PICKLE_VARIANTS
        end = args.end or last_final_session().isoformat()
        est = store.estimate(symbols, variants, args.start, end, args.need_ohlc)
        print(f"estimate: {sum(b for _, b in est) / 1e6:.1f} MB for {len(symbols)} symbols x {len(variants)} "
              f"variants ({args.start}..{end}) + {REFETCH_ALLOWANCE_MB} MB refetch allowance")
        manifest = store.run_job("eod_bar_store:seed", symbols, variants, args.start, end, args.need_ohlc,
                                 force=args.force, echo=print)
        print(manifest.summary())
        return 0 if manifest.complete else (EXIT_REFUSED if manifest.refused else 1)
    if args.cmd == "clear-truncated":
        cleared = store.clear_truncated(args.symbol, args.variant)
        print(f"cleared {cleared} vendor_truncated row(s) for {_sym(args.symbol)}")
        logger.warning("eod bar store: operator cleared vendor_truncated for %s (%s)", _sym(args.symbol),
                       args.variant or "all variants")
        return 0 if cleared else 1
    if args.cmd == "audit":
        manifest_parts = []
        for v in PICKLE_VARIANTS + sorted(set(STORE_VARIANTS) - set(PICKLE_VARIANTS)):
            covs = store.coverage_many(v)
            if covs:
                m = store.run_job(f"eod_bar_store:audit:{v}", sorted(covs), [v], None,
                                  last_final_session().isoformat(), force=args.force, audit_all=True, echo=print)
                manifest_parts.append(m)
                print(f"{v}: {m.summary()}")
        return 0 if all(m.complete for m in manifest_parts) else 1
    return 2  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
