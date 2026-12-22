"""Point-in-time (PIT) Sector-Neutral Earnings-Quality Rank (SNEQR) raw
inputs -- ``accrual_ratio`` and ``gross_profitability``, sourced directly
from SEC EDGAR XBRL company facts via ``data/edgar_fundamentals.py``.

Extracted (verbatim, byte-identical logic) from
``scripts/refresh_validations.py::_fetch_sneqr_quality_facts`` so this real,
live-EDGAR-verified PIT computation has exactly ONE implementation shared by
both the strategy-validation harness (``scripts/refresh_validations.py``,
the original caller -- see ``docs/VALIDATION_STRATEGY_FIX_LOG.md``'s
2026-08-22 entry and ``docs/signals/sector_quality_rank.md`` for that
module's live-EDGAR verification results, ~99% coverage on a 100-name S&P
slice) and ``ml/forecast_backfill.py`` (the Forecast Backfill screen's
meta-labeler training pipeline, see
``docs/plans/FORECAST_BACKFILL_PLAN.md``'s WP3 section) -- never two
independently-drifting copies of the same SEC-fact-extraction math.

See ``signals/sector_quality_rank.py``'s own module docstring for the full
Sloan (1996)/Novy-Marx (2013) academic grounding and this signal's sign
convention. ``accrual_ratio``/``gross_profitability`` here are the RAW,
per-``filed``-date inputs this module produces -- the per-date, within-sector
z-score/rank/composite step that turns them into a score is a SEPARATE,
downstream computation (``signals/sector_quality_rank.py::pre_compute`` in
production; ``scripts/refresh_validations.py::_build_sector_quality_rank_adapter``
in the validation harness), not duplicated here.
"""

import logging
import math
from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from data.fundamentals_crosscheck import (
    SourceValue,
    edgar_flow_ttm,
    edgar_latest_annual,
    edgar_latest_instant,
)

logger = logging.getLogger(__name__)

# SEC's structured XBRL company-facts data is unreliable before ~2009-2010
# (mandated in phases through 2009-2011) -- see
# ``scripts/refresh_validations.py``'s own ``SNEQR_BACKTEST_START`` comment
# for the original context. Kept as the same literal value here (not
# imported from that script -- this module must not import FROM
# ``scripts/refresh_validations.py``, only the other way around, or callers
# gain an accidental dependency on that script's own module-level
# universe-loading side effects, e.g. its real network-touching
# ``universe_engine.get_sp500_constituents()`` call at import time).
SNEQR_BACKTEST_START = "2010-01-01"


# Concept groups, preferred tag first. Flow facts (income statement / cash
# flow) are read over a TWELVE-MONTH period, never a lone quarter or a
# year-to-date figure (see _same_period_flows).
# ``ProfitLoss`` (consolidated net income, including noncontrolling
# interests) is the fallback for filers that stopped tagging
# ``NetIncomeLoss`` (e.g. ABR after 2016). It is the same consolidated scope
# as operating cash flow, so the accrual numerator stays like-for-like.
_NET_INCOME = ("NetIncomeLoss", "ProfitLoss")
_OPERATING_CASH_FLOW = (
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
)
_GROSS_PROFIT = ("GrossProfit",)
# ``Revenues`` (total revenue, the Novy-Marx / Compustat REVT convention) is
# preferred on a tie; since ASC 606 (2018) many filers tag revenue only as
# ``RevenueFromContractWithCustomerExcludingAssessedTax`` (e.g. MPC, PBF), so
# without it their revenue-minus-cost fallback was NaN. A filer with no
# cost-of-revenue line (only ``CostsAndExpenses``, i.e. total costs) still
# gets NaN: revenue minus total costs is operating profit, not gross profit.
_REVENUE = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet")
_COST_OF_REVENUE = ("CostOfRevenue", "CostOfGoodsAndServicesSold")

