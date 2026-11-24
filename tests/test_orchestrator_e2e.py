"""
tests/test_orchestrator_e2e.py
================================
A genuine end-to-end test of main_orchestrator's async pipeline, invoking
``_main_body()`` itself (not its individual pieces in isolation).

A coverage survey found that despite substantial existing coverage of
main_orchestrator.py, NO existing test invokes ``_main_body()``/``main()``
end-to-end with every major step (data acquisition -> kill-switch gate ->
run_pipeline -> schema validation -> advisory evaluation loop -> HTML/Plotly
report generation -> state-snapshot write + rotation -> dead-letter write ->
broker-quarantine check) wired together and exercised jointly:

- tests/test_quantitative_models.py::test_main_orchestrator_pipeline calls
  run_pipeline() directly, bypassing _main_body() entirely (no credentials
  check, no kill-switch gate, no advisory loop, no report generation, no
  file I/O).
- tests/test_advisory_pause_gate.py::TestOrchestratorKillSwitchGate calls
  _main_body() but only exercises the NEGATIVE path (kill-switch active ->
  early return BEFORE run_pipeline is even reached) — this file reuses that
  test's established mocking conventions for the POSITIVE/success path.
- tests/test_dashboard_validation.py, tests/test_advisory_only.py test their
  respective helper functions (_validate_dashboard, _execute_broker_orders)
  directly, never through _main_body()'s real call sites.

This file closes that gap: one shared, real _main_body() invocation (no
live data configured -> MockDataEngine path, so the data layer is fully
synthetic/offline) with only the genuinely external dependencies mocked
(Robinhood, the live market-data quote/bars/fundamentals provider, the
Robinhood account-snapshot reader), then several tests assert on the
different output artifacts that single run produced.

Pitfalls specific to this file (in addition to the now-familiar
OUTPUT_DIR / quant_platform.db isolation pattern from items #1-#3):

- ``execution.kill_switch.KILL_SWITCH_FILE`` is computed from
  ``settings.OUTPUT_DIR`` at MODULE IMPORT TIME, not dynamically -- patching
  ``settings.OUTPUT_DIR`` after that module has already been imported (it
  has been, transitively, by the time this test file runs) does NOT
  retarget it. Must patch ``main_orchestrator.GlobalKillSwitch`` itself to
  construct with an explicit ``sentinel_file=`` under the redirected output
  dir, mirroring tests/test_advisory_pause_gate.py's established pattern.
- ``run_pipeline()`` internally constructs its own ``StrategyEngine()`` /
  ``EvaluationEngine()`` with no override parameter -- both lazily build a
  real, on-disk-DB-backed ``TransactionsStore()`` unless the constructor
  itself is monkeypatched. Redirect via the same
  ``TransactionsStore.__init__`` swap used in tests/test_evaluate_portfolio_
  zero_positions.py and items #2/#3, for the whole call.
- ``data.market_data.get_provider()`` would otherwise construct a real
  ``YFinanceProvider`` and attempt live network calls when the advisory loop
  (Step 3b) calls ``get_latest_quote``/``get_intraday_bars``/
  ``get_fundamentals`` -- mocked to raise so the run is deterministic and
  offline regardless of the sandbox's network availability, exercising the
  already-proven-graceful PARTIAL/HOLD degradation path from item #2's
  tests/test_dead_letter_resilience.py. ``processing_engine.py``'s
  fundamentals step ALSO calls ``get_provider()`` (gated behind
  ``settings.HISTORICAL_STORE_ENABLED``, the project default), but for a
  DIFFERENT purpose than the 3 advisory-loop methods stubbed here -- a
  permissive ``MagicMock`` would silently return child-mock objects for
  whatever method that path calls instead of raising, corrupting downstream
  DataFrame processing in a way that broke chart generation during
  development of this file. Disabling ``HISTORICAL_STORE_ENABLED`` for the
  test keeps that path out of scope entirely (it's the run_pipeline()
  fundamentals-caching concern, not what this E2E test is verifying) and
  incidentally avoids touching the real on-disk ``quant_platform.db`` via
  ``HistoricalStore`` during the run -- the same class of pitfall as items
  #1-#3.
- ``data.robinhood_portfolio.fetch_account_snapshot`` reads
  ``HistoricalStore``/``cache/account_snapshot.json``/live Robinhood in that
  order; mocked to raise so the advisory loop's own try/except degrades to
  ``_rh_snapshot=None`` without touching the real on-disk DB or cache file.
- The MockDataEngine path is forced by patching
  ``data_engine.live_data_configured`` to False (the FRED-key check that
  picks real vs. mock data), never ``os.path.exists`` -- a blanket
  ``exists`` patch breaks Plotly's own bundled-schema lookup.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest import mock

import pytest

import transactions_store
from conftest import _ADVISORY_SINGLETONS
from tests._db_isolation import make_memory_db_init
from tests._offline_network_guard import blocked_external_network
from tests._synthetic_outputs import allow_synthetic_outputs

# Keep every test in this file on a single xdist worker so the module-scoped
# orchestrator_run fixture (a full real pipeline run) builds once, not once
# per worker that happens to get a split share of the file's 5 classes --
# measured in CI as a genuine ~53s x2 duplication before this marker existed.
pytestmark = pytest.mark.xdist_group("orchestrator_e2e")


# ============================================================================
# Shared fixture: run _main_body() exactly once, all assertions read from its
# output artifacts. The pipeline (GARCH fits, multi-model forecasts, 17
# signal modules, schema validation, HTML/Plotly rendering) is expensive
# enough that re-running it per test would be wasteful and isn't needed --
# every test below is read-only against the same run's output.
# ============================================================================

@pytest.fixture(scope="module")
def orchestrator_run(tmp_path_factory):
    import main_orchestrator as mo
    from execution.kill_switch import GlobalKillSwitch

    tmp_output_dir = tmp_path_factory.mktemp("orchestrator_e2e_output")
    sentinel = tmp_output_dir / "KILL_SWITCH"  # deliberately never created -> inactive

    fake_market_provider = mock.MagicMock()
    fake_market_provider.get_latest_quote.side_effect = Exception("no network in test sandbox")
    fake_market_provider.get_intraday_bars.side_effect = Exception("no network in test sandbox")
    fake_market_provider.get_fundamentals.side_effect = Exception("no network in test sandbox")

    # (Step 4b, options desk archive: run_pipeline()'s Technical Options step
    # and volatility.iv_engine.IVHistoryStore this comment used to warn about
    # -- same real-on-disk-DB pitfall as TransactionsStore above -- were
    # removed back in step 3d. run_pipeline() no longer touches iv_history at
    # all, so no equivalent redirect is needed here anymore.)

    captured_stdout = {}

    with (
        # Hermetic: the run reaches SEC EDGAR (default-on
        # SNEQR_LIVE_QUALITY_FACTS_ENABLED) by accident; fail that like a
        # blocked network does (tests/_offline_network_guard.py). The market
        # provider is already faked below.
        blocked_external_network(),
        # Force the MockDataEngine path (see conftest's
        # _force_mock_data_engine_in_tests).
        mock.patch("data_engine.live_data_configured", return_value=False),
        # Explicit opt-in (tests/_synthetic_outputs.py): this file asserts on
        # the snapshot, history/, dashboards and printed payload that a cycle
        # writes, and it can only run offline on MockDataEngine. Without this
        # the synthetic-data gate (pipeline/synthetic_gate.py) correctly skips
        # every one of those writes. The gate itself is covered by
        # tests/test_synthetic_data_gate_keyless.py.
        allow_synthetic_outputs(),
        # main_orchestrator.py's account-fetch integration point (module-top
        # `from data.robinhood_portfolio import fetch_account_snapshot` --
        # patching the original module's attribute below does NOT affect
        # this already-bound local name, so it needs its own patch target).
        mock.patch("main_orchestrator.fetch_account_snapshot", return_value=None),
        mock.patch(
            "main_orchestrator.GlobalKillSwitch",
            side_effect=lambda: GlobalKillSwitch(sentinel_file=sentinel),
        ),
        mock.patch("settings.settings.OUTPUT_DIR", tmp_output_dir),
        mock.patch("settings.settings.ADVISORY_ONLY", True),
        # Out of scope for this E2E test (run_pipeline()'s fundamentals-caching
        # concern, already covered by tests/test_historical_store.py) and would
        # otherwise route processing_engine.py's get_provider() call through
        # the same fake_market_provider stub meant only for the advisory loop.
        mock.patch("settings.settings.HISTORICAL_STORE_ENABLED", False),
        mock.patch("data.market_data.get_provider", return_value=fake_market_provider),
        # Separate lazy `from data.robinhood_portfolio import fetch_account_snapshot`
        # inside the advisory-overlay code path (main_orchestrator.py, Step 3b) --
        # this one IS a fresh import at call time, so patching the original
        # module's attribute correctly covers it.
        mock.patch(
            "data.robinhood_portfolio.fetch_account_snapshot",
            side_effect=Exception("no robinhood configured in test sandbox"),
        ),
        mock.patch(
            "main_orchestrator._execute_broker_orders", new_callable=mock.AsyncMock
        ) as _broker_mock,
        mock.patch.object(
            transactions_store.TransactionsStore, "__init__",
            make_memory_db_init(transactions_store.TransactionsStore.__init__),
        ),
        # This fixture is MODULE-scoped, so it runs before conftest's
        # function-scoped _isolate_forecast_tracker_db_in_tests is active.
        # Without this, the run's bare ForecastTracker() wrote AAPL/SPY
        # forecast rows (MockDataEngine prices, ~$10) into the operator's
        # real LOCAL_DATA_ROOT ledger on every suite run (found in
        # forecasting rebuild F3).
        mock.patch(
            "forecasting.forecast_tracker.resolve_database_url",
            return_value=f"sqlite:///{tmp_output_dir / 'forecast_tracker.db'}",
        ),
        # Same reason: conftest's function-scoped
        # _reset_advisory_engine_singletons_in_tests is not active here, so the
        # engine.advisory singletons this run builds (bound to the in-memory
        # TransactionsStore above) would otherwise stay on the worker after this
        # module (docs/known_issues/module_global_cache_test_leaks_2026_11.md).
        mock.patch.multiple("engine.advisory", **{name: None for name in _ADVISORY_SINGLETONS}),
    ):
        import io
        import contextlib

        stdout_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf):
            asyncio.run(mo._main_body(effective_dry_run=True, strict=False))
        captured_stdout["text"] = stdout_buf.getvalue()

        broker_mock_snapshot = _broker_mock

        yield {
            "output_dir": tmp_output_dir,
            "broker_mock": broker_mock_snapshot,
            "stdout": captured_stdout["text"],
        }


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ============================================================================
# State snapshot + rotation
# ============================================================================

class TestStateSnapshot:
    def test_state_snapshot_file_materializes(self, orchestrator_run):
        snap_path = orchestrator_run["output_dir"] / "state_snapshot.json"
        assert snap_path.exists()

    def test_state_snapshot_has_expected_top_level_schema(self, orchestrator_run):
        snap = _read_json(orchestrator_run["output_dir"] / "state_snapshot.json")
        for key in (
            "timestamp", "tickers", "holdings", "market_regime", "vix",
            "yield_curve", "sahm_rule", "high_yield_oas", "kill_switch_active",
            "macro_regime_gate_enabled", "signals",
        ):
            assert key in snap, f"state_snapshot.json missing key {key!r}"

    def test_kill_switch_active_is_false_on_the_success_path(self, orchestrator_run):
        snap = _read_json(orchestrator_run["output_dir"] / "state_snapshot.json")
        assert snap["kill_switch_active"] is False

    def test_aapl_ticker_present_with_one_signal_row(self, orchestrator_run):
        snap = _read_json(orchestrator_run["output_dir"] / "state_snapshot.json")
        assert "AAPL" in snap["tickers"]
        symbols = [s["symbol"] for s in snap["signals"]]
        assert "AAPL" in symbols

    def test_score_components_populated_via_real_run_pipeline(self, orchestrator_run):
        """pilots/scoring.py re-blends each symbol's per-module score by
        reading score_components out of state_snapshot.json. This confirms
        the full chain -- StrategyEngine.evaluate_security()'s
        Score_Components dict -> pipeline/production_steps.py's eval_results
        column mapping -> dashboard_df -> _write_state_snapshot() -- actually
        threads a non-empty breakdown through a REAL run_pipeline() call
        (MockDataEngine data, real signal modules), not just a hand-built
        DataFrame."""
        snap = _read_json(orchestrator_run["output_dir"] / "state_snapshot.json")
        aapl_signal = next(s for s in snap["signals"] if s["symbol"] == "AAPL")
        assert isinstance(aapl_signal["score_components"], dict)
        assert len(aapl_signal["score_components"]) > 0
        assert all(isinstance(v, float) for v in aapl_signal["score_components"].values())
        # Real GICS string from MockDataEngine's synthetic fundamentals, not
        # a fabricated/blank value and not the literal "nan".
        assert aapl_signal["sector"] == "Technology"

    def test_sizing_decomposition_populated_via_real_run_pipeline(self, orchestrator_run):
        """Same chain as test_score_components_populated_via_real_run_pipeline
        above, for the position-sizing decomposition StrategyEngine.
        evaluate_security() returns alongside Score_Components in the SAME
        dict (strategy_engine.py's Meta_Label_Composite/Regime_Multiplier/
        Kelly_Target_Pre_Regime/Kelly_Target_Post_Regime) -- confirms
        pipeline/production_steps.py's threading of THOSE four keys into
        eval_results + the dashboard_df column-projection loop (previously
        only Score_Components was threaded) actually reaches
        state_snapshot.json via a REAL run_pipeline() call, not just a
        hand-built DataFrame (see tests/test_state_snapshot_parity.py for the
        unit-level null-honesty/genuine-zero coverage of the writer itself).
        """
        snap = _read_json(orchestrator_run["output_dir"] / "state_snapshot.json")
        aapl_signal = next(s for s in snap["signals"] if s["symbol"] == "AAPL")
        for key in (
            "meta_label_composite", "regime_multiplier",
            "kelly_target_pre_regime", "kelly_target_post_regime",
        ):
            assert key in aapl_signal, f"state_snapshot.json signal missing {key!r}"
            if key == "regime_multiplier" and aapl_signal[key] is None:
                # The HMM did not run in this fixture: since 2026-11 the
                # multiplier is honestly unmeasured (NaN -> JSON null), not a
                # fabricated neutral 1.0, and the new entry sizes at 0.
                assert aapl_signal["kelly_target_post_regime"] == 0.0
                continue
            # Real strategy-engine output for a scored symbol: a real float,
            # never a fabricated placeholder and never a string/NaN leak.
            assert isinstance(aapl_signal[key], float), (
                f"{key} should be a real float from a symbol the strategy "
                f"engine actually scored, got {aapl_signal[key]!r}"
            )

    def test_strategy_score_populated_via_real_run_pipeline(self, orchestrator_run):
        """StrategyEngine's own Score reaches state_snapshot.json through a
        REAL run_pipeline() call. It used to be NaN-filled on this path for
        every symbol (docs/known_issues/daemon_strategy_score_always_nan.md)."""
        snap = _read_json(orchestrator_run["output_dir"] / "state_snapshot.json")
        aapl_signal = next(s for s in snap["signals"] if s["symbol"] == "AAPL")
        score = aapl_signal["score"]
        assert isinstance(score, float), f"score should be a real float, got {score!r}"
        assert score == score  # not NaN
        assert 0.0 <= score <= 100.0

    def test_advisory_loop_ran_and_populated_advisory_action(self, orchestrator_run):
        """The only externally-observable proof that Step 3b (the advisory
        evaluation loop) actually executed and wrote back into final_df is
        this field -- _main_body() returns None and never exposes final_df
        directly.

        Since 2026-11-22 AdvisoryOverlayStep hands evaluate() the cycle's own
        bars (ctx.tech_raw) instead of re-fetching them through the mocked,
        always-raising provider. This test opts out of the synthetic gate
        (allow_synthetic_outputs), so those bars are MockDataEngine's, and
        evaluate() scores them for real rather than taking the provider-failure
        _fallback_hold path. (A production mock-data cycle is synthetic and never
        reuses its bars.) So the proof is a populated, valid action, not
        specifically HOLD."""
        snap = _read_json(orchestrator_run["output_dir"] / "state_snapshot.json")
        aapl_signal = next(s for s in snap["signals"] if s["symbol"] == "AAPL")
        assert aapl_signal["advisory_action"] in {"BUY", "SELL", "HOLD"}

    def test_snapshot_rotated_into_history_directory(self, orchestrator_run):
        """_write_state_snapshot() calls scripts.snapshot_diff.rotate_snapshot()
        immediately after the live write so the Δ-band always has 'this run
        vs. previous run' available from the next run onward."""
        history_dir = orchestrator_run["output_dir"] / "history"
        assert history_dir.is_dir()
        rotated = list(history_dir.glob("state_snapshot_*.json"))
        assert len(rotated) >= 1, "expected at least one rotated snapshot file"


