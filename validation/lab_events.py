"""Study L7 of the paper lab, post-earnings-announcement drift: the
coverage-only pass (``docs/experiments/l7_earnings_drift.md``).

Phase 1 of the paper lab, PR 2 of the L5-L9 plan
(``.claude/paper_lab_l5_l9_phase1_implementation_plan.md``). This module
decides which FMP ``/earnings`` rows are usable events, measures how many
universe names have one each year, and sets the backtest's start by the
registered 80% rule. It computes **no return**: the event books
(``all_reporters``, ``top_surprise``) are PR 4, built only after this pass's
coverage table is recorded in the study file.

Pure pandas/numpy: no network, no database. ``scripts/lab_backtest.py
--study l7 --coverage-only`` loads the rows (an operator-owned cache file,
``--events-cache``, never the ``earnings_events`` table) and calls these.

The registered rules, and how each is read (dated note of 2026-11-27 in the
study file, fixed before any backtest data was read)
-------------------------------------------------------------------------
* **Usable row** (:func:`usable_events`). Every row gets one drop reason, the
  first rule it fails in :data:`DROP_REASONS` order, or none:

  1. ``bad_date``: no parseable ``event_date``.
  2. ``after_as_of``: dated after the last bar (``event_date <= signal day``).
  3. ``before_1993``: before 1993-01-01 (period dates, not announcements).
  4. ``quarter_end_date``: on 31 Mar, 30 Jun, 30 Sep or 31 Dec.
  5. ``null_actual`` / ``null_estimate``: a missing EPS actual or estimate
     (a null is missing, never 0).
  6. ``filled_estimate``: EPS actual equals the estimate **and** revenue
     actual equals the revenue estimate, exactly. All four must be present:
     with a revenue value missing there is only one match, which can be a
     real in-line report, so the row is kept.
  7. ``duplicate_date``: a second usable row for the same symbol and date
     (the first, in FMP's order, is kept), so a name is never two events.
  8. ``split_unadjusted``: added by :func:`apply_split_cutoffs` for a name
     whose EPS fails the split check, on its events before the split.

* **Coverage** (:func:`coverage_by_year`). An event belongs to the universe
  of the latest monthly rebuild on or before its ``event_date`` (the study's
  rule). For a calendar year, the names are every member of a rebuild in
  force on some day of that year (the year's rebuilds plus the one carried
  in from December), and a name is covered when it has at least one usable
  event dated in that year while it was a member.
* **Window** (:func:`window_start`). The first year, not before 2005, from
  which that year and every later year reach 80%; a year missing from the
  table counts as below 80%. The window's length runs from 1 January of that
  year to the last bar, in years of 365.25 days, so a part year counts only
  its part; fewer than 8 years means the group does not paper trade.
* **Split check** (:func:`split_check`). Split days come from as-traded
  against dividend-adjusted closes (``lab_quality.split_index``, more than
  25% apart, the L3 method). For each split the ratio of the EPS actual on
  the last usable event before the split day to that on the first usable
  event on or after it is set against the split factor; the name is flagged
  when the ratio is nearer the factor than 1 on a log scale. A ratio that is
  not positive, or a split with no event on one side, is listed as
  undetermined and not flagged.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation import lab_quality

__all__ = [
    "DROP_REASONS",
    "EVENT_COLUMNS",
    "L7Params",
    "EventSet",
    "events_frame",
    "usable_events",
    "coverage_by_year",
    "window_start",
    "split_days",
    "split_check",
    "apply_split_cutoffs",
]

#: Columns of one earnings row, as ``data/fmp_feeds_company.py::
#: fetch_earnings_rows`` returns them.
EVENT_COLUMNS: Tuple[str, ...] = (
    "symbol", "event_date", "eps_actual", "eps_estimated", "revenue_actual", "revenue_estimated",
)
#: Drop reasons, in the order they are tested (a row counts once, under the
#: first rule it fails).
DROP_REASONS: Tuple[str, ...] = (
    "bad_date",
    "after_as_of",
    "before_1993",
    "quarter_end_date",
    "null_actual",
    "null_estimate",
    "filled_estimate",
    "duplicate_date",
    "split_unadjusted",
)
#: Calendar quarter ends: a period date, not an announcement.
QUARTER_ENDS: Tuple[Tuple[int, int], ...] = ((3, 31), (6, 30), (9, 30), (12, 31))


@dataclass(frozen=True)
class L7Params:
    """L7's coverage constants (``docs/experiments/l7_earnings_drift.md``).
    Registered; not tuned."""

    #: Rows dated before this are period dates, not announcements.
    earliest_event: str = "1993-01-01"
    #: Share of universe names with a usable event a year needs.
    coverage_threshold: float = 0.8
    #: The backtest never starts before 1 January of this year.
    floor_year: int = 2005
    #: Fewer years than this: the backtest still runs, the group never paper trades.
    min_paper_years: float = 8.0
    #: As-traded against adjusted move beyond this factor is a split (L3's rule).
    split_threshold: float = 1.25


# ---------------------------------------------------------------------------
# Usable events
# ---------------------------------------------------------------------------

def events_frame(rows: "pd.DataFrame | Iterable[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]]") -> pd.DataFrame:
    """One frame of earnings rows, from a frame, a list of row dicts, or a
    ``{symbol: [rows]}`` mapping (the events cache). Values are numeric or
    NaN (never 0 for a null); ``event_date`` is a Timestamp or NaT. Row order
    is kept, so "the first row" is FMP's order."""
    if isinstance(rows, pd.DataFrame):
        frame = rows.copy()
    elif isinstance(rows, Mapping):
        flat: List[Dict[str, Any]] = []
        for sym, items in rows.items():
            for item in items or ():
                flat.append({**dict(item), "symbol": str(item.get("symbol") or sym)})
        frame = pd.DataFrame(flat)
    else:
        frame = pd.DataFrame(list(rows))
    for c in EVENT_COLUMNS:
        if c not in frame.columns:
            frame[c] = np.nan
    frame = frame[list(EVENT_COLUMNS)].reset_index(drop=True)
    frame["symbol"] = frame["symbol"].astype(str).str.strip().str.upper()
    frame["event_date"] = pd.to_datetime(frame["event_date"].astype(str).str[:10], errors="coerce",
                                         format="%Y-%m-%d")
    for c in EVENT_COLUMNS[2:]:
        frame[c] = pd.to_numeric(frame[c], errors="coerce").astype(float)
    return frame


