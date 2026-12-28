"""
InvestYo Quant Platform - Position Sizing Decision Pipeline
===============================================================
Unifies the previously-scattered sizing clamps (the HMM regime multiplier
composition, the meta-label composite, and the ``settings.MAX_POSITION_WEIGHT``
single-name ceiling) into ONE ordered, auditable pipeline, plus a new
portfolio-level gross-exposure cap. Adds guardrail telemetry
(``was_capped`` / ``binding_constraint``) that did not exist anywhere in the
codebase before this module.

Design notes
------------
* **Does not reimplement per-name sizing math.** ``sizing/kelly.py`` and
  ``sizing/vol_target.py`` remain the single source of truth for the Kelly /
  volatility-target formulas themselves. This module only composes their
  *already-computed* outputs with the regime/meta-label multipliers and the
  configured ceilings, and reports which ceiling (if any) bound.
* **``StrategyEngine._calculate_kelly_sizing`` is unchanged.** Its own
  ``settings.MAX_POSITION_WEIGHT`` clamp on the raw per-symbol weight is a
  directly-tested contract (``tests/test_kelly_no_history.py``,
  ``tests/test_kelly_order_sizing.py``, ``Gravity AI Review Suite.py`` step 16
  call ``engine._calculate_kelly_sizing(...)`` standalone and assert the clamp
  fires). ``size_position()`` picks up from that already-clamped
  ``pre_regime_weight`` -- exactly the value ``evaluate_security`` used to
  compose inline at strategy_engine.py:405-408 -- and re-clamps once more
  after composing the regime/meta multipliers, matching today's numeric
  contract exactly while consolidating the orchestration into one function
  the rest of the codebase (advisory path, audits, GUI) can call instead of
  re-deriving the clamp arithmetic locally.
* **``was_capped`` / ``binding_constraint`` are reserved for hard ceilings**
  (the raw formula's own cap, ``MAX_POSITION_WEIGHT``, the portfolio gross
  cap, and cap-aware escalation) -- NOT for the continuous HMM regime
  derating. ``regime_multiplier`` is already surfaced as its own float
  (unchanged from today's ``Regime_Multiplier`` column) so no information is
  lost; folding a routine regime<1.0 cycle into "was_capped" would make the
  guardrail fire on almost every risk-off day and drown out genuine ceiling
  events in the audit log / alerting (see
  ``sizing/cap_audit_store.py`` and the
  ``settings.SIZING_CAP_ALERT_THRESHOLD_PCT`` alert wired in
  ``pipeline/production_steps.py``, via ``observability.alerts.send_alert``).
* **Pure / no IO.** Escalation is driven by an optional ``CapEventSummary``
  the caller supplies (typically read from ``sizing/cap_audit_store.py``);
  this module never touches the database itself, consistent with this
  repo's DI conventions.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

import pandas as pd

from sizing.vol_target import portfolio_vol_target

logger = logging.getLogger(__name__)

# Binding-constraint string constants. Kept as plain strings (not an Enum) so
# they serialize directly into dashboard_df / JSON / SQLite without a codec,
# matching the existing ``sizing_path_tag`` convention in sizing/kelly.py.
KELLY_CAP = "kelly_cap"
VOL_TARGET_LEVERAGE = "vol_target_leverage"
MAX_POSITION_WEIGHT_CONSTRAINT = "max_position_weight"
PORTFOLIO_GROSS = "portfolio_gross"
ESCALATION = "escalation"
# The cold-start vol-target fallback capped at KELLY_CAP (2026-11-23). Reported
# as the binding constraint, but NOT a ``was_capped`` event: below
# MIN_TRADES_REQUIRED it binds for nearly every name on every cycle by design,
# so counting it would trip the cap-aware escalation (halving weights already
# at the cap) and the capped-fraction alert every cycle -- the same reason the
# regime derating is excluded.
COLD_START_KELLY_CAP = "cold_start_kelly_cap"

# The binding constraints that are ONE asset's own ceiling: the only ones that
# feed the cap-escalation streak (the cycle-wide PORTFOLIO_GROSS scalar does not).
PER_NAME_CAP_CONSTRAINTS = frozenset({KELLY_CAP, VOL_TARGET_LEVERAGE, MAX_POSITION_WEIGHT_CONSTRAINT})
_ESCALATION_PREFIX = ESCALATION + ":"


def escalation_binding(pre_binding: Optional[str]) -> str:
    """Binding label of an escalated row (escalation latch, operator 2026-12-03).

    ``escalation:<per-name ceiling>`` when a per-name ceiling still bound before
    the halving (the latch: the streak keeps counting the row), else plain
    ``escalation`` (no per-name evidence: the streak is released). The longest
    label, ``escalation:vol_target_leverage`` (30 chars), fits the audit
    table's ``String(40)`` column."""
    if isinstance(pre_binding, str) and pre_binding in PER_NAME_CAP_CONSTRAINTS:
        return _ESCALATION_PREFIX + pre_binding
    return ESCALATION


