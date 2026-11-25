"""Calibrated HMM regime measure (settings.HMM_REGIME_CALIBRATION_ENABLED).

Covers regime/hmm_regime.py's identify_states_by_mean_risk / filtered_posteriors /
calibrated_regime, macro_engine.py's flag-gated wiring (raw vs calibrated,
partial-bar drop, sidecar, fail-closed), and that every consumer of
MacroEconomicDTO.hmm_risk_on_probability reads the same calibrated value.
Walkthrough: .claude/regime_adaptive_pr_a_calibrated_hmm_walkthrough.md.
"""

from __future__ import annotations

import json
import warnings
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from hmmlearn.hmm import GaussianHMM

import macro_engine
from data_engine import MockDataEngine
from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from execution.broker_base import OrderIntent, OrderSide, OrderType
from execution.risk_gate import PreTradeRiskGate, RiskContext
from macro_engine import MacroEngine, drop_partial_session_row
from regime.hmm_regime import (
    FEATURE_COLUMNS,
    MEAN_RISK_TIE_VIX_POINTS,
    MEAN_RISK_TIE_VOL_REL,
    HMMRegimeDetector,
    build_feature_matrix,
    combine_calibrated,
    ensemble_id,
    ensemble_min_members,
)
from settings import settings
from shared.market_hours import has_regular_session_closed
from signals.base import SignalContext
from signals.regime_multiplier import RegimeMultiplierSignal

SIDECAR = "hmm_regime_calibration.json"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _quiet_hmmlearn_warnings():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        yield


def _synthetic_features(seed: int = 7) -> pd.DataFrame:
    """Three well-separated regimes (bull: low vol/VIX, sideways: middle, bear: high)."""
    rng = np.random.default_rng(seed)
    regimes = np.repeat([0, 1, 2, 1, 0, 2, 0, 1], 80)
    mu = {0: (0.0008, 0.10, 13.0, 1.0), 1: (0.0, 0.17, 19.0, 0.6), 2: (-0.0015, 0.34, 33.0, 0.1)}
    sd = {0: (0.005, 0.008, 0.8, 0.05), 1: (0.009, 0.012, 1.2, 0.05), 2: (0.02, 0.025, 2.5, 0.05)}
    X = np.array([rng.normal(mu[r], sd[r]) for r in regimes])
    return pd.DataFrame(
        X, columns=FEATURE_COLUMNS, index=pd.bdate_range("2020-01-01", periods=len(regimes)),
    )


@pytest.fixture(scope="module")
def fitted():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        features = _synthetic_features()
        det = HMMRegimeDetector(n_states=3, n_inits=3, random_state=42)
        det.fit(features)
    return det, features


def _manual_detector(means_raw, variances_scaled, *, feature_means=None, feature_stds=None,
                     self_transition=0.95) -> HMMRegimeDetector:
    """A detector with hand-set parameters (no EM), so label orderings are exact."""
    n_states = len(means_raw)
    n_features = len(FEATURE_COLUMNS)
    fm = np.zeros(n_features) if feature_means is None else np.asarray(feature_means, float)
    fs = np.ones(n_features) if feature_stds is None else np.asarray(feature_stds, float)
    det = HMMRegimeDetector(n_states=n_states)
    model = GaussianHMM(n_components=n_states, covariance_type="diag")
    model.n_features = n_features
    model.startprob_ = np.full(n_states, 1.0 / n_states)
    off = (1.0 - self_transition) / (n_states - 1)
    model.transmat_ = np.full((n_states, n_states), off) + np.eye(n_states) * (self_transition - off)
    model.means_ = (np.asarray(means_raw, float) - fm) / fs
    model.covars_ = np.asarray(variances_scaled, float)
    det.model = model
    det.feature_names_ = list(FEATURE_COLUMNS)
    det.feature_means_ = fm
    det.feature_stds_ = fs
    det.last_fit_date = pd.Timestamp("2026-11-19")
    det.identify_states_by_vol()
    return det


# Raw means per state: [spy_return, realized_vol_20d, vix_level, yield_curve_spread].
# State 0 = calm (lowest vol/VIX mean) but the WIDEST spread; state 2 = stressed
# (highest means) but the TIGHTEST spread -- variance ranking != mean ranking.
_MEANS_RAW = [[0.001, 0.10, 13.0, 1.0], [0.0, 0.17, 19.0, 0.6], [-0.002, 0.34, 33.0, 0.1]]
_VARIANCES = [[1.0, 1.0, 1.0, 1.0], [0.5, 0.5, 0.5, 0.5], [0.1, 0.1, 0.1, 0.1]]
_FEATURE_MEANS = [0.0, 0.2, 20.0, 0.5]
_FEATURE_STDS = [0.01, 0.08, 7.0, 0.4]


def _manual() -> HMMRegimeDetector:
    return _manual_detector(_MEANS_RAW, _VARIANCES, feature_means=_FEATURE_MEANS,
                            feature_stds=_FEATURE_STDS)


def _rows_at(means_rows, start="2026-10-01") -> pd.DataFrame:
    return pd.DataFrame(np.asarray(means_rows, float), columns=FEATURE_COLUMNS,
                        index=pd.bdate_range(start, periods=len(means_rows)))


def _with_flag(monkeypatch, enabled=True, *, temperature=1.0, k=1, w=0.5, floor=0.0):
    monkeypatch.setattr(settings, "HMM_REGIME_CALIBRATION_ENABLED", enabled)
    monkeypatch.setattr(settings, "HMM_CALIBRATION_TEMPERATURE", temperature)
    monkeypatch.setattr(settings, "HMM_CALIBRATION_TRANSITION_FLOOR", floor)
    monkeypatch.setattr(settings, "HMM_CALIBRATION_SMOOTHING_SESSIONS", k)
    monkeypatch.setattr(settings, "HMM_SIDEWAYS_RISK_WEIGHT", w)


def _et(y, m, d, hh, mm) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# 1. identify_states_by_mean_risk
# ---------------------------------------------------------------------------

