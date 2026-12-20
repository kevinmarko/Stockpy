#!/usr/bin/env python3
"""Send one ntfy push with the result of a nightly local CI run.

Called by ``scripts/nightly_local_ci.sh`` at the very end of each run:

    python scripts/nightly_ci_notify.py --log <run log> --result green|red|deferred

It reads the run's own log and pushes a short summary through
``alerting.notify`` (the platform's ntfy channel, ``ALERT_NTFY_TOPIC``):

* green:    low priority, the head commit and the pass count.
* red:      high priority, the failing tests (``FAILED ...`` lines) and failing
            local_ci steps, at most ``MAX_LISTED`` of each, "+N more" after that.
* deferred: default priority, the reason the memory precheck gave (nothing ran).

Never fails the nightly: it always exits 0. Anything it cannot read is reported
as unavailable, never guessed (CONSTRAINT #4). With no topic configured
``notify`` is a no-op and this prints that nothing was sent.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import List, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

MAX_LISTED = 5
_FAILED_TEST = re.compile(r"^(?:FAILED|ERROR) (\S+)")
# local_ci.py marks a bad step FAIL, ERROR or TIMEOUT (its BAD_STATUSES): all
# three are named, so a timed-out suite is not reported as "no failing test".
_FAILED_STEP = re.compile(r"^\s+([a-z][a-z0-9-]*)\s+(FAIL|ERROR|TIMEOUT)\b")
_COUNTS = re.compile(r"^=*\s*(\d+ (?:passed|failed)\b.*?) in [0-9.]+s")
_HEAD = re.compile(r"^head: (\S+)")
_DEFERRED = re.compile(r"^== deferred, nothing ran: (.*)$")
PRIORITY = {"green": "low", "red": "high", "deferred": "default"}


def _listed(items: List[str]) -> List[str]:
    shown = items[:MAX_LISTED]
    if len(items) > MAX_LISTED:
        shown.append(f"(+{len(items) - MAX_LISTED} more)")
    return shown


def summarize(log_text: Optional[str], result: str) -> tuple[str, str]:
    """(title, message) for one run. ``log_text`` None means the log was unreadable."""
    if log_text is None:
        lines: List[str] = []
    else:
        lines = log_text.splitlines()
    head = next((m.group(1) for l in lines if (m := _HEAD.match(l))), None)
    counts = [m.group(1) for l in lines if (m := _COUNTS.match(l.strip()))]
    tests = list(dict.fromkeys(m.group(1) for l in lines if (m := _FAILED_TEST.match(l))))
    steps = list(dict.fromkeys(m.group(1) for l in lines if (m := _FAILED_STEP.match(l))))
    deferred_why = next((m.group(1) for l in lines if (m := _DEFERRED.match(l))), None)

    at = f" at {head}" if head else ""
    body: List[str] = []
    if log_text is None:
        body.append("Run log unreadable: details unavailable.")
    if result == "green":
        title = "Nightly CI: green"
        body.append(f"Every step passed{at}.")
        if counts:
            body.append(counts[-1])
    elif result == "deferred":
        title = "Nightly CI: deferred (nothing ran)"
        body.append(f"The memory precheck never passed{at}: {deferred_why or 'reason unavailable'}.")
        body.append("Not red, not green: no test ran.")
    else:
        n = f" ({len(tests)} test{'s' if len(tests) != 1 else ''})" if tests else ""
        title = f"Nightly CI: RED{n}"
        body.append(f"Failed{at}.")
        if counts:
            body.append(counts[-1])
        if steps:
            body.append("Steps: " + ", ".join(_listed(steps)))
        if tests:
            body.append("Tests:")
            body.extend("- " + t for t in _listed(tests))
        elif log_text is not None:
            body.append("No failing test named in the log (a step failed outside pytest?).")
    return title, "\n".join(body)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--log", required=True, help="the run's log file")
    parser.add_argument("--result", required=True, choices=sorted(PRIORITY))
    args = parser.parse_args(argv)
    try:
        text: Optional[str] = Path(args.log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = None
    title, message = summarize(text, args.result)
    try:
        from alerting import notify

        sent = notify(title=title, message=message, priority=PRIORITY[args.result])
    except Exception as exc:  # noqa: BLE001 - a notification must never fail the nightly
        print(f"nightly notify: not sent ({type(exc).__name__}: {exc})")
        return 0
    print(f"nightly notify: {'sent' if sent else 'not sent (no ALERT_NTFY_TOPIC, or ntfy refused)'}: {title}")
    return 0


if __name__ == "__main__":
    # Every scripts/*.py calls bootstrap() (tests/test_scripts_bootstrap.py): it
    # re-execs under .venv's interpreter and loads .env. Here, not at import
    # time, so a test that imports summarize() never re-execs.
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
