"""Dynamic hedge-ratio estimation for pairs trading: a recursive filter with a fixed forgetting factor that regresses log Y on log X bar by bar. One class runs it over a full history, the other one bar at a time; both give the same numbers."""

import math

import numpy as np
import pandas as pd

# Weight one bar loses per later bar: an effective memory of 1 / (1 - 0.998) = 500 bars.
# Long against a tradeable half-life (5-60 bars), so alpha and beta follow slow drift in
# the relationship and leave the spread itself alone. Not tuned on returns.
FORGETTING_FACTOR = 0.998
# Bars before the state is used for anything (z-score, half-life, ADF, position).
BURN_IN_BARS = 250
# Starting variance of alpha and beta, in units of the observation-noise variance (which
# is 1 by definition, see KalmanHedgeRatioTracker). Large enough to carry no information.
_DIFFUSE_VARIANCE = 1e6


def usable_price_pair(y: pd.Series, x: pd.Series) -> tuple[pd.Series, pd.Series]:
    """Both price series on the bars where each is finite and positive.

    A bar with a missing or non-positive price on either leg has no log price: it is
    dropped, never filled.
    """
    common_idx = y.index.intersection(x.index)
    y = y.loc[common_idx].astype(float)
    x = x.loc[common_idx].astype(float)
    usable = np.isfinite(y.to_numpy()) & np.isfinite(x.to_numpy()) & (y.to_numpy() > 0) & (x.to_numpy() > 0)
    return y[usable], x[usable]


class KalmanHedgeRatioTracker:
    """One-bar-at-a-time filter for ``log y = alpha + beta * (log x - log x_0)``.

    Each step divides the state covariance by the forgetting factor (its prior), then
    does the usual measurement update. ``beta`` is a dollar ratio: the dollars of X that
    hedge one dollar of Y.

    Scale. Multiplying the observation noise and the covariance by the same number leaves
    the gain unchanged, so only their ratio matters: the noise is fixed at 1 and the
    covariance is read in units of it. The starting covariance is diffuse (1e6), so the
    result is discounted least squares. The first bar anchors both logs (``x_0``, and
    ``alpha`` starts at ``log y_0``), so multiplying either price by a constant changes
    only ``alpha``.
    """

    def __init__(self, forgetting_factor: float = FORGETTING_FACTOR):
        if not 0.0 < forgetting_factor <= 1.0:
            raise ValueError(f"forgetting_factor must be in (0, 1], got {forgetting_factor!r}")
        self.forgetting_factor = float(forgetting_factor)
        self.spread = math.nan  # one-step-ahead innovation of the last bar
        self._log_x0 = None
        self._alpha = self._beta = math.nan
        # Upper triangle of the covariance; storing three numbers keeps it symmetric.
        self._p00 = self._p11 = _DIFFUSE_VARIANCE
        self._p01 = 0.0

    @property
    def state_covariance(self) -> np.ndarray:
        """Covariance of (alpha, beta), in units of the observation-noise variance."""
        return np.array([[self._p00, self._p01], [self._p01, self._p11]])

    @property
    def _identified(self) -> bool:
        # Beta still has its starting uncertainty while X has not moved: no estimate yet.
        return self._log_x0 is not None and self._p11 < 0.5 * _DIFFUSE_VARIANCE

    def _state(self) -> tuple[float, float]:
        return (self._alpha, self._beta) if self._identified else (math.nan, math.nan)

    def update(self, y_price: float, x_price: float) -> tuple[float, float]:
        """Take one bar of prices and return the updated (alpha, beta).

        ``self.spread`` becomes log y minus the prediction from the previous bar's state.
        An unusable price carries no information: the state stays as it was and the spread
        is NaN. Alpha and beta are NaN until X has moved enough to identify beta.
        """
        self.spread = math.nan
        if not (math.isfinite(y_price) and math.isfinite(x_price) and y_price > 0 and x_price > 0):
            return self._state()
        log_y, log_x = math.log(y_price), math.log(x_price)
        if self._log_x0 is None:
            self._log_x0 = log_x
            self._alpha, self._beta = log_y, 0.0
        had_estimate = self._identified

        # Prior covariance = posterior / forgetting factor.
        p00 = self._p00 / self.forgetting_factor
        p01 = self._p01 / self.forgetting_factor
        p11 = self._p11 / self.forgetting_factor

        h = log_x - self._log_x0
        innovation = log_y - (self._alpha + self._beta * h)
        ph0, ph1 = p00 + p01 * h, p01 + p11 * h
        innovation_var = ph0 + h * ph1 + 1.0
        k0, k1 = ph0 / innovation_var, ph1 / innovation_var

        self._alpha += k0 * innovation
        self._beta += k1 * innovation
        self._p00 = p00 - k0 * ph0
        self._p01 = p01 - k0 * ph1
        self._p11 = p11 - k1 * ph1
        if had_estimate:
            self.spread = innovation
        return self._state()


class KalmanHedgeRatio:
    """The same filter over a whole history (it runs the tracker bar by bar)."""

    def __init__(self, forgetting_factor: float = FORGETTING_FACTOR):
        self.forgetting_factor = forgetting_factor

    def estimate_hedge_ratio(self, y: pd.Series, x: pd.Series) -> pd.DataFrame:
        """
        Estimate time-varying alpha and beta from two PRICE series (logs are taken here).

        Returns a DataFrame on the bars where both prices are usable, with 'alpha' and
        'beta' (state after that bar) and 'spread' (that bar's innovation, in log units,
        against the state after the bar before). Lookahead-free: a forward recursion.
        """
        y, x = usable_price_pair(y, x)
        tracker = KalmanHedgeRatioTracker(self.forgetting_factor)
        rows = [
            (*tracker.update(y_t, x_t), tracker.spread)
            for y_t, x_t in zip(y.tolist(), x.tolist())
        ]
        return pd.DataFrame(rows, index=y.index, columns=['alpha', 'beta', 'spread'], dtype=float)
