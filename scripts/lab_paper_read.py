"""The paper lab's fidelity reads: compute each group's 3-month read once, on its date, and freeze it.

Runs in ``scripts/lab_scheduler.py``'s nightly pass (:func:`scheduler_stage`), right after the sleeve stage wrote the marks. The rules are
``docs/experiments/lab_README.md`` ("Two reads per group" and the two notes of 2026-12-27); the math is
``validation/lab_paper_reads.py``. For every group that paper trades it

* writes the four tests as they stand to ``OUTPUT_DIR/lab_sleeves/fidelity_progress.json`` (a live sleeve against its own
  replay, which the README allows before the read; never one arm against another), and
* on the first pass on or after the read date in which everything can be measured, freezes the read to
  ``OUTPUT_DIR/lab_studies/<group>_fidelity.json`` (write-once; a second read after a failure is ``_fidelity_2.json``).

Reads files and the lab ledger only. No order, no network call, no setting; no read changes what trades.

    python scripts/lab_paper_read.py                 # frozen reads and saved progress (default)
    python scripts/lab_paper_read.py --restart GROUP --actor NAME --reason "what was fixed"
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

if __package__ in (None, ""):  # run as a script: into .venv before anything that needs it is imported
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from scripts._bootstrap import bootstrap

    bootstrap()

from execution import lab_eligibility as le  # noqa: E402
from execution import lab_files  # noqa: E402
from execution import lab_sleeves as lsl  # noqa: E402
from validation import lab_paper_reads as lpr  # noqa: E402

logger = logging.getLogger("lab_paper_read")

_ET = ZoneInfo("America/New_York")
PROGRESS_FILE = "fidelity_progress.json"
SCHEMA = "lab_fidelity_read_v1"


class Unmeasurable(Exception):
    """An input is missing or unreadable: the read waits, with this reason."""


# ---------------------------------------------------------------------------
# Paths and dates
# ---------------------------------------------------------------------------

def read_file(output_dir: Path, group: str, attempt: int = 1) -> Path:
    suffix = "" if attempt == 1 else f"_{attempt}"
    return Path(output_dir) / le.STUDIES_DIRNAME / f"{group}_fidelity{suffix}.json"


def restart_file(output_dir: Path, group: str) -> Path:
    return Path(output_dir) / le.STUDIES_DIRNAME / f"{group}_fidelity_restart.json"


def progress_file(output_dir: Path) -> Path:
    return Path(output_dir) / le.SLEEVES_DIRNAME / PROGRESS_FILE


def registered_read_date(study: Any, record: Mapping[str, Any]) -> Optional[date]:
    """The group's fidelity date: its eligibility record's (moved from its real start) or else the registered one."""
    v = record.get("fidelity_read") or study.fidelity_read
    try:
        return date.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


def _strict_json(path: Path) -> Optional[Dict[str, Any]]:
    """The file's object, None when it does not exist; raises :class:`Unmeasurable` when it cannot be read."""
    try:
        rec = lab_files.read_json(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise Unmeasurable(f"{path.name} cannot be read ({type(exc).__name__})") from exc
    if not isinstance(rec, dict):
        raise Unmeasurable(f"{path.name} is not a record")
    return rec


def _naive_utc(v: Any) -> datetime:
    ts = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    return ts.astimezone(timezone.utc).replace(tzinfo=None) if ts.tzinfo is not None else ts


def _et_date(naive_utc: datetime) -> date:
    return naive_utc.replace(tzinfo=timezone.utc).astimezone(_ET).date()


def _end_of_et_day(d: date) -> datetime:
    return _naive_utc(datetime.combine(d + timedelta(days=1), time.min, tzinfo=_ET)) - timedelta(microseconds=1)


def sessions_between(a: date, b: date, is_trading_day: le.TradingDayFn) -> List[date]:
    """Every NYSE session from ``a`` to ``b``, both included."""
    out, d = [], a
    while d <= b:
        ok = is_trading_day(d)
        if ok is None:
            raise Unmeasurable("the NYSE holiday calendar is unavailable")
        if ok:
            out.append(d)
        d += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def _spread_paid(fill_context_json: Any) -> bool:
    """True for a fill at the quote book's real bid or ask (the broker then charges no spread)."""
    from execution.fmp_paper_broker import BID_ASK_FALLBACK_SOURCE

    try:
        ctx = json.loads(fill_context_json) if fill_context_json else {}
    except (TypeError, ValueError):
        return False
    return isinstance(ctx, dict) and ctx.get("quote_source") == BID_ASK_FALLBACK_SOURCE


def read_ledger(ids: Sequence[str]) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    """``{sleeve: {"orders", "splits", "closed", "positions"}}`` from the lab ledger."""
    from sqlalchemy import select

    from data.paper_account_store import (CA_EFFECT_APPLIED, PaperClosedTrade, PaperCorporateActionEffect, PaperOrder,
                                          PaperPosition)
    from execution import paper_lab_ledger

    out: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
        s: {"orders": [], "splits": [], "closed": [], "positions": []} for s in ids}
    store = paper_lab_ledger.open_lab_store(readonly=True)
    if store is None:
        raise Unmeasurable("the lab ledger is unavailable")
    try:
        with store.engine.connect() as conn:
            for r in conn.execute(select(PaperOrder.strategy_id, PaperOrder.symbol, PaperOrder.side, PaperOrder.filled_qty,
                                         PaperOrder.filled_avg_price, PaperOrder.timestamp, PaperOrder.client_order_id,
                                         PaperOrder.fill_context_json)
                                  .where(PaperOrder.strategy_id.in_(ids), PaperOrder.filled_qty > 0)
                                  .order_by(PaperOrder.timestamp, PaperOrder.client_order_id)):
                out[r.strategy_id]["orders"].append({"symbol": r.symbol, "side": r.side, "filled_qty": r.filled_qty,
                                                     "price": r.filled_avg_price, "ts": r.timestamp,
                                                     "spread_paid": _spread_paid(r.fill_context_json)})
            for r in conn.execute(select(PaperClosedTrade.strategy_id, PaperClosedTrade.symbol, PaperClosedTrade.qty,
                                         PaperClosedTrade.entry_price, PaperClosedTrade.exit_price,
                                         PaperClosedTrade.realized_pnl)
                                  .where(PaperClosedTrade.strategy_id.in_(ids)).order_by(PaperClosedTrade.trade_id)):
                out[r.strategy_id]["closed"].append({k: getattr(r, k) for k in ("symbol", "qty", "entry_price", "exit_price",
                                                                                "realized_pnl")})
            for r in conn.execute(select(PaperPosition.strategy_id, PaperPosition.symbol, PaperPosition.qty,
                                         PaperPosition.entry_fees)
                                  .where(PaperPosition.strategy_id.in_(ids), PaperPosition.qty != 0)
                                  .order_by(PaperPosition.symbol)):
                out[r.strategy_id]["positions"].append({"symbol": r.symbol, "qty": r.qty, "entry_fees": r.entry_fees})
            if store._ca_effects_table_ready():
                e = PaperCorporateActionEffect
                for r in conn.execute(select(e.strategy_id, e.symbol, e.qty_before, e.qty_after, e.created_at)
                                      .where(e.strategy_id.in_(ids), e.action_type == "split",
                                             e.status == CA_EFFECT_APPLIED).order_by(e.id)):
                    # No quantity after = nothing real is left of the holding (a late reverse split's phantom remainder).
                    out[r.strategy_id]["splits"].append({"symbol": r.symbol, "ts": r.created_at,
                                                         "delta": float(r.qty_after or 0.0) - float(r.qty_before or 0.0)})
    except Unmeasurable:
        raise
    except Exception as exc:  # noqa: BLE001 -- unreadable: wait, never read a partial ledger
        raise Unmeasurable(f"the lab ledger cannot be read ({type(exc).__name__}: {exc})") from exc
    finally:
        store.release()
    return out


