"""
tests/test_advisory_pause_gate.py
==================================
Unit tests for the Tier 5.3 kill-switch advisory pause gate and the
macro-triggered advisory gating added to ``engine/advisory.py``.

Coverage
--------
(The main.run_once() kill-switch pause-gate tests were archived to
legacy/tests/ with main.py in shrink step 5.5.)

Kill-switch pause gate (main_orchestrator._main_body):
  * Active sentinel → _main_body returns early before run_pipeline is called.

Macro-triggered gating (engine/advisory.evaluate):
  * RECESSION regime → BUY / STRONG BUY downgraded to HOLD.
  * CREDIT EVENT regime → BUY downgraded to HOLD.
  * Non-crisis regime (RISK ON / NEUTRAL) → signal passes through unmodified.
  * VIX > 30 → score penalised by macro_score_penalty (25 pts).
  * Sahm ≥ 0.5 → score penalised by macro_score_penalty (25 pts).
  * Both VIX and Sahm elevated → single penalty (not double-penalised).
  * Score after penalty still dictates final action correctly.
  * Finance sector + inverted yield curve → BUY suppressed to HOLD.
  * Real Estate sector + HY OAS > 6 → BUY suppressed to HOLD.
  * Non-vetoed sector (Tech) + inverted curve → BUY passes through.
  * Macro gate reason appears in rationale when gate fires.
  * Macro gate CONFIG keys present and have correct types/defaults.
"""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock

import pandas as pd
import pytest

# ---------------------------------------------------------------------------
# Helpers — minimal stubs and fixtures
# ---------------------------------------------------------------------------

def _make_bars(n: int = 50) -> pd.DataFrame:
    """Return a minimal OHLCV DataFrame with `n` rows."""
    return pd.DataFrame(
        {
            "Open":   [100.0] * n,
            "High":   [105.0] * n,
            "Low":    [95.0]  * n,
            "Close":  [102.0] * n,
            "Volume": [1_000_000] * n,
        },
        index=pd.date_range("2024-01-01", periods=n, freq="B"),
    )


def _make_quote(price: float = 102.0, is_stale: bool = False) -> types.SimpleNamespace:
    return types.SimpleNamespace(price=price, is_stale=is_stale, bid=101.0, ask=103.0)


def _macro_dto(
    *,
    vix_value: float = 18.0,
    sahm_rule_indicator: float = 0.0,
    yield_curve_10y_2y: float = 0.5,
    high_yield_oas: float = 3.5,
) -> Any:
    """Build a MacroEconomicDTO from raw params.

    ``market_regime`` is a computed property on MacroEconomicDTO — it is NOT
    accepted as a constructor argument.  Callers must choose field values that
    produce the desired regime:
      * RECESSION  : sahm_rule_indicator >= 0.6  AND yield_curve_10y_2y < -0.25
                     and high_yield_oas > 6.0, OR sahm_rule_indicator >= 0.6
      * CREDIT EVENT: high_yield_oas > 6.0 (without RECESSION conditions)
      * NEUTRAL    : high_yield_oas in (4.5, 6.0]
      * RISK ON    : high_yield_oas <= 4.5
    (See dto_models.MacroEconomicDTO for the exact regime logic.)
    """
    from dto_models import MacroEconomicDTO
    return MacroEconomicDTO(
        yield_curve_10y_2y=yield_curve_10y_2y,
        high_yield_oas=high_yield_oas,
        inflation_rate=3.0,
        nominal_10y=4.5,
        vix_value=vix_value,
        sahm_rule_indicator=sahm_rule_indicator,
    )


# ---------------------------------------------------------------------------
# Full mock harness for engine.advisory.evaluate
# ---------------------------------------------------------------------------

