"""The paper lab's safety stops (C1 PR 2): evaluated nightly, never a verdict.

``docs/experiments/lab_README.md``, "Safety stops (any time, never a verdict)":
"A sleeve pauses, keeps its record and alerts the operator if: its drawdown from
peak passes 25%, or its drawdown is more than 15 points worse than its control's,
or its tracking error against its replay twin passes 5% annualized over any 20
trading days (a sign of a bug, not bad luck)."

How each is read (plan ``.claude/lab_sleeves_c1_implementation_plan.md``
section 4; operator answers of 2026-11-27, recorded by #1533)
-------------------------------------------------------------------------
Inputs are the nightly builder's append-only rows in the lab database
(``execution/lab_sleeve_store.py``): the live NAV ``N_t`` at each session's
official close (``lab_sleeve_marks``) and the replay twin's net daily return
(``lab_replay_days``). Every measure starts at the sleeve's ``since`` day: its
first fill, or the session it was last un-paused (the stops re-arm there).

1. **Drawdown:** ``DD_t = N_t / max(N_s, since <= s <= t) - 1`` on the latest
   marked session. Stops when ``DD_t < -0.25``. Exactly -25% does not stop
   ("passes 25%").
2. **Worse than its control** (treatment arms only; a control has no control):
   ``DD_t(arm) - DD_t(primary control)``, both current drawdowns on the same
   session t (operator answer 8), each from the arm's ``since``. Stops when below
   -0.15; exactly 15 points does not.
3. **Tracking error:** ``e_t = r_t - replay_t`` with ``r_t = N_t / N_{t-1} - 1``
   over the replay's sessions. The window is the last 20 consecutive replay
   sessions ending on the evaluated session, strictly after the first fill (the
   reads start "the session after" the fill) and on or after ``since``; every one
   must have ``e_t`` (a missing mark is a gap, so the window is not measured
   until 20 clean sessions pass). ``TE = std(e, ddof=1) * sqrt(252)``; a std below
   1e-12 is 0. Stops when ``TE > 0.05``; exactly 5% does not.

A measure with too few days is "not measured", which is not a stop. Every
comparison has a 1e-12 rounding guard, so float noise exactly at a threshold
never trips it. The thresholds are pre-registered values, not settings:
changing one needs a dated note in lab_README.md first.

What a pause is (operator answer 5, 2026-11-27)
-----------------------------------------------
Hold the positions, stop every order, keep marking. A pause is one append-only
row in ``lab_sleeve_pauses`` with one high-priority push. Only the operator
un-pauses (``scripts/lab_sleeves.py --unpause``), which fills that row's
``unpaused_*`` fields; the stops re-arm from the un-pause day, and the sleeve
trades again at its next scheduled rebalance (a target whose signal day is on or
after the un-pause), never at once. A pause changes no read, eligibility or
adoption.

The flag PR 3's step reads
--------------------------
:func:`trading_status` says whether a sleeve may place orders: not paused, and
the stops were evaluated for the last finished session with that session's mark
present (``lab_stop_evaluations.current``). Before a sleeve's first fill there is
nothing to evaluate. Any read failure says no (fail closed, CONSTRAINT #6).

No network, no order, no real money. Every function returns an honest result
instead of raising.
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger("lab_safety_stops")

_ET = ZoneInfo("America/New_York")

#: lab_README "Safety stops": pre-registered, not tunable.
DRAWDOWN_STOP: float = -0.25
WORSE_THAN_CONTROL_POINTS: float = 0.15
TRACKING_ERROR_STOP: float = 0.05
TRACKING_ERROR_WINDOW: int = 20
TRADING_DAYS_PER_YEAR: float = 252.0
#: Rounding guard at each threshold, and the degenerate-std floor (CLAUDE.md).
_TOL: float = 1e-12
_DEGENERATE_STD: float = 1e-12

STOP_DRAWDOWN = "drawdown"
STOP_WORSE_THAN_CONTROL = "worse_than_control"
STOP_TRACKING_ERROR = "tracking_error"
STOP_ORDER = (STOP_DRAWDOWN, STOP_WORSE_THAN_CONTROL, STOP_TRACKING_ERROR)


@dataclass
class StopResult:
    stop: str
    measured: bool
    triggered: bool = False
    value: Optional[float] = None
    threshold: float = 0.0
    window_start: Optional[str] = None
    window_end: Optional[str] = None
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Pure formulas
# ---------------------------------------------------------------------------

Series = Sequence[Tuple[str, float]]  # (ISO session date, value), any order


def _clean(rows: Series, since: Optional[str] = None) -> List[Tuple[str, float]]:
    out = []
    for d, v in rows:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f) and (since is None or str(d) >= since):
            out.append((str(d), f))
    return sorted(out)


def current_drawdown(navs: Series, *, since: Optional[str] = None,
                     on: Optional[str] = None) -> Optional[float]:
    """``N_t / running max - 1`` on session ``on`` (default: the latest mark),
    over the marks from ``since``. None when there is no positive mark on ``on``."""
    rows = _clean(navs, since)
    if on is not None:
        rows = [(d, v) for d, v in rows if d <= on]
        if not rows or rows[-1][0] != on:
            return None
    if not rows:
        return None
    peak = max(v for _, v in rows)
    last = rows[-1][1]
    if not (peak > 0):
        return None
    return last / peak - 1.0


def check_drawdown(navs: Series, *, since: Optional[str], on: str) -> StopResult:
    r = StopResult(STOP_DRAWDOWN, False, threshold=DRAWDOWN_STOP)
    dd = current_drawdown(navs, since=since, on=on)
    rows = _clean(navs, since)
    if dd is None:
        r.reason = f"not measured: no mark for {on} since {since}"
        return r
    r.measured, r.value = True, dd
    r.window_start, r.window_end = rows[0][0], on
    r.triggered = dd < DRAWDOWN_STOP - _TOL
    r.reason = (f"drawdown {dd:.2%} {'passes' if r.triggered else 'within'} the 25% stop")
    return r


def check_worse_than_control(navs: Series, control_navs: Series, *, since: Optional[str],
                             on: str) -> StopResult:
    r = StopResult(STOP_WORSE_THAN_CONTROL, False, threshold=-WORSE_THAN_CONTROL_POINTS)
    a = current_drawdown(navs, since=since, on=on)
    c = current_drawdown(control_navs, since=since, on=on)
    if a is None or c is None:
        r.reason = (f"not measured: {'the arm' if a is None else 'its control'} has no mark for {on}"
                    f" since {since}")
        return r
    diff = a - c
    r.measured, r.value = True, diff
    r.window_start, r.window_end = since, on
    r.triggered = diff < -WORSE_THAN_CONTROL_POINTS - _TOL
    r.reason = (f"drawdown {a:.2%} vs its control's {c:.2%}: {diff * 100:+.2f} points "
                f"({'more than' if r.triggered else 'within'} 15 points worse)")
    return r


def check_tracking_error(navs: Series, replay: Series, *, since: Optional[str], first_fill: str,
                         on: str) -> StopResult:
    r = StopResult(STOP_TRACKING_ERROR, False, threshold=TRACKING_ERROR_STOP)
    nav = dict(_clean(navs))
    rep = _clean(replay)
    days = [d for d, _ in rep if d <= on]
    rep_by = dict(rep)
    if not days or days[-1] != on:
        r.reason = f"not measured: no replay day for {on}"
        return r
    lo = max(first_fill, since or first_fill)
    window = [d for d in days if d > first_fill and d >= lo][-TRACKING_ERROR_WINDOW:]
    if len(window) < TRACKING_ERROR_WINDOW:
        r.reason = (f"not measured: {len(window)} of {TRACKING_ERROR_WINDOW} sessions after the first fill "
                    f"({first_fill}) and since {lo}")
        return r
    errs = []
    for d in window:
        i = days.index(d)
        prev = days[i - 1] if i > 0 else None
        if prev is None or d not in nav or prev not in nav or not nav[prev] > 0:
            r.reason = f"not measured: no live return for {d} (a mark is missing); the window needs 20 clean sessions"
            return r
        errs.append((nav[d] / nav[prev] - 1.0) - rep_by[d])
    n = len(errs)
    mean = sum(errs) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in errs) / (n - 1))
    if sd < _DEGENERATE_STD:
        sd = 0.0
    te = sd * math.sqrt(TRADING_DAYS_PER_YEAR)
    r.measured, r.value = True, te
    r.window_start, r.window_end = window[0], window[-1]
    r.triggered = te > TRACKING_ERROR_STOP + _TOL
    r.reason = f"tracking error {te:.2%} annualized over 20 sessions ({'passes' if r.triggered else 'within'} 5%)"
    return r


def evaluate(navs: Series, replay: Series, *, on: str, first_fill: str, since: Optional[str] = None,
             control_navs: Optional[Series] = None) -> List[StopResult]:
    """All three stops for one sleeve on session ``on`` (pure). ``control_navs``
    None = the sleeve is a control: the second stop does not apply."""
    since = since or first_fill
    out = [check_drawdown(navs, since=since, on=on)]
    if control_navs is not None:
        out.append(check_worse_than_control(navs, control_navs, since=since, on=on))
    else:
        out.append(StopResult(STOP_WORSE_THAN_CONTROL, False, threshold=-WORSE_THAN_CONTROL_POINTS,
                              reason="not applicable: a control has no control"))
    out.append(check_tracking_error(navs, replay, since=since, first_fill=first_fill, on=on))
    return out


# ---------------------------------------------------------------------------
# The pause table and the evaluation log (lab DB only)
# ---------------------------------------------------------------------------

def _store(readonly: bool) -> Any:
    from execution import paper_lab_ledger

    return paper_lab_ledger.open_lab_store(readonly=readonly)


def _release(store: Any) -> None:
    try:
        store.release()
    except Exception as exc:  # noqa: BLE001
        logger.debug("lab safety stops: release failed: %s", exc)


def _lab_db_absent() -> bool:
    """True when the lab ledger is configured but its database file does not
    exist yet: nothing was ever recorded, which is an honest empty, not a
    read failure."""
    from execution import paper_lab_ledger

    url, _why = paper_lab_ledger.lab_ledger_url()
    return url is not None and not paper_lab_ledger._lab_database_exists(url)


def et_date(ts: Optional[datetime]) -> Optional[str]:
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(_ET).date().isoformat()


def read_pauses(sleeve_ids: Optional[Sequence[str]] = None, *, store: Any = None) -> Optional[List[Dict[str, Any]]]:
    """Every pause row (oldest first), or None when the table cannot be read.
    ``[]`` when the lab DB or the table does not exist yet (no pause ever)."""
    from execution import lab_sleeve_store as lss

    own = store is None
    store = store if store is not None else _store(readonly=True)
    if store is None:
        return [] if _lab_db_absent() else None
    try:
        from sqlalchemy import inspect, select

        t = lss.table("pauses")
        if not inspect(store.engine).has_table(t.name):
            return []
        q = select(t).order_by(t.c.id)
        if sleeve_ids is not None:
            q = q.where(t.c.sleeve_id.in_([str(s) for s in sleeve_ids]))
        with store.engine.connect() as conn:
            return [dict(r) for r in conn.execute(q).mappings().all()]
    except Exception as exc:  # noqa: BLE001 -- unreadable = unknown (callers fail closed)
        logger.warning("lab safety stops: pauses unreadable: %s", exc)
        return None
    finally:
        if own:
            _release(store)


def open_pause(rows: Sequence[Mapping[str, Any]], sleeve_id: str) -> Optional[Mapping[str, Any]]:
    for r in reversed(list(rows)):
        if r.get("sleeve_id") == sleeve_id and r.get("unpaused_at") is None:
            return r
    return None


def rearm_since(rows: Sequence[Mapping[str, Any]], sleeve_id: str) -> Optional[str]:
    """The ET date of the sleeve's latest un-pause, or None."""
    days = [et_date(r.get("unpaused_at")) for r in rows
            if r.get("sleeve_id") == sleeve_id and r.get("unpaused_at") is not None]
    days = [d for d in days if d]
    return max(days) if days else None


