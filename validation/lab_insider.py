"""Study L10 of the paper lab, insider purchase and selling counts: the
coverage-only pass (``docs/experiments/l10_insider.md``).

This module reads one frozen CSV export of FMP's quarterly
``/insider-trading/statistics`` archive (``insider_stats``), checks its
SHA-256, applies the registered junk filter, point-in-time join and sparsity
rule, and reports coverage. It computes **no return**, no momentum and no
book: the entry-tilt and exit-flag backtests come only after the coverage
table is recorded in the study file. It never opens ``insider_stats`` or any
database.

Pure pandas/numpy. ``scripts/lab_backtest.py --study l10 --coverage-only``
calls these.

The registered rules, and how each is read
------------------------------------------
* **Only ``total_purchases`` and ``total_sales`` are read** (transaction
  counts). The ratio, acquired/disposed counts and share totals are never
  used. An empty CSV cell is NULL: NaN, never 0.
* **Junk filter** (:func:`classify_rows`), in the registered order, each row
  under the first rule it fails: (1) ``source = 'fmp'`` (a sentinel row,
  ``fmp-no-data`` with year 0 and quarter 0, therefore fails here, first);
  (2) quarter is 1 to 4; (3) year is 2004 or later; (4) calendar quarter end
  plus 45 days is on or before the signal date.
* **Point-in-time join** (:func:`rebalance_days`, :func:`usable_quarter`).
  Quarter Q is usable from the first session on or after its calendar quarter
  end plus 45 days; the pass rebalances on exactly those dates.
* **A real row** is a row that passes rules 1 to 3 and is usable at the date.
  Whether its counts are NaN does not stop it being a real row (it proves the
  symbol is covered), but a quarter whose counts are NaN is unmeasured.
* **Sparsity rule.** For the newest usable quarter Q, a symbol with a real row
  in Q alone is measured when both counts are present; a symbol with no row for
  Q is a measured "no activity" (0 purchases, 0 sales) only when it has at
  least one real row in the previous 8 quarters (Q-8 to Q-1), otherwise it is
  unmeasured and left out of every share (never counted as no activity).
* **Net-buying flag**: ``total_purchases >= 2`` and
  ``total_purchases > total_sales`` in Q.
* **Abnormal-selling flag**: ``total_sales >= 5``, ``total_purchases = 0`` and
  ``total_sales`` at least 3 times the symbol's own median over Q-8 to Q-1.
  In that window a quarter with a row contributes its ``total_sales`` (a NaN
  is left out); a quarter with no row contributes 0 because the symbol passed
  the sparsity rule. A symbol with no real row in Q-8 to Q-1 has no history of
  its own, so it cannot be flagged. (Reading fixed with this code, before any
  data was read; see the dated note of 2026-12-01 in the study file.) The
  baseline also needs at least 4 real quarters with a finite ``total_sales``
  in Q-8 to Q-1, else the symbol cannot be flagged for abnormal selling
  (batch review 15, br15-006; a dated amendment before any return was read).
* **Usable year** (the registration does not define one): a rebalance year in
  which every rebalance has at least one measured symbol-quarter.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

#: Quarter end plus this many days is when a quarter becomes usable. This is
#: the live ``settings.FMP_INSIDER_MIN_LAG_DAYS`` default, fixed here by the
#: registration (a setting change must never move a registered study).
MIN_LAG_DAYS = 45
SOURCE_OK = "fmp"
SENTINEL_SOURCE = "fmp-no-data"
FIRST_YEAR = 2004
#: Quarters of own history behind the sparsity rule and the selling baseline.
HISTORY_QUARTERS = 8
STOP_MIN_USABLE_YEARS = 8
STOP_MIN_FLAGGED_MEDIAN = 25
#: A usable year needs at least this share of the rebalance universe measured at EVERY
#: rebalance that year (fixed 2026-12-01, before any data was read; the registration
#: left "usable year" undefined, and one measured name in 500 is not a cross-section).
STOP_MIN_MEASURED_SHARE = 0.5
EXPECTED_COLUMNS = ("symbol", "year", "quarter", "source", "fetched_at", "total_purchases", "total_sales")

#: The junk filter's reasons, in the registered order.
DROP_REASONS = ("source_not_fmp", "quarter_not_1_to_4", "year_before_2004", "quarter_end_plus_45_after_as_of")


@dataclass(frozen=True)
class L10Params:
    min_lag_days: int = MIN_LAG_DAYS
    history_quarters: int = HISTORY_QUARTERS
    net_buy_min_purchases: int = 2
    abnormal_sell_min_sales: int = 5
    abnormal_sell_multiple: float = 3.0
    #: br15-006 (operator, 2026-12-01, before any return was read): the selling
    #: baseline needs at least this many real quarters with a finite
    #: ``total_sales`` in Q-8 to Q-1; with fewer, missing quarters read as 0
    #: would make the median 0 and the flag just "5+ sales, no purchases".
    abnormal_sell_min_history_quarters: int = 4
    first_year: int = FIRST_YEAR


class ExportHashMismatch(RuntimeError):
    """The export's SHA-256 is not the one the operator recorded."""


