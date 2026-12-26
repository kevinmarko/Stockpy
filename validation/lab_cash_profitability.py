"""Study L18 of the paper lab, cash profitability: the score
(``docs/experiments/l18_cash_profitability.md``, which fixes every rule here).

Pure functions over EDGAR ``companyfacts`` dicts: no network, no database, no
price and no return. The score is cash operating profit over twelve months
divided by total assets at their end::

    gross profit - SG&A
      - rise in receivables - rise in inventory - rise in prepaid expenses
      + rise in deferred revenue + rise in payables + rise in accrued expenses

A rise is the balance at the period's end minus the balance a year earlier,
always of one tag. R&D is never scored: EDGAR's SG&A line normally excludes it.

Which twelve months (two attempts, the first that has every figure is used)
---------------------------------------------------------------------------
1. The latest twelve months: per tag the four-quarter sum
   (``fundamentals_crosscheck.edgar_ttm``) or the reported fiscal-year total,
   whichever ends later, a tie going to the reported total (the rule of
   ``edgar_flow_ttm``, which SNEQR uses).
2. The latest fiscal year of each tag (``edgar_latest_annual``).

Within an attempt gross profit and SG&A each take the period of their
**freshest** route, list order breaking ties, and the two must cover the same
twelve months (same end; starts within a week, because a derived fourth
quarter starts on the third one's last day). An item that ends earlier than
the other is missing for that period, never carried forward or mixed in.

Point in time: only points filed on or before the signal day are read, so a
restatement counts from its own filed date. Even ``no_facts`` means "nothing
we read was filed by that day", so a later filing cannot change a past status.

G&A alone stands for SG&A only when neither the SG&A tag nor a selling tag has
a quarterly or annual figure ending within the G&A figure's twelve months;
otherwise the period has no G&A-alone route (the amendment of 2026-12-26).

Gross profit also reads a few standard revenue and cost labels outside SNEQR's
lists (the amendments of 2026-12-26; flag ``more_labels``), only for a name the
registered labels leave unranked. So that a part of the costs never stands for
the whole, a goods figure alone needs no services figure in its twelve months,
insurers are left out, G&A alone is not enough, and cost, SG&A and R&D must
explain at least 90% of total costs. R&D is read for that check only.

Missing is NaN plus a status, never 0, with the one registered exception: an
inventory, prepaid, deferred-revenue or accrued line none of whose tags has a
balance anywhere in the twelve months (from the window before the start to the
window after the end) counts as zero, and the ``zero_*`` flags say so.
``one_ended_balance`` means a balance somewhere in the twelve months but not
one tag at both ends.
"""
from __future__ import annotations

import bisect
import logging
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import pandas as pd

from data.fundamentals_crosscheck import (
    _ANNUAL_DAYS,
    _CHAIN_GAP_DAYS,
    _QUARTER_DAYS,
    SourceValue,
    _day,
    _num,
    edgar_latest_annual,
    edgar_ttm,
)
from data.sneqr_quality_facts import _COST_OF_REVENUE, _GROSS_PROFIT, _REVENUE

logger = logging.getLogger(__name__)

__all__ = [
    "US_GAAP_CONCEPTS",
    "STATUSES",
    "FLAGS",
    "L18Params",
    "cash_profitability_asof",
    "CashProfitabilityScorer",
]

#: More gross-profit labels (dated note, 2026-12-26), tried after SNEQR's and only behind the guards in
#: :func:`_gross_profit_more_labels`.
_MORE_REVENUE = ("RevenueFromContractWithCustomerIncludingAssessedTax",)
_GOODS_REVENUE = "SalesRevenueGoodsNet"
_SERVICES_REVENUE = "SalesRevenueServicesNet"
_MORE_COST = ("CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",)
_GOODS_COST = ("CostOfGoodsSold", "CostOfGoodsSoldExcludingDepreciationDepletionAndAmortization")
_SERVICES_COST = ("CostOfServices", "CostOfServicesExcludingDepreciationDepletionAndAmortization")
#: Read only to check that a new cost label is the whole cost line (:func:`_costs_add_up`), never scored.
_TOTAL_COSTS = "CostsAndExpenses"
_OPERATING_INCOME = "OperatingIncomeLoss"
_RESEARCH = ("ResearchAndDevelopmentExpense",)
_DEPRECIATION = ("DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
                 "DepreciationAmortizationAndAccretionNet")
