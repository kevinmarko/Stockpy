"""Batch review 22 br001-br003: the sizing cycle cache (sizing/kelly.py).

br003: ``_CYCLE_DEPTH`` is process-wide. A step thread abandoned on a timeout
that never leaves its ``sizing_cycle_cache()`` scope used to keep the depth
above zero, so every later cycle reused its closed-trades frame and Kelly memo,
including on the advisory path that sizes the real-money queue. Each scope
entry now starts a fresh epoch.

br002: on the first memo miss the advisory thread pool computed the bootstrap
(and logged its line) once per thread. One compute per epoch now.

br001: both aggregate paths read (and copied) the whole closed-trades table
once per symbol even on a memo hit. The read now happens only on a miss.

See docs/known_issues/batch_review_22_fixes_2026_12.md.
"""
import threading
import time

import pandas as pd
import pytest

from sizing import kelly
from sizing.kelly import cached_closed_trades, cached_cycle_value, sizing_cycle_cache


def _book(n=40) -> pd.DataFrame:
    ts = pd.Timestamp("2026-11-18", tz="UTC")
    rows = []
    for i in range(n):
        win = i % 5 not in (0, 1)
        rows.append({
            "entry_price": 100.0, "exit_price": 104.0 if win else 98.0, "side": "long",
            "entry_ts": ts + pd.Timedelta(minutes=i), "exit_ts": ts + pd.Timedelta(days=1, minutes=i),
            "strategy": "main_pipeline", "symbol": "AAPL",
        })
    return pd.DataFrame(rows)


class _Store:
    def __init__(self, df):
        self.df = df
        self.reads = 0

    def closed_trades_df(self):
        self.reads += 1
        return self.df


class _LeakedScope:
    """A thread that enters sizing_cycle_cache() and stays inside it until released,
    like a step thread abandoned on a timeout."""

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

    def __enter__(self):
        self.thread.start()
        assert self.entered.wait(10)
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(10)
        return False


def test_leaked_scope_frame_is_not_reused_by_a_new_cycle():
    store = _Store(pd.DataFrame({"x": [1]}))
    with _LeakedScope(body=lambda: cached_closed_trades(store)):
        store.df = pd.DataFrame({"x": [2]})  # new trades closed since
        with sizing_cycle_cache():
            seen = cached_closed_trades(store)
    assert seen["x"].tolist() == [2]
    assert kelly._CYCLE_DEPTH == 0


def test_leaked_scope_memo_is_not_reused_by_a_new_cycle():
    store = _Store(_book())
    with _LeakedScope(body=lambda: cached_cycle_value(store, "k", lambda: ("old",))):
        with sizing_cycle_cache():
            seen = cached_cycle_value(store, "k", lambda: ("new",))
    assert seen == ("new",)


def test_value_computed_under_an_ended_epoch_is_never_planted_in_a_new_one():
    store = _Store(_book())
    computing = threading.Event()
    finish = threading.Event()
    out = {}

    def slow_compute():
        computing.set()
        finish.wait(10)
        return ("stale",)

    def leftover():
        with sizing_cycle_cache():
            out["leftover"] = cached_cycle_value(store, "k", slow_compute)

    t = threading.Thread(target=leftover, daemon=True)
    t.start()
    assert computing.wait(10)
    with sizing_cycle_cache():  # the next cycle starts while the leftover computes
        finish.set()
        t.join(10)
        seen = cached_cycle_value(store, "k", lambda: ("fresh",))
    assert out["leftover"] == ("stale",)  # its own caller still gets its value
    assert seen == ("fresh",)


def test_leftover_stuck_in_compute_does_not_block_a_new_cycle():
    store = _Store(_book())
    computing = threading.Event()
    finish = threading.Event()

    def stuck():
        computing.set()
        finish.wait(10)
        return ("stuck",)

    def leftover():
        with sizing_cycle_cache():
            cached_cycle_value(store, "k", stuck)

    t = threading.Thread(target=leftover, daemon=True)
    t.start()
    assert computing.wait(10)
    try:
        result = {}

        def new_cycle():
            with sizing_cycle_cache():
                result["v"] = cached_cycle_value(store, "k", lambda: ("new",))

        n = threading.Thread(target=new_cycle, daemon=True)
        n.start()
        n.join(3)
        assert not n.is_alive(), "new cycle blocked behind a leftover compute"
        assert result["v"] == ("new",)
    finally:
        finish.set()
        t.join(10)


def test_concurrent_first_miss_computes_once():
    store = _Store(_book())
    calls = []
    gate = threading.Barrier(8)

    def compute():
        calls.append(1)
        time.sleep(0.05)
        return ("v",)

    results = []

    def worker():
        gate.wait(5)
        results.append(cached_cycle_value(store, "k", compute))

    with sizing_cycle_cache():
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
    assert results == [("v",)] * 8
    assert len(calls) == 1


