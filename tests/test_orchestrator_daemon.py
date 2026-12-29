"""
tests/test_orchestrator_daemon.py — tests for desktop/orchestrator_daemon.py
=============================================================================
``desktop/orchestrator_daemon.py`` depends on ``desktop.daemon_runtime``'s
``OrchestratorDaemon`` class, built by a parallel workstream. ``run_forever()``
resolves that name via a DEFERRED import (``from desktop.daemon_runtime
import OrchestratorDaemon`` inside the function body), so these tests patch
``desktop.daemon_runtime.OrchestratorDaemon`` directly via
``unittest.mock.patch`` -- exercising ONLY this module's own lifecycle logic
(call order, signal handling, teardown idempotency, discovery-file writing,
CLI parsing) independently of whatever the real daemon_runtime implementation
ends up doing.

The SIGTERM/SIGINT hardening tests mirror tests/test_app_shell.py's proven
technique exactly: mock `threading.Thread` (capturing its target instead of
starting a real thread), mock `signal.sigwait` (return immediately instead
of genuinely blocking on an OS signal), and mock `os._exit` (never actually
terminate the test process) so the watcher's logic is exercised
deterministically and synchronously by invoking the captured target
directly -- never by sending real OS signals.
"""

from __future__ import annotations

import json
import signal
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


class BaseDaemonEntrypointTest(unittest.TestCase):
    """Common setup: import desktop.orchestrator_daemon fresh and patch
    _load_dotenv so tests never mutate the real process environment.
    """

    def setUp(self):
        import desktop.orchestrator_daemon as orchestrator_daemon
        self.mod = orchestrator_daemon

        self._load_dotenv_patcher = patch.object(self.mod, "_load_dotenv")
        self._load_dotenv_patcher.start()
        self.addCleanup(self._load_dotenv_patcher.stop)

        self._pilots_api_enabled_patcher = patch("settings.settings.PILOTS_API_ENABLED", False)
        self._pilots_api_enabled_patcher.start()
        self.addCleanup(self._pilots_api_enabled_patcher.stop)


    def _make_mock_daemon_class(self, status=None):
        """Return a MagicMock standing in for OrchestratorDaemon, plus the
        instance it will return when constructed.

        ``run_forever()`` imports ``OrchestratorDaemon`` via a DEFERRED
        import (``from desktop.daemon_runtime import OrchestratorDaemon``
        inside the function body) -- mirroring app_shell.py's deferred
        `from desktop.xxx import yyy` pattern so the module is importable
        before the real daemon_runtime lands. That means the name to patch
        is ``desktop.daemon_runtime.OrchestratorDaemon`` (resolved fresh on
        each call), not a module-level attribute of
        ``desktop.orchestrator_daemon`` itself.
        """
        instance = MagicMock(name="daemon_instance")
        instance.status.return_value = status or {
            "is_running": False,
            "current_run_id": None,
            "interval_seconds": 60,
            "last_run": None,
            "engines_warm": True,
            "started_at": None,
        }
        daemon_cls = MagicMock(name="OrchestratorDaemon", return_value=instance)
        return daemon_cls, instance

    def _patch_daemon_class(self, daemon_cls):
        import desktop.daemon_runtime as daemon_runtime
        return patch.object(daemon_runtime, "OrchestratorDaemon", daemon_cls)

    def _patch_uvicorn(self):
        """Patch uvicorn.Config/Server so run_forever() never attempts to
        bind a real socket in tests. The fake Server reports ``started =
        True`` immediately, so run_forever()'s bounded readiness-poll loop
        exits on its first check instead of waiting out the full timeout.
        Returns a context manager; the constructed fake instance is
        available as ``self.fake_api_server`` once entered indirectly via
        ``self._fake_api_server_holder`` (set at construction time).

        ``run_forever`` may construct TWO ``uvicorn.Server`` instances (the
        Control API, always; the Pilots API, only when
        ``settings.PILOTS_API_ENABLED``) -- the holder's ``"instance"`` key
        keeps its original last-constructed-wins meaning for existing
        single-server tests, and ``"instances"`` (a list, construction
        order) is added for tests that need to distinguish both."""
        holder = self._fake_api_server_holder = {}
        holder["instances"] = []

        class _FakeUvicornServer:
            def __init__(self, config):
                self.config = config
                self.started = True
                self.should_exit = False
                holder["instance"] = self
                holder["instances"].append(self)

            def run(self):
                # Real uvicorn.Server.run() blocks until should_exit; the
                # fake returns immediately since it's invoked via a fake
                # thread target in these tests (never actually called in
                # most tests since threading.Thread itself is faked too).
                return None

        return patch.multiple(
            self.mod.uvicorn,
            Config=MagicMock(name="uvicorn.Config"),
            Server=_FakeUvicornServer,
        )


class _FakeWatcherThread:
    """Stand-in for threading.Thread that captures its target/daemon/name
    args instead of actually starting a background thread, and makes
    .join() a no-op (rather than blocking forever) since the real watcher
    thread in production genuinely never returns until a signal arrives.

    ``run_forever`` constructs up to FOUR threads via ``threading.Thread``:
    the Control API server thread (``name="OrchestratorControlAPI"``,
    created first), the OPTIONAL Pilots API server thread
    (``name="PilotsAPI"``, created second, only when
    ``settings.PILOTS_API_ENABLED``), the OPTIONAL settings-refresher thread
    (``name="OrchestratorDaemon-settings-refresher"``, created third, only
    when ``settings.RUNTIME_FLAGS_REFRESH_ENABLED``), and the SIGTERM/SIGINT
    watcher thread (unnamed, created last). Tests that only care about the
    watcher use ``watcher_instances()`` to filter ``instances`` down to the
    one whose ``name`` is none of the three known non-watcher names, so this
    fake continues to serve all four call sites without changing every
    existing assertion's shape.
    """

    _API_THREAD_NAMES = frozenset({
        "OrchestratorControlAPI", "PilotsAPI", "OrchestratorDaemon-settings-refresher",
        "WatchAlertOutboxReplay",
    })

    instances: list["_FakeWatcherThread"] = []

    def __init__(self, target=None, daemon=None, name=None, **kw):
        self.target = target
        self.daemon = daemon
        self.name = name
        self.started = False
        _FakeWatcherThread.instances.append(self)

    def start(self):
        self.started = True

    def join(self, timeout=None):
        return None

    def is_alive(self):
        # run_forever's readiness check treats a dead Control API thread as a
        # bind failure; a started fake counts as a live server thread.
        return self.started

    @classmethod
    def watcher_instances(cls) -> list["_FakeWatcherThread"]:
        return [t for t in cls.instances if t.name not in cls._API_THREAD_NAMES]

    @classmethod
    def api_instances(cls) -> list["_FakeWatcherThread"]:
        return [t for t in cls.instances if t.name == "OrchestratorControlAPI"]

    @classmethod
    def pilots_api_instances(cls) -> list["_FakeWatcherThread"]:
        return [t for t in cls.instances if t.name == "PilotsAPI"]

    @classmethod
    def refresher_instances(cls) -> list["_FakeWatcherThread"]:
        return [t for t in cls.instances if t.name == "OrchestratorDaemon-settings-refresher"]


