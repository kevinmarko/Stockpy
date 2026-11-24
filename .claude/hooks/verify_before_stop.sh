#!/usr/bin/env bash
# Stop hook -- THE enforcement gate for this repo's targeted-test convention.
#
# WHAT THIS ENFORCES: before a turn is allowed to end, if there are uncommitted Python source changes
# with mapped tests, those mapped tests must pass. This is the blocking counterpart to
# verify_targeted_tests.sh's non-blocking PostToolUse nudge -- that hook can only leave a note after an
# edit; this one can actually stop the turn from ending while a change is left in a known-broken state.
#
# MAPPING (shared with the edit-time hook via _verify_lib.sh::vl_map_changed), per changed path:
#   tier A  tests/test_<base>.py                                  -- the original convention
#           tests/test_hook_verify_cache.py                       -- for a changed .claude/hooks/*.sh
#   tier B  tests/test_<base>_*.py + the few tests that import it -- capped at 6 per module, 12 overall
#           the changed tests/test_*.py themselves                -- capped per run (see below)
# Every other tests/ docs/ .claude/ .agents/ path stays unmapped.
# Tier A is always run and its failure OR timeout blocks, exactly as before. Tier B runs afterwards with
# whatever is left of the budget: a failure there blocks too (a failing test tied to the change), but a
# mere timeout there does not (not a proven failure) -- it is reported via systemMessage.
# A changed test file is tier B, not A, on purpose: one turn can change dozens of test files, and a blocking
# tier that must run them all inside the budget would time out, block, and repeat. So at most
# STOCKPY_STOP_SELF_TEST_MAX (default 6, at least 1) of them run per Stop, counted after the pass-cache
# filter (files proven on an earlier Stop do not use a slot, so a long list is worked off Stop by Stop);
# the ones over the cap are listed in the systemMessage as NOT run, never silently dropped.
#
# CHUNKS: each tier runs one pytest call per chunk of STOCKPY_STOP_CHUNK (default 3) files and records
# every passing chunk in the pass cache as it passes. A tier that times out or fails part-way therefore keeps
# its progress: the retry (the next Stop) skips the chunks that passed and starts at the one that did not.
#
# TIME BUDGET: settings.json gives this hook 120s. The clock starts at the very top of the script
# (interpreter probes, the fingerprint and the stdin read all spend it), so the total deadline is
# STOCKPY_STOP_TEST_BUDGET (default 100s, leaving ~20s for startup, the `timeout -k 5` kill grace and
# output) from that first line. Probing is capped separately (_verify_lib.sh: 10s each, 15s in all, and
# duplicate interpreters are probed once). Tier A gets what is left but never less than
# STOCKPY_STOP_TIER_A_MIN (default 5s) so it always gets a real chance to prove itself; tier B needs at
# least STOCKPY_STOP_TIER_B_MIN (default 3s) left or is reported as not run.
#
# PASS CACHE: a test file already proven passing against a byte-identical working tree is skipped (see
# _verify_lib.sh for why the key is the whole tree, not "edited file + its tests"). Only passes are
# cached, so a failing test always re-runs and always blocks. Flags are the cheap set (-q --no-header
# -p no:cacheprovider --tb=short --disable-warnings); --maxfail=5 rather than -x so one block still
# shows several failures, since the gate gives up after 2 blocks.
#
# WRONG INTERPRETER IS NOT A TEST FAILURE: if no candidate interpreter can import pytest +
# pydantic_settings, or the only errors are ModuleNotFoundError for packages that requirements.txt
# declares (that file only, import names aliased to their distribution: yaml -> PyYAML, ...), the
# hook prints "hook skipped: interpreter has no project deps" on stderr and allows the stop. A real
# assertion failure, an ImportError of a repo module, or a missing OPTIONAL package
# (requirements-optional.txt, not installed by default) still blocks.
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
# the retry counter, a non-empty diff of changed mappable files (see MAPPING), at least one of those
# files having a mapped test, and a usable python interpreter to run that test with. An env-only failure
# (the interpreter lacks a declared dependency) never ends the run early: the remaining chunks still run,
# so it cannot hide a real failure, and only if nothing real failed does the hook report "skipped".
set -uo pipefail

# The deadline is taken before anything else: every later step (stdin read, probes, fingerprint) spends it.
start_ts="$(date +%s)"
budget="${STOCKPY_STOP_TEST_BUDGET:-100}"
case "$budget" in ''|*[!0-9]*) budget=100 ;; esac
deadline=$(( start_ts + budget ))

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

# Changed files: staged + unstaged + untracked, python files and the hook scripts themselves (which of
# them have tests is _verify_lib.sh::vl_map_changed's call). NOTE: git status --porcelain's rename syntax
# ("old -> new") is not specially handled here -- taking $2 for a rename line yields the old path, which
# is an acceptable simplification for this gate (a rename with no other content change is not the case
# this hook exists to catch).
# NOTE: `mapfile` and `declare -A` are bash 4+ features, absent from stock macOS's shipped bash (3.2 --
# Apple has never updated it past the last GPLv2 release). Both are avoided here (while-read loop;
# delimited-string membership tests instead of an associative array) so this gate actually enforces on a
# fresh macOS checkout with no Homebrew bash installed, rather than silently erroring out into a
# permanent no-op.
changed_paths=()
while IFS= read -r line; do
  [ -n "$line" ] && changed_paths+=("$line")
