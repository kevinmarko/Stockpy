"""
InvestYo Quant Platform - Fama-French-Style Multifactor Cross-Sectional Signal
================================================================================
Reference: Fama & French (1992, 1993) value/size factors; Hou, Xue & Zhang
(2020), "Replicating Anomalies," Review of Financial Studies 33(5):2019-2133
-- ~65% of published cross-sectional "anomalies" fail to replicate out of
sample, so this module is deliberately restricted to the four factors with
the strongest, most-replicated economic priors:

  Value     : book-to-market (1/P/B) and earnings yield (1/P/E)
  Quality   : mean of available {ROE, operating margin, gross margin}; NaN
              (factor dropped for that ticker) when none is available
  Low Vol   : negative of trailing 60-day realized volatility
  Size      : negative of log market cap (smaller = positive), microcap-excluded

Momentum (the fifth Fama-French-style factor with a strong prior) is already
implemented separately in signals/cross_sectional_momentum.py and is NOT
duplicated here.

SIGNAL ARCHITECTURE
--------------------
Two-phase hook pattern, same convention as CrossSectionalMomentumSignal:

  pre_compute(universe_df, context)  -- ONCE per cycle
      Reads the raw factor inputs (book_to_market, earnings_yield,
      quality_factor_score, low_vol_score, log_market_cap, Market Cap)
      written into universe_df by processing_engine.calculate_fundamental_metrics().
      Excludes microcaps (Market Cap < settings.MULTIFACTOR_MICROCAP_THRESHOLD).
      Names with no market cap reported (their own "unknown" bucket, not
      microcap) are outside the z-scoring population (they never move anyone's
      mean/std and are never ranked as a zero cap) but ARE scored: Value /
      Quality / LowVol against the known-cap population's statistics, Size left
      out, composite renormalised over the available factors. A duplicate
      Symbol keeps its most complete row, earliest on a tie (logged). Z-scores each input,
      winsorizes at +/-3, averages into per-factor Z's and a composite, and
      stores everything in context.multifactor_scores keyed by ticker.

  compute(row, context)              -- once PER TICKER
      Looks up the ticker's composite Z from context.multifactor_scores and
      maps it to [-1, +1] via tanh(z / 2). Microcap-excluded or
      data-unavailable tickers get a neutral 0.0 score (never a fabricated
      factor exposure).

LOOKAHEAD PREVENTION
---------------------
- All raw inputs are themselves lookahead-free: book_to_market/earnings_yield/
  quality_factor_score/log_market_cap come from current point-in-time
  yfinance fundamentals (not historical data subject to shift errors), and
  low_vol_score is sourced from calculate_momentum_metrics()'s
  Realized_Vol_60D, which uses .shift(1) before its rolling window.
- pre_compute only reads columns already present in universe_df -- it never
  fetches new data or peeks at future rows.
- Cross-sectional z-scoring uses only the current cycle's universe; no
  forward-looking statistics are used.

LONG/SHORT SCOPE
------------------
Score can be negative (cheap-but-low-quality / expensive-high-vol names
score negatively), unlike the long-only RSI(2) module. Weight = 15.0 in
SIGNAL_WEIGHTS (see settings.py comment for why this deviates from the
"0.15" figure used in the original task spec -- it is rescaled to match this
codebase's existing points-scale weight convention, where contribution =
score[-1,1] * weight and weights for other modules range 10-45).
"""

from __future__ import annotations

import logging
import math
from typing import Dict, Optional

import numpy as np
import pandas as pd

from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry
from settings import settings

logger = logging.getLogger(__name__)

SYMBOL_COL = "Symbol"
MARKET_CAP_COL = "Market Cap"

# Raw factor-input columns written into dashboard_df by
# processing_engine.calculate_fundamental_metrics() / calculate_technical_metrics().
RAW_INPUT_COLS = [
    "book_to_market",
    "earnings_yield",
    "quality_factor_score",
    "low_vol_score",
    "log_market_cap",
]

WINSOR_LIMIT = 3.0


