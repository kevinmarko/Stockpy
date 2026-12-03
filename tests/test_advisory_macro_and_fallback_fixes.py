"""Regression tests for the 2026-11-23 advisory honesty fixes (Area 2).

1. ``evaluate(macro_dto=None)`` builds the real macro DTO (read-only) and, when
   it cannot be measured, fails closed with ``"macro_unavailable"`` instead of
   inventing RISK-ON values
   (docs/known_issues/advisory_invented_macro_defaults_2026_11.md).
2. A forecast flagged ``forecast_is_fallback=True`` never drives the holding
   overlay's Case A full exit or the bullish conviction boost.
3. The closed-trades table is read once per ``sizing_cycle_cache()`` block,
   not once per symbol.

Fully offline: heavy engines, market data and stores are stubbed.
"""

from __future__ import annotations

import math
import re
import unittest.mock as mock
from unittest.mock import patch

import pandas as pd
import pytest

from tests.test_advisory import (
    _MOCK_TECH,
    _PassthroughHistoricalStore,
    _StubPortfolioPosition,
    _make_account_snapshot,
    _make_bars,
    _make_market_provider,
)


@pytest.fixture(autouse=True)
def _passthrough_historical_store():
    with patch("engine.advisory.HistoricalStore", side_effect=_PassthroughHistoricalStore):
        with patch("engine.advisory._HISTORICAL_STORE", None):
            yield


class _CountingStore:
    """Minimal transactions store: counts closed-trades reads, no trades."""

    def __init__(self) -> None:
        self.reads = 0

    def closed_trades_df(self) -> pd.DataFrame:
        self.reads += 1
        return pd.DataFrame(columns=["pnl", "pnl_pct", "strategy", "exit_date"])


def _run(*, position=None, signal="BUY", score=70, forecast_30=100.0,
         precomputed_forecast=None, precomputed_forecast_is_fallback=None,
         macro_dto=None, store=None, symbol="TEST", **extra):
    from engine.advisory import evaluate
    from transactions_store import TransactionsStore

    market = _make_market_provider(price=100.0, bars=_make_bars(252, 100.0))
    ts = store if store is not None else TransactionsStore(db_url="sqlite:///:memory:")
    with mock.patch("engine.advisory.ProcessingEngine") as MockPE, \
         mock.patch("engine.advisory.ForecastingEngine") as MockFE, \
         mock.patch("engine.advisory.GarchVolatilityEstimator") as MockG, \
         mock.patch("engine.advisory.StrategyEngine") as MockSE:
        MockPE.return_value.calculate_technical_metrics.return_value = {symbol: _MOCK_TECH, "TEST": _MOCK_TECH}
        MockFE.return_value.generate_forecast.return_value = {"Forecast_30": forecast_30}
        MockG.return_value.estimate_gjr_garch_volatility.return_value = 0.18
        MockG.return_value.estimate_gjr_garch_volatility_term_structure.return_value = {
            h: 0.18 for h in (1, 10, 30, 60, 90)
        }
        MockSE.return_value.evaluate_security.return_value = {
            "Action Signal": signal, "Score": score, "Kelly Target": 0.02,
        }
        return evaluate(
            symbol, position=position, market=market,
            snapshot=_make_account_snapshot(), macro_dto=macro_dto,
            transactions_store=ts,
            precomputed_forecast=precomputed_forecast,
            precomputed_forecast_is_fallback=precomputed_forecast_is_fallback,
            persist_forecast=False,
            **extra,
        )


def _healthy_macro():
    from dto_models import MacroEconomicDTO
    return MacroEconomicDTO(
        yield_curve_10y_2y=0.50, high_yield_oas=3.50, inflation_rate=3.0,
        nominal_10y=4.5, vix_value=18.0, sahm_rule_indicator=0.0,
    )


# ── 1. Missing macro DTO ─────────────────────────────────────────────────────