def insert_pause(sleeve_id: str, result: StopResult, *, session_date: str, evidence: Mapping[str, Any],
                 now: Optional[datetime] = None, store: Any = None) -> Optional[int]:
    """Insert one pause row unless the sleeve already has an open pause (checked
    in the same transaction). Returns the new id, 0 when already paused, or None
    when it could not be written (logged)."""
    from execution import lab_sleeve_ids
    from execution import lab_sleeve_store as lss

    if not lab_sleeve_ids.is_lab_strategy(sleeve_id):
        raise ValueError(f"not a lab sleeve id: {sleeve_id!r}")
    own = store is None
    store = store if store is not None else _store(readonly=False)
    if store is None:
        return None
    try:
        from sqlalchemy import select

        t = lss.table("pauses")
        lss.ensure_tables(store.engine)
        when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
        with store.engine.begin() as conn:
            existing = conn.execute(select(t.c.id).where(t.c.sleeve_id == sleeve_id,
                                                         t.c.unpaused_at.is_(None))).first()
            if existing is not None:
                return 0
            res = conn.execute(t.insert().values(
                sleeve_id=sleeve_id, stop=result.stop, session_date=session_date,
                value=result.value if result.value is not None and math.isfinite(result.value) else None,
                threshold=result.threshold, window_start=result.window_start, window_end=result.window_end,
                evidence=json.dumps(dict(evidence), sort_keys=True, default=str, allow_nan=False),
                paused_at=when))
            return int(res.inserted_primary_key[0])
    except Exception as exc:  # noqa: BLE001
        logger.warning("lab safety stops: pause not written for %s: %s", sleeve_id, exc)
        return None
    finally:
        if own:
            _release(store)