# Every us-gaap concept the two ratios read, and nothing else. The live
# per-cycle cache (data/sneqr_live_quality_facts.py) keeps only these tags of
# a companyfacts payload, so this tuple is also that cache's contract: a
# trimmed payload must give the same ratios as the full one
# (tests/test_sneqr_live_quality_facts.py pins it).
SNEQR_US_GAAP_CONCEPTS: Tuple[str, ...] = tuple(dict.fromkeys(
    ("Assets",) + _NET_INCOME + _OPERATING_CASH_FLOW + _GROSS_PROFIT
    + _REVENUE + _COST_OF_REVENUE
))

# IFRS filers (foreign private issuers filing 20-F, e.g. SHEL, CMCL) tag the
# same lines under ``ifrs-full`` (2026-11-21). ``ProfitLoss`` is consolidated
# profit including non-controlling interests, the same scope as IFRS
# consolidated operating cash flow. ``Revenue`` minus ``CostOfSales`` is the
# IFRS gross-profit fallback; a filer that reports neither ``GrossProfit``
# nor ``CostOfSales`` (SHEL presents costs by nature) stays NaN.
_IFRS_NET_INCOME = ("ProfitLoss",)
_IFRS_OPERATING_CASH_FLOW = ("CashFlowsFromUsedInOperatingActivities",)
_IFRS_GROSS_PROFIT = ("GrossProfit",)
_IFRS_REVENUE = ("Revenue",)
_IFRS_COST_OF_REVENUE = ("CostOfSales",)

SNEQR_IFRS_CONCEPTS: Tuple[str, ...] = tuple(dict.fromkeys(
    ("Assets",) + _IFRS_NET_INCOME + _IFRS_OPERATING_CASH_FLOW + _IFRS_GROSS_PROFIT
    + _IFRS_REVENUE + _IFRS_COST_OF_REVENUE
))

#: Concept groups per XBRL taxonomy. A filer is read in ONE taxonomy
#: (:func:`sneqr_taxonomy`), never a mix: every value in a ratio comes from
#: the same set of statements.
_CONCEPT_GROUPS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "us-gaap": {
        "net_income": _NET_INCOME, "cfo": _OPERATING_CASH_FLOW,
        "gross_profit": _GROSS_PROFIT, "revenue": _REVENUE, "cost": _COST_OF_REVENUE,
    },
    "ifrs-full": {
        "net_income": _IFRS_NET_INCOME, "cfo": _IFRS_OPERATING_CASH_FLOW,
        "gross_profit": _IFRS_GROSS_PROFIT, "revenue": _IFRS_REVENUE,
        "cost": _IFRS_COST_OF_REVENUE,
    },
}

#: The tags kept per taxonomy -- the live cache's contract (a trimmed payload
#: must give the same ratios as the full one).
SNEQR_CONCEPTS_BY_NAMESPACE: Dict[str, Tuple[str, ...]] = {
    "us-gaap": SNEQR_US_GAAP_CONCEPTS,
    "ifrs-full": SNEQR_IFRS_CONCEPTS,
}


def sneqr_taxonomy(facts: Mapping[str, Any]) -> Optional[str]:
    """The taxonomy SNEQR reads this filer in: ``us-gaap`` when it tags any
    SNEQR concept there, else ``ifrs-full`` when it tags any there, else None.
    Values are read in USD only; an IFRS filer reporting in another currency
    has no USD points and stays NaN (CONSTRAINT #4)."""
    ns_all = (facts.get("facts") or {}) if isinstance(facts, Mapping) else {}
    for namespace, concepts in SNEQR_CONCEPTS_BY_NAMESPACE.items():
        ns = ns_all.get(namespace) or {}
        if any(c in ns for c in concepts):
            return namespace
    return None


