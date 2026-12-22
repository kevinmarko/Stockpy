"""Study L2 of the paper lab: a gradient-boosted ranker on a stacked monthly
panel against a fixed equal-weight blend of the same features
(``docs/experiments/l2_ml_ranker.md``; the method is pre-registered in that
file's dated note of 2026-11-30, and every rule below is one of its items).

Pure functions over price frames, point-in-time fundamentals rows and EDGAR
ratio frames, plus an injected cost model: no network, no database, no files.
``scripts/lab_backtest.py --study l2`` loads the data and calls
:func:`build_l2_books`; ``scripts/lab_sleeve_build.py``'s ``l2`` family calls
the same function for the live targets (one code path).

The two arms differ only in how the seven features are combined
---------------------------------------------------------------
* **blend** (control): the mean of the feature ranks with fixed signs.
* **gbm** (treatment): a LightGBM regressor on the next-month return rank,
  depth 3, at least 200 rows per leaf, retrained quarterly on an expanding
  window with the one-month purge.

Both hold the top 20% of the month's eligible names, equal weight, the whole
book replaced at each monthly fill.

No lookahead
------------
* Book-to-market (amendment of 2026-11-30, item 1) is EDGAR book equity filed
  by s over L8's market value (EDGAR shares filed by s, the split factor, the
  as-traded close on s itself): :func:`book_to_market_asof`.
* Features at signal day s read closes on or before s, fundamentals rows
  reported and written on or before s, and EDGAR ratio rows filed on or
  before s.
* A training row's label ends at ``t1`` (the next month's fill day); a model
  retrained on day r uses only rows with ``t1 <= r``. The model for signal
  day s is the latest one retrained on or before s.
* :func:`build_l2_books` checks both every time it runs and raises
  :class:`L2FitError` if either is broken, so a read can never freeze on a
  leaky fit. ``tests/test_lab_ml_ranker.py`` mutates every price after a date
  and checks every earlier ranking, prediction and target weight is
  bit-identical.

Fail closed
-----------
:class:`L2DataError` (a partial fetch: a universe member with no
dividend-adjusted bars) and :class:`L2FitError` (a fit that raised, had too
little data, predicted its own rows with no spread, or broke the purge) are
raised, never logged and skipped: ``scripts/lab_backtest.py`` then exits 1
and freezes nothing, and the sleeve builder writes no target.
"""
from __future__ import annotations

import dataclasses
import hashlib
import math
import warnings
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation import lab_quality
from validation.lab_books import (
    BookResult,
    _equal_weights,
    fill_days,
    momentum_12_1,
    random_selection,
    rank_members,
    simulate_book,
    top_selection,
)

__all__ = [
    "FEATURES",
    "PRICE_FEATURES",
    "SIGNS",
    "L2DataError",
    "L2FitError",
    "L2Params",
    "unit_rank",
    "price_features",
    "label_returns",
    "book_to_market_asof",
    "book_to_market_frame",
    "market_value_asof",
    "trim_l2_companyfacts",
    "build_panel",
    "blend_scores",
    "retrain_days",
    "fit_model",
    "walk_forward",
    "spearman",
    "newey_west_t",
    "ic_gate",
    "probabilistic_sharpe",
    "cv_diagnostics",
    "missing_return_bars",
    "build_l2_books",
    "coverage_by_year",
    "coverage_floor",
    "lightgbm_version",
    "missing_fundamentals_summary",
]

#: The seven registered features, in the model's column order.
FEATURES: Tuple[str, ...] = ("mom_12_1", "mom_6_1", "rev_1m", "vol_6m", "max_1m", "book_to_market", "quality")
#: The price features every eligible name must have (item 5 of the note).
PRICE_FEATURES: Tuple[str, ...] = FEATURES[:5]
#: The registered signs from the literature: momentum +, reversal -,
#: volatility -, max daily return -, book-to-market +, quality +.
SIGNS: Dict[str, int] = {"mom_12_1": 1, "mom_6_1": 1, "rev_1m": -1, "vol_6m": -1, "max_1m": -1,
                         "book_to_market": 1, "quality": 1}

_DEGENERATE_STD = 1e-12


class L2DataError(RuntimeError):
    """A partial fetch or an unusable input: the read must not freeze."""


class L2FitError(RuntimeError):
    """A model fit failed or broke the purge: the read must not freeze."""


@dataclass(frozen=True)
class L2Params:
    """L2's constants (``l2_ml_ranker.md``, the registration and its dated notes of
    2026-11-30 and, for the walk-forward start, 2026-12-22). Never searched."""

    top_frac: float = 0.2
    mom12_skip: int = 22
    mom12_lookback: int = 252
    mom6_skip: int = 22
    mom6_lookback: int = 126
    vol_window: int = 126
    vol_min_returns: int = 100
    max_min_returns: int = 15
    #: An EDGAR book-equity or share filing older than this on the signal day is
    #: missing (L3's and L8's rule).
    bm_max_age_days: int = 400
    #: Amendment item 3 (2026-11-30): in every walk-forward year the mean share of
    #: universe members with a finite B/M, and with a finite quality score, must be
    #: at least this, or the read refuses to freeze (1 - top_frac: the names missing
    #: a feature can never fill an arm's whole book on their own).
    bm_coverage_floor: float = 0.80
    quality_coverage_floor: float = 0.80
    #: The first panel month end is on or after this (EDGAR facts are reliable from 2010).
    panel_start: str = "2010-01-01"
    #: The first walk-forward fill is on or after this (the book held in January 2019; the
    #: registered 2017 was moved by the operator's amendment of 2026-12-22, because 2017 and
    #: 2018 miss the coverage floor above. They are training years now).
    walk_forward_start: str = "2019-01-01"
    #: The IC gate reads walk-forward months whose fill is on or before this.
    ic_gate_end: str = "2026-12-31"
    #: Months whose signal day retrains the model (plus the first walk-forward signal).
    retrain_months: Tuple[int, ...] = (3, 6, 9, 12)
    #: A fit with fewer training months or rows than these is a failed fit.
    min_train_months: int = 24
    min_train_rows: int = 1600
    #: A month's IC needs at least this many names with a score and a label.
    ic_min_names: int = 30
    #: Harvey, Liu and Zhu's bar for a new factor: t strictly above it.
    ic_t_bar: float = 3.0
    cv_splits: int = 6
    cv_test_splits: int = 2
    cv_embargo_pct: float = 0.01
    # The model (the arm table): depth 3, at least 200 rows per leaf; the rest fixed now.
    max_depth: int = 3
    num_leaves: int = 8
    min_child_samples: int = 200
    n_estimators: int = 200
    learning_rate: float = 0.05
    random_state: int = 42

    def lgbm_params(self) -> Dict[str, Any]:
        """The LightGBM regressor's parameters: no subsampling, no penalty,
        deterministic and single-threaded so a refit is bit-identical."""
        return {
            "objective": "regression",
            "max_depth": int(self.max_depth),
            "num_leaves": int(self.num_leaves),
            "min_child_samples": int(self.min_child_samples),
            "n_estimators": int(self.n_estimators),
            "learning_rate": float(self.learning_rate),
            "subsample": 1.0,
            "subsample_freq": 0,
            "colsample_bytree": 1.0,
            "reg_alpha": 0.0,
            "reg_lambda": 0.0,
            "min_split_gain": 0.0,
            "random_state": int(self.random_state),
            "deterministic": True,
            "force_row_wise": True,
            "n_jobs": 1,
            "verbose": -1,
        }


