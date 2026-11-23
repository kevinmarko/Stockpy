"""
tests/test_daemon_timer_anchor_last_run.py
==========================================
The daemon's first interval wait after (re)start is anchored to the last
cycle's persisted start time (``OUTPUT_DIR/progress.json``), so restarting
the daemon no longer resets the interval countdown
(docs/known_issues/daemon_timer_reset_on_restart_2026_11.md).

Rule under test (``OrchestratorDaemon._anchored_first_interval_wait``)::

    first_wait = clamp(interval - (now - last.started_at),
                       low=min(60s, interval), high=interval)

missing / corrupt / naive / unparseable / future-dated -> full interval.

Every wait is measured from the timer's last tick (``_last_tick``, monotonic),
seeded once from that anchor and moved when a wait runs out
(``_next_interval_wait``)::

    wait = clamp(interval - (mono_now - _last_tick), min(60s, interval), interval)

so an early wake (``set_interval`` with a new value) never restarts the
countdown, and ``set_interval`` with the same value does not wake at all.

Fully offline. Uses the real ``OrchestratorDaemon`` with hand-written
recorders (no MagicMock stand-ins for the daemon, whose ``is_running`` /
``last_result`` are properties -- see tests/test_control_api.py's guard).
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import desktop.daemon_runtime as daemon_runtime
import main_orchestrator
from desktop.daemon_runtime import OrchestratorDaemon, TriggerOutcome, TriggerResult
from desktop.run_history_store import RunHistoryStore
from reporting.progress import PROGRESS_FILENAME, read_last_cycle_started_at
from settings import settings
from tests._db_isolation import redirect_class_to_memory_db

NOW = datetime(2026, 11, 20, 15, 10, 0, tzinfo=timezone.utc)  # 10:10 ET
HOUR = 3600.0


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _offline_daemon(monkeypatch):
    monkeypatch.setattr(daemon_runtime.data_engine, "live_data_configured", lambda: False)
    monkeypatch.setattr(
        main_orchestrator.EngineContext, "build",
        classmethod(lambda cls, *, data_engine=None: cls()),
    )

    async def _fake_body(*_a, **_k):
        return None

    monkeypatch.setattr(main_orchestrator, "_main_body", _fake_body)
    # Keep the timer loop's per-wake hooks inert and the gate open.
    monkeypatch.setattr(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", False)
    monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_ENABLED", False)
    monkeypatch.setattr(
        "desktop.daemon_runtime.is_automatic_run_gated",
        lambda now_utc, extended_hours_only: False,
    )
    with redirect_class_to_memory_db(RunHistoryStore):
        yield


@pytest.fixture
def out_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    return tmp_path


def _write_progress(out_dir, *, started_at, state: str = "succeeded") -> None:
    payload = {
        "run_id": None, "state": state, "stage": "snapshot", "stage_index": 5,
        "stage_total": 6, "symbols_done": 36, "symbols_total": 36,
        "percent": 100.0, "message": state,
        "started_at": started_at,
        "updated_at": started_at,
    }
    (out_dir / PROGRESS_FILENAME).write_text(json.dumps(payload), encoding="utf-8")


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _poll_until(predicate, *, timeout: float = 3.0, interval: float = 0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return False


class _FakeClock:
    """Hand-written monotonic clock patched over ``daemon_runtime._monotonic``."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = _FakeClock()
    monkeypatch.setattr(daemon_runtime, "_monotonic", fake)
    return fake


class _WaitRecorder:
    """Hand-written stand-in for ``OrchestratorDaemon._wait_out_interval``.

    Records each requested wait. ``script`` gives the return value per call
    (False = the wait ran out, True = woken early); once the script is used
    up the daemon is stopped so the loop exits. With a ``clock``, a wait that
    runs out advances it by the wait, and an early wake by ``wake_after``.
    """

    def __init__(self, daemon: OrchestratorDaemon, script: list[bool], *,
                 clock: "_FakeClock | None" = None, wake_after: float = 0.0) -> None:
        self._daemon = daemon
        self._script = list(script)
        self._clock = clock
        self._wake_after = wake_after
        self.waits: list[float] = []

    def __call__(self, interval: float) -> bool:
        self.waits.append(interval)
        if self._script:
            woken = self._script.pop(0)
            if self._clock is not None:
                self._clock.advance(self._wake_after if woken else interval)
            return woken
        self._daemon._stop_event.set()
        return True


