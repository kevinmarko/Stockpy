"""Paper lab L16: the dividend month (predicted ex-dividend names vs all payers).

The registered rule is ``docs/experiments/l16_dividend_month.md``. This module
holds the row filter, the payer type, both arms' schedules, their books and the
coverage pass. The books, costs and timing are ``validation/lab_books.py``'s,
reused unchanged.

Pure pandas/numpy plus an injected cost model: no network, no database.

At a signal close s (the last session of a month m)
---------------------------------------------------
* Only regular ex-dates on or before s are read (:func:`_known`). A declared
  future ex-date is never used.
* **Pool**: universe members with a regular ex-date in calendar months
  m-11 to m, monthly payers left out.
* **Type**: from the distinct months with a regular ex-date in m-23 to m
  (:func:`payer_type`).
* **Predicted**: pool names with a regular ex-date in one of the months that
  predict m+1 (quarterly or unknown: m-2, m-5, m-8, m-11; semi-annual: m-5,
  m-11; annual: m-11).
* **Thin month**: with fewer than 10 predicted names, ``predicted`` holds the
  whole pool.

Months are calendar months (year * 12 + month), never day counts. ``closes``
supplies only the trading calendar and which names have a price column; no
price is read to choose a name.
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation.lab_books import BookResult, _equal_weights, fill_days, simulate_book
from validation.lab_price_books import (
    Schedule,
    _later_start,
    equal_weight_schedule,
    from_first_holding,
    name_turnover,
    random_schedule,
)

__all__ = [
    "PAYER_TYPES",
    "L16Params",
    "regular_ex_dates",
    "payer_type",
    "l16_schedules",
    "l16_window",
    "l16_coverage",
    "build_l16_books",
]

PAYER_TYPES: Tuple[str, ...] = ("monthly", "quarterly", "semiannual", "annual", "unknown")
#: The two arms of the read (treatment, control).
_ARMS: Tuple[str, str] = ("predicted", "all_payers")


@dataclass(frozen=True)
class L16Params:
    """L16's registered rule (``l16_dividend_month.md``); fixed, not tuned."""

    #: Calendar months, ending with the signal month, that set the payer type.
    type_months: int = 24
    #: Calendar months, ending with the signal month, that admit a name to the pool.
    pool_months: int = 12
    #: Largest median month gap of each type; above the last is annual.
    monthly_max_gap: float = 1.5
    quarterly_max_gap: float = 4.0
    semiannual_max_gap: float = 9.0
    #: Months back from the signal month m whose ex-date predicts m+1.
    quarterly_lags: Tuple[int, ...] = (2, 5, 8, 11)
    semiannual_lags: Tuple[int, ...] = (5, 11)
    annual_lags: Tuple[int, ...] = (11,)
    #: Fewer predicted names than this and ``predicted`` holds the whole pool.
    thin_names: int = 10
    #: The window: each year's median pool and predicted counts, and the fewest years.
    min_pool: int = 150
    min_predicted: int = 25
    min_years: float = 10.0
    floor_year: int = 2005


# ---------------------------------------------------------------------------
# Rows and types
# ---------------------------------------------------------------------------

def _date_text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value.strip()[:10]
    if hasattr(value, "strftime") and not pd.isna(value):
        return value.strftime("%Y-%m-%d")
    return None


