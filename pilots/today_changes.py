"""Read helper for ``GET /today/changes`` (C-3): "what changed since I last looked".

One merged, newest-first feed of events the platform's recent backend work
produces, each from its own independent source:

* ``corporate_actions`` -- applied splits/dividends (``applied_at >= since``)
  and the attention rows (skipped effects, unmatched closes), via
  ``pilots.paper_corporate_actions_view``;
* ``partial_fills`` -- ONE read-only query over ``paper_orders`` with
  ``status='partially_filled'`` and ``timestamp >= since``, every strategy
  (sleeve fills included, ``strategy_id`` shown);
* ``stuck_exits`` -- ``paper_stuck_exits`` from ``OUTPUT_DIR/state_snapshot.json``;
* ``rule_adoptions`` -- ``pilots.rule_study_lab.compute_promotions`` rows with
  status ``applied`` / ``rolled_back`` and ``status_since >= since``;
* ``agentic`` -- ``shared.agentic_approvals.build_approvals_view``: the last
  cycle when ``finished_at >= since``, the burn-in review when it has unmet
  criteria or safety failures.

Graduated degrade (CONSTRAINT #6): every source runs in its own try/except and
is reported in ``sources{name: {ok, reason, count}}``; one failing source never
blanks the others. A missing value is ``null`` (CONSTRAINT #4), never a default.

``ts: null`` rows sort last. Every current-state row (corporate_action_attention,
stuck_exit, the agentic burn-in review) is ``standing: true`` whether or not it has
a ts: it is current state, not news since ``since``.
``limit`` applies to info events only; every attention event is kept and
``truncated_info`` counts the info events the limit dropped.
``needs_attention_count`` counts every attention event, standing or not.
``since`` defaults to now-24h and is clamped to ``>= now-7d``; an unparseable
value falls back to the default and says so in ``notes``.

Every project import is lazy, inside a function.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_WINDOW = timedelta(hours=24)
MAX_WINDOW = timedelta(days=7)
MAX_LIMIT = 200
_PARTIAL_FILL_ROW_CAP = 200

_LINK_CORPORATE_ACTIONS = "/paper-broker?view=corporate-actions"
_LINK_PAPER_BROKER = "/paper-broker"
_LINK_RULE_TESTS = "/strategies/rule-tests"

Event = Dict[str, Any]


def _parse_ts(value: Any) -> Optional[datetime]:
    """Aware-UTC datetime from an ISO string / datetime; naive means UTC. None
    when absent or unparseable."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, datetime):
            dt = value
        else:
            text = str(value).strip()
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def _num(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _fmt(value: Any) -> str:
    f = _num(value)
    return "?" if f is None else f"{f:g}"


def _event(ts: Optional[datetime], kind: str, severity: str, title: str, *, detail: Optional[str] = None,
           symbol: Optional[str] = None, strategy_id: Optional[str] = None,
           link: Optional[str] = None, standing: Optional[bool] = None) -> Event:
    # ``standing`` marks current state (not news since ``since``); default: no timestamp.
    return {"ts": _iso(ts), "kind": kind, "severity": severity,
            "standing": (ts is None) if standing is None else bool(standing),
            "title": title, "detail": detail, "symbol": symbol, "strategy_id": strategy_id,
            "link": link}


# ---------------------------------------------------------------------------
# Sources: each returns (events, reason). A raised exception is caught by the
# caller and reported as ``ok: false``.
# ---------------------------------------------------------------------------

def _split_detail(a: Dict[str, Any]) -> str:
    if a.get("action_type") == "split":
        num, den = _num(a.get("numerator")), _num(a.get("denominator"))
        what = f"{_fmt(num)}-for-{_fmt(den)} split" if num is not None and den is not None else "split"
    else:
        amt = _num(a.get("amount_per_share"))
        what = f"${amt:g}/share dividend" if amt is not None else "dividend"
    return (f"{what}, ex-date {a.get('ex_date')}: {a.get('positions_applied')} position(s) applied, "
            f"{a.get('positions_skipped')} skipped")


def _src_corporate_actions(since: datetime) -> Tuple[List[Event], Optional[str]]:
    from pilots.paper_corporate_actions_view import get_corporate_actions_view

    view = get_corporate_actions_view(limit=100)
    if not view.get("available"):
        raise RuntimeError(view.get("reason") or "corporate actions unavailable")
    applied_at: Dict[Tuple[Any, Any, Any], Optional[datetime]] = {}
    events: List[Event] = []
    for a in view.get("actions") or []:
        ts = _parse_ts(a.get("applied_at"))
        applied_at[(a.get("symbol"), a.get("ex_date"), a.get("action_type"))] = ts
        if ts is not None and ts >= since:
            events.append(_event(ts, "corporate_action", "info",
                                 f"{a.get('symbol')} {a.get('action_type')} applied",
                                 detail=_split_detail(a), symbol=a.get("symbol"),
                                 link=_LINK_CORPORATE_ACTIONS))
    for r in view.get("attention") or []:
        ts = applied_at.get((r.get("symbol"), r.get("ex_date"), r.get("action_type")))
        left = "left unapplied" if r.get("status") == "skipped" else f"status {r.get('status')}"
        events.append(_event(ts, "corporate_action_attention", "attention",
                             f"{r.get('symbol')} {r.get('action_type')} flagged for review",
                             detail=f"{r.get('reason')} — {left}", symbol=r.get("symbol"),
                             strategy_id=r.get("strategy_id"), link=_LINK_CORPORATE_ACTIONS,
                             standing=True))
    return events, None


def _src_partial_fills(since: datetime) -> Tuple[List[Event], Optional[str]]:
    """Partially filled paper orders since ``since``. Reads the MAIN paper
    ledger only: the lab and shadow ledgers, and the paper-sleeves ledger
    (where the paper sleeves trade from PAPER_SLEEVES_LEDGER_SWITCH_DATE;
    their legacy exits on main are still listed), are not included
    (disclosed; the Paper Broker screen's sleeves view is PR 3 of the switch)."""
    from sqlalchemy import func, inspect

    from data.paper_account_store import PaperOrder, session_scope
    from pilots.paper_broker import _read_store

    store = _read_store("main")
    if not inspect(store.engine).has_table("paper_orders"):
        raise RuntimeError("the paper_orders table does not exist yet")
    since_naive = since.astimezone(timezone.utc).replace(tzinfo=None)
    with session_scope(store.Session) as session:
        rows = (session.query(PaperOrder)
                .filter(func.lower(PaperOrder.status) == "partially_filled",
                        PaperOrder.timestamp >= since_naive)
                .order_by(PaperOrder.timestamp.desc())
                .limit(_PARTIAL_FILL_ROW_CAP).all())
        raw = [(r.symbol, r.side, r.qty, r.filled_qty, r.strategy_id, r.timestamp) for r in rows]
    events = []
    for symbol, side, qty, filled, strategy_id, timestamp in raw:
        ts = _parse_ts(timestamp)
        events.append(_event(ts, "partial_fill", "info",
                             f"{symbol} {str(side).lower()} partially filled",
                             detail=f"{_fmt(filled)} of {_fmt(qty)} shares filled (participation cap)",
                             symbol=symbol, strategy_id=strategy_id, link=_LINK_PAPER_BROKER))
    return events, None


def _snapshot_path() -> Path:
    from settings import settings

    return Path(settings.OUTPUT_DIR) / "state_snapshot.json"


def _src_stuck_exits(since: datetime) -> Tuple[List[Event], Optional[str]]:
    path = _snapshot_path()
    if not path.exists():
        raise RuntimeError("state_snapshot.json not found")
    try:
        snap = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"state_snapshot.json unreadable ({type(exc).__name__})") from exc
    if not isinstance(snap, dict):
        raise RuntimeError("state_snapshot.json is not a JSON object")
    stuck = snap.get("paper_stuck_exits")
    if stuck is None:
        raise RuntimeError("the snapshot has no paper_stuck_exits (not measured in that cycle)")
    if not isinstance(stuck, list):
        raise RuntimeError("paper_stuck_exits is not a list")
    events = []
    for s in stuck:
        if not isinstance(s, dict):
            continue
        age = _num(s.get("quote_age_seconds"))
        bits = [f"{_fmt(s.get('reject_count'))} stale-quote reject(s) as of the last snapshot"]
        bits.append(f"last quote {age:g}s old" if age is not None else "quote age unknown")
        if s.get("reason"):
            bits.append(str(s.get("reason")))
        events.append(_event(_parse_ts(s.get("last_rejected_at")), "stuck_exit", "attention",
                             f"{s.get('symbol')} exit stuck", detail="; ".join(bits),
                             symbol=s.get("symbol"), strategy_id="main_pipeline",
                             link=_LINK_PAPER_BROKER, standing=True))
    return events, None


