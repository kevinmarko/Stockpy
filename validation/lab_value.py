"""Study L8 of the paper lab, sector-neutral value: earnings yield from
point-in-time SEC filings, and the coverage-only pass
(``docs/experiments/l8_value.md``).

Phase 1 of the paper lab, PR 2 of the L5-L9 plan
(``.claude/paper_lab_l5_l9_phase1_implementation_plan.md``). This module
computes each name's E/P as it stood on a signal day and the coverage table
the study file asks for before any return is computed. Lab plan PR 4 added
the ``cheap`` book (:func:`l8_schedules`, :func:`build_l8_books`: top 20% per
peer group, 20/40 band) and the share-class screen: the share count against the
average share count of the same filing (:func:`share_count_check`,
``share_mismatch`` / ``no_share_check``; the study file's dated note of
2026-12-22, which replaced the FMP market-value cross-check of 2026-11-30).

Pure functions over EDGAR ``companyfacts`` dicts and price frames: no
network, no database. ``scripts/lab_backtest.py --study l8 --coverage-only``
fetches the facts through the shared EDGAR client (its SEC throttle) and
calls these.

E/P on signal day d (:func:`earnings_yield_asof`)
-------------------------------------------------
* **Net income, TTM**: ``data/fundamentals_crosscheck.py::edgar_flow_ttm``
  for ``NetIncomeLoss`` and ``ProfitLoss`` (us-gaap), or ``ProfitLoss``
  (ifrs-full, in USD) for a filer that tags neither in us-gaap. Of the
  concepts with a value, the one whose period ends latest is used, a tie
  going to ``NetIncomeLoss``: the same rule ``data/sneqr_quality_facts.py``
  applies to this concept group for L3's accrual input. Only points filed on
  or before d are read.
* **Shares**: :func:`share_count_one_filing` (``extract_shares``'s sources:
  dei cover-page count summed over one filing's records, else us-gaap
  ``CommonStockSharesOutstanding``), filed on or before d, with the count,
  its dates and its class count from one filing (2026-12-20). A missing or
  non-positive count is ``None``, never zero shares.
* **Age**: an input whose filing (its SEC ``filed`` date; for a TTM, the
  latest filed of its parts) is more than 400 days before d is missing.
* **Splits**: the share count is in the units of its filing. A split between
  that filing and d is found from as-traded against adjusted closes
  (``lab_quality.split_index``, more than 25% apart) and the count is
  scaled by it. A filing older than the first bar cannot be checked for a
  split, so that name is not ranked (``no_split_data``).
* **Share check** (:func:`share_count_check`): the count must be within a
  factor of 1.25 of an average share count reported in the same filing, else
  the name is not ranked (``share_mismatch``; ``no_share_check`` when the
  filing has no average). A mis-scaled average (x10^3 or x10^6) is excused
  when the count matches the filer's own earlier checked counts.
* **Market value**: scaled shares times the as-traded close on d itself (a
  missing close is ``no_price``, not a carried price).
* E/P = net income / market value. A loss gives a negative E/P, which is
  ranked (at the bottom of its group), never dropped or filled.

Not ranked, and counted (the study file's "Honest data gaps")
-----------------------------------------------------------------------
* **Multi-class filers**: a dei cover page that reports more than one share
  count for the same date in the same filing (one per class). Company facts
  leave out the per-class counts, so this cannot fire there; the share check
  catches such filers instead.
* **IFRS filers with no dei share count**: ``extract_shares`` reads only dei
  and us-gaap, so an IFRS filer without a dei count is not ranked, even if a
  us-gaap count happens to exist.

Each name gets one status per signal day, the first that applies in
:data:`STATUSES` order, so the coverage table's columns add up to the
members. A filer whose facts raise inside the EDGAR helpers is ``error``
(counted, never ranked), so one bad filer never stops the pass.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from data.fundamentals_crosscheck import SourceValue, edgar_flow_ttm, edgar_latest_instant
from validation import lab_quality

__all__ = [
    "share_count_one_filing",
    "NET_INCOME_CONCEPTS",
    "SHARE_CONCEPTS",
    "AVERAGE_SHARE_CONCEPTS",
    "average_shares_in_filing",
    "share_count_check",
    "share_check_by_year",
    "pit_verdict",
    "STATUSES",
    "L8Params",
    "trim_companyfacts",
    "net_income_namespace",
    "ttm_net_income",
    "earnings_yield_asof",
    "value_inputs_asof",
    "l8_coverage",
    "coverage_by_year",
    "coverage_by_sector",
    "round_count",
    "group_banded_selection",
    "l8_schedules",
    "build_l8_books",
]

#: Net income concepts per taxonomy, in tie-break order.
NET_INCOME_CONCEPTS: Dict[str, Tuple[str, ...]] = {
    "us-gaap": ("NetIncomeLoss", "ProfitLoss"),
    "ifrs-full": ("ProfitLoss",),
}
#: Share count concepts, in ``extract_shares``'s order.
SHARE_CONCEPTS: Tuple[Tuple[str, str], ...] = (
    ("dei", "EntityCommonStockSharesOutstanding"),
    ("us-gaap", "CommonStockSharesOutstanding"),
)
#: Average share count concepts, read from the same filing as the count
#: (study file, dated note of 2026-12-22, item 1).
AVERAGE_SHARE_CONCEPTS: Tuple[Tuple[str, str], ...] = (
    ("us-gaap", "WeightedAverageNumberOfSharesOutstandingBasic"),
    ("us-gaap", "WeightedAverageNumberOfDilutedSharesOutstanding"),
    ("us-gaap", "WeightedAverageNumberOfShareOutstandingBasicAndDiluted"),
    ("us-gaap", "WeightedAverageNumberOfSharesOutstandingBasicAndDiluted"),
    ("us-gaap", "WeightedAverageLimitedPartnershipUnitsOutstanding"),
    ("us-gaap", "WeightedAverageLimitedPartnershipUnitsOutstandingDiluted"),
    ("ifrs-full", "WeightedAverageShares"),
)
#: One status per name per signal day, tested in this order. ``ok`` has an E/P.
STATUSES: Tuple[str, ...] = (
    "error",
    "no_facts",
    "multi_class",
    "ifrs_no_dei_shares",
    "no_net_income",
    "stale_net_income",
    "no_shares",
    "stale_shares",
    "no_split_data",
    "no_price",
    "no_share_check",
    "share_mismatch",
    "ok",
)
#: Calendar months whose last session is a signal day (as L3).
REBALANCE_MONTHS: Tuple[int, ...] = (3, 6, 9, 12)


@dataclass(frozen=True)
class L8Params:
    """L8's input constants (``docs/experiments/l8_value.md``). Fixed now."""

    #: A filing older than this on the signal day is missing (L3's rule).
    max_input_age_days: int = 400
    #: As-traded against adjusted move beyond this factor is a split (L3's rule).
    split_threshold: float = 1.25
    #: Share check (study file, dated note of 2026-12-22): the filing's share
    #: count must be within this factor, either way, of an average share count
    #: of the same filing.
    share_band: float = 1.25
    #: A mis-scaled average is excused when the ratio is inside the band after
    #: one of these factors ...
    share_excuse_scales: Tuple[float, ...] = (1e-6, 1e-3, 1e3, 1e6)
    #: ... and the count is inside the band of the median count of up to this
    #: many earlier filings that passed directly.
    share_excuse_history: int = 4
    #: Buy/hold band within each peer group (``cheap``): enter the top 20%,
    #: exit only below the top 40%, each count rounded, at least one name.
    enter_frac: float = 0.2
    exit_frac: float = 0.4
    #: The comparison starts at the first fill on or after this day.
    study_start: str = "2010-01-01"


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------

