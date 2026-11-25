"""
validation/lab_quality.py
=========================
Study L3 of the paper lab (``docs/experiments/l3_quality.md``): a
sector-neutral quality composite against the current Multifactor rule, both
rebalanced quarterly on the point-in-time lab universe, net of per-trade
costs. Pure functions; ``scripts/lab_backtest.py`` loads the data and calls
:func:`build_l3_books`.

The two arms differ only in the selection signal
--------------------------------------------------
Both arms rank the lab universe at the last session of December, March,
June and September (the signal day), fill at the next session's close (the
first session of January, April, July and October), hold equal weights,
and use the same buy/hold band: enter in the top 20%, sell only below the
top 40%. The study file's dated note of 2026-11-25 (phase 1) explains why
the control keeps the band and drops the Multifactor adapter's SPY trend
overlay: the study says the selection signal is the one thing that differs.

* **quality** (treatment). Within each sector peer group, four inputs are
  z-scored separately and averaged over the ones a name has:

  - gross profitability, gross profit / total assets (Novy-Marx 2013), and
  - accrual quality, -(net income - operating cash flow) / total assets
    (Sloan 1996), both from SEC EDGAR XBRL facts as of their filed date
    (``data/sneqr_quality_facts.py``, the same code the SNEQR adapter uses);
  - low leverage, -(long-term debt / equity), and
  - low earnings volatility, minus the standard deviation of the changes in
    earnings yield (trailing-twelve-month diluted EPS / price) across the
    last 8 distinct reported EPS values, both from the point-in-time
    ``fundamentals_history`` rows.

* **multifactor** (control). The ``multifactor_lowvol_size`` adapter's
  composite: the cross-sectional z-score (winsorized at +/-3) of minus the
  60-session realized volatility, averaged with that of minus log market
  cap. Market cap comes from the latest point-in-time fundamentals row, not
  the adapter's current share count (which would look ahead).

Point in time, and how each input is dated
-------------------------------------------
On signal day d an input may use only what was public by d's close:

* EDGAR ratios: the row with the latest SEC ``filed`` date on or before d.
* Fundamentals rows: ``report_date <= d`` and the row was written
  (``as_of``) on or before d, the same rule as
  ``HistoricalStore.get_fundamentals_asof``.
* Prices: closes on or before d.

Nothing is ever filled in: a name missing an input is ranked on the inputs
it has, and a name missing every input is left out (CONSTRAINT #4).

Why earnings yield, not EPS, for the volatility input
------------------------------------------------------
The study's wording is "the sd of the last 8 reported quarterly EPS values'
changes". Two things in the stored data make raw EPS changes misleading, and
both were settled before any backtest data was read (dated note in
``l3_quality.md``):

1. ``fundamentals_history.eps`` is trailing-twelve-month diluted EPS, one
   row per filing, so several rows can repeat the same value. Repeats are
   dropped, keeping one value per distinct report.
2. EPS is in dollars per share, so a $500 stock's EPS moves in bigger steps
   than a $20 stock's with the same business risk, and a stock split
   changes the units between two reports. Dividing each EPS by the
   as-traded (non-split-adjusted) close on its report date gives earnings
   yield, which has no units and does not jump at a split.
"""
from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation.lab_books import (
    TRADING_DAYS_PER_YEAR,
    _equal_weights,
    banded_selection,
    fill_days,
    random_selection,
    rank_members,
    simulate_book,
)

#: The four quality inputs, in report order.
QUALITY_INPUTS: Tuple[str, ...] = ("gross_profitability", "accrual_ratio", "leverage", "earnings_vol")
#: The two multifactor inputs.
MULTIFACTOR_INPUTS: Tuple[str, ...] = ("low_vol", "size")
#: Columns a fundamentals-rows frame must carry.
FUNDAMENTALS_COLUMNS: Tuple[str, ...] = ("report_date", "as_of_day", "eps", "debt_to_equity", "market_cap")
#: Calendar months whose last session is a signal day.
REBALANCE_MONTHS: Tuple[int, ...] = (3, 6, 9, 12)


