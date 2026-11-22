"""Abandoned-cycle flag (pipeline/cycle_abandon.py) and the daemon's bounded
cycle-thread join (DAEMON_CYCLE_THREAD_JOIN_SECONDS).

A timed-out sync step's worker thread cannot be stopped; these tests pin that
it writes nothing once the cycle is abandoned, that the inner runner stops at
the next step, and that the daemon frees its run slot within the configured
budget instead of asyncio.run()'s fixed 300 s join.
"""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone
from unittest import mock

import pytest

from pipeline.base import PipelineStep
from pipeline.context import RunContext
from pipeline.cycle_abandon import (
    ABANDON_REASON_KEY,
    abandon_reason,
    close_cycle,
    cycle_abandon_event,
    is_cycle_abandoned,
    mark_cycle_abandoned,
    propagate_abandon_event,
    should_persist,
)
from pipeline.synthetic_gate import SYNTHETIC_FLAG_KEY
from settings import settings


def _ctx() -> RunContext:
    noop = lambda *a, **kw: None  # noqa: E731
    return RunContext(
        force_account=False,
        started_at=datetime.now(timezone.utc),
        watchlist_file="",
        fetch_account_snapshot_fn=noop,
        build_macro_dto_fn=noop,
        get_provider_fn=noop,
        fetch_bars_fn=noop,
        build_context_extras_fn=noop,
        advisory_evaluate_fn=noop,
    )


# ---------------------------------------------------------------------------
# The flag itself
# ---------------------------------------------------------------------------

class TestCycleAbandonFlag:
    def test_should_persist_covers_all_four_combinations(self):
        for synthetic in (False, True):
            for abandoned in (False, True):
                ctx = _ctx()
                if synthetic:
                    ctx.context_extras[SYNTHETIC_FLAG_KEY] = True
                if abandoned:
                    mark_cycle_abandoned(ctx, "test")
                assert should_persist(ctx) is (not synthetic and not abandoned)

    def test_first_reason_wins_and_mark_is_idempotent(self):
        ctx = _ctx()
        assert abandon_reason(ctx) is None
        mark_cycle_abandoned(ctx, "first")
        mark_cycle_abandoned(ctx, "second")
        close_cycle(ctx, "third")
        assert is_cycle_abandoned(ctx)
        assert abandon_reason(ctx) == "first"
        assert ctx.context_extras[ABANDON_REASON_KEY] == "first"

    def test_inner_context_shares_the_outer_event(self):
        outer, inner = _ctx(), _ctx()
        propagate_abandon_event(inner, cycle_abandon_event(outer))
        assert not is_cycle_abandoned(inner)
        mark_cycle_abandoned(outer, "outer step timed out")
        assert is_cycle_abandoned(inner)
        assert should_persist(inner) is False

    def test_reader_never_raises_on_a_broken_ctx(self):
        assert is_cycle_abandoned(object()) is False
        assert is_cycle_abandoned(None) is False


# ---------------------------------------------------------------------------
# Runners
# ---------------------------------------------------------------------------

class _Recording(PipelineStep):
    def __init__(self, name: str, log: list, hook=None) -> None:
        self.name = name
        self._log = log
        self._hook = hook

    def run(self, ctx) -> None:
        self._log.append(self.name)
        if self._hook is not None:
            self._hook(ctx)


class TestRunners:
    def test_inner_runner_stops_once_the_cycle_is_abandoned(self):
        from pipeline.runner import PipelineRunner

        log: list = []
        ctx = _ctx()
        steps = [
            _Recording("one", log, hook=lambda c: mark_cycle_abandoned(c, "outer timed out")),
            _Recording("two", log),
            _Recording("three", log),
        ]
        PipelineRunner(steps).run(ctx)
        assert log == ["one"]

    def test_timed_out_step_is_marked_abandoned_and_its_late_write_is_skipped(self, monkeypatch):
        from pipeline.runner import AsyncPipelineRunner

        monkeypatch.setattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 0.2, raising=False)
        release = threading.Event()
        done = threading.Event()
        writes: list = []
        ctx = _ctx()

        class _Slow(PipelineStep):
            name = "slow"

            def run(self, c) -> None:
                try:
                    release.wait(10)
                    if should_persist(c):  # the writer's own check, at write time
                        writes.append("late write")
                finally:
                    done.set()

        async def _cycle():
            await AsyncPipelineRunner([_Slow()]).run(ctx)

        loop = asyncio.new_event_loop()
        try:
            with pytest.raises(TimeoutError):
                loop.run_until_complete(_cycle())
            assert is_cycle_abandoned(ctx)
            assert "slow" in (abandon_reason(ctx) or "")
        finally:
            release.set()
            assert done.wait(10)
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
        assert writes == []


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------

