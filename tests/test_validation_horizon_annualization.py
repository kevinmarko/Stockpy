"""Regression tests for the 2026-11-18 validation honesty fixes (AREA 4):

1. A strategy adapter can DECLARE its per-observation return horizon h (in
   trading days) and sampling step s. When declared, the harness annualizes
   with 252/h (not the sampling interval), charges the per-day turnover cost
   for the h days each observation covers, deflates DSR with the effective
   independent sample count T*s/h, and compounds MaxDD on the overlapping-
   cohort series r*s/h. When NOT declared, every number is unchanged.
2. lgbm_ranker's long/short legs are measured on REAL forward returns, never
   a [0, 1] rank spread times an invented 0.02.
3. DSR's T counts unique dates for a (Date, Ticker) MultiIndex X, not rows.

Every expected value below is hand-worked in the comment next to it.
Fully offline (stubbed universe / SPY, synthetic data).
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

import validation.harness as harness_module
from execution.cost_model import TieredCostModel
from validation.harness import StrategyValidationHarness
from validation.metrics import (
    effective_n_observations,
    horizon_annualization_freq,
    overlap_path_scale,
    run_cpcv_evaluation,
)


def _liquid_volume(tickers, first_date, last_date, *, force=False):
    return pd.DataFrame(100e6, index=pd.bdate_range("1998-01-01", "2030-12-31"), columns=list(tickers))


@pytest.fixture(autouse=True)
def _liquid_dollar_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name trades $100M a day, so these tests never open the bar store
    (the floor is tested in test_validation_liquidity_floor_capped_tier.py)."""
    import scripts.refresh_validations as rv

    monkeypatch.setattr(rv, "_load_dollar_volume", _liquid_volume)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(
        harness_module, "get_universe_with_survivorship_warning",
        lambda _d: (["SYN"], {"n_current": 1, "n_at_date": 1,
                              "n_delisted_in_period": 0, "estimated_bias_pct": 0.5}),
    )
    monkeypatch.setattr(harness_module, "_spy_return_series", lambda oos_index, s, e: None)


# ---------------------------------------------------------------------------
# Helpers -- pure functions
# ---------------------------------------------------------------------------

class TestHorizonHelpers:
    def test_annualization_freq_is_252_over_h(self):
        # 252 / 21 = 12 observations per year.
        assert horizon_annualization_freq(21) == pytest.approx(12.0)
        assert horizon_annualization_freq(1) == pytest.approx(252.0)

    def test_undeclared_horizon_returns_none(self):
        for bad in (None, 0, -5, float("nan"), "21"):
            assert horizon_annualization_freq(bad) is None

    def test_overlap_scale_is_step_over_horizon(self):
        # 5 / 21 = 0.238095...
        assert overlap_path_scale(21, 5) == pytest.approx(5 / 21)
        # Non-overlapping (h <= s) or undeclared -> 1.0 (no change).
        assert overlap_path_scale(5, 5) == 1.0
        assert overlap_path_scale(21, None) == 1.0
        assert overlap_path_scale(None, 5) == 1.0

    def test_effective_n_is_t_times_step_over_horizon(self):
        # 105 overlapping 21-day obs sampled every 5 days -> 105 * 5 / 21 = 25
        # independent observations.
        assert effective_n_observations(105, 21, 5) == pytest.approx(25.0)
        assert effective_n_observations(105, None, None) == pytest.approx(105.0)


# ---------------------------------------------------------------------------
# 1. Harness annualization: declared vs. undeclared, hand-worked
# ---------------------------------------------------------------------------

def _weekly_fixture():
    """60 observations 7 calendar days apart, returns [0.02,-0.01,0.03,0.00] x 15.

    Hand-worked: mean = 0.04/4 = 0.01. Population variance = (0.01^2 +
    0.02^2 + 0.02^2 + 0.01^2)/4 = 2.5e-4; sample (n-1) variance =
    2.5e-4 * 60/59 = 2.542373e-4; std = 0.01594482. Per-observation
    Sharpe = 0.01 / 0.01594482 = 0.6271629.
    """
    idx = pd.date_range("2018-01-05", periods=60, freq="7D")
    rets = pd.Series([0.02, -0.01, 0.03, 0.00] * 15, index=idx)
    X = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    y = pd.Series(0.001, index=idx)
    return X, y, rets