class _TriggerRecorder:
    def __init__(self) -> None:
        self.reasons: list[str] = []

    def __call__(self, *, reason: str = "manual", mode: str = "full") -> TriggerResult:
        self.reasons.append(reason)
        return TriggerResult(outcome=TriggerOutcome.ACCEPTED, run_id=f"r{len(self.reasons)}")


# ---------------------------------------------------------------------------
# The rule itself
# ---------------------------------------------------------------------------


class TestAnchoredFirstWait:
    def test_recent_last_run_shortens_the_first_wait(self, out_dir):
        _write_progress(out_dir, started_at=_iso(NOW - timedelta(minutes=10)))
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == pytest.approx(HOUR - 600)

    def test_old_last_run_is_clamped_to_the_floor(self, out_dir):
        _write_progress(out_dir, started_at=_iso(NOW - timedelta(hours=3)))
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == pytest.approx(60.0)

    def test_just_past_due_is_clamped_to_the_floor(self, out_dir):
        _write_progress(out_dir, started_at=_iso(NOW - timedelta(seconds=3590)))
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == pytest.approx(60.0)

    def test_floor_never_exceeds_the_interval(self, out_dir):
        _write_progress(out_dir, started_at=_iso(NOW - timedelta(hours=3)))
        d = OrchestratorDaemon(interval_seconds=1)
        assert d._anchored_first_interval_wait(1, now_utc=NOW) == pytest.approx(1.0)

    def test_no_progress_file_is_the_full_interval(self, out_dir):
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == HOUR

    @pytest.mark.parametrize("content", ["{not json", "", "   ", "[1, 2]", "null"])
    def test_corrupt_file_is_the_full_interval(self, out_dir, content):
        (out_dir / PROGRESS_FILENAME).write_text(content, encoding="utf-8")
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == HOUR

    @pytest.mark.parametrize("started_at", ["yesterday-ish", "", None, 12345, "2026-11-20T15:00:00"])
    def test_unparseable_missing_or_naive_started_at_is_the_full_interval(self, out_dir, started_at):
        # A naive timestamp is not guessed at: the writer always writes aware UTC.
        _write_progress(out_dir, started_at=started_at)
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == HOUR

    def test_future_dated_started_at_is_the_full_interval(self, out_dir):
        _write_progress(out_dir, started_at=_iso(NOW + timedelta(minutes=5)))
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == HOUR

    def test_stale_running_state_from_a_killed_process_anchors(self, out_dir):
        # A cycle SIGTERMed 12 minutes in is retried ~48 minutes later, not
        # right away (no restart storm) and not an hour+ later.
        _write_progress(out_dir, started_at=_iso(NOW - timedelta(minutes=12)), state="running")
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == pytest.approx(48 * 60)

    def test_non_utc_offset_is_compared_correctly(self, out_dir):
        et = timezone(timedelta(hours=-5))
        _write_progress(out_dir, started_at=_iso((NOW - timedelta(minutes=20)).astimezone(et)))
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == pytest.approx(HOUR - 1200)

    def test_reader_failure_is_the_full_interval(self, out_dir, monkeypatch):
        def _boom(*_a, **_k):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(daemon_runtime, "read_last_cycle_started_at", _boom)
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._anchored_first_interval_wait(3600, now_utc=NOW) == HOUR


class TestReadLastCycleStartedAt:
    def test_returns_aware_utc(self, out_dir):
        et = timezone(timedelta(hours=-5))
        _write_progress(out_dir, started_at=_iso(NOW.astimezone(et)))
        got = read_last_cycle_started_at()
        assert got == NOW
        assert got.utcoffset() == timedelta(0)

    def test_missing_dir_is_none(self, tmp_path):
        assert read_last_cycle_started_at(tmp_path / "nope") is None