@dataclass
class EventSet:
    """Every earnings row with its drop reason (``None`` = usable)."""

    rows: pd.DataFrame
    params: L7Params = field(default_factory=L7Params)

    @property
    def usable(self) -> pd.DataFrame:
        return self.rows[self.rows["drop_reason"].isna()].reset_index(drop=True)

    def drops_by_year(self) -> List[Dict[str, Any]]:
        """Per calendar year of ``event_date``: rows, usable rows, and the
        rows dropped under each reason. A row with no date has year ``None``."""
        if self.rows.empty:
            return []
        years = self.rows["event_date"].dt.year
        out: List[Dict[str, Any]] = []
        keys = sorted({int(y) for y in years.dropna()}) + ([None] if years.isna().any() else [])
        for y in keys:
            g = self.rows[years.isna()] if y is None else self.rows[years == y]
            reasons = g["drop_reason"]
            row: Dict[str, Any] = {"year": y, "rows": int(len(g)), "usable": int(reasons.isna().sum())}
            for r in DROP_REASONS:
                row[r] = int((reasons == r).sum())
            out.append(row)
        return out


def usable_events(rows: Any, *, as_of: Optional[pd.Timestamp] = None,
                  params: L7Params = L7Params()) -> EventSet:
    """Classify every earnings row by the registered rules (see the module
    docstring for the order). ``as_of`` is the last day the read may see;
    a row dated after it is dropped as ``after_as_of``."""
    frame = events_frame(rows)
    reason = pd.Series([None] * len(frame), index=frame.index, dtype=object)

    def mark(mask: pd.Series, name: str) -> None:
        hit = mask & reason.isna()
        reason[hit] = name

    date = frame["event_date"]
    mark(date.isna(), "bad_date")
    if as_of is not None:
        mark(date > pd.Timestamp(as_of), "after_as_of")
    mark(date < pd.Timestamp(params.earliest_event), "before_1993")
    md = list(zip(date.dt.month, date.dt.day))
    mark(pd.Series([m in QUARTER_ENDS for m in md], index=frame.index), "quarter_end_date")
    mark(frame["eps_actual"].isna(), "null_actual")
    mark(frame["eps_estimated"].isna(), "null_estimate")
    filled = ((frame["eps_actual"] == frame["eps_estimated"])
              & frame["revenue_actual"].notna() & frame["revenue_estimated"].notna()
              & (frame["revenue_actual"] == frame["revenue_estimated"]))
    mark(filled, "filled_estimate")
    alive = reason.isna()
    dup = (frame.loc[alive].duplicated(["symbol", "event_date"], keep="first")
           .reindex(frame.index, fill_value=False).astype(bool))
    mark(dup, "duplicate_date")
    frame["drop_reason"] = reason
    return EventSet(rows=frame, params=params)