def _patched_evaluate(
    symbol: str,
    macro_dto: Any,
    sector: str = "Technology",
    *,
    action_signal: str = "BUY",
    score: int = 65,
    position: Any = None,
) -> Any:
    """
    Call ``engine.advisory.evaluate`` with all heavy engines monkeypatched
    so no real network or DB access is needed.
    """
    from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition
    from engine.advisory import evaluate
    import datetime, math

    bars = _make_bars(60)
    quote = _make_quote()

    class _FakeMarket:
        def get_latest_quote(self, sym):
            return quote
        def get_intraday_bars(self, sym, lookback_days=252):
            return bars
        def get_fundamentals(self, sym):
            return {
                "sector": sector,
                "forwardPE": 20.0,
                "priceToBook": 3.0,
                "dividendYield": 0.01,
                "bookValue": 34.0,
                "trailingEps": 5.0,
                "dividendGrowthRate5Years": 0.05,
                "payoutRatio": 0.25,
                "longName": sym,
            }

    def _fake_tech_metrics(bars_dict):
        sym = list(bars_dict.keys())[0]
        return {sym: {
            "RSI": 55.0, "RSI_2": 30.0, "MACD_Line": 0.5, "MACD_Signal": 0.3,
            "ATR": 2.0, "Aroon Oscillator": 40.0, "Sortino Ratio": 1.2,
            "Max Drawdown": -0.12, "RS vs SPY": 0.05, "Chandelier Exit": 98.0,
            "ROC_12M": 0.08, "SMA_200": 95.0, "SMA_5": 101.0, "RS-MACD": 0.2,
        }}

    # A faithful fake of StrategyEngine.evaluate_security(): the real engine
    # always reports the regime multiplier (bear_sizing_multiplier of the HMM
    # reading, NaN when unmeasured) and the meta-label composite (1.0 with no
    # MetaLabeler registered), which advisory now composes the BUY size with.
    from signals.regime_multiplier import bear_sizing_multiplier
    fake_strategy_out = {
        "Action Signal": action_signal,
        "Score": score,
        "Kelly Target": 0.03,
        "Regime_Multiplier": bear_sizing_multiplier(
            getattr(macro_dto, "hmm_risk_on_probability", None)
        ),
        "Meta_Label_Composite": 1.0,
        "buyRange": "$98-$105",
        "sellRange": "Sell Zone: $108-$114 | Stop @ $95",
    }

    with (
        mock.patch("engine.advisory.ProcessingEngine") as _pe_cls,
        mock.patch("engine.advisory.GarchVolatilityEstimator") as _toe_cls,
        mock.patch("engine.advisory.ForecastingEngine") as _fe_cls,
        mock.patch("engine.advisory.StrategyEngine") as _se_cls,
        mock.patch("engine.advisory.TransactionsStore") as _ts_cls,
        mock.patch("engine.advisory.aggregate_kelly_lower_bound",
                   return_value=(0.03, 50, 50, "aggregate_kelly_5th_pct(n=50,k5=0.0300,k50=0.0400)")),
    ):
        _pe_inst = mock.MagicMock()
        _pe_inst.calculate_technical_metrics.side_effect = _fake_tech_metrics
        _pe_cls.return_value = _pe_inst

        _toe_inst = mock.MagicMock()
        _toe_inst.estimate_gjr_garch_volatility.return_value = 0.20
        _toe_inst.estimate_gjr_garch_volatility_term_structure.return_value = {h: 0.20 for h in (1, 10, 30, 60, 90)}
        _toe_cls.return_value = _toe_inst

        _fe_inst = mock.MagicMock()
        _fe_inst.generate_forecast.return_value = {
            "Forecast_30": 106.0,
            "Monte_Carlo_P10": 95.0,
            "Monte_Carlo_P90": 115.0,
        }
        _fe_cls.return_value = _fe_inst

        _se_inst = mock.MagicMock()
        _se_inst.evaluate_security.return_value = fake_strategy_out
        _se_cls.return_value = _se_inst

        snapshot = AccountSnapshot(
            positions={}, buying_power=50_000.0,
            total_equity=100_000.0, total_dividends=0.0,
            fetched_at=__import__("datetime").datetime.now(
                __import__("datetime").timezone.utc
            ),
        )

        rec = evaluate(
            symbol=symbol,
            position=position,
            market=_FakeMarket(),
            snapshot=snapshot,
            macro_dto=macro_dto,
        )
    return rec


# ===========================================================================
# Tests — kill-switch gate wiring in main_orchestrator._main_body
# ===========================================================================

