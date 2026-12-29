#!/bin/bash
# Send this Mac's recorded nightly result to the Mac that serves the app (RUNBOOK 5.1b).
# Usage: nightly_ci_send_report.sh <python> <user@host>
#
# Python only builds the report; this shell starts ssh. In a launchd job on the second Mac, an
# ssh started by Python got "No route to host" while one started by the shell of the same job
# reached the other Mac (docs/known_issues/nightly_report_no_route_from_python_2026_12.md).
# Always exits 0: a failed send is printed in the run log and never changes the night's result.
PYTHON="$1"
TARGET="$2"
SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
LIMIT="${NIGHTLY_CI_REPORT_TIMEOUT_SECONDS:-60}"

not_sent() {
    echo "nightly report: not sent ($1)"
    exit 0
}

# It also checks the target: a value ssh could read as an option is refused.
OUT="$("$PYTHON" "$SCRIPTS/nightly_ci_report.py" --to "$TARGET")" || not_sent "no report was built"
PAYLOAD="$(printf '%s\n' "$OUT" | tail -n 1)"
[ -n "$PAYLOAD" ] || not_sent "no report was built"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/nightly_report.XXXXXX")" || not_sent "no temporary file"
trap 'rm -rf "$TMP"' EXIT
ERR="$TMP/stderr"
TIMED_OUT="$TMP/timed_out"

# The remote command is not a real program: the key's forced command runs in its place. Without
# one the send fails with "command not found", so an unrestricted key never works by accident.
printf '%s' "$PAYLOAD" | ssh -T -i "$HOME/.ssh/stockpy_nightly_report" -o IdentitiesOnly=yes \
    -o BatchMode=yes -o ConnectTimeout=15 "$TARGET" stockpy-nightly-report >/dev/null 2>"$ERR" &
SSH_PID=$!
# macOS has no `timeout`: a watchdog ends a send that hangs. A connected ssh answers SIGTERM
# with a silent exit 255, so the marker file, not the exit status, says it was a timeout. SIGKILL
# follows for an ssh that is still there.
(sleep "$LIMIT" && : >"$TIMED_OUT" && kill "$SSH_PID" && sleep 5 && kill -9 "$SSH_PID") >/dev/null 2>&1 &
WATCH=$!
# The redirects hide bash's own "Terminated" / "Killed" job notices.
wait "$SSH_PID" 2>/dev/null
RC=$?
# SIGKILL: an ignored SIGTERM is inherited, and the watchdog would then outlive the send.
pkill -9 -P "$WATCH" 2>/dev/null
kill -9 "$WATCH" 2>/dev/null
wait "$WATCH" 2>/dev/null

if [ "$RC" -eq 0 ]; then
    echo "nightly report: sent"
elif [ -e "$TIMED_OUT" ]; then
    not_sent "ssh took longer than ${LIMIT}s"
else
    WHY="$(tr -d '\r' <"$ERR" | grep -v '^[[:space:]]*$' | tail -n 1 | cut -c1-200)"
    not_sent "ssh exit $RC: ${WHY:-no output}"
fi
