"""
InvestYo Quant Platform - Signal Aggregator
===========================================
Aggregates pluggable quantitative signal scores into a single final score.

Stage 1.7 addition: ``aggregate()`` also computes ``meta_label_composite``
— the geometric mean of all *active* modules' ``SignalOutput.meta_label_proba``
values. Since every current module defaults ``meta_label_proba=1.0``, the
composite is always 1.0 (multiplicative no-op). ``StrategyEngine`` multiplies
the final Kelly Target by it.

Stage 4 addition (meta-labeling): the aggregator now queries
``ml.meta_labeling.global_meta_registry`` for each active signal module that has
a view (a finite, non-zero score; otherwise the labeler stays out).  If a
``MetaLabeler`` is registered for a signal and its predicted
``P(primary_signal_correct)`` falls below ``settings.META_LABEL_MIN_CONFIDENCE``
(default 0.4), the aggregator sets ``meta_label_composite = 0.0`` (a hard gate
that zeroes the Kelly Target for this cycle). Otherwise it uses the meta-labeler's
probability instead of ``output.meta_label_proba`` in the geometric mean. Only a
bet is judged: a score of 0, or an unmeasured one, is neutral (1.0) and the
MetaLabeler is not asked.

When ``global_meta_registry`` is empty (the default until real MetaLabelers are
registered), the behavior is identical to the pre-Stage-4 code: every module's
``meta_label_proba`` defaults to 1.0 and the composite is 1.0.

Unmeasured meta-label (operator decision, 2026-11): when a MetaLabeler IS
registered for an active module with a view but a trained feature is missing,
its inference raises or it returns a non-finite probability, ``meta_label_composite`` is NaN for that ticker -- not
1.0, which used to bypass the hard gate. ``sizing.position_sizer.size_position``
sizes a new entry at 0 on a NaN composite. The hard gate (0.0) still wins when
another module reports low confidence. A module with NO registered
MetaLabeler keeps the placeholder behaviour above (1.0, no meta gate).

Tier 2.1 addition (regime-conditional weights): ``resolve_regime_weights()``
merges per-regime weight overrides from ``settings.REGIME_SIGNAL_WEIGHTS`` onto
the flat ``settings.SIGNAL_WEIGHTS`` base.  An empty ``REGIME_SIGNAL_WEIGHTS``
dict (the project default) preserves the previous flat-weight behavior exactly —
fully backward-compatible.  ``aggregate()`` resolves effective weights once at
the top of the loop, before iterating over modules, so the hot path adds only a
single dict-lookup per call.

Task B4 addition (signal-weight & regime-config validation): previously,
``resolve_regime_weights()`` silently fell back to the flat default weights
whenever a ``REGIME_SIGNAL_WEIGHTS`` key didn't match a recognized regime
string (e.g. a typo like ``"RISK-ON"`` instead of ``"RISK ON"``) — the caller
had no way to know the override was ignored. Separately, ``settings.SIGNAL_WEIGHTS``
had no validation at all: a stray negative weight or an absurdly large one
(e.g. 1000.0, letting one module dominate the weighted sum) passed silently.
``validate_signal_weight_config()`` closes both gaps with a memoized (run
once per process, unless ``force=True``), log-only validator — see its
docstring below. ``resolve_regime_weights()`` now also logs a WARNING (not a
silent fallback) whenever ``market_regime`` doesn't resolve to a real
override key and ``regime_weights`` is non-empty with no matching entry AND
no ``"_default"`` catch-all.

Non-finite guard (2026-11-17, plan
``.claude/scoring_parity_and_input_defaults_implementation_plan.md`` Phase 0
item 1): a module whose weighted contribution (``score × weight``) is not a
finite number — a NaN/None/±inf score, or a non-finite weight — is EXCLUDED
from the sum: it contributes exactly 0, the same as a module that scores
"unavailable", and the ticker's ``warnings`` list gets a
``"<module>: score unavailable (...)"`` line. ``last_unavailable_scores``
holds the excluded module names per ticker for the most recent call (its
length is the count). The weighted sum is NOT renormalized over the
survivors — this aggregator is ``50 + Σ(score × weight)`` and a module that
excludes itself always meant "+0", so renormalizing would change every
decision. Before the guard, the per-ticker path's ``max(0, min(100, nan))``
returned 100 (STRONG BUY) and the batch path's NaN reached
``int(round(nan))`` in ``StrategyEngine`` and dead-lettered the ticker. A
non-finite placeholder ``meta_label_proba`` (no MetaLabeler registered) is
1.0 (no meta-label information) on both paths, with a warning line; a
registered MetaLabeler's failure makes the composite NaN (above). Every
finite input is summed exactly as before, so real scores are bit-identical
(``tests/test_aggregator_nan_guard.py``).

Core-input coverage floor (2026-11-17, same plan, Phase 2 item 2): when too
few of the core technical trend/momentum inputs are MEASURED for a ticker,
the ticker's final score is held at the neutral base ``50.0`` (strategy_engine
maps it to HOLD) and a ``"<INSUFFICIENT_DATA_TEXT> ..."`` line leads its
warnings and score_log. See ``CORE_COVERAGE_GROUPS`` /
``MIN_CORE_COVERAGE_FRACTION`` for the set, the threshold and why. It runs
identically on ``aggregate()`` and ``aggregate_vectorized()`` (one shared
helper, ``core_input_coverage``), so both scoring paths agree.
"""

import logging
import math
import threading
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

from signals.base import SignalContext, SignalOutput
from signals.registry import SignalRegistry
from settings import settings

logger = logging.getLogger(__name__)

# Import the global MetaLabelerRegistry singleton — lazy to avoid circular
# imports at module load time. (ml.meta_labeling → no signals dependency.)
def _get_meta_registry():
    """Lazy import of global_meta_registry to avoid load-time circular imports."""
    import ml.meta_labeling as _ml_meta  # noqa: PLC0415
    return _ml_meta.global_meta_registry


# ---------------------------------------------------------------------------
# Task B4 — Signal-weight & regime-config validation
# ---------------------------------------------------------------------------

#: Upper bound for any single entry in ``settings.SIGNAL_WEIGHTS``. A weight
#: above this would let one module's score alone swing the aggregate by more
#: than the entire useful range of the weighted sum (score in [-1, +1] times
#: this weight), effectively silencing every other module. 100.0 is roughly
#: 3x the largest weight in the project's own default ``SIGNAL_WEIGHTS``
#: (macro_regime=45.0, edge_garch=35.0) — generous enough for legitimate
#: operator tuning, but low enough to catch an obvious fat-fingered value
#: like 1000.0.
MAX_SANE_SIGNAL_WEIGHT: float = 100.0

