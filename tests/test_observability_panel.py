"""
tests/test_observability_panel.py
=================================
Unit tests for the pure (Streamlit-free) data-shaping helpers extracted from
``gui/panels/observability.py`` into ``gui/observability_panel_helpers.py``.

Coverage focus:
  * Recession-indicator threshold badges (Sahm / HY-OAS / yield-curve / VIX) at
    and around their boundary values — the badge ``level`` maps 1:1 to the
    Streamlit callable (``st.error`` / ``st.warning`` / ``st.success``) so the
    rendered output is byte-identical to the previous inline branches.
  * ``regime_emoji`` traffic-light glyph selection.
  * ``compute_portfolio_heat`` — the P&L-denominator bugfix: real equity when
    available, NaN (never a fabricated denominator) when equity is
    missing/non-positive/unparseable.
  * ``heartbeat_status`` freshness labels including the NaN "no heartbeat" case.
  * Forecast-skill cell formatters (RMSE / skill weight) NaN/None handling.
"""

from __future__ import annotations

import math

import pytest

from shared.observability_panel_helpers import (
    IndicatorBadge,
    compute_portfolio_heat,
    format_rmse,
    format_skill_weight,
    heartbeat_status,
    hy_oas_badge,
    portfolio_heat_badge,
    regime_emoji,
    sahm_badge,
    vix_badge,
    yield_curve_badge,
)


class TestSahmBadge:
    @pytest.mark.parametrize(
        "value, level",
        [
            (0.5, "error"),      # boundary: >= 0.50 fires kill switch
            (0.75, "error"),
            (0.49999, "warning"),
            (0.3, "warning"),    # boundary: >= 0.30 fast-trigger zone
            (0.29999, "success"),
            (0.0, "success"),
        ],
    )
    def test_levels(self, value, level):
        badge = sahm_badge(value)
        assert isinstance(badge, IndicatorBadge)
        assert badge.level == level

    def test_messages_stable(self):
        assert sahm_badge(0.5).message == "🔴 ≥ 0.50 — kill-switch threshold breached"
        assert sahm_badge(0.3).message == "🟡 ≥ 0.30 — fast-trigger zone (HMM agreement needed)"
        assert sahm_badge(0.1).message == "🟢 < 0.30 — below fast-trigger zone"


class TestHyOasBadge:
    @pytest.mark.parametrize(
        "value, level",
        [
            (6.0, "error"),      # boundary
            (7.5, "error"),
            (5.99, "warning"),
            (4.5, "warning"),    # boundary
            (4.49, "success"),
            (2.0, "success"),
        ],
    )
    def test_levels(self, value, level):
        assert hy_oas_badge(value).level == level


class TestYieldCurveBadge:
    @pytest.mark.parametrize(
        "value, level",
        [
            (-0.26, "warning"),  # inverted below -0.25
            (-1.0, "warning"),
            (-0.25, "success"),  # boundary: exactly -0.25 is NOT inverted
            (0.0, "success"),
            (2.5, "success"),
        ],
    )
    def test_levels(self, value, level):
        assert yield_curve_badge(value).level == level


class TestVixBadge:
    @pytest.mark.parametrize(
        "value, level",
        [
            (30.01, "error"),
            (45.0, "error"),
            (30.0, "warning"),   # boundary: exactly 30 is NOT > 30
            (25.01, "warning"),
            (25.0, "success"),   # boundary: exactly 25 is NOT > 25
            (12.0, "success"),
        ],
    )
    def test_levels(self, value, level):
        assert vix_badge(value).level == level


class TestRegimeEmoji:
    @pytest.mark.parametrize(
        "regime, glyph",
        [
            ("RISK ON", "🟢"),
            ("RISK ON — trending", "🟢"),
            ("RECESSION", "🔴"),
            ("CREDIT EVENT", "🟡"),
            ("NEUTRAL", "🟡"),
            ("UNKNOWN", "🟡"),
            ("—", "🟡"),
            (None, "🟡"),
        ],
    )
    def test_glyph(self, regime, glyph):
        assert regime_emoji(regime) == glyph


