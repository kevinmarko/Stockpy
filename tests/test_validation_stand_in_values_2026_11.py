"""Regression tests for the 2026-11-18 validation honesty fixes, items 4-6:

4. Backfill meta-labeler bridge: a CORRECT short scores +1 (the target already
   means "direction was correct"), and events are aggregated to one
   observation per date before CPCV.
5. Family-wise DSR / Benjamini-Hochberg: per-strategy REAL moments; a
   single-trial DSR shortcut has p = NaN and is excluded from BH as "not
   tested" (never p = 0).
6. Remaining stand-in values are NaN (CPCV empty result, no-trade hit rate /
   average trade, forecast-backfill AUC/accuracy), the gate still fails
   closed on NaN, and the survivorship label says "cumulative".

Hand-worked expected values are in the comments. Fully offline.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

import validation.harness as harness_module
from execution.cost_model import TieredCostModel
from validation.harness import (
    StrategyValidationHarness,
    ValidationReport,
    compute_family_multiple_testing_report,
)
from validation.metrics import deflated_sharpe_ratio, run_cpcv_evaluation
from validation.multiple_testing import (
    deflated_sharpe_family, family_effective_trials, family_z_variance, format_multiple_testing_summary,
)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(
        harness_module, "get_universe_with_survivorship_warning",
        lambda _d: (["SYN"], {"n_current": 1, "n_at_date": 1,
                              "n_delisted_in_period": 0, "estimated_bias_pct": 0.5}),
    )
    monkeypatch.setattr(harness_module, "_spy_return_series", lambda oos_index, s, e: None)


# ---------------------------------------------------------------------------
# 4. Backfill meta-labeler bridge
# ---------------------------------------------------------------------------

class TestBackfillBridgeOutcomeSignAndDateAggregation:
    def _events(self):
        """40 dates x 5 events; every event is a SHORT (signal_sign = -1).

        target per date = [1, 1, 1, 0, 1] (4 correct calls, 1 wrong) on even
        dates, [0, 0, 1, 0, 0] on odd dates (1 correct, 4 wrong).
        With theta_c = 0 every event is taken (position = 1), so the per-date
        outcome is mean(2*target - 1):
          even: (1+1+1-1+1)/5 = +0.6     odd: (-1-1+1-1-1)/5 = -0.6
        The OLD outcome sign*(2*target-1) gave -0.6 on even dates (correct
        shorts scored as losses).
        """
        dates = pd.bdate_range("2020-01-01", periods=40)
        rows_dates, targets = [], []
        for i, d in enumerate(dates):
            pattern = [1, 1, 1, 0, 1] if i % 2 == 0 else [0, 0, 1, 0, 0]
            rows_dates.extend([d] * 5)
            targets.extend(pattern)
        rng = np.random.default_rng(3)
        X = pd.DataFrame({"f1": rng.normal(size=len(targets)), "f2": rng.normal(size=len(targets))})
        return X, pd.Series([-1] * len(targets)), pd.Series(targets), pd.Series(rows_dates), dates

    def test_correct_short_scores_plus_one_and_dates_are_aggregated(self, monkeypatch):
        import validation.metrics as metrics_module
        from ml.forecast_backfill_registry_bridge import compute_backfill_cpcv_metrics

        X, sign, target, dates_s, dates = self._events()
        captured = {}

        def _fake_cpcv(*, strategy_fn, X, y, t1, n_splits, n_test_splits, freq, **_kw):
            captured.update(strategy_fn=strategy_fn, X=X, y=y, t1=t1, freq=freq)
            return {"paths": []}

        monkeypatch.setattr(metrics_module, "run_cpcv_evaluation", _fake_cpcv)
        out = compute_backfill_cpcv_metrics(
            X, sign, target, dates_s, horizon_days=10, theta_c=0.0, n_estimators=5,
        )
        assert out == {"cpcv_dsr": None, "pbo": None, "mean_oos_sharpe": None, "selected_params": None}

        # One CPCV row per DATE (40), not per event (200). Each per-date
        # outcome is a 10-trading-day result, so it is annualized with
        # 252/10 = 25.2 (tests/test_backfill_purge_trading_days.py pins the
        # horizon/step declaration and the trading-day purge windows).
        assert len(captured["X"]) == 40
        assert captured["X"].index.is_unique
        assert captured["freq"] == pytest.approx(25.2)
        assert len(captured["t1"]) == 40

        Xo, yo = captured["X"], captured["y"]
        trials = captured["strategy_fn"](Xo.iloc[:30], yo.iloc[:30], Xo.iloc[30:], yo.iloc[30:])
        assert trials, "strategy_fn produced no trials"
        test_ret = trials[0]["test_returns"]
        assert list(test_ret.index) == list(dates[30:])
        expected = [0.6 if i % 2 == 0 else -0.6 for i in range(30, 40)]
        assert test_ret.tolist() == pytest.approx(expected)


# ---------------------------------------------------------------------------
# 5. Family-wise DSR and Benjamini-Hochberg
# ---------------------------------------------------------------------------

def _write_summary(dir_, sid, **payload):
    payload = {"strategy_id": sid, **payload}
    (dir_ / f"{sid}_validation_summary.json").write_text(json.dumps(payload), encoding="utf-8")


class TestFamilyMultipleTesting:
    def _setup(self, tmp_path):
        a_inputs = {"sr_observed": 1.2, "n_trials": 3, "sr_variance": 0.04, "skew": -0.3,
                    "kurtosis": 4.0, "n_observations": 1000.0, "freq": 252.0,
                    "single_trial_shortcut": False}
        d_inputs = {"sr_observed": 0.9, "n_trials": 4, "sr_variance": 0.02, "skew": 0.1,
                    "kurtosis": 3.5, "n_observations": 800.0, "freq": 252.0,
                    "single_trial_shortcut": False}
        b_inputs = {"sr_observed": 0.7, "n_trials": 1, "sr_variance": 1e-6, "skew": 0.0,
                    "kurtosis": 3.0, "n_observations": 500.0, "freq": 252.0,
                    "single_trial_shortcut": True}
        _write_summary(tmp_path, "a_tested", sharpe=1.1, dsr=0.99, n_trials=3, dsr_inputs=a_inputs)
        _write_summary(tmp_path, "b_shortcut", sharpe=0.8, dsr=1.0, n_trials=1, dsr_inputs=b_inputs)
        # Legacy summary (pre-2026-11-18): no dsr_inputs; n_trials=1 and DSR
        # exactly 1.0 is the shortcut.
        _write_summary(tmp_path, "c_legacy", sharpe=0.6, dsr=1.0, n_trials=1)
        _write_summary(tmp_path, "d_tested", sharpe=0.85, dsr=0.97, n_trials=4, dsr_inputs=d_inputs)
        return a_inputs, d_inputs

    def test_shortcut_strategies_are_not_tested_and_excluded_from_bh(self, tmp_path):
        self._setup(tmp_path)
        res = compute_family_multiple_testing_report(str(tmp_path), alpha=0.05)
        rej = dict(zip(res["strategy_ids"], res["bh_rejected"]))
        # Shortcut DSR = 1.0 has no p-value: "not tested" (None), never p=0.
        assert rej["b_shortcut"] is None
        assert rej["c_legacy"] is None
        # BH over the 2 TESTED strategies only (m = 2):
        #   p_a = 1 - 0.99 = 0.01 <= (1/2)*0.05 = 0.025 ; p_d = 0.03 <= (2/2)*0.05
        #   -> both rejected (significant).
        assert rej["a_tested"] is True
        assert rej["d_tested"] is True

    def test_tested_strategy_that_fails_bh_reads_false_not_none(self, tmp_path):
        _write_summary(tmp_path, "x", sharpe=0.5, dsr=0.90, n_trials=2,
                       dsr_inputs={"sr_observed": 0.5, "n_trials": 2, "sr_variance": 0.01,
                                   "skew": 0.0, "kurtosis": 3.0, "n_observations": 300.0,
                                   "freq": 252.0, "single_trial_shortcut": False})
        res = compute_family_multiple_testing_report(str(tmp_path), alpha=0.05)
        # m = 1: p = 0.10 > 0.05 -> not significant (a real "no", not unknown).
        assert res["bh_rejected"] == [False]

    def test_family_dsr_uses_each_strategys_real_moments(self, tmp_path):
        a_inputs, d_inputs = self._setup(tmp_path)
        res = compute_family_multiple_testing_report(str(tmp_path))
        fam = {r.strategy_id: r for r in res["family_dsr"]}
        # Own DSR recomputed from A's persisted inputs reproduces exactly what
        # deflated_sharpe_ratio gives for those inputs (no invented moments).
        expected_own_a = deflated_sharpe_ratio(1.2, 3, 0.04, -0.3, 4.0, 1000.0, 252.0)
        assert fam["a_tested"].dsr_single_strategy == pytest.approx(expected_own_a)
        # Family total trials = 3 + 1 + 1 + 4 = 9.
        # Spread across the three strategies with measured moments, in A's units.
        inputs = [a_inputs, d_inputs, {"sr_observed": 0.7, "n_trials": 1, "sr_variance": 1e-6,
                                       "n_observations": 500.0, "freq": 252.0}]
        v = family_z_variance(*([i[k] for i in inputs] for k in ("sr_observed", "n_observations", "freq")))
        # The legacy strategy's one trial counts too; near-copies count once.
        n_eff = 1 + family_effective_trials(
            *([i[k] for i in inputs] for k in ("n_trials", "sr_variance", "n_observations", "freq")))
        assert 4 <= n_eff <= 9
        expected_family_a = deflated_sharpe_ratio(1.2, n_eff, v * 252.0 / 999.0, -0.3, 4.0, 1000.0, 252.0)
        assert fam["a_tested"].n_trials_family == 9
        assert fam["a_tested"].dsr_family_corrected == pytest.approx(expected_family_a)
        assert fam["a_tested"].dsr_family_corrected <= fam["a_tested"].dsr_single_strategy
        # Legacy summary has no measured moments -> NaN, never placeholder math.
        assert np.isnan(fam["c_legacy"].dsr_single_strategy)
        assert np.isnan(fam["c_legacy"].dsr_family_corrected)

    def test_summary_text_reports_not_tested(self, tmp_path):
        self._setup(tmp_path)
        res = compute_family_multiple_testing_report(str(tmp_path))
        assert "2/2 significant after FDR correction (2 not tested)" in res["summary_text"]
        assert "not tested" in res["summary_text"]

    def test_report_family_flag_is_unknown_for_untested(self):
        r = ValidationReport(
            name="b", start_date="2020-01-01", end_date="2021-01-01", sharpe=1.0, sortino=1.0,
            calmar=1.0, max_dd=0.1, turnover=0.01, hit_rate=0.5, avg_trade_pct=0.001,
            dsr=1.0, pbo=0.0, bias_report={}, walk_forward_60_40=1.0, walk_forward_70_30=1.0,
            walk_forward_80_20=1.0, distribution=np.array([]), paths=[], n_trials=1,
            family_multiple_testing={"strategy_ids": ["a", "b"], "bh_rejected": [True, None]},
        )
        assert r.family_bh_significant is None
        assert r.family_deployable is None
        assert r.deployable is True  # hard gate unaffected by the advisory sweep

    def test_per_strategy_nan_moment_gives_nan_dsr(self):
        res = deflated_sharpe_family(
            [1.0, 1.0, 1.2], [5, 5, 5], sr_variance=[0.05, None, 0.05], skew=[0.0] * 3,
            kurtosis=[3.0] * 3, n_observations=[500] * 3, freq=[252] * 3,
        )
        assert np.isfinite(res[0].dsr_family_corrected)
        assert np.isnan(res[1].dsr_single_strategy) and np.isnan(res[1].dsr_family_corrected)
        # NaN rows print as n/a, never "nan".
        text = format_multiple_testing_summary([True, None, True], ["s0", "s1", "s2"], res)
        assert "nan" not in text.lower().replace("n/a", "")


# ---------------------------------------------------------------------------
# 6. Remaining stand-in values -> NaN; gate still fails closed
# ---------------------------------------------------------------------------

class TestCpcvEmptyResultIsNaN:
    def test_no_trials_gives_nan_not_zero_or_one(self):
        idx = pd.bdate_range("2020-01-01", periods=50)
        X = pd.DataFrame({"f": np.arange(50.0)}, index=idx)
        y = pd.Series(0.0, index=idx)
        res = run_cpcv_evaluation(lambda *a: [], X, y, n_splits=5, n_test_splits=2)
        for key in ("dsr", "pbo", "mean_oos_sharpe", "mean_oos_hit_rate",
                    "mean_oos_avg_trade_pct", "mean_oos_turnover"):
            assert np.isnan(res[key]), key
        assert res["dsr_inputs"] is None

    def test_gate_fails_closed_on_nan_pbo_dsr(self):
        r = ValidationReport(
            name="n", start_date="2020-01-01", end_date="2021-01-01", sharpe=2.0, sortino=1.0,
            calmar=1.0, max_dd=0.05, turnover=0.01, hit_rate=float("nan"),
            avg_trade_pct=float("nan"), dsr=float("nan"), pbo=float("nan"), bias_report={},
            walk_forward_60_40=1.0, walk_forward_70_30=1.0, walk_forward_80_20=1.0,
            distribution=np.array([]), paths=[], n_trials=2,
        )
        assert r.deployable is False

    def test_gate_fails_closed_on_nan_max_dd(self):
        r = ValidationReport(
            name="m", start_date="2020-01-01", end_date="2021-01-01", sharpe=2.0, sortino=1.0,
            calmar=1.0, max_dd=float("nan"), turnover=0.01, hit_rate=0.5, avg_trade_pct=0.001,
            dsr=0.99, pbo=0.1, bias_report={}, walk_forward_60_40=1.0, walk_forward_70_30=1.0,
            walk_forward_80_20=1.0, distribution=np.array([]), paths=[], n_trials=2,
        )
        assert r.deployable is False


class TestHarnessNoTradeMetricsAreNaN:
    def test_never_trading_strategy_reports_nan_hit_rate_and_avg_trade(self, tmp_path):
        idx = pd.bdate_range("2019-01-01", periods=120)
        X = pd.DataFrame({"f": np.arange(120.0)}, index=idx)
        y = pd.Series(np.random.default_rng(1).normal(0, 0.01, 120), index=idx)

        def flat(X_train, y_train, X_test, y_test):
            return [{"params": "flat", "train_returns": pd.Series(0.0, index=X_train.index),
                     "test_returns": pd.Series(0.0, index=X_test.index), "turnover": 0.0}]

        harness = StrategyValidationHarness(
            strategy_fn=flat, universe_fn=lambda _d: ["SYN"], cost_model=TieredCostModel(),
            n_cpcv_splits=5, n_test_splits=2, reports_dir=str(tmp_path),
            record_to_history_db=False,
        )
        report = harness.run(start_date="2019-01-01", end_date="2019-07-01", X=X, y=y,
                             strategy_name="never_trades")
        # Zero trade days: hit rate and average trade are unmeasured.
        assert np.isnan(report.hit_rate)
        assert np.isnan(report.avg_trade_pct)
        assert report.deployable is False
        # The rendered HTML says N/A for them, never "nan%".
        html = "".join(p.read_text() for p in tmp_path.glob("validation_*.html"))
        assert "nan%" not in html


class TestForecastBackfillAucNaN:
    def _engine(self, monkeypatch, tmp_path):
        import ml.forecast_backfill as fb
        from ml.forecast_backfill import AgenticForecastBackfiller
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        models_dir = tmp_path / "ml_models"
        models_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(fb, "_MODELS_DIR", models_dir)
        rng = np.random.default_rng(42)
        tickers = ["AAA", "BBB", "CCC", "DDD"]
        dates = pd.bdate_range("2018-01-01", periods=400)
        prices = pd.DataFrame(
            {t: 100.0 * np.cumprod(1.0 + rng.normal(0.0002 * (i + 1), 0.01, 400))
             for i, t in enumerate(tickers)}, index=dates)
        # Both tests below read only the timeseries_momentum model's metrics, and
        # neither depends on how many strategies are trained or how big the forest
        # is: step 5 fits 45 CPCV folds x RandomForest per strategy (~85% of the
        # time at the default 100 trees, 3 strategies), so train the one strategy
        # that is read, with a small forest. (accuracy is still genuinely measured
        # on every fold; the AUC / CPCV failures are injected below.)
        engine = AgenticForecastBackfiller(tickers=tickers, horizons=[10], use_fmp=False,
                                           strategy_ids=["timeseries_momentum"], n_estimators=10)
        engine.prices = prices
        engine.volumes = pd.DataFrame({t: 1_000_000.0 for t in tickers}, index=dates)
        engine.step_2_calculate_technical_features()
        engine.step_3_generate_primary_signals()
        engine.step_4_create_meta_targets()
        return fb, engine

    def test_undefined_fold_auc_is_excluded_not_0_50(self, monkeypatch, tmp_path):
        fb, engine = self._engine(monkeypatch, tmp_path)

        def _single_class(*a, **k):
            raise ValueError("Only one class present in y_true.")
        monkeypatch.setattr(fb, "roc_auc_score", _single_class)
        metrics = engine.step_5_backtrain_meta_labelers()
        key = next(k for k in metrics if k.startswith("timeseries_momentum_"))
        # Every fold's AUC was undefined -> None (JSON null), never 0.50.
        assert metrics[key]["auc"] is None
        # Accuracy is still genuinely measured on each fold.
        assert metrics[key]["accuracy"] is not None
        assert 0.0 <= metrics[key]["accuracy"] <= 1.0

    def test_cpcv_failure_reports_none_not_0_50(self, monkeypatch, tmp_path):
        import validation.purged_cv as purged_cv_module
        fb, engine = self._engine(monkeypatch, tmp_path)

        class _Broken(purged_cv_module.CombinatorialPurgedCV):
            def split(self, *a, **k):
                raise RuntimeError("cpcv down")
        monkeypatch.setattr(purged_cv_module, "CombinatorialPurgedCV", _Broken)
        metrics = engine.step_5_backtrain_meta_labelers()
        key = next(k for k in metrics if k.startswith("timeseries_momentum_"))
        assert metrics[key]["auc"] is None
        assert metrics[key]["accuracy"] is None


def test_survivorship_label_says_cumulative(capsys):
    from universe_engine import print_survivorship_bias_warning
    print_survivorship_bias_warning({"n_current": 503, "n_at_date": 500,
                                     "n_delisted_in_period": 12, "estimated_bias_pct": 6.0})
    out = capsys.readouterr().out
    assert "cumulative" in out
    assert "annualized bias" not in out


def test_cpcv_dsr_is_nan_not_normal_moments_when_oos_too_short():
    """With too few OOS observations to measure skew/kurtosis, DSR used the
    normal-distribution stand-ins (0, 3). It is now NaN (the gate fails
    closed) -- and with enough observations the measured moments are used."""
    from validation.metrics import run_cpcv_evaluation

    idx = pd.bdate_range("2021-01-01", periods=10)
    X = pd.DataFrame({"f": np.arange(10.0)}, index=idx)
    y = pd.Series(0.0, index=idx)

    def fn_short(X_tr, y_tr, X_te, y_te):
        # Exactly one OOS return per path -> 3 pooled per strategy at most.
        mk = lambda s: pd.Series([s], index=X_te.index[:1])
        return [{"params": "a", "train_returns": pd.Series([0.01, -0.005, 0.02], index=X_tr.index[:3]),
                 "test_returns": mk(0.01)},
                {"params": "b", "train_returns": pd.Series([0.0, 0.01, -0.01], index=X_tr.index[:3]),
                 "test_returns": mk(-0.01)}]

    res = run_cpcv_evaluation(fn_short, X, y, n_splits=3, n_test_splits=1)
    assert res["paths"], "expected CPCV paths"
    assert np.isnan(res["dsr_inputs"]["kurtosis"])
    assert np.isnan(res["dsr"])
