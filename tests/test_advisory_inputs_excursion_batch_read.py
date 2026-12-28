"""Batch review 13 (br019): the advisory excursion pre-compute in
``pipeline/advisory_inputs.py::build_context_extras`` reads the trade ledger
once per cycle (``get_trade_histories_batch``) and runs ``filter_model_trades``
once on the combined frame, instead of one query and one filter per symbol.
The per-symbol excursion values it exports are unchanged.
"""
from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest

import execution.model_trade_policy as mtp
import pipeline.advisory_inputs as ai
from settings import settings
from tests.test_advisory_benchmark_and_core_input_parity import _MACRO, _Market, _ohlcv
from transactions_store import TransactionsStore


class _CountingStore:
    def __init__(self, inner: TransactionsStore):
        self._inner = inner
        self.single = 0
        self.batch = 0

    def get_trade_history(self, symbol):
        self.single += 1
        return self._inner.get_trade_history(symbol)

    def get_trade_histories_batch(self, symbols):
        self.batch += 1
        return self._inner.get_trade_histories_batch(symbols)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False, raising=False)
    inner = TransactionsStore(db_url="sqlite:///:memory:")
    bars = {s: _ohlcv(300, i + 10, 0.1) for i, s in enumerate(("AAA", "BBB", "CCC", "DDD"))}
    for sym in ("AAA", "BBB", "CCC"):
        tid = inner.record_trade(sym, "long", datetime(2026, 9, 1, 15, 0), 100.0, 10.0,
                                 strategy="main_pipeline")
        inner.close_trade(tid, datetime(2026, 10, 1, 15, 0), 105.0)
    # A manual trade is never a model outcome: DDD gets no excursion.
    tid = inner.record_trade("DDD", "long", datetime(2026, 9, 1, 15, 0), 100.0, 10.0,
                             strategy="Manual Trade")
    inner.close_trade(tid, datetime(2026, 10, 1, 15, 0), 105.0)
    store = _CountingStore(inner)
    monkeypatch.setattr("engine.advisory._get_transactions_store", lambda: store)
    # The scoring edge-ratio map reads the ledger its own (cycle-cached) way.
    monkeypatch.setattr(ai, "build_scoring_edge_ratio_map", lambda *a, **k: {})
    calls = {"filter": 0}
    real_filter = mtp.filter_model_trades

    def _counting_filter(*a, **k):
        calls["filter"] += 1
        return real_filter(*a, **k)

    monkeypatch.setattr(mtp, "filter_model_trades", _counting_filter)
    return bars, store, calls


def test_one_batch_read_and_one_filter_per_cycle(_env):
    bars, store, calls = _env
    extras = ai.build_context_extras(list(bars), bars, _MACRO, _Market(bars),
                                     benchmark_bars=_ohlcv(300, 99, 0.1))
    assert store.single == 0, "per-symbol get_trade_history must not be called"
    assert store.batch == 1
    assert calls["filter"] == 1
    exc = extras.get("excursion") or {}
    assert set(exc) == {"AAA", "BBB", "CCC"}  # DDD's manual trade never counts
    for sym in ("AAA", "BBB", "CCC"):
        assert set(exc[sym]) == {"MFE", "MAE", "Edge Ratio", "Realized Slippage"}


def test_measured_slippage_reaches_the_symbol_it_belongs_to(_env, monkeypatch):
    bars, store, _calls = _env
    bbb = int(store._inner.get_trade_history("BBB")["trade_id"].iloc[0])
    monkeypatch.setattr("execution.trade_context.entry_slippage_by_trade", lambda engine, ids: {bbb: 0.0012})
    extras = ai.build_context_extras(list(bars), bars, _MACRO, _Market(bars),
                                     benchmark_bars=_ohlcv(300, 99, 0.1))
    exc = extras["excursion"]
    assert exc["BBB"]["Realized Slippage"] == 0.0012
    assert all(exc[s]["Realized Slippage"] != exc[s]["Realized Slippage"] for s in ("AAA", "CCC"))


def test_failed_batch_read_degrades_to_no_excursion(_env, monkeypatch):
    bars, store, _calls = _env

    def _boom(symbols):
        raise RuntimeError("db locked")

    monkeypatch.setattr(store, "get_trade_histories_batch", _boom)
    extras = ai.build_context_extras(list(bars), bars, _MACRO, _Market(bars),
                                     benchmark_bars=_ohlcv(300, 99, 0.1))
    assert "excursion" not in extras
    assert isinstance(extras, dict) and extras  # the rest of the cycle's extras still built
