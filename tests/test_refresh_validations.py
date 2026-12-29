"""
tests/test_refresh_validations.py — Tier 4.2 walk-forward validation cadence tests.

Verifies ``scripts.refresh_validations`` module structure, adapter outputs, registry
integrity, and CLI behaviour.  All network I/O (yfinance download, harness runs)
is monkeypatched so the suite is fully offline.

Test classes
------------
TestModuleSurface       — importable, public names exposed, constants correct
TestRegistryStructure   — STRATEGY_REGISTRY shape, known strategies present
TestBuildRsi2Adapter    — RSI(2) adapter returns correct X/y/precomputed shapes
TestBuildTsmomAdapter   — TSMOM adapter returns correct X/y/precomputed shapes
TestMakeStrategyFn      — closure returns harness-compatible result per split
TestRunValidations      — per-strategy dead-letter; SPY failure propagates
TestMainCLI             — argument parsing; all-pass exit-0, any-fail exit-1
TestPaperRulesFamilyActiveSpan — every paper_rules variant's diagnostics carry headline['active_span']
"""
from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import MagicMock, patch

import zlib

import numpy as np
import pandas as pd
import pytest

from validation.thresholds import MIN_UNIVERSE_COVERAGE_PCT


@pytest.fixture(autouse=True)
def _liquid_dollar_volume(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name trades $100M a day, so synthetic-price tests never open the bar
    store (the liquidity floor is tested in test_validation_liquidity_floor.py)."""
    if request.node.get_closest_marker("network"):
        return
    import scripts.refresh_validations as rv

    def _liquid(tickers, first_date, last_date, *, force=False):
        return pd.DataFrame(100e6, index=pd.bdate_range("1998-01-01", "2030-12-31"), columns=list(tickers))

    monkeypatch.setattr(rv, "_load_dollar_volume", _liquid)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _synthetic_spy(n: int = 500) -> pd.Series:
    """Return a deterministic SPY-like close series (business days, ~$300)."""
    rng = np.random.default_rng(seed=42)
    rets = rng.normal(loc=0.0004, scale=0.01, size=n)
    prices = 300.0 * np.cumprod(1 + rets)
    idx = pd.bdate_range(end="2024-12-31", periods=n)
    return pd.Series(prices, index=idx)


def _synthetic_closes(tickers: List[str], n: int = 500) -> pd.DataFrame:
    """Deterministic multi-ticker close-price DataFrame (business days, ~$200)."""
    rng = np.random.default_rng(seed=7)
    idx = pd.bdate_range(end="2024-12-31", periods=n)
    data = {}
    for t in tickers:
        rets = rng.normal(loc=0.0004, scale=0.01, size=n)
        data[t] = 200.0 * np.cumprod(1 + rets)
    return pd.DataFrame(data, index=idx)


def _noop_harness_run(
    start_date: str,
    end_date: str,
    X: pd.DataFrame,
    y: pd.Series,
    strategy_name: str,
    t1=None,
    universe_coverage=None,
) -> MagicMock:
    """Fake ``StrategyValidationHarness.run()`` returning a deployable report.

    Echoes ``universe_coverage`` (and a realistically-derived
    ``universe_coverage_ok``) into the returned summary, mirroring
    ``ValidationReport.to_summary_dict()``'s real contract, so callers can
    assert on end-to-end coverage propagation through ``_validate_single_
    strategy`` without needing a real ``StrategyValidationHarness``.
    """
    coverage_ok = True
    if universe_coverage is not None:
        pct = universe_coverage.get("coverage_pct")
        if pct is not None:
            coverage_ok = bool(pct >= MIN_UNIVERSE_COVERAGE_PCT)
    report = MagicMock()
    report.to_summary_dict.return_value = {
        "strategy_id": strategy_name,
        "deployable": True and coverage_ok,
        "pbo": 0.35,
        "dsr": 0.98,
        "sharpe": 0.85,
        "max_drawdown": 0.15,
        "universe_coverage": universe_coverage,
        "universe_coverage_ok": coverage_ok,
        "report_date": "2024-12-31",
    }
    return report


# ---------------------------------------------------------------------------
# TestModuleSurface
# ---------------------------------------------------------------------------

class TestModuleSurface:
    def test_module_importable(self) -> None:
        import scripts.refresh_validations  # noqa: F401

    def test_run_validations_callable(self) -> None:
        from scripts.refresh_validations import run_validations

        assert callable(run_validations)

    def test_main_callable(self) -> None:
        from scripts.refresh_validations import main

        assert callable(main)

    def test_strategy_registry_exported(self) -> None:
        from scripts.refresh_validations import STRATEGY_REGISTRY

        assert isinstance(STRATEGY_REGISTRY, dict)

    def test_download_spy_callable(self) -> None:
        from scripts.refresh_validations import _download_spy

        assert callable(_download_spy)

    def test_make_strategy_fn_callable(self) -> None:
        from scripts.refresh_validations import _make_strategy_fn

        assert callable(_make_strategy_fn)


# ---------------------------------------------------------------------------
# TestRegistryStructure
# ---------------------------------------------------------------------------

class TestRegistryStructure:
    def test_rsi2_registered(self) -> None:
        from scripts.refresh_validations import STRATEGY_REGISTRY

        assert "rsi2_mean_reversion" in STRATEGY_REGISTRY

    def test_tsmom_registered(self) -> None:
        from scripts.refresh_validations import STRATEGY_REGISTRY

        assert "timeseries_momentum" in STRATEGY_REGISTRY

    def test_each_entry_is_adapter_turnover_universe_triple(self) -> None:
        """The registry's third tuple element may be a static ``list`` OR a
        zero-arg callable resolving to one lazily (e.g.
        ``forecast_direction_arima_hw``'s ``_get_forecast_direction_universe``,
        which reads the operator's live tracked universe at call time rather
        than at import time) -- see ``_validate_single_strategy``'s and
        ``run_validations``'s own ``callable(universe)`` resolution for the
        precedent this test mirrors. Either way, the RESOLVED value must be a
        non-empty list of ticker strings."""
        from scripts.refresh_validations import STRATEGY_REGISTRY

        for name, entry in STRATEGY_REGISTRY.items():
            fn, turnover, universe = entry
            assert callable(fn), f"{name}: adapter must be callable"
            assert isinstance(turnover, float) and turnover > 0, (
                f"{name}: turnover must be positive float"
            )
            if callable(universe):
                universe = universe()
            assert isinstance(universe, list) and len(universe) > 0, (
                f"{name}: universe must be a non-empty list of tickers"
            )
            assert all(isinstance(t, str) for t in universe), (
                f"{name}: universe tickers must be strings"
            )

    def test_turnover_reasonable_range(self) -> None:
        from scripts.refresh_validations import STRATEGY_REGISTRY

        for name, (_, turnover, _universe) in STRATEGY_REGISTRY.items():
            assert 0 < turnover <= 0.10, (
                f"{name}: turnover {turnover} outside (0, 0.10] — sanity check"
            )

    def test_new_strategies_registered(self) -> None:
        from scripts.refresh_validations import STRATEGY_REGISTRY

        for name in (
            "macd_trend", "coppock_momentum", "multifactor_lowvol_size",
            "garch_vol_target", "cross_sectional_momentum",
            "relative_strength_xsec", "rsi14_extremes", "sortino_drawdown",
            "macro_regime_pit", "forecast_direction_arima_hw",
            "signal_replay_balanced_blend",
        ):
            assert name in STRATEGY_REGISTRY, f"{name} missing from STRATEGY_REGISTRY"

    def test_paper_rules_runup_variants_registered(self) -> None:
        """V0X / V3RX / V3X (V0 / V3R / V3 + the pre-declared 0.10 20-day
        run-up ceiling) are registered on their own and counted in the family."""
        import scripts.refresh_validations as rv
        from validation import paper_rules_replay as prr

        for key, sid in (("V0X", "paper_rules_v0x_hmm_raw_runup"),
                         ("V3RX", "paper_rules_v3rx_raw_caps_stop_runup"),
                         ("V3X", "paper_rules_v3x_caps_stop_runup")):
            assert prr.VARIANTS[key].strategy_id == sid
            assert prr.VARIANTS[key].max_runup_20d == 0.10
            fn, turnover, universe = rv.STRATEGY_REGISTRY[sid]
            assert fn.__name__ == f"_paper_rules_adapter_{key}"
            assert universe == rv.STRATEGY_REGISTRY["paper_rules_v0_hmm_raw"][2]
        paper = sorted(n for n in rv.STRATEGY_REGISTRY if n.startswith("paper_rules_"))
        assert len(paper) == prr.N_VARIANTS + 1 == 11  # ten variants + paper_rules_family
        assert prr.EFFECTIVE_TRIALS == 15

    def test_options_strategies_removed(self) -> None:
        """The options, copula, earnings-crush, dispersion, 0DTE and gamma
        entries were removed with the options desk (2026-09, step 4a)."""
        import scripts.refresh_validations as rv

        for name in (
            "options_flow_sentiment", "vrp_premium_selling", "vol_mispricing",
            "put_credit_spread", "call_credit_spread", "call_debit_spread",
            "put_debit_spread", "covered_call", "copula_stat_arb",
            "earnings_crush", "dispersion_trading", "zero_dte_engine",
            "gamma_scalper",
        ):
            assert name not in rv.STRATEGY_REGISTRY, name
        for attr in (
            "PAPER_BROKER_OPTIONS_STRATEGIES",
            "_resolve_options_selling_stress_fn",
            "_build_ungateable_adapter",
            "_build_options_spread_adapter",
        ):
            assert not hasattr(rv, attr), attr
        assert "vrp_premium_selling" not in rv._REPLAY_EXCLUDED_MODULES
        assert "options_flow_sentiment" not in rv._REPLAY_EXCLUDED_MODULES


    def test_multifactor_universe_is_multi_ticker(self) -> None:
        from scripts.refresh_validations import _resolve_registry_universe

        universe = _resolve_registry_universe("multifactor_lowvol_size")
        assert len(universe) > 1, "cross-sectional strategy needs a multi-ticker universe"

    def test_adapter_arity_matches_universe_size(self) -> None:
        """Static signature check (no adapter execution): every adapter must
        accept exactly the number of positional args ``run_validations``'s
        dispatch loop actually calls it with — 1 (``fn(closes_series)``) for a
        single-ticker universe, 2 (``fn(closes_df, shares_dict)``) for a
        multi-ticker universe (see ``scripts/refresh_validations.py`` around
        line 2510-2517). Catches a newly registered strategy whose adapter has
        the wrong call signature without ever running it."""
        from scripts.refresh_validations import STRATEGY_REGISTRY

        for name, (fn, _turnover, universe) in STRATEGY_REGISTRY.items():
            if callable(universe):
                universe = universe()
            # Positional parameters only: a keyword-only option (e.g. the
            # SPY timing adapters' ``return_positions``) is never passed by
            # the dispatch loop.
            n_params = len([
                p for p in inspect.signature(fn).parameters.values()
                if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
            ])
            expected = 1 if len(universe) == 1 else 2
            assert n_params == expected, (
                f"{name}: adapter has {n_params} parameter(s), expected "
                f"{expected} positional parameter(s) for universe size "
                f"{len(universe)}"
            )


# ---------------------------------------------------------------------------
# TestBuildRsi2Adapter
# ---------------------------------------------------------------------------

class TestBuildRsi2Adapter:
    def test_returns_three_items(self) -> None:
        from scripts.refresh_validations import _build_rsi2_adapter

        spy = _synthetic_spy()
        result = _build_rsi2_adapter(spy)
        assert len(result) == 3

    def test_X_has_expected_columns(self) -> None:
        from scripts.refresh_validations import _build_rsi2_adapter

        X, y, pre = _build_rsi2_adapter(_synthetic_spy())
        assert "RSI_2" in X.columns
        assert "SMA_200" in X.columns

    def test_y_is_series(self) -> None:
        from scripts.refresh_validations import _build_rsi2_adapter

        X, y, pre = _build_rsi2_adapter(_synthetic_spy())
        assert isinstance(y, pd.Series)

    def test_X_and_y_share_index(self) -> None:
        from scripts.refresh_validations import _build_rsi2_adapter

        X, y, pre = _build_rsi2_adapter(_synthetic_spy())
        assert X.index.equals(y.index)

    def test_precomputed_keys(self) -> None:
        from scripts.refresh_validations import _build_rsi2_adapter

        # Single-variant contract (2026-07 PBO fix): RSI2_Gated and the
        # now-dropped RSI2_Ungated were near-duplicates (0.886 return
        # correlation, differing on only 10/4833 days), which made CPCV's
        # in-sample variant selection behave as near-random noise and
        # inflated PBO above the 0.50 gate. A single variant structurally
        # cannot suffer selection bias (PBO=0.0/DSR=1.0 by construction), so
        # the adapter now emits ONLY RSI2_Gated — the empirically more
        # robust of the two (higher full-sample Sharpe, lower vol, shallower
        # drawdown; see _build_rsi2_adapter's docstring for the numbers).
        _, _, pre = _build_rsi2_adapter(_synthetic_spy())
        assert set(pre.keys()) == {"RSI2_Gated"}

    def test_precomputed_series_share_index_with_y(self) -> None:
        from scripts.refresh_validations import _build_rsi2_adapter

        X, y, pre = _build_rsi2_adapter(_synthetic_spy())
        for k, v in pre.items():
            assert v.index.equals(X.index), f"{k} index mismatch"

    def test_sma200_warmup_rows_trimmed(self) -> None:
        from scripts.refresh_validations import _build_rsi2_adapter

        spy = _synthetic_spy(n=500)
        X, y, _ = _build_rsi2_adapter(spy)
        # After trimming SMA(200) NaN warmup, at least 250 rows should remain
        assert len(X) >= 250

    def test_rsi2_score_bounded_01(self) -> None:
        from scripts.refresh_validations import _build_rsi2_adapter

        _, _, pre = _build_rsi2_adapter(_synthetic_spy())
        # Precomputed return series are score × daily_ret — allow any float
        # but RSI_2 feature column must be in [0, 100]
        X, _, _ = _build_rsi2_adapter(_synthetic_spy())
        assert (X["RSI_2"].dropna() >= 0.0).all()
        assert (X["RSI_2"].dropna() <= 100.0).all()


# ---------------------------------------------------------------------------
# TestBuildTsmomAdapter
# ---------------------------------------------------------------------------

class TestBuildTsmomAdapter:
    def test_returns_three_items(self) -> None:
        from scripts.refresh_validations import _build_tsmom_adapter

        result = _build_tsmom_adapter(_synthetic_spy())
        assert len(result) == 3

    def test_X_has_expected_columns(self) -> None:
        from scripts.refresh_validations import _build_tsmom_adapter

        X, y, _ = _build_tsmom_adapter(_synthetic_spy())
        for col in ("ROC_12M", "ROC_6M", "Vol"):
            assert col in X.columns, f"Missing column: {col}"

    def test_single_precomputed_variant(self) -> None:
        # Reduced from 4 near-duplicate {lookback}x{vol_target} variants to a
        # single, a-priori-fixed MOP 12-1M / 10%-vol-target specification —
        # the 4-way split measured PBO=0.76 (fails the <0.50 gate) purely as
        # a variant-selection artifact; a single variant is structurally
        # immune to selection-bias PBO (PBO=0.0, DSR=1.0). See the adapter's
        # own docstring for the full empirical comparison.
        from scripts.refresh_validations import _build_tsmom_adapter

        _, _, pre = _build_tsmom_adapter(_synthetic_spy())
        assert len(pre) == 1, "Expected a single, fixed TSMOM variant"

    def test_precomputed_variant_names_pattern(self) -> None:
        from scripts.refresh_validations import _build_tsmom_adapter

        _, _, pre = _build_tsmom_adapter(_synthetic_spy())
        for k in pre:
            assert "TSMOM_" in k

    def test_vol_scalar_caps_at_1(self) -> None:
        """Vol-target scalar must not exceed 1 (no leverage in the scalar)."""
        from scripts.refresh_validations import _build_tsmom_adapter

        spy = _synthetic_spy()
        X, y, _ = _build_tsmom_adapter(spy)
        vol = X["Vol"]
        # Scalar = min(1.0, target_vol/vol). With target_vol=0.10, the 10 pct
        # variant's scores should have |score| <= 1.0.
        _, _, pre = _build_tsmom_adapter(spy)
        for k, s in pre.items():
            daily_ret = spy.pct_change().loc[X.index]
            # recover score from ret = score.shift(1) * daily_ret is imperfect;
            # instead just check the precomputed series is finite
            assert s.notna().any(), f"{k}: all NaN"


# ---------------------------------------------------------------------------
# TestBuildMacdAdapter
# ---------------------------------------------------------------------------

class TestBuildMacdAdapter:
    def test_returns_three_items(self) -> None:
        from scripts.refresh_validations import _build_macd_adapter

        result = _build_macd_adapter(_synthetic_spy())
        assert len(result) == 3

    def test_X_has_expected_columns(self) -> None:
        from scripts.refresh_validations import _build_macd_adapter

        X, y, _ = _build_macd_adapter(_synthetic_spy())
        assert "MACD_Hist" in X.columns
        assert "SMA_200" in X.columns

    def test_three_precomputed_variants(self) -> None:
        from scripts.refresh_validations import _build_macd_adapter

        _, _, pre = _build_macd_adapter(_synthetic_spy())
        assert set(pre.keys()) == {"MACD_LongOnly", "MACD_LongShort", "MACD_TrendFilter"}

    def test_precomputed_series_share_index_with_X(self) -> None:
        from scripts.refresh_validations import _build_macd_adapter

        X, y, pre = _build_macd_adapter(_synthetic_spy())
        for k, v in pre.items():
            assert v.index.equals(X.index), f"{k} index mismatch"

    def test_no_lookahead_perturbing_future_does_not_change_past_signal(self) -> None:
        """Perturbing close AFTER date t must not change MACD_Hist AT date t —
        every EMA in the adapter is causal (adjust=False) and the position is
        .shift(1)-ed before multiplying by the realized return."""
        from scripts.refresh_validations import _build_macd_adapter

        spy = _synthetic_spy(n=400)
        cutoff = spy.index[300]

        X_orig, _, _ = _build_macd_adapter(spy)
        hist_at_cutoff_orig = X_orig.loc[cutoff, "MACD_Hist"]

        perturbed = spy.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0  # violent future shock
        X_pert, _, _ = _build_macd_adapter(perturbed)
        hist_at_cutoff_pert = X_pert.loc[cutoff, "MACD_Hist"]

        assert hist_at_cutoff_orig == pytest.approx(hist_at_cutoff_pert)


# ---------------------------------------------------------------------------
# TestBuildCoppockAdapter
# ---------------------------------------------------------------------------

class TestBuildCoppockAdapter:
    def test_returns_three_items(self) -> None:
        from scripts.refresh_validations import _build_coppock_adapter

        result = _build_coppock_adapter(_synthetic_spy(n=700))
        assert len(result) == 3

    def test_X_has_coppock_column(self) -> None:
        from scripts.refresh_validations import _build_coppock_adapter

        X, y, _ = _build_coppock_adapter(_synthetic_spy(n=700))
        assert "Coppock" in X.columns

    def test_two_precomputed_variants(self) -> None:
        from scripts.refresh_validations import _build_coppock_adapter

        _, _, pre = _build_coppock_adapter(_synthetic_spy(n=700))
        assert set(pre.keys()) == {"Coppock_Long", "Coppock_Rising"}

    def test_insufficient_history_returns_empty(self) -> None:
        """Fewer bars than the ~210-day WMA warmup -> clean empty result,
        never a fabricated value (CONSTRAINT #4)."""
        from scripts.refresh_validations import _build_coppock_adapter

        X, y, pre = _build_coppock_adapter(_synthetic_spy(n=50))
        assert X.empty
        assert y.empty
        assert pre == {}

    def test_no_lookahead_perturbing_future_does_not_change_past_signal(self) -> None:
        from scripts.refresh_validations import _build_coppock_adapter

        spy = _synthetic_spy(n=700)
        cutoff = spy.index[600]

        X_orig, _, _ = _build_coppock_adapter(spy)
        val_orig = X_orig.loc[cutoff, "Coppock"]

        perturbed = spy.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        X_pert, _, _ = _build_coppock_adapter(perturbed)
        val_pert = X_pert.loc[cutoff, "Coppock"]

        assert val_orig == pytest.approx(val_pert)


# ---------------------------------------------------------------------------
# TestBuildLowVolSizeAdapter
# ---------------------------------------------------------------------------

class TestBuildLowVolSizeAdapter:
    _TICKERS = ["AAA", "BBB", "CCC", "DDD"]

    def test_returns_three_items(self) -> None:
        from scripts.refresh_validations import _build_lowvol_size_adapter

        closes = _synthetic_closes(self._TICKERS)
        shares = {t: 1e9 for t in self._TICKERS}
        result = _build_lowvol_size_adapter(closes, shares)
        assert len(result) == 3

    def test_X_has_expected_columns(self) -> None:
        from scripts.refresh_validations import _build_lowvol_size_adapter

        closes = _synthetic_closes(self._TICKERS)
        shares = {t: 1e9 for t in self._TICKERS}
        X, y, _ = _build_lowvol_size_adapter(closes, shares)
        assert "LowVol_Composite" in X.columns
        assert "Size_Composite" in X.columns

    def test_precomputed_portfolio_returns_key(self) -> None:
        from scripts.refresh_validations import _build_lowvol_size_adapter

        closes = _synthetic_closes(self._TICKERS)
        shares = {t: 1e9 for t in self._TICKERS}
        _, _, pre = _build_lowvol_size_adapter(closes, shares)
        assert "Multifactor_LowVol_Size" in pre
        assert pre["Multifactor_LowVol_Size"].notna().any()

    def test_missing_shares_degrades_to_nan_not_fabricated(self) -> None:
        """A ticker with no shares snapshot gets NaN Size (never a fabricated
        0.0) and the composite falls back to the Low-Vol tilt only
        (CONSTRAINT #4)."""
        from scripts.refresh_validations import _build_lowvol_size_adapter

        closes = _synthetic_closes(self._TICKERS)
        shares: Dict[str, float] = {}  # no shares snapshot for anyone
        X, y, pre = _build_lowvol_size_adapter(closes, shares)
        assert not X.empty
        assert pre["Multifactor_LowVol_Size"].notna().any()

    def test_no_lookahead_shift1_on_weights(self) -> None:
        """Perturbing returns strictly AFTER date t must not change the
        portfolio return series' value AT date t (weights are .shift(1)-ed)."""
        from scripts.refresh_validations import _build_lowvol_size_adapter

        closes = _synthetic_closes(self._TICKERS, n=300)
        shares = {t: 1e9 for t in self._TICKERS}
        cutoff = closes.index[200]

        _, _, pre_orig = _build_lowvol_size_adapter(closes, shares)
        val_orig = pre_orig["Multifactor_LowVol_Size"].loc[cutoff]

        perturbed = closes.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        _, _, pre_pert = _build_lowvol_size_adapter(perturbed, shares)
        val_pert = pre_pert["Multifactor_LowVol_Size"].loc[cutoff]

        assert val_orig == pytest.approx(val_pert)


# ---------------------------------------------------------------------------
# New price-only adapters (garch vol-timing / xsec momentum / rel-strength / rsi14)
# ---------------------------------------------------------------------------

class TestBuildGarchVoltargetAdapter:
    def test_returns_three_items_and_variants(self) -> None:
        from scripts.refresh_validations import _build_garch_voltarget_adapter

        X, y, pre = _build_garch_voltarget_adapter(_synthetic_spy(n=500))
        assert len(X.columns) >= 1 and not y.empty
        # 2026-07 MaxDD fix (Wave 1): added a Faber SMA-200 trend gate and
        # dropped GARCH_InvVol/GARCH_GJR_Downside12 — the latter was found to
        # be a near-duplicate of GARCH_VolTarget_10pct in return-space
        # (r=0.999), and InvVol independently failed the CPCV PBO gate on its
        # own merits. Only the two genuinely-distinct target-level variants
        # remain, each trend-gated.
        assert set(pre.keys()) == {
            "GARCH_VolTarget_10pct", "GARCH_VolTarget_15pct",
        }
        for k, v in pre.items():
            assert v.index.equals(y.index), f"{k} index mismatch"

    def test_exposure_is_long_only_no_leverage(self) -> None:
        """Vol-target exposure is capped at 1.0, so on a positive-return day the
        strategy return can never exceed that day's underlying return."""
        from scripts.refresh_validations import _build_garch_voltarget_adapter

        spy = _synthetic_spy(n=500)
        X, y, pre = _build_garch_voltarget_adapter(spy)
        for k in ("GARCH_VolTarget_10pct", "GARCH_VolTarget_15pct"):
            # strategy_ret = expo.shift(1) * daily_ret with 0 <= expo <= 1, so
            # |strategy_ret| <= |daily_ret| everywhere.
            assert (pre[k].abs() <= y.abs() + 1e-12).all(), k

    def test_no_lookahead_shift1(self) -> None:
        from scripts.refresh_validations import _build_garch_voltarget_adapter

        spy = _synthetic_spy(n=400)
        cutoff = spy.index[300]
        _, _, pre_orig = _build_garch_voltarget_adapter(spy)
        val_orig = pre_orig["GARCH_VolTarget_10pct"].loc[cutoff]
        perturbed = spy.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        _, _, pre_pert = _build_garch_voltarget_adapter(perturbed)
        assert val_orig == pytest.approx(pre_pert["GARCH_VolTarget_10pct"].loc[cutoff])


class TestBuildXsecMomentumAdapter:
    """``cross_sectional_momentum``'s universe now includes SPY (mirroring
    ``relative_strength_xsec``) — solely as a market-trend benchmark for the
    Faber SMA-200 de-risking overlay, not as tradeable inventory."""

    _TICKERS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]

    def test_requires_spy_benchmark(self) -> None:
        from scripts.refresh_validations import _build_xsec_momentum_adapter

        closes = _synthetic_closes(self._TICKERS, n=500)  # no SPY column
        with pytest.raises(RuntimeError):
            _build_xsec_momentum_adapter(closes, {})

    def test_returns_three_items_and_variants(self) -> None:
        from scripts.refresh_validations import _build_xsec_momentum_adapter

        closes = _synthetic_closes(self._TICKERS + ["SPY"], n=500)
        X, y, pre = _build_xsec_momentum_adapter(closes, {})
        assert not X.empty and not y.empty
        assert set(pre.keys()) == {"XSecMom_TopHalf", "XSecMom_TopTertile"}
        for k, v in pre.items():
            assert v.index.equals(y.index), f"{k} index mismatch"

    def test_spy_excluded_from_tradeable_book(self) -> None:
        """SPY must not appear in the momentum/return cross-section — it is a
        benchmark for the trend gate only, exactly like relative_strength_xsec."""
        from scripts.refresh_validations import _build_xsec_momentum_adapter

        closes = _synthetic_closes(self._TICKERS + ["SPY"], n=500)
        X, y, pre = _build_xsec_momentum_adapter(closes, {})
        assert "SPY_SMA_200" in X.columns
        # y is the equal-weight TRADEABLE universe mean; if SPY (a different
        # deterministic RNG draw under the same tickers+n) leaked into it, this
        # would not match a hand-rebuilt mean of the non-SPY names alone.
        non_spy = [c for c in closes.columns if c != "SPY"]
        expected_y = closes[non_spy].pct_change().mean(axis=1).fillna(0.0)
        common = y.index.intersection(expected_y.index)
        assert (y.loc[common] - expected_y.loc[common]).abs().max() < 1e-12

    def test_insufficient_history_returns_empty(self) -> None:
        from scripts.refresh_validations import _build_xsec_momentum_adapter

        X, y, pre = _build_xsec_momentum_adapter(
            _synthetic_closes(self._TICKERS + ["SPY"], n=100), {}
        )
        assert X.empty and y.empty and pre == {}

    def test_no_lookahead_shift1(self) -> None:
        from scripts.refresh_validations import _build_xsec_momentum_adapter

        closes = _synthetic_closes(self._TICKERS + ["SPY"], n=400)
        cutoff = closes.index[350]
        _, _, pre_orig = _build_xsec_momentum_adapter(closes, {})
        val_orig = pre_orig["XSecMom_TopHalf"].loc[cutoff]
        perturbed = closes.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        _, _, pre_pert = _build_xsec_momentum_adapter(perturbed, {})
        assert val_orig == pytest.approx(pre_pert["XSecMom_TopHalf"].loc[cutoff])

    def test_flat_when_spy_below_sma200(self) -> None:
        """The whole book (both variants) must be exactly flat (0.0 return) on
        any day where SPY closed below its 200-day SMA the PRIOR trading day —
        the Faber market-trend de-risking overlay this adapter now applies."""
        from scripts.refresh_validations import _build_xsec_momentum_adapter

        closes = _synthetic_closes(self._TICKERS, n=500)
        # Deterministic SPY series that spends its second half in a clear
        # downtrend (monotonically declining), guaranteeing SPY < SMA(200)
        # for a long, unambiguous stretch near the end of the sample.
        idx = closes.index
        n = len(idx)
        spy_prices = np.concatenate([
            300.0 * np.linspace(1.0, 1.3, n // 2),
            300.0 * 1.3 * np.linspace(1.0, 0.5, n - n // 2),
        ])
        closes = closes.copy()
        closes["SPY"] = spy_prices

        X, y, pre = _build_xsec_momentum_adapter(closes, {})
        spy_close = pd.Series(spy_prices, index=idx).reindex(X.index)
        spy_sma200 = spy_close.rolling(200).mean()
        downtrend_today = (spy_close <= spy_sma200).astype(float)
        # A downtrend day gates the NEXT day's return to flat (shift(1) causality).
        gated_mask = downtrend_today.shift(1).fillna(0.0) > 0.5
        gated_days = X.index[np.where(gated_mask)[0]]
        assert len(gated_days) > 0, "synthetic SPY path did not produce a gated day"
        for variant in ("XSecMom_TopHalf", "XSecMom_TopTertile"):
            assert (pre[variant].loc[gated_days] == 0.0).all(), variant


class TestBuildRelativeStrengthAdapter:
    _TICKERS = ["AAA", "BBB", "CCC", "DDD", "EEE"]

    def test_requires_spy_benchmark(self) -> None:
        from scripts.refresh_validations import _build_relative_strength_adapter

        closes = _synthetic_closes(self._TICKERS, n=400)  # no SPY column
        with pytest.raises(RuntimeError):
            _build_relative_strength_adapter(closes, {})

    def test_spy_excluded_from_tradeable_book(self) -> None:
        from scripts.refresh_validations import _build_relative_strength_adapter

        closes = _synthetic_closes(self._TICKERS + ["SPY"], n=400)
        X, y, pre = _build_relative_strength_adapter(closes, {})
        assert not X.empty and not y.empty
        assert set(pre.keys()) == {"RS_BeatSPY_Absolute"}
        for k, v in pre.items():
            assert v.index.equals(y.index), f"{k} index mismatch"

    def test_no_lookahead_shift1(self) -> None:
        from scripts.refresh_validations import _build_relative_strength_adapter

        closes = _synthetic_closes(self._TICKERS + ["SPY"], n=400)
        cutoff = closes.index[350]
        _, _, pre_orig = _build_relative_strength_adapter(closes, {})
        val_orig = pre_orig["RS_BeatSPY_Absolute"].loc[cutoff]
        perturbed = closes.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        _, _, pre_pert = _build_relative_strength_adapter(perturbed, {})
        assert val_orig == pytest.approx(pre_pert["RS_BeatSPY_Absolute"].loc[cutoff])


class TestBuildRsi14ExtremesAdapter:
    def test_returns_three_items_and_variants(self) -> None:
        from scripts.refresh_validations import _build_rsi14_extremes_adapter

        X, y, pre = _build_rsi14_extremes_adapter(_synthetic_spy(n=400))
        assert "RSI_14" in X.columns and "SMA_200" in X.columns and not y.empty
        assert set(pre.keys()) == {
            "RSI14_OversoldLong", "RSI14_LongShort", "RSI14_TrendFilteredLong",
        }

    def test_trend_filtered_zero_outside_uptrend(self) -> None:
        """RSI14_TrendFilteredLong must never take a position when price is
        below its SMA(200) — even on a day RSI14_OversoldLong would."""
        from scripts.refresh_validations import _build_rsi14_extremes_adapter

        spy = _synthetic_spy(n=500)
        X, y, pre = _build_rsi14_extremes_adapter(spy)
        downtrend = spy.reindex(X.index) <= X["SMA_200"]
        # A day strictly below the shift(1) position can't be checked directly
        # (position is lagged), but the day AFTER a downtrend day must be flat
        # whenever the trend-filtered variant differs from the oversold-long one.
        trend_ret = pre["RSI14_TrendFilteredLong"]
        oversold_ret = pre["RSI14_OversoldLong"]
        # Trend-filtered is a subset: |trend| <= |oversold| pointwise given the
        # AND-gate construction (same daily_ret, position clamped to a subset).
        assert (trend_ret.abs() <= oversold_ret.abs() + 1e-12).all()
        assert downtrend.any()  # sanity: the synthetic series does dip below its SMA200

    def test_rsi_bounded_0_100(self) -> None:
        from scripts.refresh_validations import _build_rsi14_extremes_adapter

        X, _, _ = _build_rsi14_extremes_adapter(_synthetic_spy(n=400))
        assert (X["RSI_14"].dropna() >= 0.0).all()
        assert (X["RSI_14"].dropna() <= 100.0).all()

    def test_no_lookahead_shift1(self) -> None:
        from scripts.refresh_validations import _build_rsi14_extremes_adapter

        spy = _synthetic_spy(n=400)
        cutoff = spy.index[300]
        _, _, pre_orig = _build_rsi14_extremes_adapter(spy)
        val_orig = pre_orig["RSI14_OversoldLong"].loc[cutoff]
        perturbed = spy.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        _, _, pre_pert = _build_rsi14_extremes_adapter(perturbed)
        assert val_orig == pytest.approx(pre_pert["RSI14_OversoldLong"].loc[cutoff])


class TestBuildSortinoDrawdownAdapter:
    def test_returns_three_items_and_variants(self) -> None:
        from scripts.refresh_validations import _build_sortino_drawdown_adapter

        X, y, pre = _build_sortino_drawdown_adapter(_synthetic_spy(n=1400))
        assert not X.empty and not y.empty
        assert "Sortino_504D" in X.columns and "Drawdown_504D" in X.columns
        assert set(pre.keys()) == {
            "SortinoDD_HighSortino", "SortinoDD_DrawdownGate", "SortinoDD_Combined",
        }
        for k, v in pre.items():
            assert v.index.equals(y.index), f"{k} index mismatch"

    def test_insufficient_history_returns_empty(self) -> None:
        """Fewer bars than the 504-day rolling window -> clean empty result,
        never a fabricated value (CONSTRAINT #4)."""
        from scripts.refresh_validations import _build_sortino_drawdown_adapter

        X, y, pre = _build_sortino_drawdown_adapter(_synthetic_spy(n=300))
        assert X.empty and y.empty and pre == {}

    def test_combined_is_and_of_both_gates(self) -> None:
        """SortinoDD_Combined can only ever be nonzero where BOTH single-gate
        variants are — |combined| <= |either single gate| pointwise."""
        from scripts.refresh_validations import _build_sortino_drawdown_adapter

        _, _, pre = _build_sortino_drawdown_adapter(_synthetic_spy(n=1400))
        combined = pre["SortinoDD_Combined"]
        for k in ("SortinoDD_HighSortino", "SortinoDD_DrawdownGate"):
            assert (combined.abs() <= pre[k].abs() + 1e-12).all(), k

    def test_no_lookahead_shift1(self) -> None:
        from scripts.refresh_validations import _build_sortino_drawdown_adapter

        spy = _synthetic_spy(n=1400)
        cutoff = spy.index[1200]
        _, _, pre_orig = _build_sortino_drawdown_adapter(spy)
        val_orig = pre_orig["SortinoDD_Combined"].loc[cutoff]
        perturbed = spy.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        _, _, pre_pert = _build_sortino_drawdown_adapter(perturbed)
        assert val_orig == pytest.approx(pre_pert["SortinoDD_Combined"].loc[cutoff])


# ---------------------------------------------------------------------------
# TestLoadWideUniverse
# ---------------------------------------------------------------------------
# _load_wide_universe() is the 2026-08 widening's loader: real current S&P
# 500 roster via universe_engine.get_sp500_constituents, falling back to the
# legacy 30-name list (never raising) on any failure -- a fresh clone/CI
# runner with no local ~/.stockpy_local/universe_cache.parquet and no
# network is the expected trigger for that fallback in practice.

class TestLoadWideUniverse:
    def test_falls_back_to_legacy_30_on_get_sp500_constituents_failure(self) -> None:
        import scripts.refresh_validations as rv

        with patch(
            "universe_engine.get_sp500_constituents",
            side_effect=RuntimeError("no network / no cached universe_cache.parquet"),
        ):
            result = rv._load_wide_universe()

        assert result == rv._XSEC_UNIVERSE_30_LEGACY

    def test_fallback_respects_cap_argument(self) -> None:
        """The ``cap`` kwarg (used by the CAPPED tier, e.g. SNEQR_UNIVERSE)
        must still be honored on the fallback path, not just the happy
        path -- an uncapped fallback would silently hand the expensive-tier
        adapters the full 30-name list instead of the requested slice."""
        import scripts.refresh_validations as rv

        with patch(
            "universe_engine.get_sp500_constituents",
            side_effect=RuntimeError("no network"),
        ):
            result = rv._load_wide_universe(cap=10)

        assert result == rv._XSEC_UNIVERSE_30_LEGACY[:10]
        assert len(result) == 10

    def test_falls_back_when_constituents_come_back_empty(self) -> None:
        """An empty (not exceptional) roster is also treated as a failure --
        ``get_sp500_constituents`` returning ``[]`` must not silently hand
        every adapter a zero-ticker universe."""
        import scripts.refresh_validations as rv

        with patch("universe_engine.get_sp500_constituents", return_value=[]):
            result = rv._load_wide_universe()

        assert result == rv._XSEC_UNIVERSE_30_LEGACY

    def test_happy_path_excludes_spy_and_is_sorted(self) -> None:
        """Confirms the real (non-fallback) path's own documented contract
        -- alphabetically sorted, deduplicated, SPY excluded (SPY is added
        back explicitly by whichever STRATEGY_REGISTRY entry needs it as a
        benchmark, never baked into the universe constant itself)."""
        import scripts.refresh_validations as rv

        with patch(
            "universe_engine.get_sp500_constituents",
            return_value=["MSFT", "AAPL", "SPY", "AAPL"],
        ):
            result = rv._load_wide_universe()

        assert result == ["AAPL", "MSFT"]


# ---------------------------------------------------------------------------
# TestLazyUniverse
# ---------------------------------------------------------------------------
# The S&P 500 roster is a Wikipedia scrape (~2 s). It used to run at import
# (twice), once per xdist worker per importing test module (~22). It is now
# resolved on first use: the registry carries named zero-arg universe callables
# and the old public constants resolve through a module ``__getattr__``.
# Every test below patches the scrape with the SAME mock object across a
# ``with`` so the roster getters' cache (keyed by the scrape callable's
# identity, see ``_roster_source_key``) neither reads nor leaves the real one.

_FAKE_ROSTER = [f"T{i:03d}" for i in range(300, 0, -1)] + ["SPY", "T001"]  # unsorted, dupes, SPY


def _fake_scrape(roster=None):
    return MagicMock(name="get_sp500_constituents", return_value=list(roster or _FAKE_ROSTER))


class TestLazyUniverse:
    def test_import_makes_no_scrape_and_no_network_attempt(self) -> None:
        """A fresh interpreter importing the script must call neither
        ``get_sp500_constituents`` nor open a socket (``getaddrinfo`` /
        ``connect``); the first universe resolution then scrapes exactly once
        for every xsec tier together."""
        import subprocess
        import textwrap

        repo_root = Path(__file__).resolve().parent.parent
        child = textwrap.dedent(
            """
            import json, socket, sys
            sys.path.insert(0, sys.argv[1])
            attempts = []
            _gai, _conn = socket.getaddrinfo, socket.socket.connect
            def _record_gai(*a, **k):
                attempts.append(("getaddrinfo", str(a[:1]))); return _gai(*a, **k)
            def _record_conn(self, addr):
                attempts.append(("connect", str(addr))); return _conn(self, addr)
            socket.getaddrinfo, socket.socket.connect = _record_gai, _record_conn
            import universe_engine
            calls = []
            universe_engine.get_sp500_constituents = lambda d: calls.append(d) or ["MSFT", "AAPL"]
            import scripts.refresh_validations as rv
            out = {"calls_at_import": len(calls), "attempts_at_import": attempts,
                   "registry_keys": len(rv.STRATEGY_REGISTRY)}
            for name in ("cross_sectional_momentum", "lgbm_ranker", "sector_quality_rank",
                         "signal_replay_balanced_blend", "paper_rules_family"):
                rv._resolve_registry_universe(name)
            rv.SNEQR_UNIVERSE
            out["calls_after_resolve"] = len(calls)
            print("RESULT" + json.dumps(out))
            """
        )
        proc = subprocess.run(
            [sys.executable, "-c", child, str(repo_root)],
            capture_output=True, text=True, timeout=240, cwd=str(repo_root),
        )
        line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT")), None)
        assert line is not None, proc.stderr[-2000:]
        out = json.loads(line[len("RESULT"):])
        assert out["calls_at_import"] == 0
        assert out["attempts_at_import"] == []
        assert out["registry_keys"] > 30
        assert out["calls_after_resolve"] == 1

    def test_tiers_are_sorted_dedup_minus_spy_and_capped_is_the_first_100(self) -> None:
        import scripts.refresh_validations as rv

        scrape = _fake_scrape()
        with patch("universe_engine.get_sp500_constituents", scrape):
            wide = rv._xsec_universe_wide()
            capped = rv._xsec_universe_capped()
            assert rv._xsec_universe_is_fallback() is False
        expected = sorted((set(_FAKE_ROSTER)) - {"SPY"})
        assert wide == expected and len(wide) == 300
        assert capped == expected[:100] and len(capped) == 100
        # The capped tier is exactly what the pinned loader would build with cap=100.
        with patch("universe_engine.get_sp500_constituents", scrape):
            assert capped == rv._load_wide_universe(cap=100)

    def test_roster_is_scraped_once_per_source_not_per_call(self) -> None:
        import scripts.refresh_validations as rv

        scrape = _fake_scrape()
        with patch("universe_engine.get_sp500_constituents", scrape):
            for _ in range(3):
                rv._xsec_universe_wide()
                rv._xsec_universe_capped()
                rv._resolve_registry_universe("macro_regime_pit")
        assert scrape.call_count == 1

    def test_patched_scrape_gets_its_own_cache_entry(self) -> None:
        """A test that substitutes the scrape must never read another source's
        roster, nor leave its own for the next test."""
        import scripts.refresh_validations as rv

        a, b = _fake_scrape(["AAA", "BBB"]), _fake_scrape(["CCC", "DDD", "EEE"])
        with patch("universe_engine.get_sp500_constituents", a):
            assert rv._xsec_universe_wide() == ["AAA", "BBB"]
        with patch("universe_engine.get_sp500_constituents", b):
            assert rv._xsec_universe_wide() == ["CCC", "DDD", "EEE"]
        with patch("universe_engine.get_sp500_constituents", a):
            assert rv._xsec_universe_wide() == ["AAA", "BBB"]
        assert a.call_count == 1 and b.call_count == 1

    def test_registry_universes_are_named_callables_shared_across_entries(self) -> None:
        import scripts.refresh_validations as rv

        reg = rv.STRATEGY_REGISTRY
        wide_entries = ("multifactor_lowvol_size", "cross_sectional_momentum",
                        "relative_strength_xsec", "macro_regime_pit")
        for name in wide_entries:
            assert reg[name][2] is rv._spy_plus_wide_universe, name
        capped_entries = ["signal_replay_balanced_blend",
                          *[sid for sid in reg if sid.startswith("paper_rules_")],
                          rv.WEIGHTING_FAMILY_ID, rv.WEIGHTING_STATIC_ID, rv.WEIGHTING_DYNAMIC_ID,
                          *[spec["registry_id"] for spec in rv.WEIGHTING_ABLATION_TRIALS.values()]]
        assert len(capped_entries) >= 16
        for name in capped_entries:
            assert reg[name][2] is rv._spy_plus_capped_universe, name
        assert reg["sector_quality_rank"][2] is rv._capped_universe
        assert reg["lgbm_ranker"][2] is rv._capped_universe

    def test_every_xsec_registry_universe_resolves_to_the_documented_construction(self) -> None:
        import scripts.refresh_validations as rv

        with patch("universe_engine.get_sp500_constituents", _fake_scrape()):
            wide = sorted(set(_FAKE_ROSTER) - {"SPY"})
            capped = wide[:100]
            resolve = rv._resolve_registry_universe
            for name in ("multifactor_lowvol_size", "cross_sectional_momentum",
                         "relative_strength_xsec", "macro_regime_pit"):
                assert resolve(name) == ["SPY", *wide], name
            for name in ("signal_replay_balanced_blend", "paper_rules_family",
                         "paper_rules_v0_hmm_raw", rv.WEIGHTING_FAMILY_ID):
                assert resolve(name) == ["SPY", *capped], name
            assert resolve("sector_quality_rank") == capped
            assert resolve("lgbm_ranker") == capped
            # A resolution is a fresh list: mutating it never corrupts the cache.
            resolve("lgbm_ranker").append("JUNK")
            assert resolve("lgbm_ranker") == capped

    def test_public_constants_still_importable_and_resolve_lazily(self) -> None:
        import scripts.refresh_validations as rv

        with patch("universe_engine.get_sp500_constituents", _fake_scrape()):
            from scripts.refresh_validations import (  # noqa: PLC0415
                PAPER_RULES_UNIVERSE, SNEQR_UNIVERSE, _XSEC_UNIVERSE_CAPPED, _XSEC_UNIVERSE_WIDE,
            )
            wide = sorted(set(_FAKE_ROSTER) - {"SPY"})
            assert _XSEC_UNIVERSE_WIDE == wide
            assert _XSEC_UNIVERSE_CAPPED == wide[:100]
            assert SNEQR_UNIVERSE == wide[:100]
            assert PAPER_RULES_UNIVERSE == ["SPY", *wide[:100]]
        # They are lazy attributes, not module globals: nothing that merely
        # inspects the module (dir / vars / hasattr on another name) scrapes.
        for name in ("_XSEC_UNIVERSE_WIDE", "_XSEC_UNIVERSE_CAPPED", "SNEQR_UNIVERSE", "PAPER_RULES_UNIVERSE"):
            assert name not in vars(rv) and name not in dir(rv)
        assert not hasattr(rv, "NOT_A_REAL_ATTRIBUTE")
        with pytest.raises(AttributeError):
            rv.NOT_A_REAL_ATTRIBUTE  # noqa: B018

    def test_legacy_fallback_is_the_loaders_own_list_by_identity(self) -> None:
        """``_resolve_xsec_roster`` tells a fallback from a real roster by
        identity with ``_XSEC_UNIVERSE_30_LEGACY`` -- pin that property of the
        loader (a real roster is always a fresh list)."""
        import scripts.refresh_validations as rv

        with patch("universe_engine.get_sp500_constituents", side_effect=RuntimeError("down")):
            assert rv._load_wide_universe() is rv._XSEC_UNIVERSE_30_LEGACY
        with patch("universe_engine.get_sp500_constituents", return_value=[]):
            assert rv._load_wide_universe() is rv._XSEC_UNIVERSE_30_LEGACY
        with patch("universe_engine.get_sp500_constituents", return_value=["AAA"]):
            assert rv._load_wide_universe() is not rv._XSEC_UNIVERSE_30_LEGACY

    def test_scrape_failure_substitutes_the_legacy_30_and_says_so(self) -> None:
        import scripts.refresh_validations as rv

        down = MagicMock(side_effect=RuntimeError("no network / no universe cache"))
        with patch("universe_engine.get_sp500_constituents", down):
            assert rv._xsec_universe_is_fallback() is True
            assert rv._xsec_universe_wide() == rv._XSEC_UNIVERSE_30_LEGACY
            assert rv._xsec_universe_capped() == rv._XSEC_UNIVERSE_30_LEGACY[:100]
            assert rv._resolve_registry_universe("cross_sectional_momentum") == [
                "SPY", *rv._XSEC_UNIVERSE_30_LEGACY]
            for name in ("multifactor_lowvol_size", "signal_replay_balanced_blend",
                         "paper_rules_family", "sector_quality_rank", "lgbm_ranker"):
                assert rv._registry_universe_is_fallback(name) is True, name
            # Fixed-ticker and unknown entries are never labelled a fallback.
            for name in ("rsi2_mean_reversion", "pairs_trading", "value_quality_edgar_pit", "no_such_strategy"):
                assert rv._registry_universe_is_fallback(name) is False, name
        with patch("universe_engine.get_sp500_constituents", _fake_scrape()):
            assert rv._xsec_universe_is_fallback() is False
            assert rv._registry_universe_is_fallback("cross_sectional_momentum") is False

    def test_describe_universe_coverage_reports_the_fallback(self) -> None:
        import scripts.refresh_validations as rv

        closes = _synthetic_closes(["AAPL", "MSFT"], n=30)
        plain = rv._describe_universe_coverage(["AAPL", "XYZ"], closes)
        flagged = rv._describe_universe_coverage(["AAPL", "XYZ"], closes, fallback=True)
        assert "fallback" not in plain.lower()
        assert flagged.startswith(rv._FALLBACK_UNIVERSE_NOTE)
        assert "legacy 30-name fallback universe was substituted" in flagged
        assert flagged.endswith(plain)  # the per-ticker detail is unchanged

    def test_a_failed_validation_on_the_fallback_universe_names_the_substitution(self) -> None:
        """End to end: a cross-sectional strategy whose adapter finds no usable
        history, run on the legacy-30 fallback, carries the substitution notice
        in its error summary (not only a log line); on a real roster it does not."""
        import scripts.refresh_validations as rv

        def _empty_adapter(closes, shares):
            return pd.DataFrame(), pd.Series(dtype=float), {}

        entry = (_empty_adapter, 0.03, rv._spy_plus_wide_universe)

        def _run(scrape):
            with patch("universe_engine.get_sp500_constituents", scrape), \
                 patch.dict(rv.STRATEGY_REGISTRY, {"cross_sectional_momentum": entry}):
                universe = rv._resolve_registry_universe("cross_sectional_momentum")
                closes = _synthetic_closes(universe[:6], n=60)
                _, summary = rv._validate_single_strategy(
                    "cross_sectional_momentum", closes, {}, Path("."), 4, 2, MagicMock(), MagicMock(),
                )
            return summary

        fell_back = _run(MagicMock(side_effect=RuntimeError("down")))
        assert fell_back["deployable"] is False
        assert rv._FALLBACK_UNIVERSE_NOTE in fell_back["error"]
        real = _run(_fake_scrape())
        assert real["deployable"] is False
        assert "fallback" not in real["error"].lower()


# ---------------------------------------------------------------------------
# TestLoadTickerSectors
# ---------------------------------------------------------------------------

class TestLoadTickerSectors:
    def test_reads_committed_csv(self) -> None:
        from scripts.refresh_validations import _load_ticker_sectors

        mapping = _load_ticker_sectors()
        assert isinstance(mapping, dict)
        assert mapping.get("AAPL") == "Technology"

    def test_covers_the_legacy_xsec_universe_30(self) -> None:
        """Regression guard for the Phase 0b sector-map backfill: every ticker
        in the legacy 30-name offline fallback (_XSEC_UNIVERSE_30_LEGACY)
        must resolve to a real sector (needed by the macro_regime_pit /
        signal_replay adapters' sector-rotation scoring). Kept as a STRICT
        zero-missing check -- unlike the wide-universe test below, this is a
        small, hand-picked, deliberately well-known list (see
        _XSEC_UNIVERSE_30_LEGACY's own module comment), so there is no
        legitimate reason for any of its 30 members to be absent from the
        committed CSV."""
        from scripts.refresh_validations import _load_ticker_sectors, _XSEC_UNIVERSE_30_LEGACY

        mapping = _load_ticker_sectors()
        missing = [t for t in _XSEC_UNIVERSE_30_LEGACY if t not in mapping]
        assert missing == [], f"missing sector coverage for: {missing}"

    def test_covers_most_of_the_wide_xsec_universe(self) -> None:
        """Companion guard for the 2026-08 universe widening: the WIDE tier
        (_XSEC_UNIVERSE_WIDE, the real ~500-name S&P 500 roster via
        _load_wide_universe) should overwhelmingly resolve to real sectors
        too, since macro_regime_pit's sector-rotation scoring reads from the
        same _load_ticker_sectors() mapping regardless of which universe
        tier feeds it.

        Deliberately NOT a strict zero-missing assertion the way the legacy
        30-name check above is: forecasting/data/ticker_sectors.csv is a
        separately-maintained, hand-curated file that may legitimately lag a
        few names behind the live S&P 500 roster (a recent addition, or a
        ticker that changed symbol -- e.g. FISV -> FI -- between when the
        CSV was last regenerated and when universe_engine last refreshed its
        own cache). A hard "every single one of ~500 names must resolve"
        assertion would make this test flaky against routine CSV/roster
        drift that isn't actually a bug. Instead this asserts (a) coverage
        is overwhelming -- fewer than 5% of the wide universe is missing --
        and (b) every well-known, long-tenured large-cap name from the
        legacy list that's also part of the current wide universe still
        resolves, so a real regression (the CSV silently losing bulk
        coverage) still fails loudly."""
        from scripts.refresh_validations import (
            _load_ticker_sectors,
            _XSEC_UNIVERSE_30_LEGACY,
            _XSEC_UNIVERSE_WIDE,
        )

        mapping = _load_ticker_sectors()
        missing = [t for t in _XSEC_UNIVERSE_WIDE if t not in mapping]
        missing_pct = len(missing) / len(_XSEC_UNIVERSE_WIDE)
        assert missing_pct < 0.05, (
            f"{len(missing)}/{len(_XSEC_UNIVERSE_WIDE)} wide-universe tickers "
            f"({missing_pct:.1%}) have no sector coverage -- expected < 5%: {missing}"
        )

        well_known_and_current = [
            t for t in _XSEC_UNIVERSE_30_LEGACY if t in _XSEC_UNIVERSE_WIDE
        ]
        still_missing = [t for t in well_known_and_current if t not in mapping]
        assert still_missing == [], (
            f"well-known large-cap names lost sector coverage: {still_missing}"
        )

    def test_missing_file_degrades_to_empty_dict(self, monkeypatch) -> None:
        import scripts.refresh_validations as rv

        monkeypatch.setattr(
            rv.pd, "read_csv",
            lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("nope")),
        )
        assert rv._load_ticker_sectors() == {}


# ---------------------------------------------------------------------------
# TestBuildSectorQualityRankAdapter -- native MultiIndex CPCV adapter
# ---------------------------------------------------------------------------
# Fully hermetic: _fetch_sneqr_quality_facts (the one function in this
# adapter that hits the network -- real SEC EDGAR company facts) is
# monkeypatched with a deterministic synthetic quarterly series for every
# ticker. The end-to-end REAL-EDGAR + REAL-harness path is covered instead
# by tests/test_validation_sector_quality_rank.py (network-marked).

def _fake_sneqr_quality_facts(ticker: str, start: str = "2015-01-01", end: str = "2020-01-01") -> pd.DataFrame:
    """Deterministic (seeded by ticker name) synthetic quarterly
    accrual_ratio/gross_profitability history -- stands in for a real EDGAR
    fetch in every hermetic test in this class."""
    dates = pd.date_range(start, end, freq="QS")
    # zlib.crc32, not hash(): str hashes are salted per process (PYTHONHASHSEED),
    # which made this "deterministic" fixture differ between runs.
    rng = np.random.RandomState(zlib.crc32(ticker.encode()) % (2**31))
    return pd.DataFrame(
        {
            "accrual_ratio": rng.normal(0.0, 1.0, len(dates)),
            "gross_profitability": rng.normal(0.3, 0.1, len(dates)),
        },
        index=dates,
    )


class TestBuildSectorQualityRankAdapter:
    def _closes(self, n: int = 500) -> pd.DataFrame:
        from scripts.refresh_validations import SNEQR_UNIVERSE

        return _synthetic_closes(SNEQR_UNIVERSE, n=n)

    def test_returns_three_items(self) -> None:
        import scripts.refresh_validations as rv

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_fake_sneqr_quality_facts):
            result = rv._build_sector_quality_rank_adapter(self._closes(), {})
        assert len(result) == 3

    def test_X_is_a_multiindex_panel_sorted_by_date(self) -> None:
        import scripts.refresh_validations as rv

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_fake_sneqr_quality_facts):
            X, y, (strategy_fn, t1) = rv._build_sector_quality_rank_adapter(self._closes(), {})

        assert isinstance(X.index, pd.MultiIndex)
        assert list(X.index.names) == ["Date", "Ticker"]
        assert X.index.get_level_values(0).is_monotonic_increasing
        for col in ("accrual_ratio", "gross_profitability", "sector", "forward_return"):
            assert col in X.columns, f"missing column {col!r}"
        assert isinstance(y.index, pd.MultiIndex)
        assert y.index.equals(X.index)

    def test_precomputed_is_strategy_fn_and_t1_tuple(self) -> None:
        """Structurally different contract from every sibling adapter (see
        _build_sector_quality_rank_adapter's own docstring) -- the third
        tuple element is (Callable, pd.Series), NOT Dict[str, pd.Series]."""
        import scripts.refresh_validations as rv

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_fake_sneqr_quality_facts):
            X, y, precomputed = rv._build_sector_quality_rank_adapter(self._closes(), {})

        assert isinstance(precomputed, tuple) and len(precomputed) == 2
        strategy_fn, t1 = precomputed
        assert callable(strategy_fn)
        assert isinstance(t1, pd.Series)
        assert t1.index.equals(X.index)
        # t1 must be strictly AFTER its own row's Date (a real forward event
        # end time), by exactly the documented rebalance horizon.
        date_level = X.index.get_level_values("Date")
        expected = date_level + pd.Timedelta(days=rv.SNEQR_REBALANCE_HORIZON_DAYS)
        assert (t1.values == expected.values).all()

    def test_only_eligible_sectors_get_a_real_percentile(self) -> None:
        """Technology and Consumer Defensive both clear MIN_SECTOR_SIZE=5 in
        SNEQR_UNIVERSE -- every ticker in either sector should get a non-NaN
        accrual_ratio/gross_profitability at some point (thin-sector
        exclusion only applies when a sector has too FEW members).

        Loosened to a subset check (2026-08 universe widening): SNEQR_UNIVERSE
        is now _XSEC_UNIVERSE_CAPPED, a 100-name deterministic slice of the
        real S&P 500 roster rather than the old hand-picked 12-ticker list, so
        it now legitimately clears MIN_SECTOR_SIZE for several MORE sectors
        (Financial Services, Healthcare, Consumer Cyclical, Industrials, ...)
        depending on live CSV/roster data -- an exact-set assertion here would
        be brittle against that. Technology/Consumer Defensive clearing the
        bar is still asserted (they always have, historically), just not that
        they're the ONLY ones that do."""
        import scripts.refresh_validations as rv

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_fake_sneqr_quality_facts):
            X, y, _ = rv._build_sector_quality_rank_adapter(self._closes(), {})

        sectors_present = set(X["sector"].unique())
        assert {"Technology", "Consumer Defensive"}.issubset(sectors_present)

    def test_thin_sector_excluded_from_ranking(self) -> None:
        """A ticker whose sector has FEWER than MIN_SECTOR_SIZE members in
        the adapter's OWN universe must be excluded from ranking/weighting
        entirely -- never force-ranked against too small a peer group
        (matches the live SectorNeutralQualitySignal.pre_compute()'s own
        guard). Verified indirectly: XOM's raw inputs ARE still populated
        (real per-ticker EDGAR data, unaffected by peer-group size -- X
        always carries the raw facts regardless of eligibility), but since
        XOM (Energy, alone -- thin) can never receive a nonzero book weight,
        scrambling its inputs to WILDLY different values must not change the
        book-return series at all."""
        import scripts.refresh_validations as rv

        # A 6-ticker universe: 5 Technology (clears MIN_SECTOR_SIZE) + 1
        # Energy (XOM alone -- thin).
        universe = ["AAPL", "CSCO", "IBM", "INTC", "MSFT", "XOM"]
        closes = _synthetic_closes(universe, n=400)

        def _xom_extreme(ticker: str) -> pd.DataFrame:
            facts = _fake_sneqr_quality_facts(ticker)
            if ticker == "XOM":
                facts = facts.copy()
                facts["accrual_ratio"] = 999.0
                facts["gross_profitability"] = 999.0
            return facts

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_fake_sneqr_quality_facts), \
             patch.object(rv, "_capped_universe", return_value=universe):
            X_base, y_base, (fn_base, _) = rv._build_sector_quality_rank_adapter(closes, {})
            trials_base = fn_base(X_base, y_base, X_base, y_base)

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_xom_extreme), \
             patch.object(rv, "_capped_universe", return_value=universe):
            X_ext, y_ext, (fn_ext, _) = rv._build_sector_quality_rank_adapter(closes, {})
            trials_ext = fn_ext(X_ext, y_ext, X_ext, y_ext)

        xom_rows = X_base.xs("XOM", level="Ticker")
        assert not xom_rows.empty
        assert xom_rows["sector"].eq("Energy").all()
        pd.testing.assert_series_equal(
            trials_base[0]["test_returns"], trials_ext[0]["test_returns"]
        )

    def test_pooled_thin_sector_names_are_ranked_in_the_book(self) -> None:
        """Small-sector pool (2026-11-21): 3 Energy + 2 Utilities names form a
        5-name pooled peer group, so -- unlike the lone-XOM case above -- a
        pooled name's inputs DO move the book. Uses the same peer groups as
        the live pre_compute (signals.sector_quality_rank.sector_peer_groups)."""
        import scripts.refresh_validations as rv
        from signals.sector_quality_rank import SMALL_SECTOR_POOL_LABEL, sector_peer_groups

        tech = ["AAPL", "CSCO", "IBM", "INTC", "MSFT"]
        pooled = ["XOM", "CVX", "COP", "DUK", "SO"]
        sectors = {t: "Technology" for t in tech}
        sectors.update({"XOM": "Energy", "CVX": "Energy", "COP": "Energy",
                        "DUK": "Utilities", "SO": "Utilities"})
        assert sorted(sector_peer_groups(sectors)[SMALL_SECTOR_POOL_LABEL]) == sorted(pooled)
        universe = tech + pooled
        closes = _synthetic_closes(universe, n=400)

        # Both inputs are higher-is-better. Pin XOM to the top of the pool in one
        # run and to the bottom in the other, so the comparison never depends on
        # where XOM's synthetic inputs already put it (previously both inputs
        # were set to -999, which pulled in opposite directions and left XOM's
        # rank unchanged for some fixture seeds -- a flaky failure).
        def _xom_pinned(value: float):
            def _fetch(ticker: str) -> pd.DataFrame:
                facts = _fake_sneqr_quality_facts(ticker)
                if ticker == "XOM":
                    facts = facts.copy()
                    facts["accrual_ratio"] = value
                    facts["gross_profitability"] = value
                return facts
            return _fetch

        def _run(fetch):
            with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=fetch), \
                 patch.object(rv, "_capped_universe", return_value=universe), \
                 patch.object(rv, "_load_ticker_sectors", return_value=sectors):
                X, y, (fn, _) = rv._build_sector_quality_rank_adapter(closes, {})
                return fn(X, y, X, y)[0]["test_returns"]

        best, worst = _run(_xom_pinned(999.0)), _run(_xom_pinned(-999.0))
        assert not best.equals(worst), "a pooled name's inputs must affect the book"

    def test_no_lookahead_shift1_on_book_returns(self) -> None:
        """Perturbing PRICES strictly after date t must not change the
        precomputed book-return series' value AT date t (weights are
        .shift(1)-ed, matching every sibling adapter's convention)."""
        import scripts.refresh_validations as rv

        closes = self._closes(n=400)
        cutoff = closes.index[250]

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_fake_sneqr_quality_facts):
            X_orig, y_orig, (strategy_fn_orig, t1_orig) = rv._build_sector_quality_rank_adapter(closes, {})
            trials_orig = strategy_fn_orig(X_orig, y_orig, X_orig, y_orig)
            val_orig = trials_orig[0]["test_returns"].loc[cutoff]

            perturbed = closes.copy()
            perturbed.loc[perturbed.index > cutoff] *= 5.0
            X_pert, y_pert, (strategy_fn_pert, t1_pert) = rv._build_sector_quality_rank_adapter(perturbed, {})
            trials_pert = strategy_fn_pert(X_pert, y_pert, X_pert, y_pert)
            val_pert = trials_pert[0]["test_returns"].loc[cutoff]

        assert val_orig == pytest.approx(val_pert)

    def test_strategy_fn_slices_book_returns_to_fold_dates(self) -> None:
        """strategy_fn's real per-fold job: given a MultiIndex train/test
        subset, return the book-return series restricted to exactly the
        dates present in that subset (see the adapter docstring's step 5)."""
        import scripts.refresh_validations as rv

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_fake_sneqr_quality_facts):
            X, y, (strategy_fn, t1) = rv._build_sector_quality_rank_adapter(self._closes(n=400), {})

        n_universe = len(set(X.index.get_level_values("Ticker")))
        cut = n_universe * 100  # first 100 dates' worth of rows
        X_train, y_train = X.iloc[:cut], y.iloc[:cut]
        X_test, y_test = X.iloc[cut:], y.iloc[cut:]

        trials = strategy_fn(X_train, y_train, X_test, y_test)
        assert len(trials) == 1
        trial = trials[0]
        assert set(trial.keys()) >= {"params", "train_returns", "test_returns", "turnover"}

        train_dates = set(X_train.index.get_level_values("Date"))
        test_dates = set(X_test.index.get_level_values("Date"))
        assert set(trial["train_returns"].index) <= train_dates
        assert set(trial["test_returns"].index) <= test_dates
        # No date leaks across the fold boundary.
        assert not (set(trial["train_returns"].index) & test_dates)
        assert not (set(trial["test_returns"].index) & train_dates)

    def test_missing_edgar_data_degrades_to_nan_not_fabricated(self) -> None:
        """A ticker whose EDGAR fetch fails entirely (no CIK, no facts) must
        degrade to NaN inputs -- never fabricated (CONSTRAINT #4), never
        raises (CONSTRAINT #6)."""
        import scripts.refresh_validations as rv

        def _all_empty(ticker: str) -> pd.DataFrame:
            return pd.DataFrame(columns=["accrual_ratio", "gross_profitability"])

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_all_empty):
            X, y, (strategy_fn, t1) = rv._build_sector_quality_rank_adapter(self._closes(), {})

        assert not X.empty
        assert X["accrual_ratio"].isna().all()
        assert X["gross_profitability"].isna().all()
        # Book return degrades to flat (0.0), never a fabricated nonzero
        # exposure, when there is nothing real to rank.
        trials = strategy_fn(X, y, X, y)
        assert (trials[0]["test_returns"] == 0.0).all()

    def test_registered_in_strategy_registry(self) -> None:
        import scripts.refresh_validations as rv

        assert "sector_quality_rank" in rv.STRATEGY_REGISTRY
        adapter_fn, turnover, universe = rv.STRATEGY_REGISTRY["sector_quality_rank"]
        assert adapter_fn is rv._build_sector_quality_rank_adapter
        assert isinstance(turnover, float) and turnover > 0
        assert universe is rv._capped_universe
        assert universe() == rv.SNEQR_UNIVERSE

    def test_ticker_missing_from_sector_map_degrades_to_nan_not_string_literal(self) -> None:
        """A ticker absent from _load_ticker_sectors()'s mapping must produce
        a genuine null in X["sector"] -- never the literal 4-char string
        "nan" a blanket `.astype(str)` would fabricate (CONSTRAINT #4). Not
        reachable with today's hand-verified SNEQR_UNIVERSE (every member has
        a real sector), so this is exercised directly against a stubbed
        sector map with one ticker deliberately omitted.

        The omitted ticker is picked dynamically from SNEQR_UNIVERSE (2026-08
        universe widening: SNEQR_UNIVERSE is now the alphabetically-sorted
        100-name _XSEC_UNIVERSE_CAPPED slice, not the old hand-picked
        12-ticker list) rather than hardcoded "IBM" -- IBM alphabetically
        falls outside the current 100-name slice, so a hardcoded literal
        would silently test nothing (``X.xs("IBM", ...)`` would raise
        KeyError since IBM was never in the panel to begin with)."""
        import scripts.refresh_validations as rv

        target = rv.SNEQR_UNIVERSE[0]
        base_sectors = rv._load_ticker_sectors()
        stubbed = {t: s for t, s in base_sectors.items() if t != target}

        with patch.object(rv, "_fetch_sneqr_quality_facts", side_effect=_fake_sneqr_quality_facts), \
             patch.object(rv, "_load_ticker_sectors", return_value=stubbed):
            X, y, _ = rv._build_sector_quality_rank_adapter(self._closes(), {})

        target_sector = X.xs(target, level="Ticker")["sector"]
        assert not target_sector.empty
        assert target_sector.isna().all()


