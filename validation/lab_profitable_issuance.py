"""Study L20 of the paper lab: profitable companies that issue few shares
(``docs/experiments/l20_profitable_low_issuance.md``, registered 2026-12-26).

This module scores one signal day: within each sector group, the average of two
percentile ranks taken among the names with **both** figures. HIGHER is better in
every number column:

* ``profitable``    -- rank of gross profitability (gross profit / total assets),
  read by :func:`data.sneqr_quality_facts.sneqr_quality_ratios_asof` with
  figures whose period ended more than 460 days ago treated as missing;
* ``low_issuance``  -- rank of minus five-year share growth,
  ``ln(shares now / shares five years ago, split-adjusted)``, read by
  :func:`validation.lab_issuance.issuance_asof` with :data:`FIVE_YEAR`; a count
  whose cover date is before the name's own first price (``first_bar``,
  :func:`first_bars`) is ``no_split_data``;
* ``score``         -- the mean of the two, from the exact sum of the two ranks,
  so equal sums tie.

Pure functions over EDGAR ``companyfacts`` dicts and a split index
(``lab_quality.split_index``): no network, no database, no return.

Point in time: only facts filed on or before the signal day are read. SNEQR
chooses a filer's taxonomy (us-gaap or ifrs-full) from the concepts present,
whatever their filed date, so this module hands it only the points filed on or
before the day; a later switch of taxonomy cannot change an earlier answer.

Each name gets one status, the first that applies in :data:`STATUSES` order; the
three numbers are NaN unless it is ``ok``. A missing figure is never 0.
"""
from __future__ import annotations

import bisect
import logging
import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import pandas as pd

from data.fundamentals_crosscheck import _day  # the date parsing SNEQR's point reader uses
from data.sneqr_quality_facts import SNEQR_CONCEPTS_BY_NAMESPACE, sneqr_quality_ratios_asof
from validation.lab_issuance import (
    SHARE_CONCEPTS,
    SPLIT_THRESHOLD,
    STATUSES as ISSUANCE_STATUSES,
    L11Params,
    ShareCountMemo,
    issuance_asof,
)
from validation.lab_cash_profitability import _index_rows, _latest_rows  # the rows the readers can use

logger = logging.getLogger(__name__)

__all__ = [
    "FACT_CONCEPTS",
    "FIVE_YEAR",
    "L20Params",
    "STATUSES",
    "SIDES",
    "COLUMNS",
    "ProfitableIssuanceScorer",
    "first_bars",
]

#: Every (namespace, concept) read here: SNEQR's in both taxonomies, then L11's share counts.
FACT_CONCEPTS: Tuple[Tuple[str, str], ...] = tuple(dict.fromkeys(
    tuple((ns, c) for ns, concepts in SNEQR_CONCEPTS_BY_NAMESPACE.items() for c in concepts)
    + SHARE_CONCEPTS
))

#: L11's reader with five years between the two counts (study file, "Arms").
FIVE_YEAR = L11Params(old_min_gap_days=1791, old_max_gap_days=1916, outlier_abs_ln=1.6)


@dataclass(frozen=True)
class L20Params:
    """L20's input constants. Fixed in the study file."""

    old_min_gap_days: int = FIVE_YEAR.old_min_gap_days
    old_max_gap_days: int = FIVE_YEAR.old_max_gap_days
    outlier_abs_ln: float = FIVE_YEAR.outlier_abs_ln
    max_input_age_days: int = FIVE_YEAR.max_input_age_days
    split_threshold: float = SPLIT_THRESHOLD
    #: A gross profit or total assets whose period ended longer ago than this is missing.
    max_period_age_days: int = 460

    @property
    def issuance(self) -> L11Params:
        """The parameters :func:`validation.lab_issuance.issuance_asof` takes."""
        return L11Params(
            old_min_gap_days=self.old_min_gap_days, old_max_gap_days=self.old_max_gap_days,
            outlier_abs_ln=self.outlier_abs_ln, max_input_age_days=self.max_input_age_days,
            split_threshold=self.split_threshold,
        )


_COMMON = ("error", "fetch_failed", "no_facts")
#: One status per name per signal day, tested in this order. ``ok`` is ranked.
STATUSES: Tuple[str, ...] = (
    _COMMON
    + ("no_gross_profitability",)
    + tuple(s for s in ISSUANCE_STATUSES if s not in _COMMON + ("ok",))
    + ("no_group", "ok")
)
#: The two halves of the score, also the names of their columns.
SIDES: Tuple[str, ...] = ("profitable", "low_issuance")
COLUMNS: Tuple[str, ...] = ("score", "status") + SIDES