class TestMeanRiskLabels:
    def test_mean_labels_differ_from_variance_labels(self):
        det = _manual()
        # Variance ranking: state 2 (tightest) -> "bull", state 0 (widest) -> "bear".
        assert det.state_labels == {2: "bull", 1: "sideways", 0: "bear"}
        # Mean ranking (raw units after unscaling): state 0 calmest -> "bull".
        assert det.identify_states_by_mean_risk() == {0: "bull", 1: "sideways", 2: "bear"}
        # Does not overwrite the raw path's labels.
        assert det.state_labels == {2: "bull", 1: "sideways", 0: "bear"}

    def test_raw_means_are_unscaled(self):
        np.testing.assert_allclose(_manual().state_means_raw(), np.asarray(_MEANS_RAW), rtol=1e-12)

    def test_vol_and_vix_orderings_disagree_is_ambiguous(self):
        means = [list(r) for r in _MEANS_RAW]
        means[0][2], means[2][2] = 33.0, 13.0  # VIX ranks state 2 calmest, vol ranks state 0
        assert _manual_detector(means, _VARIANCES).identify_states_by_mean_risk() is None

    def test_tied_means_are_ambiguous(self):
        means = [list(r) for r in _MEANS_RAW]
        means[1][1] = means[0][1]
        assert _manual_detector(means, _VARIANCES).identify_states_by_mean_risk() is None

    def test_missing_feature_column_is_ambiguous(self):
        det = _manual()
        det.feature_names_ = ["spy_return", "realized_vol_20d", "credit_spread", "yield_curve_spread"]
        assert det.identify_states_by_mean_risk() is None

    def test_two_states_bull_bear(self):
        det = _manual_detector(_MEANS_RAW[1:], _VARIANCES[1:])
        assert det.identify_states_by_mean_risk() == {0: "bull", 1: "bear"}

    def test_four_states_middle_tiers_are_sideways(self):
        means = _MEANS_RAW[:2] + [[0.0, 0.25, 25.0, 0.3]] + _MEANS_RAW[2:]
        variances = _VARIANCES[:2] + [[0.3] * 4] + _VARIANCES[2:]
        labels = _manual_detector(means, variances).identify_states_by_mean_risk()
        assert labels == {0: "bull", 1: "sideways", 2: "sideways", 3: "bear"}

    def test_tolerances_are_the_documented_constants(self):
        assert (MEAN_RISK_TIE_VOL_REL, MEAN_RISK_TIE_VIX_POINTS) == (0.10, 1.5)

    def test_live_like_near_duplicate_calm_states_merge(self):
        """2026-11-18 live fit: two calm states 0.104064/0.104069 vol with VIX
        16.29/16.04 (opposite order) plus a stressed state 0.1516/20.44."""
        means = [[0.0, 0.104064, 16.29, 0.5], [0.0, 0.104069, 16.04, 0.5], [0.0, 0.1516, 20.44, 0.5]]
        det = _manual_detector(means, _VARIANCES)
        tiering = det.mean_risk_tiering()
        assert tiering["ambiguity_reason"] is None
        assert det.identify_states_by_mean_risk() == {0: "bull", 1: "bull", 2: "bear"}
        assert tiering["merged_states"] == [[0, 1]]
        assert [t["states"] for t in tiering["tiers"]] == [[0, 1], [2]]
        assert [t["label"] for t in tiering["tiers"]] == ["bull", "bear"]

    def test_live_like_calibrated_has_no_sideways_mass(self):
        means = [[0.0, 0.104064, 16.29, 0.5], [0.0, 0.104069, 16.04, 0.5], [0.0, 0.1516, 20.44, 0.5]]
        det = _manual_detector(means, _VARIANCES)
        cal = det.calibrated_regime(_rows_at([means[0]] * 30))
        assert cal["labels_ambiguous"] is False
        assert cal["p_sideways"] == 0.0
        assert cal["p_bull"] + cal["p_bear"] == pytest.approx(1.0, abs=1e-12)
        assert cal["calibrated_risk_on_probability"] == pytest.approx(1.0 - cal["p_bear"], abs=1e-15)
        assert cal["regime_state_label"] == "bull"
        assert cal["merged_states"] == [[0, 1]]
        assert cal["tie_tolerances"] == {"vol_rel": 0.10, "vix_points": 1.5}

    def test_disagreement_beyond_tolerance_is_ambiguous(self):
        # Vol 0.10 vs 0.12 (16.7% apart) is NOT a near-tie; VIX ranks them the other way.
        means = [[0.0, 0.10, 18.0, 0.5], [0.0, 0.12, 15.0, 0.5], [0.0, 0.30, 30.0, 0.5]]
        tiering = _manual_detector(means, _VARIANCES).mean_risk_tiering()
        assert tiering["labels"] is None
        assert tiering["ambiguity_reason"] == "order_disagreement"

    def test_vix_gap_beyond_tolerance_blocks_merge(self):
        # Vol within 10% but VIX 2 points apart -> not merged; orders agree -> 3 tiers.
        means = [[0.0, 0.100, 15.0, 0.5], [0.0, 0.105, 17.0, 0.5], [0.0, 0.30, 30.0, 0.5]]
        tiering = _manual_detector(means, _VARIANCES).mean_risk_tiering()
        assert tiering["merged_states"] == []
        assert tiering["labels"] == {0: "bull", 1: "sideways", 2: "bear"}

    def test_single_tier_is_ambiguous(self):
        means = [[0.0, 0.100, 15.0, 0.5], [0.0, 0.104, 15.5, 0.5], [0.0, 0.106, 16.0, 0.5]]
        det = _manual_detector(means, _VARIANCES)
        tiering = det.mean_risk_tiering()
        assert tiering["labels"] is None
        assert tiering["ambiguity_reason"] == "single_tier"
        assert tiering["merged_states"] == [[0, 1, 2]]
        cal = det.calibrated_regime(_rows_at([means[0]] * 5))
        assert cal["labels_ambiguous"] is True and cal["calibrated_risk_on_probability"] is None
        assert cal["ambiguity_reason"] == "single_tier"

    def test_transitive_merge(self):
        # 0~1 and 1~2 are near-ties, 0 and 2 are not (13.8% vol, 2.0 VIX apart):
        # union-find still puts all three in one tier; state 3 is the stress tier.
        means = [[0.0, 0.100, 15.0, 0.5], [0.0, 0.108, 16.0, 0.5], [0.0, 0.116, 17.0, 0.5],
                 [0.0, 0.300, 30.0, 0.5]]
        variances = [[1.0] * 4, [0.6] * 4, [0.3] * 4, [0.1] * 4]
        tiering = _manual_detector(means, variances).mean_risk_tiering()
        assert tiering["merged_states"] == [[0, 1, 2]]
        assert tiering["labels"] == {0: "bull", 1: "bull", 2: "bull", 3: "bear"}

    def test_internal_disagreement_ignored_but_between_tiers_checked(self):
        # States 0/1 merged (their VIX order disagrees inside the tier: ignored);
        # tier {0,1} vs tier {2}: tier VIX 16.2 > 15.0 while tier vol rises -> disagreement.
        means = [[0.0, 0.104, 16.4, 0.5], [0.0, 0.105, 16.0, 0.5], [0.0, 0.30, 15.0, 0.5]]
        tiering = _manual_detector(means, _VARIANCES).mean_risk_tiering()
        assert tiering["merged_states"] == [[0, 1]]
        assert tiering["ambiguity_reason"] == "order_disagreement"

    def test_fitted_detector_labels_by_mean(self, fitted):
        det, _ = fitted
        labels = det.identify_states_by_mean_risk()
        raw = det.state_means_raw()
        vix_col = det.feature_names_.index("vix_level")
        by_label = {lab: raw[s, vix_col] for s, lab in labels.items()}
        assert by_label["bull"] < by_label["sideways"] < by_label["bear"]


# ---------------------------------------------------------------------------
# 2. filtered_posteriors
# ---------------------------------------------------------------------------