def _fixed_strategy_fn(rets, *, horizon=None, step=None, turnover=0.0):
    def strategy_fn(X_train, y_train, X_test, y_test):
        return [{
            "params": "fixed",
            "train_returns": rets.reindex(X_train.index).dropna(),
            "test_returns": rets.reindex(X_test.index).dropna(),
            "turnover": turnover,
        }]
    if horizon is not None:
        strategy_fn.return_horizon_days = horizon
    if step is not None:
        strategy_fn.sampling_step_days = step
    return strategy_fn


def _run(tmp_path, strategy_fn, X, y, name):
    harness = StrategyValidationHarness(
        strategy_fn=strategy_fn,
        universe_fn=lambda _d: ["SYN"],
        cost_model=TieredCostModel(),
        n_cpcv_splits=5,
        n_test_splits=2,
        reports_dir=str(tmp_path),
        record_to_history_db=False,
    )
    report = harness.run(
        start_date=str(X.index[0].date()), end_date=str(X.index[-1].date()),
        X=X, y=y, strategy_name=name,
    )
    return harness, report


class TestHarnessDeclaredHorizonAnnualization:
    def test_declared_21_day_horizon_annualizes_with_sqrt_12(self, tmp_path):
        X, y, rets = _weekly_fixture()
        _, report = _run(tmp_path, _fixed_strategy_fn(rets, horizon=21, step=5), X, y, "declared_h21")
        # 0.6271629 * sqrt(252/21) = 0.6271629 * 3.4641016 = 2.1725561
        assert report.sharpe == pytest.approx(2.1725561, rel=1e-6)

    def test_undeclared_keeps_sampling_interval_annualization(self, tmp_path):
        """Default behavior is byte-for-byte the pre-fix behavior: the 7-day
        sampling gap infers 365.25/7 = 52.178571 obs/yr."""
        X, y, rets = _weekly_fixture()
        _, report = _run(tmp_path, _fixed_strategy_fn(rets), X, y, "undeclared")
        # 0.6271629 * sqrt(52.178571) = 0.6271629 * 7.2234737 = 4.5302949
        assert report.sharpe == pytest.approx(4.5302949, rel=1e-6)

    def test_overstatement_ratio_is_about_2_08(self, tmp_path):
        """The bug's size: sqrt((365.25/7) / (252/21)) = sqrt(4.348214) = 2.0852."""
        X, y, rets = _weekly_fixture()
        _, declared = _run(tmp_path / "a", _fixed_strategy_fn(rets, horizon=21, step=5), X, y, "d")
        _, undeclared = _run(tmp_path / "b", _fixed_strategy_fn(rets), X, y, "u")
        assert undeclared.sharpe / declared.sharpe == pytest.approx(2.0852372, rel=1e-6)

    def test_magicmock_attribute_is_not_a_declaration(self, tmp_path):
        """A test double's auto-attribute must never be read as a horizon
        (MagicMock() supports float() -> 1.0, which would silently change
        annualization)."""
        X, y, rets = _weekly_fixture()
        fn = MagicMock(side_effect=_fixed_strategy_fn(rets))
        harness = StrategyValidationHarness(
            strategy_fn=fn, universe_fn=lambda _d: ["SYN"], cost_model=TieredCostModel(),
            reports_dir=str(tmp_path), record_to_history_db=False,
        )
        assert harness.return_horizon_days is None
        assert harness.sampling_step_days is None


class TestHarnessDeclaredHorizonCost:
    def test_cost_charged_per_trading_day_covered(self):
        h = StrategyValidationHarness(
            strategy_fn=_fixed_strategy_fn(pd.Series(dtype=float), horizon=21, step=5),
            universe_fn=lambda _d: [], cost_model=TieredCostModel(), record_to_history_db=False,
        )
        r = pd.Series([0.0, 0.0])
        # 0.03 turnover/day * the per-side rate * 21 days per observation.
        expected = 0.03 * h._cost_rate() * 21
        assert expected > 0
        assert (r - h._apply_cost_model(r, turnover=0.03)).tolist() == pytest.approx([expected] * 2)

    def test_cost_unchanged_when_undeclared(self):
        h = StrategyValidationHarness(
            strategy_fn=_fixed_strategy_fn(pd.Series(dtype=float)),
            universe_fn=lambda _d: [], cost_model=TieredCostModel(), record_to_history_db=False,
        )
        r = pd.Series([0.0, 0.0])
        # One trading day per observation.
        assert (r - h._apply_cost_model(r, turnover=0.03)).tolist() == pytest.approx([0.03 * h._cost_rate()] * 2)