def _zscore_stats(series: pd.Series):
    """Mean and sample std (ddof=1) of the finite values of ``series``, or None.

    None when fewer than 2 finite values exist or the std is degenerate
    (< 1e-12 / NaN). +/-inf is missing, like NaN. The mean/std are taken over a
    symbol-sorted copy so they are identical however the frame's rows are
    ordered (floating-point sums depend on summation order).
    """
    numeric = pd.to_numeric(series, errors="coerce").astype(float)
    if not np.isfinite(numeric.dropna().to_numpy()).all():
        series = numeric.where(np.isfinite(numeric.to_numpy()))
    valid = series.dropna()
    if len(valid) < 2:
        return None
    try:
        valid = valid.sort_index(kind="mergesort")
    except TypeError:  # an unorderable mixed-type index: keep the given order
        pass

    mean = valid.mean()
    std = valid.std(ddof=1)
    # A near-zero (but not exactly zero) std is floating-point noise from a
    # near-constant cross-section, not real dispersion -- the same
    # degenerate-std convention as legacy/risk/etf_transmission.py and
    # validation/metrics.py::sharpe_ratio. Without this, such a cross-section
    # would fabricate a confident (bounded but arbitrary-sign) +/-WINSOR_LIMIT
    # z-score from noise instead of the honest NaN this docstring promises.
    if not std or std < 1e-12 or math.isnan(std):
        return None
    return mean, std


def _apply_zscore(series: pd.Series, stats, limit: float = WINSOR_LIMIT) -> pd.Series:
    """z-score ``series`` against precomputed ``stats`` (all-NaN when None)."""
    if stats is None:
        return pd.Series(float("nan"), index=series.index)
    numeric = pd.to_numeric(series, errors="coerce").astype(float)
    if not np.isfinite(numeric.dropna().to_numpy()).all():
        series = numeric.where(np.isfinite(numeric.to_numpy()))
    mean, std = stats
    z = (series - mean) / std
    return z.clip(lower=-limit, upper=limit)


def _zscore_winsorize(series: pd.Series, limit: float = WINSOR_LIMIT) -> pd.Series:
    """Cross-sectional z-score, then clip to [-limit, +limit].

    NaN inputs propagate as NaN (never fabricated as 0); a zero-variance
    cross-section (all values identical, or <2 valid observations) returns
    all-NaN rather than dividing by zero. +/-inf is missing too, like NaN (one
    inf cell must not silence the whole factor).
    """
    return _apply_zscore(series, _zscore_stats(series), limit)


# Reason strings of compute()'s no-score branches (read by is_missing_input).
_UNAVAILABLE_PREFIX = "WARNING: Multifactor scores unavailable for "
_MICROCAP_SUFFIX = " excluded from multifactor scoring (microcap)."
_NAN_COMPOSITE_PREFIX = "WARNING: Multifactor composite is NaN for "