# ---------------------------------------------------------------------------
# The export
# ---------------------------------------------------------------------------

def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_export(path: Path, expected_sha256: Optional[str]) -> str:
    """The file's SHA-256. Raises :class:`ExportHashMismatch` when
    ``expected_sha256`` is given and differs (the file is never read then)."""
    got = file_sha256(Path(path))
    if expected_sha256 is not None and got != str(expected_sha256).strip().lower():
        raise ExportHashMismatch(f"{path} has SHA-256 {got}, expected {str(expected_sha256).strip().lower()}")
    return got


def read_export(path: Path) -> pd.DataFrame:
    """The export as a frame. Empty cells are NaN (never 0); ``symbol`` and
    ``source`` stay text (a ticker such as ``NA`` is not a null). Only the
    columns the study reads are converted."""
    raw = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = [c for c in EXPECTED_COLUMNS if c not in raw.columns]
    if missing:
        raise ValueError(f"{path} lacks column(s) {', '.join(missing)}")
    out = pd.DataFrame({
        "symbol": raw["symbol"].str.strip(),
        "source": raw["source"].str.strip(),
        "fetched_at_raw": raw["fetched_at"],
    })
    for col in ("year", "quarter", "total_purchases", "total_sales"):
        out[col] = pd.to_numeric(raw[col], errors="coerce")  # "" -> NaN
    out["fetched_at"] = pd.to_datetime(raw["fetched_at"], errors="coerce", utc=True)
    return out


# ---------------------------------------------------------------------------
# Quarters and the point-in-time join
# ---------------------------------------------------------------------------

def quarter_index(year: int, quarter: int) -> int:
    """One integer per calendar quarter, consecutive."""
    return int(year) * 4 + (int(quarter) - 1)


def quarter_label(qi: int) -> str:
    return f"{qi // 4}Q{qi % 4 + 1}"


def quarter_end(qi: int) -> pd.Timestamp:
    year, q = divmod(int(qi), 4)
    return pd.Timestamp(year=year, month=3 * (q + 1), day=1) + pd.offsets.MonthEnd(0)


def usable_quarter(as_of: Any, min_lag_days: int = MIN_LAG_DAYS) -> int:
    """The newest quarter whose end plus ``min_lag_days`` is on or before
    ``as_of`` (the quarter index)."""
    d = pd.Timestamp(as_of).normalize() - pd.Timedelta(days=min_lag_days)
    qi = d.year * 4 + (d.month - 1) // 3
    return qi if d >= quarter_end(qi) else qi - 1