class TestComputePortfolioHeat:
    """Same-shape cases are parametrized; each case id is an old function name
    without ``test_`` (test_real_equity_divides, test_string_numeric_equity_parses,
    test_none_equity_is_nan, test_zero_equity_is_nan_not_divide_by_zero,
    test_negative_equity_is_nan, test_non_finite_equity_is_nan (inf and nan, one
    case each), test_unparseable_equity_is_nan)."""

    @pytest.mark.parametrize(
        "adverse, equity, expected",
        [
            # $5k adverse / $100k equity = 5%   (test_real_equity_divides)
            pytest.param(5_000.0, 100_000.0, 0.05, id="real_equity_divides"),
            # a numeric string parses            (test_string_numeric_equity_parses)
            pytest.param(1_000.0, "50000", 0.02, id="string_numeric_equity_parses"),
        ],
    )
    def test_equity_divides(self, adverse, equity, expected):
        assert compute_portfolio_heat(adverse, equity) == pytest.approx(expected)

    @pytest.mark.parametrize(
        "equity",
        [
            pytest.param(None, id="none_equity_is_nan"),
            pytest.param(0.0, id="zero_equity_is_nan_not_divide_by_zero"),
            pytest.param(-1_000.0, id="negative_equity_is_nan"),
            # test_non_finite_equity_is_nan asserted both of these
            pytest.param(float("inf"), id="non_finite_equity_is_nan-inf"),
            pytest.param(float("nan"), id="non_finite_equity_is_nan-nan"),
            pytest.param("not-a-number", id="unparseable_equity_is_nan"),
        ],
    )
    def test_unusable_equity_is_nan(self, equity):
        assert math.isnan(compute_portfolio_heat(5_000.0, equity))

    def test_zero_adverse_is_zero_heat(self):
        assert compute_portfolio_heat(0.0, 100_000.0) == 0.0


class TestPortfolioHeatBadge:
    @pytest.mark.parametrize(
        "heat, glyph",
        [
            (0.051, "🔴"),
            (0.06, "🔴"),
            (0.05, "🟡"),   # exactly 5% is NOT > 5%
            (0.031, "🟡"),
            (0.03, "🟢"),   # exactly 3% is NOT > 3%
            (0.0, "🟢"),
        ],
    )
    def test_glyph(self, heat, glyph):
        assert portfolio_heat_badge(heat) == glyph


class TestHeartbeatStatus:
    def test_nan_is_no_heartbeat(self):
        assert heartbeat_status(float("nan")) == "⚪ No heartbeat"

    @pytest.mark.parametrize(
        "age, status",
        [
            (121.0, "🔴 Stale"),
            (120.0, "🟡 Slow"),   # boundary: exactly 120 is NOT > 120
            (61.0, "🟡 Slow"),
            (60.0, "🟢 Fresh"),   # boundary: exactly 60 is NOT > 60
            (5.0, "🟢 Fresh"),
            (0.0, "🟢 Fresh"),
        ],
    )
    def test_thresholds(self, age, status):
        assert heartbeat_status(age) == status


class TestForecastCellFormatters:
    """Case ids are the old function names without ``test_``:
    test_rmse_formats_value, test_rmse_none_is_dash, test_rmse_nan_is_dash,
    test_skill_weight_formats_percent, test_skill_weight_none_is_dash."""

    @pytest.mark.parametrize(
        "value, expected",
        [
            pytest.param(1.23456, "1.2346", id="rmse_formats_value"),
            pytest.param(None, "—", id="rmse_none_is_dash"),
            pytest.param(float("nan"), "—", id="rmse_nan_is_dash"),
        ],
    )
    def test_format_rmse(self, value, expected):
        assert format_rmse(value) == expected

    @pytest.mark.parametrize(
        "value, expected",
        [
            pytest.param(0.25, "25.0%", id="skill_weight_formats_percent"),
            pytest.param(None, "—", id="skill_weight_none_is_dash"),
        ],
    )
    def test_format_skill_weight(self, value, expected):
        assert format_skill_weight(value) == expected