def per_name_binding_of(binding: Any) -> Optional[str]:
    """The per-name ceiling a binding label stands for: a plain per-name
    binding or ``escalation:<per-name>``; ``None`` for anything else (plain
    ``escalation``, ``portfolio_gross``, ``cold_start_kelly_cap``, empty, NaN,
    non-strings)."""
    if not isinstance(binding, str):
        return None
    name = binding.strip()
    if name.startswith(_ESCALATION_PREFIX):
        name = name[len(_ESCALATION_PREFIX):]
    return name if name in PER_NAME_CAP_CONSTRAINTS else None

# Names of the risk-opinion inputs that can be unmeasured (``SizingDecision.
# unmeasured_inputs``). Not hard ceilings: an unmeasured input zeroes the
# weight but never sets ``was_capped`` (see ``size_position``).
REGIME_MULTIPLIER_INPUT = "regime_multiplier"
META_LABEL_INPUT = "meta_label_composite"


def _is_measured(value: object) -> bool:
    """True for a finite number (a None/NaN/inf/non-number is unmeasured)."""
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _is_usable_ceiling(value: object) -> bool:
    """True for a ceiling that can bound a weight: a non-NaN number >= 0.

    ``+inf`` is usable and means "no cap" (``min(v, inf)`` is ``v``), as it
    always has. NaN, a negative number (incl. ``-inf``), None or a non-number
    is unusable: ``min(v, nan)`` is ``v``, so a NaN ceiling would silently
    disable the clamp, and a negative one would flip signs.
    """
    if value is None or isinstance(value, bool):
        return False
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    return not math.isnan(f) and f >= 0.0


@dataclass(frozen=True)
class CapEventSummary:
    """Recent cap-history for one (symbol, strategy_id) pair, read by the
    caller from ``sizing/cap_audit_store.py`` and passed into
    ``size_position()`` to drive the cap-aware escalation rule.

    Parameters
    ----------
    consecutive_capped_cycles : int
        Number of consecutive prior cycles in which this name's sizing was
        capped by ANY hard constraint (see module docstring). 0 if the most
        recent cycle was not capped, or no history exists.
    last_binding_constraint : str or None
        The ``binding_constraint`` value from the most recent capped cycle,
        for diagnostic logging only.
    """

    consecutive_capped_cycles: int
    last_binding_constraint: Optional[str] = None


@dataclass(frozen=True)
class SizingDecision:
    """The full, auditable result of composing one symbol's sizing weight.

    ``final_weight`` is what callers should use as the position weight (the
    same value historically surfaced as ``"Kelly Target"`` /
    ``Kelly_Target_Post_Regime``). Every other field exists so the decision
    is explainable after the fact -- to a GUI panel, the Sheet, the audit
    log, or an operator asking "why is this name only sized at 2%?".
    """

    raw_weight: float
    pre_regime_weight: float
    regime_multiplier: float
    meta_label_composite: float
    final_weight: float
    path_tag: str
    binding_constraint: Optional[str]
    was_capped: bool
    constraints_applied: Tuple[str, ...] = field(default_factory=tuple)
    escalation_applied: bool = False
    # Risk-opinion inputs (REGIME_MULTIPLIER_INPUT / META_LABEL_INPUT) that
    # were unmeasured this cycle; non-empty means final_weight is 0.0.
    unmeasured_inputs: Tuple[str, ...] = field(default_factory=tuple)


