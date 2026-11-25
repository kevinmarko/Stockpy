"""Daily cron entry for the full pipeline cycle (deploy/crontab.txt, 22:00 UTC weekdays).

Routes the cycle through the orchestrator daemon when one is installed, and
runs ``main_orchestrator.py`` itself only when none is.

Why: deploy/setup_vps.sh and deploy/setup_gcp_vm.sh install BOTH the daemon
unit (deploy/investyo-daemon.service) and this crontab. The daemon's
single-flight run slot (``OrchestratorDaemon.trigger_run`` -> POST /run 409) is
in-process only; nothing locks across processes. A standalone
``main_orchestrator.py`` started by cron while a daemon cycle runs (its interval
timer fires inside the 04:00-20:00 ET window, which includes 22:00 UTC, and
POST /run is allowed at any hour) is a second, unsynchronized writer of the same
SQLite DB, ``output/state_snapshot.json`` and, with
``DAEMON_AGENTIC_QUEUE_MODE=primary``, of ``execution_queue.json`` and its phone
pushes (the queue-writer ownership token in ``pipeline/agentic_queue.py`` is a
module global, so it cannot see the other process). It also doubles the load on
the per-process FMP/EDGAR throttles. See
docs/known_issues/vps_cron_pipeline_daemon_overlap_2026_11.md.

The cron job cannot simply be dropped when the daemon is installed: the daemon's
``ORCHESTRATOR_INTERVAL_SECONDS`` defaults to 0 (on-demand only), so on a default
VPS this job is the only thing that runs a daily cycle.

Behaviour:

* daemon reachable (GET /health) -> POST /run and wait for that run to finish.
  A 409 attaches to the in-flight run if it is a full cycle; a data/metrics
  sub-run is waited out and the trigger retried. Exit 0 only when the run
  ends ``succeeded``.
* daemon unit active or starting but its API not up yet -> keep waiting for the
  API (never start a parallel standalone cycle next to a booting daemon).
* no daemon -> run ``main_orchestrator.py`` in a child process (cron-only
  deployments, the case the 2026-08-02 fix added this job for).
* daemon refuses (423 kill switch, 401/403 token, 503) -> exit non-zero, no
  standalone fallback: the daemon is up, so a standalone cycle is exactly the
  overlap this script exists to prevent, and a kill switch is not bypassed.

The crontab chains ``scripts/daily_briefing.py`` behind this with ``&&``, so the
digest still only runs after a successful cycle.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

DAEMON_UNIT = "investyo-daemon"
TERMINAL_STATES = ("succeeded", "failed")

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_REFUSED = 3
EXIT_TIMEOUT = 4


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} run_daily_pipeline: {msg}", flush=True)


def daemon_unit_active(unit: str = DAEMON_UNIT) -> bool:
    """True when systemd reports the daemon unit active, activating or reloading.

    False when there is no systemctl (macOS, containers) or no such unit, i.e. a
    cron-only deployment.
    """
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    try:
        proc = subprocess.run([systemctl, "is-active", unit], capture_output=True, text=True,
                              timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.stdout.strip() in ("active", "activating", "reloading")


class _Client:
    """The few shared.daemon_client calls used here (injectable for tests)."""

    def __init__(self) -> None:
        from shared import daemon_client

        self.daemon_available = daemon_client.daemon_available
        self.trigger_run = daemon_client.trigger_run
        self.get_run_status = daemon_client.get_run_status
        self.get_latest_run = daemon_client.get_latest_run


def run_via_daemon(client, *, deadline: float, poll: float,
                   clock: Callable[[], float] = time.monotonic,
                   sleep: Callable[[float], None] = time.sleep) -> int:
    """Trigger (or attach to) a full daemon cycle and wait for it to finish."""
    while True:
        if clock() > deadline:
            _log("timed out before a full daemon cycle could be started")
            return EXIT_TIMEOUT
        result = client.trigger_run()
        run_id: str | None = None
        if result.ok:
            run_id = result.run_id
            _log(f"triggered daemon cycle run_id={run_id}")
        elif result.error == "already_running":
            busy_id = result.existing_run_id
            if not busy_id:
                latest = client.get_latest_run() or {}
                if latest.get("state") in ("queued", "running"):
                    busy_id = latest.get("run_id")
            status = client.get_run_status(busy_id) if busy_id else None
            mode = status.get("mode") if isinstance(status, dict) else None
            if busy_id and mode in (None, "full"):
                run_id = busy_id
                _log(f"a full daemon cycle is already running; attached to run_id={run_id}")
            else:
                _log(f"daemon busy with a {mode or 'unknown'} run ({busy_id}); waiting to retry")
                sleep(poll)
                continue
        elif result.error == "network_error":
            # The API went away between the health check and the trigger
            # (daemon restarting): wait for it rather than running standalone.
            _log("daemon API unreachable while triggering; waiting")
            sleep(poll)
            continue
        else:
            extra = f" ({result.kill_switch_reason})" if result.kill_switch_reason else ""
            _log(f"daemon refused the cycle: {result.error}{extra}; not running a standalone "
                 "cycle next to a live daemon")
            return EXIT_REFUSED
        if not run_id:
            _log("daemon accepted the trigger but returned no run id; cannot wait on it")
            return EXIT_RUN_FAILED
        return _wait_for_run(client, run_id, deadline=deadline, poll=poll, clock=clock, sleep=sleep)


def _wait_for_run(client, run_id: str, *, deadline: float, poll: float,
                  clock: Callable[[], float], sleep: Callable[[float], None]) -> int:
    while clock() <= deadline:
        status = client.get_run_status(run_id)
        state = status.get("state") if isinstance(status, dict) else None
        if state in TERMINAL_STATES:
            if state == "succeeded":
                _log(f"daemon cycle {run_id} succeeded")
                return EXIT_OK
            _log(f"daemon cycle {run_id} failed: {status.get('error')}")
            return EXIT_RUN_FAILED
        sleep(poll)
    _log(f"timed out waiting for daemon cycle {run_id}")
    return EXIT_TIMEOUT


def run_standalone(timeout: float) -> int:
    _log("no orchestrator daemon installed or running; running main_orchestrator.py")
    try:
        return subprocess.run([sys.executable, str(REPO / "main_orchestrator.py")], cwd=str(REPO),
                              timeout=timeout, check=False).returncode
    except subprocess.TimeoutExpired:
        _log(f"main_orchestrator.py exceeded {timeout:.0f}s")
        return EXIT_TIMEOUT


def main(argv=None, *, client=None, unit_active: Callable[[], bool] = daemon_unit_active,
         standalone: Callable[[float], int] = run_standalone,
         clock: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], None] = time.sleep) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wait-seconds", type=float, default=4 * 3600,
                        help="Overall budget for the cycle (default 4 h).")
    parser.add_argument("--startup-wait-seconds", type=float, default=300,
                        help="How long to wait for an active-but-booting daemon's API (default 300 s).")
    parser.add_argument("--poll-seconds", type=float, default=15)
    args = parser.parse_args(argv)

    if client is None:
        client = _Client()
    start = clock()
    deadline = start + args.wait_seconds

    if client.daemon_available():
        return run_via_daemon(client, deadline=deadline, poll=args.poll_seconds, clock=clock, sleep=sleep)

    if unit_active():
        startup_deadline = min(deadline, start + args.startup_wait_seconds)
        _log(f"{DAEMON_UNIT} is active but its Control API is not answering yet; waiting")
        while clock() <= startup_deadline:
            sleep(args.poll_seconds)
            if client.daemon_available():
                return run_via_daemon(client, deadline=deadline, poll=args.poll_seconds,
                                      clock=clock, sleep=sleep)
        _log(f"{DAEMON_UNIT} is active but its Control API never answered; not running a "
             "standalone cycle next to it (check `journalctl -u investyo-daemon`)")
        return EXIT_REFUSED

    return standalone(args.wait_seconds)


if __name__ == "__main__":
    sys.exit(main())