class TestRunForeverHappyPath(BaseDaemonEntrypointTest):
    """run_forever() must start the daemon before touching signals, and
    must write the discovery file with the expected keys.
    """

    def setUp(self):
        super().setUp()
        _FakeWatcherThread.instances = []
        self._thread_patcher = patch.object(self.mod.threading, "Thread", _FakeWatcherThread)
        self._thread_patcher.start()
        self.addCleanup(self._thread_patcher.stop)
        self._sigmask_patcher = patch.object(self.mod.signal, "pthread_sigmask")
        self._sigmask_patcher.start()
        self.addCleanup(self._sigmask_patcher.stop)

    def test_daemon_start_called_before_watcher_thread_runs(self):
        daemon_cls, instance = self._make_mock_daemon_class()
        call_order = []
        instance.start.side_effect = lambda: call_order.append("start")

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file") as mock_write:
            rc = self.mod.run_forever(60)

        self.assertEqual(rc, 0)
        instance.start.assert_called_once()
        self.assertEqual(call_order, ["start"])
        # _write_daemon_file is now called TWICE per run_forever() call: once
        # at startup, once more (state="stopped") during the terminal
        # teardown that _FakeWatcherThread's no-op join() causes to run
        # immediately in this test harness. The FIRST call is the startup
        # write this test is actually checking.
        self.assertEqual(mock_write.call_count, 2)
        _, first_kwargs = mock_write.call_args_list[0]
        self.assertNotIn("state", first_kwargs)  # startup call omits it (derives "started"/"running")
        # daemon.start() must precede thread creation (watcher started after
        # the Control API thread, which is created first -- see
        # test_control_api_thread_started_after_daemon_start below for that
        # ordering assertion specifically).
        watchers = _FakeWatcherThread.watcher_instances()
        self.assertEqual(len(watchers), 1)
        self.assertTrue(watchers[0].started)
        self.assertTrue(watchers[0].daemon)

    def test_daemon_constructed_with_interval_dry_run_strict_kwargs(self):
        daemon_cls, instance = self._make_mock_daemon_class()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(45, dry_run=True, strict=True)

        daemon_cls.assert_called_once_with(interval_seconds=45, dry_run=True, strict=True)

    def test_shutdown_called_on_clean_return_path(self):
        """daemon.shutdown()'s timeout is now DERIVED from a deadline
        (time.monotonic() + settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS)
        captured at the top of _teardown() minus whatever the two API-thread
        joins already consumed -- not the old hardcoded 10.0 -- so this
        asserts it's close to the full budget (both joins return instantly
        against the fake uvicorn server) rather than an exact literal."""
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        instance.shutdown.assert_called_once()
        _, kwargs = instance.shutdown.call_args
        self.assertAlmostEqual(kwargs["timeout"], settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS, delta=1.0)

    def test_control_api_daemon_registered_before_daemon_start(self):
        """set_daemon(daemon) is called BEFORE daemon.start(), so the Control
        API answers (engines_warm=False) while the warm engines build instead
        of leaving its port closed for the whole build."""
        daemon_cls, instance = self._make_mock_daemon_class()
        call_order = []
        instance.start.side_effect = lambda: call_order.append("daemon.start")

        import api.control_api as control_api

        def _record_set_daemon(d):
            call_order.append("set_daemon")

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(control_api, "set_daemon", side_effect=_record_set_daemon) as mock_set_daemon:
            self.mod.run_forever(60)

        mock_set_daemon.assert_called_once_with(instance)
        instance.start.assert_called_once()
        self.assertEqual(call_order, ["set_daemon", "daemon.start"])

    def test_control_api_thread_started_before_daemon_start(self):
        daemon_cls, instance = self._make_mock_daemon_class()
        call_order = []
        instance.start.side_effect = lambda: call_order.append("daemon.start")

        class _StartRecordingThread(_FakeWatcherThread):
            def start(self_inner):
                call_order.append(f"thread_start:{self_inner.name}")
                super().start()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod.threading, "Thread", _StartRecordingThread), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        self.assertLess(
            call_order.index("thread_start:OrchestratorControlAPI"),
            call_order.index("daemon.start"),
            call_order,
        )
        api_threads = _FakeWatcherThread.api_instances()
        self.assertEqual(len(api_threads), 1)
        self.assertTrue(api_threads[0].started)
        self.assertTrue(api_threads[0].daemon)
        self.assertEqual(api_threads[0].name, "OrchestratorControlAPI")

    def test_uvicorn_config_constructed_with_settings_host_and_port(self):
        daemon_cls, instance = self._make_mock_daemon_class()

        from settings import settings

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)
            self.mod.uvicorn.Config.assert_called_once()
            _, kwargs = self.mod.uvicorn.Config.call_args

        self.assertEqual(kwargs["host"], "127.0.0.1")
        self.assertEqual(kwargs["port"], settings.ORCHESTRATOR_API_PORT)

    def test_daemon_json_includes_port_key(self):
        daemon_cls, instance = self._make_mock_daemon_class()

        from settings import settings

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file") as mock_write:
            self.mod.run_forever(60)

        # Two calls now (startup + terminal, see the class-level note above);
        # the startup one -- call_args_list[0] -- is what this test checks.
        self.assertEqual(mock_write.call_count, 2)
        _, kwargs = mock_write.call_args_list[0]
        self.assertEqual(kwargs.get("port"), settings.ORCHESTRATOR_API_PORT)

    def test_api_server_should_exit_set_and_thread_joined_on_teardown(self):
        daemon_cls, instance = self._make_mock_daemon_class()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        fake_server = self._fake_api_server_holder["instance"]
        self.assertTrue(fake_server.should_exit)
        api_threads = _FakeWatcherThread.api_instances()
        self.assertEqual(len(api_threads), 1)
        # _FakeWatcherThread.join() is a no-op but must have been callable
        # without error during teardown (proven implicitly by run_forever
        # returning cleanly above); explicitly assert it's the same thread
        # object whose .started flag we already verified.
        self.assertTrue(api_threads[0].started)


class _JoinTimeoutRecordingThread(_FakeWatcherThread):
    """Extends _FakeWatcherThread to record the `timeout` each .join() call
    received, keyed by thread name -- lets TestShutdownBudget's tests
    inspect exactly what _teardown() derived for each stage."""

    recorded_join_timeouts: dict = {}

    def join(self, timeout=None):
        type(self).recorded_join_timeouts[self.name] = timeout
        return None


class TestShutdownBudget(BaseDaemonEntrypointTest):
    """Regression tests for the 2026-07 shutdown-budget fix: _teardown()
    derives each stage's timeout from ONE deadline
    (settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS, captured at teardown start)
    instead of three independent hardcoded literals nobody had reconciled."""

    def setUp(self):
        super().setUp()
        _JoinTimeoutRecordingThread.recorded_join_timeouts = {}
        self._thread_patcher = patch.object(
            self.mod.threading, "Thread", _JoinTimeoutRecordingThread
        )
        self._thread_patcher.start()
        self.addCleanup(self._thread_patcher.stop)
        self._sigmask_patcher = patch.object(self.mod.signal, "pthread_sigmask")
        self._sigmask_patcher.start()
        self.addCleanup(self._sigmask_patcher.stop)

    def test_control_api_join_never_exceeds_its_per_thread_ceiling_even_with_a_huge_total_budget(self):
        """The Control-API-thread join is capped at
        _SHUTDOWN_API_JOIN_SECONDS (5.0) REGARDLESS of how large the total
        deadline is -- a hung API thread must not be allowed to consume the
        whole budget daemon.shutdown() needs for its own in-flight-run poll."""
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(settings, "DAEMON_SHUTDOWN_TIMEOUT_SECONDS", 100.0):
            self.mod.run_forever(60)

        recorded = _JoinTimeoutRecordingThread.recorded_join_timeouts
        self.assertIn("OrchestratorControlAPI", recorded)
        self.assertLessEqual(recorded["OrchestratorControlAPI"], self.mod._SHUTDOWN_API_JOIN_SECONDS)

    def test_daemon_shutdown_receives_the_remaining_deadline_not_a_small_fixed_value(self):
        """Unlike the two API-thread joins, daemon.shutdown() gets whatever
        remains of the TOTAL deadline (it already budgets its own internal
        timer-join + in-flight-run-poll within whatever timeout it's given
        -- see desktop/daemon_runtime.py's shutdown()) -- so raising
        settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS actually gives the daemon
        more time, rather than being capped at some other small constant."""
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(settings, "DAEMON_SHUTDOWN_TIMEOUT_SECONDS", 100.0):
            self.mod.run_forever(60)

        instance.shutdown.assert_called_once()
        _, kwargs = instance.shutdown.call_args
        # Both joins return instantly against the fake uvicorn server, so
        # daemon.shutdown()'s derived timeout should be very close to the
        # full 100.0s configured -- NOT close to some small hardcoded value.
        self.assertAlmostEqual(kwargs["timeout"], 100.0, delta=1.0)

    def test_total_teardown_time_bounded_by_the_configured_setting(self):
        """End-to-end: even with a hung Control-API-thread join (blocks for
        its full allotted ceiling) AND a slow daemon.shutdown(), the total
        wall-clock time _teardown() takes must stay within
        settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS (plus a small margin for
        Python overhead) -- proving the deadline is a genuine ceiling on the
        whole call, not just documentation."""
        import time as _time

        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()

        def _slow_shutdown(timeout=None):
            _time.sleep(min(timeout or 0, 0.3))

        instance.shutdown.side_effect = _slow_shutdown

        class _SlowJoinThread(_JoinTimeoutRecordingThread):
            def join(self_inner, timeout=None):
                type(self_inner).recorded_join_timeouts[self_inner.name] = timeout
                if self_inner.name == "OrchestratorControlAPI":
                    _time.sleep(min(timeout or 0, 0.3))
                return None

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(self.mod.threading, "Thread", _SlowJoinThread), \
             patch.object(settings, "DAEMON_SHUTDOWN_TIMEOUT_SECONDS", 1.0):
            started = _time.monotonic()
            self.mod.run_forever(60)
            elapsed = _time.monotonic() - started

        # Budget was 1.0s; the slow join (~0.3s, capped by min(5.0, 1.0)=1.0
        # so it actually sleeps 0.3s) plus the slow shutdown (capped at
        # whatever remains) must together stay well within the configured
        # total, not accumulate as 0.3 + 1.0 unbudgeted stages would.
        self.assertLess(elapsed, 1.5)