def detect_raw_cap_binding(
    path_tag: str,
    raw_weight: float,
    kelly_cap: float,
    max_leverage: float,
    epsilon: float = 1e-9,
) -> Optional[str]:
    """Reports whether a per-symbol sizing formula's OWN cap saturated.

    Public (not just ``size_position()``'s internal helper) so any sizing
    path -- e.g. ``engine.advisory``'s own, deliberately-decoupled
    ``_compute_kelly_sizing_detailed()`` -- can detect the same class of
    event without re-deriving this comparison itself (CONSTRAINT #7).

    This never re-derives the Kelly / vol-target math -- it only compares the
    already-computed ``raw_weight`` against the known cap constant for the
    path that produced it (identified via ``path_tag``, the same string
    ``sizing/kelly.py`` already returns). A one-sided detector: the
    vol-target fallback's cold-start scale-in (see
    ``kelly_sizing_for_strategy``) means a scaled-in weight will usually sit
    below ``max_leverage`` even when the underlying formula would otherwise
    saturate -- this function only flags TRUE saturation (scale-in == 1.0),
    never a false positive from a ramped-in weight.
    """
    if raw_weight is None:
        return None
    if path_tag.startswith("aggregate_kelly") or path_tag.startswith("bootstrap_kelly_5th_pct"):
        if raw_weight >= kelly_cap - epsilon:
            return KELLY_CAP
    elif path_tag.startswith(("vol_target_fallback", "vol_target_postcut_ramp")):
        # The cold-start / post-cutover fallbacks cap at KELLY_CAP since
        # 2026-11-23 and say so in their tag (sizing/vol_target.py::
        # KELLY_CAP_TAG_SUFFIX). Read the tag rather than compare against
        # ``kelly_cap``: the tag is set by the function that applied the cap,
        # whichever cap it was (advisory's own vol-target path, through the same
        # cold_start_vol_target_weight since 2026-11-25, caps at its
        # CONFIG["kelly_cap"], not settings.KELLY_CAP).
        from sizing.vol_target import KELLY_CAP_TAG_SUFFIX
        if KELLY_CAP_TAG_SUFFIX in path_tag:
            return COLD_START_KELLY_CAP
        if raw_weight >= max_leverage - epsilon:
            return VOL_TARGET_LEVERAGE
    return None


def clamp_with_binding(
    value: float,
    ceiling: float,
    constraint_name: str,
    epsilon: float = 1e-9,
) -> Tuple[float, Optional[str]]:
    """Clamps ``value`` to ``[0.0, ceiling]``, reporting ``constraint_name``
    iff the ceiling actually bound (``value`` exceeded it).

    Public so every sizing path applying a single-name ceiling -- both
    ``size_position()``'s own MAX_POSITION_WEIGHT re-clamp and
    ``engine.advisory``'s independent ``CONFIG["max_single_position_pct"]``
    clamp -- shares this one comparison instead of each hand-rolling
    ``max(0.0, min(value, ceiling))`` plus its own binding check
    (CONSTRAINT #7).

    A NaN ``value`` (an honestly-unavailable upstream weight, e.g.
    CLAUDE.md's documented convention for "not computed" sizing inputs)
    is passed straight through as NaN, with ``bound=None`` -- NEVER silently
    clamped to a fabricated ``0.0`` "not capped" result (CONSTRAINT #4). Two
    Python comparison quirks would otherwise produce exactly that fabricated
    zero here: ``min(nan, ceiling)`` returns ``nan`` (since ``ceiling < nan``
    is False), but ``max(0.0, nan)`` then returns ``0.0`` (since ``nan > 0.0``
    is also False) -- collapsing an honest "unknown" into a plausible-looking
    "sized to zero, nothing bound" telemetry claim that a reader would
    mistake for a real sizing decision. ``size_position`` never passes NaN
    here: an unmeasured regime multiplier or meta-label composite (both NaN
    since 2026-11) is resolved to a 0.0 new-entry weight before this clamp
    -- this guard is defense-in-depth for this shared, reusable helper.
    """
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return float("nan"), None
    # A NaN or negative ceiling (e.g. MAX_POSITION_WEIGHT=nan from a settings
    # write) would disable the clamp: min(value, nan) is `value`. An unusable
    # ceiling fails closed to 0.0 and is reported as the binding constraint.
    # +inf still means "no cap".
    if not _is_usable_ceiling(ceiling):
        logger.warning("clamp_with_binding: %s ceiling %r is unusable; weight 0.0.",
                       constraint_name, ceiling)
        return 0.0, constraint_name
    clamped = max(0.0, min(value, ceiling))
    bound = constraint_name if value > ceiling + epsilon else None
    return clamped, bound


