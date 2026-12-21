"""Study L7 of the paper lab, post-earnings-announcement drift: the
coverage-only pass (``docs/experiments/l7_earnings_drift.md``).

Phase 1 of the paper lab, PR 2 of the L5-L9 plan
(``.claude/paper_lab_l5_l9_phase1_implementation_plan.md``). This module
decides which FMP ``/earnings`` rows are usable events, measures how many
universe names have one each year, and sets the backtest's start by the
registered 80% rule. Its coverage functions compute no return. The event
books (``all_reporters``, ``top_surprise``) were added in lab plan PR 4, after
the coverage table was recorded in the study file: :func:`l7_schedules` at the
end of this module (rules: the study file's dated note of 2026-11-30).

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
import zlib
from dataclasses import dataclass, field
from datetime import date, timedelta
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
    "L7ReuseParams",
    "l7_max_age_days",
    "l7_refetch_reason",
    "l7_reuse_plan",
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


def filled_estimate_mask(frame: pd.DataFrame) -> pd.Series:
    """L7's filled-in estimate rule: EPS actual equals the estimate **and**
    revenue actual equals the revenue estimate, exactly, all four present."""
    return ((frame["eps_actual"] == frame["eps_estimated"])
            & frame["revenue_actual"].notna() & frame["revenue_estimated"].notna()
            & (frame["revenue_actual"] == frame["revenue_estimated"]))


def usable_events(rows: Any, *, as_of: Optional[pd.Timestamp] = None,
                  params: L7Params = L7Params(), require_estimate: bool = True) -> EventSet:
    """Classify every earnings row by the registered rules (see the module
    docstring for the order). ``as_of`` is the last day the read may see;
    a row dated after it is dropped as ``after_as_of``.

    ``require_estimate=False`` is L13's reading (``validation/lab_announcement.py``,
    ``docs/experiments/l13_announcement_return.md``): the two estimate rules
    (``null_estimate``, ``filled_estimate``) are not applied, every other rule
    is, in the same order. L7 always uses the default."""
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
    if require_estimate:
        mark(frame["eps_estimated"].isna(), "null_estimate")
        mark(filled_estimate_mask(frame), "filled_estimate")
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


def split_check(events: pd.DataFrame, splits: Mapping[str, Sequence[Tuple[pd.Timestamp, float]]],
                *, bounded: bool = False) -> Tuple[List[Dict[str, Any]], Dict[str, pd.Timestamp]]:
    """For every split of a name with usable ``events``: the EPS actual on
    the last usable event before the split day over that on the first usable
    event on or after it, against the split factor.

    Returns one row per split and the cutoff per flagged name: the latest
    flagged split day, before which its events are not split-adjusted and
    are dropped (:func:`apply_split_cutoffs`).

    The registered flag is "the ratio is nearer the factor f than 1 on a log
    scale" (ratio beyond sqrt(f)). ``bounded=True`` is the EXPLORATORY
    variant of operator decision 4(c), 2026-11-30: flagged only when
    sqrt(f) < ratio < f * sqrt(f) (for a reverse split, the mirror), i.e.
    within half a log factor of f, so a large real earnings change (PDS 2005,
    ratio 14.75 on a 2-for-1) is not taken for an unadjusted split. It never
    gates and never replaces the registered flag.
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
            if bounded:
                flagged = flagged and abs(lr - lf) < abs(lf) / 2.0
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


# ---------------------------------------------------------------------------
# The event books (lab plan PR 4): all_reporters (control) and top_surprise
# (treatment). How each registered rule is read is in the study file's dated
# note of 2026-11-30 (``docs/experiments/l7_earnings_drift.md``).
# ---------------------------------------------------------------------------

#: Event statuses in the book build, tested in this order; ``ok`` events are
#: in both arms' candidate set (the same set for both, so only the selection by
#: surprise differs).
EVENT_STATUSES: Tuple[str, ...] = ("not_member", "no_pre_price", "no_entry_session", "ok")