_CLAIMS = "PolicyholderBenefitsAndClaimsIncurredNet"
_MORE_LABELS = (_MORE_REVENUE + (_GOODS_REVENUE, _SERVICES_REVENUE) + _MORE_COST + _GOODS_COST + _SERVICES_COST)

_SGA = "SellingGeneralAndAdministrativeExpense"
_SELLING = ("SellingAndMarketingExpense", "SellingExpense", "MarketingExpense")
_GENERAL_ADMIN = "GeneralAndAdministrativeExpense"
_ASSETS = "Assets"
_RECEIVABLES = ("AccountsReceivableNetCurrent", "ReceivablesNetCurrent", "AccountsNotesAndLoansReceivableNetCurrent")
_PAYABLES = ("AccountsPayableCurrent", "AccountsPayableTradeCurrent")
#: Already includes accrued expenses, which are then not added again.
_PAYABLES_AND_ACCRUED = "AccountsPayableAndAccruedLiabilitiesCurrent"
_INVENTORY = ("InventoryNet",)
_PREPAID = ("PrepaidExpenseCurrent", "PrepaidExpenseAndOtherAssetsCurrent")
_DEFERRED_CURRENT = ("ContractWithCustomerLiabilityCurrent", "DeferredRevenueCurrent")
_DEFERRED_NONCURRENT = ("ContractWithCustomerLiabilityNoncurrent", "DeferredRevenueNoncurrent")
_ACCRUED = ("AccruedLiabilitiesCurrent",)

_FLOW_CONCEPTS: Tuple[str, ...] = tuple(dict.fromkeys(
    _GROSS_PROFIT + _REVENUE + _COST_OF_REVENUE + _MORE_LABELS + (_CLAIMS, _TOTAL_COSTS, _OPERATING_INCOME)
    + _RESEARCH + _DEPRECIATION + (_SGA,) + _SELLING + (_GENERAL_ADMIN,)))
_BALANCE_CONCEPTS: Tuple[str, ...] = tuple(dict.fromkeys(
    (_ASSETS,) + _RECEIVABLES + _PAYABLES + (_PAYABLES_AND_ACCRUED,) + _INVENTORY + _PREPAID
    + _DEFERRED_CURRENT + _DEFERRED_NONCURRENT + _ACCRUED))
#: Every us-gaap tag this module reads (a payload trimmed to these scores the same).
US_GAAP_CONCEPTS: Tuple[str, ...] = _FLOW_CONCEPTS + _BALANCE_CONCEPTS

#: One status per name per signal day, in check order. ``ok`` is ranked.
STATUSES: Tuple[str, ...] = (
    "error",
    "fetch_failed",
    "no_facts",
    "missing_gross_profit",
    "missing_sga",
    "stale_period",
    "missing_assets",
    "missing_receivables",
    "missing_payables",
    "one_ended_balance",
    "ok",
)
_ORDER = {s: i for i, s in enumerate(STATUSES)}

#: Set only on an ``ok`` name. ``zero_deferred_revenue``: the current part, the
#: noncurrent part or both counted as zero (``components["zeros"]`` says which).
FLAGS: Tuple[str, ...] = ("ga_only", "zero_inventory", "zero_prepaid", "zero_deferred_revenue", "zero_accrued", "more_labels")

_DEGENERATE_ASSETS = 1e-12  # CLAUDE.md degenerate-divisor guard


