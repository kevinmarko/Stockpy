"""Mediator that runs an ordered list of PipelineStep instances.

CRITICAL: this class does NOT wrap steps in a blanket try/except. The
original (pre-refactor) run_once() body had try/except ONLY around the
account-snapshot fetch and the per-symbol advisory loop — every other stage
(_build_universe, _build_macro_dto, get_provider, _fetch_bars_for_universe,
_build_context_extras) ran unguarded, so an exception there propagated out of
run_once() uncaught. Preserving that exactly means PipelineRunner must NOT add
new error handling around steps that never had any — doing so would silently
change a crash into a swallowed error. Any exception handling belongs INSIDE
the individual step's own run() method, exactly where the original code had
it (see legacy/pipeline/steps.py, the original run_once() steps).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, List, Optional

if TYPE_CHECKING:
    from pipeline.base import PipelineStep
    from pipeline.context import RunContext
    from reporting.progress import ProgressReporter

logger = logging.getLogger(__name__)


def _record_step_elapsed(ctx: "RunContext", name: str, started: float) -> None:
    """Record + log one step's wall-clock seconds. Observability only; never raises."""
    try:
        elapsed = max(0.0, time.perf_counter() - started)
        ctx.step_elapsed_seconds[name] = elapsed
        logger.info("Pipeline step '%s' finished in %.2fs", name, elapsed)
    except Exception:  # noqa: BLE001 - timing must never affect the cycle
        pass


# ── Per-step records (observability only) ────────────────────────────────────
# AsyncPipelineRunner appends one dict per step, BY INDEX, to ctx.step_records
# (pipeline/context.py): the source of OUTPUT_DIR/cycle_steps.json
# (pipeline/cycle_steps_record.py, GET /pipeline/last-cycle). Index-keyed
# because two production steps share a name ("execution"), which is why the
# name-keyed ctx.step_elapsed_seconds cannot serve. Recording never raises and
# never changes control flow: a raising step still propagates exactly as before.

STEP_STATUSES = ("ran", "skipped", "failed", "timed_out", "not_reached", "cancelled")

#: Slack for "the runner's own wait_for expired" (elapsed >= the timeout): the
#: event loop may fire a timer up to its clock resolution early.
_TIMEOUT_DETECT_SLACK_SECONDS = 1e-3


def step_error_text(exc: BaseException) -> str:
    """``"<ExcType>: <message, first 200 chars>"``. Never raises."""
    try:
        return f"{type(exc).__name__}: {str(exc)[:200]}"
    except Exception:  # noqa: BLE001 - a broken __str__ must not break recording
        return type(exc).__name__


def _append_step_record(
    ctx: "RunContext",
    index: int,
    step: Any,
    status: str,
    duration_seconds: Optional[float] = None,
    error: Optional[str] = None,
) -> None:
    """Append one step record to ``ctx.step_records``. Never raises."""
    try:
        records = getattr(ctx, "step_records", None)
        if not isinstance(records, list):
            return
        records.append({
            "index": int(index),
            "name": str(getattr(step, "name", "") or ""),
            "step_class": type(step).__name__,
            "status": status,
            "duration_seconds": (
                None if duration_seconds is None else max(0.0, float(duration_seconds))
            ),
            "error": error,
        })
    except Exception:  # noqa: BLE001 - recording must never affect the cycle
        pass


def _append_not_reached(ctx: "RunContext", steps: List[Any], start: int) -> None:
    """``not_reached`` rows for ``steps[start:]`` (after an abort). Never raises."""
    try:
        for index in range(max(0, start), len(steps)):
            _append_step_record(ctx, index, steps[index], "not_reached")
    except Exception:  # noqa: BLE001
        pass