# ---------------------------------------------------------------------------
# Ranks
# ---------------------------------------------------------------------------

def unit_rank(values: pd.Series) -> pd.Series:
    """Cross-sectional rank in [0, 1]: (rank - 1) / (n - 1) over the finite
    values, ties averaged. Missing stays missing; fewer than two values gives
    no rank (never a guessed one)."""
    x = pd.Series(values, dtype=float).replace([np.inf, -np.inf], np.nan)
    out = pd.Series(np.nan, index=x.index, dtype=float)
    finite = x.dropna()
    n = len(finite)
    if n < 2:
        return out
    out.loc[finite.index] = (finite.rank(method="average").to_numpy() - 1.0) / (n - 1.0)
    return out


# ---------------------------------------------------------------------------
# Features (item 5)
# ---------------------------------------------------------------------------

def _month_ends(calendar: pd.DatetimeIndex) -> pd.Series:
    """The last session of each calendar month in ``calendar``, keyed by (year, month)."""
    cal = pd.DatetimeIndex(calendar)
    frame = pd.Series(cal, index=cal)
    return frame.groupby([cal.year, cal.month]).max()


def price_features(closes: pd.DataFrame, signal_days: Sequence[pd.Timestamp],
                   params: L2Params = L2Params()) -> Dict[pd.Timestamp, pd.DataFrame]:
    """The five price features of every column at each signal day, from
    dividend-adjusted ``closes`` (dates by symbols) on or before that day.
    Non-positive closes are missing. Returns ``{signal_day: frame}`` with one
    row per symbol and the columns of :data:`PRICE_FEATURES`."""
    cal = pd.DatetimeIndex(closes.index)
    c = closes.astype(float).where(closes > 0)
    mom12 = momentum_12_1(c, params.mom12_skip, params.mom12_lookback)
    mom6 = momentum_12_1(c, params.mom6_skip, params.mom6_lookback)
    ret = (c / c.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan)
    vol = ret.rolling(params.vol_window, min_periods=params.vol_min_returns).std(ddof=1)
    vol = vol.where(vol >= _DEGENERATE_STD)
    ends = _month_ends(cal)
    month_key = list(zip(cal.year, cal.month))
    pos = {d: i for i, d in enumerate(cal)}
    ret_arr = ret.to_numpy(dtype=float)
    c_arr = c.to_numpy(dtype=float)
    out: Dict[pd.Timestamp, pd.DataFrame] = {}
    for s in signal_days:
        s = pd.Timestamp(s)
        if s not in pos:
            raise ValueError(f"signal day {s.date()} is not a session in the calendar")
        i = pos[s]
        y, m = s.year, s.month
        py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
        prev_end = ends.get((py, pm))
        if prev_end is not None and pd.Timestamp(prev_end) in pos:
            j = pos[pd.Timestamp(prev_end)]
            with np.errstate(divide="ignore", invalid="ignore"):
                rev = c_arr[i] / c_arr[j] - 1.0
        else:
            rev = np.full(c_arr.shape[1], np.nan)
        # The sessions of s's calendar month on or before s.
        lo = i
        while lo > 0 and month_key[lo - 1] == (y, m):
            lo -= 1
        block = ret_arr[lo:i + 1]
        count = np.isfinite(block).sum(axis=0)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="All-NaN slice encountered")
            mx = np.nanmax(np.where(np.isfinite(block), block, np.nan), axis=0) if len(block) else \
                np.full(c_arr.shape[1], np.nan)
        mx = np.where(count >= params.max_min_returns, mx, np.nan)
        frame = pd.DataFrame({
            "mom_12_1": mom12.iloc[i].to_numpy(dtype=float),
            "mom_6_1": mom6.iloc[i].to_numpy(dtype=float),
            "rev_1m": np.where(np.isfinite(rev), rev, np.nan),
            "vol_6m": vol.iloc[i].to_numpy(dtype=float),
            "max_1m": mx,
        }, index=[str(col) for col in closes.columns])
        out[s] = frame.replace([np.inf, -np.inf], np.nan)
    return out


def label_returns(closes: pd.DataFrame, signal_days: Sequence[pd.Timestamp],
                  fills: Mapping[pd.Timestamp, pd.Timestamp]) -> Tuple[Dict[pd.Timestamp, pd.Series],
                                                                       Dict[pd.Timestamp, pd.Timestamp]]:
    """Item 4: each signal day's label, the dividend-adjusted return from its
    fill day to the next signal day's fill day (a name with no close then is
    valued at its last close before it, as ``simulate_book`` carries it; no
    close on the first fill day gives no label), and its end ``t1``.

    Only signal days with a later signal day and both fills get a label."""
    c = closes.astype(float).where(closes > 0)
    held = c.ffill()
    days = sorted(pd.Timestamp(s) for s in signal_days if pd.Timestamp(s) in fills)
    labels: Dict[pd.Timestamp, pd.Series] = {}
    ends: Dict[pd.Timestamp, pd.Timestamp] = {}
    for a, b in zip(days[:-1], days[1:]):
        f0, f1 = pd.Timestamp(fills[a]), pd.Timestamp(fills[b])
        start = c.loc[f0]
        with np.errstate(divide="ignore", invalid="ignore"):
            lab = held.loc[f1] / start - 1.0
        lab = lab.where(start.notna()).replace([np.inf, -np.inf], np.nan)
        lab.index = [str(x) for x in lab.index]
        labels[a] = lab
        ends[a] = f1
    return labels, ends


