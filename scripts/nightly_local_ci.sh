#!/bin/bash
# =============================================================================
# nightly_local_ci.sh: one nightly run of the full local CI suite
# =============================================================================
#
# Run once a day by the launchd timer scripts/com.investyo.nightly-local-ci.plist
# (never auto-installed; see docs/RUNBOOK.md §5.1b). It runs
#
#     make local-ci ARGS="--profile nightly"
#
# in the checkout this script lives in. That is pip-audit, then the full pytest
# suite with no marker filter (network + slow tests included) and the coverage
# floor over it, the local replacement for the retired nightly.yml workflow.
# There is no GitHub Actions in this repo, by standing policy; this timer is
# local only.
#
# It tests the checkout exactly as it is: no fetch, no pull, no checkout. A red
# run can be upstream flake (the nightly suite hits live APIs); read the log.
#
# A SECOND, TEST-ONLY MAC (RUNBOOK §5.1b) sets two variables in its installed plist; both are
# off by default:
#   NIGHTLY_CI_UPDATE=1              first fast-forward the checkout to origin/main and install
#                                    changed requirements (scripts/nightly_ci_update.py). If that
#                                    fails, no test runs and the night is red. NEVER on the Mac
#                                    that runs the daemon: its checkout is the live app.
#   NIGHTLY_CI_REPORT_TO=user@host   after the run, send the result to the Mac that serves the
#                                    app (scripts/nightly_ci_send_report.sh). Never changes the exit code.
#                                    Implies NIGHTLY_CI_UPDATE=1: a Mac that reports must be current.
#   NIGHTLY_CI_REPORT_TIMEOUT_SECONDS=60   how long that send may take before it is ended
#                                    (default 60).
#
# Before the suite it refreshes the generated settings artifacts on main
# (scripts/regenerate_settings_artifacts.py --push: a throwaway worktree of
# origin/main, a commit touching only docs/settings_field_census.{json,md} and
# docs/settings_liveness.json, never forced, never this checkout). Its result
# is <LOCAL_DATA_ROOT>/logs/nightly_ci/settings_artifacts_status and does not
# change the exit code. NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0 turns it off.
#
# LOGS go under settings.LOCAL_DATA_ROOT (default ~/.stockpy_local), shared by
# every worktree, never inside the repo:
#     <LOCAL_DATA_ROOT>/logs/nightly_ci/nightly_ci_<YYYYmmdd_HHMMSS>.log   one per run
#     <LOCAL_DATA_ROOT>/logs/nightly_ci/latest.log                         symlink to the newest
#     <LOCAL_DATA_ROOT>/logs/nightly_ci/last_status                        "<stamp> exit=<rc> log=<path>"
# Run logs older than 30 days are deleted at the end of each run.
#
# MEMORY GUARD (2026-11-25, after the 16 GB Mac mini ran out of RAM; see
# docs/known_issues/mac_mini_ram_exhaustion_2026_11.md). The run passes local_ci.py:
#   --max-workers $NIGHTLY_CI_MAX_WORKERS     xdist workers at most (default 2)
#   --precheck-gib $NIGHTLY_CI_MIN_FREE_GIB   start only with this much free memory, normal
#                                             macOS memory pressure and no other test suite or
#                                             webapp build running (default 5)
#   --precheck-wait $NIGHTLY_CI_PRECHECK_WAIT_SECONDS   keep looking for this long (default
#                                             1800 = until 21:00) before giving up
# and local_ci.py's own mid-run guard kills the suite if free memory stays under 1 GiB or
# pressure turns critical. A run the precheck gives up on is DEFERRED: nothing ran, the log and
# last_status say why, and the job exits 0 (it is not a red run, but it is not a green one
# either: check last_status). Override any of the three by exporting it before this script,
# e.g. in the plist's EnvironmentVariables.
#
# NOTIFICATION: at the end of every run scripts/nightly_ci_notify.py sends one ntfy push
# (alerting.notify, ALERT_NTFY_TOPIC): green, red with the failing tests, or deferred with the
# reason. It never changes the exit code. NIGHTLY_CI_NOTIFY=0 turns it off.
#
# A RUN THAT NEVER FINISHES still gets a push (batch review 31, br004):
#   * SIGTERM / SIGINT / SIGHUP (a launchd stop, a shutdown, Ctrl-C): a trap stops the
#     suite, writes the end line and last_status (exit=128+signal), and sends "killed".
#     The suite runs as a background child the script waits on, so the trap runs at once
#     instead of after the suite ends.
#   * SIGKILL, a crash or a reboot cannot be trapped. Each run writes
#     <LOG_DIR>/running ("<stamp> pid=<pid> log=<path>") at the start and removes it at
#     the end; the NEXT run that finds it with no live nightly process behind it appends
#     an end line to that log, records "<its stamp> exit=unfinished log=<its log>" in
#     last_status (read as a failed night by the Testing health strip) and sends "unfinished".
#     The killed process's exit code is unknown, so "unfinished" is written, never a number.
#
# Exit code: the exit code of `make local-ci` (0 = every step passed), 0 for a deferred run,
# 128+signal for a run stopped by a caught signal, or 1 if the log directory cannot be created.
# =============================================================================