@dataclass(frozen=True)
class L18Params:
    """L18's constants (``docs/experiments/l18_cash_profitability.md``). Fixed."""

    #: A balance is dated within this many days of the period's end, or of the day a year before it.
    balance_window_days: int = 10
    #: A period that ended more than this many days before the signal is too old.
    max_period_age_days: int = 460
    #: A new gross-profit label counts only when the costs explain this share of total costs.
    min_cost_share: float = 0.90


# ---------------------------------------------------------------------------
# Only the rows the shared readers can use
# ---------------------------------------------------------------------------

#: ``(filed, key, row)``; rows with one key replace each other by filed date.
_Row = Tuple[date, Any, Mapping[str, Any]]


def _index_rows(rows: Iterable[Any]) -> List[_Row]:
    """The rows ``fundamentals_crosscheck``'s readers would not skip, in order,
    keyed by period and by whether a 10-Q holds them (the fiscal-year reader
    drops those before it compares filings)."""
    out: List[_Row] = []
    forms: Dict[Tuple[Any, ...], bool] = {}
    clash = False
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        filed = _day(r.get("filed"))
        if filed is None or _num(r.get("val")) is None:
            continue
        span = (_day(r.get("start")), _day(r.get("end")))
        ten_q = str(r.get("form") or "").upper().startswith("10-Q")
        clash = clash or forms.setdefault((*span, filed), ten_q) != ten_q
        out.append((filed, (*span, ten_q), r))
    if clash:  # one day, one period, both kinds of form: list order decides, so drop nothing
        out = [(filed, i, r) for i, (filed, _key, r) in enumerate(out)]
    return out


def _latest_rows(indexed: Sequence[_Row], as_of: date) -> List[Mapping[str, Any]]:
    """Per key, the row filed last on or before ``as_of`` (a tie: the later
    one), in the order the keys first appear. The readers give the same answer
    on these as on every row, and parse far fewer."""
    best: Dict[Any, Tuple[date, Mapping[str, Any]]] = {}
    for filed, key, row in indexed:
        if filed <= as_of:
            held = best.get(key)
            if held is None or filed >= held[0]:
                best[key] = (filed, row)
    return [row for _filed, row in best.values()]


# ---------------------------------------------------------------------------
# One filer's facts, parsed once
# ---------------------------------------------------------------------------

@dataclass
class _Filer:
    """The points one filer's score can depend on. ``flows`` keeps the
    ``companyfacts`` shape for the shared readers, without the points they
    skip (year-to-date spans); ``balances`` holds ``(filed, end, value)``."""

    flows: Dict[str, Any] = field(default_factory=dict)
    flow_tags: Tuple[str, ...] = ()
    #: Per flow tag: :func:`_index_rows` of its rows, and their filed dates sorted.
    rows: Dict[str, List[_Row]] = field(default_factory=dict)
    rows_filed: Dict[str, List[date]] = field(default_factory=dict)
    #: ``(tag, points filed by the day)`` -> :func:`_tag_flows`'s answer.
    reads: Dict[Tuple[str, int], Tuple[Optional[_Flow], Optional[_Flow]]] = field(default_factory=dict)
    balances: Dict[str, List[Tuple[date, date, float]]] = field(default_factory=dict)
    filed: List[date] = field(default_factory=list)
    #: ``(filed, end)`` of every SG&A and selling-tag figure (they bar G&A alone).
    fuller_sga: List[Tuple[date, date]] = field(default_factory=list)
    #: The same for every services figure (they bar a goods figure alone) and every claims figure.
    services: List[Tuple[date, date]] = field(default_factory=list)
    claims: List[Tuple[date, date]] = field(default_factory=list)