def test_compute_that_raises_is_not_cached_and_releases_the_lock():
    store = _Store(_book())
    with sizing_cycle_cache():
        with pytest.raises(RuntimeError):
            cached_cycle_value(store, "k", lambda: (_ for _ in ()).throw(RuntimeError("x")))
        assert cached_cycle_value(store, "k", lambda: ("ok",)) == ("ok",)


def test_nested_scope_keeps_working_after_inner_exit():
    store = _Store(pd.DataFrame({"x": [1]}))
    with sizing_cycle_cache():
        cached_closed_trades(store)
        with sizing_cycle_cache():
            cached_closed_trades(store)
        cached_closed_trades(store)
        cached_closed_trades(store)
    # outer read, inner (fresh epoch) read, then one re-read under the inner epoch's cache
    assert store.reads <= 3


@pytest.mark.parametrize("path", ["strategy_engine", "advisory"])
def test_memo_hit_does_not_read_or_copy_the_table_per_symbol(monkeypatch, path):
    import engine.advisory as advisory
    import strategy_engine as se

    mod = se if path == "strategy_engine" else advisory
    calls = []
    real = mod.cached_closed_trades

    def counting(store):
        calls.append(1)
        return real(store)

    monkeypatch.setattr(mod, "cached_closed_trades", counting)
    store = _Store(_book())
    with sizing_cycle_cache():
        for _ in range(10):
            if path == "strategy_engine":
                se.StrategyEngine(transactions_store=store)._calculate_kelly_sizing(realized_vol=0.20)
            else:
                advisory._compute_kelly_sizing_detailed(0.2, store, 0.05)
    assert len(calls) == 1
    assert store.reads == 1


def test_strategy_engine_read_failure_still_logged_and_not_memoized(caplog):
    import strategy_engine as se

    class _Flaky:
        n = 0

        def closed_trades_df(self):
            self.n += 1
            if self.n == 1:
                raise RuntimeError("db locked")
            return _book()

    store = _Flaky()
    with sizing_cycle_cache():
        first = se.StrategyEngine(transactions_store=store)._calculate_kelly_sizing(realized_vol=0.20)
        second = se.StrategyEngine(transactions_store=store)._calculate_kelly_sizing(realized_vol=0.20)
    assert "failed to read transactions store: db locked" in caplog.text
    assert not first[1].startswith("aggregate_kelly_5th_pct")
    assert second[1].startswith("aggregate_kelly_5th_pct(n=40,")


# ---------------------------------------------------------------------------
# Batch review 23 br001/br002: a scope leaked on ANOTHER thread must not keep the
# last cycle's data readable after that cycle ends.
# ---------------------------------------------------------------------------

def test_br23_ended_cycle_data_is_not_served_outside_any_scope_under_a_leak():
    store = _Store(pd.DataFrame({"x": [1]}))
    with _LeakedScope():
        # A scope is only ever leaked by a step timeout, and the runner announces
        # that (mark_cycle_abandoned -> abandon_open_scopes; batch review 24 br002).
        # Without the announcement an older scope on another thread is
        # indistinguishable from a live one, and a closing newer scope hands it the
        # caches (br007), so the test makes the announcement the runner makes.
        kelly.abandon_open_scopes()
        with sizing_cycle_cache():
            assert cached_closed_trades(store)["x"].tolist() == [1]
            assert cached_cycle_value(store, "k", lambda: ("cycle",)) == ("cycle",)
        # The cycle ended; a caller outside any scope (an MCP recommendation)
        # must read the store, not the ended cycle's frame or memo.
        store.df = pd.DataFrame({"x": [100]})
        assert cached_closed_trades(store)["x"].tolist() == [100]
        assert cached_cycle_value(store, "k", lambda: ("fresh",)) == ("fresh",)
        assert kelly._CYCLE_TRADES == {} and kelly._CYCLE_MEMO == {}
    assert kelly._CYCLE_DEPTH == 0 and kelly._CYCLE_OPEN == {} and kelly._CYCLE_OWNER is None


def test_br23_warn_once_set_resets_when_a_new_scope_starts_under_a_leak(caplog):
    import logging

    log = logging.getLogger("test.br23.warn")
    with _LeakedScope(body=lambda: kelly.warn_once_per_cycle(log, "same %s", "msg")):
        caplog.clear()  # drop the leaked scope's own (first) warning
        with caplog.at_level(logging.WARNING, logger="test.br23.warn"):
            with sizing_cycle_cache():
                kelly.warn_once_per_cycle(log, "same %s", "msg")
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and r.getMessage() == "same msg"]
    assert len(warned) == 1     # main: 0, suppressed as a repeat of the leaked scope's


def test_br23_nested_scope_still_caches_while_a_leak_exists():
    store = _Store(pd.DataFrame({"x": [1]}))
    with _LeakedScope():
        with sizing_cycle_cache():
            cached_closed_trades(store)
            with sizing_cycle_cache():
                cached_closed_trades(store)
            cached_closed_trades(store)
            cached_closed_trades(store)
    assert store.reads <= 3