@pytest.mark.real_advisory_macro_resolver
class TestMissingMacroDto:

    @pytest.fixture(autouse=True)
    def _keep_monkeypatch(self, monkeypatch):
        self._mp = monkeypatch

    def test_builder_raising_fails_closed_no_buy_and_flags(self, monkeypatch):
        flags = _spy_partial_flags(monkeypatch)
        with patch("pipeline.advisory_inputs.build_macro_dto",
                   side_effect=RuntimeError("FRED down")) as b:
            rec = _run(signal="BUY", score=80)
        b.assert_called_once_with(persist=False)
        assert rec.action != "BUY"
        assert rec.data_quality == "PARTIAL"
        assert "macro_unavailable" in flags["flags"]

    def test_builder_raising_returns_fail_closed_dto(self):
        """The flag itself, read through the fail-closed DTO the helper makes."""
        from engine import advisory
        with patch("pipeline.advisory_inputs.build_macro_dto",
                   side_effect=RuntimeError("FRED down")):
            dto = advisory._resolve_missing_macro_dto()
        assert dto.data_unavailable is True
        assert dto.market_regime == "RECESSION"
        assert dto.killSwitch is True
        # Never a plausible-looking reading (CONSTRAINT #4).
        assert math.isnan(dto.vix)
        assert math.isnan(dto.sahm_rule_indicator)

    def test_non_dto_return_is_treated_as_unavailable(self):
        from engine import advisory
        with patch("pipeline.advisory_inputs.build_macro_dto", return_value=None):
            dto = advisory._resolve_missing_macro_dto()
        assert dto.data_unavailable is True

    def test_unavailable_builder_dto_flags_and_blocks_buy(self):
        from dto_models import MacroEconomicDTO
        unavailable = MacroEconomicDTO(
            yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=3.0,
            nominal_10y=4.5, vix_value=18.0, sahm_rule_indicator=0.0,
            data_unavailable=True,
        )
        flags = _spy_partial_flags(self._mp)
        with patch("pipeline.advisory_inputs.build_macro_dto", return_value=unavailable):
            rec = _run(signal="BUY", score=80)
        assert rec.action != "BUY"
        assert rec.data_quality == "PARTIAL"
        assert "macro_unavailable" in flags["flags"]

    def test_healthy_builder_dto_keeps_buy_and_ok_quality(self):
        with patch("pipeline.advisory_inputs.build_macro_dto", return_value=_healthy_macro()):
            rec = _run(signal="BUY", score=80)
        assert rec.action == "BUY"
        assert rec.data_quality == "OK"

    def test_caller_supplied_dto_never_calls_builder(self):
        with patch("pipeline.advisory_inputs.build_macro_dto") as b:
            rec = _run(signal="BUY", score=80, macro_dto=_healthy_macro())
        b.assert_not_called()
        assert rec.action == "BUY"

    def test_unavailable_rationale_does_not_print_nan(self):
        with patch("pipeline.advisory_inputs.build_macro_dto",
                   side_effect=RuntimeError("FRED down")):
            rec = _run(signal="HOLD", score=50)
        assert not re.search(r"\bnan\b", rec.rationale.lower())


def _spy_partial_flags(monkeypatch) -> dict:
    """The PARTIAL flag list is not on the Recommendation; read it from the
    strategy-name derivation, which receives it."""
    from engine import advisory
    seen: dict = {}
    real = advisory._derive_strategy_name

    def _spy(raw_signal, score, regime, partial_flags):
        seen["flags"] = list(partial_flags)
        return real(raw_signal, score, regime, partial_flags)

    monkeypatch.setattr(advisory, "_derive_strategy_name", _spy)
    return seen


def test_partial_flag_name_is_macro_unavailable(monkeypatch):
    from engine import advisory
    seen = _spy_partial_flags(monkeypatch)
    monkeypatch.setattr(advisory, "_resolve_missing_macro_dto", advisory._unavailable_macro_dto)
    _run(signal="BUY", score=80)
    assert "macro_unavailable" in seen["flags"]