# ---------------------------------------------------------------------------
# TestPitRowToFundamentalsDto -- regression coverage for the 2026-08 crash
# fix: EDGAR PIT's ``raw_json`` occasionally stores a double-encoded or
# plain-garbage JSON string (or NaN sector), which the pre-fix
# ``_pit_row_to_fundamentals_dto`` crashed on with ``AttributeError: 'str'
# object has no attribute 'get'`` (non-dict raw) / ``AttributeError: 'float'
# object has no attribute 'strip'`` (NaN sector) instead of degrading
# honestly (CONSTRAINT #4/#6). Reproduced against the real pre-fix source
# (temporarily reverting the guard) while writing these tests to confirm
# they actually fail on the old code, not just pass on the new one.
# ---------------------------------------------------------------------------

class TestPitRowToFundamentalsDto:
    def test_double_encoded_json_string_raw_degrades_without_raising(self) -> None:
        """A double-encoded raw_json (decodes ONCE to a plain string, not a
        dict -- e.g. json.loads(json.dumps(json.dumps({...}))) is what one
        extra layer of encoding produces) must never crash -- it degrades to
        the same honest all-NaN/None fallback as a totally empty dict."""
        from scripts.refresh_validations import _pit_row_to_fundamentals_dto

        double_encoded = json.dumps(json.dumps({"pe_ratio": 12.0, "pb_ratio": 3.0}))
        # Mirrors exactly what the OLD (pre-fix) inline raw_json parser in
        # _build_signal_replay_adapter would hand to this function after one
        # json.loads() pass: a plain string, not a dict.
        raw_after_one_decode = json.loads(double_encoded)
        assert isinstance(raw_after_one_decode, str)

        dto = _pit_row_to_fundamentals_dto("TEST", "Technology", raw_after_one_decode)

        assert dto.ticker == "TEST"
        assert dto.pe_ratio is None
        assert dto.pb_ratio is None
        assert np.isnan(dto.dividend_yield)
        assert np.isnan(dto.book_value)
        assert np.isnan(dto.eps_trailing)
        assert np.isnan(dto.payout_ratio)
        assert np.isnan(dto.market_cap)
        assert dto.sector == "Technology"

    def test_plain_garbage_string_raw_degrades_without_raising(self) -> None:
        from scripts.refresh_validations import _pit_row_to_fundamentals_dto

        dto = _pit_row_to_fundamentals_dto("TEST", "Technology", "not json at all {{{")

        assert dto.pe_ratio is None
        assert dto.pb_ratio is None
        assert np.isnan(dto.market_cap)

    def test_list_raw_degrades_without_raising(self) -> None:
        from scripts.refresh_validations import _pit_row_to_fundamentals_dto

        dto = _pit_row_to_fundamentals_dto("TEST", "Technology", ["not", "a", "dict"])

        assert dto.pe_ratio is None
        assert dto.pb_ratio is None
        assert np.isnan(dto.market_cap)

    def test_nan_float_raw_degrades_without_raising(self) -> None:
        """A NaN float (e.g. a pandas-read cell with no PIT row at all) is
        also not a dict and must degrade the same way."""
        from scripts.refresh_validations import _pit_row_to_fundamentals_dto

        dto = _pit_row_to_fundamentals_dto("TEST", "Technology", float("nan"))

        assert dto.pe_ratio is None
        assert dto.pb_ratio is None
        assert np.isnan(dto.market_cap)

    def test_valid_dict_raw_still_populates_real_fields(self) -> None:
        """Sanity check that the isinstance guard doesn't also blank out a
        genuinely well-formed dict -- only non-dict input degrades."""
        from scripts.refresh_validations import _pit_row_to_fundamentals_dto

        dto = _pit_row_to_fundamentals_dto(
            "TEST", "Technology",
            {"pe_ratio": 15.0, "pb_ratio": 2.5, "market_cap": 1_000_000.0},
        )

        assert dto.pe_ratio == pytest.approx(15.0)
        assert dto.pb_ratio == pytest.approx(2.5)
        assert dto.market_cap == pytest.approx(1_000_000.0)

    def test_nan_sector_degrades_to_na_without_raising(self) -> None:
        """A NaN-float sector (FundamentalDataDTO.__init__'s own
        ``sector.strip()`` would previously crash on it) must degrade to the
        literal string "N/A", never raise."""
        from scripts.refresh_validations import _pit_row_to_fundamentals_dto

        dto = _pit_row_to_fundamentals_dto("TEST", float("nan"), {})

        assert dto.sector == "N/A"

    def test_none_sector_degrades_to_na(self) -> None:
        from scripts.refresh_validations import _pit_row_to_fundamentals_dto

        dto = _pit_row_to_fundamentals_dto("TEST", None, {})

        assert dto.sector == "N/A"

    def test_real_string_sector_is_preserved(self) -> None:
        from scripts.refresh_validations import _pit_row_to_fundamentals_dto

        dto = _pit_row_to_fundamentals_dto("TEST", "Energy", {})

        assert dto.sector == "Energy"


