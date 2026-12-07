"""Batch review 25 br001: a cycle that ends WITHOUT a step-timeout announcement
must not leave a leaked sizing scope able to inherit the cache.

A step timeout announces its leak (``mark_cycle_abandoned`` ->
``sizing.kelly.abandon_open_scopes``). A cycle that ends by cancellation
(shutdown, an interrupt) only reaches ``main_orchestrator._main_body_impl``'s
``finally``, which calls ``close_cycle``. The worker thread ``to_thread`` started
cannot be cancelled and stays inside its ``sizing_cycle_cache()`` scope. Before
this fix ``close_cycle`` did not drop it, so when the NEXT cycle's scope closed,
ownership passed to the dead scope (batch review 24 br007's any-thread handover)
and callers outside any cycle (an MCP ``get_recommendation``) were served a frozen
closed-trades frame and Kelly memo: batch review 23 br001 reopened.

See docs/known_issues/batch_review_25_fixes_2026_12.md.
"""
import threading
from types import SimpleNamespace

import pandas as pd

from pipeline.cycle_abandon import close_cycle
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
    like a step thread left running when its cycle was cancelled."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        with sizing_cycle_cache():
            self.entered.set()
            self.release.wait(10)

    def __enter__(self):
        self.thread.start()
        assert self.entered.wait(10)
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(10)
        assert not self.thread.is_alive()
        return False


def test_close_cycle_drops_a_scope_the_cancelled_cycle_left_open():
    store = _Store(pd.DataFrame({"x": [1]}))
    with _HeldScope():
        close_cycle(SimpleNamespace(context_extras={}), "cancelled")   # no timeout announcement
        with sizing_cycle_cache():                                     # the next cycle
            assert cached_closed_trades(store)["x"].tolist() == [1]
            assert cached_cycle_value(store, "k", lambda: ("cycle",)) == ("cycle",)
        # The next cycle ended: the leftover scope must not have inherited the caches.
        assert kelly._CYCLE_OWNER is None
        store.df = pd.DataFrame({"x": [100]})
        assert cached_closed_trades(store)["x"].tolist() == [100]       # read from the store
        assert cached_cycle_value(store, "k", lambda: ("fresh",)) == ("fresh",)
        assert kelly._CYCLE_TRADES == {} and kelly._CYCLE_MEMO == {}
    assert kelly._CYCLE_DEPTH == 0 and kelly._CYCLE_OPEN == {} and kelly._CYCLE_OWNER is None


def test_close_cycle_on_a_normal_end_leaves_no_scope_and_is_harmless():
    store = _Store(pd.DataFrame({"x": [1]}))
    close_cycle(SimpleNamespace(context_extras={}))
    with sizing_cycle_cache():
        cached_closed_trades(store)
        cached_closed_trades(store)
    assert store.reads == 1                                            # caching still works
    assert kelly._CYCLE_OPEN == {} and kelly._CYCLE_OWNER is None
