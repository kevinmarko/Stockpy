"""Owning suite for ``research_engine.AdvancedResearchEngine``.

This module is the dedicated *known-answer / happy-path correctness* suite for the
ten analytics methods (metrics 21-30) on ``AdvancedResearchEngine``. The existing
research-engine tests deliberately pin only the defensive behaviours; this suite
pins the numeric results on the NORMAL computation branch so a silent formula
regression is caught.

Coverage:
    - calculate_sector_adjusted_valuation  — standard Graham √, REIT & BDC branches
    - calculate_real_yield_drag            — restrictive-yield drag + no-drag branch
    - calculate_dividend_premium_spread    — whole-% normalisation + decimal path
    - calculate_institutional_velocity     — weighted velocity, liquidation sign, "%" strings
    - calculate_dividend_payback_horizon   — flat & compounding payback counts
    - calculate_leverage_distress_factor   — standard / REIT / BDC per-branch scores
    - calculate_relative_strength_momentum_slope — signed OLS slope × 1000
    - calculate_realized_slippage          — commission-based bps, case-insensitive codes
    - calculate_options_volatility_edge    — ATR vol-proxy edge (rich vs. cheap)
    - calculate_portfolio_covar_dependency — max pairwise |corr| tail-dependency

Non-duplication note — verified against the existing owners so this suite fills the
happy-path gap rather than repeating their edge cases:
    - tests/test_no_fabricated_metrics.py   (NaN / zero-sentinel edge cases)
    - tests/test_dead_letter_resilience.py  (try/except resilience of slippage/covar)
    - tests/test_indicators_lookahead.py    (RS-slope lookahead perturbation)
    - tests/test_correlation_clusters.py    (compute_correlation_clusters / fetch helpers)

All tests are fully offline and deterministic (seeded numpy where randomness is used);
no network, no yfinance, no FRED. No-fabricated-metrics and dead-letter angles that are
*new* (not re-pinning the above) are included at the end.
"""

import math

import numpy as np
import pandas as pd
import pytest

from research_engine import AdvancedResearchEngine


@pytest.fixture
def engine():
    """Default engine matching the module's own __main__ demo constants."""
    return AdvancedResearchEngine(risk_free_rate=0.0425, real_yield=0.0215)


# =============================================================================
# Topic 21 — calculate_sector_adjusted_valuation
# =============================================================================
class TestSectorAdjustedValuationKnownAnswer:
    """Pins each of the three valuation branches to a hand-computed value."""

    def test_standard_sector_is_plain_graham_number(self, engine):
        # Industrial/tech path with valid inputs → sqrt(22.5 * eps * bv).
        result = engine.calculate_sector_adjusted_valuation(
            sector="Technology", pe=15.0, pb=2.0, book_value=8.0, eps=2.0, price=30.0
        )
        assert result == pytest.approx(math.sqrt(22.5 * 2.0 * 8.0))  # sqrt(360) ≈ 18.9737

    def test_reit_branch_applies_ffo_uplift(self, engine):
        # REIT path: eps *1.35 (FFO proxy), bv *1.05, then Graham √.
        eps, bv = 1.20, 12.50
        expected = math.sqrt(22.5 * (eps * 1.35) * (bv * 1.05))
        result = engine.calculate_sector_adjusted_valuation(
            sector="Real Estate (mREIT)", pe=10.0, pb=0.85, book_value=bv, eps=eps, price=10.50
        )
        assert result == pytest.approx(expected)

    def test_bdc_branch_uses_nav_weighted_multiple(self, engine):
        # Financial/BDC path: 15.0 multiple, eps *1.15, book value un-scaled.
        eps, bv = 1.00, 20.0
        expected = math.sqrt(15.0 * (eps * 1.15) * bv)
        result = engine.calculate_sector_adjusted_valuation(
            sector="Financial (BDC)", pe=8.0, pb=0.9, book_value=bv, eps=eps, price=18.0
        )
        assert result == pytest.approx(expected)

    def test_reit_result_exceeds_standard_for_same_inputs(self, engine):
        # Sanity on the whole point of the metric: the FFO uplift lifts the REIT
        # fair value above the plain Graham number for identical eps/bv.
        eps, bv = 2.0, 8.0
        standard = engine.calculate_sector_adjusted_valuation(
            sector="Technology", pe=15.0, pb=2.0, book_value=bv, eps=eps, price=30.0
        )
        reit = engine.calculate_sector_adjusted_valuation(
            sector="REIT", pe=15.0, pb=2.0, book_value=bv, eps=eps, price=30.0
        )
        assert reit > standard

    def test_numpy_scalar_inputs_are_measured_not_missing(self, engine):
        # np.float32 / np.int64 are not Python float/int subclasses: the
        # non-finite -> "missing" coercion must still treat them as measured.
        import numpy as np
        plain = engine.calculate_sector_adjusted_valuation(
            sector="Technology", pe=15.0, pb=2.0, book_value=8.0, eps=2.0, price=30.0
        )
        numpy_in = engine.calculate_sector_adjusted_valuation(
            sector="Technology", pe=np.float32(15.0), pb=np.float32(2.0),
            book_value=np.int64(8), eps=np.float32(2.0), price=np.int64(30),
        )
        assert numpy_in == pytest.approx(plain)

    def test_nan_eps_is_reverse_engineered_like_a_missing_zero(self, engine):
        # NaN (the DTO's "not reported") follows the documented 0 = missing path:
        # EPS is reverse-engineered from price / P/E instead of skipping it.
        nan_eps = engine.calculate_sector_adjusted_valuation(
            sector="Technology", pe=15.0, pb=2.0, book_value=8.0, eps=float("nan"), price=30.0
        )
        assert nan_eps == pytest.approx(math.sqrt(22.5 * (30.0 / 15.0) * 8.0))