def read_series(ids: Sequence[str]) -> Tuple[Dict[str, Dict[str, float]], Dict[str, Dict[str, float]]]:
    """Live NAV marks and replay net returns, ``{sleeve: {day: value}}``."""
    from execution import lab_sleeve_store

    navs: Dict[str, Dict[str, float]] = {s: {} for s in ids}
    replay: Dict[str, Dict[str, float]] = {s: {} for s in ids}
    for m in lab_sleeve_store.read_marks(ids):
        navs[m["sleeve_id"]][m["session_date"]] = m["nav"]
    for r in lab_sleeve_store.read_replay_days(ids):
        replay[r["sleeve_id"]][r["session_date"]] = r["net_return"]
    return navs, replay


def read_targets(output_dir: Path, sleeve_id: str) -> Dict[date, Dict[str, Any]]:
    """``{fill_day: target}`` without the no-change records. Unlike the builder's reader, a broken file raises: a
    rebalance left out in silence would look like a clean read."""
    _, group, arm = sleeve_id.split("/")
    folder = Path(output_dir) / le.SLEEVES_DIRNAME / "targets" / group / arm
    out: Dict[date, Dict[str, Any]] = {}
    for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        rec = _strict_json(p) or {}
        if rec.get("no_change"):
            continue
        try:
            out[date.fromisoformat(str(rec["fill_day"])[:10])] = {
                "weights": {str(s).upper(): float(w) for s, w in rec["weights"].items()}}
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise Unmeasurable(f"target {p.name} of {sleeve_id} is not usable") from exc
    return out


