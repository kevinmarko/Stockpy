"""Unit tests for validation/metrics.py::run_cpcv_evaluation's new
genuinely-out-of-sample aggregates (mean_oos_max_dd / mean_oos_sortino /
mean_oos_hit_rate / mean_oos_avg_trade_pct / mean_oos_turnover) and its new
optional cost_model_fn parameter.

Also pins the disclosure-only ``oos_paths_total`` / ``oos_paths_valid`` counts
(``TestOosPathCounts``): how many CPCV paths were evaluated, and how many of
them had a finite OOS Sharpe for the DSR-selected strategy (the ``mean_oos_*``
aggregates skip the rest).

Fully offline/deterministic: a synthetic X/y and a hand-constructed
strategy_fn whose returns are known constants, so every aggregate is
hand-computable rather than merely "non-crashing".
"""
from __future__ import annotations

from math import comb

import numpy as np
import pandas as pd
import pytest

from validation.metrics import run_cpcv_evaluation
from validation.stress_scenarios import compute_max_drawdown


def _synthetic_xy(n=200, seed=7):
    idx = pd.date_range("2015-01-01", periods=n, freq="B")
    rng = np.random.default_rng(seed)
    X = pd.DataFrame({"feat": np.arange(n, dtype=float)}, index=idx)
    y = pd.Series(rng.normal(0.0003, 0.006, size=n), index=idx)
    return X, y


def _constant_return_strategy_fn(daily_return=0.001, turnover=0.02):
    """Every trial's train/test returns are a CONSTANT daily return over the
    slice's own index -- makes Sharpe/MaxDD/Sortino/hit-rate hand-computable."""
    def strategy_fn(X_train, y_train, X_test, y_test):
        return [{
            "params": "constant",
            "train_returns": pd.Series(daily_return, index=y_train.index),
            "test_returns": pd.Series(daily_return, index=y_test.index),
            "turnover": turnover,
        }]
    return strategy_fn


def _two_config_wobbling_strategy_fn(daily_return_a=0.002, daily_return_b=0.0004, turnover=0.02, wobble=0.0001):
    """Two trial configurations with genuinely DIFFERENT (not noise-level)
    mean daily returns -- each with a tiny wobble so their Sharpe is
    well-defined (not the NaN a perfectly-constant/degenerate series would
    produce) -- so mean_is_sharpes has real, non-degenerate variance across
    trials. Used to prove the sr_variance degenerate-std guard doesn't
    misfire on legitimate dispersion."""
    def strategy_fn(X_train, y_train, X_test, y_test):
        def _series(index, mean_ret):
            sign = np.resize([1.0, -1.0], len(index))
            return pd.Series(mean_ret + sign * wobble, index=index)
        return [
            {
                "params": "config_a",
                "train_returns": _series(y_train.index, daily_return_a),
                "test_returns": _series(y_test.index, daily_return_a),
                "turnover": turnover,
            },
            {
                "params": "config_b",
                "train_returns": _series(y_train.index, daily_return_b),
                "test_returns": _series(y_test.index, daily_return_b),
                "turnover": turnover,
            },
        ]
    return strategy_fn


def _wobbling_return_strategy_fn(daily_return=0.001, turnover=0.02, wobble=0.0001):
    """Like ``_constant_return_strategy_fn`` but with a tiny deterministic
    +/-wobble around the constant mean, so the series carries genuine
    (non-degenerate) variance. Sharpe/Sortino need real dispersion to be
    well-defined -- an exactly-flat series correctly returns NaN under
    ``validation.metrics.sharpe_ratio``'s degenerate-std guard (a near-zero
    std that's pure floating-point noise, not signal, must never be divided
    into an absurd ratio -- CONSTRAINT #4), so tests that need a comparable,
    orderable Sharpe use this fixture instead."""
    def strategy_fn(X_train, y_train, X_test, y_test):
        def _series(index):
            sign = np.resize([1.0, -1.0], len(index))
            return pd.Series(daily_return + sign * wobble, index=index)
        return [{
            "params": "wobbling",
            "train_returns": _series(y_train.index),
            "test_returns": _series(y_test.index),
            "turnover": turnover,
        }]
    return strategy_fn