done < <(
  git status --porcelain -- '*.py' '.claude/hooks/*.sh' 2>/dev/null | awk '{print $2}'
)

# Build the deduped lists of mapped test files that exist on disk:
#   exact_files  tier A, blocks on failure OR timeout: exact-basename tests of changed source modules, and
#                the hook tests when a .claude/hooks/*.sh changed
#   self_files   tier B: the changed tests/test_*.py themselves (capped per run, see STOCKPY_STOP_SELF_TEST_MAX)
#   extra_files  tier B: name-family tests and importers of changed modules
seen_exact=""
seen_self=""
seen_extra=""
exact_files=()
self_files=()
extra_files=()
stop_extra_max="${STOCKPY_VERIFY_STOP_EXTRA_MAX:-12}"
if [ "${#changed_paths[@]}" -gt 0 ]; then
  for f in "${changed_paths[@]}"; do
    [ -n "$f" ] || continue
    vl_map_changed "$f"
    for t in ${VL_EXACT[@]+"${VL_EXACT[@]}"}; do
      case " $seen_exact " in *" $t "*) continue ;; esac
      seen_exact="$seen_exact $t"
      exact_files+=("$t")
    done
    for t in ${VL_SELF[@]+"${VL_SELF[@]}"}; do
      case " $seen_self " in *" $t "*) continue ;; esac
      seen_self="$seen_self $t"
      self_files+=("$t")
    done
    for t in ${VL_EXTRA[@]+"${VL_EXTRA[@]}"}; do
      case " $seen_extra " in *" $t "*) continue ;; esac
      [ "${#extra_files[@]}" -lt "$stop_extra_max" ] || continue
      seen_extra="$seen_extra $t"
      extra_files+=("$t")
    done
  done
fi
# A file that is in two classes runs once, in the stronger one: tier A (its failure or timeout always
# blocks) beats a changed-test run, which beats a name-family/importer run.
if [ "${#self_files[@]}" -gt 0 ]; then
  kept=()
  for t in "${self_files[@]}"; do
    case " $seen_exact " in *" $t "*) continue ;; esac
    kept+=("$t")
  done
  self_files=()
  if [ "${#kept[@]}" -gt 0 ]; then self_files=("${kept[@]}"); fi
fi
if [ "${#extra_files[@]}" -gt 0 ]; then
  kept=()
  for t in "${extra_files[@]}"; do
    case " $seen_exact $seen_self " in *" $t "*) continue ;; esac
    kept+=("$t")
  done
  extra_files=()
  if [ "${#kept[@]}" -gt 0 ]; then extra_files=("${kept[@]}"); fi
fi

# Nothing to enforce -- doc-only turn, chat-only turn, or changes to modules with no mapped test.
[ $(( ${#exact_files[@]} + ${#self_files[@]} + ${#extra_files[@]} )) -gt 0 ] || exit 0

all_files=()
if [ "${#exact_files[@]}" -gt 0 ]; then all_files=("${exact_files[@]}"); fi
if [ "${#self_files[@]}" -gt 0 ]; then all_files=(${all_files[@]+"${all_files[@]}"} "${self_files[@]}"); fi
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
todo_self=()
todo_extra=()
if [ "${#exact_files[@]}" -gt 0 ]; then
  for t in "${exact_files[@]}"; do
    vl_cache_hit "$t" || todo_exact+=("$t")
  done
fi
if [ "${#self_files[@]}" -gt 0 ]; then
  for t in "${self_files[@]}"; do
    vl_cache_hit "$t" || todo_self+=("$t")
  done
fi
if [ "${#extra_files[@]}" -gt 0 ]; then
  for t in "${extra_files[@]}"; do
    vl_cache_hit "$t" || todo_extra+=("$t")
  done
fi

# Tunables (numbers only; each at least 1: `timeout 0` means "no timeout").
tier_a_min="${STOCKPY_STOP_TIER_A_MIN:-5}"
tier_b_min="${STOCKPY_STOP_TIER_B_MIN:-3}"
chunk_size="${STOCKPY_STOP_CHUNK:-3}"
self_max="${STOCKPY_STOP_SELF_TEST_MAX:-6}"
case "$tier_a_min" in ''|*[!0-9]*) tier_a_min=5 ;; esac
case "$tier_b_min" in ''|*[!0-9]*) tier_b_min=3 ;; esac
case "$chunk_size" in ''|*[!0-9]*) chunk_size=3 ;; esac
case "$self_max" in ''|*[!0-9]*) self_max=6 ;; esac
[ "$tier_a_min" -ge 1 ] || tier_a_min=1
[ "$tier_b_min" -ge 1 ] || tier_b_min=1
[ "$chunk_size" -ge 1 ] || chunk_size=1
[ "$self_max" -ge 1 ] || self_max=1