class TestWriters:
    def test_forecasting_stops_persisting_once_abandoned_mid_loop(self, monkeypatch):
        """Per-symbol persist flag: symbols after the mark are not forecast."""
        import pandas as pd

        from pipeline.production_steps import ForecastingStep

        calls: list = []
        ctx = _ctx()

        class _FE:
            def generate_forecast(self, row, price, history, **kw):
                calls.append((row["Symbol"], kw.get("persist")))
                if row["Symbol"] == "AAA":
                    mark_cycle_abandoned(ctx, "outer timed out")
                return {}

        ctx.dashboard_df = pd.DataFrame({"Symbol": ["AAA", "BBB", "CCC"], "Price": [10.0, 11.0, 12.0]})
        ctx.symbols = ["AAA", "BBB", "CCC"]
        ctx.engine_context = mock.MagicMock(forecasting_engine=_FE())
        monkeypatch.setattr(settings, "FORECAST_MAX_CONCURRENCY", 1, raising=False)
        try:
            ForecastingStep().run(ctx)
        except Exception:
            pass  # downstream column assembly on a stub engine is not under test
        assert calls and calls[0] == ("AAA", True)
        assert [sym for sym, _ in calls] == ["AAA"]

    def test_state_snapshot_not_written_when_abandoned(self, monkeypatch):
        import main_orchestrator
        from pipeline.production_steps import StateSnapshotStep

        ctx = _ctx()
        mark_cycle_abandoned(ctx, "test")
        write = mock.MagicMock()
        monkeypatch.setattr(main_orchestrator, "_write_state_snapshot", write)
        StateSnapshotStep().run(ctx)
        write.assert_not_called()

    def test_main_body_closes_the_cycle_even_on_success(self, monkeypatch):
        """_main_body_impl's finally closes the cycle, so a step thread that
        somehow outlives a SUCCESSFUL run still cannot write."""
        import pipeline.runner as runner_mod

        seen: dict = {}

        async def _fake_run(self, ctx, progress=None):
            seen["ctx"] = ctx

        monkeypatch.setattr(runner_mod.AsyncPipelineRunner, "run", _fake_run)
        import main_orchestrator

        try:
            asyncio.run(main_orchestrator._main_body(True, strict=False, mode="data"))
        except Exception:
            pass  # post-run reporting on an empty context is not under test
        assert "ctx" in seen
        assert is_cycle_abandoned(seen["ctx"])


# ---------------------------------------------------------------------------
# Daemon: bounded join, slot freed, leftover thread counted
# ---------------------------------------------------------------------------

class TestDaemonBoundedJoin:
    def test_wedged_thread_does_not_hold_the_run_slot(self, monkeypatch):
        import desktop.daemon_runtime as dr
        from desktop.daemon_runtime import OrchestratorDaemon, RunState

        monkeypatch.setattr(settings, "DAEMON_CYCLE_THREAD_JOIN_SECONDS", 0.5, raising=False)
        release = threading.Event()

        async def _wedged_body(*a, **kw):
            # A sub-fetch that times out but whose thread keeps running.
            await asyncio.wait_for(asyncio.to_thread(release.wait, 30), timeout=0.2)

        monkeypatch.setattr(dr.main_orchestrator, "_main_body", _wedged_body)
        d = OrchestratorDaemon()
        try:
            started = time.monotonic()
            result = d.trigger_run(reason="manual")
            deadline = time.monotonic() + 10
            while d.is_running and time.monotonic() < deadline:
                time.sleep(0.05)
            elapsed = time.monotonic() - started
            assert not d.is_running
            assert elapsed < 5.0, f"run slot held {elapsed:.1f}s (asyncio.run would hold it ~300s)"
            record = d.get_run(result.run_id)
            assert record is not None and record.state == RunState.FAILED
            assert d.abandoned_threads_alive() >= 1
            assert d.status()["abandoned_threads_alive"] >= 1
        finally:
            release.set()
        deadline = time.monotonic() + 10
        while d.abandoned_threads_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert d.abandoned_threads_alive() == 0

    def test_clean_cycle_leaves_no_threads(self, monkeypatch):
        import desktop.daemon_runtime as dr
        from desktop.daemon_runtime import OrchestratorDaemon, RunState

        async def _ok_body(*a, **kw):
            await asyncio.to_thread(lambda: None)

        monkeypatch.setattr(dr.main_orchestrator, "_main_body", _ok_body)
        d = OrchestratorDaemon()
        result = d.trigger_run(reason="manual")
        deadline = time.monotonic() + 10
        while d.is_running and time.monotonic() < deadline:
            time.sleep(0.05)
        assert d.get_run(result.run_id).state == RunState.SUCCEEDED
        assert d.abandoned_threads_alive() == 0
