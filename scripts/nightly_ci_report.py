#!/usr/bin/env python3
"""Send this Mac's nightly result to the Mac that serves the app (opt-in).

    python scripts/nightly_ci_report.py --to kevin@mac-mini

Run by ``scripts/nightly_local_ci.sh`` after each run when ``NIGHTLY_CI_REPORT_TO`` is set
(the ``user@host`` of the Mac running the daemon). It sends one small JSON object over
``ssh``: the result, the failed steps, the commit tested and when it finished. No log text,
path or setting is sent. The receiving side is ``scripts/nightly_ci_receive_report.sh``, bound
to a dedicated key in ``authorized_keys``, so that key can do nothing else (RUNBOOK 5.1b);
``pilots/testing_health.py`` shows it.

Always exits 0: a failed send is printed in the run log and never changes the result. The
app then keeps the older report, shown with its age and never green after 36 hours.
"""
from __future__ import annotations

import argparse
import json
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SEND_TIMEOUT = 60
#: Not a real program: the key's forced command runs in its place. Without one the send fails
#: with "command not found", so an unrestricted key never works by accident.
REMOTE_COMMAND = "stockpy-nightly-report"
KEY_FILE = Path(".ssh") / "stockpy_nightly_report"
_TARGET_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9.-]*\Z")
_FIELDS = ("result", "exit_code", "stamp_local", "log_name", "failed_steps", "steps",
           "settings_artifacts", "head")


def host_name() -> str:
    name = re.sub(r"[^A-Za-z0-9-]", "-", platform.node().split(".")[0]).strip("-")
    return name[:63] or "unknown-mac"


def build_report(data_root: Optional[Path] = None) -> Dict[str, Any]:
    """The report for the last recorded run. Raises ``ValueError`` when there is none."""
    from pilots import testing_health as th
    from settings import settings

    root = Path(data_root) if data_root is not None else Path(settings.LOCAL_DATA_ROOT).expanduser()
    block, source = th.local_nightly_ci(root)
    if not source["ok"]:
        raise ValueError(str(source["reason"]))
    finished = root.joinpath(*th.NIGHTLY_SUBDIR, th.LAST_STATUS_FILE).stat().st_mtime
    return {
        "schema": th.REPORT_SCHEMA, "host": host_name(),
        "finished_at": datetime.fromtimestamp(finished, timezone.utc).isoformat(),
        **{k: block[k] for k in _FIELDS},
    }


def ssh_command(target: str, home: Optional[Path] = None) -> List[str]:
    if not _TARGET_RE.match(target):
        raise ValueError("NIGHTLY_CI_REPORT_TO must look like user@host")
    key = (home or Path.home()) / KEY_FILE
    return ["ssh", "-T", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=15", target, REMOTE_COMMAND]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--to", required=True, help="user@host of the Mac that serves the app")
    args = parser.parse_args(argv)
    try:
        cmd = ssh_command(args.to)
        payload = json.dumps(build_report())
        proc = subprocess.run(cmd, input=payload, capture_output=True, text=True, timeout=SEND_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - a report must never fail the nightly
        print(f"nightly report: not sent ({type(exc).__name__}: {exc})")
        return 0
    if proc.returncode != 0:
        why = (proc.stderr.strip().splitlines() or ["no output"])[-1][:200]
        print(f"nightly report: not sent (ssh exit {proc.returncode}: {why})")
    else:
        print("nightly report: sent")
    return 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
