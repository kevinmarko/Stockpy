"""
InvestYo Quant Platform - Gaussian HMM Regime Detector
=========================================================
Reference: Hamilton, J.D. (1989), "A New Approach to the Economic Analysis of
Nonstationary Time Series and the Business Cycle," Econometrica 57(2):357-384.

Provides a statistical "second opinion" to the rules-based regime
classification in macro_engine.py / MacroEconomicDTO.market_regime. The
rules-based classifier remains primary; this module's output
(hmm_risk_on_probability) is used only to downgrade/confirm, never to
independently override (see macro_engine.py's wiring).

FORWARD (FILTERING) PROBABILITIES, NOT VITERBI / SMOOTHING
-------------------------------------------------------------
hmmlearn's Viterbi decoding (the default `model.predict()`) and its smoothed
posterior (`model.predict_proba()` applied to an interior row of a long
sequence) both use the FULL sequence -- including rows after the row being
labeled -- via the backward pass / global path optimization. That is
in-sample and leaks future information into "today's" regime call.

This module instead uses hmmlearn's `predict_proba()` but takes ONLY THE LAST
ROW of whatever sequence is passed in. This is mathematically equivalent to
pure forward filtering: the standard forward-backward identity is
    gamma_t = alpha_t * beta_t / P(O)
and the backward recursion is seeded with beta_T = 1 (a vector of ones) at
the final time step T of any given sequence -- there is no "after" within a
sequence that ends at T. Therefore gamma_T = alpha_T / P(O), i.e. the
smoothed posterior at the LAST row of a sequence is identical to the pure
forward-filtered probability at that row, for ANY sequence length. The
no-lookahead guarantee comes from never returning (or letting a caller index
into) any row other than the last one -- callers MUST slice their feature
frame to end exactly at the date they want a probability for.

REFIT CADENCE (EXPANDING WINDOW)
-----------------------------------
fit() refits the HMM only if more than `retrain_freq_days` have elapsed
since the last actual fit (or if never fit before). Each actual fit uses
ALL rows of whatever DataFrame is passed (an expanding window is the
caller's responsibility -- pass progressively more history on each call).
Between refits, repeated fit() calls with slightly more data are no-ops:
this is what test_hmm_no_lookahead.py exercises to prove that adding one
more day of data does not retroactively change a recent fit's
distributional fingerprint within the same retrain cycle.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from hmmlearn.hmm import GaussianHMM

logger = logging.getLogger(__name__)

FEATURE_COLUMNS = ["spy_return", "realized_vol_20d", "vix_level", "yield_curve_spread"]
DEFAULT_STATE_LABELS_3 = ["bull", "sideways", "bear"]

# Calibrated-measure tiering (identify_states_by_mean_risk / mean_risk_tiering).
# Two fitted states are the SAME risk tier when their raw mean 20d realized vol
# differs by less than this RELATIVE amount |a-b|/max(a,b) AND their mean VIX
# differs by less than MEAN_RISK_TIE_VIX_POINTS. Both are set a priori, not
# fitted to any outcome: 10% of a 20d vol level (e.g. 0.104 vs 0.114) is well
# inside the day-to-day noise of a 20-session window, and 1.5 VIX points is
# about one ordinary daily VIX move. States closer than that are one regime the
# EM split in two (e.g. 2026-11-18 live fit: vol 0.104064 vs 0.104069, VIX
# 16.29 vs 16.04), so ordering them against each other would be noise.
MEAN_RISK_TIE_VOL_REL = 0.10
MEAN_RISK_TIE_VIX_POINTS = 1.5


def credit_input_id(credit_spread_feature: bool, credit_spread_series: Any) -> str:
    """The HMM's credit input as one id: the FRED series (``settings.
    HMM_CREDIT_SPREAD_SERIES``), or ``"none"`` when the credit feature is off.
    Written to the calibration sidecar, recorded as a validated calibration
    cell's ``"C"`` and compared with live by ``execution/validation_owner.py``
    (which re-states this rule inline to stay free of hmmlearn;
    ``tests/test_validation_owner.py`` pins the two together)."""
    return str(credit_spread_series) if credit_spread_feature else "none"


def ensemble_id(seeds: Any, window_days: Any) -> str:
    """The HMM fit ensemble as one id, e.g. ``"s1,2,42|w504,730"`` (sorted, so
    the order the operator typed does not matter). ``[42]`` x ``[504]`` is
    ``"s42|w504"``, the single fit that ran before the ensemble existed.
    Written to the calibration sidecar, recorded as a validated calibration
    cell's ``"E"`` and compared with live by ``execution/validation_owner.py``
    (which re-states this rule inline to stay free of hmmlearn;
    ``tests/test_validation_owner.py`` pins the two together)."""
    s = ",".join(str(int(x)) for x in sorted(int(v) for v in seeds))
    w = ",".join(str(int(x)) for x in sorted(int(v) for v in window_days))
    return f"s{s}|w{w}"


def ensemble_min_members(n_members: int) -> int:
    """Usable members needed for an ensemble reading: a majority, ceil(n/2)."""
    return max(1, math.ceil(int(n_members) / 2))


def combine_calibrated(members: List[Dict[str, Any]], min_members: Optional[int] = None) -> Dict[str, Any]:
    """Average several fits' ``calibrated_regime`` readings into one.

    ``members``: one dict per fit, ``{"seed", "window_days", "calibration":
    <calibrated_regime dict or None>, "excluded_reason": <str or None>}``.

    A member is usable only when its calibrated risk-on and its three label
    probabilities are finite and its labels are not ambiguous; every other
    member is excluded with a reason and the rest are renormalized (graduated
    degrade). With fewer than ``min_members`` usable members (default: a
    majority) every calibrated value is None and ``reason`` says why (fail
    closed: never a reading carried by one or two fits).

    P(bull), P(sideways) and P(bear) are averaged over the usable members;
    risk_score = clip(sideways_weight * P(sideways) + P(bear), 0, 1), which is
    linear in the probabilities, so the ensemble risk-on equals the mean of the
    members' risk-on. The label is the label with the most averaged mass (an
    exact tie goes to the riskier label, as in ``calibrated_regime``).
    """
    n = len(members)
    need = ensemble_min_members(n) if min_members is None else int(min_members)
    used: List[Dict[str, Any]] = []
    fitted: List[Dict[str, Any]] = []
    summary: List[Dict[str, Any]] = []
    for m in members:
        cal = m.get("calibration")
        reason = m.get("excluded_reason")
        ok = False
        if reason is None:
            if not isinstance(cal, dict):
                reason = "no_calibration"
            elif cal.get("labels_ambiguous"):
                reason = "labels_ambiguous"
            else:
                vals = [cal.get(k) for k in ("calibrated_risk_on_probability", "p_bull", "p_sideways",
                                             "p_bear", "sideways_weight")]
                if all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in vals):
                    ok = True
                else:
                    reason = "non_finite_reading"
        summary.append({
            "seed": m.get("seed"),
            "window_days": m.get("window_days"),
            "fit_id": cal.get("fit_id") if isinstance(cal, dict) else None,
            "as_of": cal.get("as_of") if isinstance(cal, dict) else None,
            "risk_on": float(cal["calibrated_risk_on_probability"]) if ok else None,
            "label": cal.get("regime_state_label") if ok else None,
            "excluded_reason": None if ok else reason,
        })
        if isinstance(cal, dict):
            summary[-1]["ambiguity_reason"] = cal.get("ambiguity_reason")
            fitted.append(cal)
        if ok:
            used.append(cal)

    out: Dict[str, Any] = {
        "members_total": n,
        "members_used": len(used),
        "min_members": need,
        "members": summary,
        "as_of": None,
        "labels_ambiguous": False,
        "ambiguity_reason": None,
        "p_bull": None,
        "p_sideways": None,
        "p_bear": None,
        "risk_score": None,
        "calibrated_risk_on_probability": None,
        "calibrated_bear_probability": None,
        "regime_state_label": None,
    }
    # The state description (tiers, merged states, labels) of one reference
    # fit, the first usable member (else the first fitted one), for display;
    # the ensemble itself has no single state space.
    ref = used[0] if used else (fitted[0] if fitted else None)
    if ref is not None:
        for key in ("tiers", "merged_states", "state_labels", "tie_tolerances", "sessions_used"):
            if key in ref:
                out[key] = ref[key]
    if n == 0 or len(used) < need:
        out["reason"] = f"ensemble_too_few_members: {len(used)} of {n} usable, {need} needed"
        # An ensemble with no usable reading is reported exactly as an
        # ambiguous single fit is: no calibrated value (fail closed). When
        # every fitted member was refused for the same reason, that reason is
        # the ensemble's.
        out["labels_ambiguous"] = True
        reasons = {c.get("ambiguity_reason") for c in fitted if c.get("labels_ambiguous")}
        only = next(iter(reasons)) if len(reasons) == 1 else None
        out["ambiguity_reason"] = only if isinstance(only, str) and only else "ensemble_too_few_members"
        return out

    first = used[0]
    for key in ("temperature", "transition_floor", "smoothing_sessions", "sideways_weight"):
        out[key] = first.get(key)
    w = float(first["sideways_weight"])  # finite: checked when the member was admitted
    p_bull = float(np.mean([float(c["p_bull"]) for c in used]))
    p_sideways = float(np.mean([float(c["p_sideways"]) for c in used]))
    p_bear = float(np.mean([float(c["p_bear"]) for c in used]))
    raw_score = w * p_sideways + p_bear
    if not math.isfinite(raw_score):  # unreachable after the member checks; never clip a NaN
        out["reason"] = "ensemble_non_finite_score"
        out["labels_ambiguous"] = True
        out["ambiguity_reason"] = "ensemble_non_finite_score"
        return out
    risk_score = float(np.clip(raw_score, 0.0, 1.0))
    label_mass = [("bear", p_bear), ("sideways", p_sideways), ("bull", p_bull)]
    out.update({
        "as_of": max(str(c.get("as_of")) for c in used),
        "p_bull": p_bull,
        "p_sideways": p_sideways,
        "p_bear": p_bear,
        "risk_score": risk_score,
        "calibrated_risk_on_probability": float(1.0 - risk_score),
        "calibrated_bear_probability": p_bear,
        "regime_state_label": max(label_mass, key=lambda kv: kv[1])[0],
    })
    return out


def build_feature_matrix(
    spy_price_df: pd.DataFrame,
    vix_series: pd.Series,
    yield_curve_series: pd.Series,
    credit_spread_series: Optional[pd.Series] = None,
    inflation_expectation_series: Optional[pd.Series] = None,
    include_vol_term_spread: bool = False,
    standardize_features: bool = False,
    feature_columns: Optional[List[str]] = None,
) -> pd.DataFrame:
    """Builds the feature matrix consumed by HMMRegimeDetector.

    Parameters
    ----------
    spy_price_df : pd.DataFrame
        Must contain a 'Close' column, indexed by date.
    vix_series : pd.Series
        Daily VIX level, indexed by date (e.g. DataEngine.fetch_macro_history()['VIXCLS']).
    yield_curve_series : pd.Series
        Daily 10Y-2Y yield curve spread, indexed by date.
    credit_spread_series : Optional[pd.Series]
        Optional daily credit spread: the series ``settings.HMM_CREDIT_SPREAD_SERIES``
        names (Moody's Baa-10y ``BAA10Y`` by default, or ICE HY OAS
        ``BAMLH0A0HYM2``). Its level ranks the risk tiers within the one series.
    include_vol_term_spread : bool
        If True, computes and includes the 20D minus 60D realized volatility spread.
    feature_columns : Optional[List[str]]
        Optional explicit subset of columns to retain in the returned DataFrame.

    Returns
    -------
    pd.DataFrame
        Columns: spy_return, realized_vol_20d, vix_level, yield_curve_spread,
        and optionally credit_spread, vol_term_spread.
        Rows with any NaN are dropped -- never fabricated.

    Notes
    -----
    Each row's features are CONTEMPORANEOUS (use data up to and including
    that row's own date), not next-day-predictive -- this differs from
    processing_engine.py's momentum features (which use .shift(1) because
    they predict a LATER bar's return). Here, the regime classifier is
    inferring "what state are we in AS OF today's close", which legitimately
    uses today's own close -- exactly how the existing rules-based
    macro_engine.py already classifies "today's" regime from "today's"
    snapshot. The no-lookahead property this module guarantees is temporal
    (never use data dated after the row being classified), not
    "same-day-exclusive".
    """
    def _normalize_index(obj):
        """Strips time-of-day and timezone so series from different sources
        (yfinance is often tz-aware with intraday timestamps; FRED is naive,
        midnight) align on calendar date rather than silently producing an
        all-NaN outer join."""
        idx = pd.DatetimeIndex(obj.index)
        if idx.tz is not None:
            idx = idx.tz_localize(None)
        obj = obj.copy()
        obj.index = idx.normalize()
        return obj

    close = _normalize_index(spy_price_df)["Close"]
    vix_series = _normalize_index(vix_series)
    yield_curve_series = _normalize_index(yield_curve_series)

    spy_return = close.pct_change()
    realized_vol_20d = spy_return.rolling(window=20).std() * math.sqrt(252)

    data_dict: Dict[str, Any] = {
        "spy_return": spy_return,
        "realized_vol_20d": realized_vol_20d,
        "vix_level": vix_series,
        "yield_curve_spread": yield_curve_series,
    }

    if credit_spread_series is not None:
        data_dict["credit_spread"] = _normalize_index(credit_spread_series)

    if inflation_expectation_series is not None:
        data_dict["inflation_expectation"] = _normalize_index(inflation_expectation_series)

    if include_vol_term_spread:
        realized_vol_60d = spy_return.rolling(window=60).std() * math.sqrt(252)
        data_dict["vol_term_spread"] = realized_vol_20d - realized_vol_60d

    features = pd.DataFrame(data_dict)

    if feature_columns is not None:
        valid_cols = [c for c in feature_columns if c in features.columns]
        if valid_cols:
            features = features[valid_cols]

    if standardize_features:
        roll_mean = features.rolling(window=252, min_periods=20).mean()
        roll_std = features.rolling(window=252, min_periods=20).std()
        features = (features - roll_mean) / roll_std

    features = features.dropna(how="any")
    return features


class HMMRegimeDetector:
    """Gaussian HMM regime detector (Hamilton 1989 regime-switching).

    Parameters
    ----------
    n_states : int
        Number of hidden states (default 3: bull / sideways / bear).
    retrain_freq_days : int
        Minimum number of days that must elapse between actual refits.
        fit() calls within this window of the last real fit are no-ops.
    random_state : int
        Seed for hmmlearn's EM initialization, for deterministic tests.
    covariance_type : str
        Covariance structure: 'diag' (default), 'full', 'spherical', 'tied'.
    n_iter : int
        Maximum EM iterations for Gaussian HMM fitting (default 150).
    tol : float
        Convergence threshold for Gaussian HMM EM fitting (default 1e-4).
    """

    def __init__(
        self,
        n_states: int = 3,
        retrain_freq_days: int = 7,
        random_state: int = 42,
        covariance_type: str = "diag",
        n_iter: int = 150,
        tol: float = 1e-4,
        n_inits: int = 1,
        min_covar: float = 1e-3,
    ):
        if n_states < 2:
            raise ValueError("n_states must be >= 2")
        self.n_states = n_states
        self.retrain_freq_days = retrain_freq_days
        self.random_state = random_state
        self.covariance_type = str(covariance_type or "diag").lower().strip()
        if self.covariance_type not in {"diag", "full", "spherical", "tied"}:
            self.covariance_type = "diag"
        self.n_iter = max(10, int(n_iter))
        self.tol = max(1e-8, float(tol))
        self.n_inits = max(1, int(n_inits))
        self.min_covar = float(min_covar)

        self.model: Optional[GaussianHMM] = None
        self.last_fit_date: Optional[pd.Timestamp] = None
        self.feature_means_: Optional[np.ndarray] = None
        self.feature_stds_: Optional[np.ndarray] = None
        self.feature_names_: Optional[List[str]] = None
        self.state_labels: Dict[int, str] = {}

    def fit(self, features_df: pd.DataFrame) -> None:
        """Fits (or refits, subject to retrain_freq_days gating) on all rows
        of features_df. Callers control the expanding window by passing
        progressively more history on each call.

        Raises
        ------
        ValueError
            If features_df is empty or contains NaNs (never silently
            dropped here -- the caller's build_feature_matrix() is
            responsible for that).
        """
        if features_df is None or features_df.empty:
            raise ValueError("HMMRegimeDetector.fit: features_df is empty.")
        if features_df.isna().any().any():
            raise ValueError("HMMRegimeDetector.fit: features_df contains NaN values.")

        last_date = pd.Timestamp(features_df.index[-1])

        # A change in the feature columns (e.g. an HMM_*_FEATURE_ENABLED flag
        # flipped in the runtime-flags store while the daemon keeps this
        # detector warm) forces a refit: the old fit's means/stds/model have
        # a different width and cannot score the new matrix.
        columns_unchanged = list(features_df.columns) == (self.feature_names_ or [])
        if self.model is not None and self.last_fit_date is not None and columns_unchanged:
            days_since_last_fit = (last_date - self.last_fit_date).days
            if days_since_last_fit < self.retrain_freq_days:
                logger.debug(
                    "HMMRegimeDetector.fit: skipping refit (%d days since last fit, "
                    "< retrain_freq_days=%d).", days_since_last_fit, self.retrain_freq_days,
                )
                return

        self.feature_names_ = list(features_df.columns)
        X = features_df.to_numpy(dtype=float)
        self.feature_means_ = X.mean(axis=0)
        self.feature_stds_ = X.std(axis=0)
        # Degenerate-std guard (repo convention, docs/CLAUDE.md): a near-constant
        # (not necessarily bit-identical) feature column produces a std that is
        # near-zero but not exactly 0.0 due to floating-point noise; an exact
        # `== 0.0` check lets that near-zero value through and explodes the
        # scaled feature. Guard with `< 1e-12`, matching every other ratio-over-
        # std computation in this codebase.
        self.feature_stds_[self.feature_stds_ < 1e-12] = 1.0
        X_scaled = (X - self.feature_means_) / self.feature_stds_

        best_score = -float("inf")
        best_model = None

        for init_idx in range(self.n_inits):
            seed = self.random_state + init_idx if self.random_state is not None else None
            model = GaussianHMM(
                n_components=self.n_states,
                covariance_type=self.covariance_type,
                n_iter=self.n_iter,
                tol=self.tol,
                random_state=seed,
                min_covar=self.min_covar,
            )
            if self.model is not None and init_idx == 0:
                # Warm start the EM algorithm using the previous fit
                model.init_params = ""
                model.startprob_ = self.model.startprob_.copy()
                model.transmat_ = self.model.transmat_.copy()
                model.means_ = self.model.means_.copy()
                # hmmlearn's covars_ getter expands to full matrices, but the setter 
                # expects the compact shape. Use _covars_ directly to bypass.
                model.covars_ = self.model._covars_.copy()
                
            try:
                model.fit(X_scaled)
                score = model.score(X_scaled)
                if score > best_score:
                    best_score = score
                    best_model = model
            except Exception as e:
                logger.debug("HMM fit failed for seed %s: %s", seed, e)

        if best_model is None:
            # Fallback if all fail
            model = GaussianHMM(
                n_components=self.n_states,
                covariance_type=self.covariance_type,
                n_iter=self.n_iter,
                tol=self.tol,
                random_state=self.random_state,
                min_covar=self.min_covar,
            )
            model.fit(X_scaled)
        else:
            model = best_model

        # Repair zero-sum rows in transmat_ to guarantee valid Markov transitions
        # and prevent downstream hmmlearn _check_sum_1 failures on edge datasets.
        if hasattr(model, "transmat_"):
            model.transmat_ = np.maximum(model.transmat_, 0.0)
            row_sums = model.transmat_.sum(axis=1)
            zero_rows = row_sums < 1e-12
            if np.any(zero_rows):
                model.transmat_[zero_rows] = 1.0 / self.n_states
            # Re-normalize rows to ensure exact sum to 1.0
            model.transmat_ = model.transmat_ / model.transmat_.sum(axis=1, keepdims=True)

        if hasattr(model, "startprob_"):
            model.startprob_ = np.maximum(model.startprob_, 0.0)
            sp_sum = model.startprob_.sum()
            if sp_sum < 1e-12:
                model.startprob_ = np.ones(self.n_states) / self.n_states
            else:
                model.startprob_ = model.startprob_ / sp_sum

        self.model = model
        self.last_fit_date = last_date
        self.identify_states_by_vol()
        logger.info(
            "HMMRegimeDetector.fit: refit on %d rows through %s (cov=%s, iter=%d). State labels: %s",
            len(features_df), last_date.date(), self.covariance_type, self.n_iter, self.state_labels,
        )

    def _tied_covariance_risk_proxy(self) -> "tuple[np.ndarray, bool]":
        """Ranking proxy for `covariance_type == 'tied'`.

        Tied covariance is identical across all states by construction, so
        there is no per-state variance to extract. This ranks states by the
        fitted mean of a directional risk feature instead (higher mean =
        riskier), which is what identify_states_by_vol()'s ascending sort
        already assumes.

        Priority order: realized_vol_20d -> vix_level -> credit_spread
        (all "higher = riskier" by construction) -> spy_return, negated
        ("higher return = safer", so the sign is flipped so higher-proxy
        still means riskier). yield_curve_spread is deliberately excluded:
        unlike the others its risk direction is ambiguous on the raw level
        alone (an inverted curve signals risk; the level by itself does
        not), so it would not be a safe drop-in for this ascending-sort
        contract.

        Because fit() z-scores every column via (X - mean) / std (a
        monotonic, sign-preserving per-column map; std > 0 is enforced by
        the degenerate-std guard in fit()) before fitting the HMM, "higher
        scaled-mean" implies "higher raw-mean" regardless of that rescale.
        If the caller additionally used
        build_feature_matrix(standardize_features=True), the proxy becomes
        relative to trailing history rather than an absolute level -- a
        documented nuance, not a correctness problem for the ascending sort.

        Returns
        -------
        tuple[np.ndarray, bool]
            (per-state proxy values, is_directional). is_directional is
            True when a genuine directional feature was found (the proxy is
            signed and must NOT be floored by min_covar -- see caller);
            False only for the undirected norm-of-means fallback below
            (which is non-negative and safe to floor like every other
            branch).
        """
        means = np.asarray(self.model.means_, dtype=float)
        feature_names = self.feature_names_ or []
        for risk_feature in ("realized_vol_20d", "vix_level", "credit_spread"):
            if risk_feature in feature_names:
                idx = feature_names.index(risk_feature)
                return means[:, idx], True
        if "spy_return" in feature_names:
            idx = feature_names.index("spy_return")
            return -means[:, idx], True
        logger.error(
            "HMMRegimeDetector._tied_covariance_risk_proxy: none of "
            "realized_vol_20d/vix_level/credit_spread/spy_return present in "
            "feature_names_=%s; falling back to undirected mean-vector norm, "
            "which is NOT guaranteed monotonic with risk and may mislabel "
            "states.", feature_names,
        )
        return np.linalg.norm(means, axis=1), False

    def identify_states_by_vol(self) -> Dict[int, str]:
        """Post-fit: sorts hidden states by total fitted variance,
        ascending, and labels them semantically.

        For n_states == 3: ["bull", "sideways", "bear"] (lowest variance ->
        "bull", highest -> "bear"). For n_states == 2: ["bull", "sideways"]
        (matches n_states == 3's naming for the lower state; there is no
        third bucket to be "bear"). For n_states >= 4: lowest-variance state
        is "bull", highest-variance state is "bear", and any states between
        them get generic "state_<rank>" labels (there is no canonical name
        for a 4th+ regime bucket).

        Returns
        -------
        dict[int, str]
            Maps hidden-state index (as used internally by hmmlearn) to its
            semantic label.
        """
        if self.model is None:
            raise RuntimeError("HMMRegimeDetector.identify_states_by_vol: model not fit yet.")

        # Variance calculation depending on covariance structure:
        is_directional = False
        if self.covariance_type == "full":
            # Trace of covariance matrix per state. hmmlearn's public
            # covars_ getter for 'full' already returns the natural
            # (n_states, n_features, n_features) shape (no compact-form
            # expansion happens for 'full', unlike diag/spherical/tied), so
            # this is safe to read directly.
            variances = np.array([float(np.trace(c)) for c in self.model.covars_])
        elif self.covariance_type == "spherical":
            # hmmlearn's public covars_ getter for 'spherical' does NOT
            # reliably return an (n_states, ...) shaped array (empirically
            # verified against hmmlearn==0.3.3: for n_components=3,
            # n_features=4 it returns shape (12, 4, 4), whose flattened
            # length never equals n_states -- silently tripping the
            # len(variances) != self.n_states fallback below on every
            # single spherical fit). Use the compact internal _covars_
            # array instead, matching this file's own warm-start precedent
            # in fit() ("hmmlearn's covars_ getter expands to full
            # matrices, but the setter expects the compact shape. Use
            # _covars_ directly to bypass."). Verified shape: (n_states,
            # n_features), each row a single scalar variance broadcast
            # across all features -- summing is a constant, order-
            # preserving multiple of the true per-state variance.
            variances = np.asarray(self.model._covars_, dtype=float).reshape(self.n_states, -1).sum(axis=1)
        elif self.covariance_type == "tied":
            variances, is_directional = self._tied_covariance_risk_proxy()
        else:  # diag: covars_ shape is (n_states, n_features)
            variances = np.asarray(self.model.covars_, dtype=float).reshape(self.n_states, -1).sum(axis=1)

        # Enforce min_covar regularization / conditioning on extracted
        # variances -- but ONLY for genuine non-negative variance-like
        # quantities. The tied-covariance directional proxy is a signed,
        # near-zero-centered z-scored mean; flooring it to >= min_covar
        # would collapse every below-floor state (roughly half, in a
        # z-scored feature) to an identical value and silently reintroduce
        # index-order-dependent ties -- the exact failure mode this
        # function exists to eliminate.
        if not is_directional:
            variances = np.maximum(variances, self.min_covar)

        if len(variances) != self.n_states:
            logger.error(
                "HMMRegimeDetector.identify_states_by_vol: extracted variance "
                "array length %d != n_states %d (covariance_type=%s); falling "
                "back to arbitrary index-based ordering, which is NOT based on "
                "volatility and will likely mislabel states.",
                len(variances), self.n_states, self.covariance_type,
            )
            variances = np.arange(self.n_states, dtype=float)

        order = np.argsort(variances)  # ascending: lowest variance first

        if self.n_states == 3:
            labels = DEFAULT_STATE_LABELS_3
        elif self.n_states == 2:
            labels = DEFAULT_STATE_LABELS_3[:2]  # ["bull", "sideways"]
        else:  # n_states >= 4: lowest -> "bull", highest -> "bear", rest generic
            labels = (
                ["bull"]
                + [f"state_{i}" for i in range(1, self.n_states - 1)]
                + ["bear"]
            )

        state_labels: Dict[int, str] = {}
        for rank, state_idx in enumerate(order):
            state_labels[int(state_idx)] = labels[rank]
        self.state_labels = state_labels
        return state_labels

    def predict_proba(self, features_df: pd.DataFrame) -> Dict[str, Any]:
        """Returns FORWARD (filtered) state probabilities at the LAST ROW of
        features_df only -- see module docstring for why hmmlearn's
        predict_proba()[-1] equals pure forward filtering.

        Parameters
        ----------
        features_df : pd.DataFrame
            Caller MUST slice this to end exactly at the date a probability
            is wanted for. Rows after that date must never be included.

        Returns
        -------
        dict
            {p_state_0, ..., p_state_{n-1}, dominant_state, risk_on_probability, regime_state_label}.
            risk_on_probability is the probability mass on the state(s)
            labeled "bull" (the lowest-variance state).
        """
        if self.model is None:
            raise RuntimeError("HMMRegimeDetector.predict_proba: model not fit yet. Call fit() first.")
        if features_df is None or features_df.empty:
            raise ValueError("HMMRegimeDetector.predict_proba: features_df is empty.")
        if features_df.isna().any().any():
            raise ValueError("HMMRegimeDetector.predict_proba: features_df contains NaN values.")
        if list(features_df.columns) != (self.feature_names_ or []):
            raise ValueError(
                "HMMRegimeDetector.predict_proba: features_df columns %s differ from the fitted %s; call fit() first."
                % (list(features_df.columns), self.feature_names_)
            )

        X = features_df.to_numpy(dtype=float)
        X_scaled = (X - self.feature_means_) / self.feature_stds_

        posteriors = self.model.predict_proba(X_scaled)  # shape (n_rows, n_states)
        last_probs = posteriors[-1]  # forward-filtered prob at the final row (see docstring)

        result: Dict[str, Any] = {f"p_state_{i}": float(last_probs[i]) for i in range(self.n_states)}
        result["dominant_state"] = int(np.argmax(last_probs))

        if not self.state_labels:
            self.identify_states_by_vol()
        risk_on_prob = sum(
            float(last_probs[state_idx])
            for state_idx, label in self.state_labels.items()
            if label == "bull"
        )
        result["risk_on_probability"] = float(risk_on_prob)
        result["regime_state_label"] = self.state_labels[result["dominant_state"]]
        return result

    # ------------------------------------------------------------------
    # Calibrated regime measure (opt-in: settings.HMM_REGIME_CALIBRATION_ENABLED,
    # wired in macro_engine.py). Nothing above this line calls these
    # methods, so the raw predict_proba() path stays byte-identical.
    # ------------------------------------------------------------------

    def state_means_raw(self) -> Optional[np.ndarray]:
        """Fitted per-state emission means in the feature matrix's own units.

        fit() z-scores every column with ``(X - feature_means_) /
        feature_stds_``, so the model's ``means_`` live in that scaled space;
        this undoes that per-column affine map. Note that when
        ``build_feature_matrix(standardize_features=True)`` was used, "raw"
        means the trailing-z-scored columns that function returned (a level
        relative to trailing history), not an absolute level.

        Returns None when the model or the fit-time scaling is unavailable.
        """
        if self.model is None or self.feature_means_ is None or self.feature_stds_ is None:
            return None
        means_scaled = np.asarray(self.model.means_, dtype=float)
        return means_scaled * self.feature_stds_ + self.feature_means_

    def mean_risk_tiering(self) -> Dict[str, Any]:
        """Groups states into risk tiers by WHERE they sit (fitted means).

        identify_states_by_vol() ranks states by summed emission variance, so
        a calm, tightly-clustered "sideways" state can rank as the riskiest
        and read as fully risk-off. This uses the fitted means of
        ``realized_vol_20d`` and ``vix_level`` in raw units instead ("higher
        mean = riskier", the contract _tied_covariance_risk_proxy() uses).

        1. Near-ties merge: two states whose mean vol differs by less than
           MEAN_RISK_TIE_VOL_REL (relative) AND whose mean VIX differs by less
           than MEAN_RISK_TIE_VIX_POINTS are one tier; merging is transitive
           (union-find).
        2. Tiers are ordered by their mean vol (the simple mean of the member
           states' means). The ordering is ambiguous -- labels None, fail
           closed -- if the tiers' mean VIX does not rise in the same order, or
           two tiers tie on either feature (within 1e-12). Order disagreement
           INSIDE a merged tier is ignored by construction.
        3. Labels: lowest tier "bull", highest "bear", any tier between
           "sideways" (2 tiers: no sideways). One tier (everything merged)
           means the model cannot separate risk at all: ambiguous.

        Returns a dict: ``labels`` (state -> label, or None), ``tiers`` (list,
        low to high risk, of {"label", "states", "mean_vol", "mean_vix"}; None
        when not computable), ``merged_states`` (member lists of every tier
        with more than one state) and ``ambiguity_reason`` (None, or one of
        ``missing_feature``, ``non_finite_means``, ``single_tier``,
        ``tied_tiers``, ``order_disagreement``). Does NOT modify
        ``self.state_labels``.
        """
        if self.model is None:
            raise RuntimeError("HMMRegimeDetector.mean_risk_tiering: model not fit yet.")
        out: Dict[str, Any] = {
            "labels": None, "tiers": None, "merged_states": [], "ambiguity_reason": None,
            "tie_vol_rel": MEAN_RISK_TIE_VOL_REL, "tie_vix_points": MEAN_RISK_TIE_VIX_POINTS,
        }
        names = self.feature_names_ or []
        raw_means = self.state_means_raw()
        if ("realized_vol_20d" not in names or "vix_level" not in names
                or raw_means is None or raw_means.shape[0] != self.n_states):
            out["ambiguity_reason"] = "missing_feature"
            return out
        vol = raw_means[:, names.index("realized_vol_20d")]
        vix = raw_means[:, names.index("vix_level")]
        if not (np.all(np.isfinite(vol)) and np.all(np.isfinite(vix))):
            out["ambiguity_reason"] = "non_finite_means"
            return out

        # Union-find over near-tied pairs.
        parent = list(range(self.n_states))

        def _find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(self.n_states):
            for j in range(i + 1, self.n_states):
                denom = max(abs(vol[i]), abs(vol[j]))
                rel = abs(vol[i] - vol[j]) / denom if denom >= 1e-12 else 0.0
                if rel < MEAN_RISK_TIE_VOL_REL and abs(vix[i] - vix[j]) < MEAN_RISK_TIE_VIX_POINTS:
                    parent[_find(j)] = _find(i)

        groups: Dict[int, List[int]] = {}
        for i in range(self.n_states):
            groups.setdefault(_find(i), []).append(i)
        tiers = [
            {"states": sorted(members),
             "mean_vol": float(np.mean(vol[members])),
             "mean_vix": float(np.mean(vix[members]))}
            for members in groups.values()
        ]
        tiers.sort(key=lambda t: (t["mean_vol"], t["states"][0]))
        out["tiers"] = tiers
        out["merged_states"] = [t["states"] for t in tiers if len(t["states"]) > 1]

        if len(tiers) < 2:
            out["ambiguity_reason"] = "single_tier"
            return out
        tier_vol = np.array([t["mean_vol"] for t in tiers])
        tier_vix = np.array([t["mean_vix"] for t in tiers])
        if np.any(np.diff(tier_vol) < 1e-12) or np.any(np.abs(np.diff(tier_vix)) < 1e-12):
            out["ambiguity_reason"] = "tied_tiers"
            return out
        if np.any(np.diff(tier_vix) < 0.0):
            out["ambiguity_reason"] = "order_disagreement"
            return out

        labels: Dict[int, str] = {}
        last = len(tiers) - 1
        for rank, tier in enumerate(tiers):
            tier["label"] = "bull" if rank == 0 else ("bear" if rank == last else "sideways")
            for state in tier["states"]:
                labels[int(state)] = tier["label"]
        out["labels"] = labels
        return out

    def identify_states_by_mean_risk(self) -> Optional[Dict[int, str]]:
        """State -> "bull"/"sideways"/"bear" from :meth:`mean_risk_tiering`
        (near-tied states share a tier and a label), or None when the tiering
        is ambiguous (fail closed: never a guessed ordering)."""
        return self.mean_risk_tiering()["labels"]

    def filtered_posteriors(
        self,
        features_df: pd.DataFrame,
        temperature: float = 1.0,
        transition_floor: float = 0.0,
    ) -> np.ndarray:
        """Forward-only (filtering) state posteriors for EVERY row, in log space.

        Row t is P(state_t | rows 0..t) under the fitted model, with each
        row's emission log-likelihood divided by ``temperature`` (T > 1
        flattens over-confident posteriors; T == 1 is the plain filter).
        ``transition_floor`` (eps in [0, 0.5]) mixes the fitted transition
        matrix with a uniform one, A' = (1 - eps) * A + eps / n_states, on a
        local copy (``model.transmat_`` is never changed). Rows of A' still
        sum to 1 and every exit gets at least eps / n_states, so a
        near-absorbing fitted state can no longer pin the filter once the
        evidence turns; eps == 0 is the fitted matrix, bit-identical. No
        backward pass, so row t never depends on any row after t -- unlike
        hmmlearn's ``predict_proba``, whose interior rows are SMOOTHED
        (forward-backward). Its LAST row equals this filter's last row at
        T == 1 (see the module docstring). Deterministic: no randomness.

        Returns
        -------
        np.ndarray
            Shape (n_rows, n_states); each row sums to 1.
        """
        if self.model is None:
            raise RuntimeError("HMMRegimeDetector.filtered_posteriors: model not fit yet. Call fit() first.")
        if features_df is None or features_df.empty:
            raise ValueError("HMMRegimeDetector.filtered_posteriors: features_df is empty.")
        if features_df.isna().any().any():
            raise ValueError("HMMRegimeDetector.filtered_posteriors: features_df contains NaN values.")
        if list(features_df.columns) != (self.feature_names_ or []):
            raise ValueError(
                "HMMRegimeDetector.filtered_posteriors: features_df columns %s differ from the fitted %s; call fit() first."
                % (list(features_df.columns), self.feature_names_)
            )
        if not np.isfinite(features_df.to_numpy(dtype=float)).all():
            raise ValueError("HMMRegimeDetector.filtered_posteriors: features_df contains non-finite values.")
        temperature = float(temperature)
        if not math.isfinite(temperature) or temperature <= 0.0:
            raise ValueError("HMMRegimeDetector.filtered_posteriors: temperature must be finite and > 0.")
        transition_floor = float(transition_floor)
        if not math.isfinite(transition_floor) or not 0.0 <= transition_floor <= 0.5:
            raise ValueError("HMMRegimeDetector.filtered_posteriors: transition_floor must be in [0, 0.5].")

        from scipy.special import logsumexp

        X = features_df.to_numpy(dtype=float)
        X_scaled = (X - self.feature_means_) / self.feature_stds_
        log_lik = np.asarray(self.model._compute_log_likelihood(X_scaled), dtype=float) / temperature
        with np.errstate(divide="ignore"):
            log_start = np.log(np.asarray(self.model.startprob_, dtype=float))
            trans = np.array(self.model.transmat_, dtype=float)  # a copy: never mutate the fit
            if transition_floor > 0.0:
                trans = (1.0 - transition_floor) * trans + transition_floor / trans.shape[1]
            log_trans = np.log(trans)

        n_rows = log_lik.shape[0]
        log_post = np.empty_like(log_lik)
        log_alpha = log_start + log_lik[0]
        log_alpha = log_alpha - logsumexp(log_alpha)
        log_post[0] = log_alpha
        # The forward recursion is inherently sequential (row t needs row
        # t-1's filtered state), so this loops over rows; each step is a
        # vectorized (n_states x n_states) logsumexp.
        for t in range(1, n_rows):
            log_alpha = logsumexp(log_alpha[:, None] + log_trans, axis=0) + log_lik[t]
            log_alpha = log_alpha - logsumexp(log_alpha)
            log_post[t] = log_alpha
        post = np.exp(log_post)
        post = post / post.sum(axis=1, keepdims=True)
        if not np.isfinite(post).all():
            raise ValueError("HMMRegimeDetector.filtered_posteriors: non-finite posterior (degenerate likelihood).")
        return post

    def fit_id(self) -> Optional[str]:
        """Identifies the current fit: last fit date (ISO) + a short sha1 of
        the rounded fitted means, so two processes can tell whether their
        state labels come from the same fit. None before the first fit."""
        if self.model is None or self.last_fit_date is None:
            return None
        rounded = np.round(np.asarray(self.model.means_, dtype=float), 6) + 0.0  # +0.0 folds -0.0
        digest = hashlib.sha1(
            json.dumps(rounded.tolist()).encode("utf-8"), usedforsecurity=False,
        ).hexdigest()[:10]  # an identifier, not a security hash
        return f"{pd.Timestamp(self.last_fit_date).date().isoformat()}-{digest}"

    def calibrated_regime(
        self,
        features_df: pd.DataFrame,
        temperature: float = 1.0,
        smoothing_sessions: int = 1,
        sideways_weight: float = 0.5,
        transition_floor: float = 0.0,
    ) -> Dict[str, Any]:
        """Calibrated regime measure at the LAST row of ``features_df``.

        Mean-labelled states (identify_states_by_mean_risk), tempered
        filtered posteriors (filtered_posteriors, with ``transition_floor``
        mixed into the transition matrix), averaged over the last
        ``smoothing_sessions`` rows (all dated <= ``as_of``), then
            risk_score = clip(sideways_weight * P(sideways) + P(bear), 0, 1)
            calibrated_risk_on_probability = 1 - risk_score
        Near-tied states share a tier and a label (mean_risk_tiering); every
        tier between the lowest and the highest counts as "sideways", and with
        only two tiers P(sideways) is 0.

        The caller must slice ``features_df`` to end at the last COMPLETED
        session it wants a reading for (macro_engine drops today's partial
        bar). When the labels are ambiguous every calibrated value is None
        and ``labels_ambiguous`` is True (fail closed: never a guessed label).
        """
        if self.model is None:
            raise RuntimeError("HMMRegimeDetector.calibrated_regime: model not fit yet. Call fit() first.")
        if features_df is None or features_df.empty:
            raise ValueError("HMMRegimeDetector.calibrated_regime: features_df is empty.")
        if not np.isfinite(features_df.to_numpy(dtype=float)).all():
            # NaN/inf must never reach the clip below: min(1, max(0, nan)) is 0,
            # i.e. a fabricated risk_on of 1.0 (full size). Raise; the caller
            # (macro_engine) turns it into None.
            raise ValueError("HMMRegimeDetector.calibrated_regime: features_df contains non-finite values.")
        k = int(smoothing_sessions)
        if k < 1:
            raise ValueError("HMMRegimeDetector.calibrated_regime: smoothing_sessions must be >= 1.")
        w = float(sideways_weight)
        if not math.isfinite(w) or not 0.0 <= w <= 1.0:
            raise ValueError("HMMRegimeDetector.calibrated_regime: sideways_weight must be in [0, 1].")

        raw_means = self.state_means_raw()
        names = self.feature_names_ or []
        means_by_feature: Dict[str, List[Optional[float]]] = {}
        if raw_means is not None:
            for col in ("realized_vol_20d", "vix_level"):
                if col in names:
                    means_by_feature[col] = [
                        float(v) if math.isfinite(float(v)) else None
                        for v in raw_means[:, names.index(col)]
                    ]

        eps = float(transition_floor)
        if not math.isfinite(eps) or not 0.0 <= eps <= 0.5:
            raise ValueError("HMMRegimeDetector.calibrated_regime: transition_floor must be in [0, 0.5].")

        result: Dict[str, Any] = {
            "temperature": float(temperature),
            "transition_floor": eps,
            "smoothing_sessions": k,
            "sideways_weight": w,
            "fit_id": self.fit_id(),
            "as_of": pd.Timestamp(features_df.index[-1]).date().isoformat(),
            "state_means_raw": means_by_feature,
            "labels_ambiguous": False,
            "ambiguity_reason": None,
            "tiers": None,
            "merged_states": [],
            "state_labels": None,
            "sessions_used": None,
            "p_bull": None,
            "p_sideways": None,
            "p_bear": None,
            "risk_score": None,
            "calibrated_risk_on_probability": None,
            "calibrated_bear_probability": None,
            "dominant_state": None,
            "regime_state_label": None,
        }

        tiering = self.mean_risk_tiering()
        labels = tiering["labels"]
        result["tiers"] = tiering["tiers"]
        result["merged_states"] = tiering["merged_states"]
        result["ambiguity_reason"] = tiering["ambiguity_reason"]
        result["tie_tolerances"] = {"vol_rel": tiering["tie_vol_rel"],
                                    "vix_points": tiering["tie_vix_points"]}
        if labels is None:
            result["labels_ambiguous"] = True
            result["reason"] = f"state labels ambiguous: {tiering['ambiguity_reason']}"
            return result

        posteriors = np.asarray(self.filtered_posteriors(
            features_df, temperature=temperature, transition_floor=eps,
        ), dtype=float)
        window = posteriors[-k:]  # the last k rows, all dated <= as_of
        if not np.isfinite(window).all():
            raise ValueError("HMMRegimeDetector.calibrated_regime: non-finite filtered posteriors.")
        mean_post = window.mean(axis=0)
        total = float(mean_post.sum())
        if not math.isfinite(total) or total < 1e-12:
            raise ValueError("HMMRegimeDetector.calibrated_regime: degenerate posterior mass.")
        mean_post = mean_post / total
        if not np.isfinite(mean_post).all():
            raise ValueError("HMMRegimeDetector.calibrated_regime: non-finite mean posterior.")

        p_bull = float(sum(mean_post[s] for s, lab in labels.items() if lab == "bull"))
        p_bear = float(sum(mean_post[s] for s, lab in labels.items() if lab == "bear"))
        p_sideways = float(sum(mean_post[s] for s, lab in labels.items() if lab not in ("bull", "bear")))
        raw_score = w * p_sideways + p_bear
        if not math.isfinite(raw_score):
            raise ValueError("HMMRegimeDetector.calibrated_regime: non-finite risk score.")
        risk_score = float(np.clip(raw_score, 0.0, 1.0))  # only after the finiteness checks
        dominant = int(np.argmax(mean_post))
        # Label = the label with the most smoothed mass (two merged "bull"
        # states split their mass, so the single argmax state can mislead);
        # an exact tie goes to the riskier label.
        label_mass = [("bear", p_bear), ("sideways", p_sideways), ("bull", p_bull)]
        dominant_label = max(label_mass, key=lambda kv: kv[1])[0]

        result.update({
            "state_labels": {str(s): lab for s, lab in sorted(labels.items())},
            "sessions_used": int(window.shape[0]),
            "p_bull": p_bull,
            "p_sideways": p_sideways,
            "p_bear": p_bear,
            "risk_score": risk_score,
            "calibrated_risk_on_probability": float(1.0 - risk_score),
            "calibrated_bear_probability": p_bear,
            "dominant_state": dominant,
            "regime_state_label": dominant_label,
        })
        return result

    def compute_diagnostics(self, features_df: pd.DataFrame) -> Dict[str, Any]:
        """Computes comprehensive regime model diagnostics including Log-Likelihood,
        AIC, BIC, transition matrix, expected durations, and empirical regime metrics.

        These are IN-SAMPLE, SMOOTHED diagnostics, not a live (causal) signal:
        the per-state ``state_metrics`` assign each day to the argmax of
        ``self.model.predict_proba`` over the WHOLE ``features_df`` (hmmlearn's
        forward-backward posteriors, so a day's state uses data after it), and
        the model is usually fit on that same window. Use them to audit a fit,
        never as evidence of tradeable per-regime returns; the walk-forward
        numbers in ``validation/regime_diagnostics.py`` are the causal ones,
        and the live path is :meth:`predict_proba` (forward-filtered, last row).

        A state's ``sharpe_ratio`` is ``None`` (never a fabricated 0.0) when its
        annualized volatility is below 1e-12 or the ratio is not finite; the
        ``ann_return``/``ann_volatility``/``sharpe_ratio`` keys are absent when
        the state has fewer than 2 days or ``spy_return`` is not a feature.
        ``log_likelihood``/``aic``/``bic`` are ``None`` when not finite, and a
        state's expected duration is ``None`` when it is absorbing (self-
        transition probability within 1e-12 of 1) -- never ``inf`` (which
        ``json.dumps`` writes as the invalid token ``Infinity``) or ``0.0``.

        Parameters
        ----------
        features_df : pd.DataFrame
            Feature dataset with datetime index and features columns.

        Returns
        -------
        Dict[str, Any]
            Diagnostic summary dictionary.
        """
        if self.model is None:
            raise RuntimeError("HMMRegimeDetector.compute_diagnostics: model not fit yet.")
        if features_df is None or features_df.empty:
            raise ValueError("HMMRegimeDetector.compute_diagnostics: features_df is empty.")

        X = features_df.to_numpy(dtype=float)
        X_scaled = (X - self.feature_means_) / self.feature_stds_

        n_samples, n_features = X_scaled.shape
        log_likelihood = float(self.model.score(X_scaled))

        # Parameter count calculation:
        # Initial probas: n_states - 1
        # Transition matrix: n_states * (n_states - 1)
        # Means: n_states * n_features
        # Covariances:
        if self.covariance_type == "diag":
            cov_params = self.n_states * n_features
        elif self.covariance_type == "full":
            cov_params = self.n_states * (n_features * (n_features + 1) // 2)
        elif self.covariance_type == "spherical":
            cov_params = self.n_states
        elif self.covariance_type == "tied":
            cov_params = n_features * (n_features + 1) // 2
        else:
            cov_params = self.n_states * n_features

        num_params = (
            (self.n_states - 1)
            + self.n_states * (self.n_states - 1)
            + self.n_states * n_features
            + cov_params
        )

        # A non-finite log-likelihood makes the fit unmeasurable: log_likelihood,
        # aic and bic are all None (JSON null), never +/-inf (json.dumps would
        # write the invalid token ``Infinity``) and never a placeholder number.
        # Model-selection code must skip None (validation/regime_diagnostics.py).
        ll_value: Optional[float] = log_likelihood if math.isfinite(log_likelihood) else None
        aic: Optional[float] = None
        bic: Optional[float] = None
        if ll_value is not None:
            aic_raw = float(2 * num_params - 2 * ll_value)
            bic_raw = float(num_params * np.log(max(1, n_samples)) - 2 * ll_value)
            aic = aic_raw if math.isfinite(aic_raw) else None
            bic = bic_raw if math.isfinite(bic_raw) else None

        trans_mat = np.asarray(self.model.transmat_, dtype=float)
        diag_trans = np.diag(trans_mat)
        expected_durations: Dict[str, Optional[float]] = {}
        for s_idx, p_self in enumerate(diag_trans):
            lbl = self.state_labels.get(s_idx, f"state_{s_idx}")
            # An absorbing state (p_self >= 1 - 1e-12) or a non-finite p_self
            # has no finite expected duration: None, never inf or 0.0.
            gap = 1.0 - float(p_self)
            dur = 1.0 / gap if math.isfinite(gap) and gap >= 1e-12 else None
            expected_durations[lbl] = (
                float(dur) if dur is not None and math.isfinite(dur) else None
            )

        # Compute empirical return and vol by state if spy_return is in features
        state_metrics: Dict[str, Dict[str, Any]] = {}
        posteriors = self.model.predict_proba(X_scaled)
        dominant_seq = np.argmax(posteriors, axis=1)

        has_return = "spy_return" in features_df.columns
        spy_ret = features_df["spy_return"].to_numpy(dtype=float) if has_return else None

        for s_idx in range(self.n_states):
            lbl = self.state_labels.get(s_idx, f"state_{s_idx}")
            mask = dominant_seq == s_idx
            count = int(np.sum(mask))
            freq = float(count / max(1, n_samples))

            m_dict: Dict[str, Any] = {
                "state_index": s_idx,
                "count": count,
                "frequency": freq,
                "expected_duration_days": expected_durations.get(lbl),
            }

            if has_return and spy_ret is not None and count > 1:
                ret_subset = spy_ret[mask]
                mean_ret = float(np.mean(ret_subset) * 252)
                vol_ret = float(np.std(ret_subset) * math.sqrt(252))
                # Degenerate (constant-return) state: the ratio is unmeasurable,
                # so None (JSON null), never 0.0 (CONSTRAINT #4).
                sharpe: Optional[float] = (
                    float(mean_ret / vol_ret) if vol_ret >= 1e-12 else None
                )
                m_dict["ann_return"] = mean_ret
                m_dict["ann_volatility"] = vol_ret
                m_dict["sharpe_ratio"] = (
                    sharpe if sharpe is not None and math.isfinite(sharpe) else None
                )

            state_metrics[lbl] = m_dict

        return {
            "n_states": self.n_states,
            "covariance_type": self.covariance_type,
            "n_features": n_features,
            "n_samples": n_samples,
            "n_parameters": num_params,
            "log_likelihood": ll_value,
            "aic": aic,
            "bic": bic,
            "transition_matrix": trans_mat.tolist(),
            "state_labels": self.state_labels,
            "expected_durations_days": expected_durations,
            "state_metrics": state_metrics,
        }

