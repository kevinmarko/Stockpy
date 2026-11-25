"""Bear-regime "size down, don't block" (operator, 2026-11-23).

Plan: .claude/bear_regime_size_down_implementation_plan.md. One setting,
``HMM_REGIME_GATE_MODE`` ("size_down" default | "block"), decides what a high
HMM risk-off reading does to a NEW long entry:

* sizing floor   -- signals/regime_multiplier.py::bear_sizing_multiplier
* risk gate      -- execution/risk_gate.py::PreTradeRiskGate.hmm_regime_check
* StrategyEngine -- strategy_engine.py::_kill_switch_forces_hold (honors
                    MACRO_REGIME_GATE_ENABLED; data_unavailable / RECESSION /
                    CREDIT EVENT still force HOLD)
* advisory       -- engine/advisory.py::_macro_score_penalty / _bear_regime_size_factor
* agentic        -- execution/agentic_preflight.py::regime_level_reasons
* go-live        -- scripts/preflight_check.py::check_bear_regime_size_down_disclosed

Every test that asserts size_down behavior also has a "block" twin proving the
old behavior is still one setting away.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from dto_models import MacroEconomicDTO
from settings import settings


@pytest.fixture
def size_down(monkeypatch):
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
    monkeypatch.setattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25)
    monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.80)
    monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 10)


@pytest.fixture
def block(monkeypatch):
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block")
    monkeypatch.setattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25)
    monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.80)
    monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 10)


# ===========================================================================
# Defaults: the feature ships on (default-value policy, operator 2026-11-21)
# ===========================================================================
class TestDefaults:
    def test_field_defaults(self):
        fields = type(settings).model_fields
        assert fields["HMM_REGIME_GATE_MODE"].default == "size_down"
        assert fields["HMM_BEAR_MIN_SIZE_MULTIPLIER"].default == 0.25
        assert fields["ADVISORY_MACRO_SCORE_PENALTY"].default == 10

    def test_mode_is_a_dangerous_key_and_gui_writable(self):
        from settings_keysets import DANGEROUS_KEYS
        from shared.env_io import ALLOWED_KEYS
        assert "HMM_REGIME_GATE_MODE" in DANGEROUS_KEYS
        for key in ("HMM_REGIME_GATE_MODE", "HMM_BEAR_MIN_SIZE_MULTIPLIER",
                    "ADVISORY_MACRO_SCORE_PENALTY"):
            assert key in ALLOWED_KEYS

    def test_invalid_values_rejected(self):
        validator = type(settings).__pydantic_validator__
        for field, bad in (("HMM_REGIME_GATE_MODE", "loose"),
                           ("HMM_BEAR_MIN_SIZE_MULTIPLIER", 1.5),
                           ("HMM_BEAR_MIN_SIZE_MULTIPLIER", -0.1),
                           ("ADVISORY_MACRO_SCORE_PENALTY", -1)):
            with pytest.raises(Exception):
                validator.validate_assignment(settings.model_copy(), field, bad)


# ===========================================================================
# 1. The one sizing formula
# ===========================================================================
class TestBearSizingMultiplier:
    def test_floor_applies_in_size_down(self, size_down):
        from signals.regime_multiplier import bear_sizing_multiplier
        assert bear_sizing_multiplier(0.0145) == pytest.approx(0.25)
        assert bear_sizing_multiplier(0.0) == pytest.approx(0.25)

    def test_value_above_floor_unchanged(self, size_down):
        from signals.regime_multiplier import bear_sizing_multiplier
        assert bear_sizing_multiplier(0.6) == pytest.approx(0.6)
        assert bear_sizing_multiplier(1.0) == pytest.approx(1.0)

    def test_block_mode_keeps_raw_probability(self, block):
        from signals.regime_multiplier import bear_sizing_multiplier
        assert bear_sizing_multiplier(0.0145) == pytest.approx(0.0145)

    @pytest.mark.parametrize("p", [None, float("nan"), float("inf"), "x"])
    def test_missing_stays_nan_in_both_modes(self, p, monkeypatch):
        from signals.regime_multiplier import bear_sizing_multiplier
        for mode in ("size_down", "block"):
            monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", mode)
            assert math.isnan(bear_sizing_multiplier(p))

    def test_custom_floor_and_explicit_cfg(self):
        from signals.regime_multiplier import bear_sizing_multiplier
        cfg = SimpleNamespace(HMM_REGIME_GATE_MODE="size_down", HMM_BEAR_MIN_SIZE_MULTIPLIER=0.4)
        assert bear_sizing_multiplier(0.1, cfg) == pytest.approx(0.4)
        cfg_nan = SimpleNamespace(HMM_REGIME_GATE_MODE="size_down", HMM_BEAR_MIN_SIZE_MULTIPLIER=float("nan"))
        assert bear_sizing_multiplier(0.1, cfg_nan) == pytest.approx(0.1)  # bad floor -> no floor

    def test_signal_carries_floor_and_says_so(self, size_down):
        from signals.regime_multiplier import RegimeMultiplierSignal
        from tests.test_regime_multiplier import _make_context
        import pandas as pd
        out = RegimeMultiplierSignal().compute(pd.Series({"Symbol": "X"}),
                                               _make_context(hmm_risk_on_probability=0.0145))
        assert out.score == 0.0
        assert out.confidence == pytest.approx(0.25)
        assert "size-down floor" in out.explanation


# ===========================================================================
# 2. Risk gate
# ===========================================================================
def _gate_ctx(p):
    from execution.broker_base import AccountSnapshot
    from execution.risk_gate import RiskContext
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.4, high_yield_oas=5.0, inflation_rate=2.0,
                             nominal_10y=4.0, vix_value=35.0, hmm_risk_on_probability=p)
    return RiskContext(
        macro=macro, open_positions=[],
        account=AccountSnapshot(equity=100_000.0, cash=100_000.0, buying_power=100_000.0),
        is_premium_sell_strategy=False, current_prices={"AAPL": 100.0},
    )


def _order(side):
    from execution.broker_base import OrderIntent, OrderSide, OrderType
    return OrderIntent(strategy_id="main_pipeline", symbol="AAPL",
                       side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                       qty=1.0, order_type=OrderType.MARKET)


class TestRiskGate:
    def test_size_down_passes_with_reason(self, size_down):
        from execution.risk_gate import PreTradeRiskGate
        r = PreTradeRiskGate().hmm_regime_check(_order("buy"), _gate_ctx(0.0145))
        assert r.passed
        assert r.reason.startswith("size-down mode: HMM risk-off=0.986 > 0.80")
        assert "floor 0.25" in r.reason

    def test_block_mode_blocks(self, block):
        from execution.risk_gate import PreTradeRiskGate
        r = PreTradeRiskGate().hmm_regime_check(_order("buy"), _gate_ctx(0.0145))
        assert not r.passed
        assert "block threshold" in r.reason

    def test_below_threshold_passes_normally_in_both(self, monkeypatch):
        from execution.risk_gate import PreTradeRiskGate
        for mode in ("size_down", "block"):
            monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", mode)
            r = PreTradeRiskGate().hmm_regime_check(_order("buy"), _gate_ctx(0.9))
            assert r.passed and "size-down" not in r.reason

    def test_unavailable_unchanged(self, size_down):
        from execution.risk_gate import PreTradeRiskGate
        r = PreTradeRiskGate().hmm_regime_check(_order("buy"), _gate_ctx(None))
        assert r.passed and "unavailable" in r.reason

    def test_digest_still_parses_block_reason(self, block):
        """The gate digest parses the BLOCK wording; size_down passes are not parsed."""
        from execution.risk_gate import PreTradeRiskGate
        from execution import gate_digest
        r = PreTradeRiskGate().hmm_regime_check(_order("buy"), _gate_ctx(0.0145))
        parsed = gate_digest.parse_reason(f"hmm_regime: {r.reason}")
        assert parsed.check == "hmm_regime" and parsed.parsed


# ===========================================================================
# 3. StrategyEngine kill-switch override honors MACRO_REGIME_GATE_ENABLED
# ===========================================================================
def _se_run(macro):
    from tests.test_strategy_engine import _bar, _engine, _fund
    return _engine().evaluate_security(
        bar=_bar(), fundamentals=_fund(), macro=macro,
        forecast_price=168.00, trend_strength=72.0, atr=2.50, garch_vol=0.20,
    )


def _riskon(vix, **kw):
    return MacroEconomicDTO(yield_curve_10y_2y=0.45, high_yield_oas=2.50, inflation_rate=2.10,
                            nominal_10y=4.0, vix_value=vix, **kw)


class TestStrategyEngineKillSwitch:
    def test_flag_off_vix_only_keeps_buy(self, monkeypatch):
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False)
        macro = _riskon(35.0)
        assert macro.killSwitch is True
        out = _se_run(macro)
        assert out["Action Signal"] in {"BUY", "STRONG BUY"}

    def test_flag_on_still_forces_hold(self, monkeypatch):
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True)
        out = _se_run(_riskon(35.0))
        assert out["Action Signal"] == "HOLD"
        assert "Systemic Risk Overlay" in out["Advice"]

    def test_flag_off_data_unavailable_forces_hold(self, monkeypatch):
        from strategy_engine import _kill_switch_forces_hold
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False)
        assert _kill_switch_forces_hold(SimpleNamespace(data_unavailable=True, market_regime="RISK ON"))

    @pytest.mark.parametrize("regime", ["RECESSION", "CREDIT EVENT"])
    def test_flag_off_crisis_regime_forces_hold(self, regime, monkeypatch):
        from strategy_engine import _kill_switch_forces_hold
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False)
        assert _kill_switch_forces_hold(SimpleNamespace(data_unavailable=False, market_regime=regime))

    def test_flag_off_credit_event_end_to_end(self, monkeypatch):
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False)
        macro = MacroEconomicDTO(yield_curve_10y_2y=0.45, high_yield_oas=6.5, inflation_rate=2.1,
                                 nominal_10y=4.0, vix_value=35.0)
        assert macro.market_regime == "CREDIT EVENT" and macro.killSwitch
        assert _se_run(macro)["Action Signal"] != "BUY"
        assert _se_run(macro)["Action Signal"] != "STRONG BUY"

    def test_unreadable_regime_fails_closed(self, monkeypatch):
        from strategy_engine import _kill_switch_forces_hold
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False)

        class _Boom:
            data_unavailable = False

            @property
            def market_regime(self):
                raise RuntimeError("boom")
        assert _kill_switch_forces_hold(_Boom())

    def test_bear_buy_sized_at_floor(self, size_down, monkeypatch):
        """End to end: flag off, VIX 35, HMM risk-on 0.0145 -> BUY at x0.25."""
        from tests.test_strategy_engine import _bar, _engine_warm_vol_target, _fund
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False)
        out = _engine_warm_vol_target().evaluate_security(
            bar=_bar(), fundamentals=_fund(), macro=_riskon(35.0, hmm_risk_on_probability=0.0145),
            forecast_price=168.00, trend_strength=72.0, atr=2.50, garch_vol=0.20,
        )
        assert out["Action Signal"] in {"BUY", "STRONG BUY"}
        assert out["Regime_Multiplier"] == pytest.approx(0.25)
        assert out["Kelly_Target_Post_Regime"] > 0.0


# ===========================================================================
# 4. Advisory
# ===========================================================================
class TestAdvisory:
    def test_penalty_reads_setting_in_size_down(self, size_down, monkeypatch):
        from engine.advisory import _macro_score_penalty
        assert _macro_score_penalty() == 10
        monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 17)
        assert _macro_score_penalty() == 17

    def test_block_mode_penalty_is_25(self, block, monkeypatch):
        from engine.advisory import CONFIG, _macro_score_penalty
        monkeypatch.setattr(settings, "ADVISORY_MACRO_SCORE_PENALTY", 3)
        assert CONFIG["macro_score_penalty"] == 25
        assert _macro_score_penalty() == 25

    def test_bear_factor(self, size_down):
        from engine.advisory import _bear_regime_size_factor
        f, note = _bear_regime_size_factor(SimpleNamespace(hmm_risk_on_probability=0.0145))
        assert f == pytest.approx(0.25)
        assert "sized down to x0.25" in note

    @pytest.mark.parametrize("p", [0.5, None, float("nan")])
    def test_non_bear_or_missing_factor_is_one(self, size_down, p):
        from engine.advisory import _bear_regime_size_factor
        assert _bear_regime_size_factor(SimpleNamespace(hmm_risk_on_probability=p)) == (1.0, None)

    def test_block_mode_factor_is_one(self, block):
        from engine.advisory import _bear_regime_size_factor
        assert _bear_regime_size_factor(SimpleNamespace(hmm_risk_on_probability=0.0145)) == (1.0, None)

    def _advise(self, hmm, vix=18.0):
        from tests.test_advisory_pause_gate import _patched_evaluate
        macro = MacroEconomicDTO(yield_curve_10y_2y=0.2, high_yield_oas=5.0, inflation_rate=3.0,
                                 nominal_10y=4.5, vix_value=vix, sahm_rule_indicator=0.0,
                                 hmm_risk_on_probability=hmm)
        assert macro.market_regime == "NEUTRAL"
        return _patched_evaluate("QQQ", macro, sector="Technology")

    def test_bear_buy_sized_down_end_to_end(self, size_down):
        normal = self._advise(0.9)
        bear = self._advise(0.0145)
        assert normal.action == "BUY" and bear.action == "BUY"
        assert normal.suggested_position_pct > 0
        # Since 2026-11-25 the live queue composes the size with the same regime
        # multiplier as the paper pipeline (size_position): normal x0.9, bear
        # x0.25 (the floor), applied ONCE -- not 0.25 on top of the multiplier.
        assert normal.suggested_position_pct == pytest.approx(0.03 * 0.9, rel=1e-4)
        assert bear.suggested_position_pct == pytest.approx(0.03 * 0.25, rel=1e-4)
        assert "sized down" in bear.rationale

    def test_block_mode_bear_buy_sized_by_raw_probability(self, block):
        # Block mode has no floor: the multiplier is the raw HMM probability, as
        # on the paper path (the hmm_regime gate blocks such BUYs downstream).
        normal = self._advise(0.9)
        bear = self._advise(0.0145)
        assert normal.suggested_position_pct == pytest.approx(0.03 * 0.9, rel=1e-4)
        assert bear.suggested_position_pct == pytest.approx(0.03 * 0.0145, rel=1e-4)

    def test_soft_gate_rationale_uses_live_penalty(self, size_down):
        rec = self._advise(0.9, vix=35.0)
        assert "-10pt score penalty" in rec.rationale
        assert "-25pt" not in rec.rationale

    def test_hard_gate_unchanged(self, size_down):
        from tests.test_advisory_pause_gate import _macro_dto, _patched_evaluate
        macro = _macro_dto(vix_value=20.0, sahm_rule_indicator=0.7,
                           yield_curve_10y_2y=-0.5, high_yield_oas=7.0)
        assert macro.market_regime == "RECESSION"
        assert _patched_evaluate("QQQ", macro).action != "BUY"


# ===========================================================================
# 5. Agentic preflight
# ===========================================================================
def _rn(p, data_as_of="2026-11-20"):
    from execution.agentic_preflight import RegimeNow
    return RegimeNow(hmm_risk_on_probability=p, market_regime="NEUTRAL", as_of="2026-11-23T15:00:00Z",
                     source="test", error=None, data_as_of=data_as_of)


class TestPreflight:
    def _now(self):
        from datetime import datetime, timezone
        return datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)

    def test_size_down_no_risk_off_veto(self, size_down):
        from execution import agentic_preflight as ap
        assert ap.regime_level_reasons(_rn(0.0145), 0.80, now=self._now()) == []

    def test_block_mode_still_vetoes(self, block):
        from execution import agentic_preflight as ap
        assert ap.regime_level_reasons(_rn(0.0145), 0.80, now=self._now()) == [ap.REGIME_RISK_OFF]

    def test_explicit_argument_overrides_settings(self, size_down):
        from execution import agentic_preflight as ap
        assert ap.regime_level_reasons(_rn(0.0145), 0.80, now=self._now(), size_down=False) == [ap.REGIME_RISK_OFF]

    def test_fail_closed_reasons_still_apply(self, size_down):
        from execution import agentic_preflight as ap
        assert ap.regime_level_reasons(_rn(None), 0.80, now=self._now()) == [ap.REGIME_UNAVAILABLE]
        assert ap.regime_level_reasons(_rn(0.0145, "2026-10-01"), 0.80, now=self._now()) == [ap.REGIME_DATA_STALE]
        assert ap.regime_level_reasons(_rn(0.0145, None), 0.80, now=self._now()) == [ap.REGIME_DATA_AGE_UNKNOWN]

    def test_flip_still_vetoes(self, size_down):
        from execution import agentic_preflight as ap
        reasons = ap.regime_veto_reasons({"regime": "RISK ON"}, _rn(0.0145), block_threshold=0.80,
                                         flip_threshold=0.3, now=self._now())
        assert reasons == [ap.REGIME_FLIPPED_RISK_OFF]

    def test_unreadable_mode_fails_to_block(self, monkeypatch):
        from execution import agentic_preflight as ap

        class _Broken:
            def __getattr__(self, name):
                raise RuntimeError("settings unreadable")
        monkeypatch.setattr("settings.settings", _Broken())
        assert ap.regime_size_down_mode() is False

    def test_full_run_passes_bear_buy_and_records_mode(self, size_down):
        from tests.test_agentic_preflight import intent, queue, run
        from tests.test_agentic_preflight_regime_check import BAR
        from execution.agentic_preflight import RegimeNow
        rn = RegimeNow(hmm_risk_on_probability=0.0145, market_regime="NEUTRAL",
                       as_of="t", source="test", error=None, data_as_of=BAR)
        r = run(queue(intent("AAPL", ctx={"regime": "NEUTRAL"})), regime_now=rn,
                hmm_risk_off_block_threshold=0.80, hmm_flip_threshold=0.3)
        v = r.verdicts[0]
        assert "regime_risk_off" not in v.reasons
        assert r.limits["hmm_regime_gate_mode"] == "size_down"


# ===========================================================================
# 6. Paper probe inherits the floor through the row's Regime_Multiplier
# ===========================================================================
class TestPaperProbe:
    def test_probe_scaled_by_floored_multiplier(self, size_down):
        from main_orchestrator import _probe_weight_for_row
        from signals.regime_multiplier import bear_sizing_multiplier
        row = {"Symbol": "XYZ", "Regime_Multiplier": bear_sizing_multiplier(0.015),
               "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.3}
        weight, reason = _probe_weight_for_row(row, 0.02)
        assert reason is None, reason
        assert weight == pytest.approx(0.02 * 0.25)


# ===========================================================================
# 7. Go-live disclosure
# ===========================================================================
class TestPreflightCheckDisclosure:
    def test_warns_when_live_and_size_down(self, size_down, monkeypatch):
        import scripts.preflight_check as pc
        monkeypatch.setattr(pc, "_robinhood_mode", lambda: "live")
        r = pc.check_bear_regime_size_down_disclosed()
        assert r.passed and r.warning and "size_down" in r.reason

    def test_quiet_in_review(self, size_down, monkeypatch):
        import scripts.preflight_check as pc
        monkeypatch.setattr(pc, "_robinhood_mode", lambda: "review")
        r = pc.check_bear_regime_size_down_disclosed()
        assert r.passed and not r.warning

    def test_quiet_in_block_mode_live(self, block, monkeypatch):
        import scripts.preflight_check as pc
        monkeypatch.setattr(pc, "_robinhood_mode", lambda: "live")
        r = pc.check_bear_regime_size_down_disclosed()
        assert r.passed and not r.warning

    def test_registered(self):
        import scripts.preflight_check as pc
        assert pc.check_bear_regime_size_down_disclosed in pc.ALL_CHECKS
