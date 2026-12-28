"""pilots/lab_scoreboard.py -- the paper lab scoreboard (``GET /strategy/lab-scoreboard``).
=======================================================================================

One page for EVERYTHING the platform is paper-testing, grouped by kind, each row beside
its control and with its trade counts and the date it becomes readable. It is a
re-composition of helpers that already exist, never a second computation:

* :func:`pilots.experiments.compute_experiments` -- the Experiments hub rows: the
  main_pipeline track-record count, the forward-test sleeves, the module sleeves vs
  ``module/control_random`` (incl. the M1 block), the rule-arm / shadow-arm rows and the
  lab arms. Counts, status, control, realized P&L and the M1 blinding come from there.
* :func:`pilots.rule_studies.compute_rule_studies` -- the rule-study cards S2..S6 (read
  state, pause, sample ETA, hard stop, legs per arm) and the study queue.
* :func:`pilots.experiments.load_module_targets` -- each module sleeve's latest skip
  reason (``OUTPUT_DIR/module_sleeves/module_sleeve_targets.json``).
* ``execution.lab_registry`` -- each lab study's title, arms, control, planned n and read
  dates (the registry mirrors ``docs/experiments/l<N>_*.md``).
* :func:`execution.options_shadow_status.status` (study O1) and
  :func:`execution.agent_paper.status` (study A1) -- the same operations-only counts their
  command-line status shows.
* :mod:`pilots.lab_backtest_results` -- each lab study's FINISHED backtest (its write-once frozen
  read, ``row["backtest"]``) and the forecast studies F1 and F2.
* :mod:`pilots.lab_paper_read_results` -- the SAVED paper reads of the lab, O1 and A1 (``row["paper_reads"]``) and when
  the next one is due. It opens only frozen read files.
* ``settings`` -- the master switch of each kind, read only (``switches``).

Sections (fixed order): ``main_pipeline``, ``forward_test``, ``module_sleeve``,
``rule_study``, ``lab``, ``standalone_study``. Row statuses: ``collecting`` | ``not_started`` | ``skipped`` |
``paused`` | ``ready`` | ``decided`` | ``adopted`` | ``rolled_back`` | ``control`` |
``backtest_only`` | ``unavailable``.

No peeking (``docs/experiments/README.md`` Rules, ``lab_README.md``, M1): the scoreboard
shows exactly what the Experiments and Rule Tests screens show and nothing more.
Rule-study, shadow, rule-arm, lab, O1 and A1 rows carry counts and status only: ``realized_pnl``
is null with a reason and a verdict appears only from a study's FROZEN read. A lab row's
``backtest`` block is such a read (final, never the running paper comparison). A module
sleeve's realized P&L is shown only once M1's read is frozen (the hub's pre-freeze rate
metrics cover already-seen trips and stay out of this page). A source that cannot be read
degrades its own section to an explicit reason; nothing is guessed, and a missing value is
null, never 0 (CONSTRAINT #4). Nothing here raises (CONSTRAINT #6) and nothing writes.

Dependency-light at import (stdlib only); every project import is lazy, inside a function
(``tests/test_pilots_strategy_matrix.py`` allowlist).
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = ["compute_lab_scoreboard", "build_scoreboard", "SECTIONS", "STATUSES", "NO_PEEK_NOTE"]

SECTIONS: Tuple[Tuple[str, str, str], ...] = (
    ("main_pipeline", "Main pipeline",
     "The live paper strategy. Its closed trades are the paper track record."),
    ("forward_test", "Forward tests",
     "Every variant of the SPY timing strategies, paper-traded as its own sleeve and compared with its backtest."),
    ("module_sleeve", "Module sleeves",
     "Each signal module's top picks against a seeded random-entry control (study M1)."),
    ("rule_study", "Rule studies",
     "Pre-registered studies of one trading rule each, run as zero-capital shadow legs and, for entry rules, paper sleeves."),
    ("lab", "Paper lab",
     "The lab's pre-registered strategy studies in their own paper ledger, against shared controls."),
    ("standalone_study", "Options, agent and forecast studies",
     "Pre-registered studies outside the lab: selling SPY options, an AI agent's stock picks, and two forecast studies."),
)
STATUSES = ("collecting", "not_started", "skipped", "paused", "ready", "decided", "adopted",
            "rolled_back", "control", "backtest_only", "unavailable")

NO_PEEK_NOTE = ("Paper results: rule-study, lab, options, agent and forecast rows show counts and status only. "
                "Outcomes, arm comparisons and P&L stay hidden until each study's pre-registered read is frozen (docs/experiments/README.md Rules, "
                "lab_README.md). A saved paper read is shown on its row. A lab row's backtest result is shown once it is final; "
                "module-sleeve P&L stays hidden until M1's read is frozen.")
SAVED_PNL_REASON = "not shown on this row; see the saved read below"
UNREADABLE_READ_REASON = "the saved reads cannot be read, so no date or status is claimed"
NOT_SAVED_REASON = ("this date has arrived and no read is saved yet: the nightly job saves it on its first pass after that "
                    "day's close, and its lab alert says why if it has to wait")
STUDY_PNL_REASON = ("withheld: per-arm results exist only in the study's frozen read (Rule Tests); "
                    "counts and status only before it")
BACKTEST_ONLY_PNL_REASON = "backtest only: no paper sleeve, so no paper P&L"
LAB_PNL_REASON = ("paper result withheld until the group's pre-registered read "
                  "(docs/experiments/lab_README.md, no-peeking rule)")
STANDALONE_PNL_REASON = "withheld until the study's pre-registered read; counts and status only before it"
M1_PNL_REASON = ("withheld until M1's read is frozen (docs/experiments/m1_module_sleeves.md, "
                 "operator answer 5); counts only")

# Master switches read (read-only) for each section.
_SWITCHES: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "main_pipeline": (),
    "forward_test": (("FORWARD_TEST_ENABLED", "Forward-test sleeves"),),
    "module_sleeve": (("MODULE_SLEEVES_ENABLED", "Module sleeves"),),
    "rule_study": (("RULE_STUDIES_ENABLED", "Rule-study shadow ledger"),
                   ("RULE_ARM_SLEEVES_ENABLED", "Entry-rule paper sleeves")),
    "lab": (("PAPER_LAB_LEDGER_ENABLED", "Lab ledger"), ("LAB_SLEEVES_ENABLED", "Lab sleeves")),
    "standalone_study": (("OPTIONS_SHADOW_ENABLED", "Options study"), ("AGENT_PAPER_ENABLED", "Agent test")),
}


# ---------------------------------------------------------------------------
# small pure helpers
# ---------------------------------------------------------------------------
def _fin(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _count(v: Any) -> Optional[int]:
    f = _fin(v)
    if f is None or f < 0 or f != int(f):
        return None
    return int(f)


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _join(*parts: Optional[str]) -> Optional[str]:
    kept = [p for p in parts if p]
    return "; ".join(kept) if kept else None


def _json_safe(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _iso_date(v: Any) -> Optional[str]:
    """``YYYY-MM-DD`` of an ISO date / datetime string, else None."""
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10]).isoformat()
    except ValueError:
        return None


def _readable(date_: Optional[str] = None, kind: Optional[str] = None, latest: Optional[str] = None,
              reason: Optional[str] = None) -> Dict[str, Any]:
    return {"date": _iso_date(date_), "kind": kind, "latest": _iso_date(latest), "reason": reason}


def _blank_row(row_id: str, kind: str, label: str, *, group: Optional[str] = None,
               sleeve_id: Optional[str] = None) -> Dict[str, Any]:
    return {
        "id": row_id, "kind": kind, "group": group, "label": label, "sleeve_id": sleeve_id,
        "tests": None,
        "control": None,                 # {id, label, reason} | null
        "is_control": False,
        "status": "collecting", "status_reason": None,
        "n_closed": None, "n_open": None, "n_unit": None, "counts_reason": None,
        "sample": None,                  # {n, planned_n, unit, basis} | null
        "planned": None,                 # a registry's own wording of its planned n
        "realized_pnl": None, "realized_pnl_reason": None,
        "readable_on": _readable(reason="no read date available"),
        "reads": [],                     # [{kind, date}] registered read dates (labs)
        "verdict": None, "verdict_reason": None,
        "skip_reason": None, "skip_note": None, "skip_session_date": None,
        "arms": [],
        "facts": [],                     # [{label, value, reason}] operating counts (O1, A1)
        "backtest": None,                # a lab study's finished backtest (pilots/lab_backtest_results.py)
        "paper_reads": [],               # saved paper reads only (pilots/lab_paper_read_results.py)
        "doc_path": None,
    }


def _hub_rows(ex: Optional[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    return {str(r["sleeve_id"]): r for r in ((ex or {}).get("rows") or [])
            if isinstance(r, Mapping) and r.get("sleeve_id")}


def _section(kind: str, rows: List[Dict[str, Any]], *, available: bool = True, reason: Optional[str] = None,
             extra: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    label, blurb = next((lb, bl) for k, lb, bl in SECTIONS if k == kind)
    out = {"kind": kind, "label": label, "blurb": blurb, "available": available, "reason": reason,
           "switches": [], "rows": rows}
    out.update(extra or {})
    return out


def _sample(n: Any, planned: Any, unit: Optional[str], basis: Optional[str]) -> Optional[Dict[str, Any]]:
    n_, p_ = _count(n), _count(planned)
    if n_ is None and p_ is None:
        return None
    return {"n": n_, "planned_n": p_ if (p_ or 0) > 0 else None, "unit": unit, "basis": basis}


def _hub_counts(row: Dict[str, Any], hub: Optional[Mapping[str, Any]], unit: str = "trades") -> None:
    row["n_unit"] = unit
    if hub is None:
        row["counts_reason"] = "counts unavailable: the Experiments sources could not be read"
        return
    row["n_closed"], row["n_open"] = _count(hub.get("n_closed")), _count(hub.get("n_open"))
    if row["n_closed"] is None or row["n_open"] is None:
        row["counts_reason"] = hub.get("status_reason") or "a count could not be read"


def _hub_status(row: Dict[str, Any], hub: Optional[Mapping[str, Any]]) -> None:
    if hub is None:
        row["status"], row["status_reason"] = "unavailable", "not in the Experiments rows (source unavailable)"
        return
    st = str(hub.get("status") or "unavailable")
    row["status"] = st if st in STATUSES else "unavailable"
    row["status_reason"] = hub.get("status_reason")
    row["is_control"] = row["status"] == "control"


# ---------------------------------------------------------------------------
# section builders (pure: payloads in, section out)
# ---------------------------------------------------------------------------
def _main_section(ex: Optional[Mapping[str, Any]], ex_err: Optional[str]) -> Dict[str, Any]:
    hub = _hub_rows(ex).get("main_pipeline")
    row = _blank_row("main_pipeline", "main_pipeline", "main_pipeline", sleeve_id="main_pipeline")
    row["tests"] = ("The live paper strategy: every pipeline decision, sized and gated as in production. "
                    "Its closed trades are the paper track record.")
    row["control"] = {"id": None, "label": None, "reason": "no control: it is the live strategy"}
    _hub_status(row, hub)
    _hub_counts(row, hub)
    tr = (ex or {}).get("track_record") or {}
    row["n_closed"] = _count(tr.get("closed")) if tr.get("closed") is not None else row["n_closed"]
    row["sample"] = _sample(row["n_closed"], tr.get("target"), "trades",
                            "paper track-record target (the freeze count)")
    if hub is not None:
        row["realized_pnl"] = _fin(hub.get("total_realized_pnl"))
        if row["realized_pnl"] is None:
            row["realized_pnl_reason"] = hub.get("metrics_reason") or "realized P&L unavailable"
        else:
            row["realized_pnl_reason"] = (f"over {hub.get('metrics_n')} closed round trips (paper_outcomes)"
                                          if hub.get("metrics_n") is not None else None)
    else:
        row["realized_pnl_reason"] = "paper outcomes unavailable"
    pace = tr.get("kelly_pace") if isinstance(tr.get("kelly_pace"), Mapping) else None
    if pace and pace.get("status") == "projected" and pace.get("projected_date"):
        # The target is the live freeze count, never a re-typed literal (br010).
        target = _count(tr.get("target"))
        target_txt = f"the {target}-trade target" if target is not None else "the track-record target"
        row["readable_on"] = _readable(pace.get("projected_date"), "kelly_sample",
                                       reason=f"the date the Kelly sample is projected to fill; {target_txt} "
                                              "itself has no projected date (no pace model)")
    else:
        why = (pace or {}).get("reason") or tr.get("reason") or "no pace projection available"
        row["readable_on"] = _readable(None, "kelly_sample",
                                       reason=f"no projected date: {why}")
    row["doc_path"] = None
    reason = ex_err if ex is None else None
    return _section("main_pipeline", [row], available=ex is not None, reason=reason)


def _forward_section(ex: Optional[Mapping[str, Any]], ex_err: Optional[str]) -> Dict[str, Any]:
    if ex is None:
        return _section("forward_test", [], available=False, reason=ex_err or "experiments unavailable")
    rows = []
    for hub in (r for r in ex.get("rows") or [] if isinstance(r, Mapping) and r.get("family") == "forward_test"):
        sid = str(hub["sleeve_id"])
        group = hub.get("group")
        row = _blank_row(sid, "forward_test", sid, group=group, sleeve_id=sid)
        row["tests"] = (f"Whether the {sid.split('/')[-1]} variant of the {group or 'SPY timing'} strategy, "
                        "paper-traded as its own sleeve, earns what its backtest said.")
        row["control"] = {"id": None, "label": "its own backtest", "reason": (hub.get("control") or {}).get("reason")}
        _hub_status(row, hub)
        _hub_counts(row, hub)
        row["sample"] = _sample(hub.get("n_closed"), hub.get("n_needed"), "trades", hub.get("n_needed_basis"))
        row["realized_pnl"] = _fin(hub.get("total_realized_pnl"))
        if row["realized_pnl"] is None:
            row["realized_pnl_reason"] = hub.get("metrics_reason") or "realized P&L unavailable"
        row["readable_on"] = _readable(hub.get("eta_date"), "min_sample",
                                       reason=hub.get("eta_reason") or "no pre-registered read date")
        rows.append(row)
    src = (ex.get("sources") or {}).get("forward_tests") or {}
    reason = None if src.get("ok", True) else f"forward-test ledger: {src.get('reason')}"
    return _section("forward_test", rows, available=True, reason=reason)


def _module_section(ex: Optional[Mapping[str, Any]], ex_err: Optional[str],
                    targets: Optional[Mapping[str, Any]], targets_err: Optional[str]) -> Dict[str, Any]:
    if ex is None:
        return _section("module_sleeve", [], available=False, reason=ex_err or "experiments unavailable")
    m1 = ex.get("m1") if isinstance(ex.get("m1"), Mapping) else {}
    frozen = m1.get("read_state") == "frozen"
    planned_skips = (targets or {}).get("sleeves") if isinstance(targets, Mapping) else None
    skip_session = (targets or {}).get("session_date") if isinstance(targets, Mapping) else None
    skip_note = (f"module sleeve targets unreadable: {targets_err}" if targets_err
                 else (targets or {}).get("note") if isinstance(targets, Mapping) else None)
    prog = m1.get("progress") if isinstance(m1.get("progress"), Mapping) else {}
    read_point = prog.get("read_point") if isinstance(prog.get("read_point"), Mapping) else {}
    ctrl_eta = prog.get("control_eta") if isinstance(prog.get("control_eta"), Mapping) else {}
    m1_read = m1.get("read") if isinstance(m1.get("read"), Mapping) else {}
    if frozen:
        readable = _readable(m1_read.get("read_day"), "frozen", m1.get("hard_stop"),
                             reason="M1's read is frozen (report only; nothing was adopted)")
    else:
        date_ = read_point.get("read_day") or ctrl_eta.get("eta_date")
        why = None if date_ else (ctrl_eta.get("eta_unavailable_reason") or m1.get("read_state_detail")
                                  or "the control has too few trips to project the read")
        readable = _readable(date_, "read_point" if read_point.get("read_day") else "projected",
                             m1.get("hard_stop"), reason=why)
    rows = []
    for hub in (r for r in ex.get("rows") or [] if isinstance(r, Mapping) and r.get("family") == "module_sleeve"):
        sid = str(hub["sleeve_id"])
        mod = sid.split("/", 1)[-1]
        row = _blank_row(sid, "module_sleeve", sid, group="module sleeves", sleeve_id=sid)
        row["tests"] = (f"Whether the {mod} signal module's top-scored names beat random entries."
                        if mod != "control_random"
                        else "The seeded random-entry control every module sleeve is compared with.")
        _hub_status(row, hub)
        _hub_counts(row, hub)
        ctl = hub.get("control") or {}
        row["control"] = ({"id": None, "label": "this row is the control", "reason": ctl.get("reason")}
                          if row["is_control"]
                          else {"id": ctl.get("sleeve_id"), "label": ctl.get("sleeve_id"), "reason": ctl.get("reason")})
        row["sample"] = _sample(hub.get("m1_trips"), m1.get("planned_n"), "trades",
                                "M1 qualifying trips toward the planned n per sleeve "
                                "(docs/experiments/m1_module_sleeves.md)")
        row["planned"] = (f"{m1.get('planned_n')} trips per sleeve (floor {m1.get('floor_n')})"
                          if m1.get("planned_n") is not None else None)
        row["readable_on"] = dict(readable)
        row["doc_path"] = m1.get("doc_path")
        if frozen:
            row["realized_pnl"] = _fin(hub.get("total_realized_pnl"))
            if row["realized_pnl"] is None:
                row["realized_pnl_reason"] = hub.get("metrics_reason") or "realized P&L unavailable"
            row["verdict"], row["verdict_reason"] = hub.get("verdict"), hub.get("verdict_reason")
        else:
            row["realized_pnl_reason"] = M1_PNL_REASON
        skip = (planned_skips or {}).get(sid) if isinstance(planned_skips, Mapping) else None
        row["skip_reason"] = str(skip) if skip else None
        row["skip_session_date"] = skip_session if skip else None
        row["skip_note"] = skip_note if (targets_err or not skip) and skip_note else None
        traded = bool(row["n_closed"]) or bool(row["n_open"])
        if skip and row["status"] == "collecting" and not traded and row["n_closed"] is not None:
            row["status"] = "skipped"
            row["status_reason"] = _join(f"latest session{f' ({skip_session})' if skip_session else ''}: {skip}",
                                         "no position has been opened yet")
        rows.append(row)
    src = (ex.get("sources") or {}).get("module_sleeve_targets") or {}
    reason = None
    if targets_err or not src.get("ok", True):
        reason = f"skip reasons unavailable: {targets_err or src.get('reason')}"
    study = {"study_id": m1.get("study_id"), "read_state": m1.get("read_state"),
             "read_state_detail": m1.get("read_state_detail"), "hard_stop": m1.get("hard_stop"),
             "planned_n": m1.get("planned_n"), "floor_n": m1.get("floor_n"),
             "first_entry_date": m1.get("first_entry_date"), "doc_path": m1.get("doc_path")}
    return _section("module_sleeve", rows, available=True, reason=reason, extra={"study": study})


def _study_status(card: Mapping[str, Any], hub_arm_rows: List[Mapping[str, Any]], now: datetime) -> Tuple[str, Optional[str]]:
    rs = card.get("read_state")
    detail = card.get("read_state_detail")
    arm_status = {str(r.get("status")) for r in hub_arm_rows}
    if "adopted" in arm_status:
        return "adopted", detail
    if "rolled_back" in arm_status:
        return "rolled_back", detail
    if rs == "frozen":
        return "decided", detail
    if rs in ("data_unavailable", "frozen_unreadable"):
        return "unavailable", detail
    starts = (card.get("preregistered") or {}).get("starts_at") if isinstance(card.get("preregistered"), Mapping) else None
    try:
        started = datetime.fromisoformat(str(starts).replace("Z", "+00:00")) if starts else None
    except ValueError:
        started = None
    if started is not None and started.tzinfo is not None and started > now.astimezone(timezone.utc):
        return "not_started", f"study starts {started.isoformat()}"
    if rs in ("read_point_reached_unfrozen", "read_pending"):
        return "ready", detail
    if card.get("paused"):
        return "paused", card.get("pause_reason") or "paused"
    return "collecting", None


def _control_label(card: Mapping[str, Any], pre: Mapping[str, Any], control_arm: Any) -> str:
    """The control arm's label: its REGISTERED value, never the live setting
    shown as the arm's value (batch review 13, br007). The live value of
    ``control_setting`` is added, labelled as live, only when it differs --
    exactly the paused (``control_setting_changed``) case the operator reads
    this label in. A sizing study's arm values are the identity-only ATR
    multiple, not the control setting's value, so there the live setting is
    shown on its own, labelled live."""
    setting = pre.get("control_setting")
    live = _fin(card.get("live_control_value"))
    label = f"arm {control_arm}"
    if not setting:
        return label
    arms = pre.get("arms") if isinstance(pre.get("arms"), Mapping) else {}
    registered = _fin(arms.get(control_arm)) if str(card.get("kind") or "exit") != "sizing" else None
    if registered is None:
        return label + f"; live {setting}: " + (f"{live:g}" if live is not None else "unavailable")
    label += f" = {setting} {registered:g}"
    if live is None:
        return label + " (live value unavailable)"
    if abs(live - registered) > 1e-9:
        label += f" (live: {live:g}, differs)"
    return label


def _study_row(card: Mapping[str, Any], hub_rows: Mapping[str, Mapping[str, Any]], now: datetime) -> Dict[str, Any]:
    study_id = str(card.get("study_id"))
    pre = card.get("preregistered") if isinstance(card.get("preregistered"), Mapping) else {}
    frozen = card.get("read_state") == "frozen" and isinstance(card.get("frozen_read"), Mapping)
    title = card.get("title") or study_id
    row = _blank_row(study_id, "rule_study", str(title), group=str(card.get("kind") or "rule study"))
    row["doc_path"] = card.get("doc_path")
    arm_ids = list((pre.get("arms") or {}).keys()) if isinstance(pre.get("arms"), Mapping) else []
    shadow = {a: hub_rows.get(f"shadow/{study_id}/{a}") for a in arm_ids}
    paper = {a: hub_rows.get(f"rulearm/{study_id}/{a}") for a in arm_ids}
    control_arm = pre.get("control_arm")
    row["tests"] = f"{title}. Control arm {control_arm}." if control_arm else str(title)
    row["control"] = ({"id": f"{study_id}/{control_arm}",
                       "label": _control_label(card, pre, control_arm),
                       "reason": "arm comparison is read only from the frozen read (Rule Tests)"}
                      if control_arm else
                      {"id": None, "label": None, "reason": "study has no control arm registered"})
    row["status"], row["status_reason"] = _study_status(card, [r for r in shadow.values() if r], now)
    # Counts: the control arm's shadow legs (the read counts what the arms share); per-arm in `arms`.
    c_hub = shadow.get(control_arm) if control_arm else None
    row["n_unit"] = "legs"
    if c_hub is not None:
        row["n_closed"], row["n_open"] = _count(c_hub.get("n_closed")), _count(c_hub.get("n_open"))
    if row["n_closed"] is None or row["n_open"] is None:
        row["counts_reason"] = "shadow leg counts unreadable" if card.get("read_state") != "data_unavailable" \
            else (card.get("read_state_detail") or "study data unavailable")
    eta = card.get("sample_eta") if isinstance(card.get("sample_eta"), Mapping) else {}
    st_eta = eta.get("study") if isinstance(eta.get("study"), Mapping) else {}
    if st_eta:
        row["sample"] = _sample(st_eta.get("n"), st_eta.get("planned_n"), eta.get("unit") or st_eta.get("unit"),
                                f"pre-registered {eta.get('planned_n_field') or 'planned n'} (read point)")
    if frozen:
        fr = card["frozen_read"]
        row["readable_on"] = _readable(fr.get("today_et"), "frozen", st_eta.get("hard_stop_date"),
                                       reason="the read is frozen; results are on Rule Tests")
    elif st_eta.get("reached"):
        row["readable_on"] = _readable(None, "read_point", st_eta.get("hard_stop_date"),
                                       reason="read point reached; the next daily report freezes the read")
    else:
        row["readable_on"] = _readable(st_eta.get("eta_date"), "projected", st_eta.get("hard_stop_date"),
                                       reason=None if st_eta.get("eta_date") else
                                       (st_eta.get("eta_unavailable_reason") or "no projected read date"))
    row["realized_pnl_reason"] = STUDY_PNL_REASON
    results = (card["frozen_read"].get("results") if frozen and isinstance(card["frozen_read"].get("results"), Mapping)
               else {})
    for a in arm_ids:
        h, p = shadow.get(a), paper.get(a)
        res = results.get(a) if isinstance(results, Mapping) else None
        row["arms"].append({
            "arm": str(a), "role": "control" if a == control_arm else "treatment",
            "n_closed": _count((h or {}).get("n_closed")), "n_open": _count((h or {}).get("n_open")),
            "n_unit": "legs",
            "paper_sleeve": ({"sleeve_id": p.get("sleeve_id"), "n_closed": _count(p.get("n_closed")),
                              "n_open": _count(p.get("n_open"))} if p else None),
            # A verdict exists only in the frozen read (no peeking).
            "verdict": (res or {}).get("verdict") if isinstance(res, Mapping) else None,
            "verdict_reason": (res or {}).get("verdict_reason") if isinstance(res, Mapping) else None,
            "status": (h or {}).get("status"),
        })
    return row


#: Queue states that are genuinely waiting to start. Every other state
#: (activation_* or an active study with no card) is ``unavailable`` (br009).
_QUEUE_NOT_STARTED_STATES = ("queued", "due")


def _queued_row(q: Mapping[str, Any]) -> Dict[str, Any]:
    sid = str(q.get("study_id"))
    row = _blank_row(sid, "rule_study", str(q.get("title") or sid), group="queued")
    row["doc_path"] = q.get("doc_path")
    row["tests"] = str(q.get("title") or sid)
    state = str(q.get("state") or "queued")
    reasons = [r for r in (q.get("reasons") or []) if r] or ([q["reason"]] if q.get("reason") else [])
    detail = f"queue state {state}" + (f": {'; '.join(reasons)}" if reasons else "")
    if state in _QUEUE_NOT_STARTED_STATES:
        row["status"], row["status_reason"] = "not_started", detail
    elif state == "active":
        # Activated, but no study card was built for it: it may hold a slot
        # while nothing reports its collection (br009).
        row["status"] = "unavailable"
        row["status_reason"] = f"{detail}; active but no study card could be built (check Rule Tests)"
    else:
        # activation_unreadable / _stale / _orphan, or an unknown state: a
        # broken activation that holds a slot and collects nothing
        # (RUNBOOK 3.27), never "not started" (br009).
        row["status"] = "unavailable"
        row["status_reason"] = f"{detail}; the activation needs operator attention (RUNBOOK 3.27)"
    row["control"] = {"id": None, "label": None, "reason": "set when the study activates"}
    row["readable_on"] = _readable(None, None, reason="not collecting yet: no read date until the study activates")
    row["realized_pnl_reason"] = STUDY_PNL_REASON
    row["n_unit"] = "legs"
    row["counts_reason"] = "the study has not started: no shadow legs"
    return row


def _rule_section(ex: Optional[Mapping[str, Any]], rs: Optional[Mapping[str, Any]], rs_err: Optional[str],
                  now: datetime) -> Dict[str, Any]:
    if rs is None:
        return _section("rule_study", [], available=False, reason=rs_err or "rule studies unavailable")
    hub_rows = _hub_rows(ex)
    cards = [c for c in (rs.get("studies") or []) if isinstance(c, Mapping) and c.get("study_id")]
    rows: List[Dict[str, Any]] = []
    for card in cards:
        try:
            rows.append(_study_row(card, hub_rows, now))
        except Exception as exc:  # noqa: BLE001 -- one study never blanks the rest
            logger.warning("lab scoreboard: study %s failed: %s", card.get("study_id"), exc)
            r = _blank_row(str(card.get("study_id")), "rule_study", str(card.get("title") or card.get("study_id")))
            r["status"], r["status_reason"] = "unavailable", f"study row failed: {_err(exc)}"
            rows.append(r)
    have = {r["id"] for r in rows}
    for q in rs.get("queue") or []:
        if isinstance(q, Mapping) and q.get("study_id") and str(q["study_id"]) not in have:
            rows.append(_queued_row(q))
    reasons = []
    if rs.get("error"):
        reasons.append(str(rs["error"]))
    if rs.get("queue_error"):
        reasons.append(str(rs["queue_error"]))
    if ex is None:
        reasons.append("paper-sleeve and shadow counts need the Experiments sources, which could not be read")
    slots = rs.get("slots") if isinstance(rs.get("slots"), Mapping) else None
    return _section("rule_study", rows, available=True, reason=_join(*reasons),
                    extra={"slots": ({"max": slots.get("max"), "held": slots.get("held")} if slots else None)})


def _lab_arm(sid: str, role: str, hub: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    return {"arm": sid.rsplit("/", 1)[-1], "sleeve_id": sid, "role": role,
            "n_closed": _count((hub or {}).get("n_closed")), "n_open": _count((hub or {}).get("n_open")),
            "n_unit": "trades", "status": (hub or {}).get("status"),
            "status_reason": (hub or {}).get("status_reason")}


def _lab_status(arms: List[Mapping[str, Any]], backtest_only: bool, reg_reason: Optional[str]) -> Tuple[str, Optional[str]]:
    if backtest_only:
        return "backtest_only", "backtest only: this study has no paper sleeve"
    sts = [a.get("status") for a in arms]
    first_reason = next((a.get("status_reason") for a in arms if a.get("status_reason")), None)
    if not arms or all(s is None for s in sts):
        return "unavailable", reg_reason or "the lab ledger could not be read"
    if "collecting" in sts:
        return "collecting", first_reason
    if "unavailable" in sts:
        return "unavailable", first_reason
    # A control arm says nothing about the study: it has started once an arm under test has.
    tested = [a for a in arms if a.get("status") != "control"]
    if tested and all(a.get("status") == "not_started" for a in tested):
        return "not_started", next((a.get("status_reason") for a in tested if a.get("status_reason")), None)
    if all(s == "control" for s in sts):
        return "control", first_reason
    if "ready" in sts:
        return "ready", first_reason
    return str(next(s for s in sts if s)), first_reason


def _apply_decision(row: Dict[str, Any], rec: Optional[Mapping[str, Any]]) -> None:
    """A study that has not traded yet, once its one-time gate decision exists: say what was
    decided, not what the registry planned. Only the arms with no trade take the new wording."""
    if row["status"] != "not_started" or not isinstance(rec, Mapping):
        return
    if rec.get("trades") is True:
        status, why = "not_started", ("passed its gate; waiting for its first fill day"
                                      + (f", on or after {rec['start']}" if rec.get("start") else ""))
    else:
        status, why = "skipped", f"does not paper trade: {rec.get('reason') or 'its gate decision'}"
    row["status"], row["status_reason"] = status, why
    for a in row["arms"]:
        if a.get("status") == "not_started":
            a["status"], a["status_reason"] = status, why


def _sum_counts(arms: List[Mapping[str, Any]], key: str) -> Optional[int]:
    vals = [a.get(key) for a in arms]
    if not vals or any(v is None for v in vals):
        return None
    return int(sum(vals))


def _record_reads(rec: Mapping[str, Any]) -> List[Dict[str, str]]:
    """The read dates an eligibility record carries (moved from the registered
    ones by the dates-move rule), in fidelity-then-edge order."""
    return [{"kind": k, "date": str(rec[f])} for k, f in (("fidelity read", "fidelity_read"),
                                                          ("edge read", "edge_read")) if rec.get(f)]


def _lab_reads(st: Any, decided: Optional[Mapping[str, Any]], decided_err: Optional[str]
               ) -> Tuple[List[Dict[str, str]], Optional[str], bool]:
    """The study's read dates, why it has none yet, and whether the dates come
    from its eligibility record (moved from the actual start) rather than the
    registry (planned).

    A group that starts at its first fill after its read freezes
    (``start_rule``, operator decision 3, 2026-11-30) has dates only once
    eligibility decided it: its record's moved reads. Any other group shows its
    registered dates until it is decided; once decided, a record that moved its
    reads (its read froze after the lab start: the dates-move rule) wins, and a
    group decided not to paper trade has no paper read at all (batch review 16
    br020)."""
    rec = decided.get(st.group) if isinstance(decided, Mapping) else None
    if not getattr(st, "start_rule", None):
        if isinstance(rec, Mapping):
            if rec.get("trades") is not True:
                return [], f"does not paper trade: {rec.get('reason') or 'its gate decision'}", False
            moved = _record_reads(rec)
            if moved:
                return moved, None, True
        return ([{"kind": k, "date": d} for k, d in (("fidelity read", st.fidelity_read),
                                                      ("edge read", st.edge_read)) if d], None, False)
    if decided is None:
        return [], f"start and reads unknown: {decided_err or 'eligibility unavailable'}", False
    if rec is None:
        return [], f"not decided yet: {st.start_rule}", False
    if rec.get("trades") is not True:
        return [], f"does not paper trade: {rec.get('reason') or 'its gate decision'}", False
    reads = _record_reads(rec)
    return reads, (None if reads else "its eligibility record has no read dates"), bool(reads)


#: Days named on the lab section's price-check line; ``open`` is always the full count.
MAX_PRICE_CASES = 10


def _price_checks(payload: Optional[Mapping[str, Any]], err: Optional[str]) -> Dict[str, Any]:
    """Days on which a stock's adjusted and as-traded prices disagree (``data/eod_jump_check.py``),
    with how many stocks were checked at all, so "none found" is never read as "all clean"."""
    if payload is None:
        return {"open": None, "unmeasured": None, "checked": None, "pending": None, "latest_checked_at": None, "cases": [],
                "reason": err or "the price checks could not be read"}
    cov, found = payload.get("coverage") or {}, list(payload.get("cases") or [])
    # ``unmeasured``: open days on a stock whose trading volume could not be judged; not in ``open``.
    return {"open": len(found), "unmeasured": _count(cov.get("open_unmeasured")), "checked": _count(cov.get("checked")), "pending": _count(cov.get("pending")),
            "latest_checked_at": cov.get("latest_checked_utc"), "reason": None,
            "cases": [{"symbol": str(c.get("symbol")), "date": _iso_date(c.get("date")),
                       "adj_return": _fin(c.get("adj_return")), "raw_return": _fin(c.get("raw_return"))}
                      for c in found[:MAX_PRICE_CASES]]}


def _apply_paper_reads(row: Dict[str, Any], info: Mapping[str, Any], today: str) -> None:
    """Show a lab group's saved reads, and replace its dates with those of the reads still to come."""
    saved = list(info.get("saved") or [])
    row["paper_reads"] = saved
    if any(b.get("kind") == "edge" for b in saved):
        row["realized_pnl_reason"] = SAVED_PNL_REASON
    outcome = info.get("edge_outcome")
    # "paused" and "unavailable" are operational warnings and stay; "not started" would contradict a final read.
    if outcome in ("adopt", "drop") and row["status"] in ("collecting", "ready", "not_started"):
        row["status"] = "decided"
        row["status_reason"] = f"its 12-month read says {outcome}; nothing changes by itself"
    due = info.get("due")
    if due is None:
        return
    pending = sorted((d, k) for k, d in (("fidelity read", due.get("fidelity")), ("edge read", due.get("edge"))) if d)
    row["reads"] = [{"kind": k, "date": d} for d, k in pending]
    note = info.get("note")
    if not pending:
        row["readable_on"] = _readable(reason=note or ("every registered read is saved, below" if saved
                                                       else "no paper read planned"))
        return
    day, kind = pending[0]
    if day < today:
        why = NOT_SAVED_REASON
    else:
        why = info.get("why") or row["readable_on"].get("reason") or "planned"
    row["readable_on"] = _readable(day, kind, pending[-1][0], reason=_join(why, note))


