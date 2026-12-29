#!/bin/bash
# Receive another Mac's nightly result (built by scripts/nightly_ci_report.py, sent by
# scripts/nightly_ci_send_report.sh) on stdin and save it where pilots/testing_health.py looks for it. Runs on the Mac that serves the app, only as
# the forced command of a dedicated key in ~/.ssh/authorized_keys (docs/RUNBOOK.md 5.1b):
#
#   restrict,command="/bin/bash /path/to/checkout/scripts/nightly_ci_receive_report.sh" ssh-ed25519 AAAA...
#
# It takes no argument, ignores the command the sender asked for, writes one fixed file and
# keeps at most 64 KB. The reader treats the content as untrusted and validates every field.
# Assumes the default LOCAL_DATA_ROOT unless that variable is set in the ssh environment.
set -eu
umask 077
DIR="${LOCAL_DATA_ROOT:-$HOME/.stockpy_local}/logs/nightly_ci"
mkdir -p "$DIR"
TMP="$(mktemp "$DIR/.other_mac_report.XXXXXX")"
trap 'rm -f "$TMP"' EXIT
head -c 65536 >"$TMP"
# An empty body is a broken send: keep the last good report.
[ -s "$TMP" ] || { echo "empty report, nothing saved" >&2; exit 1; }
mv -f "$TMP" "$DIR/other_mac_report.json"