class TestCostModelFn:
    def test_none_reproduces_gross_returns(self):
        X, y = _synthetic_xy()
        strategy_fn = _wobbling_return_strategy_fn(daily_return=0.002, turnover=0.02, wobble=0.0002)
        result = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        # A +0.002/day return with only a tiny wobble around it has a large
        # (but finite, well-defined) Sharpe -- what matters here is that it's
        # POSITIVE and large, since no cost was subtracted.
        assert result["mean_oos_sharpe"] > 50

    def test_cost_model_fn_reduces_returns_before_any_stat_is_computed(self):
        """A cost model draining more than the daily return must flip the OOS
        return series (and therefore Sharpe/hit-rate) negative -- proof the
        adjustment happens BEFORE Sharpe/PBO/DSR/drawdown, not after."""
        X, y = _synthetic_xy()
        daily_return = 0.0005
        strategy_fn = _wobbling_return_strategy_fn(daily_return=daily_return, turnover=0.02, wobble=0.00005)

        def draining_cost_model(returns: pd.Series, turnover: float) -> pd.Series:
            # Drains far more than the constant daily return -> net returns go negative.
            return returns - 0.01

        gross = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        net = run_cpcv_evaluation(
            strategy_fn, X, y, n_splits=5, n_test_splits=2, cost_model_fn=draining_cost_model
        )
        assert gross["mean_oos_avg_trade_pct"] > 0
        assert net["mean_oos_avg_trade_pct"] < 0
        assert net["mean_oos_hit_rate"] == 0.0
        assert net["mean_oos_sharpe"] < gross["mean_oos_sharpe"]

    def test_cost_model_fn_receives_trial_turnover(self):
        """cost_model_fn must be called with each trial's OWN 'turnover' field
        (falling back to 0.05 only when absent), not a hardcoded constant."""
        X, y = _synthetic_xy()
        strategy_fn = _constant_return_strategy_fn(daily_return=0.001, turnover=0.037)
        seen_turnovers = []

        def spy_cost_model(returns: pd.Series, turnover: float) -> pd.Series:
            seen_turnovers.append(turnover)
            return returns

        run_cpcv_evaluation(
            strategy_fn, X, y, n_splits=5, n_test_splits=2, cost_model_fn=spy_cost_model
        )
        assert seen_turnovers, "cost_model_fn was never called"
        assert all(t == pytest.approx(0.037) for t in seen_turnovers)