#: The EDGAR concepts L2 keeps from a companyfacts payload: L3's quality
#: concepts (both taxonomies), book equity, and L8's share counts and averages.
#: Book equity (:func:`book_equity_asof`; dated note of 2026-12-22, item 1).
L2_EQUITY_CONCEPTS: Tuple[Tuple[str, str], ...] = (
    ("us-gaap", "StockholdersEquity"),
    ("us-gaap", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
    ("us-gaap", "MinorityInterest"),
    ("ifrs-full", "EquityAttributableToOwnersOfParent"),
)
#: One status per name per signal day for book-to-market, the first that applies.
BM_STATUSES: Tuple[str, ...] = ("error", "no_facts", "multi_class", "ifrs_no_dei_shares", "no_equity",
                                "stale_equity", "no_shares", "stale_shares", "no_split_data", "no_price",
                                "no_share_check", "share_mismatch", "ok")


def l2_concepts() -> Dict[str, Tuple[str, ...]]:
    """Every concept L2 reads, per namespace (the trimmed cache's contract)."""
    from data.sneqr_quality_facts import SNEQR_CONCEPTS_BY_NAMESPACE
    from validation.lab_value import AVERAGE_SHARE_CONCEPTS, SHARE_CONCEPTS

    keep: Dict[str, List[str]] = {ns: list(cs) for ns, cs in SNEQR_CONCEPTS_BY_NAMESPACE.items()}
    for ns, c in L2_EQUITY_CONCEPTS + SHARE_CONCEPTS + AVERAGE_SHARE_CONCEPTS:
        keep.setdefault(ns, []).append(c)
    return {ns: tuple(dict.fromkeys(cs)) for ns, cs in keep.items()}


def trim_l2_companyfacts(facts: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Only the concepts L2 reads, from a full EDGAR ``companyfacts`` dict
    (``{}`` when nothing is kept: a filer with none of them)."""
    ns_all = (facts or {}).get("facts") if isinstance(facts, Mapping) else None
    if not isinstance(ns_all, Mapping):
        return {}
    kept: Dict[str, Dict[str, Any]] = {}
    for ns, concepts in l2_concepts().items():
        src = ns_all.get(ns) or {}
        got = {c: src[c] for c in concepts if isinstance(src, Mapping) and c in src}
        if got:
            kept[ns] = got
    return {"facts": kept} if kept else {}


def book_equity_asof(facts: Mapping[str, Any], day: pd.Timestamp) -> Tuple[Optional[Any], Optional[str]]:
    """Book equity as of ``day``, ``(SourceValue, namespace)`` (dated note of
    2026-12-22, item 1). Of us-gaap ``StockholdersEquity`` and the figure
    including noncontrolling interests less ``MinorityInterest`` (when reported
    for the same period end; else as filed), the latest period end wins, a tie
    going to ``StockholdersEquity``; with neither, ifrs-full
    ``EquityAttributableToOwnersOfParent``. Instants filed on or before ``day``."""
    from data.fundamentals_crosscheck import edgar_latest_instant

    as_of = pd.Timestamp(day).date()

    def latest(namespace: str, concept: str) -> Optional[Any]:
        v = edgar_latest_instant(facts, concept, as_of, namespace=namespace)
        ok = v is not None and v.value is not None and math.isfinite(float(v.value))
        return v if ok else None

    parent = latest("us-gaap", "StockholdersEquity")
    total = latest("us-gaap", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest")
    if total is not None and (parent is None or (total.period_end or "") > (parent.period_end or "")):
        minority = latest("us-gaap", "MinorityInterest")
        if minority is not None and minority.period_end == total.period_end:
            total = dataclasses.replace(total, value=float(total.value) - float(minority.value))
        return total, "us-gaap"
    if parent is not None:
        return parent, "us-gaap"
    ifrs = latest("ifrs-full", "EquityAttributableToOwnersOfParent")
    return (ifrs, "ifrs-full") if ifrs is not None else (None, None)


def market_value_asof(facts: Mapping[str, Any], raw_close: Optional[pd.Series], splits: Optional[pd.Series],
                      day: pd.Timestamp, max_age_days: int = 400,
                      shares: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """L8's market value on ``day`` (``validation/lab_value.py::earnings_yield_asof``'s
    share, split, price and share-check steps, reused through its own helpers): the share count
    filed on or before ``day`` (missing for a multi-class filing or when older than
    ``max_age_days``), moved into ``day``'s share units by the split factor, times
    the **as-traded** close on ``day`` itself. ``{"market_value", "status", ...}``;
    a test pins the value to L8's."""
    from validation import lab_value

    day = pd.Timestamp(day).normalize()
    out: Dict[str, Any] = {"market_value": None, "status": None, "shares": None, "shares_filed": None,
                           "split_factor": None, "price": None, "has_dei": False}

    def done(status: str) -> Dict[str, Any]:
        out["status"] = status
        return out

    # L8's code path, as registered (study file, amendment item 1): the share
    # count, its dates and its class count from one filing, and the split
    # factor from the count's cover date (L8's dated notes of 2026-12-20; batch
    # review 30 br016, br019 and the br015 analogue).
    # ``shares``: the same day's reading, when the caller already has it
    # (book_to_market_asof), so each name-day parses its filings once (review 31).
    if shares is None:
        shares = lab_value.share_count_one_filing(facts, day.date())
    out["has_dei"] = bool(shares["has_dei"])
    if shares["classes"] > 1:
        return done("multi_class")
    if shares["value"] is None:
        return done("no_shares")
    out["shares"], out["shares_filed"] = shares["value"], shares["filed"]
    if not shares["filed"] or (day - pd.Timestamp(shares["filed"])).days > int(max_age_days):
        return done("stale_shares")
    units = pd.Timestamp(shares["cover"]) if shares.get("cover") else pd.Timestamp(shares["filed"])
    if splits is None or len(splits) == 0 or units < pd.Timestamp(splits.index[0]):
        return done("no_split_data")
    c_units = lab_value._value_at(splits, units, exact=False)
    c_day = lab_value._value_at(splits.loc[:day], day, exact=False)
    if c_units is None or c_day is None:
        return done("no_split_data")
    factor = c_units / c_day
    out["split_factor"] = factor
    price = lab_value._value_at(raw_close.loc[:day] if raw_close is not None else None, day, exact=True)
    if price is None:
        return done("no_price")
    out["price"] = price
    check = lab_value.share_count_check(facts, shares)
    if check["status"] != "ok":
        return done(check["status"])
    out["market_value"] = shares["value"] * factor * price
    return done("ok")


def book_to_market_asof(facts: Optional[Mapping[str, Any]], raw_close: Optional[pd.Series],
                        splits: Optional[pd.Series], day: pd.Timestamp,
                        max_age_days: int = 400) -> Dict[str, Any]:
    """Amendment item 1 (2026-11-30): EDGAR book equity visible on ``day``
    over :func:`market_value_asof` (EDGAR shares times the as-traded close on
    ``day``). ``{"bm", "status", ...}``; ``bm`` is NaN unless ``status == "ok"``.
    A negative book gives a negative B/M, which is ranked, never dropped."""
    day = pd.Timestamp(day).normalize()
    out: Dict[str, Any] = {"bm": float("nan"), "status": None, "equity": None, "equity_filed": None,
                           "market_value": None}

    def done(status: str) -> Dict[str, Any]:
        out["status"] = status
        return out

    if not facts or not (facts.get("facts") if isinstance(facts, Mapping) else None):
        return done("no_facts")
    from validation import lab_value

    shares = lab_value.share_count_one_filing(facts, day.date())
    if shares["classes"] > 1:
        return done("multi_class")
    eq, ns = book_equity_asof(facts, day)
    if ns == "ifrs-full" and not shares["has_dei"]:
        return done("ifrs_no_dei_shares")
    if eq is None:
        return done("no_equity")
    out["equity"], out["equity_filed"] = float(eq.value), eq.filed
    if not eq.filed or (day - pd.Timestamp(eq.filed)).days > int(max_age_days):
        return done("stale_equity")
    mv = market_value_asof(facts, raw_close, splits, day, max_age_days, shares=shares)
    if mv["status"] != "ok":
        return done(mv["status"])
    out["market_value"] = mv["market_value"]
    out["bm"] = float(eq.value) / float(mv["market_value"])
    return done("ok")


def book_to_market_frame(facts: Mapping[str, Optional[Mapping[str, Any]]], raw_close: pd.DataFrame,
                         splits: pd.DataFrame, symbols: Sequence[str], day: pd.Timestamp,
                         max_age_days: int = 400) -> pd.DataFrame:
    """B/M and its status for each symbol on ``day`` (one bad filer is
    ``error``, never a stopped pass)."""
    rows: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        sym = str(sym)
        px = raw_close[sym] if sym in raw_close.columns else None
        sp = splits[sym] if sym in splits.columns else None
        try:
            r = book_to_market_asof(facts.get(sym), px, sp, day, max_age_days)
        except Exception as exc:  # noqa: BLE001 -- one bad filer never stops the pass
            r = {"bm": float("nan"), "status": "error", "error": str(exc)}
        rows[sym] = {"bm": r["bm"], "status": r["status"]}
    return pd.DataFrame.from_dict(rows, orient="index", columns=["bm", "status"])


def _default_peer_groups(sector_by_ticker: Mapping[str, Any]) -> Dict[str, List[str]]:
    from signals.sector_quality_rank import sector_peer_groups

    return sector_peer_groups(sector_by_ticker)


def _quality_scores(members: Sequence[str], day: pd.Timestamp, edgar_frames: Mapping[str, pd.DataFrame],
                    fundamentals: Mapping[str, pd.DataFrame], traded: Mapping[str, pd.Series],
                    splits: pd.DataFrame, sector_of: Mapping[str, str],
                    peer_groups_fn: Callable[[Mapping[str, Any]], Dict[str, List[str]]]) -> pd.Series:
    """L3's quality composite for ``members`` on ``day``, exactly as
    ``lab_quality.build_l3_books`` computes it."""
    qp = lab_quality.L3Params()
    edgar = lab_quality.edgar_inputs_asof(edgar_frames, members, day, qp.max_input_age_days)
    fund = lab_quality.fundamentals_inputs_asof(fundamentals, traded, members, day, qp, splits)
    q_inputs = pd.concat([edgar, fund[["leverage", "earnings_vol"]]], axis=1)[list(lab_quality.QUALITY_INPUTS)]
    groups = peer_groups_fn({m: sector_of.get(m) for m in members})
    return lab_quality.sector_neutral_composite(q_inputs, groups, qp)


# ---------------------------------------------------------------------------
# The panel
# ---------------------------------------------------------------------------

def build_panel(closes: pd.DataFrame, raw_close: pd.DataFrame, universe: Mapping[pd.Timestamp, Sequence[str]],
                fundamentals: Mapping[str, pd.DataFrame], edgar_facts: Mapping[str, Optional[Mapping[str, Any]]],
                sector_of: Mapping[str, str], *, params: L2Params = L2Params(), exec_lag: int = 1,
                peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None,
                with_labels: bool = True) -> Dict[str, Any]:
    """The stacked monthly panel from the first month end on or after
    ``params.panel_start``: one row per (signal day, eligible name) with each
    feature's month rank, and (``with_labels``) the label return, its rank and
    ``t1``. Also the coverage log (counts only, no return).

    ``edgar_facts`` maps each symbol to its (trimmed) EDGAR companyfacts,
    ``{}`` when the filer has none: book-to-market reads it directly, and L3's
    quality ratios are derived from it (``sneqr_quality_frame``).

    ``with_labels=False`` (the coverage pass) computes no return at all."""
    from data.sneqr_quality_facts import sneqr_quality_frame

    peer_groups_fn = peer_groups_fn or _default_peer_groups
    cal = pd.DatetimeIndex(closes.index)
    signals = sorted(pd.Timestamp(s) for s in universe if pd.Timestamp(s) >= pd.Timestamp(params.panel_start))
    fills = fill_days(cal, signals, exec_lag)
    signals = [s for s in signals if s in fills]
    feats = price_features(closes, signals, params)
    qp = lab_quality.L3Params()
    splits = lab_quality.split_index(raw_close.reindex(cal), closes, qp.split_threshold)
    traded = {str(col): raw_close[col].dropna() for col in raw_close.columns}
    labels, ends = label_returns(closes, signals, fills) if with_labels else ({}, {})
    cols = set(map(str, closes.columns))
    ever = sorted({str(m) for s in signals for m in universe[s] if str(m) in cols})
    edgar_frames = {m: sneqr_quality_frame(edgar_facts.get(m) or {}) for m in ever}
    raw_by_day = raw_close.reindex(cal)
    frames: List[pd.DataFrame] = []
    coverage: List[Dict[str, Any]] = []
    for s in signals:
        members = [str(m) for m in universe[s] if str(m) in cols]
        raw = feats[s].reindex(members)
        bm_frame = book_to_market_frame(edgar_facts, raw_by_day, splits, members, s, params.bm_max_age_days)
        bm = bm_frame["bm"].astype(float)
        q = _quality_scores(members, s, edgar_frames, fundamentals, traded, splits, sector_of, peer_groups_fn) \
            if members else pd.Series(dtype=float)
        raw["book_to_market"] = bm.reindex(members)
        raw["quality"] = q.reindex(members)
        eligible = raw[list(PRICE_FEATURES)].notna().all(axis=1)
        el = raw.loc[eligible]
        ranks = pd.DataFrame({f: unit_rank(el[f]) for f in FEATURES}, index=el.index)
        row: Dict[str, Any] = {"signal_day": s.strftime("%Y-%m-%d"), "fill_day": fills[s].strftime("%Y-%m-%d"),
                               "members": len(members), "eligible": int(eligible.sum())}
        for f in FEATURES:
            row[f] = int(raw[f].notna().sum())
        row["bm_status"] = {st: int((bm_frame["status"] == st).sum()) for st in BM_STATUSES}
        coverage.append(row)
        if el.empty:
            continue
        block = ranks.copy()
        block["fill_day"] = fills[s]
        if with_labels:
            lab = labels.get(s)
            block["label_return"] = lab.reindex(el.index).to_numpy(dtype=float) if lab is not None else np.nan
            block["label_rank"] = unit_rank(block["label_return"])
            block["t1"] = ends.get(s, pd.NaT)
        block.index = pd.MultiIndex.from_arrays([[s] * len(block), list(block.index)],
                                                names=["signal_day", "symbol"])
        frames.append(block)
    rows = pd.concat(frames).sort_index(level=[0, 1]) if frames else pd.DataFrame(
        columns=list(FEATURES) + ["fill_day", "label_return", "label_rank", "t1"])
    return {"rows": rows, "signals": signals, "fills": fills, "coverage": coverage}


def blend_scores(ranks: pd.DataFrame) -> pd.Series:
    """Item 6: each feature rank with its registered sign (1 - rank for a
    negative sign), averaged over the features a row has."""
    signed = pd.DataFrame({f: (ranks[f] if SIGNS[f] > 0 else 1.0 - ranks[f]) for f in FEATURES},
                          index=ranks.index)
    vals = signed.to_numpy(dtype=float)
    with np.errstate(invalid="ignore"), warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Mean of empty slice")
        mean = np.nanmean(vals, axis=1) if vals.shape[1] else np.full(len(signed), np.nan)
    return pd.Series(mean, index=ranks.index, dtype=float)


# ---------------------------------------------------------------------------
# The model and the walk-forward (items 7 and 8)
# ---------------------------------------------------------------------------

def retrain_days(walk_signals: Sequence[pd.Timestamp], params: L2Params = L2Params()) -> List[pd.Timestamp]:
    """The first walk-forward signal day, then every signal day in a retrain month."""
    out: List[pd.Timestamp] = []
    for i, s in enumerate(sorted(pd.Timestamp(x) for x in walk_signals)):
        if i == 0 or s.month in params.retrain_months:
            out.append(s)
    return out


def fit_model(X: pd.DataFrame, y: pd.Series, params: L2Params = L2Params()) -> Tuple[Any, Dict[str, Any]]:
    """Fit the registered regressor on ``X`` (the feature ranks, missing kept)
    and ``y`` (the label rank). Raises :class:`L2FitError` for too little data,
    a fit that raised, or predictions with no spread."""
    months = int(X.index.get_level_values(0).nunique()) if isinstance(X.index, pd.MultiIndex) else 0
    if months < params.min_train_months or len(X) < params.min_train_rows:
        raise L2FitError(f"too little training data: {months} months and {len(X)} rows "
                         f"(need {params.min_train_months} and {params.min_train_rows})")
    yv = np.asarray(y, dtype=float)
    if not np.isfinite(yv).all():
        raise L2FitError("a training label is missing")
    try:
        import lightgbm as lgb

        model = lgb.LGBMRegressor(**params.lgbm_params())
        Xv = X[list(FEATURES)].to_numpy(dtype=float)
        model.fit(Xv, yv)
        pred = np.asarray(model.predict(Xv), dtype=float)
    except Exception as exc:  # noqa: BLE001 -- any fit failure fails the read closed
        raise L2FitError(f"the model fit raised {type(exc).__name__}: {exc}") from exc
    sd = float(np.std(pred)) if len(pred) else float("nan")
    if not math.isfinite(sd) or sd < _DEGENERATE_STD:
        raise L2FitError("the model predicts its own training rows with no spread")
    gain = np.asarray(model.booster_.feature_importance(importance_type="gain"), dtype=float)
    total = float(gain.sum())
    importance = {f: (float(g) / total if total > 0 else None) for f, g in zip(FEATURES, gain)}
    text = model.booster_.model_to_string()
    return model, {"train_rows": int(len(X)), "train_months": months, "pred_sd": sd,
                   "importance_gain": importance, "model_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                   "lightgbm_version": lightgbm_version(), "seed": int(params.random_state),
                   "_model_string": text}


def _predict(model: Any, X: pd.DataFrame) -> np.ndarray:
    return np.asarray(model.predict(X[list(FEATURES)].to_numpy(dtype=float)), dtype=float)


def walk_forward(rows: pd.DataFrame, walk_signals: Sequence[pd.Timestamp],
                 params: L2Params = L2Params()) -> Dict[str, Any]:
    """Item 8: retrain on each retrain day on the rows whose label ended on or
    before it, and predict every walk-forward month with the latest model.

    Returns ``{"predictions": {signal_day: Series}, "fits": [...]}``. Raises
    :class:`L2FitError` on a failed fit or a broken purge."""
    walk = sorted(pd.Timestamp(s) for s in walk_signals)
    retrains = set(retrain_days(walk, params))
    have_label = rows[rows["label_rank"].notna() & rows["t1"].notna()] if len(rows) else rows
    t1 = pd.to_datetime(have_label["t1"]) if len(have_label) else pd.Series(dtype="datetime64[ns]")
    predictions: Dict[pd.Timestamp, pd.Series] = {}
    fits: List[Dict[str, Any]] = []
    model_strings: Dict[str, str] = {}
    model = None
    for s in walk:
        if s in retrains or model is None:
            train = have_label[(t1 <= s).to_numpy()] if len(have_label) else have_label
            if len(train):
                max_t1 = pd.Timestamp(pd.to_datetime(train["t1"]).max())
                if max_t1 > s:  # cannot happen by the filter above; checked so a regression fails closed
                    raise L2FitError(f"purge broken: a training label ends {max_t1.date()}, after {s.date()}")
            model, diag = fit_model(train[list(FEATURES)], train["label_rank"], params)
            model_strings[s.strftime("%Y-%m-%d")] = diag.pop("_model_string")
            months = train.index.get_level_values(0)
            fits.append({"retrain_day": s.strftime("%Y-%m-%d"),
                         "first_month": pd.Timestamp(months.min()).strftime("%Y-%m-%d"),
                         "last_month": pd.Timestamp(months.max()).strftime("%Y-%m-%d"),
                         "max_t1": pd.Timestamp(pd.to_datetime(train["t1"]).max()).strftime("%Y-%m-%d"),
                         **diag})
        month = rows.xs(s, level=0, drop_level=True) if s in rows.index.get_level_values(0) else None
        if month is None or month.empty:
            predictions[s] = pd.Series(dtype=float)
            continue
        predictions[s] = pd.Series(_predict(model, month), index=[str(x) for x in month.index], dtype=float)
    return {"predictions": predictions, "fits": fits, "model_strings": model_strings}


def importance_stability(fits: Sequence[Mapping[str, Any]]) -> List[Optional[float]]:
    """Exploratory: the rank correlation of the gain importances of each
    retrain with the one before it."""
    out: List[Optional[float]] = []
    for a, b in zip(fits[:-1], fits[1:]):
        va = pd.Series({f: (a["importance_gain"] or {}).get(f) for f in FEATURES}, dtype=float)
        vb = pd.Series({f: (b["importance_gain"] or {}).get(f) for f in FEATURES}, dtype=float)
        out.append(spearman(va, vb))
    return out


# ---------------------------------------------------------------------------
# The IC gate (item 10)
# ---------------------------------------------------------------------------

def spearman(a: pd.Series, b: pd.Series) -> Optional[float]:
    """Spearman correlation on the common finite values; None with fewer than
    3 or a degenerate spread."""
    frame = pd.concat([pd.Series(a, dtype=float).rename("a"), pd.Series(b, dtype=float).rename("b")],
                      axis=1, join="inner").replace([np.inf, -np.inf], np.nan).dropna()
    if len(frame) < 3:
        return None
    ra = frame["a"].rank(method="average").to_numpy(dtype=float)
    rb = frame["b"].rank(method="average").to_numpy(dtype=float)
    sa, sb = ra.std(), rb.std()
    if sa < _DEGENERATE_STD or sb < _DEGENERATE_STD:
        return None
    return float(np.mean((ra - ra.mean()) * (rb - rb.mean())) / (sa * sb))


def newey_west_lags(n: int) -> int:
    """floor(4 (T / 100)^(2/9)) (Newey and West 1994's rule of thumb)."""
    return int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0))) if n > 0 else 0


