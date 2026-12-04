"""Batch review 24 br002 / br007: who owns the sizing cycle cache after a step timeout.

A step timeout (``PIPELINE_STEP_TIMEOUT_SECONDS``) cannot stop the step's worker
thread, so a thread can stay inside ``sizing_cycle_cache()`` long after its cycle
was abandoned (``pipeline/cycle_abandon.py::mark_cycle_abandoned``).

br002: such a leaked scope that was the OWNER kept serving. Every caller outside a
cycle (an MCP ``get_recommendation``) was handed the abandoned cycle's closed-trades
frame and Kelly memo until some later scope opened. ``mark_cycle_abandoned`` now
calls ``sizing.kelly.abandon_open_scopes()``.

br007: a leftover thread entering its scope AFTER the live scope took ownership
(entry always takes it). When the leftover closed first, ownership dropped to None
while the live scope was still open, so the live step re-read the whole table per
symbol and ``warn_once_per_cycle`` stopped de-duplicating. A closing owner now hands
ownership to the most recently opened remaining scope, under a fresh epoch.

Why an announcement is needed: "older scope on another thread stays open, a newer
scope closes" looks identical whether the older one is a live step or a leak, so
only the runner's abandon signal can tell them apart (see the plan,
.claude/kelly_cycle_cache_ownership_br24_implementation_plan.md).

See docs/known_issues/batch_review_24_fixes_2026_12.md.
"""
import logging
import threading
from types import SimpleNamespace

import pandas as pd

from pipeline.cycle_abandon import mark_cycle_abandoned
from sizing import kelly
from sizing.kelly import cached_closed_trades, cached_cycle_value, sizing_cycle_cache


class _Store:
    def __init__(self, df):
        self.df = df
        self.reads = 0

    def closed_trades_df(self):
        self.reads += 1
        return self.df


class _HeldScope:
    """A thread that enters ``sizing_cycle_cache()`` and stays in it until released,
    like a step thread that outlived its timeout (or, when entered after the live
    scope, a leftover thread reaching its scope late)."""

    def __init__(self, body=None):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.body = body
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        with sizing_cycle_cache():
            if self.body is not None:
                self.body()
            self.entered.set()
            self.release.wait(10)

    def release_and_join(self):
        self.release.set()
        self.thread.join(10)
        assert not self.thread.is_alive()

    def __enter__(self):
        self.thread.start()
        assert self.entered.wait(10)
        return self

    def __exit__(self, *exc):
        self.release_and_join()
        return False


def _ctx():
    """The minimum ``mark_cycle_abandoned`` needs: a ctx with ``context_extras``."""
    return SimpleNamespace(context_extras={})


def _state_is_clean():
    return (
        kelly._CYCLE_OPEN == {}
        and kelly._CYCLE_OWNER is None
        and kelly._CYCLE_TRADES == {}
        and kelly._CYCLE_MEMO == {}
        and kelly._CYCLE_DEPTH == 0
    )


# ---------------------------------------------------------------------------
# br002: an abandoned leaked scope must stop serving
# ---------------------------------------------------------------------------

def test_br002_abandoned_owning_leak_is_not_served_outside_any_cycle():
    store = _Store(pd.DataFrame({"x": [1]}))

    def body():
        cached_closed_trades(store)
        cached_cycle_value(store, "k", lambda: ("cycle",))

    with _HeldScope(body=body):
        # Premise: the leaked scope is the only scope, so it is the owner and a
        # caller outside any cycle is (wrongly, but until now) served from it.
        assert cached_closed_trades(store)["x"].tolist() == [1]
        assert store.reads == 1

        store.df = pd.DataFrame({"x": [2]})  # trades closed since that cycle
        mark_cycle_abandoned(_ctx(), "step 'advisory' timed out after 60s")

        # The runner abandoned the cycle: a read from outside must hit the store.
        assert cached_closed_trades(store)["x"].tolist() == [2]
        assert cached_cycle_value(store, "k", lambda: ("fresh",)) == ("fresh",)
        assert kelly._CYCLE_OWNER is None
    assert _state_is_clean()


def test_abandon_open_scopes_drops_every_scope_and_is_idempotent():
    with _HeldScope(), _HeldScope():
        assert len(kelly._CYCLE_OPEN) == 2
        assert kelly.abandon_open_scopes() == 2
        assert kelly._CYCLE_OPEN == {} and kelly._CYCLE_OWNER is None
        assert kelly.abandon_open_scopes() == 0
    assert _state_is_clean()  # the leftovers' own exits are harmless afterwards