def size_position(
    pre_regime_weight: float,
    *,
    regime_multiplier: Optional[float] = 1.0,
    meta_label_composite: Optional[float] = 1.0,
    max_position_weight: float,
    path_tag: str = "",
    raw_weight: Optional[float] = None,
    kelly_cap: Optional[float] = None,
    max_leverage: Optional[float] = None,
    recent_cap_events: Optional[CapEventSummary] = None,
    escalation_threshold: Optional[int] = None,
    escalation_factor: Optional[float] = None,
    epsilon: float = 1e-9,
) -> SizingDecision:
    """The single ordered sizing-composition pipeline (per symbol, per cycle).

    Pipeline order
    --------------
    1. (Informational) Did the per-symbol raw formula's own cap (``KELLY_CAP``
       or the vol-target fallback's ``MAX_LEVERAGE``) saturate upstream, in
       whatever produced ``pre_regime_weight``? Detected via ``path_tag`` +
       ``raw_weight`` if supplied.
    2. Did ``StrategyEngine._calculate_kelly_sizing``'s own
       ``MAX_POSITION_WEIGHT`` clamp already bind (``pre_regime_weight`` sits
       at the ceiling despite a larger ``raw_weight``)?
    3. Compose:
       ``pre_regime_weight * regime_multiplier * meta_label_composite``, then
       clamp to ``[0.0, max_position_weight]`` again (a no-op in the common
       case where both multipliers are <= 1.0, since step 2 already clamped
       ``pre_regime_weight``; guarded regardless for safety).
    4. (Optional) Cap-aware escalation: if ``recent_cap_events`` shows this
       name has been capped for >= ``escalation_threshold`` consecutive
       cycles, down-weight by ``escalation_factor``.

    A caller sizing a whole cycle's universe should follow this with
    ``apply_portfolio_gross_cap()`` across all symbols' ``final_weight``
    values -- that step is deliberately NOT inside this function since it
    needs every name in the cycle at once, not one symbol in isolation.

    Parameters
    ----------
    pre_regime_weight : float
        The already-``MAX_POSITION_WEIGHT``-clamped output of
        ``StrategyEngine._calculate_kelly_sizing`` (today's
        ``Kelly_Target_Pre_Regime``).
    regime_multiplier : float or None
        HMM risk-on-probability second opinion (``signals/regime_multiplier.py``);
        1.0 = neutral/no-op. None/NaN = unmeasured (the HMM did not run):
        the weight is 0.0 (see "Unmeasured risk inputs" below).
    meta_label_composite : float or None
        Stage 4 meta-label geometric mean; 1.0 = neutral (no MetaLabeler
        registered), 0.0 = hard gate, None/NaN = a registered MetaLabeler was
        missing an input or its inference failed (unmeasured): the weight is 0.0.
    max_position_weight : float
        ``settings.MAX_POSITION_WEIGHT``.
    path_tag : str
        The ``sizing_path_tag`` from ``_calculate_kelly_sizing`` (e.g.
        ``"aggregate_kelly"``, ``"vol_target_fallback(...)"``). Used only for
        the informational raw-cap detection in step 1; safe to omit.
    raw_weight : float or None
        The PRE-``MAX_POSITION_WEIGHT``-clamp weight (i.e. what
        ``_raw_kelly_or_vol_target_sizing`` returned before
        ``_calculate_kelly_sizing``'s clamp). Needed for step 1 and step 2
        detection; omit if unavailable -- detection degrades to "unknown"
        (``binding_constraint`` stays unset for those steps) rather than
        guessing.
    kelly_cap, max_leverage : float or None
        ``settings.KELLY_CAP`` / ``settings.MAX_LEVERAGE``, needed for step 1.
    recent_cap_events : CapEventSummary or None
        Recent cap history for this (symbol, strategy) pair; enables step 4.
    escalation_threshold : int or None
        ``settings.SIZING_CAP_ESCALATION_THRESHOLD_CYCLES``.
    escalation_factor : float or None
        ``settings.SIZING_CAP_ESCALATION_FACTOR`` (e.g. 0.5 = half-weight).

    Unmeasured risk inputs (operator decision, 2026-11)
    ---------------------------------------------------
    The weight this returns sizes NEW entries only (exits close the held
    quantity and never read it). When ``regime_multiplier`` or
    ``meta_label_composite`` is unmeasured (None/NaN/inf), ``final_weight``
    is 0.0 and ``unmeasured_inputs`` names the missing input(s) -- a missing
    risk opinion is not a "yes". It used to be read as 1.0, i.e. full size.
    This is not a hard ceiling, so ``was_capped`` / ``binding_constraint``
    stay as the ceilings left them (no false cap events for the audit log,
    the cap alert or cap-aware escalation).

    Returns
    -------
    SizingDecision
    """
    constraints: list = []
    binding: Optional[str] = None
    unmeasured = tuple(
        name for name, value in (
            (REGIME_MULTIPLIER_INPUT, regime_multiplier),
            (META_LABEL_INPUT, meta_label_composite),
        ) if not _is_measured(value)
    )

    # Step 1: informational -- did the raw per-symbol formula's own cap bind?
    if raw_weight is not None and kelly_cap is not None and max_leverage is not None:
        raw_cap_hit = detect_raw_cap_binding(path_tag, raw_weight, kelly_cap, max_leverage, epsilon)
        if raw_cap_hit:
            constraints.append(raw_cap_hit)
            binding = raw_cap_hit

    # Step 2: did _calculate_kelly_sizing's own MAX_POSITION_WEIGHT clamp bind?
    if (
        raw_weight is not None
        and raw_weight > max_position_weight + epsilon
        and pre_regime_weight >= max_position_weight - epsilon
    ):
        if MAX_POSITION_WEIGHT_CONSTRAINT not in constraints:
            constraints.append(MAX_POSITION_WEIGHT_CONSTRAINT)
        binding = MAX_POSITION_WEIGHT_CONSTRAINT

    # Step 3: compose regime x meta-label, re-clamp. (An ETF-transmission
    # derate multiplied in here too until 2026-09; it was always 1.0 in live
    # use and was removed with the archived ETF feature in step 4f.)
    if unmeasured:
        # Fail closed for new entries: an unmeasured risk opinion sizes at 0.
        final_weight = 0.0
        logger.info(
            "size_position: %s unmeasured -> new-entry weight 0.0 (pre-regime weight %.6f).",
            " and ".join(unmeasured), pre_regime_weight,
        )
    else:
        composed = pre_regime_weight * float(regime_multiplier) * float(meta_label_composite)
        final_weight, composed_bound = clamp_with_binding(
            composed, max_position_weight, MAX_POSITION_WEIGHT_CONSTRAINT, epsilon
        )
        if composed_bound:
            if composed_bound not in constraints:
                constraints.append(composed_bound)
            binding = composed_bound

    # The cold-start KELLY_CAP is a deliberate, near-universal ceiling, not a
    # guardrail event (see COLD_START_KELLY_CAP): reported, never was_capped.
    was_capped = binding is not None and binding != COLD_START_KELLY_CAP

    # Step 4: cap-aware escalation (opt-in; caller supplies recent cap history).
    escalation_applied = False
    if (
        recent_cap_events is not None
        and escalation_threshold is not None
        and escalation_factor is not None
        and recent_cap_events.consecutive_capped_cycles >= escalation_threshold
    ):
        escalated = max(0.0, final_weight * escalation_factor)
        if escalated < final_weight - epsilon:
            final_weight = escalated
            constraints.append(ESCALATION)
            # Latch (operator 2026-12-03): carry the pre-escalation per-name
            # ceiling in the label, so the streak keeps counting this row while
            # that ceiling still binds and releases on the first cycle it does
            # not (plain ``escalation``).
            binding = escalation_binding(binding)
            # ``was_capped`` deliberately stays the PRE-escalation capped state
            # (sw075, 2026-11). The audit log records ``was_capped`` and
            # ``CapAuditStore.get_consecutive_capped_cycles`` counts it, so
            # marking the escalation's own reduction as a cap event made the
            # escalation feed its own streak: a name kept being halved every
            # cycle after the original cap had stopped binding. The
            # escalation is still visible as ``binding_constraint`` starting
            # with ``escalation`` / ``escalation_applied``.
            escalation_applied = True
            logger.info(
                "size_position: escalation applied (consecutive_capped_cycles=%d >= "
                "threshold=%d) -> weight scaled by %.3f to %.6f.",
                recent_cap_events.consecutive_capped_cycles, escalation_threshold,
                escalation_factor, final_weight,
            )

    return SizingDecision(
        raw_weight=raw_weight if raw_weight is not None else pre_regime_weight,
        pre_regime_weight=pre_regime_weight,
        regime_multiplier=regime_multiplier,
        meta_label_composite=meta_label_composite,
        final_weight=final_weight,
        path_tag=path_tag,
        binding_constraint=binding,
        was_capped=was_capped,
        constraints_applied=tuple(constraints),
        escalation_applied=escalation_applied,
        unmeasured_inputs=unmeasured,
    )