class TestPilotsAPIHosting(BaseDaemonEntrypointTest):
    """settings.PILOTS_API_ENABLED gates an OPTIONAL second uvicorn service
    (api/pilots_api.py) hosted alongside the always-on Control API. False
    (the default) must reproduce every pre-existing behavior byte-for-byte;
    True must start it, wait for it, tear it down, and record its port."""

    def setUp(self):
        super().setUp()
        _FakeWatcherThread.instances = []
        self._thread_patcher = patch.object(self.mod.threading, "Thread", _FakeWatcherThread)
        self._thread_patcher.start()
        self.addCleanup(self._thread_patcher.stop)
        self._sigmask_patcher = patch.object(self.mod.signal, "pthread_sigmask")
        self._sigmask_patcher.start()
        self.addCleanup(self._sigmask_patcher.stop)

    def test_enabled_by_default_starts_second_server(self):
        from settings import settings
        self._pilots_api_enabled_patcher.stop() # unpatch to test real default
        self.assertTrue(settings.PILOTS_API_ENABLED)  # precondition: real default

        daemon_cls, instance = self._make_mock_daemon_class()
        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file") as mock_write:
            self.mod.run_forever(60)

        self.assertEqual(len(_FakeWatcherThread.pilots_api_instances()), 1)
        self.assertEqual(len(self._fake_api_server_holder["instances"]), 2)
        # call_args_list[0] -- the startup write, not the terminal one.
        _, kwargs = mock_write.call_args_list[0]
        self.assertEqual(kwargs.get("pilots_api_port"), settings.PILOTS_API_PORT)

    def test_enabled_starts_second_server_and_thread_on_configured_port(self):
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()
        with patch.object(settings, "PILOTS_API_ENABLED", True), \
             patch.object(settings, "PILOTS_API_PORT", 8602), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file") as mock_write:
            self.mod.run_forever(60)

            # Assert on the uvicorn.Config mock WHILE the patch is active —
            # it's restored to the real class once this `with` block exits.
            self.assertEqual(self.mod.uvicorn.Config.call_count, 2)
            pilots_config_kwargs = self.mod.uvicorn.Config.call_args_list[1].kwargs
            self.assertEqual(pilots_config_kwargs["host"], "127.0.0.1")
            self.assertEqual(pilots_config_kwargs["port"], 8602)

        pilots_threads = _FakeWatcherThread.pilots_api_instances()
        self.assertEqual(len(pilots_threads), 1)
        self.assertTrue(pilots_threads[0].started)
        self.assertTrue(pilots_threads[0].daemon)

        # Two uvicorn.Server instances: Control API + Pilots API.
        self.assertEqual(len(self._fake_api_server_holder["instances"]), 2)

        # call_args_list[0] -- the startup write, not the terminal one.
        _, kwargs = mock_write.call_args_list[0]
        self.assertEqual(kwargs.get("pilots_api_port"), 8602)
        # Control API port is unaffected by the optional second service.
        self.assertEqual(kwargs.get("port"), settings.ORCHESTRATOR_API_PORT)

    def test_enabled_teardown_stops_pilots_api_server_and_joins_thread(self):
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()
        with patch.object(settings, "PILOTS_API_ENABLED", True), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        control_server, pilots_server = self._fake_api_server_holder["instances"]
        self.assertTrue(control_server.should_exit)
        self.assertTrue(pilots_server.should_exit)
        self.assertTrue(_FakeWatcherThread.pilots_api_instances()[0].started)

    def test_pilots_api_startup_failure_is_swallowed_daemon_still_starts(self):
        """A broken import/construction for the OPTIONAL Pilots API must never
        abort the daemon or the always-on Control API (CONSTRAINT #6)."""
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()

        def _boom(*a, **kw):
            raise RuntimeError("pilots_api import exploded")

        with patch.object(settings, "PILOTS_API_ENABLED", True), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file") as mock_write, \
             patch.dict("sys.modules", {"api.pilots_api": None}):
            # Forcing the deferred `from api.pilots_api import app` to raise:
            # removing the module from sys.modules with a None sentinel makes
            # the import machinery raise ImportError on the next `import`.
            self.mod.run_forever(60)

        instance.start.assert_called_once()  # daemon itself is unaffected
        self.assertEqual(len(_FakeWatcherThread.pilots_api_instances()), 0)
        # call_args_list[0] -- the startup write, not the terminal one.
        _, kwargs = mock_write.call_args_list[0]
        self.assertIsNone(kwargs.get("pilots_api_port"))
        # Control API still got its one server as usual.
        self.assertEqual(len(self._fake_api_server_holder["instances"]), 1)