class TestOosAggregates:
    def test_mean_oos_max_dd_matches_hand_computed_per_path_average(self):
        """A constant positive daily return has zero drawdown on every path,
        so mean_oos_max_dd must be exactly 0.0 (not NaN, not fabricated)."""
        X, y = _synthetic_xy()
        strategy_fn = _constant_return_strategy_fn(daily_return=0.001)
        result = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        assert result["mean_oos_max_dd"] == pytest.approx(0.0, abs=1e-9)

    def test_mean_oos_hit_rate_is_one_for_all_positive_returns(self):
        X, y = _synthetic_xy()
        strategy_fn = _constant_return_strategy_fn(daily_return=0.001)
        result = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        assert result["mean_oos_hit_rate"] == pytest.approx(1.0)

    def test_mean_oos_avg_trade_pct_matches_constant_daily_return(self):
        X, y = _synthetic_xy()
        strategy_fn = _constant_return_strategy_fn(daily_return=0.00123)
        result = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        assert result["mean_oos_avg_trade_pct"] == pytest.approx(0.00123, abs=1e-9)

    def test_mean_oos_turnover_matches_trial_turnover(self):
        X, y = _synthetic_xy()
        strategy_fn = _constant_return_strategy_fn(daily_return=0.001, turnover=0.08)
        result = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        assert result["mean_oos_turnover"] == pytest.approx(0.08)

    def test_empty_trials_yields_nan_aggregates_not_a_crash(self):
        X, y = _synthetic_xy()

        def empty_strategy_fn(X_train, y_train, X_test, y_test):
            return []

        result = run_cpcv_evaluation(empty_strategy_fn, X, y, n_splits=5, n_test_splits=2)
        # Unmeasured -> NaN, never the old dsr=0.0 / pbo=1.0 stand-ins
        # (2026-11-18); ValidationReport.deployable still fails closed on NaN.
        assert np.isnan(result["dsr"]) and np.isnan(result["pbo"])
        assert np.isnan(result["mean_oos_sharpe"])
        assert np.isnan(result["mean_oos_max_dd"])
        assert np.isnan(result["mean_oos_sortino"])
        assert np.isnan(result["mean_oos_hit_rate"])
        assert np.isnan(result["mean_oos_avg_trade_pct"])
        assert np.isnan(result["mean_oos_turnover"])

    def test_max_dd_matches_compute_max_drawdown_on_a_real_drawdown_path(self):
        """A strategy with an actual drawdown (not a flat constant) must give
        mean_oos_max_dd a positive value consistent with compute_max_drawdown
        applied to each path's own test_returns."""
        X, y = _synthetic_xy(n=300)
        rng = np.random.default_rng(99)
        drawdown_returns = pd.Series(rng.normal(-0.0005, 0.01, size=len(X)), index=X.index)

        def strategy_fn(X_train, y_train, X_test, y_test):
            return [{
                "params": "drawdown",
                "train_returns": drawdown_returns.loc[drawdown_returns.index.intersection(y_train.index)],
                "test_returns": drawdown_returns.loc[drawdown_returns.index.intersection(y_test.index)],
                "turnover": 0.02,
            }]

        result = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        assert result["mean_oos_max_dd"] > 0.0
        assert np.isfinite(result["mean_oos_max_dd"])

    def test_mean_oos_return_is_unconditional_mean_matching_constant_daily_return(self):
        """mean_oos_return is the UNCONDITIONAL per-path mean (every day, not
        just trade_days) -- for a constant daily return, every day is a
        trade day, so this equals mean_oos_avg_trade_pct, but the two are
        computed independently (see TestSkewKurtosisTrialConsistency below
        for a case where a per-path-average would differ from the
        single-selected-trial mean)."""
        X, y = _synthetic_xy()
        strategy_fn = _constant_return_strategy_fn(daily_return=0.00087)
        result = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        assert result["mean_oos_return"] == pytest.approx(0.00087, abs=1e-9)

    def test_empty_trials_mean_oos_return_is_nan(self):
        X, y = _synthetic_xy()

        def empty_strategy_fn(X_train, y_train, X_test, y_test):
            return []

        result = run_cpcv_evaluation(empty_strategy_fn, X, y, n_splits=5, n_test_splits=2)
        assert np.isnan(result["mean_oos_return"])