def first_bars(raw_close: pd.DataFrame, adj_close: pd.DataFrame) -> Dict[str, pd.Timestamp]:
    """Each symbol's first session with both closes above 0. A symbol with none is absent."""
    cols = [c for c in raw_close.columns if c in adj_close.columns]
    both = raw_close[cols].gt(0) & adj_close.reindex(raw_close.index)[cols].gt(0)
    return {str(c): pd.Timestamp(both.index[both[c].to_numpy().argmax()]) for c in cols if both[c].any()}


class ProfitableIssuanceScorer:
    """Score ``members`` on a signal day. One instance per run: it memoises over
    signal days, so ``facts_by_symbol`` must not change under it.

    ``facts_by_symbol`` maps a symbol to its ``companyfacts`` dict; ``None`` (or
    no entry) is a failed fetch, ``{}`` a filer with no facts. ``splits`` is
    ``lab_quality.split_index``'s frame (sessions by symbols). ``first_bar``
    (:func:`first_bars`), when given, blanks each symbol's split index before its
    first price, where a split cannot be seen; a symbol it lacks has no bars.

    The memos are exact. Share counts: :class:`ShareCountMemo`. Gross
    profitability: the answer depends on the day through (a) which points are
    visible, the same for every day with the same latest filed date at or before
    it, and (b) the age limit, which only compares period ends with
    ``day - max_period_age_days``, the same for every day with the same number of
    the filer's period ends before that cutoff. Both are in the key."""

    def __init__(self, facts_by_symbol: Mapping[str, Optional[Mapping[str, Any]]], splits: pd.DataFrame,
                 params: L20Params = L20Params(), *, first_bar: Optional[Mapping[str, pd.Timestamp]] = None,
                 memo: bool = True) -> None:
        self.facts = facts_by_symbol
        self.splits = splits
        self.first_bar = first_bar
        self._logged: Set[str] = set()
        self._columns: Dict[str, Optional[pd.Series]] = {}
        self._indexed: Dict[int, Tuple[Mapping[str, Any], Dict[Tuple[str, str, str], Any]]] = {}
        self.params = params
        self._issuance_params = params.issuance
        self._share_memo: Optional[ShareCountMemo] = ShareCountMemo() if memo else None
        self._memo = bool(memo)
        self._dates: Dict[str, Tuple[List[str], List[str]]] = {}
        self._gp: Dict[Tuple[str, str, int], float] = {}

    # -- gross profitability --------------------------------------------------

    @staticmethod
    def _sneqr_points(facts: Mapping[str, Any]) -> Iterable[Tuple[str, str, str, Mapping[str, Any]]]:
        """``(namespace, concept, unit, point)`` for every SNEQR point of a filer."""
        ns_all = facts["facts"]
        for ns, concepts in SNEQR_CONCEPTS_BY_NAMESPACE.items():
            src = ns_all.get(ns) or {}
            for concept in concepts:
                if concept not in src:
                    continue
                for unit, points in (src[concept].get("units") or {}).items():
                    for p in points if isinstance(points, list) else []:
                        if isinstance(p, Mapping):
                            yield ns, concept, unit, p

    def _index(self, facts: Mapping[str, Any]) -> Dict[Tuple[str, str, str], Tuple[Any, Any]]:
        """Per ``(namespace, concept, unit)``: the earliest filed date and the indexed rows; parsed once."""
        held = self._indexed.get(id(facts))
        if held is None or held[0] is not facts:
            series: Dict[Tuple[str, str, str], List[Mapping[str, Any]]] = {}
            for ns, concept, unit, p in self._sneqr_points(facts):
                series.setdefault((ns, concept, unit), []).append(p)
            out = {}
            for key, points in series.items():
                filed = [d for d in (_day(p.get("filed")) for p in points) if d is not None]
                if filed:
                    out[key] = (min(filed), _index_rows(points))
            held = self._indexed[id(facts)] = (facts, out)
        return held[1]

    def _visible(self, facts: Mapping[str, Any], day: date) -> Dict[str, Any]:
        """The SNEQR points filed on or before ``day`` that the reader can use
        (the latest filing of each period); a concept with none filed is absent."""
        out: Dict[str, Any] = {}
        for (ns, concept, unit), (first, rows) in self._index(facts).items():
            if first <= day:
                units = out.setdefault(ns, {}).setdefault(concept, {"units": {}})["units"]
                units[unit] = _latest_rows(rows, day)
        return {"facts": out}

    def _read_gross_profitability(self, facts: Mapping[str, Any], day: date) -> float:
        ratios = sneqr_quality_ratios_asof(self._visible(facts, day), day,
                                           max_period_age_days=self.params.max_period_age_days)
        return float(ratios["gross_profitability"])

    def _gross_profitability(self, symbol: str, facts: Mapping[str, Any], day: pd.Timestamp) -> float:
        if not self._memo:
            return self._read_gross_profitability(facts, day.date())
        dates = self._dates.get(symbol)
        if dates is None:
            filed, ends = set(), set()
            for *_ignored, p in self._sneqr_points(facts):
                for key, into in (("filed", filed), ("end", ends)):
                    d = _day(p.get(key))
                    if d is not None:
                        into.add(d.isoformat())
            dates = self._dates[symbol] = (sorted(filed), sorted(ends))
        filed_dates, end_dates = dates
        i = bisect.bisect_right(filed_dates, day.date().isoformat())
        if not i:
            return float("nan")  # nothing filed yet
        cutoff = (day - pd.Timedelta(days=int(self.params.max_period_age_days))).date().isoformat()
        key = (symbol, filed_dates[i - 1], bisect.bisect_left(end_dates, cutoff))
        hit = self._gp.get(key)
        if hit is None:
            hit = self._gp[key] = self._read_gross_profitability(facts, day.date())
        return hit

    # -- one name -------------------------------------------------------------

    def _split_column(self, symbol: str) -> Optional[pd.Series]:
        if symbol not in self._columns:
            column = self.splits[symbol] if symbol in self.splits.columns else None
            if column is not None and self.first_bar is not None:
                start = self.first_bar.get(symbol)
                seen = (column.index >= pd.Timestamp(start)) if pd.notna(start) else False
                column = column.where(pd.Series(seen, index=column.index))
            self._columns[symbol] = column
        return self._columns[symbol]

    def _inputs(self, symbol: str, day: pd.Timestamp) -> Tuple[str, float, float]:
        """``(status, gross profitability, issuance)``; ``ok`` means both are finite."""
        nan = float("nan")
        try:
            facts = self.facts.get(symbol)
            if facts is None:
                return "fetch_failed", nan, nan
            if not isinstance(facts, Mapping):
                raise TypeError("companyfacts is not a mapping")
            if not facts or not facts.get("facts"):
                return "no_facts", nan, nan
            gp = self._gross_profitability(symbol, facts, day)
            sp = self._split_column(symbol)
            kwargs: Dict[str, Any] = {}
            if self._share_memo is not None:
                kwargs["share_count"] = lambda f, a: self._share_memo.get(symbol, f, a)
            issued = issuance_asof(facts, sp, day, self._issuance_params, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- one malformed filer never stops the others
            if symbol not in self._logged:
                self._logged.add(symbol)
                logger.warning("L20: %s could not be read: %s: %s", symbol, type(exc).__name__, exc)
            return "error", nan, nan
        if not math.isfinite(gp):
            return "no_gross_profitability", nan, nan
        if issued["status"] != "ok":
            return str(issued["status"]), nan, nan
        return "ok", gp, float(issued["issuance"])

    # -- one signal day -------------------------------------------------------

    def __call__(self, members: Sequence[str], day: Any, groups: Mapping[str, Sequence[str]]) -> pd.DataFrame:
        """``score``, ``status``, ``profitable``, ``low_issuance`` for each member,
        in members order. ``groups`` is ``{group label: [symbols]}``."""
        day = pd.Timestamp(day).normalize()
        symbols = list(dict.fromkeys(str(m) for m in members))
        group_of: Dict[str, str] = {}
        for label, names in groups.items():
            for name in names:
                if group_of.setdefault(str(name), str(label)) != str(label):
                    raise ValueError(f"{name} is in two groups")

        status: Dict[str, str] = {}
        ranked: Dict[str, List[Tuple[str, float, float]]] = {}
        for sym in symbols:
            st, gp, issuance = self._inputs(sym, day)
            if st == "ok":
                if sym in group_of:
                    ranked.setdefault(group_of[sym], []).append((sym, gp, issuance))
                else:
                    st = "no_group"
            status[sym] = st

        out = pd.DataFrame(index=pd.Index(symbols, dtype=object), columns=list(COLUMNS))
        out["status"] = [status[s] for s in symbols]
        for column in ("score",) + SIDES:
            out[column] = pd.Series(float("nan"), index=out.index, dtype=float)
        for rows in ranked.values():
            names = [r[0] for r in rows]
            # Average ranks are multiples of 0.5, so their sum is exact and divided once.
            profitable = pd.Series([r[1] for r in rows], index=names, dtype=float).rank()
            low = pd.Series([-r[2] for r in rows], index=names, dtype=float).rank()
            out.loc[names, "profitable"] = profitable / len(names)
            out.loc[names, "low_issuance"] = low / len(names)
            out.loc[names, "score"] = (profitable + low) / (2 * len(names))
        return out
