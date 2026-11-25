"""
InvestYo Quant Platform - Volatility Targeting
=================================================
Sizes a position (or portfolio) so that its expected realized volatility
matches a target level, instead of an arbitrary score-derived allocation.
"""

import logging
import math
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def volatility_target_weight(
    realized_vol: float,
    target_vol: float = 0.10,
    max_leverage: float = 2.0,
) -> float:
    """Single-asset volatility-target position weight.

    weight = target_vol / realized_vol, capped at ``max_leverage`` and
    floored at 0.0. A higher-volatility asset gets a smaller weight; a
    lower-volatility asset gets a larger weight (up to the leverage cap).

    Parameters
    ----------
    realized_vol : float
        Annualized realized (or forecasted, e.g. GARCH) volatility of the
        asset. Must be computed from data strictly prior to the current bar
        by the caller -- this function performs no lookahead checks itself.
    target_vol : float
        Desired annualized portfolio/position volatility (default 10%).
    max_leverage : float
        Upper bound on the resulting weight (default 2.0x).

    Returns
    -------
    float
        NaN if ``realized_vol`` is NaN/None (undefined -- caller must decide
        a fallback). ``max_leverage`` if ``realized_vol`` is non-positive
        (degenerate zero-vol case: there is no observed risk to size against,
        so we saturate at the leverage cap rather than divide by zero).
    """
    if realized_vol is None:
        return float("nan")
    # Every input is finiteness-checked: min(max_leverage, nan) is
    # max_leverage, so a NaN target_vol (a bad VOL_TARGET settings write) or a
    # non-`float` NaN realized_vol (np.float32) used to size at the leverage
    # cap. An undefined input is an undefined weight.
    try:
        realized_vol = float(realized_vol)
        target_vol = float(target_vol)
        max_leverage = float(max_leverage)
    except (TypeError, ValueError):
        return float("nan")
    # max_leverage=+inf keeps its old meaning, "no leverage cap"; a NaN or
    # negative one is unusable.
    if not (math.isfinite(realized_vol) and math.isfinite(target_vol)):
        return float("nan")
    if math.isnan(max_leverage) or max_leverage < 0.0:
        return float("nan")

    if realized_vol <= 0:
        logger.warning(
            "volatility_target_weight: non-positive realized_vol=%.6f; "
            "saturating at max_leverage=%.2f.", realized_vol, max_leverage
        )
        return float(max_leverage)

    weight = target_vol / realized_vol
    return float(max(0.0, min(max_leverage, weight)))


def portfolio_vol_target(
    positions: Dict[str, float],
    cov_matrix: pd.DataFrame,
    target_vol: float = 0.10,
    max_leverage: float = 2.0,
) -> Dict[str, float]:
    """Scales a raw position vector so total portfolio volatility hits target_vol.

    portfolio_vol = sqrt(w^T * Sigma * w); scalar = target_vol / portfolio_vol
    (capped at max_leverage); every position is multiplied by that one scalar
    so relative weights between symbols are preserved.

    Parameters
    ----------
    positions : dict[str, float]
        Raw (pre-scaling) signal weights keyed by symbol.
    cov_matrix : pd.DataFrame
        Covariance matrix of asset returns, square, indexed and columned by
        symbol. Must be computed strictly from data prior to the current bar.
    target_vol : float
        Desired annualized portfolio volatility.
    max_leverage : float
        Upper bound on the scaling factor applied to every position.

    Returns
    -------
    dict[str, float]
        Scaled weights for every symbol in ``positions``. Symbols missing
        from ``cov_matrix`` are excluded from the volatility calculation and
        explicitly set to 0.0 (not fabricated -- logged as a warning) since
        their risk cannot be estimated.
    """
    symbols = [s for s in positions if s in cov_matrix.index and s in cov_matrix.columns]
    missing = sorted(set(positions) - set(symbols))
    if missing:
        logger.warning(
            "portfolio_vol_target: symbols missing from cov_matrix, excluded "
            "with weight 0.0: %s", missing
        )

    if not symbols:
        return {s: 0.0 for s in positions}

    w = np.array([positions[s] for s in symbols], dtype=float)
    sub_cov = cov_matrix.loc[symbols, symbols].to_numpy(dtype=float)
    portfolio_variance = float(w @ sub_cov @ w)
    portfolio_vol = math.sqrt(max(portfolio_variance, 0.0))

    if portfolio_vol <= 0 or math.isnan(portfolio_vol):
        logger.warning(
            "portfolio_vol_target: non-positive/undefined portfolio_vol=%.6f; "
            "saturating scalar at max_leverage=%.2f.", portfolio_vol, max_leverage
        )
        scalar = float(max_leverage)
    else:
        scalar = float(max(0.0, min(max_leverage, target_vol / portfolio_vol)))

    scaled = {s: positions[s] * scalar for s in symbols}
    for s in missing:
        scaled[s] = 0.0
    return scaled


