"""
InvestYo Quant Platform - Multiple-Testing Correction Across Signal Modules
============================================================================
The platform runs ~17 pluggable signal modules under ``signals/`` (see
``signals/registry.py`` for the registered set), each independently
backtested/validated, often across multiple hyperparameter configurations
within its own harness run.

``validation/metrics.py::deflated_sharpe_ratio`` already corrects for
``n_trials`` SELECTION BIAS *within a single strategy's own hyperparameter
search* — it answers "given that I tried N configurations of THIS strategy
and kept the best one, how much of its apparent Sharpe is luck?"

It does NOT answer the family-wise question: "given that I ALSO tried ~17
other strategies (each with their own trial counts), what is the chance that
AT LEAST ONE of them looks this good purely by chance?" With many strategies
each independently tested, the uncorrected family-wise false-positive rate is
much higher than any single strategy's DSR threshold implies — this is the
classic multiple-comparisons problem (Bonferroni / Benjamini-Hochberg).

This module adds two independent corrections that operate ACROSS the full
signal family, without touching the existing per-strategy DSR/PBO/CPCV
pipeline in ``validation/harness.py``:

1. ``benjamini_hochberg`` — the standard BH step-up FDR-control procedure,
   applied to a vector of p-values (one per strategy/signal-module trial
   family). Controls the expected proportion of false discoveries among all
   "significant" results, which is far less conservative (more power) than a
   flat Bonferroni correction while still controlling the error rate.

2. ``deflated_sharpe_family`` — extends the existing single-strategy
   ``deflated_sharpe_ratio`` (imported and reused verbatim, never
   reimplemented) by substituting BOTH family-wide inputs: the TOTAL trial
   count, and the spread of Sharpe ratios ACROSS the strategies
   (``family_z_variance``). The count alone is not enough: the expected
   maximum is ``sqrt(variance) * E[max of N]``, and a single-trial strategy's
   own ``sr_variance`` is a 1e-6 placeholder, so until 2026-12-28 the
   correction multiplied a larger E[max] by almost zero and did nothing.

Neither function requires re-running any backtest: both operate purely on
already-computed summary statistics (p-values, Sharpe ratios, trial counts),
matching the "read validation/metrics.py first and reuse it, don't
reimplement" instruction.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

import numpy as np

from validation.metrics import deflated_sharpe_ratio

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Benjamini-Hochberg (1995) step-up FDR-control procedure
# ---------------------------------------------------------------------------

def benjamini_hochberg(pvalues: Sequence[float], alpha: float = 0.05) -> List[bool]:
    """Standard Benjamini-Hochberg step-up procedure for False Discovery Rate
    (FDR) control across a family of hypothesis tests.

    Procedure
    ---------
    1. Sort the m p-values ascending: p_(1) <= p_(2) <= ... <= p_(m).
    2. Find the largest k such that p_(k) <= (k / m) * alpha.
    3. Reject (declare significant) all hypotheses with p-value <= p_(k).
    4. If no such k exists, reject nothing.

    Parameters
    ----------
    pvalues:
        Raw (uncorrected) p-values, one per hypothesis/strategy trial family.
        NaN entries are treated as non-significant (never rejected) rather
        than raising, since a NaN p-value typically means "could not be
        computed" (e.g. insufficient trade history) — CONSTRAINT #4/#6 spirit:
        never fabricate significance for an unmeasurable quantity.
    alpha:
        Target false discovery rate (default 0.05).

    Returns
    -------
    List[bool]
        Same length and ORDER as *pvalues* — True where the corresponding
        hypothesis is rejected (declared significant after correction),
        False otherwise.

    Edge cases
    ----------
    - Empty input -> empty output (no hypotheses, nothing to reject).
    - All p-values above the BH-adjusted threshold -> nothing rejected.
    - All p-values far below alpha -> everything rejected.
    """
    m = len(pvalues)
    if m == 0:
        return []

    pvals = np.asarray(pvalues, dtype=float)
    # Treat NaN p-values as effectively 1.0 (never significant) so they never
    # participate in — or are accidentally boosted by — the sort/threshold
    # step, and are never rejected.
    safe_pvals = np.where(np.isnan(pvals), 1.0, pvals)

    order = np.argsort(safe_pvals, kind="stable")
    sorted_pvals = safe_pvals[order]

    ranks = np.arange(1, m + 1)
    thresholds = (ranks / m) * alpha

    below_threshold = sorted_pvals <= thresholds
    if not np.any(below_threshold):
        return [False] * m

    # Largest k (1-indexed) satisfying p_(k) <= (k/m)*alpha.
    k = int(np.max(np.where(below_threshold)[0])) + 1
    critical_pvalue = sorted_pvals[k - 1]

    # Reject every original hypothesis whose (safe) p-value is <= the
    # critical p-value — this correctly rejects ties at the boundary too.
    rejected_mask = safe_pvals <= critical_pvalue
    return rejected_mask.tolist()


def benjamini_hochberg_adjusted(pvalues: Sequence[float]) -> List[float]:
    """BH-adjusted p-values, same length and order as *pvalues*: the smallest
    ``alpha`` at which ``benjamini_hochberg`` would reject each hypothesis.

    NaN counts in ``m`` (as it does there) and stays NaN in the output.
    """
    m = len(pvalues)
    if m == 0:
        return []
    pvals = np.asarray(pvalues, dtype=float)
    safe_pvals = np.where(np.isnan(pvals), 1.0, pvals)
    order = np.argsort(safe_pvals, kind="stable")
    scaled = safe_pvals[order] * m / np.arange(1, m + 1)
    # Step-up: each rank takes the smallest value at its own rank or later.
    adjusted = np.empty(m)
    adjusted[order] = np.minimum(np.minimum.accumulate(scaled[::-1])[::-1], 1.0)
    return np.where(np.isnan(pvals), np.nan, adjusted).tolist()


# ---------------------------------------------------------------------------
# Family-wise Deflated Sharpe Ratio
# ---------------------------------------------------------------------------

@dataclass
class FamilyDSRResult:
    """Per-strategy result of the family-wise DSR correction.

    Attributes
    ----------
    strategy_id : str
        Identifier of the signal module / strategy (e.g. a
        ``signals/registry.py`` module name).
    sharpe_observed : float
        The strategy's own observed (annualized) Sharpe ratio.
    n_trials_own : int
        The strategy's own hyperparameter trial count (what
        ``deflated_sharpe_ratio`` would use in isolation).
    n_trials_family : int
        Total trial count across the ENTIRE signal family (sum of every
        strategy's own trial count) — the deflator actually used here.
    dsr_single_strategy : float
        DSR computed the ORIGINAL way, using only this strategy's own trial
        count. Provided for side-by-side comparison in reports.
    dsr_family_corrected : float
        DSR computed with the family-wide total trial count and the
        family-wide Sharpe spread. Always <= ``dsr_single_strategy``: the
        family's trials contain the strategy's own, so its expected maximum
        cannot be smaller (enforced with a ``min``, since a pooled spread can
        be below one strategy's own). NaN when the spread is unmeasured
        (fewer than 2 strategies with measured moments in a family of 2+). A
        family of one strategy has nothing to add, so it equals the own DSR.
    family_correction_applied : bool
        ``False`` when ``n_trials_family`` <= 1 AND
        ``settings.VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED`` is not
        set — the exact condition under which
        ``validation.metrics.deflated_sharpe_ratio`` takes its legacy
        single-trial shortcut (``return 1.0``) rather than a real
        computation, so ``dsr_family_corrected`` in that case is NOT a
        genuine family-wide multiple-testing correction, just the
        no-selection-bias no-op value. ``True`` whenever a real computation
        ran (``n_trials_family`` > 1, or the single-trial correction setting
        is enabled). See ``deflated_sharpe_family``'s own docstring for the
        full explanation and ``validation/metrics.py``'s
        ``VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED`` precedent.
    """
    strategy_id: str
    sharpe_observed: float
    n_trials_own: int
    n_trials_family: int
    dsr_single_strategy: float
    dsr_family_corrected: float
    family_correction_applied: bool = True


def _broadcast_per_strategy(value, n: int, name: str) -> List[float]:
    """A scalar is shared by every strategy; a sequence gives one value per
    strategy (``None`` -> NaN, i.e. unmeasured). Raises ``ValueError`` on a
    length mismatch (a caller bug that must surface, not silently truncate)."""
    if isinstance(value, (list, tuple, np.ndarray)):
        if len(value) != n:
            raise ValueError(f"{name} (len={len(value)}) must match sharpe_ratios (len={n}).")
        out: List[float] = []
        for v in value:
            try:
                out.append(float(v) if v is not None else float("nan"))
            except (TypeError, ValueError):
                out.append(float("nan"))
        return out
    return [float(value)] * n


#: Weight, in degrees of freedom, of the null value 1 in the pooled variance.
#: A sample variance of 2-3 strategies is mostly noise; with ~40 it dominates.
_FAMILY_VARIANCE_PRIOR_DF = 5.0


def family_z_variance(
    sharpe_ratios: Sequence[float],
    n_observations: Sequence[float],
    freq: Sequence[float],
) -> float:
    """Variance of the family's trial Sharpe ratios, in t-statistic units.

    Annualized (or per-period) Sharpes of a daily and a monthly strategy, or of
    a 3-year and a 15-year one, are not comparable: under "no edge" only
    ``z = SR / sqrt(freq) * sqrt(T - 1)`` has variance 1 for every strategy.
    So each Sharpe is standardized first; ``var(z, ddof=1)`` across the
    strategies is then shrunk toward 1, the null value for independent
    strategies, by ``_FAMILY_VARIANCE_PRIOR_DF``, and capped at 1. Below 1 means
    the strategies are correlated. Above 1 is real differences in skill or one
    very bad member, not luck, and must not raise the bar for the others.

    NaN with fewer than 2 strategies whose inputs are all finite: a spread
    cannot be measured from one (CONSTRAINT #4).
    """
    z: List[float] = []
    for sr, t_obs, f in zip(sharpe_ratios, n_observations, freq):
        sr = float("nan") if sr is None else float(sr)
        if all(np.isfinite(v) for v in (sr, t_obs, f)) and t_obs > 1 and f > 0:
            z.append(sr / np.sqrt(f) * np.sqrt(t_obs - 1))
    if len(z) < 2:
        return float("nan")
    df = len(z) - 1
    pooled = (_FAMILY_VARIANCE_PRIOR_DF + df * float(np.var(z, ddof=1))) / (_FAMILY_VARIANCE_PRIOR_DF + df)
    return min(1.0, pooled)


def family_effective_trials(
    n_trials_per_strategy: Sequence[int],
    sr_variance: Sequence[float],
    n_observations: Sequence[float],
    freq: Sequence[float],
) -> int:
    """How many independent tries the family's trials are worth.

    A strategy's 20 near-identical parameter settings are about one try, not 20.
    Its trial variance in t-statistic units is 1 when the settings are
    independent and near 0 when they are copies, so it counts as
    ``1 + (n - 1) * min(1, variance)``. An unmeasured variance counts every trial.
    """
    total = 0.0
    for n_own, s_var, t_obs, f in zip(n_trials_per_strategy, sr_variance, n_observations, freq):
        n_own = int(n_own)
        measured = all(np.isfinite(v) for v in (s_var, t_obs, f)) and t_obs > 1 and f > 0 and s_var >= 0
        distinct = min(1.0, s_var * (t_obs - 1) / f) if measured else 1.0
        total += 1.0 + (n_own - 1) * distinct if n_own > 1 else n_own
    return int(round(total))


def deflated_sharpe_family(
    sharpe_ratios: Sequence[float],
    n_trials_per_strategy: Sequence[int],
    *,
    strategy_ids: Optional[Sequence[str]] = None,
    sr_variance: "float | Sequence[Optional[float]]" = 1.0,
    skew: "float | Sequence[Optional[float]]" = 0.0,
    kurtosis: "float | Sequence[Optional[float]]" = 3.0,
    n_observations: "float | Sequence[Optional[float]]" = 252,
    freq: "float | Sequence[Optional[float]]" = 252,
) -> List[FamilyDSRResult]:
    """Compute family-wise-corrected Deflated Sharpe Ratios for a family of
    independently-tested strategies (e.g. the ~17 ``signals/`` modules).

    This does NOT reimplement the DSR math — it calls
    ``validation.metrics.deflated_sharpe_ratio`` twice per strategy: once with
    the strategy's own ``n_trials`` (reproducing the existing single-strategy
    behavior) and once with the family's total trial count (near-copies
    counted once, :func:`family_effective_trials`) and the family's own spread
    (:func:`family_z_variance`, converted back to this strategy's units as
    ``V * freq / (T - 1)``). A strategy with unmeasured moments still counts
    toward the total (it was tried) but not toward the spread.

    DSR compares against the EXPECTED maximum of the family, so 0.95 is
    stricter than a 5% family-wise error rate; it is a ranking of evidence,
    not a p-value for the family.

    Parameters
    ----------
    sharpe_ratios:
        Each strategy's observed (annualized) Sharpe ratio. Same length and
        order as *n_trials_per_strategy*.
    n_trials_per_strategy:
        Each strategy's own hyperparameter-search trial count (what would be
        passed to ``deflated_sharpe_ratio`` in isolation for that strategy).
    strategy_ids:
        Optional human-readable identifiers, same order as the other two
        sequences. Defaults to ``"strategy_0", "strategy_1", ...`` when
        omitted.
    sr_variance, skew, kurtosis, n_observations, freq:
        Passed through to ``deflated_sharpe_ratio``. Each is EITHER a scalar
        shared by every strategy OR a sequence with one value per strategy
        (same order as *sharpe_ratios*). The scalar defaults (variance 1.0,
        skew 0, kurtosis 3, T=252, freq 252) are generic placeholders, NOT
        any strategy's measured moments -- a real report must pass each
        strategy's own values (``validation.harness.
        compute_family_multiple_testing_report`` passes the ``dsr_inputs``
        each harness run persists). A strategy whose value is ``None``/NaN
        (unmeasured) gets NaN for BOTH DSRs -- never a DSR computed on a
        stand-in moment (CONSTRAINT #4).

    Family-wide no-op edge case
    ----------------------------
    ``deflated_sharpe_ratio`` treats ``n_trials <= 1`` as "no selection bias"
    and takes a legacy shortcut, returning ``1.0`` outright UNLESS
    ``settings.VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED`` is set (see
    that function's own docstring in ``validation/metrics.py`` for the full
    rationale — several ``STRATEGY_REGISTRY`` strategies currently recorded
    ``deployable=True`` rely on this exact legacy behavior). This function
    reuses ``deflated_sharpe_ratio`` verbatim rather than reimplementing that
    logic, so when ``n_trials_family_total`` (the sum of every strategy's own
    trial count) is itself <= 1 — a family with no measured trials, or a
    single strategy with a single trial — ``dsr_family_corrected`` inherits
    that same no-op unless the setting is enabled: it silently comes back as
    ``1.0``, which looks like "a real family-wide correction was applied and
    found no overfitting risk" but is actually "no correction ran at all".
    To avoid that misrepresentation, this case is surfaced explicitly: a
    WARNING is logged once per call, and every returned result's
    ``family_correction_applied`` is set to ``False`` (see that field's own
    docstring on ``FamilyDSRResult``).

    Returns
    -------
    List[FamilyDSRResult]
        One result per input strategy, in the same order as the inputs.
        Empty list if the inputs are empty.

    Raises
    ------
    ValueError
        If *sharpe_ratios* and *n_trials_per_strategy* have mismatched
        lengths — a caller bug that should surface loudly rather than
        silently truncate.
    """
    n = len(sharpe_ratios)
    if n != len(n_trials_per_strategy):
        raise ValueError(
            f"sharpe_ratios (len={n}) and n_trials_per_strategy "
            f"(len={len(n_trials_per_strategy)}) must be the same length."
        )
    if n == 0:
        return []

    if strategy_ids is None:
        strategy_ids = [f"strategy_{i}" for i in range(n)]
    elif len(strategy_ids) != n:
        raise ValueError(
            f"strategy_ids (len={len(strategy_ids)}) must match "
            f"sharpe_ratios (len={n})."
        )

    sr_variance_l = _broadcast_per_strategy(sr_variance, n, "sr_variance")
    skew_l = _broadcast_per_strategy(skew, n, "skew")
    kurtosis_l = _broadcast_per_strategy(kurtosis, n, "kurtosis")
    n_obs_l = _broadcast_per_strategy(n_observations, n, "n_observations")
    freq_l = _broadcast_per_strategy(freq, n, "freq")

    n_trials_family_total = int(sum(int(t) for t in n_trials_per_strategy))

    # Mirror validation/metrics.py::deflated_sharpe_ratio's own
    # VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED read (opt-in, default
    # False) rather than reinventing a parallel mechanism — this is exactly
    # the setting that decides whether an n_trials<=1 call gets a real
    # computation or the legacy `return 1.0` shortcut.
    try:
        from settings import settings as _mt_settings
        single_trial_correction_enabled = bool(
            getattr(_mt_settings, "VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED", False)
        )
    except Exception:  # noqa: BLE001 - never let a settings read block validation
        single_trial_correction_enabled = False

    family_correction_applied = n_trials_family_total > 1 or single_trial_correction_enabled
    if not family_correction_applied:
        logger.warning(
            "deflated_sharpe_family: n_trials_family_total=%d <= 1 and "
            "VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED is not set -- "
            "dsr_family_corrected is deflated_sharpe_ratio's legacy "
            "single-trial no-op (1.0), NOT a genuine family-wide "
            "multiple-testing correction. Supply real per-strategy trial "
            "counts, or set VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED, "
            "to get an actual correction.",
            n_trials_family_total,
        )

    family_v = family_z_variance(sharpe_ratios, n_obs_l, freq_l)
    n_effective = family_effective_trials(n_trials_per_strategy, sr_variance_l, n_obs_l, freq_l)
    if n > 1 and not np.isfinite(family_v) and family_correction_applied:
        family_correction_applied = False
        logger.warning(
            "deflated_sharpe_family: fewer than 2 of %d strategies have measured moments; "
            "the family Sharpe spread, and so dsr_family_corrected, is unavailable.", n,
        )

    results: List[FamilyDSRResult] = []
    for i, (sid, sr, n_own) in enumerate(zip(strategy_ids, sharpe_ratios, n_trials_per_strategy)):
        s_var, s_skew, s_kurt, s_nobs, s_freq = (
            sr_variance_l[i], skew_l[i], kurtosis_l[i], n_obs_l[i], freq_l[i],
        )
        if not all(np.isfinite(v) for v in (s_var, s_skew, s_kurt, s_nobs, s_freq)):
            # A moment/sample size this strategy never measured: report NaN
            # for both DSRs rather than deflate on a stand-in value.
            results.append(
                FamilyDSRResult(
                    strategy_id=sid,
                    sharpe_observed=float(sr) if sr is not None else float("nan"),
                    n_trials_own=int(n_own),
                    n_trials_family=n_trials_family_total,
                    dsr_single_strategy=float("nan"),
                    dsr_family_corrected=float("nan"),
                    family_correction_applied=family_correction_applied,
                )
            )
            continue
        try:
            dsr_own = deflated_sharpe_ratio(
                sr_observed=sr,
                n_trials=int(n_own),
                sr_variance=s_var,
                skew=s_skew,
                kurtosis=s_kurt,
                n_observations=s_nobs,
                freq=s_freq,
            )
        except Exception as exc:  # noqa: BLE001 - dead-letter resilience (CONSTRAINT #6)
            logger.warning(
                "deflated_sharpe_family(%s): single-strategy DSR failed: %s", sid, exc,
            )
            dsr_own = float("nan")

        try:
            if n == 1 or n_trials_family_total <= 1:
                # Nothing else was tried: the family is this strategy.
                dsr_family = dsr_own
            elif not np.isfinite(family_v) or s_nobs <= 1:
                dsr_family = float("nan")
            else:
                dsr_family = float(np.minimum(dsr_own, deflated_sharpe_ratio(
                    sr_observed=sr,
                    n_trials=n_effective,
                    sr_variance=family_v * s_freq / (s_nobs - 1),
                    skew=s_skew,
                    kurtosis=s_kurt,
                    n_observations=s_nobs,
                    freq=s_freq,
                )))
        except Exception as exc:  # noqa: BLE001 - dead-letter resilience (CONSTRAINT #6)
            logger.warning(
                "deflated_sharpe_family(%s): family-corrected DSR failed: %s", sid, exc,
            )
            dsr_family = float("nan")

        results.append(
            FamilyDSRResult(
                strategy_id=sid,
                sharpe_observed=float(sr),
                n_trials_own=int(n_own),
                n_trials_family=n_trials_family_total,
                dsr_single_strategy=dsr_own,
                dsr_family_corrected=dsr_family,
                family_correction_applied=family_correction_applied,
            )
        )

    return results


def format_multiple_testing_summary(
    bh_rejected: List[bool],
    strategy_ids: Optional[Sequence[str]] = None,
    family_dsr_results: Optional[List[FamilyDSRResult]] = None,
) -> str:
    """Human-readable summary block for the multiple-testing correction,
    mirroring the style of ``validation/stress_scenarios.py::format_stress_summary``.
    """
    lines: List[str] = []
    lines.append("=" * 64)
    lines.append(" MULTIPLE-TESTING CORRECTION (family-wise, across signal modules)")
    lines.append("=" * 64)

    if not bh_rejected and not family_dsr_results:
        lines.append(" NO RESULTS — nothing to report.")
        lines.append("=" * 64)
        return "\n".join(lines)

    def _num(v, width: int, digits: int) -> str:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return f"{'n/a':>{width}}"
        return f"{f:>{width}.{digits}f}" if np.isfinite(f) else f"{'n/a':>{width}}"

    if bh_rejected:
        ids = strategy_ids if strategy_ids is not None else [f"strategy_{i}" for i in range(len(bh_rejected))]
        # None = excluded as "not tested" (no real p-value, e.g. a
        # single-trial DSR shortcut) -- not part of the BH family at all.
        tested = [r for r in bh_rejected if r is not None]
        n_rejected = sum(bool(r) for r in tested)
        n_untested = len(bh_rejected) - len(tested)
        lines.append(
            f" Benjamini-Hochberg: {n_rejected}/{len(tested)} significant after FDR correction"
            + (f" ({n_untested} not tested)" if n_untested else "")
        )
        for sid, rej in zip(ids, bh_rejected):
            label = "not tested" if rej is None else ("SIGNIFICANT" if rej else "not significant")
            lines.append(f"   {sid:<24} {label}")
        lines.append("-" * 64)

    if family_dsr_results:
        lines.append(f" {'Strategy':<24} {'SR':>7} {'DSR(own)':>10} {'DSR(family)':>12}")
        for r in family_dsr_results:
            lines.append(
                f" {r.strategy_id:<24} {_num(r.sharpe_observed, 7, 2)} "
                f"{_num(r.dsr_single_strategy, 10, 3)} {_num(r.dsr_family_corrected, 12, 3)}"
            )

    lines.append("=" * 64)
    return "\n".join(lines)
