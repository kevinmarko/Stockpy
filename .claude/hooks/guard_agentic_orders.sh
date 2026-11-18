#!/usr/bin/env bash
# PreToolUse hook (Robinhood MCP tools named place_* / decline_* / cancel_* /
# exercise_*) -- the code-enforced order guard for the unattended agentic
# cycle. It pipes the hook JSON to `python -m execution.agentic_order_guard hook`
# and passes its stdout through: Claude Code's PreToolUse deny JSON to block the
# call, nothing to allow it. With no running cycle the guard allows everything
# (an attended /rh-execute keeps the skill's own confirmation flow).
#
# FAIL CLOSED: a silent hook failure would let the order through, so when no
# interpreter can be found, or the Python side exits non-zero, times out, or
# prints something that is not a decision, this script DENIES on its own: it
# prints the deny JSON, writes the reason to stderr and exits 2 (a PreToolUse
# blocking error). The settings.json registration also sets
# "onFailure": "block" so a hook that cannot start at all blocks too.
set -uo pipefail

deny() {
  local reason="agentic order guard: $1 (hook failed closed)"
  reason="${reason//\\/\\\\}"
  reason="${reason//\"/\\\"}"
  printf '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "%s"}}\n' "$reason"
  printf '%s\n' "$reason" >&2
  exit 2
}

payload="$(cat 2>/dev/null)" || payload=""

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || deny "hook directory unresolvable"
repo_root="$(cd "$script_dir/../.." 2>/dev/null && pwd)" || deny "repo root unresolvable"

# Interpreter: this checkout's .venv -> the main checkout's .venv (a git
# worktree has none of its own; its --git-common-dir is the main checkout's
# .git). No system-python fallback: without the repo's deps the guard cannot
# read settings, so it must deny rather than guess.
python_bin=""
if [ -x "$repo_root/.venv/bin/python3" ]; then
  python_bin="$repo_root/.venv/bin/python3"
else
  common_dir="$(git -C "$repo_root" rev-parse --git-common-dir 2>/dev/null)" || common_dir=""
  if [ -n "$common_dir" ]; then
    main_root="$(cd "$repo_root" 2>/dev/null && cd "$common_dir/.." 2>/dev/null && pwd)" || main_root=""
    if [ -n "$main_root" ] && [ -x "$main_root/.venv/bin/python3" ]; then
      python_bin="$main_root/.venv/bin/python3"
    fi
  fi
fi
[ -n "$python_bin" ] || deny "no .venv/bin/python3 interpreter found"

cd "$repo_root" 2>/dev/null || deny "cannot cd to the repo root"

# Bound the run below the hook's 15 s timeout: GNU `timeout` / `gtimeout`,
# else perl's alarm (stock macOS has perl but no `timeout`). A timeout is a
# non-zero exit, i.e. a denial.
GUARD_TIMEOUT_S=10
if command -v timeout >/dev/null 2>&1; then
  out="$(printf '%s' "$payload" | timeout "$GUARD_TIMEOUT_S" "$python_bin" -m execution.agentic_order_guard hook 2>/dev/null)"
  rc=$?
elif command -v gtimeout >/dev/null 2>&1; then
  out="$(printf '%s' "$payload" | gtimeout "$GUARD_TIMEOUT_S" "$python_bin" -m execution.agentic_order_guard hook 2>/dev/null)"
  rc=$?
elif command -v perl >/dev/null 2>&1; then
  out="$(printf '%s' "$payload" | perl -e 'alarm shift; exec @ARGV or exit 127' "$GUARD_TIMEOUT_S" "$python_bin" -m execution.agentic_order_guard hook 2>/dev/null)"
  rc=$?
else
  out="$(printf '%s' "$payload" | "$python_bin" -m execution.agentic_order_guard hook 2>/dev/null)"
  rc=$?
fi

[ "$rc" -eq 0 ] || deny "guard process failed (exit $rc)"
if [ -n "$out" ]; then
  case "$out" in
    *'"permissionDecision"'*) printf '%s\n' "$out" ;;
    *) deny "guard printed no decision" ;;
  esac
fi
exit 0
