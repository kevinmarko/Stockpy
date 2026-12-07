"""FMP byte ledger, bulk-job admission and plan-usage anchor.

FMP bills a rolling 30-day **byte** window per account (the dashboard's "data
usage"), not a request count. This module is how the platform keeps track of
that window and stops bulk work from spending it blindly
(``.claude/fmp_bar_store_*`` plan, PR 2a; ``docs/FMP_INTEGRATION.md`` §13).

Three parts, all behind ``data/fmp_client.py::_fmp_get``:

1. **The ledger.** One row per FMP response (``record``): time, pid, the
   process label, the job id, the path, ``len(resp.content)``, the
   ``Content-Length`` header and the status. Error bodies, retries and quota
   refusals are recorded too; a transport error is recorded with unknown bytes.
   SQLite at ``LOCAL_DATA_ROOT/fmp_usage/ledger.db`` (never the trading DB),
   WAL, a 100 ms busy timeout: a row that cannot be written is logged and
   dropped, so a quote never waits on the ledger. Rows older than 35 days are
   pruned.

2. **Admission** (``admit``). A *bulk* request is one made inside an admitted
   job; everything else is metered and never refused for budget, except by the
   per-label runaway cap on EOD bytes (``EOD_RUNAWAY_CAP_MB`` per ET day,
   ``local_cap_refusal``). A job is admitted for the largest prefix of its
   symbol list whose estimate fits every limit (see ``usage_snapshot``), runs
   only in bulk hours (20:00-04:00 ET on weekdays, any time on weekends) unless
   forced, and holds an ``fcntl`` lock for its whole life so a killed job's
   unused reservation is released by whoever looks next.

3. **The anchor** (``record_anchor``). The ledger sees only this machine's
   ``_fmp_get`` calls: not the FMP MCP connector, cloud sessions, other machines
   or the nightly network tests. An operator-recorded dashboard reading counts
   in full for 30 days after its ``as_of`` (never split by day: CONSTRAINT #4),
   and the ledger adds what came after it. Usage is therefore reported as an
   **upper bound** of what this machine knows, and with neither an anchor nor
   31 days of ledger, usage is unknown and jobs are refused (unknown is not
   zero).

Plan limit and the temporary boost: ``FMP_PLAN_30D_LIMIT_MB`` is the base plan
and is never edited for a boost. ``FMP_PLAN_BOOST_MB`` / ``FMP_PLAN_BOOST_UNTIL``
add a boost that ends on its own (``limit_mb``). While a boost is active, every
byte downloaded after ``until - 30 days`` is still inside FMP's window on the
day the limit drops back, so admission also checks the window projected to
``until`` against the base plan (``headroom_boost``).

Units: 1 MB = 1,000,000 bytes. FMP does not say whether its dashboard MB is
decimal or binary; decimal counts more MB per byte, the conservative side.

Stdlib only at import (``settings`` and the alert guard are imported lazily),
so ``data/fmp_client.py`` can import it on every request path. Never raises
out of the request-path helpers (``record``, ``local_cap_refusal``,
``job_request_refusal``): CONSTRAINT #6.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import os
import sqlite3
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from zoneinfo import ZoneInfo

try:  # POSIX only; without it a job's lock is treated as held (conservative).
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

# ---------------------------------------------------------------------------
# Constants (plan §4.5: fixed algorithm values, not settings)
# ---------------------------------------------------------------------------
#: Bytes per MB. Decimal, the conservative reading of FMP's unstated unit.
MB = 1_000_000
#: Jobs may use at most this share of the plan limit; the rest is slack for
#: what the ledger cannot see (connector, cloud sessions, other machines).
HEADROOM_FACTOR = 0.9
#: Runaway cap on EOD bytes per process label per ET day, OUTSIDE a job. The
#: daemon measures 3-5 MB/day of bars plus beta; the leak this targets is a
#: whole universe pulled outside a job. Per day, not per request, so an
#: 806-day beta window or a whole-span re-backfill always passes.
EOD_RUNAWAY_CAP_MB = 500
#: Default slack reserved on top of a job's estimate (the bar store's rule-2
#: refetches, PR 2b).
DEFAULT_REFETCH_ALLOWANCE_MB = 300
#: Usage alerts, as a share of the limit in force.
ALERT_THRESHOLDS: Tuple[float, ...] = (0.5, 0.8, 0.95)
#: Bulk hours: jobs are refused 04:00 <= t < 20:00 ET on weekdays (the
#: daemon's window, so a job never competes for its request slot) unless forced.
DAYTIME_START_HOUR_ET = 4
DAYTIME_END_HOUR_ET = 20
#: A "bulk day" for FMP_BULK_DAILY_BUDGET_MB runs noon ET to noon ET, so one
#: evening + night window (20:00-04:00) is one budget day, not two.
BULK_DAY_ROLLOVER_HOUR_ET = 12
#: Busy timeout for a ledger row (request path) and for admission.
LEDGER_BUSY_TIMEOUT_SECONDS = 0.1
ADMISSION_BUSY_TIMEOUT_SECONDS = 5.0
#: Ledger rows (and closed job rows) older than this are deleted.
PRUNE_DAYS = 35
#: Trailing window the ledger sums when no anchor is in force (FMP's window
#: is 30 days; its exact granularity is not stated, so one day of slack).
USAGE_WINDOW_DAYS = 31
#: FMP's rolling window, and how long an anchor counts in full.
FMP_WINDOW_DAYS = 30
ANCHOR_LIFETIME_DAYS = 30
#: An anchor older than this raises a (once per ET day) re-anchor alert.
ANCHOR_STALE_ALERT_DAYS = 7
#: Trailing window of the non-job daily-rate estimate.
NON_JOB_AVERAGE_DAYS = 7
#: Below this much ledger coverage the non-job rate is unknown (jobs refused).
#: Under one day, the rate is measured over the daemon's active hours only
#: (04:00-20:00 ET on weekdays, ``MIN_ACTIVE_RATE_HOURS`` of them at least) and
#: scaled to its 16 active hours a day, so a span that is mostly night cannot
#: under-state it (batch review 2026-12-01). It lets the first evening's bulk
#: window open on the day the ledger is deployed (coordinator, 12-01).
MIN_RATE_COVERAGE_DAYS = 0.25
MIN_ACTIVE_RATE_HOURS = 6.0
DAEMON_ACTIVE_HOURS_PER_DAY = float(DAYTIME_END_HOUR_ET - DAYTIME_START_HOUR_ET)
#: Alert once per ET day when a boost ends within this many days.
BOOST_END_ALERT_DAYS = 3
#: Usage alerts / prune run at most this often per process.
HOUSEKEEPING_INTERVAL_SECONDS = 300.0
#: Bar-row budget for estimates [M: FMP API usage guide §3.2].
BYTES_PER_BAR_ROW = 140
#: Trading days per calendar day for an EOD row estimate.
TRADING_DAYS_PER_CALENDAR_DAY = 252.0 / 365.25
#: The EOD bar endpoints the runaway cap counts.
EOD_PATH_PREFIX = "historical-price-eod/"
#: Exit code of a CLI whose job was refused before any request (EX_TEMPFAIL).
EXIT_NOT_ADMITTED = 75

# ---------------------------------------------------------------------------
# Process state
# ---------------------------------------------------------------------------
#: Tests point this at a temp dir (root conftest ``_isolate_fmp_usage_in_tests``).
_root_override: Optional[Path] = None
_proc_lock = threading.Lock()
# All in-process state in one dict (registered RESETTABLE): the cached process
# label, schema-ready ledger paths ("schema:<path>"), housekeeping clocks,
# log-once latches and the CLI's daytime force. Cleared by ``reset_state``.
_PROC: Dict[str, Any] = {}


def reset_state() -> None:
    """Forget every in-process latch and cache (tests; ``reset_fmp_rate_limiter``)."""
    with _proc_lock:
        _PROC.clear()


def _clock() -> float:
    """Wall-clock epoch seconds. The module's single clock seam: tests patch
    ``data.fmp_usage._clock``."""
    return time.time()


def _settings() -> Any:
    from settings import settings as _s

    return _s


def meter_enabled() -> bool:
    try:
        return bool(getattr(_settings(), "FMP_USAGE_METER_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def usage_dir() -> Path:
    if _root_override is not None:
        return Path(_root_override)
    return Path(_settings().LOCAL_DATA_ROOT) / "fmp_usage"


def ledger_path() -> Path:
    return usage_dir() / "ledger.db"


def jobs_dir() -> Path:
    return usage_dir() / "jobs"


def allow_daytime_bulk(reason: str) -> None:
    """Let this process's jobs run in daytime (a CLI ``--force``). Logged."""
    logger.warning("FMP bulk jobs forced to run in daytime for this process (%s).", reason)
    with _proc_lock:
        _PROC["force_daytime"] = True