def newey_west_t(values: Sequence[float], lags: Optional[int] = None) -> Dict[str, Any]:
    """Mean of ``values`` and its Newey-West t-statistic (Bartlett kernel).
    ``t`` is None with fewer than 3 values or a degenerate standard error."""
    x = np.asarray([v for v in values if v is not None and math.isfinite(float(v))], dtype=float)
    n = len(x)
    out: Dict[str, Any] = {"n": n, "mean": float(x.mean()) if n else None, "sd": None, "lags": None,
                           "se": None, "t": None}
    if n < 3:
        return out
    L = newey_west_lags(n) if lags is None else int(lags)
    L = max(0, min(L, n - 1))
    e = x - x.mean()
    var = float(e @ e) / n
    for lag in range(1, L + 1):
        w = 1.0 - lag / (L + 1.0)
        var += 2.0 * w * float(e[lag:] @ e[:-lag]) / n
    out.update({"sd": float(x.std(ddof=1)), "lags": L})
    if not math.isfinite(var) or var <= 0:
        return out
    se = math.sqrt(var / n)
    if se < _DEGENERATE_STD:
        return out
    out.update({"se": se, "t": float(x.mean() / se)})
    return out


def ic_gate(rows: pd.DataFrame, gbm_scores: Mapping[pd.Timestamp, pd.Series],
            blend: Mapping[pd.Timestamp, pd.Series], walk_signals: Sequence[pd.Timestamp],
            params: L2Params = L2Params()) -> Dict[str, Any]:
    """The extra gate: gbm's mean monthly rank IC has a Newey-West t strictly
    above ``params.ic_t_bar`` AND is strictly above blend's, over the same
    walk-forward months (fills up to ``params.ic_gate_end``, labels complete).
    Anything not measurable fails."""
    end = pd.Timestamp(params.ic_gate_end)
    monthly: List[Dict[str, Any]] = []
    unmeasured = 0
    for s in sorted(pd.Timestamp(x) for x in walk_signals):
        if s not in rows.index.get_level_values(0):
            continue
        month = rows.xs(s, level=0, drop_level=True)
        fill = pd.Timestamp(month["fill_day"].iloc[0])
        if fill > end:
            continue
        lab = month["label_return"].astype(float)
        if not lab.notna().any():
            continue  # label not complete in the bars: not a gate month yet
        g = pd.Series(gbm_scores.get(s), dtype=float).reindex([str(i) for i in month.index])
        b = pd.Series(blend.get(s), dtype=float).reindex([str(i) for i in month.index])
        lab.index = [str(i) for i in month.index]
        ok = lab.notna() & g.notna() & b.notna()
        n = int(ok.sum())
        row = {"signal_day": s.strftime("%Y-%m-%d"), "fill_day": fill.strftime("%Y-%m-%d"), "n": n,
               "gbm_ic": None, "blend_ic": None}
        if n >= params.ic_min_names:
            row["gbm_ic"] = spearman(g[ok], lab[ok])
            row["blend_ic"] = spearman(b[ok], lab[ok])
        if row["gbm_ic"] is None or row["blend_ic"] is None:
            unmeasured += 1
            row["measured"] = False
        else:
            row["measured"] = True
        monthly.append(row)
    used = [r for r in monthly if r["measured"]]
    gbm_stats = newey_west_t([r["gbm_ic"] for r in used])
    blend_stats = newey_west_t([r["blend_ic"] for r in used])
    reasons: List[str] = []
    t = gbm_stats.get("t")
    if not used:
        reasons.append("no measurable walk-forward month")
    if t is None:
        reasons.append("gbm's Newey-West t is not measurable")
    elif not t > params.ic_t_bar:
        reasons.append(f"gbm's Newey-West t {t:.3f} is not above {params.ic_t_bar}")
    gm, bm = gbm_stats.get("mean"), blend_stats.get("mean")
    if gm is None or bm is None:
        reasons.append("a mean IC is not measurable")
    elif not gm > bm:
        reasons.append(f"gbm's mean IC {gm:.4f} is not above blend's {bm:.4f}")
    passes = not reasons
    return {
        "passes": bool(passes),
        "reason": "gbm's t is above the bar and its mean IC above blend's" if passes else "; ".join(reasons),
        "t_bar": params.ic_t_bar,
        "months": len(used),
        "unmeasured_months": unmeasured,
        "first_month": used[0]["fill_day"] if used else None,
        "last_month": used[-1]["fill_day"] if used else None,
        "gbm": gbm_stats,
        "blend": blend_stats,
        "monthly": monthly,
        "rule": ("Spearman of the score with the label return per walk-forward month (>= "
                 f"{params.ic_min_names} names); Newey-West t, Bartlett, floor(4 (T/100)^(2/9)) lags"),
    }


