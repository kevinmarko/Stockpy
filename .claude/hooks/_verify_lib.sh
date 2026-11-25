#!/usr/bin/env bash
# Shared helpers for .claude/hooks/verify_targeted_tests.sh (PostToolUse, non-blocking) and
# .claude/hooks/verify_before_stop.sh (Stop, the blocking gate). SOURCED, never executed.
#
# Why a shared file: the two hooks MUST agree on (a) which test files an edited module maps to,
# (b) which interpreter runs them and (c) what "already proven passing" means, otherwise the Stop gate
# could skip something the edit-time hook never proved. Bash 3.2 compatible (macOS stock bash): no
# associative arrays, no mapfile, no `${var,,}`; empty arrays are only expanded behind a length guard.
#
# ---------------------------------------------------------------------------------------------------
# PASS CACHE (what makes a re-run skippable) -- soundness argument
#
# A test file is skipped only if it passed, with the same interpreter and the same pytest selection,
# against a byte-identical WORKING TREE: the fingerprint hashes HEAD + `git diff HEAD --binary` (every
# tracked change, staged or not) + the content of every untracked non-ignored file. It deliberately does
# NOT hash only "the edited file + its tests": a test can import any module, so a pass proven before an
# unrelated file changed says nothing about the final tree. Any change anywhere (including a docs edit)
# therefore invalidates every entry, which is the price of never serving a stale pass at the Stop gate.
# Only PASSES are cached; a failing test is never recorded, so it always re-runs and always blocks.
# Entries also expire after VL_CACHE_TTL seconds (clock/time-dependent tests, venv upgrades). Anything
# that stops the fingerprint being computed (no HEAD, >300 untracked files, no sha tool, unwritable temp
# dir, or an untracked entry whose content cannot be hashed: an unreadable file, a nested git repo, a
# fifo) disables caching for that call: the tests simply run. Untracked paths are read NUL-separated
# (`ls-files -z`) and hashed one by one, so no path spelling and no unhashable neighbour can silently
# truncate the digest. Cache lives under $TMPDIR, never the repo.
# ---------------------------------------------------------------------------------------------------

# Same selection as before this file existed.
VL_PYTEST_MARK='not network and not slow'
# Max extra (non-exact) mapped test files per edited module.
VL_EXTRA_MAX="${STOCKPY_VERIFY_EXTRA_MAX:-6}"
VL_CACHE_TTL="${STOCKPY_VERIFY_CACHE_TTL:-1800}"
VL_SLOW_TTL=1800
VL_CACHE_DIR=""
VL_FP=""
VL_OUTPUT=""
VL_RC=0
VL_EXACT=()
VL_EXTRA=()
VL_SELF=()
python_bin=""
timeout_bin=""
VL_PY_TRIED=""
# Interpreter probing is bounded: each probe by VL_PROBE_EACH seconds, all probes of one vl_pick_python by
# VL_PROBE_BUDGET (the Stop hook runs under a 120s hook timeout and must never spend it probing).
VL_PROBE_EACH="${STOCKPY_VERIFY_PROBE_TIMEOUT:-10}"
VL_PROBE_BUDGET="${STOCKPY_VERIFY_PROBE_BUDGET:-15}"
VL_PROBE_SPENT=0
# Numbers only, and at least 1s: `timeout 0` would mean "no timeout", and a non-number would break the
# arithmetic below.
case "$VL_PROBE_EACH" in ''|*[!0-9]*) VL_PROBE_EACH=10 ;; esac
case "$VL_PROBE_BUDGET" in ''|*[!0-9]*) VL_PROBE_BUDGET=15 ;; esac
[ "$VL_PROBE_EACH" -ge 1 ] || VL_PROBE_EACH=1
# The behavioural tests of these hook scripts: what a change to .claude/hooks/*.sh maps to.
VL_HOOK_TEST="tests/test_hook_verify_cache.py"

if command -v sha256sum >/dev/null 2>&1; then
  VL_HASH_KIND="sha256sum"
elif command -v shasum >/dev/null 2>&1; then
  VL_HASH_KIND="shasum"
else
  VL_HASH_KIND=""
fi

