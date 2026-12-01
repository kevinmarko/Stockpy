"""Catalyst calendar: one merged "next N days" view per symbol of the dated
events an agentic trade should know about before it is placed — the next
earnings report, ex-dividend / payment dates, and market-wide high-impact
macro releases.

CLI (what the ``rh-*`` agents call through Bash)::

    python -m data.catalyst_calendar --symbols AAPL,MSFT --days 10 --json
    python -m data.catalyst_calendar --json                       # queue symbols
    python -m data.catalyst_calendar --json --rh-earnings RUN/inputs/earnings.json

Read-only observability. Nothing here sizes, gates or submits an order, and
nothing is written to disk.

Sources (all FMP, through ``data/fmp_client.py`` so the one shared per-account
throttle, retry budget, cooldown breaker and plan-entitlement latch apply):

* ``/earnings``           — per symbol; rows are historical AND future-dated.
* ``/dividends``          — per symbol; ``date`` is the ex-dividend date.
* ``/economic-calendar`` — once per run, market-wide.

Honesty rules (CONSTRAINT #4 / #6)
----------------------------------
* Every leg carries ``source`` and ``as_of`` (our UTC fetch time — FMP does not
  publish a snapshot time; an earnings row's own ``lastUpdated`` is passed
  through when present).
* A leg that could not be read is ``{"status": "unavailable", "reason": ...}``
  with a stable reason code, never an empty-looking "nothing scheduled".
  A 402/403 plan restriction (latched by ``fmp_client``) is ``fmp_out_of_plan``.
* ``earnings.status == "none_listed"`` means FMP lists no future date. It is
  NOT evidence that no report is coming; agents must not treat it as clear.
* A macro row without an ``impact`` field is never assumed High; it is counted
  in ``n_without_impact`` and left out. If no row carries impact at all, the
  macro leg is ``unavailable`` (``impact_not_in_payload``). (The older
  ``data.fmp_feeds_market.fetch_economics_calendar`` defaults a missing impact
  to "High" and is deliberately not reused here.)
* With ``--rh-earnings``, FMP and Robinhood dates are compared and a
  disagreement is flagged with both dates; this module never picks one.
* Macro impact coverage is judged over the wanted-country rows. If some of
  them carry no impact (or no country), the leg is ``ok`` with
  ``partial: true`` and the rows are listed under ``unclassified``; an empty
  event list is then NOT an all-clear. Each symbol repeats this as
  ``macro_coverage``.
* Per-symbol work is wrapped so one bad symbol never aborts the run.

Exit codes: 0 when at least one leg was read (gaps are stated in the JSON);
2 on bad input (no symbols, unreadable queue) or when every leg of every
symbol and the macro leg were unavailable. The JSON is printed either way.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from data import fmp_client
from data.fmp_client import FMPUnavailable

logger = logging.getLogger(__name__)

MARKET_TZ = ZoneInfo("America/New_York")
DEFAULT_DAYS = 10
DEFAULT_MACRO_COUNTRIES: Tuple[str, ...] = ("US",)
HIGH_IMPACT = "high"

# Stable reason codes (agents and tests read these).
REASON_KEY_MISSING = "fmp_key_missing"
REASON_OUT_OF_PLAN = "fmp_out_of_plan"
REASON_FMP_UNAVAILABLE = "fmp_unavailable"
REASON_MALFORMED = "malformed_payload"
REASON_ERROR = "error"
REASON_IMPACT_MISSING = "impact_not_in_payload"

# FMP endpoint paths (the keys fmp_client latches out-of-plan endpoints under).
_EP_EARNINGS = "earnings"
_EP_DIVIDENDS = "dividends"
_EP_ECON = "economic-calendar"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _utc_now_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


def market_today(now: Optional[datetime] = None) -> date:
    """Today's date in US/Eastern (the trading calendar's day)."""
    return (now or datetime.now(timezone.utc)).astimezone(MARKET_TZ).date()


def _parse_day(raw: Any) -> Optional[date]:
    """``YYYY-MM-DD`` (optionally followed by a time) → date; anything else → None."""
    if raw is None:
        return None
    text = str(raw).strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _num(raw: Any) -> Optional[float]:
    """A finite float, or None. Never 0.0 for a missing value."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val != val or val in (float("inf"), float("-inf")):
        return None
    return val


