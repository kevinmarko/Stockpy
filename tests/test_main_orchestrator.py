"""
tests/test_main_orchestrator.py
================================
Dedicated offline suite for main_orchestrator.py — the async master
orchestrator. Fills GAPS left by scattered incidental coverage rather than
duplicating it.

Deliberately NOT re-covered here (already pinned elsewhere):
  * EngineContext.build engine TYPES / all-None default / run_pipeline(engines=)
    reuse + partial fallback  -> tests/test_engine_context.py
  * PipelineFatalError type + _main_body fetch/pipeline fatal branches
    -> tests/test_pipeline_defatalize.py
  * _main_body data_engine/engines injection wiring
    -> tests/test_main_body_engine_injection.py
  * _validate_dashboard empty/valid/invalid/strict + CLI conversion
    -> tests/test_dashboard_validation.py
  * compute_xsec_momentum_ranks vectorized / lookahead / insufficient-history
    -> tests/test_xsec_momentum.py

Coverage (new surfaces):
  TestSafeFloatOrNone           : _safe_float_or_none float/NaN/None/str coercion.
  TestComputeXsecMomentumRanksEdges: empty dict -> empty Series; missing Close
                                  skipped; p_old<=0 excluded; custom skip/lookback.
  TestFetchAllDataAsync         : fetch_all_data_async returns 3 dicts + injects SPY;
                                  its tech-data task calls DataEngine.fetch_technical_raw_cached()
                                  (HistoricalStore-routed), not fetch_technical_raw() (2026-07).
  TestHeartbeat                 : _heartbeat writes a parseable ISO timestamp;
                                  write failure is swallowed (dead-letter, no raise).
  TestExecuteBrokerOrders       : ADVISORY_ONLY=True no-op (no broker reference);
                                  ADVISORY_ONLY=False best-effort (broker failure
                                  caught, never propagates).
  TestEngineContextBuildWiring  : EngineContext.build wires data_engine into MacroEngine.
  TestRunPipelineOutputContract : full MockDataEngine run — 3-tuple shape,
                                  HMM_Risk_On_Probability column, tactical columns,
                                  shared_context dicts.
  TestRunPipelineStageOrdering  : stages route Macro->Options->Processing->
                                  Forecasting->Strategy in order.
  TestWriteStateSnapshot        : _write_state_snapshot emits parseable JSON with
                                  the documented keys; empty frame still writes.
  Section 10 (residual branches, T3 2026-11-25): written against the lines NO
                                  test file reached (measured suite-wide, not just
                                  here) -- the data-freshness gate, run_pipeline's
                                  inner-context wiring, the pure order helpers'
                                  error arms, snapshot/validation/daily-summary
                                  degrade paths, _main_body_impl skip/failure
                                  paths, main(), and nine _execute_broker_orders
                                  branches on the in-memory MockBroker stack.
                                  What stays untestable offline, and why:
                                  docs/test_coverage_analysis.md, Phase 7.

All network / broker / sheets I/O is offline (MockDataEngine + monkeypatch).
Full-pipeline tests request the shared `disable_historical_store` fixture
(tests/conftest.py) to avoid on-disk DB pollution.

(Step 4b, options desk archive: the Technical Options step and
`volatility.iv_engine.IVHistoryStore` this docstring used to warn about were
removed from `run_pipeline()` back in step 3d -- `run_pipeline()` no longer
touches `iv_history` at all, so the `isolate_iv_history_store` fixture this
paragraph used to document, and the CI flake it was added to close (PR #609,
2026-08-05), no longer apply. See tests/test_orchestrator_e2e.py's identical
note for the same history.)
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import main_orchestrator as mo
from main_orchestrator import (
    EngineContext,
    _safe_bool_or_none,
    _safe_float_or_none,
    _write_state_snapshot,
    compute_xsec_momentum_ranks,
    fetch_all_data_async,
    run_pipeline,
)
from data_engine import MockDataEngine
from dto_models import MacroEconomicDTO
from macro_engine import MacroEngine
from tests.test_execute_broker_orders import (
    MockBroker,
    _FakeKillSwitch,
    _install_enabled_broker_stack,
    _install_fmp_paper_stack,
    _make_ts_store,
    _tagged_pos,
)
from tests.test_paper_entry_rules import _earnings, _filters, _flags, _orders, _row


# ---------------------------------------------------------------------------
# Shared offline fixture data (mirrors tests/test_engine_context.py pattern)
# ---------------------------------------------------------------------------

def _fixture_data(tickers=("AAPL",)):
    """Deterministic MockDataEngine inputs for a full run_pipeline() cycle."""
    mock_de = MockDataEngine()
    tk = list(tickers)
    macro_raw = mock_de.fetch_macro_raw()
    fund_raw = mock_de.fetch_fundamentals_raw(tk)
    tech_raw = mock_de.fetch_technical_raw(tk)
    return tk, macro_raw, fund_raw, tech_raw, mock_de


def _make_tech_df(prices, dates=None):
    n = len(prices)
    if dates is None:
        dates = pd.date_range("2022-01-01", periods=n, freq="B")
    return pd.DataFrame(
        {"Close": prices, "Open": prices, "High": prices, "Low": prices, "Volume": 1000},
        index=dates,
    )


# ===========================================================================
# 1. _safe_float_or_none
# ===========================================================================

class TestSafeFloatOrNone:
    def test_plain_float_passes_through(self):
        assert _safe_float_or_none(3.14) == pytest.approx(3.14)

    def test_numeric_string_is_coerced(self):
        assert _safe_float_or_none("42.5") == pytest.approx(42.5)

    def test_nan_becomes_none(self):
        # CONSTRAINT #4: a genuine NaN must serialise as JSON null, never 0.0.
        assert _safe_float_or_none(float("nan")) is None
        assert _safe_float_or_none(np.nan) is None

    def test_none_becomes_none(self):
        assert _safe_float_or_none(None) is None

    def test_non_numeric_string_becomes_none(self):
        assert _safe_float_or_none("not-a-number") is None

    def test_int_is_coerced_to_float(self):
        out = _safe_float_or_none(7)
        assert out == pytest.approx(7.0)
        assert isinstance(out, float)


class TestSafeBoolOrNone:
    """_safe_bool_or_none: the tri-state "Yes"/"No"/unknown -> True/False/None
    coercion for dashboard_df's Sizing_Was_Capped column. Guards against the
    CONSTRAINT #4 regression a plain `str(x).strip().lower() == "yes"` would
    reintroduce: a dead-lettered ticker (None -- never computed this cycle)
    must NOT collapse into the ACTIVE FALSE CLAIM False ("no ceiling bound")."""

    def test_yes_is_true(self):
        assert _safe_bool_or_none("Yes") is True

    def test_no_is_false(self):
        assert _safe_bool_or_none("No") is False

    def test_none_stays_none(self):
        # The dead-lettered-ticker case: pipeline/production_steps.py defaults
        # a missing eval_results entry to None, never "".
        assert _safe_bool_or_none(None) is None

    def test_nan_stays_none(self):
        assert _safe_bool_or_none(float("nan")) is None
        assert _safe_bool_or_none(np.nan) is None

    def test_empty_string_stays_none(self):
        assert _safe_bool_or_none("") is None

    def test_case_and_whitespace_insensitive(self):
        assert _safe_bool_or_none("  YES  ") is True
        assert _safe_bool_or_none("no") is False


# ===========================================================================
# 2. compute_xsec_momentum_ranks — edge cases not in test_xsec_momentum.py
# ===========================================================================

class TestComputeXsecMomentumRanksEdges:
    def test_empty_dict_returns_empty_float_series(self):
        out = compute_xsec_momentum_ranks({})
        assert isinstance(out, pd.Series)
        assert out.empty
        assert out.dtype == float

    def test_ticker_missing_close_column_is_skipped(self):
        # A frame with enough rows but NO 'Close' column must be silently dropped.
        n = 300
        good = _make_tech_df(100.0 + np.arange(n) * 0.1)
        bad = pd.DataFrame({"Open": np.ones(n)}, index=good.index)
        ranks = compute_xsec_momentum_ranks({"GOOD": good, "NOCLOSE": bad})
        assert "GOOD" in ranks.index
        assert "NOCLOSE" not in ranks.index

    def test_none_and_empty_frames_are_skipped(self):
        good = _make_tech_df(100.0 + np.arange(300) * 0.1)
        ranks = compute_xsec_momentum_ranks(
            {"GOOD": good, "NULL": None, "EMPTY": pd.DataFrame()}
        )
        assert list(ranks.index) == ["GOOD"] or "GOOD" in ranks.index
        assert "NULL" not in ranks.index and "EMPTY" not in ranks.index

    def test_non_positive_old_price_excluded(self):
        # p_old <= 0 (division base) must exclude the ticker (guard at line ~134).
        n = 300
        prices = np.full(n, 100.0)
        prices[-253] = 0.0  # the t-252 reference price -> excluded
        with_zero = _make_tech_df(prices)
        good = _make_tech_df(100.0 + np.arange(n) * 0.1)
        ranks = compute_xsec_momentum_ranks({"ZERO": with_zero, "GOOD": good})
        assert "ZERO" not in ranks.index
        assert "GOOD" in ranks.index

    def test_custom_skip_and_lookback_params(self):
        # A shorter window admits a shorter series than the 275-day default.
        n = 120
        a = _make_tech_df(100.0 + np.arange(n) * 0.10)
        b = _make_tech_df(100.0 + np.arange(n) * 0.30)
        # Default (252+22+1=275) would exclude both; custom window admits both.
        default_ranks = compute_xsec_momentum_ranks({"A": a, "B": b})
        assert default_ranks.empty
        custom = compute_xsec_momentum_ranks(
            {"A": a, "B": b}, skip_days=5, lookback_days=60
        )
        assert set(custom.index) == {"A", "B"}
        for v in custom.values:
            assert 0.0 <= v <= 1.0


# ===========================================================================
# 3. fetch_all_data_async
# ===========================================================================

class TestFetchAllDataAsync:
    def test_returns_three_dicts_and_injects_spy(self):
        de = MockDataEngine()
        macro_raw, fund_raw, tech_raw = asyncio.run(
            fetch_all_data_async(de, ["AAPL", "MSFT"])
        )
        assert isinstance(macro_raw, dict) and macro_raw  # non-empty macro snapshot
        assert isinstance(fund_raw, dict)
        assert isinstance(tech_raw, dict)
        # SPY is unioned into the technical universe for the HMM / relative-strength path.
        assert "SPY" in tech_raw
        assert "AAPL" in tech_raw

    def test_requested_tickers_present_in_technical_frames(self):
        de = MockDataEngine()
        _macro, _fund, tech_raw = asyncio.run(fetch_all_data_async(de, ["AAPL"]))
        for tk in ("AAPL", "SPY"):
            assert tk in tech_raw
            assert not tech_raw[tk].empty

    def test_tech_task_calls_fetch_technical_raw_cached_not_fetch_technical_raw(
        self, monkeypatch
    ):
        """2026-07: fetch_all_data_async's tech-data task must call
        DataEngine.fetch_technical_raw_cached() (HistoricalStore-routed
        incremental fetch), NOT the bare fetch_technical_raw() -- closing the
        gap where the full async pipeline refetched ~2 years of OHLCV for
        every ticker every cycle regardless of HistoricalStore's
        incremental-top-up capability. Spies replace both methods entirely
        (no real fetch logic runs) so this isolates purely which method
        fetch_all_data_async invokes."""
        de = MockDataEngine()
        sentinel = {"SPY": pd.DataFrame({"Close": [1.0]})}
        calls = {"cached": 0, "raw": 0}

        def _cached_spy(tickers):
            calls["cached"] += 1
            return sentinel

        def _raw_spy(tickers):
            calls["raw"] += 1
            return sentinel

        monkeypatch.setattr(de, "fetch_technical_raw_cached", _cached_spy)
        monkeypatch.setattr(de, "fetch_technical_raw", _raw_spy)

        _macro, _fund, tech_raw = asyncio.run(fetch_all_data_async(de, ["AAPL"]))

        assert calls["cached"] == 1
        assert calls["raw"] == 0
        assert tech_raw is sentinel


class TestFetchAllDataAsyncDeadLetter:
    """2026-08: fetch_all_data_async's asyncio.gather() must isolate a single
    sub-fetch's failure -- one of macro/fund/tech raising must never take
    down the other two, and must never propagate out of the coroutine.
    Each fallback sentinel must match that sub-fetch's OWN real return type
    (Dict[str, Any] per DataEngine.fetch_macro_raw()'s own type hint) --
    NOT a pd.DataFrame(), which would only accidentally satisfy today's
    dict-shaped callers.
    """

    def test_macro_fetch_failure_isolated_dict_fallback(self, monkeypatch):
        de = MockDataEngine()

        def _boom():
            raise RuntimeError("macro provider unavailable")

        monkeypatch.setattr(de, "fetch_macro_raw", _boom)

        macro_raw, fund_raw, tech_raw = asyncio.run(
            fetch_all_data_async(de, ["AAPL"])
        )

        # The failing sub-fetch degrades to the empty-dict sentinel matching
        # its real Dict[str, Any] contract -- never a pd.DataFrame().
        assert macro_raw == {}
        assert isinstance(macro_raw, dict)
        assert not isinstance(macro_raw, pd.DataFrame)

        # The other two sub-fetches succeed normally, unaffected.
        assert isinstance(fund_raw, dict) and fund_raw
        assert isinstance(tech_raw, dict) and tech_raw
        assert "AAPL" in tech_raw
        assert "SPY" in tech_raw

    def test_fundamentals_fetch_failure_isolated(self, monkeypatch):
        de = MockDataEngine()

        def _boom(tickers):
            raise RuntimeError("fundamentals provider unavailable")

        monkeypatch.setattr(de, "fetch_fundamentals_raw", _boom)

        macro_raw, fund_raw, tech_raw = asyncio.run(
            fetch_all_data_async(de, ["AAPL"])
        )

        assert fund_raw == {}
        assert isinstance(fund_raw, dict)
        assert isinstance(macro_raw, dict) and macro_raw
        assert isinstance(tech_raw, dict) and tech_raw

    def test_technical_fetch_failure_isolated(self, monkeypatch):
        de = MockDataEngine()

        def _boom(tickers):
            raise RuntimeError("technical data provider unavailable")

        monkeypatch.setattr(de, "fetch_technical_raw_cached", _boom)

        macro_raw, fund_raw, tech_raw = asyncio.run(
            fetch_all_data_async(de, ["AAPL"])
        )

        assert tech_raw == {}
        assert isinstance(tech_raw, dict)
        assert isinstance(macro_raw, dict) and macro_raw
        assert isinstance(fund_raw, dict) and fund_raw

    def test_no_exception_propagates_when_all_three_fail(self, monkeypatch):
        de = MockDataEngine()

        def _boom_macro():
            raise RuntimeError("macro down")

        def _boom_fund(tickers):
            raise RuntimeError("fundamentals down")

        def _boom_tech(tickers):
            raise RuntimeError("technical down")

        monkeypatch.setattr(de, "fetch_macro_raw", _boom_macro)
        monkeypatch.setattr(de, "fetch_fundamentals_raw", _boom_fund)
        monkeypatch.setattr(de, "fetch_technical_raw_cached", _boom_tech)

        # Must not raise -- every sub-fetch degrades to its own empty sentinel.
        macro_raw, fund_raw, tech_raw = asyncio.run(
            fetch_all_data_async(de, ["AAPL"])
        )
        assert macro_raw == {} and fund_raw == {} and tech_raw == {}

    def test_macro_fetch_hang_isolated_dict_fallback_within_bounded_time(self, monkeypatch):
        """2026-08 fix: a sub-fetch that HANGS (never raises, never returns)
        must degrade to the same empty-dict dead-letter sentinel as a raising
        one, within a bounded time -- not block fetch_all_data_async forever.
        This is the actual incident: none of the three sub-fetches had ANY
        timeout, so a stalled FRED connection (fetch_macro_raw, in the real
        case) wedged the whole pipeline cycle indefinitely. See
        docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md.

        Uses a BOUNDED real sleep (not an unset threading.Event().wait()) --
        an unbounded blocked worker thread can hang pytest/interpreter
        shutdown via concurrent.futures.thread's atexit join.

        Deliberately uses a manually-managed event loop (run_until_complete),
        NOT asyncio.run(): asyncio.wait_for's cancellation on timeout cannot
        actually interrupt a thread already blocked inside the hung
        synchronous call (concurrent.futures.Future.cancel() is a no-op once
        running) -- the thread keeps sleeping in the background regardless.
        asyncio.run() additionally calls shutdown_default_executor(), which
        BLOCKS until every such orphaned thread finishes -- that's a real,
        disclosed, bounded-cost side effect of the fix (see
        _bounded_fred_timeout's docstring / the known-issues doc), not a bug
        in fetch_all_data_async itself, so it must not be what this test
        measures. plain loop.close() does not wait for it, isolating the
        assertion to what actually matters: fetch_all_data_async returns
        promptly once its own timeout fires.
        """
        monkeypatch.setattr(mo.settings, "DATA_FETCH_TASK_TIMEOUT_SECONDS", 0.05)
        de = MockDataEngine()

        def _hang():
            time.sleep(0.3)
            return {"VIXCLS": 15.0}

        monkeypatch.setattr(de, "fetch_macro_raw", _hang)

        loop = asyncio.new_event_loop()
        try:
            started = time.monotonic()
            macro_raw, fund_raw, tech_raw = loop.run_until_complete(
                fetch_all_data_async(de, ["AAPL"])
            )
            elapsed = time.monotonic() - started
        finally:
            loop.close()

        # Bounded by the (tiny, monkeypatched) timeout, not the sleep duration.
        assert elapsed < 0.2
        assert macro_raw == {}
        assert isinstance(macro_raw, dict)
        # The other two sub-fetches, unaffected by macro's hang, succeed normally.
        assert isinstance(fund_raw, dict) and fund_raw
        assert isinstance(tech_raw, dict) and tech_raw
        assert "AAPL" in tech_raw


# ===========================================================================
# 4. _heartbeat
# ===========================================================================

class TestHeartbeat:
    def test_writes_parseable_iso_timestamp(self, tmp_path, monkeypatch):
        # Break the infinite loop after the first write by making sleep abort.
        async def _stop_after_first(_interval):
            raise asyncio.CancelledError

        monkeypatch.setattr(mo.asyncio, "sleep", _stop_after_first)

        async def _drive():
            with pytest.raises(asyncio.CancelledError):
                await mo._heartbeat(tmp_path, interval=60)

        asyncio.run(_drive())

        hb = tmp_path / "heartbeat.txt"
        assert hb.exists()
        # The written value must be a valid ISO-8601 UTC timestamp.
        parsed = datetime.fromisoformat(hb.read_text(encoding="utf-8"))
        assert parsed.tzinfo is not None

    def test_write_failure_is_swallowed(self, tmp_path, monkeypatch):
        # An unwritable target dir must not crash the heartbeat loop (CONSTRAINT #6);
        # the except-branch logs a warning and control still reaches sleep().
        bad_dir = tmp_path / "does_not_exist"  # never created -> write_text raises

        async def _stop_after_first(_interval):
            raise asyncio.CancelledError

        monkeypatch.setattr(mo.asyncio, "sleep", _stop_after_first)

        async def _drive():
            # It reaches sleep() (our CancelledError) rather than propagating the
            # FileNotFoundError from the failed write -> proves the write is guarded.
            with pytest.raises(asyncio.CancelledError):
                await mo._heartbeat(bad_dir, interval=60)

        asyncio.run(_drive())
        assert not (bad_dir / "heartbeat.txt").exists()


# ===========================================================================
# 5. _execute_broker_orders
# ===========================================================================

class TestExecuteBrokerOrders:
    def test_advisory_only_is_a_noop_no_broker_reference(self, monkeypatch):
        # Tier 5.1: ADVISORY_ONLY=True quarantines the broker surface entirely —
        # the function returns before importing/constructing any broker.
        monkeypatch.setattr(mo.settings, "ADVISORY_ONLY", True, raising=False)

        broker_ctor = mock.MagicMock(
            side_effect=AssertionError("FMPPaperBroker must NOT be constructed under ADVISORY_ONLY")
        )
        with mock.patch("execution.fmp_paper_broker.FMPPaperBroker", broker_ctor):
            # Must complete without raising and without touching the broker ctor.
            asyncio.run(
                mo._execute_broker_orders(pd.DataFrame(), dry_run=True, macro_dto=None)
            )
        broker_ctor.assert_not_called()

    def test_broker_failure_is_caught_and_never_propagates(self, monkeypatch):
        # ADVISORY_ONLY=False reaches the lazy broker imports. Any failure there is
        # best-effort: logged as ERROR, never raised (analysis value not held hostage).
        monkeypatch.setattr(mo.settings, "ADVISORY_ONLY", False, raising=False)
        monkeypatch.setattr(mo.settings, "PAPER_TRADING", True, raising=False)

        # Pass the session explicitly (market_open=True reads as the regular
        # session) so no clock is consulted. Patching a market-hours helper is
        # not enough: since extended-hours paper trading the function asks
        # execution.extended_quotes.resolve_paper_session first, so the test
        # failed whenever every paper session was closed (nights, weekends,
        # holidays, after 17:00 ET on half days).
        with mock.patch(
            "execution.fmp_paper_broker.FMPPaperBroker",
            side_effect=RuntimeError("simulated broker connectivity failure"),
        ) as broker_ctor:
            # Should return None cleanly despite the broker construction blowing up.
            result = asyncio.run(
                mo._execute_broker_orders(
                    pd.DataFrame(), dry_run=False, macro_dto=None, market_open=True,
                )
            )
        assert result is None
        broker_ctor.assert_called_once()  # the failure really was reached, then contained


# ===========================================================================
# 6. EngineContext.build data_engine wiring (existing test only checks types)
# ===========================================================================

class TestEngineContextBuildWiring:
    def test_build_wires_data_engine_into_macro_engine(self):
        de = MockDataEngine()
        ctx = EngineContext.build(data_engine=de)
        assert isinstance(ctx.macro_engine, MacroEngine)
        # The whole point of warm-keeping MacroEngine is its persistent HMM detector,
        # which needs the injected data_engine for its expanding-window macro history.
        assert ctx.macro_engine.data_engine is de

    def test_build_with_none_data_engine_still_constructs(self):
        ctx = EngineContext.build(data_engine=None)
        assert isinstance(ctx.macro_engine, MacroEngine)
        assert ctx.macro_engine.data_engine is None


# ===========================================================================
# 7. run_pipeline output contract
# ===========================================================================

class TestRunPipelineOutputContract:
    def test_returns_three_tuple_with_documented_shape(
        self, disable_historical_store
    ):
        tickers, macro_raw, fund_raw, tech_raw, de = _fixture_data()
        result = run_pipeline(tickers, macro_raw, fund_raw, tech_raw, data_engine=de)
        assert isinstance(result, tuple) and len(result) == 3
        final_df, macro_dto, shared_context = result
        assert isinstance(final_df, pd.DataFrame) and not final_df.empty
        assert isinstance(macro_dto, MacroEconomicDTO)
        # shared_context exposes the pre-compute dicts the advisory path consumes.
        assert isinstance(shared_context.xsec_percentile_ranks, dict)
        assert isinstance(shared_context.multifactor_scores, dict)

    def test_hmm_column_present(self, disable_historical_store):
        # HMM_Risk_On_Probability is written for every row (NaN when the HMM
        # second opinion didn't run — as on the deterministic mock history).
        tickers, macro_raw, fund_raw, tech_raw, de = _fixture_data()
        final_df, _macro_dto, _ctx = run_pipeline(
            tickers, macro_raw, fund_raw, tech_raw, data_engine=de
        )
        assert "HMM_Risk_On_Probability" in final_df.columns

    def test_tactical_and_factor_columns_present(
        self, disable_historical_store
    ):
        tickers, macro_raw, fund_raw, tech_raw, de = _fixture_data()
        final_df, _macro_dto, _ctx = run_pipeline(
            tickers, macro_raw, fund_raw, tech_raw, data_engine=de
        )
        for col in (
            "Action Signal", "Kelly Target", "buyRange", "sellRange",
            "XSec_12_1M", "XSec_Momentum_Rank", "Multifactor_Composite",
            "GARCH_Vol",
        ):
            assert col in final_df.columns, f"missing expected column: {col}"

    def test_no_data_engine_disables_hmm_second_opinion(self, disable_historical_store):
        # data_engine=None (default) -> macro_dto carries no fabricated HMM prob.
        tickers, macro_raw, fund_raw, tech_raw, _de = _fixture_data()
        _final_df, macro_dto, _ctx = run_pipeline(
            tickers, macro_raw, fund_raw, tech_raw, data_engine=None
        )
        assert macro_dto.hmm_risk_on_probability is None


# ===========================================================================
# 8. run_pipeline stage ordering
# ===========================================================================

class TestRunPipelineStageOrdering:
    def test_stages_execute_in_documented_order(
        self, disable_historical_store
    ):
        tickers, macro_raw, fund_raw, tech_raw, de = _fixture_data()

        fake_telemetry = mock.MagicMock()
        with mock.patch.object(mo, "telemetry", fake_telemetry):
            run_pipeline(tickers, macro_raw, fund_raw, tech_raw, data_engine=de)

        # Collect the first positional arg of every telemetry.info(...) call.
        infos = [
            c.args[0]
            for c in fake_telemetry.info.call_args_list
            if c.args and isinstance(c.args[0], str)
        ]

        def _first_index(needle: str) -> int:
            for i, msg in enumerate(infos):
                if needle in msg:
                    return i
            raise AssertionError(f"stage banner not logged: {needle!r}")

        macro_i = _first_index("Macro Engine")
        volatility_i = _first_index("Trend & Volatility Engine")
        processing_i = _first_index("Computational Core")
        forecasting_i = _first_index("Forecasting Engine")
        strategy_i = _first_index("Strategy and Evaluation")

        assert macro_i < volatility_i < processing_i < forecasting_i < strategy_i


# ===========================================================================
# 9. _write_state_snapshot
# ===========================================================================

class TestWriteStateSnapshot:
    def _redirect_output_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(mo.settings, "OUTPUT_DIR", tmp_path, raising=False)

    def test_writes_parseable_snapshot_with_documented_keys(self, tmp_path, monkeypatch):
        self._redirect_output_dir(monkeypatch, tmp_path)
        final_df = pd.DataFrame([
            {
                "Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.12,
                "Score": 3.4, "Price": 190.0, "Shares": 5.0, "Macro Status": "RISK ON",
                "HMM_Risk_On_Probability": float("nan"), "buyRange": "Buy: $185-$188",
                "sellRange": "Sell Zone: $200-$210", "XSec_12_1M": 0.15,
                "XSec_Momentum_Rank": 0.8, "Multifactor_Composite": 1.1,
            },
        ])
        macro_raw = {"market_regime": "RISK ON", "VIXCLS": 15.0, "T10Y2Y": 0.4,
                     "SAHMREALTIME": 0.1, "BAMLH0A0HYM2": 3.2}

        _write_state_snapshot(macro_raw, final_df, ["AAPL"])

        snap_path = tmp_path / "state_snapshot.json"
        assert snap_path.exists()
        data = json.loads(snap_path.read_text(encoding="utf-8"))
        for key in (
            "timestamp", "tickers", "holdings", "market_regime", "vix",
            "yield_curve", "sahm_rule", "high_yield_oas", "kill_switch_active",
            "macro_regime_gate_enabled", "signals",
        ):
            assert key in data, f"snapshot missing top-level key: {key}"
        assert data["tickers"] == ["AAPL"]
        assert data["holdings"] == ["AAPL"]  # 5 shares held -> surfaced
        assert data["market_regime"] == "RISK ON"
        assert len(data["signals"]) == 1
        sig = data["signals"][0]
        assert sig["symbol"] == "AAPL"
        assert sig["action"] == "BUY"
        # NaN HMM prob is published as null (never 0.0 or a bare NaN token).
        assert sig["hmm_risk_on"] is None
        assert sig["buy_range"] == "Buy: $185-$188"
        assert sig["sell_range"] == "Sell Zone: $200-$210"
        # _safe_float_or_none passthrough for the factor fields.
        assert sig["xsec_12_1m"] == pytest.approx(0.15)
        assert sig["multifactor_composite"] == pytest.approx(1.1)

    def test_empty_frame_still_writes_snapshot(self, tmp_path, monkeypatch):
        self._redirect_output_dir(monkeypatch, tmp_path)
        _write_state_snapshot({"market_regime": "NEUTRAL"}, pd.DataFrame(), [])
        snap_path = tmp_path / "state_snapshot.json"
        assert snap_path.exists()
        data = json.loads(snap_path.read_text(encoding="utf-8"))
        assert data["signals"] == []
        assert data["holdings"] == []
        assert data["tickers"] == []

    def test_nan_sector_degrades_to_empty_string_not_literal_nan(self, tmp_path, monkeypatch):
        """A missing-fundamentals ticker carries sector=NaN (float) in
        dashboard_df (CONSTRAINT #4 — NaN, never a fabricated value). NaN is
        truthy in Python, so a plain `str(val or "")` fallback does not catch
        it and previously stringified it to the literal text "nan"."""
        self._redirect_output_dir(monkeypatch, tmp_path)
        final_df = pd.DataFrame([
            {"Symbol": "XYZ", "Action Signal": "HOLD", "Price": 10.0,
             "sector": float("nan")},
        ])
        _write_state_snapshot({"market_regime": "NEUTRAL"}, final_df, ["XYZ"])
        data = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert data["signals"][0]["sector"] == ""

    def test_real_sector_string_passes_through(self, tmp_path, monkeypatch):
        self._redirect_output_dir(monkeypatch, tmp_path)
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "HOLD", "Price": 190.0,
             "sector": "Technology"},
        ])
        _write_state_snapshot({"market_regime": "NEUTRAL"}, final_df, ["AAPL"])
        data = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert data["signals"][0]["sector"] == "Technology"

    def test_uses_write_then_rename_not_a_bare_write_text(self, tmp_path, monkeypatch):
        """2026-07 fix: mirrors reporting/state_snapshot.py's identical fix
        for the advisory writer -- a bare write_text() truncates on open, so
        a process killed mid-write left an unparseable file every reader
        treated as MISSING rather than merely stale."""
        self._redirect_output_dir(monkeypatch, tmp_path)
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "BUY", "Price": 190.0},
        ])

        with mock.patch.object(Path, "replace", autospec=True) as mock_replace:
            mock_replace.side_effect = lambda self_path, target: self_path.rename(target)
            _write_state_snapshot({"market_regime": "NEUTRAL"}, final_df, ["AAPL"])

        # rotate_snapshot() (already atomic) also calls Path.replace for its
        # own history/ write, so assert the main state_snapshot.json write
        # specifically used the idiom.
        main_write_calls = [
            c for c in mock_replace.call_args_list
            if c.args[1].name == "state_snapshot.json"
        ]
        assert len(main_write_calls) == 1
        snap_path = tmp_path / "state_snapshot.json"
        assert snap_path.exists()
        assert not (tmp_path / "state_snapshot.tmp").exists()
        json.loads(snap_path.read_text(encoding="utf-8"))  # must not raise

    def test_a_failed_rename_never_leaves_a_corrupt_final_file(self, tmp_path, monkeypatch):
        self._redirect_output_dir(monkeypatch, tmp_path)
        snap_path = tmp_path / "state_snapshot.json"
        snap_path.write_text('{"previous": true}', encoding="utf-8")
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "BUY", "Price": 190.0},
        ])

        with mock.patch.object(Path, "replace", side_effect=OSError("disk full")):
            _write_state_snapshot({"market_regime": "NEUTRAL"}, final_df, ["AAPL"])  # must not raise

        assert json.loads(snap_path.read_text(encoding="utf-8")) == {"previous": True}

    def test_score_components_threaded_through(self, tmp_path, monkeypatch):
        """pilots/scoring.py re-blends each symbol's persisted per-module
        score under a Pilot's weight vector by reading score_components —
        it must survive the dashboard_df -> state_snapshot.json round trip
        the same way both writers document it."""
        self._redirect_output_dir(monkeypatch, tmp_path)
        components = {"timeseries_momentum": 7.5, "rsi_extremes": -3.0}
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "BUY", "Price": 190.0,
             "Score_Components": components},
        ])
        _write_state_snapshot({"market_regime": "RISK ON"}, final_df, ["AAPL"])
        data = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert data["signals"][0]["score_components"] == components

    def test_missing_score_components_degrades_to_empty_dict(self, tmp_path, monkeypatch):
        self._redirect_output_dir(monkeypatch, tmp_path)
        final_df = pd.DataFrame([
            {"Symbol": "AAPL", "Action Signal": "HOLD", "Price": 190.0},
        ])
        _write_state_snapshot({"market_regime": "NEUTRAL"}, final_df, ["AAPL"])
        data = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert data["signals"][0]["score_components"] == {}


# ===========================================================================
# 9. Robinhood account-cache integration (replaces the old uncached
#    RobinhoodClient().login()/.fetch_positions() call every cycle with
#    data.robinhood_portfolio.fetch_account_snapshot()'s three-tier
#    DB -> JSON -> live cache, mirrored via account_snapshot_to_robinhood_positions).
# ===========================================================================

def _ok_fetch_factory(tickers=("AAPL",)):
    async def _ok_fetch(de, tks):
        _ = de, tks
        df = pd.DataFrame({"Close": [1.0, 2.0, 3.0]})
        return {}, {}, {t: df for t in tickers}
    return _ok_fetch


def _inactive_kill_switch():
    return type("K", (), {"is_active": lambda self: False})()


def _fake_run_pipeline_factory(captured):
    def _fake_run_pipeline(tickers, macro_raw, fund_raw, tech_raw, **kwargs):
        captured["tickers"] = list(tickers)
        captured["robinhood_positions"] = kwargs.get("robinhood_positions")
        return pd.DataFrame(), mock.MagicMock(), mock.MagicMock(
            xsec_percentile_ranks={}, multifactor_scores={},
        )
    return _fake_run_pipeline


class TestRobinhoodAccountCacheIntegration:
    """main_orchestrator._main_body_impl's Robinhood holdings integration now
    goes through data.robinhood_portfolio.fetch_account_snapshot() (the same
    three-tier DB->JSON->live cache main.py uses) instead of a fresh,
    uncached RobinhoodClient().login()/.fetch_positions() call every cycle.
    """

    def _common_patches(self, monkeypatch, tmp_path):
        # Force the credentials-absent branch (MockDataEngine path) so we
        # never touch FRED / a real DataEngine.
        monkeypatch.setattr(mo.os.path, "exists", lambda p: False)
        monkeypatch.setattr(mo, "fetch_all_data_async", _ok_fetch_factory())
        monkeypatch.setattr(mo, "GlobalKillSwitch", lambda *a, **k: _inactive_kill_switch())
        monkeypatch.setattr(mo.settings, "OUTPUT_DIR", tmp_path, raising=False)

    def test_successful_snapshot_populates_positions_and_merges_tickers(
        self, monkeypatch, tmp_path
    ) -> None:
        from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition

        self._common_patches(monkeypatch, tmp_path)

        snapshot = AccountSnapshot(
            positions={
                "MSFT": PortfolioPosition(
                    symbol="MSFT", quantity=10.0, average_cost=250.0,
                    current_price=300.0, market_value=3000.0,
                    unrealized_pl=500.0, unrealized_pl_pct=20.0,
                    dividends_received=15.0, name="Microsoft Corp",
                ),
            },
            buying_power=1000.0, total_equity=4000.0, total_dividends=15.0,
            fetched_at=datetime.now(),
        )

        monkeypatch.setattr(mo, "fetch_account_snapshot", lambda **_kw: snapshot)

        captured: dict = {}
        monkeypatch.setattr(mo, "run_pipeline", _fake_run_pipeline_factory(captured))

        asyncio.run(mo._main_body_impl(effective_dry_run=True, strict=False))

        rh_positions = captured["robinhood_positions"]
        assert set(rh_positions.keys()) == {"MSFT"}
        dto = rh_positions["MSFT"]
        assert dto.ticker == "MSFT"
        assert dto.shares == 10.0
        assert dto.average_cost == 250.0
        assert dto.total_dividends == 15.0
        # MSFT wasn't in the base ["AAPL"] universe -> must be merged in.
        assert "MSFT" in captured["tickers"]

    def test_snapshot_failure_degrades_to_empty_positions_no_crash(
        self, monkeypatch, tmp_path
    ) -> None:
        """The dead-letter regression test: fetch_account_snapshot() CAN raise
        (live fetch fails AND no cache exists at all, per its own docstring).
        This must never crash _main_body_impl -- rh_positions degrades to {}
        and the pipeline continues exactly as the old failed-.login() path did.
        """
        self._common_patches(monkeypatch, tmp_path)

        def _boom():
            raise RuntimeError("no Robinhood cache and live fetch failed")

        monkeypatch.setattr(mo, "fetch_account_snapshot", _boom)

        captured: dict = {}
        monkeypatch.setattr(mo, "run_pipeline", _fake_run_pipeline_factory(captured))

        # Must not raise.
        asyncio.run(mo._main_body_impl(effective_dry_run=True, strict=False))

        # None (not {}): holdings unknown -> StrategyEvalStep writes the
        # Robinhood columns as NaN; every reader treats None like {}.
        assert captured["robinhood_positions"] is None
        assert captured["tickers"] == ["AAPL"]

    def test_no_robinhood_client_import_remains(self) -> None:
        """Regression guard: the old uncached data.robinhood_client.RobinhoodClient
        call site is gone -- main_orchestrator now depends only on
        data.robinhood_portfolio's cached fetch_account_snapshot()."""
        assert not hasattr(mo, "RobinhoodClient")
        assert hasattr(mo, "fetch_account_snapshot")
        assert hasattr(mo, "account_snapshot_to_robinhood_positions")


# ===========================================================================
# 10. Residual branches (T3, 2026-11-25): lines no test in the suite reached.
#     Every test here is offline: settings are monkeypatched (auto-restored),
#     stores are replaced by hand-written fakes, and the broker-path tests
#     reuse the in-memory MockBroker stack of tests/test_execute_broker_orders.py
#     (no FMPPaperBroker, no quote fetch, no real DB writes).
# ===========================================================================

class _RaisingAttr:
    """Descriptor whose read raises -- stands in for a DTO/ctx field that
    blows up on access. A property on a hand-written class, never a bare
    MagicMock (tests/test_control_api.py pins that convention)."""

    def __init__(self, exc=None):
        self.exc = exc if exc is not None else RuntimeError("unreadable")

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        raise self.exc


class TestDataFreshnessGate:
    """_mark_data_refreshed / _data_is_fresh: the cross-cycle data-freshness
    marker. Unreadable or missing markers fail toward pulling (False)."""

    def _marker(self, monkeypatch, tmp_path):
        path = tmp_path / "last_data_refresh.txt"
        monkeypatch.setattr(mo, "_DATA_REFRESH_MARKER", str(path))
        monkeypatch.setattr(mo.settings, "OUTPUT_DIR", tmp_path, raising=False)
        return path

    def test_fresh_after_mark(self, monkeypatch, tmp_path):
        path = self._marker(monkeypatch, tmp_path)
        mo._mark_data_refreshed()
        assert path.exists()
        assert mo._data_is_fresh(3600) is True

    def test_stale_marker_is_not_fresh(self, monkeypatch, tmp_path):
        from datetime import timedelta

        path = self._marker(monkeypatch, tmp_path)
        path.write_text((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), encoding="utf-8")
        assert mo._data_is_fresh(3600) is False

    def test_future_dated_marker_is_not_fresh(self, monkeypatch, tmp_path):
        # A clock-skewed marker (age < 0) must not suppress pulls forever.
        from datetime import timedelta

        path = self._marker(monkeypatch, tmp_path)
        path.write_text((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), encoding="utf-8")
        assert mo._data_is_fresh(3600) is False

    def test_missing_or_garbled_marker_is_not_fresh(self, monkeypatch, tmp_path):
        path = self._marker(monkeypatch, tmp_path)
        assert mo._data_is_fresh(3600) is False  # missing
        path.write_text("not-a-timestamp", encoding="utf-8")
        assert mo._data_is_fresh(3600) is False  # unparseable

    def test_non_positive_ttl_disables_gate(self, monkeypatch, tmp_path):
        self._marker(monkeypatch, tmp_path)
        mo._mark_data_refreshed()
        assert mo._data_is_fresh(0) is False
        assert mo._data_is_fresh(-5) is False


class TestNewSinkIfSupported:
    def test_uninspectable_callable_gets_no_sink(self):
        class _BadSignature:
            __signature__ = "not a Signature"

            def __call__(self, sink=None):
                return None

        assert mo._new_sink_if_supported(_BadSignature()) is None

    def test_sink_keyword_gets_a_fresh_sink_and_plain_fn_none(self):
        from data.partial_results import PartialResults

        assert isinstance(mo._new_sink_if_supported(lambda de, sink=None: None), PartialResults)
        assert mo._new_sink_if_supported(lambda de: None) is None


class TestRunPipelineInnerContextWiring:
    """run_pipeline copies the outer cycle's provenance onto its inner
    RunContext. The step runner is replaced by a capturing fake so the
    wiring is checked without running the engines."""

    def _capture(self, monkeypatch):
        import pipeline.runner as runner_mod

        seen = {}

        class _CapturingRunner:
            def __init__(self, steps):
                seen["steps"] = [type(s).__name__ for s in steps]

            def run(self, ctx, progress=None):
                seen["ctx"] = ctx

        monkeypatch.setattr(runner_mod, "PipelineRunner", _CapturingRunner)
        return seen

    def test_observe_only_symbols_and_fabricated_keys_reach_inner_ctx(self, monkeypatch):
        from pipeline.production_steps import _RULE_STUDY_OBSERVE_ONLY_KEY

        seen = self._capture(monkeypatch)
        out = run_pipeline(
            ["AAPL"], {}, {}, {},
            macro_raw_fabricated_keys={"VIXCLS"},
            rule_study_observe_only=frozenset({" msft ", "aapl"}),
        )
        extras = seen["ctx"].context_extras
        assert extras[_RULE_STUDY_OBSERVE_ONLY_KEY] == ["AAPL", "MSFT"]  # stripped, upper, sorted
        assert extras["macro_raw_fabricated_keys"] == frozenset({"VIXCLS"})
        assert seen["steps"] == [
            "MacroStep", "TrendVolatilityStep", "ProcessingStep", "ForecastingStep", "StrategyEvalStep",
        ]
        # Nothing ran, so the 3-tuple is honestly empty (never fabricated).
        assert out == (None, None, None)

    def test_no_observe_only_and_unknown_provenance_leave_keys_absent(self, monkeypatch):
        from pipeline.production_steps import _RULE_STUDY_OBSERVE_ONLY_KEY

        seen = self._capture(monkeypatch)
        run_pipeline(["AAPL"], {}, {}, {})
        extras = seen["ctx"].context_extras
        assert _RULE_STUDY_OBSERVE_ONLY_KEY not in extras
        # None = provenance unknown; MacroStep then fails closed on its own.
        assert "macro_raw_fabricated_keys" not in extras


class TestKellyLedgerHasModelHistory:
    def _patch(self, monkeypatch, *, n_all=None, exc=None):
        import sizing.kelly as kelly_mod
        import transactions_store as ts_mod

        monkeypatch.setattr(ts_mod, "TransactionsStore", lambda *a, **k: object())

        def _closed(store):
            if exc is not None:
                raise exc
            return pd.DataFrame()

        monkeypatch.setattr(kelly_mod, "cached_closed_trades", _closed)
        monkeypatch.setattr(
            kelly_mod, "aggregate_kelly_lower_bound",
            lambda closed, fraction, cap: (0.0, 0, n_all, "test"),
        )
        tel = mock.MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        return kelly_mod.MIN_TRADES_REQUIRED, tel

    def test_enough_model_trades_is_true(self, monkeypatch):
        need, _ = self._patch(monkeypatch, n_all=10_000)
        assert need <= 10_000
        assert mo._kelly_ledger_has_model_history() is True

    def test_too_few_model_trades_is_false(self, monkeypatch):
        import sizing.kelly as kelly_mod

        self._patch(monkeypatch, n_all=kelly_mod.MIN_TRADES_REQUIRED - 1)
        assert mo._kelly_ledger_has_model_history() is False

    def test_unreadable_ledger_fails_closed_with_warning(self, monkeypatch):
        _, tel = self._patch(monkeypatch, exc=RuntimeError("db locked"))
        assert mo._kelly_ledger_has_model_history() is False
        assert "probe floor withheld" in str(tel.warning.call_args_list)


def _intent(symbol="AAA", side="buy", qty=10.0):
    return SimpleNamespace(symbol=symbol, side=SimpleNamespace(value=side), qty=qty)


class TestFillCashDeltaUnmeasurable:
    """Anything unmeasurable is conservative: a BUY spends everything, a SELL
    frees nothing (never a guessed fill value)."""

    def test_garbled_filled_qty_on_accepted_buy_spends_intended_cost(self):
        res = SimpleNamespace(status="accepted", filled_qty="??", filled_avg_price=None)
        assert mo._fill_cash_delta(_intent(qty=10.0), res, {"AAA": 20.0}) == pytest.approx(-200.0)

    def test_garbled_cycle_price_on_buy_spends_everything(self):
        res = SimpleNamespace(status="accepted", filled_qty=0.0, filled_avg_price=None)
        assert mo._fill_cash_delta(_intent(), res, {"AAA": "n/a"}) == float("-inf")

    def test_garbled_fill_price_on_sell_frees_nothing(self):
        res = SimpleNamespace(status="filled", filled_qty=5.0, filled_avg_price="bad")
        assert mo._fill_cash_delta(_intent(side="sell", qty=5.0), res, {"AAA": 20.0}) == 0.0


class _DtoUnavailableRaises:
    data_unavailable = _RaisingAttr()


def test_macro_data_unavailable_fails_closed_on_unreadable_dto():
    assert mo._macro_data_unavailable(_DtoUnavailableRaises()) is True
    assert mo._macro_measured(_DtoUnavailableRaises()) is False


class _MacroKillSwitchRaises:
    hmm_risk_on_probability = "not-a-number"
    hmm_risk_off_block_threshold = "bad"
    killSwitch = _RaisingAttr()
    data_unavailable = False


class TestTagRegimeGatesSkipped:
    def _entry_ctx(self, payload="{}"):
        return {"kind": "entry", "key_indicators_json": payload}

    def test_non_entry_or_non_dict_context_is_returned_unchanged(self):
        exit_ctx = {"kind": "exit", "key_indicators_json": "{}"}
        assert mo._tag_regime_gates_skipped(exit_ctx, {}, None, frozenset()) is exit_ctx
        assert mo._tag_regime_gates_skipped(None, {}, None, frozenset()) is None

    def test_non_object_json_is_left_alone(self):
        ctx = self._entry_ctx("[1, 2]")
        assert mo._tag_regime_gates_skipped(ctx, {}, None, frozenset()) is ctx

    def test_unreadable_macro_fields_are_tagged_none_not_guessed(self):
        out = mo._tag_regime_gates_skipped(
            self._entry_ctx(), {"Action Signal": "HOLD"}, _MacroKillSwitchRaises(),
            frozenset({"hmm_regime"}),
        )
        data = json.loads(out["key_indicators_json"])
        assert data["regime_gates_skipped"] is True
        assert data["regime_skipped_risk_checks"] == ["hmm_regime"]
        assert data["regime_hmm_risk_off_prob"] is None
        assert data["regime_hmm_risk_off_block_threshold"] is None
        assert data["regime_macro_kill_switch"] is None
        assert data["regime_macro_data_unavailable"] is False
        assert data["action_signal_advisory"] == "HOLD"

    def test_oversized_payload_drops_text_keys_in_order_and_marks_truncated(self, monkeypatch):
        import execution.trade_context as tc

        monkeypatch.setattr(tc, "_ENTRY_JSON_BUDGET", 400)
        payload = json.dumps({
            "advisory_rationale": "x" * 600,  # dropped first
            "macro_inputs": None,             # already None: skipped, not re-marked
            "score_components": {"a": 1},     # kept: budget met before its turn
        })
        out = mo._tag_regime_gates_skipped(self._entry_ctx(payload), {}, None, frozenset())
        data = json.loads(out["key_indicators_json"])
        assert data["advisory_rationale"] is None
        assert data["context_status"] == "truncated"
        assert data["score_components"] == {"a": 1}
        assert len(out["key_indicators_json"]) <= 400

    def test_still_oversized_after_every_drop_keeps_going_honestly(self, monkeypatch):
        import execution.trade_context as tc

        monkeypatch.setattr(tc, "_ENTRY_JSON_BUDGET", 50)
        payload = json.dumps({
            "advisory_rationale": None,  # already None: the loop moves past it
            "macro_inputs": "m" * 100,
            "hmm_regime_state": "h" * 100,
            "signal_weight_multipliers_applied": "s" * 100,
            "score_components": "c" * 100,
            "edge": "e" * 200,           # not droppable: the tags still land
        })
        out = mo._tag_regime_gates_skipped(self._entry_ctx(payload), {}, None, frozenset())
        data = json.loads(out["key_indicators_json"])
        for key in mo._REGIME_TAG_DROP_ORDER:
            assert data[key] is None
        assert data["context_status"] == "truncated"
        assert data["edge"] == "e" * 200
        assert data["regime_gates_skipped"] is True

    def test_missing_budget_constant_falls_back_to_8000(self, monkeypatch):
        import execution.trade_context as tc

        monkeypatch.delattr(tc, "_ENTRY_JSON_BUDGET")
        payload = json.dumps({"advisory_rationale": "y" * 9000})
        out = mo._tag_regime_gates_skipped(self._entry_ctx(payload), {}, None, frozenset())
        data = json.loads(out["key_indicators_json"])
        assert data["advisory_rationale"] is None  # 9000 > 8000 fallback budget

    def test_nan_in_existing_payload_returns_ctx_unchanged_with_warning(self, monkeypatch):
        tel = mock.MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        ctx = self._entry_ctx('{"edge": NaN}')  # json.loads accepts it; allow_nan=False dumps refuse
        assert mo._tag_regime_gates_skipped(ctx, {}, None, frozenset()) is ctx
        assert "Regime-skip tag unavailable" in str(tel.warning.call_args_list)


class TestMeasurementHelpersNeverBlockTrading:
    def test_entry_decision_recorder_import_failure_returns_none(self, monkeypatch):
        import data.entry_decision_store as eds

        monkeypatch.setattr(mo.settings, "ENTRY_DECISION_LOG_ENABLED", True, raising=False)

        def _boom(*a, **k):
            raise RuntimeError("store schema mismatch")

        monkeypatch.setattr(eds, "EntryDecisionRecorder", _boom)
        tel = mock.MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        assert mo._new_entry_decision_recorder("cyc", datetime.now(timezone.utc)) is None
        assert "Entry-decision log unavailable" in str(tel.warning.call_args_list)

    def test_would_be_weight_cases(self, monkeypatch):
        assert mo._would_be_weight({}, float("nan"), 0.01) is None  # unmeasured Kelly: no probe
        assert mo._would_be_weight({}, 0.04, 0.01) == pytest.approx(0.04)
        assert mo._would_be_weight({}, 0.0, 0.0) is None

        def _boom(row, w):
            raise RuntimeError("probe blew up")

        monkeypatch.setattr(mo, "_probe_weight_for_row", _boom)
        assert mo._would_be_weight({}, 0.0, 0.01) is None

    def test_kill_switch_unreadable_is_none(self, monkeypatch):
        import execution.order_manager as om

        def _boom(*a, **k):
            raise OSError("sentinel dir unreadable")

        monkeypatch.setattr(om, "GlobalKillSwitch", _boom)
        assert mo._kill_switch_active_now() is None

    def test_publish_entry_candidates_noop_and_failure_clears(self):
        out = {"stale": 1}
        mo._publish_entry_candidates(None, out)
        assert out == {"stale": 1}  # no recorder: untouched

        class _BrokenRecorder:
            cycle_id = "c"
            decided_at = "t"

            def decisions(self):
                raise RuntimeError("corrupt")

        out = {"cycle_id": "old"}
        mo._publish_entry_candidates(_BrokenRecorder(), out)
        assert out == {}  # never a half-written handoff to the S3 arms

    def test_record_entry_decision_noop_and_swallowed_failure(self):
        mo._record_entry_decision(None, "AAA", "taken", "ok")  # no recorder: no-op

        class _BrokenRecorder:
            def record(self, decision):
                raise RuntimeError("full")

        mo._record_entry_decision(_BrokenRecorder(), "AAA", "taken", "ok", {"Kelly Target": 0.1})

    def test_all_entry_rule_verdicts_off_error_and_raising_rule(self):
        class _Rules:
            def earnings_blackout_reason(self, *a):
                return None

            def runup_reason(self, row, threshold):
                raise ValueError("ROC_20 missing")

            def row_sector(self, row):
                return "Tech"

        common = {
            "cooldown_symbols": set(), "earnings_info": {},
            "now": datetime.now(timezone.utc), "entry_budget": None,
        }
        out = mo._all_entry_rule_verdicts(
            _Rules(), {}, "AAA", cooldown_days=0, earnings_blackout_days=3,
            earnings_today_et=None, max_runup_20d=0.5, caps_on=True, **common,
        )
        assert out == {
            "rule_cooldown": "off",
            "rule_earnings": "error",  # no ET date: cannot be evaluated
            "rule_runup": "error",     # the rule raised
            "rule_caps": "error",      # caps on, no budget
        }
        out = mo._all_entry_rule_verdicts(
            None, {}, "AAA", cooldown_days=2, earnings_blackout_days=0,
            earnings_today_et=None, max_runup_20d=0.0, caps_on=False, **common,
        )
        assert out["rule_cooldown"] == "error"  # enabled but rules module unavailable


class TestPaperRegimeFloorRowsDegrade:
    """_paper_regime_floor_rows withholds BUYs (never sizes them up blind)
    when any input it needs is unreadable."""

    def _settings(self, monkeypatch, **over):
        base = {
            "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER": 0.6, "HMM_REGIME_GATE_MODE": "size_down",
            "HMM_BEAR_MIN_SIZE_MULTIPLIER": 0.25, "MAX_POSITION_WEIGHT": 0.1,
            "MAX_PORTFOLIO_GROSS": 1.0,
        }
        base.update(over)
        for k, v in base.items():
            monkeypatch.setattr(mo.settings, k, v, raising=False)

    def _rows(self):
        return [
            {"Symbol": "AAA", "Action Signal": "BUY", "Regime_Multiplier": 0.25,
             "Kelly Target": 0.02, "Kelly_Target_Post_Regime": 0.02},
            {"Symbol": "HHH", "Action Signal": "HOLD", "Regime_Multiplier": 0.25, "Kelly Target": 0.0},
        ]

    @pytest.mark.parametrize("over", [
        {"PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER": "abc"},   # unparseable floor
        {"PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER": float("nan")},  # non-finite floor
        {"MAX_POSITION_WEIGHT": "x"},                            # no position cap
    ])
    def test_unreadable_input_withholds_buys_keeps_holds(self, monkeypatch, over):
        self._settings(monkeypatch, **over)
        rows = self._rows()
        out = mo._paper_regime_floor_rows(rows, SimpleNamespace(hmm_risk_on_probability=0.1))
        assert out[0]["Kelly Target"] == 0.0
        assert out[0]["Regime_Multiplier"] == 0.0
        assert out[0]["Kelly_Target_Post_Regime"] == 0.0
        assert out[1] is rows[1]

    def test_unreadable_row_multiplier_is_left_alone(self, monkeypatch):
        self._settings(monkeypatch)
        row = {"Symbol": "AAA", "Action Signal": "BUY", "Regime_Multiplier": "x", "Kelly Target": 0.02}
        out = mo._paper_regime_floor_rows([row], SimpleNamespace(hmm_risk_on_probability=0.1))
        assert out[0] is row

    def test_zero_kelly_is_not_scaled_and_bad_gross_cap_skips_shrink(self, monkeypatch):
        self._settings(monkeypatch, MAX_PORTFOLIO_GROSS="x")
        rows = [
            {"Symbol": "AAA", "Action Signal": "BUY", "Regime_Multiplier": 0.25,
             "Kelly Target": 0.02, "Kelly_Target_Post_Regime": 0.0},
        ]
        out = mo._paper_regime_floor_rows(rows, SimpleNamespace(hmm_risk_on_probability=0.1))
        assert out[0]["Regime_Multiplier"] == pytest.approx(0.6)
        assert out[0]["Kelly Target"] == pytest.approx(0.02 * 0.6 / 0.25)  # ratio 2.4, under the 0.1 cap
        assert out[0]["Kelly_Target_Post_Regime"] == 0.0  # zero stays zero

    def test_withhold_regime_without_post_regime_column(self):
        out = mo._withhold_regime({"Kelly Target": 0.05, "Regime_Multiplier": 1.0})
        assert out == {"Kelly Target": 0.0, "Regime_Multiplier": 0.0}


def test_regime_veto_verdict_unreadable_threshold_is_unavailable():
    dto = SimpleNamespace(killSwitch=False, hmm_risk_on_probability=0.5, hmm_risk_off_block_threshold="bad")
    assert mo._regime_veto_verdict({}, dto) == "unavailable"


class TestSnapshotHelpers:
    def test_json_safe_numpy_float32(self):
        assert mo._json_safe(np.float32("nan")) is None
        assert mo._json_safe({"a": [np.float32(1.5)]}) == {"a": [1.5]}

    def test_macro_raw_reading_unreadable_mapping_is_none(self):
        class _BadDict(dict):
            def get(self, *a, **k):
                raise RuntimeError("bad")

        assert mo._macro_raw_reading(_BadDict(VIXCLS=15.0), "VIXCLS") is None
        assert mo._macro_raw_reading({"VIXCLS": 15.0}, "VIXCLS", {"VIXCLS"}) is None  # fabricated
        assert mo._macro_raw_reading({"VIXCLS": 15.0}, "VIXCLS") == pytest.approx(15.0)

    def test_snapshot_regime_label_skips_blank_candidates(self):
        assert mo._snapshot_regime_label("  ", {"market_regime": "RISK ON"}) == "RISK ON"
        assert mo._snapshot_regime_label("", {"market_regime": "   "}) == "UNKNOWN"

    def test_rotation_failure_keeps_snapshot_and_blank_recommendation_is_ignored(
        self, monkeypatch, tmp_path
    ):
        import scripts.snapshot_diff as sd

        monkeypatch.setattr(mo.settings, "OUTPUT_DIR", tmp_path, raising=False)

        def _boom(*a, **k):
            raise OSError("history dir read-only")

        monkeypatch.setattr(sd, "rotate_snapshot", _boom)
        final_df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "HOLD", "Price": 190.0}])
        _write_state_snapshot({}, final_df, ["AAPL"], recommendations=[SimpleNamespace(symbol="  ")])
        data = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert [s["symbol"] for s in data["signals"]] == ["AAPL"]