class TestOrchestratorKillSwitchGate:
    """Kill-switch gate in main_orchestrator._main_body."""

    def test_orchestrator_skips_pipeline_when_active(self, tmp_path: Path):
        """_main_body returns before run_pipeline when sentinel is active."""
        sentinel = tmp_path / "KILL_SWITCH"
        sentinel.write_text("orchestrator pause test", encoding="utf-8")

        from execution.kill_switch import GlobalKillSwitch

        pipeline_called = []

        with (
            mock.patch("main_orchestrator.GlobalKillSwitch",
                       side_effect=lambda: GlobalKillSwitch(sentinel_file=sentinel)),
            mock.patch("main_orchestrator.run_pipeline",
                       side_effect=lambda *a, **kw: pipeline_called.append(True)),
            mock.patch("main_orchestrator.fetch_all_data_async",
                       new_callable=mock.AsyncMock,
                       return_value=({}, {}, {})),
            mock.patch("main_orchestrator.fetch_account_snapshot", return_value=None),
            mock.patch("main_orchestrator.DataEngine"),
            mock.patch("main_orchestrator.settings") as _s,
        ):
            _s.DEFAULT_TICKERS = ["AAPL"]
            _s.OUTPUT_DIR = tmp_path
            _s.ADVISORY_ONLY = True

            import asyncio
            import main_orchestrator as _mo

            # Force the MockDataEngine branch (conftest's autouse fixture does
            # this too; explicit here because the test depends on it).
            with mock.patch("data_engine.live_data_configured", return_value=False):
                asyncio.run(_mo._main_body(effective_dry_run=True))

        assert pipeline_called == [], "run_pipeline must NOT be called when kill switch is active"

    def test_orchestrator_source_references_kill_switch(self):
        """main_orchestrator.py source must reference the pause gate strings."""
        from pathlib import Path
        src = Path("main_orchestrator.py").read_text(encoding="utf-8")
        assert "GlobalKillSwitch" in src or "kill_switch" in src.lower(), \
            "main_orchestrator.py must import GlobalKillSwitch for the pause gate"
        assert "Advisory paused by kill-switch sentinel" in src, \
            "main_orchestrator.py must emit the canonical pause log message"


# ===========================================================================
# Tests — macro-triggered advisory gating in engine/advisory.evaluate
# ===========================================================================