# ---------------------------------------------------------------------------
# Fit diagnostics: the model's own CPCV (item 11)
# ---------------------------------------------------------------------------

def probabilistic_sharpe(returns: Sequence[float]) -> Optional[float]:
    """The DSR with one trial: Bailey and Lopez de Prado's z with SR_0 = 0, on
    per-period returns (non-excess kurtosis). None with fewer than 3 values or
    a degenerate spread. ``validation.metrics.deflated_sharpe_ratio`` gives the
    same number with ``n_trials=1`` when its single-trial correction is on
    (its legacy default returns 1.0, which is not a measurement)."""
    from scipy.stats import kurtosis, norm, skew

    x = np.asarray([v for v in returns if v is not None and math.isfinite(float(v))], dtype=float)
    if len(x) < 3:
        return None
    sd = float(x.std(ddof=1))
    if sd < _DEGENERATE_STD:
        return None
    sr = float(x.mean()) / sd
    g3 = float(skew(x))
    g4 = float(kurtosis(x, fisher=False))
    den = 1.0 - g3 * sr + ((g4 - 1.0) / 4.0) * sr * sr
    if not math.isfinite(den) or den < _DEGENERATE_STD:
        return None
    return float(norm.cdf(sr * math.sqrt(len(x) - 1) / math.sqrt(den)))