@dataclass(frozen=True)
class L7BookParams:
    """L7's book constants (``docs/experiments/l7_earnings_drift.md``,
    "Arms"). Registered; not tuned."""

    #: Sessions an entry is held: bought at the entry close, sold at the close
    #: ``hold_sessions`` sessions later.
    hold_sessions: int = 60
    #: top_surprise: s > 0 and s at or above this quantile of the window.
    top_quantile: float = 0.8
    #: The trailing window of usable surprises, in sessions, ending on (and
    #: including) the event's own session.
    window_sessions: int = 63
    #: The backtest start the coverage pass fixed (study file, dated note of
    #: 2026-11-27, "the backtest start is fixed by the 80% rule").
    study_start: str = "2005-01-01"


def split_adjusted_close(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                         threshold: float = 1.25) -> pd.DataFrame:
    """As-traded closes moved into the share units of the last session (the
    units of FMP's split-adjusted EPS): ``raw[r] * C[last] / C[r]`` with
    ``C`` = ``lab_quality.split_index``. No dividend adjustment: a
    dividend-adjusted close for an old date is scaled down by every later
    dividend, which would let future dividends move a name's surprise rank.
    The surprise s = (actual - estimate) / price is the same in any share
    units, because FMP restates the EPS by the same split factors."""
    index = lab_quality.split_index(raw_close, adj_close, threshold)
    if index.empty:
        return pd.DataFrame(index=raw_close.index)
    raw = raw_close[index.columns].astype(float)
    last = index.iloc[-1]
    return raw.where(raw > 0) * last / index


def event_surprises(events: pd.DataFrame, price: pd.DataFrame, calendar: pd.DatetimeIndex,
                    universe: Mapping[pd.Timestamp, Sequence[str]]) -> pd.DataFrame:
    """Each usable event's membership, prices, sessions and surprise.

    ``events`` are usable events (:attr:`EventSet.usable`, after the split
    cutoffs). ``price`` is :func:`split_adjusted_close` on ``calendar``.
    Columns added: ``session`` (position of the last session on or before
    ``event_date``), ``pre_session`` (the last session strictly before it),
    ``entry`` (the first session strictly after it), ``price``, ``surprise``
    and ``status`` (first of :data:`EVENT_STATUSES` that applies). An event is
    a universe name's when it is a member of the latest monthly rebuild on or
    before ``event_date``.
    """
    cal = pd.DatetimeIndex(calendar)
    cols = list(events.columns) if events is not None else list(EVENT_COLUMNS)
    if events is None or events.empty:
        out = pd.DataFrame(columns=cols + ["session", "pre_session", "entry", "price", "surprise", "status"])
        return out
    ev = events.reset_index(drop=True).copy()
    days = np.array(sorted(pd.Timestamp(d) for d in universe), dtype="datetime64[ns]")
    member_sets = [frozenset(str(m) for m in universe[pd.Timestamp(d)]) for d in days]
    ed = ev["event_date"].to_numpy(dtype="datetime64[ns]")
    cal_arr = cal.to_numpy(dtype="datetime64[ns]")
    ui = np.searchsorted(days, ed, side="right") - 1
    member = np.array([i >= 0 and s in member_sets[i] for s, i in zip(ev["symbol"].astype(str), ui)], dtype=bool)
    session = np.searchsorted(cal_arr, ed, side="right") - 1
    pre = np.searchsorted(cal_arr, ed, side="left") - 1
    entry = np.searchsorted(cal_arr, ed, side="right")
    col_pos = {str(c): j for j, c in enumerate(price.columns)}
    pv = price.reindex(cal).to_numpy(dtype=float) if len(price.columns) else np.empty((len(cal), 0))
    px = np.full(len(ev), np.nan)
    for k, (sym, p) in enumerate(zip(ev["symbol"].astype(str), pre)):
        j = col_pos.get(sym)
        if j is not None and p >= 0:
            px[k] = pv[p, j]
    px = np.where(np.isfinite(px) & (px > 0), px, np.nan)
    status = np.where(~member, "not_member",
                      np.where(np.isnan(px), "no_pre_price",
                               np.where(entry >= len(cal), "no_entry_session", "ok")))
    ev["session"] = session
    ev["pre_session"] = pre
    ev["entry"] = entry
    ev["price"] = px
    ev["surprise"] = (ev["eps_actual"].to_numpy(dtype=float) - ev["eps_estimated"].to_numpy(dtype=float)) / px
    ev["status"] = status
    return ev


