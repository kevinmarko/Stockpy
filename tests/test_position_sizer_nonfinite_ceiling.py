"""A non-finite sizing ceiling must fail closed, never disable the clamp.

``max(0.0, min(v, nan))`` is ``v`` -- so before the fix a ``MAX_POSITION_WEIGHT``
or ``MAX_PORTFOLIO_GROSS`` of NaN (both GUI-writable, and the settings validator
accepts ``"nan"``) silently removed the ceiling. See
``docs/known_issues/sizing_nonfinite_ceiling_disables_clamp_2026_11.md``.
"""
import math

import pytest

from sizing.position_sizer import (
    MAX_POSITION_WEIGHT_CONSTRAINT,
    PORTFOLIO_GROSS,
    apply_portfolio_gross_cap,
    clamp_with_binding,
    size_position,
)

BAD = [float("nan"), float("inf"), float("-inf")]


@pytest.mark.parametrize("ceiling", BAD)
def test_clamp_with_nonfinite_ceiling_is_zero(ceiling):
    value, bound = clamp_with_binding(0.5, ceiling, MAX_POSITION_WEIGHT_CONSTRAINT)
    assert value == 0.0
    assert bound == MAX_POSITION_WEIGHT_CONSTRAINT


@pytest.mark.parametrize("ceiling", BAD)
def test_size_position_nonfinite_max_position_weight_sizes_zero(ceiling):
    d = size_position(
        0.5, regime_multiplier=1.0, meta_label_composite=1.0, max_position_weight=ceiling,
    )
    assert d.final_weight == 0.0
    assert d.binding_constraint == MAX_POSITION_WEIGHT_CONSTRAINT


def test_size_position_finite_ceiling_unchanged():
    d = size_position(0.5, regime_multiplier=1.0, meta_label_composite=1.0, max_position_weight=0.2)
    assert d.final_weight == pytest.approx(0.2)
    d = size_position(0.1, regime_multiplier=1.0, meta_label_composite=1.0, max_position_weight=0.2)
    assert d.final_weight == pytest.approx(0.1)


def test_clamp_nan_value_still_passes_through():
    value, bound = clamp_with_binding(float("nan"), 0.2, MAX_POSITION_WEIGHT_CONSTRAINT)
    assert math.isnan(value) and bound is None


@pytest.mark.parametrize("max_gross", [float("nan"), float("-inf"), -1.0])
def test_gross_cap_unusable_max_gross_zeroes_book(max_gross):
    r = apply_portfolio_gross_cap({"A": 1.5, "B": 1.5}, max_gross=max_gross)
    assert r.scaled_weights == {"A": 0.0, "B": 0.0}
    assert r.was_capped is True
    assert r.binding_constraint == PORTFOLIO_GROSS


def test_gross_cap_unusable_max_gross_keeps_nonfinite_names_untouched():
    r = apply_portfolio_gross_cap({"A": 1.5, "B": float("nan")}, max_gross=float("nan"))
    assert r.scaled_weights["A"] == 0.0
    assert math.isnan(r.scaled_weights["B"])


def test_gross_cap_finite_max_gross_unchanged():
    r = apply_portfolio_gross_cap({"A": 1.5, "B": 1.5}, max_gross=2.0)
    assert r.scaled_weights["A"] == pytest.approx(1.0)
    assert r.scale_factor == pytest.approx(2.0 / 3.0)
    r = apply_portfolio_gross_cap({"A": 0.5, "B": 0.5}, max_gross=2.0)
    assert r.scaled_weights == {"A": 0.5, "B": 0.5} and not r.was_capped