#: Canonical macro regime strings, authoritative from
#: ``dto_models.MacroEconomicDTO.market_regime`` / ``_rules_based_regime``
#: and mirrored in ``macro_engine.py``'s Pandera schema
#: (``market_regime: Series[str] = pa.Field(isin=[...])``). Any
#: ``REGIME_SIGNAL_WEIGHTS`` key that is not one of these four (or the
#: reserved catch-all ``"_default"``) is a typo/mis-configuration, not a
#: real regime.
CANONICAL_REGIMES: frozenset = frozenset({"RISK ON", "NEUTRAL", "RECESSION", "CREDIT EVENT"})

#: Reserved catch-all key recognized by ``resolve_regime_weights()``.
_REGIME_DEFAULT_KEY: str = "_default"

#: Text the non-finite guard puts in a ticker's warnings for an excluded
#: module ("<module>: score unavailable (...)"). Tests and tools match on it.
SCORE_UNAVAILABLE_TEXT: str = "score unavailable"

#: Core-input coverage floor (plan
#: ``.claude/scoring_parity_and_input_defaults_implementation_plan.md``
#: Phase 2 item 2). The core set is the four technical trend/momentum
#: modules -- the per-ticker price evidence every other score is read
#: against. Each group is ``(module name, alternatives)``; a group is
#: MEASURED when every input of at least one alternative is a finite number
#: (an absent key, None, NaN or ±inf is "not measured"):
#:
#: * ``aroon_trend``: the 14-bar Aroon Oscillator, or (its documented
#:   fallback) the 25-bar Aroon Up as ``trend_strength``;
#: * ``macd_momentum``: MACD line and signal;
#: * ``relative_strength``: return vs SPY;
#: * ``timeseries_momentum``: 12-month ROC and GARCH vol (it needs both).
#:
#: Why these four: they are the inputs that go missing together when a data
#: step fails (technicals, TrendVolatilityStep, the SPY benchmark, short
#: history), and the rest of the score -- macro regime (45), value and
#: dividend fundamentals, cross-sectional ranks -- says nothing about this
#: ticker's own price action. With all four missing, keeping NaN honest made
#: a ticker score BUY 55 on macro and value alone (and before that, the 0.0
#: fills scored it RISK REDUCE 15 and closed paper positions). A missing-data
#: BUY is as wrong as a missing-data exit.
#:
#: Only groups whose module is registered, not in
#: ``settings.DISABLED_SIGNAL_MODULES`` and active in the cycle's regime are
#: counted (an operator who disables a core module must not HOLD the whole
#: universe); with none applicable the floor does not apply.
CORE_COVERAGE_GROUPS: Tuple[Tuple[str, Tuple[Tuple[str, ...], ...]], ...] = (
    ("aroon_trend", (("aroon_osc",), ("trend_strength",))),
    ("macd_momentum", (("macd_line", "macd_signal"),)),
    ("relative_strength", (("relative_strength",),)),
    ("timeseries_momentum", (("ROC_12M", "GARCH_Vol"),)),
)

#: At least this fraction (rounded UP) of the applicable core groups must be
#: measured: 2 of 4 by default. Half, because one SPY outage (relative
#: strength missing universe-wide) or short history (no 12-month ROC) must
#: not HOLD a ticker whose trend and MACD are measured, while a ticker with
#: only one measured core input has no corroborated price evidence. A module
#: constant, not a settings flag (feature freeze; a fixed safety rule).
MIN_CORE_COVERAGE_FRACTION: float = 0.5

#: The neutral score a floored ticker is held at (strategy_engine: HOLD is
#: ``35 <= score < 55``). HOLD keeps an existing position and opens none.
INSUFFICIENT_DATA_SCORE: float = 50.0

#: Text leading the floor's warning / score_log line; tools and tests match it.
INSUFFICIENT_DATA_TEXT: str = "HOLD (insufficient data)"


def _core_groups_applicable(registry: SignalRegistry, macro: Any) -> List[Tuple[str, Tuple[Tuple[str, ...], ...]]]:
    """The core groups whose module is registered, enabled and regime-active."""
    applicable = []
    all_modules = registry.get_all()
    for name, alternatives in CORE_COVERAGE_GROUPS:
        if name not in all_modules or name in settings.DISABLED_SIGNAL_MODULES:
            continue
        try:
            if not all_modules[name].is_active_in_regime(macro):
                continue
        except Exception:  # noqa: BLE001 -- a broken gate must not drop the floor
            pass
        applicable.append((name, alternatives))
    return applicable


def _finite_column(frame: pd.DataFrame, key: str) -> pd.Series:
    """Boolean Series: the column holds a finite number (absent -> all False)."""
    if key not in frame.columns:
        return pd.Series(False, index=frame.index)
    values = pd.to_numeric(frame[key], errors="coerce").astype(float)
    return pd.Series(np.isfinite(values.to_numpy()), index=frame.index)


def core_input_coverage(
    frame: pd.DataFrame, registry: SignalRegistry, macro: Any
) -> Dict[Any, List[str]]:
    """Tickers (``frame`` index labels) that fail the core-input coverage
    floor, each mapped to the names of its UNMEASURED core groups.

    Column-wise over the whole frame (no per-row loop). ``aggregate()`` calls
    it on a one-row frame and ``aggregate_vectorized()`` on the universe, so
    both paths apply exactly the same rule. Empty when the floor does not
    apply (no core module applicable) or every ticker passes.
    """
    groups = _core_groups_applicable(registry, macro)
    if not groups or frame.empty:
        return {}
    required = math.ceil(MIN_CORE_COVERAGE_FRACTION * len(groups))
    measured_cols: Dict[str, pd.Series] = {}
    for name, alternatives in groups:
        measured = pd.Series(False, index=frame.index)
        for keys in alternatives:
            alt = pd.Series(True, index=frame.index)
            for key in keys:
                alt = alt & _finite_column(frame, key)
            measured = measured | alt
        measured_cols[name] = measured
    measured_df = pd.DataFrame(measured_cols, index=frame.index)
    failing = measured_df.sum(axis=1) < required
    if not bool(failing.any()):
        return {}
    names = list(measured_df.columns)
    return {
        label: [n for n, ok in zip(names, flags) if not ok]
        for label, flags in zip(
            measured_df.index[failing], measured_df[failing].to_numpy()
        )
    }


def _insufficient_data_line(missing: List[str], n_groups: int, raw_score: float) -> str:
    measured = n_groups - len(missing)
    return (
        f"{INSUFFICIENT_DATA_TEXT}: {measured} of {n_groups} core technical inputs measured "
        f"(not measured: {', '.join(missing)}); score held at neutral "
        f"{INSUFFICIENT_DATA_SCORE:.0f} instead of {raw_score:.1f}"
    )