# ---------------------------------------------------------------------------
# The timer loop
# ---------------------------------------------------------------------------


class TestTimerLoopUsesTheAnchor:
    def test_only_the_first_wait_is_anchored(self, out_dir, monkeypatch, clock):
        _write_progress(out_dir, started_at=_iso(datetime.now(timezone.utc) - timedelta(minutes=10)))
        d = OrchestratorDaemon(interval_seconds=3600)
        waits = _WaitRecorder(d, script=[False, False], clock=clock)
        triggers = _TriggerRecorder()
        monkeypatch.setattr(d, "_wait_out_interval", waits)
        monkeypatch.setattr(d, "trigger_run", triggers)
        d._timer_loop()  # runs synchronously until the recorder stops it
        assert len(waits.waits) == 3
        assert waits.waits[0] == pytest.approx(HOUR - 600, abs=5)
        assert waits.waits[1] == 3600  # second wait: full interval, unchanged
        assert waits.waits[2] == 3600
        assert triggers.reasons == ["interval", "interval"]

    def test_no_progress_file_first_wait_is_the_full_interval(self, out_dir, monkeypatch, clock):
        d = OrchestratorDaemon(interval_seconds=3600)
        waits = _WaitRecorder(d, script=[False], clock=clock)
        monkeypatch.setattr(d, "_wait_out_interval", waits)
        monkeypatch.setattr(d, "trigger_run", _TriggerRecorder())
        d._timer_loop()
        assert waits.waits == [3600, 3600]

    def test_early_wake_keeps_the_anchor_until_a_wait_completes(self, out_dir, monkeypatch, clock):
        # A wake right after start (set_interval, or a runtime-flags refresh)
        # must not reset the countdown: the re-wait is only the remainder.
        _write_progress(out_dir, started_at=_iso(datetime.now(timezone.utc) - timedelta(minutes=10)))
        d = OrchestratorDaemon(interval_seconds=3600)
        waits = _WaitRecorder(d, script=[True, False], clock=clock, wake_after=100)
        monkeypatch.setattr(d, "_wait_out_interval", waits)
        monkeypatch.setattr(d, "trigger_run", _TriggerRecorder())
        d._timer_loop()
        assert waits.waits[0] == pytest.approx(HOUR - 600, abs=5)
        assert waits.waits[1] == pytest.approx(HOUR - 700, abs=5)
        assert waits.waits[2] == 3600

    def test_early_wake_after_a_completed_wait_does_not_restart_the_countdown(
        self, out_dir, monkeypatch, clock
    ):
        # The pre-fix bug: after the first completed wait every early wake
        # waited a FULL interval from the wake.
        d = OrchestratorDaemon(interval_seconds=3600)
        waits = _WaitRecorder(d, script=[False, True, True, False], clock=clock, wake_after=1000)
        monkeypatch.setattr(d, "_wait_out_interval", waits)
        monkeypatch.setattr(d, "trigger_run", _TriggerRecorder())
        d._timer_loop()
        assert waits.waits == [3600, 3600, 2600, 1600, 3600]

    def test_market_hours_gate_still_skips_an_anchored_due_run(self, out_dir, monkeypatch, clock):
        _write_progress(out_dir, started_at=_iso(datetime.now(timezone.utc) - timedelta(hours=3)))
        monkeypatch.setattr(
            "desktop.daemon_runtime.is_automatic_run_gated",
            lambda now_utc, extended_hours_only: True,
        )
        d = OrchestratorDaemon(interval_seconds=3600)
        # A gated tick still counts as a tick: the next wait is a full
        # interval from it, not the 60s floor again.
        waits = _WaitRecorder(d, script=[False], clock=clock)
        triggers = _TriggerRecorder()
        monkeypatch.setattr(d, "_wait_out_interval", waits)
        monkeypatch.setattr(d, "trigger_run", triggers)
        d._timer_loop()
        assert waits.waits == [pytest.approx(60.0), 3600]
        assert triggers.reasons == []

    def test_parked_interval_never_reads_the_anchor(self, out_dir, monkeypatch):
        calls: list[float] = []

        def _record(self_, interval, now_utc=None):
            calls.append(interval)
            return float(interval)

        monkeypatch.setattr(OrchestratorDaemon, "_anchored_first_interval_wait", _record)
        d = OrchestratorDaemon(interval_seconds=0)
        original_wait = d._wake_event.wait

        def _wait(timeout=None):
            d._stop_event.set()
            return original_wait(0)

        monkeypatch.setattr(d._wake_event, "wait", _wait)
        d._timer_loop()
        assert calls == []


