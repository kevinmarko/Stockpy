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

The sizing cycle cache is told too: marking a cycle abandoned calls
``sizing.kelly.abandon_open_scopes()`` (only when ``sizing.kelly`` is already
imported, so this module stays a stdlib-only leaf), because a leftover thread
stuck inside a ``sizing_cycle_cache()`` scope would otherwise keep serving the
abandoned cycle's closed-trades frame and Kelly memo to callers outside any cycle
(batch review 24 br002). :func:`close_cycle` does the same (batch review 25 br001):
at a normal end no scope is open and it is a no-op, but a cycle that ends by
cancellation (shutdown, an interrupt) never makes the timeout announcement, and its
step thread stays inside its scope. Since batch review 24 br007 a closing scope hands
the caches to any scope still open on any thread, so that leftover would inherit them
when the next cycle's scope closed. Any scope still open when the runner has returned
belongs to a leftover: dropping it can only make the cache read the store again.

Disclosed limit: check-then-write is not atomic. A thread that passed the check
just before the cycle was marked can still land ONE in-flight write (one
symbol's row or one file replace). Only the agentic queue commits under a lock
(``pipeline/agentic_queue.py::commit_guard``).

Stdlib-only leaf, like ``synthetic_gate.py``.
"""

from __future__ import annotations

import logging
import sys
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


def _release_sizing_cache_scopes() -> None:
    """Tell the sizing cycle cache that every scope still open belongs to the
    abandoned cycle. ``sys.modules`` lookup, not an import: if ``sizing.kelly`` was
    never loaded no scope can exist, and this leaf must not pull in pandas. Never
    raises (a failure here must not stop the runner from failing the cycle)."""
    try:
        kelly = sys.modules.get("sizing.kelly")
        release = getattr(kelly, "abandon_open_scopes", None)
        if callable(release):
            dropped = release()
            if dropped:
                logger.debug(
                    "Sizing cycle cache: dropped %s scope(s) left open by the abandoned cycle.",
                    dropped,
                )
    except Exception as exc:  # noqa: BLE001 - never block the cycle's own failure path
        logger.debug("Sizing cycle cache: could not drop abandoned scopes (%s)", exc)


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
    _release_sizing_cache_scopes()


def close_cycle(ctx: Any, reason: str = "cycle finished") -> None:
    """End-of-cycle variant of :func:`mark_cycle_abandoned`: same effect, but
    logs at DEBUG when nothing was still running (the normal case)."""
    event = cycle_abandon_event(ctx)
    if event.is_set():
        return
    ctx.context_extras.setdefault(ABANDON_REASON_KEY, reason)
    event.set()
    logger.debug("Cycle closed (%s); no further writes from it.", reason)
    # A cancelled cycle leaves its step thread inside its sizing scope without the
    # timeout announcement; drop it so it can never inherit the caches (br25 br001).
    _release_sizing_cache_scopes()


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
