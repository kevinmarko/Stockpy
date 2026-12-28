"""The 12-month edge read of each paper-lab group, study A1's read and study O1's read: compute each once, when due, and freeze it.

Runs in ``scripts/lab_scheduler.py``'s nightly pass (:func:`scheduler_stage`), after the fidelity reads. The rules are
``docs/experiments/lab_README.md``, ``a1_agent_picks.md`` and ``o1_options_shadow.md``; the math is
``validation/paper_edge_reads.py``.

**Blind before a read.** Until a read is due (its date, or its count of days or trades) no difference between arms is computed,
logged, written or pushed. A frozen read is written once to ``OUTPUT_DIR/lab_studies`` and never recomputed. An input that
cannot be used makes the read wait, with the reason.

Reads files and local databases only. No order, no network call, no setting; an ``adopt`` outcome is a proposal for the operator.

    python scripts/paper_study_reads.py      # print the frozen reads
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):  # run as a script: into .venv before anything that needs it is imported
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from scripts._bootstrap import bootstrap

    bootstrap()

from execution import lab_eligibility as le  # noqa: E402
from execution import lab_files  # noqa: E402
from scripts.lab_paper_read import (  # noqa: E402
    Unmeasurable, _strict_json, read_file as fidelity_file, restart_file, sessions_between)
from validation import paper_edge_reads as per  # noqa: E402

logger = logging.getLogger("paper_study_reads")

SCHEMA = "paper_study_read_v1"
A1_HEALTH_DAYS = 63
O1_PUT_TRADES = 24
O1_LAST_DATE = date(2029, 1, 31)


def edge_file(output_dir: Path, group: str, reading: int = 1) -> Path:
    suffix = "" if reading == 1 else f"_{reading}"
    return Path(output_dir) / le.STUDIES_DIRNAME / f"{group}_edge{suffix}.json"


def a1_file(output_dir: Path, look: int) -> Path:
    return Path(output_dir) / le.STUDIES_DIRNAME / f"a1_agent_picks_read_{look}.json"


def o1_file(output_dir: Path) -> Path:
    return Path(output_dir) / le.STUDIES_DIRNAME / "o1_options_shadow_read.json"


def add_years(d: date, n: int) -> date:
    try:
        return d.replace(year=d.year + n)
    except ValueError:  # 29 February
        return d.replace(year=d.year + n, day=28)


def edge_due(registered: date, start: Optional[date], origin: Optional[date], reading: int = 1) -> date:
    """The edge read's date: the registered one, moved by as much as a restart moved the fidelity window, plus a year for
    every earlier inconclusive reading. The scoreboard shows the same date."""
    shift = start - origin if start and origin else timedelta(0)
    return add_years(registered + shift, reading - 1)


def fidelity_state(output_dir: Path, group: str) -> Tuple[Optional[str], Optional[date], Optional[date]]:
    """``(state, window_start, first_window_start)``; state is "passed", "failed_twice" or None while not settled."""
    first = _strict_json(fidelity_file(output_dir, group))
    if first is None:
        return None, None, None
    origin = date.fromisoformat(first["window_start"])
    if first.get("passes") is True:
        return "passed", origin, origin
    second = _strict_json(fidelity_file(output_dir, group, 2))
    restart = _strict_json(restart_file(output_dir, group))
    if second is None or restart is None:
        return None, date.fromisoformat(restart["from"]) if restart else None, origin
    return ("passed" if second.get("passes") is True else "failed_twice"), date.fromisoformat(restart["from"]), origin


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def read_navs(ids: Sequence[str]) -> Dict[str, Dict[str, float]]:
    from execution import lab_sleeve_store

    out: Dict[str, Dict[str, float]] = {s: {} for s in ids}
    for m in lab_sleeve_store.read_marks(ids):
        out[m["sleeve_id"]][m["session_date"]] = m["nav"]
    return out


def read_disclosures(ids: Sequence[str], sessions: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """What is reported beside an edge read and decides nothing: paused sessions, Yahoo-priced fills, the closed trades with and
    without them, rejected sells. Called only once the read is due."""
    from sqlalchemy import select

    from data.paper_account_store import PaperOrder
    from execution import lab_safety_stops, paper_lab_ledger
    from execution.broker_base import OrderStatus
    from execution.fmp_paper_broker import YAHOO_FMP_UNAVAILABLE_SOURCE
    from execution.model_trade_policy import merge_round_trips

    pauses = lab_safety_stops.read_pauses(ids)
    store = paper_lab_ledger.open_lab_store(readonly=True)
    if pauses is None or store is None:
        raise Unmeasurable("the lab ledger is unavailable")
    try:
        with store.engine.connect() as conn:
            orders = conn.execute(select(PaperOrder.strategy_id, PaperOrder.symbol, PaperOrder.side, PaperOrder.filled_qty,
                                         PaperOrder.status, PaperOrder.timestamp, PaperOrder.fill_context_json)
                                  .where(PaperOrder.strategy_id.in_(ids))).all()
        closed = store.closed_trades_for_strategies(ids)
    except Exception as exc:  # noqa: BLE001 -- unreadable: wait, never freeze a partial report
        raise Unmeasurable(f"the lab ledger cannot be read ({type(exc).__name__})") from exc
    finally:
        store.release()

    pause_rows = [{"sleeve_id": r["sleeve_id"], "session_date": r["session_date"],
                   "unpaused": lab_safety_stops.et_date(r["unpaused_at"])} for r in pauses]
    first, last = sessions[0], sessions[-1]
    out: Dict[str, Dict[str, Any]] = {}
    for sid in ids:
        yahoo, rejected = [], 0
        for o in (o for o in orders if o.strategy_id == sid):
            day = lab_safety_stops.et_date(o.timestamp)
            if o.status == OrderStatus.REJECTED and str(o.side).lower() == "sell" and first <= day <= last:
                rejected += 1
            try:
                ctx = json.loads(o.fill_context_json) if o.fill_context_json else {}
            except (TypeError, ValueError):
                ctx = {}
            if o.filled_qty > 0 and isinstance(ctx, dict) and ctx.get("quote_source") == YAHOO_FMP_UNAVAILABLE_SOURCE:
                yahoo.append({"symbol": o.symbol, "ts": o.timestamp, "day": day})
        trades = [t for t in merge_round_trips([t for t in closed if t["strategy_id"] == sid])
                  if first <= lab_safety_stops.et_date(t["exit_ts"]) <= last]
        clean = [t for t in trades if not per.has_yahoo_leg(t, yahoo, timedelta(seconds=60))]
        in_window = [y["day"] for y in yahoo if first <= y["day"] <= last]
        out[sid] = {"paused_sessions": per.paused_sessions(pause_rows, sid, sessions), "yahoo_fills": len(in_window),
                    "yahoo_days": sorted(set(in_window)), "rejected_sells": rejected,
                    "closed_trades": per.closed_trade_summary(trades), "closed_trades_without_yahoo": per.closed_trade_summary(clean)}
    return out


class StudyReader:
    """One nightly look at every read that may be due."""

    def __init__(self, output_dir: Path, *, end: date, now_utc: datetime, is_trading_day: Optional[le.TradingDayFn] = None,
                 options_store: Optional[Callable[[], Any]] = None, agent_cash: Optional[Callable[[], Optional[float]]] = None) -> None:
        self.output_dir, self.end, self.now_utc = Path(output_dir), end, now_utc
        if is_trading_day is None:
            from shared.market_hours import is_nyse_trading_day as is_trading_day
        self.is_trading_day = is_trading_day
        self.options_store = options_store or _open_options_store
        self.agent_cash = agent_cash or _seeded_agent_cash
        self.events: List[le.Event] = []

    def emit(self, kind: str, subject: str, detail: str, path: Optional[Path] = None, *, push: bool = False) -> None:
        self.events.append(le.Event(kind, subject, detail, str(path) if path else None, push=push))

    def _push_once(self, name: str) -> bool:
        path = self.output_dir / le.SLEEVES_DIRNAME / ".pushed" / f"study_{name}"
        return lab_files.write_once(path, self.now_utc.isoformat() + "\n")

    def _waits(self, subject: str, detail: str) -> None:
        """A waiting line every night, pushed once per kind of reason."""
        kind = hashlib.sha256(re.sub(r"[\d.,%-]+", "#", detail).encode()).hexdigest()[:12]
        self.emit("read_waiting", subject, detail, push=self._push_once(f"waiting_{subject}_{kind}"))

    def _announce(self, key: str, subject: str, text: str, path: Path) -> None:
        """One push per frozen read, made from the file, so a crash before this point only delays it."""
        if self._push_once(f"announced_{key}"):
            self.emit("read_frozen", subject, text, path, push=True)

    def _freeze(self, path: Path, payload: Dict[str, Any]) -> None:
        payload = {"schema": SCHEMA, **payload, "frozen_at": self.now_utc.isoformat(), "pinned_end": self.end.isoformat()}
        if not lab_files.write_once_json(path, payload):
            raise Unmeasurable(f"{path.name} already exists")

    def run(self) -> List[le.Event]:
        jobs: List[Tuple[str, Callable[[], None]]] = []
        for group in le.LIVE_GROUPS:
            record, study = le.read_record(le.group_path(self.output_dir, group)), le.study_by_group(group)
            if study is not None and record and record.get("trades") is True:
                jobs.append((group, lambda g=group, s=study, r=record: self.edge(g, s, r)))
        jobs += [("a1_agent_picks", self.a1), ("o1_options_shadow", self.o1)]
        for subject, job in jobs:
            try:
                job()
            except Unmeasurable as exc:
                self._waits(subject, f"read waits: {exc}")
            except Exception as exc:  # noqa: BLE001 -- one study never stops the others; a bug is an error, not a wait
                logger.error("paper study read %s failed: %s", subject, exc, exc_info=True)
                self.emit("error", subject, f"study read: {type(exc).__name__}: {exc}", push=True)
        return self.events

    # -- the lab's 12-month edge read ------------------------------------------

    def edge(self, group: str, study: Any, record: Mapping[str, Any]) -> None:
        reading, last = 1, None
        while (saved := _strict_json(edge_file(self.output_dir, group, reading))) is not None:
            self._announce(f"edge_{group}_{reading}", group, _edge_text(saved), edge_file(self.output_dir, group, reading))
            reading, last = reading + 1, saved
        if last is not None and last.get("outcome") != per.INCONCLUSIVE:
            return
        registered = record.get("edge_read") or study.edge_read
        if not registered:
            raise Unmeasurable("the group trades but has no registered edge read date")
        registered = date.fromisoformat(str(registered))
        if self.end < registered:  # a restart only ever moves the read later
            return
        state, start, origin = fidelity_state(self.output_dir, group)
        if start is None or origin is None:
            raise Unmeasurable("the fidelity read is not settled yet")
        due = edge_due(registered, start, origin, reading)
        if self.end < due:
            return
        if state is None:
            raise Unmeasurable("the fidelity read is not settled yet")
        treatment = [a.arm for a in study.arms if a.role == "treatment"]
        control = study.primary_control
        if len(treatment) != 1 or not control:
            raise Unmeasurable("the group has no single treatment arm and control")
        ids = [f"lab/{group}/{treatment[0]}", control]

        navs = read_navs(ids)
        if state != "failed_twice" and not all(navs[i] for i in ids):
            raise Unmeasurable("the lab ledger returned no marks for a sleeve (unavailable or empty)")
        sessions = [d.isoformat() for d in sessions_between(start, self.end, self.is_trading_day)]
        every, _ = per.paired_returns(navs[ids[0]], navs[control], sessions)
        window_end = per.edge_window_end(list(every.index), max(d for d in sessions if d <= due.isoformat()))
        if window_end is None:
            if state != "failed_twice":
                raise Unmeasurable("the two sleeves have no marks reaching the due date")
            window_end = due.isoformat()
        sessions = [d for d in sessions if d <= window_end]
        d, spans = per.paired_returns(navs[ids[0]], navs[control], sessions)
        paper = per.edge_statistic(d) if len(d) >= per.EDGE_MIN_OBS else None
        if paper is None and state != "failed_twice":
            raise Unmeasurable(f"{len(d)} of the {per.EDGE_MIN_OBS} paper observations needed")

        from scripts import lab_guards

        report, why = lab_guards.read_frozen(self.output_dir, group)
        if report is None:
            raise Unmeasurable(f"the frozen backtest read is {why or 'missing'}")
        gate = le.arm_gate(report, treatment[0])
        backtest = per.backtest_condition(report)
        guard = lab_guards.guard_report(self.output_dir, family=lab_guards.family_of(group))["groups"][group]
        outcome, reasons = per.edge_decision(fidelity=state, paper=paper, gate=bool(gate["passes"]), backtest=backtest["passes"],
                                             holm=bool(guard["holm"].get("passes")), lottery=bool(guard["lottery"].get("passes")))
        if outcome != per.DROP and not guard["lottery"].get("measurable"):
            raise Unmeasurable(f"the lottery guard is unavailable ({guard['lottery'].get('reason')})")
        beside: Dict[str, Any] = {"sleeves": read_disclosures(ids, sessions)}
        if group == "l4_etf_trend":
            beside.update(self._l4_exploratory(ids[0], sessions))
        path = edge_file(self.output_dir, group, reading)
        payload = {"study": group, "read": "edge", "reading": reading, "due": due.isoformat(), "window_start": start.isoformat(), "window_end": window_end,
                   "treatment": ids[0], "control": control, "outcome": outcome, "reasons": reasons, "fidelity": state,
                   "paper": paper, "observations": int(len(d)), **spans, "gate": gate, "backtest": backtest,
                   "holm": guard["holm"], "lottery": guard["lottery"],
                   "beside": beside,
                   "inputs_sha256": {s: _digest({k: v for k, v in navs[s].items() if k <= window_end}) for s in ids},
                   "rules": "docs/experiments/lab_README.md, Two reads per group and the edge note of 2026-12-27"}
        self._freeze(path, payload)
        self._announce(f"edge_{group}_{reading}", group, _edge_text(payload), path)

    def _l4_exploratory(self, trend: str, sessions: Sequence[str]) -> Dict[str, Any]:
        """l4_etf_trend.md item 17's two items left for the edge read. Correlations and a pooled drawdown: no arm difference."""
        sleeves = list(le.trading_sleeves(self.output_dir))
        others = []
        for group in le.LIVE_GROUPS:
            study = le.study_by_group(group)
            if group != "l4_etf_trend" and study is not None:
                others += [f"lab/{group}/{a.arm}" for a in study.arms if a.role == "treatment"]
        navs = read_navs(sorted({*sleeves, trend}))
        mine = per.daily_returns(navs[trend], sessions)
        return {"trend_correlation": {s: per.correlation(mine, per.daily_returns(navs[s], sessions))
                                      for s in others if s in sleeves},
                "pooled_max_drawdown": per.pooled_max_drawdown(navs, sessions)}

    # -- study A1 ----------------------------------------------------------------

    def a1(self) -> None:
        from execution import agent_paper as ap

        saved = [_strict_json(a1_file(self.output_dir, look)) for look in (1, 2)]
        for look, rec in enumerate(saved, start=1):
            if rec is not None:
                self._announce(f"a1_{look}", "a1_agent_picks", _a1_text(rec), a1_file(self.output_dir, look))
        if saved[1] is not None or (saved[0] is not None and saved[0].get("final") is True):
            return
        look = 1 if saved[0] is None else 2
        marks = {day: m for day, m in ap.latest_marks(self.output_dir).items()
                 if ap.START_DATE.isoformat() <= day <= self.end.isoformat()}
        usable = sum(1 for m in marks.values() if ap.mark_gap(m) is None)
        if usable >= A1_HEALTH_DAYS and look == 1 and self._push_once("a1_health_check"):
            self.emit("read_health_check", "a1_agent_picks",
                      f"A1 has {usable} usable marks: run `python -m execution.agent_paper status` and check operations only "
                      "(decisions, missed days, rejects, fills, unpriced marks)", push=True)
        need = per.A1_LOOKS[look - 1]
        if usable < need:
            return
        cash = self.agent_cash()
        if cash is None:
            raise Unmeasurable("the arms' seeded cash cannot be read from the agent ledger")
        rows = per.a1_series({d: m for d, m in marks.items() if ap.mark_gap(m) is None}, cash, ap.PICKS, ap.TWIN)
        if len(rows) < need:
            raise Unmeasurable(f"{len(rows)} of the {need} usable returns needed")
        last = date.fromisoformat(rows[need - 1]["date"])
        sessions = sessions_between(ap.START_DATE, last, self.is_trading_day)
        decided = sum(1 for d in sessions if (ap.session_dir(d, self.output_dir) / "plan.json").exists())
        result = per.a1_look(rows, look=look, sessions=len(sessions), decided=decided)
        used = {r["date"] for r in rows[:need]}
        positions = [i for i, d in enumerate(sessions) if d.isoformat() in used]
        null = [{"date": d.isoformat(), "reason": (ap.mark_gap(marks[d.isoformat()]) if d.isoformat() in marks else "no mark")}
                for d in sessions if d.isoformat() not in used]
        path = a1_file(self.output_dir, look)
        payload = {"study": "a1_agent_picks", "read": "verdict", **result, "null_sessions": null,
                   "spans_over_one_session": sum(1 for i, j in zip([-1, *positions], positions) if j - i > 1),
                   "inputs_sha256": _digest({d: marks[d] for d in sorted(used)}),
                   "rules": "docs/experiments/a1_agent_picks.md"}
        self._freeze(path, payload)
        self._announce(f"a1_{look}", "a1_agent_picks", _a1_text(payload), path)

    # -- study O1 ----------------------------------------------------------------

    def o1(self) -> None:
        from data.options_snapshot_store import STATUS_CLOSED, STATUS_EXITED, STATUS_OPEN
        from execution.options_shadow_rules import ARM_PUT, ARMS

        path = o1_file(self.output_dir)
        saved = _strict_json(path)
        if saved is not None:
            self._announce("o1", "o1_options_shadow", _o1_text(saved), path)
            return
        store = self.options_store()
        if store is None:
            if self.end >= O1_LAST_DATE:
                raise Unmeasurable("the options database does not exist")
            return
        trades = store.trades()
        puts = sorted((t for t in trades if t["arm"] == ARM_PUT and t["status"] == STATUS_CLOSED),
                      key=lambda t: (t["exit_session"], t["id"]))
        if len(puts) >= O1_PUT_TRADES and puts[O1_PUT_TRADES - 1]["exit_session"] <= min(self.end, O1_LAST_DATE):
            cut, trigger = puts[O1_PUT_TRADES - 1]["exit_session"], f"{O1_PUT_TRADES} closed put trades"
        elif self.end >= O1_LAST_DATE:
            cut, trigger = O1_LAST_DATE, "the last read date"
        else:
            return
        unsettled = [t for t in trades if (t["status"] == STATUS_EXITED and t["exit_session"] <= cut)
                     or (t["status"] == STATUS_OPEN and t["expiry"] <= cut)]
        if unsettled:
            raise Unmeasurable(f"{len(unsettled)} trade(s) exited or expired by {cut} are not settled yet (see "
                               "`python scripts/options_shadow_status.py`)")
        closed = [t for t in trades if t["status"] == STATUS_CLOSED and t["exit_session"] <= cut]
        arms = {arm: per.o1_summary([t for t in closed if t["arm"] == arm]) for arm in ARMS}
        payload = {"study": "o1_options_shadow", "read": "numbers", "verdict": None, "trigger": trigger, "through": cut.isoformat(),
                   "arms": arms,
                   "trades": [{k: str(t[k]) if isinstance(t[k], date) else t[k]
                               for k in ("arm", "entry_session", "exit_session", "expiry", "exit_reason", "d_pct", "d_raw_pct")}
                              for t in closed],
                   "rules": "docs/experiments/o1_options_shadow.md"}
        self._freeze(path, payload)
        self._announce("o1", "o1_options_shadow", _o1_text(payload), path)


