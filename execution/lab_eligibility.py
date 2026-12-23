"""Which paper-lab arms trade: read once from the frozen backtest reads.

Phase 2 of the paper lab (``docs/experiments/lab_README.md``; plan
``.claude/lab_sleeves_c1_implementation_plan.md`` section 1, operator answers of
2026-11-27). This module reads the frozen reads under
``OUTPUT_DIR/lab_studies/<study>_backtest.json`` and writes one write-once
decision per group under ``OUTPUT_DIR/lab_sleeves/eligibility/``. It places no
order, opens no database and makes no network call. It never imports
``scripts`` (the daemon step of PR 3 reads its files).

The rule, as registered
-----------------------
* Rule 4: "An arm gets paper cash only if its 2005 to 2026 backtest passes the
  existing harness gate ... If a control fails ... the group does not paper
  trade." The 2026-11-27 "six places" note, item 1: "A group paper trades only
  if each of its treatment arms **and its primary control** pass the gate."
* **The gate only** (operator answer 1, recorded by #1533): Holm (guard A) and
  guard B are adoption conditions (C2). They are copied into each record under
  ``not_a_trading_condition`` and never decide anything here.
* An arm's gate passes only when its group's read parses, names the group
  (``study``), and ``gate[<key>]`` is a dict with no ``error``, with
  ``deployable is True`` (a strict bool) and ``gate_basis`` equal to
  ``validation.lab_stats.LAB_GATE_BASIS``. Anything else fails.
* ``lab/control/equal_weight`` (operator answer 3): decided once, when the first
  group it is the primary control of is decided; it passes only if every frozen
  read that gates it at that moment passes. A read frozen later that disagrees
  is appended to ``disagreements.jsonl`` and pushed; it never flips the record.
* ``lab/control/random`` (operator answer 4): only the reads that build the
  MONTHLY random book gate it (L1, L5, L6; L3's read builds a quarterly book
  under the same key ``control``), all must pass, decided once; it trades only
  while at least one stock group trades.
* A shared control's trading is derived from the write-once files (its gate
  passed and at least one group it serves trades); groups are only ever added,
  so a control that trades never stops trading because of this module.

When, and the group's start (dates-move rule)
----------------------------------------------
The read date is the ET date of the first ``lab_studies/lab_guards_log.jsonl``
line whose ``trigger`` is ``"<file> frozen"`` (written by the scheduler in the
pass that froze it); failing that, the date that opens the scheduler's draft
note ``lab_studies/<file>_note.md``. Start = ``PAPER_LAB_START_DATE`` when the
read date is before it, else the first NYSE session of the month after the
read date (``execution/lab_registry.py::DATES_MOVE_RULE``); a group in
``DAY_AFTER_FREEZE_GROUPS`` (L4, operator decision of 2026-11-30) starts on the
first NYSE session after its read date instead, and its record carries its
first fill and the reads moved from it. A group registered
with ``START_AFTER_FREEZE_RULE`` (L7, L8; operator decision 3, 2026-11-30)
instead starts at its first fill day after the read date (never before
``PAPER_LAB_START_DATE``), and its record carries its fidelity and edge reads:
the registered dates moved by the start's offset. A group is decided
on the first pass whose last finished session is on or after the session
before its start, so every read frozen by then counts for the shared controls.

Fail closed: no read = waiting (its start moves); an unreadable read, an
unknown read date or an unavailable holiday calendar = not decided this pass
(one push, retried next pass); a readable read whose gate fails = a write-once
"does not paper trade".
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from execution import lab_files
from execution.lab_registry import (
    EQUAL_WEIGHT_SLEEVE_ID,
    LAB_STUDIES,
    RANDOM_CONTROL_SLEEVE_ID,
    START_AFTER_FREEZE_RULE,
    LabStudy,
    reads_from_start,
)

logger = logging.getLogger("lab_eligibility")

_ET = ZoneInfo("America/New_York")

STUDIES_DIRNAME = "lab_studies"
SLEEVES_DIRNAME = "lab_sleeves"
ELIGIBILITY_DIRNAME = "eligibility"
GUARDS_LOG = "lab_guards_log.jsonl"
DISAGREEMENTS_FILE = "disagreements.jsonl"
EQUAL_WEIGHT_FILE = "control_equal_weight.json"
RANDOM_FILE = "control_random.json"

#: Groups with a live target builder (``scripts/lab_sleeve_build.py``). L2 and
#: L4 have no code; L9 is backtest only. L7 and L8 joined with lab plan PR 4
#: (their books). A group outside this set is never decided here.
LIVE_GROUPS: Tuple[str, ...] = ("l1_momentum", "l3_quality", "l5_short_term_reversal",
                                "l6_low_volatility", "l7_earnings_drift", "l8_value")

#: The gate key a read uses for each shared control (lab_README "six places"
#: item 5: in a read, ``control`` is ``lab/control/random``).
EQUAL_WEIGHT_GATE_KEY = "equal_weight"
RANDOM_GATE_KEY = "control"

#: The reads whose ``gate.equal_weight`` judges the shared equal-weight arm:
#: every read whose primary control it is. L7's read builds the arm for its
#: exploratory comparisons but never gates it.
EQUAL_WEIGHT_GATE_READS: Tuple[str, ...] = ("l5_short_term_reversal", "l6_low_volatility", "l8_value")
#: The reads that build the MONTHLY random book (rule 5, "drawn each month").
#: L3's read builds a quarterly one under the same key, so it is not counted;
#: L7's and L8's reads build the monthly book for exploratory comparisons only
#: and never gate it (no ``gate.control`` key).
RANDOM_GATE_READS: Tuple[str, ...] = ("l1_momentum", "l5_short_term_reversal", "l6_low_volatility")
#: The stock groups the random control is a sanity floor for (rule 5; L4 trades
#: ETFs, L9 is backtest only).
RANDOM_SERVES: Tuple[str, ...] = ("l1_momentum", "l2_ml_ranker", "l3_quality", "l5_short_term_reversal",
                                  "l6_low_volatility", "l7_earnings_drift", "l8_value")

# --- L4 (ETF trend vs 60/40; operator OK 2026-11-30): its builder exists now
# (scripts/lab_sleeve_build.py's l4 family). Its primary control is its own arm
# sixty_forty, and it serves neither shared control: it trades its own ten ETFs.
LIVE_GROUPS += ("l4_etf_trend",)
#: Operator decision 3 of 2026-11-30 (l4_etf_trend.md, second note of that day):
#: these groups start on the first NYSE session after their read's date, so
#: they trade from the first fill after the read freezes and passes, as L1, L3,
#: L5 and L6 did; their reads count from that first fill (dates-move rule).
DAY_AFTER_FREEZE_GROUPS: Tuple[str, ...] = ("l4_etf_trend",)


def day_after_freeze_start(read_d: date, paper_start: date, is_trading_day: "TradingDayFn") -> Optional[date]:
    """The first NYSE session strictly after ``read_d``, never before
    ``paper_start``. None = calendar unavailable."""
    nxt = next_session(read_d, is_trading_day)
    if nxt is None:
        return None
    return max(nxt, paper_start)


def first_fill_on_or_after(start: date, cadence: str, is_trading_day: "TradingDayFn") -> Optional[date]:
    """The first session on or after ``start`` whose previous session is a
    ``cadence`` signal day: the sleeve's first fill. None = calendar unavailable."""
    from execution.lab_sleeves import is_signal_day

    d = start if is_trading_day(start) else next_session(start, is_trading_day)
    for _ in range(140):
        if d is None:
            return None
        prev = previous_session(d, is_trading_day)
        sig = is_signal_day(prev, cadence, is_trading_day) if prev is not None else None
        if sig is None:
            return None
        if sig:
            return d
        d = next_session(d, is_trading_day)
    return None


