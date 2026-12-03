"""
data/hold_window_bars.py
========================
Hourly bars of a CLOSED trade's hold window, fetched once and kept (FMP PR 4,
plan ``.claude/fmp_pr4_bars_no_refetch_implementation_plan.md`` item A1).

``EvaluationEngine.calculate_edge_ratio`` measures MFE/MAE on hourly bars when
``settings.EXCURSION_INTRADAY_ENABLED`` is on. The advisory pre-compute runs it
every cycle for each symbol whose latest model trade is closed, and a closed
hold's hourly bars never change, so asking FMP for them every cycle only spent
the usage budget (30 ``historical-chart/1hour`` calls a cycle, measured). This
module keeps one small JSON file per ``(symbol, entry_ts, exit_ts)`` under
``LOCAL_DATA_ROOT/cache/hold_window_bars_1h/`` (the root ``conftest.py``
redirects ``LOCAL_DATA_ROOT`` for every test), written atomically.

Rules:

* A hold is stored only once it is FINAL: the exit's ET date has passed, or it
  is at/after the bar-finality cutoff (16:30 ET) on that date
  (``data.historical_store._past_bar_final_cutoff``), so an in-progress hour is
  never frozen.
* A fetched frame is used (and stored) only when it spans the hold
  (:func:`frame_covers_hold`): a frame starting after the entry or ending
  before the exit's session is treated as a failed fetch (daily bars, latched
  for the ET day), never frozen as a truncated hold.
* A definite answer with no bar inside the hold (a frame that spans it) is
  stored as ``empty`` (the caller then uses daily bars), so it is not asked
  again either.
* A trade entered more than ``FMP_HOURLY_HISTORY_DAYS`` (30) calendar days ago
  with nothing stored has no hourly bars available from the vendor's bounded
  window: the caller uses daily bars and nothing is fetched.
* A failed fetch is latched for the rest of the ET day per trade
  (``_FETCH_FAILED``), so an outage costs one attempt per trade per day.

Every function here is best effort and never raises (CONSTRAINT #6): a read
error is a miss, a write error leaves nothing stored.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

_COLUMNS = ("Open", "High", "Low", "Close", "Volume")
_DIRNAME = "hold_window_bars_1h"
_FORMAT_VERSION = 2  # 2: bars stored on naive UTC (v1 held ET-misaligned slices)

# (SYMBOL, entry iso, exit iso) -> ET date of the failed fetch. Process-global,
# RESETTABLE in tests/_process_global_caches.py.
_FETCH_FAILED: Dict[Tuple[str, str, str], date] = {}
_FETCH_FAILED_LOCK = threading.Lock()


def hourly_history_days() -> int:
    """The vendor's hourly window (``data.market_data.FMP_HOURLY_HISTORY_DAYS``)."""
    try:
        from data.market_data import FMP_HOURLY_HISTORY_DAYS

        return int(FMP_HOURLY_HISTORY_DAYS)
    except Exception:  # noqa: BLE001 - the documented value
        return 30


def now_et() -> datetime:
    """The bar store's clock seam (``data.historical_store._now_et``)."""
    from data.historical_store import _now_et

    return _now_et()


def _iso(ts: Any) -> str:
    return pd.Timestamp(ts).isoformat()


def _key(symbol: str, entry_ts: Any, exit_ts: Any) -> Tuple[str, str, str]:
    return (str(symbol).strip().upper(), _iso(entry_ts), _iso(exit_ts))


def cache_dir() -> Path:
    from settings import settings

    return Path(settings.LOCAL_DATA_ROOT) / "cache" / _DIRNAME


def _path(key: Tuple[str, str, str]) -> Path:
    digest = hashlib.sha256("|".join(key).encode("utf-8")).hexdigest()[:24]
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in key[0])
    return cache_dir() / f"{safe}__{digest}.json"


def _et_date(ts: Any) -> date:
    """ET calendar date of a naive-UTC (or aware) timestamp."""
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return t.tz_convert("America/New_York").date()


def hold_is_final(exit_ts: Any, now: Optional[datetime] = None) -> bool:
    """True once every hourly bar of a hold ending at ``exit_ts`` is final."""
    try:
        from data.historical_store import _past_bar_final_cutoff

        now = now or now_et()
        exit_day = _et_date(exit_ts)
        today = now.date()
        return today > exit_day or (today == exit_day and _past_bar_final_cutoff(now))
    except Exception:  # noqa: BLE001 - unknown: not final, never stored
        return False


def within_hourly_window(entry_ts: Any, now: Optional[datetime] = None) -> bool:
    """True when the vendor's bounded hourly window still reaches the entry."""
    try:
        now = now or now_et()
        return (now.date() - _et_date(entry_ts)).days <= hourly_history_days()
    except Exception:  # noqa: BLE001
        return False


_HOURLY_BAR = pd.Timedelta(hours=1)