# ---------------------------------------------------------------------------
# Process label
# ---------------------------------------------------------------------------
def compute_label(argv: Sequence[str], main_module: Any) -> str:
    """``daemon``, ``uvicorn:<app>`` or ``script:<module>`` from ``argv`` and
    ``__main__``. Used only for reporting and the runaway cap."""
    spec = getattr(main_module, "__spec__", None)
    modname = str(getattr(spec, "name", "") or "")
    if modname.endswith(".__main__"):
        modname = modname[: -len(".__main__")]
    argv0 = str(argv[0]) if argv else ""
    stem = Path(argv0).stem if argv0 else ""
    if modname == "desktop.orchestrator_daemon" or stem == "orchestrator_daemon":
        return "daemon"
    if modname == "uvicorn" or stem == "uvicorn":
        app = next((str(a) for a in list(argv)[1:] if ":" in str(a) and not str(a).startswith("-")), None)
        return f"uvicorn:{app}" if app else "uvicorn:unknown"
    if modname:
        return f"script:{modname}"
    return f"script:{stem}" if stem else "script:unknown"


def process_label() -> str:
    with _proc_lock:
        cached = _PROC.get("label")
    if cached:
        return cached
    try:
        label = compute_label(sys.argv, sys.modules.get("__main__"))
    except Exception:  # noqa: BLE001
        label = "script:unknown"
    with _proc_lock:
        _PROC["label"] = label
    return label


# ---------------------------------------------------------------------------
# Ledger storage
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    ts REAL NOT NULL, pid INTEGER, label TEXT, job_id TEXT, path TEXT,
    bytes INTEGER, content_length INTEGER, status INTEGER, kind TEXT,
    symbol TEXT, from_date TEXT, to_date TEXT, caller TEXT, elapsed_ms REAL
);
CREATE INDEX IF NOT EXISTS ix_requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS ix_requests_label_ts ON requests(label, ts);
CREATE INDEX IF NOT EXISTS ix_requests_job ON requests(job_id) WHERE job_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_requests_kind ON requests(kind, ts) WHERE kind IS NOT NULL;
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, name TEXT, label TEXT, pid INTEGER, created REAL,
    reserved_bytes INTEGER, requested INTEGER, admitted INTEGER, forced INTEGER,
    closed REAL, settled_bytes INTEGER
);
CREATE TABLE IF NOT EXISTS anchors (
    id INTEGER PRIMARY KEY AUTOINCREMENT, recorded REAL, as_of REAL, mb REAL,
    note TEXT, measured_by TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _connect(busy_timeout: float = LEDGER_BUSY_TIMEOUT_SECONDS) -> sqlite3.Connection:
    """An autocommit connection with the schema in place. Raises on failure."""
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=busy_timeout, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout * 1000)}")
        key = f"schema:{path}"
        with _proc_lock:
            ready = bool(_PROC.get(key))
        if not ready:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            _migrate_requests_columns(conn)
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('ledger_started', ?)",
                         (repr(_clock()),))
            with _proc_lock:
                _PROC[key] = True
    except Exception:
        conn.close()
        raise
    return conn


#: Attribution columns added to ``requests`` after PR 2a (FMP PR 4): the
#: request's ``symbol``, its ``from``/``to`` window and the calling code site,
#: so a one-bar top-up and a wide history pull can be told apart. Nullable;
#: rows written before the migration read NULL.
_ATTRIBUTION_COLUMNS: Tuple[str, ...] = ("symbol", "from_date", "to_date", "caller")
#: Every column added after the first schema, with its SQLite type, in the order
#: the migration adds them. ``elapsed_ms`` (2026-12-07): the request's HTTP round
#: trip in milliseconds (send to body received, after the throttle wait), so FMP
#: latency can be told apart from our own throttle queueing. NULL when unmeasured
#: (rows written before it, or by a process still on older code).
_ADDED_COLUMNS: Tuple[Tuple[str, str], ...] = (
    tuple((col, "TEXT") for col in _ATTRIBUTION_COLUMNS) + (("elapsed_ms", "REAL"),)
)


def _migrate_requests_columns(conn: sqlite3.Connection) -> None:
    """Add any missing column (:data:`_ADDED_COLUMNS`) to an existing ``requests`` table.

    ``ALTER TABLE ... ADD COLUMN`` of a nullable column with no default is a
    schema-only change in SQLite (no table rewrite), so it is safe on the live
    ledger. A concurrent process that added the column first ("duplicate
    column name") is fine; any other error propagates to ``_connect`` (that row
    is dropped and logged, and the next connection retries the migration)."""
    have = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
    for col, sql_type in _ADDED_COLUMNS:
        if col in have:
            continue
        try:
            conn.execute(f"ALTER TABLE requests ADD COLUMN {col} {sql_type}")  # nosec B608 - constant names
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise


#: Modules whose frames are FMP plumbing, skipped when naming a request's caller
#: (a module matches a prefix exactly or as a dotted parent).
_PLUMBING_MODULES: Tuple[str, ...] = (
    "data.fmp_client", "data.fmp_usage", "data.market_data", "data.historical_store",
    "data.eod_bar_store", "data.fmp_fundamentals", "threading", "concurrent", "asyncio",
    "functools", "contextlib",
)
#: Frames walked at most when naming a caller (the request hot path stays cheap).
_CALLER_MAX_FRAMES = 25


def _is_plumbing(module: str) -> bool:
    return any(module == p or module.startswith(p + ".") for p in _PLUMBING_MODULES)


# Per-thread caller label for FMP requests issued by a plumbing worker thread
# (e.g. FMPProvider's quote pool), whose own stack holds nothing but plumbing:
# the thread that started the work records who asked, and the worker's requests
# are attributed to it instead of "concurrent.futures.thread:run".
_ATTRIBUTION = threading.local()


@contextlib.contextmanager
def attributed_to(label: Optional[str]):
    """Within the block, requests on THIS thread whose stack names no caller
    outside FMP plumbing are attributed to ``label``. A real caller found on the
    stack always wins, so this never relabels an honest attribution. Nests;
    ``None`` is a no-op."""
    prev = getattr(_ATTRIBUTION, "label", None)
    _ATTRIBUTION.label = label if label else prev
    try:
        yield
    finally:
        _ATTRIBUTION.label = prev


def caller_label(skip: int = 1) -> Optional[str]:
    """``module:function`` of the code that asked for an FMP request: the first
    frame above the caller of this function (``skip`` frames up) that is not FMP
    plumbing (``_PLUMBING_MODULES``), else the label set by
    :func:`attributed_to` on this thread, else the first frame outside
    ``data.fmp_client``. Walks at most ``_CALLER_MAX_FRAMES`` frames (a few
    microseconds). ``None`` on any error: never raises."""
    first_outside: Optional[str] = None
    frame: Any = None
    try:
        frame = sys._getframe(skip + 1)  # noqa: SLF001 - cheap, bounded stack walk
        for _ in range(_CALLER_MAX_FRAMES):
            if frame is None:
                break
            mod = str(frame.f_globals.get("__name__", "") or "")
            label = f"{mod}:{frame.f_code.co_name}"
            if mod and first_outside is None and not (mod == "data.fmp_client"):
                first_outside = label
            if mod and not _is_plumbing(mod):
                return label[:200]
            frame = frame.f_back
    except Exception:  # noqa: BLE001 - attribution is best effort
        pass
    finally:
        del frame
    override = getattr(_ATTRIBUTION, "label", None)
    if override:
        return str(override)[:200]
    return first_outside[:200] if first_outside else None


def _ledger_started(conn: sqlite3.Connection) -> Optional[float]:
    row = conn.execute("SELECT value FROM meta WHERE key='ledger_started'").fetchone()
    try:
        return float(row[0]) if row else None
    except (TypeError, ValueError):
        return None


def _log_rate_limited(key: str, level: int, msg: str, *args: Any, every: float = 300.0) -> None:
    now = time.monotonic()
    with _proc_lock:
        last = _PROC.get(key)
        if last is not None and now - last < every:
            return
        _PROC[key] = now
    logger.log(level, msg, *args)


