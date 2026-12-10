"""
tests/test_daemon_runtime.py
=============================
Fully offline unit tests for desktop/daemon_runtime.py -- the signal-agnostic
core run engine that keeps main_orchestrator's heavy engines warm across
cycles. ``main_orchestrator._main_body`` is always monkeypatched here; the
real pipeline is never invoked (far too slow / network-dependent for a unit
test). Signal/process-lifecycle handling lives in a separate module and is
out of scope for these tests.
"""
from __future__ import annotations

import json
import pathlib
import signal
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

import desktop.daemon_runtime as daemon_runtime
import main_orchestrator
from desktop.daemon_runtime import (
    OrchestratorDaemon,
    RunState,
    TriggerOutcome,
)
from desktop.run_history_store import RunHistoryStore
from observability.alerts import reset_dedup_state
from reporting.progress import ProgressState
from settings import settings
from tests._db_isolation import redirect_class_to_memory_db


def _poll_until(predicate, *, timeout: float = 3.0, interval: float = 0.02) -> bool:
    """Poll ``predicate`` until it returns truthy or ``timeout`` elapses.

    Returns the last truthy value (or False on timeout). Bounded -- never an
    unbounded sleep.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return False


class _TestThreadClock:
    """A fake ``time`` module for ``desktop.daemon_runtime``: on the thread
    that created it, ``monotonic()`` only moves when that thread calls
    ``sleep()`` (which returns at once and is recorded); every other thread,
    and every other attribute, gets the real ``time``.

    Lets a test pin how a deadline loop spends its budget without measuring
    wall-clock time, which a loaded machine stretches (nightly 2026-11-28/29:
    docs/known_issues/nightly_platform_and_timing_tests_2026_11.md). Other
    threads (a run thread, leftovers from earlier tests) keep real time, so
    they neither see nor move this clock.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list = []
        self._owner = threading.get_ident()

    def _mine(self) -> bool:
        return threading.get_ident() == self._owner

    def monotonic(self) -> float:
        return self.now if self._mine() else time.monotonic()

    def sleep(self, seconds: float) -> None:
        if not self._mine():
            time.sleep(seconds)
            return
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture(autouse=True)
def _patch_data_engine_construction(monkeypatch):
    """Force the no-live-data branch so start() always builds a
    MockDataEngine and never touches FRED / real DataEngine construction.
    (conftest's autouse ``_force_mock_data_engine_in_tests`` does the same;
    explicit here because every test in this file depends on it.)"""
    monkeypatch.setattr(daemon_runtime.data_engine, "live_data_configured", lambda: False)


@pytest.fixture(autouse=True)
def _patch_engine_context_build(monkeypatch):
    """EngineContext.build() constructs real heavy engines (MacroEngine,
    ForecastingEngine, ...). Replace with a cheap stand-in so tests stay fast
    and offline; the daemon only needs *some* object to mark engines_warm."""
    monkeypatch.setattr(
        main_orchestrator.EngineContext, "build",
        classmethod(lambda cls, *, data_engine=None: cls()),
    )


@pytest.fixture(autouse=True)
def _isolate_run_history_db():
    """_run_one_cycle persists every completed run to RunHistoryStore (see
    desktop/run_history_store.py), which defaults to the real, git-untracked
    quant_platform.db when constructed with no db_url. Every test in this
    file drives a real _run_one_cycle to completion, so without this
    redirect they'd all write test run records into that on-disk file."""
    with redirect_class_to_memory_db(RunHistoryStore):
        yield


@pytest.fixture(autouse=True)
def _no_timer_anchor(monkeypatch):
    """Pin the first interval wait to the full interval (no persisted anchor)
    so these timer tests never depend on a progress.json some other test left
    in the session's shared temp OUTPUT_DIR. The anchor itself is covered in
    tests/test_daemon_timer_anchor_last_run.py."""
    monkeypatch.setattr(daemon_runtime, "read_last_cycle_started_at", lambda *a, **k: None)


def _fast_ok_main_body(monkeypatch):
    async def _fake(*_a, **_k):
        return None
    monkeypatch.setattr(main_orchestrator, "_main_body", _fake)