@dataclass(frozen=True)
class L3Params:
    """L3's constants (``docs/experiments/l3_quality.md``). Fixed now."""

    enter_frac: float = 0.2
    exit_frac: float = 0.4
    #: Sessions of daily returns behind the multifactor low-vol input.
    low_vol_window: int = 60
    #: Distinct reported EPS values behind the earnings-volatility input.
    eps_reports: int = 8
    #: An input is z-scored within a peer group only when at least this many
    #: names have it (``signals/sector_quality_rank.py::MIN_SECTOR_SIZE``).
    min_group_values: int = 5
    winsor: float = 3.0
    #: A standard deviation below this is noise, not dispersion (CLAUDE.md's
    #: degenerate-std guard convention).
    min_std: float = 1e-12
    #: Days a price may be carried to price an old EPS report.
    max_price_staleness_days: int = 7


# ---------------------------------------------------------------------------
# z-scores
# ---------------------------------------------------------------------------

def zscore(values: pd.Series, *, winsor: float = 3.0, min_values: int = 2,
           min_std: float = 1e-12) -> pd.Series:
    """Cross-sectional z-score over the finite values, winsorized at
    +/-``winsor``. All NaN when fewer than ``min_values`` values are finite
    or their spread is degenerate (never a confident score from noise)."""
    x = pd.Series(values, dtype=float).replace([np.inf, -np.inf], np.nan)
    finite = x.dropna()
    out = pd.Series(np.nan, index=x.index, dtype=float)
    if len(finite) < max(2, int(min_values)):
        return out
    sd = float(finite.std(ddof=1))
    if not math.isfinite(sd) or sd < min_std:
        return out
    z = (finite - float(finite.mean())) / sd
    out.loc[z.index] = z.clip(-winsor, winsor)
    return out


def _mean_of_available(frame: pd.DataFrame) -> pd.Series:
    """Row mean over the finite columns; NaN where a row has none."""
    with np.errstate(invalid="ignore"), warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Mean of empty slice")
        vals = np.nanmean(frame.to_numpy(dtype=float), axis=1) if frame.shape[1] else np.full(len(frame), np.nan)
    return pd.Series(vals, index=frame.index, dtype=float)


def sector_neutral_composite(inputs: pd.DataFrame, groups: Mapping[str, Sequence[str]],
                             params: L3Params = L3Params()) -> pd.Series:
    """The quality composite: each input z-scored within each peer group,
    then averaged over the inputs a name has.

    ``inputs`` is indexed by symbol with one column per input (higher is
    better). A symbol in no group gets no score. An input with fewer than
    ``params.min_group_values`` finite values in a group is skipped for that
    group (banks have no gross profit line, for example), so the group's
    names are ranked on the inputs they do have.
    """
    z_parts: List[pd.DataFrame] = []
    for members in groups.values():
        names = [m for m in members if m in inputs.index]
        if not names:
            continue
        sub = inputs.loc[names]
        z = pd.DataFrame({c: zscore(sub[c], winsor=params.winsor, min_values=params.min_group_values,
                                    min_std=params.min_std) for c in inputs.columns}, index=names)
        z_parts.append(z)
    if not z_parts:
        return pd.Series(dtype=float)
    z_all = pd.concat(z_parts)
    z_all = z_all[~z_all.index.duplicated(keep="first")]
    return _mean_of_available(z_all).dropna()


def multifactor_composite(inputs: pd.DataFrame, params: L3Params = L3Params()) -> pd.Series:
    """The Multifactor composite: each input z-scored across all names
    (``scripts/refresh_validations.py::_xsec_zscore``), then averaged over
    the inputs a name has; a name with neither is left out."""
    z = pd.DataFrame({c: zscore(inputs[c], winsor=params.winsor, min_std=params.min_std)
                      for c in inputs.columns}, index=inputs.index)
    return _mean_of_available(z).dropna()