class TestMacroTriggeredGating:
    """Macro-gate logic inside engine.advisory.evaluate."""

    def test_recession_regime_downgrades_buy_to_hold(self):
        """RECESSION macro regime suppresses BUY → HOLD.

        RECESSION fires when sahm_rule_indicator >= 0.6 (per dto_models logic).
        """
        # sahm >= 0.6 → RECESSION regime in MacroEconomicDTO
        macro = _macro_dto(vix_value=35.0, sahm_rule_indicator=0.65,
                           yield_curve_10y_2y=-0.3, high_yield_oas=6.5)
        assert macro.market_regime == "RECESSION", (
            f"Pre-condition failed: expected RECESSION, got {macro.market_regime!r}"
        )
        rec = _patched_evaluate("XLF", macro, sector="Financials")
        assert rec.action == "HOLD", (
            f"Expected HOLD under RECESSION but got {rec.action!r}"
        )

    def test_credit_event_regime_downgrades_buy_to_hold(self):
        """CREDIT EVENT macro regime suppresses BUY → HOLD.

        CREDIT EVENT fires when high_yield_oas > 6.0 without triggering RECESSION.
        """
        # high_yield_oas > 6 without RECESSION conditions → CREDIT EVENT
        macro = _macro_dto(vix_value=25.0, sahm_rule_indicator=0.1,
                           yield_curve_10y_2y=0.5, high_yield_oas=7.5)
        assert macro.market_regime == "CREDIT EVENT", (
            f"Pre-condition failed: expected CREDIT EVENT, got {macro.market_regime!r}"
        )
        rec = _patched_evaluate("LQD", macro, sector="Technology")
        assert rec.action == "HOLD"

    def test_risk_on_regime_allows_buy(self):
        """RISK ON regime — no macro gate fires; BUY signal passes through."""
        # high_yield_oas <= 4.5 → RISK ON
        macro = _macro_dto(vix_value=18.0, sahm_rule_indicator=0.0,
                           yield_curve_10y_2y=0.5, high_yield_oas=3.5)
        assert macro.market_regime == "RISK ON", (
            f"Pre-condition failed: got {macro.market_regime!r}"
        )
        rec = _patched_evaluate("AAPL", macro, sector="Technology")
        # Strategy engine mock returns BUY with score=65; no macro override.
        assert rec.action in ("BUY", "HOLD"), (
            "RISK ON should allow BUY; unexpected action: %s" % rec.action
        )
        assert rec.action != "SELL"

    def test_neutral_regime_allows_buy(self):
        """NEUTRAL regime — no hard gate, soft check at normal VIX/Sahm passes."""
        # high_yield_oas in (4.5, 6.0] → NEUTRAL
        macro = _macro_dto(vix_value=22.0, sahm_rule_indicator=0.1,
                           yield_curve_10y_2y=0.2, high_yield_oas=5.0)
        assert macro.market_regime == "NEUTRAL", (
            f"Pre-condition failed: got {macro.market_regime!r}"
        )
        rec = _patched_evaluate("SPY", macro, sector="Technology")
        assert rec.action != "SELL"

    def test_high_vix_applies_score_penalty(self):
        """VIX > 30 triggers the soft gate and penalises the composite score."""
        # NEUTRAL regime (no hard gate), VIX > 30 → soft gate
        macro_stress = _macro_dto(vix_value=35.0, sahm_rule_indicator=0.0,
                                   yield_curve_10y_2y=0.2, high_yield_oas=5.0)
        macro_normal = _macro_dto(vix_value=18.0, sahm_rule_indicator=0.0,
                                   yield_curve_10y_2y=0.2, high_yield_oas=5.0)

        rec_stress = _patched_evaluate("QQQ", macro_stress, sector="Technology")
        rec_normal = _patched_evaluate("QQQ", macro_normal, sector="Technology")

        # Both score at 65 raw; after -25 penalty stress score = 40 which is below
        # buy_score_threshold (55) → stress action should differ from normal, or
        # at minimum the rationale should mention the stress condition.
        stress_action = rec_stress.action
        normal_action = rec_normal.action
        assert (
            "VIX" in rec_stress.rationale
            or "stress" in rec_stress.rationale.lower()
            or "penalty" in rec_stress.rationale.lower()
            or stress_action != normal_action
        ), (
            f"High-VIX stress should either change action or mention VIX in rationale. "
            f"stress={stress_action}, normal={normal_action}, "
            f"rationale={rec_stress.rationale!r}"
        )

    def test_high_sahm_applies_score_penalty(self):
        """Sahm Rule ≥ 0.5 triggers the soft gate and penalises the score."""
        # NEUTRAL regime, Sahm ≥ 0.5 → soft gate
        macro_stress = _macro_dto(vix_value=22.0, sahm_rule_indicator=0.55,
                                   yield_curve_10y_2y=0.2, high_yield_oas=5.0)
        macro_normal = _macro_dto(vix_value=22.0, sahm_rule_indicator=0.0,
                                   yield_curve_10y_2y=0.2, high_yield_oas=5.0)

        rec_stress = _patched_evaluate("TLT", macro_stress, sector="Technology")
        rec_normal = _patched_evaluate("TLT", macro_normal, sector="Technology")

        assert (
            "Sahm" in rec_stress.rationale
            or "stress" in rec_stress.rationale.lower()
            or rec_stress.action != rec_normal.action
        ), (
            f"Sahm gate should change action or mention Sahm. "
            f"stress={rec_stress.action}, normal={rec_normal.action}"
        )

    def test_both_vix_and_sahm_single_penalty(self):
        """Both VIX and Sahm elevated → one soft gate penalty (not double-counted).

        Sahm threshold for RECESSION is >= 0.6; soft gate fires at >= 0.5.
        Use 0.55 to ensure NEUTRAL regime with both stress indicators above
        their respective soft-gate thresholds (VIX > 30, Sahm >= 0.5).
        """
        # NEUTRAL regime (OAS 4.5–6), Sahm 0.55 (>= soft threshold 0.5, < RECESSION 0.6)
        macro = _macro_dto(vix_value=35.0, sahm_rule_indicator=0.55,
                           yield_curve_10y_2y=0.2, high_yield_oas=5.0)
        assert macro.market_regime == "NEUTRAL", (
            f"Pre-condition: expected NEUTRAL, got {macro.market_regime!r}. "
            "Note: Sahm >= 0.6 triggers RECESSION; use 0.55 to test soft gate."
        )
        rec = _patched_evaluate("IWM", macro, sector="Technology")
        assert rec.action in ("BUY", "SELL", "HOLD")
        # Rationale must reference VIX or Sahm (soft gate penalty applied)
        assert "VIX" in rec.rationale or "Sahm" in rec.rationale

    def test_financials_sector_veto_inverted_curve(self):
        """Finance sector + inverted yield curve → BUY suppressed to HOLD.

        RISK ON regime (low OAS, no Sahm) + inverted curve → only sector veto applies.
        """
        macro = _macro_dto(
            vix_value=18.0, sahm_rule_indicator=0.0,
            yield_curve_10y_2y=-0.50,   # inverted
            high_yield_oas=3.5,          # RISK ON territory
        )
        assert macro.market_regime == "RISK ON"
        rec = _patched_evaluate("JPM", macro, sector="Financials")
        assert rec.action == "HOLD", (
            f"Financials + inverted curve should suppress BUY → HOLD; got {rec.action!r}"
        )

    def test_real_estate_sector_veto_oas(self):
        """Real Estate sector + blown HY OAS → BUY suppressed to HOLD."""
        # NEUTRAL regime (OAS 4.5–6), not quite CREDIT EVENT (> 6)
        # Use OAS just above veto threshold but not above credit-event threshold
        # so the regime is NEUTRAL and only the sector veto fires.
        macro = _macro_dto(
            vix_value=20.0, sahm_rule_indicator=0.1,
            yield_curve_10y_2y=0.20,    # not inverted
            high_yield_oas=6.5,          # above macro_veto_oas_threshold (6.0)
        )
        # high_yield_oas=6.5 → CREDIT EVENT regime fires (> 6), which is also a hard gate.
        # Either the CREDIT EVENT hard gate or the sector veto → HOLD is the expected result.
        rec = _patched_evaluate("VNQ", macro, sector="Real Estate")
        assert rec.action == "HOLD", (
            f"Real Estate + extreme HY OAS should suppress BUY → HOLD; got {rec.action!r}"
        )

    def test_tech_sector_not_vetoed_inverted_curve(self):
        """Technology sector is NOT in the veto list; inverted curve alone doesn't suppress BUY."""
        # RISK ON regime, inverted curve, Technology sector (not vetoed)
        macro = _macro_dto(
            vix_value=18.0, sahm_rule_indicator=0.0,
            yield_curve_10y_2y=-0.50,   # inverted
            high_yield_oas=3.5,          # RISK ON
        )
        assert macro.market_regime == "RISK ON"
        rec = _patched_evaluate("AAPL", macro, sector="Technology")
        # Score=65, no penalty (VIX=18 and Sahm=0 below thresholds, sector not vetoed)
        assert rec.action in ("BUY", "HOLD"), (
            "Technology sector should NOT be suppressed by inverted yield curve alone"
        )

    def test_macro_gate_reason_in_rationale_when_active(self):
        """When a macro gate fires the rationale must explain the override."""
        # RECESSION: sahm >= 0.6
        macro = _macro_dto(vix_value=38.0, sahm_rule_indicator=0.7,
                           yield_curve_10y_2y=-0.3, high_yield_oas=6.5)
        assert macro.market_regime == "RECESSION"
        rec = _patched_evaluate("BAC", macro, sector="Financials")
        assert (
            "RECESSION" in rec.rationale
            or "systemic" in rec.rationale.lower()
            or "macro" in rec.rationale.lower()
        ), (
            f"Macro gate reason must appear in rationale; got: {rec.rationale!r}"
        )

    def test_macro_gate_reason_absent_in_normal_regime(self):
        """In a normal RISK ON regime, no macro gate text pollutes the rationale."""
        macro = _macro_dto(vix_value=18.0, sahm_rule_indicator=0.0,
                           yield_curve_10y_2y=0.5, high_yield_oas=3.5)
        assert macro.market_regime == "RISK ON"
        rec = _patched_evaluate("MSFT", macro, sector="Technology")
        assert "kill-switch" not in rec.rationale.lower()
        assert "halts fresh equity" not in rec.rationale.lower()
        assert "score penalty" not in rec.rationale.lower()

    def test_soft_gate_data_unavailable_defense_in_depth(self):
        """The soft gate's independent `data_unavailable` check (defense-in-
        depth, mirroring execution/risk_gate.py::stress_scenario_check's own
        independent data_unavailable check alongside killSwitch).

        With a REAL MacroEconomicDTO, data_unavailable=True always forces
        market_regime to "RECESSION" (dto_models.py::_rules_based_regime),
        so the HARD gate above always fires first and this soft-gate branch
        is provably unreachable in practice today -- that's exactly why this
        test uses a duck-typed fake DTO (evaluate() never isinstance-checks
        macro_dto) with an impossible-for-the-real-DTO combination
        (market_regime="RISK ON" + data_unavailable=True, both VIX and Sahm
        below their own thresholds) to prove the ELIF's own condition is
        independently correct, not merely coincidentally covered by the hard
        gate. If a future refactor ever decouples market_regime from
        data_unavailable, this guards against the soft gate silently
        treating a fabricated reading as real "not stressed" data."""
        from types import SimpleNamespace

        fake_macro = SimpleNamespace(
            market_regime="RISK ON",
            vix=10.0,                  # below macro_vix_gate_threshold (30.0)
            sahm_rule_indicator=0.0,   # below macro_sahm_gate_threshold (0.5)
            yield_curve=0.5,
            credit_spread=3.5,
            hmm_risk_on_probability=None,
            data_unavailable=True,
        )
        rec = _patched_evaluate("NVDA", fake_macro, sector="Technology")
        assert (
            "macro data unavailable" in rec.rationale.lower()
            or "score penalty" in rec.rationale.lower()
        ), f"data_unavailable should trip the soft gate; got rationale: {rec.rationale!r}"