def _lab_section(ex: Optional[Mapping[str, Any]], ex_err: Optional[str], now: datetime,
                 decided: Optional[Mapping[str, Any]] = None, decided_err: Optional[str] = None,
                 backtests: Optional[Mapping[str, Any]] = None, backtests_err: Optional[str] = None,
                 prices: Optional[Mapping[str, Any]] = None, prices_err: Optional[str] = None,
                 paper: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    from execution import lab_registry as lr
    from pilots import lab_backtest_results as lbr
    from shared.market_hours import et_session_date

    hub_rows = _hub_rows(ex)
    ledger = ((ex or {}).get("ledgers") or {}).get("lab") if ex is not None else None
    reg_reason = (None if ex is not None else (ex_err or "experiments unavailable"))
    rows: List[Dict[str, Any]] = []
    for st in lr.LAB_STUDIES:
        row = _blank_row(st.study_id, "lab", f"{st.study_id}: {st.title}", group="studies")
        row["doc_path"] = st.doc_path
        arms = [_lab_arm(f"{lr.LAB_PREFIX}{st.group}/{a.arm}", a.role, hub_rows.get(f"{lr.LAB_PREFIX}{st.group}/{a.arm}"))
                for a in st.arms]
        row["arms"] = arms
        names = " vs ".join(f"{a.arm}" for a in st.arms) if st.arms else "backtest only"
        row["tests"] = f"{st.title} ({names})."
        ctl = st.primary_control
        row["control"] = ({"id": ctl, "label": ctl, "reason": "paper results are read against it at the pre-registered read; "
                                                              "no comparison before"}
                          if ctl else {"id": None, "label": None, "reason": "no paper control: backtest only"})
        row["status"], row["status_reason"] = _lab_status(arms, st.status == lr.STATUS_BACKTEST_ONLY, reg_reason)
        if st.status == lr.STATUS_PROPOSED and row["status"] == "not_started" and st.needs_operator_ok:
            row["status_reason"] = f"proposed: {st.needs_operator_ok}"
        _apply_decision(row, (decided or {}).get(st.group))
        row["n_unit"] = "trades"
        if st.arms:
            row["n_closed"], row["n_open"] = _sum_counts(arms, "n_closed"), _sum_counts(arms, "n_open")
            if row["n_closed"] is None or row["n_open"] is None:
                row["counts_reason"] = reg_reason or "lab ledger counts unavailable"
        else:
            row["counts_reason"] = "no paper sleeve"
        row["planned"] = st.planned_n
        row["backtest"] = ((backtests or {}).get(st.group)
                           or lbr.unavailable(backtests_err or "the saved backtests could not be read"))
        row["realized_pnl_reason"] = LAB_PNL_REASON if st.arms else BACKTEST_ONLY_PNL_REASON
        reads, no_reads_reason, from_record = _lab_reads(st, decided, decided_err)
        row["reads"] = reads
        today = now.astimezone(timezone.utc).date()
        upcoming = [r for r in reads if date.fromisoformat(r["date"]) >= today]
        latest = reads[-1]["date"] if reads else None
        if upcoming:
            row["readable_on"] = _readable(upcoming[0]["date"], upcoming[0]["kind"], latest,
                                           reason=("set from the actual start; " if from_record else "planned; ")
                                           + lr.DATES_MOVE_RULE[0].lower() + lr.DATES_MOVE_RULE[1:])
        elif reads:
            row["readable_on"] = _readable(None, None, latest, reason="every planned read date has passed")
        elif no_reads_reason:
            row["readable_on"] = _readable(None, None, None, reason=no_reads_reason)
        else:
            row["readable_on"] = _readable(None, None, None, reason="no paper read planned")
        info = ((paper or {}).get("lab") or {}).get(st.group)
        if info:
            _apply_paper_reads(row, info, et_session_date(now).isoformat())
        rows.append(row)
    for c in lr.SHARED_CONTROLS:
        hub = hub_rows.get(c.sleeve_id)
        row = _blank_row(c.sleeve_id, "lab", c.sleeve_id, group="controls", sleeve_id=c.sleeve_id)
        row["doc_path"] = lr.LAB_README
        row["tests"] = f"Shared control: {c.description}."
        row["is_control"] = True
        used = sorted(set(c.primary_for) | set(c.secondary_for))
        row["control"] = {"id": None, "label": "this row is the control",
                          "reason": ("primary for " + ", ".join(c.primary_for) if c.primary_for else "sanity floor")
                          + (f"; also used by {', '.join(used)}" if used else "")}
        _hub_status(row, hub)
        row["is_control"] = True
        if hub is not None and row["status"] not in ("not_started", "unavailable", "collecting"):
            row["status"] = "control"
        if hub is None:
            row["status"], row["status_reason"] = "unavailable", reg_reason or "no lab row for this control"
        _hub_counts(row, hub)
        row["realized_pnl_reason"] = LAB_PNL_REASON
        row["readable_on"] = _readable(None, None, None, reason="a shared control has no read of its own")
        rows.append(row)
    reason = None
    if ex is None:
        reason = reg_reason
    elif isinstance(ledger, Mapping) and ledger.get("available") is False:
        reason = f"lab ledger unavailable: {ledger.get('reason')}"
    elif isinstance(ledger, Mapping) and ledger.get("started") is not True:
        reason = ledger.get("reason") or "the lab ledger has not started"
    extra = {"ledger": ({"started": ledger.get("started"), "start_date": ledger.get("start_date"),
                         "arm_cash": ledger.get("arm_cash")} if isinstance(ledger, Mapping) else None),
             "price_checks": _price_checks(prices, prices_err)}
    return _section("lab", rows, available=True, reason=reason, extra=extra)


# ---------------------------------------------------------------------------
# O1 (options shadow book) and A1 (agent paper test)
# ---------------------------------------------------------------------------
_CALENDAR_UNKNOWN = "the market calendar could not be read"


def _fact(label: str, value: Any, detail: Optional[str] = None, reason: Optional[str] = None) -> Dict[str, Any]:
    """One operating count. A value that is not a count is null with a reason, never 0."""
    n = _count(value)
    if n is None:
        return {"label": label, "value": None, "reason": reason or "could not be read"}
    return {"label": label, "value": n, "reason": detail}


def _some_dates(days: Any) -> Optional[str]:
    """The newest five of a list of ISO dates, for a fact's detail line."""
    kept = [str(d) for d in days or []]
    if not kept:
        return None
    return ("latest: " if len(kept) > 5 else "") + ", ".join(kept[-5:])


def _standalone_arm(arm: str, role: str, counts: Optional[Mapping[str, Any]], closed: str, open_: str) -> Dict[str, Any]:
    return {"arm": arm, "role": role, "n_closed": _count((counts or {}).get(closed)),
            "n_open": _count((counts or {}).get(open_)), "n_unit": "trades", "status": None,
            "status_reason": None, "paper_sleeve": None, "verdict": None, "verdict_reason": None}


def _standalone_unavailable(row: Dict[str, Any], err: Optional[str]) -> Dict[str, Any]:
    why = err or "the study's records could not be read"
    row["status"], row["status_reason"] = "unavailable", why
    row["counts_reason"] = "counts unavailable: the study's records could not be read"
    row["readable_on"] = _readable(reason="unknown: the study's records could not be read")
    return row


def _options_row(st: Optional[Mapping[str, Any]], err: Optional[str], enabled: Optional[bool],
                 today: date) -> Dict[str, Any]:
    from execution import options_shadow_rules as rules

    row = _blank_row("O1", "standalone_study", "O1: selling SPY options (no cash, no orders)")
    row["tests"] = ("Whether selling SPY puts, or put spreads, at real quoted prices earns more per trade than "
                    "holding SPY shares with the same market exposure over the same days.")
    row["control"] = {"id": None, "label": "SPY shares with the same exposure",
                      "reason": "fixed when each trade opens, and charged interest on its cost"}
    row["realized_pnl_reason"] = STANDALONE_PNL_REASON
    row["doc_path"] = "docs/experiments/o1_options_shadow.md"
    row["n_unit"] = "trades"
    row["planned"] = f"{rules.READ_PUT_TRADES} closed put trades"
    row["reads"] = [{"kind": "verdict", "date": rules.READ_LATEST.isoformat()}]
    if st is None:
        return _standalone_unavailable(row, err)
    arms = st["arms"]
    row["arms"] = [_standalone_arm(a, "treatment", arms.get(a), "closed", "open") for a in rules.ARMS]
    row["n_closed"], row["n_open"] = _sum_counts(row["arms"], "n_closed"), _sum_counts(row["arms"], "n_open")
    puts = _count((arms.get(rules.ARM_PUT) or {}).get("closed"))
    row["sample"] = _sample(puts, rules.READ_PUT_TRADES, "put trades", "closed put trades needed for the read")
    exited = sum(int(c["exited"]) for c in arms.values())
    span = f"{st['first_session']} to {st['last_session']}" if st["snapshots"] else None
    # The recorder's own misses are lost days, not trade decisions. They also cover days lost
    # before the first snapshot, which ``missing_sessions`` cannot see.
    decisions = [m for m in st["missed"] if m["arm"] in rules.ARMS]
    lost = sorted(set(st["missing_sessions"]) | {m["session"] for m in st["missed"] if m["arm"] not in rules.ARMS})
    unknown = _CALENDAR_UNKNOWN if st.get("calendar_unknown") else None
    row["facts"] = [
        _fact("Days recorded", st["snapshots"], span),
        _fact("Days missed", None if unknown else len(lost), _some_dates(lost), unknown),
        _fact("Decisions missed", len(decisions), _some_dates(sorted({m["session"] for m in decisions}))),
        _fact("Exited, result pending", exited),
    ]
    row["readable_on"] = _readable(None, "verdict", rules.READ_LATEST.isoformat(),
                                   f"after {rules.READ_PUT_TRADES} closed put trades or on the latest date, "
                                   "whichever comes first")
    stuck = len(st["needs_operator"])
    note = (f"{stuck} trade{'s' if stuck != 1 else ''} expired without an official close and "
            f"need{'' if stuck != 1 else 's'} an operator decision" if stuck else None)
    if enabled is False:
        row["status"], row["status_reason"] = "paused", _join("switched off: nothing is recorded or decided", note)
    elif today < rules.START_DATE:
        row["status"] = "not_started"
        row["status_reason"] = _join(f"no trade opens before {rules.START_DATE.isoformat()}",
                                     "option prices are already being recorded" if st["snapshots"] else None, note)
    elif (puts is not None and puts >= rules.READ_PUT_TRADES) or today >= rules.READ_LATEST:
        row["status"], row["status_reason"] = "ready", _join("read point reached; the read has not been run", note)
        row["readable_on"] = _readable(None, "verdict", rules.READ_LATEST.isoformat(), "read point reached")
    else:
        row["status"], row["status_reason"] = "collecting", note
    return row


def _session_after(first: date, sessions: int) -> Optional[date]:
    """The first trading day after ``sessions`` trading days counted from ``first``
    (itself included), or None when the market calendar is unknown."""
    from shared.market_hours import is_nyse_trading_day

    day, left = first, sessions
    for _ in range(sessions * 2 + 30):
        trading = is_nyse_trading_day(day)
        if trading is None:
            return None
        if trading:
            if left <= 0:
                return day
            left -= 1
        day += timedelta(days=1)
    return None


def _agent_row(st: Optional[Mapping[str, Any]], err: Optional[str], enabled: Optional[bool],
               today: date, *, second_look: bool = False) -> Dict[str, Any]:
    from execution.agent_paper_ids import PICKS, TWIN

    row = _blank_row("A1", "standalone_study", "A1: an AI agent's stock picks (paper only)")
    row["tests"] = ("Whether an AI agent that reads the news picks better from the platform's daily candidates than "
                    "simply taking the highest scores.")
    row["control"] = {"id": TWIN, "label": "the twin: same candidates, picked by score",
                      "reason": "same cash, limits and exits; compared only at the pre-registered read"}
    row["realized_pnl_reason"] = STANDALONE_PNL_REASON
    row["doc_path"] = "docs/experiments/a1_agent_picks.md"
    row["n_unit"] = "trades"
    if st is None:
        return _standalone_unavailable(row, err)
    start = date.fromisoformat(str(st["start"]))
    usable, needed, health = int(st["marked_sessions"]), int(st["verdict_at"]), int(st["health_check_at"])
    row["planned"] = (f"{needed} usable days, then a second and last look at {2 * needed} if the first is "
                      f"inconclusive; an operations-only health check after {health}")
    if second_look:   # the first look is saved and was inconclusive: the target is now the second one
        needed *= 2
    row["sample"] = _sample(usable, needed, "usable days", "days on which both arms had a value")
    activity = st.get("activity") or {}
    row["arms"] = [_standalone_arm(name, role, activity.get(name), "closed", "open")
                   for name, role in ((PICKS, "treatment"), (TWIN, "control"))]
    row["n_closed"], row["n_open"] = _sum_counts(row["arms"], "n_closed"), _sum_counts(row["arms"], "n_open")
    if row["n_closed"] is None or row["n_open"] is None:
        row["counts_reason"] = ("no trades before the start" if today < start else
                                f"the agent ledger is {st['activity_error']}" if st.get("activity_error") else
                                "the agent ledger could not be opened, or has not been created yet")
    unknown = _CALENDAR_UNKNOWN if st.get("calendar_unknown") else None

    def days(label: str, values: List[str]) -> Dict[str, Any]:
        return _fact(label, None if unknown else len(values), _some_dates(sorted(values)), unknown)

    no_value = {str(m["date"]) for m in st["null_marks"]} | set(st["missed_marks"])
    no_value.discard(today.isoformat())  # today's value is retried until the close
    row["facts"] = [
        days("Days without a usable value", list(no_value)),
        days("Days without a valid answer", st["missed_decisions"]),
        days("Answers not used", st["decisions_not_used"]),
    ]
    if usable >= needed:
        row["readable_on"] = _readable(None, "verdict", None, "read point reached")
    else:
        marked_today = any(s["date"] == today.isoformat() and s["marked"] for s in st["sessions"])
        first = max(start, today + timedelta(days=1) if marked_today else today)
        dates = {kind: _session_after(first, n - usable)
                 for kind, n in (("health check", health), ("verdict", needed)) if n > usable}
        row["reads"] = [{"kind": k, "date": d.isoformat()} for k, d in dates.items() if d is not None]
        verdict = dates["verdict"]
        row["readable_on"] = _readable(
            verdict.isoformat() if verdict else None, "verdict", None,
            "projected; every day without a usable value moves it a day later" if verdict else _CALENDAR_UNKNOWN)
    if enabled is False:
        row["status"], row["status_reason"] = "paused", "switched off: no picks, orders or exits"
    elif today < start:
        row["status"], row["status_reason"] = "not_started", f"starts {start.isoformat()}"
    elif usable >= needed:
        row["status"], row["status_reason"] = "ready", "read point reached; the read has not been run"
    else:
        row["status"] = "collecting"
        if second_look:
            row["status_reason"] = f"the first look is saved; the second is at {needed} usable days"
    return row


def _forecast_row(s: Mapping[str, Any], today: date) -> Dict[str, Any]:
    """F1 or F2: a forecast study read once by a replay over stored prices. No trades, no arms' figures."""
    row = _blank_row(s["id"], "standalone_study", f"{s['id']}: {s['title']}")
    row["tests"], row["doc_path"] = s["tests"], s["doc_path"]
    row["control"] = {"id": None, "label": s["control"], "reason": None}
    row["realized_pnl_reason"] = "a forecast study: nothing is traded"
    row["counts_reason"] = "a forecast study: no trades"
    row["reads"] = [{"kind": "read", "date": s["read_on"]}]
    past = date.fromisoformat(s["read_on"]) < today
    row["readable_on"] = _readable(None if past else s["read_on"], "read", None,
                                   f"its registered read date was {s['read_on']}" if past else
                                   "its registered read, on or after this date")
    if s["frozen"]:
        row["status"], row["status_reason"] = "decided", "its result is saved; see the study file"
    elif date.fromisoformat(s["read_on"]) <= today:
        row["status"], row["status_reason"] = "ready", "read point reached; the read has not been run"
    else:
        row["status"], row["status_reason"] = "not_started", "scored once, on its read date"
    return row


def _standalone_section(payloads: Mapping[str, Any], errors: Mapping[str, Optional[str]], now: datetime,
                        switches: List[Mapping[str, Any]]) -> Dict[str, Any]:
    from shared.market_hours import et_session_date

    today = et_session_date(now)
    on = {s["setting"]: s["enabled"] for s in switches}
    rows = []
    paper = payloads.get("paper_reads") or {}
    for source, setting, build, key in (("options_shadow", "OPTIONS_SHADOW_ENABLED", _options_row, "o1"),
                                        ("agent_paper", "AGENT_PAPER_ENABLED", _agent_row, "a1")):
        info = paper.get(key) or {}
        kwargs = {"second_look": True} if key == "a1" and info.get("second_look") else {}
        try:
            row = build(payloads.get(source), errors.get(source), on.get(setting), today, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- one study never blanks the other
            logger.warning("lab scoreboard: %s row failed: %s", source, exc)
            row = build(None, _err(exc), on.get(setting), today)
        row["paper_reads"] = list(info.get("saved") or [])
        if info.get("final"):   # a saved final read decides the row, whatever today's counts say
            row["status"], row["status_reason"] = "decided", "its read is saved, below"
            row["readable_on"] = _readable(reason="the read is saved, below")
            row["reads"], row["realized_pnl_reason"] = [], SAVED_PNL_REASON
        elif info.get("unreadable"):   # the nightly reader waits on the damaged file, so no read is due or "not run"
            row["status"], row["status_reason"] = "unavailable", UNREADABLE_READ_REASON
            row["readable_on"], row["reads"] = _readable(reason=UNREADABLE_READ_REASON), []
        rows.append(row)
    err = errors.get("forecast_studies")
    studies = payloads.get("forecast_studies")
    try:
        rows += [_forecast_row(s, today) for s in studies or []]
    except Exception as exc:  # noqa: BLE001 -- never blanks O1 and A1
        logger.warning("lab scoreboard: forecast study rows failed: %s", exc)
        err = _err(exc)
    return _section("standalone_study", rows,
                    reason=f"F1 and F2 could not be listed: {err or 'not loaded'}" if err or studies is None else None)


# ---------------------------------------------------------------------------
# composition
# ---------------------------------------------------------------------------
def _switches(read: Callable[[str], Any]) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {}
    for kind, items in _SWITCHES.items():
        rows = []
        for name, label in items:
            try:
                v = read(name)
            except Exception:  # noqa: BLE001
                v = None
            rows.append({"setting": name, "label": label, "enabled": v if isinstance(v, bool) else None})
        out[kind] = rows
    return out


def _summary(sections: List[Mapping[str, Any]]) -> Dict[str, Any]:
    by_status: Dict[str, int] = {}
    total = 0
    for s in sections:
        for r in s.get("rows") or []:
            if r.get("is_control"):
                continue
            total += 1
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    return {"tests": total, "by_status": by_status}


def build_scoreboard(payloads: Mapping[str, Any], errors: Mapping[str, Optional[str]],
                     now: Optional[datetime] = None,
                     switch_reader: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    """Compose the payload from already-loaded source payloads (``experiments``,
    ``rule_studies``, ``module_targets``, ``options_shadow``, ``agent_paper``,
    ``lab_backtests``, ``forecast_studies``, ``price_checks``, ``paper_reads``). ``errors[name]`` is a source's failure
    reason (None when it loaded). Pure but for ``switch_reader`` (default: ``settings``)."""
    now = now or datetime.now(timezone.utc)
    ex, ex_err = payloads.get("experiments"), errors.get("experiments")
    if ex is not None and ex.get("error"):
        ex_err = ex_err or str(ex["error"])
    if ex_err and ex is not None and not ex.get("rows"):
        ex = None  # an empty hub with an error: nothing to compose from
    rs, rs_err = payloads.get("rule_studies"), errors.get("rule_studies")
    if rs is not None and rs.get("error") and not rs.get("studies"):
        rs_err, rs = rs_err or str(rs["error"]), None
    targets, targets_err = payloads.get("module_targets"), errors.get("module_targets")

    switches = _switches(switch_reader or _settings_reader())
    sections: List[Dict[str, Any]] = []
    builders: List[Tuple[str, Callable[[], Dict[str, Any]]]] = [
        ("main_pipeline", lambda: _main_section(ex, ex_err)),
        ("forward_test", lambda: _forward_section(ex, ex_err)),
        ("module_sleeve", lambda: _module_section(ex, ex_err, targets, targets_err)),
        ("rule_study", lambda: _rule_section(ex, rs, rs_err, now)),
        ("lab", lambda: _lab_section(ex, ex_err, now, payloads.get("lab_decided"), errors.get("lab_decided"),
                                     payloads.get("lab_backtests"), errors.get("lab_backtests"),
                                     payloads.get("price_checks"), errors.get("price_checks"),
                                     payloads.get("paper_reads"))),
        ("standalone_study", lambda: _standalone_section(payloads, errors, now, switches["standalone_study"])),
    ]
    for kind, build in builders:
        try:
            sec = build()
        except Exception as exc:  # noqa: BLE001 -- one section never blanks the rest (CONSTRAINT #6)
            logger.warning("lab scoreboard: section %s failed: %s", kind, exc)
            sec = _section(kind, [], available=False, reason=f"{kind} section failed: {_err(exc)}")
        sec["switches"] = switches.get(kind, [])
        sections.append(sec)
    sources = {
        "experiments": {"ok": ex is not None and not ex_err, "reason": ex_err},
        "rule_studies": {"ok": rs is not None and not rs_err, "reason": rs_err},
        "module_targets": {"ok": targets is not None and not targets_err, "reason": targets_err},
        **{name: {"ok": payloads.get(name) is not None and not errors.get(name),
                  "reason": errors.get(name) or (None if payloads.get(name) is not None else "not loaded")}
           for name in ("options_shadow", "agent_paper", "lab_backtests", "forecast_studies", "price_checks",
                        "paper_reads")},
    }
    return _json_safe({
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "no_peek_note": NO_PEEK_NOTE,
        "track_record": ((ex or {}).get("track_record") if ex is not None else
                         {"closed": None, "target": None, "kelly_pace": None,
                          "reason": ex_err or "experiments unavailable"}),
        "summary": _summary(sections),
        "sections": sections,
        "sources": sources,
        "error": None,
    })


def _settings_reader() -> Callable[[str], Any]:
    try:
        from settings import settings as _s

        return lambda name: getattr(_s, name, None)
    except Exception:  # noqa: BLE001
        return lambda name: None


def _empty(reason: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    return {
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "no_peek_note": NO_PEEK_NOTE,
        "track_record": {"closed": None, "target": None, "kelly_pace": None, "reason": reason},
        "summary": {"tests": 0, "by_status": {}},
        "sections": [_section(k, [], available=False, reason=reason) for k, _l, _b in SECTIONS],
        "sources": {},
        "error": reason,
    }


def compute_lab_scoreboard(*, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The ``GET /strategy/lab-scoreboard`` payload. ``now`` is test injection.
    Each source loads on its own (a failure degrades only what needs it).
    Never raises, never writes."""
    try:
        now = now or datetime.now(timezone.utc)

        def _experiments() -> Any:
            from pilots import experiments as _ex

            return _ex.compute_experiments(now=now)

        def _rule_studies() -> Any:
            from pilots import rule_studies as _rs

            return _rs.compute_rule_studies()

        def _targets() -> Any:
            from pilots import experiments as _ex

            return _ex.load_module_targets()

        def _lab_decided() -> Any:
            from execution import lab_eligibility as _le
            from settings import settings as _s

            return _le.decided_groups(_s.OUTPUT_DIR)

        def _options_shadow() -> Any:
            from execution.options_shadow_status import read_status

            return read_status(now)

        def _agent_paper() -> Any:
            from execution import agent_paper as _ap

            return _ap.status(now=now)

        def _lab_backtests() -> Any:
            from execution import lab_registry as _lr
            from pilots import lab_backtest_results as _lbr
            from settings import settings as _s

            return _lbr.load_backtests(_s.OUTPUT_DIR, [st.group for st in _lr.LAB_STUDIES])

        def _forecast_studies() -> Any:
            from pilots import lab_backtest_results as _lbr
            from settings import settings as _s

            return _lbr.load_forecast_studies(_s.OUTPUT_DIR)

        def _price_check_store() -> Any:
            from data.eod_bar_store import EodBarStore

            store = EodBarStore()
            if store.db_path is not None and not store.db_path.exists():
                return {"cases": [], "coverage": {"checked": 0}}  # no bar job has run yet: nothing checked
            return {"cases": store.price_jump_cases(), "coverage": store.price_jump_coverage()}

        def _paper_reads() -> Any:
            from execution import lab_registry as _lr
            from pilots import lab_paper_read_results as _lpr
            from settings import settings as _s

            # loaded just before this one; None when unreadable: saved reads still show and the rows keep their own dates
            return _lpr.load_paper_reads(_s.OUTPUT_DIR, _lr.LAB_STUDIES, payloads.get("lab_decided"))

        loaders: Dict[str, Callable[[], Any]] = {
            "experiments": _experiments, "rule_studies": _rule_studies, "module_targets": _targets,
            "lab_decided": _lab_decided, "options_shadow": _options_shadow, "agent_paper": _agent_paper,
            "lab_backtests": _lab_backtests, "forecast_studies": _forecast_studies,
            "price_checks": _price_check_store, "paper_reads": _paper_reads}
        payloads: Dict[str, Any] = {}
        errors: Dict[str, Optional[str]] = {}
        for name, load in loaders.items():
            try:
                payloads[name], errors[name] = load(), None
            except Exception as exc:  # noqa: BLE001 -- each source degrades alone
                logger.warning("lab scoreboard: source %s failed: %s", name, exc)
                payloads[name], errors[name] = None, _err(exc)
        return build_scoreboard(payloads, errors, now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("compute_lab_scoreboard failed: %s", exc)
        return _empty(f"lab scoreboard unavailable: {_err(exc)}", now)