def _failure_status(
    exc: BaseException, *, bounded_by_runner: bool, elapsed: float, timeout: Any
) -> str:
    """``cancelled`` for an ``asyncio.CancelledError`` (a cancel, not a fault);
    ``timed_out`` only when the runner's own ``wait_for`` expired: a
    ``TimeoutError`` from the bounded (sync) dispatch with elapsed >= the
    timeout. Any other exception -- a ``TimeoutError`` raised inside the step
    quickly (a socket timeout), or from an async step the runner does not
    bound -- is ``failed``. Never raises."""
    try:
        if isinstance(exc, asyncio.CancelledError):
            return "cancelled"
        if (
            bounded_by_runner
            and isinstance(exc, TimeoutError)
            and elapsed + _TIMEOUT_DETECT_SLACK_SECONDS >= float(timeout)
        ):
            return "timed_out"
    except Exception:  # noqa: BLE001
        pass
    return "failed"


class PipelineRunner:
    """Runs an ordered list of steps against one RunContext."""

    def __init__(self, steps: List["PipelineStep"]) -> None:
        self._steps = steps

    def run(self, ctx: "RunContext", progress: Optional["ProgressReporter"] = None) -> None:
        """Execute each step in order, honoring should_skip() short-circuiting.

        Parameters
        ----------
        progress : reporting.progress.ProgressReporter, optional
            Live 0-100% progress telemetry for the GUI (reporting/progress.py).
            ``None`` (the default) is a complete no-op — existing callers/tests
            that don't pass it see byte-identical behavior. When supplied,
            ``progress.start_stage(step.name, symbols_total=len(ctx.symbols))``
            is called immediately before each NON-skipped step runs, so the
            stage list the reporter was constructed with should be exactly
            ``[step.name for step in steps]`` (see ``main_orchestrator.py``).
            ``symbols_total`` is sized off ``ctx.symbols`` for every step
            (0 before ``AsyncDataFetchStep`` populates it, which is harmless since
            no step before that point ticks ``advance_symbol()`` anyway) --
            only the per-symbol steps in ``pipeline/production_steps.py`` call
            ``advance_symbol()`` per symbol; every other step's stage slice
            just holds at its starting boundary.
        """
        # Stamped onto ctx (not passed as a second run() argument) so steps
        # needing per-symbol ticks -- the per-symbol production steps -- can
        # reach it via ctx.progress without changing PipelineStep.run()'s
        # signature for every other step (see pipeline/context.py).
        ctx.progress = progress
        from pipeline.cycle_abandon import abandon_reason, is_cycle_abandoned

        for step in self._steps:
            # A cycle abandoned while this (inner, sync) runner was still going
            # -- its outer step timed out -- runs no further steps: the thread
            # winds down instead of finishing the whole pipeline unseen.
            if is_cycle_abandoned(ctx):
                logger.warning(
                    "Pipeline step '%s' not started: the cycle was abandoned (%s).",
                    step.name, abandon_reason(ctx),
                )
                return
            if step.should_skip(ctx):
                logger.debug(
                    "Pipeline step '%s' skipped (stopped=%s, reason=%s).",
                    step.name, ctx.stopped, ctx.stop_reason,
                )
                continue
            if progress is not None:
                progress.start_stage(step.name, symbols_total=len(ctx.symbols))
            started = time.perf_counter()
            try:
                step.run(ctx)
            finally:
                _record_step_elapsed(ctx, step.name, started)


