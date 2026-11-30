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

A row can be written (or rewritten) after a later split, with its EPS in
post-split units. So each report's price is moved into the units of the
day its row was written: the as-traded close on the report date times the
split factor between the two dates (:func:`split_index`). For a row
written before any later split the factor is 1.

Code review fixes (dated note of 2026-11-25 in ``l3_quality.md``)
-----------------------------------------------------------------
* A quality name's composite is the mean of its z-scores divided by the
  spread a mean over its own set of inputs has, from the inputs' measured
  correlations that day, so a name with fewer inputs is not more likely to
  land in the tails. The control keeps the production plain mean.
* An input whose source row is older than ``max_input_age_days`` on the
  signal day is missing, not carried.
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
    #: An EDGAR filing or fundamentals report older than this on the signal
    #: day is too old to rank on (a 10-K cycle plus its filing lag).
    max_input_age_days: int = 400
    #: Names that must hold both of two inputs before their correlation is
    #: measured for :func:`count_balanced_mean`.
    min_pair_values: int = 30
    #: A day whose as-traded move differs from its adjusted move by more
    #: than this factor (either way) is a split, not a dividend.
    split_threshold: float = 1.25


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


def count_balanced_mean(z: pd.DataFrame, params: L3Params = L3Params()) -> pd.Series:
    """Each row's mean z-score, divided by the standard deviation that a
    mean over that row's own set of inputs has across the cross-section.

    The mean of k z-scores has a smaller spread than one z-score when
    k > 1 (by how much depends on how correlated the inputs are), so a
    plain mean puts names with fewer inputs in the tails more often, and
    selection would follow which data is missing. For a name with input
    set S the spread of its mean is ``sqrt(sum_{i,j in S} rho_ij) / |S|``,
    with each correlation ``rho_ij`` measured on that day's names that have
    both inputs, so the scale is estimated on the whole cross-section, not
    on the few names that share an input set. Nothing is re-centred: the
    z-scores are already centred input by input.

    A pair of inputs held together by fewer than
    ``params.min_pair_values`` names has no measured correlation, so a name
    needing it gets no score (never a guessed one).
    """
    if z.empty:
        return pd.Series(dtype=float)
    vals = z.to_numpy(dtype=float)
    have = np.isfinite(vals)
    cols = z.shape[1]
    rho = np.full((cols, cols), np.nan)
    for i in range(cols):
        rho[i, i] = 1.0
        for j in range(i + 1, cols):
            both = have[:, i] & have[:, j]
            if int(both.sum()) < params.min_pair_values:
                continue
            a, b = vals[both, i], vals[both, j]
            if a.std() < params.min_std or b.std() < params.min_std:
                continue
            rho[i, j] = rho[j, i] = float(np.corrcoef(a, b)[0, 1])
    mean = _mean_of_available(z).to_numpy(dtype=float)
    out = np.full(len(z), np.nan)
    cache: Dict[Tuple[bool, ...], float] = {}
    for r in range(len(z)):
        key = tuple(bool(x) for x in have[r])
        k = sum(key)
        if k == 0 or not math.isfinite(mean[r]):
            continue
        if key not in cache:
            idx = [c for c in range(cols) if key[c]]
            block = rho[np.ix_(idx, idx)]
            total = float(block.sum()) if np.isfinite(block).all() else float("nan")
            cache[key] = math.sqrt(total) / k if math.isfinite(total) and total > 0 else float("nan")
        sd = cache[key]
        if math.isfinite(sd) and sd >= params.min_std:
            out[r] = mean[r] / sd
    return pd.Series(out, index=z.index, dtype=float).dropna()