def _best_flow(facts: Mapping[str, Any], concepts: Sequence[str], as_of: date,
               annual_only: bool, namespace: str = "us-gaap") -> Optional[SourceValue]:
    """The group's twelve-month value whose period ends latest (ties: list
    order): the TTM-or-annual value (``edgar_flow_ttm``), or with
    ``annual_only`` the latest 10-K fiscal-year total."""
    best: Optional[SourceValue] = None
    for concept in concepts:
        if annual_only:
            v = edgar_latest_annual(facts, concept, as_of, namespace=namespace)
        else:
            v, _why = edgar_flow_ttm(facts, concept, as_of, namespace=namespace)
        if v is None or v.value is None or not math.isfinite(v.value):
            continue
        if best is None or (v.period_end or "") > (best.period_end or ""):
            best = v
    return best


def _same_period_flows(facts: Mapping[str, Any], groups: Sequence[Sequence[str]],
                       as_of: date, min_period_end: Optional[str] = None,
                       namespace: str = "us-gaap") -> Optional[List[float]]:
    """:func:`_same_period_flows_dated` without the shared period end."""
    got = _same_period_flows_dated(facts, groups, as_of, min_period_end, namespace)
    return None if got is None else got[0]


def _same_period_flows_dated(facts: Mapping[str, Any], groups: Sequence[Sequence[str]],
                             as_of: date, min_period_end: Optional[str] = None,
                             namespace: str = "us-gaap",
                             ) -> Optional[Tuple[List[float], str]]:
    """``(values, period_end)`` -- one value per concept group, all over the SAME twelve-month period, or
    None.

    A 10-Q tags net income and gross profit per quarter but operating cash
    flow only year-to-date, so the latest filed point of each (what
    ``extract_latest_fact`` returned before 2026-11-18) could be a 3-month
    net income minus a 9-month cash flow: a large fake accrual. The trailing
    twelve months are tried first; when their period ends differ (cash flow
    usually has no discrete quarters, so its TTM is the last 10-K), every
    group falls back to its latest 10-K annual total, and the result is
    used only if those end on the same date too.

    ``min_period_end`` (ISO date, optional): a period ending before it is
    too old to stand for "today" and counts as missing. The annual fallback
    never ends later than the TTM, so a stale TTM means no answer."""
    for annual_only in (False, True):
        vals = [_best_flow(facts, g, as_of, annual_only, namespace) for g in groups]
        if all(v is not None for v in vals) and len({v.period_end for v in vals}) == 1:
            period_end = vals[0].period_end
            if min_period_end is not None and (not period_end or period_end < min_period_end):
                continue
            return [float(v.value) for v in vals], str(period_end)
    return None


_DEGENERATE_ASSETS = 1e-12  # CLAUDE.md degenerate-divisor guard