def _concepts() -> Dict[str, Tuple[str, ...]]:
    keep: Dict[str, List[str]] = {}
    for ns, cs in NET_INCOME_CONCEPTS.items():
        keep.setdefault(ns, []).extend(cs)
    for ns, c in SHARE_CONCEPTS + AVERAGE_SHARE_CONCEPTS:
        keep.setdefault(ns, []).append(c)
    return {ns: tuple(dict.fromkeys(cs)) for ns, cs in keep.items()}


def trim_companyfacts(facts: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Only the concepts L8 reads, from a full EDGAR ``companyfacts`` dict,
    so the operator's cache holds a few hundred points per name instead of
    the whole filing history. ``{}`` when there is nothing to keep."""
    ns_all = (facts or {}).get("facts") if isinstance(facts, Mapping) else None
    if not isinstance(ns_all, Mapping):
        return {}
    kept: Dict[str, Dict[str, Any]] = {}
    for ns, concepts in _concepts().items():
        src = ns_all.get(ns) or {}
        got = {c: src[c] for c in concepts if isinstance(src, Mapping) and c in src}
        if got:
            kept[ns] = got
    return {"facts": kept} if kept else {}


def net_income_namespace(facts: Mapping[str, Any]) -> Optional[str]:
    """``us-gaap`` when the filer tags a us-gaap net income concept,
    else ``ifrs-full`` when it tags ``ProfitLoss`` there, else ``None``."""
    ns_all = (facts or {}).get("facts") or {}
    for ns, concepts in NET_INCOME_CONCEPTS.items():
        if any(c in (ns_all.get(ns) or {}) for c in concepts):
            return ns
    return None


def ttm_net_income(facts: Mapping[str, Any], as_of: date) -> Tuple[Optional[SourceValue], Optional[str]]:
    """Trailing-twelve-month net income as of ``as_of`` (filed on or before
    it), in the filer's taxonomy; ``(None, reason)`` when there is none."""
    ns = net_income_namespace(facts)
    if ns is None:
        return None, "no_net_income_concept"
    best: Optional[SourceValue] = None
    why: Optional[str] = None
    for concept in NET_INCOME_CONCEPTS[ns]:
        v, reason = edgar_flow_ttm(facts, concept, as_of, namespace=ns)
        if v is None or v.value is None or not math.isfinite(float(v.value)):
            why = why or reason
            continue
        if best is None or (v.period_end or "") > (best.period_end or ""):
            best = v
    return (best, None) if best is not None else (None, why or "edgar_ttm_incomplete")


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
    L8, L11 and L2 (through L8's code path) all read shares through this
    function since 2026-12-20; the older ``share_count`` / ``_dei_classes``
    pair it replaced was removed then."""
    from data.fundamentals_crosscheck import edgar_shares

    out: Dict[str, Any] = {"value": None, "filed": None, "cover": None, "namespace": None,
                           "has_dei": False, "classes": 0}
    day = pd.Timestamp(as_of).date()
    dei, _why = edgar_shares(facts, day)
    if dei is not None:
        # A cover date after the filed date is a source-data error; the count
        # cannot be as of a day after it was filed, so its units date is capped
        # at the filed date and no split index after the filing is ever read
        # (batch review 31, a lookahead guard).
        out.update({"has_dei": True, "namespace": "dei", "filed": dei.filed,
                    "cover": min(dei.period_end, dei.filed) if dei.period_end and dei.filed else dei.period_end})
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
        out.update({"namespace": "us-gaap", "filed": sv.filed,
                    "cover": min(sv.period_end, sv.filed) if sv.period_end and sv.filed else sv.period_end})
        v = sv.value
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return out
    if math.isfinite(fv) and fv > 0:
        out["value"] = fv
    return out


# ---------------------------------------------------------------------------
# E/P
# ---------------------------------------------------------------------------

def _value_at(series: Optional[pd.Series], day: pd.Timestamp, *, exact: bool) -> Optional[float]:
    """The series' value on ``day`` (``exact``) or on the latest index date
    on or before it; ``None`` when missing or not a positive finite number."""
    if series is None or len(series) == 0:
        return None
    if exact:
        if day not in series.index:
            return None
        v = series.loc[day]
    else:
        idx = series.index.searchsorted(day, side="right") - 1
        if idx < 0:
            return None
        v = series.iloc[idx]
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def average_shares_in_filing(facts: Mapping[str, Any], filed: str) -> List[float]:
    """The average share counts the filing of date ``filed`` reports: per
    :data:`AVERAGE_SHARE_CONCEPTS` entry, the positive value with the latest
    period end, and of those the shortest period. ``[]`` when there is none."""
    out: List[float] = []
    for ns, concept in AVERAGE_SHARE_CONCEPTS:
        try:
            points = facts["facts"][ns][concept]["units"]["shares"]
        except (KeyError, TypeError):
            continue
        best: Optional[Tuple[Tuple[str, str], float]] = None
        for p in points:
            if not isinstance(p, Mapping) or str(p.get("filed") or "")[:10] != filed:
                continue
            start, end = str(p.get("start") or "")[:10], str(p.get("end") or "")[:10]
            try:
                v = float(p.get("val"))
            except (TypeError, ValueError):
                continue
            if not start or not end or not math.isfinite(v) or v <= 0:
                continue
            key = (end, start)  # latest end, then latest start (the shortest period)
            if best is None or key > best[0]:
                best = (key, v)
        if best is not None:
            out.append(best[1])
    return out


def _closest_share_ratio(facts: Mapping[str, Any], count: float, filed: str) -> Optional[float]:
    """``count`` over the filing's average that is closest to it (in log)."""
    ratios = [count / a for a in average_shares_in_filing(facts, filed)]
    return min(ratios, key=lambda r: abs(math.log(r))) if ratios else None


def _in_band(ratio: float, band: float) -> bool:
    return 1.0 / band <= ratio <= band


def _passing_counts(facts: Mapping[str, Any], filed: str, params: "L8Params") -> List[float]:
    """The counts of up to ``share_excuse_history`` latest filings before
    ``filed`` that pass the share check directly (never through the excuse).
    Reads only filings earlier than ``filed``."""
    dates = set()
    for ns, concept in SHARE_CONCEPTS:
        try:
            points = facts["facts"][ns][concept]["units"]["shares"]
        except (KeyError, TypeError):
            continue
        dates.update(str(p.get("filed") or "")[:10] for p in points if isinstance(p, Mapping))
    out: List[float] = []
    for d in sorted((d for d in dates if d and d < filed), reverse=True):
        prior = share_count_one_filing(facts, d)
        if str(prior["filed"] or "")[:10] != d or prior["classes"] > 1 or prior["value"] is None:
            continue
        ratio = _closest_share_ratio(facts, prior["value"], d)
        if ratio is not None and _in_band(ratio, params.share_band):
            out.append(prior["value"])
            if len(out) >= params.share_excuse_history:
                break
    return out


def share_count_check(facts: Mapping[str, Any], shares: Mapping[str, Any],
                      params: "L8Params" = None) -> Dict[str, Any]:
    """The share-class screen on a :func:`share_count_one_filing` result with a
    value (study file, dated note of 2026-12-22, items 1 and 2).

    ``{"status", "ratio", "excused"}``: ``status`` is ``"ok"``,
    ``"share_mismatch"`` or ``"no_share_check"`` (no average in that filing;
    fail closed). Every fact read was filed on or before the count's filing."""
    params = params or L8Params()
    filed = str(shares.get("filed") or "")[:10]
    count = shares["value"]
    ratio = _closest_share_ratio(facts, count, filed)
    if ratio is None:
        return {"status": "no_share_check", "ratio": None, "excused": False}
    if _in_band(ratio, params.share_band):
        return {"status": "ok", "ratio": ratio, "excused": False}
    if any(_in_band(ratio * k, params.share_band) for k in params.share_excuse_scales):
        history = _passing_counts(facts, filed, params)
        if history and _in_band(count / float(np.median(history)), params.share_band):
            return {"status": "ok", "ratio": ratio, "excused": True}
    return {"status": "share_mismatch", "ratio": ratio, "excused": False}


def earnings_yield_asof(facts: Optional[Mapping[str, Any]], raw_close: Optional[pd.Series],
                        splits: Optional[pd.Series], day: pd.Timestamp,
                        params: L8Params = L8Params()) -> Dict[str, Any]:
    """One name's E/P as it stood at the close of ``day`` (see the module
    docstring). Returns ``{"ep", "status", ...}``; ``ep`` is NaN unless
    ``status == "ok"``.

    ``raw_close`` is the name's as-traded closes and ``splits`` its
    cumulative split index (``lab_quality.split_index``), both by session.
    """
    day = pd.Timestamp(day).normalize()
    as_of = day.date()
    out: Dict[str, Any] = {"ep": float("nan"), "status": None, "net_income": None, "net_income_filed": None,
                           "shares": None, "shares_filed": None, "shares_cover": None, "split_factor": None,
                           "price": None,
                           "market_value": None, "share_ratio": None, "share_excused": False}

    def done(status: str) -> Dict[str, Any]:
        out["status"] = status
        return out

    if not facts or not (facts.get("facts") if isinstance(facts, Mapping) else None):
        return done("no_facts")
    # One filing for the count, its dates and its class count (batch review 30
    # br016, br019; the dated note of 2026-12-20).
    shares = share_count_one_filing(facts, as_of)
    if shares["classes"] > 1:
        return done("multi_class")
    ns = net_income_namespace(facts)
    if ns == "ifrs-full" and not shares["has_dei"]:
        return done("ifrs_no_dei_shares")
    ni, _why = ttm_net_income(facts, as_of)
    if ni is None:
        return done("no_net_income")
    out["net_income"] = float(ni.value)
    out["net_income_filed"] = ni.filed
    if not ni.filed or (day - pd.Timestamp(ni.filed)).days > params.max_input_age_days:
        return done("stale_net_income")
    if shares["value"] is None:
        return done("no_shares")
    out["shares"] = shares["value"]
    out["shares_filed"] = shares["filed"]
    if not shares["filed"] or (day - pd.Timestamp(shares["filed"])).days > params.max_input_age_days:
        return done("stale_shares")
    # The count is in the units of its cover date (the date it is as of, a few
    # weeks before the filing), so the split factor runs from there to the
    # signal day: a split that went ex between the cover date and the filing is
    # not yet in the count (the dated note of 2026-12-20, as L11's br015). The
    # filed date still decides what is known (the age check above).
    units = pd.Timestamp(shares["cover"]) if shares.get("cover") else pd.Timestamp(shares["filed"])
    out["shares_cover"] = shares.get("cover")
    if splits is None or len(splits) == 0 or units < pd.Timestamp(splits.index[0]):
        return done("no_split_data")
    c_units = _value_at(splits, units, exact=False)
    c_day = _value_at(splits.loc[:day], day, exact=False)
    if c_units is None or c_day is None:
        return done("no_split_data")
    # split_index: a price on day r in the share units of day a is
    # raw[r] * C[a] / C[r]; a share count moves the other way.
    factor = c_units / c_day
    out["split_factor"] = factor
    price = _value_at(raw_close.loc[:day] if raw_close is not None else None, day, exact=True)
    if price is None:
        return done("no_price")
    out["price"] = price
    mv = shares["value"] * factor * price
    out["market_value"] = mv
    # The share-class screen (dated note of 2026-12-22): company facts leave out
    # the per-class cover-page counts, so a count for one class (or in another
    # class's units, or a unit error) is caught against the filing's averages.
    check = share_count_check(facts, shares, params)
    out["share_ratio"], out["share_excused"] = check["ratio"], check["excused"]
    if check["status"] != "ok":
        return done(check["status"])
    out["ep"] = float(ni.value) / mv
    return done("ok")


def value_inputs_asof(facts: Mapping[str, Optional[Mapping[str, Any]]], raw_close: pd.DataFrame,
                      splits: pd.DataFrame, symbols: Iterable[str], day: pd.Timestamp,
                      params: L8Params = L8Params()) -> pd.DataFrame:
    """E/P, status and whether a mis-scaled average was excused, for each
    symbol on ``day``, indexed by symbol."""
    rows: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        sym = str(sym)
        px = raw_close[sym] if sym in raw_close.columns else None
        sp = splits[sym] if sym in splits.columns else None
        try:
            r = earnings_yield_asof(facts.get(sym), px, sp, day, params)
        except Exception as exc:  # noqa: BLE001 -- one bad filer never stops the pass
            r = {"ep": float("nan"), "status": "error", "error": str(exc)}
        rows[sym] = {"ep": r["ep"], "status": r["status"],
                     "share_excused": bool(r.get("share_excused")) and r["status"] == "ok"}
    return pd.DataFrame.from_dict(rows, orient="index", columns=["ep", "status", "share_excused"])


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


def l8_coverage(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                universe: Mapping[pd.Timestamp, Sequence[str]],
                facts: Mapping[str, Optional[Mapping[str, Any]]], sector_of: Mapping[str, Any], *,
                params: L8Params = L8Params(),
                peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None
                ) -> List[Dict[str, Any]]:
    """One coverage row per quarterly signal day: members, each status's
    count, ``with_sector`` (in a peer group) and ``ranked`` (an E/P and a
    peer group), ``share_excused`` (names passed through the mis-scaled-average
    excuse), plus a per-sector breakdown. Computes no return."""
    peer_groups_fn = peer_groups_fn or _default_peer_groups
    cal = pd.DatetimeIndex(adj_close.index)
    raw = raw_close.reindex(cal)
    splits = lab_quality.split_index(raw, adj_close, params.split_threshold)
    rows: List[Dict[str, Any]] = []
    for s in sorted(pd.Timestamp(d) for d in universe):
        members = [str(m) for m in universe[s]]
        if not members:
            continue
        inputs = value_inputs_asof(facts, raw, splits, members, s, params)
        groups = peer_groups_fn({m: sector_of.get(m) for m in members})
        group_of = {m: g for g, ms in groups.items() for m in ms}
        row: Dict[str, Any] = {"signal_day": s.strftime("%Y-%m-%d"), "members": len(members)}
        for st in STATUSES:
            row[st] = int((inputs["status"] == st).sum())
        ok = inputs["status"] == "ok"
        in_group = inputs.index.to_series().map(lambda m: m in group_of)
        row["with_sector"] = int(in_group.sum())
        row["ranked"] = int((ok & in_group).sum())
        row["negative_ep"] = int((ok & in_group & (inputs["ep"] < 0)).sum())
        by_sector: Dict[str, Dict[str, int]] = {}
        for m in members:
            key = _sector_key(sector_of.get(m))
            cell = by_sector.setdefault(key, {"members": 0, "ranked": 0, "multi_class": 0,
                                              "ifrs_no_dei_shares": 0})
            cell["members"] += 1
            st = inputs.at[m, "status"]
            if st == "ok" and m in group_of:
                cell["ranked"] += 1
            if st in ("multi_class", "ifrs_no_dei_shares"):
                cell[st] += 1
        row["by_sector"] = by_sector
        row["multi_class_names"] = sorted(inputs.index[inputs["status"] == "multi_class"])
        row["ifrs_no_dei_names"] = sorted(inputs.index[inputs["status"] == "ifrs_no_dei_shares"])
        row["share_mismatch_names"] = sorted(inputs.index[inputs["status"] == "share_mismatch"])
        row["share_excused"] = int(inputs["share_excused"].sum())
        rows.append(row)
    return rows


#: The share-check coverage thresholds (l8_value.md, dated note of 2026-12-22,
#: item 3: the 2026-11-30 numbers, unchanged). The names keep "PIT" because the
#: scheduler's markers and release flag do.
PIT_FROM_YEAR: int = 2010
PIT_MISMATCH_RATE_MAX: float = 0.05     # any year: share_mismatch / names checked
PIT_NO_CHECK_RATE_MAX: float = 0.10     # any year: no_share_check / names reaching the check


def share_check_by_year(coverage: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Per year, pooled over its rebalances: names checked (``ok`` +
    ``share_mismatch``), ``no_share_check``, ``share_excused``, the mismatch
    rate among the checked and the no-check rate among the names reaching the
    check (``None`` when there are none)."""
    by: Dict[int, Dict[str, Any]] = {}
    for r in coverage:
        y = int(str(r["signal_day"])[:4])
        acc = by.setdefault(y, {"year": y, "rebalances": 0, "checked": 0, "share_mismatch": 0,
                                "no_share_check": 0, "share_excused": 0})
        acc["rebalances"] += 1
        acc["checked"] += int(r.get("ok", 0)) + int(r.get("share_mismatch", 0))
        for k in ("share_mismatch", "no_share_check", "share_excused"):
            acc[k] += int(r.get(k, 0))
    out: List[Dict[str, Any]] = []
    for y in sorted(by):
        acc = by[y]
        reaching = acc["checked"] + acc["no_share_check"]
        acc["mismatch_rate"] = acc["share_mismatch"] / acc["checked"] if acc["checked"] else None
        acc["no_check_rate"] = acc["no_share_check"] / reaching if reaching else None
        out.append(acc)
    return out


def pit_verdict(coverage: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The pre-registered verdict of the share-check coverage check:
    ``bring_to_operator`` when a year from ``PIT_FROM_YEAR`` has (B) a mismatch
    rate above ``PIT_MISMATCH_RATE_MAX`` or (C) a no-check rate above
    ``PIT_NO_CHECK_RATE_MAX``; ``unmeasurable`` when no name was checked from
    that year (never a pass); ``pass`` otherwise. Nothing aborts: the check
    reads no external history (the 2026-12-22 note)."""
    years = [r for r in share_check_by_year(coverage) if r["year"] >= PIT_FROM_YEAR]
    out: Dict[str, Any] = {
        "thresholds": {"from_year": PIT_FROM_YEAR, "mismatch_rate_max": PIT_MISMATCH_RATE_MAX,
                       "no_check_rate_max": PIT_NO_CHECK_RATE_MAX},
        "reasons": [],
    }
    if not any(r["checked"] for r in years):
        out["verdict"] = "unmeasurable"
        out["reasons"].append(f"no name passed to the share check from {PIT_FROM_YEAR}")
        return out
    for row in years:
        if row["mismatch_rate"] is not None and row["mismatch_rate"] > PIT_MISMATCH_RATE_MAX:
            out["reasons"].append(f"B: {row['year']} mismatch rate {row['mismatch_rate']:.2%} > "
                                  f"{PIT_MISMATCH_RATE_MAX:.0%}")
        if row["no_check_rate"] is not None and row["no_check_rate"] > PIT_NO_CHECK_RATE_MAX:
            out["reasons"].append(f"C: {row['year']} no-check rate {row['no_check_rate']:.2%} > "
                                  f"{PIT_NO_CHECK_RATE_MAX:.0%}")
    out["verdict"] = "bring_to_operator" if out["reasons"] else "pass"
    return out


def coverage_by_year(coverage: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Each status's share of members, averaged over a year's rebalances,
    with ``ranked`` and ``with_sector`` likewise, and the distinct
    multi-class and IFRS-without-dei names seen that year (counts)."""
    if not coverage:
        return []
    frame = pd.DataFrame([{k: v for k, v in r.items() if k != "by_sector"} for r in coverage])
    frame["year"] = pd.to_datetime(frame["signal_day"]).dt.year
    out: List[Dict[str, Any]] = []
    for year, g in frame.groupby("year"):
        denom = g["members"].replace(0, np.nan)
        row: Dict[str, Any] = {"year": int(year), "rebalances": int(len(g)), "members": float(g["members"].mean())}
        for c in ("ranked", "with_sector", "negative_ep") + STATUSES:
            row[c] = float((g[c] / denom).mean())
        row["multi_class_names"] = len({n for v in g["multi_class_names"] for n in v})
        row["ifrs_no_dei_names"] = len({n for v in g["ifrs_no_dei_names"] for n in v})
        if "share_mismatch_names" in g.columns:
            row["share_mismatch_names"] = len({n for v in g["share_mismatch_names"] for n in v})
        out.append(row)
    return out


def coverage_by_sector(coverage: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Per sector label, pooled over every rebalance: member-rebalances, the
    share ranked, and the multi-class and IFRS-without-dei counts."""
    pooled: Dict[str, Dict[str, int]] = {}
    for r in coverage:
        for sector, cell in (r.get("by_sector") or {}).items():
            acc = pooled.setdefault(sector, {"members": 0, "ranked": 0, "multi_class": 0, "ifrs_no_dei_shares": 0})
            for k in acc:
                acc[k] += int(cell.get(k, 0))
    out: List[Dict[str, Any]] = []
    for sector in sorted(pooled):
        acc = pooled[sector]
        out.append({"sector": sector, "member_rebalances": acc["members"],
                    "ranked": (acc["ranked"] / acc["members"]) if acc["members"] else None,
                    "multi_class": acc["multi_class"], "ifrs_no_dei_shares": acc["ifrs_no_dei_shares"]})
    return out


# ---------------------------------------------------------------------------
# The cheap book (lab plan PR 4; study file, dated note of 2026-11-30)
# ---------------------------------------------------------------------------

def round_count(frac: float, n: int) -> int:
    """Names in the top ``frac`` of ``n``: rounded half up, at least one
    (the study's "rounded, at least one name per group"); 0 for no names."""
    if n <= 0:
        return 0
    return max(1, int(math.floor(frac * n + 0.5)))


def group_banded_selection(ranked_by_group: Mapping[str, Sequence[str]], held: Iterable[str],
                           enter_frac: float = 0.2, exit_frac: float = 0.4) -> List[str]:
    """The buy/hold band applied within each peer group: a name enters when it
    ranks in its group's top ``enter_frac`` and stays while it ranks in the
    group's top ``exit_frac`` (counts by :func:`round_count`). A held name that
    lost its rank (no E/P, left the universe or its group) is sold. Returns the
    held names sorted."""
    if not 0.0 < enter_frac <= exit_frac <= 1.0:
        raise ValueError("need 0 < enter_frac <= exit_frac <= 1")
    held_set = {str(h) for h in held}
    chosen: set = set()
    for ranked in ranked_by_group.values():
        n = len(ranked)
        if n == 0:
            continue
        enter = set(ranked[: round_count(enter_frac, n)])
        keep = set(ranked[: max(round_count(exit_frac, n), round_count(enter_frac, n))])
        chosen |= enter | (held_set & keep)
    return sorted(chosen)


def l8_schedules(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                 universe: Mapping[pd.Timestamp, Sequence[str]],
                 facts: Mapping[str, Optional[Mapping[str, Any]]], sector_of: Mapping[str, Any], *,
                 params: L8Params = L8Params(), exec_lag: int = 1,
                 peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None
                 ) -> Dict[str, Any]:
    """``cheap``'s fill-day targets. ``universe`` maps each quarterly signal
    day to its members; E/P is read as of that day's close
    (:func:`earnings_yield_asof`, with the share-class screen), ranked within
    each ``sector_peer_groups`` group of that day's members (a negative E/P
    ranks at the bottom; a name with no E/P or no group is not ranked), banded
    per group, equal weight across every held name, filled ``exec_lag``
    sessions later. ``adj_close``'s index is the calendar (it may end with a
    session that has no prices: the live builder's next session)."""
    from validation.lab_books import _equal_weights, fill_days, rank_members

    peer_groups_fn = peer_groups_fn or _default_peer_groups
    cal = pd.DatetimeIndex(adj_close.index)
    raw = raw_close.reindex(cal)
    splits = lab_quality.split_index(raw, adj_close, params.split_threshold)
    signals = sorted(pd.Timestamp(d) for d in universe)
    fills = fill_days(cal, signals, exec_lag)
    sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    log: List[Dict[str, Any]] = []
    held: List[str] = []
    for s in signals:
        if s not in fills:
            continue
        members = [str(m) for m in universe[s]]
        if not members:
            continue
        inputs = value_inputs_asof(facts, raw, splits, members, s, params)
        groups = peer_groups_fn({m: sector_of.get(m) for m in members})
        ok = inputs.index[inputs["status"] == "ok"]
        ep = inputs.loc[ok, "ep"].astype(float)
        ranked_by_group = {g: rank_members(ep, [m for m in ms if m in ep.index]) for g, ms in groups.items()}
        held = group_banded_selection(ranked_by_group, held, params.enter_frac, params.exit_frac)
        sched[fills[s]] = _equal_weights(held)
        log.append({
            "signal_day": s.strftime("%Y-%m-%d"),
            "fill_day": fills[s].strftime("%Y-%m-%d"),
            "members": len(members),
            "ranked": int(sum(len(v) for v in ranked_by_group.values())),
            "groups": int(sum(1 for v in ranked_by_group.values() if v)),
            "held": len(held),
            "share_mismatch": sorted(inputs.index[inputs["status"] == "share_mismatch"]),
            "no_share_check": int((inputs["status"] == "no_share_check").sum()),
        })
    return {"schedules": {"cheap": sched}, "log": log}


def build_l8_books(raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                   universe: Mapping[pd.Timestamp, Sequence[str]],
                   facts: Mapping[str, Optional[Mapping[str, Any]]], sector_of: Mapping[str, Any],
                   cost_model: Any, *,
                   sleeve_cash: float = 5_000.0, params: L8Params = L8Params(),
                   peer_groups_fn: Optional[Callable[[Mapping[str, Any]], Dict[str, List[str]]]] = None
                   ) -> Dict[str, Any]:
    """The ``cheap`` book, net of ``TieredCostModel`` costs (as-traded closes
    price the trades, adjusted closes give the returns). The comparison starts
    at its first fill on or after ``params.study_start`` that holds names."""
    from validation.lab_books import simulate_book

    built = l8_schedules(raw_close, adj_close, universe, facts, sector_of, params=params,
                         peer_groups_fn=peer_groups_fn)
    sched = built["schedules"]["cheap"]
    book = simulate_book("cheap", adj_close, sched, cost_model, sleeve_cash, raw_close.reindex(adj_close.index))
    start = next((f for f in sorted(sched) if sched[f] and f >= pd.Timestamp(params.study_start)), None)
    return {"books": {"cheap": book}, "schedules": built["schedules"], "log": built["log"],
            "comparison_start": start, "params": params}