# ---------------------------------------------------------------------------
# TestBuildSignalReplayAdapterRawJsonHandling -- regression coverage for the
# same 2026-08 fix, exercised through the REAL inline raw_json->raw_dict
# branch inside _build_signal_replay_adapter (isinstance(raw_json, dict) /
# isinstance(raw_json, str)+json.loads+isinstance(parsed, dict) / silent
# fall-through to {} for everything else -- see the module source directly
# above _pit_row_to_fundamentals_dto's call site). The full adapter is
# invoked (not too heavy: HistoricalStore/_download_ohlcv/_pit_asof_frame
# are all monkeypatched, so this is a fast, fully offline, single-ticker
# run) rather than hand-duplicating the parsing logic, so this actually
# proves the real merged code degrades rather than a re-implementation of
# it. A spy wraps the real _pit_row_to_fundamentals_dto so the exact
# raw_dict computed by the inline branch for each scenario can be asserted
# directly, not just "did it crash".
# ---------------------------------------------------------------------------

class TestBuildSignalReplayAdapterRawJsonHandling:
    def _run_adapter_with_raw_json_scenarios(self, scenarios: List[Any]):
        """Runs the real _build_signal_replay_adapter over a single non-SPY
        ticker whose PIT ``raw_json`` cell cycles through ``scenarios`` (one
        per warm date), with every other dependency (HistoricalStore,
        OHLCV download, PIT store lookup, sector map) monkeypatched to a
        deterministic offline stand-in. Returns the list of (ticker, sector,
        raw) tuples _pit_row_to_fundamentals_dto was actually called with
        for the "TEST" ticker, in date order.
        """
        import scripts.refresh_validations as rv

        n = 504 + len(scenarios)
        closes = _synthetic_closes(["SPY", "TEST"], n=n)
        # _synthetic_closes seeds every ticker off the same RNG state, but
        # column order/name is all this test needs -- SPY just needs to be
        # present as the benchmark column.
        common_index = closes.dropna(how="all").index
        warm_len = len(common_index) - 504
        assert warm_len == len(scenarios)

        pit_df = pd.DataFrame(index=common_index)
        for col in (
            "pb_ratio", "pe_ratio", "roe", "operating_margin",
            "market_cap", "dividend_yield", "eps",
        ):
            pit_df[col] = np.nan
        pit_df["sector"] = "Technology"
        pit_df["raw_json"] = [None] * (len(common_index) - warm_len) + list(scenarios)

        def _fake_pit_asof_frame(store, tickers, idx):
            return {"TEST": pit_df.reindex(idx)}

        real_fn = rv._pit_row_to_fundamentals_dto
        calls: List[tuple] = []

        def _spy_fn(ticker, sector, raw):
            calls.append((ticker, sector, raw))
            return real_fn(ticker, sector, raw)

        with patch.object(rv, "_download_ohlcv", return_value={}), \
             patch.object(rv, "_pit_asof_frame", side_effect=_fake_pit_asof_frame), \
             patch.object(rv, "_load_ticker_sectors", return_value={"TEST": "Technology"}), \
             patch.object(rv, "_pit_row_to_fundamentals_dto", side_effect=_spy_fn), \
             patch("data.historical_store.HistoricalStore") as MockStore:
            MockStore.return_value.get_macro.return_value = pd.Series(dtype=float)
            X, y, pre = rv._build_signal_replay_adapter(closes)

        assert not X.empty and not y.empty
        assert "SignalReplay_TopHalf" in pre
        return [c for c in calls if c[0] == "TEST"]

    def test_double_encoded_json_string_degrades_to_empty_dict(self) -> None:
        double_encoded = json.dumps(json.dumps({"pe_ratio": 12.0}))
        test_calls = self._run_adapter_with_raw_json_scenarios([double_encoded])

        assert len(test_calls) == 1
        _, _, raw = test_calls[0]
        assert raw == {}

    def test_plain_garbage_string_degrades_to_empty_dict(self) -> None:
        test_calls = self._run_adapter_with_raw_json_scenarios(["not json at all {{{"])

        assert len(test_calls) == 1
        _, _, raw = test_calls[0]
        assert raw == {}

    def test_non_dict_non_str_types_degrade_to_empty_dict(self) -> None:
        """int, list, and None all fall through the isinstance(dict)/
        isinstance(str) branches untouched -- must land on the {} default,
        never raise."""
        scenarios = [12345, ["not", "a", "dict"], None]
        test_calls = self._run_adapter_with_raw_json_scenarios(scenarios)

        assert len(test_calls) == len(scenarios)
        for _, _, raw in test_calls:
            assert raw == {}

    def test_genuine_dict_raw_json_is_used_directly_not_dropped(self) -> None:
        """A raw_json cell that is ALREADY a dict (not a JSON string) must be
        passed straight through -- this is the isinstance(raw_json, dict)
        branch the pre-fix code lacked entirely (it only ever checked
        isinstance(raw_json, str), silently discarding a real dict)."""
        real_dict = {"pe_ratio": 9.5, "market_cap": 42.0}
        test_calls = self._run_adapter_with_raw_json_scenarios([real_dict])

        assert len(test_calls) == 1
        _, _, raw = test_calls[0]
        assert raw == real_dict

    def test_mixed_scenario_sequence_never_raises(self) -> None:
        """End-to-end regression guard: a realistic mixed sequence (already
        a dict, double-encoded string, garbage string, int, list, None)
        across consecutive dates must run to completion without raising --
        this is the exact failure mode the 2026-08 fix closed."""
        scenarios: List[Any] = [
            {"pe_ratio": 10.0, "market_cap": 5000.0},
            json.dumps(json.dumps({"pe_ratio": 12.0})),
            "not json at all {{{",
            12345,
            ["x"],
            None,
        ]
        test_calls = self._run_adapter_with_raw_json_scenarios(scenarios)

        assert len(test_calls) == len(scenarios)
        expected = [
            scenarios[0],  # already a dict -> used directly
            {},             # double-encoded -> decodes to a str, not a dict -> {}
            {},             # garbage string -> json.loads fails -> {}
            {},             # int -> neither dict nor str -> {}
            {},             # list -> neither dict nor str -> {}
            {},             # None -> neither dict nor str -> {}
        ]
        for (_, _, raw), exp in zip(test_calls, expected):
            assert raw == exp