class TestFilteredPosteriors:
    def test_rows_are_probabilities(self, fitted):
        det, features = fitted
        post = det.filtered_posteriors(features)
        assert post.shape == (len(features), 3)
        np.testing.assert_allclose(post.sum(axis=1), 1.0, atol=1e-12)
        assert np.all(post >= 0.0)

    def test_t1_last_row_matches_hmmlearn_predict_proba(self, fitted):
        det, features = fitted
        X_scaled = (features.to_numpy(float) - det.feature_means_) / det.feature_stds_
        expected = det.model.predict_proba(X_scaled)[-1]
        np.testing.assert_allclose(det.filtered_posteriors(features)[-1], expected, atol=1e-9)
        # Also on a truncated frame ending mid-regime.
        cut = features.iloc[:333]
        X_cut = (cut.to_numpy(float) - det.feature_means_) / det.feature_stds_
        np.testing.assert_allclose(
            det.filtered_posteriors(cut)[-1], det.model.predict_proba(X_cut)[-1], atol=1e-9,
        )

    def test_t1_k1_with_variance_labels_reproduces_raw_risk_on(self, fitted):
        det, features = fitted
        raw = det.predict_proba(features)["risk_on_probability"]
        last = det.filtered_posteriors(features)[-1]
        bull_mass = sum(last[s] for s, lab in det.state_labels.items() if lab == "bull")
        assert bull_mass == pytest.approx(raw, abs=1e-9)

    @pytest.mark.parametrize("t", [120, 250, 401, 600])
    def test_perturbation_future_rows_do_not_change_row_t(self, fitted, t):
        """Mutate every row after t (returns, vol, VIX); row t of the forward pass on
        the frame truncated at t must be bit-identical to row t on the full mutated frame."""
        det, features = fitted
        mutated = features.copy()
        rng = np.random.default_rng(t)
        tail = mutated.iloc[t + 1:, :].to_numpy()
        mutated.iloc[t + 1:, :] = tail * 3.0 + rng.normal(0, 5, size=tail.shape)
        truncated = det.filtered_posteriors(features.iloc[: t + 1])
        full_mut = det.filtered_posteriors(mutated)
        assert np.array_equal(truncated[t], full_mut[t])
        assert np.array_equal(truncated, full_mut[: t + 1])

    def test_temperature_reduces_saturation(self):
        det = _manual()
        stressed = _rows_at([_MEANS_RAW[2]] * 30)
        p1 = det.filtered_posteriors(stressed, temperature=1.0)[-1]
        p20 = det.filtered_posteriors(stressed, temperature=20.0)[-1]
        assert p1.max() > 1.0 - 1e-6  # saturated at T=1
        assert p20.max() < p1.max()
        assert p20.min() > p1.min()

    def test_floor_zero_is_bit_identical_to_the_fitted_matrix(self, fitted):
        det, features = fitted
        for temp in (1.0, 64.0):
            assert np.array_equal(det.filtered_posteriors(features, temp),
                                  det.filtered_posteriors(features, temp, transition_floor=0.0))

    def test_floor_rows_are_probabilities_and_fit_untouched(self, fitted):
        det, features = fitted
        before = np.array(det.model.transmat_, copy=True)
        post = det.filtered_posteriors(features, 64.0, transition_floor=0.03)
        assert np.all(post >= 0.0) and np.allclose(post.sum(axis=1), 1.0)
        assert np.array_equal(det.model.transmat_, before)  # a local copy only

    @pytest.mark.parametrize("t", [120, 401])
    def test_floor_perturbation_future_rows_do_not_change_row_t(self, fitted, t):
        det, features = fitted
        mutated = features.copy()
        rng = np.random.default_rng(t)
        tail = mutated.iloc[t + 1:, :].to_numpy()
        mutated.iloc[t + 1:, :] = tail * 3.0 + rng.normal(0, 5, size=tail.shape)
        truncated = det.filtered_posteriors(features.iloc[: t + 1], 64.0, transition_floor=0.03)
        full_mut = det.filtered_posteriors(mutated, 64.0, transition_floor=0.03)
        assert np.array_equal(truncated, full_mut[: t + 1])

    def test_floor_unpins_a_near_absorbing_state(self):
        """The 2026-11-23 failure mode. With a near-absorbing fitted matrix and
        60 stressed sessions followed by 3 middling ones: T=1 flips all the way
        (bear mass exactly 0 -- saturated the other way), T=64 alone stays
        pinned in bear (the exits are ~0, so tempering cannot move it), and
        T=64 with the 0.03 floor gives a graded reading with no state > 99.9%."""
        det = _manual_detector(_MEANS_RAW, _VARIANCES, feature_means=_FEATURE_MEANS,
                               feature_stds=_FEATURE_STDS, self_transition=1.0 - 1e-12)
        frame = _rows_at([_MEANS_RAW[2]] * 60 + [_MEANS_RAW[1]] * 3)
        plain = det.filtered_posteriors(frame, 1.0, transition_floor=0.0)[-1]
        tempered = det.filtered_posteriors(frame, 64.0, transition_floor=0.0)[-1]
        floored = det.filtered_posteriors(frame, 64.0, transition_floor=0.03)[-1]
        assert plain.max() > 0.999 and plain[2] < 1e-12
        assert tempered[2] > 0.999
        assert floored.max() < 0.999 and floored.min() > 0.05
        assert floored[2] < tempered[2]

    @pytest.mark.parametrize("bad", [-0.01, 0.51, float("nan"), float("inf")])
    def test_bad_floor_raises(self, fitted, bad):
        det, features = fitted
        with pytest.raises(ValueError):
            det.filtered_posteriors(features, transition_floor=bad)
        with pytest.raises(ValueError):
            det.calibrated_regime(features, transition_floor=bad)

    def test_deterministic(self, fitted):
        det, features = fitted
        assert np.array_equal(det.filtered_posteriors(features, 5.0), det.filtered_posteriors(features, 5.0))

    @pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
    def test_bad_temperature_raises(self, fitted, bad):
        det, features = fitted
        with pytest.raises(ValueError):
            det.filtered_posteriors(features, temperature=bad)

    def test_unfit_raises(self):
        with pytest.raises(RuntimeError):
            HMMRegimeDetector().filtered_posteriors(_rows_at([_MEANS_RAW[0]]))

    @pytest.mark.parametrize("bad", [float("inf"), float("-inf")])
    def test_infinite_feature_raises(self, bad):
        frame = _rows_at([_MEANS_RAW[1]] * 5)
        frame.iloc[2, 2] = bad
        with pytest.raises(ValueError):
            _manual().filtered_posteriors(frame)


# ---------------------------------------------------------------------------
# 3. calibrated_regime
# ---------------------------------------------------------------------------

