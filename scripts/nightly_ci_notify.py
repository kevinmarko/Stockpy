#!/usr/bin/env python3
"""Send one ntfy push with the result of a nightly local CI run.

Called by ``scripts/nightly_local_ci.sh`` at the very end of each run:

    python scripts/nightly_ci_notify.py --log <run log> --result green|red|deferred|killed|unfinished

It reads the run's own log and pushes a short summary through
``alerting.notify`` (the platform's ntfy channel, ``ALERT_NTFY_TOPIC``):

* green:    low priority, the head commit and the pass count.
* red:      high priority, the failing tests (``FAILED ...`` lines) and failing
            local_ci steps, at most ``MAX_LISTED`` of each, "+N more" after that.
* deferred: default priority, the reason the memory precheck gave (nothing ran).
* killed:   high priority. The wrapper caught a stop signal (SIGTERM, SIGINT or
            SIGHUP: a launchd stop, a shutdown, Ctrl-C) and the run never
            finished. Anything that failed before the stop is listed.
* unfinished: high priority, sent by the NEXT run when it finds the previous
            run's "running" marker with no live process behind it: the script
            was killed outright (SIGKILL), crashed, or the Mac shut down or
            restarted mid-run. ``--log`` is that earlier run's log.

The pytest counts line shown on a red push is the one printed under a failing
local_ci step (``== [i/n] <step>: ...``), labelled with the step, so a suite that
passed before a later step failed is never shown as the failure. Summaries with
only errors (``2 errors in 3.1s``) are matched too (batch review 31, br004/br005).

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
# pytest's final line: "3 failed, 10 passed in 1.2s", "2 errors in 0.5s",
# "5 passed, 1 error in 9.9s" (with or without the ===== frame).
_COUNTS = re.compile(
    r"^=*\s*(\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed)\b.*?) in [0-9.]+s"
)
_BAD_COUNTS = re.compile(r"\b\d+ (?:failed|errors?)\b")
# local_ci.py's step header: "== [3/9] offline: offline suite".
_STEP_HEADER = re.compile(r"^== \[\d+/\d+\] ([a-z][a-z0-9-]*):")
# local_ci.py's per-step result line: "   -> FAIL (exit 1)  [12.3s]".
_STEP_RESULT_BAD = re.compile(r"^\s+-> (?:FAIL|ERROR|TIMEOUT)\b")
_HEAD = re.compile(r"^head: (\S+)")
_DEFERRED = re.compile(r"^== deferred, nothing ran: (.*)$")
# nightly_local_ci.sh's end line for a caught signal: "... exit=143 (stopped by SIGTERM ...)".
_STOPPED_BY = re.compile(r"stopped by (SIG[A-Z]+)")
_START = re.compile(r"^nightly local CI: start (.+)$")
PRIORITY = {"green": "low", "red": "high", "deferred": "default", "killed": "high", "unfinished": "high"}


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
    # (step, counts line): the local_ci step each pytest summary was printed under.
    counts_by_step: List[tuple[Optional[str], str]] = []
    # Steps local_ci marked bad, from each step's own "   -> FAIL" result line
    # (present even when the run is stopped before the closing summary block).
    step_results: List[str] = []
    step: Optional[str] = None
    for l in lines:
        if (h := _STEP_HEADER.match(l)):
            step = h.group(1)
        elif (m := _COUNTS.match(l.strip())):
            counts_by_step.append((step, m.group(1)))
        elif step is not None and _STEP_RESULT_BAD.match(l):
            step_results.append(step)
    counts = [c for _s, c in counts_by_step]
    tests = list(dict.fromkeys(m.group(1) for l in lines if (m := _FAILED_TEST.match(l))))
    steps = list(dict.fromkeys(
        [m.group(1) for l in lines if (m := _FAILED_STEP.match(l))] + step_results
    ))
    deferred_why = next((m.group(1) for l in lines if (m := _DEFERRED.match(l))), None)
    stopped_by = next((m.group(1) for l in lines if (m := _STOPPED_BY.search(l))), None)
    started = next((m.group(1) for l in lines if (m := _START.match(l))), None)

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
    elif result in ("killed", "unfinished"):
        if result == "killed":
            sig = stopped_by or "a stop signal"
            title = "Nightly CI: KILLED (did not finish)"
            body.append(f"The run was stopped by {sig}{at} before it finished "
                        "(a launchd stop, a shutdown or Ctrl-C). Nothing after that point ran.")
        else:
            title = "Nightly CI: UNFINISHED (previous run)"
            when = f" started {started}" if started else ""
            body.append(f"The previous nightly run{when}{at} never finished: it was killed "
                        "outright (SIGKILL), crashed, or the Mac shut down or restarted. "
                        "Found at the start of the next run.")
        body.append("Not green: the suite did not complete.")
        if steps:
            body.append("Steps failed before the stop: " + ", ".join(_listed(steps)))
        if tests:
            body.append("Tests failed before the stop:")
            body.extend("- " + t for t in _listed(tests))
    else:
        n = f" ({len(tests)} test{'s' if len(tests) != 1 else ''})" if tests else ""
        title = f"Nightly CI: RED{n}"
        body.append(f"Failed{at}.")
        # Only a summary printed under a failing step, labelled with it; a
        # suite that passed before a later step failed is never shown as the
        # failure (batch review 31, br005). With no step headers in the log,
        # a summary that itself reports failures or errors is shown.
        bad_counts: List[str] = []
        for st, c in counts_by_step:
            if st is not None and st in steps:
                bad_counts.append(f"{st}: {c}")
            elif st is None and _BAD_COUNTS.search(c):
                bad_counts.append(c)
        body.extend(_listed(bad_counts))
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
