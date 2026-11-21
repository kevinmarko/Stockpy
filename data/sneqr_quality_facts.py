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


def _best_flow(facts: Mapping[str, Any], concepts: Sequence[str], as_of: date,
               annual_only: bool) -> Optional[SourceValue]:
    """The group's twelve-month value whose period ends latest (ties: list
    order): the TTM-or-annual value (``edgar_flow_ttm``), or with
    ``annual_only`` the latest 10-K fiscal-year total."""
    best: Optional[SourceValue] = None
    for concept in concepts:
        if annual_only:
            v = edgar_latest_annual(facts, concept, as_of)
        else:
            v, _why = edgar_flow_ttm(facts, concept, as_of)
        if v is None or v.value is None or not math.isfinite(v.value):
            continue
        if best is None or (v.period_end or "") > (best.period_end or ""):
            best = v
    return best


def _same_period_flows(facts: Mapping[str, Any], groups: Sequence[Sequence[str]],
                       as_of: date, min_period_end: Optional[str] = None) -> Optional[List[float]]:
    """One value per concept group, all over the SAME twelve-month period, or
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
        vals = [_best_flow(facts, g, as_of, annual_only) for g in groups]
        if all(v is not None for v in vals) and len({v.period_end for v in vals}) == 1:
            period_end = vals[0].period_end
            if min_period_end is not None and (not period_end or period_end < min_period_end):
                continue
            return [float(v.value) for v in vals]
    return None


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
    min_period_end: Optional[str] = None
    if max_period_age_days is not None:
        min_period_end = (as_of - timedelta(days=int(max_period_age_days))).isoformat()

    assets_v = edgar_latest_instant(facts, "Assets", as_of)
    assets = assets_v.value if assets_v is not None else None
    if min_period_end is not None and assets_v is not None and (
            not assets_v.period_end or assets_v.period_end < min_period_end):
        assets = None
    has_assets = assets is not None and math.isfinite(assets) and assets != 0.0

    accrual_ratio = float("nan")
    flows = _same_period_flows(facts, [_NET_INCOME, _OPERATING_CASH_FLOW], as_of, min_period_end)
    if flows is not None and has_assets:
        net_income, cfo = flows
        accrual_ratio = -((net_income - cfo) / assets)

    gross_profit = None
    gp = _same_period_flows(facts, [_GROSS_PROFIT], as_of, min_period_end)
    if gp is not None:
        gross_profit = gp[0]
    else:
        rev_cost = _same_period_flows(facts, [_REVENUE, _COST_OF_REVENUE], as_of, min_period_end)
        if rev_cost is not None:
            gross_profit = rev_cost[0] - rev_cost[1]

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
    can't be resolved or EDGAR returns no us-gaap facts at all.
    """
    from data import edgar_fundamentals as ef

    cik = ef.get_cik(ticker)
    if not cik:
        logger.warning("fetch_sneqr_quality_facts: no CIK for %s", ticker)
        return pd.DataFrame(columns=["accrual_ratio", "gross_profitability"])

    facts = ef.fetch_companyfacts(cik)
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    if not us_gaap:
        logger.warning("fetch_sneqr_quality_facts: no us-gaap facts for %s", ticker)
        return pd.DataFrame(columns=["accrual_ratio", "gross_profitability"])

    filed_dates: set = set()
    for tag in SNEQR_US_GAAP_CONCEPTS:
        fact = us_gaap.get(tag)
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
    sector). Verbatim logic mirroring
    ``scripts/refresh_validations.py::_load_ticker_sectors`` -- see that
    function's own docstring for the "current sector snapshot applied across
    full history" accepted-approximation caveat (also documented at length in
    ``signals/sector_quality_rank.py``'s module docstring). A ticker absent
    from the CSV simply has no sector entry (never fabricated).
    """
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "forecasting" / "data" / "ticker_sectors.csv"
    try:
        df = pd.read_csv(path)
        return dict(zip(df["symbol"].astype(str), df["sector"].astype(str)))
    except Exception as exc:  # noqa: BLE001 -- dead-letter: missing/malformed file
        logger.warning("load_ticker_sectors: failed to read %s: %s", path, exc)
        return {}