class TestValidateDashboardGenericFailure:
    """A non-SchemaErrors validator failure: non-strict logs and returns
    False, strict raises PipelineFatalError (chained)."""

    def _boom(self, monkeypatch, exc):
        def _validate(df, lazy=True):
            raise exc

        monkeypatch.setattr(mo.config.DashboardSchema, "validate", _validate)
        tel = mock.MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        return tel

    def test_non_strict_returns_false(self, monkeypatch):
        tel = self._boom(monkeypatch, RuntimeError("pandera internal"))
        assert mo._validate_dashboard(pd.DataFrame({"Symbol": ["A"]}), strict=False) is False
        assert tel.error.called

    def test_strict_raises_fatal(self, monkeypatch):
        self._boom(monkeypatch, RuntimeError("pandera internal"))
        with pytest.raises(mo.PipelineFatalError) as ei:
            mo._validate_dashboard(pd.DataFrame({"Symbol": ["A"]}), strict=True)
        assert isinstance(ei.value.__cause__, RuntimeError)

    def test_schema_errors_with_unreadable_failure_cases_still_reported(self, monkeypatch):
        import pandera as pa

        class _OddSchemaErrors(pa.errors.SchemaErrors):
            def __init__(self):
                Exception.__init__(self, "odd")

            failure_cases = _RaisingAttr()

        tel = self._boom(monkeypatch, _OddSchemaErrors())
        assert mo._validate_dashboard(pd.DataFrame({"Symbol": ["A"]}), strict=False) is False
        assert tel.error.call_args.args[1] == -1  # unknown count, not a fabricated 0


