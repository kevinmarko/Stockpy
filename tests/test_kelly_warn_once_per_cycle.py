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