def _edge_text(rec: Mapping[str, Any]) -> str:
    why = "; ".join(rec.get("reasons") or [])
    tail = {"adopt": " Automatic adoption is not built yet, so nothing changes by itself.",
            "inconclusive": " It runs 12 more months."}.get(rec.get("outcome"), "")
    return f"12-month read: {rec.get('outcome')}{f' ({why})' if why else ''}.{tail}"


def _a1_text(rec: Mapping[str, Any]) -> str:
    return f"A1 read, look {rec.get('look')}: {rec.get('outcome')}{'' if rec.get('final') else '. It continues to a second look.'}"


def _o1_text(rec: Mapping[str, Any]) -> str:
    return f"O1 read ({rec.get('trigger')}): numbers saved, no verdict"


def _open_options_store() -> Any:
    """The options database read-only, or None when nothing was ever recorded."""
    from data import options_snapshot_store as oss
    from db_config import sqlite_file_path

    url, reason = oss.resolve_options_snapshot_database_url()
    if url is None:
        raise Unmeasurable(f"the options database is unavailable ({reason})")
    path = sqlite_file_path(url)
    if path is not None and not Path(path).exists():
        return None
    return oss.OptionsSnapshotStore(url, readonly=True)


def _seeded_agent_cash() -> Optional[float]:
    from execution import paper_agent_ledger as ledger

    store = ledger.open_agent_store(readonly=True)
    if store is None:
        return None
    try:
        return ledger.seeded_arm_cash(store)
    finally:
        store.release()


def scheduler_stage(sched: Any) -> List[Any]:
    """The nightly stage (``lab_scheduler.PAPER_READS``). Silent on a dry run."""
    from scripts import lab_scheduler

    if sched.dry_run:
        return []
    reader = StudyReader(sched.output_dir, end=lab_scheduler.pinned_end(sched.now_utc), now_utc=sched.now_utc)
    return [lab_scheduler.Event(e.subject, e.kind, e.detail, e.path, push=e.push) for e in reader.run()]


def status(output_dir: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    folder = Path(output_dir) / le.STUDIES_DIRNAME
    for path in sorted([*folder.glob("*_edge*.json"), *folder.glob("a1_*_read_*.json"), *folder.glob("o1_*_read.json")]):
        try:
            out[path.stem] = _strict_json(path)
        except Unmeasurable as exc:
            out[path.stem] = {"error": str(exc)}
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="paper_study_reads", description="Print the frozen paper study reads.")
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.output_dir is None:
        from scripts import lab_backtest as bt

        args.output_dir = Path(bt.default_output_dir())
    print(json.dumps(status(args.output_dir), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
