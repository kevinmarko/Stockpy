#!/usr/bin/env bash
# PostToolUse hook (Edit|Write) -- runs the webapp TypeScript typecheck after
# any edit under webapp/src/**.
#
# This IS the mock/live API parity gate: webapp/src/api/client.ts's
# `export const api: typeof liveApi = USE_MOCK ? mockApi : liveApi;` is a
# compile-time-only check that mockApi and liveApi haven't drifted apart
# (missing method, wrong return type). Nothing else catches that drift until
# someone happens to run `npm run build` -- a real bug already shipped from
# exactly this gap (see webapp/src/api/client.ts's own comment). Runs the
# project's own unmodified `typecheck` script; no shortcuts.
set -uo pipefail

input=""
first_line=""
if [ ! -t 0 ]; then
  # `read` returns non-zero at EOF when the JSON has no trailing newline but still fills the variable,
  # so test the variable, not read's status (as verify_targeted_tests.sh does). Testing the status
  # left `input` empty for newline-less JSON, i.e. this hook silently allowed.
  IFS= read -r -t 1 first_line || true
  if [ -n "$first_line" ]; then
    input="$(printf '%s\n' "$first_line"; cat)"
  fi
fi
file_path="$(printf '%s' "$input" | jq -r '.tool_input.file_path // .tool_response.filePath // empty')"

case "$file_path" in
  *webapp/src/*)
    # Resolve the repo from this script, not the hook's working directory.
    root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd)" || exit 0
    [ -f "$root/webapp/package.json" ] || exit 0
    command -v npm >/dev/null 2>&1 || { echo "webapp_typecheck.sh: hook skipped: npm not on PATH" >&2; exit 0; }
    # tsc prints its errors on STDOUT, but for a PostToolUse exit 2 Claude Code
    # feeds back only STDERR: the bare `npm run ... typecheck` that was here
    # exited 2 on a type error with an empty message, so the model saw that
    # the hook failed but not one of the errors. Send the output to stderr
    # and exit 2 on any failure.
    out="$(npm run --prefix "$root/webapp" -s typecheck 2>&1)"
    rc=$?
    if [ "$rc" -ne 0 ]; then
      printf 'webapp typecheck (mock/live API parity gate) failed after editing %s (exit %s):\n%s\n' \
        "$file_path" "$rc" "$(printf '%s\n' "$out" | tail -n 60)" >&2
      exit 2
    fi
    ;;
esac
exit 0