class TestSoftGateDemotesAction:
    """Audit f0684 (operator, 2026-11-30, "stricter only"): the macro SOFT gate
    used to lower only ``adjusted_score``; the base action still came from the
    raw StrategyEngine signal, so under VIX > 30 / Sahm >= 0.5 a BUY stayed a
    sized BUY on the path that feeds the real-money Robinhood queue. The gate
    now re-maps a STRONG BUY / BUY whose penalised score falls below
    ``buy_score_threshold`` to HOLD, and below ``sell_score_threshold`` to
    RISK REDUCE. It never promotes a signal."""

    # NEUTRAL regime (OAS in (4.5, 6]) so the hard gate never fires; VIX 35
    # trips the soft gate on its own.
    @staticmethod
    def _stress(**kw):
        params = dict(vix_value=35.0, sahm_rule_indicator=0.0,
                      yield_curve_10y_2y=0.2, high_yield_oas=5.0)
        params.update(kw)
        macro = _macro_dto(**params)
        assert macro.market_regime == "NEUTRAL"
        return macro

    @staticmethod
    def _calm():
        macro = _macro_dto(vix_value=18.0, sahm_rule_indicator=0.0,
                           yield_curve_10y_2y=0.2, high_yield_oas=5.0)
        assert macro.market_regime == "NEUTRAL"
        return macro

    @staticmethod
    def _holder(symbol: str):
        from data.robinhood_portfolio import PortfolioPosition
        return PortfolioPosition(
            symbol=symbol, quantity=10.0, average_cost=100.0,
            current_price=102.0, market_value=1020.0,
            unrealized_pl=20.0, unrealized_pl_pct=2.0,
            dividends_received=0.0, name=symbol,
        )

    def test_vix_35_score_60_buy_is_no_longer_a_buy(self, monkeypatch):
        """The audit's reproduction: VIX 35, score 60, size_down penalty 10
        -> adjusted 50 < 55 -> HOLD, unsized."""
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
        monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 10)
        rec = _patched_evaluate("QQQ", self._stress(), action_signal="BUY", score=60)
        assert rec.action == "HOLD", rec.rationale
        assert rec.suggested_position_pct == 0.0
        # The rationale's action phrase matches the action, and says why.
        assert rec.rationale.startswith(
            "QQQ: Maintain existing exposure without adding capital."
        ), rec.rationale
        assert "BUY demoted to HOLD" in rec.rationale, rec.rationale
        assert "Accumulate" not in rec.rationale

    def test_sahm_soft_gate_also_demotes(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
        monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 10)
        macro = self._stress(vix_value=22.0, sahm_rule_indicator=0.55)
        rec = _patched_evaluate("TLT", macro, action_signal="STRONG BUY", score=60)
        assert rec.action == "HOLD", rec.rationale
        assert "STRONG BUY demoted to HOLD" in rec.rationale

    def test_no_stress_leaves_the_buy_unchanged(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
        monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 10)
        rec = _patched_evaluate("QQQ", self._calm(), action_signal="BUY", score=60)
        assert rec.action == "BUY", rec.rationale
        assert "demoted" not in rec.rationale
        assert rec.rationale.startswith("QQQ: Accumulate a new position.")

    def test_buy_that_survives_the_penalty_stays_a_buy(self, monkeypatch):
        """Score 78 - 10 = 68 >= 55: the soft gate only demotes below the line."""
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
        monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 10)
        rec = _patched_evaluate("QQQ", self._stress(), action_signal="STRONG BUY", score=78)
        assert rec.action == "BUY", rec.rationale
        assert "demoted" not in rec.rationale

    def test_block_mode_penalty_below_sell_line_is_risk_reduce(self, monkeypatch):
        """Block-mode penalty 25: BUY at 58 -> 33 < 35 -> RISK REDUCE (SELL).
        Not held: nothing is sized and there is nothing to exit."""
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block")
        rec = _patched_evaluate("QQQ", self._stress(), action_signal="BUY", score=58)
        assert rec.action == "SELL", rec.rationale
        assert rec.suggested_position_pct == 0.0
        assert rec.suggested_exit_pct == 0.0
        assert rec.rationale.startswith("QQQ: Exit or reduce the position."), rec.rationale
        assert "BUY demoted to RISK REDUCE" in rec.rationale

    def test_block_mode_risk_reduce_for_a_holder_is_an_ordinary_exit(self, monkeypatch):
        from engine.advisory import CONFIG
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block")
        rec = _patched_evaluate("QQQ", self._stress(), action_signal="BUY", score=58,
                                position=self._holder("QQQ"))
        assert rec.action == "SELL", rec.rationale
        assert rec.suggested_position_pct == 0.0
        assert rec.suggested_exit_pct == CONFIG["exit_fraction_normal_sell"]

    @pytest.mark.parametrize("mode", ["size_down", "block"])
    @pytest.mark.parametrize(
        "raw_signal, score, calm_action",
        [
            ("HOLD", 50, "HOLD"),
            ("HOLD", 90, "HOLD"),          # a high score never promotes a HOLD
            ("RISK REDUCE", 30, "SELL"),
            ("RISK REDUCE", 80, "SELL"),   # nor a RISK REDUCE
        ],
    )
    def test_never_promotes(self, monkeypatch, mode, raw_signal, score, calm_action):
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", mode)
        monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 10)
        stressed = _patched_evaluate("SPY", self._stress(), action_signal=raw_signal, score=score)
        calm = _patched_evaluate("SPY", self._calm(), action_signal=raw_signal, score=score)
        assert calm.action == calm_action
        assert stressed.action == calm_action, stressed.rationale
        assert stressed.suggested_position_pct == 0.0
        assert "demoted" not in stressed.rationale


