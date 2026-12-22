"""Study L11 of the paper lab, sector-neutral net share issuance: the
coverage-only pass (``docs/experiments/l11_net_issuance.md``).

Phase 1 of L11 (``.claude/lab_l11_phase1_coverage_implementation_plan.md``).
This module measures each name's net issuance as it stood on a quarterly
signal day and builds the coverage table, the usable-year count and the STOP
verdict the study file asks for **before any return is computed**. Since the
operator's go-ahead of 2026-12-21 it also builds the books (:func:`l11_schedules`,
:func:`build_l11_books`; the study file's dated note of 2026-12-21, later):
quarterly, within each sector peer group the lowest 20% of issuance enters and
a held name stays while in the group's lowest 40%, equal weight, fully
invested; the opposite tail is the exploratory ``high_issuance`` book.

Pure functions over EDGAR ``companyfacts`` dicts and price frames: no network,
no database. ``scripts/lab_backtest.py --study l11 --coverage-only`` fetches
the facts through the shared EDGAR client (its SEC throttle) and calls these.
Share counts are read by :func:`share_count_one_filing` (in ``lab_value``
since 2026-12-20, shared with L8): the same sources as
L8's :func:`validation.lab_value.share_count` (the dei cover page with every
class record of one filing summed, else the us-gaap instant), but the count,
its filed date, its cover date and its class count all come from **one
filing** (the dated note of 2026-12-20, batch review 30 br015/br016/br019).

Net issuance on signal day d (:func:`issuance_asof`)
----------------------------------------------------
``ln(S_new / S_old adjusted)`` where

* **S_new** is the latest share-count filing filed on or before d, at most
  ``max_input_age_days`` (400) days old (L8's age limit);
* **S_old** is the latest filing filed on or before (S_new's filed date −
  ``old_min_gap_days`` 330) and not before (S_new's filed date −
  ``old_max_gap_days`` 455): a filing about a year earlier, tolerating the
  filing calendar;
* **splits** between the two counts' **cover dates** (the dates the counts are
  as of, a few weeks before each filing; the dated note of 2026-12-20) scale
  S_old into S_new's share units
  (``lab_quality.split_index``, at 20% or more apart, the dated note of
  2026-12-08). A count whose cover date is before the first bar cannot be
  checked for a split, so that name is ``no_split_data`` (unmeasured);
* an |ln| above ``outlier_abs_ln`` (1.0, a count that moved more than 2.7
  times in a year) is a share-class, merger or data artifact: ``outlier``.

Each name gets one status per signal day, the first that applies in
:data:`STATUSES` order, so the coverage table's columns add up to the members.
A filer whose facts raise is ``error`` (counted, never measured), so one bad
filer never stops the pass. ``ok`` means measured.

The STOP rule (:func:`stop_verdict`, fixed in the study file before any data
was pulled): a year is usable if at every quarterly signal that year at least
``usable_share`` of the universe is measured; the group stops if fewer than
``min_usable_years`` years are usable, or fewer than ``min_ranked_median``
names are ranked (measured and in a sector peer group) in the median quarter,
taken over the quarters of usable years (the dated note of 2026-12-16).
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation import lab_quality, lab_value
from validation.lab_value import share_count_one_filing  # noqa: F401 -- L11's reader lives with L8's since 2026-12-20

__all__ = [
    "SHARE_CONCEPTS",
    "share_count_one_filing",
    "ShareCountMemo",
    "STATUSES",
    "SPLIT_THRESHOLD",
    "L11Params",
    "trim_companyfacts",
    "issuance_asof",
    "issuance_inputs_asof",
    "l11_coverage",
    "coverage_by_year",
    "coverage_by_sector",
    "usable_years",
    "stop_verdict",
    "REBALANCE_MONTHS",
    "TAILS",
    "L11BookParams",
    "rank_by_issuance",
    "l11_schedules",
    "first_fill_from",
    "comparison_start",
    "window_from_coverage",
    "schedule_overlap",
    "build_l11_books",
]

#: Share count concepts, in L8's (``extract_shares``'s) order.
SHARE_CONCEPTS: Tuple[Tuple[str, str], ...] = lab_value.SHARE_CONCEPTS
#: One status per name per signal day, tested in this order. ``ok`` is measured.
STATUSES: Tuple[str, ...] = (
    "error",
    "fetch_failed",
    "no_facts",
    "multi_class",
    "no_shares",
    "stale_shares",
    "no_prior_shares",
    "no_split_data",
    "outlier",
    "ok",
)
#: "20% or more apart" (l11_net_issuance.md, dated note of 2026-12-08), as the
#: ``lab_quality.split_index`` threshold. That function flags a move strictly
#: beyond its threshold, so the constant sits a hair under 1.2 to make 1.2
#: itself (a 6-for-5 split) count, as well as 5-for-4 (1.25) and 4-for-3.
SPLIT_THRESHOLD: float = 1.2 * (1.0 - 1e-9)


@dataclass(frozen=True)
class L11Params:
    """L11's constants (``docs/experiments/l11_net_issuance.md``). Fixed now."""

    #: A share-count filing older than this on the signal day is missing (L8's rule).
    max_input_age_days: int = 400
    #: S_old is filed at least this many days before S_new ...
    old_min_gap_days: int = 330
    #: ... and at most this many.
    old_max_gap_days: int = 455
    #: As-traded against adjusted move beyond this factor is a split.
    split_threshold: float = SPLIT_THRESHOLD
    #: |ln(S_new / S_old adjusted)| above this is an artifact, left unmeasured.
    outlier_abs_ln: float = 1.0
    #: STOP rule: a year is usable if every signal in it measured this share of members.
    usable_share: float = 0.5
    #: STOP rule: fewer usable years than this stops the group.
    min_usable_years: int = 8
    #: STOP rule: fewer names ranked than this in the median quarter stops the group.
    min_ranked_median: int = 25
    #: The floor of :func:`window_from_coverage`: January 1 of the read's first usable
    #: year, never before this day. The primary comparison starts from that year
    #: (operator, 2026-12-21), not from this day.
    study_start: str = "2010-01-01"


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------