class _SummaryCtx:
    """Hand-written cycle-context fake (it has a raising property, so not a
    MagicMock)."""

    def __init__(self, macro_dto=None, dashboard_df=None, raise_df=False):
        self.macro_dto = macro_dto
        self._df = dashboard_df
        self._raise_df = raise_df
        self.context_extras = {}

    @property
    def dashboard_df(self):
        if self._raise_df:
            raise RuntimeError("frame gone")
        return self._df


class TestBuildDailySummaryDegrades:
    def _closed(self, monkeypatch, frame=None, exc=None):
        import transactions_store as ts_mod

        class _Store:
            def closed_trades_df(self):
                if exc is not None:
                    raise exc
                return frame

        monkeypatch.setattr(ts_mod, "TransactionsStore", lambda *a, **k: _Store())

    def test_malformed_row_is_skipped_not_fatal(self, monkeypatch):
        # Naive UTC, exactly what TransactionsStore.close_trade stores.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        self._closed(monkeypatch, pd.DataFrame([
            {"exit_ts": now, "entry_price": 10.0, "exit_price": 12.0, "shares": 5.0,
             "side": "long", "strategy": "main_pipeline"},
            {"exit_ts": now, "entry_price": "garbled", "exit_price": 12.0, "shares": 5.0,
             "side": "long", "strategy": "main_pipeline"},
            {"exit_ts": now, "entry_price": 20.0, "exit_price": 18.0, "shares": 1.0,
             "side": "short", "strategy": None},
        ]))
        pnl, _ = mo._build_daily_summary(_SummaryCtx(dashboard_df=pd.DataFrame({"a": [1]})))
        assert pnl == {"main_pipeline": pytest.approx(10.0), "unattributed": pytest.approx(2.0)}

    def test_every_section_degrades_independently(self, monkeypatch):
        import pipeline.synthetic_gate as sg

        self._closed(monkeypatch, exc=RuntimeError("db locked"))

        def _boom(ctx):
            raise RuntimeError("gate unreadable")

        monkeypatch.setattr(sg, "is_cycle_synthetic", _boom)

        class _Macro:
            killSwitch = _RaisingAttr()

        pnl, warnings = mo._build_daily_summary(_SummaryCtx(macro_dto=_Macro(), raise_df=True))
        assert pnl == {}  # empty, never a fabricated 0.0 entry
        assert warnings == []