def _positive(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        x = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(x) and x > 0


def _regular(row: Mapping[str, Any]) -> bool:
    """A positive finite amount and a frequency that is not "Special". Either of
    ``dividend`` and ``adjDividend`` may be the positive one: only the date is
    used, and a split-adjusted amount can round to 0.0 for an old, small payment."""
    freq = row.get("frequency")
    if isinstance(freq, str) and freq.strip().casefold() == "special":
        return False
    return _positive(row.get("dividend")) or _positive(row.get("adjDividend"))


def regular_ex_dates(rows: Any) -> Dict[str, pd.DatetimeIndex]:
    """Each symbol's regular ex-dates, sorted and de-duplicated.

    ``rows`` is ``{symbol: FMP /dividends rows}`` (the key names the symbol) or
    one flat iterable of rows that carry ``symbol``. The row's ``date`` is the
    ex-date. Anything unusable (no parseable date, no positive finite amount, a
    "Special" frequency, a payload that is not a list of rows) is skipped; a
    symbol with no usable row is absent.
    """
    pairs: List[Tuple[str, str]] = []
    if isinstance(rows, Mapping):
        items = ((sym, r) for sym, group in rows.items() if isinstance(group, (list, tuple)) for r in group)
    else:
        items = ((r.get("symbol") if isinstance(r, Mapping) else None, r) for r in (rows or ()))
    for sym, row in items:
        if not sym or not isinstance(row, Mapping) or not _regular(row):
            continue
        text = _date_text(row.get("date"))
        if text:
            pairs.append((str(sym), text))
    if not pairs:
        return {}
    frame = pd.DataFrame(pairs, columns=["symbol", "date"])
    frame["date"] = pd.to_datetime(frame["date"], format="%Y-%m-%d", errors="coerce")
    frame = frame.dropna().drop_duplicates().sort_values(["symbol", "date"])
    return {str(sym): pd.DatetimeIndex(g["date"]) for sym, g in frame.groupby("symbol", sort=True)}


def payer_type(months: Iterable[int], params: L16Params = L16Params()) -> str:
    """The payer type from calendar month numbers (``year * 12 + month``) with a
    regular ex-date: the median gap between distinct neighbours. Fewer than two
    distinct months is ``unknown``."""
    distinct = sorted({int(m) for m in months})
    if len(distinct) < 2:
        return "unknown"
    gap = float(np.median(np.diff(distinct)))
    if gap <= params.monthly_max_gap:
        return "monthly"
    if gap <= params.quarterly_max_gap:
        return "quarterly"
    if gap <= params.semiannual_max_gap:
        return "semiannual"
    return "annual"


def _lags(kind: str, params: L16Params) -> Tuple[int, ...]:
    if kind == "semiannual":
        return params.semiannual_lags
    if kind == "annual":
        return params.annual_lags
    return params.quarterly_lags


def _month_number(day: pd.Timestamp) -> int:
    return day.year * 12 + day.month - 1


# ---------------------------------------------------------------------------
# Schedules (no returns)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _ExTable:
    """Every ex-date as flat arrays, sorted by (symbol, date)."""

    symbols: np.ndarray
    days: np.ndarray
    months: np.ndarray


def _table(ex_dates: Mapping[str, Any]) -> _ExTable:
    syms: List[np.ndarray] = []
    days: List[np.ndarray] = []
    months: List[np.ndarray] = []
    for sym in sorted(ex_dates or {}, key=str):
        idx = pd.DatetimeIndex(ex_dates[sym]).dropna().normalize().unique().sort_values()
        if not len(idx):
            continue
        syms.append(np.full(len(idx), str(sym), dtype=object))
        days.append(idx.to_numpy(dtype="datetime64[ns]"))
        months.append((idx.year * 12 + idx.month - 1).to_numpy(dtype=np.int64))
    if not syms:
        return _ExTable(np.array([], dtype=object), np.array([], dtype="datetime64[ns]"),
                        np.array([], dtype=np.int64))
    return _ExTable(np.concatenate(syms), np.concatenate(days), np.concatenate(months))


def _known(days: np.ndarray, signal_day: pd.Timestamp) -> np.ndarray:
    """The point-in-time rule: an ex-date on or before the signal day."""
    return days <= np.datetime64(signal_day.normalize(), "ns")


def _classify(table: _ExTable, members: Sequence[str], signal_day: pd.Timestamp,
              params: L16Params) -> Dict[str, Any]:
    """The pool, the predicted names and the payer types at one signal."""
    m = _month_number(signal_day)
    keep = _known(table.days, signal_day) & (table.months > m - params.type_months)
    keep &= pd.Index(table.symbols).isin(list(members))
    syms, months = table.symbols[keep], table.months[keep]
    pool: List[str] = []
    predicted: List[str] = []
    types: Counter = Counter()
    if len(syms):
        cuts = np.flatnonzero(syms[1:] != syms[:-1]) + 1
        for a, b in zip(np.concatenate([[0], cuts]), np.concatenate([cuts, [len(syms)]])):
            back = m - months[a:b]  # months before the signal month
            if not ((back >= 0) & (back < params.pool_months)).any():
                continue
            kind = payer_type(months[a:b], params)
            types[kind] += 1
            if kind == "monthly":
                continue
            sym = str(syms[a])
            pool.append(sym)
            if np.isin(back, _lags(kind, params)).any():
                predicted.append(sym)
    return {"pool": sorted(pool), "predicted": sorted(predicted),
            "types": {k: int(types.get(k, 0)) for k in PAYER_TYPES}}


def _signals_and_fills(closes: pd.DataFrame, universe: Mapping[pd.Timestamp, Sequence[str]], exec_lag: int,
                       start: Optional[Any]) -> Tuple[List[pd.Timestamp], Dict[pd.Timestamp, pd.Timestamp]]:
    """The monthly signals with a fill session, on or after ``start`` when given."""
    cal = pd.DatetimeIndex(closes.index) if len(closes.index) else pd.DatetimeIndex([])
    if not len(cal) or not universe:
        return [], {}
    signals = sorted(pd.Timestamp(s) for s in universe)
    fills = fill_days(cal, signals, exec_lag)
    floor = None if start is None else pd.Timestamp(start)
    return [s for s in signals if s in fills and (floor is None or fills[s] >= floor)], fills


def l16_schedules(
    ex_dates: Mapping[str, Any],
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    params: L16Params = L16Params(),
    start: Optional[Any] = None,
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """The monthly schedules: ``all_payers`` (the pool), ``predicted`` (the pool
    names predicted to go ex next month, or the whole pool in a thin month) and
    ``not_predicted`` (the pool names not predicted; exploratory), each equal
    weight and fully invested, keyed by fill day.

    ``ex_dates`` is :func:`regular_ex_dates`'s output; ``universe`` is keyed by
    month-end signal day. ``start`` keeps only fills on or after it (the signal
    before it may supply the first one). The log has one row per signal and
    reads nothing after that signal. No returns are computed here.
    """
    signals, fills = _signals_and_fills(closes, universe, exec_lag, start)
    table = _table(ex_dates)
    cols = {str(c) for c in closes.columns}
    out: Dict[str, Schedule] = {"all_payers": {}, "predicted": {}, "not_predicted": {}}
    log: List[Dict[str, Any]] = []
    for s in signals:
        members = [str(n) for n in universe[s]]
        c = _classify(table, [n for n in members if n in cols], s, params)
        pool, predicted = c["pool"], c["predicted"]
        thin = len(predicted) < params.thin_names
        held = pool if thin else predicted
        named = set(predicted)
        rest = [n for n in pool if n not in named]
        out["all_payers"][fills[s]] = _equal_weights(pool)
        out["predicted"][fills[s]] = _equal_weights(held)
        out["not_predicted"][fills[s]] = _equal_weights(rest)
        log.append({"signal_day": s.strftime("%Y-%m-%d"), "fill_day": fills[s].strftime("%Y-%m-%d"),
                    "universe": len(members), "pool": len(pool), "predicted": len(predicted),
                    "not_predicted": len(rest), "held_predicted": len(held), "thin": bool(thin),
                    "types": c["types"], "predicted_names": list(predicted)})
    return {**out, "log": log}


# ---------------------------------------------------------------------------
# The coverage pass (counts and dates only)
# ---------------------------------------------------------------------------

def l16_window(by_year: Sequence[Mapping[str, Any]], *, end: Optional[pd.Timestamp] = None,
               params: L16Params = L16Params()) -> Dict[str, Any]:
    """The registered start and STOP: 1 January of the first year, not before
    ``floor_year``, from which that year and every later year have a median pool
    of at least ``min_pool`` and a median predicted count of at least
    ``min_predicted``. A missing year fails. ``run`` is False with no start or
    fewer than ``min_years`` from it to ``end`` (the last bar)."""
    rows = {int(r["year"]): r for r in by_year}
    start: Optional[int] = None
    if rows:
        for y in range(max(rows), params.floor_year - 1, -1):
            r = rows.get(y)
            if (r is None or r.get("pool_median") is None or r.get("predicted_median") is None
                    or r["pool_median"] < params.min_pool or r["predicted_median"] < params.min_predicted):
                break
            start = y
    if start is None:
        return {"start_year": None, "study_start": None, "years": None, "run": False,
                "stop_reason": (f"no year from {params.floor_year} on after which every year has a median of "
                                f"{params.min_pool} pool names and {params.min_predicted} predicted names")}
    start_date = pd.Timestamp(year=start, month=1, day=1)
    last = pd.Timestamp(end) if end is not None else pd.Timestamp(year=max(rows), month=12, day=31)
    years = (last - start_date).days / 365.25
    run = years >= params.min_years
    return {"start_year": start, "study_start": start_date.strftime("%Y-%m-%d"), "years": years, "run": run,
            "stop_reason": None if run else f"fewer than {params.min_years:g} years: the read does not run"}


def _followups(log: Sequence[Mapping[str, Any]], table: _ExTable, calendar: pd.DatetimeIndex) -> Dict[str, Any]:
    """Diagnostic only, never an input to a book: of the predictions whose month
    m+1 is complete in ``calendar``, how many had a regular ex-date in it, and
    how many of those on its first session. It reads later data on purpose."""
    cal = pd.DatetimeIndex(calendar).sort_values()
    predictions = followed = first = 0
    if len(cal):
        cal_months = (cal.year * 12 + cal.month - 1).to_numpy(dtype=np.int64)
        last_month = int(cal_months[-1])
        ex_by_key: Dict[Tuple[str, int], List[np.datetime64]] = {}
        for sym, month, day in zip(table.symbols, table.months, table.days):
            ex_by_key.setdefault((str(sym), int(month)), []).append(day)
        days = cal.normalize().to_numpy(dtype="datetime64[ns]")
        for row in log:
            nxt = _month_number(pd.Timestamp(row["signal_day"])) + 1
            if nxt >= last_month:  # month m+1 is not over
                continue
            i = int(np.searchsorted(cal_months, nxt, side="left"))
            if i >= len(days) or cal_months[i] != nxt:
                continue
            for name in row["predicted_names"]:
                predictions += 1
                hits = ex_by_key.get((name, nxt))
                if not hits:
                    continue
                followed += 1
                first += int(days[i] in hits)
    return {"predictions": predictions, "followed": followed, "on_first_session": first,
            "share_followed": followed / predictions if predictions else None,
            "share_of_followed_on_first_session": first / followed if followed else None}


def _median(values: Sequence[float]) -> Optional[float]:
    return float(np.median(values)) if len(values) else None


def l16_coverage(
    ex_dates: Mapping[str, Any],
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    params: L16Params = L16Params(),
    *,
    end: Optional[pd.Timestamp] = None,
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """The coverage pass: per signal and per year counts, the registered window
    and STOP. Counts and dates only; no return is computed.

    ``signals``, ``by_year`` and ``window`` cover every signal. The other
    summaries (``summary_scope``) cover the registered window's fills, or every
    signal when there is no window.
    """
    full = l16_schedules(ex_dates, closes, universe, params, exec_lag=exec_lag)
    log = full["log"]
    by_year: List[Dict[str, Any]] = []
    for year in sorted({int(r["signal_day"][:4]) for r in log}):
        rows = [r for r in log if int(r["signal_day"][:4]) == year]
        by_year.append({
            "year": year, "signals": len(rows),
            "pool_median": _median([r["pool"] for r in rows]),
            "predicted_median": _median([r["predicted"] for r in rows]),
            "thin_months": sum(r["thin"] for r in rows),
            "types_median": {k: _median([r["types"][k] for r in rows]) for k in PAYER_TYPES},
        })
    if end is None and len(closes.index):
        end = pd.Timestamp(max(closes.index))
    window = l16_window(by_year, end=end, params=params)
    floor = None if window["study_start"] is None else pd.Timestamp(window["study_start"])
    scoped = [r for r in log if floor is None or pd.Timestamp(r["fill_day"]) >= floor]
    turnover = {arm: name_turnover({f: w for f, w in full[arm].items() if floor is None or f >= floor})
                for arm in ("all_payers", "predicted", "not_predicted")}
    return {
        "signals": [{k: v for k, v in r.items() if k != "predicted_names"} for r in log],
        "by_year": by_year,
        "window": window,
        "summary_scope": "window" if floor is not None else "all_signals",
        "payer_type_member_months": {k: sum(r["types"][k] for r in scoped) for k in PAYER_TYPES},
        "thin_months": [r["signal_day"] for r in scoped if r["thin"]],
        "followup": _followups(scoped, _table(ex_dates), pd.DatetimeIndex(closes.index)),
        "name_turnover": turnover,
    }


# ---------------------------------------------------------------------------
# Books
# ---------------------------------------------------------------------------

def build_l16_books(
    ex_dates: Mapping[str, Any],
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L16Params = L16Params(),
    start: Optional[Any] = None,
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """L16's arms: ``predicted`` (treatment), ``all_payers`` (control), and the
    exploratory ``not_predicted``, ``equal_weight`` and shared random
    ``control``, all net of costs. ``start`` is the coverage-set window start:
    every book takes only fills on or after it, and the comparison starts the
    session after the later of the two arms' first non-empty fills."""
    sch = l16_schedules(ex_dates, closes, universe, params, start, exec_lag)
    signals, _ = _signals_and_fills(closes, universe, exec_lag, start)
    members = {s: universe[s] for s in universe if pd.Timestamp(s) in set(signals)}
    cal = pd.DatetimeIndex(closes.index) if len(closes.index) else pd.DatetimeIndex([])
    arms = ("predicted", "all_payers", "not_predicted")
    schedules: Dict[str, Schedule] = {a: sch[a] for a in arms}
    schedules["equal_weight"] = equal_weight_schedule(cal, members, exec_lag) if members else {}
    schedules["control"] = random_schedule(cal, members, exec_lag) if members else {}
    books: Dict[str, BookResult] = {
        name: simulate_book(name, closes, from_first_holding(s) if name in arms else s, cost_model,
                            sleeve_cash, trade_prices)
        for name, s in schedules.items()
    }
    return {
        "books": books,
        "schedules": {a: sch[a] for a in arms},
        "comparison_start": _later_start(*(books[a] for a in _ARMS)),
        "log": sch["log"],
        "params": params,
    }