class TestCalibratedRegime:
    def test_sideways_market_reads_partial_risk_on(self):
        cal = _manual().calibrated_regime(_rows_at([_MEANS_RAW[1]] * 30), 1.0, 1, 0.5)
        assert cal["labels_ambiguous"] is False
        assert cal["regime_state_label"] == "sideways"
        assert cal["p_sideways"] > 0.99
        assert cal["calibrated_risk_on_probability"] == pytest.approx(
            1.0 - (0.5 * cal["p_sideways"] + cal["p_bear"]), abs=1e-15)
        assert 0.49 < cal["calibrated_risk_on_probability"] < 0.51
        assert cal["calibrated_bear_probability"] == cal["p_bear"]

    def test_bull_and_bear_extremes(self):
        det = _manual()
        bull = det.calibrated_regime(_rows_at([_MEANS_RAW[0]] * 30))
        bear = det.calibrated_regime(_rows_at([_MEANS_RAW[2]] * 30))
        assert bull["calibrated_risk_on_probability"] > 0.99
        assert bull["regime_state_label"] == "bull"
        assert bear["calibrated_risk_on_probability"] < 0.01
        assert bear["regime_state_label"] == "bear"

    def test_sideways_weight_zero_is_bear_only(self):
        cal = _manual().calibrated_regime(_rows_at([_MEANS_RAW[1]] * 30), sideways_weight=0.0)
        assert cal["risk_score"] == pytest.approx(cal["p_bear"], abs=1e-15)
        assert cal["calibrated_risk_on_probability"] > 0.99

    def test_k_session_mean_uses_only_rows_up_to_as_of(self, fitted):
        det, features = fitted
        t, k = 400, 5
        cal = det.calibrated_regime(features.iloc[: t + 1], 1.0, k, 0.5)
        assert cal["as_of"] == features.index[t].date().isoformat()
        assert cal["sessions_used"] == k
        # Filtered rows t-k+1..t of the FULL frame equal the truncated frame's (causal).
        window = det.filtered_posteriors(features)[t - k + 1: t + 1].mean(axis=0)
        labels = det.identify_states_by_mean_risk()
        expect_bear = sum(window[s] for s, lab in labels.items() if lab == "bear")
        assert cal["p_bear"] == pytest.approx(expect_bear, abs=1e-12)
        # Mutating rows after as_of changes nothing.
        mutated = features.copy()
        mutated.iloc[t + 1:, :] = 99.0
        assert det.calibrated_regime(mutated.iloc[: t + 1], 1.0, k, 0.5) == cal

    def test_k_larger_than_history_reports_sessions_used(self):
        cal = _manual().calibrated_regime(_rows_at([_MEANS_RAW[1]] * 3), smoothing_sessions=10)
        assert cal["sessions_used"] == 3

    def test_k_smooths_a_one_day_flip(self):
        det = _manual()
        rows = [_MEANS_RAW[1]] * 30 + [_MEANS_RAW[0]]  # sideways for 30 days, then one bull day
        k1 = det.calibrated_regime(_rows_at(rows), smoothing_sessions=1)
        k5 = det.calibrated_regime(_rows_at(rows), smoothing_sessions=5)
        assert k5["calibrated_risk_on_probability"] < k1["calibrated_risk_on_probability"]

    def test_ambiguous_labels_give_none(self):
        means = [list(r) for r in _MEANS_RAW]
        means[0][2], means[2][2] = 33.0, 13.0
        cal = _manual_detector(means, _VARIANCES).calibrated_regime(_rows_at([_MEANS_RAW[1]] * 10))
        assert cal["labels_ambiguous"] is True
        for key in ("calibrated_risk_on_probability", "calibrated_bear_probability",
                    "p_bull", "p_sideways", "p_bear", "risk_score", "regime_state_label"):
            assert cal[key] is None
        assert cal["reason"]

    def test_fit_id_and_echoed_params(self):
        det = _manual()
        cal = det.calibrated_regime(_rows_at([_MEANS_RAW[1]] * 5), 4.0, 2, 0.3)
        assert (cal["temperature"], cal["smoothing_sessions"], cal["sideways_weight"]) == (4.0, 2, 0.3)
        assert cal["transition_floor"] == 0.0
        assert det.calibrated_regime(_rows_at([_MEANS_RAW[1]] * 5), 4.0, 2, 0.3,
                                     transition_floor=0.05)["transition_floor"] == 0.05
        assert cal["fit_id"].startswith("2026-11-19-")
        assert len(cal["fit_id"]) == len("2026-11-19-") + 10
        assert det.fit_id() == _manual().fit_id()  # stable for identical means

    @pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
    def test_non_finite_feature_raises_never_full_size(self, bad):
        frame = _rows_at([_MEANS_RAW[2]] * 5)
        frame.iloc[-1, 1] = bad
        with pytest.raises(ValueError):
            _manual().calibrated_regime(frame)

    def test_nan_posterior_raises_never_full_size(self, monkeypatch):
        det = _manual()
        monkeypatch.setattr(det, "filtered_posteriors",
                            lambda f, temperature=1.0, transition_floor=0.0: np.full((len(f), 3), np.nan))
        with pytest.raises(ValueError):
            det.calibrated_regime(_rows_at([_MEANS_RAW[2]] * 5))

    @pytest.mark.parametrize("kwargs", [{"smoothing_sessions": 0}, {"sideways_weight": 1.5},
                                        {"sideways_weight": float("nan")}])
    def test_bad_args_raise(self, kwargs):
        with pytest.raises(ValueError):
            _manual().calibrated_regime(_rows_at([_MEANS_RAW[1]] * 5), **kwargs)


# ---------------------------------------------------------------------------
# 4. Partial-session drop
# ---------------------------------------------------------------------------

class TestPartialSessionDrop:
    def _frame(self):
        return _rows_at([_MEANS_RAW[1]] * 5, start="2026-11-16")  # Mon..Fri 11-16..11-20

    def test_today_before_close_is_dropped(self):
        out, dropped = drop_partial_session_row(self._frame(), _et(2026, 11, 20, 11, 0))
        assert dropped and out.index[-1] == pd.Timestamp("2026-11-19")

    def test_today_after_close_is_kept(self):
        out, dropped = drop_partial_session_row(self._frame(), _et(2026, 11, 20, 16, 0))
        assert not dropped and out.index[-1] == pd.Timestamp("2026-11-20")

    def test_yesterday_row_is_kept_even_before_open(self):
        out, dropped = drop_partial_session_row(self._frame(), _et(2026, 11, 21, 8, 0))
        assert not dropped and len(out) == 5

    def test_future_dated_row_is_dropped(self):
        out, dropped = drop_partial_session_row(self._frame(), _et(2026, 11, 19, 18, 0))
        assert dropped and out.index[-1] == pd.Timestamp("2026-11-19")

    def test_undatable_index_is_dropped_fail_closed(self):
        frame = self._frame().reset_index(drop=True)
        frame.index = ["a", "b", "c", "d", "e"]
        out, dropped = drop_partial_session_row(frame, _et(2026, 11, 20, 18, 0))
        assert dropped and len(out) == 4

    def test_has_regular_session_closed(self):
        assert not has_regular_session_closed(_et(2026, 11, 20, 15, 59))
        assert has_regular_session_closed(_et(2026, 11, 20, 16, 0))
        assert has_regular_session_closed(datetime(2026, 11, 20, 21, 30))  # naive = UTC


# ---------------------------------------------------------------------------
# 5. macro_engine wiring
# ---------------------------------------------------------------------------

@pytest.fixture
def macro_inputs(disable_historical_store, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    mde = MockDataEngine()
    macro_hist = mde.fetch_macro_history()
    rng = np.random.RandomState(2)
    n = len(macro_hist)
    prices = 400 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, n)))
    spy_df = pd.DataFrame({"Close": prices}, index=macro_hist.index)
    last_day = pd.Timestamp(spy_df.index[-1]).normalize()
    # Default clock: the evening after the last bar's session (nothing dropped).
    evening = _et(last_day.year, last_day.month, last_day.day, 18, 0)
    monkeypatch.setattr(macro_engine, "_utc_now", lambda: evening)
    return mde, spy_df, tmp_path