def rebalances(output_dir: Path, sleeve_id: str, targets: Mapping[date, Mapping[str, Any]], ledger: Mapping[str, Any],
               start: date, end: date, is_trading_day: le.TradingDayFn) -> Tuple[List[lpr.Rebalance], List[str]]:
    """Every rebalance of the window whose plan has ended, with the quantities held then (item 4), and the fill days of those
    still open: a stuck weekly sleeve always has a newest one, so it must not hold up the read."""
    days = sorted(d for d in targets if d <= end)
    plans: Dict[date, Optional[Dict[str, Any]]] = {d: _strict_json(lsl.plan_path(output_dir, sleeve_id, d)) for d in days}
    out: List[lpr.Rebalance] = []
    still_open: List[str] = []
    for i, d in enumerate(days):
        if d < start:
            continue
        plan = plans[d]
        later = [_naive_utc(plans[x]["planned_at"]) for x in days[i + 1:] if plans[x] is not None]
        replaced = min(later) - timedelta(microseconds=1) if later else None
        expired = len(sessions_between(d, end, is_trading_day)) - 1 >= lpr.PLAN_GRACE_SESSIONS
        if plan is None:
            if replaced is None and not expired:
                still_open.append(d.isoformat())
                continue
            out.append(lpr.Rebalance(d.isoformat(), targets[d]["weights"]))
            continue
        status = _strict_json(lsl.status_path(output_dir, sleeve_id, d)) or {}
        ends = [t for t in (replaced, _end_of_et_day(_et_date(_naive_utc(status["done_at"])))
                            if status.get("done") and status.get("done_at") else None) if t is not None]
        if expired:
            ends.append(_end_of_et_day(sessions_between(d, end, is_trading_day)[lpr.PLAN_GRACE_SESSIONS]))
        if not ends:
            still_open.append(d.isoformat())
            continue
        until, planned = min(ends), _naive_utc(plan["planned_at"])
        # The plan's prices and quantities are on the share basis of the moment it was made.
        until = min([until, *(s["ts"] - timedelta(microseconds=1) for s in ledger["splits"] if planned < s["ts"] <= until)])
        held = lpr.holdings_at(ledger["orders"], ledger["splits"], until)
        last_fill = {str(o["symbol"]).upper(): o["price"] for o in ledger["orders"] if o["ts"] <= until}
        cash = sorted({str(c.get("symbol")).upper() for c in status.get("cash_skips") or []})
        out.append(lpr.Rebalance(d.isoformat(), targets[d]["weights"], plan, held, cash, last_fill))
    return out, still_open


def missing_target_days(output_dir: Path, sleeve_id: str, trading_start: date, start: date, end: date,
                        is_trading_day: le.TradingDayFn) -> List[date]:
    """Signal days whose rebalance falls in the window but have no target file, not even a no-change record."""
    from scripts import lab_sleeve_build as sb

    due = sb.due_signal_days(trading_start, end, sb.ARMS[sleeve_id].cadence, is_trading_day)
    if due is None:
        raise Unmeasurable("the NYSE holiday calendar is unavailable")
    out = []
    for sig in due:
        fill = le.next_session(sig, is_trading_day)
        if fill is not None and start <= fill <= end and not sb.target_path(output_dir, sleeve_id, sig).exists():
            out.append(sig)
    return out