class TestStartLifecycle:
    def test_start_builds_warm_engines(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            status = d.status()
            assert status["engines_warm"] is True
            assert status["started_at"] is not None
        finally:
            d.shutdown(timeout=2.0)

    def test_start_twice_logs_warning_and_noops(self, monkeypatch, caplog):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            engines_after_first = d._engines
            with caplog.at_level("WARNING", logger="OrchestratorDaemon"):
                d.start()
            assert engines_after_first is d._engines  # not rebuilt
            assert any("twice" in rec.message for rec in caplog.records)
        finally:
            d.shutdown(timeout=2.0)


class TestReplaySpooledWatchAlertsAtStart:
    """br007: watch alerts a stopped daemon had queued but not pushed are replayed
    when the next daemon starts (``watch_engine.replay_spooled_alerts``), unless the
    daemon is on synthetic data, which must send nothing outward."""

    @staticmethod
    def _record_replays(monkeypatch, *, result=0, error=None):
        import watch_engine

        calls: list = []

        def _replay():
            calls.append(1)
            if error is not None:
                raise error
            return result

        monkeypatch.setattr(watch_engine, "replay_spooled_alerts", _replay)
        return calls

    def test_a_real_data_engine_replays_the_spool_once(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(daemon_runtime.data_engine, "is_synthetic_provider", lambda engine: False)
        calls = self._record_replays(monkeypatch, result=3)
        d = OrchestratorDaemon()
        d.start()
        try:
            assert calls == [1]
        finally:
            d.shutdown(timeout=2.0)

    def test_a_synthetic_engine_replays_nothing(self, monkeypatch, caplog):
        _fast_ok_main_body(monkeypatch)
        calls = self._record_replays(monkeypatch)
        d = OrchestratorDaemon()  # the autouse fixtures give it a MockDataEngine
        with caplog.at_level("INFO"):
            d.start()
        try:
            assert calls == []
            assert any("synthetic" in r.getMessage() and "watch alert" in r.getMessage().lower()
                       for r in caplog.records)
        finally:
            d.shutdown(timeout=2.0)

    def test_a_failing_replay_never_fails_start(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(daemon_runtime.data_engine, "is_synthetic_provider", lambda engine: False)
        self._record_replays(monkeypatch, error=RuntimeError("spool unreadable"))
        d = OrchestratorDaemon()
        d.start()
        try:
            assert d.status()["engines_warm"] is True
        finally:
            d.shutdown(timeout=2.0)


class TestTriggerRunHappyPath:
    def test_accepted_then_succeeds(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            result = d.trigger_run(reason="manual")
            assert result.outcome == TriggerOutcome.ACCEPTED
            assert result.run_id

            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed, "run never completed within timeout"

            status = d.status()
            assert status["last_run"] is not None
            assert status["last_run"].state == RunState.SUCCEEDED
            assert status["last_run"].run_id == result.run_id
            assert status["is_running"] is False
        finally:
            d.shutdown(timeout=2.0)


class TestProgressSnapshotStamping:
    """RunRecord.progress -- the plain-dict snapshot of output/progress.json
    taken at cycle completion (see _run_one_cycle). Covers the run_id
    correlation fix: main_orchestrator's internally-constructed
    ProgressReporter has no notion of the daemon's run_id, so progress.json
    on disk always carries "run_id": null -- _run_one_cycle must overwrite
    that with the daemon's own run_id so RunRecord.progress["run_id"] always
    agrees with RunRecord.run_id (the two describe the same cycle)."""

    def test_progress_run_id_overwritten_with_daemon_run_id(self, monkeypatch):
        from datetime import datetime, timezone
        from reporting.progress import ProgressState

        _fast_ok_main_body(monkeypatch)

        # Simulate the real on-disk contract: progress.json's own "run_id" is
        # always None (main_orchestrator never threads one into its internal
        # ProgressReporter) -- this is what read_progress() actually returns
        # in production, not a test artifact.
        fake_state = ProgressState(
            run_id=None,
            state="succeeded",
            stage="execution",
            stage_index=5,
            stage_total=6,
            symbols_done=10,
            symbols_total=10,
            percent=100.0,
            message="succeeded",
            started_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        monkeypatch.setattr(daemon_runtime, "read_progress", lambda: fake_state)

        d = OrchestratorDaemon()
        d.start()
        try:
            result = d.trigger_run(reason="manual")
            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed, "run never completed within timeout"

            record = d.status()["last_run"]
            assert record.progress is not None
            # The fix: RunRecord.progress["run_id"] must agree with the
            # daemon's real run_id, not the (always-null) value on disk.
            assert record.progress["run_id"] == result.run_id == record.run_id
            # Every other field passes through from ProgressState unchanged.
            assert record.progress["percent"] == 100.0
            assert record.progress["stage"] == "execution"
            assert record.progress["symbols_done"] == 10
            assert record.progress["symbols_total"] == 10
        finally:
            d.shutdown(timeout=2.0)

    def test_progress_none_when_unavailable(self, monkeypatch):
        """No progress.json yet (or the read failed) -- read_progress()
        returns None -- RunRecord.progress must be None, never a fabricated
        snapshot (CONSTRAINT #4)."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(daemon_runtime, "read_progress", lambda: None)

        d = OrchestratorDaemon()
        d.start()
        try:
            d.trigger_run(reason="manual")
            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed, "run never completed within timeout"

            record = d.status()["last_run"]
            assert record.progress is None
        finally:
            d.shutdown(timeout=2.0)

    def test_progress_read_failure_degrades_to_none_not_raise(self, monkeypatch):
        """A read_progress() exception must never abort the run or leave the
        record un-built (CONSTRAINT #6) -- the run still completes and
        RunRecord.progress degrades to None."""
        def _boom():
            raise OSError("disk full")

        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(daemon_runtime, "read_progress", _boom)

        d = OrchestratorDaemon()
        d.start()
        try:
            d.trigger_run(reason="manual")
            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed, "run never completed within timeout"

            record = d.status()["last_run"]
            assert record.state == RunState.SUCCEEDED  # unaffected by the read failure
            assert record.progress is None
        finally:
            d.shutdown(timeout=2.0)


class TestSingleFlight:
    def test_second_trigger_while_running_returns_already_running_same_id(self, monkeypatch):
        release_event = threading.Event()
        entered_event = threading.Event()

        async def _blocking(*_a, **_k):
            entered_event.set()
            # Block the async call until the test releases it. Use a thread-
            # friendly wait via asyncio.to_thread so the event loop can still
            # be "running" while the underlying OS thread blocks.
            import asyncio
            await asyncio.to_thread(release_event.wait)

        monkeypatch.setattr(main_orchestrator, "_main_body", _blocking)

        d = OrchestratorDaemon()
        d.start()
        try:
            first = d.trigger_run(reason="manual")
            assert first.outcome == TriggerOutcome.ACCEPTED

            assert entered_event.wait(timeout=3.0), "first run never entered _main_body"
            assert d.is_running is True

            second = d.trigger_run(reason="manual")
            assert second.outcome == TriggerOutcome.ALREADY_RUNNING
            assert second.run_id == first.run_id

            release_event.set()
            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed, "first run never completed after release"

            record = d.get_run(first.run_id)
            assert record is not None
            assert record.state == RunState.SUCCEEDED
        finally:
            release_event.set()
            d.shutdown(timeout=2.0)


class TestGetRunVisibleWhileInFlight:
    """A caller polling get_run(run_id) immediately after trigger_run()
    returns must find the run in RunState.RUNNING, not a false "unknown
    run_id" -- this is the seam the control API's GET /run/{id}/status
    depends on."""

    def test_get_run_returns_running_placeholder_before_completion(self, monkeypatch):
        release_event = threading.Event()
        entered_event = threading.Event()

        async def _blocking(*_a, **_k):
            entered_event.set()
            import asyncio
            await asyncio.to_thread(release_event.wait)

        monkeypatch.setattr(main_orchestrator, "_main_body", _blocking)

        d = OrchestratorDaemon()
        d.start()
        try:
            result = d.trigger_run(reason="manual")
            assert entered_event.wait(timeout=3.0), "run never entered _main_body"

            record = d.get_run(result.run_id)
            assert record is not None, "get_run() must find an in-flight run, not just a finished one"
            assert record.state == RunState.RUNNING
            assert record.finished_at is None
            assert record.duration_seconds is None

            release_event.set()
            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed

            final_record = d.get_run(result.run_id)
            assert final_record.state == RunState.SUCCEEDED
            assert final_record.finished_at is not None
        finally:
            release_event.set()
            d.shutdown(timeout=2.0)


class TestFatalErrorSurvival:
    def test_pipeline_fatal_error_marks_failed_and_daemon_survives(self, monkeypatch):
        """The core promise of this redesign: a PipelineFatalError from one
        cycle must never leave the daemon stuck 'running' or otherwise dead
        -- a subsequent trigger_run() must succeed normally."""
        async def _boom(*_a, **_k):
            raise main_orchestrator.PipelineFatalError("simulated fatal pipeline failure")

        monkeypatch.setattr(main_orchestrator, "_main_body", _boom)

        d = OrchestratorDaemon()
        d.start()
        try:
            result = d.trigger_run(reason="manual")
            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed, "daemon appears stuck 'running' after a PipelineFatalError -- it must survive"

            record = d.get_run(result.run_id)
            assert record is not None
            assert record.state == RunState.FAILED
            assert "simulated fatal pipeline failure" in record.error

            # The daemon must still be usable afterwards.
            _fast_ok_main_body(monkeypatch)
            second = d.trigger_run(reason="manual")
            assert second.outcome == TriggerOutcome.ACCEPTED
            completed2 = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed2, "daemon did not survive a PipelineFatalError -- second run never completed"
            second_record = d.get_run(second.run_id)
            assert second_record.state == RunState.SUCCEEDED
        finally:
            d.shutdown(timeout=2.0)

    def test_unexpected_exception_marks_failed_and_daemon_survives(self, monkeypatch):
        """Same guarantee, but for an arbitrary unexpected bug (not
        PipelineFatalError) -- belt-and-suspenders path."""
        async def _boom(*_a, **_k):
            raise ValueError("totally unexpected bug")

        monkeypatch.setattr(main_orchestrator, "_main_body", _boom)

        d = OrchestratorDaemon()
        d.start()
        try:
            result = d.trigger_run(reason="manual")
            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed, "daemon appears stuck 'running' after an unexpected exception -- it must survive"

            record = d.get_run(result.run_id)
            assert record is not None
            assert record.state == RunState.FAILED
            assert "totally unexpected bug" in record.error

            _fast_ok_main_body(monkeypatch)
            second = d.trigger_run(reason="manual")
            assert second.outcome == TriggerOutcome.ACCEPTED
            completed2 = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed2, "daemon did not survive an unexpected exception -- second run never completed"
            second_record = d.get_run(second.run_id)
            assert second_record.state == RunState.SUCCEEDED
        finally:
            d.shutdown(timeout=2.0)


class TestBoundedRunHistory:
    def test_history_evicts_oldest(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon(run_history_size=3)
        d.start()
        try:
            run_ids = []
            for _ in range(5):
                result = d.trigger_run(reason="manual")
                run_ids.append(result.run_id)
                completed = _poll_until(lambda: not d.is_running, timeout=3.0)
                assert completed, "run never completed within timeout"

            # Oldest two evicted, most recent three retained.
            for evicted_id in run_ids[:2]:
                assert d.get_run(evicted_id) is None
            for kept_id in run_ids[2:]:
                record = d.get_run(kept_id)
                assert record is not None
                assert record.state == RunState.SUCCEEDED
        finally:
            d.shutdown(timeout=2.0)


class TestRunHistoryPersistence:
    """_run_one_cycle persists every completed run to the durable
    pipeline_runs DB table (desktop/run_history_store.py) on top of the
    in-memory ring -- see the docstring on that call site."""

    def test_completed_run_is_persisted(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        recorded = []
        monkeypatch.setattr(
            RunHistoryStore, "record_run",
            lambda self, record: recorded.append(record),
        )
        d = OrchestratorDaemon()
        d.start()
        try:
            result = d.trigger_run(reason="manual")
            completed = _poll_until(lambda: not d.is_running, timeout=3.0)
            assert completed, "run never completed within timeout"

            # The DB write now happens just AFTER the run slot is freed.
            assert _poll_until(lambda: len(recorded) == 1, timeout=3.0)
            assert recorded[0].run_id == result.run_id
            assert recorded[0].state == RunState.SUCCEEDED
        finally:
            d.shutdown(timeout=2.0)

    def test_persistence_failure_does_not_crash_daemon(self, monkeypatch, caplog):
        """A DB hiccup in RunHistoryStore must never affect the run's own
        SUCCEEDED/FAILED verdict -- only the durable table lags."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(
            RunHistoryStore, "record_run",
            lambda self, record: (_ for _ in ()).throw(RuntimeError("db is down")),
        )
        d = OrchestratorDaemon()
        d.start()
        try:
            with caplog.at_level("WARNING"):
                result = d.trigger_run(reason="manual")
                completed = _poll_until(lambda: not d.is_running, timeout=3.0)
                assert completed, "run never completed within timeout"
                # The DB write happens just AFTER the run slot is freed.
                assert _poll_until(
                    lambda: "failed to persist run history" in caplog.text, timeout=3.0,
                )

            record = d.get_run(result.run_id)
            assert record is not None
            assert record.state == RunState.SUCCEEDED
            assert "failed to persist run history" in caplog.text
        finally:
            d.shutdown(timeout=2.0)


class TestGetRunUnknown:
    def test_returns_none_for_unknown_id(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            assert d.get_run("does-not-exist") is None
        finally:
            d.shutdown(timeout=2.0)


class TestTimerThread:
    def test_interval_skips_run_when_outside_extended_hours_with_gate_on(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr("desktop.daemon_runtime.is_automatic_run_gated", lambda now_utc, extended_hours_only: True)
        d = OrchestratorDaemon(interval_seconds=1)
        d.start()
        try:
            time.sleep(1.5)
            assert not any(
                d.get_run(rid) is not None and d.get_run(rid).reason == "interval"
                for rid in list(d._run_order)
            )
        finally:
            d.shutdown(timeout=2.0)

    def test_interval_triggers_run_when_outside_extended_hours_with_gate_off(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr("desktop.daemon_runtime.is_automatic_run_gated", lambda now_utc, extended_hours_only: False)
        d = OrchestratorDaemon(interval_seconds=1)
        d.start()
        try:
            saw_interval_run = _poll_until(
                lambda: any(
                    d.get_run(rid) is not None and d.get_run(rid).reason == "interval"
                    for rid in list(d._run_order)
                ),
                timeout=3.0,
            )
            assert saw_interval_run, "no interval-triggered run completed within timeout"
        finally:
            d.shutdown(timeout=2.0)

    def test_interval_triggers_run_when_inside_extended_hours(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr("desktop.daemon_runtime.is_automatic_run_gated", lambda now_utc, extended_hours_only: False)
        d = OrchestratorDaemon(interval_seconds=1)
        d.start()
        try:
            saw_interval_run = _poll_until(
                lambda: any(
                    d.get_run(rid) is not None and d.get_run(rid).reason == "interval"
                    for rid in list(d._run_order)
                ),
                timeout=3.0,
            )
            assert saw_interval_run, "no interval-triggered run completed within timeout"
        finally:
            d.shutdown(timeout=2.0)

    def test_interval_triggers_runs_and_stops_on_shutdown(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        # Pin the market-hours gate open: ORCHESTRATOR_EXTENDED_HOURS_ONLY
        # defaults True, and without this the test's real firing depends on
        # actual wall-clock ET time -- it would spuriously fail whenever run
        # outside the 4am-8pm ET weekday window (e.g. a late-night/weekend CI
        # run), with no code defect present. See the gate-specific tests
        # above for coverage of the gate's own on/off/inside/outside behavior.
        monkeypatch.setattr("desktop.daemon_runtime.is_automatic_run_gated", lambda now_utc, extended_hours_only: False)
        d = OrchestratorDaemon(interval_seconds=1)
        d.start()
        try:
            saw_interval_run = _poll_until(
                lambda: any(
                    d.get_run(rid) is not None and d.get_run(rid).reason == "interval"
                    for rid in list(d._run_order)
                ),
                timeout=3.0,
            )
            assert saw_interval_run, "no interval-triggered run completed within timeout"
        finally:
            d.shutdown(timeout=2.0)

        # After shutdown, no new runs should appear.
        history_size_after_shutdown = len(d._run_order)
        time.sleep(1.5)
        assert len(d._run_order) == history_size_after_shutdown, (
            "timer thread kept triggering runs after shutdown()"
        )

    def test_timer_loop_never_calls_maybe_refresh_settings_when_flag_disabled(self, monkeypatch):
        """Regression guard: _timer_loop()'s maybe_refresh_settings() calls
        must be gated on settings.RUNTIME_FLAGS_REFRESH_ENABLED -- the SAME
        flag desktop/orchestrator_daemon.py's standalone refresher thread is
        gated on before it is even spawned. An earlier version called
        maybe_refresh_settings() unconditionally from this loop, so setting
        the flag to False (an operator explicitly opting OUT of
        cross-process settings hot-reload) did not actually disable it for
        the timer-loop path -- it kept polling/applying
        output/runtime_flags.json regardless."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(
            "desktop.daemon_runtime.is_automatic_run_gated",
            lambda now_utc, extended_hours_only: False,
        )
        from settings import settings
        monkeypatch.setattr(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", False)

        d = OrchestratorDaemon(interval_seconds=1)
        with mock.patch.object(d, "maybe_refresh_settings") as spy:
            d.start()
            try:
                _poll_until(
                    lambda: any(
                        d.get_run(rid) is not None and d.get_run(rid).reason == "interval"
                        for rid in list(d._run_order)
                    ),
                    timeout=3.0,
                )
            finally:
                d.shutdown(timeout=2.0)
        spy.assert_not_called()

    def test_timer_loop_calls_maybe_refresh_settings_when_flag_enabled(self, monkeypatch):
        """Positive counterpart of the guard above -- when the flag IS on,
        the timer loop must still call through on every wake, matching this
        PR's actual intent (hot-reload without a restart)."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(
            "desktop.daemon_runtime.is_automatic_run_gated",
            lambda now_utc, extended_hours_only: False,
        )
        from settings import settings
        monkeypatch.setattr(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", True)

        d = OrchestratorDaemon(interval_seconds=1)
        with mock.patch.object(d, "maybe_refresh_settings") as spy:
            d.start()
            try:
                saw_call = _poll_until(lambda: spy.call_count > 0, timeout=3.0)
            finally:
                d.shutdown(timeout=2.0)
        assert saw_call, "maybe_refresh_settings() was never called with the flag enabled"


class TestShutdownWaitsForInFlightRun:
    def test_shutdown_waits_rather_than_killing(self, monkeypatch):
        async def _slow_ok(*_a, **_k):
            import asyncio
            await asyncio.sleep(0.3)

        monkeypatch.setattr(main_orchestrator, "_main_body", _slow_ok)

        d = OrchestratorDaemon()
        d.start()

        result = d.trigger_run(reason="manual")
        assert result.outcome == TriggerOutcome.ACCEPTED

        d.shutdown(timeout=2.0)

        # shutdown() must not return until the in-flight run is done.
        record = d.get_run(result.run_id)
        assert record is not None
        assert record.state == RunState.SUCCEEDED
        assert d.is_running is False

    def test_shutdown_poll_loop_does_not_overshoot_a_small_timeout(self, monkeypatch):
        """Regression guard (Copilot review, PR #536): the in-flight-run poll
        loop used to sleep a FIXED 0.1s per iteration regardless of how much
        of `timeout` actually remained -- so a small timeout (e.g. 0.01s)
        could overshoot by up to 10x while still correctly reporting the run
        as in-flight. Each sleep slice must be clamped to what's left on the
        deadline.

        Measured on a fake clock, not the wall clock: the 2026-11-28/29
        nightlies took ~0.20s here because the OS woke the 0.01s sleep late
        (docs/known_issues/nightly_platform_and_timing_tests_2026_11.md),
        which says nothing about the slices shutdown() asks for. The fake
        clock records each requested sleep, so the pre-fix flat 0.1s slice
        fails this test on any machine, loaded or not.
        """
        release = threading.Event()

        async def _held_until_released(*_a, **_k):
            import asyncio
            # In flight for the whole shutdown() call, however slow the
            # machine is; released (and joined) at the end of the test.
            while not release.is_set():
                await asyncio.sleep(0.01)

        monkeypatch.setattr(main_orchestrator, "_main_body", _held_until_released)

        d = OrchestratorDaemon()
        d.start()
        result = d.trigger_run(reason="manual")
        assert result.outcome == TriggerOutcome.ACCEPTED
        try:
            clock = _TestThreadClock()
            with monkeypatch.context() as m:
                m.setattr(daemon_runtime, "time", clock)
                started = clock.monotonic()
                d.shutdown(timeout=0.01)
                elapsed = clock.monotonic() - started

            assert d.is_running is True  # the held run hasn't finished
            assert clock.sleeps, "the poll loop never slept while a run was in flight"
            # No slice may be longer than the budget, and together they stay
            # inside it (the pre-fix loop asked for one 0.1s slice here).
            assert max(clock.sleeps) <= 0.01 + 1e-12
            assert elapsed == pytest.approx(0.01, abs=1e-9)
        finally:
            release.set()
            assert _poll_until(lambda: not d.is_running, timeout=10.0)


class TestShutdownTimerJoinBudget:
    """Regression tests for the 2026-07 shutdown-budget fix: the timer
    -thread join must be BUDGETED WITHIN shutdown()'s own `timeout`, not a
    flat extra 5.0s tacked on top. Before the fix, shutdown(timeout=T) could
    actually take up to T+5.0s -- the exact "emergent, unreconciled sum"
    defect settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS's single-published
    -budget design exists to eliminate."""

    def test_join_timeout_is_bounded_by_the_passed_timeout(self):
        d = OrchestratorDaemon()
        d.start()  # interval_seconds=0 (default) -> no real timer thread created

        recorded = {}

        class _FakeThread:
            def join(self, timeout=None):
                recorded["timeout"] = timeout

        with d._lock:
            d._timer_thread = _FakeThread()

        d.shutdown(timeout=2.0)

        assert recorded.get("timeout") is not None
        assert recorded["timeout"] <= 2.0

    def test_shutdown_returns_within_the_passed_timeout_even_with_a_slow_join(self):
        """A timer thread whose join() blocks for its full allotted slice
        must not make the OVERALL shutdown() call exceed `timeout`."""
        d = OrchestratorDaemon()
        d.start()

        class _SlowJoinThread:
            def join(self, timeout=None):
                time.sleep(timeout or 0)

        with d._lock:
            d._timer_thread = _SlowJoinThread()

        started = time.monotonic()
        d.shutdown(timeout=1.0)
        elapsed = time.monotonic() - started

        # Generous margin over the 1.0s budget -- this is a regression guard
        # against an ADDITIONAL flat 5.0s, not a tight timing assertion.
        assert elapsed <= 2.0


# =============================================================================
# Live interval setter (Piece 2)
# =============================================================================


class TestSetIntervalStateMutation:
    def test_state_and_wake_event_updated_without_wall_clock(self, monkeypatch):
        """set_interval() updates _interval_seconds and signals _wake_event
        synchronously -- proven without any wall-clock wait, by pre-seeding a
        dummy (never-started) _timer_thread so set_interval() sees a thread
        already "exists" and doesn't spawn a real one that would immediately
        race-consume the event via its own clear()."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d._timer_thread = threading.Thread(target=lambda: None)  # pre-seeded stand-in

        d.set_interval(300)

        assert d._interval_seconds == 300
        assert d._wake_event.is_set()
        assert d.status()["interval_seconds"] == 300


class TestSetIntervalValidation:
    @pytest.mark.parametrize("bad_value", [-1, 1, 59, 86401])
    def test_invalid_values_raise_and_do_not_mutate_state(self, bad_value):
        d = OrchestratorDaemon(interval_seconds=42)
        with pytest.raises(ValueError):
            d.set_interval(bad_value)
        assert d._interval_seconds == 42  # unchanged -- rejected before mutation
        assert d._timer_thread is None  # no thread spun up for a rejected value

    @pytest.mark.parametrize("good_value", [0, 60, 86400])
    def test_boundary_values_are_accepted(self, monkeypatch, good_value):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        try:
            d.set_interval(good_value)
            assert d._interval_seconds == good_value
        finally:
            d.shutdown(timeout=2.0)


class TestSetIntervalCreatesThreadWhenNoneExists:
    def test_zero_to_nonzero_creates_the_thread(self, monkeypatch):
        """start() only creates the timer thread when interval_seconds > 0
        at startup -- a daemon started at the default (0, on-demand only)
        has no thread. set_interval() must create one on demand so a later
        cadence change actually has something to signal."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()  # interval_seconds=0 by default
        d.start()
        try:
            assert d._timer_thread is None

            d.set_interval(60)

            assert d._timer_thread is not None
            assert d._timer_thread.is_alive()
            assert d.status()["interval_seconds"] == 60
        finally:
            d.shutdown(timeout=2.0)


class TestNoSpinAtIntervalZero:
    def test_transitioning_to_zero_parks_instead_of_spinning(self, monkeypatch):
        """The bug this design exists to prevent: the OLD timer loop used
        ``self._stop_event.wait(self._interval_seconds)``, which for
        interval_seconds == 0 becomes Event.wait(0) -- returning almost
        instantly and busy-looping trigger_run() thousands of times a
        second. Starting a daemon AT interval=0 never hit this (start() does
        not create a thread for interval_seconds <= 0), but transitioning a
        LIVE thread from a positive interval down to 0 via set_interval()
        does exercise the exact code path that must now park instead."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon(interval_seconds=60)
        d.start()
        try:
            assert d._timer_thread is not None

            d.set_interval(0)
            time.sleep(0.3)  # bounded window -- see module docstring re: :391-413

            interval_runs = [
                rid for rid in list(d._run_order)
                if (rec := d.get_run(rid)) is not None and rec.reason == "interval"
            ]
            assert len(interval_runs) == 0, (
                f"expected zero interval-triggered runs while parked at "
                f"interval=0, got {len(interval_runs)} -- the timer loop is "
                f"spinning instead of parking"
            )
        finally:
            d.shutdown(timeout=2.0)


class TestTimerLoopRaceOrdering:
    """Pins the clear-BEFORE-read ordering _timer_loop's comment depends on,
    deterministically -- via the same Event-handshake pattern as
    TestSingleFlight, not a sleep-and-hope race."""

    def test_set_interval_during_clear_to_read_window_is_observed(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)

        entered_clear = threading.Event()
        release_clear = threading.Event()
        observed_timeouts: list = []

        d = OrchestratorDaemon(interval_seconds=100_000)  # effectively "never fires"
        original_clear = d._wake_event.clear
        original_wait = d._wake_event.wait
        call_count = {"clear": 0}
        # clear() is called 3 times before the window we want to land in:
        # (1) start()'s own defensive clear, on the MAIN/test thread, before
        #     the timer thread even exists; (2) the timer thread's first
        #     loop iteration, right before its first (real, long) wait();
        #     (3) the timer thread's SECOND iteration -- reached only after
        #     we wake iteration 1's wait() below -- which is the exact
        #     "clear() has run, read hasn't yet" window the ordering
        #     invariant is about.
        INTERCEPT_AT = 3

        def _clear_wrapper():
            call_count["clear"] += 1
            original_clear()
            if call_count["clear"] == INTERCEPT_AT:
                entered_clear.set()
                assert release_clear.wait(timeout=3.0), "test never released clear()"

        def _wait_wrapper(timeout=None):
            observed_timeouts.append(timeout)
            return original_wait(timeout)

        monkeypatch.setattr(d._wake_event, "clear", _clear_wrapper)
        monkeypatch.setattr(d._wake_event, "wait", _wait_wrapper)

        d.start()
        try:
            # Let iteration 1 reach its (real) first wait(timeout=100_000)
            # call, then wake it directly so the loop proceeds to
            # iteration 2's clear() call -- call #3, where we've arranged
            # to intercept.
            reached_first_wait = _poll_until(lambda: len(observed_timeouts) >= 1, timeout=3.0)
            assert reached_first_wait, "timer loop never reached its first wait() call"
            d._wake_event.set()

            assert entered_clear.wait(timeout=3.0), (
                "timer loop never reached the targeted (second-iteration) clear() call"
            )

            # Fire set_interval() from here -- exactly between the loop's
            # clear() and its read of self._interval_seconds.
            d.set_interval(300)
            release_clear.set()

            # The loop must read interval=300 (not the stale 100_000), see
            # wake_event already set (by set_interval), and take one
            # harmless spurious pass before parking again on the NEW value.
            saw_second_wait = _poll_until(lambda: len(observed_timeouts) >= 2, timeout=3.0)
            assert saw_second_wait, "timer loop never reached its second wait() call"
            # pytest.approx: waits are measured from the timer's last tick
            # (_next_interval_wait), so a few ms have already elapsed.
            assert observed_timeouts[1] == pytest.approx(300, abs=1), (
                f"expected the loop's second wait() to use the NEW interval "
                f"(300), got {observed_timeouts[1]} -- it read a stale "
                f"value, proving clear() ran AFTER the interval read "
                f"instead of before it"
            )
        finally:
            d.shutdown(timeout=2.0)


class TestShutdownWhileParked:
    def test_shutdown_exits_promptly_from_parked_state(self, monkeypatch):
        """A PARKED loop (interval <= 0) blocks on a BOUNDED
        ``wake_event.wait(timeout=_PARKED_TIMER_POLL_SECONDS)`` -- see that
        constant's own module docstring for why the park is bounded rather
        than indefinite (2026-09: self-gated periodic checks at the top of
        the loop, ``maybe_dispatch_weekly_digest`` included, need a periodic
        chance to run even while parked -- an unbounded wait meant they got
        at most one chance, on the loop's first iteration, ever). Only
        ``_wake_event``, not ``_stop_event``, can wake a parked loop early.
        shutdown() must still set both immediately, or this test would wait
        out the full bounded timeout (or hang until its own internal
        deadline/poll loop gives up, if the bound regressed to indefinite
        again) before returning."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()  # interval_seconds=0, WEEKLY_DIGEST_ENABLED defaults False -> no thread yet

        wait_calls: list = []
        original_wait = d._wake_event.wait

        def _wait_wrapper(timeout=None):
            wait_calls.append(timeout)
            return original_wait(timeout)

        monkeypatch.setattr(d._wake_event, "wait", _wait_wrapper)

        d.set_interval(0)  # creates + starts the thread; it will park

        reached_park = _poll_until(lambda: len(wait_calls) >= 1, timeout=2.0)
        assert reached_park, "timer thread never reached its parked wait() call"
        assert all(c == daemon_runtime._PARKED_TIMER_POLL_SECONDS for c in wait_calls), (
            "a parked (interval<=0) loop must call wake_event.wait() with "
            "the bounded _PARKED_TIMER_POLL_SECONDS timeout -- never an "
            "indefinite wait (that would starve self-gated periodic checks "
            "like maybe_dispatch_weekly_digest of any chance to run again)"
        )

        start = time.monotonic()
        d.shutdown(timeout=2.0)
        elapsed = time.monotonic() - start

        assert elapsed < 1.5, (
            f"shutdown() took {elapsed:.2f}s to return a PARKED timer thread -- "
            f"shutdown() must set _wake_event (not just _stop_event) so a "
            f"parked wake_event.wait() actually wakes immediately, rather "
            f"than waiting out its bounded poll timeout"
        )


@pytest.mark.skipif(
    not hasattr(signal, "pthread_sigmask"), reason="pthread_sigmask is POSIX-only"
)
class TestTimerThreadSignalMaskInheritance:
    """desktop/orchestrator_daemon.py blocks SIGTERM/SIGINT on the main
    thread via signal.pthread_sigmask(SIG_BLOCK, ...) BEFORE any thread is
    created, specifically so every thread spawned afterward inherits the
    blocked mask (POSIX: a new thread inherits the CALLING thread's mask at
    the moment it is created, not the process's mask). A timer thread
    created LATE by set_interval() -- e.g. from a live uvicorn
    request-handler thread, long after startup -- must inherit that mask
    too, transitively, through whichever thread happens to call
    set_interval(). This test proves that inheritance actually holds for a
    thread created well after daemon startup, not just for one created at
    daemon.start() time (see tests/test_orchestrator_daemon.py's
    TestSignalHandling for the *ordering* half of this property; neither
    test alone covers both halves)."""

    def test_thread_created_by_set_interval_inherits_blocked_sigterm(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        prior_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            d = OrchestratorDaemon()
            d.start()  # interval_seconds=0 -> no thread yet
            try:
                assert d._timer_thread is None

                observed_mask: dict = {}
                captured = threading.Event()
                original_timer_loop = d._timer_loop

                def _instrumented_timer_loop():
                    observed_mask["mask"] = signal.pthread_sigmask(signal.SIG_BLOCK, set())
                    captured.set()
                    original_timer_loop()

                monkeypatch.setattr(d, "_timer_loop", _instrumented_timer_loop)

                # Simulates a request-handler thread calling set_interval()
                # well after the process-startup SIGTERM block -- the mask
                # is already blocked on THIS (the calling/test) thread, so
                # the new timer thread it spawns must inherit it.
                d.set_interval(60)

                assert captured.wait(timeout=3.0), "timer thread never started"
                assert signal.SIGTERM in observed_mask["mask"], (
                    "timer thread created by set_interval() did not inherit "
                    "the SIGTERM-blocked mask from the thread that created "
                    "it -- this is the property desktop/orchestrator_daemon.py's "
                    "startup ordering depends on"
                )
            finally:
                d.shutdown(timeout=2.0)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, prior_mask)


def _write_store(tmp_path, flags: dict, *, version: int = 1):
    """A runtime_flags.json-shaped fixture file, matching the real
    {"version": 1, "flags": {KEY: {"value": ..., "updated_at": ...,
    "updated_by": ...}}} shape runtime_flags.load_store() expects. Each
    value in `flags` here is the RAW value; this wraps it in the envelope."""
    store = tmp_path / "runtime_flags.json"
    store.write_text(
        json.dumps({
            "version": version,
            "flags": {
                k: {"value": v, "updated_at": "2026-01-01T00:00:00+00:00", "updated_by": "test"}
                for k, v in flags.items()
            },
        }),
        encoding="utf-8",
    )
    return store


@pytest.fixture(autouse=True)
def _no_env_pins(monkeypatch):
    """Env-pinning is a per-moment fact about the real shell environment
    (see runtime_flags.real_environment_keys()) -- pin it empty so whether a
    field counts as pinned in these tests depends only on what each test
    itself sets up, never on the CI/developer machine's ambient environment.
    Same rationale as tests/test_runtime_flags.py's own no_dotenv-style
    fixtures."""
    monkeypatch.setattr(daemon_runtime.runtime_flags, "real_environment_keys", lambda: frozenset())
    # maybe_refresh_settings() really applies the test stores' values to the
    # process-wide settings singleton. Snapshot every key those stores set so
    # monkeypatch restores it at teardown; without this, KELLY_FRACTION=0.6
    # leaked into later tests on the same xdist worker
    # (test_kelly_no_history.py::test_kelly_enabled_once_history_sufficient).
    from settings import settings as _settings
    for key in ("KELLY_FRACTION", "KELLY_CAP", "ORCHESTRATOR_INTERVAL_SECONDS"):
        monkeypatch.setattr(_settings, key, getattr(_settings, key))


class TestMaybeRefreshSettingsDeferral:
    def test_returns_none_and_does_nothing_while_a_run_is_in_flight(self, monkeypatch, tmp_path):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            store = _write_store(tmp_path, {"KELLY_FRACTION": 0.6})
            with mock.patch.object(
                OrchestratorDaemon, "is_running", new_callable=mock.PropertyMock, return_value=True
            ):
                with mock.patch.object(daemon_runtime.runtime_flags, "apply_overrides") as spy:
                    result = d.maybe_refresh_settings(path=store)
            assert result is None
            spy.assert_not_called()
        finally:
            d.shutdown(timeout=2.0)


class TestMaybeRefreshSettingsNoStore:
    def test_no_file_is_a_quiet_noop(self, monkeypatch, tmp_path):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            missing = tmp_path / "does-not-exist.json"
            assert d.maybe_refresh_settings(path=missing) is None
            # And it remembers having checked -- a second call against the
            # same still-missing path is ALSO a fast no-op (covered by
            # TestMaybeRefreshSettingsChangeDetection below more directly,
            # but worth a light touch here too).
            with mock.patch.object(daemon_runtime.runtime_flags, "apply_overrides") as spy:
                assert d.maybe_refresh_settings(path=missing) is None
            spy.assert_not_called()
        finally:
            d.shutdown(timeout=2.0)


class TestMaybeRefreshSettingsAppliesChanges:
    def test_first_check_with_a_real_store_applies_it(self, monkeypatch, tmp_path):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            store = _write_store(tmp_path, {"KELLY_FRACTION": 0.6})
            report = d.maybe_refresh_settings(path=store)
            assert report is not None
            assert report.applied == {"KELLY_FRACTION": 0.6}

            from settings import settings
            assert settings.KELLY_FRACTION == 0.6
        finally:
            d.shutdown(timeout=2.0)

    def test_unchanged_file_on_the_next_check_is_a_noop(self, monkeypatch, tmp_path):
        """The whole point of the mtime/size check: a poll tick against an
        UNCHANGED store must not pay the cost of re-validating and
        re-applying the same content."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            store = _write_store(tmp_path, {"KELLY_FRACTION": 0.6})
            first = d.maybe_refresh_settings(path=store)
            assert first is not None

            with mock.patch.object(daemon_runtime.runtime_flags, "apply_overrides") as spy:
                second = d.maybe_refresh_settings(path=store)
            assert second is None
            spy.assert_not_called()
        finally:
            d.shutdown(timeout=2.0)

    def test_a_real_content_change_is_detected_and_reapplied(self, monkeypatch, tmp_path):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            store = _write_store(tmp_path, {"KELLY_FRACTION": 0.6})
            d.maybe_refresh_settings(path=store)

            # Overwrite with different content. Real filesystems can have
            # coarse mtime resolution; rewriting with a different SIZE (a
            # differently-formatted float) is what actually guarantees the
            # (mtime_ns, size) tuple changes here, independent of clock
            # granularity.
            _write_store(tmp_path, {"KELLY_FRACTION": 0.75})

            report = d.maybe_refresh_settings(path=store)
            assert report is not None
            assert report.applied == {"KELLY_FRACTION": 0.75}

            from settings import settings
            assert settings.KELLY_FRACTION == 0.75
        finally:
            d.shutdown(timeout=2.0)

    def test_env_pinned_key_is_skipped_not_applied(self, monkeypatch, tmp_path):
        """Thin end-to-end confirmation that this method is wired to the
        SAME env-pin precedence apply_overrides() already enforces
        everywhere else -- a real shell export always wins over the store."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(
            daemon_runtime.runtime_flags, "real_environment_keys",
            lambda: frozenset({"KELLY_FRACTION"}),
        )
        d = OrchestratorDaemon()
        d.start()
        try:
            from settings import settings
            before = settings.KELLY_FRACTION

            store = _write_store(tmp_path, {"KELLY_FRACTION": 0.6})
            report = d.maybe_refresh_settings(path=store)

            assert report is not None
            assert "KELLY_FRACTION" in report.skipped_env_pinned
            assert "KELLY_FRACTION" not in report.applied
            assert settings.KELLY_FRACTION == before
        finally:
            d.shutdown(timeout=2.0)


class TestMaybeRefreshSettingsIntervalHook:
    def test_a_valid_interval_change_reaches_the_live_timer(self, monkeypatch, tmp_path):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()  # interval_seconds=0 by default
        d.start()
        try:
            assert d.status()["interval_seconds"] == 0

            store = _write_store(tmp_path, {"ORCHESTRATOR_INTERVAL_SECONDS": 300})
            report = d.maybe_refresh_settings(path=store)

            assert report.applied == {"ORCHESTRATOR_INTERVAL_SECONDS": 300}
            assert d.status()["interval_seconds"] == 300
            assert d._timer_thread is not None  # set_interval() created it on demand
        finally:
            d.shutdown(timeout=2.0)

    def test_an_out_of_bounds_interval_applies_the_setting_but_not_the_timer(
        self, monkeypatch, tmp_path, caplog
    ):
        """ORCHESTRATOR_INTERVAL_SECONDS carries no @field_validator of its
        own -- only set_interval()'s stricter business rule
        (validate_interval_seconds: 0 or [60, 86400]) enforces the bound.
        apply_overrides() therefore accepts a value like 45 that
        set_interval() then rejects. This is a genuinely reachable gap, not
        a defensive-only branch -- proven by this test actually hitting it
        -- and matches the SAME degrade-and-log behavior the established
        write path (api/pilots_api.py's set_automation_interval) already
        has for a live-apply rejection: the .env/settings write stands, the
        live timer does not move, and both facts are surfaced rather than
        one silently winning."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            assert d.status()["interval_seconds"] == 0

            store = _write_store(tmp_path, {"ORCHESTRATOR_INTERVAL_SECONDS": 45})
            with caplog.at_level("WARNING", logger="OrchestratorDaemon"):
                report = d.maybe_refresh_settings(path=store)

            assert report.applied == {"ORCHESTRATOR_INTERVAL_SECONDS": 45}
            # The setting itself moved...
            from settings import settings
            assert settings.ORCHESTRATOR_INTERVAL_SECONDS == 45
            # ...but the running timer's cadence did not, and no thread was
            # spun up for a value that was never actually accepted live.
            assert d.status()["interval_seconds"] == 0
            assert d._timer_thread is None
            assert any(
                "ORCHESTRATOR_INTERVAL_SECONDS" in rec.message and "rejected" in rec.message
                for rec in caplog.records
            )
        finally:
            d.shutdown(timeout=2.0)

    def test_other_keys_changing_do_not_touch_the_timer(self, monkeypatch, tmp_path):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon(interval_seconds=120)
        d.start()
        try:
            store = _write_store(tmp_path, {"KELLY_FRACTION": 0.6})
            with mock.patch.object(d, "set_interval") as spy:
                d.maybe_refresh_settings(path=store)
            spy.assert_not_called()
            assert d.status()["interval_seconds"] == 120
        finally:
            d.shutdown(timeout=2.0)


class TestMaybeRefreshSettingsNeverRaises:
    """CONSTRAINT #6: every failure mode here degrades to 'try again next
    tick,' never an exception escaping into the caller's polling loop."""

    def test_corrupt_json_applies_nothing_and_does_not_raise(self, monkeypatch, tmp_path):
        """The file exists (so the os.stat() half of this method succeeds
        and treats it as "possibly changed"), but its content doesn't parse
        -- runtime_flags.apply_overrides() degrades this to an ApplyReport
        carrying .error and an empty .applied, per its own CONSTRAINT #6
        contract, rather than raising. That report -- not None -- is what
        this method correctly passes back; the only thing under test here
        is that nothing raises and nothing gets applied."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            store = tmp_path / "runtime_flags.json"
            store.write_text("{not valid json", encoding="utf-8")
            report = d.maybe_refresh_settings(path=store)
            assert report is not None
            assert report.applied == {}
            assert report.error is not None
        finally:
            d.shutdown(timeout=2.0)

    def test_unexpected_stat_failure_degrades_to_none(self, monkeypatch, tmp_path):
        """FileNotFoundError is the one EXPECTED stat() outcome (handled as
        "no store"); anything else -- e.g. a permissions error -- must still
        degrade rather than propagate."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            store = _write_store(tmp_path, {"KELLY_FRACTION": 0.6})
            with mock.patch.object(
                pathlib.Path, "stat", side_effect=PermissionError("denied")
            ):
                assert d.maybe_refresh_settings(path=store) is None
        finally:
            d.shutdown(timeout=2.0)

    def test_apply_overrides_raising_unexpectedly_still_degrades(self, monkeypatch, tmp_path):
        """apply_overrides() is itself documented to never raise -- this
        proves the method doesn't SILENTLY DEPEND on that holding forever."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            store = _write_store(tmp_path, {"KELLY_FRACTION": 0.6})
            with mock.patch.object(
                daemon_runtime.runtime_flags, "apply_overrides",
                side_effect=RuntimeError("boom"),
            ):
                assert d.maybe_refresh_settings(path=store) is None
        finally:
            d.shutdown(timeout=2.0)


def _fake_progress(*, state: str, age_seconds: float, run_id: str = "run-1", stage: str = "data") -> ProgressState:
    """Build a ProgressState whose age_seconds() reports the given value,
    regardless of wall-clock skew -- computed from `datetime.now()` at
    construction time so a slow test machine can't flake this."""
    updated_at = datetime.now(timezone.utc)
    # ProgressState.age_seconds() is `now() - updated_at`; back-date updated_at
    # by the requested amount so age_seconds() reports it immediately after.
    from datetime import timedelta
    updated_at = updated_at - timedelta(seconds=age_seconds)
    return ProgressState(
        run_id=run_id, state=state, stage=stage, stage_index=0, stage_total=6,
        symbols_done=0, symbols_total=30, percent=0.0, message="",
        started_at=updated_at, updated_at=updated_at,
    )


class TestMaybeAlertOnPipelineStall:
    """2026-08 fix: desktop/daemon_runtime.py::OrchestratorDaemon.maybe_alert_on_pipeline_stall
    -- read-only stall watchdog added after a real incident where a pipeline
    cycle wedged for 2.5 days with nothing surfacing that fact. See
    docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md.
    """

    @pytest.fixture(autouse=True)
    def _isolate_alert_dedup(self):
        # Alert dedup state is process-global -- one test's dedup_key usage
        # must never suppress another's (see observability/alerts.py's own
        # reset_dedup_state() docstring).
        reset_dedup_state()
        yield
        reset_dedup_state()

    def test_disabled_flag_never_alerts_regardless_of_staleness(self, monkeypatch):
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_ENABLED", False)
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_SECONDS", 60)
        monkeypatch.setattr(
            daemon_runtime, "read_progress",
            lambda: _fake_progress(state="running", age_seconds=9999),
        )
        with mock.patch("observability.alerts.send_alert") as fake_send:
            d = OrchestratorDaemon()
            d.maybe_alert_on_pipeline_stall()
        fake_send.assert_not_called()

    def test_no_progress_file_never_alerts(self, monkeypatch):
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_ENABLED", True)
        monkeypatch.setattr(daemon_runtime, "read_progress", lambda: None)
        with mock.patch("observability.alerts.send_alert") as fake_send:
            d = OrchestratorDaemon()
            d.maybe_alert_on_pipeline_stall()
        fake_send.assert_not_called()

    def test_fresh_running_state_never_alerts(self, monkeypatch):
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_ENABLED", True)
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_SECONDS", 1800)
        monkeypatch.setattr(
            daemon_runtime, "read_progress",
            lambda: _fake_progress(state="running", age_seconds=5.0),
        )
        with mock.patch("observability.alerts.send_alert") as fake_send:
            d = OrchestratorDaemon()
            d.maybe_alert_on_pipeline_stall()
        fake_send.assert_not_called()

    def test_completed_state_never_alerts_regardless_of_staleness(self, monkeypatch):
        # A long-completed run's last progress.json is naturally "stale" by
        # this metric -- state != "running" is what makes that fine.
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_ENABLED", True)
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_SECONDS", 60)
        monkeypatch.setattr(
            daemon_runtime, "read_progress",
            lambda: _fake_progress(state="succeeded", age_seconds=99999),
        )
        with mock.patch("observability.alerts.send_alert") as fake_send:
            d = OrchestratorDaemon()
            d.maybe_alert_on_pipeline_stall()
        fake_send.assert_not_called()

    def test_stale_running_state_past_threshold_alerts_once(self, monkeypatch):
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_ENABLED", True)
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_SECONDS", 60)
        monkeypatch.setattr(
            daemon_runtime, "read_progress",
            lambda: _fake_progress(state="running", age_seconds=120.0, stage="data"),
        )
        with mock.patch("observability.alerts.send_alert") as fake_send:
            d = OrchestratorDaemon()
            d.maybe_alert_on_pipeline_stall()
        fake_send.assert_called_once()
        _args, kwargs = fake_send.call_args
        assert kwargs.get("dedup_key") == "pipeline_stall"
        assert fake_send.call_args[0][0] == "WARNING"
        assert "data" in fake_send.call_args[0][1]

    def test_repeated_calls_within_dedup_window_alert_only_once(self, monkeypatch):
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_ENABLED", True)
        monkeypatch.setattr(settings, "PIPELINE_STALL_ALERT_SECONDS", 60)
        monkeypatch.setattr(settings, "ALERT_DEDUP_WINDOW_SECONDS", 900)
        monkeypatch.setattr(
            daemon_runtime, "read_progress",
            lambda: _fake_progress(state="running", age_seconds=120.0),
        )
        d = OrchestratorDaemon()
        # send_alert's own dedup mechanism (dedup_key="pipeline_stall") is
        # exercised for real here -- only the per-channel dispatch is mocked
        # -- so this proves the two layers actually compose, not just that
        # each was correct in isolation.
        with mock.patch("observability.alerts._active_channels", return_value=["console"]), \
             mock.patch("observability.alerts._send_console") as fake_console:
            d.maybe_alert_on_pipeline_stall()
            d.maybe_alert_on_pipeline_stall()
        assert fake_console.call_count == 1


class TestDaemonNoOptionsLifecycle:
    """The options paper-trading lifecycle (auto-exits, strategy
    auto-execution, delta hedging, 0DTE exits) left the daemon with the
    options desk (2026-09, step 3d). A successful full cycle must not reach
    it at all.

    (Step 4b, options desk archive: ``execution/options_lifecycle.py`` itself
    moved to ``legacy/`` -- the class used to also carry
    ``test_full_cycle_never_calls_the_options_lifecycle``, which
    ``mock.patch("execution.options_lifecycle.run_automated_options_lifecycle")``ed
    and asserted the patch was never called. That patch target no longer
    resolves (the module doesn't exist at that dotted path any more), and the
    property it proved is now structurally guaranteed rather than merely
    tested -- the daemon cannot call a module that isn't importable. The
    source-scan test below remains a real, live-running regression guard.)"""

    def test_daemon_source_no_longer_references_options_lifecycle_or_0dte(self):
        import inspect
        import desktop.daemon_runtime as dr

        src = inspect.getsource(dr)
        assert "options_lifecycle" not in src
        assert "zero_dte_engine" not in src


class TestWeeklyDigest:
    """desktop/daemon_runtime.py::maybe_dispatch_weekly_digest -- the WP-D/E
    scheduling + delivery-durability audit fix. Two bugs closed here (see
    ``.claude/weekly-digest_task.md``):

    1. The throttle/dedup used to be in-process only (``self.
       _last_weekly_digest_dispatch``), so a daemon restart occurring more
       than ``ALERT_DEDUP_WINDOW_SECONDS`` (15 min) after the digest's last
       successful send -- the realistic case -- would re-fire it
       immediately. ``TestDurabilityAcrossRestart`` below is the actual
       "retry/restart doesn't double-send" proof: a FRESH instance,
       simulating a restart, must not re-dispatch.
    2. ``_timer_loop`` parked on an UNBOUNDED wait when
       ``ORCHESTRATOR_INTERVAL_SECONDS <= 0`` (the realistic default), so
       this method never got a periodic automatic chance to run. See
       ``TestWeeklyDigestSchedulingUnderOnDemandOnly`` below for that fix's
       coverage.
    """

    @pytest.fixture(autouse=True)
    def _isolate_weekly_digest_state_dir(self, monkeypatch, tmp_path):
        """maybe_dispatch_weekly_digest() durably persists throttle state to
        <settings.OUTPUT_DIR>/weekly_digest_state.json (the bug-1 fix these
        tests exist to prove). Without this isolation every test here would
        read/write the REAL shared settings.OUTPUT_DIR (e.g.
        ~/.stockpy_local/output/...), both polluting real operator state and
        making a test's outcome depend on whatever a PRIOR test run left
        behind on disk."""
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)

    def test_disabled(self, monkeypatch):
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", False)
        d = OrchestratorDaemon()

        with mock.patch("pilots.weekly_digest.compose_digest") as mock_compose:
            d.maybe_dispatch_weekly_digest()
            mock_compose.assert_not_called()

    def test_enabled_no_items(self, monkeypatch):
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=[])):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                d.maybe_dispatch_weekly_digest()
                mock_send_alert.assert_not_called()

    def test_enabled_with_items(self, monkeypatch):
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 0)  # to not throttle if repeated
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload, DigestItem
        items = [
            DigestItem(symbol="AAPL", reason="Good chart", selection_type="Today's Radar", confidence_tier="low"),
            DigestItem(symbol="MSFT", reason="Strong fundamentals", selection_type="Personalized", confidence_tier="high"),
        ]

        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                d.maybe_dispatch_weekly_digest()

                assert mock_send_alert.call_count == 1
                args, kwargs = mock_send_alert.call_args
                assert args[0] == "INFO"
                message = args[1]
                assert "Weekly Digest (2 items):" in message
                assert "- AAPL (Today's Radar): Good chart" in message
                assert "- MSFT (Personalized): Strong fundamentals" in message

                assert "dedup_key" in kwargs
                assert kwargs["dedup_key"].startswith("weekly_digest_")

    def test_calls_compose_digest_with_the_real_output_dir_snapshot_path(self, monkeypatch):
        """CONFIRMED BUG regression: this method used to call
        compose_digest() with NO argument, which falls back to
        pilots.scoring.load_snapshot's hardcoded, CWD-relative default
        ("output/state_snapshot.json") -- a path the daemon's working
        directory (the repo root) essentially never matches in a real
        deployment, since settings.OUTPUT_DIR is LOCAL_DATA_ROOT-relative
        (e.g. ~/.stockpy_local/output) and deliberately OUTSIDE every git
        checkout. The automatic, daemon-driven digest dispatch was
        therefore silently and permanently dead in production. This test
        asserts compose_digest is called with the SAME settings.OUTPUT_DIR
        -based path api/pilots_api.py::_snapshot_path() already correctly
        used for the on-demand GET /pilots/weekly-digest endpoint."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload

        with mock.patch(
            "pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=[])
        ) as mock_compose:
            d.maybe_dispatch_weekly_digest()

        mock_compose.assert_called_once_with(str(settings.OUTPUT_DIR / "state_snapshot.json"))

    def test_throttled(self, monkeypatch):
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 24)
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Test", confidence_tier="low")]

        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)) as mock_compose:
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                d.maybe_dispatch_weekly_digest()
                assert mock_send_alert.call_count == 1

                # second time it should be throttled
                d.maybe_dispatch_weekly_digest()
                assert mock_send_alert.call_count == 1

    def test_durable_state_file_content_on_sent_dispatch(self, monkeypatch):
        """The state file (not just the in-process attribute) must record a
        successful dispatch -- this is what makes the throttle durable
        across a restart, and gives a future webapp/API surface something
        queryable for "was the last check a real send"."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar", confidence_tier="low")]
        before = datetime.now(timezone.utc)
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert"):
                d.maybe_dispatch_weekly_digest()

        state_path = daemon_runtime._weekly_digest_state_path()
        assert state_path.exists()
        recorded = json.loads(state_path.read_text(encoding="utf-8"))
        assert recorded["last_status"] == "sent"
        assert recorded["last_error"] is None
        dispatched_at = datetime.fromisoformat(recorded["last_dispatched_at"])
        assert dispatched_at >= before

    def test_durable_state_file_content_on_no_items(self, monkeypatch):
        """CONFIRMED BUG regression: a "no items" cycle is an honest no-op,
        distinct from a "sent" dispatch, and must NOT advance the throttle
        clock -- doing so used to defer the NEXT check by the full
        WEEKLY_DIGEST_INTERVAL_HOURS (up to 7 days at the default), even
        though real data could show up within hours of a fresh
        install/restart (the realistic state this rung of the fallback
        ladder exists for, per the introducing plan's own framing). The
        state file still records the diagnostic "no_items" status/
        last_checked_at -- only last_dispatched_at stays untouched."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=[])):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                d.maybe_dispatch_weekly_digest()
                mock_send_alert.assert_not_called()

        state_path = daemon_runtime._weekly_digest_state_path()
        recorded = json.loads(state_path.read_text(encoding="utf-8"))
        assert recorded["last_status"] == "no_items"
        assert recorded["last_dispatched_at"] is None

    def test_no_items_does_not_defer_the_next_check(self, monkeypatch):
        """The actual regression proof for the fix above: a "no items"
        check followed immediately by a second check (simulating the next
        timer wake, well inside WEEKLY_DIGEST_INTERVAL_HOURS) must retry
        compose_digest() again rather than being silently throttled for up
        to a week."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload
        with mock.patch(
            "pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=[])
        ) as mock_compose:
            d.maybe_dispatch_weekly_digest()
            d.maybe_dispatch_weekly_digest()
            assert mock_compose.call_count == 2

    def test_failure_before_dispatch_is_recorded_and_does_not_throttle_retry(self, monkeypatch):
        """A genuine failure (compose_digest() raising) must be (a) logged
        distinctly from a 'no items' no-op -- see the fabrication-risk
        checklist in .claude/weekly-digest_implementation_plan.md §6 -- and
        durably recorded, WITHOUT advancing the throttle clock, so the next
        check retries immediately rather than silently waiting out the full
        interval because of a transient failure."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)
        d = OrchestratorDaemon()

        with mock.patch("pilots.weekly_digest.compose_digest", side_effect=RuntimeError("boom")):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                d.maybe_dispatch_weekly_digest()
                mock_send_alert.assert_not_called()

        state_path = daemon_runtime._weekly_digest_state_path()
        assert state_path.exists(), "a failed attempt must still be durably recorded"
        recorded = json.loads(state_path.read_text(encoding="utf-8"))
        assert recorded["last_status"] == "failed"
        assert "boom" in recorded["last_error"]
        assert recorded["last_dispatched_at"] is None

        # The failure must not have advanced the throttle clock -- the very
        # next check should be free to dispatch immediately.
        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar", confidence_tier="low")]
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert_2:
                d.maybe_dispatch_weekly_digest()
                assert mock_send_alert_2.call_count == 1, (
                    "a prior failed attempt must not throttle the next check"
                )

    def test_failure_after_a_prior_successful_dispatch_preserves_that_timestamp(self, monkeypatch):
        """A failure record must never clobber a real, prior successful
        dispatch's timestamp with a fabricated/None value -- the throttle
        must stay anchored to the last GENUINE dispatch."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 0.0)  # never throttles
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar", confidence_tier="low")]

        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert"):
                d.maybe_dispatch_weekly_digest()

        state_path = daemon_runtime._weekly_digest_state_path()
        first_recorded = json.loads(state_path.read_text(encoding="utf-8"))
        good_timestamp = first_recorded["last_dispatched_at"]
        assert good_timestamp is not None

        with mock.patch("pilots.weekly_digest.compose_digest", side_effect=RuntimeError("boom")):
            with mock.patch("observability.alerts.send_alert"):
                d.maybe_dispatch_weekly_digest()

        second_recorded = json.loads(state_path.read_text(encoding="utf-8"))
        assert second_recorded["last_status"] == "failed"
        assert second_recorded["last_dispatched_at"] == good_timestamp, (
            "a failure occurring after a real prior dispatch must preserve "
            "that dispatch's timestamp on disk, not null it out"
        )

    def test_corrupt_state_file_degrades_to_never_dispatched(self, monkeypatch):
        """CONSTRAINT #6: a corrupt/malformed durable state file must never
        permanently withhold a legitimate dispatch -- it degrades to
        treating the digest as never having been dispatched."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)

        state_path = daemon_runtime._weekly_digest_state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text("{not valid json at all", encoding="utf-8")

        d = OrchestratorDaemon()
        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar", confidence_tier="low")]
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                d.maybe_dispatch_weekly_digest()
                assert mock_send_alert.call_count == 1, (
                    "a corrupt durable state file must degrade to 'never "
                    "dispatched', never silently suppress a legitimate "
                    "dispatch forever"
                )

    def test_missing_output_dir_degrades_to_never_dispatched(self, monkeypatch, tmp_path):
        """settings.OUTPUT_DIR itself may not exist yet on a fresh install
        (nothing has written to it before) -- this must not be
        indistinguishable from a genuine read failure, and must not prevent
        the very first dispatch from ever happening."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "does_not_exist_yet")

        d = OrchestratorDaemon()
        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar", confidence_tier="low")]
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                d.maybe_dispatch_weekly_digest()
                assert mock_send_alert.call_count == 1

        # The write path must have created the directory and the state file.
        assert daemon_runtime._weekly_digest_state_path().exists()


class TestDurabilityAcrossRestart:
    """The actual "retry/restart doesn't double-send" regression proof the
    task's audit protocol (item 4) calls for -- the pre-existing
    ``test_throttled`` above only reuses the SAME instance across two calls,
    which never exercised the durability gap: a daemon restart constructs a
    genuinely FRESH ``OrchestratorDaemon()`` with no shared in-process state
    at all."""

    @pytest.fixture(autouse=True)
    def _isolate_weekly_digest_state_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)

    def test_fresh_instance_does_not_redispatch_after_prior_dispatch(self, monkeypatch):
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)  # 7 days

        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar", confidence_tier="low")]

        d1 = OrchestratorDaemon()
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert_1:
                d1.maybe_dispatch_weekly_digest()
                assert mock_send_alert_1.call_count == 1

        # Simulate a daemon restart: a brand-new instance constructed
        # shortly after, sharing NOTHING in-process with d1 -- only the
        # durable state file on disk (isolated to tmp_path above) can carry
        # the prior dispatch forward.
        d2 = OrchestratorDaemon()
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert_2:
                d2.maybe_dispatch_weekly_digest()
                assert mock_send_alert_2.call_count == 0, (
                    "a fresh instance (simulating a daemon restart) "
                    "re-dispatched the same week's digest -- the durable "
                    "throttle state on disk was not consulted"
                )

    def test_fresh_instance_past_the_interval_does_redispatch(self, monkeypatch):
        """Sanity counterpart: a fresh instance checking well AFTER the
        interval has genuinely elapsed must still dispatch -- durability
        must not turn into a permanent, un-liftable suppression."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)

        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar", confidence_tier="low")]

        d1 = OrchestratorDaemon()
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert_1:
                d1.maybe_dispatch_weekly_digest()
                assert mock_send_alert_1.call_count == 1

        # Backdate the durable state file's timestamp by 8 days -- simulates
        # a fresh instance checking well past the 7-day interval.
        state_path = daemon_runtime._weekly_digest_state_path()
        recorded = json.loads(state_path.read_text(encoding="utf-8"))
        eight_days_ago = datetime.now(timezone.utc) - timedelta(days=8)
        recorded["last_dispatched_at"] = eight_days_ago.isoformat()
        state_path.write_text(json.dumps(recorded), encoding="utf-8")

        d2 = OrchestratorDaemon()
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert_2:
                d2.maybe_dispatch_weekly_digest()
                assert mock_send_alert_2.call_count == 1, (
                    "a fresh instance checking well past the configured "
                    "interval must still dispatch -- durability must not "
                    "become permanent suppression"
                )


class TestWeeklyDigestDurableWriteCatchUpRetry:
    """CONFIRMED BUG regression: a durable-write failure right after a
    successful dispatch used to leave the on-disk state stale forever
    within that SAME process (self._last_weekly_digest_dispatch advanced
    unconditionally BEFORE the write was even attempted, and the write's
    own failure was silently swallowed with no retry) -- so a restart
    shortly after would read the stale file and re-send, defeating the
    "durable across restart" guarantee. The fix: on every check, this
    process retries persisting its own in-process record whenever it is
    more recent than what the durable file currently shows."""

    @pytest.fixture(autouse=True)
    def _isolate_weekly_digest_state_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)

    def test_a_failed_write_is_retried_and_eventually_persisted(self, monkeypatch):
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar")]

        # First check: dispatch succeeds, but the durable write fails
        # (simulating a transient disk issue right after a successful
        # send_alert()).
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                with mock.patch(
                    "desktop.daemon_runtime.atomic_write_json",
                    side_effect=OSError("disk full"),
                ):
                    d.maybe_dispatch_weekly_digest()
                    assert mock_send_alert.call_count == 1

        state_path = daemon_runtime._weekly_digest_state_path()
        assert not state_path.exists(), "the write genuinely failed -- no file should exist yet"

        # Second check, moments later, well inside the interval: the write
        # succeeds this time (the transient failure is over) -- it must
        # NOT re-dispatch (this process already knows it sent), but it
        # MUST catch the durable file up to reflect that.
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert_2:
                d.maybe_dispatch_weekly_digest()
                assert mock_send_alert_2.call_count == 0, (
                    "the in-process record must prevent a re-send even "
                    "though the durable write had failed"
                )

        assert state_path.exists(), "the catch-up retry must have persisted the state by now"
        recorded = json.loads(state_path.read_text(encoding="utf-8"))
        assert recorded["last_dispatched_at"] is not None
        assert recorded["last_status"] == "sent"

    def test_a_persistently_failed_write_still_does_not_redispatch_within_one_process(self, monkeypatch):
        """Even if the durable write NEVER succeeds for the rest of this
        process's life, the in-process record alone must still prevent a
        re-send within that same process -- only a genuine restart (which
        loses the in-process record) is exposed to a persistently-broken
        write, and that residual risk is disclosed in this method's own
        docstring, not silently hidden."""
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)
        d = OrchestratorDaemon()

        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar")]

        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert:
                with mock.patch(
                    "desktop.daemon_runtime.atomic_write_json",
                    side_effect=OSError("disk full"),
                ):
                    d.maybe_dispatch_weekly_digest()
                    assert mock_send_alert.call_count == 1
                    # A second check, write still failing.
                    d.maybe_dispatch_weekly_digest()
                    assert mock_send_alert.call_count == 1


class TestWeeklyDigestCrossProcessVisibility:
    """CONFIRMED (PLAUSIBLE-severity) finding: the durable file used to be
    consulted only on a given process's FIRST check, then cached
    in-process for the rest of that process's life -- so a second,
    concurrently-running OrchestratorDaemon process's dispatch (a real,
    CLAUDE.md-documented operational hazard: a stale/orphaned daemon
    process can coexist with a freshly-started one) would never become
    visible to the first process at all. The fix re-reads the durable file
    on EVERY check, narrowing that window to roughly one polling interval
    instead of "for the rest of the process's life"."""

    @pytest.fixture(autouse=True)
    def _isolate_weekly_digest_state_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)

    def test_a_second_live_instances_dispatch_is_seen_on_the_firsts_next_check(self, monkeypatch):
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_INTERVAL_HOURS", 168.0)

        from pilots.digest_models import DigestPayload, DigestItem
        items = [DigestItem(symbol="AAPL", reason="Test", selection_type="Today's Radar")]

        # d1's FIRST check finds nothing to send yet (no items) -- it does
        # NOT dispatch, and (per the no_items fix) does not record a
        # last_dispatched_at either, so d1's own in-process record stays
        # None -- it has no memory of having sent anything.
        d1 = OrchestratorDaemon()
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=[])):
            with mock.patch("observability.alerts.send_alert"):
                d1.maybe_dispatch_weekly_digest()
        assert getattr(d1, "_last_weekly_digest_dispatch", None) is None

        # A SEPARATE, concurrently-running daemon process (d2, sharing only
        # the durable file on disk -- simulated here as a second instance
        # in the same test process) then genuinely dispatches.
        d2 = OrchestratorDaemon()
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert_2:
                d2.maybe_dispatch_weekly_digest()
                assert mock_send_alert_2.call_count == 1

        # d1's NEXT check (no restart -- same instance) must now see d2's
        # dispatch and refuse to also send, because it re-reads the
        # durable file on every check rather than trusting its own first
        # (stale) read forever.
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=items)):
            with mock.patch("observability.alerts.send_alert") as mock_send_alert_1b:
                d1.maybe_dispatch_weekly_digest()
                assert mock_send_alert_1b.call_count == 0, (
                    "d1 did not notice d2's dispatch -- it must be "
                    "re-reading the durable file on every check, not just "
                    "the first"
                )


class TestWeeklyDigestSchedulingUnderOnDemandOnly:
    """desktop/daemon_runtime.py::start() previously only created a timer
    thread when self._interval_seconds > 0 -- confirmed by direct code
    reading, NOT assumption. Under the realistic default deployment
    (ORCHESTRATOR_INTERVAL_SECONDS=0, "on-demand only" per CLAUDE.md), no
    timer thread was created AT ALL, so _timer_loop never ran even once and
    maybe_dispatch_weekly_digest() never got an automatic chance to fire --
    a strictly worse gap than "fires once and never again" (the task's own
    framing), since it never fires automatically at all in that
    configuration unless something else (e.g. the webapp's Pipeline
    Schedule) happens to call set_interval() first.

    These tests pin the two-part fix: (1) start() now also creates a timer
    thread when settings.WEEKLY_DIGEST_ENABLED is True, even at
    interval_seconds<=0; (2) a PARKED loop's wait() is now bounded (see
    _PARKED_TIMER_POLL_SECONDS), so the digest check actually gets repeated
    periodic chances instead of at most one, ever.
    """

    @pytest.fixture(autouse=True)
    def _isolate_weekly_digest_state_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)

    def test_start_creates_no_thread_at_interval_zero_when_digest_disabled(self, monkeypatch):
        """Unchanged pre-existing behavior for the common case (digest off,
        the default) -- no new background thread for an operator who never
        touches this feature."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", False)
        d = OrchestratorDaemon()  # interval_seconds=0 by default
        d.start()
        try:
            assert d._timer_thread is None
        finally:
            d.shutdown(timeout=2.0)

    def test_start_creates_thread_at_interval_zero_when_digest_enabled(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        from pilots.digest_models import DigestPayload
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=[])):
            d = OrchestratorDaemon()  # interval_seconds=0 by default
            d.start()
            try:
                assert d._timer_thread is not None, (
                    "WEEKLY_DIGEST_ENABLED=True must start a timer thread "
                    "even at interval_seconds<=0, or "
                    "maybe_dispatch_weekly_digest never runs automatically "
                    "at all"
                )
            finally:
                d.shutdown(timeout=2.0)

    def test_start_creates_thread_at_interval_zero_when_google_trends_enabled_alone(self, monkeypatch):
        """Same regression, for GOOGLE_TRENDS_ENABLED."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", False)
        monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
        d = OrchestratorDaemon()  # interval_seconds=0 by default
        d.start()
        try:
            assert d._timer_thread is not None, (
                "GOOGLE_TRENDS_ENABLED=True must start a timer thread "
                "even at interval_seconds<=0, on its own, independent of "
                "WEEKLY_DIGEST_ENABLED"
            )
        finally:
            d.shutdown(timeout=2.0)

    def test_parked_loop_waits_with_the_bounded_poll_timeout(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        from pilots.digest_models import DigestPayload
        with mock.patch("pilots.weekly_digest.compose_digest", return_value=DigestPayload(items=[])):
            d = OrchestratorDaemon()

            wait_calls: list = []
            original_wait = d._wake_event.wait

            def _wait_wrapper(timeout=None):
                wait_calls.append(timeout)
                return original_wait(timeout)

            # Patched BEFORE start() so there is no race against the timer
            # thread reaching its first wait() call before the wrapper is
            # attached (mirrors TestShutdownWhileParked's own approach).
            monkeypatch.setattr(d._wake_event, "wait", _wait_wrapper)

            d.start()
            try:
                reached_park = _poll_until(lambda: len(wait_calls) >= 1, timeout=2.0)
                assert reached_park, "timer thread never reached its parked wait() call"
                assert wait_calls[0] == daemon_runtime._PARKED_TIMER_POLL_SECONDS, (
                    f"expected the parked loop's first wait() to use the "
                    f"bounded _PARKED_TIMER_POLL_SECONDS timeout, got "
                    f"{wait_calls[0]!r}"
                )
            finally:
                d.shutdown(timeout=2.0)

    def test_maybe_dispatch_weekly_digest_gets_repeated_chances_while_parked(self, monkeypatch):
        """The actual end-to-end proof bug 2's fix requires: under
        ORCHESTRATOR_INTERVAL_SECONDS<=0, maybe_dispatch_weekly_digest()
        must get MORE than one automatic chance to run over time -- not
        just once on the loop's first iteration before an indefinite park."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        # Shrink the park-poll interval so this test doesn't take an hour --
        # read fresh by _timer_loop on every iteration (a module-global
        # lookup at call time), so patching before start() is sufficient.
        monkeypatch.setattr(daemon_runtime, "_PARKED_TIMER_POLL_SECONDS", 0.05)

        d = OrchestratorDaemon()
        with mock.patch.object(d, "maybe_dispatch_weekly_digest") as spy:
            d.start()
            try:
                saw_multiple_calls = _poll_until(lambda: spy.call_count >= 3, timeout=3.0)
            finally:
                d.shutdown(timeout=2.0)
        assert saw_multiple_calls, (
            f"maybe_dispatch_weekly_digest() was called only "
            f"{spy.call_count} time(s) while parked at interval<=0 -- it "
            f"must get repeated periodic chances, not at most one ever"
        )