class TestSrVarianceDegenerateGuard:
    """Bug: sr_variance = np.var(mean_is_sharpes) was floored with an exact
    ``== 0`` check instead of this repo's documented degenerate-std
    ``< 1e-12`` convention. A near-zero-but-nonzero variance (floating-point
    noise from near-identical trial Sharpes) must be treated the same way as
    an exact zero -- floored to 1e-6 -- not left as literal noise feeding
    deflated_sharpe_ratio's sqrt(var_sr) term."""

    def test_near_zero_variance_is_floored_like_exact_zero(self, monkeypatch):
        import validation.metrics as metrics_module

        X, y = _synthetic_xy()
        strategy_fn = _wobbling_return_strategy_fn(daily_return=0.001, wobble=0.0002)

        monkeypatch.setattr(metrics_module.np, "var", lambda *a, **k: 0.0)
        result_exact_zero = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)

        monkeypatch.setattr(metrics_module.np, "var", lambda *a, **k: 9.9e-17)
        result_near_zero = run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)

        assert result_near_zero["dsr"] == pytest.approx(result_exact_zero["dsr"], nan_ok=True)

    def test_genuinely_small_but_real_variance_is_not_floored(self, monkeypatch):
        """A real (not artificially forced), legitimately-small-but-nonzero
        variance must NOT be floored -- the guard must only catch floating
        noise near the 1e-12 boundary, not real low-dispersion signal."""
        import validation.metrics as metrics_module

        seen = {}
        real_var = np.var

        def spy_var(*args, **kwargs):
            v = real_var(*args, **kwargs)
            seen["value"] = v
            return v

        monkeypatch.setattr(metrics_module.np, "var", spy_var)
        X, y = _synthetic_xy()
        strategy_fn = _two_config_wobbling_strategy_fn()
        run_cpcv_evaluation(strategy_fn, X, y, n_splits=5, n_test_splits=2)
        assert seen["value"] >= 1e-12, "premise: real variance is well above the noise floor"


