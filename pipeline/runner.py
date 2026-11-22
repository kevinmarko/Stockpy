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
        import asyncio
        from settings import settings
        ctx.progress = progress
        for step in self._steps:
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
                if asyncio.iscoroutinefunction(step.run):
                    await step.run(ctx)
                else:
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
            finally:
                _record_step_elapsed(ctx, step.name, started)