def _prepare(facts: Mapping[str, Any]) -> _Filer:
    if not isinstance(facts, Mapping):
        raise TypeError(f"companyfacts is {type(facts).__name__}, not a mapping")
    ns = (facts.get("facts") or {}).get("us-gaap") or {}
    if not isinstance(ns, Mapping):
        raise TypeError(f"us-gaap facts are {type(ns).__name__}, not a mapping")
    filer = _Filer()
    flows: Dict[str, Any] = {}
    filed_dates = set()
    for tag in US_GAAP_CONCEPTS:
        if tag not in ns:
            continue
        rows = ((ns[tag] or {}).get("units") or {}).get("USD")
        is_flow = tag in _FLOW_CONCEPTS
        kept: List[Any] = []
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, Mapping):
                continue
            filed, end, val = _day(r.get("filed")), _day(r.get("end")), _num(r.get("val"))
            if filed is None or end is None or val is None:
                continue
            start = _day(r.get("start"))
            if is_flow:
                span = (end - start).days if start else -1
                if not (_QUARTER_DAYS[0] <= span <= _QUARTER_DAYS[1] or _ANNUAL_DAYS[0] <= span <= _ANNUAL_DAYS[1]):
                    continue
                kept.append(r)
            elif start is None:
                kept.append((filed, end, val))
            else:
                continue
            filed_dates.add(filed)
        if kept and is_flow:
            flows[tag] = {"units": {"USD": kept}}
        elif kept:
            filer.balances[tag] = kept
    filer.flows = {"facts": {"us-gaap": flows}}
    filer.flow_tags = tuple(flows)
    for tag, body in flows.items():
        filer.rows[tag] = _index_rows(body["units"]["USD"])
        filer.rows_filed[tag] = sorted(row[0] for row in filer.rows[tag])
        for bars, bar_tags in ((filer.fuller_sga, (_SGA,) + _SELLING),
                               (filer.services, (_SERVICES_REVENUE,) + _SERVICES_COST), (filer.claims, (_CLAIMS,))):
            if tag in bar_tags:
                bars += [(filed, _day(row.get("end"))) for filed, _key, row in filer.rows[tag]]
    filer.filed = sorted(filed_dates)
    return filer


# ---------------------------------------------------------------------------
# Flows
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Flow:
    value: float
    start: date
    end: date
    annual: bool            # a reported fiscal-year total, not a sum of quarters
    tags: Tuple[str, ...]


def _flow(v: Optional[SourceValue], tag: str, annual: bool) -> Optional[_Flow]:
    if v is None or v.value is None or not math.isfinite(v.value):
        return None
    start, end = _day(v.period_start), _day(v.period_end)
    return _Flow(float(v.value), start, end, annual, (tag,)) if start and end else None


def _same_months(a: _Flow, b: _Flow) -> bool:
    return a.end == b.end and abs((a.start - b.start).days) <= _CHAIN_GAP_DAYS


def _combine(a: Optional[_Flow], b: Optional[_Flow], sign: float) -> Optional[_Flow]:
    """``a + sign * b`` when both cover the same twelve months, else ``None``."""
    if a is None or b is None or not _same_months(a, b):
        return None
    return _Flow(a.value + sign * b.value, min(a.start, b.start), a.end, a.annual or b.annual, a.tags + b.tags)


def _freshest(routes: Iterable[Optional[_Flow]]) -> Optional[_Flow]:
    """The route whose period ends latest; a tie goes to the first listed."""
    best: Optional[_Flow] = None
    for r in routes:
        if r is not None and (best is None or r.end > best.end):
            best = r
    return best


def _gross_profit(f: Mapping[str, _Flow]) -> Optional[_Flow]:
    routes = [f.get(t) for t in _GROSS_PROFIT]
    routes += [_combine(f.get(r), f.get(c), -1.0) for r in _REVENUE for c in _COST_OF_REVENUE]
    return _freshest(routes)


def _any_within(points: Sequence[Tuple[date, date]], flow: _Flow, as_of: date) -> bool:
    """Does a figure filed by ``as_of`` end within ``flow``'s twelve months? A 52-week year ends a day after
    :func:`_year_before`, so the test runs from the period's own start; the margin is for a derived quarter,
    which starts on the previous one's last day."""
    first = flow.start + timedelta(days=_CHAIN_GAP_DAYS)
    return any(filed <= as_of and first < end <= flow.end for filed, end in points)