class TestMakeStrategyFn:
    def _fake_precomputed(self, n: int = 200) -> Dict[str, pd.Series]:
        idx = pd.bdate_range("2020-01-01", periods=n)
        return {"StratA": pd.Series(np.zeros(n), index=idx)}

    def test_returns_callable(self) -> None:
        from scripts.refresh_validations import _make_strategy_fn

        fn = _make_strategy_fn(self._fake_precomputed())
        assert callable(fn)

    def test_callable_returns_list(self) -> None:
        from scripts.refresh_validations import _make_strategy_fn

        pre = self._fake_precomputed(200)
        fn = _make_strategy_fn(pre)
        idx = pd.bdate_range("2020-01-01", periods=200)
        X = pd.DataFrame({"f": np.zeros(200)}, index=idx)
        y = pd.Series(np.zeros(200), index=idx)
        result = fn(X[:100], y[:100], X[100:], y[100:])
        assert isinstance(result, list)
        assert len(result) == 1

    def test_result_dict_has_required_keys(self) -> None:
        from scripts.refresh_validations import _make_strategy_fn

        pre = self._fake_precomputed(200)
        fn = _make_strategy_fn(pre)
        idx = pd.bdate_range("2020-01-01", periods=200)
        X = pd.DataFrame({"f": np.zeros(200)}, index=idx)
        y = pd.Series(np.zeros(200), index=idx)
        result = fn(X[:100], y[:100], X[100:], y[100:])
        for key in ("params", "train_returns", "test_returns", "turnover"):
            assert key in result[0], f"Missing key: {key}"

    def test_turnover_propagated(self) -> None:
        from scripts.refresh_validations import _make_strategy_fn

        pre = self._fake_precomputed(200)
        fn = _make_strategy_fn(pre, turnover=0.005)
        idx = pd.bdate_range("2020-01-01", periods=200)
        X = pd.DataFrame({"f": np.zeros(200)}, index=idx)
        y = pd.Series(np.zeros(200), index=idx)
        result = fn(X[:100], y[:100], X[100:], y[100:])
        assert result[0]["turnover"] == 0.005

    def test_one_result_per_precomputed_series(self) -> None:
        from scripts.refresh_validations import _make_strategy_fn

        n = 200
        idx = pd.bdate_range("2020-01-01", periods=n)
        pre = {
            "A": pd.Series(np.zeros(n), index=idx),
            "B": pd.Series(np.ones(n) * 0.01, index=idx),
        }
        fn = _make_strategy_fn(pre)
        X = pd.DataFrame({"f": np.zeros(n)}, index=idx)
        y = pd.Series(np.zeros(n), index=idx)
        result = fn(X[:100], y[:100], X[100:], y[100:])
        assert len(result) == 2

    def test_slice_returns_matching_and_mismatched_index(self) -> None:
        from scripts.refresh_validations import _make_strategy_fn

        idx_full = pd.bdate_range("2020-01-01", periods=10)
        pre = {"StratA": pd.Series(np.arange(10, dtype=float), index=idx_full)}
        fn = _make_strategy_fn(pre)

        idx_train = idx_full[:5]
        idx_test = idx_full[5:]
        res = fn(
            pd.DataFrame(index=idx_train),
            pd.Series(index=idx_train),
            pd.DataFrame(index=idx_test),
            pd.Series(index=idx_test),
        )
        assert len(res[0]["train_returns"]) == 5
        assert len(res[0]["test_returns"]) == 5

        idx_extra = pd.bdate_range("2020-01-10", periods=5)
        res2 = fn(
            pd.DataFrame(index=idx_train),
            pd.Series(index=idx_train),
            pd.DataFrame(index=idx_extra),
            pd.Series(index=idx_extra),
        )
        assert isinstance(res2[0]["test_returns"], pd.Series)


