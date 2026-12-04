"""aggregate_kelly_lower_bound's bootstrap runs once per sizing cycle, not once per symbol.

Live evidence (2026-12-03 19:09 ET cycle): 264 identical "aggregate Kelly: ..." INFO lines,
one 1000-resample bootstrap per symbol. See
docs/known_issues/kelly_aggregate_per_symbol_bootstrap_2026_12.md.
"""
import logging

import pandas as pd
import pytest

from sizing import kelly
from sizing.kelly import sizing_cycle_cache

_INFO = "aggregate Kelly:"


def _book(n=40) -> pd.DataFrame:
    """n model trades, 60% wins +4%, losses -2%: a positive, finite Kelly sample."""
    ts = pd.Timestamp("2026-11-18", tz="UTC")
    rows = []
    for i in range(n):
        win = i % 5 != 0 and i % 5 != 1  # 3 of 5 win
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


@pytest.fixture()
def boot_calls(monkeypatch):
    calls = []
    real = kelly.bootstrap_kelly_confidence

    def counting(*a, **k):
        calls.append((a, k))
        return real(*a, **k)

    monkeypatch.setattr(kelly, "bootstrap_kelly_confidence", counting)
    return calls


def _engine_weight(store):
    from strategy_engine import StrategyEngine

    return StrategyEngine(transactions_store=store)._calculate_kelly_sizing(realized_vol=0.20)


def _info(caplog):
    return [r for r in caplog.records if r.levelno == logging.INFO and _INFO in r.getMessage()]


def test_strategy_engine_aggregate_path_bootstraps_once_per_cycle(boot_calls):
    store = _Store(_book())
    with sizing_cycle_cache():
        results = [_engine_weight(store) for _ in range(12)]
    assert len(boot_calls) == 1
    assert all(r == results[0] for r in results)
    assert results[0][1].startswith("aggregate_kelly_5th_pct(n=40,")


def test_cycle_memo_returns_exactly_what_an_uncached_call_returns(boot_calls):
    store = _Store(_book())
    uncached = _engine_weight(store)
    with sizing_cycle_cache():
        first = _engine_weight(store)
        again = _engine_weight(store)
    assert first == again == uncached


def test_advisory_path_bootstraps_once_per_cycle(boot_calls):
    from engine.advisory import _compute_kelly_sizing_detailed

    store = _Store(_book())
    with sizing_cycle_cache():
        results = [_compute_kelly_sizing_detailed(0.2, store, 0.05) for _ in range(8)]
    assert len(boot_calls) == 1
    assert all(r == results[0] for r in results)


def test_different_fraction_or_cap_computes_separately(boot_calls):
    # StrategyEngine (settings) and advisory (CONFIG) must not share an entry when
    # their fraction/cap differ.
    store = _Store(_book())
    df = _book()
    calls = []
    with sizing_cycle_cache():
        for fraction, cap in [(0.25, 0.10), (0.25, 0.10), (0.5, 0.10), (0.25, 0.20)]:
            calls.append(kelly.cached_cycle_value(
                store, kelly.aggregate_kelly_memo_key(fraction=fraction, cap=cap),
                lambda f=fraction, c=cap: kelly.aggregate_kelly_lower_bound(df, fraction=f, cap=c),
            ))
    assert len(boot_calls) == 3
    assert calls[0] == calls[1]


def test_outside_a_cycle_every_call_computes(boot_calls):
    store = _Store(_book())
    for _ in range(3):
        _engine_weight(store)
    assert len(boot_calls) == 3


def test_info_line_logged_once_per_cycle(boot_calls, caplog):
    caplog.set_level(logging.INFO, logger="sizing.kelly")
    store = _Store(_book())
    with sizing_cycle_cache():
        for _ in range(10):
            _engine_weight(store)
    assert len(_info(caplog)) == 1


def test_memo_cleared_when_cycle_exits_including_on_exception(boot_calls):
    store = _Store(_book())
    with sizing_cycle_cache():
        _engine_weight(store)
        _engine_weight(store)
    assert len(boot_calls) == 1
    with pytest.raises(RuntimeError):
        with sizing_cycle_cache():
            _engine_weight(store)
            raise RuntimeError("cycle aborted")
    assert len(boot_calls) == 2
    assert kelly._CYCLE_MEMO == {}
    with sizing_cycle_cache():
        _engine_weight(store)
    assert len(boot_calls) == 3


def test_failed_store_read_is_not_memoized(boot_calls):
    class _Flaky:
        n = 0

        def closed_trades_df(self):
            self.n += 1
            if self.n == 1:
                raise RuntimeError("db locked")
            return _book()

    store = _Flaky()
    with sizing_cycle_cache():
        first = _engine_weight(store)
        second = _engine_weight(store)
    assert not first[1].startswith("aggregate_kelly_5th_pct")
    assert second[1].startswith("aggregate_kelly_5th_pct(n=40,")
