"""
InvestYo Quant Platform - Jegadeesh-Titman Cross-Sectional Momentum Signal
===========================================================================
Reference: Jegadeesh & Titman (1993), "Returns to Buying Winners and Selling
Losers: Implications for Stock Market Efficiency," Journal of Finance 48(1):65-91.

STRATEGY LOGIC
--------------
Formation period : 12 months, skipping the most-recent month (avoids 1-month
                   short-term reversal documented by Jegadeesh 1990).
Return formula   : r = price[t-22] / price[t-252] - 1
                   where t-22 skips ~1 month and t-252 is the 12-month lookback.
Holding period   : 1 month (rebalanced by the orchestrator).
Universe         : All tickers in the current pipeline run.

SIGNAL ARCHITECTURE
-------------------
This module uses the two-phase hook pattern:

  pre_compute(universe_df, context)  — ONCE per cycle
      Reads ``XSec_12_1M`` return from universe_df (pre-computed by the
      orchestrator via vectorized shift operations on the full price matrix).
      Computes cross-sectional ranks in one vectorized call as
      (rank - 1) / (N - 1) in [0, 1] (signals/rank_utils.py::unit_rank),
      so the lowest name is 0, the highest 1 and the mean exactly 0.5.
      Needs N >= 2 valid returns; below that no ranks are stored and every
      ticker scores 0 (rank(pct=True) was in [1/N, 1], biasing the mean
      score by +1/N and scoring a one-name universe +1.0).
      Stores {ticker: rank} in context.xsec_percentile_ranks.

  compute(row, context)              — once PER TICKER
      Looks up the ticker's rank from context.xsec_percentile_ranks.
      Returns score = 2 * (rank - 0.5), mapping [0, 1] → [-1, +1].

LOOKAHEAD PREVENTION
--------------------
- The 12-1m return uses shift(22) and shift(252) computed by the orchestrator
  before the per-ticker loop, so t never includes current-month data.
- pre_compute only reads columns already present in universe_df — it never
  fetches new data or peeks at future rows.

LONG-ONLY SCOPE
---------------
Bottom-quintile short overlay is not wired by default (retail simplicity).
Weight = 15.0 in SIGNAL_WEIGHTS; negative scores reduce Kelly Target naturally.
"""

from __future__ import annotations

import logging
from typing import Dict, Optional

import numpy as np
import pandas as pd

from signals.base import SignalModule, SignalContext, SignalOutput
from signals.rank_utils import MIN_RANK_POPULATION, unit_rank, unit_rank_rows
from signals.registry import global_registry
from settings import settings

logger = logging.getLogger(__name__)

# Column written by the orchestrator helper into dashboard_df / universe_df
XSEC_RETURN_COL = "XSec_12_1M"
SYMBOL_COL = "Symbol"


# Reason prefix of compute()'s rank-unavailable placeholder (read by is_missing_input).
RANK_UNAVAILABLE_PREFIX = "WARNING: Cross-sectional rank unavailable for "