def _annual_sharpe(x: Sequence[float], periods: float = 12.0) -> Optional[float]:
    a = np.asarray(list(x), dtype=float)
    a = a[np.isfinite(a)]
    if len(a) < 3:
        return None
    sd = float(a.std(ddof=1))
    if sd < _DEGENERATE_STD:
        return None
    return float(a.mean() / sd * math.sqrt(periods))


def _top_minus_mean(month: pd.DataFrame, pred: np.ndarray, frac: float) -> Optional[float]:
    """Gross label return of the top ``frac`` by prediction minus the month's mean."""
    lab = month["label_return"].to_numpy(dtype=float)
    ok = np.isfinite(lab) & np.isfinite(pred)
    if ok.sum() < 2:
        return None
    syms = month.index.get_level_values(-1) if isinstance(month.index, pd.MultiIndex) else month.index
    s = pd.Series(pred[ok], index=[str(i) for i in np.asarray(syms)[ok]])
    ranked = rank_members(s, s.index)
    top = set(top_selection(ranked, frac))
    labs = pd.Series(lab[ok], index=s.index)
    return float(labs[list(top)].mean() - labs.mean())


def _blocks(positions: np.ndarray) -> List[np.ndarray]:
    """Split sorted row positions into contiguous runs."""
    if len(positions) == 0:
        return []
    cut = np.flatnonzero(np.diff(positions) != 1) + 1
    return np.split(positions, cut)


