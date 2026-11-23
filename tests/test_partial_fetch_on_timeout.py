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
  - flag on: a timed-out fundamentals batch keeps finished symbols at/above
    the same coverage floor (since 2026-11-17; was "any")
  - flag on: a NON-timeout failure never salvages (the batch itself broke)
  - engines whose fetchers take no ``sink`` (MockDataEngine) are called with
    their exact old signature
  - the real DataEngine / HistoricalStore batch fetchers fill the sink
"""
from __future__ import annotations

import asyncio
import threading
import time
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

    def _stall(self, sink=None):
        """With a sink (flag on), stall until the orchestrator's timeout path
        closes it (``_salvage_partial``), not until ``_run``'s wall-clock
        Timer: that Timer starts before ``asyncio.run`` and could beat the
        0.3 s per-task timeout on a CPU-starved xdist worker, so the batch
        "finished" normally and nothing was salvaged (same race as
        tests/test_partial_fetch_salvage_fixes.py, 2026-11-23). Without a
        sink nothing closes, so the Timer releases it. 10 s is a hang backstop.
        """
        if self.raise_instead:
            raise RuntimeError("provider exploded mid-batch")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if sink is not None:
                if sink.closed:
                    break
            elif self.release.is_set():
                break
            time.sleep(0.005)
        return {}

    def fetch_fundamentals_raw(self, tickers, sink=None):
        self.fund_kwargs = {"sink": sink}
        for sym in self.finish_fund:
            if sink is not None:
                sink.put(sym, {"info": {"sym": sym}, "dividends": pd.Series(dtype="float64")})
        return self._stall(sink)

    def fetch_technical_raw_cached(self, tickers, sink=None):
        self.tech_kwargs = {"sink": sink}
        for sym in self.finish_tech:
            if sink is not None:
                sink.put(sym, _bars())
        return self._stall(sink)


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

    def test_fundamentals_timeout_keeps_finished_symbols_above_floor(self):
        tickers = ["A", "B", "C", "D", "E"]
        engine = _StallingEngine(finish_tech=[], finish_fund=["A", "B", "C", "D"])
        _, fund_raw, _ = _run(engine, tickers)
        assert set(fund_raw) == {"A", "B", "C", "D"}  # 4/5 = 80% >= 80%

    def test_fundamentals_timeout_below_floor_discards(self):
        # Fundamentals use the same floor as bars (2026-11-17 fix): one
        # finished symbol of four would z-score every factor over n=1.
        tickers = ["A", "B", "C", "D"]
        engine = _StallingEngine(finish_tech=[], finish_fund=["A"])
        _, fund_raw, _ = _run(engine, tickers)
        assert fund_raw == {}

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

        provider = MagicMock()
        provider.get_intraday_bars.side_effect = (
            lambda symbol, lookback_days=None, **_kw: pd.DataFrame() if symbol == "BAD" else _bars()
        )
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=provider):
            out = DataEngine(fred_api_key=None).fetch_technical_raw(["AAPL", "MSFT", "BAD"], sink=sink)
        assert set(out) == {"AAPL", "MSFT"}
        assert set(sink.snapshot()) == {"AAPL", "MSFT"}

    def test_fetch_fundamentals_raw_fills_sink(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 2)
        provider = MagicMock()
        provider.get_fundamentals.side_effect = lambda s: {"trailingPE": 10.0}
        provider.get_dividends.return_value = pd.Series(dtype="float64")
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=provider):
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


class TestRequiredSymbolsAndReport:
    @pytest.fixture(autouse=True)
    def _on(self, monkeypatch, fast_timeout):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", True)
        monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.5)

    def _run_with(self, engine, tickers, **kwargs):
        timer = threading.Timer(0.6, engine.release.set)
        timer.start()
        try:
            return asyncio.run(mo.fetch_all_data_async(engine, tickers, **kwargs))
        finally:
            engine.release.set()
            timer.cancel()

    def test_missing_benchmark_discards_even_above_coverage(self):
        tickers = ["A", "B", "C", "D"]
        engine = _StallingEngine(finish_tech=["A", "B", "C", "D"], finish_fund=[])  # no SPY
        report: dict = {}
        _, _, tech_raw = self._run_with(engine, tickers, partial_report=report)
        assert tech_raw == {}
        assert report["Technical pricing"]["missing_required"] == ["SPY"]
        assert report["Technical pricing"]["salvaged"] is False

    def test_missing_held_symbol_discards(self):
        tickers = ["A", "B", "C", "HELD"]
        engine = _StallingEngine(finish_tech=["A", "B", "C", "SPY"], finish_fund=[])
        report: dict = {}
        _, _, tech_raw = self._run_with(
            engine, tickers, required_symbols={"held"}, partial_report=report,
        )
        assert tech_raw == {}
        assert report["Technical pricing"]["missing_required"] == ["HELD"]

    def test_salvage_is_reported(self):
        tickers = ["A", "B", "HELD", "D"]
        engine = _StallingEngine(finish_tech=["A", "HELD", "SPY"], finish_fund=["A", "HELD"])
        report: dict = {}
        _, fund_raw, tech_raw = self._run_with(
            engine, tickers, required_symbols={"HELD"}, partial_report=report,
        )
        assert set(tech_raw) == {"A", "HELD", "SPY"}
        assert report["Technical pricing"] == {
            "kept": 3, "requested": 5, "coverage": 0.6, "missing_required": [],
            "required_no_data": [], "salvaged": True,
        }
        assert report["Fundamentals"]["salvaged"] is True  # 2/4 = 50% >= 50%
        assert set(fund_raw) == {"A", "HELD"}

    def test_required_symbol_outside_the_request_is_ignored(self):
        tickers = ["A", "B"]
        engine = _StallingEngine(finish_tech=["A", "B", "SPY"], finish_fund=[])
        _, _, tech_raw = self._run_with(engine, tickers, required_symbols={"NOT_REQUESTED"})
        assert set(tech_raw) == {"A", "B", "SPY"}


class TestUniverseBuildRecordsPaperPositions:
    def test_pipeline_held_includes_open_paper_symbols(self, monkeypatch):
        import pipeline.advisory_inputs as ai

        monkeypatch.setattr(ai, "_open_pipeline_paper_symbols", lambda: {"ET"})
        build = ai.build_universe_detailed(None, watchlist_file=None)
        assert "ET" in build.pipeline_held
        assert "ET" in build.symbols


class TestStepMarksPartialCycle:
    """AsyncDataFetchStep records a salvaged batch and skips the freshness stamp."""

    def _drive(self, monkeypatch, tmp_path, fetch_fn, *, flag: bool):
        from unittest import mock

        from pipeline.production_steps import AsyncDataFetchStep
        from tests.test_production_steps_universe import (
            _inactive_kill_switch, _make_ctx, _set_universe_inputs, _snapshot,
        )

        monkeypatch.setattr("settings.settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", flag, raising=False)
        monkeypatch.setattr("pipeline.advisory_inputs._open_pipeline_paper_symbols", lambda: {"ET"})
        ctx = _make_ctx()
        ctx.watchlist_file = _set_universe_inputs(
            watchlist_file_tickers=["AAPL"], tmp_path=tmp_path, monkeypatch=monkeypatch,
        )
        stamped: list = []
        with mock.patch("main_orchestrator.fetch_account_snapshot", return_value=_snapshot(("MSFT",))), \
             mock.patch("main_orchestrator.fetch_all_data_async", fetch_fn), \
             mock.patch("main_orchestrator.GlobalKillSwitch", lambda *a, **k: _inactive_kill_switch()), \
             mock.patch("main_orchestrator._mark_data_refreshed", lambda: stamped.append(1)):
            asyncio.run(AsyncDataFetchStep().run(ctx))
        return ctx, stamped

    def test_salvaged_batch_is_recorded_and_not_stamped_fresh(self, monkeypatch, tmp_path):
        seen: dict = {}

        async def _partial_fetch(de, tickers, *, required_symbols=None, partial_report=None):
            seen["required"] = set(required_symbols or ())
            partial_report["Technical pricing"] = {
                "kept": 3, "requested": 4, "coverage": 0.75, "missing_required": [], "salvaged": True,
            }
            return {}, {}, {t: _bars() for t in tickers}

        ctx, stamped = self._drive(monkeypatch, tmp_path, _partial_fetch, flag=True)
        assert {"MSFT", "ET"} <= seen["required"]  # held + open paper position
        assert ctx.context_extras["data_fetch_partial"]["Technical pricing"]["salvaged"] is True
        assert ctx.context_extras["universe_funnel"]["partial_fetch"]
        assert stamped == []

    def test_flag_off_keeps_two_argument_call_and_stamps(self, monkeypatch, tmp_path):
        async def _plain_fetch(de, tickers):
            return {}, {}, {t: _bars() for t in tickers}

        ctx, stamped = self._drive(monkeypatch, tmp_path, _plain_fetch, flag=False)
        assert "data_fetch_partial" not in ctx.context_extras
        assert "partial_fetch" not in ctx.context_extras["universe_funnel"]
        assert stamped == [1]
