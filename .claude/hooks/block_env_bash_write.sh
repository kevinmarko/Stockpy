#!/usr/bin/env bash
# PreToolUse hook (Bash) -- the Bash-tool half of block_env_write.sh.
#
# block_env_write.sh only sees Edit|Write, so `echo X >> .env`, `tee .env`,
# `sed -i ... .env`, `cp x .env` or `cat > .env <<EOF` used to walk straight
# past it. Same path policy as that hook: a file whose basename is exactly
# `.env` (any directory); `.env.example`, `.env.local`, `foo.env` are NOT
# protected. Reads stay allowed: `cat .env`, `grep X .env`, `source .env`,
# `sed -n 1p .env`, `cp .env /tmp/x`, `diff .env .env.example`.
#
# Denied (target basename `.env`):
#   * an output redirection: > >> >| &> >& N> (also without spaces: >.env)
#   * tee <file>
#   * sed -i / --in-place, perl -i  (with a .env argument)
#   * cp / install / ln / rsync / scp / ditto / mv with .env as the destination,
#     or with a .env source and a directory-looking destination (`.`, `..`,
#     `x/`, `~`) or -t DIR (that creates a .env there)
#   * mv / rm / unlink / truncate / shred with any .env argument (moves or
#     destroys it)
#   * dd of=.env
# Wrapper commands (sudo, env, xargs, command, exec, nohup, time, nice, `{`,
# `!`) are looked through. A heuristic, not a shell parser: quotes are dropped,
# so a quoted literal such as `echo ">.env"` is (harmlessly) denied too, and a
# write made from inside an interpreter (`python -c "open('.env','w')"`) is not
# seen. Bash 3.2 compatible (stock macOS): no arrays, globbing off.
set -uo pipefail
set -f

input=""
first_line=""
if [ ! -t 0 ]; then
  # `read` returns non-zero at EOF when the JSON has no trailing newline but still fills the variable,
  # so test the variable, not read's status (as block_env_write.sh does).
  IFS= read -r -t 1 first_line || true
  if [ -n "$first_line" ]; then
    input="$(printf '%s\n' "$first_line"; cat)"
  fi
fi
command="$(printf '%s' "$input" | jq -r '.tool_input.command // empty')"

[ -z "$command" ] && exit 0
# Fast path: nothing mentions .env at all.
case "$command" in
  *.env*) ;;
  *) exit 0 ;;
esac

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

REASON_PREFIX=".env holds live secrets and every write-gate flag in this repo is hand-set-only by design (CLAUDE.md/AGENTS.md, settings.py) -- edit it yourself outside Claude Code. This Bash command looks like it writes"

is_env() {
  [ "${1##*/}" = ".env" ]
}

# --- normalize -------------------------------------------------------------
s="$command"
s="${s//\'/}"
s="${s//\"/}"
s="${s//[0-9]>/ >}"     # 2>file, 2>&1: drop the fd number so it is not taken as an argument
s="${s//[0-9]</ <}"
s="${s//>|/>}"          # noclobber override
s="${s//&>/ > }"        # &>file, &>>file
s="${s//>&/ > }"        # >&file (>&1 / >&- leave a harmless target)
s="${s//[;&|()\`]/ ; }"
s="${s//>/ > }"
s="${s//</ < }"

# --- per-command checks ----------------------------------------------------
cmd=""
args=""

check_segment() {
  [ -z "$cmd" ] && return 0
  local a nonopts="" last="" inplace=false tdir=false dirdest=false src_env=false any_env=false
  for a in $args; do
    case "$a" in
      -t | --target-directory | --target-directory=*) tdir=true ;;
    esac
    case "$cmd" in
      sed | gsed)
        case "$a" in -i* | --in-place* | -[!-]*i*) inplace=true ;; esac ;;
      perl)
        case "$a" in -[!-]*i* | -i*) inplace=true ;; esac ;;
    esac
    case "$a" in
      -*) case "$cmd" in
            dd) ;;
            *) continue ;;
          esac ;;
    esac
    nonopts="$nonopts $a"
    last="$a"
    if is_env "$a"; then any_env=true; fi
  done

  case "$cmd" in
    tee | rm | unlink | truncate | shred | touch)
      $any_env && deny "$REASON_PREFIX .env ($cmd)."
      ;;
    curl | wget)
      # The download target is an option argument, which the loop above skips:
      # curl -o F / -oF / --output F / --output=F; wget -O F / -OF /
      # --output-document F / --output-document=F.
      local want=false o
      for o in $args; do
        if $want; then
          is_env "$o" && deny "$REASON_PREFIX .env ($cmd download target)."
          want=false
          continue
        fi
        case "$cmd:$o" in
          curl:-o | curl:--output | wget:-O | wget:--output-document) want=true ;;
          curl:--output=* | wget:--output-document=*)
            is_env "${o#*=}" && deny "$REASON_PREFIX .env ($cmd download target)." ;;
          curl:-o?*) is_env "${o#-o}" && deny "$REASON_PREFIX .env ($cmd download target)." ;;
          wget:-O?*) is_env "${o#-O}" && deny "$REASON_PREFIX .env ($cmd download target)." ;;
        esac
      done
      ;;
    sed | gsed | perl)
      $inplace && $any_env && deny "$REASON_PREFIX .env in place ($cmd -i)."
      ;;
    dd)
      for a in $nonopts; do
        case "$a" in of=*) is_env "${a#of=}" && deny "$REASON_PREFIX .env (dd of=)." ;; esac
      done
      ;;
    cp | install | ln | rsync | scp | ditto | mv)
      [ -n "$last" ] && is_env "$last" && deny "$REASON_PREFIX .env ($cmd destination)."
      case "$last" in . | .. | */ | '~' | '~'/*) dirdest=true ;; esac
      for a in $nonopts; do
        [ "$a" = "$last" ] && continue
        if is_env "$a"; then src_env=true; fi
      done
      if $src_env && { $dirdest || $tdir; }; then
        deny "$REASON_PREFIX a .env file into a directory ($cmd)."
      fi
      if [ "$cmd" = "mv" ] && $any_env; then
        deny "$REASON_PREFIX (moves) .env (mv)."
      fi
      ;;
  esac
  return 0
}

pending_out=false
pending_in=false
for t in $s; do
  if [ "$t" = ";" ]; then
    check_segment
    cmd=""; args=""; pending_out=false; pending_in=false
    continue
  fi
  if [ "$t" = ">" ]; then pending_out=true; continue; fi
  if [ "$t" = "<" ]; then pending_in=true; continue; fi
  if $pending_out; then
    is_env "$t" && deny "$REASON_PREFIX .env (output redirection)."
    pending_out=false
    continue
  fi
  if $pending_in; then pending_in=false; continue; fi   # an input file / here-doc word, not an argument

  bn="${t##*/}"
  case "$bn" in
    tee | sed | gsed | perl | cp | install | ln | rsync | scp | ditto | mv | rm | unlink | truncate | shred | dd | touch | curl | wget)
      # A writer named after a wrapper (sudo/env/xargs ...) or as the segment's first word.
      case "$cmd" in
        "" | sudo | doas | env | xargs | command | builtin | exec | nohup | time | nice | '{' | '!')
          cmd="$bn"; args=""; continue ;;
      esac
      ;;
  esac
  if [ -z "$cmd" ]; then
    case "$t" in
      [A-Za-z_]*=*) continue ;;   # VAR=value prefix
    esac
    cmd="$bn"
    continue
  fi
  args="$args $t"
done
check_segment

exit 0