class TestHarnessDeclaredHorizonDrawdown:
    def test_max_dd_compounds_overlapping_cohort_series(self, tmp_path):
        """60 weekly obs, all 0.0 except +0.21 at obs 20 and -0.42 at obs 21.

        Declared h=21, s=5: cohort series = r * 5/21 -> +0.05, -0.10. Equity
        1.05 -> 0.945, so MaxDD = 1 - 0.945/1.05 = 0.10 exactly. Compounding
        the raw 21-day returns every 5 days (4.2x leverage) would read
        1 - (1.21*0.58)/1.21 = 0.42.
        """
        idx = pd.date_range("2018-01-05", periods=60, freq="7D")
        vals = np.zeros(60)
        vals[20], vals[21] = 0.21, -0.42
        # A little non-zero dispersion elsewhere so Sharpe stays measurable
        # without moving the drawdown: tiny positive returns only.
        vals[[5, 30, 45]] = 0.001
        rets = pd.Series(vals, index=idx)
        X = pd.DataFrame({"feat": np.arange(60, dtype=float)}, index=idx)
        y = pd.Series(0.001, index=idx)

        _, declared = _run(tmp_path / "d", _fixed_strategy_fn(rets, horizon=21, step=5), X, y, "dd_d")
        _, undeclared = _run(tmp_path / "u", _fixed_strategy_fn(rets), X, y, "dd_u")
        assert declared.max_dd == pytest.approx(0.10, abs=1e-9)
        assert undeclared.max_dd == pytest.approx(0.42, abs=1e-9)


# ---------------------------------------------------------------------------
# DSR sample count: overlap (item 1) and MultiIndex dates (item 3)
# ---------------------------------------------------------------------------

def _two_trial_fn(rets_a, rets_b):
    def strategy_fn(X_train, y_train, X_test, y_test):
        tr = pd.DatetimeIndex(X_train.index.get_level_values(0)).unique()
        te = pd.DatetimeIndex(X_test.index.get_level_values(0)).unique()
        return [
            {"params": "a", "train_returns": rets_a.reindex(tr).dropna(),
             "test_returns": rets_a.reindex(te).dropna(), "turnover": 0.0},
            {"params": "b", "train_returns": rets_b.reindex(tr).dropna(),
             "test_returns": rets_b.reindex(te).dropna(), "turnover": 0.0},
        ]
    return strategy_fn


class TestDsrSampleCount:
    def _flat(self, n=105):
        idx = pd.bdate_range("2019-01-01", periods=n)
        rng = np.random.default_rng(5)
        a = pd.Series(rng.normal(0.002, 0.01, n), index=idx)
        b = pd.Series(rng.normal(0.001, 0.01, n), index=idx)
        X = pd.DataFrame({"f": np.arange(n, dtype=float)}, index=idx)
        y = pd.Series(0.0, index=idx)
        return X, y, _two_trial_fn(a, b)

    def test_flat_undeclared_t_is_len_x(self):
        X, y, fn = self._flat()
        res = run_cpcv_evaluation(fn, X, y, n_splits=5, n_test_splits=2)
        # 105 rows, one observation each -> T = 105 (unchanged behavior).
        assert res["dsr_inputs"]["n_observations"] == pytest.approx(105.0)
        assert res["dsr_inputs"]["single_trial_shortcut"] is False

    def test_flat_declared_overlap_t_is_effective(self):
        X, y, fn = self._flat()
        undeclared = run_cpcv_evaluation(fn, X, y, n_splits=5, n_test_splits=2)
        declared = run_cpcv_evaluation(
            fn, X, y, n_splits=5, n_test_splits=2,
            return_horizon_days=21, sampling_step_days=5,
        )
        # 105 * 5 / 21 = 25 independent observations.
        assert declared["dsr_inputs"]["n_observations"] == pytest.approx(25.0)
        # Same observed Sharpe, fewer independent samples -> the DSR test
        # statistic shrinks by sqrt(24/104) when the observed SR is positive.
        assert declared["dsr_inputs"]["sr_observed"] == pytest.approx(
            undeclared["dsr_inputs"]["sr_observed"])
        if undeclared["dsr_inputs"]["sr_observed"] > 0:
            assert declared["dsr"] < undeclared["dsr"]

    def test_multiindex_t_counts_unique_dates_not_rows(self):
        dates = pd.bdate_range("2019-01-01", periods=60)
        tickers = ["A", "B", "C", "D"]
        midx = pd.MultiIndex.from_product([dates, tickers], names=["Date", "Ticker"])
        X = pd.DataFrame({"f": np.arange(len(midx), dtype=float)}, index=midx)
        y = pd.Series(0.0, index=midx)
        t1 = pd.Series(midx.get_level_values("Date") + pd.Timedelta(days=1), index=midx)
        rng = np.random.default_rng(9)
        a = pd.Series(rng.normal(0.002, 0.01, len(dates)), index=dates)
        b = pd.Series(rng.normal(0.001, 0.01, len(dates)), index=dates)
        res = run_cpcv_evaluation(_two_trial_fn(a, b), X, y, t1=t1, n_splits=5, n_test_splits=2)
        # 60 dates x 4 tickers = 240 rows, but ONE return per date -> T = 60.
        assert len(X) == 240
        assert res["dsr_inputs"]["n_observations"] == pytest.approx(60.0)


    def test_flat_index_with_repeated_dates_counts_unique_dates(self):
        # scripts/train_lgbm.py's default CPCV path flattens its (date,
        # ticker) panel to a date-only index: 60 dates x 4 tickers = 240 rows
        # with each date repeated, still ONE long-short return per date.
        dates = pd.bdate_range("2019-01-01", periods=60)
        flat_idx = pd.DatetimeIndex(np.repeat(dates.values, 4))
        X = pd.DataFrame({"f": np.arange(len(flat_idx), dtype=float)}, index=flat_idx)
        y = pd.Series(0.0, index=flat_idx)
        rng = np.random.default_rng(9)
        a = pd.Series(rng.normal(0.002, 0.01, len(dates)), index=dates)
        b = pd.Series(rng.normal(0.001, 0.01, len(dates)), index=dates)
        res = run_cpcv_evaluation(_two_trial_fn(a, b), X, y, n_splits=5, n_test_splits=2)
        assert len(X) == 240
        assert res["dsr_inputs"]["n_observations"] == pytest.approx(60.0)