class TestMainBodyImplEdges:
    def test_fresh_data_skips_interval_cycle(self, monkeypatch):
        monkeypatch.setattr(mo, "_data_is_fresh", lambda ttl: True)
        monkeypatch.setattr(mo.settings, "DATA_FRESHNESS_TTL_SECONDS", 900, raising=False)
        assert asyncio.run(mo._main_body_impl(False, force=False)) is mo.CYCLE_SKIPPED

    def test_summary_dispatch_failure_is_non_fatal(self, monkeypatch):
        import pipeline.runner as runner_mod

        sentinel = object()

        class _NoopRunner:
            def __init__(self, steps):
                pass

            async def run(self, ctx, progress=None):
                ctx.macro_dto = sentinel

        monkeypatch.setattr(runner_mod, "AsyncPipelineRunner", _NoopRunner)

        def _boom(ctx):
            raise RuntimeError("ntfy down")

        monkeypatch.setattr(mo, "_dispatch_daily_summary", _boom)
        tel = mock.MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        assert asyncio.run(mo._main_body_impl(True, mode="data")) is sentinel
        assert "Daily summary dispatch failed" in str(tel.warning.call_args_list)

    def test_synthetic_progress_note_failure_never_fails_the_cycle(self, monkeypatch):
        import pipeline.runner as runner_mod
        from pipeline.synthetic_gate import is_cycle_synthetic

        seen = {}

        class _SyntheticRunner:
            def __init__(self, steps):
                pass

            async def run(self, ctx, progress=None):
                # What AsyncDataFetchStep sets on MockDataEngine data.
                ctx.context_extras["data_is_synthetic"] = True
                seen["ctx"] = ctx

        class _BrokenProgress:
            def set_message(self, msg):
                raise RuntimeError("progress store gone")

        monkeypatch.setattr(runner_mod, "AsyncPipelineRunner", _SyntheticRunner)
        monkeypatch.setattr(mo, "_dispatch_daily_summary", lambda ctx: None)
        tel = mock.MagicMock()
        monkeypatch.setattr(mo, "telemetry", tel)
        asyncio.run(mo._main_body_impl(True, mode="data", progress=_BrokenProgress()))
        assert is_cycle_synthetic(seen["ctx"]) is True
        assert "Synthetic-data progress message skipped" in str(tel.debug.call_args_list)
        assert "finished successfully" in str(tel.info.call_args_list)