# ---------------------------------------------------------------------------
# Point-in-time inputs
# ---------------------------------------------------------------------------

def edgar_inputs_asof(facts: Mapping[str, pd.DataFrame], symbols: Iterable[str],
                      day: pd.Timestamp) -> pd.DataFrame:
    """Gross profitability and accrual ratio from each symbol's EDGAR rows
    (indexed by SEC filed date): the latest row filed on or before ``day``."""
    day = pd.Timestamp(day)
    rows: Dict[str, Dict[str, float]] = {}
    for sym in symbols:
        frame = facts.get(sym)
        gp = acc = float("nan")
        if frame is not None and not frame.empty:
            seen = frame.loc[:day]
            if not seen.empty:
                last = seen.iloc[-1]
                gp = float(pd.to_numeric(last.get("gross_profitability"), errors="coerce"))
                acc = float(pd.to_numeric(last.get("accrual_ratio"), errors="coerce"))
        rows[str(sym)] = {"gross_profitability": gp, "accrual_ratio": acc}
    return pd.DataFrame.from_dict(rows, orient="index", columns=["gross_profitability", "accrual_ratio"])


def visible_reports(rows: Optional[pd.DataFrame], day: pd.Timestamp) -> pd.DataFrame:
    """One row per report date that was public and written by ``day``
    (``report_date <= day`` and ``as_of_day <= day``), keeping the latest
    write of each report, oldest report first."""
    if rows is None or rows.empty:
        return pd.DataFrame(columns=list(FUNDAMENTALS_COLUMNS))
    day = pd.Timestamp(day)
    r = rows[(rows["report_date"] <= day) & (rows["as_of_day"] <= day)]
    if r.empty:
        return r
    # Whole rows, never groupby().last(), which would mix columns of
    # different writes by skipping NaN cells.
    r = r.sort_values(["report_date", "as_of_day"], kind="mergesort")
    return r.drop_duplicates("report_date", keep="last").reset_index(drop=True)


def _price_on(raw_close: Optional[pd.Series], day: pd.Timestamp, max_days: int) -> Optional[float]:
    """The as-traded close on ``day`` or the last session before it, at most
    ``max_days`` calendar days earlier."""
    if raw_close is None:
        return None
    s = raw_close.loc[:pd.Timestamp(day)].dropna()
    if s.empty or (pd.Timestamp(day) - pd.Timestamp(s.index[-1])).days > max_days:
        return None
    p = float(s.iloc[-1])
    return p if math.isfinite(p) and p > 0 else None


def earnings_yield_volatility(reports: pd.DataFrame, raw_close: Optional[pd.Series],
                              params: L3Params = L3Params()) -> float:
    """Standard deviation of the changes in earnings yield across the last
    ``params.eps_reports`` distinct reported EPS values (see the module
    docstring). NaN unless all of them can be priced."""
    if reports is None or reports.empty:
        return float("nan")
    r = reports[["report_date", "eps"]].dropna()
    r = r[np.isfinite(r["eps"].astype(float))]
    if r.empty:
        return float("nan")
    eps = r["eps"].astype(float)
    r = r[eps.ne(eps.shift(1))]  # a repeated TTM value is the same report carried again
    r = r.iloc[-params.eps_reports:]
    if len(r) < params.eps_reports:
        return float("nan")
    ey: List[float] = []
    for rd, e in zip(r["report_date"], r["eps"].astype(float)):
        p = _price_on(raw_close, rd, params.max_price_staleness_days)
        if p is None:
            return float("nan")
        ey.append(e / p)
    sd = float(np.std(np.diff(ey), ddof=1))
    return sd if math.isfinite(sd) else float("nan")