set -u

# uv's own installer puts uvx in ~/.local/bin, which the plist's PATH does not have, and the
# pip-audit step needs it. Appended, so a Homebrew or system uvx still wins.
if [ -n "${HOME:-}" ]; then
    export PATH="$PATH:$HOME/.local/bin"
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)" || exit 1
cd "$REPO_ROOT" || exit 1

# Resolve settings.LOCAL_DATA_ROOT the way every store does (shell env > .env >
# default), so the logs land next to the DB, models and other logs. If the
# .venv is missing or the import fails, fall back to the env var or the
# field's documented default.
DATA_ROOT=""
PYTHON="$REPO_ROOT/.venv/bin/python3"
if [ -x "$PYTHON" ]; then
    DATA_ROOT="$(NO_VENV_REEXEC=1 "$PYTHON" -c 'from settings import settings; print(settings.LOCAL_DATA_ROOT)' 2>/dev/null | tail -n 1)"
fi
if [ -z "$DATA_ROOT" ]; then
    DATA_ROOT="${LOCAL_DATA_ROOT:-$HOME/.stockpy_local}"
fi

LOG_DIR="$DATA_ROOT/logs/nightly_ci"
mkdir -p "$LOG_DIR" || exit 1

STAMP="$(date +%Y%m%d_%H%M%S)"
LOG="$LOG_DIR/nightly_ci_$STAMP.log"

MAX_WORKERS="${NIGHTLY_CI_MAX_WORKERS:-2}"
MIN_FREE_GIB="${NIGHTLY_CI_MIN_FREE_GIB:-5}"
PRECHECK_WAIT="${NIGHTLY_CI_PRECHECK_WAIT_SECONDS:-1800}"
CI_ARGS="--profile nightly --max-workers $MAX_WORKERS --precheck-gib $MIN_FREE_GIB --precheck-wait $PRECHECK_WAIT"
EX_DEFERRED=75

NOTIFY="${NIGHTLY_CI_NOTIFY:-1}"
NOTIFY_SCRIPT="$REPO_ROOT/scripts/nightly_ci_notify.py"
RUNNING="$LOG_DIR/running"

# notify <log> <result>: one push through scripts/nightly_ci_notify.py, output to <log>.
# Never changes the exit code. NIGHTLY_CI_NOTIFY=0 turns it off; with no
# ALERT_NTFY_TOPIC it sends nothing.
notify() {
    if [ "$NOTIFY" = "1" ] && [ -x "$PYTHON" ] && [ -f "$NOTIFY_SCRIPT" ]; then
        "$PYTHON" "$NOTIFY_SCRIPT" --log "$1" --result "$2" >>"$1" 2>&1 || true
    elif [ "$NOTIFY" = "1" ]; then
        # Say so in the log: no push must never read as "no news, so green".
        echo "nightly notify: skipped (python $PYTHON or $NOTIFY_SCRIPT missing)" >>"$1"
    fi
}

# report <log>: send the recorded result to the Mac that serves the app, output to <log>.
# Only with NIGHTLY_CI_REPORT_TO set. Never changes the exit code.
report() {
    [ -n "${NIGHTLY_CI_REPORT_TO:-}" ] || return 0
    if [ -x "$PYTHON" ]; then
        /bin/bash "$REPO_ROOT/scripts/nightly_ci_send_report.sh" "$PYTHON" "$NIGHTLY_CI_REPORT_TO" >>"$1" 2>&1 || true
    else
        echo "nightly report: not sent (no $PYTHON)" >>"$1"
    fi
}