class TestMainEntryPoint:
    """main(): .env loaded from ENV_PATH, CLI/setting dry-run merge, and the
    heartbeat task cancelled on success and on a fatal cycle."""

    def _patch(self, monkeypatch, *, body_exc=None):
        seen = {"dotenv": [], "body": [], "hb_cancelled": False}
        monkeypatch.setattr(mo, "_load_dotenv", lambda path, override: seen["dotenv"].append((path, override)))

        async def _hb(output_dir, interval=60):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                seen["hb_cancelled"] = True
                raise

        async def _body(effective_dry_run, strict=False):
            await asyncio.sleep(0)  # let the heartbeat task start
            seen["body"].append((effective_dry_run, strict))
            if body_exc is not None:
                raise body_exc

        monkeypatch.setattr(mo, "_heartbeat", _hb)
        monkeypatch.setattr(mo, "_main_body", _body)
        monkeypatch.setattr(mo, "telemetry", mock.MagicMock())
        return seen

    def test_settings_dry_run_wins_and_heartbeat_cancelled(self, monkeypatch):
        seen = self._patch(monkeypatch)
        monkeypatch.setattr(mo.settings, "DRY_RUN", True, raising=False)
        asyncio.run(mo.main(dry_run=False, strict=True))
        assert seen["body"] == [(True, True)]
        assert seen["dotenv"] == [(mo.ENV_PATH, False)]  # anchored, never overriding the shell
        assert seen["hb_cancelled"] is True

    def test_fatal_cycle_propagates_and_heartbeat_still_cancelled(self, monkeypatch):
        seen = self._patch(monkeypatch, body_exc=mo.PipelineFatalError("fetch failed"))
        monkeypatch.setattr(mo.settings, "DRY_RUN", False, raising=False)
        with pytest.raises(mo.PipelineFatalError):
            asyncio.run(mo.main(dry_run=False))
        assert seen["body"] == [(False, False)]
        assert seen["hb_cancelled"] is True