def frame_covers_hold(
    index: Any, entry_ts: Any, exit_ts: Any, now: Optional[datetime] = None
) -> bool:
    """True when a fetched hourly frame (its ``DatetimeIndex``, same naive-UTC
    convention as the hold's timestamps) demonstrably spans the hold: its
    first bar is at or before the entry, or on an earlier ET date, and its
    last bar is at or after the exit, or on a later ET date, or (once the hold
    is final, :func:`hold_is_final`) its last bar's one-hour interval contains
    the exit: vendors stamp an hourly bar at its START, so an exit at 15:45 ET
    sits inside the 15:30 bar, the session's last, and no later bar exists.
    Before the hold is final that bar may still be forming, so it does not
    count (lookahead-safe).
    A frame starting after the entry (a shorter fallback window, a capped
    answer) or ending before the exit's session would slice a TRUNCATED hold,
    so it is neither stored nor used. An empty or unreadable index is False.
    Never raises."""
    try:
        idx = pd.DatetimeIndex(index)
        if len(idx) == 0:
            return False
        first, last = idx.min(), idx.max()
        entry, exit_ = pd.Timestamp(entry_ts), pd.Timestamp(exit_ts)
        starts = first <= entry or _et_date(first) < _et_date(entry)
        ends = last >= exit_ or _et_date(last) > _et_date(exit_)
        if not ends and last < exit_ < last + _HOURLY_BAR:
            ends = hold_is_final(exit_, now)
        return bool(starts and ends)
    except Exception:  # noqa: BLE001 - unknown coverage: not used, not stored
        return False


def lookback_days_for(entry_ts: Any, now: Optional[datetime] = None) -> int:
    """Calendar days of hourly history that reach ``entry_ts`` (with a two-day
    margin), capped at the vendor's window."""
    now = now or now_et()
    days = (now.date() - _et_date(entry_ts)).days + 2
    return max(1, min(hourly_history_days(), days))


def _frame_to_rows(frame: pd.DataFrame) -> list:
    rows = []
    for ts, rec in zip(pd.DatetimeIndex(frame.index), frame.to_dict("records")):
        row: Dict[str, Any] = {"ts": pd.Timestamp(ts).isoformat()}
        for col in _COLUMNS:
            val = rec.get(col)
            try:
                f = float(val)
            except (TypeError, ValueError):
                f = float("nan")
            row[col] = f if math.isfinite(f) else None
        rows.append(row)
    return rows


def _rows_to_frame(rows: list) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=list(_COLUMNS), dtype="float64")
    idx = pd.DatetimeIndex([pd.Timestamp(r["ts"]) for r in rows])
    data = {c: [float("nan") if r.get(c) is None else float(r[c]) for r in rows] for c in _COLUMNS}
    return pd.DataFrame(data, index=idx).sort_index()


def load(symbol: str, entry_ts: Any, exit_ts: Any) -> Optional[pd.DataFrame]:
    """The stored hold-window bars (possibly an EMPTY frame: a definite answer
    with no bar in the hold), or ``None`` when nothing is stored. Never raises."""
    try:
        key = _key(symbol, entry_ts, exit_ts)
        path = _path(key)
        if not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        if list(doc.get("key") or []) != list(key) or int(doc.get("version", 0)) != _FORMAT_VERSION:
            return None
        return _rows_to_frame(doc.get("rows") or [])
    except Exception as exc:  # noqa: BLE001 - a bad file is a miss
        logger.debug("hold_window_bars.load(%s) failed: %s", symbol, exc)
        return None


def save(symbol: str, entry_ts: Any, exit_ts: Any, frame: Optional[pd.DataFrame], *,
         source: Optional[str] = None) -> bool:
    """Store a FINAL hold's hourly bars (``frame`` may be empty). Atomic; never
    raises; True when written."""
    try:
        key = _key(symbol, entry_ts, exit_ts)
        rows = [] if frame is None or frame.empty else _frame_to_rows(frame)
        doc = {"version": _FORMAT_VERSION, "key": list(key), "source": source,
               "stored_at": now_et().isoformat(), "rows": rows}
        text = json.dumps(doc, allow_nan=False)
        path = _path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except Exception as exc:  # noqa: BLE001 - nothing stored; fetched again next time
        logger.debug("hold_window_bars.save(%s) failed: %s", symbol, exc)
        return False


def fetch_failed_today(symbol: str, entry_ts: Any, exit_ts: Any, now: Optional[datetime] = None) -> bool:
    try:
        key = _key(symbol, entry_ts, exit_ts)
        day = (now or now_et()).date()
        with _FETCH_FAILED_LOCK:
            return _FETCH_FAILED.get(key) == day
    except Exception:  # noqa: BLE001
        return False


def mark_fetch_failed(symbol: str, entry_ts: Any, exit_ts: Any, now: Optional[datetime] = None) -> None:
    """Latch a failed fetch for the rest of the ET day; older days' entries are
    dropped on the way. Never raises."""
    try:
        key = _key(symbol, entry_ts, exit_ts)
        day = (now or now_et()).date()
        with _FETCH_FAILED_LOCK:
            for stale in [k for k, d in _FETCH_FAILED.items() if d != day]:
                _FETCH_FAILED.pop(stale, None)
            _FETCH_FAILED[key] = day
    except Exception:  # noqa: BLE001
        pass


def reset_fetch_failures() -> None:
    with _FETCH_FAILED_LOCK:
        _FETCH_FAILED.clear()