vl_hash() {
  case "$VL_HASH_KIND" in
    sha256sum) sha256sum | cut -d' ' -f1 ;;
    shasum) shasum -a 256 | cut -d' ' -f1 ;;
    *) return 1 ;;
  esac
}

# GNU coreutils' `timeout` isn't on stock macOS (only `gtimeout` via Homebrew coreutils). Stock macOS
# does have perl, so vl_perl_timeout stands in for it (same `[-k secs] secs cmd...` calling form and
# exit 124 on a timeout, which vl_is_timeout reads). Without any of them the run is unbounded, and an
# unbounded pytest under the Stop hook outlives the hook's own 120 s timeout: Claude Code then drops
# the hook and the turn ends UNBLOCKED, i.e. the gate silently fails open. Running without a wrapper
# is kept only as the last resort (no timeout, no gtimeout, no perl).
vl_resolve_timeout() {
  if command -v timeout >/dev/null 2>&1; then
    timeout_bin="timeout"
  elif command -v gtimeout >/dev/null 2>&1; then
    timeout_bin="gtimeout"
  elif command -v perl >/dev/null 2>&1; then
    timeout_bin="vl_perl_timeout"
  else
    timeout_bin=""
  fi
}

# vl_perl_timeout [-k <grace secs>] <secs> <cmd...> -- GNU `timeout` semantics for what these hooks use:
# runs cmd in its own process group, on expiry sends SIGTERM to the group, then SIGKILL after the grace,
# and exits 124; otherwise exits with cmd's status (128+N when a signal N killed it). Whole seconds only
# (alarm); a fractional value rounds up so it never means "no limit".
vl_perl_timeout() {
  perl -e '
    use POSIX ();
    my $grace = 0;
    if (@ARGV && $ARGV[0] eq "-k") { shift @ARGV; $grace = shift @ARGV; }
    my $secs = shift @ARGV;
    $secs = POSIX::ceil($secs); $secs = 1 if $secs < 1;
    $grace = POSIX::ceil($grace);
    my $pid = fork();
    exit 125 unless defined $pid;
    if ($pid == 0) { setpgrp(0, 0); exec { $ARGV[0] } @ARGV; exit 127; }
    $SIG{ALRM} = sub {
      kill "TERM", -$pid;
      for (my $i = 0; $i < $grace * 10; $i++) {
        last if waitpid($pid, POSIX::WNOHANG()) > 0;
        select(undef, undef, undef, 0.1);
      }
      kill "KILL", -$pid;
      waitpid($pid, 0);
      exit 124;
    };
    alarm $secs;
    waitpid($pid, 0);
    my $st = $?;
    alarm 0;
    exit(($st & 127) ? 128 + ($st & 127) : ($st >> 8));
  ' -- "$@"
}

# Per-worktree cache dir (content-addressed entries, so sharing it between sessions is safe).
# STOCKPY_VERIFY_CACHE=0 disables it; STOCKPY_VERIFY_CACHE_DIR relocates it (tests use this).
vl_cache_init() {
  VL_CACHE_DIR=""
  [ "${STOCKPY_VERIFY_CACHE:-1}" = "0" ] && return 0
  local base="${STOCKPY_VERIFY_CACHE_DIR:-}" flat
  if [ -z "$base" ]; then
    flat="$(pwd -P)"
    flat="${flat//[^A-Za-z0-9]/_}"
    base="${TMPDIR:-/tmp}/claude-verify-cache-$(id -u 2>/dev/null || echo 0)-${flat: -90}"
  fi
  mkdir -p "$base/pass" "$base/slow" "$base/probe" 2>/dev/null || return 0
  chmod 700 "$base" 2>/dev/null || true
  VL_CACHE_DIR="$base"
  # Opportunistic prune so the dir never grows unbounded. Only our own three subdirectories: a relocated
  # STOCKPY_VERIFY_CACHE_DIR may be a directory that also holds things that are not ours.
  find "$base/pass" "$base/slow" "$base/probe" -type f -mmin +1440 -delete 2>/dev/null || true
}

vl_cache_key() { printf '%s' "${1//\//__}"; }