# ---------------------------------------------------------------------------
# Scheduled daily Robinhood device-approval login (shrink step 5, decision 6)
# ---------------------------------------------------------------------------

# 2026-09-28 is a Monday. 08:40 EDT == 12:40 UTC.
_MON_0839_ET = datetime(2026, 9, 28, 12, 39, tzinfo=timezone.utc)
_MON_0840_ET = datetime(2026, 9, 28, 12, 40, tzinfo=timezone.utc)
_MON_1500_ET = datetime(2026, 9, 28, 19, 0, tzinfo=timezone.utc)
_TUE_0845_ET = datetime(2026, 9, 29, 12, 45, tzinfo=timezone.utc)
# Evening cut-off (default 18:00 ET == 22:00 UTC in EDT).
_MON_1759_ET = datetime(2026, 9, 28, 21, 59, tzinfo=timezone.utc)
_MON_1800_ET = datetime(2026, 9, 28, 22, 0, tzinfo=timezone.utc)
_MON_1801_ET = datetime(2026, 9, 28, 22, 1, tzinfo=timezone.utc)
_MON_1900_ET = datetime(2026, 9, 28, 23, 0, tzinfo=timezone.utc)
_TUE_0839_ET = datetime(2026, 9, 29, 12, 39, tzinfo=timezone.utc)
_TUE_0840_ET = datetime(2026, 9, 29, 12, 40, tzinfo=timezone.utc)
_FRI_1830_ET = datetime(2026, 10, 2, 22, 30, tzinfo=timezone.utc)
# Winter (EST): 17:59 EST == 22:59 UTC, 18:00 EST == 23:00 UTC.
_WINTER_MON_1759_ET = datetime(2026, 12, 7, 22, 59, tzinfo=timezone.utc)
_WINTER_MON_1800_ET = datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc)
_FRI_0900_ET = datetime(2026, 10, 2, 13, 0, tzinfo=timezone.utc)
_SAT_0900_ET = datetime(2026, 10, 3, 13, 0, tzinfo=timezone.utc)
_SUN_0900_ET = datetime(2026, 10, 4, 13, 0, tzinfo=timezone.utc)
_NEXT_MON_0840_ET = datetime(2026, 10, 5, 12, 40, tzinfo=timezone.utc)
# Winter (EST, UTC-5): 2026-12-07 is a Monday; 08:40 EST == 13:40 UTC.
_WINTER_MON_0839_ET = datetime(2026, 12, 7, 13, 39, tzinfo=timezone.utc)
_WINTER_MON_0840_ET = datetime(2026, 12, 7, 13, 40, tzinfo=timezone.utc)


