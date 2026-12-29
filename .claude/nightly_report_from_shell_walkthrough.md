# Walkthrough: send the second Mac's nightly report from the shell

## Change

- `scripts/nightly_ci_report.py` only checks the target and builds the report: one JSON line,
  no connection.
- `scripts/nightly_ci_send_report.sh` (new) takes that last line and starts `ssh` itself with the
  dedicated key. A watchdog ends a send that hangs (`NIGHTLY_CI_REPORT_TIMEOUT_SECONDS`,
  default 60). A failed send is named in the run log and it always exits 0.
- `scripts/nightly_local_ci.sh` calls the send script.
- Docs: RUNBOOK 5.1b, the two architecture entries, header comments and
  `docs/known_issues/nightly_report_no_route_from_python_2026_12.md`.

## What was measured

From the known-issues doc: in one temporary launchd job on the second Mac, two logins seconds
apart with the same key, options and target gave different results. `ssh` started by the job's
shell reached the mini; `ssh` started by `.venv/bin/python3` got `No route to host`. One run of
each. macOS local-network privacy is the likely cause, not confirmed.

## Reviews

Two reviews ran. Findings:

- An `ssh` that traps TERM was misreported and could run without bound.
- A carriage return could end up in the printed reason.
- One guard was not pinned by a test.
- Stale references still named the Python script as the sender.
- The known-issues entry said "fixed" too early.

## Still open

The new script has not yet been run from the second Mac's launchd job.
