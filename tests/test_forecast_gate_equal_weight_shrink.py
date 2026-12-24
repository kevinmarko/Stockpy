"""Naive gate equal-weight shrink (forecast combination puzzle)."""
import math

import pytest

from forecasting.forecast_tracker import compute_naive_gate
from forecasting_engine import ForecastingEngine
from settings import settings


def _stat(med, naive=0.02, n_eff=100):
    return {"median_abs_log_error": med, "naive_median_abs_log_error": naive, "n_eff": n_eff}


STATS = {"arima": _stat(0.010), "holt_winters": _stat(0.005), "prophet": _stat(0.0125)}
CANDS = list(STATS)


def _gate(**kw):
    return compute_naive_gate(STATS, CANDS, min_improvement=0.005, min_obs=60, **kw)


def test_lam0_bit_identical_to_default():
    assert _gate(equal_weight_shrink=0.0)["weights"] == _gate()["weights"]


def test_lam1_equal_weights():
    w = _gate(equal_weight_shrink=1.0)["weights"]
    assert len(w) == 3
    for v in w.values():
        assert v == pytest.approx(1 / 3)


def test_weights_sum_to_one_and_blend():
    base = _gate()["weights"]
    w = _gate(equal_weight_shrink=0.5)["weights"]
    assert sum(w.values()) == pytest.approx(1.0)
    for m in w:
        assert w[m] == pytest.approx(0.5 / 3 + 0.5 * base[m])


def test_single_model_unchanged():
    d = compute_naive_gate({"arima": _stat(0.01)}, ["arima"], 0.005, 60, equal_weight_shrink=0.7)
    assert d["weights"] == {"arima": 1.0}


def test_unproduced_admitted_model_excluded_before_shrink():
    d = compute_naive_gate(STATS, ["arima", "holt_winters"], 0.005, 60, equal_weight_shrink=1.0)
    assert sorted(d["weights"]) == ["arima", "holt_winters"]
    for v in d["weights"].values():
        assert v == pytest.approx(0.5)
    assert "prophet" in d["rejected"]


def test_fallback_unaffected():
    d = compute_naive_gate({}, ["arima"], 0.005, 60, equal_weight_shrink=0.5)
    assert d["fallback_to_naive"] and d["weights"] == {}


@pytest.mark.parametrize("lam", [float("nan"), float("inf"), float("-inf"), -0.3, None])
def test_nonfinite_or_negative_lam_is_zero(lam):
    assert _gate(equal_weight_shrink=lam)["weights"] == _gate()["weights"]


def test_lam_above_one_clamps_to_equal():
    w = _gate(equal_weight_shrink=7.0)["weights"]
    for v in w.values():
        assert v == pytest.approx(1 / 3)
    assert math.isclose(sum(w.values()), 1.0)


def test_setting_default_and_bounds():
    assert settings.model_fields["FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK"].default == 0.5
    with pytest.raises(Exception):
        type(settings).__pydantic_validator__.validate_assignment(
            settings.model_copy(), "FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK", 1.5)


def test_read_settings_reads_it(monkeypatch):
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK", 0.25)
    assert ForecastingEngine._read_naive_gate_settings()["equal_weight_shrink"] == 0.25


def test_engine_passes_setting_to_compute_naive_gate(monkeypatch):
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK", 1.0)
    gate = ForecastingEngine._read_naive_gate_settings()
    gate.update(min_improvement=0.005, min_obs=60, max_p_value=1.0)
    mf = {"arima": 100.0, "holt_winters": 110.0, "prophet": 120.0}
    gate_stats = {"by_horizon": {5: STATS}}
    price, decision, trusted = ForecastingEngine._naive_gated_forecast(
        gate_stats, 5, mf, 100.0, gate)
    assert trusted
    assert price == pytest.approx(110.0)  # equal weights
    for v in decision["weights"].values():
        assert v == pytest.approx(1 / 3)
