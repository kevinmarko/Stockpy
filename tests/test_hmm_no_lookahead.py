"""
InvestYo Quant Platform - HMM Regime Detector No-Lookahead Tests
====================================================================
Verifies regime/hmm_regime.py's two distinct no-lookahead guarantees:

1. The retrain_freq_days gate: refitting one day later (well within the
   default 7-day window) must be a no-op, so a prediction at date D made
   before vs. after that no-op refit is identical -- adding one more day of
   data must never retroactively perturb a fit that hasn't actually refit.
2. The features predict_proba() is given for a date use no data after it.
   predict_proba() itself returns one reading for the last row it receives, so
   it cannot see rows it is not given; a lookahead would have to come from
   build_feature_matrix(). So the raw inputs after a cutoff are changed and the
   features up to it must stay bit-identical. (The point-in-time caller has its
   own test in tests/test_pit_hmm_regime.py.)
"""

import math

import numpy as np
import pandas as pd
import pytest

from regime.hmm_regime import HMMRegimeDetector, build_feature_matrix


def _synthetic_features(n: int = 200, seed: int = 5) -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    dates = pd.bdate_range(end=pd.Timestamp("2024-01-01"), periods=n)
    return pd.DataFrame({
        "spy_return": rng.normal(0.0003, 0.01, n),
        "realized_vol_20d": np.abs(rng.normal(0.15, 0.05, n)),
        "vix_level": np.abs(rng.normal(15.0, 4.0, n)),
        "yield_curve_spread": rng.normal(0.5, 0.3, n),
    }, index=dates)


def _dicts_close(a: dict, b: dict) -> bool:
    if a.keys() != b.keys():
        return False
    for k in a:
        if isinstance(a[k], float) and isinstance(b[k], float):
            if not math.isclose(a[k], b[k], rel_tol=1e-9, abs_tol=1e-12):
                return False
        else:
            if a[k] != b[k]:
                return False
    return True


# =============================================================================
# 1. Retrain-gate no-op: refitting 1 day later (< default 7-day window)
#    must not change the model, so the prediction at D is identical.
# =============================================================================
def test_retrain_gate_noop_keeps_prediction_at_d_identical():
    features = _synthetic_features(n=200)
    D_idx = 150
    D = features.index[D_idx]
    D_plus_1 = features.index[D_idx + 1]

    detector = HMMRegimeDetector(n_states=3, retrain_freq_days=7, random_state=1)

    detector.fit(features.loc[:D])
    probs_before = detector.predict_proba(features.loc[:D])
    fit_date_before = detector.last_fit_date

    # "Refit" on data through D+1 -- only 1 calendar day later, well within
    # the 7-day retrain_freq_days gate -- must be a no-op (model unchanged).
    detector.fit(features.loc[:D_plus_1])
    fit_date_after = detector.last_fit_date
    assert fit_date_after == fit_date_before, (
        "retrain_freq_days gate did not hold -- the model was refit on 1 day "
        "of extra data despite being within the 7-day window."
    )

    probs_after = detector.predict_proba(features.loc[:D])
    assert _dicts_close(probs_before, probs_after), (
        f"Prediction at D changed after a no-op refit: {probs_before} != {probs_after}"
    )


def test_retrain_gate_actually_refits_after_window_elapses():
    """Sanity check on the gate itself: once retrain_freq_days has elapsed,
    fit() DOES perform a real refit (last_fit_date advances)."""
    features = _synthetic_features(n=200)
    detector = HMMRegimeDetector(n_states=3, retrain_freq_days=7, random_state=1)

    detector.fit(features.iloc[:100])
    first_fit_date = detector.last_fit_date

    detector.fit(features.iloc[:120])  # 20 calendar-ish days later -- past the gate
    second_fit_date = detector.last_fit_date

    assert second_fit_date > first_fit_date


# =============================================================================
# 2. The features for a date must not move when later raw data changes.
# =============================================================================
def _raw_inputs(n: int = 420, seed: int = 5):
    """SPY closes, VIX, yield curve and credit spread, as build_feature_matrix takes them."""
    rng = np.random.RandomState(seed)
    dates = pd.bdate_range(end=pd.Timestamp("2024-01-01"), periods=n)
    spy = pd.DataFrame({"Close": 400.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, n)))}, index=dates)
    vix = pd.Series(np.abs(rng.normal(15.0, 4.0, n)), index=dates)
    curve = pd.Series(rng.normal(0.5, 0.3, n), index=dates)
    credit = pd.Series(np.abs(rng.normal(2.0, 0.3, n)), index=dates)
    return spy, vix, curve, credit


@pytest.mark.parametrize("standardize", [False, True], ids=["raw", "standardized"])
def test_features_up_to_cutoff_ignore_later_data(standardize):
    n, cut = 420, 350
    inputs = _raw_inputs(n)
    later = []
    for series in inputs:
        changed = series.copy()
        ramp = np.linspace(1.3, 4.0, n - cut - 1)
        changed.iloc[cut + 1:] = changed.iloc[cut + 1:].mul(ramp, axis=0)
        later.append(changed)

    def features(spy, vix, curve, credit):
        return build_feature_matrix(
            spy, vix, curve, credit_spread_series=credit,
            include_vol_term_spread=True, standardize_features=standardize,
        )

    before, after = features(*inputs), features(*later)
    day = inputs[0].index[cut]
    assert len(before.loc[:day]) > 250
    assert not before.iloc[-60:].equals(after.iloc[-60:])  # the change does reach later rows
    pd.testing.assert_frame_equal(before.loc[:day], after.loc[:day], check_exact=True)


def test_predict_proba_raises_without_fit():
    detector = HMMRegimeDetector(n_states=3)
    features = _synthetic_features(n=50)
    with pytest.raises(RuntimeError):
        detector.predict_proba(features)


def test_fit_raises_on_nan_features():
    detector = HMMRegimeDetector(n_states=3)
    features = _synthetic_features(n=50)
    features.iloc[10, 0] = float("nan")
    with pytest.raises(ValueError):
        detector.fit(features)


def test_fit_raises_on_empty_features():
    detector = HMMRegimeDetector(n_states=3)
    with pytest.raises(ValueError):
        detector.fit(pd.DataFrame())


@pytest.mark.parametrize("cov_type", ["diag", "full", "spherical", "tied"])
def test_covariance_shapes(cov_type):
    detector = HMMRegimeDetector(n_states=3, covariance_type=cov_type, random_state=42)
    features = _synthetic_features(n=60)
    detector.fit(features)
    probs = detector.predict_proba(features)
    
    assert "dominant_state" in probs
    total_prob = sum(v for k, v in probs.items() if k.startswith("p_state_"))
    assert math.isclose(total_prob, 1.0, rel_tol=1e-5), f"Probabilities do not sum to 1.0 for {cov_type}"
    prob_vals = [v for k, v in probs.items() if k.startswith("p_state_")]
    assert not any(np.isnan(v) for v in prob_vals), f"NaN probabilities found for {cov_type}"


def test_no_nans_and_normalized_probabilities():
    features = _synthetic_features(n=100)
    detector = HMMRegimeDetector(n_states=3, random_state=42)
    detector.fit(features)
    
    for i in range(50, 100):
        subset = features.iloc[:i]
        probs = detector.predict_proba(subset)
        prob_vals = [v for k, v in probs.items() if k.startswith("p_state_")]
        
        assert not any(np.isnan(v) for v in prob_vals), f"NaNs found in probabilities at row {i}: {probs}"
        assert math.isclose(sum(prob_vals), 1.0, rel_tol=1e-5), f"Probabilities do not sum to 1.0 at row {i}: {probs}"