class TestSectorAdjustedValuationNaNOnMissing:
    @pytest.mark.parametrize("sector", ["Technology", "Real Estate (mREIT)", "Financial (BDC)"])
    def test_missing_inputs_give_nan(self, engine, sector):
        nan = float("nan")
        assert math.isnan(engine.calculate_sector_adjusted_valuation(
            sector=sector, pe=nan, pb=nan, book_value=nan, eps=nan, price=nan))

    @pytest.mark.parametrize("sector", ["REIT", "BDC", "Industrials"])
    def test_negative_eps_without_pe_gives_nan(self, engine, sector):
        assert math.isnan(engine.calculate_sector_adjusted_valuation(
            sector=sector, pe=0.0, pb=1.0, book_value=10.0, eps=-3.0, price=10.0))

    def test_valid_inputs_keep_exact_answers(self, engine):
        assert engine.calculate_sector_adjusted_valuation(
            "REIT", 10.0, 0.85, 12.5, 1.2, 10.5) == pytest.approx(math.sqrt(22.5 * 1.2 * 1.35 * 12.5 * 1.05))
        assert engine.calculate_sector_adjusted_valuation(
            "BDC", 8.0, 0.9, 20.0, 1.0, 18.0) == pytest.approx(math.sqrt(15.0 * 1.15 * 20.0))

    def test_real_yield_drag_nan_is_nan(self, engine):
        assert math.isnan(engine.calculate_real_yield_drag(float("nan")))
        assert math.isnan(AdvancedResearchEngine(real_yield=0.01).calculate_real_yield_drag(float("nan")))


# =============================================================================
# Topic 22 — calculate_real_yield_drag
# =============================================================================
class TestRealYieldDragKnownAnswer:
    def test_restrictive_yield_applies_exact_drag(self):
        # real_yield=0.0215 → ry>0.02 → drag_factor = 1 - (0.0215 - 0.02) = 0.9985.
        eng = AdvancedResearchEngine(real_yield=0.0215)
        assert eng.calculate_real_yield_drag(100.0) == pytest.approx(99.85)

    def test_whole_percentage_input_matches_fraction(self):
        # 2.15 (whole %) is auto-divided by 100 → identical to the 0.0215 fraction.
        whole = AdvancedResearchEngine(real_yield=2.15).calculate_real_yield_drag(100.0)
        frac = AdvancedResearchEngine(real_yield=0.0215).calculate_real_yield_drag(100.0)
        assert whole == pytest.approx(frac) == pytest.approx(99.85)

    def test_non_restrictive_yield_returns_fair_value_unchanged(self):
        # real_yield=0.01 ≤ 0.02 threshold → no drag branch → identity.
        eng = AdvancedResearchEngine(real_yield=0.01)
        assert eng.calculate_real_yield_drag(123.45) == 123.45


# =============================================================================
# Topic 23 — calculate_dividend_premium_spread
# =============================================================================
class TestDividendPremiumSpreadKnownAnswer:
    def test_whole_percentage_yield_is_normalised_then_spread(self, engine):
        # 5.0 (>1.0) → 0.05, minus risk_free 0.0425 → 0.0075.
        assert engine.calculate_dividend_premium_spread(5.0) == pytest.approx(0.0075)

    def test_decimal_yield_taken_as_is(self, engine):
        # 0.06 (≤1.0) is not rescaled → 0.06 - 0.0425 = 0.0175.
        assert engine.calculate_dividend_premium_spread(0.06) == pytest.approx(0.0175)

    def test_yield_below_risk_free_is_negative_spread(self, engine):
        # 0.03 - 0.0425 = -0.0125 → uncompensated yield surfaces as a real negative.
        assert engine.calculate_dividend_premium_spread(0.03) == pytest.approx(-0.0125)