def _elapsed_ms(value: Any) -> Optional[float]:
    """``value`` rounded to 0.1 ms when it is a finite, non-negative number;
    otherwise None (unmeasured stays NULL). Never raises."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return round(f, 1)


def _short(value: Any, limit: int) -> Optional[str]:
    """A bounded text value for an attribution column (None when blank)."""
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def record(path: str, *, nbytes: Optional[int], content_length: Optional[int] = None,
           status: Optional[int] = None, kind: Optional[str] = None, job: Optional["Job"] = None,
           symbol: Optional[str] = None, from_date: Optional[str] = None, to_date: Optional[str] = None,
           caller: Optional[str] = None, elapsed_ms: Optional[float] = None) -> None:
    """Write one ledger row for one FMP response (or transport error). Never
    raises; a row that cannot be written within the busy timeout is dropped and
    logged (rate-limited). A job's in-process byte count is updated first, so a
    dropped row never lets a job overrun its reservation.

    ``symbol`` / ``from_date`` / ``to_date`` are the request's own parameters
    and ``caller`` the code site that asked (:func:`caller_label`); all are
    optional and nullable (FMP PR 4: a top-up and a wide pull are told apart by
    their window). ``elapsed_ms`` is the HTTP round trip; anything not finite and
    non-negative is stored as NULL, never a guess (CONSTRAINT #4)."""
    if job is not None:
        job._add(nbytes)
    if not meter_enabled():
        return
    try:
        with contextlib.closing(_connect()) as conn:
            conn.execute(
                "INSERT INTO requests(ts, pid, label, job_id, path, bytes, content_length, status, kind, "
                "symbol, from_date, to_date, caller, elapsed_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_clock(), os.getpid(), process_label(), job.job_id if (job is not None and job.metered) else None,
                 str(path), nbytes, content_length, status, kind,
                 _short(symbol, 64), _short(from_date, 32), _short(to_date, 32), _short(caller, 200),
                 _elapsed_ms(elapsed_ms)),
            )
    except Exception as exc:  # noqa: BLE001 -- the ledger must never block or break a fetch
        _log_rate_limited("log:record_failed", logging.WARNING,
                          "FMP usage ledger row dropped (%s: %s); usage is under-counted by this row.",
                          type(exc).__name__, exc)
        return
    _maybe_housekeep()


def response_size(resp: Any) -> Tuple[Optional[int], Optional[int]]:
    """``(len(resp.content), Content-Length)`` of a ``requests`` response; None
    for either when it is not a real number (never a guess)."""
    nbytes: Optional[int] = None
    clen: Optional[int] = None
    try:
        content = getattr(resp, "content", None)
        if isinstance(content, (bytes, bytearray)):
            nbytes = len(content)
    except Exception:  # noqa: BLE001
        nbytes = None
    try:
        raw = resp.headers.get("Content-Length")
        if isinstance(raw, (str, bytes, int)) and str(raw).strip().isdigit():
            clen = int(raw)
    except Exception:  # noqa: BLE001
        clen = None
    return nbytes, clen


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------
def _et(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, ET)


def _active_hours(start: float, end: float) -> float:
    """Hours of ``(start, end]`` inside the daemon's active window
    (04:00-20:00 ET, Monday-Friday). DST-correct: each ET day is walked."""
    if end <= start:
        return 0.0
    total = 0.0
    day = _et(start).date()
    last = _et(end).date()
    while day <= last:
        if day.weekday() < 5:
            lo = datetime(day.year, day.month, day.day, DAYTIME_START_HOUR_ET, tzinfo=ET).timestamp()
            hi = datetime(day.year, day.month, day.day, DAYTIME_END_HOUR_ET, tzinfo=ET).timestamp()
            total += max(0.0, min(hi, end) - max(lo, start))
        day += timedelta(days=1)
    return total / 3600.0


def _et_day_start(ts: float) -> float:
    d = _et(ts)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _bulk_day_start(ts: float) -> float:
    shifted = _et(ts) - timedelta(hours=BULK_DAY_ROLLOVER_HOUR_ET)
    return datetime(shifted.year, shifted.month, shifted.day, BULK_DAY_ROLLOVER_HOUR_ET, tzinfo=ET).timestamp()


def is_daytime(ts: Optional[float] = None) -> bool:
    """True 04:00 <= t < 20:00 ET Monday-Friday: no bulk jobs unless forced."""
    d = _et(_clock() if ts is None else ts)
    return d.weekday() < 5 and DAYTIME_START_HOUR_ET <= d.hour < DAYTIME_END_HOUR_ET


def _aware(value: Any) -> Optional[datetime]:
    """A tz-aware datetime from a datetime or ISO string; naive means US/Eastern."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.strip())
    if not isinstance(value, datetime):
        raise TypeError(f"not a datetime: {value!r}")
    return value.replace(tzinfo=ET) if value.tzinfo is None else value


def _iso(ts: Optional[float]) -> Optional[str]:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _mb(n: Optional[float]) -> Optional[float]:
    return None if n is None else round(float(n) / MB, 3)


# ---------------------------------------------------------------------------
# Plan limit and boost
# ---------------------------------------------------------------------------
def _plan_settings() -> Tuple[float, float, Optional[datetime]]:
    s = _settings()
    base = float(getattr(s, "FMP_PLAN_30D_LIMIT_MB", 20000) or 0)
    boost = float(getattr(s, "FMP_PLAN_BOOST_MB", 0) or 0)
    until = _aware(getattr(s, "FMP_PLAN_BOOST_UNTIL", None))
    return base, boost, until


def limit_mb(at: Optional[datetime] = None) -> float:
    """The plan limit in force at ``at`` (default now), in MB: the base plan,
    plus the boost while ``at`` is before ``FMP_PLAN_BOOST_UNTIL``. A pure
    function of the settings and the time: nobody flips anything back when the
    boost ends."""
    base, boost, until = _plan_settings()
    at_dt = _aware(at) if at is not None else datetime.fromtimestamp(_clock(), timezone.utc)
    if boost > 0 and until is not None and at_dt < until:
        return base + boost
    return base


# ---------------------------------------------------------------------------
# Anchor
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Anchor:
    mb: float
    as_of: float  # epoch seconds
    recorded: float
    note: str
    measured_by: str

    def as_dict(self) -> Dict[str, Any]:
        return {"mb": self.mb, "as_of": _iso(self.as_of), "recorded": _iso(self.recorded),
                "note": self.note, "measured_by": self.measured_by}


def _current_anchor(conn: sqlite3.Connection) -> Optional[Anchor]:
    row = conn.execute(
        "SELECT mb, as_of, recorded, note, measured_by FROM anchors ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    return Anchor(float(row[0]), float(row[1]), float(row[2]), str(row[3] or ""), str(row[4] or ""))


def _sum(conn: sqlite3.Connection, where: str, params: Sequence[Any]) -> int:
    row = conn.execute(f"SELECT COALESCE(SUM(bytes), 0) FROM requests WHERE {where}", tuple(params)).fetchone()  # nosec B608 - fixed clauses only
    return int(row[0] or 0)


def record_anchor(mb: float, as_of: Union[datetime, str], note: str = "",
                  measured_by: str = "fmp_dashboard") -> Dict[str, Any]:
    """Store an FMP-dashboard reading. It replaces the previous anchor; the
    result carries the calibration check (dashboard delta vs ledger delta
    between the two readings). Raises ValueError on a bad value."""
    mb_f = float(mb)
    if not math.isfinite(mb_f) or mb_f < 0:
        raise ValueError(f"--mb must be a finite, non-negative number (got {mb!r})")
    as_of_dt = _aware(as_of)
    if as_of_dt is None:
        raise ValueError("--as-of is required")
    as_of_ts = as_of_dt.timestamp()
    now = _clock()
    if as_of_ts > now + 300:
        raise ValueError(f"--as-of {as_of_dt.isoformat()} is in the future")
    with contextlib.closing(_connect(ADMISSION_BUSY_TIMEOUT_SECONDS)) as conn:
        prev = _current_anchor(conn)
        conn.execute("INSERT INTO anchors(recorded, as_of, mb, note, measured_by) VALUES (?, ?, ?, ?, ?)",
                     (now, as_of_ts, mb_f, str(note or ""), str(measured_by)))
        out: Dict[str, Any] = {"anchor": Anchor(mb_f, as_of_ts, now, str(note or ""), measured_by).as_dict(),
                               "previous": prev.as_dict() if prev else None}
        if prev is not None:
            lo, hi = sorted((prev.as_of, as_of_ts))
            ledger_delta = _sum(conn, "ts > ? AND ts <= ?", (lo, hi))
            out["delta_dashboard_mb"] = round(mb_f - prev.mb, 3)
            out["delta_ledger_mb"] = _mb(ledger_delta)
            out["calibration_note"] = (
                "The dashboard is a rolling 30-day window: bytes that aged out between the two readings "
                "lower its delta, so the two deltas agree only roughly; a dashboard delta far ABOVE the "
                "ledger delta means spend the ledger cannot see (connector, cloud, other machines).")
    return out


# ---------------------------------------------------------------------------
# Jobs: reservations and their locks
# ---------------------------------------------------------------------------
def _lock_path(job_id: str) -> Path:
    return jobs_dir() / f"{job_id}.lock"


def _job_lock_is_free(job_id: str) -> bool:
    """True when no live process holds the job's lock (it died or closed)."""
    if fcntl is None:  # pragma: no cover - cannot tell: keep the reservation
        return False
    try:
        fd = os.open(str(_lock_path(job_id)), os.O_RDWR)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def _job_settled(conn: sqlite3.Connection, job_id: str) -> int:
    return _sum(conn, "job_id = ?", (job_id,))


