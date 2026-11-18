"""
Unbiased cross-sectional rank to the unit interval.
====================================================

``Series.rank(pct=True)`` returns ``rank / N``, which lies in ``[1/N, 1]``,
not ``[0, 1]``. Mapped to a score with ``2 * (p - 0.5)`` it has a mean of
``+1/N`` instead of 0, and a one-name cross-section scores +1.0. That bias
was in cross_sectional_momentum, sector_quality_rank and lgbm_ranker.

:func:`unit_rank` returns ``(rank - 1) / (N - 1)`` with average ranks for
ties: the lowest name is 0.0, the highest 1.0, the median 0.5, and the
cross-sectional mean exactly 0.5 (so ``2 * (p - 0.5)`` averages 0). Fewer
than :data:`MIN_RANK_POPULATION` valid values give all-NaN: one name has no
cross-section to rank against (CONSTRAINT #4, never a fabricated +1).

Pure pandas. Importing it still runs ``signals/__init__`` (which registers
every module), so ``ml/lgbm_ranker.py`` repeats the one-line formula inline
instead of importing it.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

#: Smallest cross-section that can be ranked at all.
MIN_RANK_POPULATION = 2


def unit_rank(values: pd.Series) -> pd.Series:
    """``(rank - 1) / (N - 1)`` over the non-NaN values of ``values``.

    NaN inputs stay NaN and are not counted in ``N``. All-NaN when fewer
    than :data:`MIN_RANK_POPULATION` values are valid.
    """
    s = pd.Series(values, dtype=float)
    n = int(s.notna().sum())
    if n < MIN_RANK_POPULATION:
        return pd.Series(np.nan, index=s.index, dtype=float)
    return (s.rank(method="average", ascending=True) - 1.0) / (n - 1.0)


def unit_rank_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """:func:`unit_rank` applied to every row of ``frame`` (e.g. a Date x
    Ticker panel), vectorized. A row with fewer than
    :data:`MIN_RANK_POPULATION` valid values is all-NaN."""
    ranks = frame.rank(axis=1, method="average", ascending=True)
    n = frame.notna().sum(axis=1).astype(float)
    denom = (n - 1.0).where(n >= MIN_RANK_POPULATION)
    return (ranks - 1.0).div(denom, axis=0)