def unpause(sleeve_id: str, *, actor: str, reason: str, now: Optional[datetime] = None,
            store: Any = None) -> Dict[str, Any]:
    """The operator's un-pause: fills the open pause row's ``unpaused_*``
    fields. Refused (nothing changed) without an actor, a reason or an open
    pause. Never raises."""
    from execution import lab_sleeve_store as lss

    actor, reason = str(actor or "").strip(), str(reason or "").strip()
    if not actor:
        return {"ok": False, "reason": "an actor (who is un-pausing) is required"}
    if not reason:
        return {"ok": False, "reason": "a reason is required"}
    own = store is None
    store = store if store is not None else _store(readonly=False)
    if store is None:
        return {"ok": False, "reason": "lab ledger unavailable"}
    try:
        from sqlalchemy import inspect, select

        t = lss.table("pauses")
        if not inspect(store.engine).has_table(t.name):
            return {"ok": False, "reason": f"{sleeve_id} has no open pause"}
        when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
        with store.engine.begin() as conn:
            row = conn.execute(select(t.c.id, t.c.stop, t.c.session_date)
                               .where(t.c.sleeve_id == sleeve_id, t.c.unpaused_at.is_(None))
                               .order_by(t.c.id.desc())).first()
            if row is None:
                return {"ok": False, "reason": f"{sleeve_id} has no open pause"}
            conn.execute(t.update().where(t.c.id == row[0]).values(
                unpaused_at=when, unpaused_by=actor[:100], unpause_reason=reason))
        return {"ok": True, "id": int(row[0]), "stop": row[1], "paused_session": row[2],
                "rearmed_from": et_date(when),
                "reason": ("un-paused; the stops re-arm from today and the sleeve trades again at its next "
                           "scheduled rebalance")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    finally:
        if own:
            _release(store)


def record_evaluation(sleeve_id: str, session_date: str, results: Sequence[StopResult], *, current: bool,
                      paused: bool, now: Optional[datetime] = None, store: Any = None) -> Optional[bool]:
    """Append one evaluation row, unless a current one for that session exists.
    True written, False skipped, None failed (logged)."""
    from execution import lab_sleeve_store as lss

    own = store is None
    store = store if store is not None else _store(readonly=False)
    if store is None:
        return None
    try:
        from sqlalchemy import select

        t = lss.table("evaluations")
        lss.ensure_tables(store.engine)
        when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
        with store.engine.begin() as conn:
            have = conn.execute(select(t.c.id).where(t.c.sleeve_id == sleeve_id, t.c.session_date == session_date,
                                                     t.c.current.is_(True))).first()
            if have is not None:
                return False
            conn.execute(t.insert().values(
                sleeve_id=sleeve_id, session_date=session_date, current=bool(current), paused=bool(paused),
                results=json.dumps([r.to_dict() for r in results], sort_keys=True, default=str),
                evaluated_at=when))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("lab safety stops: evaluation not written for %s: %s", sleeve_id, exc)
        return None
    finally:
        if own:
            _release(store)


def read_evaluations(sleeve_ids: Sequence[str], *, store: Any = None) -> Optional[List[Dict[str, Any]]]:
    from execution import lab_sleeve_store as lss

    own = store is None
    store = store if store is not None else _store(readonly=True)
    if store is None:
        return [] if _lab_db_absent() else None
    try:
        from sqlalchemy import inspect, select

        t = lss.table("evaluations")
        if not inspect(store.engine).has_table(t.name):
            return []
        with store.engine.connect() as conn:
            rows = conn.execute(select(t).where(t.c.sleeve_id.in_([str(s) for s in sleeve_ids]))
                                .order_by(t.c.id)).mappings().all()
        return [dict(r) for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning("lab safety stops: evaluations unreadable: %s", exc)
        return None
    finally:
        if own:
            _release(store)


@dataclass
class TradingStatus:
    ok: bool
    reason: str
    pause: Optional[Dict[str, Any]] = field(default=None)


def trading_status(sleeve_id: str, *, last_session: date, first_fill: Optional[date],
                   signal_day: Optional[date] = None) -> TradingStatus:
    """Whether the sleeve may place orders now (PR 3's step reads this).

    No when: the pause table cannot be read; the sleeve has an open pause; the
    stops were not evaluated (with that session's mark present) for
    ``last_session`` although the sleeve had filled by then; or, after an
    un-pause, ``signal_day`` (the signal day of the target about to be traded)
    is before the un-pause day ("resumes at its next scheduled rebalance")."""
    pauses = read_pauses([sleeve_id])
    if pauses is None:
        return TradingStatus(False, "the pause table cannot be read (fail closed)")
    p = open_pause(pauses, sleeve_id)
    if p is not None:
        return TradingStatus(False, f"paused by the {p.get('stop')} stop on {p.get('session_date')}; "
                                    "only the operator un-pauses (scripts/lab_sleeves.py --unpause)", dict(p))
    rearm = rearm_since(pauses, sleeve_id)
    if rearm is not None and signal_day is not None and signal_day.isoformat() < rearm:
        return TradingStatus(False, f"un-paused on {rearm}: it resumes at its next scheduled rebalance, not "
                                    f"at the target signalled {signal_day}")
    if first_fill is None or first_fill > last_session:
        return TradingStatus(True, "no fill before the last session: nothing to evaluate yet")
    ev = read_evaluations([sleeve_id])
    if ev is None:
        return TradingStatus(False, "the stop evaluations cannot be read (fail closed)")
    day = last_session.isoformat()
    if not any(r.get("session_date") == day and r.get("current") for r in ev):
        return TradingStatus(False, f"the safety stops were not evaluated for {day} with its mark (fail closed)")
    return TradingStatus(True, f"stops evaluated for {day}; not paused")
