"""Minimum dollar volume a backtest needs before it may hold a name.

A backtest marks every name at its daily close, so without this it can earn a
move on a price almost nobody traded at
(``docs/known_issues/thin_volume_bars_forecast_direction_2026_12.md``).
"""
from __future__ import annotations

from typing import Sequence

import numpy as np
import pandas as pd

from validation.thresholds import (
    DOLLAR_VOLUME_MIN_SESSIONS,
    DOLLAR_VOLUME_WINDOW,
    MIN_MEDIAN_DOLLAR_VOLUME,
)


def dollar_volume_eligibility(
    dollar_volume: pd.DataFrame,
    calendar: pd.DatetimeIndex,
    tickers: Sequence[str],
    *,
    floor: float = MIN_MEDIAN_DOLLAR_VOLUME,
    window: int = DOLLAR_VOLUME_WINDOW,
    min_sessions: int = DOLLAR_VOLUME_MIN_SESSIONS,
) -> pd.DataFrame:
    """True where a name may be held: the median dollar volume of the ``window``
    sessions ending on that date is at least ``floor``.

    ``dollar_volume`` is as-traded close times as-traded volume, per ticker.
    The row for date *d* reads nothing after *d*; a caller that shifts its
    weights by one session (decide at the close of *d*, earn from *d+1*) has no
    lookahead. A missing ticker, or fewer than ``min_sessions`` measured
    sessions in the window, is False (fail closed). A session with zero shares
    traded is a measured 0; a session with no bar is unmeasured.
    """
    index = dollar_volume.index.union(calendar)
    values = dollar_volume.reindex(index=index, columns=list(tickers)).astype(float)
    values = values.where(np.isfinite(values) & (values >= 0.0))
    median = values.rolling(window, min_periods=min_sessions).median()
    return (median >= floor).reindex(calendar, fill_value=False)
