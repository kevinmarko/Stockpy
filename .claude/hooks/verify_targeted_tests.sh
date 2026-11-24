#!/usr/bin/env bash
# PostToolUse hook (Edit|Write) -- after an edit to a *.py file or to one of the .claude/hooks/*.sh
# scripts, runs the tests mapped to it (see _verify_lib.sh::vl_map_changed: a module maps to
# tests/test_<base>.py, then tests/test_<base>_*.py, then the few tests that import it; an edited
# tests/test_*.py maps to itself; an edited hook script maps to tests/test_hook_verify_cache.py) and
# surfaces failures inline as additionalContext.
#
# NON-BLOCKING / informative only: this is a PostToolUse hook, so the tool call already happened --
# there is nothing left to deny. It never emits hookSpecificOutput.permissionDecision (that's a
# PreToolUse-only concept); it only ever emits additionalContext on failure/deferral, and exits 0
# unconditionally so it can never itself fail the turn. A module with no mapped test is left alone --
# this only enforces tests that already exist, it never demands new ones.
#
# COST CONTROLS (this hook runs after EVERY edit, serially, so it has to stay cheap; the Stop gate,
# verify_before_stop.sh, is what enforces completeness):
#   * -x / --tb=short / -p no:cacheprovider / --no-header: stop at the first failure, no cache writes.
#   * Timeout STOCKPY_EDIT_TEST_TIMEOUT (default 40s). A timeout is not a failure: the file is marked
#     slow for 30 min and left to the Stop gate, so later edits don't pay for it again.
#   * Only the exact-basename file runs here when the mapped set is bigger than 3 files; the rest
#     (name family + importers) is left to the Stop gate. With no exact file and a big set, nothing runs.
#   * Pass cache keyed on the whole working-tree fingerprint (see _verify_lib.sh): an identical tree that
#     already passed is not re-run, and the Stop gate reuses the entries recorded here.
#   * Wrong interpreter (no project deps) => one stderr line and skip, never a bogus failure.
set -uo pipefail

hook_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || exit 0
orig_pwd="$(pwd -P)"

# `read` returns non-zero at EOF without a trailing newline but still fills the variable, so test the
# variable, not read's status (hook JSON is not guaranteed to end in a newline).
input=""
first_line=""
if [ ! -t 0 ]; then
  IFS= read -r -t 1 first_line || true
  if [ -n "$first_line" ]; then
    input="$(printf '%s\n' "$first_line"; cat)"
  fi
fi
file_path="$(jq -r '.tool_input.file_path // .tool_response.filePath // empty' <<<"$input")"

# Only care about .py files and the hook scripts (.sh; narrowed to .claude/hooks/ once the path is
# repo-relative below).
case "$file_path" in
  *.py|*.sh) ;;
  *) exit 0 ;;
esac

# Claude Code passes absolute paths: reduce to a repo-relative one (and ignore files outside this repo).
root="$(git rev-parse --show-toplevel 2>/dev/null)" || exit 0
[ -n "$root" ] || exit 0
root_p="$(cd "$root" 2>/dev/null && pwd -P)" || exit 0
case "$file_path" in
  /*) abs_path="$file_path" ;;
  *) abs_path="$orig_pwd/${file_path#./}" ;;
esac
case "$abs_path" in
  "$root"/*) rel_path="${abs_path#"$root"/}" ;;
  "$root_p"/*) rel_path="${abs_path#"$root_p"/}" ;;
  *) exit 0 ;;
esac
cd "$root" || exit 0

# shellcheck source=_verify_lib.sh
. "$hook_dir/_verify_lib.sh" 2>/dev/null || exit 0

# Mapping policy lives in the lib, shared with the Stop gate: a changed tests/test_*.py runs itself, a
# changed .claude/hooks/*.sh runs the hook tests, and docs/ .agents/ .venv/ node_modules/ and every other
# tests/ or .claude/ path (conftest.py, helpers, other config, any other .sh) map to nothing.
vl_map_changed "$rel_path"
# The edited file itself (a test) is the one file the edit is about: at edit time it is as exact as it gets.
# (The Stop gate treats changed test files as a separate, capped, non-blocking-on-timeout class.)
for f in ${VL_SELF[@]+"${VL_SELF[@]}"}; do VL_EXACT+=("$f"); done
total=$(( ${#VL_EXACT[@]} + ${#VL_EXTRA[@]} ))
[ "$total" -gt 0 ] || exit 0

# Edit-time subset: everything when small, else only the exact-basename file, else nothing.
edit_max="${STOCKPY_EDIT_TEST_MAX_FILES:-3}"
edit_files=()
if [ "$total" -le "$edit_max" ]; then
  for f in ${VL_EXACT[@]+"${VL_EXACT[@]}"} ${VL_EXTRA[@]+"${VL_EXTRA[@]}"}; do
    edit_files+=("$f")
  done
elif [ "${#VL_EXACT[@]}" -gt 0 ]; then
  edit_files=("${VL_EXACT[0]}")
fi
[ "${#edit_files[@]}" -gt 0 ] || exit 0

vl_resolve_timeout
vl_cache_init

vl_pick_python
py_rc=$?
if [ "$py_rc" -eq 2 ]; then
  echo "verify_targeted_tests.sh: hook skipped: no python interpreter found" >&2
  exit 0
elif [ "$py_rc" -ne 0 ]; then
  echo "verify_targeted_tests.sh: hook skipped: interpreter has no project deps (cannot import pytest + pydantic_settings; tried:${VL_PY_TRIED})" >&2
  exit 0
fi

vl_tree_fingerprint

run_files=()
for f in "${edit_files[@]}"; do
  if vl_cache_hit "$f"; then continue; fi   # proven passing for this exact tree
  if vl_slow_recent "$f"; then continue; fi # timed out recently: deferred to the Stop gate
  run_files+=("$f")
done
[ "${#run_files[@]}" -gt 0 ] || exit 0

edit_timeout="${STOCKPY_EDIT_TEST_TIMEOUT:-40}"
vl_run_pytest "$edit_timeout" -x "${run_files[@]}"

if [ "$VL_RC" -eq 0 ]; then
  for f in "${run_files[@]}"; do vl_cache_record "$f"; done
  # Quiet on success -- avoid noisy spam on every edit.
  exit 0
fi

if vl_is_timeout; then
  for f in "${run_files[@]}"; do vl_slow_mark "$f"; done
  jq -n \
    --arg ctx "Targeted test(s) ${run_files[*]} did not finish within ${edit_timeout}s after editing ${rel_path}. This is NOT a failure -- they are deferred to the Stop gate (verify_before_stop.sh) and skipped at edit time for the next 30 minutes." \
    '{hookSpecificOutput:{hookEventName:"PostToolUse", additionalContext:$ctx}}'
  exit 0
fi

if vl_env_only_failure; then
  echo "verify_targeted_tests.sh: hook skipped: interpreter has no project deps (${python_bin} cannot import:${VL_ENV_MISSING})" >&2
  exit 0
fi

jq -n \
  --arg ctx "Targeted test(s) ${run_files[*]} FAILED after editing ${rel_path} (stopped at the first failure, -x). Fix before considering this change done. Output (tail):
$(vl_tail 45)" \
  '{hookSpecificOutput:{hookEventName:"PostToolUse", additionalContext:$ctx}}'

exit 0