def _costs_add_up(revenue: _Flow, cost: _Flow, sga: _Flow, f: Mapping[str, _Flow], params: L18Params) -> bool:
    """Do cost, SG&A and R&D (and depreciation, where the cost label leaves it out) explain enough of the
    company's total costs over the same months? Every total it reports must agree; with none, no."""
    def same_months(tags: Sequence[str]) -> float:
        return next((f[t].value for t in tags if t in f and _same_months(cost, f[t])), 0.0)

    explained = cost.value + sga.value + same_months(_RESEARCH)
    if any("ExcludingDepreciation" in t for t in cost.tags):
        explained += same_months(_DEPRECIATION)
    totals = [f.get(_TOTAL_COSTS), _combine(revenue, f.get(_OPERATING_INCOME), -1.0)]
    totals = [t.value for t in totals if t is not None and _same_months(cost, t)]
    return bool(totals) and all(explained >= params.min_cost_share * t for t in totals)


def _gross_profit_more_labels(f: Mapping[str, _Flow], filer: _Filer, sga: Optional[_Flow], as_of: date,
                              params: L18Params) -> Optional[_Flow]:
    """Revenue minus cost where at least one side needs a label outside SNEQR's lists, over SG&A's months:
    the first route that passes every guard. A goods figure stands alone only when no services figure ends in
    its twelve months, a services cost never does, a company with insurance claims is left out, SG&A must be
    more than G&A alone, and the costs must add up."""
    if sga is None or sga.tags == (_GENERAL_ADMIN,) or _any_within(filer.claims, sga, as_of):
        return None

    def goods_alone(tag: str) -> Optional[_Flow]:
        flow = f.get(tag)
        return None if flow is None or _any_within(filer.services, flow, as_of) else flow

    old_revenue = [f.get(t) for t in _REVENUE]
    old_cost = [f.get(t) for t in _COST_OF_REVENUE]
    more_revenue = [f.get(t) for t in _MORE_REVENUE]
    more_revenue += [_combine(f.get(_GOODS_REVENUE), f.get(_SERVICES_REVENUE), 1.0), goods_alone(_GOODS_REVENUE)]
    more_cost = [f.get(t) for t in _MORE_COST]
    more_cost += [_combine(f.get(g), f.get(s), 1.0) for g in _GOODS_COST for s in _SERVICES_COST]
    more_cost += [goods_alone(g) for g in _GOODS_COST]
    for revenues, costs in ((old_revenue, more_cost), (more_revenue, old_cost + more_cost)):
        for r in revenues:
            for c in costs:
                gp = _combine(r, c, -1.0)
                if gp is not None and _same_months(gp, sga) and _costs_add_up(r, c, sga, f, params):
                    return gp
    return None


def _year_before(day: date) -> date:
    return (pd.Timestamp(day) - pd.DateOffset(years=1)).date()


def _sga(f: Mapping[str, _Flow], filer: _Filer, as_of: date) -> Optional[_Flow]:
    ga = f.get(_GENERAL_ADMIN)
    routes = [f.get(_SGA)] + [_combine(f.get(s), ga, 1.0) for s in _SELLING]
    if ga is not None and not _any_within(filer.fuller_sga, ga, as_of):
        routes.append(ga)
    return _freshest(routes)


# ---------------------------------------------------------------------------
# Balances
# ---------------------------------------------------------------------------

def _balance_near(points: Sequence[Tuple[date, date, float]], target: date, as_of: date,
                  window: int) -> Optional[float]:
    """The balance dated nearest ``target`` within ``window`` days, as last
    filed on or before ``as_of``. Equally near dates: the earlier one."""
    best: Optional[Tuple[int, date, date, float]] = None      # distance, end, filed, value
    for filed, end, val in points:
        gap = abs((end - target).days)
        if filed > as_of or gap > window:
            continue
        if best is None or (gap, end) < best[:2] or ((gap, end) == best[:2] and filed >= best[2]):
            best = (gap, end, filed, val)
    return None if best is None else best[3]


