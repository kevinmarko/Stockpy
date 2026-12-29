"""pilots/testing_health.py -- the testing health strip (``GET /system/testing-health``).
=======================================================================================

One read of "is the testing machinery itself running?", shown as a strip on the
Experiments tab and a card on Today. It reads files other jobs already write; it
computes nothing new and writes nothing.

Sources (each degrades on its own; ``sources[<name>]`` says whether it was read):

* ``nightly_ci`` -- ``<LOCAL_DATA_ROOT>/logs/nightly_ci/last_status``, the one line
  ``scripts/nightly_local_ci.sh`` writes after every run:
  ``"<YYYYmmdd_HHMMSS> exit=<rc|deferred> log=<path>"`` (the stamp is the Mac's local
  time with no zone, so it is passed on as ``stamp_local`` and the age comes from the
  file's mtime). ``exit=0`` is ok, any other code is bad, ``unfinished`` (the next run
  found the run's marker with no live process) is bad with that reason, ``deferred`` (the memory
  precheck never passed, nothing ran) is a warning, never green. The failed steps come
  from the ``== summary`` block ``scripts/local_ci.py::print_summary`` prints at the end
  of the run's log (read only when the log is inside ``logs/nightly_ci/``; only its last
  256 KB). ``settings_artifacts`` is the wrapper's ``settings_artifacts_status`` line.
  When a second Mac runs the suite, its result arrives in ``other_mac_report.json`` (built by
  ``scripts/nightly_ci_report.py``, sent by ``scripts/nightly_ci_send_report.sh``; every field
  validated here). ``_pick_nightly`` shows one, the other goes in ``other``; null ``host``: this Mac.
* ``track_record`` -- ``pilots.readiness.cached_readiness()["freeze"]`` (the same count
  ``scripts/feature_freeze_status.py`` reports).
* ``lab_scheduler`` -- ``OUTPUT_DIR/lab_studies/lab_scheduler_last_pass.json``, written
  by ``scripts/lab_scheduler.py`` after every real pass. Before the first record exists,
  the last ``at`` stamp of ``lab_studies/lab_guards_log.jsonl`` is shown (only ``at``;
  the guard results on that line are never read out).
* ``experiment_steps`` -- the experiment steps of the last cycle
  (``pilots.cycle_steps.last_cycle()``).
* ``batch_review`` -- the newest ``docs/known_issues/batch_review_<N>_fixes_<YYYY>_<MM>.md``:
  its number and date (H1), the findings it says were raised, the distinct ``brNNN`` ids
  it lists, and the open count from its footer
  ``<!-- batch-review: raised=N fixed=N open=N -->`` (null with a reason until a doc has one).

No blinded result leaves this module (``docs/experiments/README.md`` no-peek rules). The
lab scheduler's events carry frozen reads, guard results and safety-stop evidence in
their ``detail`` (returns, p-values, drawdowns, d_t): this module counts every event by
kind but copies a ``detail`` only for the kinds in :data:`DETAIL_KINDS`, whose text is
operational (a hold, a wait, an error, a coverage freeze). Everything else is null.

An unknown state is ``"unknown"``, never ``"ok"``; a missing number is null with a
reason, never 0 (CONSTRAINT #4). Nothing here raises (CONSTRAINT #6). Stdlib +
``settings`` at import; ``pilots.readiness`` / ``pilots.cycle_steps`` are imported
lazily (``tests/test_pilots_strategy_matrix.py`` allowlist). No module-level cache.
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from settings import settings

logger = logging.getLogger(__name__)

# --- nightly CI --------------------------------------------------------------
NIGHTLY_SUBDIR = ("logs", "nightly_ci")
LAST_STATUS_FILE = "last_status"
SETTINGS_ARTIFACTS_FILE = "settings_artifacts_status"
#: scripts/nightly_local_ci.sh:121,125 -- "$STAMP exit=deferred log=$LOG" / "$STAMP exit=$RC log=$LOG".
#: ``exit=unfinished`` (batch review 32 br007): the NEXT run found this run's
#: ``running`` marker with no live process (SIGKILL, a crash, a restart).
_LAST_STATUS_RE = re.compile(r"^(\d{8})_(\d{6}) exit=(\d+|deferred|unfinished) log=(.+)$")
#: scripts/nightly_local_ci.sh:100,103,109.
_ARTIFACTS_RE = re.compile(r"^\d{8}_\d{6} (?:exit=(\d+)|skipped \(([^)]*)\)) log=")
#: scripts/local_ci.py::print_summary -- "   <id>  <STATUS> <secs>s[  detail]".
_SUMMARY_ROW_RE = re.compile(r"^   (\S+)\s+(PASS|FAIL|ERROR|TIMEOUT|SKIPPED)\s+-?[\d.]+s(?:\s|$)")
#: scripts/local_ci.py::print_summary -- "   tested: HEAD <sha12> (tree ...), clean worktree".
_TESTED_RE = re.compile(r"^   tested: HEAD ([0-9a-f]{7,40})\b")
_END_MARK = "nightly local CI: end"
LOG_TAIL_BYTES = 256 * 1024
#: The timer runs once a day (RUNBOOK §5.1b); a "passed" older than this is not green.
NIGHTLY_STALE_HOURS = 36.0
#: Another Mac's result (scripts/nightly_ci_receive_report.sh writes it).
REPORT_FILE = "other_mac_report.json"
REPORT_SCHEMA = 1
MAX_REPORT_BYTES = 64 * 1024
#: A report stamped further ahead than this is a wrong clock, not a fresh run.
MAX_CLOCK_SKEW_HOURS = 0.25
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")
_HEAD_RE = re.compile(r"^[0-9a-f]{7,40}$")
_STEP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
_LOG_NAME_RE = re.compile(r"^nightly_ci_\d{8}_\d{6}\.log$")
_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
MAX_STEPS = 40

# --- lab scheduler -----------------------------------------------------------
LAB_STUDIES_DIR = "lab_studies"
LAST_PASS_FILE = "lab_scheduler_last_pass.json"   # scripts/lab_scheduler.py::LAST_PASS_FILE
GUARDS_LOG_FILE = "lab_guards_log.jsonl"          # scripts/lab_scheduler.py::LOG_FILE
#: The timer runs Tuesday to Saturday (RUNBOOK §5.1c): Saturday's pass is ~3.x days
#: before Tuesday's, so only a gap longer than that is a missed pass.
LAB_SCHEDULER_STALE_HOURS = 96.0
ATTENTION_KINDS = ("held", "error", "sleeves_paused", "sleeves_error")
#: The ONLY event kinds whose ``detail`` is passed on. read_frozen / guards /
#: lottery_frozen / every sleeves_* carry blinded results in their text.
DETAIL_KINDS = frozenset({"held", "waiting", "error", "coverage_frozen"})
_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_STUDY_RE = re.compile(r"^[A-Za-z0-9_./-]{1,64}$")
MAX_DETAIL_CHARS = 300
MAX_ATTENTION = 20

# --- experiment steps --------------------------------------------------------
#: pipeline/production_steps.py ``name`` of each experiment step, in cycle order.
EXPERIMENT_STEP_NAMES = ("rule_shadow", "forward_test", "module_sleeves", "rule_arm_sleeves", "lab_sleeves")

# --- batch review ------------------------------------------------------------
_BATCH_FILE_RE = re.compile(r"^batch_review_(\d+)_fixes_(\d{4})_(\d{2})\.md$")
_BATCH_H1_RE = re.compile(r"^# Batch review (\d+) fixes \(([0-9]{4}-[0-9]{2}-[0-9]{2})\)", re.MULTILINE)
_BATCH_RAISED_RE = re.compile(r"\braised\s+(\d+)\s+findings\b")
_BATCH_ID_RE = re.compile(r"^\|\s*(br\d{3,})\s*\|", re.MULTILINE)
_BATCH_FOOTER_RE = re.compile(r"<!--\s*batch-review:\s*raised=(\d+)\s+fixed=(\d+)\s+open=(\d+)\s*-->")
NO_FOOTER_REASON = "the doc has no machine-readable open count"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age_hours(path: Path) -> Optional[float]:
    try:
        age = (time.time() - path.stat().st_mtime) / 3600.0
    except Exception:  # noqa: BLE001
        return None
    return round(age, 2) if math.isfinite(age) and age >= 0 else None


def _source(ok: bool, reason: Optional[str]) -> Dict[str, Any]:
    return {"ok": bool(ok), "reason": reason}


def _clip(text: Any) -> Optional[str]:
    if not isinstance(text, str) or not text:
        return None
    return text if len(text) <= MAX_DETAIL_CHARS else text[: MAX_DETAIL_CHARS - 1] + "…"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# nightly CI
# ---------------------------------------------------------------------------

def _nightly_empty(reason: str) -> Dict[str, Any]:
    return {
        "state": "unknown", "result": "unknown", "exit_code": None, "stamp_local": None,
        "age_hours": None, "in_progress": None, "log_name": None, "failed_steps": None,
        "steps": None, "settings_artifacts": {"result": None, "reason": reason}, "reason": reason,
        "host": None, "head": None, "other": None,
    }


def parse_last_status(line: str) -> Optional[Dict[str, Any]]:
    """``{"stamp_local", "exit", "log"}`` from one ``last_status`` line, or None."""
    m = _LAST_STATUS_RE.match(line.strip())
    if not m:
        return None
    d, t, code, log = m.groups()
    stamp = f"{d[0:4]}-{d[4:6]}-{d[6:8]}T{t[0:2]}:{t[2:4]}:{t[4:6]}"
    try:
        datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return {"stamp_local": stamp, "exit": code, "log": log.strip()}


def parse_summary(text: str) -> Optional[Dict[str, Any]]:
    """The last ``== summary`` block of a local_ci.py log: ``{"steps", "failed_steps", "head"}``.

    ``failed_steps`` comes from the verdict line (``== FAILED: a, b`` or ``== all
    selected steps passed``); without a verdict line it is the FAIL/ERROR/TIMEOUT rows.
    None when the text has no summary block (a deferred run, or a run cut off)."""
    lines = text.splitlines()
    start = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].rstrip() == "== summary":
            start = i
            break
    if start is None:
        return None
    steps: List[Dict[str, str]] = []
    verdict: Optional[List[str]] = None
    head: Optional[str] = None
    for line in lines[start + 1:]:
        if line.startswith("== "):
            body = line[3:].strip()
            if body.startswith("FAILED:"):
                verdict = [s.strip() for s in body[len("FAILED:"):].split(",") if s.strip()]
            elif body == "all selected steps passed":
                verdict = []
            break
        m = _SUMMARY_ROW_RE.match(line)
        if m:
            steps.append({"id": m.group(1), "status": m.group(2)})
        elif (t := _TESTED_RE.match(line)):
            head = t.group(1)
    if verdict is None:
        verdict = [s["id"] for s in steps if s["status"] in ("FAIL", "ERROR", "TIMEOUT")]
    return {"steps": steps, "failed_steps": verdict, "head": head}


def _read_tail(path: Path, limit: int = LOG_TAIL_BYTES) -> str:
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - limit))
        return fh.read().decode("utf-8", errors="replace")


def _inside(path: Path, directory: Path) -> Optional[Path]:
    """``path`` resolved when it lies inside ``directory`` (symlinks resolved), else None."""
    try:
        real = path.resolve()
        base = directory.resolve()
    except Exception:  # noqa: BLE001
        return None
    return real if real.parent == base or base in real.parents else None


def _settings_artifacts(log_dir: Path) -> Dict[str, Any]:
    path = log_dir / SETTINGS_ARTIFACTS_FILE
    try:
        if not path.exists():
            return {"result": None, "reason": f"{SETTINGS_ARTIFACTS_FILE} not found"}
        line = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        m = _ARTIFACTS_RE.match(line[0]) if line else None
    except Exception as exc:  # noqa: BLE001
        return {"result": None, "reason": f"{SETTINGS_ARTIFACTS_FILE} unreadable: {type(exc).__name__}"}
    if not m:
        return {"result": None, "reason": f"{SETTINGS_ARTIFACTS_FILE} is malformed"}
    code, skipped = m.groups()
    if skipped is not None:
        return {"result": "skipped", "reason": skipped}
    return {"result": "passed", "reason": None} if code == "0" else {"result": "failed", "reason": f"exit {code}"}


def _in_progress(log_dir: Path, status_mtime: Optional[float]) -> Optional[bool]:
    """True when the newest run log is newer than ``last_status`` and has no end line."""
    try:
        logs = [p for p in log_dir.glob("nightly_ci_*.log") if p.is_file()]
        if not logs:
            return False
        newest = max(logs, key=lambda p: p.stat().st_mtime)
        if status_mtime is not None and newest.stat().st_mtime <= status_mtime:
            return False
        return _END_MARK not in _read_tail(newest, 64 * 1024)
    except Exception:  # noqa: BLE001
        return None


def _valid_steps(raw: Dict[str, Any]) -> Tuple[Optional[List[str]], Optional[List[Dict[str, str]]]]:
    """``(failed_steps, steps)`` from a report, or ``ValueError``: one bad item rejects it all
    (dropping a failed step it cannot read could turn a red night green)."""
    failed, steps = raw["failed_steps"], raw["steps"]
    if failed is not None and not (isinstance(failed, list) and len(failed) <= MAX_STEPS
                                   and all(isinstance(s, str) and _STEP_RE.match(s) for s in failed)):
        raise ValueError("failed steps")
    if steps is not None:
        if not isinstance(steps, list) or len(steps) > MAX_STEPS:
            raise ValueError("steps")
        steps = [{"id": s["id"], "status": s["status"]} for s in steps]
        if not all(_STEP_RE.match(v) for s in steps for v in s.values()):
            raise ValueError("steps")
    return failed, steps


def _name_failed_update(block: Dict[str, Any], reasons: List[str]) -> None:
    """scripts/nightly_ci_update.py failed, so no test ran: "the suite exited 1" would be false."""
    if block["failed_steps"] == ["update"]:
        reasons[:] = ["no test ran: that Mac could not update its copy of the code"]


def _set_result(block: Dict[str, Any], exit_code: str) -> List[str]:
    """State, result, exit_code and the reasons for one ``last_status`` exit word."""
    if exit_code == "deferred":
        block.update(state="warn", result="deferred")
        return ["deferred: the memory precheck never passed, so nothing ran"]
    if exit_code == "unfinished":
        # "failed" keeps the webapp's result union (passed/failed/deferred/unknown);
        # the reason says how it failed.
        block.update(state="bad", result="failed")
        return ["unfinished: the run was killed (SIGKILL), crashed or the Mac restarted "
                "before it ended; found by the next run"]
    code = int(exit_code)
    block["exit_code"] = code
    if code == 0:
        block.update(state="ok", result="passed")
        return []
    block.update(state="bad", result="failed")
    return [f"the nightly suite exited {code}"]


def _apply_age(block: Dict[str, Any], reasons: List[str]) -> None:
    """A pass is green only while its age is known and recent."""
    age = block["age_hours"]
    if block["state"] == "ok":
        if age is None:
            block["state"] = "unknown"
            reasons.append("the run's age is unknown")
        elif age > NIGHTLY_STALE_HOURS:
            block["state"] = "warn"
            reasons.append(f"the last run finished {age:.0f} h ago; is the nightly timer still running?")


def _other_mac_report(log_dir: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(block, None)``, ``(None, reason)`` when the report cannot be used, or ``(None, None)``
    when no other Mac has reported. The file came over the network: nothing in it is trusted."""
    path = log_dir / REPORT_FILE
    try:
        if not path.exists():
            return None, None
        if path.stat().st_size > MAX_REPORT_BYTES:
            raise ValueError("too large")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw["schema"] != REPORT_SCHEMA:
            raise ValueError("unknown schema")
        host, result, code = raw["host"], raw["result"], raw["exit_code"]
        if not _HOST_RE.match(host):
            raise ValueError("host")
        if code is not None and (isinstance(code, bool) or not isinstance(code, int) or not 0 <= code <= 255):
            raise ValueError("exit_code")
        if result == "passed" and code == 0 or result == "failed" and code not in (None, 0):
            word = str(code)
        elif code is None and result in ("deferred", "failed"):
            word = "deferred" if result == "deferred" else "unfinished"
        else:
            raise ValueError("result")
        finished = datetime.fromisoformat(raw["finished_at"])
        if finished.tzinfo is None:
            raise ValueError("finished_at has no zone")
        age = (_now() - finished).total_seconds() / 3600.0
        if age < -MAX_CLOCK_SKEW_HOURS:
            raise ValueError("finished_at is in the future")
        failed, steps = _valid_steps(raw)
        if word == "0" and (failed or any(s["status"] in ("FAIL", "ERROR", "TIMEOUT") for s in steps or [])):
            raise ValueError("a pass with failed steps")
        art = raw["settings_artifacts"]
        art_result = art["result"] if art["result"] in ("passed", "failed", "skipped") else None
        block = _nightly_empty("")
        block.update(
            host=host, age_hours=round(max(age, 0.0), 2), failed_steps=failed, steps=steps,
            # Its free text is not passed on: nothing the other Mac wrote is shown unchecked.
            settings_artifacts={"result": art_result, "reason": None},
            stamp_local=raw["stamp_local"] if _STAMP_RE.match(raw["stamp_local"] or "") else None,
            log_name=raw["log_name"] if _LOG_NAME_RE.match(raw["log_name"] or "") else None,
            head=raw["head"] if _HEAD_RE.match(raw["head"] or "") else None,
        )
    except ValueError as exc:
        detail = "not JSON" if isinstance(exc, json.JSONDecodeError) else str(exc)[:80]
        return None, f"another Mac sent a nightly report this app can't read, so it is ignored ({detail})"
    except Exception as exc:  # noqa: BLE001
        return None, ("another Mac sent a nightly report this app can't read, so it is ignored "
                      f"({type(exc).__name__})")
    reasons = _set_result(block, word)
    _name_failed_update(block, reasons)
    _apply_age(block, reasons)
    block["reason"] = "; ".join(reasons) or None
    return block, None


