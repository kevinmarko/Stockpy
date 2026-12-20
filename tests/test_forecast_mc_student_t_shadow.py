"""
tests/test_forecast_mc_student_t_shadow.py
==========================================
The ``monte_carlo_t`` shadow (2026-12): the Monte Carlo simulation re-run
with unit-variance Student-t daily shocks at the GJR-GARCH-t fit's own ``nu``,
recorded to the forecast ledger with its own band so ``coverage_report`` /
interval scoring can compare it with the Gaussian band. Measurement only.

Covers:

* ``GarchVolatilityEstimator.estimate_gjr_garch_fit``: arch's ``nu`` param
  name, ``fitted`` False on the fallback, the term-structure wrapper staying
  byte-identical, and a lookahead perturbation;
* ``ForecastingEngine._mc_student_t_band``: unit variance of the scaled
  shocks, the point (median), the refusals, and the band vs the Gaussian band
  at nu=5 (equal or slightly narrower: see docs/architecture/signal-engines.md);
* ``generate_forecast``: every no-row case, the row with its band, and the
  published columns / every other ledger row byte-identical with and without
  the shadow;
* the naive gate and the skill weights never admitting or weighting it.

Every ledger write goes to a temp SQLite file.
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
import volatility.garch as garch_mod
from forecasting.forecast_tracker import (
    ALL_MODEL_NAMES,
    MODEL_ARIMA,
    MODEL_MONTE_CARLO,
    MODEL_MONTE_CARLO_MEDIAN,
    MODEL_MONTE_CARLO_T,
    NON_BLEND_MODEL_NAMES,
    RETIRED_MODEL_NAMES,
    _SKILL_ARITHMETIC_EXCLUDED,
    ForecastTracker,
    compute_naive_gate,
    compute_skill_weights_from_stats,
)
from forecasting_engine import MC_T_MIN_NU, ForecastingEngine
from volatility.garch import GarchVolatilityEstimator

FORECAST_NOW = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
HORIZONS = (10, 30, 60, 90)


def _ohlcv(n: int = 320, seed: int = 7, nu: float = 5.0) -> pd.DataFrame:
    """Fat-tailed synthetic daily bars (Student-t log returns, ~1.5%/day)."""
    rng = np.random.default_rng(seed)
    r = 0.0002 + 0.015 * rng.standard_t(nu, n) * math.sqrt((nu - 2) / nu)
    close = 100.0 * np.exp(np.cumsum(r))
    idx = pd.bdate_range("2025-06-02", periods=n)
    return pd.DataFrame({"Open": close, "High": close * 1.005, "Low": close * 0.995,
                         "Close": close, "Volume": 1_000_000.0}, index=idx)


@pytest.fixture
def no_prophet(monkeypatch):
    # Prophet is slow and irrelevant to the Monte Carlo rows.
    monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", False)


def _ledger_rows(db: str):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT model_name, horizon_days, forecast_price, forecast_lower, forecast_upper, "
            "band_scale, gate_fallback, gate_admitted, blend_models "
            "FROM forecast_errors ORDER BY model_name, horizon_days"
        ).fetchall()


def _run(tmp_path, name: str, **kw):
    """One generate_forecast on a fresh temp ledger. Returns (results, rows)."""
    db = str(tmp_path / f"{name}.db")
    engine = ForecastingEngine(tracker=ForecastTracker(db_path=db))
    df = _ohlcv()
    results = engine.generate_forecast(
        pd.Series({"sector": "Technology", "Symbol": "TSTX"}),
        current_price=float(df["Close"].iloc[-1]),
        history_series=df["Close"], history_df=df,
        forecast_now=FORECAST_NOW, **kw,
    )
    return results, _ledger_rows(db)


def _t_rows(rows):
    return [r for r in rows if r[0] == MODEL_MONTE_CARLO_T]


def _patch_fit(monkeypatch, *, nu="real", fitted=True):
    """Wrap the real fit, overriding nu / fitted (the sigmas stay real)."""
    real = GarchVolatilityEstimator.estimate_gjr_garch_fit

    def fake(self, df, horizons=(1,)):
        out = real(self, df, horizons)
        if out is None:
            return None
        out = dict(out)
        if nu != "real":
            out["nu"] = nu
        out["fitted"] = fitted
        return out

    monkeypatch.setattr(GarchVolatilityEstimator, "estimate_gjr_garch_fit", fake)


# ---------------------------------------------------------------------------
# estimate_gjr_garch_fit
# ---------------------------------------------------------------------------

class TestGarchFit:
    def test_arch_names_the_student_t_dof_nu(self):
        """Pins the arch param name the fit reads (``params["nu"]``)."""
        pytest.importorskip("arch")
        from arch import arch_model
        r = _ohlcv()["Close"].pct_change().dropna() * 100
        res = arch_model(r, vol="GARCH", p=1, o=1, q=1, dist="t").fit(update_freq=0, disp="off")
        assert "nu" in res.params.index

    def test_fit_reports_a_finite_nu(self):
        pytest.importorskip("arch")
        fit = GarchVolatilityEstimator().estimate_gjr_garch_fit(_ohlcv(), horizons=(1, 10, 30))
        assert fit is not None and fit["fitted"] is True
        assert fit["nu"] is not None and math.isfinite(fit["nu"]) and fit["nu"] > 2.0
        assert set(fit["term_structure"]) == {1, 10, 30}

    def test_wrapper_returns_exactly_the_fit_term_structure(self):
        df = _ohlcv()
        est = GarchVolatilityEstimator()
        hs = (1, 10, 30, 60, 90)
        assert est.estimate_gjr_garch_volatility_term_structure(df, horizons=hs) == \
            est.estimate_gjr_garch_fit(df, horizons=hs)["term_structure"]

    def test_fallback_is_not_fitted_and_has_no_nu(self, monkeypatch):
        monkeypatch.setattr(garch_mod, "ARCH_AVAILABLE", False)
        df = _ohlcv()
        fit = GarchVolatilityEstimator().estimate_gjr_garch_fit(df, horizons=(1, 10))
        assert fit["fitted"] is False and fit["nu"] is None
        flat = df["Close"].pct_change().dropna().tail(20).std() * np.sqrt(252)
        assert fit["term_structure"] == {1: pytest.approx(flat), 10: pytest.approx(flat)}

    def test_failed_fit_is_not_fitted(self, monkeypatch):
        pytest.importorskip("arch")

        def boom(*a, **k):
            raise RuntimeError("no fit")

        monkeypatch.setattr(garch_mod, "arch_model", boom)
        fit = GarchVolatilityEstimator().estimate_gjr_garch_fit(_ohlcv(), horizons=(1,))
        assert fit["fitted"] is False and fit["nu"] is None

    def test_insufficient_history_is_none(self):
        assert GarchVolatilityEstimator().estimate_gjr_garch_fit(_ohlcv(n=15)) is None

    def test_lookahead_perturbation(self):
        """Mutating bars after t leaves the fit on bars <= t bit-identical."""
        pytest.importorskip("arch")
        df = _ohlcv()
        cut = 250
        mutated = df.copy()
        mutated.iloc[cut:, :4] = mutated.iloc[cut:, :4].to_numpy() * np.linspace(0.5, 3.0, len(df) - cut)[:, None]
        est = GarchVolatilityEstimator()
        a = est.estimate_gjr_garch_fit(df.iloc[:cut], horizons=(1, 10, 30))
        b = est.estimate_gjr_garch_fit(mutated.iloc[:cut], horizons=(1, 10, 30))
        assert a == b
        # Not vacuous: the future bars do move a fit that is allowed to see them.
        full_a = est.estimate_gjr_garch_fit(df, horizons=(1, 10, 30))
        full_b = est.estimate_gjr_garch_fit(mutated, horizons=(1, 10, 30))
        assert full_a != full_b


# ---------------------------------------------------------------------------
# _mc_student_t_band
# ---------------------------------------------------------------------------

class TestStudentTBand:
    def test_scaled_shocks_have_unit_variance(self):
        rng = np.random.default_rng(0)
        for nu in (2.5, 4.0, 5.0, 10.0, 30.0):
            z = rng.standard_t(nu, 2_000_000) * math.sqrt((nu - 2.0) / nu)
            # nu=2.5 has an infinite 4th moment: a looser bound there.
            assert np.var(z) == pytest.approx(1.0, rel=0.10 if nu < 4 else 0.02)

    def test_one_day_quantile_matches_the_scaled_t(self):
        """h=1: p95 is exp(sigma * t_0.95(nu) * sqrt((nu-2)/nu)), i.e. the
        draws are unit variance and scaled by sigma (no band_scale)."""
        stats = pytest.importorskip("scipy.stats")
        fe = ForecastingEngine()
        nu, sigma = 5.0, 0.02
        _, p5, p95 = fe._mc_student_t_band(100.0, 0.0, sigma, nu, 1, simulations=400_000)
        q = stats.t.ppf(0.95, nu) * math.sqrt((nu - 2) / nu)  # 1.561
        assert math.log(p95 / 100.0) == pytest.approx(sigma * q, rel=0.01)
        assert math.log(100.0 / p5) == pytest.approx(sigma * q, rel=0.01)

    def test_long_horizon_variance_is_sigma_squared_times_h(self):
        # CLT: summed unit-variance shocks -> N(0, h); p95 log-return -> 1.645*sigma*sqrt(h).
        fe = ForecastingEngine()
        _, _, p95 = fe._mc_student_t_band(100.0, 0.0, 0.02, 5.0, 60, simulations=100_000)
        assert math.log(p95 / 100.0) == pytest.approx(1.6449 * 0.02 * math.sqrt(60), rel=0.02)

    def test_point_is_the_median_and_drift_has_no_ito_term(self):
        fe = ForecastingEngine()
        point, _, _ = fe._mc_student_t_band(100.0, 0.001, 0.02, 5.0, 30)
        assert point == pytest.approx(100.0 * math.exp(0.001 * 30), rel=1e-12)
        g = fe.run_monte_carlo(100.0, 0.001, 0.02, 30, return_median=True)
        assert point == pytest.approx(g[3], rel=0.01)  # the Gaussian median

    def test_dividend_shift_moves_only_the_band(self):
        fe = ForecastingEngine()
        a = fe._mc_student_t_band(100.0, 0.0, 0.02, 5.0, 30)
        b = fe._mc_student_t_band(100.0, 0.0, 0.02, 5.0, 30, band_log_shift=-0.01)
        assert b[0] == a[0]
        assert b[1] == pytest.approx(a[1] * math.exp(-0.01))
        assert b[2] == pytest.approx(a[2] * math.exp(-0.01))

    def test_same_seed_setting_is_deterministic(self):
        fe = ForecastingEngine()
        assert fe._mc_student_t_band(100.0, 0.0, 0.02, 5.0, 30) == fe._mc_student_t_band(100.0, 0.0, 0.02, 5.0, 30)

    @pytest.mark.parametrize("nu", [None, float("nan"), float("inf"), 2.0, MC_T_MIN_NU, 1.5, -3.0])
    def test_unusable_nu_is_refused(self, nu):
        assert ForecastingEngine()._mc_student_t_band(100.0, 0.0, 0.02, nu, 30) is None

    @pytest.mark.parametrize("mu,sigma", [(0.06, 0.02), (0.0, 0.6), (float("nan"), 0.02), (0.0, float("nan"))])
    def test_inputs_run_monte_carlo_refuses_are_refused(self, mu, sigma):
        assert ForecastingEngine()._mc_student_t_band(100.0, mu, sigma, 5.0, 30) is None

    @pytest.mark.parametrize("h,max_ratio", [(1, 0.96), (5, 0.995), (10, 1.0), (30, 1.005)])
    def test_band_vs_gaussian_at_nu5_is_equal_or_slightly_narrower(self, h, max_ratio):
        """The expected direction (do not tune toward it): a unit-variance
        t(5) has NARROWER 5/95 quantiles than N(0,1) (1.561 vs 1.645) and
        summed iid shocks converge to Gaussian, so the t band is narrower at
        h=1 (~5%) and approaches the Gaussian width as h grows."""
        fe = ForecastingEngine()
        n = 400_000 if h <= 10 else 100_000
        g = fe.run_monte_carlo(100.0, 0.0, 0.02, h, simulations=n)
        t = fe._mc_student_t_band(100.0, 0.0, 0.02, 5.0, h, simulations=n)
        ratio = math.log(t[2] / t[1]) / math.log(g[2] / g[1])
        assert 0.93 < ratio <= max_ratio


# ---------------------------------------------------------------------------
# generate_forecast: when a row is (and is not) recorded
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("no_prophet")
class TestShadowRow:
    def test_real_fit_records_a_row_with_its_own_band_per_horizon(self, tmp_path):
        pytest.importorskip("arch")
        _, rows = _run(tmp_path, "real")
        t_rows = _t_rows(rows)
        assert [r[1] for r in t_rows] == list(HORIZONS)
        mc = {r[1]: r for r in rows if r[0] == MODEL_MONTE_CARLO}
        for name, h, price, lo, hi, band_scale, *_ in t_rows:
            assert lo is not None and hi is not None and 0 < lo < price < hi
            assert band_scale is None  # never band-scaled
            assert (lo, hi) != (mc[h][3], mc[h][4])  # never the Gaussian band

    def test_no_nu_no_row(self, tmp_path, monkeypatch):
        _patch_fit(monkeypatch, nu=None)
        _, rows = _run(tmp_path, "nonu")
        assert _t_rows(rows) == []
        assert any(r[0] == MODEL_MONTE_CARLO for r in rows)  # the Gaussian row still is

    @pytest.mark.parametrize("nu", [float("nan"), 2.0, MC_T_MIN_NU])
    def test_unusable_nu_no_row(self, tmp_path, monkeypatch, nu):
        _patch_fit(monkeypatch, nu=nu)
        _, rows = _run(tmp_path, "badnu")
        assert _t_rows(rows) == []

    def test_fallback_fit_no_row_even_with_a_nu(self, tmp_path, monkeypatch):
        _patch_fit(monkeypatch, nu=5.0, fitted=False)
        _, rows = _run(tmp_path, "fallback")
        assert _t_rows(rows) == []

    def test_garch_sigma_off_no_row(self, tmp_path, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "FORECAST_USE_GARCH_SIGMA", False)
        _patch_fit(monkeypatch, nu=5.0)
        _, rows = _run(tmp_path, "garchoff")
        assert _t_rows(rows) == []

    def test_precomputed_term_structure_without_nu_no_row_and_no_refit(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(GarchVolatilityEstimator, "estimate_gjr_garch_fit",
                            lambda self, df, horizons=(1,): calls.append(1))
        ts = {h: 0.30 for h in HORIZONS}
        _, rows = _run(tmp_path, "pre", precomputed_garch_term_structure=ts)
        assert calls == []
        assert _t_rows(rows) == []

    def test_precomputed_term_structure_with_nu_records(self, tmp_path):
        ts = {h: 0.30 for h in HORIZONS}
        _, rows = _run(tmp_path, "prenu", precomputed_garch_term_structure=ts, precomputed_garch_nu=5.0)
        assert [r[1] for r in _t_rows(rows)] == list(HORIZONS)

    def test_refused_gaussian_mc_no_row(self, tmp_path, monkeypatch):
        _patch_fit(monkeypatch, nu=5.0)
        nan4 = (float("nan"),) * 4
        monkeypatch.setattr(ForecastingEngine, "run_monte_carlo", lambda self, *a, **k: nan4)
        _, rows = _run(tmp_path, "mcnan")
        assert not any(r[0] in (MODEL_MONTE_CARLO, MODEL_MONTE_CARLO_T) for r in rows)

    def test_no_row_without_persist(self, tmp_path, monkeypatch):
        calls = []
        real = ForecastingEngine._mc_student_t_band
        monkeypatch.setattr(ForecastingEngine, "_mc_student_t_band",
                            lambda self, *a, **k: calls.append(1) or real(self, *a, **k))
        _patch_fit(monkeypatch, nu=5.0)
        _run(tmp_path, "nopersist", persist=False)
        assert calls == []


# ---------------------------------------------------------------------------
# Never published, never blended, never gated in
# ---------------------------------------------------------------------------

def _same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    return a == b


@pytest.mark.usefixtures("no_prophet")
class TestPublishedUnchanged:
    def test_results_and_other_ledger_rows_identical_with_and_without_shadow(self, tmp_path, monkeypatch):
        with monkeypatch.context() as m:
            _patch_fit(m, nu=None)
            res_off, rows_off = _run(tmp_path, "off")
        with monkeypatch.context() as m:
            _patch_fit(m, nu=5.0)
            res_on, rows_on = _run(tmp_path, "on")
        assert _t_rows(rows_off) == [] and len(_t_rows(rows_on)) == len(HORIZONS)
        # Every published column (Forecast_*, MC_Target, MC_Lower/Upper, the
        # gate disclosure keys, ...) is byte-identical.
        assert set(res_off) == set(res_on)
        for k in res_off:
            assert _same(res_off[k], res_on[k]), k
        for k in ("MC_Target", "MC_Lower", "MC_Upper"):
            assert k in res_on
        # Every other ledger row (blend, gated_blend, monte_carlo with its
        # band, monte_carlo_median, naive, ...) is identical too.
        others_on = [r for r in rows_on if r[0] != MODEL_MONTE_CARLO_T]
        assert others_on == rows_off

    def test_model_name_registration(self):
        assert MODEL_MONTE_CARLO_T in ALL_MODEL_NAMES
        assert MODEL_MONTE_CARLO_T in NON_BLEND_MODEL_NAMES
        assert MODEL_MONTE_CARLO_T in _SKILL_ARITHMETIC_EXCLUDED
        assert MODEL_MONTE_CARLO_T not in RETIRED_MODEL_NAMES

    def test_naive_gate_never_admits_it_even_with_superb_stats(self):
        superb = {"median_abs_log_error": 0.0001, "naive_median_abs_log_error": 0.05,
                  "n": 500, "n_eff": 500}
        ok = {"median_abs_log_error": 0.03, "naive_median_abs_log_error": 0.05, "n": 500, "n_eff": 500}
        stats = {MODEL_MONTE_CARLO_T: superb, MODEL_ARIMA: ok}
        d = compute_naive_gate(stats, [MODEL_MONTE_CARLO_T, MODEL_ARIMA], 0.005, 30)
        assert MODEL_MONTE_CARLO_T not in d["weights"]
        assert MODEL_MONTE_CARLO_T not in d["admitted"]
        assert d["admitted"] == [MODEL_ARIMA]
        only_t = compute_naive_gate({MODEL_MONTE_CARLO_T: superb}, [MODEL_MONTE_CARLO_T], 0.005, 30)
        assert only_t["fallback_to_naive"] is True and only_t["weights"] == {}

    def test_skill_weights_never_weight_it_or_end_the_cold_start(self):
        w = compute_skill_weights_from_stats(
            {MODEL_MONTE_CARLO_T: (500, 1e-9), MODEL_ARIMA: (500, 4.0), MODEL_MONTE_CARLO_MEDIAN: (500, 1.0)}, 30)
        assert MODEL_MONTE_CARLO_T not in w
        assert w == compute_skill_weights_from_stats(
            {MODEL_ARIMA: (500, 4.0), MODEL_MONTE_CARLO_MEDIAN: (500, 1.0)}, 30)
        # A mature shadow alone cannot end the cold start.
        cold = compute_skill_weights_from_stats(
            {MODEL_MONTE_CARLO_T: (500, 1e-9), MODEL_ARIMA: (3, 4.0)}, 30)
        assert cold == {MODEL_ARIMA: 1.0}

    def test_coverage_report_reads_its_band(self, tmp_path):
        t = ForecastTracker(db_path=str(tmp_path / "cov.db"))
        rep = t.coverage_report("TSTX", 10, model_name=MODEL_MONTE_CARLO_T,
                                window_days=60, min_obs=1)
        assert rep["model_name"] == MODEL_MONTE_CARLO_T
        assert rep["empirical_coverage"] is None  # no rows yet: never fabricated