class TestMacroEngineWiring:
    def test_flag_off_is_unchanged_and_writes_nothing(self, macro_inputs, monkeypatch):
        mde, spy_df, out_dir = macro_inputs
        _with_flag(monkeypatch, False)
        first = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df)
        second = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df)
        assert first == second
        assert set(first) == {"p_state_0", "p_state_1", "p_state_2", "dominant_state",
                              "risk_on_probability", "regime_state_label"}
        assert not (out_dir / SIDECAR).exists()

    def test_flag_off_returns_the_detector_result_object(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        _with_flag(monkeypatch, False)
        captured = {}
        original = HMMRegimeDetector.predict_proba

        def spy_predict(self, features_df):
            captured["result"] = original(self, features_df)
            return captured["result"]

        monkeypatch.setattr(HMMRegimeDetector, "predict_proba", spy_predict)
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df)
        assert result is captured["result"]

    def test_flag_on_swaps_in_calibrated_value_and_keeps_raw(self, macro_inputs, monkeypatch):
        mde, spy_df, out_dir = macro_inputs
        _with_flag(monkeypatch, False)
        raw_result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)
        _with_flag(monkeypatch, True, temperature=5.0, k=3, w=0.5, floor=0.07)
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df)
        cal = result["calibration"]
        assert cal["transition_floor"] == 0.07  # the setting reaches the filter
        assert result["raw_risk_on_probability"] == raw_result["risk_on_probability"]
        assert result["raw_regime_state_label"] == raw_result["regime_state_label"]
        assert result["risk_on_probability"] == cal["calibrated_risk_on_probability"]
        assert cal["temperature"] == 5.0 and cal["smoothing_sessions"] == 3
        assert cal["partial_session_row_dropped"] is False
        assert cal["error"] is None
        assert result["calibrated_as_of"] == cal["as_of"]
        assert result["raw_computed_on_dropped_frame"] is True
        if cal["labels_ambiguous"]:
            assert result["risk_on_probability"] is None
            assert result["regime_state_label"] is None  # never the raw variance label
        else:
            assert 0.0 <= result["risk_on_probability"] <= 1.0
            assert result["regime_state_label"] == cal["regime_state_label"]
        # persist=True (default) writes the sidecar, JSON-safe.
        payload = json.loads((out_dir / SIDECAR).read_text())
        assert payload["raw_risk_on_probability"] == raw_result["risk_on_probability"]
        assert payload["risk_on_probability"] == result["risk_on_probability"]
        assert payload["calibration"]["fit_id"] == cal["fit_id"]
        assert payload["raw_computed_on_dropped_frame"] is True
        assert payload["calibrated_as_of"] == cal["as_of"]
        assert payload["status"] in ("computed", "unavailable")
        assert payload["written_at_utc"]
        for key in ("tiers", "merged_states", "ambiguity_reason"):
            assert key in payload["calibration"]

    @pytest.mark.parametrize("series", ["BAA10Y", "BAMLH0A0HYM2"])
    def test_configured_credit_series_reaches_the_fit_and_sidecar(self, macro_inputs, monkeypatch, series):
        """HMM_CREDIT_SPREAD_SERIES picks the column by name (2026-11-23): the
        fit gets exactly that series, and the sidecar records it."""
        mde, spy_df, out_dir = macro_inputs
        base = mde.fetch_macro_history()
        frame = base.assign(BAA10Y=2.0 + 0.001 * np.arange(len(base)),
                            BAMLH0A0HYM2=4.0 + 0.002 * np.arange(len(base)))
        monkeypatch.setattr(mde, "fetch_macro_history", lambda: frame)
        monkeypatch.setattr(settings, "HMM_CREDIT_SPREAD_FEATURE_ENABLED", True)
        monkeypatch.setattr(settings, "HMM_CREDIT_SPREAD_SERIES", series)
        _with_flag(monkeypatch, True)
        seen = {}
        original = macro_engine.build_feature_matrix

        def spy_build(*a, **kw):
            # The first call is the full frame (the raw fit); the ensemble
            # members then rebuild it on their own windows.
            seen.setdefault("credit", kw.get("credit_spread_series"))
            return original(*a, **kw)

        monkeypatch.setattr(macro_engine, "build_feature_matrix", spy_build)
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df)
        pd.testing.assert_series_equal(seen["credit"], frame[series], check_names=False)
        assert result["calibration"]["credit_input"] == series
        assert json.loads((out_dir / SIDECAR).read_text())["calibration"]["credit_input"] == series

    def test_credit_feature_off_records_none(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        monkeypatch.setattr(settings, "HMM_CREDIT_SPREAD_FEATURE_ENABLED", False)
        _with_flag(monkeypatch, True)
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)
        assert result["calibration"]["credit_input"] == "none"

    def test_missing_credit_series_is_left_out_never_fabricated(self, macro_inputs, monkeypatch):
        """No column for the configured series: the credit feature is absent
        from the fit (as before this change), never a placeholder spread."""
        mde, spy_df, _ = macro_inputs
        monkeypatch.setattr(settings, "HMM_CREDIT_SPREAD_FEATURE_ENABLED", True)
        monkeypatch.setattr(settings, "HMM_CREDIT_SPREAD_SERIES", "BAA10Y")
        _with_flag(monkeypatch, True)
        seen = {}
        original = macro_engine.build_feature_matrix

        def spy_build(*a, **kw):
            # The first call is the full frame (the raw fit); the ensemble
            # members then rebuild it on their own windows.
            seen.setdefault("credit", kw.get("credit_spread_series"))
            return original(*a, **kw)

        monkeypatch.setattr(macro_engine, "build_feature_matrix", spy_build)
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)
        assert seen["credit"] is None
        # The record names what the fit used ("none"), not just the setting.
        cal = result["calibration"]
        assert cal["credit_input"] == "none"
        assert cal["credit_input_configured"] == "BAA10Y"

    def test_flag_on_persist_false_writes_nothing(self, macro_inputs, monkeypatch):
        mde, spy_df, out_dir = macro_inputs
        _with_flag(monkeypatch, True)
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)
        assert "calibration" in result
        assert not (out_dir / SIDECAR).exists()

    def test_flag_on_drops_todays_partial_bar(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        _with_flag(monkeypatch, True)
        monkeypatch.setattr(HMMRegimeDetector, "mean_risk_tiering", lambda self: {
            "labels": {0: "bull", 1: "sideways", 2: "bear"}, "tiers": [], "merged_states": [],
            "ambiguity_reason": None, "tie_vol_rel": 0.10, "tie_vix_points": 1.5})
        last_day = pd.Timestamp(spy_df.index[-1]).normalize()
        monkeypatch.setattr(macro_engine, "_utc_now",
                            lambda: _et(last_day.year, last_day.month, last_day.day, 11, 0))
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)
        cal = result["calibration"]
        assert cal["partial_session_row_dropped"] is True
        assert pd.Timestamp(cal["as_of"]) < last_day

    def test_flag_on_ambiguous_labels_fail_closed(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        _with_flag(monkeypatch, True)
        monkeypatch.setattr(HMMRegimeDetector, "mean_risk_tiering", lambda self: {
            "labels": None, "tiers": None, "merged_states": [], "ambiguity_reason": "single_tier",
            "tie_vol_rel": 0.10, "tie_vix_points": 1.5})
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)
        assert result["risk_on_probability"] is None
        assert result["calibration"]["labels_ambiguous"] is True
        assert result["calibration"]["ambiguity_reason"] == "single_tier"
        assert result["regime_state_label"] is None
        assert result["raw_risk_on_probability"] is not None

    def test_flag_on_calibration_error_fails_closed(self, macro_inputs, monkeypatch):
        mde, spy_df, out_dir = macro_inputs
        _with_flag(monkeypatch, True)

        def boom(self, *a, **k):
            raise RuntimeError("synthetic failure")

        monkeypatch.setattr(HMMRegimeDetector, "calibrated_regime", boom)
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df)
        assert result is not None
        assert result["risk_on_probability"] is None
        assert result["raw_risk_on_probability"] is not None
        assert "synthetic failure" in result["calibration"]["error"]
        assert result["regime_state_label"] is None
        payload = json.loads((out_dir / SIDECAR).read_text())
        assert payload["risk_on_probability"] is None
        assert payload["status"] == "unavailable"

    def test_flag_on_nan_posterior_gives_none_never_full_size(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        _with_flag(monkeypatch, True)
        monkeypatch.setattr(HMMRegimeDetector, "mean_risk_tiering", lambda self: {
            "labels": {0: "bull", 1: "sideways", 2: "bear"}, "tiers": [], "merged_states": [],
            "ambiguity_reason": None, "tie_vol_rel": 0.10, "tie_vix_points": 1.5})
        monkeypatch.setattr(HMMRegimeDetector, "filtered_posteriors",
                            lambda self, f, temperature=1.0, transition_floor=0.0: np.full((len(f), 3), np.nan))
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)
        assert result["risk_on_probability"] is None
        assert "non-finite" in result["calibration"]["error"]

    def test_standardized_features_fail_closed(self, macro_inputs, monkeypatch):
        mde, spy_df, out_dir = macro_inputs
        _with_flag(monkeypatch, True)
        monkeypatch.setattr(settings, "HMM_STANDARDIZE_FEATURES_ENABLED", True)
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df)
        assert result is not None
        assert result["risk_on_probability"] is None
        assert result["regime_state_label"] is None
        assert result["calibration"]["ambiguity_reason"] == "standardized_features_unsupported"
        assert result["raw_risk_on_probability"] is not None
        payload = json.loads((out_dir / SIDECAR).read_text())
        assert payload["status"] == "unavailable"
        assert payload["reason"] == "standardized_features_unsupported"

    def test_flag_on_fit_excludes_partial_bar_flag_off_does_not(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        last_day = pd.Timestamp(spy_df.index[-1]).normalize()
        monkeypatch.setattr(macro_engine, "_utc_now",
                            lambda: _et(last_day.year, last_day.month, last_day.day, 11, 0))
        _with_flag(monkeypatch, False)
        me_off = MacroEngine(data_engine=mde)
        me_off.compute_hmm_risk_on_probability(spy_df)
        assert me_off._hmm_detector.last_fit_date.normalize() == last_day  # unchanged raw path
        _with_flag(monkeypatch, True)
        me_on = MacroEngine(data_engine=mde)
        result = me_on.compute_hmm_risk_on_probability(spy_df)
        assert me_on._hmm_detector.last_fit_date.normalize() < last_day
        assert result["calibration"]["partial_session_row_dropped"] is True
        assert result["raw_computed_on_dropped_frame"] is True

    @pytest.mark.parametrize("enabled", [True, False])
    def test_early_return_writes_unavailable_sidecar_only_when_flag_on(self, macro_inputs, monkeypatch,
                                                                       enabled):
        mde, _, out_dir = macro_inputs
        _with_flag(monkeypatch, enabled)
        assert MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(None) is None
        if enabled:
            payload = json.loads((out_dir / SIDECAR).read_text())
            assert payload["status"] == "unavailable"
            assert payload["reason"] == "no_spy_history"
            assert payload["risk_on_probability"] is None
            assert payload["written_at_utc"]
        else:
            assert not (out_dir / SIDECAR).exists()

    def test_early_return_persist_false_writes_nothing(self, macro_inputs, monkeypatch):
        mde, _, out_dir = macro_inputs
        _with_flag(monkeypatch, True)
        assert MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(None, persist=False) is None
        assert not (out_dir / SIDECAR).exists()


# ---------------------------------------------------------------------------
# 6. Consumer coherence: DTO, risk gate and sizing multiplier read one value
# ---------------------------------------------------------------------------

def _signal_context(macro: MacroEconomicDTO) -> SignalContext:
    bar = MarketBarDTO(datetime.now(), "TEST", 100.0, 100.0, 100.0, 100.0, 1000)
    fund = FundamentalDataDTO(
        ticker="TEST", pe_ratio=None, pb_ratio=None, dividend_yield=0.0,
        book_value=0.0, eps_trailing=0.0, dividend_growth_rate=0.0,
        payout_ratio=0.0, sector="Unknown", company_name="Unknown",
    )
    return SignalContext(bar=bar, fundamentals=fund, macro=macro)


def _buy() -> OrderIntent:
    return OrderIntent(strategy_id="test", symbol="AAPL", side=OrderSide.BUY, qty=1.0,
                       order_type=OrderType.MARKET)


@pytest.mark.parametrize("state_idx,expect_block,expect_downgrade", [
    (0, False, False),  # bull: full size, no veto
    (1, False, False),  # sideways: ~half size, no veto (raw 1-P(bull) would veto)
    (2, True, True),    # bear: ~0 size, veto, RISK ON downgraded
])
def test_consumers_read_the_same_calibrated_value(state_idx, expect_block, expect_downgrade,
                                                  monkeypatch):
    # Block mode: the sizing multiplier is the raw calibrated value and the gate
    # vetoes. The default size_down floor/pass is in tests/test_bear_regime_size_down.py.
    from settings import settings
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block", raising=False)
    cal = _manual().calibrated_regime(_rows_at([_MEANS_RAW[state_idx]] * 30))
    value = cal["calibrated_risk_on_probability"]
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=2.0, inflation_rate=2.0,
                             hmm_risk_on_probability=value,
                             hmm_regime_state=cal["regime_state_label"])
    assert macro.hmm_risk_on_probability == value
    out = RegimeMultiplierSignal().compute(pd.Series(dtype=float), _signal_context(macro))
    assert out.confidence == value
    gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80)
    res = gate.hmm_regime_check(_buy(), RiskContext(macro=macro))
    assert res.passed is (not expect_block)
    assert f"{1.0 - value:.3f}" in res.reason
    assert (macro.market_regime == "NEUTRAL") is expect_downgrade