def rebalance_days(calendar: Sequence[Any], *, min_lag_days: int = MIN_LAG_DAYS,
                   start: Optional[pd.Timestamp] = None) -> List[pd.Timestamp]:
    """The first session on or after each calendar quarter end plus
    ``min_lag_days``. The last one is kept only when a later session exists
    (the trade day), so a rebalance is a completed signal day. ``start`` drops
    earlier dates (the universe needs a full window)."""
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    if cal.empty:
        return []
    first_q = cal[0].year * 4 + (cal[0].month - 1) // 3 - 1
    last_q = cal[-1].year * 4 + (cal[-1].month - 1) // 3
    out: List[pd.Timestamp] = []
    for qi in range(first_q, last_q + 1):
        target = quarter_end(qi) + pd.Timedelta(days=min_lag_days)
        pos = cal.searchsorted(target, side="left")
        if pos >= len(cal) - 1:  # none, or the final session (no trade day after it)
            continue
        day = pd.Timestamp(cal[pos])
        if start is not None and day < start:
            continue
        if not out or out[-1] != day:
            out.append(day)
    return out


# ---------------------------------------------------------------------------
# The junk filter
# ---------------------------------------------------------------------------

def classify_rows(rows: pd.DataFrame, as_of: Any, params: L10Params = L10Params()) -> pd.Series:
    """Each row's drop reason (one of :data:`DROP_REASONS`, the first rule it
    fails, in that order) or ``""`` when it is kept, judged against the signal
    date ``as_of``."""
    reason = pd.Series("", index=rows.index, dtype=object)
    open_ = pd.Series(True, index=rows.index)

    def take(mask: pd.Series, why: str) -> None:
        hit = open_ & mask
        reason[hit] = why
        open_[hit] = False

    take(rows["source"] != SOURCE_OK, DROP_REASONS[0])
    q = rows["quarter"]
    take(~(q.isin([1, 2, 3, 4])), DROP_REASONS[1])
    y = rows["year"]
    take(~(y >= params.first_year), DROP_REASONS[2])
    latest = usable_quarter(as_of, params.min_lag_days)
    qi = y * 4 + (q - 1)
    take(~(qi <= latest), DROP_REASONS[3])
    return reason


def drops_by_year(rows: pd.DataFrame, reasons: pd.Series) -> List[Dict[str, Any]]:
    """Rows, kept rows and the drop count per reason by the row's own year
    (year 0 for sentinels, ``"none"`` when the year is empty)."""
    year = rows["year"].map(lambda v: "none" if not math.isfinite(v) else int(v))
    out = []
    for key in sorted(set(year), key=lambda k: (isinstance(k, str), k if not isinstance(k, str) else 0)):
        m = year == key
        r = reasons[m]
        out.append({"year": key, "rows": int(m.sum()), "kept": int((r == "").sum()),
                    **{why: int((r == why).sum()) for why in DROP_REASONS}})
    return out


def fetch_distribution(rows: pd.DataFrame, reasons: pd.Series) -> List[Dict[str, Any]]:
    """Rows by the month of ``fetched_at`` (all rows, and how many of them the
    junk filter kept). An empty or unparseable stamp is its own line."""
    ts = rows["fetched_at"]
    month = ts.dt.strftime("%Y-%m").where(ts.notna(), "unparseable")
    out = []
    for key in sorted(set(month)):
        m = month == key
        out.append({"month": key, "rows": int(m.sum()), "kept": int((reasons[m] == "").sum())})
    return out


# ---------------------------------------------------------------------------
# The panel at each rebalance
# ---------------------------------------------------------------------------

@dataclass
class _Panel:
    """Real rows as symbol-by-quarter arrays. ``real`` marks a row;
    ``purchases`` and ``sales`` are NaN where the row's count is NULL or
    there is no row."""
    symbols: Dict[str, int]
    q0: int
    real: np.ndarray
    purchases: np.ndarray
    sales: np.ndarray


