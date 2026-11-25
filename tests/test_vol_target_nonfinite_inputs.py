"""A non-finite vol-target input is undefined (NaN), never ``max_leverage``.

``min(max_leverage, nan)`` is ``max_leverage``, so before the fix a NaN
``target_vol`` (``settings.VOL_TARGET`` is GUI-writable and accepts ``"nan"``)
or a non-``float`` NaN ``realized_vol`` (``np.float32``) sized at the leverage
cap, and the cold-start fallback then sized at the full ``KELLY_CAP``. See
``docs/known_issues/vol_target_nan_input_saturates_at_max_leverage_2026_11.md``.
"""
import math

import numpy as np
import pytest

from sizing.vol_target import cold_start_vol_target_weight, volatility_target_weight


@pytest.mark.parametrize("target", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_target_vol_is_nan(target):
    assert math.isnan(volatility_target_weight(0.2, target_vol=target, max_leverage=2.0))


@pytest.mark.parametrize("vol", [np.float32("nan"), np.float16("nan"), float("inf")])
def test_nonfinite_realized_vol_is_nan(vol):
    assert math.isnan(volatility_target_weight(vol, target_vol=0.1, max_leverage=2.0))


def test_nonfinite_max_leverage_is_nan():
    assert math.isnan(volatility_target_weight(0.2, target_vol=0.1, max_leverage=float("nan")))


def test_cold_start_with_nan_vol_target_sizes_zero():
    w, tag = cold_start_vol_target_weight(
        0.2, 30, min_trades=30, target_vol=float("nan"), max_leverage=2.0, kelly_cap=0.2,
    )
    assert w == 0.0
    assert tag == "cold_start_no_vol"


def test_finite_inputs_unchanged():
    assert volatility_target_weight(0.2, target_vol=0.1, max_leverage=2.0) == pytest.approx(0.5)
    assert volatility_target_weight(0.01, target_vol=0.1, max_leverage=2.0) == pytest.approx(2.0)
    assert volatility_target_weight(np.float32(0.2), target_vol=0.1, max_leverage=2.0) == pytest.approx(0.5)
    # Documented degenerate case is unchanged: zero vol saturates at max_leverage.
    assert volatility_target_weight(0.0, target_vol=0.1, max_leverage=2.0) == 2.0
    assert math.isnan(volatility_target_weight(None))
    assert math.isnan(volatility_target_weight(float("nan")))


def test_inf_max_leverage_is_still_no_cap():
    # +inf has always meant "no leverage cap"; only NaN / negative is unusable.
    assert volatility_target_weight(0.01, target_vol=0.1, max_leverage=float("inf")) == pytest.approx(10.0)
    assert math.isnan(volatility_target_weight(0.2, target_vol=0.1, max_leverage=-1.0))