def cost_totals(ledger: Mapping[str, Any], cost_model: Any) -> Dict[str, float]:
    """Everything charged and estimated for a sleeve so far."""
    orders = ledger["orders"]
    value = sum(float(o["filled_qty"]) * float(o["price"]) for o in orders)
    at_touch = sum(float(o["filled_qty"]) * float(o["price"]) for o in orders if o.get("spread_paid"))
    return {"charged": lpr.charged_cost(ledger["closed"], [p["entry_fees"] for p in ledger["positions"]]),
            "estimated": lpr.estimated_cost(orders, cost_model), "n": len(orders),
            "spread_paid_share": at_touch / value if value > 0 else 0.0}


# ---------------------------------------------------------------------------
# One sleeve, one group
# ---------------------------------------------------------------------------

def _unmeasured_sleeve(reason: str) -> Dict[str, Any]:
    return {t: {"passes": None, "value": None, "reason": reason} for t in lpr.TESTS}


def read_sleeve(output_dir: Path, sleeve_id: str, *, start: date, end: date, ledger: Mapping[str, Any],
                navs: Mapping[str, float], replay: Mapping[str, float], is_trading_day: le.TradingDayFn,
                cost_model: Any, trading_start: date, cost_base: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The four tests for one sleeve. Anything that cannot be used makes all four "not measurable", with the reason."""
    try:
        targets = read_targets(output_dir, sleeve_id)
        fills = [d for d in targets if d <= end]
        if not fills:
            raise Unmeasurable("no target yet")
        orders = ledger["orders"]
        late = [o for o in orders if _et_date(o["ts"]) > end]
        if late:
            raise Unmeasurable(f"the sleeve has already traded after {end}, so the ledger is not that day's book")
        rebuilt = lpr.holdings_at(orders, ledger["splits"])
        off = lpr.holdings_mismatch(rebuilt, {str(p["symbol"]).upper(): p["qty"] for p in ledger["positions"]})
        if off:
            raise Unmeasurable(f"the orders do not add up to the ledger's positions in {', '.join(off[:5])}")
        first = min(fills)
        absent = missing_target_days(output_dir, sleeve_id, trading_start, start, end, is_trading_day)
        if absent:
            raise Unmeasurable(f"no target file for the signal of {absent[0]}"
                               + (f" and {len(absent) - 1} more" if len(absent) > 1 else ""))
        rebs, still_open = rebalances(output_dir, sleeve_id, targets, ledger, start, end, is_trading_day)
        sessions = [d.isoformat() for d in sessions_between(max(start, first), end, is_trading_day)]
        cost, base = cost_totals(ledger, cost_model), cost_base or {"charged": 0.0, "estimated": 0.0, "n": 0}
        return {"overlap": lpr.overlap_test(rebs, still_open),
                "tracking_error": lpr.tracking_error_test(navs, replay, sessions),
                "cost": lpr.cost_test(cost["charged"] - base["charged"], cost["estimated"] - base["estimated"],
                                      cost["n"] - base["n"], spread_paid_share=cost["spread_paid_share"]),
                "cash": lpr.cash_test(rebs)}
    except (Unmeasurable, ValueError, KeyError, TypeError) as exc:
        if not isinstance(exc, Unmeasurable):
            logger.warning("lab fidelity read %s: %s: %s", sleeve_id, type(exc).__name__, exc)
        return _unmeasured_sleeve(str(exc) if isinstance(exc, (Unmeasurable, ValueError)) else
                                  f"unusable input ({type(exc).__name__}: {exc})")


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


class FidelityReader:
    """One nightly look at every group's fidelity read."""

    def __init__(self, output_dir: Path, *, end: date, now_utc: datetime,
                 is_trading_day: Optional[le.TradingDayFn] = None, cost_model: Any = None) -> None:
        self.output_dir, self.end, self.now_utc = Path(output_dir), end, now_utc
        if is_trading_day is None:
            from shared.market_hours import is_nyse_trading_day as is_trading_day
        if cost_model is None:
            from execution.cost_model import TieredCostModel

            cost_model = TieredCostModel()
        self.is_trading_day, self.cost_model = is_trading_day, cost_model
        self.events: List[le.Event] = []

    def emit(self, kind: str, group: str, detail: str, path: Optional[Path] = None, *, push: bool = False) -> None:
        self.events.append(le.Event(kind, group, detail, str(path) if path else None, push=push))

    def _push_once(self, name: str) -> bool:
        """True the first time ``name`` is asked, so a standing problem is pushed once and logged every night."""
        path = self.output_dir / le.SLEEVES_DIRNAME / ".pushed" / f"fidelity_{name.replace('/', '_')}"
        return lab_files.write_once(path, self.now_utc.isoformat() + "\n")

    def _stage(self, group: str, study: Any, record: Mapping[str, Any]) -> Dict[str, Any]:
        """Which read is next: ``{"attempt", "start", "due", "state"}``."""
        first = _strict_json(read_file(self.output_dir, group))
        if first is None:
            own = [min(t) for t in (read_targets(self.output_dir, s) for s in study.sleeve_ids()) if t]
            return {"attempt": 1, "start": min(own) if own else None, "due": registered_read_date(study, record), "state": "open"}
        self._announce(group, first, 1)
        if first.get("passes") is True:
            return {"attempt": 1, "state": "passed"}
        second = _strict_json(read_file(self.output_dir, group, 2))
        if second is not None:
            self._announce(group, second, 2)
            return {"attempt": 2, "state": "passed" if second.get("passes") is True else "failed_twice"}
        again = _strict_json(restart_file(self.output_dir, group))
        if again is None:
            return {"attempt": 1, "state": "failed"}
        return {"attempt": 2, "state": "open", "start": date.fromisoformat(again["from"]),
                "due": date.fromisoformat(again["read_date"]), "cost_base": dict(again["cost_base"])}

    def _announce(self, group: str, rec: Mapping[str, Any], attempt: int) -> None:
        """One push per frozen read, from the file, so a crash after freezing only delays it to the next pass."""
        if not self._push_once(f"announced_{attempt}_{group}"):
            return
        window = f"({rec.get('window_start')} to {rec.get('window_end')})"
        path = read_file(self.output_dir, group, attempt)
        if rec.get("passes") is True:
            self.emit("fidelity_frozen", group, f"passed its fidelity read {window}: all four tests, "
                                                f"{len(rec.get('sleeves') or {})} sleeves", path, push=True)
            return
        self.emit("fidelity_failed", group, f"FAILED its fidelity read {window}: {'; '.join(rec.get('failed') or ['no reason saved'])}. "
                  + ("Second failure: the group is dropped by rule. Its sleeves keep trading until someone stops them." if attempt > 1
                     else "Fix the cause, then restart its clock with scripts/lab_paper_read.py --restart."), path, push=True)

    def _waits(self, group: str, detail: str) -> None:
        """A waiting line every night, pushed once per kind of reason (its dates and numbers aside)."""
        kind = hashlib.sha256(re.sub(r"[\d.,%-]+", "#", detail).encode()).hexdigest()[:12]
        self.emit("fidelity_waiting", group, detail, push=self._push_once(f"waiting_{group}_{kind}"))

    def run(self) -> List[le.Event]:
        progress: Dict[str, Any] = {}
        open_groups: Dict[str, Tuple[Any, Dict[str, Any], List[str]]] = {}
        for group in le.LIVE_GROUPS:
            record, study = le.read_record(le.group_path(self.output_dir, group)), le.study_by_group(group)
            if study is None or not record or record.get("trades") is not True:
                continue
            try:
                stage = self._stage(group, study, record)
            except Exception as exc:  # noqa: BLE001 -- one group's broken file never stops the others
                why = str(exc) if isinstance(exc, Unmeasurable) else f"{type(exc).__name__}: {exc}"
                self._waits(group, f"fidelity read waits: {why}")
                progress[group] = {"state": "waiting", "reason": why}
                continue
            if stage["state"] != "open":
                progress[group] = stage
                continue
            if stage["start"] is None or stage["start"] > self.end:
                progress[group] = {"state": "not_started"}
                continue
            sleeves = list(dict.fromkeys([*study.sleeve_ids(), *([study.primary_control] if study.primary_control else [])]))
            open_groups[group] = (study, stage, sleeves)
        trading = le.trading_sleeves(self.output_dir)
        ids = sorted({s for _, _, sl in open_groups.values() for s in sl})
        if ids:
            try:
                ledger, (navs, replay), why = read_ledger(ids), read_series(ids), None
            except Unmeasurable as exc:
                ledger, navs, replay, why = {}, {}, {}, str(exc)
            for group, (_study, stage, sleeves) in open_groups.items():
                try:
                    progress[group] = self._read_group(group, stage, sleeves, ledger, navs, replay, why, trading)
                except Exception as exc:  # noqa: BLE001 -- one group never stops the others
                    logger.error("lab fidelity read %s failed: %s", group, exc, exc_info=True)
                    self.emit("error", group, f"fidelity read: {type(exc).__name__}: {exc}", push=True)
                    progress[group] = {"state": "waiting", "reason": f"{type(exc).__name__}: {exc}"}
        try:
            if progress:
                lab_files.replace_atomic(progress_file(self.output_dir), lab_files.to_json(
                    {"as_of": self.end.isoformat(), "written_at": self.now_utc.isoformat(), "groups": progress}) + "\n")
        except (OSError, TypeError, ValueError) as exc:  # the events, a frozen read among them, still go out
            logger.error("lab fidelity progress not written: %s", exc)
            self.emit("error", "lab", f"fidelity progress not written: {type(exc).__name__}: {exc}", push=True)
        return self.events

    def _read_group(self, group: str, stage: Mapping[str, Any], sleeves: Sequence[str], ledger: Mapping[str, Any],
                    navs: Mapping[str, Any], replay: Mapping[str, Any], why: Optional[str],
                    trading: Mapping[str, le.TradingSleeve]) -> Dict[str, Any]:
        start, due, attempt = stage["start"], stage["due"], stage["attempt"]
        base = stage.get("cost_base") or {}
        tests = {s: (_unmeasured_sleeve(why or f"{s} does not paper trade") if why or s not in trading else
                     read_sleeve(self.output_dir, s, start=start, end=self.end, ledger=ledger[s], navs=navs[s],
                                 replay=replay[s], is_trading_day=self.is_trading_day, cost_model=self.cost_model,
                                 trading_start=trading[s].start, cost_base=base[s] if base else None))
                 for s in sleeves}
        verdict = lpr.group_verdict(tests)
        body = {"attempt": attempt, "window_start": start.isoformat(), "read_date": due.isoformat() if due else None,
                "sleeves": tests, **verdict}
        if due is None or self.end < due:
            for line in verdict["failed"]:
                key = " ".join(line.split(":")[0].split()).replace(" ", "_")
                self.emit("fidelity_early_warning", group,
                          f"would fail its fidelity read today ({line}); read due {due or 'on an unknown date'}",
                          push=self._push_once(f"early_{attempt}_{group}_{key}"))
            return {"state": "before_read", **body}
        if verdict["passes"] is None:
            self._waits(group, f"fidelity read was due {due} and waits: {'; '.join(verdict['unmeasured'][:3])}")
            return {"state": "waiting", **body}
        path = read_file(self.output_dir, group, attempt)
        payload = {"schema": SCHEMA, "study": group, "read": "fidelity", **body, "window_end": self.end.isoformat(),
                   "frozen_at": self.now_utc.isoformat(), "rules": "docs/experiments/lab_README.md, notes of 2026-12-27",
                   "inputs_sha256": {s: _digest(ledger[s], navs[s], replay[s]) for s in sleeves}}
        if not lab_files.write_once_json(path, payload):
            return {"state": "waiting", "reason": f"{path.name} already exists"}
        self._announce(group, payload, attempt)
        return {"attempt": attempt, "state": "passed" if verdict["passes"] else ("failed" if attempt == 1 else "failed_twice")}


def scheduler_stage(sched: Any) -> List[Any]:
    """The nightly stage (``lab_scheduler.PAPER_READS``). Silent on a dry run."""
    from scripts import lab_scheduler

    if sched.dry_run:
        return []
    reader = FidelityReader(sched.output_dir, end=lab_scheduler.pinned_end(sched.now_utc), now_utc=sched.now_utc)
    return [lab_scheduler.Event(e.subject, e.kind, e.detail, e.path, push=e.push) for e in reader.run()]


# ---------------------------------------------------------------------------
# After a failed read, and the CLI
# ---------------------------------------------------------------------------

def _next_open_session(now_utc: datetime, is_trading_day: le.TradingDayFn) -> date:
    """The next session that has not opened yet. Refuses while one is under way: its trades would straddle the new clock."""
    now_et = now_utc.astimezone(_ET)
    today = now_et.date()
    ok = is_trading_day(today)
    if ok is None:
        raise ValueError("the NYSE holiday calendar is unavailable")
    if ok and now_et.time() < time(9, 30):
        return today
    if ok and now_et.time() < time(16, 0):
        raise ValueError("restart before the open or after the close, not while the market is open")
    nxt = le.next_session(today, is_trading_day)
    if nxt is None:
        raise ValueError("the NYSE holiday calendar is unavailable")
    return nxt


def restart(output_dir: Path, group: str, actor: str, reason: str, *, now_utc: Optional[datetime] = None,
            is_trading_day: Optional[le.TradingDayFn] = None, cost_model: Any = None) -> Dict[str, Any]:
    """Restart a failed group's clock at the next session's open. Write-once; the second read covers the same length, and its
    cost test starts from the totals saved here."""
    first = _strict_json(read_file(output_dir, group))
    if first is None or first.get("passes") is not False:
        raise ValueError(f"{group} has no failed fidelity read to restart")
    if not (actor.strip() and reason.strip()):
        raise ValueError("--actor and --reason are needed")
    if restart_file(output_dir, group).exists():
        raise ValueError(f"{group}'s clock was already restarted once")
    reader = FidelityReader(output_dir, end=date.min, now_utc=now_utc or datetime.now(timezone.utc),
                            is_trading_day=is_trading_day, cost_model=cost_model)
    from_day = _next_open_session(reader.now_utc, reader.is_trading_day)
    length = date.fromisoformat(first["read_date"]) - date.fromisoformat(first["window_start"])
    ids = sorted(first["sleeves"])
    ledger = read_ledger(ids)
    rec = {"group": group, "from": from_day.isoformat(), "read_date": (from_day + length).isoformat(), "actor": actor.strip(),
           "reason": reason.strip(), "recorded_at": reader.now_utc.isoformat(),
           "cost_base": {s: cost_totals(ledger[s], reader.cost_model) for s in ids}}
    if not lab_files.write_once_json(restart_file(output_dir, group), rec):
        raise ValueError(f"{group}'s clock was already restarted once")
    return rec


def status(output_dir: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {"frozen": {}, "progress": None}
    for group in le.LIVE_GROUPS:
        for attempt in (1, 2):
            path = read_file(output_dir, group, attempt)
            try:
                rec = _strict_json(path)
            except Unmeasurable as exc:
                rec = {"error": str(exc)}
            if rec is not None:
                out["frozen"][path.stem] = rec
    try:
        out["progress"] = _strict_json(progress_file(output_dir))
    except Unmeasurable as exc:
        out["progress"] = {"error": str(exc)}
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lab_paper_read", description="The paper lab's fidelity reads. Places no order.")
    p.add_argument("--restart", metavar="GROUP", help="restart a failed group's clock at the next open (operator only)")
    p.add_argument("--actor", default="", help="--restart: who decided")
    p.add_argument("--reason", default="", help="--restart: what was fixed")
    p.add_argument("--output-dir", type=Path, default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.output_dir is None:
        from scripts import lab_backtest as bt

        args.output_dir = Path(bt.default_output_dir())
    if args.restart:
        try:
            rec = restart(args.output_dir, args.restart, args.actor, args.reason)
        except (Unmeasurable, ValueError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(rec, indent=2, sort_keys=True))
        return 0
    print(json.dumps(status(args.output_dir), indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