# vl_tree_fingerprint -- sets VL_FP to a digest of the whole working tree + interpreter + selection,
# or "" when it cannot be computed safely (callers then run the tests, never skip).
vl_tree_fingerprint() {
  VL_FP=""
  [ -n "$VL_CACHE_DIR" ] && [ -n "$VL_HASH_KIND" ] || return 0
  local head diff_out n=0 f h acc="" lst ok=1
  head="$(git rev-parse --verify -q HEAD 2>/dev/null)" || return 0
  diff_out="$(git diff HEAD --binary --no-ext-diff --no-textconv --no-renames --no-color 2>/dev/null)" || return 0
  # Untracked, non-ignored files: NUL-separated (a command substitution cannot carry NULs, hence the temp
  # file) and hashed one by one. `git hash-object --stdin-paths` would die at the first path it cannot open
  # (a dangling symlink, a nested repo's "dir/") and silently drop every path after it.
  lst="$VL_CACHE_DIR/pass/.untracked.$$" # under pass/: the prune covers it if a kill ever strands it
  git ls-files -z -o --exclude-standard > "$lst" 2>/dev/null || { rm -f "$lst" 2>/dev/null; return 0; }
  while IFS= read -r -d '' f; do
    n=$((n + 1))
    [ "$n" -le 300 ] || { ok=0; break; }
    if [ -L "$f" ]; then
      h="link:$(readlink "$f" 2>/dev/null)"
    elif [ -f "$f" ]; then
      h="$(git hash-object --no-filters -- "$f" 2>/dev/null)" || { ok=0; break; }
      [ -n "$h" ] || { ok=0; break; }
    else
      ok=0; break # a directory (nested repo), fifo, socket...: its content cannot be proven unchanged
    fi
    acc="${acc}$(printf '%q' "$f") ${h}"$'\n'
  done < "$lst"
  rm -f "$lst" 2>/dev/null
  [ "$ok" -eq 1 ] || return 0
  VL_FP="$(printf 'head %s\npython %s\nmark %s\ndiff\n%s\nuntracked\n%s' "$head" "$python_bin" "$VL_PYTEST_MARK" "$diff_out" "$acc" | vl_hash)" || VL_FP=""
}

# Both age checks read "<value> <epoch>" files; `read` sets the variables even without a trailing newline.
vl_age_ok() { # $1 epoch, $2 max age seconds
  case "$1" in ''|*[!0-9]*) return 1 ;; esac
  [ $(( $(date +%s) - $1 )) -le "$2" ]
}

# vl_cache_hit <test path> -- 0 iff that file passed for exactly this fingerprint, recently.
vl_cache_hit() {
  [ -n "$VL_FP" ] && [ -n "$VL_CACHE_DIR" ] || return 1
  local f="$VL_CACHE_DIR/pass/$(vl_cache_key "$1")" fp ts
  [ -f "$f" ] || return 1
  read -r fp ts < "$f" 2>/dev/null
  [ "$fp" = "$VL_FP" ] && vl_age_ok "${ts:-}" "$VL_CACHE_TTL"
}

vl_cache_record() { # <test path> -- only ever called after a passing run
  [ -n "$VL_FP" ] && [ -n "$VL_CACHE_DIR" ] || return 0
  local f="$VL_CACHE_DIR/pass/$(vl_cache_key "$1")"
  { printf '%s %s\n' "$VL_FP" "$(date +%s)" > "$f.$$" && mv -f "$f.$$" "$f"; } 2>/dev/null || rm -f "$f.$$" 2>/dev/null
  return 0
}

# Edit-time deferral: a file that timed out recently is left to the Stop gate instead of burning the
# edit-time budget again on every following edit.
vl_slow_mark() {
  [ -n "$VL_CACHE_DIR" ] || return 0
  printf 'slow %s\n' "$(date +%s)" > "$VL_CACHE_DIR/slow/$(vl_cache_key "$1")" 2>/dev/null || true
}
vl_slow_recent() {
  [ -n "$VL_CACHE_DIR" ] || return 1
  local f="$VL_CACHE_DIR/slow/$(vl_cache_key "$1")" tag ts
  [ -f "$f" ] || return 1
  read -r tag ts < "$f" 2>/dev/null
  vl_age_ok "${ts:-}" "$VL_SLOW_TTL"
}

