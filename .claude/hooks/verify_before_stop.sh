#!/usr/bin/env bash
# Stop hook -- THE enforcement gate for this repo's targeted-test convention.
#
# WHAT THIS ENFORCES: before a turn is allowed to end, if there are uncommitted Python source changes
# with mapped tests, those mapped tests must pass. This is the blocking counterpart to
# verify_targeted_tests.sh's non-blocking PostToolUse nudge -- that hook can only leave a note after an
# edit; this one can actually stop the turn from ending while a change is left in a known-broken state.
#
# MAPPING (shared with the edit-time hook via _verify_lib.sh::vl_map_tests), per changed module:
#   tier A  tests/test_<base>.py                                  -- the original convention
#   tier B  tests/test_<base>_*.py + the few tests that import it -- capped at 6 per module, 12 overall
# Tier A is always run and its failure OR timeout blocks, exactly as before. Tier B runs afterwards with
# whatever is left of the 100s budget (STOCKPY_STOP_TEST_BUDGET): a failure there blocks too (a failing
# test tied to the changed module), but a mere timeout there does not (not a proven failure) -- it is
# reported via systemMessage.
#
# PASS CACHE: a test file already proven passing against a byte-identical working tree is skipped (see
# _verify_lib.sh for why the key is the whole tree, not "edited file + its tests"). Only passes are
# cached, so a failing test always re-runs and always blocks. Flags are the cheap set (-q --no-header
# -p no:cacheprovider --tb=short --disable-warnings); --maxfail=5 rather than -x so one block still
# shows several failures, since the gate gives up after 2 blocks.
#
# WRONG INTERPRETER IS NOT A TEST FAILURE: if no candidate interpreter can import pytest +
# pydantic_settings, or the only errors are ModuleNotFoundError for packages that requirements*.txt
# declares, the hook prints "hook skipped: interpreter has no project deps" on stderr and allows the
# stop. A real assertion failure, or an ImportError of a repo module, still blocks.
#
# WHY THE RETRY CAP EXISTS: a test can be flaky, or depend on something this sandboxed session
# genuinely cannot fix (missing network, a pre-existing unrelated failure, a fixture only valid in CI).
# Without a cap, this hook could deadlock a session forever -- block, "fix" attempt, block again,
# indefinitely. The marker-file counter allows at most 2 blocking attempts per session; on the 3rd
# consecutive would-be block, the gate releases itself, resets, and instead emits a loud systemMessage
# telling the operator to verify manually. This trades a small risk of missing a real regression for a
# hard guarantee against an unfixable hang.
#
# FAIL-OPEN GUARANTEE: this hook never blocks unless it has actually proven there is something to catch.
# It exits 0 (allow stop) whenever it cannot establish all of: a usable cwd, a stable session_id to key
# the retry counter, a non-empty diff of changed non-test/doc .py files, at least one of those files
# having a mapped test, and a usable python interpreter to run that test with.
set -uo pipefail

hook_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || exit 0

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
cwd="$(jq -r '.cwd // empty' <<<"$input")"
session_id="$(jq -r '.session_id // empty' <<<"$input")"

# Can't operate safely without a working directory.
[ -n "$cwd" ] || exit 0

# No stable key to bound retries against -- fail open rather than risk an unbounded block.
[ -n "$session_id" ] || exit 0

cd "$cwd" || exit 0
# git status paths and the tests/ lookups below are repo-root relative.
repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || repo_root=""
if [ -n "$repo_root" ]; then cd "$repo_root" || exit 0; fi

if ! . "$hook_dir/_verify_lib.sh" 2>/dev/null; then
  echo "verify_before_stop.sh: hook skipped: ${hook_dir}/_verify_lib.sh is missing or unreadable -- the Stop gate is NOT enforcing" >&2
  exit 0
fi

