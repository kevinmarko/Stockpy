"""
validation/lab_vol_shadow.py
============================
F1's live shadow (``docs/experiments/f1_volatility.md``): the replay's four
5-day variance forecasts, written *before* their outcomes exist, as a nightly
stage of ``scripts/lab_scheduler.py``. Confirmation only and measurement only:
nothing reads ``vol_forecasts`` for sizing, trading or a published forecast.

Each night, with ``d`` the pass's pinned end (the last finished session):

1. **Bars.** SPY is topped up every night; on an origin night so are the year's
   universe and every name with an open window (one admitted FMP job, total-return
   closes only). Nothing else in the pass keeps the whole universe current: the
   sleeve stage tops up only held and target names. A refused or partial job
   leaves names stale and step 2 then writes nothing.
2. **Forecasts**, only when ``d`` is on the replay's origin grid (continued,
   every 5th session), ``d >= SHADOW_START``, and it is still before 09:30 ET of
   the next session. Later than that, nothing is ever written for ``d``.
3. **Outcomes.** Rows whose 5-session window has ended get ``realized`` (the
   replay's ``forward_rv``) and ``forecast_recheck`` (the same forecast computed
   again from tonight's bars), once. A missing session bar leaves them NULL.

Every bar is then read offline from the store.

The forecasts come from the replay's own functions, on bars cut at the origin.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import logging
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from validation import lab_forecast as lf

logger = logging.getLogger("lab_vol_shadow")

#: No origin before this day is ever written: the live sample stays outside the replay's.
SHADOW_START = date(2027, 1, 1)
#: Matured non-overlapping windows per name before the study's live sign check.
LIVE_WINDOWS = 60
HORIZON = lf.F1_HORIZON
_ET = ZoneInfo("America/New_York")
_OPEN = time(9, 30)

_DDL = """CREATE TABLE IF NOT EXISTS vol_forecasts (
    symbol TEXT NOT NULL, origin TEXT NOT NULL, horizon INTEGER NOT NULL, model TEXT NOT NULL,
    forecast REAL NOT NULL, written_at TEXT, bars_end TEXT, manifest_sha TEXT, code_rev TEXT,
    realized REAL, realized_at TEXT, forecast_recheck REAL,
    PRIMARY KEY (symbol, origin, horizon, model))"""


@contextlib.contextmanager
def _database() -> Iterator[sqlite3.Connection]:
    import db_config

    url, reason = db_config.resolve_lab_forecast_shadow_database_url()
    path = db_config.sqlite_file_path(url) if url else None
    if path is None:
        raise RuntimeError(reason or "forecast shadow database unavailable")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    try:
        with conn:
            conn.execute(_DDL)
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The forecasts
# ---------------------------------------------------------------------------

def forecasts_at(bars: Any, calendar: pd.DatetimeIndex, origin: pd.Timestamp,
                 config: Any = None, fit: Optional[Callable[..., Any]] = None) -> Optional[Dict[str, float]]:
    """The four :data:`HORIZON`-day variance forecasts of one name at ``origin``,
    from bars up to ``origin`` only; ``None`` unless all four exist and are
    positive and the replay's history rule holds.

    ``lf.f1_symbol`` cannot be used for the newest origin (it keeps only origins
    whose realized variance exists), so its parts are called here. ``bars`` is a
    ``lab_forecast_replay.SymbolBars`` starting at the registered data start."""
    from scripts import lab_forecast_replay as rp

    config = config or rp.ReplayConfig()
    t = int(bars.dates.get_indexer([origin])[0])
    if t < lf.MIN_HISTORY:
        return None
    cut = rp.SymbolBars(bars.closes[: t + 1], bars.raw[: t + 1], bars.dates[: t + 1])
    cal = calendar[calendar <= origin]
    # Earlier origins, the replay's own; only the blend's lookback can matter.
    start = rp.warmup_position(cut, [origin.year], config)
    grid = rp.origin_grid(calendar, config.f1_first_origin, HORIZON, lf.BLEND_LOOKBACK)
    grid = grid[grid <= origin]
    earlier = [i for i in rp.positions(cut, grid, cal, HORIZON, start)
               if i >= max(lf.MIN_HISTORY, t - lf.BLEND_LOOKBACK)]
    pos = np.array([*earlier, t], dtype=int)
    r = lf.log_returns(cut.closes)
    path = lf.gjr_origin_path(cut.closes, cut.dates, pos, fit=fit)
    har = lf.har_forecast(r, cut.dates, HORIZON, int(pos[0]))[pos]
    gjr = path.horizon_variance(HORIZON)[pos]
    blend = lf.blend_forecast(pos, har, gjr, lf.forward_rv(r, HORIZON)[pos], HORIZON)
    values = {"gjr": float(gjr[-1]), "har": float(har[-1]),
              "ewma": float(HORIZON * lf.ewma_next_var(r)[t]), "blend": float(blend[-1])}
    ok = all(np.isfinite(v) and v > 0 for v in values.values())
    return {m: values[m] for m in lf.F1_MODELS} if ok else None


# ---------------------------------------------------------------------------
# Bars (offline) and the calendar
# ---------------------------------------------------------------------------

def fit_cache() -> Callable[[np.ndarray], Optional[Dict[str, float]]]:
    """``lf.fit_gjr`` that remembers its answers for one night: tonight's blend
    and the recheck of the previous origin refit nearly the same windows."""
    seen: Dict[bytes, Optional[Dict[str, float]]] = {}

    def fit(window: np.ndarray) -> Optional[Dict[str, float]]:
        key = hashlib.blake2b(window.tobytes(), digest_size=16).digest()
        if key not in seen:
            seen[key] = lf.fit_gjr(window)
        return seen[key]

    return fit


def _bars(store: Any, symbol: str, calendar: pd.DatetimeIndex, start: str, end: str) -> Any:
    """One name's ``SymbolBars`` from the store, offline, as the replay builds them."""
    from scripts import lab_backtest as bt
    from scripts import lab_forecast_replay as rp

    adj = store.read_wide([symbol], bt.RETURNS_VARIANT, start, end)
    # The raw closes are unused by F1; SymbolBars only carries them.
    return rp.symbol_bars({"adj_close": adj, "raw_close": adj}, symbol, calendar)