from numeric_utils import safe_float as _finite_float_or_none  # shared finite-number helper (one implementation; 2026-11-19)


def _float_or_nan(value: Any) -> float:
    """``float(value)``, or NaN when ``float()`` rejects it (e.g. ``None``).
    Identical to ``float(value)`` for every numeric input. Never raises."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _weighted_contribution(score: Any, weight: Any) -> Optional[Any]:
    """``score * weight`` when the product is finite, else ``None`` (the
    module is excluded and contributes 0). The product object itself is
    returned, unconverted, so a finite contribution is summed exactly as
    before the guard existed."""
    try:
        contrib = score * weight
    except TypeError:
        return None
    return contrib if _finite_float_or_none(contrib) is not None else None


def _has_view(score: Any) -> bool:
    """Whether a module's score is a pick its meta-labeler can judge. A 0 or
    missing score is not: training skips those events too, so the labeler
    stays out and the module counts as having none registered (operator
    decision, 2026-12)."""
    value = _finite_float_or_none(score)
    return value is not None and value != 0.0


def _fmt_value(value: Any) -> str:
    """Path-independent text for a value: None and NaN are both "missing"
    (a None score is NaN once it sits in a batch DataFrame column), numpy
    and Python floats print alike."""
    if value is None:
        return "missing"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return repr(value)
    return "missing" if math.isnan(f) else repr(f)


def _score_unavailable_line(name: str, score: Any, weight: Any) -> str:
    return (
        f"{name}: {SCORE_UNAVAILABLE_TEXT} (module score={_fmt_value(score)}, "
        f"weight={_fmt_value(weight)}); contributes 0 to the aggregate"
    )


#: module name -> the ``macro`` object a raising regime gate was last logged
#: at WARNING for. One macro DTO is shared by every ticker of a cycle (both the
#: vectorized path and the per-ticker fallback, which builds a new aggregator
#: per ticker), so its identity marks the cycle: a broken gate logs one WARNING
#: per module per cycle, not one per ticker. The strong reference keeps the
#: identity from being reused while it is remembered.
_gate_failure_logged: Dict[str, Any] = {}
_gate_failure_lock = threading.Lock()


def reset_gate_failure_log() -> None:
    """Forget which gate failures were logged (tests)."""
    with _gate_failure_lock:
        _gate_failure_logged.clear()


def _first_gate_failure_this_cycle(name: str, macro: Any) -> bool:
    """True the first time ``name``'s gate fails for this ``macro`` (cycle)."""
    with _gate_failure_lock:
        if name in _gate_failure_logged and _gate_failure_logged[name] is macro:
            return False
        _gate_failure_logged[name] = macro
        return True


def _regime_gate(module: Any, name: str, macro: Any) -> Tuple[bool, Optional[str]]:
    """``(is_active, failure_line)`` for one module's ``is_active_in_regime``.

    A gate that RAISES leaves the module out for this call, the same as an
    inactive module (no score, no meta-label input, no explanation lines),
    logged at WARNING and reported in a warning line -- the per-module
    isolation #1431 gave ``run_pre_compute`` / ``compute_all*`` (the WARNING
    is logged once per module per cycle, repeats at DEBUG). It never
    crashes aggregation (CONSTRAINT #6). Only the coverage floor keeps such
    a module's core group applicable (``_core_groups_applicable``), so a
    broken gate never drops the floor either.
    """
    try:
        return bool(module.is_active_in_regime(macro)), None
    except Exception as exc:  # noqa: BLE001 -- a broken gate must not crash scoring
        log = logger.warning if _first_gate_failure_this_cycle(name, macro) else logger.debug
        log(
            "SignalAggregator: %s.is_active_in_regime raised %s: %s; module left out "
            "(logged once per module per cycle).",
            name, type(exc).__name__, exc,
        )
        return False, (
            f"{name}: regime gate failed ({type(exc).__name__}); module left out of the aggregate"
        )


def _meta_unavailable_line(name: str, value: Any) -> str:
    return (
        f"{name}: meta-label probability unavailable ({_fmt_value(value)}); "
        "treated as 1.0 (no meta-label information)"
    )


def _meta_inference_failed_line(name: str, value: Any) -> str:
    return (
        f"{name}: registered meta-labeler gave no usable probability "
        f"({_fmt_value(value)}); meta-label composite unmeasured, new entries sized at 0"
    )

# Memoization guard so ``validate_signal_weight_config()`` only logs once per
# process by default (startup-time validation, not a per-cycle re-check).
# Exposed at module level (not function-local) so tests can reset it via
# ``signals.aggregator._signal_weight_config_validated = False``.
_signal_weight_config_validated: bool = False


