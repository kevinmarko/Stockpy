"""
tests/test_partial_fetch_on_timeout.py
======================================
settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT (2026-11-16, default False).

On 2026-11-16 the 13:29 ET daemon cycle's fundamentals and technical batch
fetches both hit DATA_FETCH_TASK_TIMEOUT_SECONDS. fetch_all_data_async()
discarded each whole batch, the empty price map tripped the MockDataEngine
fallback and the 37-symbol cycle went synthetic. With the flag on, each batch
fetcher records finished symbols in a data.partial_results.PartialResults sink
and a timeout keeps them (technical bars only above
DATA_FETCH_PARTIAL_MIN_COVERAGE).

Covers:
  - PartialResults: copy-on-snapshot, None never stored
  - flag off: byte-identical behavior -- no sink passed, a timeout returns {}
  - flag on: a timed-out technical batch keeps finished symbols at/above the
    coverage floor and discards them below it
  - flag on: a timed-out fundamentals batch keeps any finished symbols
  - flag on: a NON-timeout failure never salvages (the batch itself broke)
  - engines whose fetchers take no ``sink`` (MockDataEngine) are called with
    their exact old signature
  - the real DataEngine / HistoricalStore batch fetchers fill the sink
"""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import main_orchestrator as mo
from data.historical_store import HistoricalStore
from data.partial_results import PartialResults
from data_engine import DataEngine, MockDataEngine


def _bars(rows: int = 3) -> pd.DataFrame:
    dates = pd.date_range("2025-01-01", periods=rows)
    return pd.DataFrame(
        {"Open": [1.0] * rows, "High": [1.0] * rows, "Low": [1.0] * rows,
         "Close": [1.0] * rows, "Volume": [1] * rows},
        index=dates,
    )


class _StallingEngine:
    """Fetchers record ``finish`` symbols into the sink, then stall (or raise)."""

    def __init__(self, finish_tech, finish_fund, *, raise_instead=False):
        self.finish_tech = list(finish_tech)
        self.finish_fund = list(finish_fund)
        self.raise_instead = raise_instead
        self.release = threading.Event()
        self.tech_kwargs: dict = {}
        self.fund_kwargs: dict = {}

    def fetch_macro_raw(self):
        return {"T10Y2Y": 0.5}

    def _stall(self):
        if self.raise_instead:
            raise RuntimeError("provider exploded mid-batch")
        self.release.wait(timeout=10)
        return {}

    def fetch_fundamentals_raw(self, tickers, sink=None):
        self.fund_kwargs = {"sink": sink}
        for sym in self.finish_fund:
            if sink is not None:
                sink.put(sym, {"info": {"sym": sym}, "dividends": pd.Series(dtype="float64")})
        return self._stall()

    def fetch_technical_raw_cached(self, tickers, sink=None):
        self.tech_kwargs = {"sink": sink}
        for sym in self.finish_tech:
            if sink is not None:
                sink.put(sym, _bars())
        return self._stall()


@pytest.fixture
def fast_timeout(monkeypatch):
    monkeypatch.setattr(mo.settings, "DATA_FETCH_TASK_TIMEOUT_SECONDS", 0.3)


def _run(engine, tickers):
    # asyncio.run() joins the default executor on exit, so the stalled worker
    # must be released shortly after the 0.3 s timeout fires -- after the
    # caller has already taken its snapshot.
    timer = threading.Timer(0.6, engine.release.set)
    timer.start()
    try:
        return asyncio.run(mo.fetch_all_data_async(engine, tickers))
    finally:
        engine.release.set()
        timer.cancel()


class TestPartialResults:
    def test_snapshot_is_a_copy_late_writes_do_not_change_it(self):
        sink = PartialResults()
        sink.put("AAPL", 1)
        snap = sink.snapshot()
        sink.put("MSFT", 2)
        assert snap == {"AAPL": 1}
        assert len(sink) == 2

    def test_none_is_never_stored(self):
        sink = PartialResults()
        sink.put("AAPL", None)
        assert sink.snapshot() == {}


class TestFlagOff:
    def test_default_is_off(self):
        from settings import Settings

        assert Settings.model_fields["DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT"].default is False

    def test_timeout_discards_batch_and_no_sink_is_passed(self, monkeypatch, fast_timeout):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", False)
        tickers = ["A", "B", "C", "D"]
        engine = _StallingEngine(finish_tech=tickers + ["SPY"], finish_fund=tickers)
        macro_raw, fund_raw, tech_raw = _run(engine, tickers)
        assert macro_raw == {"T10Y2Y": 0.5}
        assert fund_raw == {}
        assert tech_raw == {}
        assert engine.tech_kwargs == {"sink": None}
        assert engine.fund_kwargs == {"sink": None}