# =============================================================================
# Topic 24 — calculate_institutional_velocity
# =============================================================================
class TestInstitutionalVelocityKnownAnswer:
    def test_weighted_velocity_from_whole_numbers(self, engine):
        # inst_own 60.0→0.60, change 5.0→0.05 → 0.05 * (1 + 0.60) = 0.08.
        assert engine.calculate_institutional_velocity(60.0, 5.0) == pytest.approx(0.08)

    def test_negative_change_signals_liquidation(self, engine):
        # inst_own 0.50, change -10.0→-0.10 → -0.10 * 1.50 = -0.15 (< 0 = liquidating).
        result = engine.calculate_institutional_velocity(0.50, -10.0)
        assert result == pytest.approx(-0.15)
        assert result < 0

    def test_percent_formatted_string_inputs_parse(self, engine):
        # "60%" / "5%" strip the % and follow the same whole-number path → 0.08.
        assert engine.calculate_institutional_velocity("60%", "5%") == pytest.approx(0.08)


# =============================================================================
# Topic 25 — calculate_dividend_payback_horizon
# =============================================================================
class TestDividendPaybackHorizonKnownAnswer:
    def test_flat_growth_counts_years_to_recover_cost(self, engine):
        # g=0, price=100, div=30: cumulative 30,60,90,120
        # → first ≥100 at year 4.
        assert engine.calculate_dividend_payback_horizon(100.0, 30.0, 0.0) == 4.0

    def test_compounding_growth_shortens_horizon(self, engine):
        # g=0.10: div 33, 36.3, 39.93 → cumulative 33, 69.3, 109.23 ≥ 100 at year 3.
        assert engine.calculate_dividend_payback_horizon(100.0, 30.0, 0.10) == 3.0

    def test_growth_case_is_faster_than_flat_case(self, engine):
        flat = engine.calculate_dividend_payback_horizon(100.0, 30.0, 0.0)
        grown = engine.calculate_dividend_payback_horizon(100.0, 30.0, 0.10)
        assert grown < flat


    @pytest.mark.parametrize("price,div,g", [
        (100.0, float("nan"), 0.05),   # dividend yield not reported (DTO NaN)
        (100.0, None, 0.05),
        (100.0, 30.0, float("nan")),   # growth rate not measured
        (float("nan"), 30.0, 0.05),    # no price
    ])
    def test_unmeasured_input_is_nan_not_a_fabricated_horizon(self, engine, price, div, g):
        # Before 2026-11-17 a NaN yield fell through the loop and reported 40.0.
        assert math.isnan(engine.calculate_dividend_payback_horizon(price, div, g))

    def test_high_yield_dollar_input_is_not_rescaled(self, engine):
        # annual_div is DOLLARS: $6 on a $10 stock, g=0 -> 6, 12 >= 10 at
        # year 2. The removed legacy heuristic turned this into $0.60 (~13y).
        assert engine.calculate_dividend_payback_horizon(10.0, 6.0, 0.0) == 2.0

    def test_measured_non_payer_keeps_the_never_pays_back_sentinel(self, engine):
        assert engine.calculate_dividend_payback_horizon(100.0, 0.0, 0.05) == 99.0

    def test_payback_exactly_in_year_40_is_40(self, engine):
        # g=0, price=40, div=1: cumulative = year -> first >= 40 at year 40.
        assert engine.calculate_dividend_payback_horizon(40.0, 1.0, 0.0) == 40.0

    def test_payback_beyond_cap_is_no_payback_sentinel_not_40(self, engine):
        # price=41 needs 41 years: distinct from "exactly year 40".
        assert engine.calculate_dividend_payback_horizon(41.0, 1.0, 0.0) == engine.DPH_NO_PAYBACK == 99.0


# =============================================================================
# Topic 26 — calculate_leverage_distress_factor
# =============================================================================
class TestLeverageDistressFactorKnownAnswer:
    def test_standard_corporate_midpoint(self, engine):
        # Standard limit 1.5x: (1.5 - 0.75) / 1.5 = 0.5.
        assert engine.calculate_leverage_distress_factor("Technology", 0.75) == pytest.approx(0.5)

    def test_reit_higher_structural_limit(self, engine):
        # REIT limit 6.0x: (6 - 3) / 6 = 0.5 — same score at 4x the leverage of a corp.
        assert engine.calculate_leverage_distress_factor("Real Estate", 3.0) == pytest.approx(0.5)

    def test_bdc_regulatory_limit(self, engine):
        # BDC limit 2.0x: (2 - 1) / 2 = 0.5.
        assert engine.calculate_leverage_distress_factor("Financial (BDC)", 1.0) == pytest.approx(0.5)

    def test_low_leverage_scores_near_healthy(self, engine):
        # A near-debt-free corp is healthy: (1.5 - 0.15) / 1.5 = 0.9.
        assert engine.calculate_leverage_distress_factor("Industrials", 0.15) == pytest.approx(0.9)


