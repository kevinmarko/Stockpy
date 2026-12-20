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
# in the checkout this script lives in. That is the full pytest suite with no
# marker filter (network + slow tests included), the local replacement for the
# retired nightly.yml workflow. There is no GitHub Actions in this repo, by
# standing policy; this timer is local only.
#
# It tests the checkout exactly as it is: no fetch, no pull, no checkout. A red
# run can be upstream flake (the nightly suite hits live APIs); read the log.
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
#                                             3600 = until 23:30) before giving up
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
# Exit code: the exit code of `make local-ci` (0 = every step passed), 0 for a deferred run,
# or 1 if the log directory cannot be created.
# =============================================================================

set -u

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
PRECHECK_WAIT="${NIGHTLY_CI_PRECHECK_WAIT_SECONDS:-3600}"
CI_ARGS="--profile nightly --max-workers $MAX_WORKERS --precheck-gib $MIN_FREE_GIB --precheck-wait $PRECHECK_WAIT"
EX_DEFERRED=75

{
    echo "nightly local CI: start $(date '+%Y-%m-%d %H:%M:%S %Z')"
    echo "repo: $REPO_ROOT"
    echo "head: $(git rev-parse --short HEAD 2>/dev/null || echo unavailable) ($(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unavailable))"
    echo "command: make local-ci ARGS=\"$CI_ARGS\""
    echo ""
} >"$LOG" 2>&1

# ── Settings artifacts: refresh them on main (before the suite, independent of it) ──
# scripts/regenerate_settings_artifacts.py regenerates docs/settings_field_census.{json,md}
# and docs/settings_liveness.json in a throwaway worktree of origin/main and pushes a commit
# touching only those three files (never forced). It never reads or writes this checkout.
# PRs no longer regenerate them (docs/known_issues/generated_settings_artifacts_pr_conflicts_2026_11.md).
# NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0 turns it off. Its outcome goes to
# $LOG_DIR/settings_artifacts_status and never changes this job's exit code.
REGEN="${NIGHTLY_REGEN_SETTINGS_ARTIFACTS:-1}"
REGEN_STATUS="$LOG_DIR/settings_artifacts_status"
if [ "$REGEN" != "1" ]; then
    echo "settings artifacts: skipped (NIGHTLY_REGEN_SETTINGS_ARTIFACTS=$REGEN)" >>"$LOG"
    echo "$STAMP skipped (disabled) log=$LOG" >"$REGEN_STATUS"
elif [ ! -x "$PYTHON" ]; then
    echo "settings artifacts: skipped (no $PYTHON)" >>"$LOG"
    echo "$STAMP skipped (no .venv) log=$LOG" >"$REGEN_STATUS"
else
    echo "settings artifacts: start $(date '+%H:%M:%S')" >>"$LOG"
    "$PYTHON" "$REPO_ROOT/scripts/regenerate_settings_artifacts.py" --push >>"$LOG" 2>&1
    REGEN_RC=$?
    echo "settings artifacts: exit=$REGEN_RC" >>"$LOG"
    echo "$STAMP exit=$REGEN_RC log=$LOG" >"$REGEN_STATUS"
fi
echo "" >>"$LOG"

make local-ci ARGS="$CI_ARGS" >>"$LOG" 2>&1
RC=$?
# make turns any failing recipe into its own exit 2, so local_ci.py's EX_DEFERRED (75) never
# reaches $RC through make. local_ci.py prints "== deferred, nothing ran: <why>" only on that
# path (before any step runs), so read the deferral from the log instead.
if [ "$RC" -ne 0 ] && grep -q '^== deferred, nothing ran:' "$LOG"; then
    RC=$EX_DEFERRED
fi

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

# ── Push the result to the operator's phone (ntfy) ──
# scripts/nightly_ci_notify.py reads this run's log and sends one alerting.notify push
# (green / red with the failing tests / deferred with the reason). It never changes this
# job's exit code. NIGHTLY_CI_NOTIFY=0 turns it off; with no ALERT_NTFY_TOPIC it sends nothing.
NOTIFY="${NIGHTLY_CI_NOTIFY:-1}"
NOTIFY_SCRIPT="$REPO_ROOT/scripts/nightly_ci_notify.py"
if [ "$NOTIFY" = "1" ] && [ -x "$PYTHON" ] && [ -f "$NOTIFY_SCRIPT" ]; then
    "$PYTHON" "$NOTIFY_SCRIPT" --log "$LOG" --result "$RESULT" >>"$LOG" 2>&1 || true
elif [ "$NOTIFY" = "1" ]; then
    # Say so in the log: no push must never read as "no news, so green".
    echo "nightly notify: skipped (python $PYTHON or $NOTIFY_SCRIPT missing)" >>"$LOG"
fi

find "$LOG_DIR" -name 'nightly_ci_*.log' -type f -mtime +30 -delete 2>/dev/null

exit "$RC"