# ---------------------------------------------------------------------------
# _execute_broker_orders residual branches (in-memory MockBroker only).
# ---------------------------------------------------------------------------

def _logged(method) -> str:
    """Every call of a telemetry mock method, %-formatted the way the logger would."""
    out = []
    for c in method.call_args_list:
        if c.args:
            try:
                out.append(str(c.args[0]) % c.args[1:])
            except (TypeError, ValueError):
                out.append(" ".join(map(str, c.args)))
    return "\n".join(out)


def _run_orders(df, **kw):
    asyncio.run(mo._execute_broker_orders(df, dry_run=False, **kw))


def _paper_stack(monkeypatch, *, broker, log=False, queue=False):
    _flags(monkeypatch, queue=queue)
    monkeypatch.setattr(mo.settings, "ENTRY_DECISION_LOG_ENABLED", log, raising=False)
    return _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)


class _NoAccountBroker(MockBroker):
    async def get_account(self):
        raise ConnectionError("paper ledger unreadable")


class TestExecuteBrokerOrdersResidualBranches:
    def test_unreadable_account_skips_buys_but_exits_still_run(self, monkeypatch):
        broker = _NoAccountBroker(positions=[_tagged_pos("HELD", 5.0, mo.PIPELINE_STRATEGY_ID)])
        _paper_stack(monkeypatch, broker=broker)
        _run_orders(pd.DataFrame([
            _row("AAA", "BUY", 0.05, 20.0),
            _row("HELD", "SELL", 0.0, 50.0),
        ]))
        # No equity -> the BUY cannot be sized (never a guessed share count).
        from execution.broker_base import OrderSide

        assert _orders(broker) == [("HELD", OrderSide.SELL, 5.0)]

    def test_kill_switch_on_an_exit_aborts_with_log_off(self, monkeypatch):
        broker = MockBroker(positions=[_tagged_pos("HELD", 5.0, mo.PIPELINE_STRATEGY_ID)])
        _flags(monkeypatch)
        monkeypatch.setattr(mo.settings, "ENTRY_DECISION_LOG_ENABLED", False, raising=False)
        tel = _install_enabled_broker_stack(
            monkeypatch, broker=broker, ts_store=_make_ts_store(),
            kill_switch=_FakeKillSwitch(active=True),
        )
        _run_orders(pd.DataFrame([
            _row("HELD", "SELL", 0.0, 50.0),
            _row("AAA", "BUY", 0.05, 20.0),
        ]))
        assert broker.submitted == []
        assert "Kill switch is ACTIVE" in str(tel.critical.call_args_list)

    def test_logging_failure_during_kill_switch_abort_never_escapes(self, monkeypatch):
        # The exit hits the kill switch first (no entry row is logged for an
        # exit), so the abort logs every remaining BUY candidate via
        # _rec_rest. A failure inside that logging must not escape the abort.
        broker = MockBroker(positions=[_tagged_pos("HELD", 5.0, mo.PIPELINE_STRATEGY_ID)])
        _flags(monkeypatch)
        monkeypatch.setattr(mo.settings, "ENTRY_DECISION_LOG_ENABLED", True, raising=False)
        tel = _install_enabled_broker_stack(
            monkeypatch, broker=broker, ts_store=_make_ts_store(),
            kill_switch=_FakeKillSwitch(active=True),
        )

        def _boom(macro_dto):
            raise RuntimeError("regime reader broke")

        monkeypatch.setattr(mo, "_hmm_risk_on_or_none", _boom)
        _run_orders(pd.DataFrame([
            _row("HELD", "SELL", 0.0, 50.0),
            _row("AAA", "BUY", 0.05, 20.0),
        ]), may_persist=lambda: True, cycle_id="cyc-ks-log")
        assert broker.submitted == []
        assert "Kill switch is ACTIVE" in _logged(tel.critical)
        assert "Entry-decision kill_switch rows failed" in _logged(tel.debug)

    def test_exit_submit_error_is_logged_and_cycle_continues(self, monkeypatch):
        broker = MockBroker(
            positions=[_tagged_pos("HELD", 5.0, mo.PIPELINE_STRATEGY_ID)], raise_on_symbols={"HELD"},
        )
        tel = _paper_stack(monkeypatch, broker=broker, log=True)
        _run_orders(pd.DataFrame([
            _row("HELD", "SELL", 0.0, 50.0),
            _row("AAA", "BUY", 0.05, 20.0),
        ]), may_persist=lambda: True, cycle_id="cyc-exit-err")
        assert [o[0] for o in _orders(broker)] == ["AAA"]
        assert "Order submission failed for HELD" in _logged(tel.error)

    def test_row_without_symbol_is_skipped(self, monkeypatch):
        broker = MockBroker()
        _paper_stack(monkeypatch, broker=broker)
        _run_orders(pd.DataFrame([
            _row("", "BUY", 0.05, 20.0),
            _row("AAA", "BUY", 0.05, 20.0),
        ]))
        assert [o[0] for o in _orders(broker)] == ["AAA"]

    def test_entry_rule_crash_withholds_that_buy_only(self, monkeypatch):
        import execution.paper_entry_rules as per

        broker = MockBroker(positions=[_tagged_pos("HELD", 5.0, mo.PIPELINE_STRATEGY_ID)])
        tel = _paper_stack(monkeypatch, broker=broker)
        _filters(monkeypatch, runup=0.5)

        def _boom(row, threshold):
            raise ValueError("ROC_20 unreadable")

        monkeypatch.setattr(per, "runup_reason", _boom)
        _run_orders(pd.DataFrame([
            _row("AAA", "BUY", 0.05, 20.0),
            _row("HELD", "SELL", 0.0, 50.0),
        ]))
        assert [o[0] for o in _orders(broker)] == ["HELD"]  # the exit is unaffected
        assert "Entry rules failed for AAA" in _logged(tel.warning)

    def test_earnings_blackout_with_no_buy_candidates_reads_nothing(self, monkeypatch):
        broker = MockBroker(positions=[_tagged_pos("HELD", 5.0, mo.PIPELINE_STRATEGY_ID)])
        _paper_stack(monkeypatch, broker=broker)
        _filters(monkeypatch, blackout=3)
        calls: list = []
        _earnings(monkeypatch, {}, calls=calls)
        _run_orders(pd.DataFrame([
            _row("HELD", "SELL", 0.0, 50.0),
            _row("HHH", "HOLD", 0.0, 10.0),
        ]))
        assert calls == []
        assert [o[0] for o in _orders(broker)] == ["HELD"]

    def test_paper_regime_veto_lets_a_risk_on_buy_through(self, monkeypatch):
        broker = MockBroker()
        _paper_stack(monkeypatch, broker=broker)
        monkeypatch.setattr(mo.settings, "PAPER_PIPELINE_REGIME_VETO_ENABLED", True, raising=False)
        monkeypatch.setattr(mo.settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.7, raising=False)
        macro = MacroEconomicDTO(
            yield_curve_10y_2y=0.42, high_yield_oas=3.1, inflation_rate=2.5,
            sahm_rule_indicator=0.13, vix_value=15.0, hmm_risk_on_probability=0.95,
        )
        assert mo._regime_veto_verdict({}, macro) is None
        _run_orders(pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0)]), macro_dto=macro)
        assert [o[0] for o in _orders(broker)] == ["AAA"]

    @pytest.mark.parametrize("log", [False, True])
    def test_priority_queue_order_error_does_not_stop_the_drain(self, monkeypatch, log):
        from data.entry_decision_store import EntryDecisionStore

        broker = MockBroker(raise_on_symbols={"AAA"})
        tel = _paper_stack(monkeypatch, broker=broker, queue=True, log=log)
        _run_orders(pd.DataFrame([
            _row("AAA", "BUY", 0.05, 20.0),
            _row("BBB", "BUY", 0.02, 5.0),
        ]), may_persist=lambda: True, cycle_id="cyc-queue-err")
        assert [o[0] for o in _orders(broker)] == ["BBB"]
        assert "Order submission failed for AAA" in _logged(tel.error)
        if log:
            # Logged once, at submission, as submit_error -- never a second
            # order_error row from the drain loop.
            rows = EntryDecisionStore().read_frame()
            aaa = rows[rows["symbol"] == "AAA"]
            assert list(zip(aaa["outcome"], aaa["reason"])) == [("skipped", "submit_error")]