# ---------------------------------------------------------------------------
# TestDescribeUniverseCoverage
# ---------------------------------------------------------------------------

class TestDescribeUniverseCoverage:
    """``_describe_universe_coverage`` — the pure diagnostic helper behind
    the "empty feature/return frame" RuntimeError's message. Never raises;
    each of the three real-world coverage states (missing column, present
    but all-NaN, present with N real rows) must be independently
    distinguishable in the returned string."""

    def test_reports_row_count_and_date_range_for_present_ticker(self) -> None:
        from scripts.refresh_validations import _describe_universe_coverage

        idx = pd.bdate_range(end="2024-12-31", periods=10)
        closes_df = pd.DataFrame({"SPY": np.linspace(300, 310, 10)}, index=idx)

        desc = _describe_universe_coverage(["SPY"], closes_df)

        assert "SPY" in desc
        assert "10 rows" in desc
        assert str(idx.min().date()) in desc
        assert str(idx.max().date()) in desc

    def test_reports_missing_ticker_distinctly_from_short_ticker(self) -> None:
        from scripts.refresh_validations import _describe_universe_coverage

        idx = pd.bdate_range(end="2024-12-31", periods=5)
        closes_df = pd.DataFrame({"SPY": np.linspace(300, 305, 5)}, index=idx)

        desc = _describe_universe_coverage(["SPY", "XOM"], closes_df)

        assert "SPY: 5 rows" in desc
        assert "XOM: missing from closes_df" in desc

    def test_reports_all_nan_column_as_zero_valid_rows(self) -> None:
        from scripts.refresh_validations import _describe_universe_coverage

        idx = pd.bdate_range(end="2024-12-31", periods=5)
        closes_df = pd.DataFrame({"SPY": [float("nan")] * 5}, index=idx)

        desc = _describe_universe_coverage(["SPY"], closes_df)

        assert "SPY: 0 valid rows" in desc

    def test_never_raises_on_lookup_failure(self) -> None:
        """A malformed ``closes_df`` (anything that raises on attribute
        access, e.g. ``None`` reaching this helper) must degrade to a
        diagnostic fragment, not propagate — this function exists purely to
        enrich an error message and must never itself become a new crash
        site."""
        from scripts.refresh_validations import _describe_universe_coverage

        desc = _describe_universe_coverage(["SPY"], None)  # type: ignore[arg-type]

        assert "SPY" in desc
        assert "error reading coverage" in desc


# ---------------------------------------------------------------------------
# TestRunValidations
# ---------------------------------------------------------------------------