def sneqr_quality_ratios_asof(facts: Mapping[str, Any], as_of: date, *,
                              max_period_age_days: Optional[int] = None) -> Dict[str, float]:
    """``accrual_ratio`` / ``gross_profitability`` as they stood on ``as_of``.

    Point-in-time by the SEC ``filed`` date: every helper below reads only
    XBRL points with ``filed <= as_of``, so a later filing (a new quarter or
    a restatement) never changes the result. Formulas and period rules are
    documented on :func:`fetch_sneqr_quality_facts`, which calls this once
    per filed date; the live per-cycle path
    (``data/sneqr_live_quality_facts.py``) calls it once, with the cycle's
    session date. NaN where a ratio's facts are missing (CONSTRAINT #4).

    ``max_period_age_days`` (default None = no cap, the backfill/harness
    behavior): when set, an ``Assets`` instant or a flow period that ended
    more than that many days before ``as_of`` is treated as missing, so a
    company that stopped filing yields NaN instead of years-old ratios. The
    live path sets it (:data:`data.sneqr_live_quality_facts.LIVE_MAX_FACT_AGE_DAYS`).
    """
    nan_result = {"accrual_ratio": float("nan"), "gross_profitability": float("nan")}
    namespace = sneqr_taxonomy(facts)
    if namespace is None:
        return nan_result
    g = _CONCEPT_GROUPS[namespace]

    min_period_end: Optional[str] = None
    if max_period_age_days is not None:
        min_period_end = (as_of - timedelta(days=int(max_period_age_days))).isoformat()

    assets_v = edgar_latest_instant(facts, "Assets", as_of, namespace=namespace)
    assets = assets_v.value if assets_v is not None else None
    if min_period_end is not None and assets_v is not None and (
            not assets_v.period_end or assets_v.period_end < min_period_end):
        assets = None
    # Total assets is a positive balance: a negative value (bad tag / sign
    # error) or one under the degenerate guard is missing, never a divisor.
    has_assets = assets is not None and math.isfinite(assets) and assets >= _DEGENERATE_ASSETS

    accrual_ratio = float("nan")
    flows = _same_period_flows(facts, [g["net_income"], g["cfo"]], as_of, min_period_end, namespace)
    if flows is not None and has_assets:
        net_income, cfo = flows
        accrual_ratio = -((net_income - cfo) / assets)

    # Both candidates, each with its own period end; the FRESHER period wins
    # (tie -> the filer's own GrossProfit tag). Without a ``max_period_age_days``
    # cap (backfill/harness) an old GrossProfit would otherwise beat a newer
    # revenue-minus-cost period just for being tagged.
    gross_profit = None
    gp = _same_period_flows_dated(facts, [g["gross_profit"]], as_of, min_period_end, namespace)
    rev_cost = _same_period_flows_dated(
        facts, [g["revenue"], g["cost"]], as_of, min_period_end, namespace)
    if gp is not None and (rev_cost is None or gp[1] >= rev_cost[1]):
        gross_profit = gp[0][0]
    elif rev_cost is not None:
        gross_profit = rev_cost[0][0] - rev_cost[0][1]

    gross_profitability = float("nan")
    if gross_profit is not None and has_assets:
        gross_profitability = gross_profit / assets

    return {
        "accrual_ratio": accrual_ratio,
        "gross_profitability": gross_profitability,
    }


def fetch_sneqr_quality_facts(ticker: str, since: str = SNEQR_BACKTEST_START) -> pd.DataFrame:
    """Real point-in-time accrual_ratio / gross_profitability history for
    *ticker*, sourced directly from SEC EDGAR XBRL company facts.

    accrual_ratio = -((NetIncomeLoss - OperatingCashFlow) / Assets) -- Sloan
    (1996), sign-flipped so higher = better (matches
    signals/sector_quality_rank.py's own documented sign convention).
    OperatingCashFlow prefers ``NetCashProvidedByUsedInOperatingActivities``,
    falling back to the ...ContinuingOperations variant some filers use
    instead.

    gross_profitability = GrossProfit / Assets -- Novy-Marx (2013). Prefers
    the filer's own ``GrossProfit`` tag; when absent, derives it as
    ``Revenues - CostOfRevenue`` (both with their own documented fallback
    tags: revenue also from the ASC 606 tag
    ``RevenueFromContractWithCustomerExcludingAssessedTax``, cost also from
    ``CostOfGoodsAndServicesSold``) rather than leaving it NaN outright.
    A filer with no cost-of-revenue line stays NaN (CONSTRAINT #4).

    Each ratio is computed independently per SEC ``filed`` date (the SEC's
    own point-in-time availability timestamp -- the same PIT convention
    ``scripts/backfill_edgar_fundamentals.py`` already uses, there called
    ``report_date``), reading only points filed on or before that date.
    Flow facts (net income, operating cash flow, gross profit, revenue, cost
    of revenue) are TWELVE-MONTH values over one shared period
    (:func:`_same_period_flows`: trailing twelve months, else the 10-K
    annual totals, else NaN) -- never a quarter mixed with a year-to-date
    figure. ``Assets`` is the balance-sheet instant with the latest ``end``.

    Returns a DataFrame indexed by ``filed`` date (as ``pd.Timestamp``) with
    columns ``accrual_ratio``/``gross_profitability`` (NaN where the
    underlying facts are unavailable -- never fabricated, CONSTRAINT #4).
    Empty DataFrame (never raises -- CONSTRAINT #6) when the ticker's CIK
    can't be resolved, the companyfacts are unavailable, or EDGAR returns no
    SNEQR facts in either taxonomy.

    IFRS filers (no us-gaap SNEQR facts, ``ifrs-full`` instead) are read
    with the IFRS concept groups (:data:`SNEQR_IFRS_CONCEPTS`), in USD; see
    :func:`sneqr_taxonomy`.
    """
    # The shared companyfacts cache of the live SNEQR path
    # (data/sneqr_live_quality_facts.py): the payload is trimmed to
    # SNEQR_CONCEPTS_BY_NAMESPACE, which is everything the math below reads,
    # and an entry is re-downloaded only when the company files something
    # new (or after 30 days). Before 2026-12-01 every call downloaded the full
    # multi-MB companyfacts JSON, so a 100-name validation run, the Forecast
    # Backfill and the lab each re-pulled ~100 unchanged payloads.
    # Lazy import: that module imports this one at load time.
    from data.sneqr_live_quality_facts import load_companyfacts

    facts, source = load_companyfacts(ticker)
    if facts is None:
        logger.warning("fetch_sneqr_quality_facts: no companyfacts for %s (%s)", ticker, source)
        return pd.DataFrame(columns=["accrual_ratio", "gross_profitability"])
    if sneqr_taxonomy(facts) is None:
        logger.warning("fetch_sneqr_quality_facts: no us-gaap or ifrs-full SNEQR facts for %s", ticker)
    return sneqr_quality_frame(facts, since)