def moved_reads(study: "LabStudy", first_fill: date) -> Dict[str, Optional[str]]:
    """The study's registered fidelity and edge reads moved by the days its
    first fill lies after its registered start (the dates-move rule)."""
    try:
        shift = first_fill - date.fromisoformat(str(study.planned_start))
    except ValueError:
        return {"fidelity_read": None, "edge_read": None}
    out: Dict[str, Optional[str]] = {}
    for k in ("fidelity_read", "edge_read"):
        v = getattr(study, k)
        out[k] = (date.fromisoformat(v) + shift).isoformat() if v else None
    return out
# --- end L4

# --- L2 (ML ranker; operator OK 2026-11-30): its builder exists now
# (scripts/lab_sleeve_build.py's l2 family). Its primary control is its own arm
# blend, and it starts by the default dates-move rule (amendment item 2 of
# docs/experiments/l2_ml_ranker.md). Besides rule 4's gate it needs its own
# extra gate, the IC gate, which its frozen read carries ("Extra gate before any
# paper cash").
LIVE_GROUPS += ("l2_ml_ranker",)


def l2_ic_gate(report: Mapping[str, Any]) -> Dict[str, Any]:
    """L2's extra gate from its frozen read (strict: ``ic_gate.passes is True``;
    a missing or malformed block fails)."""
    ic = report.get("ic_gate")
    out: Dict[str, Any] = {"name": "IC gate", "passes": False}
    if not isinstance(ic, Mapping):
        out["reason"] = "the read has no IC gate result"
        return out
    for k in ("months", "t_bar", "first_month", "last_month"):
        if k in ic:
            out[k] = ic[k]
    gbm = ic.get("gbm") if isinstance(ic.get("gbm"), Mapping) else {}
    blend = ic.get("blend") if isinstance(ic.get("blend"), Mapping) else {}
    out.update({"gbm_t": gbm.get("t"), "gbm_mean_ic": gbm.get("mean"), "blend_mean_ic": blend.get("mean")})
    if ic.get("passes") is not True:
        out["reason"] = f"IC gate not passed: {ic.get('reason')}"
    else:
        out["passes"] = True
        out["reason"] = "IC gate passed"
    return out