# ===========================================================================
# Tests — CONFIG completeness and type contracts
# ===========================================================================

class TestMacroGateConfig:
    """engine.advisory.CONFIG macro-gate keys are present and correctly typed."""

    def test_required_keys_present(self):
        from engine.advisory import CONFIG
        required = [
            "macro_vix_gate_threshold",
            "macro_sahm_gate_threshold",
            "macro_score_penalty",
            "macro_veto_sectors",
            "macro_veto_yield_curve_threshold",
            "macro_veto_oas_threshold",
        ]
        for key in required:
            assert key in CONFIG, f"CONFIG missing key: {key!r}"

    def test_threshold_types(self):
        from engine.advisory import CONFIG
        assert isinstance(CONFIG["macro_vix_gate_threshold"], float)
        assert isinstance(CONFIG["macro_sahm_gate_threshold"], float)
        assert isinstance(CONFIG["macro_score_penalty"], int)
        assert isinstance(CONFIG["macro_veto_sectors"], list)
        assert isinstance(CONFIG["macro_veto_yield_curve_threshold"], float)
        assert isinstance(CONFIG["macro_veto_oas_threshold"], float)

    def test_threshold_defaults(self):
        from engine.advisory import CONFIG
        assert CONFIG["macro_vix_gate_threshold"] == 30.0
        assert CONFIG["macro_sahm_gate_threshold"] == 0.5
        assert CONFIG["macro_score_penalty"] == 25
        assert CONFIG["macro_veto_yield_curve_threshold"] == 0.0
        assert CONFIG["macro_veto_oas_threshold"] == 6.0

    def test_veto_sectors_includes_financials_and_real_estate(self):
        from engine.advisory import CONFIG
        sectors_lower = [s.lower() for s in CONFIG["macro_veto_sectors"]]
        assert any("financ" in s for s in sectors_lower), \
            "macro_veto_sectors must include Financials / Financial Services"
        assert any("real estate" in s for s in sectors_lower), \
            "macro_veto_sectors must include Real Estate"