def test_ambiguous_none_reaches_consumers_as_unmeasured():
    """None (ambiguous labels): sizing multiplier is NaN (new entries sized 0); the
    gate's hmm_regime check passes on None (existing behavior, disclosed in docs);
    the DTO downgrade does not fire."""
    macro = MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=2.0, inflation_rate=2.0,
                             hmm_risk_on_probability=None)
    out = RegimeMultiplierSignal().compute(pd.Series(dtype=float), _signal_context(macro))
    assert np.isnan(out.confidence)
    assert PreTradeRiskGate().hmm_regime_check(_buy(), RiskContext(macro=macro)).passed
    assert macro.market_regime == "RISK ON"


# ---------------------------------------------------------------------------
# 7. Settings
# ---------------------------------------------------------------------------

class TestSettings:
    def test_defaults_ship_calibration_on(self):
        from settings import Settings
        fields = Settings.model_fields
        assert fields["HMM_REGIME_CALIBRATION_ENABLED"].default is True
        # 1.0 -> 64.0 and the 0.03 transition floor (2026-11-23): the
        # untempered, unfloored filter saturated on 90% of days
        # (docs/regime_model_tuning_guide.md). 64 -> 20 (2026-11-25): the
        # cell paper_rules_family's calibration test selected and V3X was
        # validated at; 64 was never a tested cell.
        assert fields["HMM_CALIBRATION_TEMPERATURE"].default == 20.0
        assert fields["HMM_CALIBRATION_TRANSITION_FLOOR"].default == 0.03
        assert fields["HMM_CALIBRATION_SMOOTHING_SESSIONS"].default == 1
        assert fields["HMM_SIDEWAYS_RISK_WEIGHT"].default == 0.5

    @pytest.mark.parametrize("key,bad", [
        ("HMM_CALIBRATION_TEMPERATURE", 0.5),
        ("HMM_CALIBRATION_TEMPERATURE", float("inf")),
        ("HMM_CALIBRATION_TRANSITION_FLOOR", -0.01),
        ("HMM_CALIBRATION_TRANSITION_FLOOR", 0.51),
        ("HMM_CALIBRATION_TRANSITION_FLOOR", float("nan")),
        ("HMM_CALIBRATION_SMOOTHING_SESSIONS", 0),
        ("HMM_CALIBRATION_SMOOTHING_SESSIONS", 21),
        ("HMM_SIDEWAYS_RISK_WEIGHT", -0.1),
        ("HMM_SIDEWAYS_RISK_WEIGHT", 1.1),
    ])
    def test_validators_reject_out_of_range(self, key, bad):
        from pydantic import ValidationError
        from settings import Settings, settings
        # settings.model_copy(), not Settings.model_construct(): see
        # tests/test_no_bare_settings_model_construct_in_tests.py.
        with pytest.raises(ValidationError):
            Settings.__pydantic_validator__.validate_assignment(settings.model_copy(), key, bad)

    def test_master_flag_is_dangerous_and_gui_writable(self):
        from settings_keysets import DANGEROUS_KEYS
        from shared.env_io import ALLOWED_KEYS
        assert "HMM_REGIME_CALIBRATION_ENABLED" in DANGEROUS_KEYS
        for key in ("HMM_REGIME_CALIBRATION_ENABLED", "HMM_CALIBRATION_TEMPERATURE",
                    "HMM_CALIBRATION_SMOOTHING_SESSIONS", "HMM_SIDEWAYS_RISK_WEIGHT"):
            assert key in ALLOWED_KEYS