def _src_rule_adoptions(since: datetime) -> Tuple[List[Event], Optional[str]]:
    from pilots.rule_study_lab import compute_promotions

    payload = compute_promotions(limit=100)
    rows = payload.get("rows") or []
    if payload.get("error") and not rows:
        raise RuntimeError(str(payload["error"]))
    events = []
    for r in rows:
        status = r.get("status")
        if status not in ("applied", "rolled_back"):
            continue
        ts = _parse_ts(r.get("status_since"))
        if ts is None or ts < since:
            continue
        adopted = status == "applied"
        events.append(_event(
            ts, "rule_adoption" if adopted else "rule_rollback", "info",
            f"{r.get('study_id')} {r.get('arm')} {'adopted' if adopted else 'rolled back'}",
            detail=f"{r.get('key')}: {r.get('value_before')} → {r.get('value_after')}"
                   + (f" ({r.get('reason')})" if r.get("reason") else ""),
            link=_LINK_RULE_TESTS))
    return events, None


def _src_agentic(since: datetime) -> Tuple[List[Event], Optional[str]]:
    from shared.agentic_approvals import build_approvals_view

    view = build_approvals_view()
    events: List[Event] = []
    cyc = view.get("last_cycle")
    if isinstance(cyc, dict):
        ts = _parse_ts(cyc.get("finished_at"))
        if ts is not None and ts >= since:
            detail = f"status {cyc.get('status')}"
            if cyc.get("failed_stage"):
                detail += f", failed at {cyc.get('failed_stage')}"
            if cyc.get("reason"):
                detail += f": {cyc.get('reason')}"
            events.append(_event(ts, "agentic_cycle", "info", "Agentic cycle finished", detail=detail,
                                 link="/agentic"))
    burn = view.get("burnin")
    if isinstance(burn, dict) and (burn.get("unmet") or burn.get("safety_failures")):
        parts = []
        if burn.get("safety_failures"):
            parts.append("safety failures: " + ", ".join(map(str, burn["safety_failures"])))
        if burn.get("unmet"):
            parts.append("unmet: " + ", ".join(map(str, burn["unmet"])))
        events.append(_event(None, "agentic_review", "attention", "Agentic burn-in review not clear",
                             detail="; ".join(parts), link="/agentic",
                             standing=True))
    reason = None if (isinstance(cyc, dict) or isinstance(burn, dict)) else "no agentic cycle or review recorded"
    return events, reason