def _panel(kept: pd.DataFrame) -> Optional[_Panel]:
    if kept.empty:
        return None
    qi = (kept["year"] * 4 + (kept["quarter"] - 1)).astype(int)
    syms = sorted(set(kept["symbol"]))
    index = {s: i for i, s in enumerate(syms)}
    q0, q1 = int(qi.min()), int(qi.max())
    shape = (len(syms), q1 - q0 + 1)
    real = np.zeros(shape, dtype=bool)
    p = np.full(shape, np.nan)
    s = np.full(shape, np.nan)
    # A repeated (symbol, quarter) keeps the latest fetch (the pass reports the count).
    ordered = kept.assign(_qi=qi).sort_values("fetched_at", na_position="first", kind="stable")
    r_idx = ordered["symbol"].map(index).to_numpy(dtype=int)
    c_idx = ordered["_qi"].to_numpy(dtype=int) - q0
    real[r_idx, c_idx] = True
    p[r_idx, c_idx] = ordered["total_purchases"].to_numpy(dtype=float)
    s[r_idx, c_idx] = ordered["total_sales"].to_numpy(dtype=float)
    return _Panel(index, q0, real, p, s)


def _at_rebalance(panel: Optional[_Panel], names: Sequence[str], newest: int,
                  params: L10Params) -> Dict[str, Any]:
    """Coverage and flags for ``names`` at one rebalance (newest usable
    quarter ``newest``). Only quarters up to ``newest`` are read."""
    n = len(names)
    zero = {"universe": n, "with_real_row": 0, "measured": 0, "purchase": 0, "net_buying": 0,
            "abnormal_selling": 0, "no_row_measured_zero": 0, "nan_count_unmeasured": 0}
    if panel is None or n == 0:
        return zero
    k = params.history_quarters
    with_real = measured = purchase = net_buy = sell = no_row_zero = nan_unmeasured = 0
    top = newest - panel.q0  # column of the newest usable quarter (may lie past the panel's end)
    for name in names:
        r = panel.symbols.get(name)
        if r is None:
            continue
        hi = min(top, panel.real.shape[1] - 1)
        if hi < 0:
            continue
        if panel.real[r, : hi + 1].any():  # a row dated after `newest` is never read: hi <= top
            with_real += 1
        else:
            continue
        lo = max(0, top - k)
        prev_cols = range(lo, min(top, panel.real.shape[1]))
        has_prev = any(panel.real[r, c] for c in prev_cols if 0 <= c < panel.real.shape[1])
        cur_row = 0 <= top < panel.real.shape[1] and bool(panel.real[r, top])
        if cur_row:
            pv, sv = panel.purchases[r, top], panel.sales[r, top]
            if not (math.isfinite(pv) and math.isfinite(sv)):
                nan_unmeasured += 1
                continue
        elif has_prev:
            pv = sv = 0.0
            no_row_zero += 1
        else:
            continue  # unmeasured: no row now and none in the previous 8 quarters
        measured += 1
        purchase += pv > 0
        net_buy += (pv >= params.net_buy_min_purchases) and (pv > sv)
        if has_prev and sv >= params.abnormal_sell_min_sales and pv == 0:
            window = []
            real_quarters = 0
            for c in range(top - k, top):
                if 0 <= c < panel.real.shape[1] and panel.real[r, c]:
                    v = panel.sales[r, c]
                    if math.isfinite(v):
                        window.append(float(v))
                        real_quarters += 1
                else:
                    window.append(0.0)  # measured no activity (the symbol passed the sparsity rule)
            if (window and real_quarters >= params.abnormal_sell_min_history_quarters
                    and sv >= params.abnormal_sell_multiple * float(np.median(window))):
                sell += 1
    return {"universe": n, "with_real_row": with_real, "measured": measured, "purchase": int(purchase),
            "net_buying": int(net_buy), "abnormal_selling": int(sell),
            "no_row_measured_zero": no_row_zero, "nan_count_unmeasured": nan_unmeasured}


def coverage_by_rebalance(export: pd.DataFrame, universe: Dict[pd.Timestamp, Sequence[str]],
                          params: L10Params = L10Params()) -> List[Dict[str, Any]]:
    """One row per rebalance: counts of universe names with a real row, the
    measured symbol-quarters and each flag. Rows usable at a later date are
    never read for an earlier one (the per-date junk filter, rule 4)."""
    out: List[Dict[str, Any]] = []
    days = sorted(universe)
    for day in days:
        newest = usable_quarter(day, params.min_lag_days)
        reasons = classify_rows(export, day, params)
        panel = _panel(export[reasons == ""])
        rec = _at_rebalance(panel, list(universe[day]), newest, params)
        out.append({"date": pd.Timestamp(day).strftime("%Y-%m-%d"), "year": int(pd.Timestamp(day).year),
                    "quarter": quarter_label(newest), **rec})
    return out