def _change(filer: _Filer, tags: Sequence[str], end: date, prior: date, as_of: date,
            window: int) -> Tuple[Optional[float], Optional[str], str]:
    """``(rise, tag, state)`` from the first tag with a balance at both ends.
    ``state``: ``both``, ``one_ended`` (a balance somewhere in the twelve months
    but not one tag at both ends) or ``none``."""
    first, last = prior - timedelta(days=window), end + timedelta(days=window)
    seen = False
    for tag in tags:
        pts = filer.balances.get(tag)
        if not pts:
            continue
        new, old = _balance_near(pts, end, as_of, window), _balance_near(pts, prior, as_of, window)
        if new is not None and old is not None:
            return new - old, tag, "both"
        seen = seen or any(filed <= as_of and first <= day <= last for filed, day, _val in pts)
    return None, None, "one_ended" if seen else "none"


# ---------------------------------------------------------------------------
# One period, one filer
# ---------------------------------------------------------------------------

def _attempt(filer: _Filer, flows: Mapping[str, _Flow], as_of: date, params: L18Params,
             more_labels: bool = False) -> Dict[str, Any]:
    """The score over one choice of twelve months; the age limit is not applied here. ``more_labels``: gross
    profit from the labels outside SNEQR's lists only."""
    comp: Dict[str, Any] = {}
    out: Dict[str, Any] = {"score": float("nan"), "status": None, "period_end": None, "basis": None,
                           "components": comp, "flags": dict.fromkeys(FLAGS, False)}

    def done(status: str) -> Dict[str, Any]:
        out["status"] = status
        return out

    sga = _sga(flows, filer, as_of)
    gp = _gross_profit_more_labels(flows, filer, sga, as_of, params) if more_labels else _gross_profit(flows)
    if gp is None or (sga is not None and gp.end < sga.end):
        return done("missing_gross_profit")
    if sga is None or not _same_months(gp, sga):
        return done("missing_sga")
    end = gp.end
    prior = _year_before(end)
    out["period_end"] = end.isoformat()
    out["basis"] = "annual" if gp.annual or sga.annual else "ttm"
    tags: Dict[str, Any] = {"gross_profit": gp.tags, "sga": sga.tags}
    comp.update(gross_profit=gp.value, sga=sga.value, period_start=min(gp.start, sga.start).isoformat(), tags=tags)

    window = params.balance_window_days
    problems = set()
    assets = _balance_near(filer.balances.get(_ASSETS, ()), end, as_of, window)
    if assets is None or not assets >= _DEGENERATE_ASSETS:
        problems.add("missing_assets")
    comp["assets"] = assets

    def rise(name: str, item_tags: Sequence[str], missing: Optional[str]) -> Optional[str]:
        """Record one item's rise. ``missing=None``: no balance in the twelve months is zero."""
        value, tag, state = _change(filer, item_tags, end, prior, as_of, window)
        if state == "one_ended":
            problems.add("one_ended_balance")
        elif state == "none" and missing is not None:
            problems.add(missing)
        elif state == "none":
            value = 0.0
            zeros.append(name)
        comp[f"{name}_change"], tags[name] = value, tag
        return tag

    zeros: List[str] = []
    rise("receivables", _RECEIVABLES, "missing_receivables")
    payables_tag = rise("payables", _PAYABLES + (_PAYABLES_AND_ACCRUED,), "missing_payables")
    rise("inventory", _INVENTORY, None)
    rise("prepaid", _PREPAID, None)
    rise("deferred_revenue_current", _DEFERRED_CURRENT, None)
    rise("deferred_revenue_noncurrent", _DEFERRED_NONCURRENT, None)
    if payables_tag == _PAYABLES_AND_ACCRUED:
        # Already inside the payables rise: neither added again nor a zero.
        comp["accrued_change"], tags["accrued"] = None, None
    else:
        rise("accrued", _ACCRUED, None)
    comp["zeros"] = tuple(zeros)
    if problems:
        return done(min(problems, key=_ORDER.__getitem__))

    cash_profit = (gp.value - sga.value
                   - comp["receivables_change"] - comp["inventory_change"] - comp["prepaid_change"]
                   + comp["deferred_revenue_current_change"] + comp["deferred_revenue_noncurrent_change"]
                   + comp["payables_change"] + (comp["accrued_change"] or 0.0))
    score = cash_profit / assets
    if not math.isfinite(score):
        raise ValueError("the score is not finite")
    comp["cash_operating_profit"] = cash_profit
    out["score"] = float(score)
    out["flags"] = {
        "ga_only": sga.tags == (_GENERAL_ADMIN,),
        "zero_inventory": "inventory" in zeros,
        "zero_prepaid": "prepaid" in zeros,
        "zero_deferred_revenue": "deferred_revenue_current" in zeros or "deferred_revenue_noncurrent" in zeros,
        "zero_accrued": "accrued" in zeros,
        "more_labels": more_labels,
    }
    return done("ok")