# ---------------------------------------------------------------------------
# Coverage and the window
# ---------------------------------------------------------------------------

def coverage_by_year(events: pd.DataFrame, universe: Mapping[pd.Timestamp, Sequence[str]], *,
                     end: Optional[pd.Timestamp] = None) -> List[Dict[str, Any]]:
    """Share of universe names with at least one usable event per calendar
    year (see the module docstring for which names and which events count).

    ``events`` are usable events (:attr:`EventSet.usable`). ``universe`` maps
    each monthly rebuild day to its members. Years run from the first
    rebuild's year to the later of the last rebuild's and ``end``'s year.
    ``coverage`` is ``None`` for a year with no names (never 0 by default).
    """
    if not universe:
        return []
    days = sorted(pd.Timestamp(d) for d in universe)
    members = [frozenset(str(m) for m in universe[d]) for d in days]
    day_arr = np.array(days, dtype="datetime64[ns]")
    last_year = max(days[-1].year, pd.Timestamp(end).year if end is not None else days[-1].year)

    covered: Dict[int, set] = {}
    counts: Dict[int, int] = {}
    if events is not None and not events.empty:
        ev_days = events["event_date"].to_numpy(dtype="datetime64[ns]")
        idx = np.searchsorted(day_arr, ev_days, side="right") - 1
        for sym, d, i in zip(events["symbol"].astype(str), pd.DatetimeIndex(events["event_date"]), idx):
            if i < 0 or pd.isna(d) or d.year > last_year:
                continue
            if sym in members[i]:
                covered.setdefault(int(d.year), set()).add(sym)
                counts[int(d.year)] = counts.get(int(d.year), 0) + 1

    out: List[Dict[str, Any]] = []
    for year in range(days[0].year, last_year + 1):
        start = pd.Timestamp(year=year, month=1, day=1)
        in_force = [i for i, d in enumerate(days) if d.year == year]
        carried = [i for i, d in enumerate(days) if d < start]
        if carried:
            in_force.append(carried[-1])
        names = set().union(*(members[i] for i in in_force)) if in_force else set()
        with_event = covered.get(year, set()) & names
        out.append({
            "year": year,
            "names": len(names),
            "with_event": len(with_event),
            "events": int(counts.get(year, 0)),
            "coverage": (len(with_event) / len(names)) if names else None,
        })
    return out


def window_start(table: Sequence[Mapping[str, Any]], *, end: Optional[pd.Timestamp] = None,
                 params: L7Params = L7Params()) -> Dict[str, Any]:
    """The registered backtest start: 1 January of the first year, not
    before ``params.floor_year``, from which that year and every later year
    in ``table`` reach ``params.coverage_threshold``.

    A gap in the years, or a year with no coverage figure, counts as below
    the threshold. ``years`` runs from the start to ``end`` (the last bar)
    when given, otherwise it counts the table's years from the start.
    ``paper`` is False ("no paper") when there is no start or fewer than
    ``params.min_paper_years`` years.
    """
    by_year = {int(r["year"]): r.get("coverage") for r in table}
    if not by_year:
        return {"start_year": None, "start_date": None, "years": None, "paper": False,
                "reason": "no coverage table"}
    last = max(by_year)

    def ok(y: int) -> bool:
        c = by_year.get(y)
        return c is not None and math.isfinite(float(c)) and float(c) >= params.coverage_threshold

    start: Optional[int] = None
    for y in range(last, params.floor_year - 1, -1):
        if not ok(y):
            break
        start = y
    if start is None:
        return {"start_year": None, "start_date": None, "years": None, "paper": False,
                "reason": (f"no year from {params.floor_year} on after which every year reaches "
                           f"{params.coverage_threshold:.0%}")}
    start_date = pd.Timestamp(year=start, month=1, day=1)
    if end is not None:
        years = (pd.Timestamp(end) - start_date).days / 365.25
    else:
        years = float(last - start + 1)
    paper = years >= params.min_paper_years
    return {
        "start_year": start,
        "start_date": start_date.strftime("%Y-%m-%d"),
        "years": years,
        "paper": paper,
        "reason": None if paper else f"fewer than {params.min_paper_years:g} years: no paper trading",
    }