class TestTimerThreadEndToEnd:
    def test_restart_long_after_last_run_fires_an_interval_cycle_early(self, out_dir, monkeypatch):
        # interval=3600 would never fire inside this test without the anchor.
        monkeypatch.setattr(daemon_runtime, "_FIRST_INTERVAL_WAIT_FLOOR_SECONDS", 0.2)
        _write_progress(out_dir, started_at=_iso(datetime.now(timezone.utc) - timedelta(hours=2)))
        d = OrchestratorDaemon(interval_seconds=3600)
        d.start()
        try:
            fired = _poll_until(
                lambda: any(
                    d.get_run(rid) is not None and d.get_run(rid).reason == "interval"
                    for rid in list(d._run_order)
                ),
                timeout=5.0,
            )
            assert fired, "anchored first wait did not fire an interval cycle"
        finally:
            d.shutdown(timeout=3.0)

    def test_set_interval_during_the_anchored_first_wait_still_wakes(self, out_dir, monkeypatch):
        _write_progress(out_dir, started_at=_iso(datetime.now(timezone.utc) - timedelta(minutes=5)))
        d = OrchestratorDaemon(interval_seconds=3600)
        seen: list[float] = []
        second_wait_started = threading.Event()
        original = d._wait_out_interval

        def _recording_wait(interval):
            seen.append(interval)
            if len(seen) >= 2:
                second_wait_started.set()
            return original(interval)

        monkeypatch.setattr(d, "_wait_out_interval", _recording_wait)
        d.start()
        try:
            assert _poll_until(lambda: len(seen) >= 1, timeout=3.0)
            assert seen[0] == pytest.approx(HOUR - 300, abs=5)
            d.set_interval(600)
            assert second_wait_started.wait(timeout=3.0), "set_interval did not wake the anchored wait"
            # Still anchored (no wait has completed yet), now on the NEW interval.
            assert seen[1] == pytest.approx(300, abs=5)
        finally:
            d.shutdown(timeout=3.0)
        assert d._timer_thread is None or not d._timer_thread.is_alive()


# ---------------------------------------------------------------------------
# set_interval: no wake on an unchanged value; new value measured from the tick
# ---------------------------------------------------------------------------


class _AliveThread:
    """Hand-written stand-in for an existing timer thread."""

    def is_alive(self) -> bool:
        return True


