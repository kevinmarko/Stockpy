"""
tests/test_pipeline_runner_step_records.py
==========================================
``AsyncPipelineRunner`` appends one ``ctx.step_records`` row per step, by
index (``pipeline/runner.py``; contract C-1, ``GET /pipeline/last-cycle``):

* ``ran`` / ``skipped`` / ``failed`` / ``timed_out`` for the steps it reached,
  then ``not_reached`` for the steps after an abort;
* ``timed_out`` only when the runner's own ``wait_for`` expired; a
  ``TimeoutError`` the step raised itself is ``failed``;
* recording never changes control flow: the SAME exception still propagates,
  ``step_elapsed_seconds`` keeps its name-keyed shape, and a broken
  ``step_records`` never breaks a run.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Dict

import pytest

from pipeline.base import PipelineStep
from pipeline.context import RunContext
from pipeline.runner import STEP_STATUSES, AsyncPipelineRunner, step_error_text
from settings import settings


def _noop(*_a: Any, **_kw: Any) -> None:
    return None


def _ctx() -> RunContext:
    defaults: Dict[str, Any] = dict(
        force_account=False,
        started_at=datetime.now(timezone.utc),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=_noop,
        build_macro_dto_fn=_noop,
        get_provider_fn=_noop,
        fetch_bars_fn=lambda symbols, market: {},
        build_context_extras_fn=lambda symbols, bars, macro_dto: {},
        advisory_evaluate_fn=_noop,
    )
    return RunContext(**defaults)


def _run(ctx: RunContext, steps) -> None:
    asyncio.run(AsyncPipelineRunner(steps).run(ctx))


def _run_manual_loop(ctx: RunContext, steps) -> None:
    """For a step that outlives its timeout: asyncio.run() would block in
    shutdown_default_executor() on the orphaned thread (see
    tests/test_pipeline_runner.py)."""
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(AsyncPipelineRunner(steps).run(ctx))
    finally:
        loop.close()


class _Sync(PipelineStep):
    def __init__(self, name: str) -> None:
        self.name = name

    def run(self, ctx: RunContext) -> None:
        return None


class _Async(PipelineStep):
    def __init__(self, name: str) -> None:
        self.name = name

    async def run(self, ctx: RunContext) -> None:
        return None


class _Stopper(PipelineStep):
    name = "stopper"

    def run(self, ctx: RunContext) -> None:
        ctx.stopped = True
        ctx.stop_reason = "test"


class _Raises(PipelineStep):
    def __init__(self, name: str, exc: BaseException) -> None:
        self.name = name
        self.exc = exc

    def run(self, ctx: RunContext) -> None:
        raise self.exc


class _AsyncRaises(PipelineStep):
    def __init__(self, name: str, exc: BaseException) -> None:
        self.name = name
        self.exc = exc

    async def run(self, ctx: RunContext) -> None:
        raise self.exc


class _Slow(PipelineStep):
    name = "slow"

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    def run(self, ctx: RunContext) -> None:
        time.sleep(self.seconds)  # bounded, never an unbounded wait


class _SkipRaises(PipelineStep):
    name = "skip_raises"

    def should_skip(self, ctx: RunContext) -> bool:
        raise RuntimeError("should_skip broke")

    def run(self, ctx: RunContext) -> None:  # pragma: no cover - never reached
        return None


def _statuses(ctx: RunContext):
    return [(r["index"], r["name"], r["status"]) for r in ctx.step_records]


class TestRecordsForReachedSteps:
    def test_default_is_an_empty_list(self):
        assert _ctx().step_records == []

    def test_ran_rows_for_sync_and_async_steps(self):
        ctx = _ctx()
        _run(ctx, [_Sync("a"), _Async("b")])
        assert _statuses(ctx) == [(0, "a", "ran"), (1, "b", "ran")]
        for rec in ctx.step_records:
            assert set(rec) == {"index", "name", "step_class", "status",
                                "duration_seconds", "error"}
            assert rec["error"] is None
            assert isinstance(rec["duration_seconds"], float)
            assert rec["duration_seconds"] >= 0.0
        assert [r["step_class"] for r in ctx.step_records] == ["_Sync", "_Async"]

    def test_skipped_rows_after_a_stop(self):
        ctx = _ctx()
        _run(ctx, [_Sync("a"), _Stopper(), _Sync("c"), _Async("d")])
        assert _statuses(ctx) == [
            (0, "a", "ran"), (1, "stopper", "ran"),
            (2, "c", "skipped"), (3, "d", "skipped"),
        ]
        assert ctx.step_records[2]["duration_seconds"] is None
        # step_elapsed_seconds unchanged: skipped steps have no entry.
        assert set(ctx.step_elapsed_seconds) == {"a", "stopper"}

    def test_duplicate_step_names_get_one_row_each_by_index(self):
        ctx = _ctx()
        _run(ctx, [_Sync("execution"), _Sync("execution"), _Async("snapshot")])
        assert _statuses(ctx) == [
            (0, "execution", "ran"), (1, "execution", "ran"), (2, "snapshot", "ran"),
        ]
        # The name-keyed dict keeps its existing shape (one key per name).
        assert set(ctx.step_elapsed_seconds) == {"execution", "snapshot"}


class TestRecordsOnAbort:
    def test_sync_raise_propagates_the_same_exception(self):
        ctx = _ctx()
        boom = ValueError("boom")
        with pytest.raises(ValueError) as ei:
            _run(ctx, [_Sync("a"), _Raises("b", boom), _Sync("c"), _Async("d")])
        assert ei.value is boom
        assert _statuses(ctx) == [
            (0, "a", "ran"), (1, "b", "failed"),
            (2, "c", "not_reached"), (3, "d", "not_reached"),
        ]
        failed = ctx.step_records[1]
        assert failed["error"] == "ValueError: boom"
        assert failed["duration_seconds"] is not None
        for rec in ctx.step_records[2:]:
            assert rec["duration_seconds"] is None and rec["error"] is None
        # A step that raised still gets its elapsed time, as before.
        assert "b" in ctx.step_elapsed_seconds

    def test_cancelled_error_is_cancelled_and_propagates_unchanged(self):
        ctx = _ctx()
        exc = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError) as ei:
            _run(ctx, [_Sync("a"), _AsyncRaises("b", exc), _Sync("c")])
        assert ei.value is exc
        assert _statuses(ctx) == [(0, "a", "ran"), (1, "b", "cancelled"), (2, "c", "not_reached")]
        assert "cancelled" in STEP_STATUSES

    def test_failure_status_classification(self):
        from pipeline.runner import _failure_status

        kw = dict(bounded_by_runner=True, elapsed=0.0, timeout=60)
        assert _failure_status(asyncio.CancelledError(), **kw) == "cancelled"
        assert _failure_status(ValueError("x"), **kw) == "failed"

    def test_async_raise_is_failed(self):
        ctx = _ctx()
        with pytest.raises(KeyError):
            _run(ctx, [_AsyncRaises("a", KeyError("k")), _Sync("b")])
        assert _statuses(ctx) == [(0, "a", "failed"), (1, "b", "not_reached")]
        assert ctx.step_records[0]["error"] == "KeyError: 'k'"

    def test_error_text_is_truncated_to_200_chars(self):
        ctx = _ctx()
        with pytest.raises(RuntimeError):
            _run(ctx, [_Raises("a", RuntimeError("x" * 500))])
        assert ctx.step_records[0]["error"] == "RuntimeError: " + "x" * 200
        assert step_error_text(RuntimeError("y" * 300)) == "RuntimeError: " + "y" * 200

    def test_runner_timeout_is_timed_out(self, monkeypatch):
        monkeypatch.setattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 0.05)
        ctx = _ctx()
        with pytest.raises(TimeoutError):
            _run_manual_loop(ctx, [_Sync("a"), _Slow(0.3), _Sync("c")])
        assert _statuses(ctx) == [
            (0, "a", "ran"), (1, "slow", "timed_out"), (2, "c", "not_reached"),
        ]
        assert ctx.step_records[1]["error"].startswith("TimeoutError")
        assert ctx.step_records[1]["duration_seconds"] >= 0.05 - 1e-3
        assert "slow" in ctx.step_elapsed_seconds

    def test_timeout_error_raised_inside_the_step_quickly_is_failed(self, monkeypatch):
        monkeypatch.setattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 30.0)
        ctx = _ctx()
        exc = TimeoutError("socket read timed out")
        with pytest.raises(TimeoutError, match="socket read timed out"):
            # Not `is exc`: asyncio re-creates a TimeoutError that crosses from
            # the to_thread future (futures._convert_future_exc), before and
            # after this change alike.
            _run(ctx, [_Raises("fetch", exc), _Sync("b")])
        assert _statuses(ctx) == [(0, "fetch", "failed"), (1, "b", "not_reached")]
        assert ctx.step_records[0]["error"] == "TimeoutError: socket read timed out"

    def test_timeout_error_from_an_async_step_is_failed(self, monkeypatch):
        # The runner does not bound async steps, so their TimeoutError is the
        # step's own, even at a tiny configured timeout.
        monkeypatch.setattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 0.0)
        ctx = _ctx()
        with pytest.raises(TimeoutError):
            _run(ctx, [_AsyncRaises("data", TimeoutError("vendor"))])
        assert _statuses(ctx) == [(0, "data", "failed")]

    def test_should_skip_raise_is_recorded_and_propagates(self):
        ctx = _ctx()
        with pytest.raises(RuntimeError, match="should_skip broke"):
            _run(ctx, [_Sync("a"), _SkipRaises(), _Sync("c")])
        assert _statuses(ctx) == [
            (0, "a", "ran"), (1, "skip_raises", "failed"), (2, "c", "not_reached"),
        ]
        assert ctx.step_records[1]["duration_seconds"] is None
        assert ctx.step_records[1]["error"] == "RuntimeError: should_skip broke"


class TestRecordingNeverBreaksTheRun:
    def test_non_list_step_records_is_ignored(self):
        ctx = _ctx()
        ctx.step_records = None  # type: ignore[assignment]
        _run(ctx, [_Sync("a"), _Async("b")])
        assert ctx.step_records is None
        assert set(ctx.step_elapsed_seconds) == {"a", "b"}

    def test_non_list_step_records_still_propagates_a_raise(self):
        ctx = _ctx()
        ctx.step_records = "broken"  # type: ignore[assignment]
        with pytest.raises(ValueError):
            _run(ctx, [_Raises("a", ValueError("v")), _Sync("b")])

    def test_unprintable_exception_message(self):
        class _BadStr(Exception):
            def __str__(self) -> str:
                raise RuntimeError("no str")

        assert step_error_text(_BadStr()) == "_BadStr"
        ctx = _ctx()
        with pytest.raises(_BadStr):
            _run(ctx, [_Raises("a", _BadStr())])
        assert ctx.step_records[0]["status"] == "failed"
        assert ctx.step_records[0]["error"] == "_BadStr"