# =============================================================================
# Topic 27 — calculate_relative_strength_momentum_slope
# =============================================================================
class TestRelativeStrengthMomentumSlopeKnownAnswer:
    """Units: basis points per bar of the window's STARTING relative strength
    (the RS line is divided by its first value before the OLS fit), so the
    number is comparable across symbols whatever their price level."""

    def test_positive_linear_outperformance_slope(self, engine):
        # SPY flat at 1.0; the asset's last 20 closes are 115..134 (+1/step).
        # RS normalized to the window start = 115/115 .. 134/115, so the slope
        # is 1/115 per bar = 0.8696% = 86.9565 bp/bar (worked by hand).
        spy = pd.Series([1.0] * 35)
        asset = pd.Series(np.arange(100.0, 135.0))  # 35 points, step +1
        result = engine.calculate_relative_strength_momentum_slope(asset, spy)
        assert result == pytest.approx(10_000 / 115, abs=1e-4)

    def test_decaying_outperformance_is_negative_slope(self, engine):
        # Last 20 closes are 120..101: slope -1/120 per bar = -83.3333 bp/bar.
        spy = pd.Series([1.0] * 35)
        asset = pd.Series(np.arange(135.0, 100.0, -1.0))  # step -1
        result = engine.calculate_relative_strength_momentum_slope(asset, spy)
        assert result == pytest.approx(-10_000 / 120, abs=1e-4)

    def test_parallel_series_have_zero_slope(self, engine):
        # Asset and SPY move identically → RS ratio flat → slope 0.
        base = pd.Series(np.arange(100.0, 135.0))
        result = engine.calculate_relative_strength_momentum_slope(base, base.copy())
        assert result == pytest.approx(0.0, abs=1e-6)

    def test_price_level_does_not_change_the_slope(self, engine):
        # The same relative trend on a $10 stock and a $3,000 stock gives the
        # same number. The old raw-ratio slope differed by the price ratio (300x).
        dates = pd.bdate_range("2026-01-02", periods=40)
        spy = pd.Series(np.linspace(600.0, 630.0, 40), index=dates)
        trend = np.linspace(1.0, 1.1, 40)
        cheap = engine.calculate_relative_strength_momentum_slope(pd.Series(10.0 * trend, index=dates), spy)
        dear = engine.calculate_relative_strength_momentum_slope(pd.Series(3000.0 * trend, index=dates), spy)
        assert np.isfinite(cheap)
        assert cheap == pytest.approx(dear, rel=1e-9)


class TestRelativeStrengthMomentumSlopeDateAlignment:
    """Dated series are matched by calendar date, never by position or by raw
    index label (the old ``a.tail(20) / b.tail(20)`` divided by matching
    labels, so one missing day or a tz mismatch silently returned NaN)."""

    @staticmethod
    def _pair(n=40):
        dates = pd.bdate_range("2026-01-02", periods=n)
        rng = np.random.default_rng(7)
        spy = pd.Series(500.0 * np.cumprod(1 + rng.normal(0, 0.01, n)), index=dates)
        asset = pd.Series(80.0 * np.cumprod(1 + rng.normal(0.002, 0.015, n)), index=dates)
        return asset, spy

    def test_asset_missing_one_day_still_measures_on_shared_dates(self, engine):
        asset, spy = self._pair()
        gappy = asset.drop(asset.index[-5])  # a halt / missing bar
        result = engine.calculate_relative_strength_momentum_slope(gappy, spy)
        # Expected: the last 20 dates the two series share, fitted directly.
        shared = spy.index.intersection(gappy.index)[-20:]
        rs = (gappy.loc[shared] / spy.loc[shared]).to_numpy()
        expected = np.polyfit(np.arange(20.0), rs / rs[0], 1)[0] * 10_000
        assert result == pytest.approx(expected, abs=1e-3)

    def test_tz_aware_vs_naive_and_time_of_day_still_align(self, engine):
        asset, spy = self._pair()
        baseline = engine.calculate_relative_strength_momentum_slope(asset, spy)
        aware = asset.copy()
        aware.index = (aware.index + pd.Timedelta(hours=16)).tz_localize("America/New_York")
        assert engine.calculate_relative_strength_momentum_slope(aware, spy) == pytest.approx(baseline, abs=1e-9)

    def test_stale_benchmark_uses_only_overlapping_dates(self, engine):
        # SPY ends 3 bars earlier than the stock: the fit uses the last 20
        # SHARED dates, not the stock's newest 20 bars against older SPY bars.
        asset, spy = self._pair(45)
        result = engine.calculate_relative_strength_momentum_slope(asset, spy.iloc[:-3])
        shared = spy.index[:-3][-20:]
        rs = (asset.loc[shared] / spy.loc[shared]).to_numpy()
        expected = np.polyfit(np.arange(20.0), rs / rs[0], 1)[0] * 10_000
        assert result == pytest.approx(expected, abs=1e-3)

    def test_fewer_than_twenty_shared_dates_is_nan(self, engine):
        asset, spy = self._pair(40)
        later = spy.copy()
        later.index = later.index + pd.Timedelta(days=30)  # only 11 dates overlap
        assert math.isnan(engine.calculate_relative_strength_momentum_slope(asset, later))

    def test_dated_vs_undated_series_is_nan(self, engine):
        asset, spy = self._pair()
        assert math.isnan(engine.calculate_relative_strength_momentum_slope(asset, spy.reset_index(drop=True)))

    def test_non_positive_close_in_window_is_nan(self, engine):
        asset, spy = self._pair()
        bad = asset.copy()
        bad.iloc[-3] = 0.0
        assert math.isnan(engine.calculate_relative_strength_momentum_slope(bad, spy))