# ---------------------------------------------------------------------------
# 6. fit ensemble (HMM_ENSEMBLE_SEEDS x HMM_ENSEMBLE_WINDOW_DAYS, 2026-11-23)
# ---------------------------------------------------------------------------

def _member(seed, p_bull, p_side, p_bear, *, w=0.5, ambiguous=False, window=504, as_of="2026-11-20"):
    risk = min(1.0, max(0.0, w * p_side + p_bear))
    return {"seed": seed, "window_days": window, "excluded_reason": None, "calibration": {
        "p_bull": p_bull, "p_sideways": p_side, "p_bear": p_bear, "sideways_weight": w,
        "calibrated_risk_on_probability": 1.0 - risk, "labels_ambiguous": ambiguous,
        "ambiguity_reason": "single_tier" if ambiguous else None,
        "regime_state_label": max((("bear", p_bear), ("sideways", p_side), ("bull", p_bull)), key=lambda kv: kv[1])[0],
        "temperature": 64.0, "smoothing_sessions": 1, "transition_floor": 0.03, "as_of": as_of,
        "fit_id": f"fit{seed}", "tiers": [[0], [1], [2]], "merged_states": []}}


class TestCombineCalibrated:
    def test_member_without_a_finite_sideways_weight_is_excluded(self):
        bad = _member(2, 0.6, 0.3, 0.1)
        del bad["calibration"]["sideways_weight"]
        nan_w = _member(3, 0.6, 0.3, 0.1, w=float("nan"))
        out = combine_calibrated([_member(1, 0.6, 0.3, 0.1), bad, nan_w], min_members=1)
        assert out["members_used"] == 1
        assert [m["excluded_reason"] for m in out["members"]] == [None, "non_finite_reading", "non_finite_reading"]

    def test_ensemble_id_is_sorted_and_legacy_single_fit_id(self):
        assert ensemble_id([42, 1, 2], [730, 504]) == "s1,2,42|w504,730"
        assert ensemble_id([42], [504]) == "s42|w504"

    def test_majority_rule(self):
        assert [ensemble_min_members(n) for n in (1, 2, 3, 4, 6)] == [1, 1, 2, 2, 3]

    def test_risk_on_is_the_mean_of_members_and_label_is_argmax_of_mean_mass(self):
        ms = [_member(1, 0.7, 0.2, 0.1), _member(2, 0.1, 0.3, 0.6), _member(3, 0.5, 0.3, 0.2)]
        out = combine_calibrated(ms)
        expected = np.mean([m["calibration"]["calibrated_risk_on_probability"] for m in ms])
        assert out["calibrated_risk_on_probability"] == pytest.approx(expected, abs=1e-12)
        assert out["p_bull"] == pytest.approx(1.3 / 3)
        assert out["regime_state_label"] == "bull"  # 0.433 bull vs 0.30 bear vs 0.267 sideways
        assert out["members_used"] == 3 and out["labels_ambiguous"] is False

    def test_ambiguous_and_nan_members_are_excluded_and_rest_renormalized(self):
        good = [_member(1, 0.8, 0.1, 0.1), _member(2, 0.6, 0.2, 0.2)]
        nan = _member(3, float("nan"), 0.1, 0.1)
        amb = _member(4, 0.0, 0.0, 1.0, ambiguous=True)
        out = combine_calibrated(good + [nan, amb])
        assert out["members_used"] == 2
        assert out["calibrated_risk_on_probability"] == pytest.approx(
            np.mean([m["calibration"]["calibrated_risk_on_probability"] for m in good]))
        reasons = {m["seed"]: m["excluded_reason"] for m in out["members"]}
        assert reasons == {1: None, 2: None, 3: "non_finite_reading", 4: "labels_ambiguous"}

    def test_below_majority_is_no_reading_fail_closed(self):
        ms = [_member(1, 0.8, 0.1, 0.1)] + [
            {"seed": s, "window_days": 730, "calibration": None, "excluded_reason": "insufficient_history"}
            for s in (2, 3)]
        out = combine_calibrated(ms)
        assert out["calibrated_risk_on_probability"] is None and out["regime_state_label"] is None
        assert out["labels_ambiguous"] is True
        assert out["ambiguity_reason"] == "ensemble_too_few_members"
        assert out["reason"].startswith("ensemble_too_few_members: 1 of 3")

    def test_shared_member_ambiguity_reason_becomes_the_ensembles(self):
        out = combine_calibrated([_member(s, 0.3, 0.3, 0.4, ambiguous=True) for s in (1, 2)])
        assert out["ambiguity_reason"] == "single_tier"

    def test_empty_ensemble_is_no_reading(self):
        out = combine_calibrated([])
        assert out["calibrated_risk_on_probability"] is None and out["members_total"] == 0

    def test_single_member_equals_its_calibrated_regime(self):
        rng = np.random.RandomState(4)
        n = 300
        X = pd.DataFrame(rng.normal(size=(n, len(FEATURE_COLUMNS))), columns=FEATURE_COLUMNS,
                         index=pd.bdate_range("2021-01-01", periods=n))
        det = HMMRegimeDetector(random_state=42)
        det.fit(X)
        cal = det.calibrated_regime(X, temperature=64.0, smoothing_sessions=1, sideways_weight=0.5,
                                    transition_floor=0.03)
        out = combine_calibrated([{"seed": 42, "window_days": 504, "calibration": cal, "excluded_reason": None}])
        if cal["labels_ambiguous"]:
            assert out["calibrated_risk_on_probability"] is None
        else:
            for k in ("p_bull", "p_sideways", "p_bear", "risk_score"):
                assert out[k] == pytest.approx(cal[k], abs=1e-12)
            assert out["calibrated_risk_on_probability"] == pytest.approx(
                cal["calibrated_risk_on_probability"], abs=1e-12)
            assert out["regime_state_label"] == cal["regime_state_label"]