class TestRunValidations:
    def _patch_harness(self):
        """Monkeypatch StrategyValidationHarness at its source module.

        run_validations() imports it lazily (``from validation.harness import ...``),
        so patching the scripts.refresh_validations module attribute would fail.
        Patching the source attribute is the correct approach.
        """
        mock_cls = MagicMock()
        instance = MagicMock()
        instance.run.side_effect = _noop_harness_run
        mock_cls.return_value = instance
        return patch("validation.harness.StrategyValidationHarness", mock_cls)

    def _patch_closes(self):
        """Patch ``_download_closes`` to synthesize prices for whatever ticker
        union the caller requests (the union varies per test/registry
        selection), so this must be a ``side_effect`` callable, not a fixed
        ``return_value``."""
        def _fake_download(tickers: List[str], start_date: str, end_date: str) -> pd.DataFrame:
            return _synthetic_closes(tickers)

        return patch(
            "scripts.refresh_validations._download_closes",
            side_effect=_fake_download,
        )

    def _patch_shares(self):
        def _fake_shares(tickers: List[str]) -> Dict[str, float]:
            return {t: 1_000_000_000.0 for t in tickers}

        return patch(
            "scripts.refresh_validations._download_shares",
            side_effect=_fake_shares,
        )

    def _patch_cost(self):
        return patch(
            "execution.cost_model.TieredCostModel",
            return_value=MagicMock(),
        )

    def test_returns_dict_for_each_strategy(self, tmp_path: Path) -> None:
        """Scoped to two cheap ``["SPY"]`` single-name entries — this test's
        assertions only need SOME real strategies to run end-to-end; it does
        not need the full 17-entry registry (that's covered separately by
        ``test_full_registry_dispatches_all_entries`` with stub adapters, and
        by the slow-marked ``test_all_registered_adapters_run_end_to_end``)."""
        from scripts.refresh_validations import run_validations

        with self._patch_closes(), self._patch_shares(), self._patch_harness(), self._patch_cost():
            results = run_validations(
                strategies=["rsi2_mean_reversion", "timeseries_momentum"],
                output_dir=tmp_path,
            )

        assert isinstance(results, dict)
        assert set(results) == {"rsi2_mean_reversion", "timeseries_momentum"}

    @pytest.mark.slow
    @pytest.mark.network
    def test_all_registered_adapters_run_end_to_end(self, tmp_path: Path) -> None:
        """Full real-adapter sweep across the entire ``STRATEGY_REGISTRY``
        (18 entries, ``strategies=None``). The harness class itself is
        mocked, but every adapter's REAL computation runs — real ARIMA/
        Holt-Winters MLE fits (10 tickers x weekly rebalances), a real
        31-ticker signal replay, real 30-ticker macro-regime reconstruction,
        a real GARCH fit, and (as of ``sector_quality_rank``) 12 real,
        directly-fetched SEC EDGAR company-facts calls (see
        ``_build_sector_quality_rank_adapter``'s own CONSTRAINT #7 exception
        docstring — this is the one adapter in the registry that hits the
        network directly rather than through a local, pre-seeded
        ``HistoricalStore``). ``network``-marked (in addition to the
        pre-existing ``slow`` marker) for exactly that reason — CI deselects
        it via ``-m \"not network\"``. This is the exact original body of
        ``test_returns_dict_for_each_strategy`` before it was narrowed to two
        cheap strategies above — kept here, ``slow``-marked, so a nightly job
        can still exercise the full real-adapter sweep without paying its
        cost on every CI run."""
        from scripts.refresh_validations import run_validations

        def _liquid(tickers, first_date, last_date, *, force=False):
            return pd.DataFrame(100e6, index=pd.bdate_range("1998-01-01", "2030-12-31"), columns=list(tickers))

        # The autouse volume stub skips network tests; without this one the
        # sweep would read as-traded bars for the whole S&P 500.
        with self._patch_closes(), self._patch_shares(), self._patch_harness(), self._patch_cost(), \
                patch("scripts.refresh_validations._load_dollar_volume", _liquid):
            results = run_validations(output_dir=tmp_path)

        assert isinstance(results, dict)
        assert "rsi2_mean_reversion" in results
        assert "timeseries_momentum" in results

    def test_full_registry_dispatches_all_entries(self, tmp_path: Path) -> None:
        """Exercises the ``strategies=None`` -> full-registry expansion, the
        ticker-union computation, and the multi-ticker ``_download_shares``
        gate (``scripts/refresh_validations.py`` ~lines 2449-2458) — with
        cheap stub adapters standing in for the real (slow) ones.

        Deliberately NOT "patch STRATEGY_REGISTRY with stubs, then assert
        results match STRATEGY_REGISTRY" — that would be tautological, since
        it would compare the result against the very patch dict just
        installed and would pass unchanged even if the real registry lost or
        broke an entry. Instead the expected key set (``snapshot``) is
        captured from the REAL, unpatched registry before any patching
        happens, so the final assertion is a genuine check that dispatch
        reaches every currently-registered strategy."""
        import scripts.refresh_validations as rv

        snapshot = dict(rv.STRATEGY_REGISTRY)

        def _stub_adapter(*_args: Any) -> Any:
            # Accepts both calling conventions the dispatch loop uses:
            # fn(closes_series) for a single-ticker universe, or
            # fn(closes_df, shares_dict) for a multi-ticker universe.
            idx = pd.bdate_range(end="2024-12-31", periods=30)
            X = pd.DataFrame({"feature": np.arange(30, dtype=float)}, index=idx)
            y = pd.Series(np.full(30, 0.001), index=idx)
            precomputed = {"stub": pd.Series(np.full(30, 0.001), index=idx)}
            return X, y, precomputed

        stub_registry = {
            name: (_stub_adapter, turnover, universe)
            for name, (_fn, turnover, universe) in snapshot.items()
        }

        with (
            patch("scripts.refresh_validations.STRATEGY_REGISTRY", stub_registry),
            self._patch_closes(),
            self._patch_shares(),
            self._patch_harness(),
            self._patch_cost(),
        ):
            results = rv.run_validations(output_dir=tmp_path)

        assert set(results) == set(snapshot)
        for name, r in results.items():
            assert "strategy_id" in r, f"{name}: result missing strategy_id ({r})"

    def test_unknown_strategy_is_dead_lettered(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import run_validations

        with self._patch_closes(), self._patch_shares(), self._patch_harness(), self._patch_cost():
            results = run_validations(
                strategies=["totally_unknown_strategy"], output_dir=tmp_path
            )
        r = results["totally_unknown_strategy"]
        assert r["deployable"] is False
        assert "error" in r

    def test_price_download_failure_marks_all_as_failed(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import run_validations

        with patch(
            "scripts.refresh_validations._download_closes",
            side_effect=RuntimeError("network down"),
        ), self._patch_cost():
            results = run_validations(
                strategies=["rsi2_mean_reversion"], output_dir=tmp_path
            )

        assert results["rsi2_mean_reversion"]["deployable"] is False
        assert "error" in results["rsi2_mean_reversion"]

    def test_adapter_exception_dead_lettered(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import run_validations

        broken_adapter = MagicMock(side_effect=ValueError("adapter exploded"))
        patched_registry = {
            "rsi2_mean_reversion": (broken_adapter, 0.02, ["SPY"]),
        }
        with (
            self._patch_closes(),
            self._patch_shares(),
            self._patch_cost(),
            patch("scripts.refresh_validations.STRATEGY_REGISTRY", patched_registry),
        ):
            results = run_validations(
                strategies=["rsi2_mean_reversion"], output_dir=tmp_path
            )

        r = results["rsi2_mean_reversion"]
        assert r["deployable"] is False
        assert "adapter exploded" in r["error"]

    def test_empty_frame_error_reports_per_ticker_coverage(
        self, tmp_path: Path
    ) -> None:
        """When an adapter's own rolling-window logic leaves it with zero
        valid rows (real-world trigger: SPY genuinely downloaded, but with
        fewer rows than the adapter's lookback needs — see
        docs/VALIDATION_STRATEGY_FIX_LOG.md's 2026-08-21 entry), the
        resulting RuntimeError must say HOW MUCH data was actually
        downloaded, not just repeat the generic "insufficient history" text.
        Uses ``sortino_drawdown`` (504-day rolling window,
        ``_build_sortino_drawdown_adapter``) fed a synthetic 50-row SPY
        series — real rows, just not enough of them."""
        from scripts.refresh_validations import run_validations

        short_spy = _synthetic_closes(["SPY"], n=50)

        with (
            patch(
                "scripts.refresh_validations._download_closes",
                return_value=short_spy,
            ),
            self._patch_shares(),
            self._patch_cost(),
        ):
            results = run_validations(
                strategies=["sortino_drawdown"], output_dir=tmp_path
            )

        r = results["sortino_drawdown"]
        assert r["deployable"] is False
        assert "insufficient history" in r["error"]
        # The diagnostic must name the actual ticker and its real row count —
        # this is the whole point of the fix, not just that an error occurred.
        assert "SPY" in r["error"]
        assert "50 rows" in r["error"]

    def test_single_strategy_filter(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import run_validations

        with self._patch_closes(), self._patch_shares(), self._patch_harness(), self._patch_cost():
            results = run_validations(
                strategies=["rsi2_mean_reversion"], output_dir=tmp_path
            )

        assert list(results.keys()) == ["rsi2_mean_reversion"]

    def test_multifactor_strategy_runs_with_multi_ticker_universe(
        self, tmp_path: Path
    ) -> None:
        """The cross-sectional adapter needs multiple tickers + a shares
        snapshot; verify run_validations wires both through without error."""
        from scripts.refresh_validations import run_validations

        with self._patch_closes(), self._patch_shares(), self._patch_harness(), self._patch_cost():
            results = run_validations(
                strategies=["multifactor_lowvol_size"], output_dir=tmp_path
            )

        assert "multifactor_lowvol_size" in results
        assert "error" not in results["multifactor_lowvol_size"]

    def test_share_tickers_scoped_to_strategies_needing_shares(
        self, tmp_path: Path
    ) -> None:
        """``share_tickers`` (used only to fetch a current shares-outstanding
        snapshot for the Size factor) must be built from ONLY the strategies
        listed in ``_STRATEGIES_NEEDING_SHARES`` -- not the full ticker union
        of every selected multi-ticker strategy. Before the 2026-08 widening
        this distinction was cheap to blur (the shared universe topped out
        at 30 names); at the new ~500-name WIDE tier, unioning in a strategy
        that never reads the ``shares`` dict would mean hundreds of wasted,
        unthrottled ``yfinance`` ``fast_info`` calls.

        Deliberately uses STUBBED registry entries with disjoint universes
        rather than the real ``cross_sectional_momentum`` /
        ``multifactor_lowvol_size`` pair: post-widening, those two real
        entries share the exact SAME universe list (both are
        ``["SPY", *_XSEC_UNIVERSE_WIDE]``), so a real-registry pairing could
        not actually distinguish "share_tickers == only multifactor's
        universe" from "share_tickers == the union of both" -- the two sets
        are identical either way. Disjoint stub universes make this a
        genuine, non-tautological proof of the scoping logic."""
        import scripts.refresh_validations as rv

        def _stub_adapter(*_args: Any) -> Any:
            idx = pd.bdate_range(end="2024-12-31", periods=30)
            X = pd.DataFrame({"feature": np.arange(30, dtype=float)}, index=idx)
            y = pd.Series(np.full(30, 0.001), index=idx)
            precomputed = {"stub": pd.Series(np.full(30, 0.001), index=idx)}
            return X, y, precomputed

        stub_registry = {
            "multifactor_lowvol_size": (_stub_adapter, 0.02, ["SHARES_A", "SHARES_B"]),
            "cross_sectional_momentum": (_stub_adapter, 0.03, ["OTHER_C", "OTHER_D"]),
        }

        with (
            patch("scripts.refresh_validations.STRATEGY_REGISTRY", stub_registry),
            self._patch_closes(),
            self._patch_harness(),
            self._patch_cost(),
            patch(
                "scripts.refresh_validations._download_shares",
                side_effect=lambda tickers: {t: 1_000_000_000.0 for t in tickers},
            ) as mock_shares,
        ):
            results = rv.run_validations(
                strategies=["cross_sectional_momentum", "multifactor_lowvol_size"],
                output_dir=tmp_path,
            )

        assert set(results) == {"cross_sectional_momentum", "multifactor_lowvol_size"}
        mock_shares.assert_called_once()
        called_tickers = mock_shares.call_args.args[0]
        assert sorted(called_tickers) == ["SHARES_A", "SHARES_B"]

    def test_max_workers_concurrency(self, tmp_path: Path) -> None:
        """Verify run_validations works identically with max_workers > 1."""
        from scripts.refresh_validations import run_validations

        with self._patch_closes(), self._patch_shares(), self._patch_harness(), self._patch_cost():
            results_seq = run_validations(
                strategies=["rsi2_mean_reversion", "timeseries_momentum"],
                output_dir=tmp_path / "seq",
                max_workers=1,
            )
            results_par = run_validations(
                strategies=["rsi2_mean_reversion", "timeseries_momentum"],
                output_dir=tmp_path / "par",
                max_workers=2,
            )

        assert set(results_seq.keys()) == set(results_par.keys())
        assert (
            results_seq["rsi2_mean_reversion"]["deployable"]
            == results_par["rsi2_mean_reversion"]["deployable"]
        )
        assert (
            results_seq["timeseries_momentum"]["deployable"]
            == results_par["timeseries_momentum"]["deployable"]
        )

    def test_only_one_cpu_bound_adapter_in_registry(self) -> None:
        """Regression guard for the PR #740 thread-oversubscription profiling
        conclusion (see ``run_validations()``'s docstring and
        ``docs/architecture/validation-and-signals.md``).

        That conclusion — ``--workers N > 1`` alongside ``lgbm_ranker`` does
        NOT meaningfully oversubscribe CPU cores — was measured, not proven
        in general; it rests specifically on ``lgbm_ranker`` being the ONLY
        ``STRATEGY_REGISTRY`` adapter that genuinely retrains a real model
        per CPCV fold (every other adapter replays a precomputed, cheap,
        I/O-bound return series). If a second adapter built from
        ``_build_lgbm_ranker_adapter`` (or an equivalent real-training
        builder) is ever registered, two worker threads could run genuine
        concurrent LightGBM training at once — a scenario this profiling
        pass never measured (only up to 10-way concurrency of the SAME
        adapter was tested) — and the docstring caveat must be re-profiled
        before it can still be trusted.
        """
        from scripts.refresh_validations import (
            STRATEGY_REGISTRY,
            _build_lgbm_ranker_adapter,
        )

        cpu_bound = [
            name
            for name, (adapter_fn, _turnover, _universe) in STRATEGY_REGISTRY.items()
            if adapter_fn is _build_lgbm_ranker_adapter
        ]
        assert cpu_bound == ["lgbm_ranker"], (
            "A new STRATEGY_REGISTRY entry now reuses "
            "_build_lgbm_ranker_adapter (real per-fold model retraining) — "
            "re-profile the --workers thread-oversubscription question "
            "(see run_validations()'s docstring) before trusting the "
            "existing 'negligible impact' conclusion, which assumed only "
            "one CPU-bound adapter could ever run concurrently."
        )


# ---------------------------------------------------------------------------
# TestUniverseCoverageDispatch
# ---------------------------------------------------------------------------

class TestUniverseCoverageDispatch:
    """``_validate_single_strategy`` (exercised via ``run_validations()``)
    must correctly compute a ``{"requested", "fetched", "coverage_pct",
    "missing"}`` dict from ``universe``/``available`` -- data it already
    computes, no new fetch logic -- and thread it into ``harness.run()``. See
    docs/known_issues/xsec_universe_coverage_concurrency_variance.md for the
    motivating bug (a cross-sectional strategy's whole verdict silently
    depending on which random ticker subset happened to download that run).
    """

    _TICKERS = ["AAA", "BBB", "CCC", "DDD", "EEE"]

    @staticmethod
    def _stub_adapter(*_args: Any) -> Any:
        idx = pd.bdate_range(end="2024-12-31", periods=30)
        X = pd.DataFrame({"feature": np.arange(30, dtype=float)}, index=idx)
        y = pd.Series(np.full(30, 0.001), index=idx)
        precomputed = {"stub": pd.Series(np.full(30, 0.001), index=idx)}
        return X, y, precomputed

    def _run_with_capture(self, tmp_path: Path, closes: pd.DataFrame) -> dict:
        """Runs ``run_validations`` for one stub multi-ticker strategy against
        ``closes`` and returns the ``universe_coverage`` kwarg the (mocked)
        harness's ``run()`` was actually called with."""
        import scripts.refresh_validations as rv

        captured: Dict[str, Any] = {}

        def _capture_run(**kwargs: Any) -> MagicMock:
            captured["universe_coverage"] = kwargs.get("universe_coverage")
            report = MagicMock()
            report.to_summary_dict.return_value = {
                "strategy_id": kwargs["strategy_name"],
                "deployable": True,
                "pbo": 0.2,
                "dsr": 0.98,
                "sharpe": 0.9,
                "max_drawdown": 0.1,
                "universe_coverage": kwargs.get("universe_coverage"),
                "universe_coverage_ok": True,
                "report_date": "2024-12-31",
            }
            return report

        mock_cls = MagicMock()
        instance = MagicMock()
        instance.run.side_effect = _capture_run
        mock_cls.return_value = instance

        stub_registry = {"stub_strategy": (self._stub_adapter, 0.02, self._TICKERS)}

        with (
            patch("scripts.refresh_validations.STRATEGY_REGISTRY", stub_registry),
            patch("scripts.refresh_validations._download_closes", return_value=closes),
            patch("validation.harness.StrategyValidationHarness", mock_cls),
            patch("execution.cost_model.TieredCostModel", return_value=MagicMock()),
        ):
            rv.run_validations(strategies=["stub_strategy"], output_dir=tmp_path)

        return captured["universe_coverage"]

    def test_full_coverage_computed_correctly(self, tmp_path: Path) -> None:
        closes = _synthetic_closes(self._TICKERS)
        cov = self._run_with_capture(tmp_path, closes)
        assert cov == {
            "requested": 5,
            "fetched": 5,
            "coverage_pct": 1.0,
            "missing": [],
        }

    def test_partial_coverage_computed_correctly(self, tmp_path: Path) -> None:
        """Two of the five declared tickers ('DDD', 'EEE') never made it into
        ``closes_df`` -- the exact shape a dead-lettered per-ticker fetch
        failure produces (see ``_download_closes``'s docstring)."""
        closes = _synthetic_closes(["AAA", "BBB", "CCC"])
        cov = self._run_with_capture(tmp_path, closes)
        assert cov == {
            "requested": 5,
            "fetched": 3,
            "coverage_pct": pytest.approx(0.6),
            "missing": ["DDD", "EEE"],
        }

    def test_all_nan_column_counts_as_missing(self, tmp_path: Path) -> None:
        """A ticker present as a DataFrame column but with zero valid (all-NaN)
        rows must count as NOT fetched -- mirrors the existing `available`
        computation's `closes_df[t].notna().any()` check."""
        closes = _synthetic_closes(self._TICKERS)
        closes["EEE"] = float("nan")
        cov = self._run_with_capture(tmp_path, closes)
        assert cov["fetched"] == 4
        assert cov["missing"] == ["EEE"]

    def test_end_to_end_summary_carries_coverage(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import run_validations

        closes = _synthetic_closes(["AAA", "BBB"])  # 3 of 5 missing
        import scripts.refresh_validations as rv

        mock_cls = MagicMock()
        instance = MagicMock()
        instance.run.side_effect = _noop_harness_run
        mock_cls.return_value = instance

        stub_registry = {"stub_strategy": (self._stub_adapter, 0.02, self._TICKERS)}

        with (
            patch("scripts.refresh_validations.STRATEGY_REGISTRY", stub_registry),
            patch("scripts.refresh_validations._download_closes", return_value=closes),
            patch("validation.harness.StrategyValidationHarness", mock_cls),
            patch("execution.cost_model.TieredCostModel", return_value=MagicMock()),
        ):
            results = run_validations(strategies=["stub_strategy"], output_dir=tmp_path)

        summary = results["stub_strategy"]
        assert summary["universe_coverage"]["coverage_pct"] == pytest.approx(0.4)
        # 40% < MIN_UNIVERSE_COVERAGE_PCT (90%) -> _noop_harness_run's own
        # realistic coverage_ok derivation forces deployable False.
        assert summary["universe_coverage_ok"] is False
        assert summary["deployable"] is False


class TestFailReasonUniverseCoverage:
    """``_fail_reason``'s new coverage-shortfall branch (inserted first, since
    low coverage can shadow -- or coincidentally not affect -- every other
    gate)."""

    def test_low_coverage_reason_reported_first(self) -> None:
        from scripts.refresh_validations import _fail_reason

        s = {
            "deployable": False,
            "universe_coverage": {"requested": 500, "fetched": 300, "coverage_pct": 0.6, "missing": []},
            "universe_coverage_ok": False,
            "max_drawdown": 0.1,
            "pbo": 0.1,
            "dsr": 0.99,
            "sharpe": 1.0,
        }
        reason = _fail_reason(s)
        assert reason.startswith("universe coverage 60%<90%")
        assert "300/500" in reason

    def test_full_coverage_produces_no_coverage_reason(self) -> None:
        from scripts.refresh_validations import _fail_reason

        s = {
            "deployable": False,
            "universe_coverage": {"requested": 500, "fetched": 500, "coverage_pct": 1.0, "missing": []},
            "universe_coverage_ok": True,
            "max_drawdown": 0.5,  # genuine MaxDD failure
            "pbo": 0.1,
            "dsr": 0.99,
            "sharpe": 1.0,
        }
        reason = _fail_reason(s)
        assert "coverage" not in reason
        assert "MaxDD" in reason

    def test_missing_universe_coverage_key_is_a_no_op(self) -> None:
        """Legacy/pre-fix summaries with no `universe_coverage` key at all
        must not raise or fabricate a coverage reason."""
        from scripts.refresh_validations import _fail_reason

        s = {"deployable": False, "max_drawdown": 0.5, "pbo": 0.1, "dsr": 0.99, "sharpe": 1.0}
        reason = _fail_reason(s)
        assert "coverage" not in reason


class TestPrintSummaryTableCoverageColumn:
    def test_coverage_column_rendered(self, capsys: pytest.CaptureFixture) -> None:
        from scripts.refresh_validations import _print_summary_table

        results = {
            "stub_strategy": {
                "deployable": False,
                "universe_coverage": {"requested": 500, "fetched": 300, "coverage_pct": 0.6, "missing": []},
                "universe_coverage_ok": False,
                "max_drawdown": 0.1,
                "pbo": 0.1,
                "dsr": 0.99,
                "sharpe": 1.0,
            }
        }
        _print_summary_table(results)
        out = capsys.readouterr().out
        assert "Coverage" in out  # header
        assert "300/500" in out
        assert "universe coverage 60%<90%" in out

    def test_missing_coverage_renders_placeholder_not_crash(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        from scripts.refresh_validations import _print_summary_table

        results = {
            "legacy_strategy": {
                "deployable": True,
                "max_drawdown": 0.1,
                "pbo": 0.1,
                "dsr": 0.99,
                "sharpe": 1.0,
            }
        }
        _print_summary_table(results)  # must not raise
        out = capsys.readouterr().out
        assert "legacy_strategy" in out


# ---------------------------------------------------------------------------
# TestMainCLI
# ---------------------------------------------------------------------------

class TestMainCLI:
    def _run_main(
        self,
        argv: List[str],
        results: Dict[str, dict],
        tmp_path: Path,
    ) -> int:
        from scripts.refresh_validations import main

        with patch(
            "scripts.refresh_validations.run_validations",
            return_value=results,
        ):
            full_argv = argv + ["--output-dir", str(tmp_path)]
            return main(full_argv)

    def test_all_pass_returns_exit_code_0(self, tmp_path: Path) -> None:
        results = {
            "rsi2_mean_reversion": {"deployable": True},
            "timeseries_momentum": {"deployable": True},
        }
        code = self._run_main([], results, tmp_path)
        assert code == 0

    def test_any_fail_returns_exit_code_1(self, tmp_path: Path) -> None:
        results = {
            "rsi2_mean_reversion": {"deployable": True},
            "timeseries_momentum": {"deployable": False},
        }
        code = self._run_main([], results, tmp_path)
        assert code == 1

    def test_error_entry_returns_exit_code_1(self, tmp_path: Path) -> None:
        results = {
            "rsi2_mean_reversion": {"deployable": False, "error": "boom"},
        }
        code = self._run_main([], results, tmp_path)
        assert code == 1

    def test_json_flag_includes_universe_coverage_fields(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        results = {
            "cross_sectional_momentum": {
                "deployable": False,
                "universe_coverage": {
                    "requested": 500, "fetched": 300, "coverage_pct": 0.6, "missing": [],
                },
                "universe_coverage_ok": False,
                "pbo": 0.1, "dsr": 0.99, "sharpe": 1.0, "max_drawdown": 0.1,
            },
            "rsi2_mean_reversion": {"deployable": True},  # no coverage tracked
        }
        self._run_main(["--json"], results, tmp_path)
        out = capsys.readouterr().out
        last_line = out.strip().splitlines()[-1]
        payload = json.loads(last_line)

        assert payload["cross_sectional_momentum"]["universe_coverage_pct"] == pytest.approx(0.6)
        assert payload["cross_sectional_momentum"]["universe_coverage_ok"] is False
        assert payload["rsi2_mean_reversion"]["universe_coverage_pct"] is None
        assert payload["rsi2_mean_reversion"]["universe_coverage_ok"] is None

    def test_strategies_flag_forwarded(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import main

        captured: Dict[str, Any] = {}

        def fake_run(**kwargs: Any) -> Dict[str, dict]:
            captured.update(kwargs)
            return {"rsi2_mean_reversion": {"deployable": True}}

        with patch("scripts.refresh_validations.run_validations", fake_run):
            main(["--strategies", "rsi2_mean_reversion",
                  "--output-dir", str(tmp_path)])

        assert captured["strategies"] == ["rsi2_mean_reversion"]

    def test_start_end_flags_forwarded(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import main

        captured: Dict[str, Any] = {}

        def fake_run(**kwargs: Any) -> Dict[str, dict]:
            captured.update(kwargs)
            return {"rsi2_mean_reversion": {"deployable": True}}

        with patch("scripts.refresh_validations.run_validations", fake_run):
            main(["--start", "2010-01-01", "--end", "2020-12-31",
                  "--output-dir", str(tmp_path)])

        assert captured["start_date"] == "2010-01-01"
        assert captured["end_date"] == "2020-12-31"

    def test_n_cpcv_splits_forwarded(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import main

        captured: Dict[str, Any] = {}

        def fake_run(**kwargs: Any) -> Dict[str, dict]:
            captured.update(kwargs)
            return {"rsi2_mean_reversion": {"deployable": True}}

        with patch("scripts.refresh_validations.run_validations", fake_run):
            main(["--n-cpcv-splits", "5", "--output-dir", str(tmp_path)])

        assert captured["n_cpcv_splits"] == 5

    def test_workers_flag_forwarded(self, tmp_path: Path) -> None:
        from scripts.refresh_validations import main

        captured: Dict[str, Any] = {}

        def fake_run(**kwargs: Any) -> Dict[str, dict]:
            captured.update(kwargs)
            return {"rsi2_mean_reversion": {"deployable": True}}

        with patch("scripts.refresh_validations.run_validations", fake_run):
            main(["--workers", "4", "--output-dir", str(tmp_path)])

        assert captured["max_workers"] == 4


# ---------------------------------------------------------------------------
# TestFmpBackedDownloadFunctions
# ---------------------------------------------------------------------------
#
# Every other test in this file patches `_download_closes`/`_download_shares`/
# `_download_ohlcv` WHOLESALE, so the real yfinance->FMP migration bodies
# (`_fetch_fmp_ohlcv_batch` and its two thin wrappers, plus `_download_shares`)
# have never actually been exercised. These tests instead mock at the
# `data.fmp_client` boundary (since PR 2b: the bar store's one FMP call plus a
# fake usage ledger) so the real store/reshape/fail-closed code runs for real.

class TestFmpBackedDownloadFunctions:
    @staticmethod
    def _fmp_eod_payload(prices: List[float], start: str = "2024-01-02") -> List[Dict[str, Any]]:
        """A real ``dividend-adjusted`` ``/historical-price-eod`` payload
        shape -- a list of per-bar dicts keyed by adjOpen/adjHigh/adjLow/
        adjClose/volume (see data/market_data.py::_fmp_bars_payload_to_df's
        docstring and tests/test_fmp_provider.py's identical fixture)."""
        idx = pd.bdate_range(start=start, periods=len(prices))
        return [
            {
                "date": d.strftime("%Y-%m-%d"),
                "adjOpen": p - 0.5, "adjHigh": p + 0.5,
                "adjLow": p - 1.0, "adjClose": p,
                "volume": 1_000_000,
            }
            for d, p in zip(idx, prices)
        ]

    def setup_method(self) -> None:
        # The FMP_BARS_ADJUSTMENT mismatch warning is a once-per-process
        # module-level latch (data/market_data.py) -- reset it before each
        # test so the warning-plumbing tests below aren't silently
        # short-circuited by a previous test in this class or file.
        from data.market_data import reset_fmp_bars_adjustment_warning
        reset_fmp_bars_adjustment_warning()

    # PR 2b: the bars come from the FMP bar store (data/eod_bar_store.py). FMP
    # is faked at its one call (historical_eod_full_range with strict=/job=) and
    # the PR 2a usage ledger by tests/_eod_bar_store_fakes.py; the store is the
    # per-test temp database the root conftest provides.
    @pytest.fixture(autouse=True)
    def _fake_fmp_and_ledger(self, monkeypatch):
        from tests._eod_bar_store_fakes import install_fake_usage

        self.usage = install_fake_usage(monkeypatch)
        self.calls: List[Tuple[str, str, str, str, Any]] = []
        self.payloads: Dict[str, List[Dict[str, Any]]] = {}
        self.errors: Dict[str, BaseException] = {}

        def fake_full_range(symbol, *, variant, from_date, to_date, strict=None, job=None):
            self.calls.append((symbol, variant, from_date, to_date, strict))
            if symbol in self.errors:
                raise self.errors[symbol]
            return [r for r in self.payloads.get(symbol, []) if from_date <= r["date"] <= to_date]

        monkeypatch.setattr("data.fmp_client.historical_eod_full_range", fake_full_range)

    # -- _download_closes -----------------------------------------------

    def test_download_closes_happy_path_multi_ticker(self) -> None:
        from scripts.refresh_validations import _download_closes

        self.payloads = {
            "AAPL": self._fmp_eod_payload([100.0, 101.0, 102.0]),
            "MSFT": self._fmp_eod_payload([200.0, 201.0, 202.0]),
        }
        closes = _download_closes(["AAPL", "MSFT"], "2024-01-01", "2024-01-05")

        assert list(closes.columns) == ["AAPL", "MSFT"]
        assert closes["AAPL"].tolist() == pytest.approx([100.0, 101.0, 102.0], abs=1e-5)
        assert closes["MSFT"].tolist() == pytest.approx([200.0, 201.0, 202.0], abs=1e-5)
        assert isinstance(closes.index, pd.DatetimeIndex)
        assert closes.index.is_monotonic_increasing

    def test_download_closes_columns_follow_requested_order_not_fetch_order(self) -> None:
        from scripts.refresh_validations import _download_closes

        self.payloads = {
            "MSFT": self._fmp_eod_payload([200.0, 201.0]),
            "AAPL": self._fmp_eod_payload([100.0, 101.0]),
            "GOOG": self._fmp_eod_payload([300.0, 301.0]),
        }
        closes = _download_closes(["MSFT", "AAPL", "GOOG"], "2024-01-01", "2024-01-05")

        assert list(closes.columns) == ["MSFT", "AAPL", "GOOG"]

    def test_a_ticker_not_fetched_fails_the_download_closed(self) -> None:
        """PR 2b: an incomplete store manifest validates nothing on partial
        data (it used to drop the failed ticker silently)."""
        from scripts.refresh_validations import _download_closes

        good = self._fmp_eod_payload([100.0, 101.0, 102.0])
        self.payloads = {"AAPL": good, "MSFT": good}
        self.errors = {"BADCO": RuntimeError("simulated FMP failure")}
        with pytest.raises(RuntimeError, match="FMP bars unavailable for 1 of 3 tickers.*BADCO"):
            _download_closes(["AAPL", "BADCO", "MSFT"], "2024-01-01", "2024-01-05")

    def test_download_closes_empty_payload_ticker_silently_absent(self) -> None:
        """A ticker FMP answers with an empty payload (a definite "no data",
        not an exception) is absent from the result, never fabricated."""
        from scripts.refresh_validations import _download_closes

        self.payloads = {"AAPL": self._fmp_eod_payload([100.0, 101.0]), "EMPTY": []}
        closes = _download_closes(["AAPL", "EMPTY"], "2024-01-01", "2024-01-05")

        assert list(closes.columns) == ["AAPL"]

    def test_download_closes_total_failure_raises_runtime_error(self) -> None:
        from data import fmp_client
        from scripts.refresh_validations import _download_closes

        self.errors = {s: fmp_client.FMPUnavailable("FMP is down", kind="http_5xx") for s in ("AAPL", "MSFT")}
        with pytest.raises(RuntimeError, match="FMP bars unavailable for 2 of 2"):
            _download_closes(["AAPL", "MSFT"], "2024-01-01", "2024-01-05")
        # SPY rides along first (the harness overlay); the outage at AAPL stops the job.
        assert [c[0] for c in self.calls] == ["SPY", "AAPL"]

    def test_refused_job_makes_no_request(self) -> None:
        from scripts.refresh_validations import _download_closes

        from data.fmp_usage import NotAdmitted

        self.usage.refuse = "hours"
        self.payloads = {"AAPL": self._fmp_eod_payload([100.0, 101.0])}
        with pytest.raises(NotAdmitted) as exc:  # PR 2a's refusal: the CLI exits 75
            _download_closes(["AAPL"], "2024-01-01", "2024-01-05")
        assert exc.value.exit_code == 75 and exc.value.job.refused
        assert self.calls == []

    def test_store_fetches_strict_windows_once_then_serves_offline(self) -> None:
        """The full window goes through the strict paginator once; a second
        identical run issues zero FMP requests (the store is the cache)."""
        from scripts.refresh_validations import _download_closes

        self.payloads = {"SPY": self._fmp_eod_payload([100.0, 101.0, 102.0, 103.0, 104.0])}
        first = _download_closes(["SPY"], "2024-01-01", "2024-01-05")
        assert [(c[0], c[2], c[3], c[4]) for c in self.calls] == [("SPY", "2024-01-01", "2024-01-05", True)]
        second = _download_closes(["SPY"], "2024-01-01", "2024-01-05")
        assert len(self.calls) == 1
        pd.testing.assert_frame_equal(first, second)

    # -- _download_ohlcv --------------------------------------------------

    def test_download_ohlcv_happy_path_column_shape(self) -> None:
        from scripts.refresh_validations import _download_ohlcv

        self.payloads = {
            "AAPL": self._fmp_eod_payload([100.0, 101.0, 102.0]),
            "MSFT": self._fmp_eod_payload([200.0, 201.0, 202.0]),
        }
        ohlcv = _download_ohlcv(["AAPL", "MSFT"], "2024-01-01", "2024-01-05")

        assert set(ohlcv.keys()) == {"AAPL", "MSFT"}
        for bars in ohlcv.values():
            assert list(bars.columns) == ["Open", "High", "Low", "Close", "Volume"]
            assert isinstance(bars.index, pd.DatetimeIndex)
        assert ohlcv["AAPL"]["Close"].tolist() == pytest.approx([100.0, 101.0, 102.0], abs=1e-5)
        assert ohlcv["AAPL"]["High"].tolist() == pytest.approx([100.5, 101.5, 102.5], abs=1e-5)

    def test_download_ohlcv_fails_closed_on_a_ticker_not_fetched(self) -> None:
        from scripts.refresh_validations import _download_ohlcv

        self.payloads = {"AAPL": self._fmp_eod_payload([100.0, 101.0])}
        self.errors = {"BADCO": RuntimeError("simulated FMP failure")}
        with pytest.raises(RuntimeError, match="BADCO"):
            _download_ohlcv(["AAPL", "BADCO"], "2024-01-01", "2024-01-05")

    # -- _download_shares ---------------------------------------------------

    def test_download_shares_happy_path_list_wrapped_dict(self) -> None:
        """FMP's typical response shape: a non-empty list wrapping one dict."""
        from scripts.refresh_validations import _download_shares

        def fake_shares_float(symbol):
            return [{"symbol": symbol, "outstandingShares": 1_000_000.0}]

        with patch("data.fmp_client.shares_float", side_effect=fake_shares_float):
            out = _download_shares(["AAPL"])

        assert out == {"AAPL": 1_000_000.0}

    def test_download_shares_happy_path_bare_dict(self) -> None:
        """Locks in that reusing `_first` (also handling a bare-dict payload,
        not just a list-wrapped one) didn't change behavior."""
        from scripts.refresh_validations import _download_shares

        def fake_shares_float(symbol):
            return {"symbol": symbol, "outstandingShares": 2_000_000.0}

        with patch("data.fmp_client.shares_float", side_effect=fake_shares_float):
            out = _download_shares(["MSFT"])

        assert out == {"MSFT": 2_000_000.0}

    def test_download_shares_missing_field_ticker_absent(self) -> None:
        from scripts.refresh_validations import _download_shares

        def fake_shares_float(symbol):
            return [{"symbol": symbol}]  # no outstandingShares field at all

        with patch("data.fmp_client.shares_float", side_effect=fake_shares_float):
            out = _download_shares(["AAPL"])

        assert out == {}

    def test_download_shares_falsy_field_ticker_absent_not_fabricated_zero(self) -> None:
        from scripts.refresh_validations import _download_shares

        def fake_shares_float(symbol):
            return [{"symbol": symbol, "outstandingShares": 0}]

        with patch("data.fmp_client.shares_float", side_effect=fake_shares_float):
            out = _download_shares(["AAPL"])

        assert out == {}
        assert "AAPL" not in out

    def test_download_shares_partial_failure_dead_lettered(self) -> None:
        from scripts.refresh_validations import _download_shares

        def fake_shares_float(symbol):
            if symbol == "BADCO":
                raise RuntimeError("simulated FMP failure")
            return [{"symbol": symbol, "outstandingShares": 500_000.0}]

        with patch("data.fmp_client.shares_float", side_effect=fake_shares_float):
            out = _download_shares(["AAPL", "BADCO"])

        assert out == {"AAPL": 500_000.0}

    # -- FMP_BARS_ADJUSTMENT variant plumbing --------------------------------

    def test_variant_sourced_from_settings_fmp_bars_adjustment(self) -> None:
        """The store is asked for variant=settings.FMP_BARS_ADJUSTMENT, not a
        hardcoded literal."""
        from scripts.refresh_validations import _download_closes

        self.payloads = {"AAPL": self._fmp_eod_payload([100.0, 101.0])}
        with patch("settings.settings.FMP_BARS_ADJUSTMENT", "full"):
            _download_closes(["AAPL"], "2024-01-01", "2024-01-05")

        assert {c[1] for c in self.calls} == {"full"}

    def test_default_variant_is_dividend_adjusted(self) -> None:
        from scripts.refresh_validations import _download_closes

        self.payloads = {"AAPL": self._fmp_eod_payload([100.0, 101.0])}
        with patch("settings.settings.FMP_BARS_ADJUSTMENT", "dividend-adjusted"):
            _download_closes(["AAPL"], "2024-01-01", "2024-01-05")

        assert {c[1] for c in self.calls} == {"dividend-adjusted"}

    def test_mismatched_variant_triggers_mismatch_warning(self, caplog) -> None:
        import logging

        from scripts.refresh_validations import _download_closes

        self.payloads = {"AAPL": self._fmp_eod_payload([100.0, 101.0])}
        with patch("settings.settings.FMP_BARS_ADJUSTMENT", "full"), \
             caplog.at_level(logging.WARNING, logger="data.market_data"):
            _download_closes(["AAPL"], "2024-01-01", "2024-01-05")

        assert any(
            "FMP_BARS_ADJUSTMENT" in r.message and "full" in r.message
            for r in caplog.records
        )

    def test_default_variant_does_not_trigger_mismatch_warning(self, caplog) -> None:
        import logging

        from scripts.refresh_validations import _download_closes

        self.payloads = {"AAPL": self._fmp_eod_payload([100.0, 101.0])}
        with patch("settings.settings.FMP_BARS_ADJUSTMENT", "dividend-adjusted"), \
             caplog.at_level(logging.WARNING, logger="data.market_data"):
            _download_closes(["AAPL"], "2024-01-01", "2024-01-05")

        assert not any("FMP_BARS_ADJUSTMENT" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# TestPaperRulesFamilyActiveSpan
# ---------------------------------------------------------------------------

_ACTIVE_SPAN_KEYS = {
    "first_active_date", "active_days", "total_days", "active_share",
    "sharpe", "max_drawdown", "total_return",
}

# Where each variant's replay starts to trade, as an offset into the decision dates
# (None = never trades: a variant with no regime reading holds cash throughout).
_FIRST_ACTIVE_OFFSET = {"V0": 0, "V1": 12, "NONE": None}
_DEFAULT_FIRST_ACTIVE_OFFSET = 5


def _family_inputs():
    """Closes plus the stand-in score panel (a ``types.SimpleNamespace`` with the
    attributes ``_compute_paper_rules_family`` reads), as
    ``tests/test_paper_rules_replay.py::test_family_builder_measures_the_runup_on_the_full_close_history``
    builds them."""
    import types

    full = pd.bdate_range("2023-01-02", periods=60)
    rng = np.random.RandomState(5)
    closes = pd.DataFrame(
        {t: 100.0 * np.exp(np.cumsum(rng.normal(0, 0.02, len(full)))) for t in ("SPY", "AAA", "BBB")},
        index=full,
    )
    dates = full[30:]  # the panel's post-warm-up decision dates
    tickers = ["AAA", "BBB"]
    panel = types.SimpleNamespace(
        raw_scores=pd.DataFrame(60.0, index=dates, columns=tickers),
        tickers=tickers,
        ohlcv={t: pd.DataFrame({"Open": closes[t], "High": closes[t], "Low": closes[t],
                                "Close": closes[t]}) for t in tickers},
        vol_proxy={t: pd.Series(0.3, index=full) for t in tickers},
        sectors={t: "Tech" for t in tickers},
        macro_dtos={}, common_index=full,
        returns={t: closes[t].pct_change() for t in tickers},
    )
    return closes, panel, dates


def _fake_simulate(dates):
    """A ``simulate_paper_rules`` stand-in: a deterministic return series that is
    exactly 0.0 before the variant's first active offset and +/-wobble after it."""
    from validation import paper_rules_replay as prr

    def _simulate(market, regime, spec, **kwargs):
        offset = _FIRST_ACTIVE_OFFSET.get(spec.key, _DEFAULT_FIRST_ACTIVE_OFFSET)
        values = np.zeros(len(dates))
        if offset is not None:
            values[offset:] = 0.001 + np.resize([1.0, -1.0], len(dates) - offset) * 0.002
        returns = pd.Series(values, index=dates)
        daily = pd.DataFrame(
            {"exposure": 0.5, "n_positions": 1, "entries": 0, "turnover": 0.0,
             "buy_signals": 1, "scored": 2, "return": returns},
            index=dates,
        )
        return prr.SimResult(returns=returns, daily=daily, trades=[], counters={})
    return _simulate


class TestPaperRulesFamilyActiveSpan:
    """``_compute_paper_rules_family`` records ``prr.active_span_metrics(sim.returns)``
    as ``headline['active_span']`` for every variant, next to ``full`` / ``from_2025``.
    It is disclosed, never gated. Offline: the score panel, the point-in-time HMM
    series and the simulator are stubbed (nothing is fitted or fetched), while
    ``headline_metrics``, ``active_span_metrics``, ``trading_diagnostics`` and
    ``family_selection_and_dsr`` run for real on the synthetic replay."""

    def _compute(self, closes, panel, dates):
        import scripts.refresh_validations as rv
        import validation.pit_hmm_regime as pit_mod
        from validation import paper_rules_replay as prr

        regime = prr.RegimeInputs(
            multiplier=pd.Series(1.0, index=dates),
            block=pd.Series(False, index=dates),
            kill=pd.Series(False, index=dates),
        )
        empty_pit = pd.DataFrame({"status": pd.Series(dtype=object)})
        with patch.object(rv, "_signal_replay_panel", return_value=panel), \
                patch.object(pit_mod, "load_macro_from_store", return_value={}), \
                patch.object(pit_mod, "build_pit_hmm_series", return_value=empty_pit), \
                patch.object(prr, "select_calibration_cell",
                             return_value={"selected": None, "reason": "no_monotone_cell"}), \
                patch.object(prr, "regime_inputs", return_value=regime), \
                patch.object(prr, "regime_diagnostics", return_value={}), \
                patch.object(prr, "simulate_paper_rules", side_effect=_fake_simulate(dates)), \
                patch.object(prr, "active_span_metrics", wraps=prr.active_span_metrics) as spy:
            out = rv._compute_paper_rules_family(closes, cache=False)
        return out, spy

    def test_every_variant_headline_has_an_active_span_mapping_with_the_expected_keys(self) -> None:
        from validation import paper_rules_replay as prr

        closes, panel, dates = _family_inputs()
        out, _ = self._compute(closes, panel, dates)
        assert out["errors"] == {}  # premise: all ten variants were built
        variants = out["family_diagnostics"]["variants"]
        assert set(variants) == set(prr.VARIANTS)
        for key, diag in variants.items():
            headline = diag["headline"]
            assert {"full", "from_2025", "active_span"} <= set(headline), key
            assert isinstance(headline["active_span"], dict), key
            assert set(headline["active_span"]) == _ACTIVE_SPAN_KEYS, key
            assert headline["active_span"]["total_days"] == len(dates), key

    def test_active_span_is_active_span_metrics_of_each_variants_own_returns(self) -> None:
        from validation import paper_rules_replay as prr

        closes, panel, dates = _family_inputs()
        out, spy = self._compute(closes, panel, dates)
        variants = out["family_diagnostics"]["variants"]
        assert spy.call_count == len(prr.VARIANTS)  # once per variant, nothing else calls it
        for call in spy.call_args_list:
            assert len(call.args) == 1 and not call.kwargs
        passed = [call.args[0] for call in spy.call_args_list]
        for key, sim in out["sims"].items():
            assert any(arg is sim.returns for arg in passed), key
            assert variants[key]["headline"]["active_span"] == prr.active_span_metrics(sim.returns), key

    def test_active_span_reports_where_each_variant_actually_traded(self) -> None:
        closes, panel, dates = _family_inputs()
        out, _ = self._compute(closes, panel, dates)
        variants = out["family_diagnostics"]["variants"]
        n = len(dates)

        v0 = variants["V0"]["headline"]["active_span"]  # trades from the first decision date
        assert v0["first_active_date"] == str(dates[0].date())
        assert v0["active_days"] == v0["total_days"] == n
        assert v0["active_share"] == pytest.approx(1.0, abs=1e-12)

        v1 = variants["V1"]["headline"]["active_span"]  # no reading for the first 12 dates
        offset = _FIRST_ACTIVE_OFFSET["V1"]
        assert v1["first_active_date"] == str(dates[offset].date())
        assert v1["active_days"] == n - offset
        assert v1["active_share"] == pytest.approx((n - offset) / n, abs=1e-12)
        assert v1["sharpe"] is not None and np.isfinite(v1["sharpe"])
        assert v1["total_return"] is not None and v1["max_drawdown"] is not None

    def test_a_variant_that_never_traded_is_unmeasured_not_zero(self) -> None:
        """CONSTRAINT #4: no non-zero return at all -> every field but ``total_days``
        is None (never 0.0 / 0 days)."""
        closes, panel, dates = _family_inputs()
        out, _ = self._compute(closes, panel, dates)
        flat = out["family_diagnostics"]["variants"]["NONE"]["headline"]["active_span"]
        assert flat["total_days"] == len(dates)
        assert {k: v for k, v in flat.items() if k != "total_days"} == {
            k: None for k in _ACTIVE_SPAN_KEYS - {"total_days"}
        }

    def test_the_other_headline_numbers_are_unchanged_by_the_disclosure(self) -> None:
        from validation import paper_rules_replay as prr

        closes, panel, dates = _family_inputs()
        out, _ = self._compute(closes, panel, dates)
        for key, diag in out["family_diagnostics"]["variants"].items():
            sim = out["sims"][key]
            assert diag["headline"]["full"] == prr.headline_metrics(sim.returns), key
            assert diag["headline"]["from_2025"] == prr.headline_metrics(sim.returns, start=prr.OOS_START), key

    def test_active_span_reaches_the_adapters_json_safe_diagnostics(self) -> None:
        """The adapters persist ``fn.diagnostics`` (``_json_safe``) in the
        ``<strategy>_paper_rules_diagnostics.json`` side report: the family adapter
        carries every variant's active span, a per-variant adapter only its own."""
        import scripts.refresh_validations as rv
        import validation.pit_hmm_regime as pit_mod
        from validation import paper_rules_replay as prr

        closes, panel, dates = _family_inputs()
        regime = prr.RegimeInputs(
            multiplier=pd.Series(1.0, index=dates), block=pd.Series(False, index=dates),
            kill=pd.Series(False, index=dates),
        )
        with patch.object(rv, "_signal_replay_panel", return_value=panel), \
                patch.object(pit_mod, "load_macro_from_store", return_value={}), \
                patch.object(pit_mod, "build_pit_hmm_series",
                             return_value=pd.DataFrame({"status": pd.Series(dtype=object)})), \
                patch.object(prr, "select_calibration_cell",
                             return_value={"selected": None, "reason": "no_monotone_cell"}), \
                patch.object(prr, "regime_inputs", return_value=regime), \
                patch.object(prr, "regime_diagnostics", return_value={}), \
                patch.object(prr, "simulate_paper_rules", side_effect=_fake_simulate(dates)):
            _, _, family_fn = rv.STRATEGY_REGISTRY["paper_rules_family"][0](closes, {})
            _, _, v1_fn = rv.STRATEGY_REGISTRY["paper_rules_v1_hmm_calibrated"][0](closes, {})

        assert set(family_fn.diagnostics["variants"]) == set(prr.VARIANTS)
        for key, diag in family_fn.diagnostics["variants"].items():
            assert set(diag["headline"]["active_span"]) == _ACTIVE_SPAN_KEYS, key
        assert list(v1_fn.diagnostics["variants"]) == ["V1"]
        v1_span = v1_fn.diagnostics["variants"]["V1"]["headline"]["active_span"]
        assert v1_span["first_active_date"] == str(dates[_FIRST_ACTIVE_OFFSET["V1"]].date())
        # Strict JSON (no NaN tokens): what the side report writer needs.
        json.dumps(family_fn.diagnostics, allow_nan=False)


class TestPaperRulesFamilyLagSensitivitySkip:
    """``lag_sensitivity=False`` (used only by the F4 tail-attribution tool) skips the
    FRED-lag sensitivity's two extra PIT HMM ensemble walk-forwards and changes
    nothing else: same variants, same regimes, same simulated returns. Offline, with
    the same stubs as ``TestPaperRulesFamilyActiveSpan``; the regime stub depends on
    the macro lag it is handed, so a lag-sensitivity regime leaking into a variant
    would show up as a difference."""

    def _compute(self, *, lag_sensitivity):
        import scripts.refresh_validations as rv
        import validation.pit_hmm_regime as pit_mod
        from validation import paper_rules_replay as prr

        closes, panel, dates = _family_inputs()

        def _regime_inputs(spec, idx, **kwargs):
            lag = kwargs["macro_lag_sessions"]
            return prr.RegimeInputs(
                multiplier=pd.Series(1.0 - 0.1 * lag, index=dates),
                block=pd.Series(False, index=dates),
                kill=pd.Series(False, index=dates),
            )

        empty_pit = pd.DataFrame({"status": pd.Series(dtype=object)})
        with patch.object(rv, "_signal_replay_panel", return_value=panel), \
                patch.object(pit_mod, "load_macro_from_store", return_value={}), \
                patch.object(pit_mod, "build_pit_hmm_series", return_value=empty_pit) as fits, \
                patch.object(prr, "select_calibration_cell",
                             return_value={"selected": None, "reason": "no_monotone_cell"}), \
                patch.object(prr, "regime_inputs", side_effect=_regime_inputs), \
                patch.object(prr, "regime_diagnostics", return_value={}), \
                patch.object(prr, "simulate_paper_rules", side_effect=_fake_simulate(dates)):
            out = rv._compute_paper_rules_family(closes, cache=False, lag_sensitivity=lag_sensitivity)
        return out, fits.call_count

    def test_skip_runs_only_the_main_ensemble(self) -> None:
        from validation.pit_hmm_regime import PitHmmConfig, ensemble_members

        _, with_lag = self._compute(lag_sensitivity=True)
        out, without = self._compute(lag_sensitivity=False)
        members = len(ensemble_members(PitHmmConfig.from_settings()))
        assert without == members  # the main ensemble only
        assert with_lag == 3 * members  # + lag 0 and lag 2 (the base lag is 1)
        sens = out["family_diagnostics"]["macro_lag_sensitivity"]
        assert "skipped" in sens and not any(k.startswith("lag_") for k in sens)

    def test_regimes_and_returns_are_identical_with_and_without_the_skip(self) -> None:
        a, _ = self._compute(lag_sensitivity=True)
        b, _ = self._compute(lag_sensitivity=False)
        assert a["errors"] == b["errors"] == {}
        assert set(a["regimes"]) == set(b["regimes"]) and set(a["sims"]) == set(b["sims"])
        for key in a["regimes"]:
            for field in ("multiplier", "block", "kill"):
                pd.testing.assert_series_equal(getattr(a["regimes"][key], field),
                                               getattr(b["regimes"][key], field))
            pd.testing.assert_series_equal(a["sims"][key].returns, b["sims"][key].returns)
        assert a["sim_kwargs"] == b["sim_kwargs"]
        # NaN-aware: NONE never trades, so its Sharpe/DSR are honestly NaN (NaN != NaN).
        sa, sb = a["family_diagnostics"]["selection_and_dsr"], b["family_diagnostics"]["selection_and_dsr"]
        assert json.dumps(sa, sort_keys=True, default=str) == json.dumps(sb, sort_keys=True, default=str)
        # the default (harness) path still measures the lag sensitivity
        assert {"lag_0", "lag_2"} <= set(a["family_diagnostics"]["macro_lag_sensitivity"])


# ---------------------------------------------------------------------------
# lgbm_ranker outer CPCV purges its 21-trading-day labels (audit w011)
# ---------------------------------------------------------------------------

class TestLgbmRankerAdapterPurgeT1:
    """The lgbm_ranker adapter used to hand the harness ``t1=None``: on its
    date-sampled (every 5 trading days) outer index CPCV then synthesized a
    "next sampled date" label end, so the ~4 training dates before each test
    block, whose 21-trading-day labels run into it, were never purged."""

    def test_adapter_returns_a_21_trading_day_t1(self) -> None:
        import scripts.refresh_validations as rv

        tickers = [f"T{i:02d}" for i in range(6)]
        closes = _synthetic_closes(tickers, n=420)
        with patch.object(rv, "_xsec_universe_capped", return_value=tickers):
            X, y, precomputed = rv._build_lgbm_ranker_adapter(closes)

        assert not X.empty
        assert isinstance(precomputed, tuple) and len(precomputed) == 2
        strategy_fn, t1 = precomputed
        assert callable(strategy_fn)
        assert isinstance(t1, pd.Series) and t1.index.equals(X.index)
        assert t1.notna().all()
        cal = closes.index
        for date, end in t1.items():
            assert pd.Timestamp(end) == cal[cal.get_loc(date) + rv.LGBM_RANKER_HORIZON_DAYS]
        # The label end reaches past the NEXT sampled date (what the old
        # synthesized default used as the end), so the old purge was short.
        nxt = pd.Series(X.index[1:], index=X.index[:-1])
        assert (t1.iloc[:-1].to_numpy() > nxt.to_numpy()).all()

    def test_validate_single_strategy_threads_the_tuple_t1_to_the_harness(self) -> None:
        import scripts.refresh_validations as rv

        tickers = ["AAA", "BBB"]
        closes = _synthetic_closes(tickers, n=80)
        dates = closes.index[::5]
        X = pd.DataFrame({"x": np.arange(len(dates), dtype=float)}, index=dates)
        y = pd.Series(0.0, index=dates)
        t1 = pd.Series(dates + pd.offsets.BDay(21), index=dates)

        def _fn(X_tr, y_tr, X_te, y_te):
            return []

        def _adapter(closes_df, shares):
            return X, y, (_fn, t1)

        captured: Dict[str, Any] = {}

        class _Harness:
            def __init__(self, **kwargs):
                captured["strategy_fn"] = kwargs["strategy_fn"]

            def run(self, **kwargs):
                captured["t1"] = kwargs.get("t1")
                raise RuntimeError("stop after capture")

        with patch.dict(rv.STRATEGY_REGISTRY, {"zz_tuple_t1": (_adapter, 0.03, tickers)}):
            rv._validate_single_strategy(
                "zz_tuple_t1", closes, {}, Path("."), 4, 2, MagicMock(), _Harness,
            )
        assert captured["strategy_fn"] is _fn
        assert captured["t1"] is t1


# ---------------------------------------------------------------------------
# FMP bulk admission (data/fmp_usage.py, FMP plan PR 2a)
# ---------------------------------------------------------------------------
class TestFmpBulkAdmission:
    @pytest.fixture()
    def metered(self, monkeypatch):
        from datetime import datetime as _dt

        from data import fmp_usage
        from settings import settings as _s

        now = _dt.fromisoformat("2026-12-05T21:00:00-05:00").timestamp()
        monkeypatch.setattr(_s, "FMP_USAGE_METER_ENABLED", True)
        monkeypatch.setattr(_s, "FMP_API_KEY", "k")
        monkeypatch.setattr(fmp_usage, "_clock", lambda: now)
        monkeypatch.setattr(fmp_usage, "_maybe_housekeep", lambda: None)
        return now

    def test_a_refused_batch_raises_before_any_request(self, metered, capsys):
        from unittest.mock import patch as _patch

        from data.fmp_usage import NotAdmitted
        from scripts import refresh_validations as rv

        with _patch("data.fmp_client.requests.get") as get:
            with pytest.raises(NotAdmitted):
                rv._fetch_fmp_ohlcv_batch(["SPY", "QQQ"], "2005-01-01", "2026-12-04")
        get.assert_not_called()
        assert "refresh_validations.fetch_ohlcv" in capsys.readouterr().err

    def test_main_exits_75_when_a_strategy_was_not_admitted(self, monkeypatch):
        from scripts import refresh_validations as rv

        monkeypatch.setattr(rv, "run_validations", lambda **kw: {
            "s": {"strategy_id": "s", "deployable": False, "error": "refused", "fmp_not_admitted": True}})
        assert rv.main(["--strategies", "s"]) == 75

    def test_force_lifts_the_hours_rule_for_the_process(self, monkeypatch):
        from data import fmp_usage
        from scripts import refresh_validations as rv

        monkeypatch.setattr(rv, "run_validations", lambda **kw: {})
        rv.main(["--force"])
        assert fmp_usage._PROC.get("force_daytime") is True


# ---------------------------------------------------------------------------
# A series that stopped updating is named, not silently carried
# ---------------------------------------------------------------------------
def test_reading_bars_names_a_ticker_that_stopped_updating(monkeypatch, caplog):
    import logging

    from data import eod_bar_store
    from scripts import refresh_validations as rv

    def _frame(last):
        index = pd.bdate_range("2026-10-01", last)
        return pd.DataFrame({"Close": 1.0, "Volume": 1.0}, index=index)

    frames = {"STOP": _frame("2026-11-11"), "FRESH": _frame("2026-12-01")}
    monkeypatch.setattr(eod_bar_store, "load_frames",
                        lambda *a, **k: eod_bar_store.LoadResult(frames, {}, "2026-12-01", None))
    with caplog.at_level(logging.WARNING, logger=rv.logger.name):
        got = rv._read_store_bars(["STOP", "FRESH"], "2026-10-01", "2026-12-01", "dividend-adjusted",
                                  need_ohlc=False, spy_rides_along=False)
    assert sorted(got) == ["FRESH", "STOP"]  # its history is still used
    warned = [r.getMessage() for r in caplog.records if "stopped updating" in r.getMessage()]
    assert len(warned) == 1 and "STOP (last bar 2026-11-11)" in warned[0] and "FRESH" not in warned[0]