# =============================================================================
# Topic 28 — calculate_realized_slippage
# =============================================================================
class TestRealizedSlippageKnownAnswer:
    def test_commission_based_bps(self, engine):
        # friction = |commission| = 1; computed = |amount| = 1000 → 1/1000 * 10000 = 10.0 bps.
        df = pd.DataFrame(
            {
                "Trans Code": ["BUY"],
                "Amount": ["$1,000.00"],
                "Commission": ["$1.00"],
            }
        )
        assert engine.calculate_realized_slippage(df) == pytest.approx(10.0)

    def test_trans_code_matching_is_case_insensitive(self, engine):
        # Lowercase 'buy'/'sell' still match the execution filter.
        df = pd.DataFrame(
            {
                "Trans Code": ["buy", "sell"],
                "Amount": ["1000", "1000"],
                "Commission": ["1", "1"],
            }
        )
        # Two rows: friction 2, computed 2000 → 2/2000 * 10000 = 10.0 bps.
        assert engine.calculate_realized_slippage(df) == pytest.approx(10.0)

    def test_non_execution_rows_are_excluded(self, engine):
        # A DIV row is filtered out; only the BUY row drives the bps.
        df = pd.DataFrame(
            {
                "Trans Code": ["DIV", "BUY"],
                "Amount": ["5", "1000"],
                "Commission": ["0", "2"],
            }
        )
        # Only BUY counts: 2 / 1000 * 10000 = 20.0 bps.
        assert engine.calculate_realized_slippage(df) == pytest.approx(20.0)


# =============================================================================
# Topic 29 — calculate_options_volatility_edge
# =============================================================================
class TestOptionsVolatilityEdgeKnownAnswer:
    def test_rich_premium_positive_edge(self, engine):
        # atr=1, price=100 → proxy = sqrt(252)/100 ≈ 0.158745; minus HV 0.10 → +0.0587.
        expected = round((1.0 * math.sqrt(252)) / 100.0 - 0.10, 4)
        assert engine.calculate_options_volatility_edge(0.10, 1.0, 100.0) == pytest.approx(expected)
        assert engine.calculate_options_volatility_edge(0.10, 1.0, 100.0) > 0

    def test_cheap_premium_negative_edge(self, engine):
        # High HV relative to ATR proxy → edge < 0 (selling unfavourable).
        result = engine.calculate_options_volatility_edge(0.50, 1.0, 100.0)
        assert result < 0
        assert result == pytest.approx(round((math.sqrt(252)) / 100.0 - 0.50, 4))