#: Path-tag suffix the cold-start fallback adds when ``KELLY_CAP`` bound;
#: ``sizing.position_sizer.detect_raw_cap_binding`` reads it.
KELLY_CAP_TAG_SUFFIX = ",kelly_cap"
#: Tag when KELLY_CAP itself is unusable (NaN/negative): weight 0.0, fail closed.
COLD_START_BAD_CAP_TAG = "cold_start_bad_cap"


def cold_start_vol_target_weight(
    realized_vol: Optional[float],
    n_trades: int,
    *,
    min_trades: int,
    target_vol: float,
    max_leverage: float,
    kelly_cap: float,
) -> Tuple[float, str]:
    """Vol-target fallback weight used before Kelly has enough closed trades.

    The one implementation behind both cold-start fallbacks
    (``sizing.kelly.kelly_sizing_for_strategy`` and
    ``StrategyEngine._raw_kelly_or_vol_target_sizing``):

    * ``realized_vol`` missing, non-finite or non-positive -> ``(0.0,
      "cold_start_no_vol")`` (no risk estimate, no position).
    * weight = ``min(volatility_target_weight(vol), kelly_cap) x scale_in``,
      with ``scale_in = min(1, n_trades / min_trades)`` (the WS3 ramp). The
      cap is ``KELLY_CAP``, the same per-asset ceiling the Kelly paths use,
      applied before the ramp so the ramp keeps scaling capped names in. Before 2026-11-23 the fallback was bounded only by
      ``max_leverage`` and ``MAX_POSITION_WEIGHT``, so a 2%-vol name sized
      at the full position limit at cold start (the paper-review finding).
      A non-finite or negative ``kelly_cap`` fails closed to ``(0.0,
      COLD_START_BAD_CAP_TAG)``.

    The tag is ``vol_target_fallback(scalein=..,n=..)``, with
    ``KELLY_CAP_TAG_SUFFIX`` inside the parentheses when the cap bound.
    """
    if realized_vol is None:
        return 0.0, "cold_start_no_vol"
    try:
        vol = float(realized_vol)
    except (TypeError, ValueError):
        return 0.0, "cold_start_no_vol"
    if not math.isfinite(vol) or vol <= 0:
        return 0.0, "cold_start_no_vol"
    scale_in = min(1.0, max(0, int(n_trades)) / max(1, int(min_trades)))
    tag = f"vol_target_fallback(scalein={scale_in:.2f},n={int(n_trades)}"
    try:
        cap = float(kelly_cap)
    except (TypeError, ValueError):
        cap = float("nan")
    if not math.isfinite(cap) or cap < 0:
        logger.warning("cold_start_vol_target_weight: KELLY_CAP=%r unusable; weight 0.0.", kelly_cap)
        # Its own tag: not a cap binding (detect_raw_cap_binding ignores it),
        # so it never enters the cap-escalation count.
        return 0.0, COLD_START_BAD_CAP_TAG
    base = volatility_target_weight(vol, target_vol=target_vol, max_leverage=max_leverage)
    if not math.isfinite(base):
        return 0.0, "cold_start_no_vol"
    # Cap first, then ramp: the ramp still scales a capped name in (0.20 x
    # 26/30 = 0.173 at n=26) instead of the cap flattening every name to 0.20
    # a few trades in.
    capped = base > cap and scale_in > 0  # at n=0 the weight is 0: nothing binds
    weight = max(0.0, min(base, cap)) * scale_in
    return weight, tag + (KELLY_CAP_TAG_SUFFIX if capped else "") + ")"
