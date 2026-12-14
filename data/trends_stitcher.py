"""data/trends_stitcher.py — Google Trends Overlapping Window Stitcher & ASVI Calculator
=============================================================================================
Provides production modules for:
1. GoogleTrendsStitcher: An overlapping-window stitching algorithm to reconstruct a
   continuous, long-term daily Search Volume Index (SVI) series from adjacent 90-day
   daily Google Trends intervals (which maintain high daily resolution).
2. ASVICalculator: Calculates Abnormal Search Volume Index (ASVI) per Da, Engelberg & Gao (2011),
   isolating attention shocks via a strictly causal, no-lookahead rolling log-median filter:
       ASVI_t = ln(SVI_t) - ln(Median(SVI_{t-k ... t-1}))
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional, Sequence, Tuple
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# Overlap sums at or below this are "no search volume": no usable scaling ratio.
_DEGENERATE_OVERLAP_SUM = 1e-9


class DegenerateSeamError(ValueError):
    """A stitch seam had no search volume to scale by (either side's overlap
    sum <= ``_DEGENERATE_OVERLAP_SUM``) and sits inside the latest ASVI baseline."""


class GoogleTrendsStitcher:
    """Implements an overlapping window stitching algorithm to reconstruct a long-term daily SVI series
    from adjacent 90-day daily Google Trends intervals (which maintain daily resolution).
    """

    @staticmethod
    def get_scaling_metadata(period_a_svi: pd.Series, period_b_svi: pd.Series) -> dict:
        """Extracts the geometric scaling factor and overlap window for two periods.

        Single source of truth for BOTH the scaling factor `f` AND the overlap window
        (`overlap_dates`) used by `stitch_intervals` — callers must reuse `overlap_dates`
        rather than re-deriving it via a second `.index.intersection()` call. The overlap
        window's start/end boundaries are not returned as separate keys since they're
        trivially derivable from `overlap_dates` (`overlap_dates[0]` / `overlap_dates[-1]`)
        -- a caller that only needs the boundaries can take them from there.
        """
        overlap_dates = period_a_svi.index.intersection(period_b_svi.index)
        if len(overlap_dates) == 0:
            raise ValueError("No overlapping dates found between Period A and Period B for scaling.")

        overlap_a = period_a_svi.loc[overlap_dates]
        overlap_b = period_b_svi.loc[overlap_dates]

        sum_a = float(overlap_a.sum())
        sum_b = float(overlap_b.sum())

        # Symmetric epsilon-substitution guard: if EITHER side's overlap sum is
        # near-zero, the ratio is unreliable/undefined in a meaningful sense —
        # passthrough (f=1.0) rather than compute a ratio against a near-zero
        # value on only one side. A guard that only checks sum_b (as this used
        # to) still lets a real, near-zero-but-nonzero sum_b divide into a real
        # sum_a and blow up by orders of magnitude — symmetric across all four
        # quadrants (both-zero, A-zero/B-real, A-real/B-zero, both-real) is
        # what actually closes that gap.
        degenerate = sum_a <= _DEGENERATE_OVERLAP_SUM or sum_b <= _DEGENERATE_OVERLAP_SUM
        if degenerate:
            f = 1.0
        else:
            f = sum_a / sum_b

        return {
            "overlap_dates": overlap_dates,
            "f": f,
            "degenerate": degenerate,
        }

    @staticmethod
    def stitch_intervals(period_a_svi: pd.Series, period_b_svi: pd.Series) -> pd.Series:
        """Stitches two adjacent daily periods where period_b follows period_a with an overlapping window.
        Calculates a scaling factor using the overlapping non-zero days to scale period_b's SVI scale
        to align with period_a's scale.

        Args:
            period_a_svi (pd.Series): Daily SVI series for the baseline period (earlier in time).
            period_b_svi (pd.Series): Daily SVI series for the subsequent period (later in time).

        Returns:
            pd.Series: Stitched and rescaled daily SVI series.
        """
        if period_a_svi.empty:
            return period_b_svi.copy()
        if period_b_svi.empty:
            return period_a_svi.copy()

        # Delegate to single source of truth for both the scaling factor AND the overlap window
        # (get_scaling_metadata's own guard is symmetric across sum_a/sum_b -- see its docstring
        # for why a denominator-only guard let a real sum_a blow up by orders of magnitude
        # whenever sum_b alone happened to be near-zero).
        meta = GoogleTrendsStitcher.get_scaling_metadata(period_a_svi, period_b_svi)
        overlap_dates = meta["overlap_dates"]
        f = meta["f"]

        # Rescale Period B
        scaled_b = period_b_svi * f

        # Combine the series: use Period A values first, and update/extend with scaled Period B values
        combined = period_a_svi.combine_first(scaled_b)

        # To maintain index range consistency, update the overlap with the smoothed average
        for date in overlap_dates:
            combined.loc[date] = (period_a_svi.loc[date] + scaled_b.loc[date]) / 2.0

        return combined.sort_index()

    @classmethod
    def stitch_multiple_intervals(
        cls,
        intervals: Sequence[pd.Series],
        *,
        fail_on_degenerate_seam_within_days: Optional[int] = None,
    ) -> pd.Series:
        """Stitches an arbitrary ordered sequence of adjacent overlapping SVI periods.

        Args:
            intervals (Sequence[pd.Series]): List of chronological daily SVI series.
            fail_on_degenerate_seam_within_days: ``None`` (default) keeps the
                historical behaviour: a seam whose overlap has no search volume
                is joined with ``f = 1.0``. With ``N``, such a seam whose last
                overlap date is within ``N`` days of the final stitched date
                raises ``DegenerateSeamError`` (it would sit inside the latest
                ASVI baseline and join two unrelated scales).

        Returns:
            pd.Series: Continuously stitched daily SVI series.
        """
        if not intervals:
            return pd.Series(dtype=float)

        check = fail_on_degenerate_seam_within_days is not None
        degenerate_seams: list = []
        stitched = intervals[0]
        for next_interval in intervals[1:]:
            if check and not stitched.empty and not next_interval.empty:
                meta = cls.get_scaling_metadata(stitched, next_interval)
                if meta["degenerate"]:
                    od = meta["overlap_dates"]
                    degenerate_seams.append((
                        od[-1],
                        float(stitched.loc[od].sum()),
                        float(next_interval.loc[od].sum()),
                    ))
            stitched = cls.stitch_intervals(stitched, next_interval)

        if degenerate_seams and not stitched.empty:
            cutoff = stitched.index.max() - pd.Timedelta(days=int(fail_on_degenerate_seam_within_days))
            near = [seam for seam in degenerate_seams if seam[0] >= cutoff]
            if near:
                detail = "; ".join(
                    f"seam ending {d.date().isoformat()} (overlap sums {a:g} vs {b:g})"
                    for d, a, b in near
                )
                raise DegenerateSeamError(
                    f"stitch seam without search volume within "
                    f"{int(fail_on_degenerate_seam_within_days)} days of the latest date "
                    f"({stitched.index.max().date().isoformat()}): {detail}"
                )
        return stitched

    @staticmethod
    def splice_newest_window(
        stored: pd.Series,
        window: pd.Series,
        *,
        min_overlap_days: int,
    ) -> Tuple[pd.Series, dict]:
        """Splice a freshly downloaded newest window onto a stored stitched series.

        Used by the daemon's incremental refresh: instead of re-downloading the
        whole year, it downloads only the newest window (one request) and
        rescales it onto the stored series.

        1. ``f`` comes from ``get_scaling_metadata`` over the dates the two
           share (the single source of truth for ``f`` and the overlap).
        2. The result is ``stored`` for every date **before** the window's first
           date, then ``window * f`` for every window date.

        Unlike ``stitch_intervals``, the overlap is not averaged. The splice
        runs on every refresh, so averaging would rewrite the same past days
        again each day, blending older samples into newer ones. The new window
        is Google's most recent sample of those days, so it replaces them.

        The latest ASVI does not depend on ``f``. ASVI is
        ``ln(SVI_t) - ln(median(SVI_{t-84..t-1}))``, and the default 90-day
        window holds day ``t`` and its whole 84-day baseline on one scale, so a
        constant factor cancels. An error in ``f`` only moves older history.

        Raises ``ValueError`` (the caller records a failed batch and does a full
        download next) when:

        - either input is empty;
        - the two share fewer than ``min_overlap_days`` dates;
        - either side's overlap sums to ~0. ``get_scaling_metadata`` would then
          pass ``f = 1.0`` through, which a full stitch can tolerate but a
          splice cannot: it would silently join two unrelated scales.

        Returns ``(series, meta)``, where ``meta`` holds ``f``,
        ``overlap_days``, ``window_start``, ``window_end``, ``sum_stored`` and
        ``sum_window`` (ISO dates, plain floats).
        """
        if stored.empty:
            raise ValueError("no stored series to splice onto")
        if window.empty:
            raise ValueError("the new window is empty")
        window = window.sort_index()
        stored = stored.sort_index()
        overlap = stored.index.intersection(window.index)
        if len(overlap) < max(1, int(min_overlap_days)):
            raise ValueError(
                f"only {len(overlap)} overlapping day(s) with the stored series "
                f"(need {int(min_overlap_days)})"
            )
        sum_stored = float(stored.loc[overlap].sum())
        sum_window = float(window.loc[overlap].sum())
        if sum_stored <= _DEGENERATE_OVERLAP_SUM or sum_window <= _DEGENERATE_OVERLAP_SUM:
            raise ValueError(
                f"overlap has no search volume to scale by "
                f"(stored sum {sum_stored:g}, window sum {sum_window:g})"
            )
        f = float(GoogleTrendsStitcher.get_scaling_metadata(stored, window)["f"])

        head = stored[stored.index < window.index[0]]
        spliced = pd.concat([head, window * f]).sort_index()
        meta = {
            "f": f,
            "overlap_days": int(len(overlap)),
            "window_start": window.index[0].date().isoformat(),
            "window_end": window.index[-1].date().isoformat(),
            "sum_stored": sum_stored,
            "sum_window": sum_window,
        }
        return spliced, meta

    @staticmethod
    def group_raw_windows_into_series(raw_rows: Sequence[Any]) -> List[Tuple[str, pd.Series]]:
        """Groups ``data/trends_store.py::TrendsStore.load_raw_windows()`` rows
        (objects exposing ``.window_id``/``.date``/``.value``) by ``window_id``
        into chronologically-ordered ``(window_id, pd.Series)`` pairs, one per
        window.

        ``window_id`` is an opaque UUID (see ``desktop/daemon_runtime.py``'s
        ``insert_raw_window`` call), not a chronological identifier -- windows
        are ordered by their own earliest date instead. Rows within a window
        are NOT re-sorted here: ``load_raw_windows``'s own
        ``order_by(RawTrendsDownload.date.asc())`` query already guarantees
        both per-window date order and that each window's first row is its
        earliest, so a caller passing that method's return value straight
        through gets a free, already-sorted result.
        """
        windows: dict[str, List[Any]] = {}
        for row in raw_rows:
            windows.setdefault(row.window_id, []).append(row)
        ordered_window_ids = sorted(windows, key=lambda wid: windows[wid][0].date)
        return [
            (
                window_id,
                pd.Series(
                    [r.value for r in windows[window_id]],
                    index=pd.DatetimeIndex([r.date for r in windows[window_id]]),
                ),
            )
            for window_id in ordered_window_ids
        ]

    @staticmethod
    def rows_to_series(rows: Sequence[dict]) -> pd.Series:
        """Converts a list of ``{"date": ..., "value": ...}`` dicts --
        ``data/trends_store.py::TrendsStore.get_stitched_series()``'s return
        shape -- into a ``pd.Series`` indexed by date."""
        return pd.Series(
            [row["value"] for row in rows],
            index=pd.DatetimeIndex([row["date"] for row in rows]),
        )


class ASVICalculator:
    """Extracts the Abnormal Search Volume Index (ASVI) to isolate temporal shocks of intense retail attention.
    Converts raw SVI into ASVI using a log-transform relative to a rolling window median.
    """

    @staticmethod
    def compute_asvi(
        svi_series: pd.Series,
        lookback_weeks: int = 12,
        epsilon: float = 0.1,
    ) -> pd.Series:
        """Calculates ASVI for a daily SVI series using a rolling lookback window.
        ASVI_t = ln(SVI_t) - ln(Median(SVI_{t-k ... t-1}))

        Strictly causal: the rolling median is shifted by 1 day so that information from date t
        is never included in the baseline median for date t (guaranteeing zero lookahead bias).

        Args:
            svi_series (pd.Series): A long-term continuous daily SVI series.
            lookback_weeks (int): Size of rolling lookback window in weeks (default: 12 weeks / 84 days).
            epsilon (float): Floor value to prevent log(0) domain errors.

        Returns:
            pd.Series: ASVI time series. The first ``min(7, lookback_days)``
            rows are NaN (no prior data to form a baseline).
        """
        if svi_series.empty:
            return pd.Series(dtype=float)

        lookback_days = max(lookback_weeks * 7, 7)

        # Replace 0 or negative values with epsilon
        svi_clean = svi_series.clip(lower=epsilon)

        # Calculate ln(SVI_t)
        ln_svi = np.log(svi_clean)

        # Calculate rolling median of raw SVI over lookback period, shifted by 1 to exclude current day
        rolling_median = (
            svi_clean.shift(1)
            .rolling(window=lookback_days, min_periods=min(7, lookback_days))
            .median()
        )
        
        # Rows before min_periods (the first 7) have no causal baseline and
        # stay NaN. They used to be filled with the median of the first
        # lookback_days rows, which includes dates after t: a lookahead, and
        # a made-up value (CONSTRAINT #4). Callers take the last valid value
        # (``dropna()``), so a NaN warm-up only means a very short series
        # yields no ASVI at all.

        # Calculate ln(Median)
        ln_median = np.log(rolling_median.clip(lower=epsilon))

        # Compute final ASVI
        asvi = ln_svi - ln_median
        return asvi

    @classmethod
    def compute_asvi_tail(
        cls,
        svi_series: pd.Series,
        lookback_weeks: int = 12,
        epsilon: float = 0.1,
    ) -> pd.Series:
        """``compute_asvi`` over only the last ``lookback_days + 1`` rows.

        The last row's baseline is the median of the ``lookback_days`` rows
        before it, all inside that tail, so its value is bit-identical to the
        full-series one. When the tail's last value is NaN (a NaN in the
        window), the last valid value could lie before the tail, so fall back
        to the full series. Callers that only need the last valid value use
        this; the earlier rows of the result are NOT the full-series values.
        """
        lookback_days = max(lookback_weeks * 7, 7)
        if len(svi_series) <= lookback_days + 1:
            return cls.compute_asvi(svi_series, lookback_weeks, epsilon)
        tail = cls.compute_asvi(svi_series.iloc[-(lookback_days + 1):], lookback_weeks, epsilon)
        if tail.empty or pd.isna(tail.iloc[-1]):
            return cls.compute_asvi(svi_series, lookback_weeks, epsilon)
        return tail