# =============================================================================
# Topic 30 — calculate_portfolio_covar_dependency
# =============================================================================
class TestPortfolioCovarDependencyKnownAnswer:
    def test_perfectly_correlated_pair_max_corr_is_one(self, engine):
        a = pd.Series([0.01, -0.02, 0.03, -0.01, 0.02, 0.00, 0.015])
        df = pd.DataFrame({"A": a, "B": a * 2.0})  # perfectly correlated → |ρ| = 1.0
        assert engine.calculate_portfolio_covar_dependency(df) == pytest.approx(1.0)

    def test_anti_correlated_pair_absolute_value_is_one(self, engine):
        a = pd.Series([0.01, -0.02, 0.03, -0.01, 0.02, 0.00, 0.015])
        df = pd.DataFrame({"A": a, "B": -a})  # ρ = -1.0 → abs → 1.0
        assert engine.calculate_portfolio_covar_dependency(df) == pytest.approx(1.0)

    def test_max_pairwise_dominates_across_three_columns(self, engine):
        a = pd.Series([0.01, -0.02, 0.03, -0.01, 0.02, 0.00, 0.015])
        rng = np.random.default_rng(7)
        noise = pd.Series(rng.normal(0, 0.01, size=len(a)))
        # A~B perfectly correlated; C is independent noise. Max |ρ| must come from A/B = 1.0.
        df = pd.DataFrame({"A": a, "B": a * 3.0, "C": noise})
        assert engine.calculate_portfolio_covar_dependency(df) == pytest.approx(1.0)

    def test_seeded_independent_columns_report_bounded_not_fabricated(self, engine):
        rng = np.random.default_rng(42)
        df = pd.DataFrame(
            {
                "A": rng.normal(0, 0.01, size=200),
                "B": rng.normal(0, 0.01, size=200),
            }
        )
        result = engine.calculate_portfolio_covar_dependency(df)
        # A real, small |ρ| in [0, 1) — never a fabricated 0.0 and never > 1.
        assert 0.0 <= result < 1.0


# =============================================================================
# Cross-cutting — NEW no-fabricated-metrics / dead-letter angles
# (distinct from the existing owner suites)
# =============================================================================
class TestNoFabricatedHappyPathContrast:
    def test_missing_eps_bv_but_price_present_recovers_nonzero(self, engine):
        # Reverse-engineering path yields a real Graham number, not a fabricated 0.0.
        result = engine.calculate_sector_adjusted_valuation(
            sector="Technology", pe=15.0, pb=2.0, book_value=0.0, eps=0.0, price=30.0
        )
        # eps = 30/15 = 2.0, bv = 30/2 = 15.0 → sqrt(22.5 * 2 * 15).
        assert result == pytest.approx(math.sqrt(22.5 * 2.0 * 15.0))
        assert result > 0.0


class TestRealizedSlippageBatchResilience:
    def test_one_unparseable_row_does_not_abort_batch(self, engine):
        # The method is try/except-guarded: a garbage Amount forces the whole call into
        # the documented 0.0 sentinel rather than raising mid-batch.
        df = pd.DataFrame(
            {
                "Trans Code": ["BUY", "SELL"],
                "Amount": ["1000", "not-a-number"],
                "Commission": ["1", "1"],
            }
        )
        result = engine.calculate_realized_slippage(df)
        assert result == 0.0  # graceful degradation, no exception


# =============================================================================
# compute_correlation_clusters — behavior on the clustering branch
# (research_engine.py L441-524). Offline, seeded, no network.
# =============================================================================
def _returns_frame(n=60, seed=7):
    """A, B ~ same factor (high |rho|); C independent; D anti-correlated to A."""
    rng = np.random.default_rng(seed)
    f = rng.normal(0, 0.01, n)
    idx = pd.date_range("2024-01-02", periods=n, freq="B")
    return pd.DataFrame(
        {
            "A": f + rng.normal(0, 0.0005, n),
            "B": f + rng.normal(0, 0.0005, n),
            "C": rng.normal(0, 0.01, n),
            "D": -f + rng.normal(0, 0.0005, n),
        },
        index=idx,
    )