# ---------------------------------------------------------------------------------------------------
# Interpreter resolution. Order: STOCKPY_HOOK_PYTHON (explicit operator choice) -> this checkout's
# .venv -> the main checkout's .venv (a git worktree has none of its own; --git-common-dir points at the
# main checkout's .git, so its parent holds the shared .venv) -> python3/python on PATH. The first
# candidate that can import the project's baseline deps (pytest + pydantic_settings) wins, so a stale
# .venv or a bare container python never decides the outcome: running project tests under an interpreter
# with no project deps yields hundreds of ModuleNotFoundError collection errors that say nothing about
# the change under test (seen: tests/test_local_ci.py, 72 collection errors, 149 passed under the venv).
# Probe results are cached per interpreter (ok 1h, bad 2 min so a fresh `pip install` is noticed).
# ---------------------------------------------------------------------------------------------------
vl_probe_python() { # <python> -- 0 iff it can import pytest + pydantic_settings
  local py="$1" f="" res="" ts="" rc secs left t0
  if [ -n "$VL_CACHE_DIR" ]; then
    f="$VL_CACHE_DIR/probe/$(vl_cache_key "$py")"
    if [ -f "$f" ]; then
      read -r res ts < "$f" 2>/dev/null
      if [ "$res" = "ok" ] && vl_age_ok "${ts:-}" 3600; then return 0; fi
      if [ "$res" = "bad" ] && vl_age_ok "${ts:-}" 120; then return 1; fi
    fi
  fi
  # Bounded: one probe never runs longer than VL_PROBE_EACH, and all probes of this pick together never
  # longer than VL_PROBE_BUDGET. An interpreter we ran out of budget for is "unusable" (not cached: it
  # was never actually probed), which only ever degrades to the hook's fail-open skip.
  left=$(( VL_PROBE_BUDGET - VL_PROBE_SPENT ))
  [ "$left" -gt 0 ] || return 1
  secs="$VL_PROBE_EACH"
  [ "$left" -lt "$secs" ] && secs="$left"
  t0="$(date +%s)"
  if [ -n "$timeout_bin" ]; then
    "$timeout_bin" "$secs" "$py" -c 'import pytest, pydantic_settings' >/dev/null 2>&1
  else
    "$py" -c 'import pytest, pydantic_settings' >/dev/null 2>&1
  fi
  rc=$?
  VL_PROBE_SPENT=$(( VL_PROBE_SPENT + $(date +%s) - t0 ))
  if [ -n "$f" ]; then
    if [ "$rc" -eq 0 ]; then res="ok"; else res="bad"; fi
    printf '%s %s\n' "$res" "$(date +%s)" > "$f" 2>/dev/null || true
  fi
  return "$rc"
}

# vl_cand_key <path> -- identity of a candidate interpreter for de-duplication: the physical directory
# plus the name as given. The name is deliberately NOT resolved through symlinks: .venv/bin/python3 is a
# symlink to the base interpreter, but runs in a different environment (the venv's site-packages).
vl_cand_key() {
  local d b
  case "$1" in */*) d="${1%/*}"; b="${1##*/}" ;; *) d="."; b="$1" ;; esac
  [ -n "$d" ] || d="/"
  d="$(cd "$d" 2>/dev/null && pwd -P)" || d="${1%/*}"
  printf '%s/%s' "$d" "$b"
}