#: A group's own gate beyond rule 4, read from its frozen read (strict).
EXTRA_GATES: Dict[str, Callable[[Mapping[str, Any]], Dict[str, Any]]] = {"l2_ml_ranker": l2_ic_gate}
# --- end L2

# --- L17 (losers kept until they recover; registered 2026-12-23): in L5's price family. Its primary
# control is L5's own sleeve, not one of its arms and not a shared control (lab_README.md, 2026-12-23,
# L17 item 4). It starts by the default dates-move rule and gates neither shared control;
# like every stock group it has the random control as a sanity floor.
LIVE_GROUPS += ("l17_low_turnover_reversal",)
RANDOM_SERVES += ("l17_low_turnover_reversal",)
#: Groups that start by the default dates-move rule and whose decision records the moved reads.
MOVED_READS_GROUPS: Tuple[str, ...] = ("l2_ml_ranker", "l17_low_turnover_reversal")


def cross_group_control(output_dir: Path, report: Mapping[str, Any], control: str) -> Optional[Dict[str, Any]]:
    """The verdict on a primary control that is another group's sleeve: it passes when ``report``
    (the deciding group's own read) gates that arm and it passes, **and** the group that owns it
    paper trades. ``None`` while the owning group has no readable decision yet: undecided, never a
    pass or a fail."""
    _, owner, arm = control.split("/")
    rec = read_record(group_path(output_dir, owner))
    if rec is None:
        return None
    gate = arm_gate(report, arm)
    trades = rec.get("trades") is True and (rec.get("sleeves") or {}).get(arm) == control
    why = [] if gate["passes"] else [f"{arm}: {gate['reason']}"]
    if not trades:
        why.append(f"{control} does not paper trade")
    return {"sleeve_id": control, "passes": gate["passes"] and trades, "gate": gate, "sleeve_trades": trades,
            "reason": "; ".join(why) or "gate passed and its sleeve paper trades"}
# --- end L17


def _lab_gate_basis() -> str:
    from validation.lab_stats import LAB_GATE_BASIS

    return LAB_GATE_BASIS


@dataclass
class Event:
    kind: str          # decided | control_decided | disagreement | unreadable | read_date_unknown | error
    subject: str
    detail: str
    path: Optional[str] = None
    push: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "subject": self.subject, "detail": self.detail, "path": self.path}


# ---------------------------------------------------------------------------
# Paths and readers
# ---------------------------------------------------------------------------

def eligibility_dir(output_dir: Path) -> Path:
    return Path(output_dir) / SLEEVES_DIRNAME / ELIGIBILITY_DIRNAME


def group_path(output_dir: Path, group: str) -> Path:
    return eligibility_dir(output_dir) / f"{group}.json"


def frozen_read_path(output_dir: Path, group: str) -> Path:
    return Path(output_dir) / STUDIES_DIRNAME / f"{group}_backtest.json"


