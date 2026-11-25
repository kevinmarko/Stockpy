"""Live-queue BUY sizing parity with the paper pipeline (2026-11-25).

``engine/advisory.py::evaluate`` sizes the Robinhood queue's BUYs. Since
2026-11-25 (operator sign-off,
docs/known_issues/advisory_invented_macro_defaults_2026_11.md item 4) it
composes the pre-regime weight through ``sizing.position_sizer.size_position``
with the SAME regime multiplier and meta-label composite StrategyEngine
reports. Before, the real-money path skipped both, so at HMM risk-on 0.5 the
paper pipeline sized x0.5 and the queue x1.0.

Pinned here:
* the factor applied is exactly ``Regime_Multiplier x Meta_Label_Composite``
  from ``strategy_out`` (wiring, not a re-derivation);
* p=1.0 leaves the size, p=0.5 halves it, a bear reading takes the 0.25 floor
  ONCE (no 0.25 x 0.25 double count with the old bear factor);
* a meta-label composite of 0.5 halves the size, 0.0 zeroes it;
* an unmeasured HMM sizes at 0 with an honest rationale (fail closed);
* the advisory 5% single-name cap stays the final ceiling.

The cold-start ramp is pinned in tests/test_advisory_sizing_guardrail.py; the
queue dropping a 0-sized BUY in tests/test_queue_builder.py::
test_zero_notional_buy_dropped.
"""
from __future__ import annotations

import pytest

from dto_models import MacroEconomicDTO
from engine.advisory import CONFIG

PRE = 0.03  # the pre-regime weight _patched_evaluate's stubbed Kelly yields


@pytest.fixture
def size_down(monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
    monkeypatch.setattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25)


def _macro(hmm):
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.2, high_yield_oas=5.0, inflation_rate=3.0,
                             nominal_10y=4.5, vix_value=18.0, sahm_rule_indicator=0.0,
                             hmm_risk_on_probability=hmm)
    assert macro.market_regime == "NEUTRAL"
    return macro


def _advise(hmm):
    from tests.test_advisory_pause_gate import _patched_evaluate
    return _patched_evaluate("QQQ", _macro(hmm), sector="Technology")


class _SizePositionSpy:
    """Wraps the real size_position, recording what advisory passed it and
    optionally overriding the meta-label composite."""

    def __init__(self, meta_override=None):
        from sizing import position_sizer
        self._real = position_sizer.size_position
        self.meta_override = meta_override
        self.calls = []

    def __call__(self, pre, **kwargs):
        self.calls.append((pre, dict(kwargs)))
        if self.meta_override is not None:
            kwargs["meta_label_composite"] = self.meta_override
        return self._real(pre, **kwargs)


def _spy(monkeypatch, meta_override=None):
    spy = _SizePositionSpy(meta_override)
    monkeypatch.setattr("sizing.position_sizer.size_position", spy)
    return spy


class TestRegimeMultiplier:
    def test_neutral_regime_leaves_the_size(self, size_down):
        rec = _advise(1.0)
        assert rec.action == "BUY"
        assert rec.suggested_position_pct == pytest.approx(PRE)

    def test_half_risk_on_halves_the_size(self, size_down):
        # The gap the review measured: paper sized x0.5 here, the queue x1.0.
        rec = _advise(0.5)
        assert rec.suggested_position_pct == pytest.approx(PRE * 0.5)
        assert rec.key_indicators["advisory_size_pre_regime"] == pytest.approx(PRE)

    def test_bear_floor_applied_once_not_twice(self, size_down):
        rec = _advise(0.0145)  # risk-off 0.9855 > the 0.80 block threshold
        assert rec.suggested_position_pct == pytest.approx(PRE * 0.25)
        assert rec.suggested_position_pct != pytest.approx(PRE * 0.25 * 0.25)
        assert "sized down" in rec.rationale

    def test_size_equals_pre_times_reported_multipliers(self, size_down, monkeypatch):
        spy = _spy(monkeypatch)
        rec = _advise(0.6)
        assert len(spy.calls) == 1
        pre, kwargs = spy.calls[0]
        assert pre == pytest.approx(PRE)
        assert kwargs["regime_multiplier"] == pytest.approx(0.6)
        assert kwargs["meta_label_composite"] == pytest.approx(1.0)
        assert kwargs["max_position_weight"] == CONFIG["max_single_position_pct"]
        ki = rec.key_indicators
        assert rec.suggested_position_pct == pytest.approx(
            ki["advisory_size_pre_regime"] * ki["regime_multiplier"] * ki["meta_label_composite"]
        )


class TestMetaLabel:
    def test_half_composite_halves_the_size(self, size_down, monkeypatch):
        _spy(monkeypatch, meta_override=0.5)
        rec = _advise(1.0)
        assert rec.suggested_position_pct == pytest.approx(PRE * 0.5)

    def test_hard_gate_zeroes_the_size(self, size_down, monkeypatch):
        _spy(monkeypatch, meta_override=0.0)
        rec = _advise(1.0)
        assert rec.action == "BUY"
        assert rec.suggested_position_pct == 0.0


class TestFailClosed:
    @pytest.mark.parametrize("hmm", [None, float("nan")])
    def test_unmeasured_hmm_sizes_zero_with_an_honest_reason(self, size_down, hmm):
        rec = _advise(hmm)
        assert rec.suggested_position_pct == 0.0
        assert rec.key_indicators["advisory_sizing_unmeasured"] == 1.0
        assert "Not sized" in rec.rationale and "regime_multiplier" in rec.rationale

    def test_unmeasured_meta_label_sizes_zero(self, size_down, monkeypatch):
        _spy(monkeypatch, meta_override=float("nan"))
        rec = _advise(1.0)
        assert rec.suggested_position_pct == 0.0
        assert "meta_label_composite" in rec.rationale


class TestCeiling:
    def test_advisory_cap_stays_the_final_ceiling(self, size_down, monkeypatch):
        # A multiplier > 1 can never lift the size past the advisory 5% cap.
        _spy(monkeypatch, meta_override=10.0)
        rec = _advise(1.0)
        assert rec.suggested_position_pct == pytest.approx(CONFIG["max_single_position_pct"])