# vl_pick_python -- sets python_bin. Returns 0 usable, 1 candidates exist but none has the project deps
# (VL_PY_TRIED lists them), 2 no interpreter at all. Candidates that are the same executable (e.g.
# STOCKPY_HOOK_PYTHON naming the .venv one, or an activated venv on PATH) are probed once.
vl_pick_python() {
  python_bin=""
  VL_PY_TRIED=""
  VL_PROBE_SPENT=0
  local cands=() c n common_dir main_root here resolved seen="|" key
  if [ -n "${STOCKPY_HOOK_PYTHON:-}" ]; then
    resolved="$(command -v "$STOCKPY_HOOK_PYTHON" 2>/dev/null)" || resolved=""
    [ -n "$resolved" ] && cands+=("$resolved")
  fi
  for n in python3 python; do
    [ -x ".venv/bin/$n" ] && cands+=(".venv/bin/$n")
  done
  common_dir="$(git rev-parse --git-common-dir 2>/dev/null)" || common_dir=""
  main_root=""
  [ -n "$common_dir" ] && main_root="$(cd "$common_dir/.." 2>/dev/null && pwd)"
  here="$(pwd -P)"
  if [ -n "$main_root" ] && [ "$main_root" != "$here" ]; then
    for n in python3 python; do
      [ -x "$main_root/.venv/bin/$n" ] && cands+=("$main_root/.venv/bin/$n")
    done
  fi
  for n in python3 python; do
    resolved="$(command -v "$n" 2>/dev/null)" || resolved=""
    [ -n "$resolved" ] && cands+=("$resolved")
  done
  [ "${#cands[@]}" -gt 0 ] || return 2
  for c in "${cands[@]}"; do
    key="$(vl_cand_key "$c")"
    case "$seen" in *"|$key|"*) continue ;; esac
    seen="${seen}${key}|"
    if vl_probe_python "$c"; then
      python_bin="$c"
      return 0
    fi
    VL_PY_TRIED="$VL_PY_TRIED $c"
  done
  return 1
}

# ---------------------------------------------------------------------------------------------------
# Test mapping. vl_map_tests <repo-relative path of an edited non-test .py> sets
#   VL_EXACT  tests/test_<base>.py                         (the original convention; 0 or 1 file)
#   VL_EXTRA  tests/test_<base>_*.py (name family, sorted), then tests that import the module
#             (cheap grep, only when <= VL_EXTRA_MAX files import it: a module imported by dozens of
#             tests is a hub, and an arbitrary 6 of them is noise, so it is left to `make ci`),
#             truncated to VL_EXTRA_MAX.
# <base> of pkg/__init__.py is the package name.
# ---------------------------------------------------------------------------------------------------
vl_map_tests() {
  local src="$1" base dir dotted parent esc esc_parent f
  local importers=() count=0
  VL_EXACT=()
  VL_EXTRA=()
  base="$(basename "$src" .py)"
  dir="$(dirname "$src")"
  if [ "$base" = "__init__" ]; then
    [ "$dir" = "." ] && return 0
    dotted="${dir//\//.}"
    base="$(basename "$dir")"
  elif [ "$dir" = "." ]; then
    dotted="$base"
  else
    dotted="${dir//\//.}.$base"
  fi

  [ -f "tests/test_${base}.py" ] && VL_EXACT=("tests/test_${base}.py")

  for f in tests/test_"${base}"_*.py; do
    [ -f "$f" ] || continue
    [ "$count" -lt "$VL_EXTRA_MAX" ] || break
    VL_EXTRA+=("$f")
    count=$((count + 1))
  done

  # Importers: `import a.b`, `from a.b import x`, `from a import b`.
  esc="${dotted//./\\.}"
  parent=""
  case "$dotted" in *.*) parent="${dotted%.*}" ;; esac
  local p1 p2 p3
  p1="^[[:space:]]*from[[:space:]]+${esc}(\\.[A-Za-z0-9_.]+)?[[:space:]]+import([[:space:](]|\$)"
  p2="^[[:space:]]*import[[:space:]]+([^#]*[,[:space:]])?${esc}([^A-Za-z0-9_]|\$)"
  if [ -n "$parent" ]; then
    esc_parent="${parent//./\\.}"
    p3="^[[:space:]]*from[[:space:]]+${esc_parent}[[:space:]]+import[[:space:]]+([^#]*[^A-Za-z0-9_])?${base}([^A-Za-z0-9_]|\$)"
  else
    p3="^\$a"   # never matches: a top-level module has no parent package to `from ... import`
  fi
  local hits n_hits=0
  hits="$(grep -lE -e "$p1" -e "$p2" -e "$p3" tests/test_*.py 2>/dev/null)" || hits=""
  if [ -n "$hits" ]; then
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      [ "$f" = "tests/test_${base}.py" ] && continue
      case " ${VL_EXTRA[*]:-} " in *" $f "*) continue ;; esac
      importers+=("$f")
      n_hits=$((n_hits + 1))
    done <<<"$hits"
    if [ "$n_hits" -gt 0 ] && [ "$n_hits" -le "$VL_EXTRA_MAX" ]; then
      for f in "${importers[@]}"; do
        [ "$count" -lt "$VL_EXTRA_MAX" ] || break
        VL_EXTRA+=("$f")
        count=$((count + 1))
      done
    fi
  fi
  return 0
}