class AsyncPipelineRunner:
    """Runs an ordered list of async/sync steps against one RunContext."""

    def __init__(self, steps: List[Any]) -> None:
        self._steps = steps

    async def run(self, ctx: "RunContext", progress: Optional["ProgressReporter"] = None) -> None:
        """Run every step in order. Appends one ``ctx.step_records`` row per
        step by index (``ran`` / ``skipped`` / ``failed`` / ``timed_out``, then
        ``not_reached`` for the steps after an abort). Recording is
        observability only: every exception still propagates unchanged."""
        import asyncio
        from settings import settings
        ctx.progress = progress
        steps = list(self._steps)
        # The cycle quote reuse window (data.market_data.cycle_quote_reuse):
        # set in this task's context, so every step -- and each step's
        # asyncio.to_thread worker, which copies the context -- may reuse an
        # FMP quote another step fetched minutes ago. Code outside the cycle
        # never sees it.
        from data.market_data import cycle_quote_reuse

        with cycle_quote_reuse(getattr(settings, "CYCLE_QUOTE_REUSE_SECONDS", 0.0)):
            await self._run_steps(asyncio, settings, ctx, progress, steps)

    async def _run_steps(self, asyncio: Any, settings: Any, ctx: "RunContext",
                         progress: Optional["ProgressReporter"], steps: List[Any]) -> None:
        index = 0
        count_before = 0
        try:
            for index, step in enumerate(steps):
                count_before = _record_count(ctx)
                await self._run_one(asyncio, settings, ctx, progress, index, step)
        except BaseException as exc:
            # A raise before the step's own record (should_skip / start_stage)
            # still gets a "failed" row; then the steps never started.
            if index < len(steps) and _record_count(ctx) == count_before:
                _append_step_record(
                    ctx, index, steps[index], "failed", None, step_error_text(exc),
                )
            _append_not_reached(ctx, steps, index + 1)
            raise

    async def _run_one(self, asyncio: Any, settings: Any, ctx: "RunContext",
                       progress: Optional["ProgressReporter"], index: int, step: Any) -> None:
        if step.should_skip(ctx):
            logger.debug(
                "Pipeline step '%s' skipped (stopped=%s, reason=%s).",
                step.name, ctx.stopped, ctx.stop_reason,
            )
            _append_step_record(ctx, index, step, "skipped")
            return
        if progress is not None:
            progress.start_stage(step.name, symbols_total=len(ctx.symbols))

        started = time.perf_counter()
        bounded_by_runner = False
        try:
            if asyncio.iscoroutinefunction(step.run):
                await step.run(ctx)
            else:
                bounded_by_runner = True
                # 2026-08 fix: this dispatch was named in the FRED-timeout
                # incident as one of two independently-unbounded call paths
                # reaching that bug, but the landed fix bounded FRED itself
                # (data_engine.py), not this generic dispatcher -- a future
                # step making an unbounded call would reproduce the same
                # symptom with nothing to catch it. A TimeoutError here
                # propagates exactly like any other step exception already
                # does (this runner deliberately never wraps steps in a
                # blanket try/except -- see this module's own docstring).
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(step.run, ctx),
                        timeout=settings.PIPELINE_STEP_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    # The worker thread cannot be stopped; mark the cycle
                    # so it writes nothing more (pipeline/cycle_abandon.py).
                    from pipeline.cycle_abandon import mark_cycle_abandoned

                    mark_cycle_abandoned(
                        ctx,
                        f"step '{step.name}' timed out after "
                        f"{settings.PIPELINE_STEP_TIMEOUT_SECONDS}s",
                    )
                    raise
        except BaseException as exc:
            # Record, then re-raise the SAME exception unchanged (bare raise).
            elapsed = time.perf_counter() - started
            _append_step_record(
                ctx, index, step,
                _failure_status(
                    exc, bounded_by_runner=bounded_by_runner, elapsed=elapsed,
                    timeout=settings.PIPELINE_STEP_TIMEOUT_SECONDS,
                ),
                elapsed, step_error_text(exc),
            )
            raise
        else:
            _append_step_record(ctx, index, step, "ran", time.perf_counter() - started)
        finally:
            _record_step_elapsed(ctx, step.name, started)


def _record_count(ctx: "RunContext") -> int:
    """``len(ctx.step_records)``, or -1 when unreadable. Never raises."""
    try:
        records = getattr(ctx, "step_records", None)
        return len(records) if isinstance(records, list) else -1
    except Exception:  # noqa: BLE001
        return -1