# ============================================================================
# Dead-letter report
# ============================================================================

class TestDeadLetterReport:
    def test_dead_letter_file_materializes(self, orchestrator_run):
        dl_path = orchestrator_run["output_dir"] / "dead_letter.json"
        assert dl_path.exists()

    def test_dead_letter_has_expected_schema(self, orchestrator_run):
        payload = _read_json(orchestrator_run["output_dir"] / "dead_letter.json")
        for key in ("run_id", "generated_at", "entries"):
            assert key in payload
        assert isinstance(payload["entries"], list)


# ============================================================================
# HTML / Plotly report generation
# ============================================================================

class TestReportGeneration:
    def test_daily_html_report_materializes_and_is_non_trivial(self, orchestrator_run):
        report_path = orchestrator_run["output_dir"] / "daily_report_dashboard.html"
        assert report_path.exists()
        content = report_path.read_text(encoding="utf-8")
        assert len(content) > 500  # a real rendered report, not an empty/error stub
        assert "AAPL" in content

    def test_volatility_bands_chart_materializes(self, orchestrator_run):
        chart_path = orchestrator_run["output_dir"] / "volatility_bands_dashboard.html"
        assert chart_path.exists()
        assert chart_path.stat().st_size > 0


# ============================================================================
# JSON payload export (stdout)
# ============================================================================