# vl_map_changed <repo-relative path of a changed file> -- the one entry point both hooks use to turn a
# changed path into tests; sets VL_EXACT / VL_EXTRA / VL_SELF (all empty = nothing to run):
#   tests/test_*.py (top level)  -> VL_SELF = itself, when it still exists (a deleted test has nothing to
#                                   run). Editing a test is how it breaks, so it must be run -- but it is a
#                                   *different class* from VL_EXACT: a Stop run can have dozens of changed
#                                   test files, which must not all be blocking tier A (see the Stop hook).
#   .claude/hooks/*.sh           -> VL_EXACT = VL_HOOK_TEST, the behavioural tests of these very scripts
#   any other tests/ docs/ .claude/ .agents/ .venv/ node_modules/ path (conftest.py, helpers, fixtures,
#   nested test dirs, docs, other config) -> nothing
#   *.py elsewhere               -> vl_map_tests: VL_EXACT / VL_EXTRA (the module's tests)
# ---------------------------------------------------------------------------------------------------
vl_map_changed() {
  local p="$1"
  VL_EXACT=()
  VL_EXTRA=()
  VL_SELF=()
  case "$p" in
    tests/*/*) return 0 ;;
    tests/test_*.py)
      [ -f "$p" ] && VL_SELF=("$p")
      return 0 ;;
    .claude/hooks/*/*) return 0 ;;
    .claude/hooks/*.sh)
      [ -f "$VL_HOOK_TEST" ] && VL_EXACT=("$VL_HOOK_TEST")
      return 0 ;;
    tests/*|docs/*|.claude/*|.agents/*|.venv/*|node_modules/*) return 0 ;;
    *.py) vl_map_tests "$p" ;;
  esac
  return 0
}

# ---------------------------------------------------------------------------------------------------
# Running pytest. vl_run_pytest <timeout secs> <failfast opt> <files...> sets VL_OUTPUT and VL_RC.
# Cheap flags: -q --no-header -p no:cacheprovider (no .pytest_cache writes, no cross-run races)
# --tb=short --disable-warnings. Failfast is `-x` at edit time; the Stop gate passes --maxfail=5 so one
# block still surfaces several failures (the gate releases after 2 blocks, so each block must be
# informative). --continue-on-collection-errors: without it ONE test file that cannot be imported aborts
# the whole run ("Interrupted: 1 error during collection") before any other file's test executes, so an
# env-only ModuleNotFoundError in one changed test file would hide a real assertion failure in another
# one of the same run and vl_env_only_failure would then let the stop through. Exit 5 ("no tests
# collected", e.g. a file whose tests are all network/slow-marked) is normalised to 0: nothing ran, so
# there is nothing to block on. 124/137 mean the timeout fired.
# ---------------------------------------------------------------------------------------------------
vl_run_pytest() {
  local secs="$1" ff="$2"
  shift 2
  local cmd=("$python_bin" -m pytest -q --no-header -p no:cacheprovider --tb=short --disable-warnings --continue-on-collection-errors "$ff" "$@" -m "$VL_PYTEST_MARK")
  if [ -n "$timeout_bin" ]; then
    cmd=("$timeout_bin" -k 5 "$secs" "${cmd[@]}")
  fi
  VL_OUTPUT="$("${cmd[@]}" 2>&1)"
  VL_RC=$?
  [ "$VL_RC" -eq 5 ] && VL_RC=0
  return 0
}

vl_tail() { printf '%s\n' "$VL_OUTPUT" | tail -n "${1:-45}"; }

vl_is_timeout() { [ "$VL_RC" -eq 124 ] || [ "$VL_RC" -eq 137 ]; }

# Import name -> the requirements.txt distribution(s) that provide it, for the packages whose two names
# differ (matched after the same case/`_`/`.` folding as pip). Only packages actually listed in
# requirements.txt: an alias to something it does not list simply never matches. Takes the full dotted
# module name because `google` is a namespace shared by unrelated distributions.
vl_import_aliases() {
  case "$1" in
    yaml|yaml.*) echo "pyyaml" ;;
    sklearn|sklearn.*) echo "scikit-learn" ;;
    dotenv|dotenv.*) echo "python-dotenv" ;;
    bs4|bs4.*) echo "beautifulsoup4" ;;
    dateutil|dateutil.*) echo "python-dateutil" ;;
    pil|pil.*) echo "pillow" ;;
    jwt|jwt.*) echo "pyjwt" ;;
    psycopg2|psycopg2.*) echo "psycopg2-binary" ;;
    markdown-it|markdown-it.*) echo "markdown-it-py" ;;
    xdist|xdist.*) echo "pytest-xdist" ;;
    google.auth|google.auth.*) echo "google-auth" ;;
    google.genai|google.genai.*) echo "google-genai" ;;
    google.antigravity|google.antigravity.*) echo "google-antigravity" ;;
    google.protobuf|google.protobuf.*) echo "protobuf" ;;
  esac
}

# vl_is_declared_dep <module name> -- 0 iff requirements.txt (the base install, i.e. what ./setup.sh
# installs) declares the distribution that provides it. requirements-optional.txt is deliberately NOT
# consulted: its packages (tensorflow, faiss, ...) are not installed by default, so a ModuleNotFoundError
# for one of them is a real failure of the change (e.g. a new eager top-level import), not a bare
# interpreter.
vl_is_declared_dep() {
  local low n reqs
  [ -f requirements.txt ] || return 1
  low="$(printf '%s' "$1" | tr 'A-Z' 'a-z' | sed -E 's/_/-/g')" # dots kept: the alias table keys on them
  reqs="$(sed -E 's/#.*//' requirements.txt | tr 'A-Z' 'a-z' | sed -E 's/[_.]/-/g')"
  for n in "${low%%.*}" $(vl_import_aliases "$low"); do
    n="${n//./-}"
    printf '%s\n' "$reqs" | grep -Eq "^[[:space:]]*${n}([^a-z0-9-]|\$)" && return 0
  done
  return 1
}

