"""Study L11 of the paper lab, sector-neutral net share issuance: the
coverage-only pass (``docs/experiments/l11_net_issuance.md``).

Phase 1 of L11 (``.claude/lab_l11_phase1_coverage_implementation_plan.md``).
This module measures each name's net issuance as it stood on a quarterly
signal day and builds the coverage table, the usable-year count and the STOP
verdict the study file asks for **before any return is computed**. There is no
book, no return and no comparison here: the ``low_issuance`` book is a later PR.

Pure functions over EDGAR ``companyfacts`` dicts and price frames: no network,
no database. ``scripts/lab_backtest.py --study l11 --coverage-only`` fetches
the facts through the shared EDGAR client (its SEC throttle) and calls these.
Share counts are read by :func:`share_count_one_filing`: the same sources as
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
    #: The comparison starts at the first fill on or after this day.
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

def _dei_records(facts: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    try:
        pts = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
    except (KeyError, TypeError):
        return []
    return [p for p in pts if isinstance(p, Mapping)] if isinstance(pts, list) else []


def share_count_one_filing(facts: Mapping[str, Any], as_of: Any) -> Dict[str, Any]:
    """Shares outstanding as of ``as_of`` with every field from ONE filing.

    ``{"value", "filed", "cover", "namespace", "has_dei", "classes"}``. The
    dei cover page is read through ``fundamentals_crosscheck.edgar_shares`` (the
    latest filing on or before ``as_of``, every class record of it summed);
    ``filed`` and ``cover`` (its ``end``, the date the count is as of) are that
    filing's, and ``classes`` is how many records that filing summed. Counting
    records, not distinct values, means two classes with equal counts (A = B =
    50M, which the sum doubles) are caught as multi-class (batch review 30
    br019). Without a dei count, the us-gaap ``CommonStockSharesOutstanding``
    instant with the latest end, value and dates from the same point
    (``classes`` 0: no class information). ``value`` is None unless a positive
    finite number (never 0.0). L8's ``lab_value.share_count`` took ``filed``
    from the latest cover date instead, so a later-filed amendment with an
    older cover date could pair one filing's count with another's date (br016);
    it is left as it is for L2 and L8 (their own decision)."""
    from data.fundamentals_crosscheck import edgar_latest_instant, edgar_shares

    out: Dict[str, Any] = {"value": None, "filed": None, "cover": None, "namespace": None,
                           "has_dei": False, "classes": 0}
    day = pd.Timestamp(as_of).date()
    dei, _why = edgar_shares(facts, day)
    if dei is not None:
        out.update({"has_dei": True, "namespace": "dei", "filed": dei.filed, "cover": dei.period_end})
        same = [p for p in _dei_records(facts)
                if str(p.get("filed") or "")[:10] == dei.filed and str(p.get("end") or "")[:10] == dei.period_end
                and p.get("val") is not None]
        by_accn: Dict[Any, int] = {}
        for p in same:
            by_accn[p.get("accn")] = by_accn.get(p.get("accn"), 0) + 1
        # edgar_shares sums the accession with the most records: the same one here.
        out["classes"] = max(by_accn.values()) if by_accn else 0
        v = dei.value
    else:
        sv = edgar_latest_instant(facts, "CommonStockSharesOutstanding", day, unit="shares", namespace="us-gaap")
        if sv is None:
            return out
        out.update({"namespace": "us-gaap", "filed": sv.filed, "cover": sv.period_end})
        v = sv.value
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return out
    if math.isfinite(fv) and fv > 0:
        out["value"] = fv
    return out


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
                           "mixed_namespace": False, "gap_days": None}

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
                     "gap_days": r.get("gap_days") if r.get("gap_days") is not None else float("nan")}
    return pd.DataFrame.from_dict(rows, orient="index", columns=["issuance", "status", "mixed_namespace", "gap_days"])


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