def fundamentals_inputs_asof(rows: Mapping[str, pd.DataFrame], raw_close: pd.DataFrame,
                             symbols: Iterable[str], day: pd.Timestamp,
                             params: L3Params = L3Params()) -> pd.DataFrame:
    """Leverage, earnings volatility (both signed so higher is better) and
    market cap for each symbol as of ``day``."""
    out: Dict[str, Dict[str, float]] = {}
    for sym in symbols:
        rep = visible_reports(rows.get(sym), day)
        lev = mcap = ev = float("nan")
        if not rep.empty:
            last = rep.iloc[-1]
            de = pd.to_numeric(last.get("debt_to_equity"), errors="coerce")
            if pd.notna(de) and math.isfinite(float(de)):
                lev = -float(de)
            mc = pd.to_numeric(last.get("market_cap"), errors="coerce")
            if pd.notna(mc) and math.isfinite(float(mc)) and float(mc) > 0:
                mcap = float(mc)
            col = raw_close[sym] if sym in raw_close.columns else None
            vol = earnings_yield_volatility(rep, col, params)
            ev = -vol if math.isfinite(vol) else float("nan")
        out[str(sym)] = {"leverage": lev, "earnings_vol": ev, "market_cap": mcap}
    return pd.DataFrame.from_dict(out, orient="index", columns=["leverage", "earnings_vol", "market_cap"])


def low_vol_asof(closes: pd.DataFrame, symbols: Iterable[str], day: pd.Timestamp,
                 window: int = 60) -> pd.Series:
    """Minus the annualized standard deviation of each symbol's last
    ``window`` daily returns ending on ``day``; NaN with fewer."""
    syms = [s for s in symbols if s in closes.columns]
    block = closes.loc[:pd.Timestamp(day), syms].iloc[-(window + 1):]
    rets = block.pct_change().iloc[1:]
    ok = rets.notna().sum() >= window
    sd = rets.std(ddof=1) * math.sqrt(TRADING_DAYS_PER_YEAR)
    out = pd.Series(np.nan, index=[str(s) for s in symbols], dtype=float)
    good = sd[ok].replace([np.inf, -np.inf], np.nan).dropna()
    out.loc[[str(s) for s in good.index]] = -good.to_numpy()
    return out


def multifactor_inputs_asof(closes: pd.DataFrame, fundamentals: pd.DataFrame,
                            symbols: Sequence[str], day: pd.Timestamp,
                            params: L3Params = L3Params()) -> pd.DataFrame:
    """The control's two inputs as of ``day``: low volatility and small
    size (minus log market cap)."""
    low_vol = low_vol_asof(closes, symbols, day, params.low_vol_window)
    mcap = fundamentals.reindex([str(s) for s in symbols])["market_cap"]
    with np.errstate(divide="ignore", invalid="ignore"):
        size = -np.log(mcap.where(mcap > 0))
    return pd.DataFrame({"low_vol": low_vol, "size": size}, index=[str(s) for s in symbols])


# ---------------------------------------------------------------------------
# The books
# ---------------------------------------------------------------------------

def _default_peer_groups(sector_by_ticker: Mapping[str, Any]) -> Dict[str, List[str]]:
    from signals.sector_quality_rank import sector_peer_groups

    return sector_peer_groups(sector_by_ticker)