def trim_companyfacts(facts: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Only the share-count concepts, from a full EDGAR ``companyfacts`` dict,
    so the operator's cache holds a few hundred points per name. ``{}`` when
    there is nothing to keep (a real "no facts", never a fetch failure)."""
    ns_all = (facts or {}).get("facts") if isinstance(facts, Mapping) else None
    if not isinstance(ns_all, Mapping):
        return {}
    kept: Dict[str, Dict[str, Any]] = {}
    for ns, concept in SHARE_CONCEPTS:
        src = ns_all.get(ns)
        if isinstance(src, Mapping) and concept in src:
            kept.setdefault(ns, {})[concept] = src[concept]
    return {"facts": kept} if kept else {}


# ---------------------------------------------------------------------------
# One name, one signal day
# ---------------------------------------------------------------------------

class ShareCountMemo:
    """:func:`share_count_one_filing` memoised for one coverage pass (batch
    review 30 br018: about 60 quarters x the universe x two reads, each
    re-parsing every point).

    Exact, not approximate: the answer depends only on the share points filed
    on or before ``as_of``, and that set is the same for every ``as_of`` that
    has the same latest filed date at or before it. So the key is
    ``(symbol, that latest filed date)``: S_old of one quarter and S_new of
    an earlier one often share it, and so do consecutive quarters with no new
    filing. Filed dates are ISO strings, so string order is date order."""

    def __init__(self) -> None:
        self._filed: Dict[str, List[str]] = {}
        self._results: Dict[Tuple[str, Optional[str]], Dict[str, Any]] = {}
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _filed_dates(facts: Mapping[str, Any]) -> List[str]:
        out = set()
        for ns, concept in SHARE_CONCEPTS:
            try:
                pts = facts["facts"][ns][concept]["units"]["shares"]
            except (KeyError, TypeError):
                continue
            for p in pts if isinstance(pts, list) else []:
                if isinstance(p, Mapping):
                    f = str(p.get("filed") or "")[:10]
                    if len(f) == 10:
                        out.add(f)
        return sorted(out)

    def get(self, symbol: str, facts: Mapping[str, Any], as_of: Any) -> Dict[str, Any]:
        dates = self._filed.get(symbol)
        if dates is None:
            dates = self._filed[symbol] = self._filed_dates(facts)
        i = bisect.bisect_right(dates, pd.Timestamp(as_of).strftime("%Y-%m-%d"))
        key = (symbol, dates[i - 1] if i else None)
        hit = self._results.get(key)
        if hit is None:
            self.misses += 1
            hit = self._results[key] = share_count_one_filing(facts, as_of)
        else:
            self.hits += 1
        return dict(hit)


def _iso(ts: pd.Timestamp) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%d")


def _cum_at(splits: pd.Series, day: pd.Timestamp) -> Optional[float]:
    """The cumulative split index on the latest session on or before ``day``;
    ``None`` when ``day`` is before the first bar or the value is unusable."""
    idx = splits.index.searchsorted(pd.Timestamp(day), side="right") - 1
    if idx < 0:
        return None
    try:
        v = float(splits.iloc[idx])
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def issuance_asof(facts: Optional[Mapping[str, Any]], splits: Optional[pd.Series], day: pd.Timestamp,
                  params: L11Params = L11Params(),
                  share_count: Callable[[Mapping[str, Any], Any], Dict[str, Any]] = share_count_one_filing
                  ) -> Dict[str, Any]:
    """One name's net issuance as it stood at the close of ``day`` (see the
    module docstring). Returns ``{"issuance", "status", ...}``; ``issuance`` is
    NaN unless ``status`` is ``ok`` (or ``outlier``, which keeps the value for
    the report but is never measured). ``splits`` is the name's cumulative
    split index by session (``lab_quality.split_index``)."""
    day = pd.Timestamp(day).normalize()
    out: Dict[str, Any] = {"issuance": float("nan"), "status": None, "shares_new": None, "shares_new_filed": None,
                           "shares_new_cover": None, "shares_old": None, "shares_old_filed": None,
                           "shares_old_cover": None, "split_factor": None,
                           "mixed_namespace": False, "gap_days": None, "namespace": None}

    def done(status: str) -> Dict[str, Any]:
        out["status"] = status
        return out

    if facts is None:
        # The EDGAR fetch failed (retried next run): unknown, not "EDGAR has
        # nothing". Kept apart so a transient SEC outage cannot pass for thin
        # coverage in the STOP rule (batch review 30 br010).
        return done("fetch_failed")
    if not facts or not (facts.get("facts") if isinstance(facts, Mapping) else None):
        return done("no_facts")
    new = share_count(facts, day.date())
    if new["classes"] > 1:
        return done("multi_class")
    if new["value"] is None or not new["filed"]:
        return done("no_shares")
    filed_new = pd.Timestamp(new["filed"])
    out["shares_new"], out["shares_new_filed"] = new["value"], new["filed"]
    out["namespace"] = new.get("namespace")
    if (day - filed_new).days > params.max_input_age_days:
        return done("stale_shares")
    old_as_of = (filed_new - timedelta(days=params.old_min_gap_days)).date()
    old = share_count(facts, old_as_of)
    if old["classes"] > 1:
        return done("multi_class")
    if old["value"] is None or not old["filed"]:
        return done("no_prior_shares")
    filed_old = pd.Timestamp(old["filed"])
    if (filed_new - filed_old).days > params.old_max_gap_days:
        return done("no_prior_shares")
    out["shares_old"], out["shares_old_filed"] = old["value"], old["filed"]
    out["gap_days"] = int((filed_new - filed_old).days)
    out["mixed_namespace"] = new["namespace"] != old["namespace"]
    # The counts are as of their cover dates, not their filed dates: a split
    # that went ex between a cover date and its filing is already in neither
    # or both counts' units accordingly (batch review 30 br015). The filed
    # dates still decide what is known on ``day`` (point in time).
    cover_old = pd.Timestamp(old["cover"]) if old.get("cover") else filed_old
    cover_new = pd.Timestamp(new["cover"]) if new.get("cover") else filed_new
    out["shares_old_cover"], out["shares_new_cover"] = _iso(cover_old), _iso(cover_new)
    if splits is None or len(splits) == 0 or cover_old < pd.Timestamp(splits.index[0]):
        return done("no_split_data")
    c_old = _cum_at(splits, cover_old)
    c_new = _cum_at(splits, cover_new)
    if c_old is None or c_new is None:
        return done("no_split_data")
    # split_index: a price on day r in the share units of day a is raw[r]*C[a]/C[r];
    # a share count moves the other way, so S_old in S_new's units is S_old*C[old]/C[new].
    factor = c_old / c_new
    out["split_factor"] = factor
    adj_old = old["value"] * factor
    if not (math.isfinite(adj_old) and adj_old > 0):
        return done("no_split_data")
    value = math.log(new["value"] / adj_old)
    if not math.isfinite(value):
        return done("no_split_data")
    out["issuance"] = float(value)
    if abs(value) > params.outlier_abs_ln:
        return done("outlier")
    return done("ok")


def issuance_inputs_asof(facts: Mapping[str, Optional[Mapping[str, Any]]], splits: pd.DataFrame,
                         symbols: Iterable[str], day: pd.Timestamp,
                         params: L11Params = L11Params(), memo: Optional[ShareCountMemo] = None) -> pd.DataFrame:
    """Issuance and status for each symbol on ``day``, indexed by symbol.
    ``memo`` (one per coverage pass) reuses share counts across quarters."""
    rows: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        sym = str(sym)
        sp = splits[sym] if sym in splits.columns else None
        try:
            if memo is None:
                r = issuance_asof(facts.get(sym), sp, day, params)
            else:
                r = issuance_asof(facts.get(sym), sp, day, params,
                                  share_count=lambda f, a, _s=sym: memo.get(_s, f, a))
        except Exception as exc:  # noqa: BLE001 -- one bad filer never stops the pass
            r = {"issuance": float("nan"), "status": "error", "mixed_namespace": False, "gap_days": None}
            r["error"] = str(exc)
        rows[sym] = {"issuance": r["issuance"], "status": r["status"],
                     "mixed_namespace": bool(r.get("mixed_namespace")),
                     "gap_days": r.get("gap_days") if r.get("gap_days") is not None else float("nan"),
                     "namespace": r.get("namespace")}
    return pd.DataFrame.from_dict(rows, orient="index",
                                  columns=["issuance", "status", "mixed_namespace", "gap_days", "namespace"])


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------

def _default_peer_groups(sector_by_ticker: Mapping[str, Any]) -> Dict[str, List[str]]:
    from signals.sector_quality_rank import sector_peer_groups

    return sector_peer_groups(sector_by_ticker)


def _sector_key(label: Any) -> str:
    if label is None or (isinstance(label, float) and math.isnan(label)) or not str(label).strip():
        return "(no label)"
    return str(label)


def l11_coverage(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                 universe: Mapping[pd.Timestamp, Sequence[str]],
                 facts: Mapping[str, Optional[Mapping[str, Any]]], sector_of: Mapping[str, Any], *,
                 params: L11Params = L11Params(),
                 peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None
                 ) -> List[Dict[str, Any]]:
    """One coverage row per quarterly signal day: members, each status's
    count, ``measured`` (status ``ok``), ``with_sector`` (in a peer group),
    ``ranked`` (measured and in a peer group), how many measured names mixed
    dei and us-gaap counts, the median gap between the two filings, and the
    measured names' issuance quantiles (a plumbing check, not a result), plus a
    per-sector breakdown. Computes no return."""
    peer_groups_fn = peer_groups_fn or _default_peer_groups
    cal = pd.DatetimeIndex(adj_close.index)
    raw = raw_close.reindex(cal)
    splits = lab_quality.split_index(raw, adj_close, params.split_threshold)
    rows: List[Dict[str, Any]] = []
    memo = ShareCountMemo()
    for s in sorted(pd.Timestamp(d) for d in universe):
        members = [str(m) for m in universe[s]]
        if not members:
            continue
        inputs = issuance_inputs_asof(facts, splits, members, s, params, memo=memo)
        groups = peer_groups_fn({m: sector_of.get(m) for m in members})
        group_of = {m: g for g, ms in groups.items() for m in ms}
        row: Dict[str, Any] = {"signal_day": s.strftime("%Y-%m-%d"), "members": len(members)}
        for st in STATUSES:
            row[st] = int((inputs["status"] == st).sum())
        ok = inputs["status"] == "ok"
        in_group = inputs.index.to_series().map(lambda m: m in group_of)
        row["measured"] = int(ok.sum())
        row["with_sector"] = int(in_group.sum())
        row["ranked"] = int((ok & in_group).sum())
        row["mixed_namespace"] = int((ok & inputs["mixed_namespace"]).sum())
        gaps = inputs.loc[ok, "gap_days"].to_numpy(dtype=float)
        row["median_gap_days"] = float(np.median(gaps)) if len(gaps) else None
        vals = inputs.loc[ok, "issuance"].to_numpy(dtype=float)
        vals = vals[np.isfinite(vals)]
        for key, q in (("issuance_p05", 0.05), ("issuance_median", 0.5), ("issuance_p95", 0.95)):
            row[key] = float(np.quantile(vals, q)) if len(vals) else None
        by_sector: Dict[str, Dict[str, int]] = {}
        for m in members:
            cell = by_sector.setdefault(_sector_key(sector_of.get(m)), {"members": 0, "ranked": 0, "outlier": 0})
            cell["members"] += 1
            st = inputs.at[m, "status"]
            if st == "ok" and m in group_of:
                cell["ranked"] += 1
            if st == "outlier":
                cell["outlier"] += 1
        row["by_sector"] = by_sector
        row["outlier_names"] = sorted(inputs.index[inputs["status"] == "outlier"])
        row["multi_class_names"] = sorted(inputs.index[inputs["status"] == "multi_class"])
        rows.append(row)
    return rows


def coverage_by_year(coverage: Sequence[Mapping[str, Any]], params: L11Params = L11Params()
                     ) -> List[Dict[str, Any]]:
    """Each status's share of members, averaged over a year's rebalances, with
    ``measured``, ``with_sector`` and ``ranked`` likewise; the year's **lowest**
    measured share (the number the usable-year rule reads), whether the year is
    usable, the mean count of outliers dropped per rebalance, and the median
    issuance of the year's measured names (pooled medians of each signal)."""
    if not coverage:
        return []
    frame = pd.DataFrame([{k: v for k, v in r.items()
                           if k not in ("by_sector", "outlier_names", "multi_class_names")} for r in coverage])
    frame["year"] = pd.to_datetime(frame["signal_day"]).dt.year
    out: List[Dict[str, Any]] = []
    for year, g in frame.groupby("year"):
        denom = g["members"].replace(0, np.nan)
        row: Dict[str, Any] = {"year": int(year), "rebalances": int(len(g)), "members": float(g["members"].mean())}
        for c in ("measured", "with_sector", "ranked") + STATUSES:
            row[c] = float((g[c] / denom).mean())
        share = (g["measured"] / denom)
        row["min_measured_share"] = float(share.min()) if share.notna().any() else None
        row["usable"] = bool(row["min_measured_share"] is not None
                             and row["min_measured_share"] >= params.usable_share)
        row["ranked_names_mean"] = float(g["ranked"].mean())
        row["outliers_per_rebalance"] = float(g["outlier"].mean())
        med = pd.to_numeric(g["issuance_median"], errors="coerce").dropna()
        row["issuance_median"] = float(med.median()) if len(med) else None
        out.append(row)
    return out


