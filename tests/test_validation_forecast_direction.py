"""
tests/test_validation_forecast_direction.py

Tests for scripts.refresh_validations's forecast_direction_arima_hw adapter --
the honest, narrower backtest for the Forecast Aligned Pilot
(pilots/catalog.py).

Fast, offline unit tests (default suite) use TINY synthetic windows (a
handful of tickers/weeks) so the real ARIMA/Holt-Winters fits stay
sub-second-to-a-few-seconds per test -- this adapter's own docstring
documents that a REAL full run (5yr x 52 weeks x 10 tickers) takes several
minutes, which is why no test here exercises that full scope.

One @pytest.mark.network integration test runs the adapter against real
FMP-sourced closes (via scripts.refresh_validations._download_closes --
FMP-only since the 2026-08-21 yfinance-to-FMP migration, no yfinance
fallback) through StrategyValidationHarness end-to-end -- asserting only
that the report is well-formed, NEVER that deployable is True. That test
restores a real FMP_API_KEY from the raw .env file for its own scope (the
session-wide conftest.py autouse fixture blanks every SECRET_KEYS field,
including FMP_API_KEY, for every test -- deliberate for test isolation, but
it means this one test's live network call needs its own explicit,
narrowly-scoped credential restoration) and skips honestly, rather than
failing, when no real key is available in the raw .env at all.
"""
from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from dotenv import dotenv_values

import settings as settings_module

import scripts.refresh_validations as refresh_validations
from scripts.refresh_validations import (
    FORECAST_DIRECTION_CURATED_UNIVERSE,
    FORECAST_DIRECTION_HORIZON_DAYS,
    FORECAST_DIRECTION_UNIVERSE,
    FORECAST_DIRECTION_WINDOW_YEARS,
    _build_forecast_direction_adapter,
    _weekly_rebalance_dates,
)


def _synthetic_closes(tickers, n_days: int = 90, start: str = "2023-01-01", seed: int = 5,
                      drift: float = 0.0003, vol: float = 0.01) -> pd.DataFrame:
    idx = pd.bdate_range(start=start, periods=n_days)
    rng = np.random.RandomState(seed)
    data = {}
    for t in tickers:
        rets = rng.normal(drift, vol, n_days)
        data[t] = 150.0 * np.cumprod(1 + rets)
    return pd.DataFrame(data, index=idx)


