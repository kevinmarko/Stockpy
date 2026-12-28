"""One rule for daily bars with a missing price (2026-12).

A bar is unusable when its open, high, low or close is missing or not finite,
the rule the FMP parser already applies. An unusable bar inside the history is
dropped: kept, it leaves ``Vol_50`` missing for ~50 sessions and makes RSI
silently wrong. The LATEST unusable bar(s) stay, so a missing latest close
reads as missing and yesterday's close is never presented as today's price.
See ``docs/known_issues/missing_close_bars_2026_12.md``.

Leaf module: imports nothing from the project.
"""

from __future__ import annotations

import logging
from typing import AbstractSet, Any, Optional, Set, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

_PRICE_COLUMNS = ("Open", "High", "Low", "Close")
_DENSE_WINDOW = 50
_DENSE_COUNT = 3
# (label, last gap day) already warned about: every read of a stock sees the same gaps.
_WARNED_GAPS: Set[Tuple[str, pd.Timestamp]] = set()


def _finite(values: pd.Series) -> np.ndarray:
    return np.isfinite(pd.to_numeric(values, errors="coerce").to_numpy(dtype=float))


def usable_rows(df: pd.DataFrame, *, strict: bool = False) -> np.ndarray:
    """Mask of the rows whose every price is finite. An Open/High/Low column
    with no value at all counts as absent (a close-only frame is fine), unless
    *strict*: for new rows that would overwrite stored ones."""
    ok = np.ones(len(df), dtype=bool)
    for col in _PRICE_COLUMNS:
        if col in df.columns:
            finite = _finite(df[col])
            if strict or col == "Close" or finite.any():
                ok &= finite
    return ok


def drop_interior_gaps(df: pd.DataFrame, label: str = "") -> pd.DataFrame:
    """*df* (ascending) without the unusable rows that precede its last usable
    row; trailing unusable rows stay. Returns *df* itself when there is nothing
    to drop. ``attrs`` are kept."""
    if df is None or df.empty or "Close" not in df.columns:
        return df
    ok = usable_rows(df)
    if ok.all() or not ok.any():
        return df
    last_usable = int(np.flatnonzero(ok)[-1])
    keep = ok.copy()
    keep[last_usable + 1:] = True
    if keep.all():
        return df
    recent = int((~ok[-_DENSE_WINDOW:]).sum())
    seen = (label, pd.Timestamp(df.index[np.flatnonzero(~keep)[-1]]))
    warn = recent >= _DENSE_COUNT and seen not in _WARNED_GAPS
    if warn:
        _WARNED_GAPS.add(seen)
    logger.log(
        logging.WARNING if warn else logging.DEBUG,
        "%s: dropped %d daily bar(s) with a missing price; %d of the last %d rows are "
        "unusable, so volatility reads high.",
        label or "bars", int((~keep).sum()), recent, _DENSE_WINDOW,
    )
    out = df[keep].copy()
    out.attrs = dict(df.attrs)
    return out


def last_close_day(df: Any) -> Optional[pd.Timestamp]:
    """Midnight of the last row with a finite Close, or None."""
    if not isinstance(df, pd.DataFrame) or df.empty or "Close" not in df.columns:
        return None
    rows = np.flatnonzero(_finite(df["Close"]))
    return pd.Timestamp(df.index[rows[-1]]).normalize() if len(rows) else None


def join_bars(
    old: pd.DataFrame, new: pd.DataFrame, *, settled: Optional[AbstractSet[str]] = None,
    label: str = "",
) -> pd.DataFrame:
    """*old* with *new* laid over it: *new* wins on a shared date, except that
    an unusable new row never hides a usable old one. *settled* (ISO dates)
    limits that exception to old rows known to be final, so a mid-session price
    is not kept as the day's close. Cleaned again, because joining can turn a
    trailing gap into an interior one. ``attrs`` are left to the caller."""
    old_days, new_days = old.index.normalize(), new.index.normalize()
    protected = old_days[usable_rows(old)]
    if settled is not None:
        protected = protected[protected.strftime("%Y-%m-%d").isin(list(settled))]
    new = new[usable_rows(new, strict=True) | ~new_days.isin(protected)]
    kept = old[~old_days.isin(new.index.normalize())]
    return drop_interior_gaps(pd.concat([kept, new]).sort_index(), label)
