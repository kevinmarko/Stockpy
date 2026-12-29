# The second Mac's nightly report got "No route to host" (2026-12-28)

**Status: fixed (#1844). On 2026-12-29 the new script, run from a launchd job on the second Mac,
reported `nightly report: sent`. macOS's reason for blocking the old way is not confirmed.**

## Symptom

On the Mac Studio, three nightly runs (two green, one red) ended with

    nightly report: not sent (ssh exit 255: ssh: connect to host <mini>.local port 22: No route to host)

so the Testing health strip never showed them. The same key and address worked from a terminal,
and from a temporary launchd job that ran `ssh` from `/bin/bash`.

## What was measured

One temporary launchd job on the Studio, two logins seconds apart, same key, options and target:

| `ssh` started by | Result |
|---|---|
| the job's shell | reached the mini (`empty report, nothing saved`) |
| `.venv/bin/python3` (`subprocess.run`) | `No route to host` |

The name resolved in the Python process, so this was not a lookup failure. macOS local-network
privacy is the likely cause, but the Studio's local-network list shows `org.python.python` as
allowed and nothing in the system log named a refusal. One run of each.

## Change

`scripts/nightly_ci_report.py` only builds the report (and checks the target).
`scripts/nightly_ci_send_report.sh` starts `ssh` itself, so no Python process is between the
launchd job's shell and the connection. macOS has no `timeout` command, so a watchdog ends a
send after 60 seconds (`NIGHTLY_CI_REPORT_TIMEOUT_SECONDS`): it sends TERM, then KILL if `ssh`
ignores it. `tests/test_nightly_ci_second_mac.py` pins that the shell is `ssh`'s parent.

Anything else a launchd job on a second Mac must reach on the local network should be started the
same way, or tested from that job first.
