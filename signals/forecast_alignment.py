"""
InvestYo Quant Platform - Forecast Alignment Signal Module
=========================================================
Phase 4: Computes projected gain/loss against calibrated forecast horizons.

Forecasting rebuild F2 (2026-09): a MISSING or FALLBACK forecast scores 0
(neutral), not -10 (bearish). Missing = ``forecast_price`` NaN / None /
<= 0 (the vectorized path fills a missing forecast with 0.0). Fallback =
the optional ``forecast_is_fallback`` feature is True, meaning every
forecasting model failed (or was dropped by the F2 guards) and the "forecast"
is just today's price, or the whole engine failed and the row carries a
coarse Monte Carlo recovery. Neither is evidence of price erosion. The
feature is optional: a caller that does not supply it gets the missing-value
rule only.

Neutral band (2026-12 forecast review): a forecast within
``NEUTRAL_BAND_PCT`` (1.0%) of the current price, either side, scores 0 as a
MEASURED "no directional view", not -10 (or +5). Since that review the
published Monte Carlo point forecast is the simulated GBM median; with the
daily drift shrunk to 0 (most symbols) that median is the current price plus
the sampling noise of a 4000-path median (about 0.02 * sigma * sqrt(h) in log
terms, and with the fixed seed it is slightly NEGATIVE at every horizon), so
an exact "forecast <= price means erosion" rule would read every zero-drift
name as bearish. 1.0% sits above that noise for annual vol up to about 145%
at h=30 and below the 1.5% "strong" threshold, which the backtest replay
scores (it only counts ``|expected gain| >= 1.5%``), so validation is
unchanged.
"""

import math

import numpy as np
import pandas as pd
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry


def _is_true_flag(value) -> bool:
    """True only for a real True flag (bool/np.bool_ or a numeric 1.0).
    NaN / None / missing mean "unknown", which is not a fallback."""
    if value is None:
        return False
    try:
        if isinstance(value, float) and math.isnan(value):
            return False
        return bool(value)
    except (TypeError, ValueError):
        return False


# compute()'s missing/fallback-forecast reason (read by is_missing_input).
NO_USABLE_FORECAST_EXPLANATION = "0pts: No usable forecast (missing or fallback); neutral"
# No usable current price (missing, or not > 0) to compare the forecast to:
# the 0.0 is an exclusion, not a measured alignment (read by is_missing_input).
NO_USABLE_PRICE_EXPLANATION = "0pts: Forecast not compared (current price not reported)"
# |forecast / price - 1| below this many percent is a measured "flat"
# forecast: 0 points, not -10 / +5 (see the module docstring). A fixed rule
# tied to the Monte Carlo median's sampling noise, not a tunable.
NEUTRAL_BAND_PCT = 1.0
FLAT_FORECAST_EXPLANATION = (
    f"0pts: Forecast within +/-{NEUTRAL_BAND_PCT:.1f}% of price (no directional view); neutral"
)