@dataclass(frozen=True)
class PortfolioCapResult:
    """Result of applying the portfolio-level gross-exposure cap across one
    cycle's universe of already per-name-sized weights."""

    scaled_weights: Dict[str, float]
    scale_factor: float
    was_capped: bool
    binding_constraint: Optional[str]
    method: str


def apply_portfolio_gross_cap(
    per_name_weights: Dict[str, float],
    *,
    max_gross: float,
    cov_matrix: Optional[pd.DataFrame] = None,
    target_vol: Optional[float] = None,
    epsilon: float = 1e-9,
) -> PortfolioCapResult:
    """Scales a cycle's per-name sizing weights so aggregate exposure respects
    ``max_gross`` -- the new portfolio-level constraint layered on top of the
    existing per-name-only caps.

    Reuses (does not reimplement) ``sizing.vol_target.portfolio_vol_target``
    when a covariance matrix is available -- the risk-aware path, scaling by
    ``target_vol / sqrt(w^T Sigma w)`` capped at ``min(max_gross, 1.0)`` (see
    "Reduction-only guarantee" below for why the extra 1.0). Falls back to
    a simple sum-of-|weight| gross-exposure scalar when no covariance matrix
    is supplied (the common case -- most callers won't have a full
    cross-sectional covariance estimate on hand every cycle). Both paths
    apply exactly ONE uniform scalar across every name, preserving relative
    weights -- the same design ``portfolio_vol_target`` already uses, so this
    function is a thin dispatcher, not a second implementation.

    Parameters
    ----------
    per_name_weights : dict[str, float]
        This cycle's final (post ``size_position``) weight per symbol.
    max_gross : float
        ``settings.MAX_PORTFOLIO_GROSS`` -- either the volatility-target
        ``max_leverage`` ceiling (cov-matrix path, itself further bounded by
        1.0 -- see "Reduction-only guarantee") or the raw gross-exposure
        ceiling (sum-of-|weight| fallback path).
    cov_matrix : pd.DataFrame or None
        Covariance matrix of asset returns, computed strictly from data prior
        to the current bar (caller's responsibility -- this function performs
        no lookahead checks itself, matching ``portfolio_vol_target``'s own
        contract). None selects the sum-of-|weight| fallback.
    target_vol : float or None
        Required alongside ``cov_matrix`` to use the risk-aware path.

    Returns
    -------
    PortfolioCapResult
        ``was_capped=True`` / ``binding_constraint="portfolio_gross"`` iff the
        single scalar applied is strictly less than 1.0.

    Reduction-only guarantee
    ------------------------
    This function is a **cap**: both paths may only ever REDUCE the cycle's
    exposure, never increase it. The sum-of-|weight| fallback has always
    enforced that itself (``min(1.0, max_gross / gross)``); the cov-matrix
    path did not. ``portfolio_vol_target``'s scalar is
    ``target_vol / sqrt(w' Sigma w)`` bounded only by its ``max_leverage``
    argument -- which this function passes ``max_gross``
    (``settings.MAX_PORTFOLIO_GROSS``, default ``3.0``) -- so a low-volatility
    book would have been levered UP by as much as ``max_gross``, and a
    degenerate or non-PSD covariance matrix (``portfolio_vol <= 0`` or NaN)
    saturates that scalar at ``max_leverage`` outright, levering the whole
    book up on a bad risk estimate. Either case would have been reported as
    ``was_capped=False`` / ``binding_constraint=None``, since that telemetry
    only fires on a scalar strictly BELOW 1.0 -- a "cap" silently doing the
    opposite of capping. The cov path therefore bounds the ceiling it hands
    to ``portfolio_vol_target`` at ``min(max_gross, 1.0)``.

    The guard lives HERE rather than in ``sizing.vol_target.portfolio_vol_target``
    deliberately. That function is a volatility *targeting* primitive: scaling
    a book UP toward a target vol is legitimate, documented behavior for its
    own callers (and its ``max_leverage`` parameter exists precisely to bound
    that upside), so hard-clamping it at 1.0 would break its contract and its
    other callers. Only ``apply_portfolio_gross_cap`` promises a *cap*, so
    only ``apply_portfolio_gross_cap`` enforces one.

    Non-finite (NaN/inf) weights
    ----------------------------
    A symbol whose sizing could not be computed this cycle is an honest NaN
    (CONSTRAINT #4), never a fabricated number -- but the naive
    ``sum(abs(w) for w in per_name_weights.values())`` gross computation is
    NaN-poisoned by even ONE such entry: the resulting ``gross`` is NaN,
    and ``min(1.0, max_gross / gross)`` then evaluates to exactly ``1.0``
    (a Python comparison quirk -- ``x < 1.0`` is False whenever ``x`` is
    NaN, so ``min`` keeps its first argument), silently turning this hard,
    always-on portfolio-wide risk ceiling into a total no-op for the WHOLE
    cycle -- indistinguishable from "genuinely under cap" in the returned
    ``was_capped=False`` telemetry, with no exception raised and no warning
    logged. A single dead-lettered or otherwise-unsizable name would
    therefore silently suspend gross-exposure capping for every OTHER name
    in the same cycle. Non-finite entries are excluded from the gross sum
    (and, for the cov-matrix path, from the vol-target calculation) below;
    each such symbol's own entry in ``scaled_weights`` is left untouched
    (still NaN, never coerced to 0.0 or a fabricated scaled guess).
    """
    if not per_name_weights:
        return PortfolioCapResult(scaled_weights={}, scale_factor=1.0, was_capped=False, binding_constraint=None, method="empty")

    finite_weights = {
        symbol: w for symbol, w in per_name_weights.items()
        if w is not None and math.isfinite(w)
    }
    nonfinite_symbols = set(per_name_weights) - set(finite_weights)
    if nonfinite_symbols:
        logger.warning(
            "apply_portfolio_gross_cap: %d symbol(s) have a non-finite weight "
            "this cycle (%s); excluded from the gross-exposure computation so "
            "they cannot silently disable the cap for every other name -- "
            "each keeps its own untouched (still non-finite) weight.",
            len(nonfinite_symbols), sorted(nonfinite_symbols),
        )

    if not _is_usable_ceiling(max_gross):
        # An unusable ceiling (NaN, -inf, negative -- e.g. a bad
        # MAX_PORTFOLIO_GROSS settings write) used to disable the cap
        # (min(1.0, nan / gross) is 1.0) or flip every weight negative. A
        # risk ceiling fails closed: every finite name goes to 0.0. +inf is
        # usable and means "no cap", as it always has.
        logger.warning(
            "apply_portfolio_gross_cap: max_gross=%r is unusable; every finite weight -> 0.0.",
            max_gross,
        )
        scaled = {symbol: 0.0 for symbol in finite_weights}
        for symbol in nonfinite_symbols:
            scaled[symbol] = per_name_weights[symbol]
        return PortfolioCapResult(
            scaled_weights=scaled, scale_factor=0.0, was_capped=True,
            binding_constraint=PORTFOLIO_GROSS, method="unusable_max_gross",
        )

    scaled: Optional[Dict[str, float]] = None
    if cov_matrix is not None and target_vol is not None:
        # Reduction-only guard (see the "Reduction-only guarantee" section of
        # this function's docstring): bound the leverage ceiling handed to
        # ``portfolio_vol_target`` by 1.0 so the single uniform scalar it
        # computes -- ``target_vol / sqrt(w' Sigma w)``, or ``max_leverage``
        # outright on a degenerate/non-PSD matrix -- can never exceed 1.0 and
        # lever this cycle's book UP. Clamping the ceiling (rather than
        # post-scaling the returned weights) keeps the one-uniform-scalar
        # invariant exact and keeps this function a thin dispatcher.
        cov_max_leverage = min(float(max_gross), 1.0)
        scaled = portfolio_vol_target(
            finite_weights, cov_matrix, target_vol=target_vol, max_leverage=cov_max_leverage
        )
        method = "cov_matrix_vol_target"
        if any(not math.isfinite(v) for v in scaled.values()):
            # Undefined portfolio risk (NaN covariance, non-PSD estimate, bad
            # target_vol): portfolio_vol_target returns NaN rather than the
            # leverage cap. The cap degrades to its plain gross-exposure
            # path below instead of NaN-ing every finite name.
            logger.warning(
                "apply_portfolio_gross_cap: covariance-based portfolio risk is undefined; "
                "falling back to the sum-of-|weight| gross cap."
            )
            scaled = None
    if scaled is None:
        gross = sum(abs(w) for w in finite_weights.values())
        scalar = 1.0 if gross <= 0 else min(1.0, max_gross / gross)
        scaled = {symbol: weight * scalar for symbol, weight in finite_weights.items()}
        method = "sum_gross_fallback"

    # Non-finite symbols are never in `finite_weights`/`scaled` above --
    # carry each one through unscaled (still NaN/inf, never fabricated).
    for symbol in nonfinite_symbols:
        scaled[symbol] = per_name_weights[symbol]

    # Both paths apply one uniform scalar -- recover it from the first
    # finite non-zero name for telemetry (rather than re-deriving it, to
    # stay agnostic to which branch ran).
    #
    # On the cov-matrix path, `portfolio_vol_target` ZEROES OUT any symbol
    # missing from `cov_matrix` (its own correct behavior for unknowable
    # risk -- see that function's docstring), which is NOT the uniform
    # portfolio-gross scalar this loop is trying to recover. If such a
    # coverage-gap symbol happens to be first in iteration order, naively
    # dividing its zeroed `scaled` value by its `raw` weight recovers a
    # false `scale_factor=0.0` (-> a false `was_capped=True`) instead of the
    # real uniform scalar. Restrict the recovery loop to symbols actually
    # present in `cov_matrix` so a coverage gap can never be misread as a
    # cap event.
    cov_symbols = set(cov_matrix.index) if cov_matrix is not None else None
    scale_factor = 1.0
    for symbol, raw in finite_weights.items():
        if cov_symbols is not None and symbol not in cov_symbols:
            continue
        if abs(raw) > epsilon:
            scale_factor = scaled.get(symbol, 0.0) / raw
            break

    was_capped = scale_factor < 1.0 - epsilon
    return PortfolioCapResult(
        scaled_weights=scaled,
        scale_factor=scale_factor,
        was_capped=was_capped,
        binding_constraint=PORTFOLIO_GROSS if was_capped else None,
        method=method,
    )