class TestJsonPayloadExport:
    def test_final_payload_banner_and_aapl_entry_printed_to_stdout(self, orchestrator_run):
        stdout = orchestrator_run["stdout"]
        assert "FINAL ACTIONABLE PAYLOAD REPRESENTATION" in stdout
        assert '"AAPL"' in stdout

    def test_printed_payload_is_valid_json_between_the_banners(self, orchestrator_run):
        stdout = orchestrator_run["stdout"]
        start = stdout.index("FINAL ACTIONABLE PAYLOAD REPRESENTATION") + len(
            "FINAL ACTIONABLE PAYLOAD REPRESENTATION ===\n"
        )
        end = stdout.index("================================================")
        payload = json.loads(stdout[start:end])
        assert isinstance(payload, list)
        assert any(row.get("Symbol") == "AAPL" for row in payload)


# ============================================================================
# Broker quarantine — the single most safety-critical assertion in this file
# ============================================================================

class TestBrokerQuarantine:
    def test_execute_broker_orders_never_called_under_advisory_only(self, orchestrator_run):
        """ADVISORY_ONLY=True (the project default) must keep the broker
        surface completely unreached end-to-end -- not just when
        _execute_broker_orders is called directly (already covered by
        tests/test_advisory_only.py), but through the full real orchestrator
        flow that decides whether to call it at all."""
        orchestrator_run["broker_mock"].assert_not_called()