# ── A previous run that never finished (SIGKILL, crash, reboot) ──
# Its marker is still here. If the pid in it is not a live nightly_local_ci.sh (a
# concurrent run is left alone), close its log with an end line and push "unfinished".
PREV_ALIVE=0
if [ -f "$RUNNING" ]; then
    PREV_LINE="$(head -n 1 "$RUNNING" 2>/dev/null)"
    PREV_PID="$(printf '%s\n' "$PREV_LINE" | sed -n 's/.* pid=\([0-9][0-9]*\) .*/\1/p')"
    PREV_LOG="$(printf '%s\n' "$PREV_LINE" | sed -n 's/.* log=\(.*\)$/\1/p')"
    PREV_STAMP="$(printf '%s\n' "$PREV_LINE" | sed -n 's/^\([0-9]\{8\}_[0-9]\{6\}\) .*/\1/p')"
    if [ -n "$PREV_PID" ] && ps -p "$PREV_PID" -o command= 2>/dev/null | grep -q 'nightly_local_ci.sh'; then
        PREV_ALIVE=1
    fi
    if [ "$PREV_ALIVE" = "0" ]; then
        if [ -n "$PREV_LOG" ] && [ -f "$PREV_LOG" ]; then
            {
                echo ""
                echo "nightly local CI: end (found $(date '+%Y-%m-%d %H:%M:%S %Z') by the next run) exit=unfinished (the run never finished: SIGKILL, a crash or a restart)"
            } >>"$PREV_LOG"
            # Recorded for the Testing health strip as a failed night (pilots/testing_health.py
            # reads exit=unfinished as bad); this run's own result replaces it when it ends
            # (batch review 32 br007). No exit code is invented: "unfinished" is the fact.
            if [ -n "$PREV_STAMP" ]; then
                echo "$PREV_STAMP exit=unfinished log=$PREV_LOG" >"$LOG_DIR/last_status"
            fi
            notify "$PREV_LOG" unfinished
        fi
        rm -f "$RUNNING"
    fi
fi

UPDATE=0
if [ "${NIGHTLY_CI_UPDATE:-0}" = "1" ] || [ -n "${NIGHTLY_CI_REPORT_TO:-}" ]; then UPDATE=1; fi
if [ "$UPDATE" = "1" ] && [ "$PREV_ALIVE" = "1" ]; then
    # Pulling now would swap the code under the run already going. That run keeps its marker
    # and records the night's result; this one leaves only its log.
    {
        echo "nightly local CI: start $(date '+%Y-%m-%d %H:%M:%S %Z')"
        echo "another nightly run is still going (pid $PREV_PID); nothing was updated or tested"
        echo "nightly local CI: end (refused)"
    } >"$LOG"
    exit 1
fi
echo "$STAMP pid=$$ log=$LOG" >"$RUNNING"

# ── Stop signals: end the run honestly instead of silently ──
CHILD=""
# kill_tree <pid>: SIGTERM the process and everything under it, deepest first. A
# background child of a non-interactive script ignores SIGINT, and make does not pass
# a signal on to its recipe, so each process is signalled itself.
kill_tree() {
    local kid
    for kid in $(pgrep -P "$1" 2>/dev/null); do
        kill_tree "$kid"
    done
    kill -TERM "$1" 2>/dev/null
}
on_signal() {
    local sig="$1" code="$2"
    trap - TERM INT HUP
    if [ -n "$CHILD" ]; then
        kill_tree "$CHILD"
    fi
    {
        echo ""
        echo "nightly local CI: end $(date '+%Y-%m-%d %H:%M:%S %Z') exit=$code (stopped by SIG$sig before it finished)"
    } >>"$LOG"
    ln -sf "$LOG" "$LOG_DIR/latest.log"
    echo "$STAMP exit=$code log=$LOG" >"$LOG_DIR/last_status"
    notify "$LOG" killed
    if grep -q " pid=$$ " "$RUNNING" 2>/dev/null; then rm -f "$RUNNING"; fi
    report "$LOG"  # last: it can wait on the network, and launchd kills a slow stop
    exit "$code"
}
trap 'on_signal TERM 143' TERM
trap 'on_signal INT 130' INT
trap 'on_signal HUP 129' HUP

# run_child <cmd...>: run it as a background child and wait, so a caught signal
# interrupts the wait and the trap runs now, not when the child ends.
run_child() {
    "$@" &
    CHILD=$!
    wait "$CHILD"
    local rc=$?
    CHILD=""
    return $rc
}

echo "nightly local CI: start $(date '+%Y-%m-%d %H:%M:%S %Z')" >"$LOG"

# ── Bring a test-only checkout up to date (off by default) ──
UPDATE_RC=0
if [ "$UPDATE" = "1" ]; then
    if [ -x "$PYTHON" ]; then
        run_child env GIT_TERMINAL_PROMPT=0 "$PYTHON" "$REPO_ROOT/scripts/nightly_ci_update.py" >>"$LOG" 2>&1
        UPDATE_RC=$?
    else
        # local_ci.py's summary format, so every reader names the failed step.
        printf '== summary\n   update    FAIL         0.0s  no .venv interpreter\n== FAILED: update\n' >>"$LOG"
        UPDATE_RC=1
    fi
fi