# vl_env_only_failure -- 0 iff the last failing run in VL_OUTPUT is *only* "interpreter lacks a declared
# project dependency" (ModuleNotFoundError for a package listed in requirements.txt, directly or via the
# import-name alias table), i.e. says nothing about the code under test. Sets VL_ENV_MISSING to the missing
# names. Deliberately narrow: a real assertion / any other exception line, a ModuleNotFoundError for a repo
# module (top-level dir or .py at the repo root exists), an `ImportError: cannot import name ...`, or a
# missing module that requirements.txt does not declare (a repo module the change renamed away, or an
# optional package from requirements-optional.txt that a change now imports eagerly) all return 1 so the
# gate still blocks.
VL_ENV_MISSING=""
vl_env_only_failure() {
  VL_ENV_MISSING=""
  local mnfe_re="^E[[:space:]]+ModuleNotFoundError: No module named '[^']+'[[:space:]]*\$"
  local e_lines names m top
  e_lines="$(printf '%s\n' "$VL_OUTPUT" | grep -E '^E[[:space:]]')" || e_lines=""
  [ -n "$e_lines" ] || return 1
  if printf '%s\n' "$e_lines" | grep -vE "$mnfe_re" >/dev/null; then
    return 1
  fi
  names="$(printf '%s\n' "$e_lines" | sed -E "s/.*No module named '([^']+)'.*/\\1/" | sort -u)"
  [ -n "$names" ] || return 1
  while IFS= read -r m; do
    [ -n "$m" ] || continue
    top="${m%%.*}"
    if [ -e "./$top" ] || [ -e "./$top.py" ]; then return 1; fi
    vl_is_declared_dep "$m" || return 1
    VL_ENV_MISSING="$VL_ENV_MISSING $top"
  done <<<"$names"
  [ -n "$VL_ENV_MISSING" ]
}
