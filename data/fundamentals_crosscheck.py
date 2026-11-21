"""Filing/fundamentals cross-check: compare core fundamentals from SEC EDGAR companyfacts (point-in-time, period-dated) against FMP, flagging disagreements beyond a stated relative tolerance and only ever comparing like periods. Read-only; writes nothing.

CLI::

    python -m data.fundamentals_crosscheck --symbols AAPL,MSFT [--json]
        [--tolerance 0.02] [--as-of YYYY-MM-DD]

Metrics (every value is reported with its source, endpoint / XBRL concept and
period; a value that cannot be read is ``None`` with a reason, never 0):

=====================  ===================================================  ==========================================
metric                 EDGAR companyfacts (``filed <= as_of``)              FMP
=====================  ===================================================  ==========================================
``revenue_ttm``        sum of the 4 latest consecutive discrete quarters;   ``income-statement-ttm`` (``revenue``,
                       a Q4 tagged only inside the FY total is derived as   ``date``); on a plan skip, the sum of the
                       FY − Q1..Q3. Concept: the candidate with the         4 latest quarterly ``income-statement``
                       latest period (companies switch revenue tags)        rows when they are consecutive
``net_income_ttm``     same, ``NetIncomeLoss``                              same, ``netIncome``
                       (a 52/53-week filer's 16/17-week quarter counts;     (a TTM row with no date, or a date not
                       the 4 quarters must span one fiscal year)            matching EDGAR's period end, also falls
                                                                            back to the quarterly sum)
``shares_outstanding`` ``dei:EntityCommonStockSharesOutstanding``           ``shares-float`` ``outstandingShares``
                       (cover page, instant; every record of one filing    (``date``)
                       is summed as a class -- no class dimension, so
                       equal counts are never deduped, only noted as
                       ambiguous; same-day amendments count one filing)
``debt_to_equity``     ``LongTermDebt`` (else noncurrent + current) /       ``ratios-ttm`` ``debtToEquityRatioTTM``
                       ``StockholdersEquity``, same balance-sheet date      (a fraction; NO date — see below)
=====================  ===================================================  ==========================================

Comparison statuses:

* ``agree`` / ``disagree`` — the relative difference
  ``|a - b| / max(|a|, |b|)`` is within / beyond ``--tolerance`` (default 2%).
* ``not_comparable`` — the periods are not shown to be alike: duration period
  ends more than :data:`PERIOD_END_TOLERANCE_DAYS` apart (``period_mismatch``),
  instant as-of dates more than :data:`INSTANT_WINDOW_DAYS` apart
  (``as_of_mismatch``), FMP reported no period end
  (``fmp_period_end_not_reported``), or ``--as-of`` is in the past while FMP
  only serves today's values (``fmp_not_point_in_time``). Never a disagreement.
* ``unavailable`` — a side has no value; its ``unavailable_reason`` says why
  (``ticker_not_mapped_to_cik``, ``edgar_companyfacts_unavailable``,
  ``edgar_concept_missing``, ``edgar_ttm_incomplete``,
  ``fmp_plan_restricted:<path>`` for a 402/403 plan skip,
  ``fmp_api_key_unset``, ``fmp_unavailable``, ``fmp_no_data``,
  ``fmp_ttm_incomplete``).

**FMP TTM payloads carry no date.** Probed live 2026-11-16 (AAPL):
``key-metrics-ttm`` and ``ratios-ttm`` return metrics only — no period end,
no filing date. Their values therefore never count as like-period and are
reported as ``not_comparable``; ``key-metrics-ttm`` has no field both sources
expose, so it is not read at all. ``income-statement-ttm`` is known to 402 on
this account's plan; the reported quarterly statements are the dated fallback.

Network goes only through the shared, throttled clients:
``data/edgar_fundamentals.py`` (``get_cik``, ``fetch_companyfacts``; SEC
throttle + breaker) and ``data/fmp_client.py`` (FMP throttle, retry, breaker,
per-endpoint plan latch). Each symbol is dead-lettered on its own (CONSTRAINT
#6): one failing symbol never aborts the others.

Exit codes: 0 = at least one metric compared and none disagree, 1 = at least
one ``disagree``, 2 = bad arguments, 3 = nothing could be compared (every
symbol errored/unmapped, or every metric was ``unavailable`` or
``not_comparable``) -- a vacuous "no disagreement" is never reported as 0.

``today`` (for the point-in-time check) is the America/New_York date, the
operator's calendar for ``--as-of``.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

DEFAULT_TOLERANCE = 0.02          # relative difference above which two values disagree
PERIOD_END_TOLERANCE_DAYS = 3     # duration metrics: period ends this close are "the same period"
INSTANT_WINDOW_DAYS = 45          # instant metrics: as-of dates this close are comparable
# A discrete fiscal quarter: 12/13/14-week quarters and the 16/17-week quarter
# of 52/53-week filers (Kroger's 16-week Q1 is ~111 days, Costco's 16/17-week
# Q4 ~111-118). The 4-quarter chain is also held to a fiscal-year total span
# (_ANNUAL_DAYS), so the wider bound can never let a 5-quarter gap through.
_QUARTER_DAYS = (80, 126)
_ANNUAL_DAYS = (350, 380)         # a fiscal year (52/53-week years included)
_CHAIN_GAP_DAYS = 7               # next quarter starts within this many days of the previous end
_DEGENERATE = 1e-12               # CLAUDE.md degenerate-denominator guard

REVENUE_CONCEPTS = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
)
NET_INCOME_CONCEPTS = ("NetIncomeLoss",)
SHARES_CONCEPT = "EntityCommonStockSharesOutstanding"
EQUITY_CONCEPT = "StockholdersEquity"

METRICS = ("revenue_ttm", "net_income_ttm", "shares_outstanding", "debt_to_equity")
_KIND = {"revenue_ttm": "duration", "net_income_ttm": "duration",
         "shares_outstanding": "instant", "debt_to_equity": "instant"}
_DE_NOTE = ("definitions differ: EDGAR uses long-term debt (LongTermDebt) over stockholders' equity; "
            "FMP debtToEquityRatioTTM uses its own total-debt figure")


# ---------------------------------------------------------------------------
# Result shapes
# ---------------------------------------------------------------------------

@dataclass
class SourceValue:
    value: Optional[float] = None
    source: str = ""                       # "sec_edgar" | "fmp"
    endpoint: Optional[str] = None         # FMP path or XBRL concept
    period_start: Optional[str] = None
    period_end: Optional[str] = None       # duration end, or instant as-of date
    filed: Optional[str] = None
    unavailable_reason: Optional[str] = None
    note: Optional[str] = None


@dataclass
class MetricCheck:
    metric: str
    kind: str
    status: str
    reason: Optional[str]
    rel_diff: Optional[float]
    edgar: SourceValue
    fmp: SourceValue
    note: Optional[str] = None


@dataclass
class SymbolCheck:
    symbol: str
    as_of: str
    tolerance: float
    cik: Optional[str] = None
    metrics: Dict[str, MetricCheck] = field(default_factory=dict)
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        statuses = [m.status for m in self.metrics.values()]
        d["counts"] = {s: statuses.count(s) for s in ("agree", "disagree", "not_comparable", "unavailable")}
        return d


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _day(x: Any) -> Optional[date]:
    if x is None:
        return None
    try:
        return date.fromisoformat(str(x).strip()[:10])
    except ValueError:
        return None


def rel_diff(a: float, b: float) -> float:
    """``|a - b| / max(|a|, |b|)``; two values both ~0 differ by 0."""
    denom = max(abs(a), abs(b))
    if denom < _DEGENERATE:
        return 0.0
    return abs(a - b) / denom


def _first(payload: Any) -> Optional[Mapping[str, Any]]:
    if isinstance(payload, list):
        return payload[0] if payload and isinstance(payload[0], Mapping) else None
    if isinstance(payload, Mapping):
        return payload or None
    return None


# ---------------------------------------------------------------------------
# EDGAR (companyfacts) — point-in-time: only facts filed on or before as_of
# ---------------------------------------------------------------------------

def _points(facts: Mapping[str, Any], namespace: str, concept: str, unit: str,
            as_of: date) -> List[Dict[str, Any]]:
    try:
        rows = facts["facts"][namespace][concept]["units"][unit]
    except (KeyError, TypeError):
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, Mapping):
            continue
        filed = _day(r.get("filed"))
        val = _num(r.get("val"))
        if filed is None or filed > as_of or val is None:
            continue
        out.append({**r, "_filed": filed, "_val": val, "_start": _day(r.get("start")), "_end": _day(r.get("end"))})
    return out


def _is_fiscal_year_point(p: Mapping[str, Any]) -> bool:
    """A ~one-year duration point that can stand for a fiscal-year total.

    A 10-Q never reports a fiscal year, so a twelve-month point inside one is
    a trailing or mis-dated figure, not the fiscal-year total the callers
    assume (2026-11: PSEC's Q1 10-Q tags net income for 2025-09-01..2026-08-31
    against a June fiscal year; read as "the latest fiscal year" it ended later
    than the real 10-K year and broke SNEQR's same-period match). Points with
    no ``form`` (hand-built fixtures) are kept."""
    if not (p["_start"] and p["_end"]
            and _ANNUAL_DAYS[0] <= (p["_end"] - p["_start"]).days <= _ANNUAL_DAYS[1]):
        return False
    return not str(p.get("form") or "").upper().startswith("10-Q")


def _latest_filed(points: Sequence[Mapping[str, Any]], key: Callable[[Mapping[str, Any]], Any]) -> Dict[Any, Dict[str, Any]]:
    """Keep, per key, the point filed last (a restatement replaces the original)."""
    best: Dict[Any, Dict[str, Any]] = {}
    for p in points:
        k = key(p)
        if k not in best or p["_filed"] >= best[k]["_filed"]:
            best[k] = dict(p)
    return best


def edgar_ttm(facts: Mapping[str, Any], concept: str, as_of: date, *,
              unit: str = "USD", namespace: str = "us-gaap") -> Tuple[Optional[SourceValue], Optional[str]]:
    """TTM of a duration concept from the 4 latest consecutive discrete quarters.

    Returns ``(value, None)`` or ``(None, reason)``. A Q4 that is only tagged
    inside the fiscal-year total is derived as FY − (Q1 + Q2 + Q3) when the
    three quarters tile the year from its start. ``unit`` selects the XBRL
    unit array (``"USD/shares"`` for EPS); only points filed on or before
    ``as_of`` are read.
    """
    pts = [p for p in _points(facts, namespace, concept, unit, as_of) if p["_start"] and p["_end"]]
    if not pts:
        return None, "edgar_concept_missing"
    by_span = _latest_filed(pts, lambda p: (p["_start"], p["_end"]))
    quarters: Dict[Tuple[date, date], Dict[str, Any]] = {}
    annuals: List[Dict[str, Any]] = []
    for (s, e), p in by_span.items():
        d = (e - s).days
        if _QUARTER_DAYS[0] <= d <= _QUARTER_DAYS[1]:
            quarters[(s, e)] = {"start": s, "end": e, "val": p["_val"], "filed": p["_filed"], "derived": False}
        elif _is_fiscal_year_point(p):
            annuals.append(p)
    for fy in annuals:
        s, e = fy["_start"], fy["_end"]
        if any(q["end"] == e for q in quarters.values()):
            continue
        chain = _chain_forward(quarters, s, 3)
        if chain and chain[-1]["end"] < e:
            q4_start = chain[-1]["end"]
            quarters[(q4_start, e)] = {"start": q4_start, "end": e,
                                       "val": fy["_val"] - sum(q["val"] for q in chain),
                                       "filed": fy["_filed"], "derived": True}
    if not quarters:
        return None, "edgar_ttm_incomplete"
    latest = max(quarters.values(), key=lambda q: q["end"])
    chain = [latest]
    while len(chain) < 4:
        prev = _previous_quarter(quarters, chain[-1]["start"])
        if prev is None:
            return None, "edgar_ttm_incomplete"
        chain.append(prev)
    # Four quarters must add up to one fiscal year (52/53 weeks).
    if not _ANNUAL_DAYS[0] <= (latest["end"] - chain[-1]["start"]).days <= _ANNUAL_DAYS[1]:
        return None, "edgar_ttm_incomplete"
    derived = any(q["derived"] for q in chain)
    return SourceValue(
        value=sum(q["val"] for q in chain), source="sec_edgar", endpoint=f"{namespace}:{concept}",
        period_start=chain[-1]["start"].isoformat(), period_end=latest["end"].isoformat(),
        filed=max(q["filed"] for q in chain).isoformat(),
        note="Q4 derived as FY minus Q1-Q3" if derived else None,
    ), None


def edgar_latest_annual(facts: Mapping[str, Any], concept: str, as_of: date, *,
                        unit: str = "USD", namespace: str = "us-gaap") -> Optional[SourceValue]:
    """The latest fiscal-year (~365-day, :data:`_ANNUAL_DAYS`) duration point
    filed on or before ``as_of``, never one from a 10-Q
    (:func:`_is_fiscal_year_point`); a later filing of the same span (a
    restatement) replaces the original. ``None`` when there is none."""
    pts = [p for p in _points(facts, namespace, concept, unit, as_of) if _is_fiscal_year_point(p)]
    if not pts:
        return None
    by_span = _latest_filed(pts, lambda p: (p["_start"], p["_end"]))
    fy = max(by_span.values(), key=lambda p: (p["_end"], p["_filed"]))
    return SourceValue(
        value=fy["_val"], source="sec_edgar", endpoint=f"{namespace}:{concept}",
        period_start=fy["_start"].isoformat(), period_end=fy["_end"].isoformat(),
        filed=fy["_filed"].isoformat(), note="fiscal-year total",
    )


def edgar_flow_ttm(facts: Mapping[str, Any], concept: str, as_of: date, *,
                   unit: str = "USD", namespace: str = "us-gaap") -> Tuple[Optional[SourceValue], Optional[str]]:
    """Trailing-twelve-month value of a flow (income-statement / cash-flow)
    concept as of ``as_of``: the 4-quarter TTM (:func:`edgar_ttm`) or the
    latest fiscal-year total (:func:`edgar_latest_annual`), whichever period
    ends later (a tie goes to the reported fiscal-year total). Never a lone
    quarter or a year-to-date figure. Point-in-time: only points filed on or
    before ``as_of`` are read. ``(None, reason)`` when neither is complete.
    """
    ttm, why = edgar_ttm(facts, concept, as_of, unit=unit, namespace=namespace)
    annual = edgar_latest_annual(facts, concept, as_of, unit=unit, namespace=namespace)
    if ttm is not None and annual is not None:
        return (ttm if (ttm.period_end or "") > (annual.period_end or "") else annual), None
    if annual is not None:
        return annual, None
    if ttm is not None:
        return ttm, None
    return None, why or "edgar_ttm_incomplete"


def edgar_latest_instant(facts: Mapping[str, Any], concept: str, as_of: date, *,
                         unit: str = "USD", namespace: str = "us-gaap") -> Optional[SourceValue]:
    """The instant (balance-sheet / cover-page) value with the latest ``end``
    date among points filed on or before ``as_of``; a later filing of the same
    date (a restatement) replaces the original. A 10-K/10-Q also restates the
    prior year-end balance as a comparative with the SAME ``filed`` date, so
    "latest filed" alone can pick the stale comparative -- ``end`` decides.
    ``None`` when there is none."""
    pts = [p for p in _points(facts, namespace, concept, unit, as_of) if p["_end"] and not p["_start"]]
    by_end = _latest_filed(pts, lambda p: p["_end"])
    if not by_end:
        return None
    end = max(by_end)
    p = by_end[end]
    return SourceValue(value=p["_val"], source="sec_edgar", endpoint=f"{namespace}:{concept}",
                       period_end=end.isoformat(), filed=p["_filed"].isoformat())


def _previous_quarter(quarters: Mapping[Tuple[date, date], Mapping[str, Any]], start: date) -> Optional[Dict[str, Any]]:
    cands = [q for q in quarters.values() if q["end"] <= start and (start - q["end"]).days <= _CHAIN_GAP_DAYS]
    return dict(max(cands, key=lambda q: q["end"])) if cands else None


def _chain_forward(quarters: Mapping[Tuple[date, date], Mapping[str, Any]], start: date, n: int) -> Optional[List[Dict[str, Any]]]:
    """``n`` consecutive quarters from a fiscal-year start: the first starts on it
    (±1 day), each next one within :data:`_CHAIN_GAP_DAYS` after the previous end."""
    chain: List[Dict[str, Any]] = []
    for i in range(n):
        if i == 0:
            cands = [q for q in quarters.values() if abs((q["start"] - start).days) <= 1]
        else:
            prev_end = chain[-1]["end"]
            cands = [q for q in quarters.values() if 0 <= (q["start"] - prev_end).days <= _CHAIN_GAP_DAYS]
        if not cands:
            return None
        chain.append(dict(min(cands, key=lambda q: (q["start"], q["end"]))))
    return chain


def edgar_ttm_best(facts: Mapping[str, Any], concepts: Sequence[str], as_of: date) -> Tuple[Optional[SourceValue], Optional[str]]:
    """The candidate concept whose TTM ends latest (ties: list order)."""
    best: Optional[SourceValue] = None
    reasons: List[str] = []
    for c in concepts:
        v, why = edgar_ttm(facts, c, as_of)
        if v is None:
            reasons.append(why or "edgar_ttm_incomplete")
        elif best is None or (v.period_end or "") > (best.period_end or ""):
            best = v
    if best is not None:
        return best, None
    return None, ("edgar_ttm_incomplete" if "edgar_ttm_incomplete" in reasons else "edgar_concept_missing")


def edgar_shares(facts: Mapping[str, Any], as_of: date) -> Tuple[Optional[SourceValue], Optional[str]]:
    """Cover-page shares outstanding from the latest filing on or before ``as_of``."""
    pts = [p for p in _points(facts, "dei", SHARES_CONCEPT, "shares", as_of) if p["_end"]]
    if not pts:
        return None, "edgar_concept_missing"
    last_filed = max(p["_filed"] for p in pts)
    latest = [p for p in pts if p["_filed"] == last_filed]
    end = max(p["_end"] for p in latest)
    group = [p for p in latest if p["_end"] == end]
    # companyfacts carries no class/member dimension, so a class is one fact
    # record. Within ONE accession every record is summed as its own class:
    # two classes with the same count (Class A = Class B = 50M) are
    # indistinguishable from a repeated record, and SEC gives a ``frame`` to
    # at most one fact per period (often none), so no key can tell them
    # apart. Dropping "duplicates" silently halved such issuers; repeated
    # values are summed and the ambiguity is noted instead.
    by_accn: Dict[Any, List[Dict[str, Any]]] = {}
    for p in group:
        by_accn.setdefault(p.get("accn"), []).append(p)
    # Two filings on the same day both carrying the cover page (e.g. a 10-K
    # and its 10-K/A) state the same classes twice: count one filing only --
    # the one with the most class records (ties: the highest accession).
    accn, records = max(by_accn.items(), key=lambda kv: (len(kv[1]), str(kv[0])))
    vals = [p["_val"] for p in records]
    n_repeated = sum(c for c in Counter(vals).values() if c > 1)
    notes = []
    if len(vals) > 1:
        notes.append(f"{len(vals)} share classes on the cover page summed")
    if n_repeated:
        notes.append(f"{n_repeated} records with identical values in one filing; summed as separate "
                     "classes (companyfacts carries no class dimension)")
    if len(by_accn) > 1:
        notes.append(f"{len(by_accn)} filings on {last_filed.isoformat()}; counted accession {accn}")
    return SourceValue(
        value=float(sum(vals)), source="sec_edgar", endpoint=f"dei:{SHARES_CONCEPT}",
        period_end=end.isoformat(), filed=last_filed.isoformat(),
        note="; ".join(notes) or None,
    ), None


def _instants(facts: Mapping[str, Any], concept: str, as_of: date) -> Dict[date, Dict[str, Any]]:
    pts = [p for p in _points(facts, "us-gaap", concept, "USD", as_of) if p["_end"] and not p["_start"]]
    return _latest_filed(pts, lambda p: p["_end"])


def edgar_debt_to_equity(facts: Mapping[str, Any], as_of: date) -> Tuple[Optional[SourceValue], Optional[str]]:
    """Long-term debt / stockholders' equity on the latest balance-sheet date carrying both."""
    equity = _instants(facts, EQUITY_CONCEPT, as_of)
    if not equity:
        return None, "edgar_concept_missing"
    ltd = _instants(facts, "LongTermDebt", as_of)
    noncur = _instants(facts, "LongTermDebtNoncurrent", as_of)
    cur = _instants(facts, "LongTermDebtCurrent", as_of)
    for end in sorted(equity, reverse=True):
        eq = equity[end]["_val"]
        if abs(eq) < _DEGENERATE:
            continue
        if end in ltd:
            debt, concept, note = ltd[end]["_val"], "us-gaap:LongTermDebt", None
        elif end in noncur and end in cur:
            debt = noncur[end]["_val"] + cur[end]["_val"]
            concept, note = "us-gaap:LongTermDebtNoncurrent+LongTermDebtCurrent", None
        elif end in noncur:
            debt, concept = noncur[end]["_val"], "us-gaap:LongTermDebtNoncurrent"
            note = "current portion of long-term debt not tagged; excluded"
        else:
            continue
        return SourceValue(value=debt / eq, source="sec_edgar", endpoint=f"{concept} / us-gaap:{EQUITY_CONCEPT}",
                           period_end=end.isoformat(), filed=equity[end]["_filed"].isoformat(), note=note), None
    return None, "edgar_concept_missing"


def _default_edgar(symbol: str) -> Tuple[Optional[str], Optional[Mapping[str, Any]], Optional[str]]:
    """``(cik, facts, reason)`` through the shared, throttled EDGAR client."""
    from data import edgar_fundamentals as ef
    cik = ef.get_cik(symbol)
    if not cik:
        return None, None, "ticker_not_mapped_to_cik"
    facts = ef.fetch_companyfacts(cik)
    if not facts:
        return cik, None, "edgar_companyfacts_unavailable"
    return cik, facts, None


# ---------------------------------------------------------------------------
# FMP — through data/fmp_client.py only
# ---------------------------------------------------------------------------

class _Fmp:
    """Memoised FMP calls for one symbol; every failure becomes a reason string."""

    def __init__(self, symbol: str, api: Any):
        self.symbol = symbol
        self.api = api
        self._memo: Dict[str, Tuple[Any, Optional[str]]] = {}

    def get(self, path: str, fn_name: str, *args: Any) -> Tuple[Any, Optional[str]]:
        if path not in self._memo:
            self._memo[path] = self._call(path, fn_name, *args)
        return self._memo[path]

    def _call(self, path: str, fn_name: str, *args: Any) -> Tuple[Any, Optional[str]]:
        try:
            payload = getattr(self.api, fn_name)(self.symbol, *args)
        except getattr(self.api, "FMPUnavailable", RuntimeError) as exc:
            msg = str(exc)
            if "FMP_API_KEY" in msg:
                return None, "fmp_api_key_unset"
            try:
                out_of_plan = bool(self.api.is_endpoint_out_of_plan(path))
            except Exception:  # noqa: BLE001
                out_of_plan = False
            if out_of_plan or "out of plan" in msg:
                return None, f"fmp_plan_restricted:{path}"
            return None, "fmp_unavailable"
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: degrade, never raise
            logger.warning("fundamentals_crosscheck: FMP %s for %s failed (%s)", path, self.symbol, exc)
            return None, "fmp_unavailable"
        if payload in (None, [], {}):
            return None, "fmp_no_data"
        return payload, None


def fmp_ttm(fmp: _Fmp, field_name: str,
            edgar_period_end: Optional[str] = None) -> Tuple[Optional[SourceValue], Optional[str]]:
    """``income-statement-ttm`` (dated) else the sum of 4 consecutive quarterly statements.

    The TTM row is used directly only when it carries a date that matches
    ``edgar_period_end`` (within :data:`PERIOD_END_TOLERANCE_DAYS`; any date
    when EDGAR has no period). A TTM row with no date, or one lagging/leading
    the EDGAR period, falls through to the dated quarterly sum; if that
    cannot be built either, the TTM row is returned as-is so ``compare``
    reports the honest ``fmp_period_end_not_reported`` / ``period_mismatch``.
    """
    payload, why_ttm = fmp.get("income-statement-ttm", "income_statement_ttm")
    row = _first(payload)
    ttm_value: Optional[SourceValue] = None
    if row is not None:
        val = _num(row.get(field_name))
        end = _day(row.get("date"))
        if val is not None:
            ttm_value = SourceValue(value=val, source="fmp", endpoint=f"income-statement-ttm:{field_name}",
                                    period_end=end.isoformat() if end else None,
                                    filed=str(row.get("filingDate"))[:10] if row.get("filingDate") else None)
            e_end = _day(edgar_period_end)
            if end is not None and (e_end is None or abs((end - e_end).days) <= PERIOD_END_TOLERANCE_DAYS):
                return ttm_value, None
            why_ttm = ("income-statement-ttm reports no date" if end is None
                       else f"income-statement-ttm dated {end.isoformat()}, EDGAR period ends {e_end.isoformat()}")
        else:
            why_ttm = "fmp_no_data"
    # A payload with no usable row (e.g. a list of non-objects) has no reason from
    # the client: name it, so no reason string ever reads "None".
    why_ttm = why_ttm or "fmp_no_data"
    # The plan latch is per path + ``period`` (data/fmp_client.py::_latch_key).
    payload, why_q = fmp.get("income-statement?period=quarter", "income_statement", "quarter", 4)
    rows = [r for r in (payload or []) if isinstance(r, Mapping)] if isinstance(payload, list) else []
    if why_q is None:
        dated = sorted(((d, r) for d, r in ((_day(r.get("date")), r) for r in rows) if d is not None),
                       key=lambda t: t[0], reverse=True)[:4]
        vals = [_num(r.get(field_name)) for _, r in dated]
        gaps_ok = len(dated) == 4 and all(
            _QUARTER_DAYS[0] <= (dated[i][0] - dated[i + 1][0]).days <= _QUARTER_DAYS[1] for i in range(3))
        # Only period ENDS are dated, so the 3 gaps cover 3 quarters; the
        # oldest quarter's own length must still fit a valid quarter inside a
        # fiscal year: span3 + q in _ANNUAL_DAYS for some q in _QUARTER_DAYS.
        if gaps_ok:
            span3 = (dated[0][0] - dated[3][0]).days
            gaps_ok = _ANNUAL_DAYS[0] - _QUARTER_DAYS[1] <= span3 <= _ANNUAL_DAYS[1] - _QUARTER_DAYS[0]
        if gaps_ok and all(v is not None for v in vals):
            return SourceValue(value=float(sum(vals)), source="fmp",  # type: ignore[arg-type]
                               endpoint=f"income-statement?period=quarter (4 summed):{field_name}",
                               period_end=dated[0][0].isoformat(),
                               note=f"income-statement-ttm unusable ({why_ttm})"), None
        why_q = "fmp_ttm_incomplete"
    if ttm_value is not None:
        # The quarterly sum could not be built: keep the undated/lagging TTM
        # value so the comparison names the real period problem.
        ttm_value.note = f"quarterly fallback unavailable ({why_q})"
        return ttm_value, None
    return None, _join_reasons(why_ttm, why_q)


def _join_reasons(*reasons: Optional[str]) -> str:
    """``"a; b"`` over the non-empty reasons; never renders ``None``."""
    kept = [r for r in reasons if r]
    return "; ".join(kept) if kept else "fmp_no_data"


def fmp_shares(fmp: _Fmp) -> Tuple[Optional[SourceValue], Optional[str]]:
    payload, why = fmp.get("shares-float", "shares_float")
    row = _first(payload)
    if row is None:
        return None, why or "fmp_no_data"
    val = _num(row.get("outstandingShares"))
    if val is None:
        return None, "fmp_no_data"
    end = _day(row.get("date"))
    return SourceValue(value=val, source="fmp", endpoint="shares-float:outstandingShares",
                       period_end=end.isoformat() if end else None), None


def fmp_debt_to_equity(fmp: _Fmp) -> Tuple[Optional[SourceValue], Optional[str]]:
    payload, why = fmp.get("ratios-ttm", "ratios_ttm")
    row = _first(payload)
    if row is None:
        return None, why or "fmp_no_data"
    val = _num(row.get("debtToEquityRatioTTM"))
    if val is None:
        return None, "fmp_no_data"
    return SourceValue(value=val, source="fmp", endpoint="ratios-ttm:debtToEquityRatioTTM",
                       note="ratios-ttm reports no period end"), None


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def compare(metric: str, edgar: SourceValue, fmp: SourceValue, *, tolerance: float,
            fmp_point_in_time: bool) -> MetricCheck:
    kind = _KIND[metric]
    note = _DE_NOTE if metric == "debt_to_equity" else None

    def result(status: str, reason: Optional[str], diff: Optional[float] = None) -> MetricCheck:
        return MetricCheck(metric, kind, status, reason, diff, edgar, fmp, note)

    if edgar.value is None or fmp.value is None:
        missing = [s for s, v in (("edgar", edgar), ("fmp", fmp)) if v.value is None]
        return result("unavailable", "no value from " + " and ".join(missing))
    if not fmp_point_in_time:
        return result("not_comparable", "fmp_not_point_in_time")
    e_end, f_end = _day(edgar.period_end), _day(fmp.period_end)
    if f_end is None:
        return result("not_comparable", "fmp_period_end_not_reported")
    if e_end is None:
        return result("not_comparable", "edgar_period_end_unknown")
    gap = abs((e_end - f_end).days)
    if kind == "duration" and gap > PERIOD_END_TOLERANCE_DAYS:
        return result("not_comparable", "period_mismatch")
    if kind == "instant" and gap > INSTANT_WINDOW_DAYS:
        return result("not_comparable", "as_of_mismatch")
    diff = rel_diff(edgar.value, fmp.value)
    return result("agree" if diff <= tolerance else "disagree", None, round(diff, 6))


def _side(pair: Tuple[Optional[SourceValue], Optional[str]], source: str) -> SourceValue:
    value, why = pair
    if value is not None:
        return value
    default = "edgar_unavailable" if source == "sec_edgar" else "fmp_no_data"
    return SourceValue(source=source, unavailable_reason=why or default)


def _today_us_eastern() -> date:
    """Today's date in America/New_York -- the operator's calendar for ``--as-of``.

    A UTC date turns over at 7-8 pm ET, after which an ``--as-of`` of the
    operator's local today would read as "in the past" and every metric
    would become ``fmp_not_point_in_time``.
    """
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:  # noqa: BLE001 -- no tz database: UTC (the old behavior)
        return datetime.now(timezone.utc).date()


def crosscheck_symbol(symbol: str, *, tolerance: float = DEFAULT_TOLERANCE, as_of: Optional[date] = None,
                      edgar_fetch: Optional[Callable[[str], Tuple[Optional[str], Optional[Mapping[str, Any]], Optional[str]]]] = None,
                      fmp_api: Any = None, today: Optional[date] = None) -> SymbolCheck:
    """Cross-check one symbol. Never raises (a failure is ``error`` + unavailable metrics)."""
    symbol = str(symbol).strip().upper()
    today = today or _today_us_eastern()
    as_of = as_of or today
    out = SymbolCheck(symbol=symbol, as_of=as_of.isoformat(), tolerance=tolerance)
    try:
        cik, facts, e_why = (edgar_fetch or _default_edgar)(symbol)
        out.cik = cik
        if fmp_api is None:
            from data import fmp_client as fmp_api  # noqa: PLW0127 -- the shared FMP seam
        fmp = _Fmp(symbol, fmp_api)
        if facts is None:
            e_pairs = {m: (None, e_why or "edgar_companyfacts_unavailable") for m in METRICS}
        else:
            e_pairs = {
                "revenue_ttm": edgar_ttm_best(facts, REVENUE_CONCEPTS, as_of),
                "net_income_ttm": edgar_ttm_best(facts, NET_INCOME_CONCEPTS, as_of),
                "shares_outstanding": edgar_shares(facts, as_of),
                "debt_to_equity": edgar_debt_to_equity(facts, as_of),
            }
        def _e_end(m: str) -> Optional[str]:
            v = e_pairs[m][0]
            return v.period_end if v is not None else None

        f_pairs = {
            "revenue_ttm": fmp_ttm(fmp, "revenue", _e_end("revenue_ttm")),
            "net_income_ttm": fmp_ttm(fmp, "netIncome", _e_end("net_income_ttm")),
            "shares_outstanding": fmp_shares(fmp),
            "debt_to_equity": fmp_debt_to_equity(fmp),
        }
        for m in METRICS:
            out.metrics[m] = compare(m, _side(e_pairs[m], "sec_edgar"), _side(f_pairs[m], "fmp"),
                                     tolerance=tolerance, fmp_point_in_time=(as_of == today))
    except Exception as exc:  # noqa: BLE001 -- dead-letter this symbol (CONSTRAINT #6)
        logger.warning("fundamentals_crosscheck: %s failed (%s)", symbol, exc)
        out.error = f"{type(exc).__name__}: {exc}"
        for m in METRICS:
            out.metrics.setdefault(m, MetricCheck(m, _KIND[m], "unavailable", "crosscheck_error", None,
                                                  SourceValue(source="sec_edgar", unavailable_reason="crosscheck_error"),
                                                  SourceValue(source="fmp", unavailable_reason="crosscheck_error")))
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _fmt(v: SourceValue) -> str:
    if v.value is None:
        return f"unavailable ({v.unavailable_reason or 'reason not recorded'})"
    return f"{v.value:,.4g} [{v.endpoint}; period end {v.period_end or 'not reported'}]"


def render_text(results: Sequence[SymbolCheck]) -> str:
    lines: List[str] = []
    for r in results:
        lines.append(f"{r.symbol}  (CIK {r.cik or 'unmapped'}, as of {r.as_of}, tolerance {r.tolerance:.1%})")
        if r.error:
            lines.append(f"  error: {r.error}")
        for m in METRICS:
            c = r.metrics.get(m)
            if c is None:
                continue
            tail = f" rel_diff={c.rel_diff:.2%}" if c.rel_diff is not None else ""
            lines.append(f"  {m:<20} {c.status.upper()}{' — ' + c.reason if c.reason else ''}{tail}")
            lines.append(f"    EDGAR: {_fmt(c.edgar)}")
            lines.append(f"    FMP:   {_fmt(c.fmp)}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Cross-check SEC EDGAR fundamentals against FMP (read-only).")
    ap.add_argument("--symbols", required=True, help="comma-separated tickers")
    ap.add_argument("--json", action="store_true", help="print JSON")
    ap.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE,
                    help=f"relative difference above which values disagree (default {DEFAULT_TOLERANCE})")
    ap.add_argument("--as-of", help="EDGAR point-in-time date YYYY-MM-DD (default today; FMP is not "
                                    "point-in-time, so a past date makes every metric not_comparable)")
    args = ap.parse_args(argv)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if not symbols or not (args.tolerance >= 0):
        ap.error("--symbols must list at least one ticker and --tolerance must be >= 0")
    as_of = _day(args.as_of) if args.as_of else None
    if args.as_of and as_of is None:
        ap.error("--as-of must be YYYY-MM-DD")
    results = [crosscheck_symbol(s, tolerance=args.tolerance, as_of=as_of) for s in symbols]
    if args.json:
        print(json.dumps([r.to_dict() for r in results], indent=2, sort_keys=True))
    else:
        print(render_text(results))
    statuses = [c.status for r in results for c in r.metrics.values()]
    if "disagree" in statuses:
        return 1
    if "agree" not in statuses:
        # Nothing was actually compared (every symbol errored/unmapped, or
        # every metric unavailable / not comparable): not a clean "0".
        print("fundamentals_crosscheck: no metric could be compared for any symbol", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