# Changed python files: staged + unstaged + untracked, excluding test/doc/config dirs. NOTE: git status
# --porcelain's rename syntax ("old -> new") is not specially handled here -- taking $2 for a rename line
# yields the old path, which is an acceptable simplification for this gate (a rename with no other
# content change is not the case this hook exists to catch).
# NOTE: `mapfile` and `declare -A` are bash 4+ features, absent from stock macOS's shipped bash (3.2 --
# Apple has never updated it past the last GPLv2 release). Both are avoided here (while-read loop;
# delimited-string membership tests instead of an associative array) so this gate actually enforces on a
# fresh macOS checkout with no Homebrew bash installed, rather than silently erroring out into a
# permanent no-op.
changed_py=()
while IFS= read -r line; do
  [ -n "$line" ] && changed_py+=("$line")
done < <(
  git status --porcelain -- '*.py' 2>/dev/null \
    | awk '{print $2}' \
    | grep -vE '^(tests/|docs/|\.claude/|\.agents/)' || true
)

# Build the deduped tier-A (exact) and tier-B (name family / importers) lists of mapped test files that
# exist on disk.
seen_exact=""
seen_extra=""
exact_files=()
extra_files=()
stop_extra_max="${STOCKPY_VERIFY_STOP_EXTRA_MAX:-12}"
if [ "${#changed_py[@]}" -gt 0 ]; then
  for f in "${changed_py[@]}"; do
    [ -n "$f" ] || continue
    vl_map_tests "$f"
    for t in ${VL_EXACT[@]+"${VL_EXACT[@]}"}; do
      case " $seen_exact " in *" $t "*) continue ;; esac
      seen_exact="$seen_exact $t"
      exact_files+=("$t")
    done
    for t in ${VL_EXTRA[@]+"${VL_EXTRA[@]}"}; do
      case " $seen_extra " in *" $t "*) continue ;; esac
      [ "${#extra_files[@]}" -lt "$stop_extra_max" ] || continue
      seen_extra="$seen_extra $t"
      extra_files+=("$t")
    done
  done
fi
# A file that is tier A for one changed module and tier B for another runs once, as tier A (the stronger
# guarantee: its failure or timeout always blocks).
if [ "${#extra_files[@]}" -gt 0 ] && [ "${#exact_files[@]}" -gt 0 ]; then
  kept=()
  for t in "${extra_files[@]}"; do
    dup=0
    for e in "${exact_files[@]}"; do [ "$t" = "$e" ] && dup=1; done
    [ "$dup" -eq 0 ] && kept+=("$t")
  done
  extra_files=()
  if [ "${#kept[@]}" -gt 0 ]; then extra_files=("${kept[@]}"); fi
fi