def test_a_new_cycle_after_an_abandon_caches_normally():
    store = _Store(pd.DataFrame({"x": [1]}))
    with _HeldScope(body=lambda: cached_closed_trades(store)):
        mark_cycle_abandoned(_ctx(), "step timed out")
        reads_before = store.reads
        with sizing_cycle_cache():
            for _ in range(5):
                cached_closed_trades(store)
        assert store.reads - reads_before == 1
    assert _state_is_clean()


def test_an_abandoned_leftover_closing_later_does_not_disturb_a_live_scope():
    store = _Store(pd.DataFrame({"x": [1]}))
    leak = _HeldScope()
    with leak:
        mark_cycle_abandoned(_ctx(), "step timed out")
        with sizing_cycle_cache():
            cached_closed_trades(store)
            owner = kelly._CYCLE_OWNER
            leak.release_and_join()  # the abandoned leftover finally leaves
            assert kelly._CYCLE_OWNER == owner
            reads_before = store.reads
            for _ in range(3):
                cached_closed_trades(store)
            assert store.reads == reads_before  # still served from the live scope's cache
    assert _state_is_clean()


# ---------------------------------------------------------------------------
# br007: a leftover that enters after the live scope and closes first
# ---------------------------------------------------------------------------

def test_br007_live_scope_keeps_caching_after_a_late_leftover_closes():
    store = _Store(pd.DataFrame({"x": [1]}))
    with sizing_cycle_cache():  # the live step
        cached_closed_trades(store)
        with _HeldScope(body=lambda: cached_closed_trades(store)):
            pass  # the leftover enters after the live scope, then closes first
        reads_before = store.reads
        for _ in range(5):
            cached_closed_trades(store)
        # One re-read under the handed-over (fresh) epoch, then served from cache.
        assert store.reads - reads_before == 1
    assert _state_is_clean()


def test_br007_warn_once_keeps_deduplicating_for_the_live_scope(caplog):
    log = logging.getLogger("test.br24.warn")
    with sizing_cycle_cache():
        with _HeldScope():
            pass  # late leftover enters and closes
        with caplog.at_level(logging.WARNING, logger="test.br24.warn"):
            caplog.clear()
            kelly.warn_once_per_cycle(log, "same %s", "msg")
            kelly.warn_once_per_cycle(log, "same %s", "msg")
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and r.getMessage() == "same msg"]
    assert len(warned) == 1


def test_handover_goes_to_the_most_recently_opened_remaining_scope():
    me = threading.get_ident()
    with sizing_cycle_cache():  # A: oldest, this thread
        with _HeldScope() as b:  # B
            with _HeldScope() as c:  # C: newest, closes first
                assert kelly._CYCLE_OPEN[kelly._CYCLE_OWNER] == c.thread.ident
                c.release_and_join()
                # B (not the older A) is the most recently opened remaining scope.
                assert kelly._CYCLE_OPEN[kelly._CYCLE_OWNER] == b.thread.ident
        # B closed on leaving its ``with``: A, this thread's scope, is all that is left.
        assert kelly._CYCLE_OPEN[kelly._CYCLE_OWNER] == me
    assert _state_is_clean()


def test_a_read_in_flight_under_the_leftovers_epoch_cannot_plant_into_the_handed_over_epoch():
    store = _Store(pd.DataFrame({"x": [1]}))
    computing = threading.Event()
    finish = threading.Event()
    out = {}

    def slow():
        computing.set()
        finish.wait(10)
        return ("stale",)

    def reader():
        out["reader"] = cached_cycle_value(store, "k", slow)

    with sizing_cycle_cache():  # the live step
        leftover = _HeldScope()
        with leftover:
            r = threading.Thread(target=reader, daemon=True)
            r.start()
            assert computing.wait(10)  # computing under the leftover's epoch
            leftover.release_and_join()  # the leftover closes: ownership moves on
        finish.set()
        r.join(10)
        assert out["reader"] == ("stale",)  # its own caller still gets its value
        assert cached_cycle_value(store, "k", lambda: ("fresh",)) == ("fresh",)
    assert _state_is_clean()


def test_nothing_is_served_outside_once_every_scope_has_closed():
    store = _Store(pd.DataFrame({"x": [1]}))
    with sizing_cycle_cache():
        cached_closed_trades(store)
        with _HeldScope(body=lambda: cached_closed_trades(store)):
            pass
        cached_closed_trades(store)
    store.df = pd.DataFrame({"x": [9]})
    assert cached_closed_trades(store)["x"].tolist() == [9]
    assert _state_is_clean()