def cv_diagnostics(rows: pd.DataFrame, params: L2Params = L2Params()) -> Dict[str, Any]:
    """The model's own CPCV over every panel row with a label (item 11). Never
    a trading input or gate. Raises :class:`L2FitError` on a failed fit or a
    training row whose [signal day, t1] overlaps a test block's span."""
    from validation.purged_cv import CombinatorialPurgedCV

    data = rows[rows["label_rank"].notna() & rows["t1"].notna()].sort_index(level=[0, 1])
    starts = data.index.get_level_values(0).to_numpy(dtype="datetime64[ns]")
    t1 = pd.to_datetime(data["t1"]).to_numpy(dtype="datetime64[ns]")
    cv = CombinatorialPurgedCV(n_splits=params.cv_splits, n_test_splits=params.cv_test_splits,
                               embargo_pct=params.cv_embargo_pct)
    t1_series = pd.Series(pd.to_datetime(data["t1"]).to_numpy(), index=data.index)
    splits: List[Dict[str, Any]] = []
    by_month: Dict[pd.Timestamp, List[float]] = {}
    overlaps_total = 0
    for train_idx, test_idx, combo in cv.split(data[list(FEATURES)], data["label_rank"], t1_series):
        overlap = 0
        for blk in _blocks(np.asarray(test_idx)):
            b0, b1 = starts[blk].min(), t1[blk].max()
            overlap += int(((starts[train_idx] <= b1) & (t1[train_idx] >= b0)).sum())
        overlaps_total += overlap
        if overlap:
            raise L2FitError(f"CV split {combo}: {overlap} training rows overlap a test block")
        train = data.iloc[train_idx]
        test = data.iloc[test_idx]
        model, diag = fit_model(train[list(FEATURES)], train["label_rank"], params)
        pred = _predict(model, test)
        series: Dict[pd.Timestamp, float] = {}
        test_months = test.index.get_level_values(0)
        for s in pd.unique(test_months):
            mask = np.asarray(test_months == s)
            v = _top_minus_mean(test.iloc[mask], pred[mask], params.top_frac)
            if v is not None:
                series[pd.Timestamp(s)] = v
                by_month.setdefault(pd.Timestamp(s), []).append(v)
        vals = [series[k] for k in sorted(series)]
        splits.append({"test_groups": list(combo), "train_rows": int(len(train)), "test_rows": int(len(test)),
                       "test_months": len(vals), "oos_sharpe": _annual_sharpe(vals),
                       "train_overlapping_test": overlap})
    path = [float(np.mean(by_month[k])) for k in sorted(by_month)]
    sharpes = [s["oos_sharpe"] for s in splits if s["oos_sharpe"] is not None]
    return {
        "method": (f"CPCV {params.cv_splits} groups, {params.cv_test_splits} test, embargo "
                   f"{params.cv_embargo_pct:.0%}, purged on the label end t1; out-of-sample month = gross top "
                   f"{params.top_frac:.0%} by prediction minus the eligible mean"),
        "splits": splits,
        "n_splits": len(splits),
        "mean_oos_sharpe": float(np.mean(sharpes)) if sharpes else None,
        "median_oos_sharpe": float(np.median(sharpes)) if sharpes else None,
        "share_splits_sharpe_positive": (float(np.mean([s > 0 for s in sharpes])) if sharpes else None),
        "path_months": len(path),
        "path_sharpe": _annual_sharpe(path),
        "dsr": probabilistic_sharpe(path),
        "n_trials": 1,
        "n_trials_note": ("the hyperparameters and features were fixed in the 2026-11-30 note and never "
                          "searched; with one trial the DSR is the probabilistic Sharpe ratio against 0"),
        "pbo": None,
        "pbo_note": "not measurable: one configuration, so there is no in-sample best to rank",
        "train_rows_overlapping_test": overlaps_total,
    }


# ---------------------------------------------------------------------------
# The books
# ---------------------------------------------------------------------------

def missing_return_bars(universe: Mapping[pd.Timestamp, Sequence[str]], closes: pd.DataFrame) -> List[str]:
    """Universe members with no finite dividend-adjusted close at all (a
    partial fetch; item 12)."""
    have = {str(c) for c in closes.columns if closes[c].notna().any()}
    ever = {str(m) for v in universe.values() for m in v}
    return sorted(ever - have)


def _later_session(calendar: pd.DatetimeIndex, day: Optional[pd.Timestamp]) -> Optional[pd.Timestamp]:
    if day is None:
        return None
    later = calendar[calendar > pd.Timestamp(day)]
    return pd.Timestamp(later[0]) if len(later) else None