def test_caller_fallback_dto_keeps_disclosure(monkeypatch):
    """AdvisoryOverlayStep resolves a missing ctx.macro_dto once and passes
    macro_dto_is_fallback=True: the PARTIAL disclosure must survive."""
    from engine import advisory
    seen = _spy_partial_flags(monkeypatch)
    rec = _run(signal="BUY", score=80, macro_dto=advisory._unavailable_macro_dto(),
               macro_dto_is_fallback=True)
    assert rec.action != "BUY"
    assert rec.data_quality == "PARTIAL"
    assert "macro_unavailable" in seen["flags"]


def test_caller_pipeline_dto_unavailable_not_reflagged(monkeypatch):
    """A caller's own pipeline DTO (the daemon's) is not re-flagged; it
    still fails closed through the RECESSION regime."""
    from engine import advisory
    seen = _spy_partial_flags(monkeypatch)
    rec = _run(signal="BUY", score=80, macro_dto=advisory._unavailable_macro_dto())
    assert rec.action != "BUY"
    assert "macro_unavailable" not in seen["flags"]


@pytest.mark.real_advisory_macro_resolver
def test_verbose_rationale_says_unavailable_not_nan(monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "RATIONALE_VERBOSITY", "verbose", raising=False)
    with patch("pipeline.advisory_inputs.build_macro_dto",
               side_effect=RuntimeError("FRED down")):
        rec = _run(signal="HOLD", score=50)
    assert not re.search(r"\bnan\b", rec.rationale.lower())
    assert "vix=unavailable" in rec.rationale.lower()


@pytest.mark.real_advisory_macro_resolver
def test_verbose_rationale_hides_substituted_literals(monkeypatch):
    """build_macro_dto's own no-FRED DTO carries VIX 18 / Sahm 0 with
    data_unavailable=True: those literals must not read as measurements."""
    from dto_models import MacroEconomicDTO
    from settings import settings
    monkeypatch.setattr(settings, "RATIONALE_VERBOSITY", "verbose", raising=False)
    no_fred = MacroEconomicDTO(
        yield_curve_10y_2y=0.50, high_yield_oas=3.50, inflation_rate=3.0,
        nominal_10y=4.5, vix_value=18.0, sahm_rule_indicator=0.0,
        data_unavailable=True,
    )
    with patch("pipeline.advisory_inputs.build_macro_dto", return_value=no_fred):
        rec = _run(signal="HOLD", score=50)
    low = rec.rationale.lower()
    assert "vix=18.0" not in low
    assert "vix=unavailable" in low


