"""Kelly "not enough trades" warnings log once per sizing cycle, not per symbol."""
import logging

import pandas as pd

from sizing import kelly
from sizing.kelly import (
    estimate_win_rate_and_payoff,
    sizing_cycle_cache,
    warn_once_per_cycle,
)

_MSG = "estimate_win_rate_and_payoff: only %d closed trades available"


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING and "only" in r.getMessage()]


def _few_trades(n=3) -> pd.DataFrame:
    return pd.DataFrame({
        "entry_price": [100.0] * n, "exit_price": [101.0] * n,
        "side": ["long"] * n,
        "exit_ts": pd.date_range("2026-01-01", periods=n),
    })


def test_repeats_inside_a_cycle_warn_once(caplog):
    caplog.set_level(logging.DEBUG, logger="sizing.kelly")
    with sizing_cycle_cache():
        for _ in range(3):
            estimate_win_rate_and_payoff(_few_trades())
    assert len(_warnings(caplog)) == 1
    assert any(r.levelno == logging.DEBUG and "repeat" in r.getMessage() for r in caplog.records)


def test_new_cycle_warns_again(caplog):
    caplog.set_level(logging.DEBUG, logger="sizing.kelly")
    for _ in range(2):
        with sizing_cycle_cache():
            estimate_win_rate_and_payoff(_few_trades())
            estimate_win_rate_and_payoff(_few_trades())
    assert len(_warnings(caplog)) == 2


def test_outside_cycle_every_call_warns(caplog):
    caplog.set_level(logging.DEBUG, logger="sizing.kelly")
    for _ in range(3):
        estimate_win_rate_and_payoff(_few_trades())
    assert len(_warnings(caplog)) == 3


def test_distinct_messages_each_warn_once(caplog):
    caplog.set_level(logging.DEBUG, logger="sizing.kelly")
    with sizing_cycle_cache():
        estimate_win_rate_and_payoff(_few_trades(3))
        estimate_win_rate_and_payoff(_few_trades(4))
        estimate_win_rate_and_payoff(_few_trades(3))
    assert len(_warnings(caplog)) == 2


def test_nested_cycle_keeps_seen_set_until_outermost_exits(caplog):
    log = logging.getLogger("sizing.kelly.test_helper")
    caplog.set_level(logging.DEBUG, logger=log.name)
    with sizing_cycle_cache():
        with sizing_cycle_cache():
            warn_once_per_cycle(log, "x %d", 1)
        warn_once_per_cycle(log, "x %d", 1)
    assert not kelly._CYCLE_WARNED
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def _stable_band_trades(n=30) -> pd.DataFrame:
    """n trades (MIN_TRADES_REQUIRED <= n < MIN_TRADES_FOR_CONFIDENCE) with wins and losses."""
    return pd.DataFrame({
        "entry_price": [100.0] * n,
        "exit_price": [102.0 if i % 2 else 99.0 for i in range(n)],
        "side": ["long"] * n,
        "exit_ts": pd.date_range("2026-01-01", periods=n),
    })


def _stable_warnings(caplog):
    return [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "stable estimate" in r.getMessage()
    ]


def test_stable_estimate_band_warns_once_inside_a_cycle(caplog):
    caplog.set_level(logging.DEBUG, logger="sizing.kelly")
    with sizing_cycle_cache():
        for _ in range(3):
            estimate_win_rate_and_payoff(_stable_band_trades(30))
    assert len(_stable_warnings(caplog)) == 1


def test_stable_estimate_band_outside_a_cycle_warns_every_call(caplog):
    caplog.set_level(logging.DEBUG, logger="sizing.kelly")
    for _ in range(3):
        estimate_win_rate_and_payoff(_stable_band_trades(30))
    assert len(_stable_warnings(caplog)) == 3


def test_cached_cycle_value_computes_once_per_store_and_key():
    store_a, store_b = object(), object()
    calls = []

    def compute():
        calls.append(1)
        return (0.5, 1.5, 30)

    with sizing_cycle_cache():
        assert kelly.cached_cycle_value(store_a, "k", compute) == (0.5, 1.5, 30)
        assert kelly.cached_cycle_value(store_a, "k", compute) == (0.5, 1.5, 30)
        assert len(calls) == 1
        kelly.cached_cycle_value(store_a, "other", compute)
        kelly.cached_cycle_value(store_b, "k", compute)
        assert len(calls) == 3
    assert not kelly._CYCLE_MEMO
    kelly.cached_cycle_value(store_a, "k", compute)
    kelly.cached_cycle_value(store_a, "k", compute)
    assert len(calls) == 5  # outside a cycle: computed on every call


def test_cached_cycle_value_does_not_cache_a_raise():
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("store down")

    with sizing_cycle_cache():
        for _ in range(2):
            try:
                kelly.cached_cycle_value(object(), "k", boom)
            except RuntimeError:
                pass
    assert len(calls) == 2
