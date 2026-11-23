"""
tests/test_partial_fetch_salvage_fixes.py
=========================================
Follow-up fixes (2026-11-17) to the opt-in timed-out batch salvage
(settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT, #1173). The base behavior is
covered in tests/test_partial_fetch_on_timeout.py.

Covers:
  1. A required (held) symbol that FINISHED with no data (empty frame or a
     per-symbol failure) no longer vetoes the salvage -- a complete cycle
     drops it the same way. One that did not finish still does. A benchmark
     that finished with no data still discards the batch (fail closed).
     The real fetchers record finished-empty / failed symbols.
  2. Fundamentals use the DATA_FETCH_PARTIAL_MIN_COVERAGE floor (the
     2/37 repro is discarded).
  3. Flag on: deterministic fetch order, benchmarks then required symbols
     first; flag off: today's exact arguments.
  4. The salvage closes the sink; a closed sink ignores late writes and the
     real fetchers start no new symbol once it is closed.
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
from data_engine import DataEngine


def _bars(rows: int = 3) -> pd.DataFrame:
    dates = pd.date_range("2025-01-01", periods=rows)
    return pd.DataFrame(
        {"Open": [1.0] * rows, "High": [1.0] * rows, "Low": [1.0] * rows,
         "Close": [1.0] * rows, "Volume": [1] * rows},
        index=dates,
    )


class _Engine:
    """Records finished symbols (with or without data) in the sink, then stalls."""

    def __init__(self, *, tech=(), tech_no_data=(), fund=(), fund_no_data=(), stall=True):
        self.tech, self.tech_no_data = list(tech), list(tech_no_data)
        self.fund, self.fund_no_data = list(fund), list(fund_no_data)
        self.stall = stall
        self.release = threading.Event()
        self.tech_args: list = []
        self.fund_args: list = []
        self.tech_sink = None
        self.fund_sink = None

    def fetch_macro_raw(self):
        return {"T10Y2Y": 0.5}

    def _finish(self, sink=None):
        """Stall like a slow vendor batch.

        With a sink (flag on), stall until the orchestrator gives up on the
        batch: its timeout path closes the sink (``_salvage_partial``). The
        old wall-clock release (``_run``'s 0.6 s Timer, started before
        ``asyncio.run``) raced the 0.3 s per-task timeout, which only starts
        once the loop runs: a CPU-starved xdist worker could release the stall
        first, the batch then "finished" normally, no salvage report was
        written and the test failed with ``KeyError: 'Fundamentals'``
        (local-ci, 2026-11-23). Without a sink nothing closes, so the Timer
        still releases it. 10 s is a hang backstop only.
        """
        if not self.stall:
            return {}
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
        self.fund_args = list(tickers)
        self.fund_sink = sink
        if sink is not None:
            for sym in self.fund:
                sink.put(sym, {"info": {"sym": sym}, "dividends": pd.Series(dtype="float64")})
            for sym in self.fund_no_data:
                sink.mark_no_data(sym)
        return self._finish(sink)

    def fetch_technical_raw_cached(self, tickers, sink=None):
        self.tech_args = list(tickers)
        self.tech_sink = sink
        if sink is not None:
            for sym in self.tech:
                sink.put(sym, _bars())
            for sym in self.tech_no_data:
                sink.mark_no_data(sym)
        return self._finish(sink)


def _run(engine, tickers, **kwargs):
    timer = threading.Timer(0.6, engine.release.set)
    timer.start()
    try:
        return asyncio.run(mo.fetch_all_data_async(engine, tickers, **kwargs))
    finally:
        engine.release.set()
        timer.cancel()


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setattr(mo.settings, "DATA_FETCH_TASK_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(mo.settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", True)
    monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.5)


# ── PartialResults ────────────────────────────────────────────────────────────

class TestPartialResultsNoDataAndClose:
    def test_mark_no_data_is_reported_separately(self):
        sink = PartialResults()
        sink.put("AAPL", 1)
        sink.mark_no_data("DEAD")
        assert sink.snapshot() == {"AAPL": 1}
        assert sink.no_data_snapshot() == frozenset({"DEAD"})

    def test_data_wins_over_no_data_in_either_order(self):
        sink = PartialResults()
        sink.mark_no_data("A")
        sink.put("A", 1)          # a fallback path filled it later
        sink.put("B", 2)
        sink.mark_no_data("B")    # ignored: B already has data
        assert sink.snapshot() == {"A": 1, "B": 2}
        assert sink.no_data_snapshot() == frozenset()

    def test_close_freezes_every_write(self):
        sink = PartialResults()
        sink.put("A", 1)
        assert sink.closed is False
        sink.close()
        sink.put("B", 2)
        sink.mark_no_data("C")
        assert sink.closed is True
        assert sink.snapshot() == {"A": 1}
        assert sink.no_data_snapshot() == frozenset()


# ── Fix 1: finished-with-no-data required symbols ─────────────────────────────

class TestFinishedNoDataRequiredSymbol:
    def test_held_symbol_finished_empty_no_longer_vetoes_salvage(self, flag_on):
        # The 2026-11-16 shape: one held ticker always returns empty. Before
        # the fix it was "missing" and the whole salvaged batch was dropped.
        tickers = ["A", "B", "C", "DEAD"]
        engine = _Engine(tech=["A", "B", "SPY"], tech_no_data=["DEAD"])
        report: dict = {}
        _, _, tech_raw = _run(engine, tickers, required_symbols={"DEAD"}, partial_report=report)
        assert set(tech_raw) == {"A", "B", "SPY"}  # DEAD absent, as in a complete cycle
        entry = report["Technical pricing"]
        assert entry["salvaged"] is True
        assert entry["missing_required"] == []
        assert entry["required_no_data"] == ["DEAD"]

    def test_held_symbol_that_did_not_finish_still_discards(self, flag_on):
        tickers = ["A", "B", "C", "HELD"]
        engine = _Engine(tech=["A", "B", "C", "SPY"])
        report: dict = {}
        _, _, tech_raw = _run(engine, tickers, required_symbols={"HELD"}, partial_report=report)
        assert tech_raw == {}
        assert report["Technical pricing"]["missing_required"] == ["HELD"]
        assert report["Technical pricing"]["salvaged"] is False

    def test_benchmark_finished_empty_still_discards(self, flag_on):
        tickers = ["A", "B", "C"]
        engine = _Engine(tech=["A", "B", "C"], tech_no_data=["SPY"])
        report: dict = {}
        _, _, tech_raw = _run(engine, tickers, partial_report=report)
        assert tech_raw == {}
        entry = report["Technical pricing"]
        assert entry["missing_required"] == []
        assert entry["required_no_data"] == ["SPY"]
        assert entry["salvaged"] is False

    def test_lowercase_symbols_match_required(self, flag_on):
        # DataEngine.fetch_technical_raw keys results by the caller's spelling.
        tickers = ["a", "b", "held"]
        engine = _Engine(tech=["a", "b", "SPY"], tech_no_data=["held"])
        _, _, tech_raw = _run(engine, tickers, required_symbols={"HELD"})
        assert set(tech_raw) == {"a", "b", "SPY"}


class TestRealFetchersRecordNoData:
    def test_get_bars_bulk_marks_empty_and_failed(self, monkeypatch, tmp_path):
        store = HistoricalStore(db_path=str(tmp_path / "nodata.db"))

        def _get_bars(sym, lookback_days, provider=None):
            if sym == "BAD":
                raise RuntimeError("boom")
            if sym == "EMPTY":
                return pd.DataFrame()
            return _bars()

        monkeypatch.setattr(store, "get_bars", _get_bars)
        monkeypatch.setattr("settings.settings.DATA_FETCH_MAX_CONCURRENCY", 2)
        sink = PartialResults()
        store.get_bars_bulk(["AAPL", "BAD", "EMPTY"], sink=sink)
        assert set(sink.snapshot()) == {"AAPL"}
        assert sink.no_data_snapshot() == frozenset({"BAD", "EMPTY"})

    def test_fetch_technical_raw_marks_empty_and_failed(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 2)

        def _bars_for(symbol, lookback_days=None, **_kw):
            if symbol == "BOOM":
                raise RuntimeError("boom")
            return pd.DataFrame() if symbol == "EMPTY" else _bars()

        provider = MagicMock()
        provider.get_intraday_bars.side_effect = _bars_for
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=provider):
            out = DataEngine(fred_api_key=None).fetch_technical_raw(["AAPL", "EMPTY", "BOOM"], sink=sink)
        assert set(out) == {"AAPL"}
        assert sink.no_data_snapshot() == frozenset({"EMPTY", "BOOM"})

    def test_fetch_fundamentals_raw_marks_failed(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 2)
        provider = MagicMock()

        def _fund(sym):
            if sym == "BAD":
                raise RuntimeError("boom")
            return {"trailingPE": 10.0}

        provider.get_fundamentals.side_effect = _fund
        provider.get_dividends.return_value = pd.Series(dtype="float64")
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=provider):
            out = DataEngine(fred_api_key=None).fetch_fundamentals_raw(["AAPL", "BAD"], sink=sink)
        assert set(out) == {"AAPL"}
        assert sink.no_data_snapshot() == frozenset({"BAD"})


# ── Fix 2: fundamentals coverage floor ────────────────────────────────────────

class TestFundamentalsCoverageFloor:
    def test_two_of_thirty_seven_is_discarded(self, flag_on, monkeypatch):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8)
        tickers = [f"T{i:02d}" for i in range(37)]
        engine = _Engine(fund=["T00", "T01"])
        report: dict = {}
        _, fund_raw, _ = _run(engine, tickers, partial_report=report)
        assert fund_raw == {}
        assert report["Fundamentals"]["kept"] == 2
        assert report["Fundamentals"]["requested"] == 37
        assert report["Fundamentals"]["salvaged"] is False

    def test_at_floor_is_kept(self, flag_on, monkeypatch):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8)
        tickers = ["A", "B", "C", "D", "E"]
        engine = _Engine(fund=["A", "B", "C", "D"])
        _, fund_raw, _ = _run(engine, tickers)
        assert set(fund_raw) == {"A", "B", "C", "D"}


# ── Fix 3: deterministic, required-first fetch order ──────────────────────────

class TestFetchOrder:
    def test_fetch_order_helper(self):
        order = mo._fetch_order(
            ["ZZ", "MM", "HELD2", "AA", "SPY", "HELD1", "AA"],
            benchmarks=("SPY",), required={"held1", "HELD2"},
        )
        assert order == ["SPY", "HELD1", "HELD2", "AA", "MM", "ZZ"]

    def test_flag_on_required_symbols_come_first(self, flag_on):
        engine = _Engine(stall=False)
        tickers = ["ZZ", "MM", "HELD", "AA", "PAPER"]
        asyncio.run(mo.fetch_all_data_async(engine, tickers, required_symbols={"HELD", "PAPER"}))
        assert engine.tech_args == ["SPY", "HELD", "PAPER", "AA", "MM", "ZZ"]
        # Fundamentals: held first, caller's order otherwise.
        assert engine.fund_args == ["HELD", "PAPER", "ZZ", "MM", "AA"]

    def test_flag_on_order_is_independent_of_input_order(self, flag_on):
        a, b = _Engine(stall=False), _Engine(stall=False)
        asyncio.run(mo.fetch_all_data_async(a, ["C", "B", "A"], required_symbols={"B"}))
        asyncio.run(mo.fetch_all_data_async(b, ["A", "B", "C"], required_symbols={"B"}))
        assert a.tech_args == b.tech_args == ["SPY", "B", "A", "C"]

    def test_flag_off_keeps_todays_arguments(self, monkeypatch):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", False)
        engine = _Engine(stall=False)
        tickers = ["ZZ", "MM", "AA"]
        asyncio.run(mo.fetch_all_data_async(engine, tickers))
        assert engine.fund_args == tickers
        assert sorted(engine.tech_args) == ["AA", "MM", "SPY", "ZZ"]
        assert engine.tech_sink is None and engine.fund_sink is None


# ── Fix 4: abandoned batch stops ──────────────────────────────────────────────

class TestSalvageClosesSink:
    def test_timeout_closes_both_sinks(self, flag_on):
        engine = _Engine(tech=["A", "B", "SPY"], fund=["A", "B"])
        _run(engine, ["A", "B"])
        assert engine.tech_sink.closed is True
        assert engine.fund_sink.closed is True

    def test_successful_batch_leaves_sink_open(self, flag_on):
        engine = _Engine(stall=False)
        asyncio.run(mo.fetch_all_data_async(engine, ["A"]))
        assert engine.tech_sink.closed is False

    def test_get_bars_bulk_starts_nothing_after_close(self, monkeypatch, tmp_path):
        store = HistoricalStore(db_path=str(tmp_path / "closed.db"))
        calls: list = []
        monkeypatch.setattr(store, "get_bars", lambda sym, lb, provider=None: calls.append(sym) or _bars())
        sink = PartialResults()
        sink.close()
        store.get_bars_bulk(["AAPL", "MSFT"], sink=sink)
        assert calls == []

    def test_data_engine_fetchers_start_nothing_after_close(self):
        sink = PartialResults()
        sink.close()
        provider = MagicMock()
        with patch("data.market_data.get_provider", return_value=provider):
            de = DataEngine(fred_api_key=None)
            assert de.fetch_technical_raw(["AAPL", "MSFT"], sink=sink) == {}
            assert de.fetch_fundamentals_raw(["AAPL", "MSFT"], sink=sink) == {}
        provider.get_intraday_bars.assert_not_called()
        provider.get_fundamentals.assert_not_called()
        provider.get_dividends.assert_not_called()


# ── Fix 5: coverage counts distinct upper-cased symbols on both sides ─────────

class TestCoverageDistinctUpperBasis:
    def test_duplicate_fund_tickers_do_not_understate_coverage(self, flag_on, monkeypatch):
        """4 distinct symbols, each finished; duplicates in the input used to
        make requested=8 -> 50% < 0.8 floor and discard a complete batch."""
        monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8)
        tickers = ["A", "B", "C", "D", "A", "B", "C", "D"]
        engine = _Engine(fund=["A", "B", "C", "D"])
        report: dict = {}
        _, fund_raw, _ = _run(engine, tickers, partial_report=report)
        assert set(fund_raw) == {"A", "B", "C", "D"}
        assert report["Fundamentals"]["requested"] == 4
        assert report["Fundamentals"]["kept"] == 4
        assert report["Fundamentals"]["salvaged"] is True

    def test_flag_on_fund_tickers_deduped_preserving_order(self, flag_on):
        engine = _Engine(stall=False)
        asyncio.run(mo.fetch_all_data_async(
            engine, ["ZZ", "HELD", "AA", "ZZ", "HELD"], required_symbols={"HELD"},
        ))
        assert engine.fund_args == ["HELD", "ZZ", "AA"]

    def test_case_variants_count_once_for_fundamentals(self, flag_on, monkeypatch):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8)
        tickers = ["brk-b", "BRK-B", "AAPL", "MSFT", "NVDA"]  # 4 distinct symbols
        # The fetcher upper-cases both variants onto one key (as the real one does)
        # but a mis-cased extra key must not inflate the numerator either.
        engine = _Engine(fund=["BRK-B", "brk-b", "AAPL", "MSFT"])
        report: dict = {}
        _, fund_raw, _ = _run(engine, tickers, partial_report=report)
        entry = report["Fundamentals"]
        assert entry["requested"] == 4
        assert entry["kept"] == 3          # BRK-B, AAPL, MSFT
        assert entry["coverage"] == pytest.approx(0.75)
        assert entry["salvaged"] is False  # 3/4 < 0.8: a real gap, not a miscount
        assert fund_raw == {}

    def test_case_variants_complete_fund_batch_is_kept(self, flag_on, monkeypatch):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8)
        tickers = ["brk-b", "BRK-B", "AAPL", "MSFT"]
        engine = _Engine(fund=["BRK-B", "AAPL", "MSFT"])
        report: dict = {}
        _, fund_raw, _ = _run(engine, tickers, partial_report=report)
        assert report["Fundamentals"]["requested"] == 3
        assert report["Fundamentals"]["salvaged"] is True
        assert set(fund_raw) == {"BRK-B", "AAPL", "MSFT"}

    def test_technical_requested_uses_distinct_upper_basis(self, flag_on, monkeypatch):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8)
        # tech symbols: SPY, brk-b, BRK-B, AAPL, MSFT -> 4 distinct upper-cased.
        engine = _Engine(tech=["SPY", "BRK-B", "AAPL", "MSFT"])
        report: dict = {}
        _, _, tech_raw = _run(engine, ["brk-b", "BRK-B", "AAPL", "MSFT"], partial_report=report)
        entry = report["Technical pricing"]
        assert entry["requested"] == 4
        assert entry["kept"] == 4
        assert entry["salvaged"] is True
        assert set(tech_raw) == {"SPY", "BRK-B", "AAPL", "MSFT"}

    def test_salvage_partial_numerator_is_distinct_upper(self):
        sink = PartialResults()
        sink.put("BRK-B", 1)
        sink.put("brk-b", 2)
        sink.put("AAPL", 3)
        report: dict = {}
        mo._salvage_partial(TimeoutError(), sink, requested=2, label="X",
                            min_coverage=0.8, report=report)
        assert report["X"]["kept"] == 2
        assert report["X"]["coverage"] == pytest.approx(1.0)

    def test_flag_off_fund_args_unchanged_with_duplicates(self, monkeypatch):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", False)
        engine = _Engine(stall=False)
        tickers = ["ZZ", "AA", "ZZ", "aa"]
        asyncio.run(mo.fetch_all_data_async(engine, tickers))
        assert engine.fund_args == tickers
