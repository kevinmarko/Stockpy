#!/usr/bin/env bash
# PreToolUse hook (Bash) -- denies specific dangerous flags on Bash commands
# that are otherwise allowlisted by a plain prefix match. `Bash(git commit *)`,
# `Bash(git add *)`, and `Bash(ruff check *)` in .claude/settings.json each
# match more than their intended safe subset (a prefix-match allowlist cannot
# exclude specific flags on its own) -- see code-review findings #1-#3 on
# PR #960. This hook is the flag-level backstop those allowlist entries can't
# express, mirroring block_env_write.sh's PreToolUse deny-output contract.
#
# `git stash` (any subcommand) is ALSO denied here, independent of any
# allowlist entry -- refs/stash is a single ref shared across every git
# worktree in this repo (many concurrent agent sessions each in their own
# `.claude/worktrees/` checkout), so a concurrent session's push/pop can
# silently swap uncommitted changes between unrelated worktrees. Confirmed
# empirically THREE times (see the `git-stash-shared-across-worktrees`
# project memory) -- including once by the same agent that already had this
# memory loaded, which is why this is now a hard hook gate rather than
# relying on remembering to check memory before reaching for a familiar
# git command under time pressure.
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
command="$(printf '%s' "$input" | jq -r '.tool_input.command // empty')"

[ -z "$command" ] && exit 0

deny() {
  jq -n --arg reason "$1" '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: $reason
    }
  }'
  exit 0
}

# Whitespace tokenization -- good enough for flag detection, not a full shell
# parser (quoted arguments with embedded spaces, e.g. a commit -m message,
# split into multiple tokens; that's fine here since we only ever match on
# bare flag tokens like `-a`/`--amend`, never on message content).
#
# Every line, not just the first: a bare `read -a` stops at the first newline,
# so a multi-line command (`cd x &&<newline>git stash`) used to slip through.
# `-d ''` reads to EOF; read then returns 1, which is expected here.
# Shell separators and grouping (; & | ( ) ` { }) become spaces first, so
# `(git stash)`, `{ git stash; }`, `x;git stash` and `a&&git stash` still
# expose the bare `git` / `stash` tokens.
normalized="${command//[;&|()\`\{\}]/ }"
tokens=()
read -r -d '' -a tokens <<< "$normalized" || true
n=${#tokens[@]}

is_git_commit=false
is_git_add=false
is_ruff_check=false
is_git_stash=false
i=0
while [ "$i" -lt "$n" ]; do
  tok="${tokens[$i]}"
  if [ "$tok" = "git" ] || [ "${tok##*/}" = "git" ]; then
    # Skip git's global options to find the subcommand, so `git -C dir stash`
    # or `git -c k=v commit --amend` are seen as stash / commit.
    j=$((i + 1))
    while [ "$j" -lt "$n" ]; do
      case "${tokens[$j]}" in
        -C | -c | --git-dir | --work-tree | --namespace | --exec-path | --config-env) j=$((j + 2)) ;;
        -*) j=$((j + 1)) ;;
        *) break ;;
      esac
    done
    case "${tokens[$j]:-}" in
      commit) is_git_commit=true ;;
      add) is_git_add=true ;;
      stash) is_git_stash=true ;;
    esac
  fi
  if [ "$tok" = "ruff" ] && [ "${tokens[$((i + 1))]:-}" = "check" ]; then
    is_ruff_check=true
  fi
  i=$((i + 1))
done

if $is_git_stash; then
  deny "git stash is dangerous in this repo -- refs/stash is shared across every git worktree here (many concurrent agent sessions each in their own worktree checkout), so a concurrent session's push/pop can silently swap uncommitted changes between unrelated worktrees. Confirmed empirically three times. Use 'git diff > \"\$TMPDIR/x.patch\"' + 'git restore' (or a scratch branch/temp commit) instead of 'stash to temporarily clear the working tree'. If this is deliberate, careful recovery from an already-suspected stash collision (e.g. 'git stash apply <captured-sha>', never 'pop'), run it yourself or ask for explicit confirmation."
fi

if $is_git_commit; then
  for t in "${tokens[@]}"; do
    case "$t" in
      # A short-flag cluster such as -anm / -nm / -qa also carries -a / -n.
      --amend | --amend=* | --no-verify | --all | -n | -a | -am | -[A-Za-z]*[an]*)
        deny "git commit with -a/--amend/--no-verify/-n requires manual approval -- the allowlist only covers a plain 'git commit -m ...'. Run it yourself, or ask for explicit confirmation."
        ;;
    esac
  done
fi

if $is_git_add; then
  for t in "${tokens[@]}"; do
    case "$t" in
      # Also short-flag clusters (-Af, -fp, ...) and the bare pathspecs `.` / `:/` / `*`.
      -A | --all | -p | --patch | -f | --force | . | ./ | :/ | '*' | -[A-Za-z]*[Apf]*)
        deny "git add with -A/--all/-p/--patch/-f/--force/'.' requires manual approval -- the allowlist only covers explicitly-named files. Run it yourself, or ask for explicit confirmation."
        ;;
    esac
  done
fi

if $is_ruff_check; then
  for t in "${tokens[@]}"; do
    case "$t" in
      --fix | --fix=* | --unsafe-fixes)
        deny "ruff check --fix mutates source files -- the allowlist only covers a read-only lint pass. Run it yourself, or ask for explicit confirmation."
        ;;
    esac
  done
fi

exit 0