def build_l2_books(
    closes: pd.DataFrame,
    raw_close: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    fundamentals: Mapping[str, pd.DataFrame],
    edgar_facts: Mapping[str, Optional[Mapping[str, Any]]],
    sector_of: Mapping[str, str],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L2Params = L2Params(),
    exec_lag: int = 1,
    peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None,
    coverage_only: bool = False,
    schedules_only: bool = False,
    diagnostics: bool = True,
) -> Dict[str, Any]:
    """Build L2's two arms and the random control (``l2_ml_ranker.md``).

    ``closes`` are dividend-adjusted (features, labels, returns), ``raw_close``
    as traded (L3's quality inputs and the cost model's trade prices).
    ``universe`` maps each monthly signal day to its members.

    * ``coverage_only``: the coverage log only; no label, no return, no fit.
    * ``schedules_only`` (the live sleeves): the fill-day target weights of
      both arms, from the walk-forward fits; no book, IC gate or CV.
    * otherwise: the books, the comparison start, the IC gate, the fit log
      and (``diagnostics``) the model's CPCV.

    Raises :class:`L2DataError` for a universe member with no adjusted bars
    and :class:`L2FitError` for a failed fit or a broken purge.
    """
    missing = missing_return_bars(universe, closes)
    if missing:
        raise L2DataError(f"{len(missing)} universe members have no dividend-adjusted bars "
                          f"(a partial fetch): {', '.join(missing[:10])}{' ...' if len(missing) > 10 else ''}")
    cal = pd.DatetimeIndex(closes.index)
    panel = build_panel(closes, raw_close, universe, fundamentals, edgar_facts, sector_of, params=params,
                        exec_lag=exec_lag, peer_groups_fn=peer_groups_fn, with_labels=not coverage_only)
    floor = coverage_floor(panel["coverage"], params)
    base = {"coverage": panel["coverage"], "params": params, "panel_rows": int(len(panel["rows"])),
            "panel_signals": len(panel["signals"]), "coverage_floor": floor}
    if coverage_only:
        return {**base, "books": {}, "schedules": {}, "comparison_start": None}
    if not floor["passes"] and not schedules_only:
        # Amendment item 3: the read never freezes below the coverage floor.
        raise L2DataError(f"coverage floor not met: {floor['reason']}")
    rows = panel["rows"]
    fills = panel["fills"]
    wf0 = pd.Timestamp(params.walk_forward_start)
    walk = [s for s in panel["signals"] if pd.Timestamp(fills[s]) >= wf0]
    if not walk:
        raise L2FitError("no walk-forward month in the bars")
    wf = walk_forward(rows, walk, params)
    blend: Dict[pd.Timestamp, pd.Series] = {}
    g_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    b_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    c_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    held_log: List[Dict[str, Any]] = []
    for s in walk:
        f = pd.Timestamp(fills[s])
        if s in rows.index.get_level_values(0):
            month = rows.xs(s, level=0, drop_level=True)
            names = [str(x) for x in month.index]
            bs = blend_scores(month[list(FEATURES)])
            bs.index = names
        else:
            names, bs = [], pd.Series(dtype=float)
        blend[s] = bs
        g_ranked = rank_members(wf["predictions"].get(s, pd.Series(dtype=float)), names)
        b_ranked = rank_members(bs, names)
        g_sched[f] = _equal_weights(top_selection(g_ranked, params.top_frac)) if g_ranked else {}
        b_sched[f] = _equal_weights(top_selection(b_ranked, params.top_frac)) if b_ranked else {}
        c_sched[f] = _equal_weights(random_selection(universe[s], s))
        entry = {"signal_day": s.strftime("%Y-%m-%d"), "fill_day": f.strftime("%Y-%m-%d"),
                 "eligible": len(names), "gbm_held": len(g_sched[f]), "blend_held": len(b_sched[f])}
        for arm, sched in (("gbm", g_sched[f]), ("blend", b_sched[f])):
            # Amendment item 5: the share of the arm's book missing each fundamental.
            held = list(sched)
            for feat, key in (("book_to_market", "missing_bm"), ("quality", "missing_quality")):
                vals = month.loc[held, feat] if held else pd.Series(dtype=float)
                entry[f"{arm}_{key}"] = float(vals.isna().mean()) if held else None
        held_log.append(entry)
    schedules = {"gbm": g_sched, "blend": b_sched, "control": c_sched}
    out: Dict[str, Any] = {**base, "schedules": schedules, "fits": wf["fits"], "held_log": held_log,
                           "walk_forward": {"first_signal": walk[0].strftime("%Y-%m-%d"),
                                            "last_signal": walk[-1].strftime("%Y-%m-%d"),
                                            "months": len(walk),
                                            "retrains": len(wf["fits"])},
                           "predictions": wf["predictions"], "blend_scores": blend,
                           "model_strings": wf["model_strings"]}
    if schedules_only:
        return {**out, "books": {}, "comparison_start": None}
    books: Dict[str, BookResult] = {
        "gbm": simulate_book("gbm", closes, g_sched, cost_model, sleeve_cash, raw_close),
        "blend": simulate_book("blend", closes, b_sched, cost_model, sleeve_cash, raw_close),
        "control": simulate_book("control", closes, c_sched, cost_model, sleeve_cash, raw_close),
    }
    starts = [b.start for b in (books["gbm"], books["blend"])]
    t0 = _later_session(cal, max(starts)) if all(x is not None for x in starts) else None
    out.update({
        "books": books,
        "comparison_start": t0,
        "ic_gate": ic_gate(rows, wf["predictions"], blend, walk, params),
        "importance_stability": importance_stability(wf["fits"]),
        "cv": cv_diagnostics(rows, params) if diagnostics else {"skipped": True},
    })
    return out


def lightgbm_version() -> Optional[str]:
    """The installed LightGBM version (recorded with every fit; the live
    retrains are pinned to the frozen read's)."""
    try:
        import lightgbm

        return str(lightgbm.__version__)
    except Exception:  # noqa: BLE001 -- unknown is never a guessed version
        return None


def coverage_floor(coverage: Sequence[Mapping[str, Any]], params: L2Params = L2Params()) -> Dict[str, Any]:
    """Amendment item 3: per walk-forward year (fills on or after
    ``params.walk_forward_start``), the mean share of universe members with a
    finite B/M and with a finite quality score, each against its floor. Fails
    closed: no walk-forward month, or a year with no members, fails."""
    wf0 = pd.Timestamp(params.walk_forward_start)
    rows = [r for r in coverage if pd.Timestamp(r["fill_day"]) >= wf0]
    years: List[Dict[str, Any]] = []
    fails: List[str] = []
    if not rows:
        fails.append("no walk-forward month in the coverage")
    by_year: Dict[int, List[Mapping[str, Any]]] = {}
    for r in rows:
        by_year.setdefault(pd.Timestamp(r["fill_day"]).year, []).append(r)
    for year in sorted(by_year):
        g = by_year[year]
        cell: Dict[str, Any] = {"year": int(year), "months": len(g)}
        for feat, floor in (("book_to_market", params.bm_coverage_floor), ("quality", params.quality_coverage_floor)):
            shares = [r[feat] / r["members"] for r in g if r.get("members")]
            share = float(np.mean(shares)) if shares and len(shares) == len(g) else None
            cell[feat] = share
            if share is None:
                fails.append(f"{year}: a month with no universe members")
            elif not share >= floor:
                fails.append(f"{year}: {feat} on {share:.1%} of members, below the {floor:.0%} floor")
        years.append(cell)
    return {"passes": not fails, "reason": "every walk-forward year meets the floor" if not fails
            else "; ".join(fails), "bm_floor": params.bm_coverage_floor,
            "quality_floor": params.quality_coverage_floor, "years": years}


def missing_fundamentals_summary(held_log: Sequence[Mapping[str, Any]]) -> Dict[str, Optional[float]]:
    """Exploratory (amendment item 5): each arm's mean monthly share of its
    book missing B/M and missing quality."""
    out: Dict[str, Optional[float]] = {}
    for arm in ("gbm", "blend"):
        for key in ("missing_bm", "missing_quality"):
            vals = [h.get(f"{arm}_{key}") for h in held_log if h.get(f"{arm}_{key}") is not None]
            out[f"{arm}_{key}_mean"] = float(np.mean(vals)) if vals else None
    return out


def coverage_by_year(coverage: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Per year: the share of universe members with each feature, the mean
    eligible names per month and the panel rows (counts only, no return)."""
    if not coverage:
        return []
    frame = pd.DataFrame(list(coverage))
    frame["year"] = pd.to_datetime(frame["signal_day"]).dt.year
    out: List[Dict[str, Any]] = []
    for year, g in frame.groupby("year"):
        denom = g["members"].replace(0, np.nan)
        row: Dict[str, Any] = {"year": int(year), "months": int(len(g)), "members": float(g["members"].mean()),
                               "eligible": float(g["eligible"].mean()), "panel_rows": int(g["eligible"].sum())}
        for f in FEATURES:
            row[f] = float((g[f] / denom).mean())
        if "bm_status" in g.columns:
            row["bm_status"] = {st: int(sum((d or {}).get(st, 0) for d in g["bm_status"])) for st in BM_STATUSES}
        out.append(row)
    return out


def params_dict(params: L2Params) -> Dict[str, Any]:
    d = asdict(params)
    d["lgbm"] = params.lgbm_params()
    return d