def sneqr_quality_frame(facts: Mapping[str, Any], since: str = SNEQR_BACKTEST_START) -> pd.DataFrame:
    """The ratio history :func:`fetch_sneqr_quality_facts` returns, from a
    companyfacts payload already in hand (one row per SEC ``filed`` date on or
    after ``since``; an empty frame when the filer tags no SNEQR concept).
    Pure: no network. Lab study L2 fetches the payload itself, strictly, and
    calls this so its ratios are L3's exactly."""
    namespace = sneqr_taxonomy(facts)
    if namespace is None:
        return pd.DataFrame(columns=["accrual_ratio", "gross_profitability"])
    ns_facts = facts.get("facts", {}).get(namespace, {})

    filed_dates: set = set()
    for tag in SNEQR_CONCEPTS_BY_NAMESPACE[namespace]:
        fact = ns_facts.get(tag)
        if not fact:
            continue
        for unit_arr in fact.get("units", {}).values():
            for point in unit_arr:
                filed = point.get("filed")
                if filed and filed >= since:
                    filed_dates.add(filed)

    rows: Dict[str, Dict[str, float]] = {}
    for filed in sorted(filed_dates):
        as_of = date.fromisoformat(str(filed)[:10])
        rows[filed] = sneqr_quality_ratios_asof(facts, as_of)

    if not rows:
        return pd.DataFrame(columns=["accrual_ratio", "gross_profitability"])

    out = pd.DataFrame.from_dict(rows, orient="index")
    out.index = pd.to_datetime(out.index)
    out = out.sort_index()
    return out


def load_ticker_sectors() -> Dict[str, str]:
    """Read ``forecasting/data/ticker_sectors.csv`` (symbol -> yfinance-style
    sector). The same file as
    ``scripts/refresh_validations.py::_load_ticker_sectors`` reads -- see that
    function's own docstring for the "current sector snapshot applied across
    full history" accepted-approximation caveat (also documented at length in
    ``signals/sector_quality_rank.py``'s module docstring). A ticker absent
    from the CSV, or whose sector cell is blank, simply has no sector entry
    (never fabricated; a blank cell used to become the label ``"nan"``).
    """
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "forecasting" / "data" / "ticker_sectors.csv"
    try:
        df = pd.read_csv(path).dropna(subset=["symbol", "sector"])
        df = df[df["sector"].astype(str).str.strip() != ""]
        return dict(zip(df["symbol"].astype(str), df["sector"].astype(str)))
    except Exception as exc:  # noqa: BLE001 -- dead-letter: missing/malformed file
        logger.warning("load_ticker_sectors: failed to read %s: %s", path, exc)
        return {}
