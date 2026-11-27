"""M1's read: does each signal module beat a random pick (report only).

Pre-registration: ``docs/experiments/m1_module_sleeves.md``. Method and
constants: ``execution/module_sleeve_study.py``. Runs on the weekday 18:15 ET
timer ``scripts/com.investyo.daily-rule-evidence.plist``.

* Before the read point it prints progress only: closed round trips per
  sleeve toward 120, the drop counts, weeks elapsed, the control's projected
  read date. No mean, no difference, no p, no verdict.
* The first run after the read day freezes the one read, write-once, to
  ``OUTPUT_DIR/module_sleeves/m1_read.json``, pushes it (``alerting.notify``)
  and drafts a dated note ``OUTPUT_DIR/module_sleeves/m1_note.md`` for an
  agent to append to the study file. Later runs print the frozen file and
  never recompute it. A frozen file that cannot be read is reported, never
  overwritten.
* Never frozen on missing data: a database error exits 2 and writes nothing.

Report only: nothing here adopts a module, changes ``SIGNAL_WEIGHTS`` or any
other setting, or places an order. It writes those two files and nothing else.

  --json      machine-readable output
  --dry-run   compute and print; write nothing, push nothing

Exit code: 0 = progress or the frozen read printed; 2 = data unavailable, the
frozen file unreadable, or the read could not be written.
"""
from __future__ import annotations

import argparse
import json
import subprocess  # nosec B404 -- one bounded, fixed `git rev-parse HEAD`
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from execution import module_sleeve_study as m1  # noqa: E402


