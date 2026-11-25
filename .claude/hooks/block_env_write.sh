#!/usr/bin/env bash
# PreToolUse hook (Edit|Write) -- blocks any edit to the literal `.env` file.
#
# .env holds live secrets (STATE_API_TOKEN, FOLLOW_API_TOKEN, RH_PASSWORD,
# RH_MFA_SECRET, DATABASE_URL, ...) and every *_WRITES_ENABLED-style flag in
# this repo is deliberately hand-set-only (see CLAUDE.md/AGENTS.md and
# settings.py's own field descriptions, e.g. STRATEGY_WRITES_ENABLED /
# AUTOMATION_WRITES_ENABLED / BROKERAGE_CONNECT_ENABLED -- "Never GUI-writable
# ... hand-set in .env only") -- an agent should never be the one editing this
# file. `.env.example` and other dotenv-like files are NOT blocked; only the
# exact basename `.env` is.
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
file_path="$(printf '%s' "$input" | jq -r '.tool_input.file_path // empty')"

if [ -n "$file_path" ] && [ "$(basename -- "$file_path")" = ".env" ]; then
  jq -n '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: ".env holds live secrets and every write-gate flag in this repo is hand-set-only by design (CLAUDE.md/AGENTS.md, settings.py) — edit it yourself outside Claude Code."
    }
  }'
fi