def top_surprise_flags(ok_events: pd.DataFrame, params: L7BookParams = L7BookParams()) -> pd.Series:
    """True where an event meets top_surprise's rule: s > 0 and s at or above
    the ``params.top_quantile`` quantile (numpy's linear interpolation) of
    every usable surprise whose session is within the ``window_sessions``
    sessions up to and including the event's own. Only surprises dated on or
    before the event's own session are used, never later ones."""
    if ok_events is None or ok_events.empty:
        return pd.Series(dtype=bool)
    s = ok_events["surprise"].to_numpy(dtype=float)
    p = ok_events["session"].to_numpy(dtype=np.int64)
    order = np.argsort(p, kind="mergesort")
    ps, ss = p[order], s[order]
    thresholds: Dict[int, float] = {}
    for day in np.unique(ps):
        lo = np.searchsorted(ps, day - params.window_sessions + 1, side="left")
        hi = np.searchsorted(ps, day, side="right")
        window = ss[lo:hi]
        window = window[np.isfinite(window)]
        thresholds[int(day)] = float(np.quantile(window, params.top_quantile)) if len(window) else float("nan")
    thr = np.array([thresholds[int(d)] for d in p], dtype=float)
    flags = np.isfinite(s) & (s > 0) & np.isfinite(thr) & (s >= thr)
    return pd.Series(flags, index=ok_events.index, dtype=bool)


def holding_intervals(symbols: Sequence[str], entries: Sequence[int], hold: int) -> List[Tuple[str, int, int]]:
    """``(symbol, first held session, exit session)`` per continuous holding.
    A new entry while held (or on the exit day itself) restarts the clock, so
    a name is never held twice. Held after the close of sessions
    ``[start, exit)``; sold at the exit session's close."""
    pairs = sorted(zip((str(x) for x in symbols), (int(e) for e in entries)))
    out: List[Tuple[str, int, int]] = []
    cur: Optional[List[Any]] = None
    for sym, e in pairs:
        if cur is not None and cur[0] == sym and e <= cur[2]:
            cur[2] = max(cur[2], e + hold)
            continue
        if cur is not None:
            out.append((cur[0], cur[1], cur[2]))
        cur = [sym, e, e + hold]
    if cur is not None:
        out.append((cur[0], cur[1], cur[2]))
    return out


def event_schedule(calendar: pd.DatetimeIndex, intervals: Sequence[Tuple[str, int, int]]
                   ) -> Dict[pd.Timestamp, Dict[str, float]]:
    """Fill day -> equal target weights, only on sessions where the set of open
    positions changes (a name entering or leaving); ``{}`` (all cash) when the
    set empties. Nothing before the first entry."""
    n = len(calendar)
    if not intervals or n == 0:
        return {}
    syms = sorted({i[0] for i in intervals})
    col = {s: j for j, s in enumerate(syms)}
    diff = np.zeros((n + 1, len(syms)), dtype=np.int32)
    for sym, a, b in intervals:
        if a >= n:
            continue
        diff[a, col[sym]] += 1
        diff[min(b, n), col[sym]] -= 1
    held = np.cumsum(diff[:n], axis=0) > 0
    prev = np.vstack([np.zeros((1, len(syms)), dtype=bool), held[:-1]])
    changed = np.nonzero((held != prev).any(axis=1))[0]
    names = np.array(syms, dtype=object)
    out: Dict[pd.Timestamp, Dict[str, float]] = {}
    for t in changed:
        book = list(names[held[t]])
        out[pd.Timestamp(calendar[t])] = ({s: 1.0 / len(book) for s in book} if book else {})
    return out