def universe(store: Any, candidates: Sequence[str], exclusions: Sequence[str], exclusions_sha: Optional[str],
             year: int) -> List[str]:
    """The lab universe of ``year``, by the replay's own rule. Raises when any
    candidate cannot be read through the end of ``year - 1``."""
    from scripts import lab_backtest as bt
    from scripts import lab_forecast_replay as rp

    symbols = sorted((set(candidates) - set(exclusions)) | {bt.CALENDAR_SYMBOL})
    start, end = f"{year - 1}-01-01", f"{year - 1}-12-31"
    data = {
        "raw_close": store.read_wide(symbols, bt.UNIVERSE_VARIANT, start, end),
        "raw_volume": store.read_wide(symbols, bt.UNIVERSE_VARIANT, start, end, column="Volume"),
    }
    calendar = pd.DatetimeIndex(store.read_wide([bt.CALENDAR_SYMBOL], bt.RETURNS_VARIANT, start, end).index)
    config = dataclasses.replace(rp.ReplayConfig(), first_year=year, last_year=year)
    return rp.universe_by_year(data, calendar, config, exclusions, exclusions_sha).get(year, [])


def _top_up(name: str, symbols: Sequence[str], variant: str, start: str, end: str) -> Optional[str]:
    """The job runner's admitted top-up; the reason it fell short, or None."""
    from scripts import lab_backtest as bt

    return bt.top_up_store(f"lab_vol_shadow:{name}", symbols, variant, start, end)


def _deadline(origin: date) -> datetime:
    """09:30 ET of the first NYSE session after ``origin``; raises when the calendar cannot say."""
    from shared.market_hours import is_nyse_trading_day

    day = origin
    for _ in range(15):
        day += timedelta(days=1)
        ok = is_nyse_trading_day(day)
        if ok is None:
            break
        if ok:
            return datetime.combine(day, _OPEN, tzinfo=_ET)
    raise RuntimeError("the NYSE holiday calendar is unavailable; no forecast deadline")


# ---------------------------------------------------------------------------
# The two halves of a night
# ---------------------------------------------------------------------------