class MultifactorSignal(SignalModule):
    """
    Fama-French-style multifactor (Value, Quality, Low-Vol, Size) cross-
    sectional signal module.

    Uses the pre_compute / compute two-phase pattern, mirroring
    CrossSectionalMomentumSignal, to z-score the full universe once per cycle
    rather than per ticker.
    """

    name = "multifactor"
    required_features: list[str] = []  # Cross-sectional data lives in context, not row

    # ------------------------------------------------------------------ #
    # Phase 1: called once per cycle on the full universe DataFrame        #
    # ------------------------------------------------------------------ #

    def pre_compute(
        self,
        universe_df: pd.DataFrame,
        context: SignalContext,
    ) -> None:
        """Compute per-ticker Value_Z / Quality_Z / LowVol_Z / Size_Z / composite.

        Parameters
        ----------
        universe_df : pd.DataFrame
            Dashboard DataFrame with one row per ticker. Must contain
            ``Symbol``, ``Market Cap``, and the RAW_INPUT_COLS.
        context : SignalContext
            Shared context; ``multifactor_scores`` is populated in-place.
        """
        if SYMBOL_COL not in universe_df.columns:
            logger.warning("MultifactorSignal.pre_compute: '%s' column missing; scores will be empty.", SYMBOL_COL)
            return

        missing_inputs = [c for c in RAW_INPUT_COLS if c not in universe_df.columns]
        if missing_inputs:
            logger.warning(
                "MultifactorSignal.pre_compute: missing raw input columns %s; "
                "ensure processing_engine.calculate_fundamental_metrics() ran first. "
                "Scores will be empty.",
                missing_inputs,
            )
            return

        # A duplicate Symbol made is_microcap.loc[ticker] a Series and bool()
        # raised, which (before #1431) aborted every module's pre_compute.
        # Keep one row per symbol, deterministically: the one with the most
        # measured inputs (Market Cap + RAW_INPUT_COLS), the earliest on a tie,
        # so a NaN-filled duplicate never displaces a complete row. The kept
        # rows stay in their original order; the dropped symbols are logged.
        if universe_df[SYMBOL_COL].duplicated().any():
            measured_cols = [c for c in [MARKET_CAP_COL, *RAW_INPUT_COLS] if c in universe_df.columns]
            n_measured = (
                universe_df[measured_cols]
                .apply(pd.to_numeric, errors="coerce")
                .notna()
                .sum(axis=1)
                .to_numpy()
            )
            order = pd.DataFrame({
                "sym": universe_df[SYMBOL_COL].to_numpy(),
                "n": -n_measured,
                "pos": np.arange(len(universe_df)),
            }).sort_values(["n", "pos"], kind="mergesort")
            keep_pos = np.sort(order.drop_duplicates("sym", keep="first")["pos"].to_numpy())
            dropped = sorted({
                str(s) for s in universe_df[SYMBOL_COL].to_numpy()[
                    np.setdiff1d(np.arange(len(universe_df)), keep_pos)
                ]
            })
            logger.warning(
                "MultifactorSignal.pre_compute: %d duplicate Symbol row(s) dropped "
                "(kept the row with the most measured inputs, earliest on a tie): %s",
                len(universe_df) - len(keep_pos), ", ".join(dropped),
            )
            universe_df = universe_df.iloc[keep_pos]

        df = universe_df.set_index(SYMBOL_COL)
        market_cap = pd.to_numeric(
            df.get(MARKET_CAP_COL, pd.Series(float("nan"), index=df.index)), errors="coerce"
        )

        microcap_threshold = settings.MULTIFACTOR_MICROCAP_THRESHOLD
        # Unknown is unknown: an unreported (NaN / non-finite) market cap is its
        # own bucket, not "microcap" (it used to be fillna(0.0) < threshold).
        # Operator decision 2026-11-26: such a name is scored on the factors it
        # does have (Value, Quality, LowVol), renormalised over them (the
        # composite is the mean over the available factors); only the Size
        # factor, which needs the cap, is left out. It is NOT part of the
        # cross-sectional population (it does not move anyone's mean/std, so
        # scores of names WITH a cap are unchanged) and it is never ranked as
        # a zero cap. Its z-scores use the known-cap population's statistics.
        # Microcaps (cap known and below the threshold) stay excluded.
        is_unknown_cap = pd.Series(~np.isfinite(market_cap.to_numpy(dtype=float)), index=market_cap.index)
        is_microcap = (market_cap < microcap_threshold) & ~is_unknown_cap

        scores: Dict[str, Dict[str, float]] = {}

        # The z-scoring population: known-cap, non-microcap names only.
        population = df.loc[~is_microcap & ~is_unknown_cap]
        scorable = df.loc[~is_microcap]  # population + unknown-cap names

        def _z(col: str) -> pd.Series:
            return _apply_zscore(scorable[col], _zscore_stats(population[col]))

        b2m_z = _z("book_to_market")
        ey_z = _z("earnings_yield")
        quality_z = _z("quality_factor_score")
        lowvol_z = _z("low_vol_score")
        size_z_raw = _zscore_winsorize(population["log_market_cap"])

        value_z = pd.concat([b2m_z, ey_z], axis=1).mean(axis=1, skipna=True)
        # smaller market cap -> positive size exposure; reindexed over the
        # scorable names, an unknown-cap name's Size_Z is NaN (never ranked).
        size_z = (-size_z_raw).reindex(scorable.index)

        composite = pd.concat(
            [value_z, quality_z, lowvol_z, size_z], axis=1
        ).mean(axis=1, skipna=True).clip(lower=-WINSOR_LIMIT, upper=WINSOR_LIMIT)

        for ticker in df.index:
            if bool(is_microcap.loc[ticker]):
                scores[str(ticker)] = {
                    "Value_Z": float("nan"),
                    "Quality_Z": float("nan"),
                    "LowVol_Z": float("nan"),
                    "Size_Z": float("nan"),
                    "Multifactor_Composite": float("nan"),
                    "excluded_microcap": True,
                    "excluded_unknown_market_cap": False,
                }
                continue

            unknown = bool(is_unknown_cap.loc[ticker])
            scores[str(ticker)] = {
                "Value_Z": float(value_z.get(ticker, float("nan"))),
                "Quality_Z": float(quality_z.get(ticker, float("nan"))),
                "LowVol_Z": float(lowvol_z.get(ticker, float("nan"))),
                "Size_Z": float("nan") if unknown else float(size_z.get(ticker, float("nan"))),
                "Multifactor_Composite": float(composite.get(ticker, float("nan"))),
                "excluded_microcap": False,
                "excluded_unknown_market_cap": unknown,
            }

        context.multifactor_scores = scores
        # DEBUG, not INFO: pre_compute runs once per date in a backtest/replay
        # loop (e.g. signal_replay_balanced_blend's day-by-day adapter can call
        # this thousands of times in a single validation run), so INFO here
        # floods the log without adding signal beyond the once-a-day production
        # case DEBUG already covers.
        logger.debug(
            "MultifactorSignal.pre_compute: scored %d tickers (%d microcap-excluded, "
            "%d with no market cap reported, scored without the size factor).",
            len(scores), int(is_microcap.sum()), int(is_unknown_cap.sum()),
        )

    # ------------------------------------------------------------------ #
    # Phase 2: called once per ticker                                       #
    # ------------------------------------------------------------------ #

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """compute()'s three no-score branches, by reason string
        (``SignalModule.is_missing_input``): scores unavailable,
        microcap excluded, NaN composite. Not confidence: it is ``|score|``, so a real
        0.0 composite also has confidence 0.0.
        """
        text = str(getattr(output, "explanation", ""))
        return (
            text.startswith(_UNAVAILABLE_PREFIX)
            or text.startswith(_NAN_COMPOSITE_PREFIX)
            or (text.startswith("DETAIL: ") and text.endswith(_MICROCAP_SUFFIX))
        )

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        """Map this ticker's composite Z-score to a [-1, +1] score via tanh(z/2).

        Returns a neutral 0.0 score (never a fabricated factor exposure) if
        the ticker is microcap-excluded, is missing
        from context.multifactor_scores,
        or its composite is NaN (e.g. insufficient cross-sectional population).
        """
        ticker: str = str(row.get(SYMBOL_COL, ""))
        entry: Optional[Dict[str, float]] = context.multifactor_scores.get(ticker)

        if entry is None:
            return SignalOutput(
                score=0.0,
                confidence=0.0,
                explanation=(
                    f"{_UNAVAILABLE_PREFIX}{ticker}. "
                    "Score set to 0 (neutral)."
                ),
            )

        if entry.get("excluded_microcap"):
            return SignalOutput(
                score=0.0,
                confidence=0.0,
                explanation=f"DETAIL: {ticker}{_MICROCAP_SUFFIX}",
            )

        composite = entry.get("Multifactor_Composite", float("nan"))
        if composite is None or (isinstance(composite, float) and math.isnan(composite)):
            return SignalOutput(
                score=0.0,
                confidence=0.0,
                explanation=(
                    f"{_NAN_COMPOSITE_PREFIX}{ticker} "
                    "(insufficient cross-sectional data). Score set to 0 (neutral)."
                ),
            )

        score = float(np.tanh(composite / 2.0))
        weight = settings.SIGNAL_WEIGHTS.get(self.name, 15.0)
        contrib = score * weight
        sign = "+" if contrib >= 0 else ""

        unknown_cap = bool(entry.get("excluded_unknown_market_cap"))
        size_txt = "n/a" if unknown_cap else f"{entry.get('Size_Z', float('nan')):+.2f}"
        explanation = (
            f"{sign}{contrib:.1f}pts: Multifactor composite={composite:+.2f} "
            f"(Value={entry.get('Value_Z', float('nan')):+.2f}, "
            f"Quality={entry.get('Quality_Z', float('nan')):+.2f}, "
            f"LowVol={entry.get('LowVol_Z', float('nan')):+.2f}, "
            f"Size={size_txt}) -> score={score:+.3f}"
        )
        if unknown_cap:
            explanation += (
                f"; size factor unavailable (market cap not reported for {ticker}), "
                "composite renormalised over the other factors"
            )
        return SignalOutput(
            score=score,
            confidence=abs(score),
            explanation=explanation,
        )


# Auto-register
global_registry.register(MultifactorSignal())