def _live_jobs(conn: sqlite3.Connection, now: float) -> List[Dict[str, Any]]:
    """Open jobs, after releasing any whose lock is free (a killed job's
    unused reservation never blocks the day or the week)."""
    out: List[Dict[str, Any]] = []
    rows = conn.execute(
        "SELECT job_id, name, label, pid, created, reserved_bytes, requested, admitted, forced "
        "FROM jobs WHERE closed IS NULL").fetchall()
    for job_id, name, label, pid, created, reserved, requested, admitted, forced in rows:
        settled = _job_settled(conn, job_id)
        if _job_lock_is_free(job_id):
            conn.execute("UPDATE jobs SET closed = ?, settled_bytes = ? WHERE job_id = ? AND closed IS NULL",
                         (now, settled, job_id))
            logger.info("FMP job %s (%s, pid %s) is gone; its reservation is released at %.1f MB settled.",
                        job_id, name, pid, settled / MB)
            continue
        out.append({"job_id": job_id, "name": name, "label": label, "pid": pid, "created": _iso(created),
                    "reserved_bytes": int(reserved or 0), "settled_bytes": settled,
                    "unreleased_bytes": max(0, int(reserved or 0) - settled),
                    "requested": requested, "admitted": admitted, "forced": bool(forced)})
    return out


# ---------------------------------------------------------------------------
# Usage snapshot
# ---------------------------------------------------------------------------
@dataclass
class UsageSnapshot:
    """Everything admission and the status surfaces need, in bytes. ``None``
    means unknown (never 0); ``*_reason`` says why."""

    now: float
    base_mb: float
    boost_mb: float
    boost_until: Optional[float]
    limit_mb: float
    anchor: Optional[Anchor] = None
    anchor_active: bool = False
    ledger_started: Optional[float] = None
    ledger_covered_days: Optional[float] = None
    ledger_window_bytes: int = 0
    unreleased_bytes: int = 0
    used_bytes: Optional[int] = None
    used_reason: Optional[str] = None
    pre_ledger_used_estimate_bytes: Optional[float] = None
    non_job_daily_bytes: Optional[float] = None
    rate_reason: Optional[str] = None
    headroom_bytes: Optional[float] = None
    boost_active: bool = False
    projected_at_until_bytes: Optional[float] = None
    projection: Dict[str, Any] = field(default_factory=dict)
    headroom_boost_bytes: Optional[float] = None
    job_bytes_today: int = 0
    job_bytes_7d: int = 0
    daily_budget_bytes: float = 0.0
    weekly_budget_bytes: float = 0.0
    quota_stop_until: Optional[float] = None
    live_jobs: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def daily_remaining_bytes(self) -> float:
        return self.daily_budget_bytes - self.job_bytes_today

    @property
    def weekly_remaining_bytes(self) -> float:
        return self.weekly_budget_bytes - self.job_bytes_7d

    @property
    def quota_stop_active(self) -> bool:
        return self.quota_stop_until is not None and self.now < self.quota_stop_until

    def admissible_bytes(self) -> Tuple[Optional[float], Optional[str]]:
        """The most a new job may reserve now, or (None, why not)."""
        if self.quota_stop_active:
            return None, (f"FMP answered with a usage-limit refusal; new jobs are stopped until "
                          f"{_iso(self.quota_stop_until)}")
        if self.used_bytes is None:
            return None, f"30-day usage unknown: {self.used_reason}"
        if self.headroom_bytes is None:
            return None, f"non-job rate unknown: {self.rate_reason}"
        terms = [self.headroom_bytes, self.daily_remaining_bytes, self.weekly_remaining_bytes]
        if self.boost_active:
            if self.headroom_boost_bytes is None:
                return None, "the window at the boost's end could not be projected"
            terms.append(self.headroom_boost_bytes)
        return min(terms), None

    def as_dict(self) -> Dict[str, Any]:
        days_left = (None if self.boost_until is None
                     else round(max(0.0, (self.boost_until - self.now) / 86400.0), 2))
        admissible, why = self.admissible_bytes()
        return {
            "generated_at": _iso(self.now),
            "upper_bound_note": ("Usage is an upper bound of what this machine knows: the ledger cannot see the "
                                 "FMP MCP connector, cloud sessions, other machines or the nightly network "
                                 "tests. Re-anchor from the FMP dashboard to correct it."),
            "plan": {"base_mb": self.base_mb, "boost_mb": self.boost_mb, "boost_until": _iso(self.boost_until),
                     "boost_active": self.boost_active, "boost_days_left": days_left,
                     "limit_in_force_mb": self.limit_mb},
            "anchor": self.anchor.as_dict() if self.anchor else None,
            "anchor_active": self.anchor_active,
            "anchor_age_days": (None if self.anchor is None
                                else round((self.now - self.anchor.as_of) / 86400.0, 2)),
            "ledger_started": _iso(self.ledger_started),
            "ledger_covered_days": (None if self.ledger_covered_days is None
                                    else round(self.ledger_covered_days, 2)),
            "used_mb": _mb(self.used_bytes),
            "used_reason": self.used_reason,
            "pre_ledger_used_estimate_mb": _mb(self.pre_ledger_used_estimate_bytes),
            "used_share_of_limit": (None if self.used_bytes is None or self.limit_mb <= 0
                                    else round(self.used_bytes / (self.limit_mb * MB), 4)),
            "ledger_window_mb": _mb(self.ledger_window_bytes),
            "unreleased_reservations_mb": _mb(self.unreleased_bytes),
            "non_job_daily_mb": _mb(self.non_job_daily_bytes),
            "rate_reason": self.rate_reason,
            "headroom_mb": _mb(self.headroom_bytes),
            "projected_at_boost_end_mb": _mb(self.projected_at_until_bytes),
            "projection": {k: (_mb(v) if k.endswith("_bytes") else v) for k, v in self.projection.items()},
            "headroom_boost_mb": _mb(self.headroom_boost_bytes),
            "bulk_today_mb": _mb(self.job_bytes_today),
            "bulk_daily_budget_mb": _mb(self.daily_budget_bytes),
            "bulk_7d_mb": _mb(self.job_bytes_7d),
            "bulk_weekly_budget_mb": _mb(self.weekly_budget_bytes),
            "quota_stop_until": _iso(self.quota_stop_until) if self.quota_stop_active else None,
            "admissible_mb": _mb(admissible),
            "admissible_reason": why,
            "daytime_now": is_daytime(self.now),
            "live_jobs": self.live_jobs,
        }