def fill_outcomes(conn: sqlite3.Connection, store: Any, calendar: pd.DatetimeIndex, now: datetime,
                  fit: Optional[Callable[..., Any]] = None) -> int:
    """Fill every matured row once; returns the number of rows filled. A name
    whose bars do not cover its window stays NULL."""
    from scripts import lab_backtest as bt
    from scripts import lab_forecast_replay as rp

    start = rp.ReplayConfig().data_start
    pending: Dict[str, List[str]] = {}
    for symbol, origin in conn.execute("SELECT DISTINCT symbol, origin FROM vol_forecasts "
                                       "WHERE realized IS NULL AND horizon = ? ORDER BY symbol, origin",
                                       (HORIZON,)).fetchall():
        c = int(calendar.get_indexer([pd.Timestamp(origin)])[0])
        if 0 <= c and c + HORIZON < len(calendar):
            pending.setdefault(symbol, []).append(origin)
    if not pending:
        return 0
    covs = store.coverage_many(bt.RETURNS_VARIANT, list(pending))
    filled = 0
    for symbol, origins in pending.items():
        try:
            cov = covs.get(symbol)
            if cov is None or not cov.checked_through:
                continue
            end = min(cov.checked_through, calendar[-1].date().isoformat())
            bars = _bars(store, symbol, calendar, start, end)  # one snapshot per name
            if bars is None:
                continue
            rv = lf.forward_rv(lf.log_returns(bars.closes), HORIZON)
            for origin in origins:
                day = pd.Timestamp(origin)
                i = int(bars.dates.get_indexer([day])[0])
                c = int(calendar.get_indexer([day])[0])
                if i < 0 or i + HORIZON >= len(bars.dates) or bars.dates[i + HORIZON] != calendar[c + HORIZON]:
                    continue
                if not np.isfinite(rv[i]):
                    continue
                try:
                    again = forecasts_at(bars, calendar, day, fit=fit) or {}
                except Exception as exc:  # noqa: BLE001 -- the outcome still stands
                    logger.warning("%s %s: recheck failed: %s", symbol, origin, exc)
                    again = {}
                with conn:
                    for model in lf.F1_MODELS:
                        filled += conn.execute(
                            "UPDATE vol_forecasts SET realized = ?, realized_at = ?, forecast_recheck = ? "
                            "WHERE symbol = ? AND origin = ? AND horizon = ? AND model = ? AND realized IS NULL",
                            (float(rv[i]), now.isoformat(), again.get(model), symbol, origin, HORIZON,
                             model)).rowcount
        except Exception as exc:  # noqa: BLE001 -- per-name dead-letter
            logger.warning("%s: outcome not filled: %s", symbol, exc)
    return filled


