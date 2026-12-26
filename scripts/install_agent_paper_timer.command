#!/bin/bash
# =============================================================================
# install_agent_paper_timer.command: install the agent paper test's timer
# =============================================================================
#
# com.investyo.agent-paper: weekdays every 15 min, 09:45-14:00 local time (this
# Mac is assumed to be on US Eastern time). Each tick runs
# `python -m execution.agent_paper_launch`, which gates itself (no launch after
# 11:00 on a half day) and asks claude (web search only) for paper picks: per
# session at most 2 rejected answers and 8 launches. Paper only.
#
# USAGE:
#   ./scripts/install_agent_paper_timer.command                install the timer
#   ./scripts/install_agent_paper_timer.command --check        show status, change nothing
#   ./scripts/install_agent_paper_timer.command --uninstall    unload and remove it
#   --claude /path/to/claude   use this claude instead of the one found on PATH
#
# Re-run it after pulling a change to the plist template.
# AGENTIC_TIMERS_DRY_RUN=1 renders into a temp folder and skips launchctl
# (used by tests; changes nothing on the Mac).
# Install and --check also ask `claude --help` whether it knows every flag the
# launcher passes; install refuses if one is missing.
# =============================================================================

set -o pipefail

LABEL="com.investyo.agent-paper"
ACTION="install"
CLAUDE_ARG=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --claude) shift; CLAUDE_ARG="${1:-}"; [[ -z "$CLAUDE_ARG" ]] && { echo "--claude needs a path"; exit 2; } ;;
        --check) ACTION="check" ;;
        --uninstall) ACTION="uninstall" ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) echo "Unknown argument: $1 (see --help)"; exit 2 ;;
    esac
    shift
done

DRY_RUN="${AGENTIC_TIMERS_DRY_RUN:-0}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
if [[ "$DRY_RUN" == "1" ]]; then
    export PYTHONDONTWRITEBYTECODE=1
    LAUNCH_AGENTS_DIR="${AGENTIC_TIMERS_TARGET_DIR:-$(mktemp -d)}"
else
    LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
fi
INSTALLED="$LAUNCH_AGENTS_DIR/$LABEL.plist"

# Uninstall needs no Python.
if [[ "$ACTION" == "uninstall" ]]; then
    if [[ -f "$INSTALLED" ]]; then
        [[ "$DRY_RUN" == "1" ]] || launchctl unload "$INSTALLED" 2>/dev/null || true
        rm -f "$INSTALLED" && echo "Removed $LABEL"
    else
        echo "$LABEL was not installed"
    fi
    exit 0
fi

PYTHON="$REPO_ROOT/.venv/bin/python3"
if [[ ! -x "$PYTHON" ]]; then
    echo "ERROR: .venv not found at $PYTHON. Run ./setup.sh first."
    exit 1
fi
HELPER=("$PYTHON" "$SCRIPT_DIR/agentic_timers.py")

# Exit 0 all flags supported, 4 some missing, anything else could not check.
# Prints the launcher's one-line answer.
check_cli_flags() {
    local bin="$1" out code
    [[ "$bin" == /* ]] || bin="$PWD/$bin"
    out="$(cd "$REPO_ROOT" && "$PYTHON" -m execution.agent_paper_launch --check-cli "$bin")"
    code=$?
    if [[ $code -eq 0 || $code -eq 4 || $code -eq 5 ]]; then
        echo "$out"
    else
        echo "could not check which flags $bin supports (exit $code)"
    fi
    return $code
}

if [[ "$ACTION" == "check" ]]; then
    if [[ -f "$INSTALLED" ]]; then echo "$LABEL is installed: $INSTALLED"; else echo "$LABEL is not installed"; fi
    flags=0
    if [[ -n "$CLAUDE_ARG" ]]; then
        CLAUDE_BIN="$CLAUDE_ARG"
        echo "$CLAUDE_BIN"
        check_cli_flags "$CLAUDE_BIN"
        flags=$?
    elif CLAUDE_BIN="$("${HELPER[@]}" find-claude)"; then
        echo "$CLAUDE_BIN"
        check_cli_flags "$CLAUDE_BIN"
        flags=$?
    else
        echo "$CLAUDE_BIN"
    fi
    cd "$REPO_ROOT" || exit 1
    "$PYTHON" -c 'from scripts.agentic_timers import local_tz_matches_schedule as m
if m() is not True:
    print("WARNING: this Mac may not be on US Eastern time; the timer fires in local time.")'
    "$PYTHON" -m execution.agent_paper_launch --check
    code=$?
    # 3 = nothing to do right now, which is not an error for a status check.
    [[ $code -eq 3 ]] && code=0
    [[ $code -eq 0 && $flags -eq 4 ]] && code=1
    exit $code
fi

if [[ -n "$CLAUDE_ARG" ]]; then
    CLAUDE_BIN="$CLAUDE_ARG"
else
    CLAUDE_BIN="$("${HELPER[@]}" find-claude)" || {
        echo "ERROR: $CLAUDE_BIN"
        echo "Install Claude Code and log in, or pass --claude /path/to/claude."
        exit 1
    }
fi
if [[ ! -x "$CLAUDE_BIN" ]]; then
    echo "ERROR: $CLAUDE_BIN is not an executable file."
    exit 1
fi
echo "Using claude: $CLAUDE_BIN"
check_cli_flags "$CLAUDE_BIN"
if [[ $? -eq 4 ]]; then
    echo "ERROR: every attempt would fail with this claude; nothing loaded."
    exit 1
fi

mkdir -p "$LAUNCH_AGENTS_DIR"
# launchd's log folder. A dry run changes nothing outside its target.
[[ "$DRY_RUN" == "1" ]] || mkdir -p "$REPO_ROOT/output"
if ! "${HELPER[@]}" render --label "$LABEL" --out "$INSTALLED" --claude "$CLAUDE_BIN"; then
    echo "ERROR: could not render $LABEL; nothing loaded."
    exit 1
fi
if command -v plutil >/dev/null 2>&1 && ! plutil -lint "$INSTALLED"; then
    echo "ERROR: $INSTALLED failed plutil -lint; nothing loaded."
    exit 1
fi
if [[ "$DRY_RUN" != "1" ]]; then
    launchctl unload "$INSTALLED" 2>/dev/null || true
    if ! launchctl load "$INSTALLED"; then
        echo "ERROR: launchctl load failed for $LABEL."
        exit 1
    fi
fi
echo "Installed $LABEL. Logs: $REPO_ROOT/output/agent_paper.out / .err"
echo "Remove: ./scripts/install_agent_paper_timer.command --uninstall"
exit 0