def study_by_group(group: str) -> Optional[LabStudy]:
    for st in LAB_STUDIES:
        if st.group == group:
            return st
    return None


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_frozen(output_dir: Path, group: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(report, None)``; ``(None, None)`` when nothing is frozen; ``(None,
    reason)`` when the file exists but is not a JSON object."""
    path = frozen_read_path(output_dir, group)
    if not path.exists():
        return None, None
    try:
        rep = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rep, dict):
            raise ValueError("not a JSON object")
        return rep, None
    except Exception as exc:  # noqa: BLE001 -- an unreadable read is reported, never a pass
        return None, f"unreadable: {type(exc).__name__}: {exc}"


def read_record(path: Path) -> Optional[Dict[str, Any]]:
    """A decision file, or None when missing or unreadable (never a guess)."""
    try:
        rec = lab_files.read_json(path)
        return rec if isinstance(rec, dict) else None
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("lab eligibility: %s unreadable (%s)", path, exc)
        return None


def arm_gate(report: Mapping[str, Any], key: str) -> Dict[str, Any]:
    """The gate fields of one arm and whether they pass (strict; see module doc)."""
    gate = report.get("gate")
    g = gate.get(key) if isinstance(gate, Mapping) else None
    out: Dict[str, Any] = {"key": key, "passes": False}
    if not isinstance(g, Mapping):
        out["reason"] = f"the read has no gate result for {key!r}"
        return out
    for k in ("deployable", "gate_basis", "dsr", "sharpe", "max_drawdown", "drawdown_absolute_pass",
              "drawdown_relative_pass", "harness_deployable"):
        if k in g:
            out[k] = g[k]
    if "error" in g:
        out["reason"] = f"the gate run failed: {g.get('error')}"
    elif g.get("deployable") is not True:
        out["reason"] = f"gate not passed (deployable={g.get('deployable')!r})"
    elif g.get("gate_basis") != _lab_gate_basis():
        out["reason"] = "not a lab gate verdict (gate_basis differs from LAB_GATE_BASIS)"
    else:
        out["passes"] = True
        out["reason"] = "gate passed"
    return out


def _et_date(ts: str) -> Optional[date]:
    try:
        dt = datetime.fromisoformat(str(ts))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_ET).date()


_NOTE_DATE = re.compile(r"^\s*-\s*(\d{4}-\d{2}-\d{2})\b")


def read_date(output_dir: Path, group: str) -> Tuple[Optional[date], Optional[str]]:
    """``(date, source)`` of the group's backtest read, or ``(None, None)``."""
    studies = Path(output_dir) / STUDIES_DIRNAME
    log = studies / GUARDS_LOG
    trigger = f"{group} frozen"
    found: Optional[date] = None
    try:
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("trigger") == trigger:
                d = _et_date(row.get("at"))
                if d is not None and (found is None or d < found):
                    found = d
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("lab eligibility: guard log unreadable (%s)", exc)
    if found is not None:
        return found, GUARDS_LOG
    try:
        first = (studies / f"{group}_note.md").read_text(encoding="utf-8").splitlines()[0]
        m = _NOTE_DATE.match(first)
        if m:
            return date.fromisoformat(m.group(1)), f"{group}_note.md"
    except (FileNotFoundError, IndexError, ValueError):
        pass
    return None, None


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------

TradingDayFn = Callable[[date], Optional[bool]]


def _default_trading_day() -> TradingDayFn:
    from shared.market_hours import is_nyse_trading_day

    return is_nyse_trading_day


def next_session(d: date, is_trading_day: TradingDayFn) -> Optional[date]:
    """The first NYSE session strictly after ``d``; None if the calendar is unavailable."""
    x = d
    for _ in range(15):
        x = x + timedelta(days=1)
        ok = is_trading_day(x)
        if ok is None:
            return None
        if ok:
            return x
    return None


def previous_session(d: date, is_trading_day: TradingDayFn) -> Optional[date]:
    x = d
    for _ in range(15):
        x = x - timedelta(days=1)
        ok = is_trading_day(x)
        if ok is None:
            return None
        if ok:
            return x
    return None


def group_start(read_d: date, paper_start: date, is_trading_day: TradingDayFn,
                group: Optional[str] = None) -> Optional[date]:
    """The dates-move rule: ``paper_start`` when the read came before it, else the
    first NYSE session of the month after the read. A group in
    ``DAY_AFTER_FREEZE_GROUPS`` starts on the session after its read instead
    (operator decision of 2026-11-30). None = calendar unavailable."""
    if group in DAY_AFTER_FREEZE_GROUPS:
        return day_after_freeze_start(read_d, paper_start, is_trading_day)
    if read_d < paper_start:
        return paper_start
    first_of_next = (read_d.replace(day=1) + timedelta(days=32)).replace(day=1)
    ok = is_trading_day(first_of_next)
    if ok is None:
        return None
    return first_of_next if ok else next_session(first_of_next, is_trading_day)


def first_fill_after(read_d: date, paper_start: date, cadence: str,
                     is_trading_day: TradingDayFn) -> Optional[date]:
    """Operator decision 3, 2026-11-30 (``LabStudy.start_rule ==
    START_AFTER_FREEZE_RULE``): the group's first fill day strictly after the
    read date, never before ``paper_start``. A fill day is the session after a
    signal day of the group's cadence (L7's event cadence: every session; L8's
    quarterly: the session after the last session of a quarter-end month).
    None = calendar unavailable."""
    from execution.lab_sleeves import is_signal_day

    f = next_session(read_d, is_trading_day)
    if f is not None and f < paper_start:
        ok = is_trading_day(paper_start)
        if ok is None:
            return None
        f = paper_start if ok else next_session(paper_start, is_trading_day)
    for _ in range(200):  # a quarter is about 63 sessions
        if f is None:
            return None
        prev = previous_session(f, is_trading_day)
        sig = is_signal_day(prev, cadence, is_trading_day) if prev is not None else None
        if sig is None:
            return None
        if sig:
            return f
        f = next_session(f, is_trading_day)
    return None


def group_cadence(study: LabStudy) -> Optional[str]:
    """The cadence of the group's arms (one per group), or None when unknown."""
    from execution.lab_sleeves import CADENCE

    found = {CADENCE.get(sid) for sid in study.sleeve_ids()}
    return found.pop() if len(found) == 1 and None not in found else None


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------

def _push_once(output_dir: Path, key: str) -> bool:
    """True the first time ``key`` is seen (a write-once marker), so a problem
    that persists is pushed once and then only logged."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", key)
    try:
        return lab_files.write_once(eligibility_dir(output_dir) / ".pushed" / safe, key + "\n")
    except OSError:
        return True


def _guard_info(guards: Optional[Mapping[str, Any]], group: str) -> Dict[str, Any]:
    g = ((guards or {}).get("groups") or {}).get(group) if isinstance(guards, Mapping) else None
    if not isinstance(g, Mapping):
        return {"available": False}
    h = g.get("holm") or {}
    lot = g.get("lottery") or {}
    return {"available": True, "holm_passes": h.get("passes"), "holm_p": h.get("p"),
            "holm_threshold": h.get("threshold"), "lottery_passes": lot.get("passes"),
            "lottery_measurable": lot.get("measurable")}


def _decide_shared(output_dir: Path, *, file_name: str, sleeve_id: str, gate_key: str,
                   reads: Sequence[str], now_utc: datetime, pinned_end: date,
                   events: List[Event]) -> Optional[Dict[str, Any]]:
    """Decide a shared control once (or return its record). None = cannot be
    decided this pass (a qualifying read is unreadable, or none exists)."""
    path = eligibility_dir(output_dir) / file_name
    rec = read_record(path)
    if rec is not None:
        return rec
    if path.exists():
        events.append(Event("unreadable", sleeve_id, f"{path} exists but is unreadable; nothing decided",
                            str(path), push=_push_once(output_dir, f"unreadable:{file_name}")))
        return None
    used: List[Dict[str, Any]] = []
    for g in reads:
        rep, err = read_frozen(output_dir, g)
        if err:
            events.append(Event("unreadable", sleeve_id,
                                f"{g}'s frozen read is {err}; {sleeve_id} not decided this pass",
                                str(frozen_read_path(output_dir, g)),
                                push=_push_once(output_dir, f"unreadable:{g}")))
            return None
        if rep is None:
            continue
        verdict = arm_gate(rep, gate_key)
        if rep.get("study") != g:
            verdict = {**verdict, "passes": False, "reason": f"the read names study {rep.get('study')!r}"}
        used.append({"read": g, "read_sha256": sha256_file(frozen_read_path(output_dir, g)), **verdict})
    if not used:
        return None
    passes = all(u["passes"] for u in used)
    rec = {
        "sleeve_id": sleeve_id,
        "decided_at": now_utc.isoformat(),
        "pinned_end": pinned_end.isoformat(),
        "gate_passes": passes,
        "reads": used,
        "rule": ("every frozen read that gates it at the moment it is first decided must pass "
                 "(operator answer, 2026-11-27); decided once, never flipped"),
        "reason": ("every gating read passes" if passes else
                   "; ".join(f"{u['read']}: {u['reason']}" for u in used if not u["passes"])),
    }
    if lab_files.write_once_json(path, rec):
        events.append(Event("control_decided", sleeve_id,
                            f"{sleeve_id} gate {'passed' if passes else 'failed'} on "
                            f"{', '.join(u['read'] for u in used)} (decided once)", str(path)))
        return rec
    return read_record(path)


def _check_disagreements(output_dir: Path, rec: Mapping[str, Any], *, gate_key: str,
                         reads: Sequence[str], now_utc: datetime, events: List[Event]) -> None:
    """A qualifying read frozen after a shared control was decided: logged and
    pushed once when its verdict differs. Never changes the record."""
    seen = {u.get("read") for u in rec.get("reads") or []}
    log = eligibility_dir(output_dir) / DISAGREEMENTS_FILE
    logged = set()
    try:
        for line in log.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            logged.add((row.get("sleeve_id"), row.get("read")))
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("lab eligibility: disagreements log unreadable (%s)", exc)
        return
    for g in reads:
        if g in seen or (rec.get("sleeve_id"), g) in logged:
            continue
        rep, err = read_frozen(output_dir, g)
        if rep is None or err:
            continue
        verdict = arm_gate(rep, gate_key)
        if bool(verdict["passes"]) == bool(rec.get("gate_passes")):
            continue
        lab_files.append_line(log, {"at": now_utc.isoformat(), "sleeve_id": rec.get("sleeve_id"),
                                    "read": g, "later_verdict": verdict,
                                    "record_gate_passes": rec.get("gate_passes")})
        events.append(Event("disagreement", str(rec.get("sleeve_id")),
                            f"{g}'s later read {'passes' if verdict['passes'] else 'fails'} "
                            f"{rec.get('sleeve_id')}'s gate; the decision stands (never flipped)",
                            str(log)))


def decide_all(output_dir: Path, *, pinned_end: date, now_utc: datetime,
               paper_start: Optional[date], is_trading_day: Optional[TradingDayFn] = None,
               guards: Optional[Mapping[str, Any]] = None) -> List[Event]:
    """One pass: decide every live group that is due, then the random control,
    then log any later disagreement. Write-once; never raises for bad data."""
    events: List[Event] = []
    output_dir = Path(output_dir)
    if paper_start is None:
        events.append(Event("error", "lab", "PAPER_LAB_START_DATE unreadable; nothing decided",
                            push=_push_once(output_dir, "paper_start")))
        return events
    is_trading_day = is_trading_day or _default_trading_day()
    for group in LIVE_GROUPS:
        try:
            _decide_group(output_dir, group, pinned_end=pinned_end, now_utc=now_utc,
                          paper_start=paper_start, is_trading_day=is_trading_day,
                          guards=guards, events=events)
        except Exception as exc:  # noqa: BLE001 -- one group never stops the others
            logger.error("lab eligibility %s failed: %s", group, exc, exc_info=True)
            events.append(Event("error", group, f"{type(exc).__name__}: {exc}"))
    # Only a stock group's decision may trigger the random control's (L4, an ETF
    # group, is not one: RANDOM_SERVES).
    decided_stock = [g for g in LIVE_GROUPS
                     if g in RANDOM_SERVES and read_record(group_path(output_dir, g)) is not None]
    if decided_stock:
        _decide_shared(output_dir, file_name=RANDOM_FILE, sleeve_id=RANDOM_CONTROL_SLEEVE_ID,
                       gate_key=RANDOM_GATE_KEY, reads=RANDOM_GATE_READS, now_utc=now_utc,
                       pinned_end=pinned_end, events=events)
    for file_name, key, reads in ((EQUAL_WEIGHT_FILE, EQUAL_WEIGHT_GATE_KEY, EQUAL_WEIGHT_GATE_READS),
                                  (RANDOM_FILE, RANDOM_GATE_KEY, RANDOM_GATE_READS)):
        rec = read_record(eligibility_dir(output_dir) / file_name)
        if rec is not None:
            _check_disagreements(output_dir, rec, gate_key=key, reads=reads, now_utc=now_utc,
                                 events=events)
    return events


def _decide_group(output_dir: Path, group: str, *, pinned_end: date, now_utc: datetime,
                  paper_start: date, is_trading_day: TradingDayFn,
                  guards: Optional[Mapping[str, Any]], events: List[Event]) -> None:
    path = group_path(output_dir, group)
    if path.exists():
        if read_record(path) is None:
            events.append(Event("unreadable", group, f"{path} exists but is unreadable; not re-decided",
                                str(path), push=_push_once(output_dir, f"unreadable:{group}.json")))
        return
    study = study_by_group(group)
    if study is None or not study.arms:
        return
    rep, err = read_frozen(output_dir, group)
    if err:
        events.append(Event("unreadable", group, f"its frozen read is {err}; not decided this pass",
                            str(frozen_read_path(output_dir, group)),
                            push=_push_once(output_dir, f"unreadable:{group}")))
        return
    if rep is None:
        return  # waiting: no read yet, so its start moves (dates-move rule)
    rd, rd_source = read_date(output_dir, group)
    if rd is None:
        events.append(Event("read_date_unknown", group,
                            "its read has no freeze date (no guard-log line, no draft note); "
                            "the start cannot be set, so it is not decided",
                            push=_push_once(output_dir, f"read_date:{group}")))
        return
    after_freeze = study.start_rule == START_AFTER_FREEZE_RULE
    if after_freeze:
        cadence = group_cadence(study)
        if cadence is None:
            events.append(Event("error", group, "its arms have no single cadence; the start cannot be set",
                                push=_push_once(output_dir, f"cadence:{group}")))
            return
        start = first_fill_after(rd, paper_start, cadence, is_trading_day)
    else:
        start = group_start(rd, paper_start, is_trading_day, group)
    decide_on = previous_session(start, is_trading_day) if start is not None else None
    if start is None or decide_on is None:
        events.append(Event("error", group, "NYSE holiday calendar unavailable; not decided",
                            push=_push_once(output_dir, f"calendar:{group}")))
        return
    if pinned_end < decide_on:
        return  # decided on the night of decide_on, when every read frozen by then counts

    arms: Dict[str, Dict[str, Any]] = {}
    for a in study.arms:
        arms[a.arm] = arm_gate(rep, a.arm)
    study_ok = rep.get("study") == group
    primary = study.primary_control
    control_rec: Optional[Dict[str, Any]] = None
    delayed_from: Optional[date] = None
    if primary == EQUAL_WEIGHT_SLEEVE_ID:
        control_rec = _decide_shared(output_dir, file_name=EQUAL_WEIGHT_FILE,
                                     sleeve_id=EQUAL_WEIGHT_SLEEVE_ID, gate_key=EQUAL_WEIGHT_GATE_KEY,
                                     reads=EQUAL_WEIGHT_GATE_READS, now_utc=now_utc,
                                     pinned_end=pinned_end, events=events)
        if control_rec is None:
            return  # the shared control could not be decided: neither is the group
        control_ok = bool(control_rec.get("gate_passes"))
    elif primary in study.sleeve_ids():
        control_ok = True  # its primary control is one of its own arms, checked above
    else:  # another group's sleeve (L17 reads against L5's losers)
        control_rec = cross_group_control(output_dir, rep, str(primary))
        if control_rec is None:
            events.append(Event("control_undecided", group,
                                f"its primary control {primary} has no readable decision; not decided this pass",
                                push=_push_once(output_dir, f"control_undecided:{group}")))
            return
        control_ok = control_rec["passes"]
        # Decided late (the control had no readable decision on the night of decide_on): start at the
        # next session, never in the past, so the reads below move with the actual start.
        late_start = next_session(pinned_end, is_trading_day)
        if late_start is None:
            events.append(Event("error", group, "NYSE holiday calendar unavailable; not decided",
                                push=_push_once(output_dir, f"calendar:{group}")))
            return
        if late_start > start:
            delayed_from, start = start, late_start
    reasons = []
    if not study_ok:
        reasons.append(f"the read names study {rep.get('study')!r}, not {group!r}")
    for a, v in arms.items():
        if not v["passes"]:
            reasons.append(f"{a}: {v['reason']}")
    extra_fn = EXTRA_GATES.get(group)
    extra_gate = extra_fn(rep) if extra_fn is not None else None
    if extra_gate is not None and not extra_gate["passes"]:
        reasons.append(f"{extra_gate['name']}: {extra_gate['reason']}")
    if not control_ok:
        reasons.append(f"its primary control {primary} failed its gate" if primary == EQUAL_WEIGHT_SLEEVE_ID
                       else f"its primary control does not qualify ({control_rec['reason']})")
    trades = study_ok and not reasons
    rec = {
        "group": group,
        "study_id": study.study_id,
        "decided_at": now_utc.isoformat(),
        "pinned_end": pinned_end.isoformat(),
        "read_file": str(frozen_read_path(output_dir, group)),
        "read_sha256": sha256_file(frozen_read_path(output_dir, group)),
        "read_date": rd.isoformat(),
        "read_date_source": rd_source,
        "start": start.isoformat(),
        "start_rule": (("the first fill after the read froze, never before PAPER_LAB_START_DATE "
                        "(operator decision 3, 2026-11-30)") if after_freeze
                       else "first NYSE session after the read (operator decision of 2026-11-30)"
                       if group in DAY_AFTER_FREEZE_GROUPS else
                       "PAPER_LAB_START_DATE (read before it)" if rd < paper_start
                       else "first NYSE session of the month after the read (dates-move rule)"),
        "sleeves": {a.arm: f"lab/{group}/{a.arm}" for a in study.arms},
        "arms": arms,
        "primary_control": primary,
        "primary_control_gate_passes": control_ok,
        "trades": bool(trades),
        "reason": (("every arm and its primary control pass the gate"
                    + (f" and the {extra_gate['name']} passes" if extra_gate is not None else ""))
                   if trades else "; ".join(reasons)),
        "rule": "the gate only (lab_README rule 4; operator answer 1, 2026-11-27)",
        "not_a_trading_condition": {
            "note": "C2 adoption inputs only; they decide nothing here",
            "p_better": ((rep.get("primary_read") or {}).get("d_t") or {}).get("p_better"),
            **_guard_info(guards, group),
        },
    }
    if extra_gate is not None:
        rec["extra_gate"] = extra_gate
    if control_rec is not None and primary != EQUAL_WEIGHT_SLEEVE_ID:
        rec["primary_control_check"] = control_rec
    if delayed_from is not None:
        rec["start_delayed_from"] = delayed_from.isoformat()
        rec["start_rule"] = "the next NYSE session: the control was undecided on the night before the planned start"
    if after_freeze:
        rec["fidelity_read"], rec["edge_read"] = reads_from_start(start)
        rec["reads_rule"] = "the registered reads moved by the actual start's offset (dates-move rule)"
    elif group in DAY_AFTER_FREEZE_GROUPS:
        rec.update(_day_after_freeze_reads(study, start, is_trading_day))
    elif group in MOVED_READS_GROUPS:
        # L2 (and L17) starts by the default dates-move rule (amendment item 2); its reads move
        # by its start minus the registered start (moved_reads above, L4's helper).
        rec.update(moved_reads(study, start))
        rec["reads_rule"] = "the registered reads moved by the start minus the registered start (dates-move rule)"
    if lab_files.write_once_json(path, rec):
        events.append(Event("decided", group,
                            f"{group} {'paper trades from ' + start.isoformat() if trades else 'does not paper trade'}"
                            f": {rec['reason']}", str(path)))


def _day_after_freeze_reads(study: LabStudy, start: date, is_trading_day: TradingDayFn) -> Dict[str, Any]:
    """The first fill and the reads that follow from it (operator decision of
    2026-11-30). Unknown (None) when the calendar or the cadence is unavailable."""
    from execution.lab_sleeves import CADENCE

    cadences = {CADENCE.get(sid) for sid in study.sleeve_ids()}
    cadence = cadences.pop() if len(cadences) == 1 else None
    ff = first_fill_on_or_after(start, cadence, is_trading_day) if cadence else None
    reads = moved_reads(study, ff) if ff is not None else {"fidelity_read": None, "edge_read": None}
    return {"first_fill": ff.isoformat() if ff is not None else None, **reads,
            "reads_rule": "registered reads moved by the days the first fill lies after the registered start"}


# ---------------------------------------------------------------------------
# What trades (derived from the write-once files)
# ---------------------------------------------------------------------------

def decided_groups(output_dir: Path) -> Dict[str, Dict[str, Any]]:
    """``{group: {"trades", "start", "fidelity_read", "edge_read", "reason"}}``
    for every decided live group (read-only; an unreadable record is left out)."""
    out: Dict[str, Dict[str, Any]] = {}
    for group in LIVE_GROUPS:
        rec = read_record(group_path(output_dir, group))
        if rec is None:
            continue
        out[group] = {k: rec.get(k) for k in ("trades", "start", "fidelity_read", "edge_read", "reason")}
    return out


@dataclass(frozen=True)
class TradingSleeve:
    sleeve_id: str
    group: str
    arm: str
    start: date


def trading_sleeves(output_dir: Path) -> Dict[str, TradingSleeve]:
    """Every sleeve that paper-trades, with its start date. A shared control
    starts with the earliest group it serves that trades."""
    out: Dict[str, TradingSleeve] = {}
    trading_groups: Dict[str, date] = {}
    for group in LIVE_GROUPS:
        rec = read_record(group_path(output_dir, group))
        if not rec or rec.get("trades") is not True:
            continue
        try:
            start = date.fromisoformat(str(rec["start"]))
        except (KeyError, ValueError):
            continue
        trading_groups[group] = start
        for arm, sid in (rec.get("sleeves") or {}).items():
            out[str(sid)] = TradingSleeve(str(sid), group, str(arm), start)
    for file_name, sid, served in (
            (EQUAL_WEIGHT_FILE, EQUAL_WEIGHT_SLEEVE_ID, EQUAL_WEIGHT_GATE_READS),
            (RANDOM_FILE, RANDOM_CONTROL_SLEEVE_ID, RANDOM_SERVES)):
        rec = read_record(eligibility_dir(output_dir) / file_name)
        if not rec or rec.get("gate_passes") is not True:
            continue
        starts = [d for g, d in trading_groups.items() if g in served]
        if starts:
            out[sid] = TradingSleeve(sid, "control", sid.rsplit("/", 1)[-1], min(starts))
    return out
