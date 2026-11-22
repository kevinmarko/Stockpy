"""The abandoned-cycle flag: once a cycle is over, its leftover threads write nothing.

Why it exists
-------------
``pipeline/runner.py::AsyncPipelineRunner`` runs each synchronous step as
``asyncio.wait_for(asyncio.to_thread(step.run, ctx), PIPELINE_STEP_TIMEOUT_SECONDS)``.
A timeout fails the cycle, but CPython cannot stop the worker thread: it keeps
running, keeps changing ``ctx`` and keeps writing to the DB and files, possibly
while the next cycle runs. ``RunPipelineStep`` wraps the whole inner pipeline
(Macro to StrategyEval) in one such thread.

How it works
------------
* Each cycle gets one ``threading.Event`` in ``ctx.context_extras``
  (:data:`ABANDON_EVENT_KEY`). ``main_orchestrator.run_pipeline`` shares the SAME
  object with its inner ``RunContext`` (:func:`propagate_abandon_event`), so
  marking the outer cycle also stops the inner steps.
* :func:`mark_cycle_abandoned` sets it. ``AsyncPipelineRunner`` calls it when a
  step times out; ``main_orchestrator._main_body_impl`` calls it in its
  ``finally`` on every exit (success too), so nothing from a finished cycle can
  write afterwards.
* Every durable writer calls :func:`should_persist` (not synthetic AND not
  abandoned) at write time -- the same checkpoints the synthetic-data gate
  (``pipeline/synthetic_gate.py``) already uses. The inner sync
  ``PipelineRunner`` and the per-symbol loops return early once the cycle is
  abandoned, so a leftover thread winds down at its next checkpoint.

Disclosed limit: check-then-write is not atomic. A thread that passed the check
just before the cycle was marked can still land ONE in-flight write (one
symbol's row or one file replace). Only the agentic queue commits under a lock
(``pipeline/agentic_queue.py::commit_guard``).

Stdlib-only leaf, like ``synthetic_gate.py``.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from pipeline.synthetic_gate import is_cycle_synthetic

logger = logging.getLogger("ProductionPipeline")

#: ``ctx.context_extras`` key: the cycle's ``threading.Event``.
ABANDON_EVENT_KEY = "cycle_abandon_event"
#: ``ctx.context_extras`` key: why the cycle was abandoned (first reason wins).
ABANDON_REASON_KEY = "cycle_abandon_reason"

_create_lock = threading.Lock()


def _extras(ctx: Any) -> Optional[dict]:
    extras = getattr(ctx, "context_extras", None)
    return extras if isinstance(extras, dict) else None


def cycle_abandon_event(ctx: Any) -> threading.Event:
    """The cycle's abandon Event, created on first use.

    Not wrapped: a ctx without a usable ``context_extras`` dict raises, which
    is the right failure for the callers that mark a cycle (fail loudly rather
    than leave the cycle silently "live")."""
    extras = ctx.context_extras
    event = extras.get(ABANDON_EVENT_KEY)
    if isinstance(event, threading.Event):
        return event
    with _create_lock:
        event = extras.get(ABANDON_EVENT_KEY)
        if not isinstance(event, threading.Event):
            event = threading.Event()
            extras[ABANDON_EVENT_KEY] = event
        return event


def mark_cycle_abandoned(ctx: Any, reason: str) -> None:
    """Mark the cycle over: its threads must write nothing more. Idempotent;
    the first reason is kept and logged once."""
    event = cycle_abandon_event(ctx)
    if event.is_set():
        return
    ctx.context_extras.setdefault(ABANDON_REASON_KEY, reason)
    event.set()
    logger.warning(
        "Cycle abandoned (%s): any still-running step thread will write nothing "
        "more and stop at its next checkpoint.", reason,
    )


def close_cycle(ctx: Any, reason: str = "cycle finished") -> None:
    """End-of-cycle variant of :func:`mark_cycle_abandoned`: same effect, but
    logs at DEBUG when nothing was still running (the normal case)."""
    event = cycle_abandon_event(ctx)
    if event.is_set():
        return
    ctx.context_extras.setdefault(ABANDON_REASON_KEY, reason)
    event.set()
    logger.debug("Cycle closed (%s); no further writes from it.", reason)


def is_cycle_abandoned(ctx: Any) -> bool:
    """True once the cycle was marked abandoned or closed. Never raises."""
    try:
        extras = _extras(ctx)
        if extras is None:
            return False
        event = extras.get(ABANDON_EVENT_KEY)
        return isinstance(event, threading.Event) and event.is_set()
    except Exception:  # noqa: BLE001 - a reader of a broken ctx must not crash
        return False


def abandon_reason(ctx: Any) -> Optional[str]:
    """The recorded reason, or None while the cycle is live."""
    if not is_cycle_abandoned(ctx):
        return None
    extras = _extras(ctx) or {}
    return extras.get(ABANDON_REASON_KEY)


def should_persist(ctx: Any) -> bool:
    """Whether a durable write is allowed right now: the cycle is neither
    synthetic (``pipeline/synthetic_gate.py``) nor abandoned. Call it at write
    time, not once at step start. Never raises."""
    return not is_cycle_synthetic(ctx) and not is_cycle_abandoned(ctx)


def propagate_abandon_event(inner_ctx: Any, event: Optional[threading.Event]) -> None:
    """Share the outer cycle's Event with an inner ``RunContext`` (the same
    object, so a later mark on the outer cycle is seen inside). No-op for
    ``None``."""
    if isinstance(event, threading.Event):
        inner_ctx.context_extras[ABANDON_EVENT_KEY] = event