# ---------------------------------------------------------------------------
# 2. lgbm_ranker: real forward returns, no invented 0.02 scale
# ---------------------------------------------------------------------------

class _OrderRanker:
    """Predicts row position, so the sort order is the input order."""
    def predict(self, X):
        return np.arange(len(X), dtype=float)


class TestLongShortRealReturns:
    def _slice(self):
        dt = pd.Timestamp("2022-03-01")
        idx = pd.Index([dt] * 4)
        X = pd.DataFrame({"f": [0.0, 1.0, 2.0, 3.0]}, index=idx)
        y_rank = pd.Series([0.25, 0.50, 0.75, 1.00], index=idx)
        fwd = np.array([-0.02, 0.01, 0.03, 0.05])
        return X, y_rank, fwd

    def test_legs_measured_on_real_forward_returns(self):
        from scripts.train_lgbm import _long_short_returns
        X, y_rank, fwd = self._slice()
        out = _long_short_returns(_OrderRanker(), X, y_rank, ["f"], fwd_returns=fwd)
        # long = mean(0.03, 0.05) = 0.04; short = mean(-0.02, 0.01) = -0.005;
        # spread = 0.045 -- a real 21-day long-short return.
        assert out.tolist() == pytest.approx([0.045])

    def test_rank_spread_is_not_rescaled_by_invented_constant(self):
        from scripts.train_lgbm import _long_short_returns
        X, y_rank, _ = self._slice()
        out = _long_short_returns(_OrderRanker(), X, y_rank, ["f"])
        # (0.75+1.00)/2 - (0.25+0.50)/2 = 0.875 - 0.375 = 0.5 (the old code
        # reported 0.5 * 0.02 = 0.01 as if it were a return).
        assert out.tolist() == pytest.approx([0.5])

    def test_nan_leg_skips_the_date(self):
        from scripts.train_lgbm import _long_short_returns
        X, y_rank, _ = self._slice()
        out = _long_short_returns(
            _OrderRanker(), X, y_rank, ["f"], fwd_returns=np.array([np.nan, np.nan, 0.03, 0.05]),
        )
        assert out.empty