def _code_commit() -> Optional[str]:
    try:
        out = subprocess.run(  # nosec B603 B607 -- fixed argv, no shell
            ["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        sha = out.stdout.strip()
        return sha if out.returncode == 0 and sha else None
    except Exception:  # noqa: BLE001
        return None


def _publish_once(path: Path, text: str) -> bool:
    from execution.rule_study_read import _publish_once as publish  # noqa: PLC0415

    return publish(path, text)


def _pct(v: Any) -> str:
    return "n/a" if v is None else f"{float(v):+.2f} pts"


def _p(v: Any) -> str:
    return "n/a" if v is None else f"{float(v):.4f}"


def format_progress(prog: Dict[str, Any]) -> str:
    rp = prog["read_point"]
    eta = prog.get("control_eta") or {}
    lines = [
        f"M1: module sleeves vs {prog['control_id']} ({prog['doc_path']})",
        f"Today {prog['today_et']} ET. Trips entered from {prog['first_entry_date']} count. "
        f"{prog['weeks_elapsed']} weeks elapsed, {prog['weeks_to_hard_stop']} to the hard stop "
        f"({prog['hard_stop']}).",
        "Read point not reached: progress only (no means, no differences, no verdict).",
    ]
    if rp.get("read_day"):
        lines.append(f"Read day {rp['read_day']} ({rp['reason']}): the read freezes on the next run after it.")
    ctl = prog["sleeves"][prog["control_id"]]
    eta_txt = eta.get("eta_date") or eta.get("eta_unavailable_reason") or "n/a"
    lines.append(f"  control: {ctl['n']} / {ctl['planned_n']} closed round trips; projected: {eta_txt}")
    for sid, s in prog["sleeves"].items():
        if sid == prog["control_id"]:
            continue
        drops = ", ".join(f"{k} {v}" for k, v in s["dropped"].items() if v)
        lines.append(f"  {sid}: {s['n']} / {s['planned_n']} (floor {s['floor_n']})" + (f"; left out: {drops}" if drops else ""))
    cdrops = ", ".join(f"{k} {v}" for k, v in ctl["dropped"].items() if v)
    if cdrops:
        lines.append(f"  control left out: {cdrops}")
    return "\n".join(lines)


def format_read(rep: Dict[str, Any]) -> str:
    lines = [
        f"M1 FROZEN READ ({rep.get('frozen_read_path') or 'not frozen'}); report only, nothing was changed.",
        f"Read day {rep['read_day']} ({rep['read_point_reason']}); control {rep['control']['n']} trips, "
        f"mean {_pct(rep['control']['mean_pct'])}. Holm across m = {rep['m']}, alpha {rep['alpha']}.",
    ]
    for mod in rep["modules"]:
        r = rep["results"][mod]
        lines.append(f"  {mod}: n {r['n']}, D {_pct(r['d_pct'])}, p {_p(r['p'])}, Holm p {_p(r['p_holm'])}"
                     f" -> {r['verdict']} ({r['verdict_reason']})")
    lines.append(f"PASS: {', '.join(rep['passing']) or 'none'}.")
    return "\n".join(lines)


def draft_note(rep: Dict[str, Any], path: Path, frozen_at: datetime) -> str:
    under = ", ".join(rep.get("underpowered") or []) or "none"
    return (f"- {frozen_at.date().isoformat()} (read, frozen by scripts/module_sleeve_read.py): read day "
            f"{rep['read_day']} ({rep['read_point_reason']}); control {rep['control']['n']} round trips. "
            f"PASS (Holm, m = {rep['m']}): {', '.join(rep['passing']) or 'none'}. UNDERPOWERED: {under}. "
            f"Frozen file: `{path}`. Report only: nothing adopted, no setting changed.\n")


def _notify(notifier: Optional[Callable[..., Any]], title: str, message: str) -> None:
    try:
        if notifier is None:
            import alerting  # noqa: PLC0415

            notifier = alerting.notify
        notifier(title, message, "default")
    except Exception:  # noqa: BLE001 -- a push never fails the read
        pass


def run(*, dry_run: bool = False, today: Optional[date] = None, output_dir: Any = None,
        store: Any = None, notifier: Optional[Callable[..., Any]] = None,
        now: Optional[datetime] = None) -> Dict[str, Any]:
    """One pass. Returns ``{"status", "exit_code", "report", "error"}`` with
    status ``frozen`` (printed an existing read), ``frozen_now``, ``progress``,
    ``read_unfrozen`` (dry run at the read point), ``data_unavailable``,
    ``frozen_unreadable`` or ``write_failed``. Never raises."""
    now = now or datetime.now(timezone.utc)
    today = today or m1.today_et(now)
    path = m1.read_path(output_dir)
    if path.exists():
        try:
            frozen = json.loads(path.read_text(encoding="utf-8"))
            problem = m1.frozen_identity_problem(frozen)
        except Exception as exc:  # noqa: BLE001
            frozen, problem = None, f"{type(exc).__name__}: {exc}"
        if problem is not None:
            return {"status": "frozen_unreadable", "exit_code": 2, "report": None,
                    "error": f"{path}: {problem}; kept as it is, never overwritten"}
        frozen["frozen_read_path"] = str(path)
        return {"status": "frozen", "exit_code": 0, "report": frozen, "error": None}
    try:
        rows = m1.load_rows(store)
        trip_set = m1.study_trips(rows)
    except Exception as exc:  # noqa: BLE001 -- never frozen on missing data
        return {"status": "data_unavailable", "exit_code": 2, "report": None,
                "error": f"closed trades unreadable: {type(exc).__name__}: {exc}"}
    prog = m1.progress(trip_set, today)
    if not prog["read_point"]["reached"]:
        return {"status": "progress", "exit_code": 0, "report": prog, "error": None}
    rep = m1.build_read(trip_set, today)
    rep["frozen_at"] = now.astimezone(timezone.utc).isoformat()
    rep["code_commit"] = _code_commit()
    if dry_run:
        return {"status": "read_unfrozen", "exit_code": 0, "report": rep, "error": None}
    try:
        published = _publish_once(path, json.dumps(rep, indent=2, default=str))
    except Exception as exc:  # noqa: BLE001 -- not frozen: show no verdict
        return {"status": "write_failed", "exit_code": 2, "report": None,
                "error": f"could not write {path}: {type(exc).__name__}: {exc}"}
    if not published:  # another run froze it first: print that one
        return run(dry_run=dry_run, today=today, output_dir=output_dir, store=store,
                   notifier=notifier, now=now)
    rep["frozen_read_path"] = str(path)
    try:
        _publish_once(m1.note_path(output_dir), draft_note(rep, path, now))
    except Exception:  # noqa: BLE001 -- the note is a convenience; the read is frozen
        pass
    _notify(notifier, "M1 read frozen (report only)",
            f"{len(rep['passing'])} of {rep['m']} modules PASS (Holm): {', '.join(rep['passing']) or 'none'}. "
            f"Nothing was adopted or changed. {path}")
    return {"status": "frozen_now", "exit_code": 0, "report": rep, "error": None}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true", help="JSON output")
    ap.add_argument("--dry-run", action="store_true", help="compute and print; write and push nothing")
    args = ap.parse_args(argv)
    out = run(dry_run=args.dry_run)
    if args.json:
        print(json.dumps(out, indent=2, default=str))
    elif out["error"]:
        print(f"M1: {out['status'].upper()}: {out['error']}")
    elif out["status"] == "progress":
        print(format_progress(out["report"]))
    else:
        text = format_read(out["report"])
        if out["status"] == "read_unfrozen":
            text += "\n(dry run: not frozen, nothing written or pushed)"
        print(text)
    return int(out["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