def _snapshot(conn: sqlite3.Connection, now: float) -> UsageSnapshot:
    s = _settings()
    base, boost, until_dt = _plan_settings()
    until = until_dt.timestamp() if until_dt is not None else None
    snap = UsageSnapshot(now=now, base_mb=base, boost_mb=boost, boost_until=until,
                         limit_mb=limit_mb(datetime.fromtimestamp(now, timezone.utc)))
    snap.daily_budget_bytes = float(getattr(s, "FMP_BULK_DAILY_BUDGET_MB", 1500) or 0) * MB
    snap.weekly_budget_bytes = float(getattr(s, "FMP_BULK_WEEKLY_BUDGET_MB", 4000) or 0) * MB
    snap.live_jobs = _live_jobs(conn, now)
    snap.unreleased_bytes = sum(j["unreleased_bytes"] for j in snap.live_jobs)

    started = _ledger_started(conn)
    snap.ledger_started = started
    covered = None if started is None else max(0.0, (now - started) / 86400.0)
    snap.ledger_covered_days = covered

    # 30-day usage: the anchor in full while it is in force, plus the ledger after it.
    window_start = now - USAGE_WINDOW_DAYS * 86400.0
    anchor = _current_anchor(conn)
    snap.anchor = anchor
    snap.anchor_active = bool(anchor is not None and anchor.as_of <= now
                              and now < anchor.as_of + ANCHOR_LIFETIME_DAYS * 86400.0)
    if snap.anchor_active and anchor is not None:
        snap.ledger_window_bytes = _sum(conn, "ts > ?", (max(anchor.as_of, window_start),))
        snap.used_bytes = int(anchor.mb * MB) + snap.ledger_window_bytes + snap.unreleased_bytes
    elif covered is not None and covered >= USAGE_WINDOW_DAYS:
        snap.ledger_window_bytes = _sum(conn, "ts > ?", (window_start,))
        snap.used_bytes = snap.ledger_window_bytes + snap.unreleased_bytes
    else:
        snap.used_reason = (
            ("no anchor recorded" if anchor is None else
             f"the anchor of {_iso(anchor.as_of)} expired after {ANCHOR_LIFETIME_DAYS} days")
            + f" and the ledger covers {0.0 if covered is None else round(covered, 2)} of the "
              f"{USAGE_WINDOW_DAYS} days it needs (python -m data.fmp_usage anchor ...)")

    # Non-job daily rate over the trailing week (or the shorter span the ledger covers).
    if covered is None or covered < MIN_RATE_COVERAGE_DAYS:
        snap.rate_reason = (f"the ledger covers {0.0 if covered is None else round(covered, 2)} days; "
                            f"at least {MIN_RATE_COVERAGE_DAYS:g} day is needed to estimate the non-job rate")
    elif covered < 1.0 and started is not None:
        active = _active_hours(started, now)
        if active < MIN_ACTIVE_RATE_HOURS:
            snap.rate_reason = (f"the ledger covers {active:.1f} of the daemon's active hours (04:00-20:00 ET "
                                f"weekdays); at least {MIN_ACTIVE_RATE_HOURS:g} are needed to estimate the "
                                "non-job rate")
        else:
            non_job = _sum(conn, "job_id IS NULL AND ts > ?", (started,))
            # ESTIMATE: scaled from the active hours seen to the daemon's 16 a day.
            snap.non_job_daily_bytes = non_job / active * DAEMON_ACTIVE_HOURS_PER_DAY
    else:
        span = min(float(NON_JOB_AVERAGE_DAYS), covered)
        non_job = _sum(conn, "job_id IS NULL AND ts > ?", (now - span * 86400.0,))
        snap.non_job_daily_bytes = non_job / span
    # ESTIMATE: an anchor taken before the ledger started leaves (as_of, start]
    # unmetered; it is filled at the non-job rate (no bulk job ran unmetered).
    # Unknown rate with such a gap leaves usage unknown (jobs refused).
    if (snap.used_bytes is not None and snap.anchor_active and anchor is not None
            and started is not None and started > anchor.as_of):
        if snap.non_job_daily_bytes is None:
            snap.used_bytes = None
            snap.used_reason = ("the ledger started after the anchor and the non-job rate needed to fill "
                                "that gap is unknown; re-anchor after the ledger started")
        else:
            snap.pre_ledger_used_estimate_bytes = snap.non_job_daily_bytes * (started - anchor.as_of) / 86400.0
            snap.used_bytes += int(snap.pre_ledger_used_estimate_bytes)
    if snap.used_bytes is not None and snap.non_job_daily_bytes is not None:
        snap.headroom_bytes = (HEADROOM_FACTOR * snap.limit_mb * MB - snap.used_bytes
                               - FMP_WINDOW_DAYS * snap.non_job_daily_bytes)

    # While a boost is active: what will FMP's window hold on the day it ends?
    snap.boost_active = bool(boost > 0 and until is not None and now < until)
    if snap.boost_active and until is not None and snap.non_job_daily_bytes is not None:
        rate = snap.non_job_daily_bytes
        cut = until - FMP_WINDOW_DAYS * 86400.0
        ledger_after = _sum(conn, "ts > ?", (cut,))
        future = rate * max(0.0, until - now) / 86400.0
        # ESTIMATE: before the ledger started there is no row, so the part of
        # (until - 30d, ledger start] is filled at the non-job rate. No bulk job
        # ran in that span (the lab and refresh_validations were held while 2a
        # was built), so the non-job rate is the right one; it is still an
        # estimate, not a measurement.
        gap = rate * max(0.0, (started - cut)) / 86400.0 if started is not None and started > cut else 0.0
        # The anchor counts only if part of it can still be inside the window at
        # `until` AND the ledger does not already cover that window's start: a
        # dashboard reading covers (as_of - 30d, as_of], and once the ledger runs
        # from before `cut`, every byte of it still in the window at `until` is
        # already a ledger row (batch review 2026-12-01; otherwise each weekly
        # re-anchor in December would refuse every job until the boost ended).
        # When it is counted, it is counted in full, never split by day
        # (CONSTRAINT #4).
        anchor_included = bool(anchor is not None
                               and anchor.as_of + FMP_WINDOW_DAYS * 86400.0 > until
                               and (started is None or started > cut))
        anchor_bytes = int(anchor.mb * MB) if (anchor_included and anchor is not None) else 0
        projected = ledger_after + snap.unreleased_bytes + future + gap + anchor_bytes
        snap.projected_at_until_bytes = projected
        snap.projection = {"ledger_after_window_start_bytes": ledger_after,
                           "unreleased_bytes": snap.unreleased_bytes,
                           "future_non_job_bytes": future, "pre_ledger_gap_estimate_bytes": gap,
                           "anchor_bytes": anchor_bytes, "anchor_included": anchor_included,
                           "window_start_at_boost_end": _iso(cut)}
        snap.headroom_boost_bytes = HEADROOM_FACTOR * base * MB - projected

    # Bulk budgets: settled job bytes plus live reservations' unreleased part.
    snap.job_bytes_today = (_sum(conn, "job_id IS NOT NULL AND ts >= ?", (_bulk_day_start(now),))
                            + snap.unreleased_bytes)
    snap.job_bytes_7d = (_sum(conn, "job_id IS NOT NULL AND ts >= ?", (now - 7 * 86400.0,))
                         + snap.unreleased_bytes)

    row = conn.execute("SELECT MAX(ts) FROM requests WHERE kind = 'http_quota'").fetchone()
    if row and row[0] is not None:
        snap.quota_stop_until = float(row[0]) + float(getattr(s, "FMP_COOLDOWN_SECONDS", 300.0) or 0.0)
    return snap


def usage_snapshot() -> UsageSnapshot:
    """The current snapshot (read path; releases dead jobs' reservations).
    Raises when the ledger cannot be opened."""
    with contextlib.closing(_connect(ADMISSION_BUSY_TIMEOUT_SECONDS)) as conn:
        return _snapshot(conn, _clock())


def usage_report() -> Dict[str, Any]:
    """JSON-safe status for ``data_health`` and the CLI. Never raises."""
    if not meter_enabled():
        return {"status": "unknown", "reason": "FMP_USAGE_METER_ENABLED is off: nothing is metered"}
    try:
        if not ledger_path().exists():  # a read surface never creates the ledger
            return {"status": "unknown", "reason": f"no ledger yet at {ledger_path()}"}
        out = usage_snapshot().as_dict()
        out["status"] = "ok"
        return out
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        return {"status": "unknown", "reason": f"ledger unreadable ({type(exc).__name__}: {exc})"}


# ---------------------------------------------------------------------------
# Request-path checks
# ---------------------------------------------------------------------------
def _alert(key: str, level: str, message: str) -> None:
    """At most once per ET day per key, across processes (patched in tests)."""
    try:
        from observability.daily_alert_guard import send_once_per_day

        send_once_per_day(key, level, message)
    except Exception as exc:  # noqa: BLE001 -- alerting is best-effort
        logger.debug("FMP usage alert %s not sent: %s", key, exc)