@pytest.fixture(autouse=True)
def _liquid_dollar_volume(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name trades $100M a day, so the offline tests never open the bar
    store. The network test keeps the real loader; the floor itself is tested in
    ``tests/test_validation_liquidity_floor.py``."""
    if request.node.get_closest_marker("network"):
        return

    def _liquid(tickers, first_date, last_date, *, force=False):
        idx = pd.bdate_range("2004-06-01", "2026-12-31")
        return pd.DataFrame(100e6, index=idx, columns=list(tickers))

    monkeypatch.setattr(refresh_validations, "_load_dollar_volume", _liquid)


# ---------------------------------------------------------------------------
# TestWeeklyRebalanceDates
# ---------------------------------------------------------------------------

class TestWeeklyRebalanceDates:
    def test_returns_one_date_per_week(self) -> None:
        idx = pd.bdate_range("2023-01-01", periods=60)  # ~12 weeks
        dates = _weekly_rebalance_dates(idx)
        assert 10 <= len(dates) <= 14

    def test_every_date_is_a_real_trading_day(self) -> None:
        idx = pd.bdate_range("2023-01-01", periods=60)
        dates = _weekly_rebalance_dates(idx)
        for d in dates:
            assert d in idx

    def test_dates_are_sorted_ascending(self) -> None:
        idx = pd.bdate_range("2023-01-01", periods=60)
        dates = _weekly_rebalance_dates(idx)
        assert dates == sorted(dates)

    def test_empty_index_returns_empty_list(self) -> None:
        idx = pd.DatetimeIndex([])
        assert _weekly_rebalance_dates(idx) == []


# ---------------------------------------------------------------------------
# TestBuildForecastDirectionAdapter
# ---------------------------------------------------------------------------

class _TrendStubEngine:
    """Cheap stand-in for ``forecasting_engine.ForecastingEngine`` that skips
    the real statsmodels ARIMA/Holt-Winters MLE fits and instead returns a
    deterministic trend extrapolation. Unlike ``_AlwaysFailEngine`` below
    (used by ``test_failed_fits_are_skipped_not_fabricated``), this stub
    always "succeeds" so ``_build_forecast_direction_adapter``'s
    ``candidates`` filter stays non-empty at every rebalance date -- the
    real ``ForecastAlignmentSignal.compute()`` call, the score ``.ffill()``,
    and the score-weighted portfolio construction all still genuinely
    execute; only the two MLE fit calls themselves are stubbed out.

    ``run_arima_fit`` stashes ``history[-1]`` as its "fitted" sentinel
    (mirroring the real adapter call site, which never passes ``history``
    into ``forecast_from_arima_fit`` directly) so ``forecast_from_arima_fit``
    can derive its +2% trend price from it.
    """

    def run_arima_fit(self, history, *a, **k):
        return float(history[-1])

    def forecast_from_arima_fit(self, fitted, days_forward):
        return float(fitted) * 1.02

    def run_holt_winters_fit(self, history, *a, **k):
        return float(history[-1])

    def forecast_from_hw_fit(self, fitted, days_forward, history):
        return float(history[-1]) * 0.99


class TestBuildForecastDirectionAdapter:
    def test_returns_three_items_and_variant(self) -> None:
        closes = _synthetic_closes(["AAPL", "JNJ"], n_days=90)
        X, y, pre = _build_forecast_direction_adapter(closes)

        assert not X.empty and not y.empty
        assert "ForecastDirection_Composite" in X.columns
        assert set(pre.keys()) == {"ForecastDirection_ScoreWeighted"}
        assert pre["ForecastDirection_ScoreWeighted"].index.equals(y.index)

    def test_empty_closes_degrades_cleanly(self) -> None:
        X, y, pre = _build_forecast_direction_adapter(pd.DataFrame())
        assert X.empty and y.empty and pre == {}

    def test_insufficient_history_degrades_cleanly(self) -> None:
        """Fewer than 60 rows total (even after the 5yr window trim) -> empty
        result, never a fabricated forecast (CONSTRAINT #4)."""
        closes = _synthetic_closes(["AAPL"], n_days=20)
        X, y, pre = _build_forecast_direction_adapter(closes)
        assert X.empty and y.empty and pre == {}

    def test_window_is_bounded_to_five_years(self) -> None:
        """A closes frame spanning far more than 5 years must be trimmed --
        the returned index's span must not exceed ~5 years + a small margin.

        The 5yr window trim happens on the closes/date index BEFORE any
        ARIMA/Holt-Winters fit runs (see _build_forecast_direction_adapter),
        so the returned X.index reflects that trim independent of fit
        outcomes -- what this test actually checks is fit-outcome-
        irrelevant. The real statsmodels MLE fits are therefore stubbed out
        via ``_TrendStubEngine`` (~260 weekly rebalances of real ARIMA +
        Holt-Winters fits over a synthetic 10yr frame previously made this
        the second-slowest test in CI, ~131s, purely to assert an index
        span). Real historical fits (at 90-day scale) are still exercised
        by the sibling tests in this class (test_returns_three_items_and_variant,
        test_score_weighted_book_not_rank_based, test_no_lookahead_shift1,
        test_real_forecast_alignment_signal_reused) and by
        TestForecastDirectionIntegration's real FMP end-to-end test.
        """
        idx = pd.bdate_range("2005-01-01", periods=252 * 10)  # ~10 years
        rng = np.random.RandomState(1)
        closes = pd.DataFrame(
            {"AAPL": 100.0 * np.cumprod(1 + rng.normal(0.0003, 0.01, len(idx)))},
            index=idx,
        )

        import forecasting_engine

        original_cls = forecasting_engine.ForecastingEngine
        try:
            forecasting_engine.ForecastingEngine = lambda: _TrendStubEngine()
            X, y, pre = _build_forecast_direction_adapter(closes)
        finally:
            forecasting_engine.ForecastingEngine = original_cls

        span_years = (X.index[-1] - X.index[0]).days / 365.25
        assert span_years <= FORECAST_DIRECTION_WINDOW_YEARS + 0.5

    def test_score_weighted_book_not_rank_based(self) -> None:
        """Weights must sum (in absolute value) to <= 1.0 each day -- a
        score-weighted book, not a top-half equal-weight rank cut."""
        closes = _synthetic_closes(["AAPL", "JNJ", "XOM"], n_days=90)
        X, y, pre = _build_forecast_direction_adapter(closes)
        # Strategy return magnitude on any day is bounded by the largest
        # single-name daily return (weights sum to <=1 in absolute value).
        assert pre["ForecastDirection_ScoreWeighted"].abs().max() < 1.0

    def test_no_lookahead_shift1(self) -> None:
        closes = _synthetic_closes(["AAPL"], n_days=70)
        cutoff = closes.index[40]

        _, _, pre_orig = _build_forecast_direction_adapter(closes)
        val_orig = pre_orig["ForecastDirection_ScoreWeighted"].loc[cutoff]

        perturbed = closes.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        _, _, pre_pert = _build_forecast_direction_adapter(perturbed)
        val_pert = pre_pert["ForecastDirection_ScoreWeighted"].loc[cutoff]

        assert val_orig == pytest.approx(val_pert)

    def test_real_forecast_alignment_signal_reused(self) -> None:
        """The adapter must call the REAL ForecastAlignmentSignal.compute(),
        not a hand-rolled reimplementation -- verified by monkeypatching it
        and asserting it was actually invoked."""
        import scripts.refresh_validations as rv
        from signals.forecast_alignment import ForecastAlignmentSignal

        calls = []
        original_compute = ForecastAlignmentSignal.compute

        def _spy_compute(self, row, context):
            calls.append(dict(row))
            return original_compute(self, row, context)

        # A genuine trend (0.5%/day, low noise), so the forecast clears the
        # adapter's 1.5% conviction threshold and compute() is reached. The
        # old near-driftless fixture only got there because ARIMA's
        # trend='t' and Holt-Winters' always-on trend extrapolated noise;
        # since the 2026-11-19 finding-12 fix (ARIMA trend='n', Holt-Winters
        # level-only by AICc) a driftless series rightly forecasts ~flat.
        closes = _synthetic_closes(["AAPL"], n_days=90, drift=0.005, vol=0.003)
        orig = ForecastAlignmentSignal.compute
        try:
            ForecastAlignmentSignal.compute = _spy_compute
            rv._build_forecast_direction_adapter(closes)
        finally:
            ForecastAlignmentSignal.compute = orig

        assert len(calls) > 0
        for call in calls:
            assert "current_price" in call and "forecast_price" in call

    def test_failed_fits_are_skipped_not_fabricated(self) -> None:
        """When both ARIMA and Holt-Winters fail to fit for every rebalance
        date, the resulting composite must be all-NaN-collapsed-to-zero, not
        a fabricated nonzero score (CONSTRAINT #4)."""
        import scripts.refresh_validations as rv

        class _AlwaysFailEngine:
            def run_arima_fit(self, *a, **k):
                return None

            def forecast_from_arima_fit(self, *a, **k):
                return 0.0

            def run_holt_winters_fit(self, *a, **k):
                return None

            def forecast_from_hw_fit(self, fitted, days_forward, history):
                return float(history[-1])

        closes = _synthetic_closes(["AAPL"], n_days=90)

        import forecasting_engine

        original_cls = forecasting_engine.ForecastingEngine
        try:
            forecasting_engine.ForecastingEngine = lambda: _AlwaysFailEngine()
            X, y, pre = rv._build_forecast_direction_adapter(closes)
        finally:
            forecasting_engine.ForecastingEngine = original_cls

        assert (pre["ForecastDirection_ScoreWeighted"] == 0.0).all()

    def test_universe_constant_matches_edgar_pit_universe(self) -> None:
        """The lazily-evaluated universe must ALWAYS contain the curated
        10-large-cap + SPY baseline as a SUBSET -- this is the load-bearing
        invariant docs/signals/forecast_alignment.md documents ("the same
        10-ticker universe as the EDGAR PIT adapters") and the reason
        _get_forecast_direction_universe() unions the operator's tracked
        universe onto this baseline rather than replacing it (see that
        function's own docstring for the confirmed-live regression this
        guards against: an operator's real held positions silently replacing
        the documented benchmark with an unrelated, non-reproducible set of
        tickers)."""
        universe = FORECAST_DIRECTION_UNIVERSE()
        assert isinstance(universe, list)
        assert len(universe) > 0
        assert set(FORECAST_DIRECTION_CURATED_UNIVERSE).issubset(set(universe)), (
            "the curated EDGAR-PIT-matching baseline must always be present, "
            f"regardless of the operator's tracked universe; got {universe}"
        )
        assert "SPY" in universe


# ---------------------------------------------------------------------------
# TestPerfSmoke -- caps wall-clock on a tiny window
# ---------------------------------------------------------------------------

class TestPerfSmoke:
    def test_tiny_window_completes_quickly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """2 tickers x ~3 months must refit WEEKLY, not daily -- the guard against
        an accidental daily-refit regression (which would ~5x the fit count).

        The name is historical: this used to assert ``wall-clock < 30s``, which failed
        intermittently under ``-n auto`` and passed alone, because a loaded machine
        stretches wall-clock without doing more work. CPU time is no better (measured:
        about 5 CPU-s alone, 24-27 CPU-s under contention, since the BLAS/OpenMP threads
        spin-wait). What the guard protects is the NUMBER OF FITS, so it counts them,
        delegating to the real fit functions so the build still runs end to end."""
        from forecasting_engine import ForecastingEngine

        calls = {"arima": 0, "hw": 0}
        real_arima = ForecastingEngine.run_arima_fit
        real_hw = ForecastingEngine.run_holt_winters_fit

        def counting_arima(self, *args, **kwargs):
            calls["arima"] += 1
            return real_arima(self, *args, **kwargs)

        def counting_hw(self, *args, **kwargs):
            calls["hw"] += 1
            return real_hw(self, *args, **kwargs)

        monkeypatch.setattr(ForecastingEngine, "run_arima_fit", counting_arima)
        monkeypatch.setattr(ForecastingEngine, "run_holt_winters_fit", counting_hw)

        tickers, n_days = ["AAPL", "JNJ"], 65
        _build_forecast_direction_adapter(_synthetic_closes(tickers, n_days=n_days))

        weekly_dates_max = -(-n_days // 5) + 1  # ceil(n_days / 5) weekly dates, +1 for a partial week
        assert calls["arima"] > 0 and calls["hw"] > 0, "no fits ran: the guard would be vacuous"
        assert calls["arima"] <= len(tickers) * weekly_dates_max, (
            f"{calls['arima']} ARIMA fits for {len(tickers)} tickers over {n_days} days "
            f"(weekly ceiling {len(tickers) * weekly_dates_max}) -- possible daily-refit regression"
        )
        assert calls["hw"] <= len(tickers) * weekly_dates_max, (
            f"{calls['hw']} Holt-Winters fits (weekly ceiling "
            f"{len(tickers) * weekly_dates_max}) -- possible daily-refit regression"
        )
        assert calls["arima"] == calls["hw"], "the two models must be refit on the same dates"


# ---------------------------------------------------------------------------
# TestForecastDirectionIntegration -- real FMP-sourced closes + real harness
# (opt-in, network-marked)
# ---------------------------------------------------------------------------

class TestForecastDirectionIntegration:
    pytestmark = pytest.mark.network

    def test_forecast_direction_runs_end_to_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Real FMP-sourced closes (trimmed internally to 1yr via a short
        --start/--end window to keep CI runtime bounded) through the real
        harness. Only asserts the report is well-formed -- NEVER that
        deployable is True (CONSTRAINT #4).

        ``_download_closes`` is FMP-only (no yfinance fallback -- see the
        2026-08-21 migration in scripts/refresh_validations.py) and
        conftest.py's session-wide autouse fixture deliberately blanks
        ``settings.settings.FMP_API_KEY`` (an ``env_io.SECRET_KEYS`` member)
        for every test, including this one, for isolation. Since this is the
        one test in the suite whose entire job IS to exercise that live
        network call, it restores a real key from the raw ``.env`` file
        (bypassing the already-scrubbed settings singleton) for its own
        scope only, and skips -- honestly, not a fabricated pass -- when no
        real key is present anywhere (a credential-less CI/sandbox
        environment genuinely cannot run this opt-in network test)."""
        real_key = dotenv_values(settings_module.ENV_PATH).get("FMP_API_KEY") or ""
        if not real_key:
            pytest.skip(
                "No real FMP_API_KEY in .env -- this network-marked test needs "
                "live FMP credentials and cannot run in a credential-less "
                "environment."
            )
        monkeypatch.setattr(settings_module.settings, "FMP_API_KEY", real_key)

        from execution.cost_model import TieredCostModel
        from validation.harness import StrategyValidationHarness
        from scripts.refresh_validations import _download_closes, _make_strategy_fn

        tickers = ["AAPL", "JNJ"]
        closes = _download_closes(tickers, "2023-01-01", "2023-12-31")
        assert len(closes) > 100

        X, y, precomputed = _build_forecast_direction_adapter(closes)
        assert not X.empty and precomputed

        strategy_fn = _make_strategy_fn(precomputed, turnover=0.05)
        harness = StrategyValidationHarness(
            strategy_fn=strategy_fn,
            universe_fn=lambda: tickers,
            cost_model=TieredCostModel(),
        )
        report = harness.run(
            start_date="2023-01-01", end_date="2023-12-31",
            X=X, y=y, strategy_name="forecast_direction_arima_hw",
        )
        summary = report.to_summary_dict()
        assert isinstance(summary["deployable"], bool)
        assert np.isfinite(summary["sharpe"])
        assert np.isfinite(summary["max_drawdown"])