def write_forecasts(conn: sqlite3.Connection, store: Any, calendar: pd.DatetimeIndex, origin: date,
                    members: Sequence[str], *, clock: Callable[[], datetime],
                    code_rev: Optional[str], fit: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """The origin's rows: four per name in one transaction, never rewritten, and
    none once the next session has opened. Returns counts and, when nothing
    could be tried, a ``reason``."""
    from scripts import lab_backtest as bt
    from scripts import lab_forecast_replay as rp

    out: Dict[str, Any] = {"written": 0, "stale": 0, "gone": 0, "failed": 0, "late": False, "reason": None}
    deadline = _deadline(origin)
    if clock() >= deadline:
        out["late"] = True
        return out
    start, end = rp.ReplayConfig().data_start, origin.isoformat()
    covs = store.coverage_many(bt.RETURNS_VARIANT, list(members))
    last_bars = store.last_bars_through(bt.RETURNS_VARIANT, end)
    checked = {s: last_bars.get(s, "") for s in members
               if s in covs and covs[s].incomplete_reason(start, end, False) is None}
    # The store answers for a day even when the vendor had no bar for it yet, so
    # the bar itself is required. A name silent for a whole window has stopped
    # trading: that is expected through the year and is not a broken night.
    quiet = calendar[max(0, len(calendar) - 1 - HORIZON)].date().isoformat()
    current = [s for s, last in checked.items() if last == end]
    out["gone"] = sum(1 for last in checked.values() if last < quiet)
    out["stale"] = len(members) - len(current) - out["gone"]
    # A night where only some names were topped up (held names) is no sample of the universe.
    if not current or out["stale"] > rp.MAX_FAILED_SHARE * len(members):
        out["reason"] = f"{out['stale']} of {len(members)} universe names have no bar on {end}"
        return out
    sha = store.manifest([bt.CALENDAR_SYMBOL, *current], [bt.RETURNS_VARIANT], start, end).manifest_sha
    done = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM vol_forecasts WHERE origin = ? AND horizon = ?",
                                       (end, HORIZON))}
    day = pd.Timestamp(origin)
    for symbol in current:
        if symbol in done:
            continue
        try:
            bars = _bars(store, symbol, calendar, start, end)
            values = None if bars is None or bars.dates[-1] != day else forecasts_at(bars, calendar, day, fit=fit)
            if values is None:
                continue
            with conn:
                now = clock()  # read at write time: a long pass can cross the open
                if now >= deadline:
                    out["late"] = True
                    break
                conn.executemany(
                    "INSERT OR IGNORE INTO vol_forecasts (symbol, origin, horizon, model, forecast, written_at, "
                    "bars_end, manifest_sha, code_rev) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(symbol, end, HORIZON, m, v, now.isoformat(), end, sha, code_rev) for m, v in values.items()])
            out["written"] += 1
        except Exception as exc:  # noqa: BLE001 -- per-name dead-letter
            out["failed"] += 1
            logger.warning("%s: no forecast for %s: %s", symbol, end, exc)
    return out


# ---------------------------------------------------------------------------
# The stage and the progress counts
# ---------------------------------------------------------------------------

def scheduler_stage(scheduler: Any, *, clock: Optional[Callable[[], datetime]] = None) -> List[Any]:
    """One night of the shadow for a ``lab_scheduler.Scheduler``. Silent and
    without any file before :data:`SHADOW_START` and on a dry run."""
    night = _open_night(scheduler)
    if night is None:
        return []
    store, d, calendar, problem = night

    from data import eod_bar_store as ebs

    clock = clock or (lambda: max(datetime.now(timezone.utc), scheduler.now_utc))
    if store is None or calendar is None:
        return [_event(d, "waiting", f"{problem}; nothing written")]
    events: List[Any] = []
    fit = fit_cache()
    with _database() as conn:
        if problem:
            events.append(_event(d, "waiting", f"{problem}; no forecast written"))
        elif _is_origin(calendar, d):
            try:
                events.append(_event(d, *_origin_night(conn, store, calendar, d, scheduler, clock, fit)))
            except ebs.EodBarsUnavailable as exc:
                events.append(_event(d, "waiting", f"bars unavailable ({exc}); nothing more written"))
        filled = fill_outcomes(conn, store, calendar, clock(), fit) if len(calendar) else 0
        if filled:
            events.append(_event(d, "shadow_outcomes", f"{filled} outcomes filled"))
    return events


def prepare(scheduler: Any) -> List[Any]:
    """The FMP half, run before the pass's group reads: a long read can push the
    stage itself past 04:00 ET, when bulk jobs are refused."""
    night = _open_night(scheduler)
    if night is not None and night[0] is not None and not night[3] and _is_origin(night[2], night[1]):
        from data import eod_bar_store as ebs

        try:
            with _database() as conn:
                _top_up_universe(conn, night[0], night[1], scheduler)
        except ebs.EodBarsUnavailable as exc:
            # A refused job is an ordinary night; the stage itself reports it.
            logger.warning("volatility shadow: bars not ready: %s", exc)
    return []


def _event(d: date, kind: str, detail: str) -> Any:
    from scripts import lab_scheduler as ls

    return ls.Event("f1", kind, f"volatility shadow {d}: {detail}", push=False)


def _is_origin(calendar: pd.DatetimeIndex, d: date) -> bool:
    from scripts import lab_forecast_replay as rp

    return pd.Timestamp(d) in rp.origin_grid(calendar, rp.ReplayConfig().f1_first_origin, HORIZON)


def _open_night(scheduler: Any) -> Optional[Tuple[Any, date, Optional[pd.DatetimeIndex], Optional[str]]]:
    """``(store, d, calendar, problem)`` with SPY topped up, or None when the
    shadow must do nothing at all (dry run, before :data:`SHADOW_START`)."""
    if scheduler.dry_run:
        return None
    from scripts import lab_scheduler as ls

    d = ls.pinned_end(scheduler.now_utc)
    if d < SHADOW_START:
        return None
    from data import eod_bar_store as ebs
    from scripts import lab_backtest as bt
    from scripts import lab_forecast_replay as rp

    if not ebs.store_enabled():
        return None, d, None, "the FMP bar store is off"
    store = ebs.get_store()
    returns, spy, start = bt.RETURNS_VARIANT, bt.CALENDAR_SYMBOL, rp.ReplayConfig().data_start
    short = _top_up("calendar", [spy], returns, start, d.isoformat())
    cov = store.coverage(returns, spy)
    if cov is None or not cov.checked_through:
        return store, d, None, f"no {spy} bars in the store ({short})"
    calendar = pd.DatetimeIndex(store.read_wide([spy], returns, start, min(d.isoformat(), cov.checked_through)).index)
    if len(calendar) == 0 or calendar[-1].date() != d:
        last = calendar[-1].date() if len(calendar) else "nothing"
        return store, d, calendar, f"the store's bars end {last}, not {d}"
    return store, d, calendar, None


def _top_up_universe(conn: sqlite3.Connection, store: Any, d: date, scheduler: Any) -> List[str]:
    """The year's universe, with its bars (and those of names with an open
    window) brought through ``d``. Free when :func:`prepare` already did it."""
    from scripts import lab_backtest as bt
    from scripts import lab_forecast_replay as rp

    candidates = bt.read_candidates_file(Path(scheduler.candidates_file()))
    exclusions, sha = bt.read_exclusions(Path(scheduler.exclusions_file()))
    symbols = sorted((set(candidates) - set(exclusions)) | {bt.CALENDAR_SYMBOL})
    # As-traded bars through last December: work only until they are in the store
    # (asking again would run the store's weekly audit, one request a name).
    first, last = f"{d.year - 1}-01-01", bt.last_session_on_or_before(f"{d.year - 1}-12-31")
    if last is None or not store.manifest(symbols, [bt.UNIVERSE_VARIANT], first, last.isoformat()).complete:
        _top_up("universe", symbols, bt.UNIVERSE_VARIANT, first, d.isoformat())
    members = universe(store, candidates, exclusions, sha, d.year)
    waiting = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM vol_forecasts WHERE realized IS NULL")]
    short = _top_up("bars", [bt.CALENDAR_SYMBOL, *sorted({*members, *waiting})], bt.RETURNS_VARIANT,
                    rp.ReplayConfig().data_start, d.isoformat())
    if short:
        logger.warning("volatility shadow bars incomplete: %s", short)
    return members


def _origin_night(conn: sqlite3.Connection, store: Any, calendar: pd.DatetimeIndex, d: date, scheduler: Any,
                  clock: Callable[[], datetime], fit: Callable[..., Any]) -> Tuple[str, str]:
    """Forecast every member: the ``(kind, detail)`` of the night's event."""
    if clock() >= _deadline(d):
        return "waiting", "the next session has opened; no forecast is written for this day"
    members = _top_up_universe(conn, store, d, scheduler)
    out = write_forecasts(conn, store, calendar, d, members, clock=clock, code_rev=scheduler.revision(),
                          fit=fit)
    if out["reason"]:
        return "waiting", out["reason"] + "; nothing written"
    late = "; stopped at the next session's open" if out["late"] else ""
    return "shadow_recorded", (f"forecasts written for {out['written']} names "
                               f"({out['stale']} without a bar that day, {out['gone']} no longer trading, "
                               f"{out['failed']} failed){late}")


def progress(conn: sqlite3.Connection) -> Dict[str, int]:
    """Counts only: never a loss, a forecast or a comparison between models."""
    keys = ("rows", "origin_days", "symbols", "matured_rows", "pending_rows", "matured_origin_days",
            "max_windows_per_symbol", "symbols_at_target")
    out = {k: 0 for k in keys}
    out["target_windows"] = LIVE_WINDOWS
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vol_forecasts'").fetchone():
        return out
    rows, days, symbols, matured, matured_days = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT origin), COUNT(DISTINCT symbol), COUNT(realized), "
        "COUNT(DISTINCT CASE WHEN realized IS NOT NULL THEN origin END) FROM vol_forecasts").fetchone()
    windows = [n for (n,) in conn.execute("SELECT COUNT(DISTINCT origin) FROM vol_forecasts "
                                          "WHERE realized IS NOT NULL GROUP BY symbol")]
    out.update(rows=rows, origin_days=days, symbols=symbols, matured_rows=matured, pending_rows=rows - matured,
               matured_origin_days=matured_days, max_windows_per_symbol=max(windows, default=0),
               symbols_at_target=sum(1 for n in windows if n >= LIVE_WINDOWS))
    return out
