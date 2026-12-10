"""desktop/orchestrator_daemon.py
=================================
Standalone process entrypoint for the persistent orchestrator daemon.

``desktop/daemon_runtime.py`` provides ``OrchestratorDaemon`` — a thread-safe
single-flight run-engine state machine with NO signal handling of its own
(that separation of concerns is deliberate: the run engine shouldn't know or
care whether it's hosted inside this standalone process, a future desktop
shell, or a test harness). THIS module is the process-lifecycle wrapper
around that class: `.env` loading, CLI argument parsing, a discovery file for
external tooling, and OS-signal-safe shutdown.

Run via::

    python -m desktop.orchestrator_daemon [--interval N] [--dry-run] [--strict]

This process always hosts the Control API (``api/control_api.py``) on
``settings.ORCHESTRATOR_API_PORT``. It ALSO hosts the Pilots API
(``api/pilots_api.py``) on ``settings.PILOTS_API_PORT`` when
``settings.PILOTS_API_ENABLED`` is ``True`` (default ``False`` — the Pilots
API otherwise remains an independently-launched standalone service, as
documented in ``api/pilots_api.py`` and ``CLAUDE.md``). Both services are
127.0.0.1-bound only and share this process's lifecycle (started BEFORE
``daemon.start()`` so the ports are open while the warm engines build,
stopped during teardown) but not each other's failure modes — a Pilots API
startup failure is logged and swallowed, never aborting the orchestrator
daemon itself. The Control API is not optional: if it cannot bind,
``run_forever`` tears down and returns exit code 1 without writing a
"running" discovery file.

SIGTERM hardening
------------------
This reuses the EXACT pattern already proven in ``app_shell.py`` (the since-deleted
Streamlit shell; its docstring is in git history for the full "why" — the short version: a plain
``signal.signal(SIGTERM, ...)`` handler is only invoked when the interpreter's
bytecode loop regains control, which is not guaranteed while a blocking
native call/loop owns a thread; a real ``kill -TERM`` against
``app_shell.py`` with a naive handler provably did NOT terminate the process
in this codebase — see PRs #160/#163). The fix: block SIGTERM (and SIGINT,
for interactive Ctrl-C parity) at the process level via
``signal.pthread_sigmask``, then spawn a dedicated daemon thread that calls
the genuinely-blocking ``signal.sigwait()``. The kernel wakes that thread
directly the instant a signal arrives, independent of whatever the main
thread is doing.

This entrypoint has no native window event loop pinning the main thread the
way ``app_shell.py``'s pywebview call does — after ``daemon.start()`` returns,
the main thread would otherwise just fall through and exit. The blocking
``sigwait()`` call (run on the watcher thread) still owns the actual "block
until told to stop" duty; the main thread joins that watcher thread so the
process stays alive until a signal arrives, exactly mirroring the shape of
``app_shell.py``'s teardown/idempotency guard even though the specific
blocking primitive differs.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import uvicorn

import runtime_flags
from reporting.atomic_write import atomic_write_json

# ---------------------------------------------------------------------------
# .env loading convention (mirrors main_orchestrator.py's async main() /
# app_shell.py's main() — invoked inside run_forever(), NOT at module top, so
# importing this module never pollutes os.environ as a side effect of import
# alone (same pytest-pollution rationale documented on the archived main.py's
# run_once(), legacy/main.py).
# ---------------------------------------------------------------------------
from dotenv import load_dotenv as _load_dotenv

logger = logging.getLogger("InvestYo.orchestrator_daemon")

# Shutdown budget (2026-07 fix): `_teardown()` sizes each of its stages
# against ONE total, `settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS`, captured as a
# monotonic deadline the moment teardown begins. `_SHUTDOWN_API_JOIN_SECONDS`
# is the per-server-thread CEILING (each uvicorn drain is capped at this even
# when more of the total budget remains -- a hung API thread must not eat the
# whole budget that daemon.shutdown() needs for the in-flight-run poll);
# `daemon.shutdown()` itself gets whatever remains of the deadline after both
# joins, since it already budgets its OWN internal timer-thread-join +
# in-flight-run-poll within whatever timeout it's given (see
# desktop/daemon_runtime.py's `shutdown()`). See `_teardown()` below for the
# actual per-stage derivation, and docs/RUNBOOK.md's shutdown-budget-ladder
# table for how every OUTER supervisor (launchd
# ExitTimeOut, systemd TimeoutStopSec) is sized to exceed this total.
_SHUTDOWN_API_JOIN_SECONDS = 5.0

# Ceiling for the settings-refresher thread's join, drawn from the SAME
# shared deadline as the API joins above -- see _teardown() for why this
# stage runs FIRST, ahead of both API servers. Small on purpose: the
# thread's only blocking call is a threading.Event.wait(timeout=...), so
# setting the stop event wakes it immediately; this only needs to cover the
# rare case where a maybe_refresh_settings() tick (one os.stat() plus, at
# most, one validated re-apply -- no network I/O) is still in flight the
# instant shutdown begins.
_SHUTDOWN_REFRESHER_JOIN_SECONDS = 2.0

# Ceiling for the queued-watch-alert flush (drawn from the same shared deadline,
# after daemon.shutdown() so alerts submitted by the last in-flight cycle are
# included): the unsent ones go out as template text; whatever cannot be sent
# in time is counted in a WARNING. Capped so the terminal discovery write is
# never starved of budget.
_SHUTDOWN_ALERT_FLUSH_SECONDS = 5.0

# How long, after daemon.start() returns, run_forever waits for the API
# server(s) to report `started`. The servers are started BEFORE
# daemon.start(), so they also get the whole warm-engine build to bind.
_API_READY_TIMEOUT_SECONDS = 5.0


def _write_daemon_file(
    daemon,
    output_dir: Path,
    *,
    port: Optional[int] = None,
    pilots_api_port: Optional[int] = None,
    state: Optional[str] = None,
    started_at: Optional[str] = None,
    stopped_at: Optional[str] = None,
) -> None:
    """Write ``<output_dir>/daemon.json`` — a discovery file for external
    tooling (e.g. a future CLI/GUI probe) to find this daemon's pid and
    basic state without talking to it directly.

    Written TWICE per process lifetime: once at startup (this function's
    original behavior, reproduced exactly when ``state``/``started_at``/
    ``stopped_at`` are all omitted) and once more, with ``state="stopped"``,
    at the END of a graceful ``_teardown()`` — see ``run_forever`` below.
    ``stopped_at`` is ``None`` on the startup write and set on the terminal
    one; this is how a reader (``pilots.run_status.read_daemon_json``)
    distinguishes "still running" from "exited cleanly", without which
    ``GET /automation/status`` would keep reporting a dead daemon as
    ``"running"`` forever.

    Two things a naive second call would get wrong, both handled here:

    * ``state`` cannot be DERIVED at teardown time — ``daemon.status()``
      still reports ``is_running: False`` after ``daemon.shutdown()``
      returns (that's the whole point of shutting down), so deriving it
      the same way the startup call does would produce ``"started"``, not
      ``"stopped"``. ``state`` must be passed explicitly for the terminal
      write; ``None`` (the default) preserves today's derived value
      byte-for-byte for the startup call.
    * ``started_at`` must NOT be re-stamped to "now" on the terminal
      write — that would fabricate a start time at the exact moment the
      daemon died (CONSTRAINT #4: a value that never happened). Callers
      writing the terminal record MUST pass the real startup timestamp
      through explicitly; ``None`` (the default) falls back to "now",
      which is only correct for the original startup call.

    **Load-bearing caveat for any reader:** a daemon killed with ``SIGKILL``
    (or any signal it doesn't handle) can NEVER perform this terminal
    write — there is no code path left to run it. A ``state: "running"``
    record on disk is therefore NOT proof the daemon is actually alive; see
    ``pilots.run_status.read_daemon_json``'s ``pid_alive`` probe, which is
    the reader-side half of this fix and the only half that covers that
    case. Readers MUST pair this file's ``state`` with that probe rather
    than trusting ``state`` alone.

    ``port`` (when given) is the TCP port the Control API
    (``api/control_api.py``) is bound to, so external tooling can discover
    it from this one file alongside pid/state/interval_seconds/started_at.
    ``pilots_api_port`` (when given — only when ``settings.PILOTS_API_ENABLED``)
    is the TCP port the Pilots API (``api/pilots_api.py``) is bound to;
    ``None`` when that service isn't hosted by this daemon process (the
    default — it remains a manually-launched standalone service). Callers
    should only pass a port once its server has actually started listening
    — see ``run_forever``'s call site for the ordering rationale.

    Written via ``reporting.atomic_write.atomic_write_json`` (temp file +
    ``os.replace``) so a concurrent reader never observes a half-written
    file; its temp name carries the pid and thread id, so two daemons (or a
    startup and a terminal write) sharing ``OUTPUT_DIR`` never collide on one
    fixed ``daemon.tmp``.

    This is a discovery convenience only, not load-bearing correctness —
    any failure (permissions, disk full, etc.) is logged as a warning and
    swallowed; it must never abort daemon startup OR shutdown.
    """
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        status = daemon.status()
        payload = {
            "pid": os.getpid(),
            "state": state if state is not None else ("running" if status.get("is_running") else "started"),
            "interval_seconds": status.get("interval_seconds"),
            "started_at": started_at if started_at is not None else datetime.now(timezone.utc).isoformat(),
            "stopped_at": stopped_at,
            "port": port,
            "pilots_api_port": pilots_api_port,
        }
        final_path = output_dir / "daemon.json"
        atomic_write_json(final_path, payload)
        logger.info("Wrote daemon discovery file: %s (state=%s)", final_path, payload["state"])
    except Exception as exc:  # noqa: BLE001 - discovery file is best-effort only
        logger.warning("Failed to write daemon discovery file: %s", exc)


def run_forever(interval_seconds: int, *, dry_run: bool = False, strict: bool = False) -> int:
    """Construct the daemon, start it, write the discovery file, block the
    calling thread until SIGTERM/SIGINT, then shut down gracefully.

    Returns an exit code (0 on clean shutdown). In real operation this call
    does not return until the process receives SIGTERM/SIGINT — the signal
    watcher thread force-exits via ``os._exit(0)`` once teardown completes,
    exactly mirroring ``app_shell.py``'s SIGTERM path.
    """
    # Anchored to ENV_PATH (settings.py) rather than a bare load_dotenv() —
    # bare load_dotenv() uses find_dotenv(), which walks UP from this file's
    # directory and, in a git worktree with no .env of its own, silently
    # finds a PARENT checkout's .env instead.
    from settings import ENV_PATH

    _load_dotenv(ENV_PATH, override=False)

    # SIGTERM/SIGINT MUST be blocked here, before ANY other thread is
    # created (daemon.start()'s optional interval-timer thread, the Control
    # API's uvicorn thread below, the sigwait watcher thread itself) --
    # signal.pthread_sigmask() sets the CALLING THREAD's mask, not a
    # process-wide one. Every new thread inherits its creator's mask at the
    # moment of creation; a thread spawned before this call would keep
    # SIGTERM UNBLOCKED for its own lifetime regardless of what the main
    # thread does afterward. Since a plain `kill -TERM <pid>` is delivered
    # by the kernel to ANY one thread that doesn't have the signal blocked,
    # such a thread would silently take the signal's default disposition
    # (process termination) instead of the sigwait watcher below -- bypassing
    # all of this module's teardown logic with zero log output, since the
    # process dies before our code ever runs. Confirmed by direct testing:
    # moving this call after starting the Control API's uvicorn thread
    # reproduced exactly that silent-kill failure mode.
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})

    # Deferred import: mirrors app_shell.py's deferred `from desktop.xxx
    # import yyy` imports -- keeps `import desktop.orchestrator_daemon`
    # side-effect-free/importable even before desktop.daemon_runtime exists
    # for real, and lets tests patch this module's OrchestratorDaemon name
    # directly via unittest.mock.patch.
    from desktop.daemon_runtime import OrchestratorDaemon

    logger.info(
        "Starting InvestYo orchestrator daemon — interval=%ds dry_run=%s strict=%s",
        interval_seconds, dry_run, strict,
    )

    # Constructed here but NOT started yet: daemon.start() builds the warm
    # DataEngine + EngineContext (heavy imports, seconds of work), and the
    # API ports must already be open while it does -- otherwise every restart
    # leaves them closed long enough for shared/orchestrator_runner.py's
    # launch_orchestrator to fall back to a parallel subprocess cycle and for
    # the webapp to look offline. A request served before start() finishes is
    # safe: status() reports engines_warm=False, and a run triggered then
    # passes engines=None to main_orchestrator._main_body, which builds its
    # own for that cycle.
    daemon = OrchestratorDaemon(interval_seconds=interval_seconds, dry_run=dry_run, strict=strict)

    from settings import settings

    # Deferred import (mirrors the OrchestratorDaemon import above): host the
    # Control API (api/control_api.py) inside this process so external
    # callers can query run status / trigger a cycle over HTTP without a
    # second process. `set_daemon` wires the daemon instance into that
    # module's registry.
    from api.control_api import app as control_api_app, set_daemon as set_control_api_daemon

    set_control_api_daemon(daemon)

    # uvicorn.Config + uvicorn.Server (NOT uvicorn.run(), which blocks the
    # calling thread and has no clean stop hook) so the API server runs in a
    # background thread and can be told to stop gracefully during teardown
    # via `api_server.should_exit = True` (uvicorn's documented mechanism).
    # 127.0.0.1-bound only -- this is a local-machine-only service, defense
    # -in-depth alongside the auth tokens (no external network exposure).
    api_config = uvicorn.Config(
        control_api_app,
        host="127.0.0.1",
        port=settings.ORCHESTRATOR_API_PORT,
        log_level="warning",
    )
    api_server = uvicorn.Server(api_config)
    api_thread = threading.Thread(target=api_server.run, daemon=True, name="OrchestratorControlAPI")
    api_thread.start()

    # Optional second service: the Pilots API (api/pilots_api.py), hosted
    # alongside the Control API when settings.PILOTS_API_ENABLED (default
    # False -- pilots_api.py otherwise remains a manually-launched standalone
    # `uvicorn` process, exactly as before this flag existed). Deferred
    # import + conditional construction so an operator who never sets the
    # flag pays zero extra import/startup cost and the Pilots API's own
    # dependencies need not be importable in every daemon deployment.
    # `pilots_api_server`/`pilots_api_thread` stay `None` when disabled so
    # the readiness poll and `_teardown()` below skip them cleanly.
    pilots_api_server = None
    pilots_api_thread = None
    pilots_api_port: Optional[int] = None
    if settings.PILOTS_API_ENABLED:
        try:
            from api.pilots_api import app as pilots_api_app

            pilots_api_config = uvicorn.Config(
                pilots_api_app,
                host="127.0.0.1",
                port=settings.PILOTS_API_PORT,
                log_level="warning",
            )
            pilots_api_server = uvicorn.Server(pilots_api_config)
            pilots_api_thread = threading.Thread(
                target=pilots_api_server.run, daemon=True, name="PilotsAPI",
            )
            pilots_api_thread.start()
            pilots_api_port = settings.PILOTS_API_PORT
        except Exception as exc:  # noqa: BLE001 - optional service, never abort daemon startup
            logger.warning("Failed to start Pilots API (PILOTS_API_ENABLED=True): %s", exc)
            pilots_api_server = None
            pilots_api_thread = None

    # State _teardown() reads. Initialised before anything can fail, so an
    # aborted startup can call _teardown() safely: no refresher yet, and no
    # startup discovery file to close out.
    _refresher_thread: Optional[threading.Thread] = None
    _refresher_stop_event = threading.Event()
    _daemon_started_at: Optional[str] = None

    _torn_down = False

    def _teardown() -> None:
        """Idempotent teardown of the daemon, the Control API server, and
        (when enabled) the Pilots API server.

        Shared by the SIGTERM/SIGINT watcher path and the normal-return
        ``finally`` block below -- safe to call more than once (mirrors
        app_shell.py's ``_teardown`` idempotency-guard pattern) since it
        no-ops after the first call.

        Sizes each stage against ONE deadline -- ``time.monotonic() +
        settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS``, captured HERE (inside the
        idempotency guard, not before it) so the second, no-op-body call from
        the ``finally`` block below never restarts the clock. Each API-thread
        join is capped at ``_SHUTDOWN_API_JOIN_SECONDS`` even when more of the
        deadline remains -- a hung server thread must not consume the budget
        ``daemon.shutdown()`` needs for its own in-flight-run poll -- and
        ``daemon.shutdown()`` receives whatever is left of the deadline after
        both joins (never negative; a blown budget still gets a real,
        non-negative call rather than being skipped).
        """
        nonlocal _torn_down
        if _torn_down:
            return
        _torn_down = True

        deadline = time.monotonic() + settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS

        def _remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        # Torn down FIRST, ahead of both API servers: the refresher only
        # ever reads output/runtime_flags.json and mutates the live
        # `settings` singleton in THIS process, so nothing downstream
        # depends on it staying up during the rest of teardown, and
        # stopping it early frees the whole remaining budget for the two
        # stages that actually need it.
        if _refresher_thread is not None:
            try:
                _refresher_stop_event.set()
                _refresher_thread.join(timeout=min(_SHUTDOWN_REFRESHER_JOIN_SECONDS, _remaining()))
            except Exception as exc:  # noqa: BLE001
                logger.error("Error shutting down settings refresher: %s", exc)

        try:
            api_server.should_exit = True
            api_thread.join(timeout=min(_SHUTDOWN_API_JOIN_SECONDS, _remaining()))
        except Exception as exc:  # noqa: BLE001
            logger.error("Error shutting down orchestrator Control API: %s", exc)
        if pilots_api_server is not None:
            try:
                pilots_api_server.should_exit = True
                pilots_api_thread.join(timeout=min(_SHUTDOWN_API_JOIN_SECONDS, _remaining()))
            except Exception as exc:  # noqa: BLE001
                logger.error("Error shutting down Pilots API: %s", exc)
        try:
            daemon.shutdown(timeout=_remaining())
            # daemon.shutdown() does NOT raise when its own timeout elapses
            # with a run still in flight -- it logs its own WARNING and
            # returns normally (see desktop/daemon_runtime.py). Logging
            # "shut down cleanly" unconditionally here would then contradict
            # that warning in the very same log, and would make this line a
            # false-positive "clean shutdown" signal for anyone diagnosing a
            # forced exit via docs/RUNBOOK.md. Only log it when the daemon
            # actually confirms nothing is still running.
            if daemon.is_running:
                logger.warning(
                    "Orchestrator daemon shutdown budget elapsed with a run "
                    "still in flight; proceeding to force-exit anyway (see "
                    "OrchestratorDaemon.shutdown()'s own warning above)."
                )
            else:
                logger.info("Orchestrator daemon shut down cleanly.")
        except Exception as exc:  # noqa: BLE001
            logger.error("Error shutting down orchestrator daemon: %s", exc)
        # Queued watch alerts (background dispatcher): send them as template
        # text inside what is LEFT of the shutdown budget -- never on top of it.
        try:
            from watch_engine import flush_watch_alerts  # noqa: PLC0415

            flush_watch_alerts(min(_SHUTDOWN_ALERT_FLUSH_SECONDS, _remaining()))
        except Exception as exc:  # noqa: BLE001
            logger.error("Error flushing queued watch alerts: %s", exc)
        # Terminal discovery-file write -- LAST, after daemon.shutdown() has
        # returned, so state="stopped" is never contradicted by a still-live
        # daemon. _write_daemon_file already swallows its own exceptions
        # internally (best-effort, matching the startup call); this try/except
        # is belt-and-suspenders symmetry with the two stages above, so a
        # future regression removing that internal guard still can't block
        # or fail shutdown here. Does NOT cover a SIGKILLed process, which
        # can never reach this line at all -- that case is why
        # pilots.run_status.read_daemon_json() also probes pid liveness
        # directly rather than trusting this file's state alone.
        # Skipped when startup was aborted before the startup write: there
        # is no "running" record to close, and a terminal record would need
        # a started_at that never happened (CONSTRAINT #4).
        if _daemon_started_at is None:
            return
        try:
            _write_daemon_file(
                daemon, settings.OUTPUT_DIR,
                port=settings.ORCHESTRATOR_API_PORT,
                pilots_api_port=pilots_api_port,
                state="stopped",
                started_at=_daemon_started_at,
                stopped_at=datetime.now(timezone.utc).isoformat(),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Error writing terminal daemon discovery file: %s", exc)

    def _abort_startup(reason: str) -> int:
        """Startup failed in a way that leaves no usable daemon: say so,
        tear everything down (idempotent), restore the signal mask exactly
        as the normal-return ``finally`` below does, and return exit code 1.
        No "running" discovery file is written for this process."""
        logger.critical("Orchestrator daemon startup aborted: %s", reason)
        _teardown()
        try:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
        except Exception as exc:  # noqa: BLE001 - restoring the mask must never mask the real error
            logger.error("Error restoring SIGTERM/SIGINT signal mask: %s", exc)
        return 1

    try:
        daemon.start()
    except Exception as exc:  # noqa: BLE001 - reported, then a clean exit code
        logger.critical("OrchestratorDaemon.start() failed", exc_info=True)
        return _abort_startup(f"daemon.start() failed: {exc}")

    # Bounded poll for the API server(s) to report ready (uvicorn.Server
    # exposes a `started` flag) before writing the discovery file -- a
    # discovery file pointing at a not-yet-bound port is worse than no file
    # at all. The servers were started before daemon.start(), so they have
    # had the whole engine build to come up already. One shared deadline
    # covers both servers so the optional Pilots API never doubles the
    # worst-case startup delay; a server whose thread has already died (a
    # bind failure makes uvicorn call sys.exit(1) inside its thread, so
    # `started` never becomes True) stops being waited on immediately.
    _servers_to_await = [("Control API", api_server, api_thread)]
    if pilots_api_server is not None:
        _servers_to_await.append(("Pilots API", pilots_api_server, pilots_api_thread))

    def _still_coming_up() -> bool:
        return any(
            not getattr(srv, "started", False) and th.is_alive()
            for _, srv, th in _servers_to_await
        )

    _api_ready_deadline = time.monotonic() + _API_READY_TIMEOUT_SECONDS
    while _still_coming_up() and time.monotonic() < _api_ready_deadline:
        time.sleep(0.05)

    # Fail closed on the Control API: it is the daemon's only command surface
    # (POST /run, GET /status), so a daemon that could not serve it would run
    # headless on its interval timer while daemon.json advertised a dead
    # port. Decision: fail when its thread is dead, or when it is still not
    # `started` at the deadline (a server that never bound within the engine
    # build plus _API_READY_TIMEOUT_SECONDS is treated as failed, not slow).
    # A server that came up late but before the deadline passes.
    _api_alive = api_thread.is_alive()
    _api_started = bool(getattr(api_server, "started", False))
    if not _api_alive or not _api_started:
        return _abort_startup(
            f"the Control API did not start on 127.0.0.1:{settings.ORCHESTRATOR_API_PORT} "
            f"(thread alive={_api_alive}, started={_api_started}); is the port already in use?"
        )
    if pilots_api_server is not None and not getattr(pilots_api_server, "started", False):
        # Optional service: warn only, never abort the daemon.
        logger.warning(
            "Pilots API did not report 'started' within %.0fs (thread alive=%s); "
            "writing the discovery file anyway (its port may not be bound).",
            _API_READY_TIMEOUT_SECONDS, pilots_api_thread.is_alive(),
        )

    # Alerts a previous run queued but never pushed (batch review 28 br007).
    # Only now: the Control API bound its port, so this is the one live daemon
    # (a second instance aborted above and never touches the outbox).  The
    # outbox is read and pruned here on the main thread (a cheap local read);
    # the sends run in a thread so a slow ntfy cannot delay startup.
    try:
        from watch_engine import (  # noqa: PLC0415
            load_watch_alert_outbox_snapshot,
            replay_watch_alert_outbox,
        )

        _outbox_snapshot = load_watch_alert_outbox_snapshot()
        if _outbox_snapshot["entries"]:
            def _replay_watch_outbox() -> None:
                try:
                    replay_watch_alert_outbox(snapshot=_outbox_snapshot)
                except Exception as exc:  # noqa: BLE001
                    logger.error("Watch alert outbox replay failed: %s", exc)

            threading.Thread(
                target=_replay_watch_outbox, daemon=True, name="WatchAlertOutboxReplay"
            ).start()
        else:
            replay_watch_alert_outbox(snapshot=_outbox_snapshot)  # logs counts only
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not start the watch alert outbox replay: %s", exc)

    # Captured once so the terminal write (in _teardown, above) can echo the
    # REAL startup time rather than re-stamping "now" at the moment the
    # daemon is shutting down -- see _write_daemon_file's docstring for why
    # that distinction matters (CONSTRAINT #4).
    _daemon_started_at = datetime.now(timezone.utc).isoformat()
    _write_daemon_file(
        daemon, settings.OUTPUT_DIR,
        port=settings.ORCHESTRATOR_API_PORT,
        pilots_api_port=pilots_api_port,
        started_at=_daemon_started_at,
    )

    # Optional fourth service: cross-process settings hot-reload
    # (settings.RUNTIME_FLAGS_REFRESH_ENABLED, default True -- a store
    # write from THIS process's own in-process Pilots API, if hosted here
    # via PILOTS_API_ENABLED, already applies immediately via
    # runtime_flags_writer's own re-apply; this thread exists for a write
    # served by a DIFFERENT process, e.g. the far more common standalone
    # pilots_api.py deployment). Started here -- after daemon.start() and
    # after the discovery file write -- and, like the API server threads,
    # inherits the SIGTERM/SIGINT-blocked mask already
    # set at the top of this function; it does no signal handling of its
    # own, but a thread spawned before the mask was set would still be a
    # thread the kernel could deliver a raw signal to.
    if settings.RUNTIME_FLAGS_REFRESH_ENABLED:
        def _refresh_loop() -> None:
            # Re-read the interval INSIDE the loop, every iteration, rather
            # than hoisting it into a local before the `while` -- so a
            # change to RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS ITSELF (via
            # this same refresher, on some earlier tick) actually changes
            # this loop's own cadence starting next tick, rather than being
            # silently inert until a restart the same way a captured-at-
            # thread-start value would be. wait() returns True only when the
            # event was set (shutdown requested) -- False on a plain
            # timeout, which is the normal "time for another tick" case.
            # Using the event as the sleep primitive (rather than
            # time.sleep()) means _teardown() gets an immediate, responsive
            # stop instead of waiting out up to one full interval.
            while not _refresher_stop_event.wait(timeout=settings.RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS):
                try:
                    daemon.maybe_refresh_settings()  # never raises -- see its own docstring
                except Exception as exc:  # noqa: BLE001 - belt-and-suspenders
                    # maybe_refresh_settings() already guarantees it never
                    # raises (CONSTRAINT #6) -- this catch exists so that
                    # guarantee changing out from under this loop in the
                    # future degrades to "one skipped tick, logged," not "the
                    # refresher thread silently dies for the rest of the
                    # process's life," matching how the OPTIONAL Pilots API
                    # startup above is guarded against its own dependency.
                    logger.warning(
                        "Settings refresher tick failed unexpectedly (%s); "
                        "will retry next interval.", exc, exc_info=True,
                    )

        _refresher_thread = threading.Thread(
            target=_refresh_loop, daemon=True, name="OrchestratorDaemon-settings-refresher",
        )
        _refresher_thread.start()
        logger.info(
            "Cross-process settings refresh enabled: checking %s every %ds.",
            runtime_flags.store_path(), settings.RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS,
        )

    def _run_signal_watcher() -> None:
        """Block (in a dedicated thread) until SIGTERM or SIGINT is pending,
        then tear down and force-exit.

        See this module's docstring "SIGTERM hardening" section — this is
        the exact pattern proven in ``app_shell.py``'s
        ``_run_sigterm_watcher``: ``signal.sigwait()`` is a genuine blocking
        syscall the kernel wakes directly, independent of what the main
        thread is doing. The signals must be blocked via
        ``pthread_sigmask`` before this thread is spawned so it inherits
        the blocked mask -- required for ``sigwait()`` to receive them
        instead of the (would-be ineffective) default disposition.
        """
        received = signal.sigwait({signal.SIGTERM, signal.SIGINT})
        logger.warning(
            "Received signal %s (pid=%d) — tearing down orchestrator daemon before exit.",
            received, os.getpid(),
        )
        _teardown()
        logging.shutdown()
        os._exit(0)

    # The signal mask was already blocked at the top of run_forever(), before
    # the Control API thread was created and daemon.start() ran -- this thread,
    # created here, inherits that already-blocked mask.
    _watcher_thread = threading.Thread(target=_run_signal_watcher, daemon=True)
    _watcher_thread.start()

    try:
        # In real operation the watcher thread's sigwait() call blocks
        # forever until a signal arrives, at which point it tears down and
        # os._exit(0)s directly -- this join() never returns in practice.
        # Structuring it as a join (rather than e.g. `while True: sleep()`)
        # means there is no polling loop and no busy-wait; the main thread
        # is genuinely parked. The `finally` below is belt-and-suspenders
        # for the (unlikely in production, but reachable in tests) case
        # where the watcher thread returns/raises without calling
        # os._exit -- mirroring app_shell.py's belt-and-suspenders finally
        # block after its own blocking call.
        _watcher_thread.join()
        return 0
    finally:
        try:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
        except Exception as exc:  # noqa: BLE001 - restoring the mask must never mask the real error
            logger.error("Error restoring SIGTERM/SIGINT signal mask: %s", exc)
        _teardown()


def _parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    """Parse CLI args.

    ``--interval`` mirrors main_orchestrator.py's/app_shell.py's ``--interval``
    flag naming (``type=int``); ``--dry-run``/``--strict`` mirror
    main_orchestrator.py's own argparse block exactly in naming/help-text
    style. ``--interval`` defaults to ``None`` here (rather than a concrete
    number) so the caller in ``__main__`` can distinguish "flag omitted" from
    "flag explicitly set to 0" and fall back to
    ``settings.ORCHESTRATOR_INTERVAL_SECONDS``.
    """
    parser = argparse.ArgumentParser(
        prog="desktop.orchestrator_daemon",
        description="InvestYo persistent orchestrator daemon (standalone process entrypoint).",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        dest="interval",
        help=(
            "Seconds between automatic orchestrator cycles. Defaults to "
            "settings.ORCHESTRATOR_INTERVAL_SECONDS when omitted."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Log intended orders but do not submit to broker.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Treat DashboardSchema validation failures as fatal (exit 1). For CI / schema-drift gating.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    try:
        from alerting import setup_logging as _setup_logging
        _setup_logging()
    except Exception:  # pragma: no cover - logging setup must never block startup
        logging.basicConfig(level=logging.INFO)

    _args = _parse_args()
    from settings import settings

    _interval = _args.interval if _args.interval is not None else settings.ORCHESTRATOR_INTERVAL_SECONDS
    raise SystemExit(run_forever(_interval, dry_run=_args.dry_run, strict=_args.strict))