def validate_signal_weight_config(
    signal_weights: Dict[str, float] = None,
    regime_weights: Dict[str, Dict[str, float]] = None,
    *,
    max_weight: float = MAX_SANE_SIGNAL_WEIGHT,
    force: bool = False,
) -> List[str]:
    """Validate ``settings.SIGNAL_WEIGHTS`` / ``settings.REGIME_SIGNAL_WEIGHTS``
    and log a clear WARNING for every violation, instead of the previous
    fully-silent behavior.

    Two independent checks:

    1. **Weight bounds** — every value in ``signal_weights`` must be
       non-negative and at most ``max_weight``. A negative weight would
       invert a module's intended direction in the weighted sum; a weight
       above ``max_weight`` lets one module dominate/silence every other
       module (see ``MAX_SANE_SIGNAL_WEIGHT`` docstring for the rationale
       behind the default bound).
    2. **Regime key validity** — every top-level key in ``regime_weights``
       (when non-empty) must be either a ``CANONICAL_REGIMES`` string or the
       reserved catch-all ``"_default"``. A mistyped key (e.g. ``"RISK-ON"``)
       previously fell back to the flat default weights with zero signal to
       the operator that their override was silently ignored — this now logs
       a WARNING naming the exact offending key.

    This function is memoized at module level (``_signal_weight_config_validated``)
    so it only runs its checks once per process by default — intended as a
    startup-time / first-use validation, not a per-cycle re-check on the hot
    path. Pass ``force=True`` to re-run regardless (used by tests).

    Parameters
    ----------
    signal_weights:
        Defaults to ``settings.SIGNAL_WEIGHTS`` when ``None``.
    regime_weights:
        Defaults to ``settings.REGIME_SIGNAL_WEIGHTS`` when ``None``.
    max_weight:
        Upper bound for a sane weight. Defaults to ``MAX_SANE_SIGNAL_WEIGHT``.
    force:
        Bypass the memoization guard and re-validate unconditionally.

    Returns
    -------
    list[str]
        Every violation message that was logged (empty list = clean config).
        Returned (not just logged) so callers — e.g. a Gravity audit step or
        a test — can assert on the exact violations without parsing logs.
    """
    global _signal_weight_config_validated

    if _signal_weight_config_validated and not force:
        return []

    if signal_weights is None:
        signal_weights = settings.SIGNAL_WEIGHTS
    if regime_weights is None:
        regime_weights = settings.REGIME_SIGNAL_WEIGHTS

    violations: List[str] = []

    # --- Check 1: weight bounds (non-negative, below max_weight) -----------
    for name, weight in (signal_weights or {}).items():
        try:
            w = float(weight)
        except (TypeError, ValueError):
            msg = (
                f"SIGNAL_WEIGHTS[{name!r}] = {weight!r} is not numeric — "
                "cannot validate bounds."
            )
            violations.append(msg)
            logger.warning("validate_signal_weight_config: %s", msg)
            continue
        if w < 0.0:
            msg = (
                f"SIGNAL_WEIGHTS[{name!r}] = {w} is negative. A negative "
                "weight inverts this module's intended contribution sign in "
                "the aggregator's weighted sum — this is almost certainly a "
                "mis-configuration, not an intentional inverse-signal."
            )
            violations.append(msg)
            logger.warning("validate_signal_weight_config: %s", msg)
        elif w > max_weight:
            msg = (
                f"SIGNAL_WEIGHTS[{name!r}] = {w} exceeds MAX_SANE_SIGNAL_WEIGHT "
                f"({max_weight}). A weight this large lets a single module "
                "dominate/silence the entire weighted-sum aggregate."
            )
            violations.append(msg)
            logger.warning("validate_signal_weight_config: %s", msg)

    # --- Check 2: regime key validity ---------------------------------------
    for regime_key in (regime_weights or {}).keys():
        if regime_key == _REGIME_DEFAULT_KEY:
            continue
        if regime_key not in CANONICAL_REGIMES:
            msg = (
                f"REGIME_SIGNAL_WEIGHTS key {regime_key!r} does not match any "
                f"recognized macro regime ({sorted(CANONICAL_REGIMES)}) or the "
                f"catch-all {_REGIME_DEFAULT_KEY!r}. This override will be "
                "SILENTLY IGNORED by resolve_regime_weights() for every cycle "
                "unless it happens to also collide with a real regime string — "
                "check for a typo (e.g. 'RISK-ON' instead of 'RISK ON')."
            )
            violations.append(msg)
            logger.warning("validate_signal_weight_config: %s", msg)

    _signal_weight_config_validated = True
    return violations


def resolve_regime_weights(
    market_regime: str,
    regime_weights: Dict[str, Dict[str, float]],
    default_weights: Dict[str, float],
) -> Dict[str, float]:
    """Return effective signal weights for the current macro regime.

    When ``regime_weights`` is empty (the project default), returns
    ``default_weights`` unchanged — identical to the pre-Tier-2.1 behavior.

    When regime-specific overrides are configured, the function:

    1. Looks up ``market_regime`` in ``regime_weights`` (exact match).
    2. Falls back to ``regime_weights["_default"]`` when no exact match exists.
    3. If still no match, returns ``default_weights`` unchanged.
    4. Otherwise merges: ``{**default_weights, **regime_override}`` so only the
       listed keys are changed; every other module inherits its flat-weight value.

    Parameters
    ----------
    market_regime : str
        The current macro regime string from ``MacroEconomicDTO.market_regime``
        (e.g. ``"RISK ON"``, ``"RECESSION"``).
    regime_weights : dict[str, dict[str, float]]
        Per-regime override dicts.  Keys are regime names or ``"_default"``.
        An empty dict means "no overrides" (the project default).
    default_weights : dict[str, float]
        The flat ``settings.SIGNAL_WEIGHTS`` dict (base weights).

    Returns
    -------
    dict[str, float]
        Effective weights to use for this cycle.  Always a new dict (never
        mutates ``default_weights`` or the regime override in place).

    Examples
    --------
    >>> flat = {"macro_regime": 45.0, "rsi2_mean_reversion": 10.0}
    >>> overrides = {"RECESSION": {"rsi2_mean_reversion": 0.0, "macro_regime": 60.0}}
    >>> resolve_regime_weights("RECESSION", overrides, flat)
    {'macro_regime': 60.0, 'rsi2_mean_reversion': 0.0}
    >>> resolve_regime_weights("RISK ON", overrides, flat)  # no match → defaults
    {'macro_regime': 45.0, 'rsi2_mean_reversion': 10.0}

    Task B4 — non-silent fallback
    ------------------------------
    When ``regime_weights`` is non-empty but ``market_regime`` is a
    *legitimate, recognized* regime string (one of
    ``CANONICAL_REGIMES``) with no matching key AND no ``"_default"``
    catch-all configured, this now logs a WARNING before falling back to
    ``default_weights`` — previously this was a fully silent fallback with no
    signal that the override dict simply doesn't cover the current regime.
    A ``market_regime`` value that is NOT a recognized regime string at all
    (e.g. empty string during startup, or a genuinely malformed macro DTO) is
    not itself flagged here — that is exactly what
    ``validate_signal_weight_config()`` catches on the *override dict's own
    keys*, independent of what regime is active on any given cycle.
    """
    if not regime_weights:
        return default_weights

    # Exact regime match first, then catch-all "_default"
    regime_override = regime_weights.get(market_regime) or regime_weights.get(_REGIME_DEFAULT_KEY)
    if not regime_override:
        if market_regime in CANONICAL_REGIMES:
            logger.warning(
                "resolve_regime_weights: REGIME_SIGNAL_WEIGHTS is configured but has "
                "no entry for the current regime %r and no %r catch-all — falling "
                "back to flat SIGNAL_WEIGHTS for this cycle.",
                market_regime, _REGIME_DEFAULT_KEY,
            )
        return default_weights

    # Merge: regime-specific values override defaults; unspecified keys keep defaults
    return {**default_weights, **regime_override}