def build_l3_books(
    closes: pd.DataFrame,
    raw_close: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    edgar_facts: Mapping[str, pd.DataFrame],
    fundamentals: Mapping[str, pd.DataFrame],
    sector_of: Mapping[str, str],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L3Params = L3Params(),
    exec_lag: int = 1,
    peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None,
    min_start: Optional[pd.Timestamp] = None,
) -> Dict[str, Any]:
    """Build L3's two arms and the shared random control.

    ``universe`` maps each quarterly signal day to its members (from
    ``lab_books.pit_universe``). ``edgar_facts`` maps symbol to its EDGAR
    ratio rows (indexed by filed date); ``fundamentals`` maps symbol to its
    rows with :data:`FUNDAMENTALS_COLUMNS` (dates as Timestamps). ``closes``
    are dividend-adjusted (returns, low volatility); ``raw_close`` is as
    traded (pricing old EPS reports).

    The comparison starts at the first fill where both arms hold names, and
    not before ``min_start`` (the study's 2010 start). Returns the books, the
    comparison start, and a per-rebalance coverage log.
    """
    peer_groups_fn = peer_groups_fn or _default_peer_groups
    cal = pd.DatetimeIndex(closes.index)
    signals = sorted(pd.Timestamp(s) for s in universe)
    fills = fill_days(cal, signals, exec_lag)

    q_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    m_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    c_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    q_held: List[str] = []
    m_held: List[str] = []
    coverage: List[Dict[str, Any]] = []
    for s in signals:
        if s not in fills:
            continue
        members = [str(m) for m in universe[s] if str(m) in closes.columns]
        if not members:
            continue
        edgar = edgar_inputs_asof(edgar_facts, members, s)
        fund = fundamentals_inputs_asof(fundamentals, raw_close, members, s, params)
        q_inputs = pd.concat([edgar, fund[["leverage", "earnings_vol"]]], axis=1)[list(QUALITY_INPUTS)]
        groups = peer_groups_fn({m: sector_of.get(m) for m in members})
        q_score = sector_neutral_composite(q_inputs, groups, params)
        m_inputs = multifactor_inputs_asof(closes, fund, members, s, params)
        m_score = multifactor_composite(m_inputs, params)

        q_ranked = rank_members(q_score, members)
        m_ranked = rank_members(m_score, members)
        q_held = banded_selection(q_ranked, q_held, params.enter_frac, params.exit_frac) if q_ranked else []
        m_held = banded_selection(m_ranked, m_held, params.enter_frac, params.exit_frac) if m_ranked else []
        f = fills[s]
        q_sched[f] = _equal_weights(q_held)
        m_sched[f] = _equal_weights(m_held)
        c_sched[f] = _equal_weights(random_selection(universe[s], s))

        in_group = {m for g in groups.values() for m in g}
        row: Dict[str, Any] = {
            "signal_day": s.strftime("%Y-%m-%d"),
            "members": len(members),
            "in_sector_group": len(in_group & set(members)),
            "quality_ranked": len(q_ranked),
            "multifactor_ranked": len(m_ranked),
            "quality_held": len(q_held),
            "multifactor_held": len(m_held),
        }
        for c in QUALITY_INPUTS:
            row[c] = int(q_inputs[c].notna().sum())
        for c in MULTIFACTOR_INPUTS:
            row[c] = int(m_inputs[c].notna().sum())
        coverage.append(row)

    books = {
        "quality": simulate_book("quality", closes, q_sched, cost_model, sleeve_cash),
        "multifactor": simulate_book("multifactor", closes, m_sched, cost_model, sleeve_cash),
        "control": simulate_book("control", closes, c_sched, cost_model, sleeve_cash),
    }
    both = [f for f in sorted(q_sched) if q_sched[f] and m_sched.get(f)]
    if min_start is not None:
        both = [f for f in both if f >= pd.Timestamp(min_start)]
    start = both[0] if both else None
    return {"books": books, "comparison_start": start, "coverage": coverage, "params": params}


def coverage_by_year(coverage: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Each input's share of universe members that had it, averaged over a
    year's rebalances: the table the study file asks to record before the
    result is read."""
    if not coverage:
        return []
    frame = pd.DataFrame(list(coverage))
    frame["year"] = pd.to_datetime(frame["signal_day"]).dt.year
    out: List[Dict[str, Any]] = []
    for year, g in frame.groupby("year"):
        row: Dict[str, Any] = {"year": int(year), "rebalances": int(len(g)),
                               "members": float(g["members"].mean())}
        denom = g["members"].replace(0, np.nan)
        for c in ("in_sector_group", "quality_ranked", "multifactor_ranked") + QUALITY_INPUTS + MULTIFACTOR_INPUTS:
            row[c] = float((g[c] / denom).mean())
        out.append(row)
    return out