_SOURCES: Tuple[Tuple[str, Callable[[datetime], Tuple[List[Event], Optional[str]]]], ...] = (
    ("corporate_actions", _src_corporate_actions),
    ("partial_fills", _src_partial_fills),
    ("stuck_exits", _src_stuck_exits),
    ("rule_adoptions", _src_rule_adoptions),
    ("agentic", _src_agentic),
)


# sources that can emit ``attention`` events: if one failed, the attention count is a lower bound
_ATTENTION_SOURCES: Tuple[str, ...] = ("corporate_actions", "stuck_exits", "agentic")


def _resolve_since(since: Any, now: datetime, notes: List[str]) -> datetime:
    default = now - DEFAULT_WINDOW
    if since is None or since == "":
        return default
    parsed = _parse_ts(since)
    if parsed is None:
        notes.append(f"since {str(since)[:40]!r} is not an ISO-8601 timestamp; used the default 24 hours.")
        return default
    floor = now - MAX_WINDOW
    if parsed < floor:
        notes.append("since is older than 7 days; clamped to 7 days.")
        return floor
    if parsed > now:
        notes.append("since is in the future; clamped to now.")
        return now
    return parsed


def _sort_key(e: Event) -> Tuple[int, float]:
    ts = _parse_ts(e.get("ts"))
    return (1, 0.0) if ts is None else (0, -ts.timestamp())


def get_today_changes(since: Any = None, limit: int = 50, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The change feed. Never raises."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    notes: List[str] = []
    try:
        limit = max(1, min(int(limit), MAX_LIMIT))
    except (TypeError, ValueError):
        limit = 50
        notes.append("limit is not an integer; used 50.")
    try:
        since_dt = _resolve_since(since, now, notes)
    except Exception:  # noqa: BLE001
        since_dt = now - DEFAULT_WINDOW
        notes.append("since could not be read; used the default 24 hours.")

    events: List[Event] = []
    sources: Dict[str, Dict[str, Any]] = {}
    for name, fn in _SOURCES:
        try:
            got, reason = fn(since_dt)
            events.extend(got)
            sources[name] = {"ok": True, "reason": reason, "count": len(got)}
        except Exception as exc:  # noqa: BLE001 -- one source never blanks the rest
            logger.warning("today/changes: source %s failed: %s", name, exc)
            sources[name] = {"ok": False, "reason": f"{type(exc).__name__}: {exc}", "count": None}
    events.sort(key=_sort_key)
    attention_complete = all(sources.get(n, {}).get("ok") is True for n in _ATTENTION_SOURCES)
    attention = [e for e in events if e["severity"] == "attention"]
    info = [e for e in events if e["severity"] != "attention"]
    kept_info = info[:limit]
    kept = set(map(id, attention)) | set(map(id, kept_info))
    return {
        "generated_at": now.isoformat(),
        "since": since_dt.isoformat(),
        "needs_attention_count": len(attention),
        "attention_complete": attention_complete,
        "truncated_info": len(info) - len(kept_info),
        "events": [e for e in events if id(e) in kept],
        "sources": sources,
        "notes": notes,
    }
