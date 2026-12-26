#!/usr/bin/env python3
"""The ``pip-audit`` step of ``scripts/local_ci.py``: fail on any finding we can act on.

Some published flaws have no fixed release yet. Left alone they keep the nightly run red, which
hides the next real finding. ``pip-audit --ignore-vuln`` would silence them, but it stays silent
after a fix ships. So this script reads ``pip-audit``'s JSON report and lets a finding through only
while **all** of these hold:

* it is in :data:`EXCEPTIONS` for that package (by ID or alias),
* ``pip-audit`` reports no fixed version, and
* the entry's review date has not passed.

Anything else fails, including a crash, a timeout, unreadable output and a report that audited
nothing. Allowed findings are printed on every run.

Adding or renewing an entry needs the operator's approval (``docs/RUNBOOK.md`` §5.1b). Run it with
``make local-ci ARGS="--only pip-audit"``.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

if __package__ in (None, ""):
    # `python scripts/pip_audit_gate.py` puts scripts/, not the repo root, on sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Below local_ci.py's 900 s step budget, so a hang is reported here with a reason.
PIP_AUDIT_TIMEOUT_SECONDS = 840


@dataclass(frozen=True)
class AuditException:
    vuln_id: str
    package: str
    reason: str
    review_by: date  # last day the entry applies


EXCEPTIONS: tuple[AuditException, ...] = (
    AuditException(
        "CVE-2026-92786", "lightgbm",
        "Triggers during SHAP prediction on a crafted model file; no SHAP calls in active code.",
        date(2027, 1, 23),
    ),
    AuditException(
        "CVE-2026-137940", "pillow",
        "Needs ImageMath, which no code here uses; Pillow is only used to compare screenshots.",
        date(2027, 1, 23),
    ),
)


def _canonical(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def evaluate(
    report: object, exceptions: Sequence[AuditException], today: date,
) -> tuple[list[str], list[str]]:
    """``(lines to print, blocked findings)``. Raises on a report that cannot be trusted."""
    notes: list[str] = []
    blocked: list[str] = []
    audited = 0
    for dep in report["dependencies"]:
        if "skip_reason" in dep:
            notes.append(f"NOT AUDITED {dep['name']}: {dep['skip_reason']}")
            continue
        audited += 1
        for vuln in dep["vulns"]:
            ids = {vuln["id"], *vuln.get("aliases", [])}
            fixes = vuln["fix_versions"]
            entry = next((e for e in exceptions
                          if e.vuln_id in ids and _canonical(e.package) == _canonical(dep["name"])),
                         None)
            found = f"{dep['name']} {dep['version']} {vuln['id']}"
            if entry is None:
                why = "not on the exception list"
                if fixes:
                    why += f"; fix released ({', '.join(fixes)})"
            elif fixes:
                why = f"fix released ({', '.join(fixes)}): upgrade and delete the exception"
            elif today > entry.review_by:
                why = f"exception expired on {entry.review_by.isoformat()}"
            else:
                notes.append(f"ALLOWED {found} until {entry.review_by.isoformat()}: {entry.reason}")
                continue
            summary = " ".join(str(vuln.get("description", "")).split())[:200]
            blocked.append(f"BLOCKED {found}: {why}. {summary}".rstrip())
    if not audited:
        raise ValueError("the report audited no packages (wrong --path?)")
    return notes, blocked


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    exceptions: Sequence[AuditException] = EXCEPTIONS,
    today: Optional[date] = None,
    env: Optional[Mapping[str, str]] = None,
    out: Callable[[str], None] = print,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--pip-audit", required=True, help="pinned requirement, e.g. pip-audit@X")
    parser.add_argument("--path", required=True, help="site-packages directory to audit")
    args = parser.parse_args(argv)
    cmd = ["uvx", args.pip_audit, "--format", "json", "--aliases", "on", "--desc", "on",
           "--progress-spinner", "off", "--path", args.path]
    try:
        # stderr is left attached, so a network or resolver error shows up in the log.
        proc = runner(cmd, stdout=subprocess.PIPE, text=True, env=env,
                      timeout=PIP_AUDIT_TIMEOUT_SECONDS)
        if proc.returncode not in (0, 1):
            raise ValueError(f"pip-audit exited {proc.returncode}")
        notes, blocked = evaluate(json.loads(proc.stdout), exceptions, today or date.today())
        if proc.returncode == 1 and not blocked and not any(n.startswith("ALLOWED") for n in notes):
            raise ValueError("pip-audit reported failure but listed no vulnerability")
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError,
            AttributeError) as exc:
        out(f"pip-audit gate: FAIL, no trustworthy result: {type(exc).__name__}: {exc}")
        return 1
    for line in (*notes, *blocked):
        out(line)
    if blocked:
        out(f"pip-audit gate: FAIL ({len(blocked)} blocked)")
        return 1
    out("pip-audit gate: PASS")
    return 0


def _entrypoint() -> int:
    # Every scripts/*.py calls bootstrap() (tests/test_scripts_bootstrap.py). Its .env load is not
    # wanted in the audit tool's process, so pip-audit gets the environment from before it.
    from scripts._bootstrap import bootstrap

    shell_env = dict(os.environ)
    bootstrap()
    return main(env=shell_env)


if __name__ == "__main__":
    sys.exit(_entrypoint())