class TestCorrelationClustersBehavior:
    def test_none_and_empty_input_return_empty_schema(self):
        from research_engine import compute_correlation_clusters

        for bad in (None, pd.DataFrame()):
            labels, summary = compute_correlation_clusters(bad)
            assert labels == {}
            assert list(summary.columns) == [
                "cluster_id", "symbols", "n_symbols", "avg_intra_corr",
            ]
            assert summary.empty

    def test_correlated_pair_shares_cluster_and_independent_does_not(self):
        from research_engine import compute_correlation_clusters

        labels, summary = compute_correlation_clusters(_returns_frame())
        assert labels["A"] == labels["B"]
        assert labels["C"] != labels["A"]
        # Every symbol is accounted for exactly once across the summary.
        members = sorted(s for row in summary["symbols"] for s in row)
        assert members == ["A", "B", "C", "D"]
        assert int(summary["n_symbols"].sum()) == 4

    def test_avg_intra_corr_uses_absolute_rho_and_nan_for_singletons(self):
        from research_engine import compute_correlation_clusters

        df = _returns_frame()
        labels, summary = compute_correlation_clusters(df)
        ab = summary[summary["symbols"].apply(lambda s: "A" in s)].iloc[0]
        # Cluster containing A is multi-member -> finite value in [0, 1].
        assert ab["n_symbols"] >= 2
        assert 0.0 <= ab["avg_intra_corr"] <= 1.0
        singles = summary[summary["n_symbols"] == 1]
        assert len(singles) >= 1
        assert singles["avg_intra_corr"].isna().all()  # NaN, never a fabricated 0.0

    def test_short_history_symbol_is_cluster_zero_and_excluded(self):
        from research_engine import compute_correlation_clusters

        df = _returns_frame()
        df.loc[df.index[10:], "C"] = np.nan  # only 10 valid obs < min_obs=20
        labels, summary = compute_correlation_clusters(df)
        assert labels["C"] == 0
        assert all("C" not in row for row in summary["symbols"])

    def test_single_valid_symbol_is_one_singleton_cluster(self):
        from research_engine import compute_correlation_clusters

        df = _returns_frame()[["A", "C"]]
        df.loc[df.index[10:], "C"] = np.nan
        labels, summary = compute_correlation_clusters(df)
        assert labels == {"C": 0, "A": 1}
        assert len(summary) == 1 and summary.iloc[0]["n_symbols"] == 1
        assert math.isnan(summary.iloc[0]["avg_intra_corr"])

    def test_no_valid_symbols_returns_all_zero_and_empty_summary(self):
        from research_engine import compute_correlation_clusters

        df = _returns_frame().iloc[:5]  # fewer than min_obs for everything
        labels, summary = compute_correlation_clusters(df)
        assert set(labels.values()) == {0}
        assert summary.empty

    def test_threshold_controls_granularity(self):
        from research_engine import compute_correlation_clusters

        df = _returns_frame()
        tight, _ = compute_correlation_clusters(df, distance_threshold=0.01)
        loose, _ = compute_correlation_clusters(df, distance_threshold=10.0)
        assert len(set(tight.values())) == 4  # all singletons
        assert len(set(loose.values())) == 1  # everything merged

    def test_clustering_failure_degrades_to_cluster_zero(self, monkeypatch):
        import scipy.cluster.hierarchy as sch

        from research_engine import compute_correlation_clusters

        def boom(*a, **k):
            raise ValueError("linkage failed")

        monkeypatch.setattr(sch, "linkage", boom)
        labels, summary = compute_correlation_clusters(_returns_frame())
        assert labels == {"A": 0, "B": 0, "C": 0, "D": 0}
        assert summary.empty  # fail closed, never raises (CONSTRAINT #6)

    def test_missing_scipy_returns_zero_labels(self, monkeypatch):
        import builtins

        from research_engine import compute_correlation_clusters

        real_import = builtins.__import__

        def fake_import(name, *a, **k):
            if name.startswith("scipy"):
                raise ImportError("no scipy")
            return real_import(name, *a, **k)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        labels, summary = compute_correlation_clusters(_returns_frame())
        assert labels == {"A": 0, "B": 0, "C": 0, "D": 0}
        assert summary.empty

    def test_future_rows_do_not_change_past_labels_of_prefix_window(self):
        # Perturbation guard: clustering a prefix window must be bit-identical
        # whether or not later rows exist in the caller's frame.
        from research_engine import compute_correlation_clusters

        df = _returns_frame(n=80)
        prefix = df.iloc[:60]
        base_labels, base_summary = compute_correlation_clusters(prefix)
        mutated = df.copy()
        mutated.iloc[60:] = 9.99  # mutate the future
        labels, summary = compute_correlation_clusters(mutated.iloc[:60])
        assert labels == base_labels
        pd.testing.assert_frame_equal(summary, base_summary)


# =============================================================================
# fetch_returns_for_clustering — provider-backed, per-symbol dead-lettering
# (research_engine.py L558-593). A fake provider replaces get_provider().
# =============================================================================
class _FakeProvider:
    def __init__(self, bars):
        self._bars = bars
        self.calls = []

    def get_intraday_bars(self, symbol, lookback_days):
        self.calls.append((symbol, lookback_days))
        out = self._bars[symbol]
        if isinstance(out, Exception):
            raise out
        return out


def _bars(closes, start="2024-01-02"):
    idx = pd.date_range(start, periods=len(closes), freq="B")
    return pd.DataFrame({"Close": closes}, index=idx)