def coverage_by_year(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Per rebalance year: the share of universe names with any real row
    (mean over the year's rebalances), the shares of measured symbol-quarters
    with a purchase and with each flag (pooled), and the flagged names per
    rebalance (mean and median)."""
    out = []
    for year in sorted({r["year"] for r in rows}):
        rs = [r for r in rows if r["year"] == year]
        meas = sum(r["measured"] for r in rs)

        def share(key: str) -> Optional[float]:
            return (sum(r[key] for r in rs) / meas) if meas else None

        uni = [r["universe"] for r in rs]
        out.append({
            "year": year, "rebalances": len(rs),
            "universe_mean": float(np.mean(uni)) if uni else None,
            "with_real_row": float(np.mean([r["with_real_row"] / r["universe"] for r in rs if r["universe"]]))
            if any(r["universe"] for r in rs) else None,
            "measured_share": float(np.mean([r["measured"] / r["universe"] for r in rs if r["universe"]]))
            if any(r["universe"] for r in rs) else None,
            "measured": int(meas),
            "purchase": share("purchase"), "net_buying": share("net_buying"),
            "abnormal_selling": share("abnormal_selling"),
            "net_buying_per_rebalance_mean": float(np.mean([r["net_buying"] for r in rs])),
            "net_buying_per_rebalance_median": float(np.median([r["net_buying"] for r in rs])),
            "abnormal_selling_per_rebalance_mean": float(np.mean([r["abnormal_selling"] for r in rs])),
            "abnormal_selling_per_rebalance_median": float(np.median([r["abnormal_selling"] for r in rs])),
            "every_rebalance_has_a_measured_name": all(r["measured"] > 0 for r in rs),
            "every_rebalance_half_measured": all(
                r["universe"] > 0 and r["measured"] / r["universe"] >= STOP_MIN_MEASURED_SHARE for r in rs),
        })
    return out


# ---------------------------------------------------------------------------
# Does FMP omit quarters with no transactions?
# ---------------------------------------------------------------------------

def omission_check(export: pd.DataFrame, as_of: Any, params: L10Params = L10Params()) -> Dict[str, Any]:
    """For symbols with real rows, the quarters inside each symbol's own span
    (first to last real row, nothing after the newest quarter usable at
    ``as_of``): how many have no row, how many have a row, and how many of
    those rows say zero purchases and zero sales (both present). A symbol's
    quarters outside its span are not counted (it may not have existed)."""
    reasons = classify_rows(export, as_of, params)
    kept = export[reasons == ""]
    if kept.empty:
        return {"symbols": 0, "in_span": 0, "present": 0, "missing": 0, "present_zero": 0,
                "present_nan_counts": 0, "missing_share": None, "present_zero_share": None, "by_year": []}
    qi = (kept["year"] * 4 + (kept["quarter"] - 1)).astype(int)
    frame = kept.assign(qi=qi).drop_duplicates(["symbol", "qi"], keep="last")
    totals = {"in_span": 0, "present": 0, "present_zero": 0, "present_nan_counts": 0}
    by_year: Dict[int, Dict[str, int]] = {}
    for _, g in frame.groupby("symbol"):
        have = dict(zip(g["qi"], zip(g["total_purchases"], g["total_sales"])))
        for q in range(int(g["qi"].min()), int(g["qi"].max()) + 1):
            y = by_year.setdefault(q // 4, {"in_span": 0, "present": 0, "missing": 0, "present_zero": 0})
            y["in_span"] += 1
            totals["in_span"] += 1
            if q not in have:
                y["missing"] += 1
                continue
            y["present"] += 1
            totals["present"] += 1
            pv, sv = have[q]
            if not (math.isfinite(pv) and math.isfinite(sv)):
                totals["present_nan_counts"] += 1
            elif pv == 0 and sv == 0:
                y["present_zero"] += 1
                totals["present_zero"] += 1
    missing = totals["in_span"] - totals["present"]
    return {
        "symbols": int(frame["symbol"].nunique()), **totals, "missing": missing,
        "missing_share": (missing / totals["in_span"]) if totals["in_span"] else None,
        "present_zero_share": (totals["present_zero"] / totals["present"]) if totals["present"] else None,
        "by_year": [{"year": y, **v} for y, v in sorted(by_year.items())],
    }


# ---------------------------------------------------------------------------
# The STOP rule
# ---------------------------------------------------------------------------

def stop_rule(rows: Sequence[Dict[str, Any]], by_year: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """The registered STOP: fewer than 8 usable years, or a median under 25
    flagged names per quarter. The 25 is the entry tilt's net-buying flag and
    decides ``stop``; the same figure is stated for the abnormal-selling flag
    (``exit_flag_median_below_25``), which is informational. Medians run over
    every rebalance. Also the exit-flag kill rule's firing rate (flagged share
    of measured symbol-quarters, pooled; the registration kills below 1% or
    above 25%)."""
    usable_years = [y["year"] for y in by_year if y["every_rebalance_half_measured"]]
    nb = [r["net_buying"] for r in rows]
    sl = [r["abnormal_selling"] for r in rows]
    nb_med = float(np.median(nb)) if nb else None
    sl_med = float(np.median(sl)) if sl else None
    measured = sum(r["measured"] for r in rows)
    sell_rate = (sum(sl) / measured) if measured else None
    nb_rate = (sum(nb) / measured) if measured else None
    reasons = []
    if len(usable_years) < STOP_MIN_USABLE_YEARS:
        reasons.append(f"fewer than {STOP_MIN_USABLE_YEARS} usable years ({len(usable_years)})")
    if nb_med is None or nb_med < STOP_MIN_FLAGGED_MEDIAN:
        reasons.append(f"median net-buying names per quarter below {STOP_MIN_FLAGGED_MEDIAN} "
                       f"({'unavailable' if nb_med is None else f'{nb_med:g}'})")
    return {
        "stop": bool(reasons), "reasons": reasons,
        "usable_years": len(usable_years), "usable_year_list": usable_years,
        "min_usable_years": STOP_MIN_USABLE_YEARS, "min_measured_share": STOP_MIN_MEASURED_SHARE,
        "min_flagged_median": STOP_MIN_FLAGGED_MEDIAN,
        "net_buying_median_per_quarter": nb_med, "abnormal_selling_median_per_quarter": sl_med,
        "entry_flag_median_below_25": nb_med is None or nb_med < STOP_MIN_FLAGGED_MEDIAN,
        "exit_flag_median_below_25": sl_med is None or sl_med < STOP_MIN_FLAGGED_MEDIAN,
        "rebalances": len(rows),
        "net_buying_rate": nb_rate, "abnormal_selling_rate": sell_rate,
        "exit_flag_rate_outside_1_to_25_percent": (sell_rate is None or sell_rate < 0.01 or sell_rate > 0.25),
    }


def duplicate_count(export: pd.DataFrame, as_of: Any, params: L10Params = L10Params()) -> int:
    """Kept rows repeating a (symbol, year, quarter)."""
    kept = export[classify_rows(export, as_of, params) == ""]
    return int(kept.duplicated(["symbol", "year", "quarter"]).sum())


def export_summary(export: pd.DataFrame) -> Dict[str, Any]:
    src = export["source"].value_counts().to_dict()
    return {
        "rows": int(len(export)), "symbols": int(export["symbol"].nunique()),
        "sentinel_rows": int((export["source"] == SENTINEL_SOURCE).sum()),
        "sources": {str(k): int(v) for k, v in src.items()},
        "null_total_purchases": int(export["total_purchases"].isna().sum()),
        "null_total_sales": int(export["total_sales"].isna().sum()),
    }