def sector_neutral_composite(inputs: pd.DataFrame, groups: Mapping[str, Sequence[str]],
                             params: L3Params = L3Params()) -> pd.Series:
    """The quality composite: each input z-scored within each peer group,
    then averaged over the inputs a name has, with each input count given
    the same spread (:func:`count_balanced_mean`).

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
    return count_balanced_mean(z_all, params)


def multifactor_composite(inputs: pd.DataFrame, params: L3Params = L3Params()) -> pd.Series:
    """The Multifactor composite exactly as the production adapter builds
    it: each input z-scored across all names
    (``scripts/refresh_validations.py::_xsec_zscore``), then a plain mean
    over the inputs a name has; a name with neither is left out.

    The control is the current rule, so it keeps the plain mean even though
    a one-input name's score has a wider spread (the study's dated note of
    2026-11-25, code review). The quality arm, which is the new design, gets
    the balanced mean."""
    z = pd.DataFrame({c: zscore(inputs[c], winsor=params.winsor, min_std=params.min_std)
                      for c in inputs.columns}, index=inputs.index)
    return _mean_of_available(z).dropna()


# ---------------------------------------------------------------------------
# Point-in-time inputs
# ---------------------------------------------------------------------------

def edgar_inputs_asof(facts: Mapping[str, pd.DataFrame], symbols: Iterable[str],
                      day: pd.Timestamp, max_age_days: Optional[int] = None) -> pd.DataFrame:
    """Gross profitability and accrual ratio from each symbol's EDGAR rows
    (indexed by SEC filed date): the latest row filed on or before ``day``,
    and missing when that filing is more than ``max_age_days`` old."""
    day = pd.Timestamp(day)
    rows: Dict[str, Dict[str, float]] = {}
    for sym in symbols:
        frame = facts.get(sym)
        gp = acc = float("nan")
        if frame is not None and not frame.empty:
            seen = frame.loc[:day]
            fresh = (not seen.empty and (max_age_days is None
                     or (day - pd.Timestamp(seen.index[-1])).days <= int(max_age_days)))
            if fresh:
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


def split_index(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                threshold: float = 1.25) -> pd.DataFrame:
    """Cumulative split factor per symbol, dates by symbols.

    On each session the as-traded move divided by the adjusted move is 1 on
    an ordinary day, a little under 1 on an ex-dividend day, and the split
    ratio on a split day (0.25 for a 4-for-1). Ratios beyond ``threshold``
    either way are splits; the index is their running product, so a price
    on day r in the share units of day a is ``raw[r] * C[a] / C[r]``.
    Missing closes are carried, so a split inside a gap is still seen.
    """
    cols = [c for c in raw_close.columns if c in adj_close.columns]
    raw = raw_close[cols].astype(float).where(raw_close[cols] > 0).ffill()
    adj = adj_close.reindex(raw.index)[cols].astype(float).where(lambda x: x > 0).ffill()
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = (raw / raw.shift(1)) / (adj / adj.shift(1))
    ratio = ratio.replace([np.inf, -np.inf], np.nan)
    is_split = (ratio > threshold) | (ratio < 1.0 / threshold)
    factor = ratio.where(is_split, 1.0).fillna(1.0)
    return factor.cumprod()


def earnings_yield_volatility(reports: pd.DataFrame, raw_close: Optional[pd.Series],
                              params: L3Params = L3Params(),
                              splits: Optional[pd.Series] = None) -> float:
    """Standard deviation of the changes in earnings yield across the last
    ``params.eps_reports`` distinct reported EPS values (see the module
    docstring). Each report's price is put in the share units of the day
    its row was written, using ``splits`` (:func:`split_index`) when given.
    NaN unless all of them can be priced."""
    if reports is None or reports.empty:
        return float("nan")
    k = int(params.eps_reports)
    rd = pd.to_datetime(reports["report_date"]).to_numpy(dtype="datetime64[ns]")
    eps = pd.to_numeric(reports["eps"], errors="coerce").to_numpy(dtype=float)
    wd = (pd.to_datetime(reports["as_of_day"]).to_numpy(dtype="datetime64[ns]")
          if "as_of_day" in reports.columns else rd.copy())
    ok = ~np.isnat(rd) & np.isfinite(eps)
    rd, eps, wd = rd[ok], eps[ok], wd[ok]
    if len(eps) == 0:
        return float("nan")
    # A repeated TTM value is the same report carried again.
    keep = np.ones(len(eps), dtype=bool)
    keep[1:] = eps[1:] != eps[:-1]
    rd, eps, wd = rd[keep][-k:], eps[keep][-k:], wd[keep][-k:]
    if len(eps) < k or raw_close is None or len(raw_close) == 0:
        return float("nan")
    px = raw_close.dropna() if raw_close.hasnans else raw_close
    px_days = px.index.to_numpy(dtype="datetime64[ns]")
    px_vals = px.to_numpy(dtype=float)
    # Binary search for every report at once: this runs for every name at
    # every rebalance.
    i = np.searchsorted(px_days, rd, side="right") - 1
    if (i < 0).any():
        return float("nan")
    stale = (rd - px_days[i]) > np.timedelta64(int(params.max_price_staleness_days), "D")
    price = px_vals[i]
    if stale.any() or not np.all(np.isfinite(price) & (price > 0)):
        return float("nan")
    if splits is not None and len(splits):
        s_days = splits.index.to_numpy(dtype="datetime64[ns]")
        s_vals = splits.to_numpy(dtype=float)

        def at(days: np.ndarray) -> np.ndarray:
            j = np.clip(np.searchsorted(s_days, days, side="right") - 1, 0, len(s_vals) - 1)
            v = s_vals[j]
            return np.where(np.isfinite(v) & (v > 0), v, 1.0)

        written = np.where(np.isnat(wd), rd, wd)
        # The factor at the session the price came from, which can be a few
        # days before the report date.
        price = price * at(written) / at(px_days[i])
    sd = float(np.std(np.diff(eps / price), ddof=1))
    return sd if math.isfinite(sd) else float("nan")


def fundamentals_inputs_asof(rows: Mapping[str, pd.DataFrame],
                             raw_close: "pd.DataFrame | Mapping[str, pd.Series]",
                             symbols: Iterable[str], day: pd.Timestamp,
                             params: L3Params = L3Params(),
                             splits: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """Leverage, earnings volatility (both signed so higher is better) and
    market cap for each symbol as of ``day``. All three are missing when the
    latest visible report is more than ``params.max_input_age_days`` old."""
    day = pd.Timestamp(day)
    out: Dict[str, Dict[str, float]] = {}
    for sym in symbols:
        rep = visible_reports(rows.get(sym), day)
        lev = mcap = ev = float("nan")
        fresh = (not rep.empty
                 and (day - pd.Timestamp(rep.iloc[-1]["report_date"])).days <= params.max_input_age_days)
        if fresh:
            last = rep.iloc[-1]
            de = pd.to_numeric(last.get("debt_to_equity"), errors="coerce")
            # Audit f0458: negative equity makes debt/equity negative, and
            # -(de) would rank the most distressed balance sheet as the
            # lowest leverage. A negative ratio is unmeasurable here (missing,
            # ranked on the other inputs); 0 (no debt) stays the best score.
            if pd.notna(de) and math.isfinite(float(de)) and float(de) >= 0:
                lev = -float(de)
            mc = pd.to_numeric(last.get("market_cap"), errors="coerce")
            if pd.notna(mc) and math.isfinite(float(mc)) and float(mc) > 0:
                mcap = float(mc)
            names = raw_close.columns if isinstance(raw_close, pd.DataFrame) else raw_close
            col = raw_close[sym] if sym in names else None
            sidx = splits[sym] if splits is not None and sym in splits.columns else None
            vol = earnings_yield_volatility(rep, col, params, sidx)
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
    coverage_only: bool = False,
) -> Dict[str, Any]:
    """Build L3's two arms and the shared random control.

    ``universe`` maps each quarterly signal day to its members (from
    ``lab_books.pit_universe``). ``edgar_facts`` maps symbol to its EDGAR
    ratio rows (indexed by filed date); ``fundamentals`` maps symbol to its
    rows with :data:`FUNDAMENTALS_COLUMNS` (dates as Timestamps). ``closes``
    are dividend-adjusted (returns, low volatility); ``raw_close`` is as
    traded (pricing old EPS reports, finding splits, and pricing trades
    for the cost model's per-share fees).

    The comparison starts at the first fill where both arms hold names, and
    not before ``min_start`` (the study's 2010 start). Returns the books, the
    comparison start, and a per-rebalance coverage log. With
    ``coverage_only`` no book is simulated, so no return exists yet: the
    result holds the coverage log and ``books`` is empty.
    """
    peer_groups_fn = peer_groups_fn or _default_peer_groups
    cal = pd.DatetimeIndex(closes.index)
    splits = split_index(raw_close.reindex(cal), closes, params.split_threshold)
    # Each name's as-traded closes, cleaned once rather than at every
    # report lookup.
    traded = {str(c): raw_close[c].dropna() for c in raw_close.columns}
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
        edgar = edgar_inputs_asof(edgar_facts, members, s, params.max_input_age_days)
        fund = fundamentals_inputs_asof(fundamentals, traded, members, s, params, splits)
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

    # Each arm's fill-day target weights (the live lab sleeves trade these;
    # scripts/lab_sleeve_build.py). Built before any return is computed.
    schedules = {"quality": q_sched, "multifactor": m_sched, "control": c_sched}
    if coverage_only:
        return {"books": {}, "comparison_start": None, "coverage": coverage, "params": params,
                "schedules": schedules}
    books = {
        "quality": simulate_book("quality", closes, q_sched, cost_model, sleeve_cash, raw_close),
        "multifactor": simulate_book("multifactor", closes, m_sched, cost_model, sleeve_cash, raw_close),
        "control": simulate_book("control", closes, c_sched, cost_model, sleeve_cash, raw_close),
    }
    both = [f for f in sorted(q_sched) if q_sched[f] and m_sched.get(f)]
    if min_start is not None:
        both = [f for f in both if f >= pd.Timestamp(min_start)]
    start = both[0] if both else None
    return {"books": books, "comparison_start": start, "coverage": coverage, "params": params,
            "schedules": schedules}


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