class TestSetIntervalWake:
    def test_same_value_with_a_timer_thread_does_not_wake(self, out_dir):
        d = OrchestratorDaemon(interval_seconds=3600)
        d._timer_thread = _AliveThread()
        d._wake_event.clear()
        d.set_interval(3600)
        assert not d._wake_event.is_set()
        assert d._interval_seconds == 3600

    def test_new_value_wakes(self, out_dir):
        d = OrchestratorDaemon(interval_seconds=3600)
        d._timer_thread = _AliveThread()
        d._wake_event.clear()
        d.set_interval(1800)
        assert d._wake_event.is_set()
        assert d._interval_seconds == 1800

    def test_invalid_value_still_raises_and_changes_nothing(self, out_dir):
        d = OrchestratorDaemon(interval_seconds=3600)
        d._timer_thread = _AliveThread()
        d._wake_event.clear()
        with pytest.raises(ValueError):
            d.set_interval(5)
        assert d._interval_seconds == 3600
        assert not d._wake_event.is_set()

    @pytest.mark.parametrize("new_interval, expected_wait", [(1800, 60.0), (7200, 4200.0), (3600, 600.0)])
    def test_change_3000s_after_the_last_tick(self, out_dir, clock, new_interval, expected_wait):
        d = OrchestratorDaemon(interval_seconds=3600)
        d._timer_thread = _AliveThread()
        d._last_tick = clock.now
        clock.advance(3000)
        d.set_interval(new_interval)
        assert d._next_interval_wait(d._interval_seconds) == pytest.approx(expected_wait)

    def test_repeated_saves_do_not_push_the_tick_out(self, out_dir, clock):
        d = OrchestratorDaemon(interval_seconds=3600)
        d._timer_thread = _AliveThread()
        d._last_tick = clock.now
        for _ in range(5):
            clock.advance(600)
            d.set_interval(3600)
        assert d._next_interval_wait(3600) == pytest.approx(600.0)

    def test_seed_comes_from_the_persisted_anchor_once(self, out_dir, clock):
        _write_progress(out_dir, started_at=_iso(datetime.now(timezone.utc) - timedelta(minutes=10)))
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._next_interval_wait(3600) == pytest.approx(HOUR - 600, abs=5)
        # Interval shortened 5 minutes later: measured from the same anchor.
        clock.advance(300)
        assert d._next_interval_wait(1800) == pytest.approx(1800 - 900, abs=5)

    def test_clock_going_backwards_waits_the_full_interval(self, out_dir, clock):
        d = OrchestratorDaemon(interval_seconds=3600)
        d._last_tick = clock.now + 50
        assert d._next_interval_wait(3600) == 3600.0

    def test_seed_uses_the_true_elapsed_not_the_floored_wait(self, out_dir, clock):
        # Last cycle 3 h ago: first wait is the 60 s floor. A change to 7200
        # before that tick must measure from the REAL 3 h, not a fake
        # "interval - 60" tick (which would wait 3660 s).
        _write_progress(out_dir, started_at=_iso(datetime.now(timezone.utc) - timedelta(hours=3)))
        d = OrchestratorDaemon(interval_seconds=3600)
        assert d._next_interval_wait(3600) == pytest.approx(60.0)
        assert d._next_interval_wait(7200) == pytest.approx(60.0)
        assert d._next_interval_wait(14400) == pytest.approx(14400 - 3 * 3600, abs=5)


class TestOverrunReanchorsTheTick:
    def test_next_tick_is_a_full_interval_after_the_delayed_start(self, out_dir, monkeypatch, clock):
        d = OrchestratorDaemon(interval_seconds=600)
        waits = _WaitRecorder(d, script=[False], clock=clock)
        monkeypatch.setattr(d, "_wait_out_interval", waits)

        def _busy_trigger(*, reason="manual", mode="full"):
            return TriggerResult(outcome=TriggerOutcome.ALREADY_RUNNING, run_id="prev")

        def _overrun(run_id):
            clock.advance(400)  # the previous interval cycle ends 400 s after the tick
            return True

        monkeypatch.setattr(d, "trigger_run", _busy_trigger)
        monkeypatch.setattr(d, "_wait_for_interval_overrun", _overrun)
        d._timer_loop()
        # Without the re-anchor the second wait would be 600 - 400 = 200 s.
        assert waits.waits == [600, 600]


class TestParkedThenReenabled:
    def test_reenable_reseeds_from_the_persisted_last_cycle(self, out_dir, monkeypatch, clock):
        # Tick long ago, then parked (interval 0), then a manual run 5 min
        # ago, then re-enabled: wait from the manual run, not the 60 s floor.
        d = OrchestratorDaemon(interval_seconds=0)
        d._last_tick = clock.now - 5 * HOUR
        original_wait = d._wake_event.wait
        calls = {"n": 0}

        def _parked_wait(timeout=None):
            calls["n"] += 1
            d._stop_event.set()
            return original_wait(0)

        monkeypatch.setattr(d._wake_event, "wait", _parked_wait)
        d._timer_loop()
        assert d._last_tick is None
        _write_progress(out_dir, started_at=_iso(datetime.now(timezone.utc) - timedelta(minutes=5)))
        assert d._next_interval_wait(3600) == pytest.approx(HOUR - 300, abs=5)