def local_cap_refusal(path: str) -> Optional[str]:
    """Why an EOD request OUTSIDE a job must be refused (the runaway cap), or
    None. Fails OPEN with one ERROR line when the ledger cannot be read: the
    daemon's bars must not stop because the meter broke. Never raises."""
    if not str(path).startswith(EOD_PATH_PREFIX) or not meter_enabled():
        return None
    label = process_label()
    now = _clock()
    try:
        with contextlib.closing(_connect()) as conn:
            used = _sum(conn, "label = ? AND job_id IS NULL AND ts >= ? AND path LIKE ?",
                        (label, _et_day_start(now), EOD_PATH_PREFIX + "%"))
    except Exception as exc:  # noqa: BLE001
        with _proc_lock:
            first = not _PROC.get("log:cap_unreadable")
            _PROC["log:cap_unreadable"] = True
        if first:
            logger.error("FMP usage ledger unreadable (%s: %s); the %d MB/day EOD runaway cap is NOT "
                         "enforced until it can be read again (fail open).",
                         type(exc).__name__, exc, EOD_RUNAWAY_CAP_MB)
        return None
    with _proc_lock:
        _PROC.pop("log:cap_unreadable", None)
    if used < EOD_RUNAWAY_CAP_MB * MB:
        return None
    msg = (f"FMP EOD runaway cap: '{label}' has pulled {used / MB:.0f} MB of daily bars outside an admitted "
           f"job today (ET), at or over the {EOD_RUNAWAY_CAP_MB} MB cap; further EOD requests from it are "
           "refused until the next ET day. Bulk history belongs in an admitted job.")
    day = _et(now).date().isoformat()
    with _proc_lock:
        first = _PROC.get("log:cap_hit") != day
        _PROC["log:cap_hit"] = day
    if first:
        # One alert per label per ET day: once per process here, and the
        # daily guard file dedups across processes sharing the label.
        logger.error(msg)
        _alert(f"fmp_local_cap:{label}", "WARNING", msg)
    return msg


def _quota_stop_state() -> Tuple[bool, bool]:
    """``(active, readable)`` of the shared quota stop. Never raises."""
    if not meter_enabled():
        return False, True
    try:
        with contextlib.closing(_connect()) as conn:
            row = conn.execute("SELECT MAX(ts) FROM requests WHERE kind = 'http_quota'").fetchone()
        if not row or row[0] is None:
            return False, True
        cooldown = float(getattr(_settings(), "FMP_COOLDOWN_SECONDS", 300.0) or 0.0)
        return _clock() < float(row[0]) + cooldown, True
    except Exception:  # noqa: BLE001
        return False, False


def quota_stop_active() -> bool:
    """True while a recent FMP usage-limit refusal stops new jobs and job
    requests (``FMP_COOLDOWN_SECONDS``). False when unreadable (callers that
    must fail closed use :func:`_quota_stop_state`). Never raises."""
    return _quota_stop_state()[0]


def job_request_refusal(job: "Job") -> Optional[str]:
    """Why a request inside ``job`` must not be issued, or None. Never raises."""
    try:
        return job.request_refusal()
    except Exception as exc:  # noqa: BLE001
        return f"job state unreadable ({type(exc).__name__})"