def l7_schedules(events: pd.DataFrame, raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                 universe: Mapping[pd.Timestamp, Sequence[str]], *,
                 params: L7BookParams = L7BookParams(),
                 split_threshold: float = 1.25) -> Dict[str, Any]:
    """Both arms' schedules from usable events (point in time: an event is
    entered at the close of the first session after its date, its surprise
    uses the close of the last session before it, and the top-20% threshold
    uses only surprises dated on or before its own session).

    ``raw_close`` / ``adj_close`` are on the trading calendar (which may end
    with sessions that have no prices yet: the live builder's next session).
    Returns ``schedules`` (``all_reporters``, ``top_surprise``), the
    classified ``events`` and per-year counts."""
    cal = pd.DatetimeIndex(adj_close.index)
    price = split_adjusted_close(raw_close.reindex(cal), adj_close, split_threshold)
    ev = event_surprises(events, price, cal, universe)
    ok = ev[ev["status"] == "ok"] if len(ev) else ev
    flags = top_surprise_flags(ok, params) if len(ok) else pd.Series(dtype=bool)
    if len(ev):
        ev["top_surprise"] = False
        ev.loc[flags.index, "top_surprise"] = flags.to_numpy(dtype=bool)
    hold = int(params.hold_sessions)
    all_iv = holding_intervals(ok["symbol"].tolist(), ok["entry"].tolist(), hold) if len(ok) else []
    top = ok[flags.reindex(ok.index, fill_value=False).to_numpy(dtype=bool)] if len(ok) else ok
    top_iv = holding_intervals(top["symbol"].tolist(), top["entry"].tolist(), hold) if len(top) else []
    by_year: List[Dict[str, Any]] = []
    if len(ev):
        years = ev["event_date"].dt.year
        for y in sorted({int(v) for v in years.dropna()}):
            g = ev[years == y]
            row: Dict[str, Any] = {"year": y, "events": int(len(g))}
            for st in EVENT_STATUSES:
                row[st] = int((g["status"] == st).sum())
            row["top_surprise"] = int(g["top_surprise"].sum())
            by_year.append(row)
    return {
        "schedules": {"all_reporters": event_schedule(cal, all_iv), "top_surprise": event_schedule(cal, top_iv)},
        "events": ev,
        "events_by_year": by_year,
        "intervals": {"all_reporters": len(all_iv), "top_surprise": len(top_iv)},
        "params": params,
    }


# ---------------------------------------------------------------------------
# Fetch reuse for the nightly sleeve builder (batch review 17 br006, 2026-12-03)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class L7ReuseParams:
    """When the sleeve builder may reuse a symbol's stored FMP ``/earnings`` rows
    instead of fetching them again. Operational constants, **not** registered
    method: they decide only how often the same vendor rows are downloaded,
    never which rows an arm may use (``docs/experiments/l7_earnings_drift.md``,
    dated note of 2026-12-03)."""

    #: A row dated up to this many days after the pinned session: its pre-report
    #: estimate snapshot is still being taken (``record_pre_event_estimates``).
    upcoming_days: int = 14
    #: A row dated within this many days up to the pinned session: the actual
    #: and the estimate are revised in the first days after a report.
    settling_days: int = 3
    #: A row dated within this many days up to the pinned session whose EPS
    #: actual is still null: the late-actual catch-up needs it as soon as it exists.
    pending_actual_days: int = 14
    #: With no row after the pinned session, the earliest the next report can
    #: fall is the latest report plus this many days (a quarter is about 91).
    next_gap_days: int = 60
    #: A name whose latest report is older than this is not an active reporter:
    #: only the age cap refreshes it.
    active_days: int = 200
    #: Age cap: ``min_age_days + crc32(symbol) % age_spread_days`` days (7..13), a
    #: per-name stagger so the refresh is spread over the days, not one big night.
    min_age_days: int = 7
    age_spread_days: int = 7