class TestFlagOn:
    @pytest.fixture(autouse=True)
    def _on(self, monkeypatch, fast_timeout):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", True)
        monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8)

    def test_technical_timeout_keeps_finished_symbols_above_floor(self):
        tickers = ["A", "B", "C", "D"]  # + SPY benchmark = 5 requested
        engine = _StallingEngine(finish_tech=["A", "B", "C", "SPY"], finish_fund=[])
        _, _, tech_raw = _run(engine, tickers)
        assert set(tech_raw) == {"A", "B", "C", "SPY"}  # 4/5 = 80% >= 80%
        assert isinstance(engine.tech_kwargs["sink"], PartialResults)

    def test_technical_timeout_below_floor_discards(self):
        tickers = ["A", "B", "C", "D"]
        engine = _StallingEngine(finish_tech=["A", "B", "C"], finish_fund=[])
        _, _, tech_raw = _run(engine, tickers)
        assert tech_raw == {}  # 3/5 = 60% < 80%: today's behavior

    def test_fundamentals_timeout_keeps_any_finished_symbols(self):
        tickers = ["A", "B", "C", "D"]
        engine = _StallingEngine(finish_tech=[], finish_fund=["A"])
        _, fund_raw, _ = _run(engine, tickers)
        assert set(fund_raw) == {"A"}

    def test_non_timeout_failure_never_salvages(self):
        tickers = ["A", "B"]
        engine = _StallingEngine(
            finish_tech=["A", "B", "SPY"], finish_fund=["A", "B"], raise_instead=True,
        )
        _, fund_raw, tech_raw = _run(engine, tickers)
        assert fund_raw == {}
        assert tech_raw == {}

    def test_engine_without_sink_parameter_keeps_old_call_shape(self):
        # MockDataEngine's fetchers take no ``sink``; passing one would TypeError.
        macro_raw, fund_raw, tech_raw = asyncio.run(
            mo.fetch_all_data_async(MockDataEngine(), ["AAPL"])
        )
        assert "AAPL" in tech_raw and "SPY" in tech_raw
        assert fund_raw


class TestRealFetchersFillTheSink:
    def test_fetch_technical_raw_fills_sink(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 2)

        def _ticker(symbol):
            m = MagicMock()
            m.history.return_value = pd.DataFrame() if symbol == "BAD" else _bars()
            return m

        sink = PartialResults()
        with patch("yfinance.Ticker", side_effect=_ticker):
            out = DataEngine(fred_api_key=None).fetch_technical_raw(["AAPL", "MSFT", "BAD"], sink=sink)
        assert set(out) == {"AAPL", "MSFT"}
        assert set(sink.snapshot()) == {"AAPL", "MSFT"}

    def test_fetch_fundamentals_raw_fills_sink(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 2)
        provider = MagicMock()
        provider.get_fundamentals.side_effect = lambda s: {"trailingPE": 10.0}
        div = MagicMock()
        div.dividends = pd.Series(dtype="float64")
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=provider), \
                patch("yfinance.Ticker", return_value=div):
            out = DataEngine(fred_api_key=None).fetch_fundamentals_raw(["AAPL", "MSFT"], sink=sink)
        assert set(out) == set(sink.snapshot()) == {"AAPL", "MSFT"}

    def test_get_bars_bulk_fills_sink_and_skips_failures(self, monkeypatch, tmp_path):
        store = HistoricalStore(db_path=str(tmp_path / "partial.db"))

        def _get_bars(sym, lookback_days, provider=None):
            if sym == "BAD":
                raise RuntimeError("boom")
            if sym == "EMPTY":
                return pd.DataFrame()
            return _bars()

        monkeypatch.setattr(store, "get_bars", _get_bars)
        sink = PartialResults()
        out = store.get_bars_bulk(["AAPL", "BAD", "EMPTY"], sink=sink)
        assert "AAPL" in out
        assert set(sink.snapshot()) == {"AAPL"}

    def test_fetch_technical_raw_cached_passes_sink_through(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        fake_store = MagicMock()
        fake_store.get_bars_bulk.return_value = {"AAPL": _bars()}
        sink = PartialResults()
        with patch("data.historical_store.HistoricalStore", return_value=fake_store), \
                patch("data.market_data.get_provider", return_value=MagicMock()):
            DataEngine(fred_api_key=None).fetch_technical_raw_cached(["AAPL"], sink=sink)
        assert fake_store.get_bars_bulk.call_args.kwargs["sink"] is sink