class TestSettingsRefresherHosting(BaseDaemonEntrypointTest):
    """settings.RUNTIME_FLAGS_REFRESH_ENABLED gates an OPTIONAL background
    thread that periodically calls daemon.maybe_refresh_settings() so a
    settings-store write served by ANOTHER process is picked up here without
    a restart. False (the default) must reproduce every pre-existing
    behavior byte-for-byte -- no thread, zero extra log lines, zero extra
    teardown work."""

    def setUp(self):
        super().setUp()
        _FakeWatcherThread.instances = []
        self._thread_patcher = patch.object(self.mod.threading, "Thread", _FakeWatcherThread)
        self._thread_patcher.start()
        self.addCleanup(self._thread_patcher.stop)
        self._sigmask_patcher = patch.object(self.mod.signal, "pthread_sigmask")
        self._sigmask_patcher.start()
        self.addCleanup(self._sigmask_patcher.stop)

    def test_enabled_by_default_starts_refresher_thread(self):
        from settings import settings
        self.assertTrue(settings.RUNTIME_FLAGS_REFRESH_ENABLED)  # precondition: real default is True

        daemon_cls, instance = self._make_mock_daemon_class()
        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        self.assertEqual(len(_FakeWatcherThread.refresher_instances()), 1)
        # The other three threads (Control API + watcher; Pilots API is
        # separately gated and off here too) are completely unaffected.
        self.assertEqual(len(_FakeWatcherThread.watcher_instances()), 1)

    def test_disabled_spawns_no_refresher_thread(self):
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()
        with patch.object(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", False), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        self.assertEqual(len(_FakeWatcherThread.refresher_instances()), 0)
        self.assertEqual(len(_FakeWatcherThread.watcher_instances()), 1)

    def test_enabled_starts_a_daemon_thread_with_the_expected_name(self):
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()
        with patch.object(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", True), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        refresher_threads = _FakeWatcherThread.refresher_instances()
        self.assertEqual(len(refresher_threads), 1)
        self.assertTrue(refresher_threads[0].started)
        self.assertTrue(refresher_threads[0].daemon)
        # Started strictly after daemon.start() -- the whole point is to
        # refresh settings on an ALREADY-RUNNING daemon.
        instance.start.assert_called_once()

    def test_teardown_stops_the_refresher_first_before_the_api_servers(self):
        """Torn down FIRST, per the module's own _teardown() ordering
        comment -- proven here via a shared call-order list every relevant
        thread's/mock's join or shutdown call appends to. The patch on
        _FakeWatcherThread.join must be installed at the CLASS level BEFORE
        run_forever() is called -- by the time run_forever() returns,
        teardown has already run (it happens in a `finally` block ahead of
        the return), so patching a specific instance's .join() afterward, as
        a first draft of this test tried, is always too late to observe
        anything."""
        from settings import settings

        order: list[str] = []
        daemon_cls, instance = self._make_mock_daemon_class()
        instance.shutdown.side_effect = lambda *a, **kw: order.append("daemon.shutdown")

        def _tracking_join(fake_thread_self, timeout=None):
            order.append(f"{fake_thread_self.name}.join")

        with patch.object(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", True), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(_FakeWatcherThread, "join", _tracking_join):
            self.mod.run_forever(60)

        relevant = [
            o for o in order
            if o in {
                "OrchestratorDaemon-settings-refresher.join",
                "OrchestratorControlAPI.join",
                "daemon.shutdown",
            }
        ]
        self.assertEqual(
            relevant,
            ["OrchestratorDaemon-settings-refresher.join", "OrchestratorControlAPI.join", "daemon.shutdown"],
        )

    def test_refresher_stop_event_is_set_before_the_join(self):
        """The stop event, not just the join call, must actually fire --
        otherwise a real (non-faked) thread would sit out its own join
        timeout every single shutdown instead of waking immediately.

        _FakeWatcherThread.join() is a no-op stub, so it can't prove the
        real Event was set. Instead this reaches into the target closure's
        own free variables (Python exposes them via __closure__/co_freevars)
        to get the ACTUAL threading.Event object _teardown() called .set()
        on, and checks it directly -- no mocking of Event.wait needed, and
        none would help here anyway, since .wait() returns True immediately
        whether the event was already set or genuinely just got set; calling
        it at all proves nothing about WHEN that happened.
        """
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()
        with patch.object(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", True), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)  # teardown already ran by the time this returns

        refresher_thread = _FakeWatcherThread.refresher_instances()[0]
        closure_vars = dict(zip(
            refresher_thread.target.__code__.co_freevars,
            (cell.cell_contents for cell in refresher_thread.target.__closure__),
        ))
        self.assertTrue(closure_vars["_refresher_stop_event"].is_set())

    def test_loop_calls_maybe_refresh_settings_once_per_tick(self):
        """Direct behavioral test of the thread's target closure: each tick
        that is NOT the stop signal calls daemon.maybe_refresh_settings()
        exactly once, and the loop exits the moment wait() reports the stop
        event."""
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()
        with patch.object(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", True), \
             patch.object(settings, "RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS", 5), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        refresher_thread = _FakeWatcherThread.refresher_instances()[0]
        # False, False, True -- two real ticks, then the stop signal.
        with patch.object(threading.Event, "wait", side_effect=[False, False, True]):
            refresher_thread.target()

        self.assertEqual(instance.maybe_refresh_settings.call_count, 2)

    def test_refresh_tick_exception_never_escapes_the_loop(self):
        """maybe_refresh_settings() is documented to never raise
        (CONSTRAINT #6) -- but this loop must not depend on that contract
        holding forever; a bug there must not silently kill the refresher
        thread for the rest of the process's life."""
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()
        instance.maybe_refresh_settings.side_effect = RuntimeError("boom")
        with patch.object(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", True), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"):
            self.mod.run_forever(60)

        refresher_thread = _FakeWatcherThread.refresher_instances()[0]
        with patch.object(threading.Event, "wait", side_effect=[False, True]):
            refresher_thread.target()  # must not raise despite the mock's side_effect

        instance.maybe_refresh_settings.assert_called_once()


class TestDaemonFileWriting(BaseDaemonEntrypointTest):
    """_write_daemon_file() writes valid JSON with the expected keys, using
    a temp directory so it never touches the real repo's output/ directory.
    """

    def test_writes_expected_keys(self, ):
        instance = MagicMock()
        instance.status.return_value = {
            "is_running": False,
            "current_run_id": None,
            "interval_seconds": 30,
            "last_run": None,
            "engines_warm": True,
            "started_at": None,
        }

        with self._tmp_output_dir() as output_dir:
            self.mod._write_daemon_file(instance, output_dir)
            final_path = output_dir / "daemon.json"
            self.assertTrue(final_path.exists())
            payload = json.loads(final_path.read_text(encoding="utf-8"))

        self.assertIn("pid", payload)
        self.assertIn("state", payload)
        self.assertIn("interval_seconds", payload)
        self.assertIn("started_at", payload)
        self.assertEqual(payload["interval_seconds"], 30)

    def test_port_key_present_when_passed(self):
        instance = MagicMock()
        instance.status.return_value = {"is_running": False, "interval_seconds": 30}

        with self._tmp_output_dir() as output_dir:
            self.mod._write_daemon_file(instance, output_dir, port=8601)
            payload = json.loads((output_dir / "daemon.json").read_text(encoding="utf-8"))

        self.assertIn("port", payload)
        self.assertEqual(payload["port"], 8601)

    def test_port_key_is_none_when_omitted(self):
        instance = MagicMock()
        instance.status.return_value = {"is_running": False, "interval_seconds": 30}

        with self._tmp_output_dir() as output_dir:
            self.mod._write_daemon_file(instance, output_dir)
            payload = json.loads((output_dir / "daemon.json").read_text(encoding="utf-8"))

        self.assertIn("port", payload)
        self.assertIsNone(payload["port"])

    def test_creates_output_dir_if_missing(self):
        instance = MagicMock()
        instance.status.return_value = {"is_running": False, "interval_seconds": 0}

        with self._tmp_output_dir() as output_dir:
            nested = output_dir / "nested" / "dir"
            self.assertFalse(nested.exists())
            self.mod._write_daemon_file(instance, nested)
            self.assertTrue((nested / "daemon.json").exists())

    def test_write_failure_is_caught_and_logged_never_propagates(self):
        instance = MagicMock()
        instance.status.return_value = {"is_running": False, "interval_seconds": 0}

        with self._tmp_output_dir() as output_dir:
            with patch.object(Path, "replace", side_effect=OSError("disk full")):
                # Must not raise.
                self.mod._write_daemon_file(instance, output_dir)

    def test_explicit_state_overrides_derived_state(self):
        """state="stopped" must win even when daemon.status() still reports
        is_running=True -- this is exactly the shape at teardown time, since
        daemon.shutdown() has already returned by the time the terminal
        write happens but status() itself is never re-queried."""
        instance = MagicMock()
        instance.status.return_value = {"is_running": True, "interval_seconds": 30}

        with self._tmp_output_dir() as output_dir:
            self.mod._write_daemon_file(instance, output_dir, state="stopped")
            payload = json.loads((output_dir / "daemon.json").read_text(encoding="utf-8"))

        self.assertEqual(payload["state"], "stopped")

    def test_state_still_derived_when_not_passed(self):
        """Omitting state= must reproduce today's derived behavior exactly
        -- the backward-compatibility guarantee the whole kwarg design
        depends on."""
        instance = MagicMock()
        instance.status.return_value = {"is_running": True, "interval_seconds": 30}

        with self._tmp_output_dir() as output_dir:
            self.mod._write_daemon_file(instance, output_dir)
            payload = json.loads((output_dir / "daemon.json").read_text(encoding="utf-8"))

        self.assertEqual(payload["state"], "running")

    def test_started_at_preserved_when_passed_not_re_stamped(self):
        """A caller passing started_at= (the terminal write does) must see
        that EXACT value in the payload -- never datetime.now(), which would
        fabricate a start time at the moment the daemon died (CONSTRAINT #4)."""
        instance = MagicMock()
        instance.status.return_value = {"is_running": False, "interval_seconds": 30}
        real_start = "2026-01-01T00:00:00+00:00"

        with self._tmp_output_dir() as output_dir:
            self.mod._write_daemon_file(instance, output_dir, started_at=real_start)
            payload = json.loads((output_dir / "daemon.json").read_text(encoding="utf-8"))

        self.assertEqual(payload["started_at"], real_start)

    def test_stopped_at_is_none_by_default_and_set_when_passed(self):
        instance = MagicMock()
        instance.status.return_value = {"is_running": False, "interval_seconds": 30}

        with self._tmp_output_dir() as output_dir:
            self.mod._write_daemon_file(instance, output_dir)
            payload = json.loads((output_dir / "daemon.json").read_text(encoding="utf-8"))
        self.assertIsNone(payload["stopped_at"])

        with self._tmp_output_dir() as output_dir2:
            self.mod._write_daemon_file(instance, output_dir2, stopped_at="2026-01-01T01:00:00+00:00")
            payload2 = json.loads((output_dir2 / "daemon.json").read_text(encoding="utf-8"))
        self.assertEqual(payload2["stopped_at"], "2026-01-01T01:00:00+00:00")

    def test_terminal_write_uses_the_same_atomic_rename(self):
        """Pins that the state="stopped" call path reuses the shared
        atomic writer rather than a parallel implementation."""
        instance = MagicMock()
        instance.status.return_value = {"is_running": False, "interval_seconds": 30}

        with self._tmp_output_dir() as output_dir:
            with patch.object(self.mod, "atomic_write_json") as mock_atomic:
                self.mod._write_daemon_file(instance, output_dir, state="stopped")
            mock_atomic.assert_called_once()
            path, payload = mock_atomic.call_args[0]
            self.assertEqual(path, output_dir / "daemon.json")
            self.assertEqual(payload["state"], "stopped")

    def test_write_uses_pid_scoped_temp_name_not_fixed_daemon_tmp(self):
        """Two writers sharing OUTPUT_DIR must never collide on one fixed
        daemon.tmp: the write goes through reporting.atomic_write's
        pid+thread-scoped temp name and leaves no temp file behind."""
        import os
        import reporting.atomic_write as atomic_write

        instance = MagicMock()
        instance.status.return_value = {"is_running": False, "interval_seconds": 30}
        replaced = []
        real_replace = os.replace

        def _spy_replace(src, dst):
            replaced.append((Path(src).name, Path(dst).name))
            return real_replace(src, dst)

        with self._tmp_output_dir() as output_dir:
            with patch.object(atomic_write.os, "replace", side_effect=_spy_replace):
                self.mod._write_daemon_file(instance, output_dir)
            self.assertEqual(len(replaced), 1)
            tmp_name, final_name = replaced[0]
            self.assertEqual(final_name, "daemon.json")
            self.assertIn(f".tmp.{os.getpid()}.", tmp_name)
            self.assertFalse((output_dir / "daemon.tmp").exists())
            self.assertEqual(sorted(p.name for p in output_dir.iterdir()), ["daemon.json"])

    def _tmp_output_dir(self):
        import tempfile

        class _Ctx:
            def __enter__(self_inner):
                self_inner._tmpdir = tempfile.TemporaryDirectory()
                return Path(self_inner._tmpdir.name)

            def __exit__(self_inner, *exc):
                self_inner._tmpdir.cleanup()
                return False

        return _Ctx()


class TestSignalHandling(BaseDaemonEntrypointTest):
    """Covers the SIGTERM/SIGINT hardening, mirroring
    tests/test_app_shell.py's TestSigtermHandling technique exactly: mock
    threading.Thread (capture target), mock signal.sigwait (return
    immediately), mock os._exit (never really terminate the test process).
    """

    def setUp(self):
        super().setUp()
        _FakeWatcherThread.instances = []
        self._thread_patcher = patch.object(self.mod.threading, "Thread", _FakeWatcherThread)
        self._thread_patcher.start()
        self._sigwait_patcher = patch.object(
            self.mod.signal, "sigwait", return_value=signal.SIGTERM
        )
        self._sigwait_patcher.start()
        self.addCleanup(self._thread_patcher.stop)
        self.addCleanup(self._sigwait_patcher.stop)

    def _watcher_target(self):
        watchers = _FakeWatcherThread.watcher_instances()
        self.assertEqual(len(watchers), 1)
        return watchers[0].target

    def test_signals_blocked_before_watcher_thread_started(self):
        daemon_cls, instance = self._make_mock_daemon_class()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(self.mod.signal, "pthread_sigmask") as mock_mask:
            rc = self.mod.run_forever(60)

        self.assertEqual(rc, 0)
        instance_thread = _FakeWatcherThread.watcher_instances()[0]
        self.assertTrue(instance_thread.started)
        self.assertTrue(instance_thread.daemon)
        self.assertIsNotNone(instance_thread.target)
        mock_mask.assert_any_call(
            signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT}
        )

    def test_pthread_sigmask_unblocked_on_clean_exit(self):
        daemon_cls, instance = self._make_mock_daemon_class()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(self.mod.signal, "pthread_sigmask") as mock_mask:
            self.mod.run_forever(60)

        mock_mask.assert_any_call(
            signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT}
        )

    def test_sigterm_arrival_calls_shutdown_exactly_once_and_force_exits(self):
        """Simulates an external `kill <pid>` arriving: invoking the
        captured watcher target directly (as sigwait() returning would)
        must call daemon.shutdown() exactly once (timeout DERIVED from the
        shutdown-budget deadline, not a hardcoded literal -- see
        test_shutdown_called_on_clean_return_path) and then force-exit via
        os._exit.
        """
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()

        # Make the WATCHER thread's join() invoke the watcher target
        # directly, simulating the OS delivering the signal while the main
        # thread is parked. The Control API thread (created earlier, with
        # name="OrchestratorControlAPI") keeps the plain no-op join() from
        # _FakeWatcherThread so its own teardown-time join() doesn't
        # re-trigger this side effect.
        def _join_side_effect(timeout=None):
            self._watcher_target()()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(self.mod.signal, "pthread_sigmask"):

            class _JoinTriggeringThread(_FakeWatcherThread):
                def join(self_inner, timeout=None):
                    if self_inner.name not in _FakeWatcherThread._API_THREAD_NAMES:
                        _join_side_effect()

            with patch.object(self.mod.threading, "Thread", _JoinTriggeringThread):
                with patch.object(self.mod.os, "_exit") as mock_exit:
                    self.mod.run_forever(60)

        instance.shutdown.assert_called_once()
        _, kwargs = instance.shutdown.call_args
        self.assertAlmostEqual(kwargs["timeout"], settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS, delta=1.0)
        mock_exit.assert_called_once_with(0)

    def test_signals_blocked_before_any_thread_or_daemon_start(self):
        """Regression test for a real bug found via live-process verification
        (not caught by any of this file's other mocked tests, since mocks
        can't observe cross-thread signal-mask ordering).

        ``signal.pthread_sigmask()`` sets the CALLING THREAD's mask, not a
        process-wide one. A thread created BEFORE this call (the daemon's
        own optional interval-timer thread, or the Control API's uvicorn
        thread) inherits an UNBLOCKED mask at creation time and stays
        eligible for the kernel's default SIGTERM disposition for its
        entire lifetime -- when a real ``kill -TERM <pid>`` arrives, the
        kernel may deliver it to that thread instead of the sigwait
        watcher, silently killing the whole process with ZERO log output
        and without ever running teardown.

        Confirmed via a real subprocess + a real ``kill -TERM`` + a traced
        ``os._exit()`` wrapper: with ``pthread_sigmask(SIG_BLOCK, ...)``
        called AFTER starting the Control API thread, the traced
        ``os._exit`` was never invoked and no "Received signal" log line
        ever appeared, yet the process still died within ~1s -- proof the
        OS's default disposition killed it directly on the unblocked
        Control API thread, bypassing this module's teardown entirely.
        Moving the ``pthread_sigmask`` call to the top of ``run_forever()``,
        before ``daemon.start()`` and before the Control API thread is
        created, fixed it (re-verified with the same real-process test).

        This test guards that ordering the only way a fully-mocked suite
        can: asserting SIG_BLOCK is called before daemon construction,
        before ``daemon.start()``, and before every ``threading.Thread(...)``
        construction.
        """
        call_order: list[str] = []

        daemon_cls, instance = self._make_mock_daemon_class()

        def _daemon_cls_side_effect(*_a, **_k):
            call_order.append("daemon_constructed")
            return instance

        daemon_cls.side_effect = _daemon_cls_side_effect
        instance.start.side_effect = lambda: call_order.append("daemon_start")

        def _mask_side_effect(how, _mask):
            if how == signal.SIG_BLOCK:
                call_order.append("sig_block")

        class _OrderTrackingThread(_FakeWatcherThread):
            def __init__(self, target=None, daemon=None, name=None, **kw):
                call_order.append(f"thread_created:{name}")
                super().__init__(target=target, daemon=daemon, name=name, **kw)

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             patch.object(self.mod.threading, "Thread", _OrderTrackingThread), \
             patch.object(self.mod.signal, "pthread_sigmask", side_effect=_mask_side_effect):
            self.mod.run_forever(60)

        self.assertIn("sig_block", call_order)
        block_idx = call_order.index("sig_block")
        thread_and_start_events = [
            e for e in call_order
            if e.startswith("thread_created:") or e in ("daemon_constructed", "daemon_start")
        ]
        self.assertTrue(thread_and_start_events, "expected at least one thread/daemon-start event")
        for entry in thread_and_start_events:
            entry_idx = call_order.index(entry)
            self.assertGreater(
                entry_idx, block_idx,
                f"'{entry}' happened before SIG_BLOCK (full order: {call_order}) -- "
                f"a thread created or daemon.start() called before the signal mask "
                f"is blocked inherits an UNBLOCKED mask and can be killed directly "
                f"by SIGTERM's default disposition, bypassing the sigwait watcher "
                f"entirely (this is the exact bug this test guards against).",
            )

    def test_teardown_is_idempotent_across_signal_path_and_normal_finally(self):
        """If the signal watcher's teardown runs (simulated), and control
        then also flows through the normal `finally` teardown afterward
        (os._exit is mocked to a no-op so it doesn't really terminate),
        daemon.shutdown must be called only once -- and the shutdown-budget
        deadline captured by the FIRST _teardown() call must not be
        restarted by the second, no-op-bodied call (see _teardown()'s
        docstring: the deadline is captured inside the _torn_down guard).
        """
        from settings import settings

        daemon_cls, instance = self._make_mock_daemon_class()

        class _JoinTriggeringThread(_FakeWatcherThread):
            def join(self_inner, timeout=None):
                if self_inner.name == "OrchestratorControlAPI":
                    return
                with patch.object(self.mod.os, "_exit"):
                    self._watcher_target()()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file") as mock_write, \
             patch.object(self.mod.signal, "pthread_sigmask"), \
             patch.object(self.mod.threading, "Thread", _JoinTriggeringThread):
            self.mod.run_forever(60)

        instance.shutdown.assert_called_once()
        _, kwargs = instance.shutdown.call_args
        self.assertAlmostEqual(kwargs["timeout"], settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS, delta=1.0)
        # _teardown()'s idempotency guard must also cap the TERMINAL
        # daemon.json write at exactly one call -- both the signal-watcher
        # path and the normal finally path run _teardown(), and only the
        # first invocation may actually do anything.
        terminal_writes = [
            c for c in mock_write.call_args_list if c.kwargs.get("state") == "stopped"
        ]
        self.assertEqual(len(terminal_writes), 1)

    def test_terminal_daemon_file_write_happens_after_daemon_shutdown(self):
        """The terminal daemon.json write must be the LAST thing _teardown()
        does, after daemon.shutdown() has already returned -- so state=
        "stopped" is never contradicted by a still-live daemon."""
        daemon_cls, instance = self._make_mock_daemon_class()
        call_order: list[str] = []
        instance.shutdown.side_effect = lambda timeout=None: call_order.append("daemon.shutdown")

        def _record_write(*_a, **kw):
            if kw.get("state") == "stopped":
                call_order.append("terminal_write")

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file", side_effect=_record_write), \
             patch.object(self.mod.signal, "pthread_sigmask"):
            self.mod.run_forever(60)

        self.assertEqual(call_order, ["daemon.shutdown", "terminal_write"])

    def test_terminal_write_preserves_the_startup_started_at(self):
        """Anti-clobber guard: the terminal write's started_at must be the
        SAME value the startup write used, never re-stamped to "now" at the
        moment the daemon is shutting down (CONSTRAINT #4 -- a fabricated
        start time)."""
        daemon_cls, instance = self._make_mock_daemon_class()

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file") as mock_write, \
             patch.object(self.mod.signal, "pthread_sigmask"):
            self.mod.run_forever(60)

        self.assertEqual(mock_write.call_count, 2)
        startup_started_at = mock_write.call_args_list[0].kwargs.get("started_at")
        terminal_kwargs = mock_write.call_args_list[1].kwargs
        self.assertEqual(terminal_kwargs.get("state"), "stopped")
        self.assertIsNotNone(startup_started_at)
        self.assertEqual(terminal_kwargs.get("started_at"), startup_started_at)
        self.assertIsNotNone(terminal_kwargs.get("stopped_at"))

    def test_terminal_write_failure_never_prevents_shutdown(self):
        """A broken terminal write (disk full, permissions, ...) must never
        block or fail shutdown -- daemon.shutdown() must still have run and
        run_forever() must still return cleanly (CONSTRAINT #6). Two layers
        make this true: _write_daemon_file's OWN internal try/except (which
        this test bypasses, by mocking the whole function to raise) AND
        _teardown()'s belt-and-suspenders try/except around that call site
        (which is what this test actually exercises)."""
        daemon_cls, instance = self._make_mock_daemon_class()

        def _boom(*_a, **kw):
            if kw.get("state") == "stopped":
                raise OSError("disk full")

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file", side_effect=_boom), \
             patch.object(self.mod.signal, "pthread_sigmask"):
            rc = self.mod.run_forever(60)

        self.assertEqual(rc, 0)
        from settings import settings
        instance.shutdown.assert_called_once()
        _, kwargs = instance.shutdown.call_args
        self.assertAlmostEqual(kwargs["timeout"], settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS, delta=1.0)

    def test_control_api_teardown_runs_even_if_terminal_write_raises(self):
        """Real _write_daemon_file (unmocked) never raises even under a
        real underlying I/O failure -- confirming its OWN internal guard
        end-to-end, independent of _teardown()'s belt-and-suspenders one
        exercised by the test above."""
        daemon_cls, instance = self._make_mock_daemon_class()
        import reporting.atomic_write as atomic_write_mod
        from settings import settings as live_settings

        # atomic_write_json renames with os.replace (not Path.replace), so that
        # is what has to fail. Patching Path.replace here used to be a no-op:
        # the "failing" write succeeded and left a real daemon.json behind
        # (docs/known_issues/output_dir_inherited_from_dotenv_parent_2026_11.md).
        # OUTPUT_DIR is pinned to a fresh temp dir as a second layer.
        with tempfile.TemporaryDirectory() as out_dir, \
             patch.object(live_settings, "OUTPUT_DIR", Path(out_dir)), \
             self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod.signal, "pthread_sigmask"), \
             patch.object(atomic_write_mod.os, "replace",
                          side_effect=OSError("disk full")) as failing_replace:
            rc = self.mod.run_forever(60)
            leftovers = sorted(p.name for p in Path(out_dir).iterdir())

        # Both writes (startup and terminal) really reached the failing rename,
        # and nothing was left behind.
        self.assertGreaterEqual(failing_replace.call_count, 2)
        self.assertNotIn("daemon.json", leftovers)
        self.assertEqual(rc, 0)
        from settings import settings
        instance.shutdown.assert_called_once()
        _, kwargs = instance.shutdown.call_args
        self.assertAlmostEqual(kwargs["timeout"], settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS, delta=1.0)

    def test_shut_down_cleanly_log_only_fires_when_daemon_confirms_not_running(self):
        """Regression guard (Copilot review, PR #536): daemon.shutdown() does
        NOT raise when its own timeout elapses with a run still in flight --
        it logs its own WARNING and returns normally. Logging "shut down
        cleanly" unconditionally after that call would contradict that
        warning in the same log and falsely signal a clean exit to anyone
        following docs/RUNBOOK.md's diagnostic. The INFO line must only
        fire when daemon.is_running actually reads False afterward."""
        daemon_cls, instance = self._make_mock_daemon_class()
        instance.is_running = False  # confirms nothing left running

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             self.assertLogs(self.mod.logger, level="INFO") as log_ctx:
            self.mod.run_forever(60)

        joined = "\n".join(log_ctx.output)
        self.assertIn("Orchestrator daemon shut down cleanly.", joined)
        self.assertNotIn("still in flight", joined)

    def test_shutdown_budget_elapsed_with_run_in_flight_logs_a_warning_not_clean_exit(self):
        daemon_cls, instance = self._make_mock_daemon_class()
        instance.is_running = True  # the run genuinely never finished

        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn(), \
             patch.object(self.mod, "_write_daemon_file"), \
             self.assertLogs(self.mod.logger, level="WARNING") as log_ctx:
            self.mod.run_forever(60)

        joined = "\n".join(log_ctx.output)
        self.assertIn("still in flight", joined)
        self.assertNotIn("Orchestrator daemon shut down cleanly.", joined)


class TestStartupOrderAndControlApiFailClosed(BaseDaemonEntrypointTest):
    """2026-11-22 review, round 2: API ports open before daemon.start()
    builds the warm engines, and a Control API that cannot bind makes
    run_forever exit 1 instead of running headless behind a stale daemon.json."""

    def setUp(self):
        super().setUp()
        _FakeWatcherThread.instances = []
        self._sigmask_patcher = patch.object(self.mod.signal, "pthread_sigmask")
        self.mock_mask = self._sigmask_patcher.start()
        self.addCleanup(self._sigmask_patcher.stop)

    def _patch_uvicorn_with(self, server_cls):
        return patch.multiple(
            self.mod.uvicorn, Config=MagicMock(name="uvicorn.Config"), Server=server_cls,
        )

    def _run(self, *, server_cls, thread_cls, daemon_cls):
        with self._patch_daemon_class(daemon_cls), \
             self._patch_uvicorn_with(server_cls), \
             patch.object(self.mod.threading, "Thread", thread_cls), \
             patch.object(self.mod, "_write_daemon_file") as mock_write:
            rc = self.mod.run_forever(60)
        return rc, mock_write

    def test_api_threads_started_before_daemon_start_with_pilots_enabled(self):
        daemon_cls, instance = self._make_mock_daemon_class()
        order = []
        instance.start.side_effect = lambda: order.append("daemon.start")

        class _Server:
            def __init__(self, config):
                self.started = True
                self.should_exit = False

            def run(self):
                return None

        class _Thread(_FakeWatcherThread):
            def start(self_inner):
                order.append(f"thread_start:{self_inner.name}")
                super().start()

        with patch("settings.settings.PILOTS_API_ENABLED", True):
            rc, _ = self._run(server_cls=_Server, thread_cls=_Thread, daemon_cls=daemon_cls)

        self.assertEqual(rc, 0)
        start_idx = order.index("daemon.start")
        self.assertLess(order.index("thread_start:OrchestratorControlAPI"), start_idx, order)
        self.assertLess(order.index("thread_start:PilotsAPI"), start_idx, order)

    def test_control_api_bind_failure_exits_1_without_running_discovery_file(self):
        """uvicorn's Server.run calls sys.exit(1) inside its thread on a bind
        failure: the thread dies and `started` never becomes True."""
        daemon_cls, instance = self._make_mock_daemon_class()

        class _BindFailServer:
            def __init__(self, config):
                self.started = False
                self.should_exit = False

            def run(self):
                return None

        class _DeadApiThread(_FakeWatcherThread):
            def is_alive(self_inner):
                if self_inner.name == "OrchestratorControlAPI":
                    return False
                return super().is_alive()

        with self.assertLogs(self.mod.logger, level="CRITICAL") as logs:
            rc, mock_write = self._run(
                server_cls=_BindFailServer, thread_cls=_DeadApiThread, daemon_cls=daemon_cls,
            )

        self.assertEqual(rc, 1)
        mock_write.assert_not_called()  # neither a "running" nor a terminal record
        instance.shutdown.assert_called_once()  # _teardown ran
        self.mock_mask.assert_any_call(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
        self.assertEqual(_FakeWatcherThread.watcher_instances(), [])
        self.assertEqual(_FakeWatcherThread.refresher_instances(), [])
        self.assertTrue(any("Control API did not start" in line for line in logs.output))

    def _outbox_snapshot(self):
        return {"entries": [{"id": "x"}], "expired": 0, "malformed": 0}

    def test_outbox_replay_thread_starts_after_the_api_is_up(self):
        """br007: leftovers are replayed by a named thread whose target calls
        replay_watch_alert_outbox with the main-thread snapshot, and only once
        the Control API is up (the single-instance guard)."""
        import watch_engine

        daemon_cls, instance = self._make_mock_daemon_class()
        order = []
        instance.start.side_effect = lambda: order.append("daemon.start")
        snap = self._outbox_snapshot()

        class _Server:
            def __init__(self, config):
                self.started = True
                self.should_exit = False

            def run(self):
                return None

        class _Thread(_FakeWatcherThread):
            def start(self_inner):
                order.append(f"thread_start:{self_inner.name}")
                super().start()

        replayed = []
        with patch.object(watch_engine, "load_watch_alert_outbox_snapshot", return_value=snap), \
             patch.object(watch_engine, "replay_watch_alert_outbox",
                          side_effect=lambda **kw: replayed.append(kw)):
            rc, _ = self._run(server_cls=_Server, thread_cls=_Thread, daemon_cls=daemon_cls)

        self.assertEqual(rc, 0)
        threads = [t for t in _FakeWatcherThread.instances if t.name == "WatchAlertOutboxReplay"]
        self.assertEqual(len(threads), 1)
        self.assertTrue(threads[0].started)
        self.assertTrue(threads[0].daemon)
        self.assertLess(order.index("daemon.start"), order.index("thread_start:WatchAlertOutboxReplay"), order)
        self.assertLess(
            order.index("thread_start:OrchestratorControlAPI"),
            order.index("thread_start:WatchAlertOutboxReplay"),
            order,
        )
        threads[0].target()  # what the thread runs
        self.assertEqual(replayed, [{"snapshot": snap}])

    def test_outbox_replay_does_not_start_when_startup_aborts(self):
        import watch_engine

        daemon_cls, _ = self._make_mock_daemon_class()

        class _BindFailServer:
            def __init__(self, config):
                self.started = False
                self.should_exit = False

            def run(self):
                return None

        class _DeadApiThread(_FakeWatcherThread):
            def is_alive(self_inner):
                if self_inner.name == "OrchestratorControlAPI":
                    return False
                return super().is_alive()

        with patch.object(watch_engine, "load_watch_alert_outbox_snapshot") as load, \
             patch.object(watch_engine, "replay_watch_alert_outbox") as replay:
            rc, _ = self._run(server_cls=_BindFailServer, thread_cls=_DeadApiThread, daemon_cls=daemon_cls)

        self.assertEqual(rc, 1)
        load.assert_not_called()  # a second instance never touches the outbox
        replay.assert_not_called()
        self.assertEqual([t for t in _FakeWatcherThread.instances if t.name == "WatchAlertOutboxReplay"], [])

    def test_control_api_still_not_started_at_deadline_exits_1(self):
        daemon_cls, instance = self._make_mock_daemon_class()

        class _NeverStartedServer:
            def __init__(self, config):
                self.started = False
                self.should_exit = False

            def run(self):
                return None

        with patch.object(self.mod, "_API_READY_TIMEOUT_SECONDS", 0.1):
            rc, mock_write = self._run(
                server_cls=_NeverStartedServer, thread_cls=_FakeWatcherThread,
                daemon_cls=daemon_cls,
            )

        self.assertEqual(rc, 1)
        mock_write.assert_not_called()
        instance.shutdown.assert_called_once()

    def test_slow_but_alive_control_api_that_starts_before_the_deadline_passes(self):
        daemon_cls, instance = self._make_mock_daemon_class()
        servers = []

        class _SlowServer:
            def __init__(self, config):
                self.started = False
                self.should_exit = False
                servers.append(self)

            def run(self):
                return None

        real_sleep = self.mod.time.sleep
        sleeps = []

        def _sleep_then_bind(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 3:
                servers[0].started = True
            real_sleep(0)

        with patch.object(self.mod.time, "sleep", side_effect=_sleep_then_bind):
            rc, mock_write = self._run(
                server_cls=_SlowServer, thread_cls=_FakeWatcherThread, daemon_cls=daemon_cls,
            )

        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(sleeps), 3)
        self.assertEqual(mock_write.call_count, 2)  # startup + terminal
        self.assertNotIn("state", mock_write.call_args_list[0][1])

    def test_pilots_api_bind_failure_only_warns(self):
        daemon_cls, instance = self._make_mock_daemon_class()
        servers = []

        class _Server:
            def __init__(self, config):
                # Control API (first) binds; Pilots API (second) does not.
                self.started = not servers
                self.should_exit = False
                servers.append(self)

            def run(self):
                return None

        class _DeadPilotsThread(_FakeWatcherThread):
            def is_alive(self_inner):
                if self_inner.name == "PilotsAPI":
                    return False
                return super().is_alive()

        with patch("settings.settings.PILOTS_API_ENABLED", True), \
             self.assertLogs(self.mod.logger, level="WARNING") as logs:
            rc, mock_write = self._run(
                server_cls=_Server, thread_cls=_DeadPilotsThread, daemon_cls=daemon_cls,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(mock_write.call_count, 2)
        self.assertTrue(any("Pilots API did not report 'started'" in line for line in logs.output))

    def test_daemon_start_failure_exits_1_after_teardown(self):
        daemon_cls, instance = self._make_mock_daemon_class()
        instance.start.side_effect = RuntimeError("engine build failed")

        class _Server:
            def __init__(self, config):
                self.started = True
                self.should_exit = False

            def run(self):
                return None

        with self.assertLogs(self.mod.logger, level="CRITICAL"):
            rc, mock_write = self._run(
                server_cls=_Server, thread_cls=_FakeWatcherThread, daemon_cls=daemon_cls,
            )

        self.assertEqual(rc, 1)
        mock_write.assert_not_called()
        instance.shutdown.assert_called_once()
        self.assertEqual(_FakeWatcherThread.watcher_instances(), [])


class TestArgparse(BaseDaemonEntrypointTest):
    def test_interval_defaults_to_none(self):
        args = self.mod._parse_args([])
        self.assertIsNone(args.interval)

    def test_interval_flag_explicit_value_wins(self):
        args = self.mod._parse_args(["--interval", "120"])
        self.assertEqual(args.interval, 120)

    def test_dry_run_flag_parsed(self):
        args = self.mod._parse_args(["--dry-run"])
        self.assertTrue(args.dry_run)
        self.assertFalse(args.strict)

    def test_strict_flag_parsed(self):
        args = self.mod._parse_args(["--strict"])
        self.assertTrue(args.strict)
        self.assertFalse(args.dry_run)

    def test_defaults_are_false_when_omitted(self):
        args = self.mod._parse_args([])
        self.assertFalse(args.dry_run)
        self.assertFalse(args.strict)


class TestIntervalFallbackToSettings(BaseDaemonEntrypointTest):
    """Mirrors the __main__ block's logic: an explicit --interval always
    wins; an omitted flag falls back to settings.ORCHESTRATOR_INTERVAL_SECONDS.
    This test exercises that fallback expression directly (rather than
    running the __main__ block, which isn't executed under pytest import)
    since that's where the CLI/settings merge logic actually lives.
    """

    def test_explicit_interval_flag_wins_over_settings_default(self):
        args = self.mod._parse_args(["--interval", "15"])
        with patch.object(self.mod, "run_forever") as mock_run_forever:
            mock_settings = MagicMock(ORCHESTRATOR_INTERVAL_SECONDS=999)
            with patch("settings.settings", mock_settings):
                interval = args.interval if args.interval is not None else mock_settings.ORCHESTRATOR_INTERVAL_SECONDS
        self.assertEqual(interval, 15)

    def test_omitted_interval_falls_back_to_settings_value(self):
        args = self.mod._parse_args([])
        mock_settings = MagicMock(ORCHESTRATOR_INTERVAL_SECONDS=42)
        interval = args.interval if args.interval is not None else mock_settings.ORCHESTRATOR_INTERVAL_SECONDS
        self.assertEqual(interval, 42)


class TestPipelineModeThreading(unittest.TestCase):
    """Exercises the real ``OrchestratorDaemon.trigger_run(mode=...)`` path:
    ``mode`` is threaded into ``main_orchestrator._main_body(mode=...)`` and
    recorded on the ``RunRecord``; ``status()`` exposes a most-recent-first
    ``run_history``. The heavy pipeline body is stubbed with an async recorder,
    so no real data fetch / engines run.
    """

    def setUp(self):
        # Every test here drives a real _run_one_cycle to completion, which
        # persists to RunHistoryStore (desktop/run_history_store.py) -- that
        # defaults to the real, git-untracked quant_platform.db when
        # constructed with no db_url. Redirect it onto :memory: for the
        # duration of each test.
        from desktop.run_history_store import RunHistoryStore
        from tests._db_isolation import redirect_class_to_memory_db

        cm = redirect_class_to_memory_db(RunHistoryStore)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

    def _run_and_wait(self, daemon, *, mode_kwarg, recorder_holder):
        import time
        from desktop.daemon_runtime import RunState

        if mode_kwarg is _SENTINEL:
            result = daemon.trigger_run()
        else:
            result = daemon.trigger_run(mode=mode_kwarg)
        run_id = result.run_id
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            rec = daemon.get_run(run_id)
            if rec is not None and rec.state != RunState.RUNNING:
                return run_id, rec
            time.sleep(0.02)
        self.fail("run did not complete within timeout")

    def _make_daemon_with_recorder(self):
        import main_orchestrator
        from desktop.daemon_runtime import OrchestratorDaemon

        recorded = {}

        async def _fake_main_body(dry_run, strict=False, *, engines=None,
                                  data_engine=None, mode="full", force=True):
            recorded["mode"] = mode
            recorded["force"] = force

        daemon = OrchestratorDaemon(interval_seconds=0)
        patcher = patch.object(main_orchestrator, "_main_body", _fake_main_body)
        patcher.start()
        self.addCleanup(patcher.stop)
        return daemon, recorded

    def test_mode_data_threaded_into_main_body_and_run_record(self):
        daemon, recorded = self._make_daemon_with_recorder()
        run_id, rec = self._run_and_wait(daemon, mode_kwarg="data", recorder_holder=recorded)
        self.assertEqual(recorded["mode"], "data")
        self.assertEqual(rec.mode, "data")

    def test_mode_metrics_threaded_through(self):
        daemon, recorded = self._make_daemon_with_recorder()
        run_id, rec = self._run_and_wait(daemon, mode_kwarg="metrics", recorder_holder=recorded)
        self.assertEqual(recorded["mode"], "metrics")
        self.assertEqual(rec.mode, "metrics")

    def test_default_mode_is_full(self):
        daemon, recorded = self._make_daemon_with_recorder()
        run_id, rec = self._run_and_wait(daemon, mode_kwarg=_SENTINEL, recorder_holder=recorded)
        self.assertEqual(recorded["mode"], "full")
        self.assertEqual(rec.mode, "full")

    def test_manual_trigger_forces_refresh(self):
        # Default reason ("manual") must bypass the data-freshness gate so an
        # operator's explicit "Run Pipeline" is never skipped as "still fresh".
        daemon, recorded = self._make_daemon_with_recorder()
        self._run_and_wait(daemon, mode_kwarg=_SENTINEL, recorder_holder=recorded)
        self.assertIs(recorded["force"], True)

    def test_interval_trigger_honors_freshness_gate(self):
        # The automatic interval timer passes force=False so _main_body can
        # skip the pull when DATA_FRESHNESS_TTL_SECONDS says the DB is fresh.
        daemon, recorded = self._make_daemon_with_recorder()
        import time
        from desktop.daemon_runtime import RunState

        result = daemon.trigger_run(reason="interval")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            rec = daemon.get_run(result.run_id)
            if rec is not None and rec.state != RunState.RUNNING:
                break
            time.sleep(0.02)
        self.assertIs(recorded["force"], False)

    def test_status_run_history_most_recent_first_with_mode(self):
        daemon, recorded = self._make_daemon_with_recorder()
        self._run_and_wait(daemon, mode_kwarg="data", recorder_holder=recorded)
        self._run_and_wait(daemon, mode_kwarg="metrics", recorder_holder=recorded)
        history = daemon.status()["run_history"]
        self.assertEqual(len(history), 2)
        # Most-recent-first: the "metrics" run was triggered last.
        self.assertEqual(history[0].mode, "metrics")
        self.assertEqual(history[1].mode, "data")


_SENTINEL = object()


class TestMainBodyStepSelection(unittest.TestCase):
    """Directly proves ``main_orchestrator._main_body_impl`` selects the right
    pipeline steps per ``mode``. The AsyncPipelineRunner is faked to capture the
    step list and no-op its ``run`` (no real data fetch / engines / broker)."""

    def _capture_steps_for_mode(self, mode):
        import asyncio
        import main_orchestrator
        import pipeline.runner

        captured = {}

        class _FakeRunner:
            def __init__(self, steps):
                captured["steps"] = [type(s).__name__ for s in steps]

            async def run(self, ctx, progress):
                return None

        with patch.object(pipeline.runner, "AsyncPipelineRunner", _FakeRunner):
            asyncio.run(
                main_orchestrator._main_body_impl(False, mode=mode, progress=None)
            )
        return captured["steps"]

    def test_data_mode_only_fetch_step(self):
        self.assertEqual(self._capture_steps_for_mode("data"), ["AsyncDataFetchStep"])

    def test_metrics_mode_fetch_plus_pipeline(self):
        self.assertEqual(
            self._capture_steps_for_mode("metrics"),
            ["AsyncDataFetchStep", "RunPipelineStep"],
        )

    def test_full_mode_all_steps(self):
        self.assertEqual(
            self._capture_steps_for_mode("full"),
            [
                "AsyncDataFetchStep",
                # Splits/dividends on the paper ledger, before any paper mark or order.
                "PaperCorporateActionsStep",
                "RunPipelineStep",
                "AdvisoryOverlayStep",
                "AgenticQueueStep",
                "BrokerExecutionStep",
                "RuleShadowStep",
                "StrategyForwardTestStep",
                "ModuleSleeveStep",
                "RuleArmSleeveStep",
                # The paper lab's sleeves, on the separate lab ledger (C1 PR 3).
                "LabSleeveStep",
                # SPY option-chain snapshot and no-cash shadow book (study O1).
                "OptionsShadowStep",
                # The agent paper test (study A1), on the separate agent ledger.
                "AgentPaperStep",
                # Watchlist add/trim from the discovery scan; applies next cycle.
                "DiscoveryWatchlistStep",
                "AdviceLogStep",
                "StateSnapshotStep",
            ],
        )


if __name__ == "__main__":
    unittest.main()