# ---------------------------------------------------------------------------
# Split check
# ---------------------------------------------------------------------------

def split_days(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
               threshold: float = 1.25) -> Dict[str, List[Tuple[pd.Timestamp, float]]]:
    """Each symbol's split days and share factors (4.0 for a 4-for-1, 0.1
    for a 1-for-10 reverse split), from ``lab_quality.split_index``."""
    index = lab_quality.split_index(raw_close, adj_close, threshold)
    if index.empty:
        return {}
    step = (index / index.shift(1)).iloc[1:]
    out: Dict[str, List[Tuple[pd.Timestamp, float]]] = {}
    for sym in step.columns:
        s = step[sym]
        hits = s[(s - 1.0).abs() > 1e-12].dropna()
        if not hits.empty:
            out[str(sym)] = [(pd.Timestamp(d), 1.0 / float(v)) for d, v in hits.items() if float(v) > 0]
    return out


def split_check(events: pd.DataFrame, splits: Mapping[str, Sequence[Tuple[pd.Timestamp, float]]]
                ) -> Tuple[List[Dict[str, Any]], Dict[str, pd.Timestamp]]:
    """For every split of a name with usable ``events``: the EPS actual on
    the last usable event before the split day over that on the first usable
    event on or after it, against the split factor.

    Returns one row per split and the cutoff per flagged name: the latest
    flagged split day, before which its events are not split-adjusted and
    are dropped (:func:`apply_split_cutoffs`).
    """
    rows: List[Dict[str, Any]] = []
    cutoffs: Dict[str, pd.Timestamp] = {}
    if events is None or events.empty:
        return rows, cutoffs
    by_sym = {s: g.sort_values("event_date", kind="mergesort") for s, g in events.groupby("symbol")}
    for sym in sorted(splits):
        g = by_sym.get(sym)
        if g is None or g.empty:
            continue
        for day, factor in splits[sym]:
            day = pd.Timestamp(day)
            pre = g[g["event_date"] < day]
            post = g[g["event_date"] >= day]
            row: Dict[str, Any] = {"symbol": sym, "split_day": day.strftime("%Y-%m-%d"),
                                   "factor": float(factor), "pre_event": None, "post_event": None,
                                   "pre_eps": None, "post_eps": None, "ratio": None,
                                   "flagged": False, "status": "undetermined"}
            if pre.empty or post.empty:
                row["note"] = "no usable event on one side of the split"
                rows.append(row)
                continue
            a, b = pre.iloc[-1], post.iloc[0]
            row.update({"pre_event": a["event_date"].strftime("%Y-%m-%d"),
                        "post_event": b["event_date"].strftime("%Y-%m-%d"),
                        "pre_eps": float(a["eps_actual"]), "post_eps": float(b["eps_actual"])})
            ratio = (float(a["eps_actual"]) / float(b["eps_actual"])
                     if float(b["eps_actual"]) != 0.0 else float("nan"))
            if not math.isfinite(ratio) or ratio <= 0 or factor <= 0:
                row["note"] = "EPS ratio not positive: cannot be compared with the factor"
                rows.append(row)
                continue
            row["ratio"] = ratio
            lr, lf = math.log(ratio), math.log(factor)
            flagged = abs(lr - lf) < abs(lr)
            row["flagged"] = bool(flagged)
            row["status"] = "not_adjusted" if flagged else "adjusted"
            if flagged and (sym not in cutoffs or day > cutoffs[sym]):
                cutoffs[sym] = day
            rows.append(row)
    return rows, cutoffs


def apply_split_cutoffs(event_set: EventSet, cutoffs: Mapping[str, pd.Timestamp]) -> EventSet:
    """A copy of ``event_set`` with each flagged name's usable events before
    its cutoff dropped as ``split_unadjusted``."""
    rows = event_set.rows.copy()
    if cutoffs:
        cut = rows["symbol"].map(lambda s: cutoffs.get(s))
        cut = pd.to_datetime(cut)
        hit = rows["drop_reason"].isna() & cut.notna() & (rows["event_date"] < cut)
        rows.loc[hit, "drop_reason"] = "split_unadjusted"
    return EventSet(rows=rows, params=event_set.params)
