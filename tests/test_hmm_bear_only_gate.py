"""
tests/test_hmm_bear_only_gate.py
================================
HMM_GATE_BEAR_STATE_ONLY: the risk gate's hmm_regime check can measure
risk-off as P(bear) only instead of 1 - P(bull).

Why it exists: with 3 states (bull / sideways / bear, ranked by variance),
1 - P(bull) = P(sideways) + P(bear). A confident "sideways" reading -- a
calm market that is simply not the calmest state -- therefore read as
~100% risk-off and blocked every BUY, the same as a real "bear" reading.

Coverage
--------
* predict_proba() returns risk_off_probability = mass on "bear" only
  (3 and 4 states), and 1 - risk_on for a 2-state model (no "bear" label).
* Setting OFF (default): unchanged -- a sideways-heavy reading still blocks.
* Setting ON: a sideways-heavy reading passes; a bear-heavy reading blocks;
  a missing bear-only value falls back to 1 - P(bull).
* The gate reads settings.HMM_GATE_BEAR_STATE_ONLY when no kwarg is given,
  and the shipped default is False.
* MacroEconomicDTO carries hmm_risk_off_probability (None when not given).
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from dto_models import MacroEconomicDTO
from execution.broker_base import OrderIntent, OrderSide, OrderType
from execution.risk_gate import PreTradeRiskGate, RiskContext
from regime.hmm_regime import HMMRegimeDetector
from settings import Settings


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _buy() -> OrderIntent:
    return OrderIntent(
        strategy_id="test",
        symbol="AAPL",
        side=OrderSide.BUY,
        qty=1.0,
        order_type=OrderType.MARKET,
    )


def _sell() -> OrderIntent:
    return OrderIntent(
        strategy_id="test",
        symbol="AAPL",
        side=OrderSide.SELL,
        qty=1.0,
        order_type=OrderType.MARKET,
    )


def _dto(risk_on: float | None, risk_off: float | None) -> MacroEconomicDTO:
    """A real DTO with calm macro inputs, so only the HMM fields matter."""
    return MacroEconomicDTO(
        yield_curve_10y_2y=0.5,
        high_yield_oas=3.0,
        inflation_rate=2.0,
        vix_value=15.0,
        sahm_rule_indicator=0.0,
        hmm_risk_on_probability=risk_on,
        hmm_regime_state="sideways",
        hmm_risk_off_probability=risk_off,
    )


def _detector_with_fixed_posteriors(last_row: list[float], labels: dict[int, str]) -> HMMRegimeDetector:
    """A detector whose model returns fixed posteriors, so predict_proba's
    risk-on / risk-off arithmetic can be checked without fitting."""
    n = len(last_row)
    det = HMMRegimeDetector(n_states=n, retrain_freq_days=10_000, random_state=0)
    fake_model = MagicMock()
    fake_model.predict_proba.return_value = np.array([last_row, last_row])
    det.model = fake_model
    det.feature_means_ = np.zeros(4)
    det.feature_stds_ = np.ones(4)
    det.state_labels = dict(labels)
    return det


def _features() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "spy_return": [0.001, 0.002],
            "realized_vol_20d": [0.10, 0.11],
            "vix_level": [15.0, 16.0],
            "yield_curve_spread": [0.5, 0.5],
        }
    )


# ---------------------------------------------------------------------------
# predict_proba: risk_off_probability
# ---------------------------------------------------------------------------

class TestPredictProbaRiskOff:
    def test_three_states_risk_off_is_bear_mass_only(self):
        # state 0 = bull, 1 = sideways, 2 = bear
        det = _detector_with_fixed_posteriors(
            [0.05, 0.92, 0.03], {0: "bull", 1: "sideways", 2: "bear"}
        )
        out = det.predict_proba(_features())
        assert out["risk_on_probability"] == pytest.approx(0.05)
        assert out["risk_off_probability"] == pytest.approx(0.03)
        assert out["regime_state_label"] == "sideways"
        # The old measure would have called this 95% risk-off.
        assert 1.0 - out["risk_on_probability"] == pytest.approx(0.95)

    def test_labels_need_not_match_state_index_order(self):
        det = _detector_with_fixed_posteriors(
            [0.70, 0.10, 0.20], {0: "bear", 1: "bull", 2: "sideways"}
        )
        out = det.predict_proba(_features())
        assert out["risk_on_probability"] == pytest.approx(0.10)
        assert out["risk_off_probability"] == pytest.approx(0.70)
        assert out["regime_state_label"] == "bear"

    def test_two_states_falls_back_to_one_minus_bull(self):
        det = _detector_with_fixed_posteriors([0.25, 0.75], {0: "bull", 1: "sideways"})
        out = det.predict_proba(_features())
        assert out["risk_on_probability"] == pytest.approx(0.25)
        assert out["risk_off_probability"] == pytest.approx(0.75)

    def test_four_states_counts_only_bear(self):
        det = _detector_with_fixed_posteriors(
            [0.10, 0.40, 0.30, 0.20],
            {0: "bull", 1: "state_1", 2: "state_2", 3: "bear"},
        )
        out = det.predict_proba(_features())
        assert out["risk_on_probability"] == pytest.approx(0.10)
        assert out["risk_off_probability"] == pytest.approx(0.20)

    def test_risk_off_is_a_probability(self):
        det = _detector_with_fixed_posteriors(
            [0.0, 0.0, 1.0], {0: "bull", 1: "sideways", 2: "bear"}
        )
        out = det.predict_proba(_features())
        assert 0.0 <= out["risk_off_probability"] <= 1.0


# ---------------------------------------------------------------------------
# MacroEconomicDTO
# ---------------------------------------------------------------------------

class TestMacroDtoField:
    def test_defaults_to_none(self):
        dto = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.0, inflation_rate=2.0)
        assert dto.hmm_risk_off_probability is None

    def test_carries_value(self):
        assert _dto(0.05, 0.03).hmm_risk_off_probability == pytest.approx(0.03)


# ---------------------------------------------------------------------------
# Risk gate: setting OFF (default) keeps today's behavior
# ---------------------------------------------------------------------------

class TestGateSettingOff:
    def test_sideways_heavy_reading_still_blocks(self):
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80, hmm_gate_bear_state_only=False)
        result = gate.hmm_regime_check(_buy(), RiskContext(macro=_dto(0.05, 0.03)))
        assert not result.passed
        assert "risk-off=0.950" in result.reason
        assert "[" not in result.reason  # reason text unchanged when off

    def test_default_reads_setting_which_ships_false(self):
        assert Settings.model_fields["HMM_GATE_BEAR_STATE_ONLY"].default is False
        with patch("settings.settings.HMM_GATE_BEAR_STATE_ONLY", False):
            gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80)
        assert gate.hmm_gate_bear_state_only is False
        assert not gate.hmm_regime_check(_buy(), RiskContext(macro=_dto(0.05, 0.03))).passed


# ---------------------------------------------------------------------------
# Risk gate: setting ON
# ---------------------------------------------------------------------------

class TestGateSettingOn:
    def test_sideways_heavy_reading_passes(self):
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80, hmm_gate_bear_state_only=True)
        result = gate.hmm_regime_check(_buy(), RiskContext(macro=_dto(0.05, 0.03)))
        assert result.passed
        assert "risk-off=0.030" in result.reason
        assert "P(bear)" in result.reason

    def test_bear_heavy_reading_blocks(self):
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80, hmm_gate_bear_state_only=True)
        result = gate.hmm_regime_check(_buy(), RiskContext(macro=_dto(0.02, 0.90)))
        assert not result.passed
        assert "risk-off=0.900" in result.reason

    def test_missing_bear_only_value_falls_back_to_one_minus_bull(self):
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80, hmm_gate_bear_state_only=True)
        result = gate.hmm_regime_check(_buy(), RiskContext(macro=_dto(0.05, None)))
        assert not result.passed
        assert "risk-off=0.950" in result.reason
        assert "unavailable" in result.reason

    def test_spec_mock_macro_without_field_falls_back(self):
        # A MagicMock(spec=MacroEconomicDTO) does not auto-create instance
        # attributes, so the bear-only value reads as missing, not as 1.0.
        m = MagicMock(spec=MacroEconomicDTO)
        m.hmm_risk_on_probability = 0.05
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80, hmm_gate_bear_state_only=True)
        assert not gate.hmm_regime_check(_buy(), RiskContext(macro=m)).passed

    def test_reads_setting_when_no_kwarg(self):
        with patch("settings.settings.HMM_GATE_BEAR_STATE_ONLY", True):
            gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80)
        assert gate.hmm_gate_bear_state_only is True
        assert gate.hmm_regime_check(_buy(), RiskContext(macro=_dto(0.05, 0.03))).passed

    def test_sell_still_skipped(self):
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.10, hmm_gate_bear_state_only=True)
        assert gate.hmm_regime_check(_sell(), RiskContext(macro=_dto(0.0, 1.0))).passed

    def test_no_hmm_probability_still_conservative_pass(self):
        gate = PreTradeRiskGate(hmm_gate_bear_state_only=True)
        assert gate.hmm_regime_check(_buy(), RiskContext(macro=_dto(None, None))).passed