def _tag_flows(filer: _Filer, tag: str, as_of: date) -> Tuple[Optional[_Flow], Optional[_Flow]]:
    """One tag's ``(latest twelve months, latest fiscal year)``. Both readers use
    ``as_of`` only to drop later filings, so the count of the tag's rows filed by
    that day names the answer."""
    key = (tag, bisect.bisect_right(filer.rows_filed[tag], as_of))
    got = filer.reads.get(key)
    if got is None:
        facts = {"facts": {"us-gaap": {tag: {"units": {"USD": _latest_rows(filer.rows[tag], as_of)}}}}}
        fy = _flow(edgar_latest_annual(facts, tag, as_of), tag, True)
        ttm = _flow(edgar_ttm(facts, tag, as_of)[0], tag, False)
        # edgar_flow_ttm's rule, inlined so the fiscal year is parsed once.
        got = filer.reads[key] = (_freshest([fy, ttm]), fy)
    return got


def _attempts(filer: _Filer, as_of: date, params: L18Params) -> Tuple[Dict[str, Any], ...]:
    """The latest twelve months, then (only if that is not ``ok``) the latest
    fiscal year; then the same two with the new gross-profit labels, kept only
    where ``ok``, for :func:`_choose` to fall back on. Depends on ``as_of`` only through which points were filed."""
    latest: Dict[str, _Flow] = {}
    annual: Dict[str, _Flow] = {}
    for tag in filer.flow_tags:
        pick, fy = _tag_flows(filer, tag, as_of)
        if fy is not None:
            annual[tag] = fy
        if pick is not None:
            latest[tag] = pick
    first = _attempt(filer, latest, as_of, params)
    out = [first] if first["status"] == "ok" else [first, _attempt(filer, annual, as_of, params)]
    if any(t in _MORE_LABELS for t in filer.flow_tags):
        for flows in (latest, annual):
            more = _attempt(filer, flows, as_of, params, more_labels=True)
            if more["status"] == "ok":
                out.append(more)
                break
    return tuple(out)


def _result(status: str, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"score": float("nan"), "status": status, "period_end": None, "basis": None,
                           "components": {}, **dict.fromkeys(FLAGS, False)}
    out.update(extra)
    return out


def _choose(attempts: Sequence[Mapping[str, Any]], day: date, params: L18Params) -> Dict[str, Any]:
    """Apply the age limit and pick: the first ``ok`` attempt, else the one
    that got furthest in :data:`STATUSES` (a tie: the latest twelve months).
    A new-label attempt comes last and is ``ok`` or absent, so it never
    replaces a registered score; too old, it never replaces their reason."""
    best: Optional[Tuple[str, Mapping[str, Any]]] = None
    for a in attempts:
        status = a["status"]
        if (_ORDER[status] > _ORDER["stale_period"]
                and (day - date.fromisoformat(a["period_end"])).days > params.max_period_age_days):
            if a["flags"]["more_labels"]:
                continue
            status = "stale_period"
        if best is None or _ORDER[status] > _ORDER[best[0]]:
            best = (status, a)
    assert best is not None
    status, a = best
    extra: Dict[str, Any] = {"period_end": a["period_end"], "basis": a["basis"], "components": dict(a["components"])}
    if status == "ok":
        extra.update(score=a["score"], **a["flags"])
    return _result(status, **extra)