# ---------------------------------------------------------------------------
# sw096: --dry-run / DRY_RUN reaches BrokerExecutionStep as an OrderManager
# dry run. Pin for the one link no other test covered: _main_body_impl puts
# the effective dry-run flag on RunContext.force_account, which
# BrokerExecutionStep hands to _execute_broker_orders as ``dry_run``
# (tests/test_production_steps_coverage_wave2.py) and _execute_broker_orders
# hands to OrderManager (tests/test_execute_broker_orders.py::
# test_dry_run_never_reaches_broker). main() merges --dry-run with
# settings.DRY_RUN (TestMainEntryPoint above).
# ---------------------------------------------------------------------------

class TestDryRunReachesTheRunContext:
    def _capture(self, monkeypatch, effective_dry_run, mode="full"):
        import pipeline.runner as runner_mod
        from pipeline import production_steps as ps

        seen = {}

        class _Runner:
            def __init__(self, steps):
                seen["steps"] = [type(s).__name__ for s in steps]

            async def run(self, ctx, progress=None):
                seen["ctx"] = ctx

        monkeypatch.setattr(runner_mod, "AsyncPipelineRunner", _Runner)
        monkeypatch.setattr(mo, "_dispatch_daily_summary", lambda ctx: None)
        monkeypatch.setattr(mo, "telemetry", mock.MagicMock())
        monkeypatch.setattr("pipeline.cycle_steps_record.write_cycle_steps",
                            lambda *a, **k: None)
        asyncio.run(mo._main_body_impl(effective_dry_run, data_engine=MockDataEngine(),
                                       mode=mode, force=True))
        assert ps.BrokerExecutionStep.__name__ in seen["steps"]
        return seen["ctx"]

    @pytest.mark.parametrize("flag", [True, False])
    def test_effective_dry_run_is_the_contexts_force_account(self, monkeypatch, flag):
        ctx = self._capture(monkeypatch, flag)
        assert ctx.force_account is flag

    def test_broker_step_passes_force_account_as_dry_run(self, monkeypatch):
        """BrokerExecutionStep reads ctx.force_account as the dry-run flag
        (``effective_dry_run = ctx.force_account``); pinned at the source so a
        rename cannot silently drop it."""
        import inspect
        from pipeline import production_steps as ps

        src = inspect.getsource(ps.BrokerExecutionStep.run)
        assert "effective_dry_run = ctx.force_account" in src
        assert "ctx.dashboard_df, effective_dry_run" in src