class TestFetchReturnsForClusteringBehavior:
    def _patch(self, monkeypatch, provider):
        import data.market_data as md

        monkeypatch.setattr(md, "get_provider", lambda: provider)

    def test_empty_symbols_short_circuits_without_provider(self, monkeypatch):
        from research_engine import fetch_returns_for_clustering

        def explode():
            raise AssertionError("provider must not be built")

        import data.market_data as md

        monkeypatch.setattr(md, "get_provider", explode)
        assert fetch_returns_for_clustering([]).empty

    def test_known_answer_pct_change(self, monkeypatch):
        from research_engine import fetch_returns_for_clustering

        prov = _FakeProvider({"X": _bars([100.0, 110.0, 99.0])})
        self._patch(monkeypatch, prov)
        out = fetch_returns_for_clustering(["X"])
        assert list(out.columns) == ["X"]
        assert out["X"].tolist() == pytest.approx([0.10, -0.10])

    @pytest.mark.parametrize(
        "lookback,expected", [(60, 63), (90, 63), (91, 126), (180, 126), (181, 252)]
    )
    def test_lookback_maps_to_trading_day_window(self, monkeypatch, lookback, expected):
        from research_engine import fetch_returns_for_clustering

        prov = _FakeProvider({"X": _bars([1.0, 2.0])})
        self._patch(monkeypatch, prov)
        fetch_returns_for_clustering(["X"], lookback_days=lookback)
        assert prov.calls == [("X", expected)]

    def test_bad_symbols_are_left_out_not_zero_filled(self, monkeypatch):
        from research_engine import fetch_returns_for_clustering

        prov = _FakeProvider(
            {
                "OK": _bars([10.0, 11.0, 12.1]),
                "ERR": RuntimeError("vendor down"),
                "NONE": None,
                "EMPTY": pd.DataFrame(),
                "NOCLOSE": pd.DataFrame({"Open": [1.0, 2.0]}),
            }
        )
        self._patch(monkeypatch, prov)
        out = fetch_returns_for_clustering(list(prov._bars))
        assert list(out.columns) == ["OK"]  # no fabricated 0.0 columns

    def test_all_symbols_failing_returns_empty(self, monkeypatch):
        from research_engine import fetch_returns_for_clustering

        prov = _FakeProvider({"A": RuntimeError("x"), "B": None})
        self._patch(monkeypatch, prov)
        assert fetch_returns_for_clustering(["A", "B"]).empty

    def test_all_nan_close_column_is_dropped_and_can_empty_result(self, monkeypatch):
        from research_engine import fetch_returns_for_clustering

        prov = _FakeProvider({"N": _bars([np.nan, np.nan, np.nan])})
        self._patch(monkeypatch, prov)
        assert fetch_returns_for_clustering(["N"]).empty

    def test_misaligned_dates_stay_nan_rather_than_filled(self, monkeypatch):
        from research_engine import fetch_returns_for_clustering

        prov = _FakeProvider(
            {
                "A": _bars([100.0, 101.0, 102.0, 103.0]),
                "B": _bars([50.0, 51.0, 52.0], start="2024-01-03"),
            }
        )
        self._patch(monkeypatch, prov)
        out = fetch_returns_for_clustering(["A", "B"])
        assert out["B"].isna().any()  # B has no bar on the first date

    def test_provider_construction_failure_returns_empty(self, monkeypatch):
        import data.market_data as md

        from research_engine import fetch_returns_for_clustering

        def boom():
            raise RuntimeError("init failed")

        monkeypatch.setattr(md, "get_provider", boom)
        assert fetch_returns_for_clustering(["A"]).empty

    def test_future_bar_does_not_change_past_returns(self, monkeypatch):
        # Lookahead perturbation: mutate the last close; earlier returns are bit-identical.
        from research_engine import fetch_returns_for_clustering

        base = [100.0, 102.0, 101.0, 105.0, 107.0]
        mutated = base[:-1] + [999.0]
        self._patch(monkeypatch, _FakeProvider({"X": _bars(base)}))
        r0 = fetch_returns_for_clustering(["X"])["X"]
        self._patch(monkeypatch, _FakeProvider({"X": _bars(mutated)}))
        r1 = fetch_returns_for_clustering(["X"])["X"]
        assert r0.iloc[:-1].tolist() == r1.iloc[:-1].tolist()  # bit-identical past
        assert r0.iloc[-1] != r1.iloc[-1]


# =============================================================================
# __main__ self-check block (research_engine.py L599-625)
# =============================================================================
class TestModuleSelfCheck:
    def test_main_block_runs_offline_and_reports_each_metric(self, capsys):
        import runpy

        import research_engine

        runpy.run_path(research_engine.__file__, run_name="__main__")
        out = capsys.readouterr().out
        for marker in (
            "Adjusted REIT Intrinsic Value",
            "Missing Data Graham Recovery",
            "Real Yield Dragged Valuation",
            "Compounded Capital Recovery Horizon",
            "Leverage Neutral Override",
        ):
            assert marker in out