def _error(exc: Exception) -> Dict[str, Any]:
    return _result("error", components={"error": f"{type(exc).__name__}: {exc}"})


def cash_profitability_asof(facts: Optional[Mapping[str, Any]], day: Any,
                            params: L18Params = L18Params()) -> Dict[str, Any]:
    """One name's cash profitability as it stood at the close of ``day``.

    Returns ``score`` (NaN unless ``status`` is ``ok``), ``status``,
    ``period_end``, ``basis`` (``ttm`` / ``annual``), ``components`` and one
    bool per :data:`FLAGS`. ``facts`` None is a failed fetch; a filer whose
    facts cannot be read is ``error``, never raised."""
    return CashProfitabilityScorer({"_": facts}, params).one("_", day)


class CashProfitabilityScorer:
    """The score of every member on a signal day (higher is better).

    Memoised exactly, as ``lab_issuance.ShareCountMemo``: both attempts depend
    only on the points filed on or before the day, so the key is ``(symbol,
    latest filed date on or before the day)``. The age limit depends on the
    day itself and is applied outside the memo. Each filer is parsed once, so
    ``facts_by_symbol`` must not change during the scorer's life."""

    def __init__(self, facts_by_symbol: Mapping[str, Optional[Mapping[str, Any]]],
                 params: L18Params = L18Params()) -> None:
        self._facts = facts_by_symbol
        self._params = params
        self._filers: Dict[str, Optional[_Filer]] = {}
        self._memo: Dict[Tuple[str, date], Tuple[Dict[str, Any], ...]] = {}
        self._logged: Set[str] = set()
        self.hits = 0
        self.misses = 0

    def one(self, symbol: str, day: Any) -> Dict[str, Any]:
        """:func:`cash_profitability_asof` for one symbol, through the memo."""
        try:
            as_of = pd.Timestamp(day).date()
            if symbol not in self._filers:
                facts = self._facts.get(symbol)
                self._filers[symbol] = None if facts is None else _prepare(facts)
            filer = self._filers[symbol]
            if filer is None:
                return _result("fetch_failed")
            i = bisect.bisect_right(filer.filed, as_of)
            if i == 0:
                return _result("no_facts")
            key = (symbol, filer.filed[i - 1])
            attempts = self._memo.get(key)
            if attempts is None:
                self.misses += 1
                attempts = self._memo[key] = _attempts(filer, as_of, self._params)
            else:
                self.hits += 1
            return _choose(attempts, as_of, self._params)
        except Exception as exc:  # noqa: BLE001 -- one bad filer never stops the pass
            if symbol not in self._logged:
                self._logged.add(symbol)
                logger.warning("L18: %s could not be read: %s: %s", symbol, type(exc).__name__, exc)
            return _error(exc)

    def __call__(self, members: Iterable[Any], day: Any, groups: Any = None) -> pd.DataFrame:
        """``score``, ``status`` and :data:`FLAGS` per member, in ``members``
        order. ``groups`` is unused: sectors only matter to the ranking."""
        symbols = [str(m) for m in members]
        rows = [self.one(s, day) for s in symbols]
        out = pd.DataFrame({"score": pd.Series([r["score"] for r in rows], dtype=float),
                            "status": pd.Series([r["status"] for r in rows], dtype=object),
                            **{f: pd.Series([r[f] for r in rows], dtype=bool) for f in FLAGS}})
        out.index = pd.Index(symbols, dtype=object)
        return out