# Nothing to enforce -- doc-only turn, chat-only turn, or changes to modules with no mapped test.
[ $(( ${#exact_files[@]} + ${#extra_files[@]} )) -gt 0 ] || exit 0

all_files=()
if [ "${#exact_files[@]}" -gt 0 ]; then all_files=("${exact_files[@]}"); fi
if [ "${#extra_files[@]}" -gt 0 ]; then all_files=(${all_files[@]+"${all_files[@]}"} "${extra_files[@]}"); fi

marker="${TMPDIR:-/tmp}/claude-stop-verify-${session_id}.count"

count=0
if [ -f "$marker" ]; then
  count="$(cat "$marker" 2>/dev/null || echo 0)"
  case "$count" in
    ''|*[!0-9]*) count=0 ;;
  esac
fi

if [ "$count" -ge 2 ]; then
  # 3rd consecutive block attempt: release the gate instead of risking a deadlocked session. Reset the
  # counter for future turns.
  rm -f "$marker" 2>/dev/null || true
  jq -n --arg files "$(printf '%s ' "${all_files[@]}")" \
    '{systemMessage: ("Verification gate released after 2 failed attempts -- targeted tests still failing or unresolved: " + $files + ". Please verify manually before treating this as done.")}'
  exit 0
fi

vl_resolve_timeout
vl_cache_init

# Locate a usable interpreter that has the project deps; if none, can't enforce -- don't block.
vl_pick_python
py_rc=$?
if [ "$py_rc" -eq 2 ]; then
  echo "verify_before_stop.sh: hook skipped: no python interpreter found" >&2
  exit 0
elif [ "$py_rc" -ne 0 ]; then
  echo "verify_before_stop.sh: hook skipped: interpreter has no project deps (cannot import pytest + pydantic_settings; tried:${VL_PY_TRIED})" >&2
  exit 0
fi

# Skip files already proven passing for this exact working tree.
vl_tree_fingerprint
todo_exact=()
todo_extra=()
if [ "${#exact_files[@]}" -gt 0 ]; then
  for t in "${exact_files[@]}"; do
    vl_cache_hit "$t" || todo_exact+=("$t")
  done
fi
if [ "${#extra_files[@]}" -gt 0 ]; then
  for t in "${extra_files[@]}"; do
    vl_cache_hit "$t" || todo_extra+=("$t")
  done
fi

block() { # <files...> -- uses VL_OUTPUT / VL_RC; bumps the retry counter and emits the block decision
  local why="failing"
  vl_is_timeout && why="TIMED OUT (not proven passing)"
  local new_count=$((count + 1))
  mkdir -p "$(dirname "$marker")" 2>/dev/null || true
  printf '%s' "$new_count" > "$marker" 2>/dev/null || true
  jq -n \
    --arg reason "Uncommitted Python changes have a ${why} targeted test -- do not consider this task done yet.

Failing/needs-attention: $(printf '%s ' "$@")

$(vl_tail 45)" \
    '{decision:"block", reason:$reason}'
  exit 0
}

env_skip() {
  echo "verify_before_stop.sh: hook skipped: interpreter has no project deps (${python_bin} cannot import:${VL_ENV_MISSING}; not a test failure, not blocking)" >&2
  exit 0
}

# One shared budget for both tiers (the hook's own settings.json timeout is 120s; the pre-existing inner
# limit was 100s). STOCKPY_STOP_TEST_BUDGET overrides it (tests use a tiny value).
budget="${STOCKPY_STOP_TEST_BUDGET:-100}"
deadline=$(( $(date +%s) + budget ))

# Tier A: the original guarantee. Failure or timeout blocks.
if [ "${#todo_exact[@]}" -gt 0 ]; then
  vl_run_pytest "$budget" --maxfail=5 "${todo_exact[@]}"
  if [ "$VL_RC" -ne 0 ]; then
    if ! vl_is_timeout && vl_env_only_failure; then env_skip; fi
    block "${todo_exact[@]}"
  fi
  for t in "${todo_exact[@]}"; do vl_cache_record "$t"; done
fi

# Tier B: name-family and importer tests, within the remaining budget.
if [ "${#todo_extra[@]}" -gt 0 ]; then
  remaining=$(( deadline - $(date +%s) ))
  if [ "$remaining" -lt 3 ]; then
    jq -n --arg files "${todo_extra[*]}" \
      '{systemMessage: ("Stop gate: the exact-basename tests passed, but no time budget was left for these related tests, so they were not run: " + $files)}'
  else
    vl_run_pytest "$remaining" --maxfail=5 "${todo_extra[@]}"
    if [ "$VL_RC" -ne 0 ]; then
      if vl_is_timeout; then
        jq -n --arg files "${todo_extra[*]}" \
          '{systemMessage: ("Stop gate: the exact-basename tests passed, but these related tests did not finish in the remaining time budget (not a failure, not blocking): " + $files)}'
      else
        if vl_env_only_failure; then env_skip; fi
        block "${todo_extra[@]}"
      fi
    else
      for t in "${todo_extra[@]}"; do vl_cache_record "$t"; done
    fi
  fi
fi

rm -f "$marker" 2>/dev/null || true
exit 0