def l7_max_age_days(symbol: str, params: L7ReuseParams = L7ReuseParams()) -> int:
    """The symbol's age cap in days (deterministic, 7..13 by default)."""
    return int(params.min_age_days + zlib.crc32(str(symbol).strip().upper().encode("utf-8")) % params.age_spread_days)


def _row_date(row: Any) -> Optional[date]:
    if not isinstance(row, Mapping):
        return None
    try:
        return date.fromisoformat(str(row.get("event_date") or "")[:10])
    except ValueError:
        return None


def l7_refetch_reason(symbol: str, stored_rows: Optional[Sequence[Mapping[str, Any]]], fetched_on: Any,
                      pinned: date, params: L7ReuseParams = L7ReuseParams()) -> Optional[str]:
    """Why ``symbol``'s ``/earnings`` rows must be fetched again for the pinned
    session ``pinned``, or ``None`` when its stored rows may be reused.

    Judged on the stored rows and the pinned session only, first match wins:
    ``no_entry`` (nothing stored: a failed or never-fetched name is never
    reused), ``bad_stamp`` (``fetched_on`` unreadable or after ``pinned``),
    ``no_dated_rows`` (nothing dated stored: always due),
    ``upcoming`` / ``settling`` / ``pending_actual`` (a report is ahead, just
    past, or its actual has not arrived: see :class:`L7ReuseParams`),
    ``next_unknown`` (no row after ``pinned`` and the next report could be due
    within the upcoming window), ``max_age`` (the per-name age cap). Pure.
    """
    if stored_rows is None:
        return "no_entry"
    try:
        fetched = fetched_on if isinstance(fetched_on, date) else date.fromisoformat(str(fetched_on)[:10])
    except ValueError:
        return "bad_stamp"
    if fetched > pinned:
        return "bad_stamp"
    dated = [(d, r) for r in stored_rows if (d := _row_date(r)) is not None]
    if not dated:
        # Nothing dated stored (a new listing, or FMP's answer was empty): a first report row can appear
        # any night and its estimate must be snapshotted before the report, so the name is always due.
        return "no_dated_rows"
    ahead_to = pinned + timedelta(days=params.upcoming_days)
    if any(pinned < d <= ahead_to for d, _ in dated):
        return "upcoming"
    if any(pinned - timedelta(days=params.settling_days) <= d <= pinned for d, _ in dated):
        return "settling"
    pending_from = pinned - timedelta(days=params.pending_actual_days)
    if any(pending_from <= d <= pinned and r.get("eps_actual") is None for d, r in dated):
        return "pending_actual"
    if not any(d > pinned for d, _ in dated):
        latest = max(d for d, _ in dated)
        if (latest >= pinned - timedelta(days=params.active_days)
                and latest + timedelta(days=params.next_gap_days) <= ahead_to):
            return "next_unknown"
    if (pinned - fetched).days >= l7_max_age_days(symbol, params):
        return "max_age"
    return None


def l7_reuse_plan(symbols: Sequence[str], store: Mapping[str, Mapping[str, Any]], pinned: date,
                  params: L7ReuseParams = L7ReuseParams()) -> Tuple[List[str], Dict[str, str]]:
    """Split ``symbols`` into those whose stored rows are reused and those to
    fetch, with the reason for each fetch: ``(reuse, {symbol: reason})``. A
    store entry is ``{"fetched_on": "YYYY-MM-DD", "rows": [...]}``."""
    reuse: List[str] = []
    refetch: Dict[str, str] = {}
    for sym in symbols:
        entry = store.get(sym)
        rows = entry.get("rows") if isinstance(entry, Mapping) else None
        stamp = entry.get("fetched_on") if isinstance(entry, Mapping) else None
        why = l7_refetch_reason(sym, rows if isinstance(rows, (list, tuple)) else None, stamp, pinned, params)
        if why is None:
            reuse.append(sym)
        else:
            refetch[sym] = why
    return reuse, refetch