# Changed test files are capped per run (counted AFTER the cache filter, so every Stop makes progress
# through a long list: files proven last time do not use up a slot). The ones over the cap are reported,
# never silently dropped.
notes=()
run_self=()
skipped_self=()
for t in ${todo_self[@]+"${todo_self[@]}"}; do
  if [ "${#run_self[@]}" -lt "$self_max" ]; then run_self+=("$t"); else skipped_self+=("$t"); fi
done
if [ "${#skipped_self[@]}" -gt 0 ]; then
  notes+=("${#skipped_self[@]} changed test file(s) over the per-run cap (STOCKPY_STOP_SELF_TEST_MAX=${self_max}) were NOT run: ${skipped_self[*]}")
fi
todo_b=()
if [ "${#run_self[@]}" -gt 0 ]; then todo_b=("${run_self[@]}"); fi
if [ "${#todo_extra[@]}" -gt 0 ]; then todo_b=(${todo_b[@]+"${todo_b[@]}"} "${todo_extra[@]}"); fi

env_missing=""

block() { # <files...> -- uses VL_OUTPUT / VL_RC; bumps the retry counter and emits the block decision
  local why="failing" also=""
  vl_is_timeout && why="TIMED OUT (not proven passing)"
  if [ "${#notes[@]}" -gt 0 ]; then also="

Also (not blocking): $(printf '%s; ' "${notes[@]}")"; fi
  local new_count=$((count + 1))
  mkdir -p "$(dirname "$marker")" 2>/dev/null || true
  printf '%s' "$new_count" > "$marker" 2>/dev/null || true
  jq -n \
    --arg reason "Uncommitted Python changes have a ${why} targeted test -- do not consider this task done yet.

Failing/needs-attention: $(printf '%s ' "$@")

$(vl_tail 45)${also}" \
    '{decision:"block", reason:$reason}'
  exit 0
}

env_skip() {
  echo "verify_before_stop.sh: hook skipped: interpreter has no project deps (${python_bin} cannot import:${VL_ENV_MISSING}; not a test failure, not blocking)" >&2
  exit 0
}

# run_tier <A|B> <files...> -- one pytest call per chunk of $chunk_size files, each passing chunk recorded
# in the pass cache AS IT PASSES: a run that times out (or fails) part-way keeps the progress it made, so
# the retry starts at the chunk that did not finish instead of repeating the ones that passed.
#   tier A: every chunk gets what is left of the deadline but at least tier_a_min; a failure OR a timeout
#           blocks (exits).
#   tier B: needs tier_b_min left or the remaining files are reported as not run; a failure blocks, a
#           timeout is only a note (nothing was proven failing) and ends the tier.
# An env-only failure (the interpreter lacks a declared dependency) says nothing about the code: remember
# it and keep going, so it can never hide a real failure in a later chunk; if nothing real failed, the
# hook reports "skipped" at the end.
run_tier() {
  local tier="$1" i=0 j n secs
  shift
  local files=("$@") chunk
  n="${#files[@]}"
  while [ "$i" -lt "$n" ]; do
    chunk=()
    j="$i"
    while [ "$j" -lt "$n" ] && [ "${#chunk[@]}" -lt "$chunk_size" ]; do
      chunk+=("${files[$j]}")
      j=$((j + 1))
    done
    secs=$(( deadline - $(date +%s) ))
    if [ "$tier" = "A" ]; then
      [ "$secs" -ge "$tier_a_min" ] || secs="$tier_a_min"
    elif [ "$secs" -lt "$tier_b_min" ]; then
      notes+=("no time budget was left for these tests, so they were not run: ${files[*]:$i}")
      return 0
    fi
    vl_run_pytest "$secs" --maxfail=5 "${chunk[@]}"
    if [ "$VL_RC" -eq 0 ]; then
      for t in "${chunk[@]}"; do vl_cache_record "$t"; done
    elif vl_is_timeout; then
      if [ "$tier" = "A" ]; then block "${chunk[@]}"; fi
      notes+=("these tests did not finish in the remaining time budget (not a failure, not blocking; the ones before them passed and are cached): ${files[*]:$i}")
      return 0
    elif vl_env_only_failure; then
      env_missing="$env_missing$VL_ENV_MISSING"
    else
      block "${chunk[@]}"
    fi
    i="$j"
  done
  return 0
}

run_tier A ${todo_exact[@]+"${todo_exact[@]}"}
run_tier B ${todo_b[@]+"${todo_b[@]}"}

if [ "${#notes[@]}" -gt 0 ]; then
  jq -n --arg m "$(printf 'Stop gate: %s\n' "${notes[@]}")" '{systemMessage: $m}'
fi
if [ -n "$env_missing" ]; then VL_ENV_MISSING="$env_missing"; env_skip; fi

rm -f "$marker" 2>/dev/null || true
exit 0