# ---------------------------------------------------------------------------
# Housekeeping: prune and alerts
# ---------------------------------------------------------------------------
def _maybe_housekeep() -> None:
    now_m = time.monotonic()
    with _proc_lock:
        last = _PROC.get("housekeep_at")
        if last is not None and now_m - last < HOUSEKEEPING_INTERVAL_SECONDS:
            return
        _PROC["housekeep_at"] = now_m

    def _run() -> None:
        try:
            housekeep()
        except Exception as exc:  # noqa: BLE001
            logger.debug("FMP usage housekeeping skipped: %s", exc)

    # Off the request path (batch review 2026-12-01): the prune, the snapshot
    # and a possible alert push must not delay the FMP response that triggered
    # them. One run per process per interval, as before.
    try:
        threading.Thread(target=_run, name="fmp-usage-housekeep", daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        logger.debug("FMP usage housekeeping thread not started: %s", exc)


def housekeep() -> List[str]:
    """Prune old rows (once per ET day per process) and raise the usage,
    anchor and boost alerts (each once per ET day). Returns the alert keys
    raised. Raises when the ledger cannot be opened."""
    now = _clock()
    raised: List[str] = []
    with contextlib.closing(_connect()) as conn:
        day = _et(now).date().isoformat()
        with _proc_lock:
            prune = _PROC.get("pruned_day") != day
            _PROC["pruned_day"] = day
        if prune:
            cutoff = now - PRUNE_DAYS * 86400.0
            conn.execute("DELETE FROM requests WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM jobs WHERE closed IS NOT NULL AND closed < ?", (cutoff,))
        snap = _snapshot(conn, now)
    if snap.used_bytes is not None and snap.limit_mb > 0:
        share = snap.used_bytes / (snap.limit_mb * MB)
        crossed = [t for t in ALERT_THRESHOLDS if share >= t]
        if crossed:
            t = max(crossed)
            key = f"fmp_usage_{int(round(t * 100))}pct"
            _alert(key, "CRITICAL" if t >= 0.95 else "WARNING",
                   f"FMP 30-day data usage is at least {share:.0%} of the {snap.limit_mb:.0f} MB limit in force "
                   f"({snap.used_bytes / MB:.0f} MB, an upper bound from the anchor plus this machine's ledger).")
            raised.append(key)
    if snap.anchor is None or (now - snap.anchor.as_of) > ANCHOR_STALE_ALERT_DAYS * 86400.0:
        age = "none recorded" if snap.anchor is None else f"{(now - snap.anchor.as_of) / 86400.0:.0f} days old"
        _alert("fmp_usage_anchor_stale", "WARNING",
               f"FMP usage anchor is {age}: re-anchor from the FMP dashboard "
               "(python -m data.fmp_usage anchor --mb <MB> --as-of <ISO time>).")
        raised.append("fmp_usage_anchor_stale")
    if snap.boost_active and snap.boost_until is not None and \
            snap.boost_until - now <= BOOST_END_ALERT_DAYS * 86400.0:
        _alert("fmp_usage_boost_ending", "WARNING",
               f"FMP plan boost of {snap.boost_mb:.0f} MB ends {_iso(snap.boost_until)}; the limit then drops "
               f"to the base {snap.base_mb:.0f} MB on its own. Projected window at that time: "
               f"{(snap.projected_at_until_bytes or 0) / MB:.0f} MB.")
        raised.append("fmp_usage_boost_ending")
    return raised


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------
class NotAdmitted(RuntimeError):
    """A bulk job was refused (or admitted for only part of its list) before
    any request. ``exit_code`` is :data:`EXIT_NOT_ADMITTED`."""

    exit_code = EXIT_NOT_ADMITTED

    def __init__(self, job: "Job") -> None:
        super().__init__(job.describe())
        self.job = job


class Job:
    """An admitted (or refused) bulk job. Pass it as ``job=`` to
    ``fmp_client.historical_eod*``; close it (or use ``with``) when done."""

    def __init__(self, *, job_id: str, name: str, requested: List[str], admitted: List[str],
                 estimate_bytes: int, allowance_bytes: int, reserved_bytes: int,
                 reason: Optional[str], metered: bool, forced: bool,
                 snapshot: Optional[UsageSnapshot] = None) -> None:
        self.job_id = job_id
        self.name = name
        self.requested = list(requested)
        self.admitted = list(admitted)
        self.estimate_bytes = int(estimate_bytes)
        self.allowance_bytes = int(allowance_bytes)
        self.reserved_bytes = int(reserved_bytes)
        self.reason = reason
        self.metered = metered
        self.forced = forced
        self.snapshot = snapshot
        self._lock = threading.Lock()
        self._used = 0
        self._lock_fd: Optional[int] = None
        self._closed = False

    # -- state -----------------------------------------------------------
    @property
    def complete(self) -> bool:
        """True when every requested symbol was admitted."""
        return len(self.admitted) == len(self.requested)

    @property
    def refused(self) -> bool:
        return bool(self.requested) and not self.admitted

    @property
    def used_bytes(self) -> int:
        with self._lock:
            return self._used

    @property
    def closed(self) -> bool:
        return self._closed

    def _add(self, nbytes: Optional[int]) -> None:
        if nbytes:
            with self._lock:
                self._used += int(nbytes)

    def request_refusal(self) -> Optional[str]:
        if not self.metered:
            return None
        if self._closed or not self.admitted:
            return f"FMP job {self.job_id} ({self.name}) is closed or was not admitted"
        if self.used_bytes >= self.reserved_bytes:
            return (f"FMP job {self.job_id} ({self.name}) has used its {self.reserved_bytes / MB:.1f} MB "
                    "reservation")
        active, readable = _quota_stop_state()
        if not readable:
            # Bulk work fails closed (only the daemon's non-job path fails open).
            return "the FMP usage ledger could not be read to check the shared quota stop"
        if active:
            return "FMP answered with a usage-limit refusal recently; job requests are stopped"
        return None

    def require_complete(self) -> "Job":
        """Return self when the whole list was admitted; else close and raise
        :class:`NotAdmitted` (a partial prefix is not used by the 2a callers)."""
        if not self.complete:
            self.close()
            raise NotAdmitted(self)
        return self

    # -- lifecycle -------------------------------------------------------
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self.metered or self._lock_fd is None:
            return
        try:
            with contextlib.closing(_connect(ADMISSION_BUSY_TIMEOUT_SECONDS)) as conn:
                settled = _job_settled(conn, self.job_id)
                missing = self.used_bytes - settled
                if missing > 0:
                    # Rows record() could not write (busy ledger) would vanish from
                    # every usage sum once the reservation closes: book them as one
                    # reconciliation row (batch review 2026-12-01).
                    conn.execute(
                        "INSERT INTO requests(ts, pid, label, job_id, path, bytes, content_length, status, kind) "
                        "VALUES (?, ?, ?, ?, 'job-reconcile', ?, NULL, NULL, 'reconcile')",
                        (_clock(), os.getpid(), process_label(), self.job_id, int(missing)))
                    logger.warning("FMP job %s: %.1f MB of dropped ledger rows booked at close.",
                                   self.job_id, missing / MB)
                    settled += int(missing)
                conn.execute("UPDATE jobs SET closed = ?, settled_bytes = ? WHERE job_id = ? AND closed IS NULL",
                             (_clock(), settled, self.job_id))
                with contextlib.suppress(Exception):
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            logger.info("FMP job %s (%s) closed: %.1f MB used of %.1f MB reserved.",
                        self.job_id, self.name, settled / MB, self.reserved_bytes / MB)
        except Exception as exc:  # noqa: BLE001 -- the lock release below still frees the reservation
            logger.warning("FMP job %s close could not be recorded (%s); its free lock releases it.",
                           self.job_id, exc)
        finally:
            fd, self._lock_fd = self._lock_fd, None
            with contextlib.suppress(Exception):
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(Exception):
                os.close(fd)
            with contextlib.suppress(Exception):
                _lock_path(self.job_id).unlink()

    def __enter__(self) -> "Job":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- reporting -------------------------------------------------------
    def describe(self) -> str:
        """The line every job prints before it starts: what was reserved and
        what budget remains."""
        n, k = len(self.requested), len(self.admitted)
        if not self.metered:
            return (f"FMP job '{self.name}': {k}/{n} symbols, NOT metered (FMP_USAGE_METER_ENABLED is off); "
                    "no reservation and no budget check.")
        head = (f"FMP job '{self.name}' {self.job_id}: admitted {k}/{n} symbols"
                + (f", reserved {self.reserved_bytes / MB:.1f} MB (estimate {self.estimate_bytes / MB:.1f} MB "
                   f"+ allowance {self.allowance_bytes / MB:.1f} MB)" if k else "")
                + (" [daytime, forced]" if self.forced else ""))
        if self.reason:
            head += f". {'Refused' if not k else 'Partial'}: {self.reason}"
        s = self.snapshot
        if s is None:
            return head + "."
        reserved = self.reserved_bytes if k else 0
        parts = [f"limit in force {s.limit_mb:.0f} MB (base {s.base_mb:.0f}"
                 + (f" + boost {s.boost_mb:.0f} until {_iso(s.boost_until)}" if s.boost_active else "") + ")"]
        if s.used_bytes is not None:
            parts.append(f"30-day used <= {s.used_bytes / MB:.0f} MB before this job")
        if s.headroom_bytes is not None:
            parts.append(f"headroom left {(s.headroom_bytes - reserved) / MB:.0f} MB")
        if s.boost_active and s.headroom_boost_bytes is not None:
            parts.append(f"left under the base plan at the boost's end {(s.headroom_boost_bytes - reserved) / MB:.0f} MB")
        parts.append(f"bulk today {(s.job_bytes_today + reserved) / MB:.0f}/{s.daily_budget_bytes / MB:.0f} MB")
        parts.append(f"bulk 7d {(s.job_bytes_7d + reserved) / MB:.0f}/{s.weekly_budget_bytes / MB:.0f} MB")
        return head + ". Budget: " + "; ".join(parts) + "."

    def as_dict(self) -> Dict[str, Any]:
        return {"job_id": self.job_id, "name": self.name, "requested": len(self.requested),
                "admitted": len(self.admitted), "complete": self.complete, "reserved_mb": _mb(self.reserved_bytes),
                "estimate_mb": _mb(self.estimate_bytes), "reason": self.reason, "metered": self.metered,
                "forced": self.forced}


def estimate_eod_bytes(start: Union[str, date], end: Union[str, date], *, variants: int = 1) -> int:
    """Budget estimate for one symbol's daily bars over ``[start, end]``:
    trading rows x 140 B x ``variants`` (plan §4.3)."""
    s = date.fromisoformat(str(start)[:10]) if not isinstance(start, date) else start
    e = date.fromisoformat(str(end)[:10]) if not isinstance(end, date) else end
    days = max(0, (e - s).days) + 1
    rows = math.ceil(days * TRADING_DAYS_PER_CALENDAR_DAY) + 1
    return int(rows * BYTES_PER_BAR_ROW * max(1, int(variants)))


def _normalize_estimates(per_symbol_estimates: Union[Mapping[str, Any], Iterable[Tuple[str, Any]]]
                         ) -> List[Tuple[str, int]]:
    items = per_symbol_estimates.items() if isinstance(per_symbol_estimates, Mapping) else per_symbol_estimates
    out: List[Tuple[str, int]] = []
    for sym, est in items:
        v = float(est)
        if not math.isfinite(v) or v < 0:
            raise ValueError(f"estimate for {sym!r} must be a finite, non-negative byte count (got {est!r})")
        out.append((str(sym), int(math.ceil(v))))
    return out


def admit(name: str, per_symbol_estimates: Union[Mapping[str, Any], Iterable[Tuple[str, Any]]],
          refetch_allowance_mb: float = DEFAULT_REFETCH_ALLOWANCE_MB, force: bool = False) -> Job:
    """Admit a bulk job for the largest prefix of ``per_symbol_estimates``
    (``{symbol: bytes}`` or ``[(symbol, bytes)]``, in processing order) whose
    estimate plus ``refetch_allowance_mb`` fits every limit of
    :func:`usage_snapshot`, in one ``BEGIN IMMEDIATE`` transaction.

    Always returns a :class:`Job`: check ``job.complete`` / ``job.refused``
    (or call ``job.require_complete()``). A refused job reserves nothing. Jobs
    run outside 04:00-20:00 ET on weekdays and any time on weekends; ``force``
    (or :func:`allow_daytime_bulk`) lifts the hours rule only. With the meter
    off the job is admitted unmetered (logged). Raises ValueError on a bad
    estimate."""
    estimates = _normalize_estimates(per_symbol_estimates)
    requested = [s for s, _ in estimates]
    allowance = int(max(0.0, float(refetch_allowance_mb)) * MB)
    job_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    with _proc_lock:
        forced = bool(force or _PROC.get("force_daytime"))

    def _refused(reason: str, snap: Optional[UsageSnapshot] = None) -> Job:
        job = Job(job_id=job_id, name=name, requested=requested, admitted=[], estimate_bytes=0,
                  allowance_bytes=0, reserved_bytes=0, reason=reason, metered=True, forced=forced, snapshot=snap)
        job._closed = True
        logger.warning("%s", job.describe())
        return job

    if not meter_enabled():
        logger.warning("FMP job '%s' runs unmetered: FMP_USAGE_METER_ENABLED is off.", name)
        return Job(job_id=job_id, name=name, requested=requested, admitted=requested,
                   estimate_bytes=sum(b for _, b in estimates), allowance_bytes=0, reserved_bytes=0,
                   reason=None, metered=False, forced=forced)
    if not estimates:
        return Job(job_id=job_id, name=name, requested=[], admitted=[], estimate_bytes=0, allowance_bytes=0,
                   reserved_bytes=0, reason=None, metered=True, forced=forced)
    now = _clock()
    if is_daytime(now) and not forced:
        return _refused("bulk jobs run 20:00-04:00 ET on weekdays and any time on weekends "
                        f"(now {_et(now):%a %H:%M} ET); rerun after 20:00 ET or with --force")
    if forced and is_daytime(now):
        logger.warning("FMP job '%s' admitted in daytime because it was forced (--force).", name)

    lock_fd: Optional[int] = None
    try:
        conn = _connect(ADMISSION_BUSY_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 -- a bulk job never runs unmetered: fail closed
        return _refused(f"FMP usage ledger unavailable ({type(exc).__name__}: {exc})")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            snap = _snapshot(conn, now)
            available, why = snap.admissible_bytes()
            if available is None:
                conn.execute("ROLLBACK")
                return _refused(why or "budget unknown", snap)
            k, total = 0, 0
            for _, est in estimates:
                if total + est + allowance > available:
                    break
                total += est
                k += 1
            if k == 0:
                conn.execute("ROLLBACK")
                return _refused(
                    f"the first symbol's estimate ({estimates[0][1] / MB:.1f} MB) plus the allowance "
                    f"({allowance / MB:.0f} MB) exceeds the {max(0.0, available) / MB:.0f} MB available", snap)
            reserved = total + allowance
            if fcntl is not None:
                jobs_dir().mkdir(parents=True, exist_ok=True)
                lock_fd = os.open(str(_lock_path(job_id)), os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            conn.execute(
                "INSERT INTO jobs(job_id, name, label, pid, created, reserved_bytes, requested, admitted, "
                "forced, closed, settled_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                (job_id, name, process_label(), os.getpid(), now, reserved, len(requested), k, int(forced)))
            conn.execute("COMMIT")
        except Exception:
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            raise
    except Exception as exc:  # noqa: BLE001 -- fail closed
        if lock_fd is not None:
            with contextlib.suppress(Exception):
                os.close(lock_fd)
            with contextlib.suppress(Exception):
                _lock_path(job_id).unlink()
        return _refused(f"admission failed ({type(exc).__name__}: {exc})")
    finally:
        conn.close()

    admitted = requested[:k]
    reason = None if k == len(requested) else (
        f"only the first {k} of {len(requested)} symbols fit the {available / MB:.0f} MB available; "
        "the rest wait for a later pass")
    job = Job(job_id=job_id, name=name, requested=requested, admitted=admitted, estimate_bytes=total,
              allowance_bytes=allowance, reserved_bytes=reserved, reason=reason, metered=True, forced=forced,
              snapshot=snap)
    job._lock_fd = lock_fd
    logger.info("%s", job.describe())
    return job


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _labels_today(conn: sqlite3.Connection, now: float) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT label, COUNT(*), COALESCE(SUM(bytes), 0), "
        "COALESCE(SUM(CASE WHEN path LIKE ? AND job_id IS NULL THEN bytes ELSE 0 END), 0), "
        "COALESCE(SUM(CASE WHEN job_id IS NOT NULL THEN bytes ELSE 0 END), 0) "
        "FROM requests WHERE ts >= ? GROUP BY label ORDER BY 3 DESC",
        (EOD_PATH_PREFIX + "%", _et_day_start(now))).fetchall()
    return [{"label": r[0], "requests": int(r[1]), "mb": _mb(r[2]), "eod_outside_jobs_mb": _mb(r[3]),
             "job_mb": _mb(r[4])} for r in rows]


def format_status(report: Mapping[str, Any]) -> List[str]:
    if report.get("status") != "ok":
        return [f"FMP usage: unknown ({report.get('reason')})"]
    p = report["plan"]
    lines = [f"FMP usage (generated {report['generated_at']}; an UPPER BOUND, see note)"]
    plan = f"  Plan: base {p['base_mb']:.0f} MB"
    if p["boost_mb"]:
        plan += (f", boost {p['boost_mb']:.0f} MB until {p['boost_until'] or 'unset'}"
                 + (f" ({p['boost_days_left']} days left)" if p["boost_active"] else " (ended or inactive)"))
    lines.append(plan + f"; limit in force {p['limit_in_force_mb']:.0f} MB")
    a = report.get("anchor")
    lines.append(f"  Anchor: {a['mb']:.0f} MB as of {a['as_of']} ({report['anchor_age_days']} days old, "
                 f"{'in force' if report['anchor_active'] else 'expired'})" if a else "  Anchor: none recorded")
    lines.append(f"  Ledger: since {report['ledger_started']} ({report['ledger_covered_days']} days)")
    used = report["used_mb"]
    lines.append(f"  30-day used: {'unknown (' + str(report['used_reason']) + ')' if used is None else f'<= {used:.0f} MB'}"
                 + ("" if report.get("used_share_of_limit") is None
                    else f" ({report['used_share_of_limit']:.1%} of the limit in force)"))
    rate = report["non_job_daily_mb"]
    lines.append(f"  Non-job rate: {'unknown (' + str(report['rate_reason']) + ')' if rate is None else f'{rate:.1f} MB/day'}")
    if report["headroom_mb"] is not None:
        lines.append(f"  Job headroom (0.9 x limit - used - 30 x non-job rate): {report['headroom_mb']:.0f} MB")
    if p["boost_active"]:
        proj = report["projected_at_boost_end_mb"]
        lines.append(f"  Window projected at the boost's end: "
                     f"{'unknown' if proj is None else f'{proj:.0f} MB'}; headroom under 0.9 x base: "
                     f"{'unknown' if report['headroom_boost_mb'] is None else format(report['headroom_boost_mb'], '.0f') + ' MB'}")
    lines.append(f"  Bulk: today {report['bulk_today_mb']:.0f}/{report['bulk_daily_budget_mb']:.0f} MB, "
                 f"7 days {report['bulk_7d_mb']:.0f}/{report['bulk_weekly_budget_mb']:.0f} MB")
    adm = report["admissible_mb"]
    lines.append(f"  A new job may reserve now: {'nothing (' + str(report['admissible_reason']) + ')' if adm is None else f'{max(0.0, adm):.0f} MB'}"
                 + ("; daytime: jobs need --force" if report["daytime_now"] else ""))
    if report.get("quota_stop_until"):
        lines.append(f"  Shared quota stop until {report['quota_stop_until']}")
    for j in report.get("live_jobs") or []:
        lines.append(f"  Live job {j['job_id']} {j['name']} pid {j['pid']}: {j['settled_bytes'] / MB:.0f}/"
                     f"{j['reserved_bytes'] / MB:.0f} MB")
    for row in report.get("labels_today") or []:
        lines.append(f"  Today (ET) {row['label']}: {row['requests']} requests, {row['mb']:.1f} MB "
                     f"(EOD outside jobs {row['eod_outside_jobs_mb']:.1f} MB, in jobs {row['job_mb']:.1f} MB)")
    lines.append(f"  Note: {report['upper_bound_note']}")
    return lines


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m data.fmp_usage",
                                     description="FMP byte ledger: status, and the dashboard anchor.")
    parser.add_argument("--json", action="store_true", help="print the status as JSON")
    sub = parser.add_subparsers(dest="cmd")
    a = sub.add_parser("anchor", help="record an FMP-dashboard usage reading")
    a.add_argument("--mb", type=float, required=True, help="30-day usage the FMP dashboard shows, in MB")
    a.add_argument("--as-of", required=True, help="when it was read (ISO; a naive time is US/Eastern)")
    a.add_argument("--note", default="", help="free text, e.g. 'FMP dashboard'")
    args = parser.parse_args(argv)
    if args.cmd == "anchor":
        try:
            out = record_anchor(args.mb, args.as_of, args.note)
        except (ValueError, TypeError) as exc:
            print(f"anchor refused: {exc}", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001
            print(f"anchor not recorded: ledger unavailable ({type(exc).__name__}: {exc})", file=sys.stderr)
            return 1
        print(json.dumps(out, indent=2, default=str))
        return 0
    report = usage_report()
    if report.get("status") == "ok":
        with contextlib.suppress(Exception), contextlib.closing(_connect(ADMISSION_BUSY_TIMEOUT_SECONDS)) as conn:
            report["labels_today"] = _labels_today(conn, _clock())
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print("\n".join(format_status(report)))
    return 0 if report.get("status") == "ok" else 1


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