def _pick_nightly(blocks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The newest recent run that really ran; else the newest result of any kind. A deferred
    night on one Mac never hides a recent real result from the other."""
    aged = [b for b in blocks if b["age_hours"] is not None]
    ran = [b for b in aged if b["result"] in ("passed", "failed") and b["age_hours"] <= NIGHTLY_STALE_HOURS]
    return min(ran or aged or blocks, key=lambda b: b["age_hours"] if b["age_hours"] is not None else 0.0)


def _still_matters(rest: Dict[str, Any], shown: Dict[str, Any]) -> bool:
    """Whether the run not shown is still named: a recent one; a red one until something
    passes after it; and the other Mac's last report however old (it may have stopped)."""
    if rest["age_hours"] is None:
        return False
    recent = rest["age_hours"] <= NIGHTLY_STALE_HOURS
    return recent or rest["host"] is not None or (rest["result"] == "failed" and shown["result"] != "passed")


def nightly_ci(data_root: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(block, source)`` from this Mac's run and, when one was sent, another Mac's. Never raises."""
    local, local_source = local_nightly_ci(data_root)
    try:
        root = Path(data_root) if data_root is not None else Path(settings.LOCAL_DATA_ROOT).expanduser()
        remote, problem = _other_mac_report(root.joinpath(*NIGHTLY_SUBDIR))
    except Exception:  # noqa: BLE001 - LOCAL_DATA_ROOT unusable: the local block already says so
        return local, local_source
    if problem is not None:
        local["other"] = {"host": None, "result": "unknown", "age_hours": None, "head": None, "reason": problem}
        return local, local_source
    if remote is None:
        return local, local_source
    shown = _pick_nightly([local, remote]) if local_source["ok"] else remote
    rest = remote if shown is local else local
    shown["in_progress"] = local["in_progress"]  # the other Mac only reports finished runs
    if _still_matters(rest, shown):
        shown["other"] = {k: rest[k] for k in ("host", "result", "age_hours", "head", "reason")}
        if shown["state"] == "ok" and rest["result"] == "failed" and rest["age_hours"] <= NIGHTLY_STALE_HOURS:
            # The two may have tested different code, so the newer pass does not clear it.
            shown["state"] = "warn"
            shown["reason"] = "the other Mac's recent run failed"
    return shown, _source(True, None)


def local_nightly_ci(data_root: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(block, source)`` for the runs of the Mac this process is on. Never raises."""
    try:
        root = Path(data_root) if data_root is not None else Path(settings.LOCAL_DATA_ROOT).expanduser()
        log_dir = root.joinpath(*NIGHTLY_SUBDIR)
    except Exception as exc:  # noqa: BLE001
        reason = f"LOCAL_DATA_ROOT unavailable: {type(exc).__name__}"
        return _nightly_empty(reason), _source(False, reason)
    status_path = log_dir / LAST_STATUS_FILE
    try:
        exists = status_path.exists()
        status_mtime = status_path.stat().st_mtime if exists else None
        raw = status_path.read_text(encoding="utf-8", errors="replace") if exists else None
    except Exception as exc:  # noqa: BLE001
        reason = f"{LAST_STATUS_FILE} unreadable: {type(exc).__name__}"
        block = _nightly_empty(reason)
        block["in_progress"] = _in_progress(log_dir, None)
        return block, _source(False, reason)
    if raw is None:
        reason = "no nightly run recorded yet (logs/nightly_ci/last_status not found); is the timer installed?"
        block = _nightly_empty(reason)
        block["in_progress"] = _in_progress(log_dir, None)
        block["settings_artifacts"] = _settings_artifacts(log_dir)
        return block, _source(False, reason)
    first = raw.strip().splitlines()[0] if raw.strip() else ""
    parsed = parse_last_status(first)
    if parsed is None:
        reason = f"{LAST_STATUS_FILE} is malformed"
        block = _nightly_empty(reason)
        block["age_hours"] = _age_hours(status_path)
        block["in_progress"] = _in_progress(log_dir, status_mtime)
        block["settings_artifacts"] = _settings_artifacts(log_dir)
        return block, _source(False, reason)

    block = _nightly_empty("")
    block["stamp_local"] = parsed["stamp_local"]
    block["age_hours"] = _age_hours(status_path)
    block["in_progress"] = _in_progress(log_dir, status_mtime)
    block["settings_artifacts"] = _settings_artifacts(log_dir)
    reasons = _set_result(block, parsed["exit"])

    log_real = _inside(Path(parsed["log"]), log_dir)
    if log_real is None:
        reasons.append("the run log is not inside logs/nightly_ci/; its steps were not read")
    else:
        block["log_name"] = log_real.name
        try:
            summary = parse_summary(_read_tail(log_real)) if log_real.is_file() else None
            if summary is None and log_real.is_file() and parsed["exit"] not in ("deferred", "unfinished"):
                reasons.append("the run log has no summary block")
            elif not log_real.is_file():
                reasons.append(f"the run log {log_real.name} is gone")
        except Exception as exc:  # noqa: BLE001
            summary = None
            reasons.append(f"the run log is unreadable: {type(exc).__name__}")
        if summary is not None:
            block["steps"] = summary["steps"]
            block["failed_steps"] = summary["failed_steps"]
            block["head"] = summary["head"]
            _name_failed_update(block, reasons)

    _apply_age(block, reasons)
    block["reason"] = "; ".join(reasons) or None
    return block, _source(True, None)


# ---------------------------------------------------------------------------
# track record
# ---------------------------------------------------------------------------

def track_record() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    empty = {"closed": None, "target": None, "open": None, "kelly_projected_date": None, "reason": None}
    try:
        from pilots.readiness import cached_readiness  # lazy: heavier read

        freeze = (cached_readiness() or {}).get("freeze") or {}
    except Exception as exc:  # noqa: BLE001
        reason = f"track record unavailable: {type(exc).__name__}: {exc}"
        return {**empty, "reason": reason}, _source(False, reason)
    if not isinstance(freeze, dict) or freeze.get("available") is not True:
        reason = str((freeze or {}).get("reason") or "track record unavailable")
        return {**empty, "reason": reason}, _source(False, reason)

    def _int(v: Any) -> Optional[int]:
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

    opens = freeze.get("open_pipeline_positions")
    pace = freeze.get("kelly_pace") if isinstance(freeze.get("kelly_pace"), dict) else None
    projected = pace.get("projected_date") if pace and pace.get("status") == "projected" else None
    block = {
        "closed": _int(freeze.get("closed_pipeline_trades")),
        "target": _int(freeze.get("target_trades")),
        "open": len(opens) if isinstance(opens, list) else None,
        "kelly_projected_date": projected if isinstance(projected, str) else None,
        "reason": None,
    }
    if block["open"] is None:
        block["reason"] = str(freeze.get("open_positions_error") or "open positions could not be read")
    return block, _source(True, None)


# ---------------------------------------------------------------------------
# lab scheduler
# ---------------------------------------------------------------------------

def _guards_log_last_at(studies_dir: Path) -> Optional[str]:
    """The ``at`` stamp of the last guard-log line. Reads nothing else from it."""
    path = studies_dir / GUARDS_LOG_FILE
    try:
        if not path.exists():
            return None
        for line in reversed(_read_tail(path, 64 * 1024).splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                at = json.loads(line).get("at")
            except Exception:  # noqa: BLE001
                continue
            return at if isinstance(at, str) and len(at) <= 40 else None
    except Exception:  # noqa: BLE001
        return None
    return None


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


def summarize_events(events: Any) -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
    """Counts per event kind and the attention rows. A ``detail`` is copied only for
    :data:`DETAIL_KINDS`; every other kind's text is dropped unread."""
    counts: Dict[str, int] = {}
    attention: List[Dict[str, Any]] = []
    if not isinstance(events, list):
        return counts, attention
    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind = ev.get("kind")
        kind = kind if isinstance(kind, str) and _KIND_RE.match(kind) else "other"
        counts[kind] = counts.get(kind, 0) + 1
        if kind in ATTENTION_KINDS and len(attention) < MAX_ATTENTION:
            study = ev.get("study")
            attention.append({
                "study": study if isinstance(study, str) and _STUDY_RE.match(study) else "unknown",
                "kind": kind,
                "detail": _clip(ev.get("detail")) if kind in DETAIL_KINDS else None,
            })
    return counts, attention


def lab_scheduler(output_dir: Optional[Path] = None,
                  now: Optional[datetime] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(block, source)``. Never raises."""
    block: Dict[str, Any] = {
        "state": "unknown", "started_at": None, "finished_at": None, "exit_code": None,
        "age_hours": None, "counts": {}, "attention": [], "guards_log_last_at": None, "reason": None,
    }
    try:
        out = Path(output_dir) if output_dir is not None else Path(settings.OUTPUT_DIR)
        studies = out / LAB_STUDIES_DIR
    except Exception as exc:  # noqa: BLE001
        block["reason"] = f"OUTPUT_DIR unavailable: {type(exc).__name__}"
        return block, _source(False, block["reason"])
    block["guards_log_last_at"] = _guards_log_last_at(studies)
    path = studies / LAST_PASS_FILE
    try:
        if not path.exists():
            block["reason"] = ("no last-pass record yet: scripts/lab_scheduler.py writes one from its "
                               "next real pass on")
            return block, _source(False, block["reason"])
        rec = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        block["reason"] = f"{LAST_PASS_FILE} unreadable: {type(exc).__name__}"
        return block, _source(False, block["reason"])
    if not isinstance(rec, dict):
        block["reason"] = f"{LAST_PASS_FILE} is not a JSON object"
        return block, _source(False, block["reason"])

    started, finished = _parse_ts(rec.get("started_at")), _parse_ts(rec.get("finished_at"))
    block["started_at"] = started.isoformat() if started else None
    block["finished_at"] = finished.isoformat() if finished else None
    code = rec.get("exit_code")
    block["exit_code"] = code if isinstance(code, int) and not isinstance(code, bool) else None
    if finished is not None:
        age = ((now or _now()) - finished).total_seconds() / 3600.0
        block["age_hours"] = round(age, 2) if math.isfinite(age) and age >= 0 else None
    counts, attention = summarize_events(rec.get("events"))
    block["counts"], block["attention"] = counts, attention

    reasons: List[str] = []
    if block["exit_code"] is None:
        state = "unknown"
        reasons.append("the record has no exit code")
    elif block["exit_code"] != 0 or counts.get("error") or counts.get("sleeves_error"):
        state = "bad"
        reasons.append("the last pass reported an error")
    elif counts.get("held") or counts.get("sleeves_paused"):
        state = "warn"
        reasons.append("a read is held or a lab sleeve is paused")
    else:
        state = "ok"
    if state == "ok":
        if block["age_hours"] is None:
            state = "unknown"
            reasons.append("the pass's finish time is unknown")
        elif block["age_hours"] > LAB_SCHEDULER_STALE_HOURS:
            state = "warn"
            reasons.append(f"the last pass finished {block['age_hours']:.0f} h ago; is the timer still running?")
    block["state"] = state
    block["reason"] = "; ".join(reasons) or None
    return block, _source(True, None)


# ---------------------------------------------------------------------------
# experiment steps
# ---------------------------------------------------------------------------

def experiment_steps(output_dir: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    block: Dict[str, Any] = {"available": False, "reason": None, "cycle_finished_at": None, "steps": []}
    try:
        from pilots.cycle_steps import last_cycle  # lazy

        cyc = last_cycle(output_dir)
    except Exception as exc:  # noqa: BLE001
        block["reason"] = f"last cycle unavailable: {type(exc).__name__}"
        return block, _source(False, block["reason"])
    if not isinstance(cyc, dict) or cyc.get("available") is not True:
        block["reason"] = str((cyc or {}).get("reason") or "no per-step record yet")
        return block, _source(False, block["reason"])
    by_name = {s.get("name"): s for s in cyc.get("steps") or [] if isinstance(s, dict)}
    steps = []
    for name in EXPERIMENT_STEP_NAMES:
        s = by_name.get(name)
        if s is None:
            continue
        steps.append({"name": name, "status": str(s.get("status") or "unknown"), "error": _clip(s.get("error"))})
    block.update(available=True, cycle_finished_at=cyc.get("cycle_finished_at"), steps=steps)
    if not steps:
        block["reason"] = "the last cycle record has none of the experiment steps"
    return block, _source(True, None)


# ---------------------------------------------------------------------------
# batch review
# ---------------------------------------------------------------------------

def batch_review(docs_dir: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    block: Dict[str, Any] = {
        "available": False, "reason": None, "number": None, "date": None, "path": None,
        "findings_raised": None, "findings_listed": None, "open": None, "open_reason": None,
    }
    try:
        root = _repo_root()
        kdir = Path(docs_dir) if docs_dir is not None else root / "docs" / "known_issues"
        found = []
        for p in kdir.glob("batch_review_*_fixes_*.md"):
            m = _BATCH_FILE_RE.match(p.name)
            if m and p.is_file():
                found.append((int(m.group(1)), p))
        if not found:
            block["reason"] = "no batch review doc found (docs/known_issues/batch_review_<N>_fixes_<YYYY>_<MM>.md)"
            return block, _source(False, block["reason"])
        number, path = max(found, key=lambda t: t[0])
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        block["reason"] = f"batch review doc unreadable: {type(exc).__name__}"
        return block, _source(False, block["reason"])
    try:
        block["path"] = path.relative_to(root).as_posix()
    except ValueError:
        block["path"] = path.name
    block["available"] = True
    block["number"] = number
    h1 = _BATCH_H1_RE.search(text)
    if h1:
        block["date"] = h1.group(2)
    raised = _BATCH_RAISED_RE.search(text)
    if raised:
        block["findings_raised"] = int(raised.group(1))
    ids = set(_BATCH_ID_RE.findall(text))
    block["findings_listed"] = len(ids) if ids else None
    footer = _BATCH_FOOTER_RE.search(text)
    if footer:
        block["open"] = int(footer.group(3))
        if block["findings_raised"] is None:
            block["findings_raised"] = int(footer.group(1))
    else:
        block["open_reason"] = NO_FOOTER_REASON
    missing = [k for k, v in (("date", block["date"]), ("raised count", block["findings_raised"]),
                              ("finding ids", block["findings_listed"])) if v is None]
    if missing:
        block["reason"] = "the doc has no " + ", ".join(missing)
    return block, _source(True, None)


# ---------------------------------------------------------------------------
# the payload
# ---------------------------------------------------------------------------

def empty_payload(error: Optional[str]) -> Dict[str, Any]:
    """Every block unknown/null with ``error`` as its reason (the route's fallback)."""
    reason = error or "testing health unavailable"
    return {
        "generated_at": _now().isoformat(),
        "nightly_ci": _nightly_empty(reason),
        "track_record": {"closed": None, "target": None, "open": None, "kelly_projected_date": None,
                         "reason": reason},
        "lab_scheduler": {"state": "unknown", "started_at": None, "finished_at": None, "exit_code": None,
                          "age_hours": None, "counts": {}, "attention": [], "guards_log_last_at": None,
                          "reason": reason},
        "experiment_steps": {"available": False, "reason": reason, "cycle_finished_at": None, "steps": []},
        "batch_review": {"available": False, "reason": reason, "number": None, "date": None, "path": None,
                         "findings_raised": None, "findings_listed": None, "open": None, "open_reason": None},
        "sources": {},
        "error": error,
    }


def compute_testing_health(*, data_root: Optional[Path] = None, output_dir: Optional[Path] = None,
                           docs_dir: Optional[Path] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The ``GET /system/testing-health`` payload. Each block degrades alone; never raises."""
    payload = empty_payload(None)
    payload["generated_at"] = (now or _now()).isoformat()
    readers = (
        ("nightly_ci", lambda: nightly_ci(data_root)),
        ("track_record", track_record),
        ("lab_scheduler", lambda: lab_scheduler(output_dir, now)),
        ("experiment_steps", lambda: experiment_steps(output_dir)),
        ("batch_review", lambda: batch_review(docs_dir)),
    )
    for name, fn in readers:
        try:
            block, src = fn()
            payload[name] = block
            payload["sources"][name] = src
        except Exception as exc:  # noqa: BLE001 -- belt and braces; each reader never raises
            reason = f"{name} unavailable: {type(exc).__name__}"
            logger.warning("testing health: %s", reason)
            payload[name]["reason"] = reason
            payload["sources"][name] = _source(False, reason)
    return payload