def _unavailable_reason(endpoint: str, exc: BaseException) -> str:
    """Map an FMPUnavailable to a stable reason code."""
    try:
        from settings import settings as _settings
        if not getattr(_settings, "FMP_API_KEY", None):
            return REASON_KEY_MISSING
    except Exception:  # noqa: BLE001 -- classification only
        pass
    if fmp_client.is_endpoint_out_of_plan(endpoint):
        return REASON_OUT_OF_PLAN
    return REASON_FMP_UNAVAILABLE


def _unavailable(source: str, as_of: str, reason: str, detail: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": "unavailable", "reason": reason, "source": source, "as_of": as_of}
    if detail:
        out["detail"] = detail[:300]
    return out


def _fetch(endpoint: str, call: Callable[[], Any], now_fn: Callable[[], datetime]) -> Tuple[str, Any, Optional[Dict[str, Any]]]:
    """Run one FMP call. Returns ``(as_of, payload, unavailable_dict_or_None)``."""
    source = f"fmp:/{endpoint}"
    as_of = _utc_now_iso(now_fn())
    try:
        payload = call()
    except FMPUnavailable as exc:
        return as_of, None, _unavailable(source, as_of, _unavailable_reason(endpoint, exc), str(exc))
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: never crash the run
        logger.warning("catalyst_calendar: %s call failed: %s", endpoint, exc)
        return as_of, None, _unavailable(source, as_of, REASON_ERROR, f"{type(exc).__name__}: {exc}")
    return as_of, payload, None


# ---------------------------------------------------------------------------
# Legs
# ---------------------------------------------------------------------------

#: Newest ``/dividends`` rows the calendar asks for: the window's ex and
#: payment dates are the latest few rows (two announced, plus a monthly payer's);
#: a longer ``--days`` window widens it by one row per 25 days.
_DIVIDENDS_RECENT_ROWS = 8
_DIVIDENDS_MAX_LIMITED_ROWS = 40  # wider than this, ask for the full history


def earnings_leg(symbol: str, today: date, end: date, *,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> Dict[str, Any]:
    """Next FMP earnings date on/after ``today`` for ``symbol``."""
    source = f"fmp:/{_EP_EARNINGS}"
    # The shared, memoised read with the configured row limit (FMP PR 6): the
    # same payload the pipeline's earnings feed and the news catalyst use, never
    # a second uncached full-history download in one process.
    from data.fmp_feeds_company import earnings_fetch_limit, earnings_payload

    as_of, payload, err = _fetch(
        _EP_EARNINGS, lambda: earnings_payload(symbol, limit=earnings_fetch_limit()), now_fn)
    if err is not None:
        return err
    if not isinstance(payload, list):
        return _unavailable(source, as_of, REASON_MALFORMED, f"expected a list, got {type(payload).__name__}")

    future: List[Tuple[date, Mapping[str, Any]]] = []
    skipped = 0
    for row in payload:
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        d = _parse_day(row.get("date"))
        if d is None:
            skipped += 1
            continue
        if d >= today:
            future.append((d, row))
    if payload and skipped == len(payload):
        return _unavailable(source, as_of, REASON_MALFORMED, "no row carried a parseable date")

    base: Dict[str, Any] = {"source": source, "as_of": as_of, "rows_seen": len(payload), "rows_skipped": skipped}
    if not future:
        base.update(status="none_listed", date=None,
                    note="FMP lists no earnings date on/after today; this is not evidence that none is coming")
        return base
    d, row = min(future, key=lambda t: t[0])
    base.update(
        status="scheduled" if d <= end else "outside_window",
        date=d.isoformat(),
        days_until=(d - today).days,
        eps_estimated=_num(row.get("epsEstimated")),
        revenue_estimated=_num(row.get("revenueEstimated")),
        vendor_last_updated=(str(row["lastUpdated"]) if row.get("lastUpdated") else None),
    )
    return base


def dividends_leg(symbol: str, today: date, end: date, *,
                  now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> Dict[str, Any]:
    """Ex-dividend and payment dates for ``symbol`` falling in ``[today, end]``."""
    source = f"fmp:/{_EP_DIVIDENDS}"
    # The window is [today, today + days] (the newest few rows): ask for 8, not
    # the full history, unless FMP_DIVIDENDS_RECENT_LIMIT_ENABLED is off.
    from data.fmp_recent_rows import newest_first
    from settings import settings

    limit: Optional[int] = None
    if getattr(settings, "FMP_DIVIDENDS_RECENT_LIMIT_ENABLED", True):
        limit = max(_DIVIDENDS_RECENT_ROWS, -(-(end - today).days // 25) + 4)
        if limit >= _DIVIDENDS_MAX_LIMITED_ROWS:
            limit = None

    def _call() -> Any:
        payload = fmp_client.dividends(symbol, limit=limit) if limit else fmp_client.dividends(symbol)
        if limit and isinstance(payload, list) and len(payload) >= limit and newest_first(payload) is False:
            logger.warning("catalyst_calendar: /dividends for %s with limit=%d is oldest-first; "
                           "refetching the full history", symbol, limit)
            payload = fmp_client.dividends(symbol)
        return payload

    as_of, payload, err = _fetch(_EP_DIVIDENDS, _call, now_fn)
    if err is not None:
        return err
    if not isinstance(payload, list):
        return _unavailable(source, as_of, REASON_MALFORMED, f"expected a list, got {type(payload).__name__}")

    events: List[Dict[str, Any]] = []
    skipped = 0
    for row in payload:
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        ex = _parse_day(row.get("date"))
        pay = _parse_day(row.get("paymentDate"))
        if ex is None and pay is None:
            skipped += 1
            continue
        amount = _num(row.get("dividend"))
        if amount is None:
            amount = _num(row.get("adjDividend"))
        common = {"amount": amount, "record_date": (_parse_day(row.get("recordDate")) or None),
                  "declaration_date": (_parse_day(row.get("declarationDate")) or None)}
        common = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in common.items()}
        if ex is not None and today <= ex <= end:
            events.append({"type": "ex_dividend", "date": ex.isoformat(), **common})
        if pay is not None and today <= pay <= end:
            events.append({"type": "dividend_payment", "date": pay.isoformat(), **common})
    if payload and skipped == len(payload):
        return _unavailable(source, as_of, REASON_MALFORMED, "no row carried a parseable date")
    events.sort(key=lambda e: (e["date"], e["type"]))
    return {"status": "ok", "source": source, "as_of": as_of, "events": events,
            "rows_seen": len(payload), "rows_skipped": skipped}


def macro_leg(today: date, end: date, *, countries: Optional[Sequence[str]] = DEFAULT_MACRO_COUNTRIES,
              now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> Dict[str, Any]:
    """High-impact macro events in ``[today, end]`` (market-wide, fetched once).

    ``countries=None`` keeps every country. A row is listed only when its own
    ``impact`` says High; a row without an impact field is never assumed High.

    Impact coverage is judged over the WANTED-country in-window rows only (a
    foreign row's impact says nothing about US coverage):

    * none of them carries an impact → ``unavailable`` / ``impact_not_in_payload``;
    * some lack an impact, or (with a country filter) some rows have no country
      to filter on → ``ok`` with ``partial: true``, the counts, the
      ``unclassified`` rows themselves and a note: the high-impact list may be
      incomplete, so an empty ``events`` is NOT an all-clear;
    * otherwise ``ok`` with ``partial: false``.
    """
    source = f"fmp:/{_EP_ECON}"
    # One wanted country is sent as FMP's own filter (default US): the
    # unfiltered answer is ~368 KB larger per call. Several countries, or all,
    # are fetched unfiltered and filtered below as before.
    wanted_list = sorted({c.strip().upper() for c in countries if c.strip()}) if countries else []
    country = wanted_list[0] if len(wanted_list) == 1 else None
    as_of, payload, err = _fetch(
        _EP_ECON, lambda: fmp_client.economics_calendar(
            from_date=today.isoformat(), to_date=end.isoformat(), country=country), now_fn)
    if err is not None:
        return err
    if not isinstance(payload, list):
        return _unavailable(source, as_of, REASON_MALFORMED, f"expected a list, got {type(payload).__name__}")

    wanted = {c.strip().upper() for c in countries} if countries else None
    events: List[Dict[str, Any]] = []
    unclassified: List[Dict[str, Any]] = []
    n_without_impact = n_without_country = skipped = n_with_impact = 0
    for row in payload:
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        d = _parse_day(row.get("date"))
        name = str(row.get("event") or "").strip()
        if d is None or not name:
            skipped += 1
            continue
        if not (today <= d <= end):
            continue
        country = str(row.get("country") or "").strip().upper()
        impact_raw = row.get("impact")
        impact = str(impact_raw).strip() if impact_raw is not None else ""
        brief = {"date": d.isoformat(), "datetime_raw": str(row.get("date")), "event": name,
                 "country": country or None, "impact": impact or None}
        if wanted is not None:
            if not country:
                # Could be a wanted-country release; cannot tell, so it is unclassified.
                n_without_country += 1
                unclassified.append({**brief, "why": "no country"})
                continue
            if country not in wanted:
                continue
        if not impact:
            n_without_impact += 1
            unclassified.append({**brief, "why": "no impact"})
            continue
        n_with_impact += 1
        if impact.lower() != HIGH_IMPACT:
            continue
        events.append({
            "type": "macro", "scope": "market", "date": d.isoformat(),
            "datetime_raw": str(row.get("date")), "event": name, "country": country or None,
            "impact": impact, "estimate": _num(row.get("estimate")),
            "previous": _num(row.get("previous")),
        })
    if n_with_impact == 0 and (n_without_impact + n_without_country) > 0:
        return {**_unavailable(source, as_of, REASON_IMPACT_MISSING,
                               f"{n_without_impact + n_without_country} in-window row(s) for the wanted "
                               "countries, none with both a country and an impact; cannot filter to high-impact"),
                "unclassified": unclassified}
    if payload and skipped == len(payload):
        return _unavailable(source, as_of, REASON_MALFORMED, "no row carried a parseable date and event")
    events.sort(key=lambda e: (e["date"], e["datetime_raw"], e["event"]))
    unclassified.sort(key=lambda e: (e["date"], e["datetime_raw"], e["event"]))
    partial = bool(unclassified)
    notes = ["event times are FMP's raw strings; their timezone is not verified"]
    if country is not None:
        # FMP applied the country filter, so rows with no country may never
        # come back: n_without_country is then a lower bound (CONSTRAINT #4).
        notes.append(f"FMP filtered rows to country={country} server-side, so rows with no "
                     "country may not have been returned; n_without_country is a lower bound")
    if partial:
        notes.insert(0, f"PARTIAL: {len(unclassified)} in-window row(s) could not be classified "
                        "(see 'unclassified'); the high-impact list may be incomplete, so no events "
                        "listed is not an all-clear")
    return {"status": "ok", "partial": partial, "source": source, "as_of": as_of, "events": events,
            "unclassified": unclassified, "countries": sorted(wanted) if wanted else "all",
            "n_with_impact": n_with_impact, "n_without_impact": n_without_impact,
            "n_without_country": n_without_country,
            "rows_seen": len(payload), "rows_skipped": skipped, "note": "; ".join(notes)}


# ---------------------------------------------------------------------------
# Robinhood earnings cross-check
# ---------------------------------------------------------------------------

def load_rh_earnings(path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read the Risk Manager's ``earnings.json`` (``{"SYM": "YYYY-MM-DD" | null}``,
    the shape ``execution/agentic_preflight.py::_earnings_from_json`` reads).

    Returns ``(map, None)`` or ``(None, error)``. Values are kept raw here so an
    unparseable date is reported as such, not silently dropped.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return None, f"unreadable: {type(exc).__name__}: {exc}"
    if not isinstance(data, Mapping):
        return None, f"expected a JSON object, got {type(data).__name__}"
    return {str(k).strip().upper(): v for k, v in data.items()}, None


def cross_check_earnings(fmp_leg: Mapping[str, Any], rh_map: Optional[Mapping[str, Any]],
                         symbol: str) -> Dict[str, Any]:
    """Compare FMP's next earnings date with Robinhood's for one symbol.

    Robinhood ``null`` means "checked, nothing scheduled" (the preflight's
    convention); a symbol missing from the file means "not checked". The
    verdict flags a disagreement; it never chooses a date.
    """
    # ``disagreement`` is None whenever the two sources could not be compared.
    out: Dict[str, Any] = {"fmp_date": fmp_leg.get("date"), "fmp_status": fmp_leg.get("status"),
                           "disagreement": None}
    if rh_map is None:
        out.update(verdict="rh_unavailable")
        return out
    if symbol not in rh_map:
        out.update(rh_date=None, verdict="rh_not_checked")
        return out
    raw = rh_map[symbol]
    rh_date: Optional[date] = None
    if raw is not None:
        rh_date = _parse_day(raw)
        if rh_date is None or len(str(raw).strip()) != 10:
            out.update(rh_date=None, rh_raw=str(raw), verdict="rh_unparseable")
            return out
    out["rh_date"] = rh_date.isoformat() if rh_date else None
    status = fmp_leg.get("status")
    if status == "unavailable":
        out["verdict"] = "fmp_unavailable"
        return out
    fmp_date = _parse_day(fmp_leg.get("date"))
    if status == "none_listed":
        out["fmp_note"] = ("FMP lists no future earnings date; this is not evidence that none is coming")
    if rh_date is None and fmp_date is None:
        # Neither source lists a date. NOT an agreement that no report is coming.
        out["verdict"] = "both_none_listed"
    elif rh_date is None:
        # Robinhood's null covers the window the Risk Manager checked, which may
        # be shorter than ours, so a date beyond our window is not a conflict.
        out["verdict"] = "rh_none_fmp_in_window" if status == "scheduled" else "agree_none_in_window"
    elif fmp_date is None:
        out["verdict"] = "rh_date_fmp_none"
    elif rh_date == fmp_date:
        out["verdict"] = "agree"
    else:
        out.update(verdict="disagree", days_apart=abs((rh_date - fmp_date).days))
    out["disagreement"] = out["verdict"] in ("disagree", "rh_none_fmp_in_window", "rh_date_fmp_none")
    return out


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------

def _symbol_events(sym: str, earn: Mapping[str, Any], divs: Mapping[str, Any],
                   macro: Mapping[str, Any]) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    if earn.get("status") == "scheduled":
        events.append({"type": "earnings", "scope": "symbol", "date": earn["date"],
                       "source": earn["source"], "as_of": earn["as_of"]})
    for ev in divs.get("events") or []:
        events.append({**ev, "scope": "symbol", "source": divs["source"], "as_of": divs["as_of"]})
    for ev in macro.get("events") or []:
        events.append({**ev, "source": macro["source"], "as_of": macro["as_of"]})
    events.sort(key=lambda e: (e["date"], 0 if e.get("scope") == "symbol" else 1, e["type"]))
    return events


def build_catalyst_calendar(
    symbols: Iterable[str],
    *,
    days: int = DEFAULT_DAYS,
    now: Optional[datetime] = None,
    rh_earnings: Optional[Mapping[str, Any]] = None,
    rh_earnings_error: Optional[str] = None,
    macro_countries: Optional[Sequence[str]] = DEFAULT_MACRO_COUNTRIES,
    include_macro: bool = True,
) -> Dict[str, Any]:
    """The merged calendar for ``symbols`` over ``[today, today + days]``.

    Never raises for a bad symbol or bad vendor data (CONSTRAINT #6).
    """
    days = max(0, int(days))
    now_dt = now or datetime.now(timezone.utc)

    def now_fn() -> datetime:
        return now if now is not None else datetime.now(timezone.utc)

    today = market_today(now_dt)
    end = today + timedelta(days=days)
    syms = list(dict.fromkeys(s.strip().upper() for s in symbols if s and str(s).strip()))

    if include_macro:
        macro = macro_leg(today, end, countries=macro_countries, now_fn=now_fn)
    else:
        macro = {"status": "skipped", "source": f"fmp:/{_EP_ECON}", "events": []}

    out_syms: Dict[str, Any] = {}
    for sym in syms:
        try:
            earn = earnings_leg(sym, today, end, now_fn=now_fn)
            if rh_earnings is not None or rh_earnings_error is not None:
                earn["cross_check"] = cross_check_earnings(earn, rh_earnings, sym)
            divs = dividends_leg(sym, today, end, now_fn=now_fn)
            out_syms[sym] = {"earnings": earn, "dividends": divs,
                             "events": _symbol_events(sym, earn, divs, macro),
                             # So an empty macro part of ``events`` is never read as an all-clear.
                             "macro_coverage": {"status": macro.get("status"),
                                                "partial": macro.get("partial"),
                                                "reason": macro.get("reason")}}
        except Exception as exc:  # noqa: BLE001 -- dead-letter this symbol only
            logger.warning("catalyst_calendar: %s failed: %s", sym, exc)
            out_syms[sym] = {"status": "unavailable", "reason": REASON_ERROR,
                             "detail": f"{type(exc).__name__}: {exc}"[:300]}

    disagreements = sorted(s for s, v in out_syms.items()
                           if ((v.get("earnings") or {}).get("cross_check") or {}).get("disagreement"))
    report: Dict[str, Any] = {
        "generated_at": _utc_now_iso(now_dt),
        "window": {"from": today.isoformat(), "to": end.isoformat(), "days": days, "timezone": "America/New_York"},
        "symbols": out_syms,
        "macro": macro,
        "earnings_disagreements": disagreements,
    }
    if rh_earnings is not None or rh_earnings_error is not None:
        report["rh_earnings"] = ({"status": "loaded", "n_symbols": len(rh_earnings or {})}
                                 if rh_earnings_error is None
                                 else {"status": "unavailable", "reason": rh_earnings_error})
    return report


def symbols_from_queue(path: Path) -> Tuple[List[str], Optional[str]]:
    """Distinct symbols of a saved ``execution_queue.json``, or ``([], error)``."""
    try:
        queue = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [], f"queue unreadable: {path} ({type(exc).__name__}: {exc})"
    intents = queue.get("intents") if isinstance(queue, Mapping) else None
    if not isinstance(intents, list):
        return [], f"queue has no intents list: {path}"
    syms = [str(i.get("symbol")).strip().upper() for i in intents
            if isinstance(i, Mapping) and i.get("symbol") and str(i.get("symbol")).strip()]
    return list(dict.fromkeys(syms)), None


def _default_queue_path() -> Path:
    from settings import settings as _settings
    return Path(_settings.OUTPUT_DIR) / "execution_queue.json"


def nothing_usable(report: Mapping[str, Any]) -> bool:
    """True when every leg of every symbol, and the macro leg, is unavailable
    (or skipped): the CLI then exits 2. One readable leg anywhere is a usable
    answer and exits 0, with the gaps stated in the JSON."""
    macro_status = (report.get("macro") or {}).get("status")
    if macro_status == "ok":
        return False
    for v in (report.get("symbols") or {}).values():
        for leg in ("earnings", "dividends"):
            st = (v.get(leg) or {}).get("status")
            if st is not None and st != "unavailable":
                return False
    return True


def _render_text(report: Mapping[str, Any]) -> str:
    w = report["window"]
    lines = [f"Catalyst calendar {w['from']} .. {w['to']} ({w['days']} days, US/Eastern)"]
    macro = report["macro"]
    if macro.get("status") != "ok":
        lines.append(f"  macro: {macro.get('status')} ({macro.get('reason', '')})")
    elif macro.get("partial"):
        lines.append(f"  macro: PARTIAL, {len(macro.get('unclassified') or [])} unclassified row(s); "
                     "no listed event is not an all-clear")
    for sym, v in report["symbols"].items():
        if "earnings" not in v:
            lines.append(f"{sym}: unavailable ({v.get('reason')})")
            continue
        e, d = v["earnings"], v["dividends"]
        e_txt = e.get("date") or "-"
        lines.append(f"{sym}: earnings {e.get('status')} {e_txt}"
                     + (f" [{e.get('reason')}]" if e.get("status") == "unavailable" else "")
                     + (f"  RH cross-check: {e['cross_check']['verdict']}" if e.get("cross_check") else "")
                     + f"; dividends {d.get('status')}" + (f" [{d.get('reason')}]" if d.get("reason") else ""))
        for ev in v["events"]:
            label = ev.get("event") or ev["type"]
            lines.append(f"    {ev['date']}  {label}  ({ev['source']}, as of {ev['as_of']})")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Merged next-N-days catalyst calendar (earnings, dividends, macro).")
    ap.add_argument("--symbols", help="comma-separated symbols (default: the execution queue's symbols)")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"window length in days (default {DEFAULT_DAYS})")
    ap.add_argument("--rh-earnings", help='saved Robinhood earnings.json ({"SYM": "YYYY-MM-DD" | null}) to cross-check')
    ap.add_argument("--macro-countries", default=",".join(DEFAULT_MACRO_COUNTRIES),
                    help='comma-separated country codes for macro events, or "ALL" (default US)')
    ap.add_argument("--no-macro", action="store_true", help="skip the economic-calendar call")
    ap.add_argument("--queue", help="queue path when --symbols is omitted (default $OUTPUT_DIR/execution_queue.json)")
    ap.add_argument("--json", action="store_true", help="emit JSON (default: text)")
    args = ap.parse_args(argv)

    if args.days < 0:
        print(json.dumps({"error": "--days must be >= 0"}))
        return 2
    if args.symbols:
        symbols = [s for s in args.symbols.split(",") if s.strip()]
        symbols_source = "argument"
    else:
        qpath = Path(args.queue) if args.queue else _default_queue_path()
        symbols, err = symbols_from_queue(qpath)
        symbols_source = f"queue:{qpath}"
        if err:
            print(json.dumps({"error": err}))
            return 2
    if not symbols:
        print(json.dumps({"error": "no symbols (pass --symbols or queue some intents)"}))
        return 2

    rh_map, rh_err = (None, None)
    if args.rh_earnings:
        rh_map, rh_err = load_rh_earnings(args.rh_earnings)
    countries_arg = (args.macro_countries or "").strip()
    countries = None if countries_arg.upper() == "ALL" else [c for c in countries_arg.split(",") if c.strip()]

    report = build_catalyst_calendar(
        symbols, days=args.days, rh_earnings=rh_map, rh_earnings_error=rh_err,
        macro_countries=countries, include_macro=not args.no_macro)
    report["symbols_source"] = symbols_source
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else _render_text(report))
    return 2 if nothing_usable(report) else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
