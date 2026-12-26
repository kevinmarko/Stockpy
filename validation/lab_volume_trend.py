"""Study L19 of the paper lab, declining trading volume
(``docs/experiments/l19_volume_trend.md``).

Score = MINUS (least-squares slope of monthly volume on calendar time divided
by the mean of the same months), over the 60 calendar months ending with the
signal month. **Higher is better**: the rule buys the steadiest decline.

A month's volume is the average split-adjusted share volume over its sessions
(rows of ``raw_volume``'s index) with a positive finite volume. The month is
missing when more than ``max_missing_sessions`` of its sessions have none.
Missing months are dropped from the regression; the others keep their place.

Splits: ``lab_quality.split_index`` gives ``C``, with a price on day r in day
a's share units ``raw[r] * C[a] / C[r]``. Share volume moves the other way, so
in day a's units it is ``volume[r] * C[r] / C[a]``. ``C[a]`` is one constant
per name and cancels in slope over mean, so ``volume[r] * C[r]`` is used and no
later split is read. A session before the name's first positive raw and
adjusted close has no measurable split factor and counts as missing.

Lookahead: only sessions on or before ``day`` are used. Earlier months are
complete by then; the signal month is averaged from its sessions up to
``day``, so a mid-month ``day`` is safe too.

Pure functions over price and volume frames: no network, no database.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Sequence

import numpy as np
import pandas as pd

from validation.lab_issuance import SPLIT_THRESHOLD
from validation.lab_quality import split_index

__all__ = ["STATUSES", "L19Params", "monthly_volume", "volume_unit_check", "VolumeTrendScorer"]

#: In the order a name is judged, ending in "ok".
STATUSES = ("error", "no_bars", "missing_signal_month", "too_few_months", "ok")

_DEGENERATE = 1e-12


@dataclass(frozen=True)
class L19Params:
    window_months: int = 60
    min_months: int = 30
    max_missing_sessions: int = 5
    split_threshold: float = SPLIT_THRESHOLD


def _adjusted_volume(raw_volume: pd.DataFrame, raw_close: pd.DataFrame,
                     adj_close: pd.DataFrame, params: L19Params) -> pd.DataFrame:
    """Daily ``volume * C``, NaN where the session does not count. Every value
    depends only on rows at or before its own."""
    frames = []
    for frame in (raw_volume, raw_close, adj_close):
        frame = frame.copy()
        frame.columns = [str(c) for c in frame.columns]
        if not (frame.index.is_monotonic_increasing and frame.index.is_unique
                and frame.columns.is_unique):
            raise ValueError("frames need a sorted, unique date index and unique symbols")
        frames.append(frame)
    volume, raw, adj = frames
    volume = volume.astype(float)
    raw = raw.reindex(volume.index).astype(float)
    adj = adj.reindex(volume.index).astype(float)

    factor = split_index(raw, adj, params.split_threshold)
    factor = factor.reindex(columns=volume.columns)
    priced = ((raw > 0).cummax() & (adj > 0).cummax()).reindex(
        columns=volume.columns, fill_value=False)
    valid = np.isfinite(volume) & (volume > 0) & priced
    return (volume * factor).where(valid)


def _monthly(daily: pd.DataFrame, params: L19Params) -> pd.DataFrame:
    months = daily.index.to_period("M")
    grouped = daily.groupby(months)
    mean = grouped.mean()
    sessions = grouped.size()
    missing = grouped.count().rsub(sessions, axis=0)
    return mean.where(missing <= params.max_missing_sessions)


def monthly_volume(raw_volume: pd.DataFrame, raw_close: pd.DataFrame,
                   adj_close: pd.DataFrame,
                   params: L19Params = L19Params()) -> pd.DataFrame:
    """Average daily split-adjusted share volume, monthly Periods by symbols.
    The last month is averaged over whatever sessions the frames hold."""
    return _monthly(_adjusted_volume(raw_volume, raw_close, adj_close, params), params)


def volume_unit_check(raw_volume: pd.DataFrame, raw_close: pd.DataFrame, adj_close: pd.DataFrame,
                      params: L19Params = L19Params(), *, min_ratio: float = 1.8, sessions: int = 20) -> Dict[str, Any]:
    """Is the volume as traded, as the score assumes? Around each split of ``min_ratio`` or more (either way), the
    log change in median volume over ``sessions`` sessions divided by the change the split alone would cause: about
    1 when the volume is as traded, about 0 when the vendor already adjusted it. ``{"splits": n, "median": ...}``
    over the splits with at least half the sessions on both sides (``None`` when there are none)."""
    volume = raw_volume.astype(float).where(lambda v: np.isfinite(v) & (v > 0))
    factor = np.log(split_index(raw_close.reindex(volume.index), adj_close.reindex(volume.index),
                                params.split_threshold)).diff()
    factor = factor.reindex(columns=volume.columns)
    shares = []
    for row, col in zip(*np.nonzero(factor.abs().to_numpy() >= np.log(min_ratio))):
        v = volume.iloc[max(0, row - sessions):row + sessions, col].to_numpy()
        split_at = min(row, sessions)
        before, after = v[:split_at], v[split_at:]
        before, after = before[np.isfinite(before)], after[np.isfinite(after)]
        if min(len(before), len(after)) * 2 >= sessions:
            shares.append(np.log(np.median(after) / np.median(before)) / -factor.iat[row, col])
    return {"splits": len(shares), "median": float(np.median(shares)) if shares else None}


class VolumeTrendScorer:
    """``scorer(members, day, groups)``: one row per member, in order, with
    ``score`` (NaN unless ok), ``status`` and ``months`` (months present in the
    window). ``groups`` is not used: L19 has no sectors."""

    def __init__(self, raw_volume: pd.DataFrame, raw_close: pd.DataFrame,
                 adj_close: pd.DataFrame, params: L19Params = L19Params()) -> None:
        self.params = params
        self._daily = _adjusted_volume(raw_volume, raw_close, adj_close, params)
        self._dates = self._daily.index.normalize()
        self._session_months = self._daily.index.to_period("M")
        self._monthly = _monthly(self._daily, params)
        #: True from a name's first counted session on.
        self._seen = self._daily.notna().cummax()

    def _signal_month(self, month: pd.Period, end: int) -> pd.DataFrame:
        """The signal month from its sessions before row ``end`` (exclusive)."""
        start = int(self._session_months.searchsorted(month, side="left"))
        return _monthly(self._daily.iloc[start:end], self.params)

    def __call__(self, members: Sequence[str], day: Any, groups: Any = None) -> pd.DataFrame:
        params = self.params
        names = [str(m) for m in members]
        day = pd.Timestamp(day).normalize()
        month = day.to_period("M")
        end = int(self._dates.searchsorted(day, side="right"))

        window = pd.period_range(end=month, periods=params.window_months, freq="M")
        earlier = self._monthly.loc[self._monthly.index < month]
        current = self._signal_month(month, end)
        current = current.loc[current.index == month]
        table = pd.concat([earlier, current]).reindex(index=window, columns=names)

        y = table.to_numpy(dtype=float)
        present = np.isfinite(y)
        months = present.sum(axis=0)
        x = np.arange(1 - params.window_months, 1, dtype=float)[:, None]
        with np.errstate(divide="ignore", invalid="ignore"):
            x_mean = np.where(present, x, 0.0).sum(axis=0) / months
            y_mean = np.where(present, y, 0.0).sum(axis=0) / months
            dx = np.where(present, x - x_mean, 0.0)
            dy = np.where(present, y - y_mean, 0.0)
            sxx = (dx * dx).sum(axis=0)
            slope = (dx * dy).sum(axis=0) / sxx
            score = -(slope / y_mean)
            usable = ((sxx / months >= _DEGENERATE) & (y_mean >= _DEGENERATE)
                      & np.isfinite(score))

        if end:
            seen = self._seen.iloc[end - 1].reindex(names, fill_value=False).to_numpy(dtype=bool)
        else:
            seen = np.zeros(len(names), dtype=bool)
        status = np.select(
            [~seen, ~present[-1], months < params.min_months, ~usable],
            ["no_bars", "missing_signal_month", "too_few_months", "error"],
            default="ok",
        )
        return pd.DataFrame(
            {"score": np.where(status == "ok", score, np.nan),
             "status": status.astype(object), "months": months.astype(int)},
            index=pd.Index(names, dtype=object),
        )