class TestBuildForwardReturns:
    def test_hand_worked_forward_returns_and_rank_consistency(self):
        from ml.feature_engineering import build_forward_return_ranks, build_forward_returns
        idx = pd.bdate_range("2021-01-04", periods=4)
        prices = pd.DataFrame({"A": [100.0, 110.0, 121.0, 121.0],
                               "B": [50.0, 45.0, 54.0, 54.0]}, index=idx)
        fwd = build_forward_returns(prices, idx, horizon_days=2)
        # A: 121/100 - 1 = 0.21 at day 0; 121/110 - 1 = 0.1 at day 1.
        # B: 54/50 - 1 = 0.08 at day 0; 54/45 - 1 = 0.2 at day 1.
        assert fwd.loc[idx[0], "A"] == pytest.approx(0.21)
        assert fwd.loc[idx[1], "A"] == pytest.approx(0.10)
        assert fwd.loc[idx[0], "B"] == pytest.approx(0.08)
        assert fwd.loc[idx[1], "B"] == pytest.approx(0.20)
        assert len(fwd) == 2  # no forward window past the end -- never fabricated
        ranks = build_forward_return_ranks(prices, idx, horizon_days=2)
        pd.testing.assert_frame_equal(ranks, fwd.rank(axis=1, pct=True))


class TestLgbmAdapterDeclaresHorizonAndUsesRealReturns:
    def test_adapter_declares_h21_s5_and_passes_real_forward_returns(self, monkeypatch):
        import scripts.refresh_validations as rv
        import scripts.train_lgbm as train_lgbm
        from ml.lgbm_ranker import LGBMCrossSectionalRanker

        tickers = [t for t in rv._XSEC_UNIVERSE_CAPPED][:6]
        idx = pd.bdate_range("2019-01-01", periods=420)
        rng = np.random.default_rng(21)
        closes = pd.DataFrame(
            100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, size=(len(idx), len(tickers))), axis=0)),
            index=idx, columns=tickers,
        )

        # Skip the real LightGBM fit; capture what the legs are measured on.
        # Patched BEFORE building the adapter: it binds _long_short_returns
        # into its closure at build time.
        def _fake_train(self, *a, **k):
            self._model = object()
            return self
        monkeypatch.setattr(LGBMCrossSectionalRanker, "train", _fake_train)
        captured = []

        def _capture(ranker, X_slice, y_slice, feat_cols, fwd_returns=None):
            captured.append((X_slice, fwd_returns))
            return pd.Series([0.01], index=[X_slice.index[0]])
        monkeypatch.setattr(train_lgbm, "_long_short_returns", _capture)

        X, y, (strategy_fn, t1) = rv._build_lgbm_ranker_adapter(closes)
        assert callable(strategy_fn) and not X.empty
        assert t1.index.equals(X.index)
        assert strategy_fn.return_horizon_days == 21
        assert strategy_fn.sampling_step_days == 5

        half = len(X) // 2
        strategy_fn(X.iloc[:half], y.iloc[:half], X.iloc[half:], y.iloc[half:])
        assert captured, "strategy_fn never measured the legs"
        X_te_flat, fwd_te = captured[-1]
        assert fwd_te is not None and len(fwd_te) == len(X_te_flat)
        # Each row's forward return is the REAL close[t+21]/close[t] - 1 for
        # that (date, ticker). Check the first test row by hand.
        dt = pd.Timestamp(X_te_flat.index[0])
        loc = closes.index.get_loc(dt)
        first_vals = closes.iloc[loc]
        later_vals = closes.iloc[loc + 21]
        expected_set = set(np.round((later_vals / first_vals - 1.0).to_numpy(), 12))
        n_first_date = int((pd.DatetimeIndex(X_te_flat.index) == dt).sum())
        got = set(np.round(np.asarray(fwd_te[:n_first_date], dtype=float), 12))
        assert got <= expected_set


# ---------------------------------------------------------------------------
# Summary JSON: NaN pbo/dsr serialize as null and stay strict-JSON
# ---------------------------------------------------------------------------

def test_summary_writes_null_not_nan_and_still_fails_closed(tmp_path):
    from validation.harness import ValidationReport
    r = ValidationReport(
        name="nan_case", start_date="2020-01-01", end_date="2021-01-01",
        sharpe=1.0, sortino=1.0, calmar=1.0, max_dd=0.1, turnover=0.01,
        hit_rate=float("nan"), avg_trade_pct=float("nan"),
        dsr=float("nan"), pbo=float("nan"), bias_report={},
        walk_forward_60_40=1.0, walk_forward_70_30=1.0, walk_forward_80_20=1.0,
        distribution=np.array([]), paths=[], n_trials=2,
    )
    assert r.deployable is False  # NaN PBO/DSR fail closed
    s = r.to_summary_dict()
    assert s["pbo"] is None and s["dsr"] is None

    def _reject(tok):
        raise ValueError(f"non-standard JSON token {tok}")
    json.loads(json.dumps(s), parse_constant=_reject)  # strict JSON round-trip