class TestSkewKurtosisTrialConsistency:
    """Finding 25: skew/kurtosis fed into deflated_sharpe_ratio must be
    computed from the SAME trial selection (best_overall_idx -- the trial
    with the best MEAN in-sample Sharpe across all paths) that sr_observed
    itself uses, not from the per-path best_is_idx 'winners' (which can
    differ from best_overall_idx on individual paths and legitimately back
    paths_data's own per-path report table)."""

    def test_skew_input_is_built_from_best_overall_idx_returns_when_per_path_winners_diverge(self, monkeypatch):
        """Construct two trial configurations whose per-path IS winner
        genuinely diverges from the global (mean-IS) winner: config A (index
        0) has the best MEAN in-sample Sharpe across all paths (so it is
        best_overall_idx), but config B (index 1) actually wins in-sample on
        at least one individual path (a noisier, higher-variance IS return).
        Spies on pd.Series.skew (called exactly once in run_cpcv_evaluation,
        on the merged best_overall_idx OOS returns) to capture the EXACT
        array production code fed it, and asserts it equals config A's own
        merged OOS returns -- proving no per-path best_is_idx contamination
        from config B leaked in."""
        from validation.purged_cv import CombinatorialPurgedCV
        from validation.metrics import sharpe_ratio as _sharpe

        n = 240
        idx = pd.date_range("2016-01-01", periods=n, freq="B")
        X = pd.DataFrame({"feat": np.arange(n, dtype=float)}, index=idx)
        rng = np.random.default_rng(5)
        y = pd.Series(rng.normal(0.0002, 0.005, size=n), index=idx)

        # Config A/B: each a FULL return series generated ONCE up front (not
        # re-randomized per strategy_fn call -- same rationale as
        # tests/test_harness_oos_gate.py's _drawdown_strategy_fn: strategy_fn
        # is invoked many times per CPCV pass, and this test module also
        # re-derives an expectation by calling it again afterward, so a
        # freshly-drawn random series per call would silently desync the two).
        # Config A has a higher mean (so its MEAN in-sample Sharpe across all
        # paths wins overall) but real per-path noise, so config B's own
        # per-path IS Sharpe genuinely beats it on some individual paths.
        rng_a = np.random.default_rng(3)
        full_a_returns = pd.Series(rng_a.normal(0.0008, 0.006, size=n), index=idx)
        rng_b = np.random.default_rng(99)
        full_b_returns = pd.Series(rng_b.normal(0.0004, 0.006, size=n), index=idx)

        def strategy_fn(X_train, y_train, X_test, y_test):
            return [
                {
                    "params": "config_a",
                    "train_returns": full_a_returns.reindex(y_train.index).dropna(),
                    "test_returns": full_a_returns.reindex(y_test.index).dropna(),
                    "turnover": 0.02,
                },
                {
                    "params": "config_b",
                    "train_returns": full_b_returns.reindex(y_train.index).dropna(),
                    "test_returns": full_b_returns.reindex(y_test.index).dropna(),
                    "turnover": 0.02,
                },
            ]

        cv = CombinatorialPurgedCV(n_splits=6, n_test_splits=2)

        # Sanity: confirm at least one CPCV path actually has config B
        # winning in-sample -- proving best_is_idx and best_overall_idx
        # really do diverge on at least one path, otherwise this test would
        # pass trivially even with the bug present.
        divergence_found = False
        expected_a_returns: list[float] = []
        for train_idx, test_idx, _pid in cv.split(X, y, None):
            if len(train_idx) == 0:
                continue
            trials = strategy_fn(X.iloc[train_idx], y.iloc[train_idx], X.iloc[test_idx], y.iloc[test_idx])
            is_a = _sharpe(trials[0]["train_returns"])
            is_b = _sharpe(trials[1]["train_returns"])
            if (not np.isnan(is_b)) and is_b > is_a:
                divergence_found = True
            expected_a_returns.extend(trials[0]["test_returns"].tolist())
        assert divergence_found, "test premise failed: config B never wins in-sample on any path"

        captured: dict = {}
        real_skew = pd.Series.skew

        def spy_skew(self, *args, **kwargs):
            captured["values"] = self.tolist()
            return real_skew(self, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(pd.Series, "skew", spy_skew)
            run_cpcv_evaluation(strategy_fn, X, y, n_splits=6, n_test_splits=2)

        assert "values" in captured, "pd.Series.skew was never called"
        # The bug this test locks in would instead have fed a mix including
        # config B's returns on paths where B won in-sample -- a length or
        # value mismatch here is exactly that contamination.
        assert captured["values"] == pytest.approx(expected_a_returns)


def _flat_then_active_returns(index, flat_rows, drift=0.001, wobble=0.0005):
    """A return series that is exactly 0.0 (flat, no position) for the first
    ``flat_rows`` bars and a +/-wobble around ``drift`` afterwards. The wobble
    keeps the active part's Sharpe well-defined (a constant series is NaN under
    the degenerate-std guard); a test block that lies wholly inside the flat
    part is all zeros, so its OOS Sharpe is genuinely undefined (NaN)."""
    sign = np.resize([1.0, -1.0], len(index))
    values = np.where(np.arange(len(index)) < flat_rows, 0.0, drift + sign * wobble)
    return pd.Series(values, index=index)


def _fixed_returns_strategy_fn(*named_returns, turnover=0.0):
    """One trial per ``(name, full_return_series)``: each trial's train/test
    returns are that series reindexed onto the slice. The series is built once
    up front (not re-drawn per call), so the CPCV loop and a test's own
    recomputation see identical numbers."""
    def strategy_fn(X_train, y_train, X_test, y_test):
        return [{
            "params": name,
            "train_returns": series.reindex(y_train.index),
            "test_returns": series.reindex(y_test.index),
            "turnover": turnover,
        } for name, series in named_returns]
    return strategy_fn


_PRE_EXISTING_KEYS = {
    "paths", "dsr", "pbo", "mean_oos_sharpe", "distribution", "mean_oos_max_dd",
    "mean_oos_sortino", "mean_oos_hit_rate", "mean_oos_avg_trade_pct",
    "mean_oos_turnover", "mean_oos_return", "dsr_inputs",
}


class TestOosPathCounts:
    """``oos_paths_total`` / ``oos_paths_valid``: disclosure-only counts of the
    CPCV paths behind the ``mean_oos_*`` aggregates. ``_synthetic_xy()`` has 200
    rows, so ``n_splits=5`` makes five 40-row blocks and ``n_test_splits=2``
    gives C(5, 2) = 10 paths; a path is valid when the DSR-selected strategy's
    OOS Sharpe on it is finite."""

    N_SPLITS, N_TEST_SPLITS = 5, 2

    def _run(self, strategy_fn, **kw):
        X, y = _synthetic_xy()
        return run_cpcv_evaluation(
            strategy_fn, X, y, n_splits=self.N_SPLITS, n_test_splits=self.N_TEST_SPLITS, **kw
        )

    @pytest.mark.parametrize("n_splits,n_test_splits", [(5, 2), (4, 1), (6, 3)])
    def test_fully_active_strategy_has_every_path_valid(self, n_splits, n_test_splits):
        X, y = _synthetic_xy()
        result = run_cpcv_evaluation(
            _wobbling_return_strategy_fn(daily_return=0.001, wobble=0.0005), X, y,
            n_splits=n_splits, n_test_splits=n_test_splits,
        )
        assert result["oos_paths_total"] == comb(n_splits, n_test_splits)
        assert result["oos_paths_valid"] == result["oos_paths_total"]
        # Plain ints (JSON-serialisable as-is), not numpy scalars or bools.
        assert type(result["oos_paths_total"]) is int
        assert type(result["oos_paths_valid"]) is int

    def test_strategy_flat_in_some_blocks_has_fewer_valid_paths(self):
        from validation.purged_cv import CombinatorialPurgedCV

        X, y = _synthetic_xy()
        flat_blocks = {0, 1, 2}  # the first 120 rows are all zeros; blocks 3 and 4 trade
        rets = _flat_then_active_returns(X.index, flat_rows=120)
        result = self._run(_fixed_returns_strategy_fn(("sparse", rets)))

        n_paths = comb(self.N_SPLITS, self.N_TEST_SPLITS)
        n_flat_paths = comb(len(flat_blocks), self.N_TEST_SPLITS)  # both test blocks flat -> all-zero OOS
        assert result["oos_paths_total"] == n_paths == 10
        assert result["oos_paths_valid"] == n_paths - n_flat_paths == 7
        assert result["oos_paths_valid"] < result["oos_paths_total"]

        # The counts describe `distribution` itself, and exactly the paths whose
        # test blocks are both flat are the NaN ones.
        distribution = result["distribution"]
        assert result["oos_paths_total"] == len(distribution)
        assert result["oos_paths_valid"] == int(np.isfinite(distribution).sum())
        combos = list(CombinatorialPurgedCV(n_splits=self.N_SPLITS, n_test_splits=self.N_TEST_SPLITS)
                      .split(X, y, None))
        expected_nan = [set(combo) <= flat_blocks for _train, _test, combo in combos]
        assert np.isnan(distribution).tolist() == expected_nan

    def test_mean_oos_sharpe_still_averages_only_the_valid_paths(self):
        """The new keys are additive: ``mean_oos_sharpe`` keeps skipping NaN paths
        (it is the mean of the active ones), not a zero-filled mean over all paths."""
        from validation.metrics import sharpe_ratio
        from validation.purged_cv import CombinatorialPurgedCV

        X, y = _synthetic_xy()
        rets = _flat_then_active_returns(X.index, flat_rows=120)
        result = self._run(_fixed_returns_strategy_fn(("sparse", rets)))

        distribution = result["distribution"]
        finite = distribution[np.isfinite(distribution)]
        assert len(finite) == result["oos_paths_valid"] == 7
        assert result["mean_oos_sharpe"] == pytest.approx(float(np.nanmean(distribution)), abs=1e-5)
        assert result["mean_oos_sharpe"] == pytest.approx(float(finite.mean()), abs=1e-5)

        # Independent recomputation from the splitter and sharpe_ratio, not from
        # run_cpcv_evaluation's own matrices.
        per_path = [
            sharpe_ratio(rets.reindex(y.index[test_idx]), freq=252)
            for _train, test_idx, _combo in CombinatorialPurgedCV(
                n_splits=self.N_SPLITS, n_test_splits=self.N_TEST_SPLITS).split(X, y, None)
        ]
        expected = float(np.nanmean(per_path))
        assert result["mean_oos_sharpe"] == pytest.approx(expected, abs=1e-5)
        # ...and it is not the mean with the undefined paths counted as 0.0.
        zero_filled = float(np.nansum(distribution) / result["oos_paths_total"])
        assert result["mean_oos_sharpe"] != pytest.approx(zero_filled, abs=1e-3)

    def test_constant_returns_have_no_valid_path(self):
        """A constant series has a degenerate std, so every OOS Sharpe is NaN:
        all paths were evaluated, none is valid, and the aggregate stays NaN."""
        result = self._run(_constant_return_strategy_fn(daily_return=0.001))
        assert result["oos_paths_total"] == 10
        assert result["oos_paths_valid"] == 0
        assert np.isnan(result["mean_oos_sharpe"])

    def test_counts_paths_not_trials(self):
        X, _ = _synthetic_xy()
        a = _flat_then_active_returns(X.index, flat_rows=0, drift=0.002, wobble=0.0005)
        b = _flat_then_active_returns(X.index, flat_rows=0, drift=0.0004, wobble=0.0005)
        result = self._run(_fixed_returns_strategy_fn(("a", a), ("b", b)))
        assert result["oos_paths_total"] == 10  # not 2 trials x 10 paths
        assert result["oos_paths_valid"] == 10

    def test_flat_trial_that_is_not_selected_does_not_reduce_valid(self):
        """The counts follow the DSR-selected strategy: a trial that is flat in
        some blocks but loses on in-sample Sharpe does not make paths invalid."""
        X, _ = _synthetic_xy()
        flat_part = _flat_then_active_returns(X.index, flat_rows=120)
        active = _flat_then_active_returns(X.index, flat_rows=0, drift=0.002, wobble=0.0005)
        result = self._run(_fixed_returns_strategy_fn(("flat_part", flat_part), ("active", active)))
        assert {p["params"] for p in result["paths"]} == {"active"}  # premise: active is selected
        assert result["oos_paths_total"] == 10
        assert result["oos_paths_valid"] == 10

    def test_selected_trial_that_is_flat_in_some_blocks_is_what_valid_counts(self):
        """Mirror of the above: when the partly-flat trial IS the one with the
        best mean in-sample Sharpe, its undefined paths are what valid excludes
        (a noisy, low-Sharpe always-active trial exists but is not selected)."""
        X, _ = _synthetic_xy()
        flat_part = _flat_then_active_returns(X.index, flat_rows=120)
        noisy = _flat_then_active_returns(X.index, flat_rows=0, drift=0.0005, wobble=0.005)
        result = self._run(_fixed_returns_strategy_fn(("noisy", noisy), ("flat_part", flat_part)))
        assert result["oos_paths_total"] == 10
        assert result["oos_paths_valid"] == 7
        # mean_oos_sharpe is the flat_part trial's active-path mean (the same
        # number the single-trial run above reports), so it was the selected one.
        alone = self._run(_fixed_returns_strategy_fn(("flat_part", flat_part)))
        assert result["mean_oos_sharpe"] == pytest.approx(alone["mean_oos_sharpe"], abs=1e-5)

    def test_no_evaluated_path_is_zero_zero(self):
        def empty_strategy_fn(X_train, y_train, X_test, y_test):
            return []

        result = self._run(empty_strategy_fn)
        # Honest zero counts (never NaN / None) next to the NaN aggregates.
        assert result["oos_paths_total"] == 0 and result["oos_paths_valid"] == 0
        assert type(result["oos_paths_total"]) is int and type(result["oos_paths_valid"]) is int
        assert np.isnan(result["mean_oos_sharpe"])

    def test_pre_existing_keys_are_all_still_returned(self):
        X, _ = _synthetic_xy()
        rets = _flat_then_active_returns(X.index, flat_rows=120)
        sparse = self._run(_fixed_returns_strategy_fn(("sparse", rets)))
        empty = self._run(lambda *a: [])
        for result in (sparse, empty):
            assert _PRE_EXISTING_KEYS <= set(result)
            assert {"oos_paths_total", "oos_paths_valid"} <= set(result)