def _ensemble(monkeypatch, seeds, windows):
    monkeypatch.setattr(settings, "HMM_ENSEMBLE_SEEDS", list(seeds))
    monkeypatch.setattr(settings, "HMM_ENSEMBLE_WINDOW_DAYS", list(windows))


class TestEnsembleWiring:
    def test_one_detector_per_member_rebuilt_on_settings_change(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        _with_flag(monkeypatch, True)
        _ensemble(monkeypatch, [42, 1], [300, 400])
        eng = MacroEngine(data_engine=mde)
        eng.compute_hmm_risk_on_probability(spy_df, persist=True)
        assert set(eng._hmm_members) == {(42, 300), (42, 400), (1, 300), (1, 400)}
        kept = eng._hmm_members[(42, 300)]
        assert kept.random_state == 42 and eng._hmm_members[(1, 400)].random_state == 1
        _ensemble(monkeypatch, [42, 7], [300])
        eng.compute_hmm_risk_on_probability(spy_df, persist=True)
        assert set(eng._hmm_members) == {(42, 300), (7, 300)}
        assert eng._hmm_members[(42, 300)] is kept  # unchanged members stay warm

    def test_calibration_records_ensemble_and_members(self, macro_inputs, monkeypatch):
        mde, spy_df, out_dir = macro_inputs
        _with_flag(monkeypatch, True, temperature=64.0, floor=0.03)
        _ensemble(monkeypatch, [42, 1, 2], [300, 400])
        result = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df)
        cal = result["calibration"]
        assert cal["ensemble_id"] == "s1,2,42|w300,400"
        assert cal["members_total"] == 6 and len(cal["members"]) == 6
        assert cal["min_members"] == 3
        assert result["risk_on_probability"] == cal["calibrated_risk_on_probability"]
        payload = json.loads((out_dir / SIDECAR).read_text())
        assert payload["calibration"]["ensemble_id"] == "s1,2,42|w300,400"
        assert len(payload["calibration"]["members"]) == 6

    def test_each_member_fits_only_its_window(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        _with_flag(monkeypatch, True)
        _ensemble(monkeypatch, [42], [300, 600])
        seen = []
        original = HMMRegimeDetector.fit

        def spy_fit(self, features):
            seen.append((self.random_state, features.index[0], features.index[-1]))
            return original(self, features)

        monkeypatch.setattr(HMMRegimeDetector, "fit", spy_fit)
        MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)
        last = pd.Timestamp(spy_df.index[-1])
        # seen[0] is the raw fit on the full frame; then one fit per member window.
        member_starts = sorted(start for _, start, _ in seen[1:])
        assert len(member_starts) == 2
        assert member_starts[1] >= last - pd.Timedelta(days=300)
        assert last - pd.Timedelta(days=600) <= member_starts[0] < last - pd.Timedelta(days=300)

    def test_uncovered_window_is_excluded_never_fit_on_less_data(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs  # ~700 calendar days of history, store disabled
        _with_flag(monkeypatch, True)
        _ensemble(monkeypatch, [42, 1], [300, 2000])
        cal = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)["calibration"]
        long = [m for m in cal["members"] if m["window_days"] == 2000]
        assert len(long) == 2 and all(m["excluded_reason"] == "insufficient_history" for m in long)
        # A reading from part of the ensemble is flagged as such.
        assert cal["ensemble_complete"] is False

    def test_spy_top_up_failure_keeps_the_callers_frame(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", True)
        import data.historical_store as hs

        def boom(*a, **k):
            raise RuntimeError("store down")

        monkeypatch.setattr(hs.HistoricalStore, "get_bars", boom)
        eng = MacroEngine(data_engine=mde)
        out = eng._ensemble_spy_history(spy_df, 2000, persist=False)
        assert out is spy_df

    def test_spy_top_up_extends_history_and_keeps_callers_bars(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", True)
        import data.historical_store as hs
        import data.market_data as md

        longer_idx = pd.bdate_range(end=spy_df.index[-1], periods=len(spy_df) + 300)
        longer = pd.DataFrame({"Close": np.linspace(100, 200, len(longer_idx))}, index=longer_idx)
        monkeypatch.setattr(hs.HistoricalStore, "get_bars", lambda self, *a, **k: longer)
        monkeypatch.setattr(md, "get_provider", lambda: None)
        out = MacroEngine(data_engine=mde)._ensemble_spy_history(spy_df, 1000, persist=False)
        assert out.index[0] == longer_idx[0]
        pd.testing.assert_frame_equal(out.loc[spy_df.index[0]:], spy_df, check_freq=False)

    def test_single_member_ensemble_equals_a_detector_fit_on_the_same_slice(self, macro_inputs, monkeypatch):
        mde, spy_df, _ = macro_inputs
        _with_flag(monkeypatch, True, temperature=64.0, floor=0.03)
        _ensemble(monkeypatch, [42], [400])
        cal = MacroEngine(data_engine=mde).compute_hmm_risk_on_probability(spy_df, persist=False)["calibration"]
        last = pd.Timestamp(spy_df.index[-1])
        start = last - pd.Timedelta(days=400)
        macro_hist = mde.fetch_macro_history()
        feats = build_feature_matrix(spy_df[spy_df.index >= start], macro_hist.loc[macro_hist.index >= start, "VIXCLS"],
                                     macro_hist.loc[macro_hist.index >= start, "T10Y2Y"])
        feats, _ = drop_partial_session_row(feats, macro_engine._utc_now())
        det = HMMRegimeDetector(n_states=settings.HMM_N_STATES, retrain_freq_days=settings.HMM_RETRAIN_FREQ_DAYS,
                                random_state=42, covariance_type=settings.HMM_COVARIANCE_TYPE,
                                n_iter=settings.HMM_N_ITER, tol=settings.HMM_TOL, n_inits=settings.HMM_N_INITS)
        det.fit(feats)
        ref = det.calibrated_regime(feats, temperature=64.0, smoothing_sessions=settings.HMM_CALIBRATION_SMOOTHING_SESSIONS,
                                    sideways_weight=0.5, transition_floor=0.03)
        assert cal["members"][0]["fit_id"] == ref["fit_id"]
        if ref["labels_ambiguous"]:
            assert cal["calibrated_risk_on_probability"] is None
        else:
            assert cal["calibrated_risk_on_probability"] == pytest.approx(ref["calibrated_risk_on_probability"],
                                                                          abs=1e-12)


class TestEnsembleSettings:
    @pytest.mark.parametrize("field,value", [("HMM_ENSEMBLE_SEEDS", []), ("HMM_ENSEMBLE_SEEDS", [1, 1]),
                                             ("HMM_ENSEMBLE_SEEDS", [-1]), ("HMM_ENSEMBLE_WINDOW_DAYS", [150]),
                                             ("HMM_ENSEMBLE_WINDOW_DAYS", [504, 504])])
    def test_invalid_ensemble_is_refused(self, field, value):
        from pydantic import ValidationError

        from settings import Settings, settings
        with pytest.raises(ValidationError):
            Settings.__pydantic_validator__.validate_assignment(settings.model_copy(), field, value)

    def test_shipped_default_is_three_seeds_by_two_windows(self):
        from settings import Settings
        f = Settings.model_fields
        assert f["HMM_ENSEMBLE_SEEDS"].default_factory() == [42, 1, 2]
        assert f["HMM_ENSEMBLE_WINDOW_DAYS"].default_factory() == [504, 730]