def coverage_by_sector(coverage: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Per sector label, pooled over every rebalance: member-rebalances, the
    share ranked, and the outlier count."""
    pooled: Dict[str, Dict[str, int]] = {}
    for r in coverage:
        for sector, cell in (r.get("by_sector") or {}).items():
            acc = pooled.setdefault(sector, {"members": 0, "ranked": 0, "outlier": 0})
            for k in acc:
                acc[k] += int(cell.get(k, 0))
    return [{"sector": sector, "member_rebalances": acc["members"],
             "ranked": (acc["ranked"] / acc["members"]) if acc["members"] else None,
             "outlier": acc["outlier"]} for sector, acc in sorted(pooled.items())]


# ---------------------------------------------------------------------------
# The STOP rule
# ---------------------------------------------------------------------------

def usable_years(coverage: Sequence[Mapping[str, Any]], params: L11Params = L11Params()) -> List[int]:
    """Years in which, at every quarterly signal, at least ``usable_share`` of
    the universe was measured."""
    return [r["year"] for r in coverage_by_year(coverage, params) if r["usable"]]


def stop_verdict(coverage: Sequence[Mapping[str, Any]], params: L11Params = L11Params()) -> Dict[str, Any]:
    """The study file's STOP rule applied to a coverage table. ``stop`` is True
    when fewer than ``min_usable_years`` years are usable, or when fewer than
    ``min_ranked_median`` names are ranked in the median quarter of the usable
    years (no usable quarter at all stops it too). The reasons are listed; the
    thresholds are never changed after the pass."""
    years = usable_years(coverage, params)
    in_usable = [int(r["ranked"]) for r in coverage if int(str(r["signal_day"])[:4]) in set(years)]
    median_ranked = float(np.median(in_usable)) if in_usable else None
    reasons: List[str] = []
    if len(years) < params.min_usable_years:
        reasons.append(f"{len(years)} usable years, fewer than {params.min_usable_years}")
    if median_ranked is None:
        reasons.append("no usable quarter, so no median ranked count")
    elif median_ranked < params.min_ranked_median:
        reasons.append(f"{median_ranked:g} names ranked in the median usable quarter, "
                       f"fewer than {params.min_ranked_median}")
    # A fetch failure lowers ``measured`` for a reason that says nothing about
    # the signal: the verdict is then provisional until a run with none
    # (batch review 30 br010). The thresholds and the rule are unchanged.
    failed = int(sum(int(r.get("fetch_failed", 0) or 0) for r in coverage))
    return {"stop": bool(reasons), "provisional": failed > 0, "fetch_failed_member_quarters": failed,
            "usable_years": years, "n_usable_years": len(years),
            "median_ranked_in_usable_quarters": median_ranked,
            "thresholds": {"usable_share": params.usable_share, "min_usable_years": params.min_usable_years,
                           "min_ranked_median": params.min_ranked_median},
            "reasons": reasons}


# ---------------------------------------------------------------------------
# The books (operator go-ahead of 2026-12-21; the study file's dated note of
# 2026-12-21, later, fixes the choices below before any real data was read)
# ---------------------------------------------------------------------------

#: Signal months: the last session of March, June, September and December (L8's days).
REBALANCE_MONTHS: Tuple[int, ...] = lab_value.REBALANCE_MONTHS
#: The two tails a schedule pass builds: the treatment and the exploratory opposite tail.
TAILS: Tuple[str, ...] = ("low_issuance", "high_issuance")
#: ``issuance_asof``'s namespace for a count that fell back to the us-gaap instant.
US_GAAP = "us-gaap"


@dataclass(frozen=True)
class L11BookParams:
    """The ``low_issuance`` book's constants (study file, 2026-12-08 and the
    dated note of 2026-12-21, later). Fixed; never tuned."""

    #: A group enters its lowest ``enter_frac`` (``lab_value.round_count``: half up, at least one) ...
    enter_frac: float = 0.2
    #: ... and keeps a held name while it is in the group's lowest ``exit_frac``.
    exit_frac: float = 0.4
    #: The comparison starts at the first fill on or after this day at which both arms
    #: hold names. The default is the registered 2010 floor, which gives the exploratory
    #: ``from_registered_start`` read. The primary read replaces it with January 1 of
    #: the read's own first usable year (operator, 2026-12-21) ...
    study_start: str = "2010-01-01"
    #: ... and never before the registration's floor.
    registered_floor: str = "2010-01-01"


def rank_by_issuance(inputs: pd.DataFrame, groups: Mapping[str, Sequence[str]], *,
                     lowest_first: bool = True) -> Dict[str, List[str]]:
    """Each peer group's ``ok`` names by issuance, lowest first (``lowest_first``)
    or highest first, ties by symbol (``lab_books.rank_members``). A name that
    is not ``ok`` or is in no group is not ranked, never given a filler value."""
    from validation.lab_books import rank_members

    ok = inputs.index[inputs["status"] == "ok"]
    iss = inputs.loc[ok, "issuance"].astype(float)
    score = -iss if lowest_first else iss
    return {g: rank_members(score, [m for m in ms if m in score.index]) for g, ms in groups.items()}


def l11_schedules(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                  universe: Mapping[pd.Timestamp, Sequence[str]],
                  facts: Mapping[str, Optional[Mapping[str, Any]]], sector_of: Mapping[str, Any], *,
                  params: L11Params = L11Params(), book_params: L11BookParams = L11BookParams(),
                  exec_lag: int = 1,
                  peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None
                  ) -> Dict[str, Any]:
    """The fill-day targets of ``low_issuance`` (the treatment) and
    ``high_issuance`` (the exploratory opposite tail). ``universe`` maps each
    quarterly signal day to its members; issuance is read as of that day's
    close (:func:`issuance_inputs_asof`, filed dates only), ranked within each
    ``sector_peer_groups`` group of that day's members, banded per group
    (``lab_value.group_banded_selection``), equal weight across every held
    name, filled ``exec_lag`` sessions later. ``adj_close``'s index is the
    calendar. Computes no return.

    The log has one row per signal: members, measured, ranked, groups, held per
    tail, outliers dropped, and the us-gaap-fallback counts (ranked names, and
    low_issuance's held names, whose newer count is the us-gaap instant).

    ``rankable_schedule`` (EXPLORATORY, operator request of 2026-12-21 after a design
    review; decides nothing): equal weight across every name ranked that signal day
    (EDGAR-measured and in a sector peer group), filled on the same day, so
    low_issuance can be read against the names L11 could rank."""
    from validation.lab_books import _equal_weights, fill_days

    peer_groups_fn = peer_groups_fn or _default_peer_groups
    cal = pd.DatetimeIndex(adj_close.index)
    raw = raw_close.reindex(cal)
    splits = lab_quality.split_index(raw, adj_close, params.split_threshold)
    signals = sorted(pd.Timestamp(d) for d in universe)
    fills = fill_days(cal, signals, exec_lag)
    sched: Dict[str, Dict[pd.Timestamp, Dict[str, float]]] = {t: {} for t in TAILS}
    held: Dict[str, List[str]] = {t: [] for t in TAILS}
    rankable: Dict[pd.Timestamp, Dict[str, float]] = {}
    log: List[Dict[str, Any]] = []
    memo = ShareCountMemo()
    for s in signals:
        if s not in fills:
            continue
        members = [str(m) for m in universe[s]]
        if not members:
            continue
        inputs = issuance_inputs_asof(facts, splits, members, s, params, memo=memo)
        groups = peer_groups_fn({m: sector_of.get(m) for m in members})
        ranked_low = rank_by_issuance(inputs, groups, lowest_first=True)
        ranked_high = rank_by_issuance(inputs, groups, lowest_first=False)
        for tail, ranked in (("low_issuance", ranked_low), ("high_issuance", ranked_high)):
            held[tail] = lab_value.group_banded_selection(ranked, held[tail], book_params.enter_frac,
                                                          book_params.exit_frac)
            sched[tail][fills[s]] = _equal_weights(held[tail])
        ranked_names = {m for v in ranked_low.values() for m in v}
        rankable[fills[s]] = _equal_weights(sorted(ranked_names))
        gaap = set(inputs.index[inputs["namespace"] == US_GAAP])
        log.append({
            "signal_day": s.strftime("%Y-%m-%d"),
            "fill_day": fills[s].strftime("%Y-%m-%d"),
            "members": len(members),
            "measured": int((inputs["status"] == "ok").sum()),
            "ranked": len(ranked_names),
            "groups": int(sum(1 for v in ranked_low.values() if v)),
            "held_low_issuance": len(held["low_issuance"]),
            "held_high_issuance": len(held["high_issuance"]),
            "outliers": int((inputs["status"] == "outlier").sum()),
            "us_gaap_fallback_ranked": len(ranked_names & gaap),
            "us_gaap_fallback_held": len(set(held["low_issuance"]) & gaap),
        })
    return {"schedules": sched, "log": log, "rankable_schedule": rankable}


def first_fill_from(schedule: Mapping[pd.Timestamp, Mapping[str, float]], floor: Any) -> Optional[pd.Timestamp]:
    """The first fill on or after ``floor`` that holds names, else None."""
    floor = pd.Timestamp(floor)
    return next((pd.Timestamp(f) for f in sorted(schedule) if schedule[f] and pd.Timestamp(f) >= floor), None)


def comparison_start(calendar: pd.DatetimeIndex, treatment_schedule: Mapping[pd.Timestamp, Mapping[str, float]],
                     control_start: Optional[pd.Timestamp],
                     book_params: L11BookParams = L11BookParams()) -> Optional[pd.Timestamp]:
    """The session after the later of (the treatment's first fill on or after
    ``study_start``, never before ``registered_floor``, that holds names) and
    the control's first fill: both arms invested, as ``_later_start``. None
    when either arm never holds names."""
    floor = max(pd.Timestamp(book_params.study_start), pd.Timestamp(book_params.registered_floor))
    first = first_fill_from(treatment_schedule, floor)
    if first is None or control_start is None:
        return None
    t = max(first, pd.Timestamp(control_start))
    cal = pd.DatetimeIndex(calendar)
    later = cal[cal > t]
    return pd.Timestamp(later[0]) if len(later) else None


#: The first usable year the coverage pass found on real data (l11_net_issuance.md, note of
#: 2026-12-21). A recorded result, not a registered date: the registered floor is ``study_start``.
COVERAGE_PASS_FIRST_USABLE_YEAR: int = 2012


def window_from_coverage(coverage: Sequence[Mapping[str, Any]], params: L11Params = L11Params()) -> Dict[str, Any]:
    """January 1 of the first usable year in the coverage table (never before
    ``params.study_start``). The read's primary window starts here (operator,
    2026-12-21); the registered floor ``L11BookParams.study_start`` is read
    beside it, exploratory."""
    years = usable_years(coverage, params)
    if not years:
        return {"first_usable_year": None, "start_date": None}
    start = max(pd.Timestamp(f"{min(years)}-01-01"), pd.Timestamp(params.study_start))
    return {"first_usable_year": int(min(years)), "start_date": start.strftime("%Y-%m-%d")}


def window_matches_coverage_pass(window: Mapping[str, Any]) -> Optional[bool]:
    """Whether ``window`` (:func:`window_from_coverage`) still starts at the coverage pass's first
    usable year. A label for the read: False means the inputs have moved the primary window since
    that pass. ``None`` when the read has no usable year. Nothing acts on it."""
    year = window.get("first_usable_year")
    return None if year is None else year == COVERAGE_PASS_FIRST_USABLE_YEAR


def schedule_overlap(a: Mapping[pd.Timestamp, Mapping[str, float]],
                     b: Mapping[pd.Timestamp, Mapping[str, float]]) -> Dict[str, Any]:
    """Names shared by two books, from names alone: at each of ``a``'s fills,
    the share of ``a``'s names held by ``b``'s latest fill on or before it.
    ``None`` when the two never hold names at the same time."""
    b_days = sorted(pd.Timestamp(d) for d in b)
    shares: List[float] = []
    for f in sorted(pd.Timestamp(d) for d in a):
        names = set(a[f])
        i = bisect.bisect_right(b_days, f)
        if not names or i == 0:
            continue
        other = set(b[b_days[i - 1]])
        if other:
            shares.append(len(names & other) / len(names))
    return {"fills_compared": len(shares), "mean_share_of_names_shared": float(np.mean(shares)) if shares else None}


def build_l11_books(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                    universe: Mapping[pd.Timestamp, Sequence[str]],
                    facts: Mapping[str, Optional[Mapping[str, Any]]], sector_of: Mapping[str, Any],
                    cost_model: Any, *, sleeve_cash: float = 5_000.0, params: L11Params = L11Params(),
                    book_params: L11BookParams = L11BookParams(),
                    peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None
                    ) -> Dict[str, Any]:
    """``low_issuance`` and ``high_issuance``, net of ``TieredCostModel`` costs
    (as-traded closes price the trades, adjusted closes give the returns), each
    simulated from its first fill that holds names. The comparison start needs
    the control too, so it is set by the caller (:func:`comparison_start`)."""
    from validation.lab_books import simulate_book
    from validation.lab_price_books import from_first_holding

    built = l11_schedules(raw_close, adj_close, universe, facts, sector_of, params=params,
                          book_params=book_params, peer_groups_fn=peer_groups_fn)
    trade = raw_close.reindex(adj_close.index)
    books = {t: simulate_book(t, adj_close, from_first_holding(built["schedules"][t]), sleeve_cash=sleeve_cash,
                              cost_model=cost_model, trade_prices=trade)
             for t in TAILS}
    return {"books": books, "schedules": built["schedules"], "log": built["log"], "params": params,
            "book_params": book_params, "rankable_schedule": built["rankable_schedule"]}