class SignalAggregator:
    """Aggregates multiple signal module outputs using configured weights.

    Tier 2.1: weights are now resolved per-cycle from ``settings.REGIME_SIGNAL_WEIGHTS``
    so that mean-reversion modules can be boosted in RISK ON and suppressed in
    RECESSION/CREDIT EVENT without touching the flat default dict.  Pass
    ``weights`` explicitly only in unit tests that need to override the settings.

    Task B4: construction triggers ``validate_signal_weight_config()`` (once
    per process, memoized) so a mis-configured ``SIGNAL_WEIGHTS``/
    ``REGIME_SIGNAL_WEIGHTS`` in ``.env`` is flagged with a WARNING log at the
    earliest point the aggregator is actually used, rather than staying
    silent for the life of the process.
    """

    def __init__(self, registry: SignalRegistry, weights: Dict[str, float] = None):
        self.registry = registry
        # weights=None (every production caller): effective weights come from
        # the one resolver, signals.dynamic_weights.resolve_effective_weights()
        # -- regime-resolved SIGNAL_WEIGHTS, times the dynamic multipliers only
        # when DYNAMIC_SIGNAL_WEIGHTS_MODE == "on" (off/shadow: unchanged).
        # Explicit weights (unit tests) keep the plain regime resolution.
        self._explicit_weights = weights is not None
        self.weights = weights if weights is not None else settings.SIGNAL_WEIGHTS
        # The exact weights the most recent aggregate()/aggregate_vectorized()
        # call applied (StrategyEngine's Score_Components and the snapshot's
        # signal_weights_used read these, never a settings re-read).
        self.last_effective_weights: Optional[Dict[str, float]] = None
        # Non-finite guard bookkeeping for the most recent aggregate() /
        # aggregate_vectorized() call: ticker -> names of the modules whose
        # contribution was excluded as non-finite. Empty when none were.
        self.last_unavailable_scores: Dict[str, List[str]] = {}
        # Core-input coverage floor bookkeeping for the most recent call:
        # ticker -> names of its unmeasured core groups (floored tickers only).
        self.last_insufficient_data: Dict[str, List[str]] = {}
        # First-use validation (memoized inside validate_signal_weight_config
        # itself) — never raises; violations are logged as WARNINGs.
        try:
            validate_signal_weight_config(self.weights, settings.REGIME_SIGNAL_WEIGHTS)
        except Exception as exc:  # pragma: no cover — defensive; validator itself never raises
            logger.warning("SignalAggregator: signal weight config validation failed: %s", exc)

    def _resolve_weights(self, market_regime: Any) -> Dict[str, float]:
        """Effective weights for this call (and record them).

        Explicit weights: ``resolve_regime_weights`` exactly as before.
        Otherwise the dynamic-weights resolver over ``self.weights``; in
        ``off``/``shadow`` that returns the same regime-resolved dict. A
        resolver failure falls back to the plain regime resolution
        (CONSTRAINT #6), never to unweighted scoring.
        """
        if self._explicit_weights:
            weights = resolve_regime_weights(market_regime, settings.REGIME_SIGNAL_WEIGHTS, self.weights)
        else:
            try:
                from signals.dynamic_weights import resolve_effective_weights  # noqa: PLC0415

                weights, _info = resolve_effective_weights(market_regime, base_weights=self.weights)
            except Exception as exc:  # noqa: BLE001
                logger.warning("SignalAggregator: dynamic weight resolver failed (%s); regime weights used", exc)
                weights = resolve_regime_weights(market_regime, settings.REGIME_SIGNAL_WEIGHTS, self.weights)
        self.last_effective_weights = dict(weights)
        return weights

    def aggregate(
        self, row: pd.Series, context: SignalContext
    ) -> Tuple[float, List[str], List[str], List[str], Dict[str, SignalOutput], float]:
        """
        Computes all signals and aggregates their scores using the configured weights.

        Tier 2.1 change: effective weights are resolved once at call time via
        ``resolve_regime_weights()`` using ``context.macro.market_regime``.  When
        ``settings.REGIME_SIGNAL_WEIGHTS`` is empty (the default), this is a
        no-op dict lookup and the behavior is identical to pre-Tier-2.1.

        Returns a 6-tuple: ``(final_score, score_log, warnings, details, outputs,
        meta_label_composite)``.

        ``meta_label_composite`` is the geometric mean of ``meta_label_proba``
        across all *active* modules (i.e. those not suppressed by
        ``is_active_in_regime()``). Since all current modules default
        ``meta_label_proba=1.0``, this value is always 1.0 until Stage 4
        wires real meta-label probabilities. It is returned here so
        ``StrategyEngine`` can multiply the final Kelly Target by it without
        needing access to the raw ``outputs`` dict.

        Args:
            row: pandas Series representing indicators.
            context: SignalContext holding DTO objects.

        Returns:
            Tuple:
                - final_score (float): 0–100 aggregate score
                - score_log (List[str]): explanation lines
                - warnings (List[str]): WARNING-prefixed lines
                - details (List[str]): DETAIL-prefixed lines
                - outputs (Dict[str, SignalOutput]): raw per-module outputs
                - meta_label_composite (float): geometric mean of active
                  modules' meta_label_proba values (1.0 = no-op)
        """
        # Tier 2.1: resolve effective weights for the current macro regime.
        # Falls back to self.weights when REGIME_SIGNAL_WEIGHTS is empty (default).
        market_regime = getattr(context.macro, "market_regime", "")
        effective_weights = self._resolve_weights(market_regime)

        outputs = self.registry.compute_all(row, context)

        score = 50.0  # Base neutral score
        score_log: List[str] = []
        warnings: List[str] = []
        details: List[str] = []
        # Accumulate log(meta_label_proba) for the geometric-mean composite.
        # Only active modules (not suppressed by is_active_in_regime) contribute.
        meta_log_sum: float = 0.0
        meta_active_count: int = 0
        # Hard gate: True if any active module's MetaLabeler returned P < threshold.
        # When True, meta_label_composite is forced to 0.0 (position zeroed).
        meta_hard_gate: bool = False
        # True if a REGISTERED MetaLabeler failed / gave a non-finite value:
        # the composite is then unmeasured (NaN) -- see the module docstring.
        meta_unmeasured: bool = False

        meta_registry = _get_meta_registry()
        unavailable: List[str] = []

        for name, output in outputs.items():
            # Regime gate: a module that declares itself inactive this cycle
            # (e.g. RSI(2) mean reversion during RISK-OFF) contributes nothing —
            # neither its score nor its explanation lines are surfaced, and it
            # does NOT contribute to meta_label_composite (an inactive strategy
            # should not reduce the composite probability for a cycle it's
            # suppressed in).
            # Operator override: a module explicitly disabled via the GUI
            # Strategy Matrix (settings.DISABLED_SIGNAL_MODULES) is dropped here
            # just like a regime-gated module — no score contribution, no
            # meta_label_composite effect, and its explanation lines are not
            # surfaced. An empty disabled list reproduces the legacy behavior.
            if name in settings.DISABLED_SIGNAL_MODULES:
                continue

            module = self.registry.get(name)
            is_active, gate_failure = _regime_gate(module, name, context.macro)
            if not is_active:
                if gate_failure:
                    warnings.append(gate_failure)
                continue

            # Tier 2.1: use regime-resolved weight (may differ from self.weights[name])
            weight = effective_weights.get(name, 0.0)

            # Weighted contribution (clamped between -weight and +weight).
            # Non-finite guard: a NaN/None/inf score (or weight) is excluded
            # and contributes 0 -- never renormalized over the other modules
            # (see the module docstring). Without it max(0, min(100, nan))
            # below returned 100, a STRONG BUY made of a missing value.
            contrib = _weighted_contribution(output.score, weight)
            if contrib is None:
                unavailable.append(name)
                warnings.append(_score_unavailable_line(name, output.score, weight))
            else:
                score += contrib

            # Meta-label probability: prefer MetaLabelerRegistry over the
            # SignalOutput default (1.0 placeholder). If a MetaLabeler is
            # registered for this signal, query it with the current row features
            # plus the primary signal's own score (the meta-model conditions on
            # how confident the primary signal is). A signal with no view has
            # no pick to judge: its labeler stays out (_has_view).
            if meta_registry.has(name) and _has_view(output.score):
                try:
                    feat_row = pd.DataFrame([row.to_dict()])
                    feat_row["primary_score"] = output.score
                    mlp = meta_registry.get_proba(name, feat_row)
                except Exception as exc:
                    import logging as _logging
                    _logging.getLogger(__name__).warning(
                        "MetaLabelerRegistry.get_proba[%s] failed: %s — meta-label "
                        "composite unmeasured (new entries sized at 0).", name, exc
                    )
                    mlp = float("nan")

                # A failed or non-finite probability from a REGISTERED
                # labeler is unmeasured: the composite becomes NaN below
                # (it used to be 1.0, which bypassed the hard gate). The 1.0
                # here only keeps the log-sum finite; it is never reported.
                if _finite_float_or_none(mlp) is None:
                    warnings.append(_meta_inference_failed_line(name, mlp))
                    meta_unmeasured = True
                    mlp = 1.0

                # Hard gate: P < threshold → force composite to 0 (position zero)
                if mlp < settings.META_LABEL_MIN_CONFIDENCE:
                    meta_hard_gate = True
                    mlp = 0.0
            else:
                # No MetaLabeler registered for this signal yet (or it stays
                # out, see above): fall back to
                # the SignalOutput placeholder (default 1.0) — this is the
                # documented pre-Stage-4 behavior (see module docstring: "When
                # global_meta_registry is empty ... behavior is identical to
                # the pre-Stage-4 code"). Failing closed here instead would
                # silently zero the Kelly Target for every signal that has no
                # trained meta-labeler yet, which today is most of them — a
                # platform-wide sizing regression with no opt-in flag guarding
                # it. The hard gate below still fires once a MetaLabeler IS
                # registered for a signal and reports low confidence.
                # A non-finite placeholder (NaN already resolved to 1.0
                # here via min(); None used to raise) is 1.0, reported.
                _mlp_val = _finite_float_or_none(output.meta_label_proba)
                if _mlp_val is None:
                    warnings.append(_meta_unavailable_line(name, output.meta_label_proba))
                    mlp = 1.0
                else:
                    mlp = max(1e-9, min(1.0, _mlp_val))

            # Accumulate in log-space only when the hard gate has not triggered.
            # After a hard gate, we still finish the loop to collect score/log
            # lines, but further log accumulation is irrelevant.
            if not meta_hard_gate:
                meta_log_sum += math.log(max(1e-9, mlp))
            meta_active_count += 1

            # Parse explanation to extract score_log, warnings, and details
            if output.explanation:
                lines = output.explanation.strip().split("\n")
                for line in lines:
                    line = line.strip()
                    if line.startswith("WARNING:"):
                        warnings.append(line[len("WARNING:"):].strip())
                    elif line.startswith("DETAIL:"):
                        details.append(line[len("DETAIL:"):].strip())
                    else:
                        score_log.append(line)

        final_score = max(0.0, min(100.0, score))

        row_key = str(row.get("Symbol") or row.get("ticker") or "")

        # Core-input coverage floor (see CORE_COVERAGE_GROUPS). Same helper
        # as aggregate_vectorized(), on a one-row frame, so both paths floor
        # exactly the same tickers.
        self.last_insufficient_data = {}
        try:
            _floor = core_input_coverage(
                pd.DataFrame([dict(row.items())], index=[row_key]), self.registry, context.macro
            )
        except Exception as exc:  # noqa: BLE001 -- never crash scoring (CONSTRAINT #6)
            logger.warning("SignalAggregator.aggregate[%s]: coverage floor check failed: %s", row_key, exc)
            _floor = {}
        if row_key in _floor:
            _missing = _floor[row_key]
            _n_groups = len(_core_groups_applicable(self.registry, context.macro))
            _line = _insufficient_data_line(_missing, _n_groups, final_score)
            warnings.insert(0, _line)
            score_log.insert(0, _line)
            final_score = INSUFFICIENT_DATA_SCORE
            self.last_insufficient_data = {row_key: _missing}
        self.last_unavailable_scores = {row_key: unavailable} if unavailable else {}
        if unavailable:
            logger.warning(
                "SignalAggregator.aggregate[%s]: %d module score(s) unavailable "
                "(non-finite), each contributes 0: %s",
                row_key, len(unavailable), ", ".join(unavailable),
            )

        # Geometric mean of active module meta_label_proba values.
        # Hard gate overrides to exactly 0.0 when any signal fell below threshold.
        # When no modules were active (shouldn't happen in normal operation),
        # default to 1.0 (neutral) to avoid division-by-zero.
        # A registered meta-labeler that gave no usable probability leaves
        # the composite unmeasured (NaN); the hard gate still wins (0.0).
        if meta_hard_gate:
            meta_label_composite = 0.0
        elif meta_unmeasured:
            meta_label_composite = float("nan")
        elif meta_active_count > 0:
            meta_label_composite = math.exp(meta_log_sum / meta_active_count)
        else:
            meta_label_composite = 1.0

        return final_score, score_log, warnings, details, outputs, meta_label_composite

    def aggregate_vectorized(self, universe_df: pd.DataFrame, context: SignalContext) -> Dict[str, Tuple[float, List[str], List[str], List[str], Dict[str, SignalOutput], float]]:
        """
        Executes signal calculations and aggregations for all tickers simultaneously.

        This significantly reduces overhead compared to calling aggregate() per ticker
        in a loop.

        The weighted-score contribution and the meta-label composite (the two
        numeric quantities this method exists to batch) are computed with
        column-wise pandas/numpy ops across the whole universe — no per-ticker
        Python loop touches them. Building each ticker's ``SignalOutput``
        objects and parsing its free-text ``explanation`` into
        score_log/warnings/details lines is inherently row-shaped (distinct
        Python objects and per-string text parsing per ticker), so that part
        uses ``zip()`` over already-vectorized columns rather than
        ``.iterrows()``/``.itertuples()`` — matching this codebase's existing
        "vectorized mapping" idiom (see evaluation_engine.py's
        ``df.index.map(lambda idx: ...)`` write-back).

        Returns:
            Dict mapping ticker string to the standard 6-tuple returned by aggregate().
        """
        market_regime = getattr(context.macro, "market_regime", "")
        effective_weights = self._resolve_weights(market_regime)

        outputs = self.registry.compute_all_vectorized(universe_df, context)
        meta_registry = _get_meta_registry()

        final_scores = pd.Series(50.0, index=universe_df.index)

        score_logs: Dict[str, List[str]] = {ticker: [] for ticker in universe_df.index}
        warnings_map: Dict[str, List[str]] = {ticker: [] for ticker in universe_df.index}
        details_map: Dict[str, List[str]] = {ticker: [] for ticker in universe_df.index}
        per_ticker_outputs: Dict[str, Dict[str, SignalOutput]] = {
            ticker: {} for ticker in universe_df.index
        }

        # Per-module, per-ticker meta_label_proba (clamped to [1e-9, 1.0], the
        # same clamp `aggregate()` applies before its hard-gate/log-sum use) --
        # one column per module that survives the disabled/regime gate below.
        # Module-level gating (DISABLED_SIGNAL_MODULES / is_active_in_regime)
        # is identical for every ticker within a cycle, so the resulting
        # "active module count" is a single scalar shared across the whole
        # universe, not a per-ticker quantity -- this is what lets the
        # hard-gate/geometric-mean composite collapse to two matrix ops
        # instead of a per-ticker running accumulator.
        clamped_mlp_columns: Dict[str, pd.Series] = {}
        # Per module with a registered labeler: the rows it was asked about.
        asked_rows: Dict[str, np.ndarray] = {}
        unavailable_map: Dict[str, List[str]] = {}
        # Tickers for which a REGISTERED meta-labeler gave no usable
        # probability: their composite is NaN (unmeasured), as in aggregate().
        meta_unmeasured = pd.Series(False, index=universe_df.index)

        for name, df_out in outputs.items():
            # Finding 4 fix: gating (DISABLED_SIGNAL_MODULES / is_active_in_regime)
            # must match aggregate()'s row-wise contract exactly -- a gated
            # module's raw compute() output STILL lands in the returned
            # outputs dict for introspection (see StrategyEngine's
            # `outputs.get('regime_multiplier')` consumer, which would
            # otherwise silently see a neutral 1.0 multiplier whenever the
            # module happens to be gated on this path only). Only the
            # WEIGHTED score contribution and the meta-label composite input
            # stay conditional on the module passing both gates.
            is_disabled = name in settings.DISABLED_SIGNAL_MODULES
            module = self.registry.get(name)
            if is_disabled:
                # Disabled first, as in aggregate(): its gate is never called.
                is_regime_active, gate_failure = True, None
            else:
                is_regime_active, gate_failure = _regime_gate(module, name, context.macro)
            gated = is_disabled or not is_regime_active

            # `df_out['meta_label_proba']` already carries the SignalOutput
            # placeholder default (1.0) for every ticker when no MetaLabeler
            # is registered for `name` (see signals/base.py's vectorized
            # DataFrame construction) — matching the row-wise `aggregate()`
            # fallback above, not a fail-closed 0.0. This is also the raw
            # value used to build a GATED module's SignalOutput below, since
            # a gated module never reaches the MetaLabelerRegistry lookup
            # (mirroring aggregate(), which only ever queries the registry
            # after its own gating `continue`).
            mlp_raw = df_out.get('meta_label_proba', pd.Series(1.0, index=universe_df.index)).astype(float)

            # Tickers whose contribution from this module is excluded by the
            # non-finite guard (same rule as aggregate(); see module docstring).
            unavailable_tickers: set = set()
            weight = None
            # Tickers whose registered labeler gave no usable probability
            # for this module, and whether inference raised outright.
            meta_failed_tickers: set = set()
            meta_raised = False

            if not gated:
                weight = effective_weights.get(name, 0.0)

                # Non-finite guard: a NaN/None/inf score (or a non-finite
                # weight) contributes 0 instead of turning the ticker's final
                # score into NaN (which int(round()) in StrategyEngine then
                # raised on). Finite contributions are the same numbers as
                # before, summed in the same order; no renormalization.
                if _finite_float_or_none(weight) is None:
                    contribs = pd.Series(np.nan, index=df_out.index)
                else:
                    contribs = pd.to_numeric(df_out['score'], errors='coerce') * weight
                finite = np.isfinite(contribs.astype(float))
                if not bool(finite.all()):
                    unavailable_tickers = set(contribs.index[~finite])
                    contribs = contribs.where(finite, 0.0)
                final_scores += contribs

                # Vectorize Meta Label Proba
                # Rows whose score is a pick to judge (_has_view); the
                # labeler stays out of the rest.
                registered = meta_registry.has(name)
                asked = df_out['score'].map(_has_view).to_numpy(dtype=bool) & registered
                if asked.any():
                    asked_rows[name] = asked
                    try:
                        feat_df = universe_df[asked].copy()
                        feat_df["primary_score"] = df_out['score'].to_numpy()[asked]
                        labeler = meta_registry._labelers.get(name)
                        if labeler:
                            mlps = np.asarray(labeler.predict_proba(feat_df), dtype=float)
                            mlp_raw = mlp_raw.copy()
                            mlp_raw[asked] = mlps
                    except Exception as exc:
                        logger.warning(
                            "MetaLabelerRegistry vectorized predict failed: %s — meta-label "
                            "composite unmeasured (new entries sized at 0).", exc
                        )
                        meta_raised = True

                mlp_finite = np.isfinite(mlp_raw)
                if registered:
                    # A registered labeler that raised, or gave a non-finite
                    # value, leaves the composite unmeasured (NaN), as in
                    # aggregate(). The 1.0 below only keeps the log-sum finite.
                    failed = pd.Series(
                        asked & (meta_raised | ~mlp_finite.to_numpy()), index=universe_df.index
                    )
                    meta_failed_tickers = set(failed.index[failed])
                    meta_unmeasured = meta_unmeasured | failed
                # Otherwise (no labeler registered) a non-finite placeholder
                # is 1.0 (no meta-label information), as in aggregate().
                clamped_mlp_columns[name] = mlp_raw.where(mlp_finite, 1.0).clip(lower=1e-9, upper=1.0)
                if meta_raised:
                    clamped_mlp_columns[name] = clamped_mlp_columns[name].mask(asked, 1.0)

            # Per-ticker SignalOutput construction happens for EVERY module,
            # regardless of gating -- matching aggregate()'s unconditional
            # `outputs = self.registry.compute_all(...)` contract (Finding 4).
            # `out_obj.meta_label_proba` stores the RAW (unclamped) value —
            # matching `aggregate()`'s single-row path, which stores
            # `float(mlp_val)` before ever computing its clamped `mlp` local.
            for ticker, score_val, conf_val, expl_val, mlp_val in zip(
                df_out.index,
                df_out['score'],
                df_out['confidence'],
                df_out['explanation'],
                mlp_raw,
            ):
                out_obj = SignalOutput(
                    # _float_or_nan == float() for every number; a None used
                    # to raise here and fail the whole universe's batch.
                    score=_float_or_nan(score_val),
                    confidence=_float_or_nan(conf_val),
                    explanation=str(expl_val),
                    meta_label_proba=float(mlp_val),
                )
                per_ticker_outputs[ticker][name] = out_obj

                # A gated module's explanation lines are not surfaced in
                # score_log/warnings/details -- matching aggregate(), which
                # only parses `output.explanation` after its own gating
                # `continue`.
                if gated:
                    if gate_failure:
                        warnings_map[ticker].append(gate_failure)
                    continue

                # Same order as aggregate(): the guard's own lines first,
                # then the module's explanation lines.
                if ticker in unavailable_tickers:
                    unavailable_map.setdefault(ticker, []).append(name)
                    warnings_map[ticker].append(_score_unavailable_line(name, score_val, weight))
                if ticker in meta_failed_tickers:
                    warnings_map[ticker].append(_meta_inference_failed_line(
                        name, float("nan") if meta_raised else mlp_val,
                    ))
                elif not math.isfinite(out_obj.meta_label_proba):
                    warnings_map[ticker].append(_meta_unavailable_line(name, mlp_val))

                if out_obj.explanation:
                    lines = out_obj.explanation.strip().split("\n")
                    for line in lines:
                        line = line.strip()
                        if line.startswith("WARNING:"):
                            warnings_map[ticker].append(line[len("WARNING:"):].strip())
                        elif line.startswith("DETAIL:"):
                            details_map[ticker].append(line[len("DETAIL:"):].strip())
                        else:
                            score_logs[ticker].append(line)

        final_scores = final_scores.clip(lower=0.0, upper=100.0)

        # Core-input coverage floor (see CORE_COVERAGE_GROUPS) -- the same
        # helper aggregate() uses, applied column-wise to the universe.
        try:
            insufficient = core_input_coverage(universe_df, self.registry, context.macro)
        except Exception as exc:  # noqa: BLE001 -- never crash scoring (CONSTRAINT #6)
            logger.warning("SignalAggregator.aggregate_vectorized: coverage floor check failed: %s", exc)
            insufficient = {}
        if insufficient:
            n_groups = len(_core_groups_applicable(self.registry, context.macro))
            for ticker, missing in insufficient.items():
                line = _insufficient_data_line(missing, n_groups, float(final_scores.at[ticker]))
                warnings_map[ticker].insert(0, line)
                score_logs[ticker].insert(0, line)
            floored_mask = universe_df.index.isin(list(insufficient.keys()))
            final_scores = final_scores.where(~floored_mask, INSUFFICIENT_DATA_SCORE)
            logger.warning(
                "SignalAggregator.aggregate_vectorized: %d ticker(s) held at %s "
                "(fewer than %.0f%% of core technical inputs measured): %s",
                len(insufficient), INSUFFICIENT_DATA_TEXT,
                MIN_CORE_COVERAGE_FRACTION * 100, ", ".join(map(str, insufficient)),
            )
        self.last_insufficient_data = insufficient

        self.last_unavailable_scores = unavailable_map
        if unavailable_map:
            per_module: Dict[str, int] = {}
            for names in unavailable_map.values():
                for n in names:
                    per_module[n] = per_module.get(n, 0) + 1
            logger.warning(
                "SignalAggregator.aggregate_vectorized: non-finite module scores "
                "excluded (each contributes 0) for %d ticker(s); per module: %s",
                len(unavailable_map),
                ", ".join(f"{n}={c}" for n, c in sorted(per_module.items())),
            )

        # Vectorized meta-label composite (replaces the old per-ticker
        # meta_log_sum/meta_active_count/meta_hard_gate running accumulator):
        #   - hard gate: True for a ticker if ANY active module WITH A REGISTERED
        #     labeler has a clamped mlp below the confidence threshold --
        #     `.any(axis=1)` (matches aggregate()).
        #   - geometric mean: exp(mean(log(mlp))) across active modules --
        #     `.sum(axis=1)` divided by the (cycle-wide-constant) active count.
        # A hard-gated ticker's log-sum is computed the same as everyone
        # else's, which is safe: the branch below discards it (forces 0.0)
        # exactly as `aggregate()` does regardless of the partial sum its own
        # early-exit would have accumulated.
        n_active = len(clamped_mlp_columns)
        if n_active > 0:
            mlp_df = pd.DataFrame(clamped_mlp_columns, index=universe_df.index)
            # Only a module with a REGISTERED labeler is hard-gated, as in
            # aggregate(): an unregistered module's SignalOutput placeholder
            # proba is not a labeler's confidence (it still enters the
            # geometric mean below, clamped, as in aggregate()). The same
            # goes for a row the labeler stayed out of.
            hard_gate = np.zeros(len(mlp_df), dtype=bool)
            for name, asked in asked_rows.items():
                hard_gate |= asked & (mlp_df[name] < settings.META_LABEL_MIN_CONFIDENCE).to_numpy()
            log_sum = np.log(mlp_df).sum(axis=1)
            meta_composite = pd.Series(
                np.where(
                    hard_gate, 0.0,
                    np.where(meta_unmeasured.to_numpy(), np.nan, np.exp(log_sum / n_active)),
                ),
                index=universe_df.index,
            )
        else:
            meta_composite = pd.Series(1.0, index=universe_df.index)

        result_dict = {}
        for ticker in universe_df.index:
            result_dict[ticker] = (
                float(final_scores.at[ticker]),
                score_logs[ticker],
                warnings_map[ticker],
                details_map[ticker],
                per_ticker_outputs[ticker],
                float(meta_composite.at[ticker]),
            )

        return result_dict