class TestScheduledRobinhoodLogin:
    """desktop/daemon_runtime.py::maybe_run_scheduled_robinhood_login and its
    timer-loop wiring. Time is always passed in explicitly (frozen); no real
    Robinhood login, worker process or network call ever happens here --
    data.robinhood_login.start_login is replaced by a recorder."""

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_ENABLED", True)
        monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_TIME_ET", "08:40")
        monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET", "18:00")
        monkeypatch.setattr(
            "data.brokerage_credentials.rh_credentials_present", lambda: True
        )
        monkeypatch.setattr(daemon_runtime, "_latest_account_snapshot_fetched_at", lambda: None)
        self.alerts = mock.MagicMock()
        monkeypatch.setattr("observability.alerts.send_alert", self.alerts)
        # The outcome watcher thread must not sit on a fake job.
        monkeypatch.setattr(daemon_runtime, "_SCHEDULED_LOGIN_WATCH_POLL_SECONDS", 0.02)

        from data.robinhood_login import LoginJobState

        self.calls: list = []
        self.jobs: dict = {}

        def fake_start_login(mode, **kwargs):
            self.calls.append(mode)
            job = LoginJobState(job_id=f"rhlogin-fake{len(self.calls)}", mode=mode)
            self.jobs[job.job_id] = job
            return job

        monkeypatch.setattr("data.robinhood_login.start_login", fake_start_login)
        monkeypatch.setattr("data.robinhood_login.get_login_state", lambda jid: self.jobs.get(jid))
        self.tmp_path = tmp_path
        yield
        # Let any watcher thread see a terminal state and exit.
        for job in self.jobs.values():
            with job._lock:
                if job.state == "running":
                    job.state = "cancelled"
        # ...and wait for it to finish writing BEFORE monkeypatch restores
        # OUTPUT_DIR: a still-running watcher would otherwise write its
        # outcome into the next test's tmp dir (flaking
        # test_watcher_records_and_alerts_the_outcome under load) or into
        # the real OUTPUT_DIR.
        for thread in threading.enumerate():
            if thread.name == "ScheduledRobinhoodLoginWatcher":
                thread.join(timeout=5.0)

    def _state(self) -> dict:
        path = self.tmp_path / daemon_runtime._SCHEDULED_LOGIN_STATE_FILENAME
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    # -- gating -------------------------------------------------------------

    def test_disabled_does_nothing_and_writes_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_ENABLED", False)
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None
        assert self.calls == []
        assert not (self.tmp_path / daemon_runtime._SCHEDULED_LOGIN_STATE_FILENAME).exists()
        assert d.seconds_until_scheduled_login(now_utc=_MON_1500_ET) is None

    def test_disabled_by_default(self):
        from settings import Settings

        assert Settings.model_fields["ROBINHOOD_SCHEDULED_LOGIN_ENABLED"].default is False
        assert Settings.model_fields["ROBINHOOD_SCHEDULED_LOGIN_TIME_ET"].default == "08:40"

    def test_not_before_the_scheduled_time(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0839_ET) is None
        assert self.calls == []

    def test_fires_at_the_scheduled_time_on_a_weekday(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"
        assert self.calls == ["refresh"]
        state = self._state()
        assert state["last_attempted_et_date"] == "2026-09-28"
        assert state["job_id"] == "rhlogin-fake1"

    def test_fires_later_the_same_day_if_the_time_was_missed(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) == "started"
        assert self.calls == ["refresh"]

    @pytest.mark.parametrize("now", [_SAT_0900_ET, _SUN_0900_ET])
    def test_not_on_weekends(self, now):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=now) is None
        assert self.calls == []

    def test_uses_eastern_time_across_dst(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_WINTER_MON_0839_ET) is None
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_WINTER_MON_0840_ET) == "started"

    # -- evening cut-off (ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET, default 18:00) -

    def test_fires_one_minute_before_the_cutoff(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1759_ET) == "started"
        assert self.calls == ["refresh"]

    @pytest.mark.parametrize("now", [_MON_1800_ET, _MON_1801_ET, _MON_1900_ET])
    def test_never_starts_at_or_after_the_cutoff_and_does_not_claim_the_day(self, now):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=now) is None
        assert self.calls == []
        assert not (self.tmp_path / daemon_runtime._SCHEDULED_LOGIN_STATE_FILENAME).exists()
        assert d._scheduled_login_claimed_date is None

    def test_daemon_started_at_1900_waits_for_tomorrows_target_then_fires(self):
        d = OrchestratorDaemon()  # a fresh daemon first waking at 19:00 ET
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1900_ET) is None
        # Next due: Tuesday 08:40 ET -- not "now", so no repeated evening wakes.
        assert d.seconds_until_scheduled_login(now_utc=_MON_1900_ET) == pytest.approx(
            (_TUE_0840_ET - _MON_1900_ET).total_seconds()
        )
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_TUE_0839_ET) is None
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_TUE_0840_ET) == "started"
        assert self.calls == ["refresh"]
        assert self._state()["last_attempted_et_date"] == "2026-09-29"

    def test_seconds_until_rolls_to_tomorrow_at_the_cutoff(self):
        d = OrchestratorDaemon()
        assert d.seconds_until_scheduled_login(now_utc=_MON_1759_ET) == 0.0
        assert d.seconds_until_scheduled_login(now_utc=_MON_1800_ET) == pytest.approx(
            (_TUE_0840_ET - _MON_1800_ET).total_seconds()
        )

    def test_friday_after_cutoff_next_target_is_monday(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_FRI_1830_ET) is None
        assert d.seconds_until_scheduled_login(now_utc=_FRI_1830_ET) == pytest.approx(
            (_NEXT_MON_0840_ET - _FRI_1830_ET).total_seconds()
        )

    def test_bounded_wait_after_cutoff_is_not_shortened(self, monkeypatch):
        d = OrchestratorDaemon()
        real = d.seconds_until_scheduled_login
        monkeypatch.setattr(
            d, "seconds_until_scheduled_login", lambda now_utc=None: real(now_utc=_MON_1801_ET),
        )
        # ~14.6h to Tuesday's target: a 1h wait stays a 1h wait.
        assert d._bounded_wait_timeout(3600.0) == 3600.0

    def test_cutoff_uses_eastern_time_across_dst(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_WINTER_MON_1800_ET) is None
        assert self.calls == []
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_WINTER_MON_1759_ET) == "started"

    def test_first_weekday_after_dst_ends_uses_est_window(self):
        # DST ends Sun 2026-11-01; Mon 2026-11-02 is EST (UTC-5).
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(
            now_utc=datetime(2026, 11, 2, 22, 59, tzinfo=timezone.utc)  # 17:59 EST
        ) == "started"
        d2 = OrchestratorDaemon()
        (self.tmp_path / daemon_runtime._SCHEDULED_LOGIN_STATE_FILENAME).unlink()
        assert d2.maybe_run_scheduled_robinhood_login(
            now_utc=datetime(2026, 11, 2, 23, 0, tzinfo=timezone.utc)  # 18:00 EST
        ) is None

    def test_custom_cutoff(self, monkeypatch):
        monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET", "12:00")
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"

    @pytest.mark.parametrize("cutoff", ["08:40", "08:00", "25:00", "evening"])
    def test_invalid_or_non_increasing_cutoff_disables_with_one_warning(
        self, monkeypatch, caplog, cutoff
    ):
        monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET", cutoff)
        d = OrchestratorDaemon()
        with caplog.at_level("WARNING", logger="OrchestratorDaemon"):
            assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) is None
            assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None
            assert d.seconds_until_scheduled_login(now_utc=_MON_0839_ET) is None
        assert self.calls == []
        assert sum(
            "ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET" in r.getMessage() for r in caplog.records
        ) == 1

    def test_cutoff_default_and_normalization(self):
        from settings import Settings

        assert Settings.model_fields["ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET"].default == "18:00"
        assert Settings(ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET="9:05").ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET == "09:05"
        assert Settings(ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET="nope").ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET == "nope"

    def test_login_running_in_another_process_is_left_alone(self, monkeypatch):
        from data.robinhood_login import RobinhoodLoginInProgress

        owner = {"pid": 999, "job_id": "rhlogin-otherproc", "mode": "refresh"}

        def refuse(mode, **kwargs):
            raise RobinhoodLoginInProgress(None, mode, owner=owner)

        monkeypatch.setattr("data.robinhood_login.start_login", refuse)
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "skipped_login_in_progress"
        assert self._state()["job_id"] == "rhlogin-otherproc"
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None

    # -- once per ET day ----------------------------------------------------

    def test_once_per_day_then_again_next_weekday(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None
        assert self.calls == ["refresh"]
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_TUE_0845_ET) == "started"
        assert self.calls == ["refresh", "refresh"]

    def test_restart_same_day_does_not_prompt_again(self):
        first = OrchestratorDaemon()
        assert first.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"
        restarted = OrchestratorDaemon()  # fresh process state, same OUTPUT_DIR
        assert restarted.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None
        assert self.calls == ["refresh"]

    def test_in_process_claim_holds_even_if_the_state_write_fails(self, monkeypatch):
        monkeypatch.setattr(
            daemon_runtime, "atomic_write_json",
            mock.MagicMock(side_effect=OSError("disk full")),
        )
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None
        assert self.calls == ["refresh"]

    # -- freshness / credentials / single-flight ---------------------------

    def test_skips_when_snapshot_is_newer_than_todays_scheduled_time(self, monkeypatch):
        monkeypatch.setattr(
            daemon_runtime, "_latest_account_snapshot_fetched_at",
            lambda: _MON_0840_ET + timedelta(minutes=5),
        )
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) == "skipped_fresh"
        assert self.calls == []
        assert self._state()["last_outcome"] == "skipped_fresh"
        # Claimed for the day: not re-checked on later wakes.
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None

    def test_prompts_when_snapshot_is_older_than_todays_scheduled_time(self, monkeypatch):
        monkeypatch.setattr(
            daemon_runtime, "_latest_account_snapshot_fetched_at",
            lambda: _MON_0840_ET - timedelta(hours=1),
        )
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"

    def test_prompts_when_there_is_no_snapshot_at_all(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"

    def test_skips_without_credentials(self, monkeypatch):
        monkeypatch.setattr("data.brokerage_credentials.rh_credentials_present", lambda: False)
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "skipped_no_credentials"
        assert self.calls == []

    def test_running_connect_login_is_left_alone(self, monkeypatch):
        from data.robinhood_login import LoginJobState, RobinhoodLoginInProgress

        running = LoginJobState(job_id="rhlogin-connect", mode="connect")

        def refuse(mode, **kwargs):
            raise RobinhoodLoginInProgress(running, mode)

        monkeypatch.setattr("data.robinhood_login.start_login", refuse)
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "skipped_login_in_progress"
        assert self._state()["job_id"] == "rhlogin-connect"

    # -- never raises -------------------------------------------------------

    def test_start_failure_is_contained_alerted_and_not_retried_today(self, monkeypatch):
        def boom(mode, **kwargs):
            raise OSError("fork failed")

        monkeypatch.setattr("data.robinhood_login.start_login", boom)
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "start_failed"
        assert self._state()["last_outcome"] == "start_failed"
        assert any(c.args[0] == "WARNING" for c in self.alerts.call_args_list)
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None

    def test_unexpected_exception_never_propagates(self, monkeypatch):
        def explode():
            raise RuntimeError("unexpected")

        monkeypatch.setattr("data.brokerage_credentials.rh_credentials_present", explode)
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) is None
        assert self.calls == []

    def test_corrupt_state_file_is_treated_as_not_attempted(self):
        (self.tmp_path / daemon_runtime._SCHEDULED_LOGIN_STATE_FILENAME).write_text("{not json")
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"

    def test_invalid_time_disables_with_one_warning(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_TIME_ET", "8:40pm")
        d = OrchestratorDaemon()
        with caplog.at_level("WARNING", logger="OrchestratorDaemon"):
            assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None
            assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_1500_ET) is None
            assert d.seconds_until_scheduled_login(now_utc=_MON_1500_ET) is None
        assert self.calls == []
        assert sum("ROBINHOOD_SCHEDULED_LOGIN_TIME_ET" in r.getMessage() for r in caplog.records) == 1

    # -- outcome watcher ----------------------------------------------------

    def test_watcher_records_and_alerts_the_outcome(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_MON_0840_ET) == "started"
        job = self.jobs["rhlogin-fake1"]
        with job._lock:
            job.state = "timeout"
            job.error_code = "timeout"
        assert _poll_until(lambda: self._state().get("last_outcome") == "timeout", timeout=3.0)
        assert self._state()["last_error_code"] == "timeout"
        assert _poll_until(
            lambda: any(c.args[0] == "WARNING" for c in self.alerts.call_args_list), timeout=3.0
        )

    # -- wake scheduling ----------------------------------------------------

    def test_seconds_until_before_the_time_today(self):
        d = OrchestratorDaemon()
        assert d.seconds_until_scheduled_login(now_utc=_MON_0839_ET) == pytest.approx(60.0)

    def test_seconds_until_is_zero_when_due_and_not_attempted(self):
        d = OrchestratorDaemon()
        assert d.seconds_until_scheduled_login(now_utc=_MON_1500_ET) == 0.0

    def test_seconds_until_skips_the_weekend_after_fridays_attempt(self):
        d = OrchestratorDaemon()
        assert d.maybe_run_scheduled_robinhood_login(now_utc=_FRI_0900_ET) == "started"
        assert d.seconds_until_scheduled_login(now_utc=_FRI_0900_ET) == pytest.approx(
            (_NEXT_MON_0840_ET - _FRI_0900_ET).total_seconds()
        )
        assert d.seconds_until_scheduled_login(now_utc=_SAT_0900_ET) == pytest.approx(
            (_NEXT_MON_0840_ET - _SAT_0900_ET).total_seconds()
        )

    def test_bounded_wait_timeout_is_unchanged_when_disabled(self, monkeypatch):
        monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_ENABLED", False)
        d = OrchestratorDaemon()
        assert d._bounded_wait_timeout(3600.0) == 3600.0

    def test_bounded_wait_timeout_wakes_just_after_the_target(self, monkeypatch):
        d = OrchestratorDaemon()
        monkeypatch.setattr(d, "seconds_until_scheduled_login", lambda now_utc=None: 120.0)
        assert d._bounded_wait_timeout(3600.0) == pytest.approx(
            120.0 + daemon_runtime._SCHEDULED_LOGIN_WAKE_SLACK_SECONDS
        )
        monkeypatch.setattr(d, "seconds_until_scheduled_login", lambda now_utc=None: 0.0)
        assert d._bounded_wait_timeout(3600.0) == daemon_runtime._SCHEDULED_LOGIN_MIN_WAIT_SECONDS
        monkeypatch.setattr(d, "seconds_until_scheduled_login", lambda now_utc=None: 10_000.0)
        assert d._bounded_wait_timeout(3600.0) == 3600.0

    def test_start_creates_timer_thread_when_only_this_flag_is_on(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", False)
        monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", False)
        d = OrchestratorDaemon()  # interval 0
        monkeypatch.setattr(d, "maybe_run_scheduled_robinhood_login", lambda now_utc=None: None)
        d.start()
        try:
            assert d._timer_thread is not None
        finally:
            d.shutdown(timeout=2.0)

    def test_long_interval_wait_is_cut_short_for_the_scheduled_login(self, monkeypatch):
        """ORCHESTRATOR_INTERVAL_SECONDS=3600 live: the loop must not park the
        whole hour past 08:40. Its interval wait is shortened to just after
        the target."""
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(
            "desktop.daemon_runtime.is_automatic_run_gated",
            lambda now_utc, extended_hours_only: True,
        )
        d = OrchestratorDaemon(interval_seconds=3600)
        monkeypatch.setattr(d, "seconds_until_scheduled_login", lambda now_utc=None: 120.0)
        monkeypatch.setattr(d, "maybe_run_scheduled_robinhood_login", lambda now_utc=None: None)
        timeouts: list = []
        original_wait = d._wake_event.wait

        def _wait(timeout=None):
            timeouts.append(timeout)
            return original_wait(0.01)

        monkeypatch.setattr(d._wake_event, "wait", _wait)
        d.start()
        try:
            assert _poll_until(lambda: len(timeouts) >= 1, timeout=2.0)
            assert timeouts[0] == pytest.approx(121.0)
        finally:
            d.shutdown(timeout=2.0)

    def test_wait_out_interval_runs_the_hook_and_keeps_the_same_deadline(self, monkeypatch):
        """Each early wake runs the scheduled-login hook, and the next wait is
        sized from the ORIGINAL deadline (the hook never restarts the
        interval), so the cadence stays ``interval`` long.

        Driven by a fake clock and a fake ``_wake_event.wait`` that advances
        it, not by real waits: on the loaded 2026-11-28/29 nightlies the
        0.05s waits woke ~0.2s late, the 0.3s interval ran out after one wake
        and the hook ran once
        (docs/known_issues/nightly_platform_and_timing_tests_2026_11.md).
        Binary-exact times (0.5s interval, 0.125s slices) keep the arithmetic
        exact.
        """
        clock = _TestThreadClock()
        monkeypatch.setattr(daemon_runtime, "time", clock)
        d = OrchestratorDaemon()
        asked: list = []

        def _bounded(base):
            asked.append(base)
            return min(base, 0.125)

        monkeypatch.setattr(d, "_bounded_wait_timeout", _bounded)
        waits: list = []

        def _wait(timeout=None):
            assert len(waits) < 50, "_wait_out_interval never reached its deadline"
            waits.append(timeout)
            clock.advance(timeout)
            return False

        monkeypatch.setattr(d._wake_event, "wait", _wait)
        hook_times: list = []

        def _hook(now_utc=None):
            hook_times.append(clock.monotonic())

        hook = mock.MagicMock(side_effect=_hook)
        monkeypatch.setattr(d, "maybe_run_scheduled_robinhood_login", hook)

        t0 = clock.monotonic()
        woke = d._wait_out_interval(0.5)

        assert woke is False
        # Every wait is sized from the one deadline set on entry (a deadline
        # restarted after the hook would ask for 0.5 again and never end).
        assert asked == [0.5, 0.375, 0.25, 0.125]
        assert waits == [0.125, 0.125, 0.125, 0.125]
        # A hook run after each early wake, none after the final one.
        assert hook.call_count == 3
        assert hook_times == [t0 + 0.125, t0 + 0.25, t0 + 0.375]
        assert clock.monotonic() - t0 == 0.5

    def test_wait_out_interval_returns_true_on_wake_event(self):
        d = OrchestratorDaemon()
        d._wake_event.set()
        assert d._wait_out_interval(100.0) is True


class TestLatestAccountSnapshotFetchedAt:
    """The read-only freshness probe behind the scheduled login: newest
    fetched_at across the DB and JSON-cache tiers; never logs in, never
    raises."""

    def _fake_store(self, snap):
        class _Store:
            def __init__(self, *a, **k):
                pass

            def latest_account_snapshot(self):
                if isinstance(snap, Exception):
                    raise snap
                return snap

        return _Store

    def test_returns_the_newer_of_the_two_tiers(self, monkeypatch):
        older = datetime(2026, 9, 28, 10, 0, tzinfo=timezone.utc)
        newer = datetime(2026, 9, 28, 13, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(
            "data.historical_store.HistoricalStore",
            self._fake_store(mock.Mock(fetched_at=older)),
        )
        monkeypatch.setattr(
            "data.robinhood_portfolio._read_cache", lambda: mock.Mock(fetched_at=newer)
        )
        assert daemon_runtime._latest_account_snapshot_fetched_at() == newer

    def test_naive_timestamp_is_treated_as_utc(self, monkeypatch):
        naive = datetime(2026, 9, 28, 13, 0)
        monkeypatch.setattr("data.historical_store.HistoricalStore", self._fake_store(None))
        monkeypatch.setattr(
            "data.robinhood_portfolio._read_cache", lambda: mock.Mock(fetched_at=naive)
        )
        assert daemon_runtime._latest_account_snapshot_fetched_at() == naive.replace(
            tzinfo=timezone.utc
        )

    def test_none_when_both_tiers_fail_or_are_empty(self, monkeypatch):
        monkeypatch.setattr(
            "data.historical_store.HistoricalStore", self._fake_store(RuntimeError("db"))
        )

        def boom():
            raise OSError("cache")

        monkeypatch.setattr("data.robinhood_portfolio._read_cache", boom)
        assert daemon_runtime._latest_account_snapshot_fetched_at() is None




class TestReviewFixesDaemonBottlenecks:
    """Regression tests for the daemon bottleneck/bug review fixes."""

    def test_thread_start_failure_releases_single_flight_slot(self, monkeypatch):
        d = OrchestratorDaemon()

        class _BoomThread:
            def __init__(self, *a, **kw):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        monkeypatch.setattr(daemon_runtime.threading, "Thread", _BoomThread)
        with pytest.raises(RuntimeError):
            d.trigger_run(reason="manual")
        assert d.is_running is False
        last = d.last_result
        assert last is not None and last.state == RunState.FAILED

    def test_failed_settings_apply_is_retried_next_tick(self, monkeypatch, tmp_path):
        store = tmp_path / "runtime_flags.json"
        store.write_text("{}")
        d = OrchestratorDaemon()
        calls = []

        def _apply(_settings, path=None):
            calls.append(path)
            if len(calls) == 1:
                raise ValueError("transient")
            return mock.MagicMock(applied={})

        monkeypatch.setattr(daemon_runtime.runtime_flags, "apply_overrides", _apply)
        assert d.maybe_refresh_settings(path=store) is None  # first apply failed
        d.maybe_refresh_settings(path=store)  # same file content: must retry
        assert len(calls) == 2


class _ObservingRunHistoryStore:
    """Hand-written stand-in for RunHistoryStore whose record_run captures
    what the daemon looks like at the moment the durable write happens."""

    def __init__(self, daemon):
        self._daemon = daemon
        self.observed: list[dict] = []

    def record_run(self, record):
        self.observed.append({
            "is_running": self._daemon.is_running,
            "published_state": self._daemon.get_run(record.run_id).state,
            "record_state": record.state,
        })


class TestReviewRound2Lifecycle:
    """2026-11-22 review, round 2: warm engines rebuilt when a cycle leaves
    threads behind, run slot freed before the SQLite write, the unused
    _worker_threads dict removed, and runs served before start()."""

    def test_engines_rebuilt_when_threads_are_left_alive(self, monkeypatch, caplog):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            old_engines, old_data_engine = d._engines, d._data_engine
            monkeypatch.setattr(d, "_join_cycle_threads", lambda run_id, prefix: 2)
            with caplog.at_level("WARNING"):
                d.trigger_run(reason="manual")
                assert _poll_until(lambda: not d.is_running, timeout=3.0)
            assert d._engines is not None
            assert d._engines is not old_engines
            assert d._data_engine is not old_data_engine
            rebuilt = [r for r in caplog.records if "rebuilt the warm engines" in r.getMessage()]
            assert len(rebuilt) == 1
            assert "2 worker thread(s)" in rebuilt[0].getMessage()
            assert d.status()["engines_warm"] is True
        finally:
            d.shutdown(timeout=2.0)

    @pytest.mark.parametrize("alive", [0, None])
    def test_engines_not_rebuilt_when_no_threads_or_unknown(self, monkeypatch, caplog, alive):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            old_engines, old_data_engine = d._engines, d._data_engine
            monkeypatch.setattr(d, "_join_cycle_threads", lambda run_id, prefix: alive)
            with caplog.at_level("WARNING"):
                d.trigger_run(reason="manual")
                assert _poll_until(lambda: not d.is_running, timeout=3.0)
            assert d._engines is old_engines
            assert d._data_engine is old_data_engine
            assert "rebuilt the warm engines" not in caplog.text
        finally:
            d.shutdown(timeout=2.0)

    def test_rebuild_failure_drops_engines_and_still_frees_the_slot(self, monkeypatch, caplog):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            assert d._engines is not None

            def _boom(cls, *, data_engine=None):
                raise RuntimeError("engine build exploded")

            monkeypatch.setattr(main_orchestrator.EngineContext, "build", classmethod(_boom))
            monkeypatch.setattr(d, "_join_cycle_threads", lambda run_id, prefix: 1)
            with caplog.at_level("ERROR"):
                result = d.trigger_run(reason="manual")
                assert _poll_until(lambda: not d.is_running, timeout=3.0)
            assert d._engines is None
            assert d.status()["engines_warm"] is False
            assert d.get_run(result.run_id).state == RunState.SUCCEEDED
            assert "rebuilding them failed" in caplog.text
            # The slot is free: a new run is accepted, not ALREADY_RUNNING.
            again = d.trigger_run(reason="manual")
            assert again.outcome == TriggerOutcome.ACCEPTED
            assert _poll_until(lambda: not d.is_running, timeout=3.0)
        finally:
            d.shutdown(timeout=2.0)

    def test_real_leftover_thread_triggers_rebuild(self, monkeypatch):
        """End to end: a step whose thread outlives the join budget makes
        the daemon swap in fresh warm engines for the next cycle."""
        import asyncio

        monkeypatch.setattr(settings, "DAEMON_CYCLE_THREAD_JOIN_SECONDS", 0.1, raising=False)
        release = threading.Event()

        async def _wedged_body(*_a, **_k):
            try:
                await asyncio.wait_for(asyncio.to_thread(release.wait, 30), timeout=0.05)
            except (asyncio.TimeoutError, TimeoutError):
                pass

        monkeypatch.setattr(main_orchestrator, "_main_body", _wedged_body)
        d = OrchestratorDaemon()
        d.start()
        try:
            old_engines = d._engines
            d.trigger_run(reason="manual")
            assert _poll_until(lambda: not d.is_running, timeout=5.0)
            assert d._engines is not None and d._engines is not old_engines
        finally:
            release.set()
            d.shutdown(timeout=2.0)

    def test_run_cycle_coroutine_reports_alive_count_and_propagates_exceptions(self):
        d = OrchestratorDaemon()

        async def _raises():
            raise ValueError("cycle bug")

        report: dict = {}
        with pytest.raises(ValueError, match="cycle bug"):
            d._run_cycle_coroutine("run-abc", _raises(), join_report=report)
        assert report == {"threads_left_alive": 0}

    def test_join_cycle_threads_returns_none_when_unmeasurable(self, monkeypatch):
        d = OrchestratorDaemon()

        def _broken_enumerate():
            raise RuntimeError("cannot enumerate")

        monkeypatch.setattr(daemon_runtime.threading, "enumerate", _broken_enumerate)
        assert d._join_cycle_threads("run-abc", "no-such-prefix") is None

    def test_slot_released_before_the_db_write(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        try:
            store = _ObservingRunHistoryStore(d)
            d._run_history_store = store
            d.trigger_run(reason="manual")
            assert _poll_until(lambda: len(store.observed) == 1, timeout=3.0)
            seen = store.observed[0]
            assert seen["is_running"] is False
            assert seen["published_state"] == RunState.SUCCEEDED == seen["record_state"]
        finally:
            d.shutdown(timeout=2.0)

    def test_shutdown_waits_for_in_flight_history_write(self, monkeypatch):
        """The slot is freed before record_run; shutdown() must still wait
        for that write so os._exit cannot drop the run's pipeline_runs row."""
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        entered = threading.Event()
        release = threading.Event()
        written = []

        class _SlowStore:
            def record_run(self, record):
                entered.set()
                release.wait(5.0)
                written.append(record.run_id)

        d._run_history_store = _SlowStore()
        d.trigger_run(reason="manual")
        assert entered.wait(3.0)
        assert not d.is_running
        threading.Timer(0.3, release.set).start()
        t0 = time.monotonic()
        d.shutdown(timeout=3.0)
        assert written, "shutdown returned before the history write finished"
        assert time.monotonic() - t0 >= 0.25
        assert d._pending_history_writes == 0

    def test_shutdown_history_wait_honors_budget(self, monkeypatch, caplog):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon()
        d.start()
        entered = threading.Event()
        release = threading.Event()

        class _StuckStore:
            def record_run(self, record):
                entered.set()
                release.wait(5.0)

        d._run_history_store = _StuckStore()
        d.trigger_run(reason="manual")
        assert entered.wait(3.0)
        try:
            t0 = time.monotonic()
            with caplog.at_level("WARNING"):
                d.shutdown(timeout=0.3)
            assert time.monotonic() - t0 < 1.0
            assert "run-history write was still in flight" in caplog.text
        finally:
            release.set()

    def test_worker_threads_dict_is_gone(self):
        d = OrchestratorDaemon()
        assert not hasattr(d, "_worker_threads")

    def test_run_before_start_uses_its_own_engines(self, monkeypatch):
        """The Control API is served before start(); a run triggered then
        passes engines=None so _main_body builds its own."""
        seen: dict = {}

        async def _record(*_a, **kw):
            seen.update(kw)

        monkeypatch.setattr(main_orchestrator, "_main_body", _record)
        d = OrchestratorDaemon()
        try:
            assert d.status()["engines_warm"] is False
            result = d.trigger_run(reason="manual")
            assert result.outcome == TriggerOutcome.ACCEPTED
            assert _poll_until(lambda: not d.is_running, timeout=3.0)
            assert seen["engines"] is None
            assert d.get_run(result.run_id).state == RunState.SUCCEEDED
        finally:
            d.shutdown(timeout=2.0)

    def test_set_interval_before_start_does_not_start_a_second_timer(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        d = OrchestratorDaemon(interval_seconds=3600)
        created = []
        real_new_timer_thread = d._new_timer_thread

        def _counting_new_timer_thread():
            thread = real_new_timer_thread()
            created.append(thread)
            return thread

        monkeypatch.setattr(d, "_new_timer_thread", _counting_new_timer_thread)
        try:
            d.set_interval(3600)
            first = d._timer_thread
            assert first is not None
            d.start()
            assert d._timer_thread is first
            assert created == [first]
        finally:
            d.shutdown(timeout=2.0)


class TestDaemonReviewFixesTimerAndSettings:
    """2026-11-22 daemon review: overrun-loop stall check, unchanged-interval
    re-apply, cross-process store deletes, lazy TrendsStore, the tracked
    Google Trends universe, and background/once-per-tick periodic checks."""

    def test_overrun_wait_keeps_starting_the_stall_check(self, monkeypatch):
        """While an interval cycle is still in flight (possibly wedged), each
        poll of _wait_for_interval_overrun must start the stall check, or the
        stall alert never fires from an interval-only daemon."""
        monkeypatch.setattr(daemon_runtime, "_INTERVAL_OVERRUN_POLL_SECONDS", 0.01)
        polls = {"stall": 0, "trends": 0}
        deadline = time.monotonic() + 2.0  # bounded: a regression fails, never hangs

        class _RunningDaemon(OrchestratorDaemon):
            @property
            def is_running(self) -> bool:  # hand-written fake, not a MagicMock
                return polls["stall"] < 3 and time.monotonic() < deadline

        d = _RunningDaemon()
        d._run_history["r1"] = daemon_runtime.RunRecord(
            run_id="r1", state=RunState.RUNNING,
            started_at=datetime.now(timezone.utc), finished_at=None,
            duration_seconds=None, error=None, reason="interval",
        )
        monkeypatch.setattr(
            d, "_start_background_stall_check",
            lambda: polls.__setitem__("stall", polls["stall"] + 1),
        )
        monkeypatch.setattr(
            d, "_start_background_google_trends_refresh",
            lambda: polls.__setitem__("trends", polls["trends"] + 1),
        )
        monkeypatch.setattr(d, "maybe_run_scheduled_robinhood_login", lambda: None)

        assert d._wait_for_interval_overrun("r1") is True
        assert polls["stall"] == 3
        assert polls["trends"] == 3

    def test_unchanged_interval_reapply_does_not_wake_the_timer(self, tmp_path, monkeypatch):
        """apply_overrides reports every valid store key as applied, so a store
        write of an unrelated key re-reports the same interval; that must not
        call set_interval (which sets _wake_event and restarts the wait)."""
        monkeypatch.setattr(settings, "KELLY_FRACTION", settings.KELLY_FRACTION)
        monkeypatch.setattr(
            settings, "ORCHESTRATOR_INTERVAL_SECONDS", settings.ORCHESTRATOR_INTERVAL_SECONDS
        )
        d = OrchestratorDaemon(interval_seconds=300)
        store = _write_store(tmp_path, {"ORCHESTRATOR_INTERVAL_SECONDS": 300, "KELLY_FRACTION": 0.6})
        report = d.maybe_refresh_settings(path=store)
        assert report.applied["ORCHESTRATOR_INTERVAL_SECONDS"] == 300
        assert not d._wake_event.is_set()

        _write_store(tmp_path, {"ORCHESTRATOR_INTERVAL_SECONDS": 300, "KELLY_FRACTION": 0.65})
        report = d.maybe_refresh_settings(path=store)
        assert report.applied["KELLY_FRACTION"] == 0.65
        assert not d._wake_event.is_set()
        assert d._timer_thread is None  # set_interval never ran

    def test_deleted_store_key_reverts_to_baseline(self, tmp_path, monkeypatch):
        """A key another process deletes from the store reverts to its fresh
        Settings() (.env/default) value instead of keeping the stale override."""
        monkeypatch.setattr(settings, "KELLY_FRACTION", settings.KELLY_FRACTION)
        monkeypatch.setattr(settings, "KELLY_CAP", settings.KELLY_CAP)
        monkeypatch.setattr(daemon_runtime.runtime_flags, "real_environment_keys", lambda: frozenset())
        baseline = type(settings)().KELLY_FRACTION
        override = 0.55 if baseline != 0.55 else 0.6

        d = OrchestratorDaemon()
        store = _write_store(tmp_path, {"KELLY_FRACTION": override, "KELLY_CAP": 0.15})
        d.maybe_refresh_settings(path=store)
        assert settings.KELLY_FRACTION == override

        # Another process deletes KELLY_FRACTION; KELLY_CAP stays (and the
        # rewrite differs in size, so the stat check sees a change).
        _write_store(tmp_path, {"KELLY_CAP": 0.155})
        d.maybe_refresh_settings(path=store)
        assert settings.KELLY_FRACTION == baseline
        assert settings.KELLY_CAP == 0.155

    def test_deleted_interval_key_reverts_through_set_interval(self, tmp_path, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(
            settings, "ORCHESTRATOR_INTERVAL_SECONDS", settings.ORCHESTRATOR_INTERVAL_SECONDS
        )
        monkeypatch.setattr(settings, "KELLY_FRACTION", settings.KELLY_FRACTION)
        monkeypatch.setattr(daemon_runtime.runtime_flags, "real_environment_keys", lambda: frozenset())
        baseline = type(settings)().ORCHESTRATOR_INTERVAL_SECONDS
        override = 600 if baseline != 600 else 900
        # Setting the interval wakes the timer thread, which runs its own
        # maybe_refresh_settings(). That concurrent refresh can claim the new
        # store stat first, so this test's call returns before the revert
        # lands (flaky). Keep the timer from refreshing; this test drives
        # every refresh itself.
        monkeypatch.setattr(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", False)
        d = OrchestratorDaemon(interval_seconds=0)
        d.start()
        try:
            store = _write_store(tmp_path, {"ORCHESTRATOR_INTERVAL_SECONDS": override})
            d.maybe_refresh_settings(path=store)
            assert d.status()["interval_seconds"] == override

            _write_store(tmp_path, {"KELLY_FRACTION": 0.5})
            d.maybe_refresh_settings(path=store)
            assert settings.ORCHESTRATOR_INTERVAL_SECONDS == baseline
            assert d.status()["interval_seconds"] == baseline
        finally:
            d.shutdown(timeout=2.0)

    def test_trends_store_is_built_once_across_passes(self, monkeypatch):
        import data.trends_store as trends_store_mod

        monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
        built: list = []

        class _FakeTrendsStore:
            def __init__(self, *a, **kw):
                built.append(self)

            def last_attempts(self):
                return {}

        monkeypatch.setattr(trends_store_mod, "TrendsStore", _FakeTrendsStore)
        d = OrchestratorDaemon()
        monkeypatch.setattr(d, "_google_trends_universe", lambda: [])
        d.maybe_refresh_google_trends()
        d.maybe_refresh_google_trends()
        assert len(built) == 1
        assert d._trends_store is built[0]

    def test_trends_universe_uses_build_universe_detailed_with_agentic_holdings(self, monkeypatch):
        import data.robinhood_portfolio as rh_portfolio
        import pipeline.advisory_inputs as advisory_inputs

        snapshot_calls: list = []

        def _fake_snapshot(*a, **kw):
            snapshot_calls.append(kw)
            return None

        monkeypatch.setattr(rh_portfolio, "fetch_account_snapshot", _fake_snapshot)
        monkeypatch.setattr(advisory_inputs, "_agentic_held_symbols", lambda: {"AGNTX"})
        seen: list = []
        real_build = advisory_inputs.build_universe_detailed

        def _spy_build(snapshot, **kw):
            seen.append(snapshot)
            return real_build(snapshot, **kw)

        monkeypatch.setattr(advisory_inputs, "build_universe_detailed", _spy_build)
        universe = OrchestratorDaemon()._google_trends_universe()
        assert "AGNTX" in universe
        assert seen == [None]
        assert snapshot_calls == [{"allow_live_fetch": False}]

    def test_trends_universe_falls_back_to_default_tickers_when_empty(self, monkeypatch):
        import pipeline.advisory_inputs as advisory_inputs

        class _EmptyBuild:
            symbols: list = []

        monkeypatch.setattr(advisory_inputs, "build_universe_detailed", lambda *a, **k: _EmptyBuild())
        monkeypatch.setattr(settings, "DEFAULT_TICKERS", ["SPY", "QQQ"])
        assert OrchestratorDaemon()._google_trends_universe() == ["SPY", "QQQ"]

    def test_timer_runs_weekly_digest_on_a_background_thread(self, monkeypatch):
        _fast_ok_main_body(monkeypatch)
        monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", True)
        monkeypatch.setattr(daemon_runtime, "_PARKED_TIMER_POLL_SECONDS", 0.05)
        thread_names: list = []
        d = OrchestratorDaemon()
        monkeypatch.setattr(
            d, "maybe_dispatch_weekly_digest",
            lambda: thread_names.append(threading.current_thread().name),
        )
        d.start()
        try:
            assert _poll_until(lambda: len(thread_names) >= 1, timeout=3.0)
        finally:
            d.shutdown(timeout=2.0)
        assert thread_names[0] == "OrchestratorDaemon-weekly-digest"
        assert "OrchestratorDaemon-timer" not in thread_names

    def test_after_wait_block_only_refreshes_settings_before_trigger(self, monkeypatch):
        """With interval > 0 the periodic checks ran at the loop top; between
        the interval wait and the trigger only the settings refresh runs."""
        monkeypatch.setattr(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", True)
        monkeypatch.setattr(daemon_runtime, "is_automatic_run_gated", lambda *a, **k: False)
        events: list = []
        d = OrchestratorDaemon(interval_seconds=300)

        def _rec(name):
            return lambda *a, **k: events.append(name)

        monkeypatch.setattr(d, "maybe_refresh_settings", _rec("settings"))
        monkeypatch.setattr(d, "_start_background_google_trends_refresh", _rec("trends"))
        monkeypatch.setattr(d, "_start_background_weekly_digest", _rec("digest"))
        monkeypatch.setattr(d, "maybe_dispatch_weekly_digest", _rec("digest_sync"))
        monkeypatch.setattr(d, "_start_background_stall_check", _rec("stall"))
        monkeypatch.setattr(d, "maybe_alert_on_pipeline_stall", _rec("stall_sync"))
        monkeypatch.setattr(d, "maybe_run_scheduled_robinhood_login", _rec("login"))

        def _wait(_interval):
            events.append("wait")
            return False

        def _trigger(**kw):
            events.append("trigger")
            d._stop_event.set()
            return daemon_runtime.TriggerResult(outcome=TriggerOutcome.ACCEPTED, run_id="x")

        monkeypatch.setattr(d, "_wait_out_interval", _wait)
        monkeypatch.setattr(d, "trigger_run", _trigger)
        d._timer_loop()

        assert events == ["settings", "trends", "digest", "stall", "login", "wait", "settings", "trigger"]
        assert "digest_sync" not in events and "stall_sync" not in events


def test_finbert_preload_skips_synthetic_data_and_disabled_flag(monkeypatch):
    """Review 2026-11-23: start() preloads FinBERT on a background thread so
    the first cycle doesn't pay the load. It must not start on synthetic data
    (tests, mock runs) or when FINBERT_ENABLED is off."""
    import threading as _threading

    import data_engine as _de
    from desktop import daemon_runtime as dr
    from settings import settings as _settings

    started = []
    monkeypatch.setattr(_threading.Thread, "start", lambda self: started.append(self.name))
    fake = type("D", (), {})()
    fake._data_engine = object()

    monkeypatch.setattr(_settings, "FINBERT_ENABLED", True)
    monkeypatch.setattr(_de, "is_synthetic_provider", lambda e: True)
    dr.OrchestratorDaemon._start_finbert_preload(fake)
    assert started == []

    monkeypatch.setattr(_de, "is_synthetic_provider", lambda e: False)
    monkeypatch.setattr(_settings, "FINBERT_ENABLED", False)
    dr.OrchestratorDaemon._start_finbert_preload(fake)
    assert started == []

    monkeypatch.setattr(_settings, "FINBERT_ENABLED", True)
    dr.OrchestratorDaemon._start_finbert_preload(fake)
    assert started == ["finbert-preload"]