class ForecastAlignmentSignal(SignalModule):
    name = "forecast_alignment"
    required_features = ["current_price", "forecast_price"]

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """The no-usable-forecast branch (``SignalModule.is_missing_input``):
        a missing or fallback forecast, or no usable current price, is a 0.0
        placeholder, not a score."""
        return str(getattr(output, "explanation", "")) in (
            NO_USABLE_FORECAST_EXPLANATION, NO_USABLE_PRICE_EXPLANATION,
        )

    def compute_vectorized(self, df: pd.DataFrame, context: SignalContext) -> pd.DataFrame:
        # An absent column is "not reported" (NaN), never a fabricated 0.0
        # (CONSTRAINT #4). Score-identical to the old 0.0 default: 0.0 fails
        # "> 0" exactly as NaN fails notna(), so the row is excluded either way.
        current_price = df.get("current_price", pd.Series(np.nan, index=df.index, dtype=float))
        forecast_price = df.get("forecast_price", pd.Series(np.nan, index=df.index, dtype=float))
        if "forecast_is_fallback" in df:
            is_fallback = df["forecast_is_fallback"].map(_is_true_flag).astype(bool)
        else:
            is_fallback = pd.Series(False, index=df.index)

        score = pd.Series(0.0, index=df.index)
        exps = pd.Series("", index=df.index)

        # F2: a missing (NaN / <= 0) or fallback forecast is neutral (0).
        valid = (
            current_price.notna() & forecast_price.notna() & (current_price > 0)
            & (forecast_price > 0) & ~is_fallback
        )

        # Neutral band: a measured flat forecast (see NEUTRAL_BAND_PCT).
        gain_all = ((forecast_price - current_price) / current_price.where(current_price > 0)) * 100
        flat = valid & (gain_all.abs() < NEUTRAL_BAND_PCT)
        valid = valid & ~flat

        up = valid & (forecast_price > current_price)
        expected_gain = ((forecast_price[up] - current_price[up]) / current_price[up]) * 100

        strong = expected_gain >= 1.5
        # Index through expected_gain (already sliced to the up-subset), not
        # up.index (the full-length index) — up.index[strong] mismatches
        # lengths and raises IndexError whenever the universe has any
        # down-tickers at all (bug only manifests with a genuine up/down mix).
        score[expected_gain.index[strong]] = 10.0
        exps[expected_gain.index[strong]] = "+10pts: Strong forecast projection (+" + expected_gain[strong].round(1).astype(str) + "%)"

        mod = (expected_gain > 0) & ~strong
        score[expected_gain.index[mod]] = 5.0
        exps[expected_gain.index[mod]] = "+5pts: Moderate positive forecast (+" + expected_gain[mod].round(1).astype(str) + "%)"

        down = valid & (forecast_price <= current_price)
        score[down] = -10.0
        exps[down] = "-10pts: Forecast suggests structural price erosion"

        price_ok = current_price.notna() & (current_price > 0)
        neutral = ~valid & ~flat & price_ok
        exps[neutral] = NO_USABLE_FORECAST_EXPLANATION
        exps[flat] = FLAT_FORECAST_EXPLANATION
        exps[~price_ok] = NO_USABLE_PRICE_EXPLANATION

        score /= 10.0

        return pd.DataFrame({
            "score": score,
            "confidence": 1.0,
            "explanation": exps,
            "meta_label_proba": 1.0
        }, index=df.index)

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        current_price = row["current_price"]
        forecast_price = row["forecast_price"]
        is_fallback = _is_true_flag(row.get("forecast_is_fallback"))
        points = 0.0
        exps = []

        if pd.isna(current_price) or current_price == 0:
            exps.append(NO_USABLE_PRICE_EXPLANATION)
        elif pd.isna(forecast_price) or forecast_price <= 0 or is_fallback:
            # F2: missing or fallback forecast -> neutral, not bearish.
            exps.append(NO_USABLE_FORECAST_EXPLANATION)
        elif abs((forecast_price - current_price) / current_price) * 100 < NEUTRAL_BAND_PCT:
            # Measured flat forecast (no directional view): 0, not -10/+5.
            exps.append(FLAT_FORECAST_EXPLANATION)
        elif forecast_price > current_price:
            expected_gain = ((forecast_price - current_price) / current_price) * 100
            if expected_gain >= 1.5:
                exps.append(f"+10pts: Strong forecast projection (+{expected_gain:.1f}%)")
                points += 10.0
            elif expected_gain > 0:
                exps.append(f"+5pts: Moderate positive forecast (+{expected_gain:.1f}%)")
                points += 5.0
        else:
            exps.append("-10pts: Forecast suggests structural price erosion")
            points -= 10.0

        # Normalization (Max absolute adjustment is 10.0)
        weight = 10.0
        score = points / weight
        explanation = "\n".join(exps)

        return SignalOutput(score=score, confidence=1.0, explanation=explanation)


# Auto-register module
global_registry.register(ForecastAlignmentSignal())