@pytest.mark.real_advisory_macro_resolver
class TestResolverCache:

    def test_measured_dto_built_once_within_ttl(self):
        from engine import advisory
        with patch("pipeline.advisory_inputs.build_macro_dto",
                   return_value=_healthy_macro()) as b:
            first = advisory._resolve_missing_macro_dto()
            second = advisory._resolve_missing_macro_dto()
        assert b.call_count == 1
        assert first is second

    def test_expired_entry_rebuilds(self, monkeypatch):
        from engine import advisory
        monkeypatch.setattr(advisory, "_MACRO_FALLBACK_TTL_S", -1.0)
        with patch("pipeline.advisory_inputs.build_macro_dto",
                   return_value=_healthy_macro()) as b:
            advisory._resolve_missing_macro_dto()
            advisory._resolve_missing_macro_dto()
        assert b.call_count == 2

    def test_unavailable_uses_short_ttl(self, monkeypatch):
        from engine import advisory
        monkeypatch.setattr(advisory, "_MACRO_FALLBACK_UNAVAILABLE_TTL_S", -1.0)
        with patch("pipeline.advisory_inputs.build_macro_dto",
                   side_effect=RuntimeError("FRED down")) as b:
            advisory._resolve_missing_macro_dto()
            advisory._resolve_missing_macro_dto()
        assert b.call_count == 2

    def test_concurrent_first_callers_build_once(self):
        import threading
        import time
        from engine import advisory

        def _slow(**_kw):
            time.sleep(0.05)
            return _healthy_macro()

        with patch("pipeline.advisory_inputs.build_macro_dto", side_effect=_slow) as b:
            out = []
            ts = [threading.Thread(target=lambda: out.append(advisory._resolve_missing_macro_dto()))
                  for _ in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        assert b.call_count == 1
        assert len({id(d) for d in out}) == 1


# ── 2. Fallback forecast does not drive the overlay ──────────────────────────

def _held_at_minus_12():
    return _StubPortfolioPosition(
        symbol="TEST", quantity=50.0, average_cost=113.64, current_price=100.0,
        market_value=5_000.0, unrealized_pl=-682.0, unrealized_pl_pct=-12.0,
        dividends_received=0.0, name="Test Corp",
    )


class TestFallbackForecastOverlay:

    def test_fallback_bearish_forecast_does_not_fire_case_a(self):
        rec = _run(
            position=_held_at_minus_12(), signal="HOLD", score=45,
            precomputed_forecast=100.0 * 0.965, precomputed_forecast_is_fallback=True,
            macro_dto=_healthy_macro(),
        )
        assert "case_a_exit" not in rec.forecast_effects
        assert rec.suggested_exit_pct != 1.0

    def test_real_bearish_forecast_still_fires_case_a(self):
        from engine.advisory import CONFIG
        rec = _run(
            position=_held_at_minus_12(), signal="HOLD", score=45,
            precomputed_forecast=100.0 * 0.965, precomputed_forecast_is_fallback=False,
            macro_dto=_healthy_macro(),
        )
        assert "case_a_exit" in rec.forecast_effects
        assert rec.action == "SELL"
        assert rec.suggested_exit_pct == CONFIG["exit_fraction_strong_sell"]

    def test_unknown_fallback_flag_keeps_old_behaviour(self):
        rec = _run(
            position=_held_at_minus_12(), signal="HOLD", score=45,
            precomputed_forecast=100.0 * 0.965, precomputed_forecast_is_fallback=None,
            macro_dto=_healthy_macro(),
        )
        assert "case_a_exit" in rec.forecast_effects

    def test_fallback_forecast_reads_flat_so_case_c_holds_a_winner(self):
        """Behaviour change: a fallback forecast is flat, so a held winner's
        BUY becomes HOLD (Case C) instead of keeping BUY + bullish boost."""
        winner = _StubPortfolioPosition(
            symbol="TEST", quantity=50.0, average_cost=80.0, current_price=100.0,
            market_value=5_000.0, unrealized_pl=1_000.0, unrealized_pl_pct=25.0,
            dividends_received=0.0, name="Test Corp",
        )
        fb = _run(position=winner, signal="BUY", score=70,
                  precomputed_forecast=108.0, precomputed_forecast_is_fallback=True,
                  macro_dto=_healthy_macro())
        assert fb.action == "HOLD"
        assert fb.forecast_effects == ("case_c_hold",)
        real = _run(position=winner, signal="BUY", score=70,
                    precomputed_forecast=108.0, precomputed_forecast_is_fallback=False,
                    macro_dto=_healthy_macro())
        assert real.action == "BUY"
        assert "bullish_conviction_boost" in real.forecast_effects

    def test_fallback_bullish_forecast_does_not_boost(self):
        rec = _run(
            signal="BUY", score=70,
            precomputed_forecast=110.0, precomputed_forecast_is_fallback=True,
            macro_dto=_healthy_macro(),
        )
        assert "bullish_conviction_boost" not in rec.forecast_effects

    def test_real_bullish_forecast_still_boosts(self):
        rec = _run(
            signal="BUY", score=70,
            precomputed_forecast=110.0, precomputed_forecast_is_fallback=False,
            macro_dto=_healthy_macro(),
        )
        assert "bullish_conviction_boost" in rec.forecast_effects


# ── 3. One closed-trades read per cycle ──────────────────────────────────────

class TestClosedTradesReadOncePerCycle:

    @pytest.mark.parametrize("verbosity", ["standard", "verbose"])
    def test_three_buys_one_read(self, monkeypatch, verbosity):
        from settings import settings
        from sizing.kelly import sizing_cycle_cache

        monkeypatch.setattr(settings, "RATIONALE_VERBOSITY", verbosity, raising=False)
        store = _CountingStore()
        with sizing_cycle_cache():
            recs = [
                _run(symbol=s, signal="BUY", score=75, macro_dto=_healthy_macro(), store=store)
                for s in ("AAA", "BBB", "CCC")
            ]
        assert all(r.action == "BUY" for r in recs)
        assert store.reads == 1

    def test_outside_cycle_reads_each_time(self):
        store = _CountingStore()
        for s in ("AAA", "BBB"):
            _run(symbol=s, signal="BUY", score=75, macro_dto=_healthy_macro(), store=store)
        assert store.reads == 2


# ── Daemon: a missing ctx.macro_dto is resolved once per cycle ───────────────

class TestOverlayStepResolvesMissingMacroOnce:

    def _ctx(self, macro_dto):
        from datetime import datetime, timezone
        from unittest.mock import MagicMock

        from pipeline.context import RunContext

        ctx = RunContext(
            force_account=False,
            started_at=datetime.now(timezone.utc),
            watchlist_file="watchlist.txt",
            fetch_account_snapshot_fn=lambda **_kw: None,
            build_macro_dto_fn=lambda: None,
            get_provider_fn=lambda: None,
            fetch_bars_fn=lambda symbols, market: {},
            build_context_extras_fn=lambda symbols, bars, macro_dto: {},
            advisory_evaluate_fn=lambda **_kw: None,
        )
        ctx.symbols = ["AAA", "BBB", "CCC"]
        ctx.snapshot = MagicMock(positions={})
        ctx.macro_dto = macro_dto
        ctx.dashboard_df = pd.DataFrame({"Symbol": list(ctx.symbols)})
        ctx.progress = None
        return ctx

    def _run(self, monkeypatch, macro_dto):
        from engine import advisory
        from pipeline.production_steps import AdvisoryOverlayStep
        from settings import settings

        resolved = advisory._unavailable_macro_dto()
        calls = {"resolve": 0, "evals": []}

        def _resolve():
            calls["resolve"] += 1
            return resolved

        def _evaluate(**kw):
            calls["evals"].append((kw["macro_dto"], kw.get("macro_dto_is_fallback")))
            raise RuntimeError("stop here")  # dead-lettered; the call is what we check

        monkeypatch.setattr(advisory, "_resolve_missing_macro_dto", _resolve)
        monkeypatch.setattr("engine.advisory.evaluate", _evaluate)
        monkeypatch.setattr("pipeline.advisory_inputs.fetch_bars_for_universe",
                            lambda symbols, market: {})
        def _extras(symbols, bars, macro, market, **_kw):
            calls["extras_macro"] = macro
            return {}

        monkeypatch.setattr("pipeline.advisory_inputs.build_context_extras", _extras)
        monkeypatch.setattr("data.market_data.get_provider", lambda: object())
        monkeypatch.setattr(settings, "ADVISORY_MAX_CONCURRENCY", 1, raising=False)
        AdvisoryOverlayStep().run(self._ctx(macro_dto))
        return calls, resolved

    def test_missing_dto_resolved_once_and_flagged(self, monkeypatch):
        calls, resolved = self._run(monkeypatch, None)
        assert calls["resolve"] == 1
        assert len(calls["evals"]) == 3
        assert all(dto is resolved and fb is True for dto, fb in calls["evals"])
        assert calls["extras_macro"] is resolved

    def test_pipeline_dto_passed_through_unflagged(self, monkeypatch):
        own = _healthy_macro()
        calls, _ = self._run(monkeypatch, own)
        assert calls["resolve"] == 0
        assert all(dto is own and fb is False for dto, fb in calls["evals"])


# ── Entry point: metrics API /metrics/signals/{symbol} ───────────────────────

@pytest.mark.real_advisory_macro_resolver
def test_metrics_signals_endpoint_fails_closed_and_builds_macro_once(monkeypatch):
    """Through the real endpoint function: with build_macro_dto's no-FRED DTO
    the action is capped at HOLD, the breakdown is scored with the same DTO,
    and two requests share one build (the cache)."""
    from api import metrics_api
    from dto_models import MacroEconomicDTO

    no_fred = MacroEconomicDTO(
        yield_curve_10y_2y=0.50, high_yield_oas=3.50, inflation_rate=3.0,
        nominal_10y=4.5, vix_value=18.0, sahm_rule_indicator=0.0,
        data_unavailable=True,
    )
    seen = {}

    def _breakdown(symbol, provider, benchmark_cache=None):
        seen["macro"] = metrics_api._resolved_macro()
        return {"final_score": None, "modules": []}

    monkeypatch.setattr(metrics_api, "_module_breakdown", _breakdown)
    monkeypatch.setattr(metrics_api, "get_provider",
                        lambda: _make_market_provider(price=100.0, bars=_make_bars(252, 100.0)))
    monkeypatch.setattr("engine.advisory.HistoricalStore", _PassthroughHistoricalStore)
    with mock.patch("engine.advisory.ProcessingEngine") as MockPE, \
         mock.patch("engine.advisory.ForecastingEngine") as MockFE, \
         mock.patch("engine.advisory.GarchVolatilityEstimator") as MockG, \
         mock.patch("engine.advisory.StrategyEngine") as MockSE, \
         patch("pipeline.advisory_inputs.build_macro_dto", return_value=no_fred) as b:
        MockPE.return_value.calculate_technical_metrics.return_value = {"TEST": _MOCK_TECH}
        MockFE.return_value.generate_forecast.return_value = {"Forecast_30": 100.0}
        MockG.return_value.estimate_gjr_garch_volatility.return_value = 0.18
        MockG.return_value.estimate_gjr_garch_volatility_term_structure.return_value = {
            h: 0.18 for h in (1, 10, 30, 60, 90)
        }
        MockSE.return_value.evaluate_security.return_value = {
            "Action Signal": "STRONG BUY", "Score": 90, "Kelly Target": 0.02,
        }
        out1 = metrics_api.get_symbol_signals("TEST")
        out2 = metrics_api.get_symbol_signals("TEST")
    assert out1["action"] == "HOLD" and out2["action"] == "HOLD"
    assert seen["macro"] is no_fred
    assert b.call_count == 1


# ── Verbose-rationale win-rate estimate: once per sizing cycle ───────────────

class _TradesStore:
    """Closed-trades store with a fixed 35-trade sample (stable-estimate band)."""

    def __init__(self) -> None:
        self.reads = 0

    def closed_trades_df(self) -> pd.DataFrame:
        self.reads += 1
        n = 35
        return pd.DataFrame({
            "entry_price": [100.0] * n,
            "exit_price": [102.0 if i % 2 else 99.0 for i in range(n)],
            "side": ["long"] * n,
            "exit_ts": pd.date_range("2026-01-01", periods=n),
            "strategy": ["main_pipeline"] * n,
        })


@pytest.mark.real_advisory_macro_resolver
def test_verbose_win_rate_estimate_runs_once_per_cycle_and_rationale_unchanged(monkeypatch):
    import engine.advisory as adv
    from settings import settings
    from sizing.kelly import estimate_win_rate_and_payoff as real_estimate, sizing_cycle_cache

    monkeypatch.setattr(settings, "RATIONALE_VERBOSITY", "verbose", raising=False)
    monkeypatch.setattr(settings, "KELLY_SAMPLE_START_DATE", "", raising=False)
    calls = []

    def counting(*a, **k):
        calls.append(1)
        return real_estimate(*a, **k)

    monkeypatch.setattr(adv, "estimate_win_rate_and_payoff", counting)
    macro = _healthy_macro()

    # Outside a cycle: every symbol computes (unchanged behaviour).
    baseline = [
        _run(signal="HOLD", score=50, macro_dto=macro, store=_TradesStore(), symbol=s).rationale
        for s in ("AAA", "BBB", "CCC")
    ]
    assert len(calls) == 3

    calls.clear()
    store = _TradesStore()
    with sizing_cycle_cache():
        in_cycle = [
            _run(signal="HOLD", score=50, macro_dto=macro, store=store, symbol=s).rationale
            for s in ("AAA", "BBB", "CCC")
        ]
    assert len(calls) == 1
    assert store.reads == 1
    assert in_cycle == baseline