{
    echo "repo: $REPO_ROOT"
    echo "head: $(git rev-parse --short HEAD 2>/dev/null || echo unavailable) ($(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unavailable))"
    echo "command: make local-ci ARGS=\"$CI_ARGS\""
    echo ""
} >>"$LOG" 2>&1

# ── Settings artifacts: refresh them on main (before the suite, independent of it) ──
# scripts/regenerate_settings_artifacts.py regenerates docs/settings_field_census.{json,md}
# and docs/settings_liveness.json in a throwaway worktree of origin/main and pushes a commit
# touching only those three files (never forced). It never reads or writes this checkout.
# PRs no longer regenerate them (docs/known_issues/generated_settings_artifacts_pr_conflicts_2026_11.md).
# NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0 turns it off. Its outcome goes to
# $LOG_DIR/settings_artifacts_status and never changes this job's exit code.
REGEN="${NIGHTLY_REGEN_SETTINGS_ARTIFACTS:-1}"
REGEN_STATUS="$LOG_DIR/settings_artifacts_status"
if [ "$UPDATE_RC" -ne 0 ]; then
    echo "settings artifacts: skipped (the checkout update failed)" >>"$LOG"
    echo "$STAMP skipped (the checkout update failed) log=$LOG" >"$REGEN_STATUS"
elif [ "$REGEN" != "1" ]; then
    echo "settings artifacts: skipped (NIGHTLY_REGEN_SETTINGS_ARTIFACTS=$REGEN)" >>"$LOG"
    echo "$STAMP skipped (disabled) log=$LOG" >"$REGEN_STATUS"
elif [ ! -x "$PYTHON" ]; then
    echo "settings artifacts: skipped (no $PYTHON)" >>"$LOG"
    echo "$STAMP skipped (no .venv) log=$LOG" >"$REGEN_STATUS"
else
    echo "settings artifacts: start $(date '+%H:%M:%S')" >>"$LOG"
    run_child "$PYTHON" "$REPO_ROOT/scripts/regenerate_settings_artifacts.py" --push >>"$LOG" 2>&1
    REGEN_RC=$?
    echo "settings artifacts: exit=$REGEN_RC" >>"$LOG"
    echo "$STAMP exit=$REGEN_RC log=$LOG" >"$REGEN_STATUS"
fi
echo "" >>"$LOG"

if [ "$UPDATE_RC" -eq 0 ]; then
    run_child make local-ci ARGS="$CI_ARGS" >>"$LOG" 2>&1
    RC=$?
else
    echo "no test ran: the checkout update failed" >>"$LOG"
    RC=1
fi
# make turns any failing recipe into its own exit 2, so local_ci.py's EX_DEFERRED (75) never
# reaches $RC through make. local_ci.py prints "== deferred, nothing ran: <why>" only on that
# path (before any step runs), so read the deferral from the log instead.
if [ "$RC" -ne 0 ] && grep -q '^== deferred, nothing ran:' "$LOG"; then
    RC=$EX_DEFERRED
fi

# The suite has ended: from here a stop signal must not relabel a finished run as
# killed (batch review 32 br009). Ignore the three while the result is recorded and
# the marker removed; the defaults come back right after.
trap '' TERM INT HUP

echo "" >>"$LOG"
ln -sf "$LOG" "$LOG_DIR/latest.log"
if [ "$RC" -eq "$EX_DEFERRED" ]; then
    # The memory precheck never passed: nothing ran. Not a failure, so exit 0, but say so.
    echo "nightly local CI: end $(date '+%Y-%m-%d %H:%M:%S %Z') exit=deferred (low memory or another heavy job; nothing ran)" >>"$LOG"
    echo "$STAMP exit=deferred log=$LOG" >"$LOG_DIR/last_status"
    RESULT=deferred
    RC=0
else
    echo "nightly local CI: end $(date '+%Y-%m-%d %H:%M:%S %Z') exit=$RC" >>"$LOG"
    echo "$STAMP exit=$RC log=$LOG" >"$LOG_DIR/last_status"
    if [ "$RC" -eq 0 ]; then RESULT=green; else RESULT=red; fi
fi

if grep -q " pid=$$ " "$RUNNING" 2>/dev/null; then rm -f "$RUNNING"; fi
# The run has ended and is recorded: a stop signal now just ends the push step.
trap - TERM INT HUP

# ── Push the result to the operator's phone (ntfy) ──
# scripts/nightly_ci_notify.py reads this run's log and sends one alerting.notify push
# (green / red with the failing tests / deferred with the reason).
notify "$LOG" "$RESULT"
report "$LOG"

find "$LOG_DIR" -name 'nightly_ci_*.log' -type f -mtime +30 -delete 2>/dev/null

exit "$RC"