class CrossSectionalMomentumSignal(SignalModule):
    """
    Jegadeesh-Titman cross-sectional momentum signal module.

    Uses the pre_compute / compute two-phase pattern to avoid recomputing
    universe-wide ranks once per ticker.
    """

    name = "cross_sectional_momentum"
    required_features: list[str] = []  # Cross-sectional data lives in context, not row
    # Scale-free, full-day-independent columns only (docs/architecture/ml-and-reports.md).
    meta_label_features = ["Vol_20", "Vol_50", "RSI_14", "ROC_12M", "ROC_6M", "RSI_2"]

    # ------------------------------------------------------------------ #
    # Phase 1: called once per cycle on the full universe DataFrame        #
    # ------------------------------------------------------------------ #

    def pre_compute(
        self,
        universe_df: pd.DataFrame,
        context: SignalContext,
    ) -> None:
        """Compute universe percentile ranks from 12-1m returns.

        Parameters
        ----------
        universe_df : pd.DataFrame
            Dashboard DataFrame with one row per ticker.
            Must contain columns ``Symbol`` and ``XSec_12_1M``.
        context : SignalContext
            Shared context; ``xsec_percentile_ranks`` is populated in-place.
        """
        if SYMBOL_COL not in universe_df.columns:
            logger.warning(
                "CrossSectionalMomentumSignal.pre_compute: '%s' column missing; "
                "ranks will be empty.",
                SYMBOL_COL,
            )
            return

        if XSEC_RETURN_COL not in universe_df.columns:
            logger.warning(
                "CrossSectionalMomentumSignal.pre_compute: '%s' column missing; "
                "ranks will be empty.  Ensure main_orchestrator calls "
                "compute_xsec_momentum_ranks() before run_pre_compute().",
                XSEC_RETURN_COL,
            )
            return

        # Vectorized percentile rank — ascending=True means low returns get low rank
        raw_returns: pd.Series = universe_df.set_index(SYMBOL_COL)[XSEC_RETURN_COL]
        valid_returns = raw_returns.dropna()

        if len(valid_returns) < MIN_RANK_POPULATION:
            # One name (or none) has no cross-section to rank against:
            # no ranks, so compute() scores 0 (never a fabricated +1.0).
            logger.warning(
                "CrossSectionalMomentumSignal.pre_compute: %d valid return(s), "
                "need >= %d; cannot compute cross-sectional ranks.",
                len(valid_returns), MIN_RANK_POPULATION,
            )
            context.xsec_percentile_ranks = {}
            return

        # (rank - 1) / (N - 1) in [0, 1], average ranks for ties.
        pct_ranks: pd.Series = unit_rank(valid_returns)

        context.xsec_percentile_ranks = pct_ranks.to_dict()
        # DEBUG, not INFO: pre_compute runs once per date in a backtest/replay
        # loop (e.g. signal_replay_balanced_blend's day-by-day adapter can call
        # this thousands of times in a single validation run), so INFO here
        # floods the log without adding signal beyond the once-a-day production
        # case DEBUG already covers.
        logger.debug(
            "CrossSectionalMomentumSignal.pre_compute: ranked %d tickers.",
            len(pct_ranks),
        )

    # ------------------------------------------------------------------ #
    # Phase 2: called once per ticker                                       #
    # ------------------------------------------------------------------ #

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """The rank-unavailable branch's reason string (``SignalModule.is_missing_input``).

        Not confidence: it is ``|score|`` here, so a real median rank (score
        0.0) also has confidence 0.0.
        """
        return str(getattr(output, "explanation", "")).startswith(RANK_UNAVAILABLE_PREFIX)

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        """Map this ticker's cross-sectional rank to a [-1, +1] score.

        Parameters
        ----------
        row : pd.Series
            Per-ticker indicator row (``Symbol`` key must be present).
        context : SignalContext
            Shared context containing pre-computed ``xsec_percentile_ranks``.

        Returns
        -------
        SignalOutput
            score = 2 * (rank - 0.5), confidence = |score|, explanation string.
        """
        ticker: str = str(row.get(SYMBOL_COL, ""))
        ranks = context.xsec_percentile_ranks

        if not ranks or ticker not in ranks:
            return SignalOutput(
                score=0.0,
                confidence=0.0,
                explanation=(
                    f"{RANK_UNAVAILABLE_PREFIX}{ticker}. "
                    "Score set to 0 (neutral)."
                ),
            )

        rank: float = ranks[ticker]  # [0, 1]
        # Linear mapping: rank=1.0 → score=+1.0 (top), rank=0.0 → score=-1.0 (bottom)
        score: float = 2.0 * (rank - 0.5)

        weight = settings.SIGNAL_WEIGHTS.get(self.name, 15.0)
        contrib = score * weight

        quintile = _quintile_label(rank)
        direction = "Bullish" if score > 0 else ("Bearish" if score < 0 else "Neutral")
        sign = "+" if contrib >= 0 else ""

        explanation = (
            f"{sign}{contrib:.1f}pts: XSec Momentum {direction} "
            f"(rank={rank:.3f}, {quintile}, score={score:+.3f})"
        )
        return SignalOutput(
            score=score,
            confidence=abs(score),
            explanation=explanation,
        )

    # ------------------------------------------------------------------ #
    # Vectorized historical-backfill fast path (ml/forecast_backfill.py    #
    # only -- never called from the live per-cycle pipeline)               #
    # ------------------------------------------------------------------ #

    def compute_batch_xsec(self, ranks_wide: pd.DataFrame) -> Optional[pd.DataFrame]:
        """Vectorized replay of compute()'s score formula across every date
        at once.

        Must stay numerically identical to the per-date pre_compute() +
        per-ticker compute() combination:
            rank = unit_rank(valid_returns)                        # pre_compute
            score = 2.0 * (rank - 0.5)                             # compute
        ``ranks_wide`` must therefore be :func:`xsec_unit_ranks_wide` of the
        Date x Ticker return panel (ml/forecast_backfill.py builds it that
        way), with a date of fewer than 2 valid returns all-NaN, exactly as
        pre_compute stores no ranks for it (verified by
        tests/test_forecast_backfill.py's fast-path/slow-path parity test).

        confidence/explanation/meta_label_proba from the slow path are NOT
        reproduced here -- they are confirmed unused downstream in
        ml/forecast_backfill.py (`_resolve_meta_features` resolves this
        module's meta_label_features against step 2's shared technical
        columns, never against out_df's columns); only `score`'s sign feeds
        the exported ``{name}_Signal`` column, and this hook preserves that
        exactly.
        """
        return 2.0 * (ranks_wide - 0.5)


def xsec_unit_ranks_wide(xsec_return_wide: pd.DataFrame) -> pd.DataFrame:
    """Per-date (row-wise) version of pre_compute()'s rank, for the
    vectorized backfill path: ``unit_rank`` on every row, all-NaN for a
    date with fewer than 2 valid returns."""
    return unit_rank_rows(xsec_return_wide)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _quintile_label(rank: float) -> str:
    """Return a human-readable quintile label for a [0, 1] percentile rank."""
    if rank >= 0.80:
        return "Q5-Winner"
    if rank >= 0.60:
        return "Q4"
    if rank >= 0.40:
        return "Q3"
    if rank >= 0.20:
        return "Q2"
    return "Q1-Loser"


# Auto-register
global_registry.register(CrossSectionalMomentumSignal())
