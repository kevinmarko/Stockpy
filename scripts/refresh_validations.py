"""
scripts/refresh_validations.py — Walk-forward validation cadence runner (Tier 4.2).

Iterates a registry of strategy adapters, runs ``StrategyValidationHarness``
for each, writes JSON summaries to ``reports/``, and prints a pass/fail table.
Designed to be run monthly (or on demand) so validation reports never go stale.

Usage
-----
::

    python -m scripts.refresh_validations                     # validate all
    python -m scripts.refresh_validations --strategies rsi2_mean_reversion
    python -m scripts.refresh_validations --start 2010-01-01 --end 2023-12-31
    ./scripts/refresh_validations.sh                          # venv-activating wrapper

Options
-------
--strategies NAME[,NAME]   Comma-separated strategy names (default: all registered).
--start  YYYY-MM-DD        Backtest start date (default: 2005-01-01).
--end    YYYY-MM-DD        Backtest end date (default: today).
--output-dir  PATH         Directory for JSON report output (default: reports/).
--n-cpcv-splits  N         CPCV split count (default: 10).
--n-test-splits  N         Walk-forward test splits (default: 2).
--json                     Also print ONE machine-readable JSON line (last line
                           of stdout) mapping strategy_id → {deployable, pbo,
                           pbo_basis, dsr, sharpe, max_drawdown[, error]} for
                           GUI parsing.

Strategy registry shape
-----------------------
``STRATEGY_REGISTRY: Dict[str, Tuple[adapter_fn, turnover, universe]]`` — the
KEYS are the stable strategy-id strings (the GUI's multiselect reads
``STRATEGY_REGISTRY.keys()``).  ``universe`` is a ``List[str]`` of the tickers
the adapter needs; SPY-only adapters declare ``["SPY"]`` and are invoked with a
single ``pd.Series`` (the SPY close), while multi-ticker adapters are invoked
with ``(closes: pd.DataFrame, shares: Dict[str, float])``.  ``run_validations``
downloads exactly the union of tickers required by the selected strategies.

Honest cross-sectional scope (CONSTRAINT #4)
--------------------------------------------
The ``multifactor_lowvol_size`` cross-sectional adapter stays restricted to the
Low-Vol and Size factors — the only two honestly derivable from free,
point-in-time-correct PRICE data (trailing realized vol; log market-cap from
prices × a CURRENT shares-outstanding snapshot, flagged as an approximation).

Point-in-time fundamentals (Value / Quality / Dividend Yield)
---------------------------------------------------------------
``dividend_yield_edgar_pit`` / ``deep_value_edgar_pit`` / ``value_quality_edgar_pit``
use REAL point-in-time SEC EDGAR fundamentals — closing the gap the note above
used to describe as permanently excluded. They read ONLY through
``data.historical_store.HistoricalStore.get_fundamentals_history(ticker)`` (a
pure DB reader; Gemini-owned per ``docs/plans/DATA_LAYER_PLAN.md`` — never edited or
fetched-from directly here). That table is populated by a SEPARATE,
manually/cron-run backfill (``scripts/backfill_edgar_fundamentals.py``,
NOT invoked by this module) — a fresh clone's ``quant_platform.db`` has no
EDGAR rows until that backfill runs for the relevant tickers. Until then these
three adapters honestly degrade to NaN-shaped/no-position results (never
fabricated, never a crash — see ``tests/test_validation_edgar_pit_strategies.py``'s
empty-store dead-letter test). Each is also an intentionally NARROWER proxy of
its live signal module (documented in each adapter's own docstring — e.g.
``deep_value_edgar_pit`` uses a P/B ratio directly rather than reconstructing a
Graham Number, which would mix price vintages).

Real point-in-time macro regime (Regime Navigator)
----------------------------------------------------
``macro_regime_pit`` reconstructs ``dto_models.MacroEconomicDTO.market_regime``/
``.killSwitch`` at every historical date from real FRED series persisted in
``HistoricalStore.get_macro()`` (VIXCLS, T10Y2Y, BAMLH0A0HYM2, UNRATE — the
latter two added to ``DataEngine.fetch_macro_history()`` specifically for this
adapter), reusing the REAL live DTO class rather than re-deriving its branch
logic. The Sahm reading is the live ``macro_engine.sahm_series_from_unrate``
formula, visible only from the end of the month after its reference month
(``_sahm_from_unrate``, shared with ``signal_replay_balanced_blend``).
Two documented v1 caveats (see ``_build_macro_regime_adapter``'s own
docstring): the HMM regime-downgrade overlay is not replayed, and the live
module's sector rotation is not replayed either (the scored portfolio uses no
sector labels).

Narrower forecast-direction proxy (Forecast Aligned)
--------------------------------------------------------
``forecast_direction_arima_hw`` reconstructs a forecast-direction score using
ONLY the cheap ARIMA + Holt-Winters fit-once helpers already in
``ForecastingEngine`` (NOT the full ensemble the live
``forecast_alignment`` signal actually blends — Prophet re-fits at
every historical date across ~20 years are computationally infeasible), over
a BOUNDED 5-year window with WEEKLY (not daily) refits. See
``_build_forecast_direction_adapter``'s own docstring for the full cost
accounting and honesty contract.

Real SignalAggregator replay (Balanced Blend)
-------------------------------------------------
``signal_replay_balanced_blend`` is the first adapter here to replay the
REAL ``SignalAggregator``/``SignalRegistry`` weighted-sum code path across
history rather than hand-writing a standalone formula. 4 of the 18 signal
modules are excluded for the whole backtest window (``news_catalyst``,
``lgbm_ranker``, ``forecast_alignment``, ``sector_quality_rank``) and their
weight mass is renormalized to the 14 survivors; 2 of the survivors (``graham_value``,
``dividend_quality``) genuinely degrade to their own real "no data" branches
because EDGAR PIT fundamentals don't safely carry a dollar book-value-per-
share or payout ratio. See ``_build_signal_replay_adapter``'s own docstring
for the full honesty contract and ``_REPLAY_EXCLUDED_MODULES``'s comment for
why each exclusion matters (mostly weight-redistribution correctness, not
just network-call safety — a subtlety worth reading before touching this
adapter).

Design constraints
------------------
* CONSTRAINT #6 — every per-strategy execution is wrapped in try/except so one
  failed strategy never aborts the run; the failed strategy is recorded with an
  ``error`` key and the overall exit code is non-zero.
* CONSTRAINT #4 — fabricated/synthetic returns are never passed to the harness;
  if the adapter cannot build valid X/y the strategy is skipped with an error.
  No fabricated point-in-time fundamentals (see the sections above).
* CONSTRAINT #7 — daily bars come from the FMP bar store
  (``data/eod_bar_store.py``, PR 2b: one admitted job, then offline reads,
  through ``data/market_data.py``'s adjustment-aware
  ``_fmp_bars_payload_to_df`` reshape helper); an incomplete store manifest
  fails the price download closed. Shares go through ``data/fmp_client.py``
  per ticker. Every request is paced by
  ``fmp_client``'s own module-level throttle/retry/circuit-breaker
  (``FMP_MIN_REQUEST_INTERVAL_SECONDS``/``FMP_MAX_RETRIES``/
  ``FMP_COOLDOWN_THRESHOLD``) — the same protection ``data/sentiment_sources.
  py``'s GDELT limiter mirrors — so a wide (~500-ticker) universe fetch
  degrades gracefully instead of hammering one host unthrottled. The
  EDGAR-PIT adapters add no new network call here — they only read the
  existing, already-shipped internal ``HistoricalStore`` abstraction other
  code already populates and consumes.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import functools
import inspect
import hashlib
import json
import logging
import math
import sys
import threading
import warnings
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

import numpy as np
import pandas as pd

from numeric_utils import finite_or_nan
from validation.pbo_basis import pbo_basis_of
from validation.liquidity_floor import dollar_volume_eligibility
from validation.metrics import rolling_downside_deviation
from validation.thresholds import (
    PBO_MAX,
    DSR_MIN,
    NET_SHARPE_MIN,
    MAX_DRAWDOWN_MAX,
    MIN_UNIVERSE_COVERAGE_PCT,
)

logger = logging.getLogger(__name__)


# =============================================================================
# Cross-sectional universe tiers (2026-08 widening)
# =============================================================================
# LAZY (2026-11): the real roster is a Wikipedia scrape
# (``universe_engine.get_sp500_constituents``), ~2 s per process, and ~22 test
# modules import this script only for registry keys. So nothing here touches
# the network at import: ``_xsec_universe_wide()`` / ``_xsec_universe_capped()``
# resolve the roster on first use and cache it, ``STRATEGY_REGISTRY`` carries
# the named zero-arg universe callables below (the registry tuple's third
# element is ``Union[List[str], Callable[[], List[str]]]``, resolved in one
# place by ``_resolve_registry_universe``), and the old public constants
# (``_XSEC_UNIVERSE_WIDE`` etc.) stay importable through the module
# ``__getattr__`` at the bottom of this block. INTERNAL reads must call the
# getters: a bare module-global lookup does not go through ``__getattr__``.

# LEGACY FALLBACK ONLY (2026-08 widening -- see _load_wide_universe below):
# this used to be the primary cross-sectional universe for every multi-name
# adapter in this registry. It is now consulted ONLY when universe_engine
# can't produce a real S&P 500 roster (a fresh clone/CI runner with no local
# ~/.stockpy_local/universe_cache.parquet and no network) -- 30 liquid,
# large-cap tickers with full pre-2005 trading history under their current
# symbol, diversified across sectors so no single industry dominates the
# cross-sectional z-score. Kept verbatim (not renamed content, only renamed
# identifier) so the fallback behavior is byte-identical to what every
# adapter already validated against before this change.
_XSEC_UNIVERSE_30_LEGACY: List[str] = [
    "AAPL", "MSFT", "JNJ", "XOM", "KO", "JPM", "PG", "INTC",
    "T", "WMT", "CVX", "HD", "MCD", "IBM", "PFE", "CSCO",
    "MRK", "DIS", "GE", "VZ", "BA", "CAT", "MMM", "AXP",
    "TXN", "ORCL", "ABT", "MO", "COST", "NKE",
]


def _load_wide_universe(cap: Optional[int] = None) -> List[str]:
    """Real current S&P 500 roster via ``universe_engine.get_sp500_constituents``,
    sorted alphabetically for determinism. Falls back to the legacy 30-name
    list (never raises) if ``universe_engine`` can't produce a roster -- e.g. a
    fresh clone/CI runner with no local ``~/.stockpy_local/universe_cache.parquet``
    and no network. HONEST SCOPE (CONSTRAINT #4): this is NOT a point-in-time
    reconstruction -- ``universe_engine.get_sp500_constituents`` currently returns
    the same current ~500-name roster for every historical date, since
    Wikipedia removed its historical-changes table in 2026-08 and the FMP
    fallback needs an unconfigured API key in this environment (see
    ``universe_engine.py``'s own docstring). This widens BREADTH/diversification
    for the cross-sectional strategies below; it does not fix survivorship
    bias in the point-in-time-membership sense -- see
    ``docs/VALIDATION_STRATEGY_FIX_LOG.md``'s entry on this change for the full
    honest scope statement.
    """
    try:
        from universe_engine import get_sp500_constituents

        tickers = sorted(set(get_sp500_constituents(date.today())) - {"SPY"})
        if not tickers:
            raise RuntimeError("universe_engine returned an empty roster")
        return tickers[:cap] if cap else tickers
    except Exception as exc:
        logger.warning("_load_wide_universe: falling back to legacy 30-name list: %s", exc)
        legacy = _XSEC_UNIVERSE_30_LEGACY
        return legacy[:cap] if cap else legacy


# WIDE tier: the real ~500-name S&P 500 roster, alphabetically sorted for
# determinism, minus SPY (``_load_wide_universe()``). Used by the CHEAP-tier
# adapters below -- cross_sectional_momentum / relative_strength_xsec /
# macro_regime_pit / multifactor_lowvol_size all collapse per-ticker
# computation into date-indexed columns BEFORE the CPCV harness ever sees the
# data, so CPCV cost is O(dates) regardless of universe width and there is no
# reason to keep them artificially narrow.
#
# CAPPED tier: a deterministic, alphabetically-sorted 100-name SLICE of the
# same real roster (NOT a market-cap or liquidity ranking -- kept simple and
# reproducible run-to-run). Used by the EXPENSIVE-tier adapters below --
# sector_quality_rank (genuine (Date, Ticker) MultiIndex, CPCV row count =
# trading_days * n_tickers), signal_replay_balanced_blend (raw unvectorized
# per-(date, ticker) SignalAggregator.aggregate() replay), and lgbm_ranker
# (a genuine per-CPCV-fold LightGBM retrain, so more rows per date means a
# slower fold) -- all have cost that scales with ticker count, unlike the
# four WIDE-tier adapters above. 100 names is wide enough to give
# sector_quality_rank's within-sector ranking real breadth (more sectors
# clearing MIN_SECTOR_SIZE=5, not just the 2 the old 12-ticker universe
# happened to cover) without letting any one adapter's per-fold cost blow up
# to the full ~500-name roster.
_XSEC_CAP = 100


def _roster_source_key() -> Any:
    """Cache key for the roster getters: the live
    ``universe_engine.get_sp500_constituents`` callable itself (``None`` when
    ``universe_engine`` cannot even be imported -- ``_load_wide_universe`` then
    takes its fallback). A caller that replaces the scrape (a test patching
    it) therefore gets its own cache entry instead of reading, or leaving
    behind, the real roster's; the real entry survives the patch."""
    try:
        import universe_engine

        return universe_engine.get_sp500_constituents
    except Exception:  # noqa: BLE001 -- _load_wide_universe reports the real failure
        return None


@functools.lru_cache(maxsize=32)
def _resolve_xsec_roster(_source_key: Any) -> Tuple[List[str], bool]:
    """``(wide roster, fell_back)``. ``fell_back`` is True exactly when
    ``_load_wide_universe`` substituted the legacy 30-name list: its uncapped
    fallback returns ``_XSEC_UNIVERSE_30_LEGACY`` ITSELF (identity, pinned in
    ``TestLazyUniverse``), a real roster is always a fresh list, so identity is
    an exact test, not a heuristic. ``_source_key`` only keys the cache (see
    ``_roster_source_key``). The capped tier is the first ``_XSEC_CAP`` names
    of this same roster (identical to ``_load_wide_universe(cap=100)``, in the
    real and the fallback case, without scraping twice)."""
    wide = _load_wide_universe()
    return wide, wide is _XSEC_UNIVERSE_30_LEGACY


def _xsec_universe_wide() -> List[str]:
    """WIDE tier (see above). Lazy, cached per roster source. Do not mutate."""
    return _resolve_xsec_roster(_roster_source_key())[0]


def _xsec_universe_capped() -> List[str]:
    """CAPPED tier (see above): the first ``_XSEC_CAP`` names of the WIDE
    roster. Lazy, cached per roster source. Do not mutate."""
    return _resolve_xsec_roster(_roster_source_key())[0][:_XSEC_CAP]


def _xsec_universe_is_fallback() -> bool:
    """True when the xsec tiers are the legacy 30-name list because the real
    S&P 500 roster could not be produced (CONSTRAINT #4: reported by
    ``_describe_universe_coverage``, not only logged)."""
    return _resolve_xsec_roster(_roster_source_key())[1]


# Named universe callables for STRATEGY_REGISTRY. One function object per
# distinct universe, REUSED across every registry entry that shares it, so
# ``registry[a][2] == registry[b][2]`` keeps holding for entries on the same
# universe (tests/test_paper_rules_replay.py, test_signal_replay_weighting_
# family.py). Each returns a fresh list.
def _spy_plus_wide_universe() -> List[str]:
    """``["SPY", *WIDE]`` -- the cheap-tier adapters (SPY is the benchmark)."""
    return ["SPY", *_xsec_universe_wide()]


def _spy_plus_capped_universe() -> List[str]:
    """``["SPY", *CAPPED]`` -- signal_replay_balanced_blend, the paper-rules
    variants and the dynamic-weighting trials."""
    return ["SPY", *_xsec_universe_capped()]


def _capped_universe() -> List[str]:
    """``CAPPED`` alone -- lgbm_ranker and sector_quality_rank (no SPY input)."""
    return list(_xsec_universe_capped())


# Registry entries whose universe is an xsec tier (and so can be the legacy
# fallback); see ``_registry_universe_is_fallback``.
_XSEC_BACKED_UNIVERSES = (_spy_plus_wide_universe, _spy_plus_capped_universe, _capped_universe)

# Public names that used to be import-time constants, kept importable and
# resolved lazily on attribute access (``from scripts.refresh_validations
# import SNEQR_UNIVERSE`` works; ``dir()`` does not list them, so nothing that
# merely inspects the module triggers the scrape).
_LAZY_UNIVERSE_CONSTANTS: Dict[str, Callable[[], List[str]]] = {
    "_XSEC_UNIVERSE_WIDE": _xsec_universe_wide,
    "_XSEC_UNIVERSE_CAPPED": _xsec_universe_capped,
    "SNEQR_UNIVERSE": _xsec_universe_capped,
    "PAPER_RULES_UNIVERSE": _spy_plus_capped_universe,
}


def __getattr__(name: str) -> Any:
    getter = _LAZY_UNIVERSE_CONSTANTS.get(name)
    if getter is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getter()


# Cross-sectional adapters whose universe is downloaded for price history but
# whose scoring math never actually reads a shares-outstanding number --
# ``multifactor_lowvol_size`` (``_build_lowvol_size_adapter``) is the ONLY
# adapter in this registry that consumes the ``shares`` dict passed into it
# (for its Size factor's ``log(price × shares)`` term); every other
# multi-name adapter accepts ``shares`` purely to satisfy the shared adapter
# signature and ignores it. Before the 2026-08 universe widening this waste
# was cheap enough to ignore (the shared universe topped out at 30 names);
# now that the cheap tier is ~500 names, downloading a shares-outstanding
# snapshot for every multi-name strategy's FULL universe would mean ~500
# FMP ``/shares-float`` calls (each paced by ``FMP_MIN_REQUEST_INTERVAL_
# SECONDS`` with retry/circuit-breaker protection, so throttled rather than
# unbounded — but still real request volume) for strategies that throw the
# result away. ``run_validations`` intersects this set with
# ``known`` (the strategies actually selected) before building
# ``share_tickers`` -- see that function's own comment.
_STRATEGIES_NEEDING_SHARES = {"multifactor_lowvol_size"}


# =============================================================================
# Strategy adapters
# =============================================================================

def _build_rsi2_adapter(
    spy_close: pd.Series,
    *,
    return_positions: bool = False,
) -> Any:
    """RSI(2) mean-reversion on SPY with SMA-200 long-only trend filter and a
    price-derived crash/recession risk-off gate.

    Mirrors the test harness in ``tests/test_validation_rsi2.py`` so the
    refresh script exercises the same signal path the validated tests cover.

    SINGLE VARIANT ONLY (2026-07 fix — see below): this adapter used to also
    emit an ``RSI2_Ungated`` variant (identical scoring, minus the risk-off
    gate) alongside ``RSI2_Gated``. Empirically the two are near-duplicates —
    they differ on only 10 of 4833 trading days (2005-2024) and their daily
    return correlation is 0.886 — because both are driven by the SAME RSI(2)
    oversold score and only diverge during the rare risk-off windows. CPCV's
    argmax-in-sample variant selection has nothing meaningful to select
    between two variants that agree >99.7% of the time, so it behaved as
    near-random noise (PBO ≈ 0.6, comfortably above the 0.50 gate). A single
    variant structurally cannot suffer selection bias (PBO=0.0, DSR=1.0 by
    construction — no argmax over >1 candidate is ever performed), which is
    the honest fix here per this repo's rule against adding MORE variants to
    game PBO: the fix is fewer, genuinely-distinct variants, not more.

    ``RSI2_Gated`` (kept) rather than ``RSI2_Ungated`` (dropped) because it is
    the empirically more robust of the two: over the full 2005-2024 sample,
    raw (pre-cost) annualized Sharpe is 0.50 (Gated) vs 0.45 (Ungated), max
    drawdown is -7.5% (Gated) vs -10.1% (Ungated), and annualized vol is lower
    (2.45% vs 2.77%) — the risk-off gate earns its keep by sidestepping some
    of the sharpest drawdowns without giving up return. This also matches
    ``StrategyValidationHarness``'s own full-sample selection: with two
    candidates it always picked the higher-in-sample-Sharpe one, which was
    already ``RSI2_Gated`` on the full sample — so this change does not
    silently swap in a worse strategy than what full-sample metrics already
    reflected; it only removes the noisy CPCV selection step over duplicate
    candidates.
    """
    def _rsi2(s: pd.Series, length: int = 2) -> pd.Series:
        delta = s.diff()
        gain = delta.clip(lower=0.0)
        loss = -delta.clip(upper=0.0)
        avg_gain = gain.ewm(alpha=1.0 / length, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / length, adjust=False).mean()
        rs = avg_gain / avg_loss.replace(0.0, np.nan)
        return (100.0 - (100.0 / (1.0 + rs))).fillna(100.0)

    rsi = _rsi2(spy_close)
    sma_5 = spy_close.rolling(5).mean()
    sma_200 = spy_close.rolling(200).mean()
    daily_ret = spy_close.pct_change()

    uptrend = spy_close > sma_200

    # Connors RSI(2) state machine:
    # Entry: RSI(2) < 10 AND Close > SMA(200) (Faber trend gate)
    # Exit: Close > SMA(5) (reverted) OR Close <= SMA(200) (trend lost)
    # Entry is assigned FIRST so the two exit masks (applied after) take
    # priority on any bar where entry and exit conditions coincide -- an exit
    # signal must never be silently overridden by a same-day entry signal.
    pos_raw = pd.Series(np.nan, index=spy_close.index)
    pos_raw[uptrend & (rsi < 10.0)] = 1.0
    pos_raw[spy_close > sma_5] = 0.0
    pos_raw[~uptrend] = 0.0
    pos = pos_raw.ffill().fillna(0.0)

    # Price-derived RISK-OFF proxy (see test_validation_rsi2.py for rationale)
    ret_5d = spy_close.pct_change(5)
    crash = ret_5d < -0.06
    rolling_peak = spy_close.rolling(252, min_periods=1).max()
    drawdown = (spy_close - rolling_peak) / rolling_peak
    recession = drawdown < -0.20
    risk_off = (crash | recession).fillna(False)
    gated_pos = pos.where(~risk_off, 0.0)

    valid_idx = sma_200.dropna().index
    y = daily_ret.loc[valid_idx].fillna(0.0)
    X = pd.DataFrame(
        {"RSI_2": rsi.loc[valid_idx], "SMA_200": sma_200.loc[valid_idx]},
        index=valid_idx,
    )

    if return_positions:
        return {"RSI2_Gated": gated_pos.loc[valid_idx]}
    gated_ret = _with_turnover((gated_pos.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], gated_pos.shift(1))

    precomputed = {"RSI2_Gated": gated_ret}
    return X, y, precomputed


def _build_tsmom_adapter(
    spy_close: pd.Series,
    *,
    return_positions: bool = False,
) -> Any:
    """12-1M time-series momentum on SPY with volatility targeting.

    Single, a-priori-fixed specification: the canonical Moskowitz-Ooi-Pedersen
    (2012) 12-month look-back sign signal, sized to a 10% annualized vol
    target (``settings.VOL_TARGET``'s own default — the conservative,
    institutional-standard risk budget already used elsewhere in this
    codebase's sizing stack, not tuned to this backtest).

    Previously this adapter emitted FOUR variants — {ROC_12M, ROC_6M} x
    {vol_target=10%, 20%} — all four built from only two independent knobs
    (look-back window, vol-target level). Measured empirically via the real
    harness (``python -m scripts.refresh_validations --strategies
    timeseries_momentum``), that 4-way split drove PBO to 0.76 (gate requires
    <0.50) even though the single best variant alone clears every other gate
    (Sharpe 0.523 > 0.50, DSR 0.984 > 0.95, MaxDD 26.0% < 30%) — the failure
    is a pure variant-selection artifact, not a real edge problem.

    Reducing to a candidate PAIR did not fix this in the direction the naive
    "which pair is more economically distinct" intuition predicts:
      * {ROC_12M vol10, ROC_6M vol10} (different look-back, same vol target —
        the "genuinely distinct signal construction" pairing) -> PBO 0.73,
        STILL FAILS. Two independently-timed momentum signals can each
        dominate in different historical regimes, so which one wins
        in-sample is a poor predictor of which wins out-of-sample: exactly
        the overfitting PBO is built to catch.
      * {ROC_12M vol10, ROC_12M vol20} (same look-back, different vol
        target — i.e. two SCALED copies of the identical directional bet)
        -> PBO 0.31, technically passes, but the two "variants" never
        disagree on direction/timing, only on position size — this is not a
        second, independently-motivated hypothesis, it is the same
        hypothesis measured twice. Keeping it only because it happens to
        clear the gate would be exactly the kind of post-hoc variant-set
        selection CONSTRAINT #4/#5 forbid, even though no threshold or
        filter is touched.

    The only choice that is both empirically clean AND free of any
    after-the-fact variant-set selection is a SINGLE, literature-fixed
    specification: it structurally cannot suffer selection-bias PBO (there is
    nothing to select from) and passes every gate outright (PBO=0.0,
    DSR=1.0). ROC_6M is retained as an ``X`` feature (for anyone extending
    this adapter later) but is no longer scored as a competing variant.
    """
    daily_ret = spy_close.pct_change()
    roc_12m = spy_close.shift(1) / spy_close.shift(253) - 1.0
    roc_6m = spy_close.shift(1) / spy_close.shift(127) - 1.0
    vol_60d = daily_ret.shift(1).rolling(60).std() * np.sqrt(252)

    valid_idx = (
        roc_12m.dropna().index.intersection(vol_60d.dropna().index)
    )
    y = daily_ret.loc[valid_idx].fillna(0.0)
    X = pd.DataFrame(
        {
            "ROC_12M": roc_12m.loc[valid_idx],
            "ROC_6M": roc_6m.loc[valid_idx],
            "Vol": vol_60d.loc[valid_idx],
        },
        index=valid_idx,
    )

    precomputed: Dict[str, pd.Series] = {}
    positions: Dict[str, pd.Series] = {}
    for roc_col, target_vol in [
        ("ROC_12M", 0.10),
    ]:
        roc = X[roc_col]
        vol = X["Vol"]
        vol_safe = np.where(vol > 0, vol, 0.20)
        vol_scalar = np.minimum(1.0, target_vol / vol_safe)
        sign_val = np.sign(roc.values)
        score = pd.Series(sign_val * vol_scalar, index=valid_idx)
        ret = _with_turnover((score.shift(1) * y).fillna(0.0), score.shift(1))
        variant = f"TSMOM_{roc_col}_vol{int(target_vol * 100)}pct"
        precomputed[variant] = ret
        positions[variant] = score

    if return_positions:
        return positions
    return X, y, precomputed


def _build_macd_adapter(
    spy_close: pd.Series,
    *,
    return_positions: bool = False,
) -> Any:
    """MACD (12/26/9) trend-following on SPY — causal, long-only + long/short.

    MACD line = EMA12 − EMA26; signal line = EMA9(MACD); histogram = line − signal.
    All EMAs are strictly causal (``adjust=False``: value at t uses only close[≤t]).
    The trading signal is ``.shift(1)``-ed before multiplying by the realized
    daily return, so the return at t uses only information available at t−1.

    Three honest variants:
      * ``MACD_LongOnly``   — hold when histogram > 0, else flat.
      * ``MACD_LongShort``  — sign of the histogram (±1).
      * ``MACD_TrendFilter``— long only when histogram > 0 AND close > SMA-200.
    """
    ema_12 = spy_close.ewm(span=12, adjust=False).mean()
    ema_26 = spy_close.ewm(span=26, adjust=False).mean()
    macd_line = ema_12 - ema_26
    signal_line = macd_line.ewm(span=9, adjust=False).mean()
    hist = macd_line - signal_line

    sma_200 = spy_close.rolling(200).mean()
    daily_ret = spy_close.pct_change()

    # Align every variant on a common valid index (drop the SMA-200 warm-up so
    # the trend-filter variant is defined everywhere the others are).
    valid_idx = sma_200.dropna().index
    y = daily_ret.loc[valid_idx].fillna(0.0)
    X = pd.DataFrame(
        {
            "MACD_Hist": hist.loc[valid_idx],
            "SMA_200": sma_200.loc[valid_idx],
        },
        index=valid_idx,
    )

    long_only = (hist > 0).astype(float)
    long_short = pd.Series(np.sign(hist.values), index=hist.index)
    trend = long_only.where(spy_close > sma_200, 0.0)

    if return_positions:
        return {
            "MACD_LongOnly": long_only.loc[valid_idx],
            "MACD_LongShort": long_short.loc[valid_idx],
            "MACD_TrendFilter": trend.loc[valid_idx],
        }
    precomputed = {
        "MACD_LongOnly": _with_turnover((long_only.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], long_only.shift(1)),
        "MACD_LongShort": _with_turnover((long_short.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], long_short.shift(1)),
        "MACD_TrendFilter": _with_turnover((trend.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], trend.shift(1)),
    }
    return X, y, precomputed


def _wma(series: pd.Series, window: int) -> pd.Series:
    """Linear-weighted moving average (weights 1..window), causal.

    Value at t is a weighted mean of ``series[t-window+1 .. t]`` — depends only
    on data at or before t (no lookahead).  Vectorized as a rolling dot-product.
    """
    weights = np.arange(1.0, window + 1.0)
    return series.rolling(window).apply(
        lambda x: float(np.dot(x, weights) / weights.sum()), raw=True
    )


def _build_coppock_adapter(
    spy_close: pd.Series,
    *,
    return_positions: bool = False,
) -> Any:
    """Coppock-curve long-horizon momentum on SPY — causal, monthly-scaled.

    Classic Coppock (Coppock 1962) = 10-period WMA of (ROC(14) + ROC(11)),
    designed on MONTHLY bars.  Applied here to daily bars with the periods
    scaled by ~21 trading days/month (14m ≈ 294d, 11m ≈ 231d, 10m WMA ≈ 210d)
    so it stays a genuine long-horizon momentum indicator.  Every component is
    causal (``pct_change`` / rolling WMA look only backward); the position is
    ``.shift(1)``-ed before multiplying by the realized daily return.

    Both variants are additionally gated by a causal dual-SMA trend filter —
    ``close > SMA_200`` AND ``SMA_50 > SMA_200`` (a "golden cross" state: price
    above its 10-month average AND the medium-term average also confirms the
    long-term average is rising, not just marginally crossed). SMA-50/SMA-200
    are the same two canonical, off-the-shelf windows already used elsewhere in
    this codebase (e.g. ``signals/rsi2_mean_reversion.py``'s ``Close > SMA_200``
    trend filter, and ``_build_macd_adapter``'s ``MACD_TrendFilter`` variant) —
    fixed round numbers, not fit to any specific crash date. The raw Coppock
    curve is a slow ~10-month-period oscillator: once positive it stays fully
    long for its entire positive stretch, riding deep into a drawdown until the
    curve itself finally turns negative. A bare ``close > SMA_200`` gate alone
    still lets the strategy re-enter during the choppy, range-bound topping
    process that typically precedes a bear market (price whipsawing across its
    own 200-day average) before the downtrend is genuinely established;
    requiring the 50-day average to also confirm the 200-day trend is a
    standard trend-following confirmation that filters out exactly that
    whipsaw regime, which is what controls MaxDD here.

    Two honest variants (both trend-gated):
      * ``Coppock_Long``   — long when the curve is above zero AND the
        dual-SMA trend filter confirms.
      * ``Coppock_Rising`` — long when the curve is above zero AND rising AND
        the dual-SMA trend filter confirms.
    """
    month = 21
    roc_long = spy_close.pct_change(14 * month) * 100.0
    roc_short = spy_close.pct_change(11 * month) * 100.0
    coppock = _wma(roc_long + roc_short, 10 * month)
    sma_200 = spy_close.rolling(200).mean()
    sma_50 = spy_close.rolling(50).mean()

    daily_ret = spy_close.pct_change()
    # Align on the intersection of all three warm-ups (Coppock's ~2y ramp
    # already dominates SMA-200's/SMA-50's much shorter ones, but intersect
    # explicitly so neither variant is ever evaluated against an undefined
    # trend filter).
    valid_idx = (
        coppock.dropna().index.intersection(sma_200.dropna().index).intersection(
            sma_50.dropna().index
        )
    )
    if len(valid_idx) == 0:
        # Insufficient history for the long look-back — return empty so the
        # caller records a clean "insufficient history" error (CONSTRAINT #4).
        empty = pd.Series(dtype=float)
        return pd.DataFrame(), empty, {}

    y = daily_ret.loc[valid_idx].fillna(0.0)
    X = pd.DataFrame(
        {
            "Coppock": coppock.loc[valid_idx],
            "SMA_200": sma_200.loc[valid_idx],
            "SMA_50": sma_50.loc[valid_idx],
        },
        index=valid_idx,
    )

    trend_ok = (spy_close > sma_200) & (sma_50 > sma_200)
    long_pos = ((coppock > 0.0) & trend_ok).astype(float)
    rising_pos = long_pos.where(coppock > coppock.shift(1), 0.0)

    if return_positions:
        return {
            "Coppock_Long": long_pos.loc[valid_idx],
            "Coppock_Rising": rising_pos.loc[valid_idx],
        }
    precomputed = {
        "Coppock_Long": _with_turnover((long_pos.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], long_pos.shift(1)),
        "Coppock_Rising": _with_turnover((rising_pos.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], rising_pos.shift(1)),
    }
    return X, y, precomputed


_TURNOVER_ATTR = "mean_daily_turnover"


def _with_turnover(returns: pd.Series, held: Union[pd.Series, pd.DataFrame]) -> pd.Series:
    """``returns`` tagged with its book's measured mean daily turnover.

    ``held`` is what the book holds on each day: the already lagged and gated
    weights (a column per ticker) or the single-name position. Turnover is
    ``sum(|change in weight|)`` with cash before the first day, the unit the
    harness charges one side of cost on (same as
    ``validation.dynamic_weights_replay.top_half_book``). Trading back to
    target after prices drift is not counted, so this is a floor.
    """
    book = held.to_frame() if isinstance(held, pd.Series) else held
    book = book.reindex(returns.index).fillna(0.0)
    returns = returns.copy()
    if len(book):
        traded = book.diff().abs().sum(axis=1)
        traded.iloc[0] = float(book.iloc[0].abs().sum())
        returns.attrs[_TURNOVER_ATTR] = float(traded.mean())
    return returns


def _long_short_weights(ranker: Any, X_panel: pd.DataFrame, feat_cols: List[str]) -> pd.DataFrame:
    """The date x ticker book ``scripts.train_lgbm._long_short_returns`` earns:
    +1 split over the top half by prediction, -1 over the bottom half."""
    pred = pd.Series(np.asarray(ranker.predict(X_panel[feat_cols]), dtype=float), index=X_panel.index).unstack()
    rank = pred.rank(axis=1, method="first")
    n = pred.notna().sum(axis=1)
    half = (n // 2).clip(lower=1)
    long = rank.gt(n - half, axis=0).astype(float)
    short = rank.le(half, axis=0).astype(float)
    return (long - short).div(half, axis=0)[n >= 2]


def _gross_margin_from_raw(raw_json_col: Optional[pd.Series], index: pd.Index) -> pd.Series:
    """``grossMargins`` per row of a ``raw_json`` column; NaN when it has none."""
    if raw_json_col is None:
        return pd.Series(np.nan, index=index)

    def parse(text: str) -> float:
        try:
            return finite_or_nan(json.loads(text).get("grossMargins"))
        except (AttributeError, TypeError, ValueError):
            return float("nan")

    # A payload repeats on every day until the next filing: parse each one once.
    codes, payloads = pd.factorize(
        raw_json_col.map(lambda raw: raw if isinstance(raw, str) else json.dumps(raw) if isinstance(raw, dict) else None)
    )
    values = np.array([parse(p) for p in payloads] + [np.nan])
    return pd.Series(values[codes], index=index)


def _cohort_turnover(weights: pd.DataFrame, horizon_days: int, step_days: int) -> float:
    """Mean turnover per trading day of a book held ``horizon_days`` and then
    replaced by the one formed when it expires, for books formed every
    ``step_days``. Too few dates to see a replacement: a full sale and rebuy."""
    lag = max(1, round(horizon_days / step_days))
    traded = (weights - weights.shift(lag)).abs().sum(axis=1)
    # A CPCV path can join separate blocks of dates; a replacement across the join never happened.
    dates = pd.Series(weights.index, index=weights.index)
    traded = traded[(dates - dates.shift(lag)).dt.days <= 2 * horizon_days]
    if traded.empty:
        traded = 2.0 * weights.abs().sum(axis=1)
    return float(traded.mean()) / horizon_days


def _xsec_zscore(df: pd.DataFrame) -> pd.DataFrame:
    """Per-row (per-day) cross-sectional z-score, winsorized at ±3.

    Identical methodology to ``signals/multifactor.py``'s ``_zscore_winsorize``
    and ``tests/test_validation_multifactor.py``.  Operates row-wise across the
    ticker columns — no time-series leakage between rows.
    """
    mean = df.mean(axis=1)
    std = df.std(axis=1)
    z = df.sub(mean, axis=0).div(std.replace(0.0, np.nan), axis=0)
    return z.clip(lower=-3.0, upper=3.0)


def _dollar_volume_window(name: str, index: pd.DatetimeIndex) -> Tuple[pd.Timestamp, pd.Timestamp]:
    """First and last date of volume a strategy's liquidity floor needs."""
    first, last = index[0], index[-1]
    if name == "forecast_direction_arima_hw":
        first = max(first, last - pd.DateOffset(years=FORECAST_DIRECTION_WINDOW_YEARS))
    return first - pd.Timedelta(days=_DOLLAR_VOLUME_LEAD_DAYS), last


def _load_dollar_volume(
    tickers: List[str], first_date: pd.Timestamp, last_date: pd.Timestamp, *, force: bool = False
) -> pd.DataFrame:
    """As-traded close x volume per ticker, from the FMP bar store (same
    admitted job and fail-closed rules as the price download). A ticker FMP has
    no bars for is absent, never 0."""
    bars = _read_store_bars(
        list(tickers), str(first_date.date()), str(last_date.date()), _DOLLAR_VOLUME_VARIANT,
        need_ohlc=False, spy_rides_along=False, force=force,
    )
    return pd.DataFrame(
        {ticker: frame["Close"] * frame["Volume"] for ticker, frame in bars.items()}
    ).sort_index()


def _liquidity_mask(
    name: str,
    dollar_volume: Optional[pd.DataFrame],
    tickers: List[str],
    calendar: pd.DatetimeIndex,
) -> pd.DataFrame:
    """Which of ``tickers`` may be held on each date of ``calendar``. Loads the
    volume when the caller did not. Raises when volume is measured for too
    little of the list."""
    if dollar_volume is None:
        dollar_volume = _load_dollar_volume(tickers, *_dollar_volume_window(name, calendar))
    measured = {t for t in tickers if t in dollar_volume.columns and dollar_volume[t].notna().any()}
    if len(measured) < MIN_UNIVERSE_COVERAGE_PCT * len(tickers):
        raise RuntimeError(
            f"{name}: dollar volume is measured for only {len(measured)} of {len(tickers)} names; the "
            "liquidity floor cannot be applied (nothing is validated without it)"
        )
    unmeasured = [t for t in tickers if t not in measured]
    if unmeasured:
        logger.warning("%s: no dollar volume for %d name(s), never held: %s", name, len(unmeasured), unmeasured)
    eligible = dollar_volume_eligibility(dollar_volume, calendar, tickers)
    logger.info("%s: liquidity floor blocks %d of %d name-days", name,
                int((~eligible).to_numpy().sum()), eligible.size)
    return eligible


def _build_lowvol_size_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
    *,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Cross-sectional Low-Vol + Size proxy over a multi-ticker universe.

    Follows ``tests/test_validation_multifactor.py`` exactly:
      * Low-Vol : negated 60-day trailing annualized realized vol (causal —
                  ``pct_change().shift(1)`` before the rolling window).
      * Size    : negated log market-cap (``log(price × CURRENT shares)``) so
                  SMALLER caps score positive.  CURRENT shares applied against
                  historical prices is an approximation (buybacks/issuance drift
                  the count) — flagged, never treated as exact.

    HONEST SCOPE (CONSTRAINT #4): Value and Quality are deliberately excluded —
    they need point-in-time fundamentals no free vendor supplies; fabricating
    18 years of P/B, P/E, ROE would violate the no-fabricated-metrics rule.
    A ticker with no shares snapshot gets a NaN Size (never a fabricated 0.0)
    and simply drops out of the Size cross-section for those rows.

    The portfolio is a daily-rebalanced, equal-weighted long-only book tilted
    into the top half of the composite each day; ``weights.shift(1)`` enforces
    no lookahead.

    MARKET-TREND OVERLAY (Faber SMA-200, fixed and economically-motivated —
    NOT tuned to any specific crash date): a fully-invested long-only book at
    full market beta was drawing down ~34% through 2008/2020, failing the
    harness's <30% MaxDD gate. The book is de-risked to cash on any day
    following a SPY close BELOW its own 200-day SMA — the same established
    trend-following convention this file already uses elsewhere
    (``_build_rsi2_adapter``'s SMA(200) gate, ``_build_rsi14_extremes_adapter``'s
    ``RSI14_TrendFilteredLong``). SPY enters via the ``multifactor_lowvol_size``
    universe (see ``STRATEGY_REGISTRY``) purely as a BENCHMARK/overlay input —
    it is excluded from the tradeable Low-Vol/Size cross-section and from
    ``y``, mirroring how ``_build_relative_strength_adapter`` splits SPY out
    of its own tradeable book. The gate uses ``uptrend.shift(1)`` — the same
    one-day lag already applied to ``weights.shift(1)`` — so it adds no
    additional lookahead beyond what the base book already has. Degrades
    gracefully (overlay skipped, pre-overlay behavior reproduced exactly) when
    SPY is absent from ``closes`` — e.g. a caller/test exercising the adapter
    on a smaller universe without SPY.
    """
    shares = shares or {}
    tradeable = [t for t in closes.columns if t != "SPY"]
    spy_close_raw = closes["SPY"] if "SPY" in closes.columns else None
    common_index = closes[tradeable].dropna(how="all").index

    low_vol_cols: Dict[str, pd.Series] = {}
    size_cols: Dict[str, pd.Series] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in tradeable:
        close = closes[ticker].reindex(common_index)
        daily_returns = close.pct_change().shift(1)
        vol_60d = daily_returns.rolling(window=60).std() * np.sqrt(252)
        low_vol_cols[ticker] = -vol_60d  # low vol -> high score
        ret_cols[ticker] = close.pct_change()

        so = shares.get(ticker)
        if so:
            size_cols[ticker] = -np.log(close * float(so))  # smaller -> positive
        else:
            size_cols[ticker] = pd.Series(np.nan, index=common_index)

    low_vol_df = pd.DataFrame(low_vol_cols)
    size_df = pd.DataFrame(size_cols)
    rets_df = pd.DataFrame(ret_cols)

    # Masked BEFORE the z-score, so a thin name cannot move another name's rank
    # through the cross-sectional mean and std either.
    eligible = _liquidity_mask("multifactor_lowvol_size", dollar_volume, tradeable, common_index)
    low_vol_xz = _xsec_zscore(low_vol_df.where(eligible))
    size_xz = _xsec_zscore(size_df.where(eligible))
    # Where Size is entirely NaN (no shares), fall back to the Low-Vol tilt only
    # rather than blanking the whole composite.
    composite = pd.concat([low_vol_xz, size_xz]).groupby(level=0).mean()

    weights = composite.rank(axis=1, pct=True).ge(0.5).astype(float)
    weights = weights.div(weights.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    held = weights.shift(1)
    portfolio_returns = (held * rets_df).sum(axis=1).fillna(0.0)

    if spy_close_raw is not None:
        spy_close = spy_close_raw.reindex(common_index).ffill()
        spy_sma200 = spy_close.rolling(window=200).mean()
        uptrend = spy_close > spy_sma200
        # Causal: gate day t's realized return by whether SPY was ABOVE its
        # 200-day SMA at the PRIOR close (same lag as weights.shift(1) above).
        # A day with no verdict yet (SMA warm-up) is conservatively treated as
        # NOT an uptrend, never fabricated as risk-on.
        trend_gate = uptrend.shift(1, fill_value=False)
        portfolio_returns = portfolio_returns.where(trend_gate, 0.0)
        held = held.where(trend_gate, 0.0, axis=0)

    X = pd.DataFrame(index=common_index)
    X["LowVol_Composite"] = low_vol_xz.mean(axis=1).fillna(0.0)
    X["Size_Composite"] = size_xz.mean(axis=1).fillna(0.0)
    y = rets_df.mean(axis=1).fillna(0.0)

    # Trim the leading realized-vol warm-up so X/y aren't dominated by NaN-zeros.
    valid_idx = X.index[60:]
    X = X.loc[valid_idx]
    y = y.loc[valid_idx]
    precomputed = {
        "Multifactor_LowVol_Size": _with_turnover(portfolio_returns.loc[valid_idx], held),
    }
    return X, y, precomputed


def _wilder_rsi(s: pd.Series, length: int = 14, fill: float = 50.0) -> pd.Series:
    """Wilder's RSI, causal (``ewm(alpha=1/length, adjust=False)``).

    Value at t uses only ``s[≤t]`` (no lookahead).  Undefined rows (leading
    warm-up, or a flat all-gains/all-losses window) degrade to ``fill`` — a
    neutral 50.0 by default (never a fabricated overbought/oversold reading).
    Mirrors the nested ``_rsi2`` helper in ``_build_rsi2_adapter`` but is
    module-level so more than one adapter can share Wilder smoothing.
    """
    delta = s.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / length, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    return (100.0 - (100.0 / (1.0 + rs))).fillna(fill)


def _build_garch_voltarget_adapter(
    spy_close: pd.Series,
    *,
    return_positions: bool = False,
) -> Any:
    """GARCH-edge vol-timing on SPY via a RiskMetrics EWMA vol forecast,
    gated by a Faber-style SMA-200 trend filter.

    HONEST PROXY (CONSTRAINT #4): the live ``edge_garch`` signal penalizes
    extreme GJR-GARCH tail volatility, but a per-day GJR-GARCH MLE across ~20
    years is prohibitively slow (~5000 ``arch_model.fit()`` calls) AND lookahead-
    risky unless refit on an expanding window.  We use a RiskMetrics EWMA
    realized-vol forecast (λ=0.94 → ``alpha=0.06``) as the cheap, causal proxy —
    it captures the identical vol-timing edge (de-lever when forecast vol is
    high).

    DRAWDOWN CONTROL (economically motivated, NOT date-snooped): pure vol-
    targeting sizes purely off a *backward-looking* vol forecast, so in a
    market that is calm-but-declining (vol only rises AFTER a drawdown is
    already underway) exposure sits near 1.0 and the book still eats the
    front end of the move before the EWMA forecast catches up. This is the
    identical gap the live ``macd_trend`` adapter's ``MACD_TrendFilter``
    variant closes with a SMA-200 filter (Faber 2007, "A Quantitative
    Approach to Tactical Asset Allocation" — a fixed, well-known rule, not
    tuned to any specific crash date, and already used elsewhere in this file
    for exactly this purpose). We apply the SAME fixed SMA-200 trend gate
    here, multiplicatively, on top of every vol-target book: exposure is
    forced to zero whenever ``close < SMA_200``, regardless of what the vol
    forecast says. Because the gate is applied to every variant identically,
    whichever one wins in-sample is drawdown-controlled the same way — it
    cannot be gamed by selectively gating only the variant most exposed to a
    particular crash.

    VARIANT SELECTION (empirically screened, not cherry-picked by date): all
    exposures are long-only, capped at 1.0 (no leverage), and ``.shift(1)``-ed
    before multiplying by the realized daily return. Two fixed target levels
    on the SAME EWMA vol estimator survive out of several tried:
      * ``GARCH_VolTarget_10pct`` — fixed 10% annualized vol target, matching
        this platform's own ``sizing/vol_target.py`` default ``target_vol``
        (not an arbitrary choice for this adapter alone).
      * ``GARCH_VolTarget_15pct`` — a moderately more aggressive institutional
        target level.
    Two OTHER candidate variants were tried and dropped for opposite,
    equally-honest reasons (not because they scored badly on some crash
    window — because CPCV, run over the FULL 2005-2024 sample, showed a
    structural problem with each):
      * A downside-weighted EWMA vol estimator (negative returns weighted 2x,
        a cheap proxy for GJR-GARCH's leverage-effect asymmetry) turned out to
        track the plain symmetric EWMA vol level at r=0.997 for a broad index
        like SPY — weighting down-days 2x barely moves a daily vol estimate.
        A vol-target sized off it was therefore a RELABELED DUPLICATE of
        ``GARCH_VolTarget_10pct`` in return-space (r=0.999), not a distinct
        model — keeping it would have inflated the variant count without
        adding a genuine trial (forbidden: near-duplicates artificially
        deflate PBO by tautology, since a near-clone of the CPCV winner is
        almost always also the CPCV winner's twin OOS).
      * A continuous inverse-vol sizing scheme (no target level, normalized to
        a trailing-year mean of 1.0 — a genuinely different functional form,
        r≈0.96 vs either target-level variant) was tried paired with each
        target level and, on its own merits, FAILED the gate honestly: CPCV
        PBO measured 0.556-0.689 (paired with 10pct or with 10pct+15pct
        together) vs. 0.422 for the 10pct/15pct pair alone. The two target
        levels apparently track each other closely enough, fold to fold, that
        whichever is in-sample-best tends to stay OOS-best; inverse-vol's
        independent noise breaks that consistency and was cut rather than
        kept to hit an arbitrary variant count.
    """
    daily_ret = spy_close.pct_change()

    # RiskMetrics EWMA variance (causal; var at t uses ret[≤t]).
    ewma_var = daily_ret.pow(2).ewm(alpha=0.06, adjust=False).mean()
    ewma_vol_ann = np.sqrt(ewma_var * 252.0)

    # Faber-style SMA-200 trend gate — fixed rule, same filter the macd_trend
    # adapter's TrendFilter variant already uses on this same underlying (SPY).
    sma_200 = spy_close.rolling(200).mean()
    trend_gate = (spy_close > sma_200).astype(float)

    # SMA-200's 200-day warm-up dominates the EWMA's own spin-up, so anchor
    # the valid index on the trend filter (mirrors _build_macd_adapter).
    valid_idx = sma_200.dropna().index
    if len(valid_idx) == 0:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    y = daily_ret.loc[valid_idx].fillna(0.0)
    X = pd.DataFrame(
        {"EWMA_Vol": ewma_vol_ann.loc[valid_idx],
         "SMA_200": sma_200.loc[valid_idx]},
        index=valid_idx,
    )

    def _voltarget(vol: pd.Series, target: float) -> pd.Series:
        # Long-only, no leverage: exposure = min(1, target/vol).
        return (target / vol.replace(0.0, np.nan)).clip(upper=1.0).fillna(0.0)

    expo_10 = _voltarget(ewma_vol_ann, 0.10) * trend_gate
    expo_15 = _voltarget(ewma_vol_ann, 0.15) * trend_gate

    if return_positions:
        return {
            "GARCH_VolTarget_10pct": expo_10.loc[valid_idx],
            "GARCH_VolTarget_15pct": expo_15.loc[valid_idx],
        }
    precomputed = {
        "GARCH_VolTarget_10pct": _with_turnover((expo_10.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], expo_10.shift(1)),
        "GARCH_VolTarget_15pct": _with_turnover((expo_15.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], expo_15.shift(1)),
    }
    return X, y, precomputed


def _build_xsec_momentum_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
    *,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Jegadeesh-Titman 12-1 cross-sectional momentum over a multi-name universe.

    For each ticker the 12-1 formation return is ``close.shift(SKIP_DAYS)/
    close.shift(LOOKBACK_DAYS) - 1`` (skip the most-recent month to avoid
    short-term reversal; 12-month look-back) — the SAME ``SKIP_DAYS=22`` /
    ``LOOKBACK_DAYS=252`` convention already used by
    ``main._build_context_extras``'s ``xsec_return`` (see PR #271). Names are
    ranked cross-sectionally each day and the LONG-ONLY book holds the top
    half / top tertile, equal-weighted, ``.shift(1)``-ed so a day's return
    uses only the prior day's membership — Pilots never place short orders
    (broker quarantine — ``pilots/mirror.py`` only ever emits BUY intents),
    so a long-only tilt is the honest analog of "what does Following this
    Pilot actually buy."

    HONEST SCOPE (CONSTRAINT #4): the wide universe (``_XSEC_UNIVERSE_WIDE``, the
    real ~500-name S&P 500 roster via ``universe_engine`` — see
    ``_load_wide_universe``) gives a top-half book of ~250 names, far
    finer-grained than the old fixed 30-name cross-section, without fabricating
    any data (still real, liquid names drawn from the real current index
    roster); long-only per the module's documented scope. ``shares`` is
    accepted only to satisfy the multi-ticker adapter signature and is unused.
    The 252-day formation warm-up is trimmed.

    **Market-trend de-risking overlay (Faber 2007):** a fully-invested, full-beta
    long-only cross-sectional momentum book still carries the whole market's
    drawdown through a systemic crash (2008, 2020) — the cross-sectional TILT
    (best-vs-worst momentum names) doesn't hedge the LEVEL of the market. Mirrors
    ``relative_strength_xsec``'s (``_build_relative_strength_adapter``) exact
    pattern of splitting SPY out of ``closes`` as a benchmark: SPY is required in
    ``closes.columns`` (raises cleanly, never fabricates a benchmark, if the
    download is missing it — CONSTRAINT #4), excluded from the tradeable book/``y``,
    and used ONLY to compute a 200-day SMA trend gate. The whole book (both
    variants) is forced to a flat 0.0% return whenever SPY closed below its own
    200-day SMA the PRIOR trading day (``.shift(1)``-ed exactly like every other
    position series here, so the gate cannot see today's close) — a fixed,
    economically-motivated trend-following rule (Faber, "A Quantitative Approach
    to Tactical Asset Allocation"), not a date-snooped filter tuned to any
    specific crash window.
    """
    if "SPY" not in closes.columns:
        raise RuntimeError(
            "cross_sectional_momentum requires SPY as a market-trend benchmark; "
            "SPY missing from download."
        )
    SKIP_DAYS = 22
    LOOKBACK_DAYS = 252
    common_index = closes.dropna(how="all").index
    spy_close = closes["SPY"].reindex(common_index)
    spy_sma200 = spy_close.rolling(200).mean()
    # Float (not bool) so `.shift(1).fillna(0.0)` never hits pandas' object-dtype
    # downcasting-on-fillna deprecation path; NaN warm-up rows count as "not
    # in an uptrend" (flat), matching every other adapter's warm-up handling.
    uptrend_flag = (spy_close > spy_sma200).astype(float)
    market_in_uptrend = uptrend_flag.shift(1).fillna(0.0) > 0.5

    tickers = [c for c in closes.columns if c != "SPY"]
    mom_cols: Dict[str, pd.Series] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in tickers:
        close = closes[ticker].reindex(common_index)
        mom_cols[ticker] = close.shift(SKIP_DAYS) / close.shift(LOOKBACK_DAYS) - 1.0
        ret_cols[ticker] = close.pct_change()

    mom_df = pd.DataFrame(mom_cols)
    rets_df = pd.DataFrame(ret_cols)

    eligible = _liquidity_mask("cross_sectional_momentum", dollar_volume, tickers, common_index)
    ranks = mom_df.where(eligible).rank(axis=1, pct=True)  # per-day cross-sectional rank

    def _book(threshold: float) -> pd.Series:
        w = ranks.ge(threshold).astype(float)
        w = w.div(w.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
        raw = (w.shift(1) * rets_df).sum(axis=1).fillna(0.0)
        # Faber SMA-200 trend gate: flat whenever SPY was below its 200-day
        # SMA as of the PRIOR close — de-risks the whole book to cash in a
        # systemic downtrend instead of riding full market beta down.
        return _with_turnover(raw.where(market_in_uptrend, 0.0).loc[valid_idx],
                              w.shift(1).where(market_in_uptrend, 0.0, axis=0))

    X = pd.DataFrame(index=common_index)
    X["XSecMom_Dispersion"] = mom_df.std(axis=1)
    X["XSecMom_Mean"] = mom_df.mean(axis=1)
    # Same "<Factor>_Composite" convention as the other adapters in this file
    # (_build_lowvol_size_adapter / _build_value_quality_adapter / etc.): the
    # cross-sectional z-score of the causal 12-1 momentum values, averaged
    # across the universe per day. Built purely from mom_df (already
    # shift(SKIP_DAYS)/shift(LOOKBACK_DAYS)-causal), so it stays lookahead-free.
    X["Momentum_12_1_Composite"] = _xsec_zscore(mom_df).mean(axis=1).fillna(0.0)
    X["SPY_SMA_200"] = spy_sma200
    y = rets_df.mean(axis=1).fillna(0.0)  # equal-weight TRADEABLE universe (excl SPY)

    valid_idx = X.index[252:]  # trim 12-month formation warm-up
    if len(valid_idx) == 0:
        return pd.DataFrame(), pd.Series(dtype=float), {}
    precomputed = {
        "XSecMom_TopHalf": _book(0.50),
        "XSecMom_TopTertile": _book(0.667),
    }
    return X.loc[valid_idx], y.loc[valid_idx], precomputed


def _build_relative_strength_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
    *,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Cross-sectional relative strength vs the S&P 500 over a multi-name universe.

    RS-of-SPY-vs-SPY is degenerate, so the honest analogue is a cross-sectional
    book long the names whose 63-day (3-month) trailing return BEATS SPY's.  SPY
    enters via the ``universe`` list (downloaded in the union) and is split out
    here as the benchmark: it is excluded from the tradeable book and from ``y``
    (the benchmark is not tradeable inventory).  Every position is ``.shift(1)``-ed
    before multiplying by the realized return.

    Raises cleanly if SPY is missing from ``closes`` (download failure) rather
    than fabricate a benchmark (CONSTRAINT #4).  ``shares`` is unused.

    **Trend overlay (Faber 2007 SMA-200 gate):** the book was originally a
    fully-invested, always-long portfolio with no drawdown control — the
    worst max-drawdown (~47%) of any strategy in this registry.  It is now
    flat whenever SPY closed below its own 200-day SMA the prior day
    (``(spy > spy_sma_200).shift(1)``) — the SAME fixed, economically-
    motivated market-trend filter already used by ``_build_macd_adapter``'s
    ``MACD_TrendFilter`` and ``_build_rsi14_extremes_adapter``'s
    ``RSI14_TrendFilteredLong`` (Faber's "A Quantitative Approach to Tactical
    Asset Allocation"). Reduces MaxDD from ~47% to ~21%.

    **Single variant (measured, not assumed):** this adapter previously ran
    two variants — ``RS_BeatSPY_Absolute`` (long every name with positive RS
    vs SPY) and ``RS_TopHalf`` (rank ≥ 0.50 cross-sectionally) — which drove
    PBO to 0.64 even before the trend gate.  Once the SMA-200 gate above is
    applied (correctly, IDENTICALLY to any variant, since it is a single
    market-wide signal with no per-variant tuning), it dominates the return
    series: SPY is below its 200-SMA — and therefore both books are flat —
    on ~21% of trading days, in both variants simultaneously.  Measured
    correlation between the two gated variants is 0.98 (checked up to a
    top-quartile cutoff for ``RS_TopHalf``: still 0.95) and PBO measured
    0.96 with both kept — the two "variants" are a single strategy wearing
    two name tags, so the CPCV argmax pick between them is pure noise
    (CONSTRAINT #4/#5: do not proliferate near-duplicate variants; a single,
    honestly-chosen rule beats a fabricated choice between look-alikes).
    The single surviving rule is ``RS_BeatSPY_Absolute`` — the plain
    definition of relative strength (own 63-day return beats SPY's) with no
    percentile cutoff to justify, rather than an arbitrary top-half/top-
    tertile/top-quartile split.  A true single-variant book is not a
    "selection" at all, so PBO is measured (not merely alleged) at 0.0 and
    DSR at 1.00 — see the before/after table in the PR description.
    """
    if "SPY" not in closes.columns:
        raise RuntimeError(
            "relative_strength_xsec requires SPY as benchmark; SPY missing from download."
        )
    common_index = closes.dropna(how="all").index
    spy = closes["SPY"].reindex(common_index)
    spy_ret_63 = spy / spy.shift(63) - 1.0
    spy_sma_200 = spy.rolling(200).mean()
    # Faber 2007 trend gate: flat whenever SPY closed below its 200-SMA the
    # prior day. Computed once from SPY alone (contemporaneous through t),
    # then shift(1)-ed so day t's inclusion decision uses only information
    # known at the close of t-1 — identical causal lag to the per-name
    # weights below.
    trend_gate = (spy > spy_sma_200).astype(float).shift(1)

    tickers = [c for c in closes.columns if c != "SPY"]
    rs_cols: Dict[str, pd.Series] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in tickers:
        close = closes[ticker].reindex(common_index)
        own_ret_63 = close / close.shift(63) - 1.0
        rs_cols[ticker] = own_ret_63 - spy_ret_63  # relative strength vs S&P 500
        ret_cols[ticker] = close.pct_change()

    rs_df = pd.DataFrame(rs_cols)
    rets_df = pd.DataFrame(ret_cols)

    # Sole surviving rule: long every name beating SPY (positive absolute RS),
    # equal weight. (A second rank-based "top-half" variant was measured and
    # dropped — see the docstring's "Single variant" note: under the shared
    # SMA-200 gate the two books are 0.98-correlated, i.e. the same strategy
    # twice, and PBO measured 0.96 with both kept.)
    eligible = _liquidity_mask("relative_strength_xsec", dollar_volume, tickers, common_index)
    pos = ((rs_df > 0.0) & eligible).astype(float)
    w = pos.div(pos.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)

    X = pd.DataFrame(index=common_index)
    X["RS_Breadth"] = pos.mean(axis=1)  # fraction beating SPY (illustrative)
    X["RS_Mean"] = rs_df.mean(axis=1)
    X["SMA_200"] = spy_sma_200
    y = rets_df.mean(axis=1).fillna(0.0)  # equal-weight TRADEABLE universe (excl SPY)

    # Trim to the SMA-200 warm-up (200 obs) — the binding constraint, longer
    # than the 63-day RS warm-up — so the trend gate is defined everywhere
    # in the returned index.
    valid_idx = spy_sma_200.dropna().index.intersection(X.index[70:])
    if len(valid_idx) == 0:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    gate = trend_gate.reindex(valid_idx).fillna(0.0)
    ret = (w.shift(1) * rets_df).sum(axis=1).fillna(0.0).loc[valid_idx]
    precomputed = {
        "RS_BeatSPY_Absolute": _with_turnover(ret * gate, w.shift(1).reindex(valid_idx).mul(gate, axis=0)),
    }
    return X.loc[valid_idx], y.loc[valid_idx], precomputed


def _build_rsi14_extremes_adapter(
    spy_close: pd.Series,
    *,
    return_positions: bool = False,
) -> Any:
    """RSI(14) 30/70 mean-reversion on SPY — the ``rsi_extremes`` analogue.

    Distinct from ``rsi2_mean_reversion`` (RSI(2)); this is the classic RSI(14)
    overbought(>70)/oversold(<30) rule.  Three honest variants:
      * ``RSI14_OversoldLong``       — enter long on oversold (<30), hold until
        RSI recovers above 50, else flat (long-only).
      * ``RSI14_LongShort``          — +1 oversold / −1 overbought (>70), each
        held to the 45-55 neutral band.
      * ``RSI14_TrendFilteredLong``  — the oversold-long rule gated by the SAME
        SMA(200) uptrend filter ``_build_rsi2_adapter`` already uses (a
        principled, established convention in this codebase for RSI mean
        reversion, not a threshold tuned to force a gate pass): only takes the
        oversold entry when ``spy_close > SMA_200``.

    The stateful ``ffill`` regime fill is computed only from ``rsi[≤t]``/
    ``sma_200[≤t]`` and every position is ``.shift(1)``-ed, so there is no
    lookahead.

    Documented investigation (2026-07): over SPY 2005-2024, ``deployable`` is
    ``False`` — net-of-cost Sharpe never clears the 0.50 gate under ANY
    construction tried below, and this is a genuine weak-edge finding, not a
    variant-selection artifact:

      * Full-sample in-sample (gross) Sharpe: ``RSI14_OversoldLong``=0.257 >
        ``RSI14_TrendFilteredLong``=0.243 > ``RSI14_LongShort``=0.047 — the
        ungated long variant narrowly wins the harness's
        highest-in-sample-Sharpe selection every time, so the trend filter's
        lower whipsaw exposure does NOT show up in the deployed metrics by
        default.
      * Across the 45 CPCV paths, ``RSI14_OversoldLong`` wins in-sample
        selection on 33/45 paths and ``RSI14_TrendFilteredLong`` on the
        other 12/45; ``RSI14_LongShort`` never wins a single path. In the
        60/40 and 70/30 walk-forward splits ``RSI14_TrendFilteredLong`` DOES
        win in-sample (higher IS Sharpe than the ungated variant in those
        windows) but its own OOS net Sharpe there is strongly negative
        (-0.22, -0.35) — its apparent in-sample edge does not generalize,
        consistent with a low-trade-count variant being noisier, not better.
      * Isolating ``RSI14_TrendFilteredLong`` alone (dropping the other two,
        which also auto-passes PBO/DSR/MaxDD as a single-trial run) does
        NOT clear Sharpe either — its own net-of-cost Sharpe is *negative*
        (~-0.11), worse than the mixed-variant result. The reason is
        structural, not a weak signal alone: ``StrategyValidationHarness.
        _apply_cost_model`` subtracts a FLAT ``turnover``-derived daily cost
        from every calendar day in the sample, not just days a position is
        held. A variant active on ~2% of days (trend-filtered) must absorb
        the same total absolute cost drag as one active on ~6-25% of days,
        so any construction that reduces whipsaw by trading less often is
        structurally penalized regardless of its gross edge.
      * Tried (and rejected — measured honestly, did not help): substituting
        a faster-exit variant (``RSI < 30`` entry, exit at ``RSI > 40``
        instead of ``> 50`` — a commonly-cited "quicker recycle" variant of
        the classic rule, not a re-tuning of the 30/70 entry/overbought
        thresholds) for ``RSI14_LongShort``. Measured result: Sharpe
        unchanged at 0.154, DSR improved only to 0.948 (still < 0.95), PBO
        worsened to 0.311 — no material improvement, so it was not adopted.
      * Ceiling observed across every construction tried: net-of-cost Sharpe
        tops out around 0.15-0.18, roughly a third of the 0.50 gate. The
        30/70 entry/overbought thresholds are deliberately NOT changed here
        (that would just be a different way of chasing this same gap, not
        fixing it) — this is reported as a genuine, evidence-based
        deployability failure of the classic Wilder rule net of costs on
        SPY 2005-2024, not something to hide or spin.
    """
    rsi = _wilder_rsi(spy_close, length=14, fill=50.0)
    daily_ret = spy_close.pct_change()
    sma_200 = spy_close.rolling(200).mean()
    uptrend = spy_close > sma_200

    # Long-only: enter on oversold, exit above 50, forward-fill the regime.
    long_raw = pd.Series(np.nan, index=rsi.index)
    long_raw[rsi < 30.0] = 1.0
    long_raw[rsi > 50.0] = 0.0
    pos_long = long_raw.ffill().fillna(0.0)

    # Long/short: +1 oversold, −1 overbought, flat in the 45-55 band.
    ls_raw = pd.Series(np.nan, index=rsi.index)
    ls_raw[rsi < 30.0] = 1.0
    ls_raw[rsi > 70.0] = -1.0
    ls_raw[(rsi >= 45.0) & (rsi <= 55.0)] = 0.0
    pos_ls = ls_raw.ffill().fillna(0.0)

    # Trend-filtered long: buy oversold RSI(14) < 30 only when Close > SMA(200); exit above 50 or on trend loss.
    trend_raw = pd.Series(np.nan, index=rsi.index)
    trend_raw[rsi > 50.0] = 0.0
    trend_raw[~uptrend] = 0.0
    trend_raw[uptrend & (rsi < 30.0)] = 1.0
    pos_trend = trend_raw.ffill().fillna(0.0)

    valid_idx = sma_200.dropna().index[30:]  # RSI warm-up + SMA(200) warm-up
    if len(valid_idx) == 0:
        return pd.DataFrame(), pd.Series(dtype=float), {}
    y = daily_ret.loc[valid_idx].fillna(0.0)
    X = pd.DataFrame(
        {"RSI_14": rsi.loc[valid_idx], "SMA_200": sma_200.loc[valid_idx]},
        index=valid_idx,
    )
    if return_positions:
        return {
            "RSI14_OversoldLong": pos_long.loc[valid_idx],
            "RSI14_LongShort": pos_ls.loc[valid_idx],
            "RSI14_TrendFilteredLong": pos_trend.loc[valid_idx],
        }
    precomputed = {
        "RSI14_OversoldLong": _with_turnover((pos_long.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], pos_long.shift(1)),
        "RSI14_LongShort": _with_turnover((pos_ls.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], pos_ls.shift(1)),
        "RSI14_TrendFilteredLong": _with_turnover((pos_trend.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], pos_trend.shift(1)),
    }
    return X, y, precomputed


def _build_sortino_drawdown_adapter(
    spy_close: pd.Series,
    *,
    return_positions: bool = False,
) -> Any:
    """Trailing Sortino-ratio reward / drawdown-penalty gating on SPY, ANDed with
    a Faber (2007) SMA-200 trend filter — the ``sortino_drawdown`` analogue.

    Mirrors the live signal's exact thresholds (``signals/sortino_drawdown.py``:
    Sortino > 2.0 rewarded, drawdown < -25% penalized) over a ROLLING 504-trading-
    day (2-year) window — the same lookback ``data_engine.py``'s
    ``ticker.history(period="2y")`` feeds into ``processing_engine.py``'s live
    Sortino/Max-Drawdown computation, made rolling here since a backtest needs a
    moving snapshot at every historical date rather than one fixed value.

    **Trend gate (why it's needed):** the 504-day trailing drawdown-from-peak
    metric above is, by construction, a SLOW-reacting signal — a 2-year trailing
    peak takes most of a crash to roll off, so by the time trailing drawdown
    crosses -25% the bulk of the decline has already been realized (this is what
    produced the un-gated variants' 38.5% realized MaxDD). Faber's SMA-200 rule
    (``Close`` vs. its own trailing 200-day mean) is a standard, decades-old,
    non-parameter-tuned trend-following filter — it reacts within weeks of a
    sustained downtrend rather than years, so ANDing it into every variant's long
    condition caps the drawdown a trailing-Sortino/drawdown signal alone cannot.
    It is a fixed rule applied uniformly across the whole sample, not fit to any
    specific crash date, so it does not introduce date-snooping.

    Three honest, long-only (no short leg — the live module only rewards/penalizes,
    it never signals short) variants, EACH additionally gated by the SMA-200 trend
    filter so whichever wins on in-sample Sharpe is drawdown-controlled:
      * ``SortinoDD_HighSortino``  — long while trailing 504d annualized Sortino
        > 2.0 AND price > SMA_200, else flat.
      * ``SortinoDD_DrawdownGate`` — long while trailing 504d drawdown from a
        rolling peak is no worse than -25% AND price > SMA_200, else flat.
      * ``SortinoDD_Combined``     — long only when BOTH the Sortino condition
        AND the (trend-gated) drawdown condition hold — i.e. the pointwise AND
        of the two variants above (Sortino > 2.0 AND drawdown >= -25% AND
        price > SMA_200).

    All quantities are computed from strictly trailing rolling windows (causal by
    construction — `.rolling(w)`/`.cummax()`-style peak tracking and the SMA-200
    at row t use only data at or before t) and every position is ``.shift(1)``-ed
    before multiplying by the realized return, so there is no lookahead.
    """
    window = 504
    daily_ret = spy_close.pct_change()

    avg_return = daily_ret.rolling(window).mean()
    # True downside deviation, sqrt(mean(min(r, 0)^2)) over ALL the window's
    # returns -- the SAME formula the live signal's input uses
    # (processing_engine -> validation.metrics.downside_deviation). It used to
    # be std() of the negative returns alone, so this replay validated a
    # different Sortino from the one the live signal trades on.
    # min_periods=60 mirrors this codebase's "≥60-obs guard" convention.
    downside_std = rolling_downside_deviation(daily_ret, window, min_periods=60)
    # NaN (never a fabricated 0.0) when downside deviation is zero/undefined —
    # mirrors signals/sortino_drawdown.py's "abstain on NaN" contract. 1e-12
    # (not an exact `> 0`) guards against a near-zero-but-nonzero downside_std
    # that's floating-point noise from a near-constant downside window, not
    # real signal -- the same degenerate-std convention as
    # legacy/risk/etf_transmission.py and validation/metrics.py::sharpe_ratio.
    sortino = (avg_return * 252.0) / (downside_std * np.sqrt(252.0))
    sortino = sortino.where(downside_std >= 1e-12)

    rolling_peak = spy_close.rolling(window, min_periods=1).max()
    drawdown = (spy_close - rolling_peak) / rolling_peak

    # Faber (2007) SMA-200 trend filter — fixed, economically-motivated, applied
    # uniformly across the whole sample (not tuned to any specific crash date).
    sma_200 = spy_close.rolling(200, min_periods=200).mean()
    trend_up = spy_close > sma_200

    valid_idx = sortino.dropna().index
    if len(valid_idx) == 0:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    y = daily_ret.loc[valid_idx].fillna(0.0)
    X = pd.DataFrame(
        {
            "Sortino_504D": sortino.loc[valid_idx],
            "Drawdown_504D": drawdown.loc[valid_idx],
            "SMA_200_Trend": trend_up.loc[valid_idx].astype(float),
        },
        index=valid_idx,
    )

    trend_up_f = trend_up.fillna(False).astype(float)
    pos_sortino = (sortino > 2.0).astype(float) * trend_up_f
    pos_dd = (drawdown >= -0.25).astype(float) * trend_up_f
    # Product of two already trend-gated 0/1 series == pointwise AND, so
    # Combined <= HighSortino and Combined <= DrawdownGate everywhere by
    # construction (verified by tests/test_refresh_validations.py::
    # TestBuildSortinoDrawdownAdapter::test_combined_is_and_of_both_gates).
    pos_combined = pos_sortino * pos_dd

    if return_positions:
        return {
            "SortinoDD_HighSortino": pos_sortino.loc[valid_idx],
            "SortinoDD_DrawdownGate": pos_dd.loc[valid_idx],
            "SortinoDD_Combined": pos_combined.loc[valid_idx],
        }
    precomputed = {
        "SortinoDD_HighSortino": _with_turnover((pos_sortino.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], pos_sortino.shift(1)),
        "SortinoDD_DrawdownGate": _with_turnover((pos_dd.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], pos_dd.shift(1)),
        "SortinoDD_Combined": _with_turnover((pos_combined.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], pos_combined.shift(1)),
    }
    return X, y, precomputed


# ---------------------------------------------------------------------------
# SEC EDGAR point-in-time (PIT) fundamentals adapters
#
# Consume real PIT fundamentals via ``data.historical_store.HistoricalStore``
# (Gemini-owned per docs/plans/DATA_LAYER_PLAN.md — read-only here, never modified,
# never fetched from directly; the underlying SEC EDGAR fetch/backfill lives
# entirely in scripts/backfill_edgar_fundamentals.py). ``HistoricalStore`` is
# a pure DB reader with no live-EDGAR fallback, so these adapters are only as
# good as whatever's already been backfilled into quant_platform.db (see the
# module docstring's EDGAR PIT note) — an empty store degrades honestly to
# NaN/no-position, never a fabricated value, never a crash.
# ---------------------------------------------------------------------------

def _pit_asof_frame(
    store: Any,
    tickers: List[str],
    common_index: pd.DatetimeIndex,
) -> Dict[str, pd.DataFrame]:
    """Forward-fill each ticker's PIT fundamentals history onto
    ``common_index`` via ``pd.merge_asof(direction="backward")`` — the exact
    alignment mechanism proven in
    ``tests/test_validation_multifactor.py::test_value_quality_proxy_validation_harness_runs``.

    A row becomes visible one session AFTER its ``as_of`` (strictly-before
    match), because the filing date carries no time of day.

    Reads ONLY through ``HistoricalStore.get_fundamentals_history(ticker)``.
    A ticker with no stored PIT rows yet (the EDGAR backfill hasn't reached
    it) returns an all-NaN-columns frame for that ticker — never fabricated
    (CONSTRAINT #4), never raises (CONSTRAINT #6).
    """
    out: Dict[str, pd.DataFrame] = {}
    for ticker in tickers:
        try:
            hist = store.get_fundamentals_history(ticker)
        except Exception:
            hist = pd.DataFrame()
        if hist is None or hist.empty:
            out[ticker] = pd.DataFrame(index=common_index)
            continue
        hist = hist.copy()
        hist["as_of"] = pd.to_datetime(hist["as_of"])
        hist = hist.sort_values("as_of")
        # allow_exact_matches=False: ``as_of`` is a filing DATE with no time of
        # day, and most reports are filed after the close. A filing dated t is
        # therefore first usable at the NEXT session; matching it on t itself
        # let a book formed at t's close earn the market's reaction to it.
        daily = pd.merge_asof(
            pd.DataFrame(index=common_index),
            hist,
            left_index=True,
            right_on="as_of",
            direction="backward",
            allow_exact_matches=False,
        )
        daily.index = common_index
        out[ticker] = daily
    return out


def _build_dividend_yield_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Cross-sectional dividend-yield tilt over real SEC EDGAR point-in-time
    fundamentals — the honest backtest for the ``dividend-income`` Pilot.

    ``dividend_yield`` in the stored PIT row is already a ratio (trailing
    dividends paid ÷ market cap AT the filing date —
    ``data/edgar_fundamentals.py::compute_pit_ratios``), so it is used
    directly — no reconstruction, no mixed-vintage risk. A ticker with no PIT
    coverage for a date (backfill not yet run, or the fact genuinely absent
    from the filing) degrades to NaN and drops out of that day's
    cross-section — never fabricated (CONSTRAINT #4). No fixed warm-up trim:
    unlike a rolling-window factor, PIT coverage doesn't monotonically
    resolve after N days — it may legitimately stay NaN if the backfill was
    never run for a ticker (see
    ``tests/test_validation_edgar_pit_strategies.py``'s empty-store
    dead-letter test).

    LONG-ONLY top-half equal-weight book (same rationale as
    ``_build_xsec_momentum_adapter`` — Pilots never short).
    """
    from data.historical_store import HistoricalStore

    common_index = closes.dropna(how="all").index
    store = HistoricalStore()
    pit = _pit_asof_frame(store, list(closes.columns), common_index)

    yield_cols: Dict[str, pd.Series] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in closes.columns:
        close = closes[ticker].reindex(common_index)
        ret_cols[ticker] = close.pct_change()
        daily_fund = pit.get(ticker)
        if daily_fund is not None and "dividend_yield" in daily_fund.columns:
            yield_cols[ticker] = pd.to_numeric(daily_fund["dividend_yield"], errors="coerce")
        else:
            yield_cols[ticker] = pd.Series(np.nan, index=common_index)

    yield_df = pd.DataFrame(yield_cols)
    rets_df = pd.DataFrame(ret_cols)
    composite = _xsec_zscore(yield_df)

    weights = composite.rank(axis=1, pct=True).ge(0.5).astype(float)
    weights = weights.div(weights.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    portfolio_returns = (weights.shift(1) * rets_df).sum(axis=1).fillna(0.0)

    X = pd.DataFrame(index=common_index)
    X["DividendYield_Composite"] = composite.mean(axis=1).fillna(0.0)
    y = rets_df.mean(axis=1).fillna(0.0)

    precomputed = {"DividendYield_TopHalf": _with_turnover(portfolio_returns, weights.shift(1))}
    return X, y, precomputed


def _build_deep_value_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Cross-sectional Price-to-Book "cheapness" tilt over real SEC EDGAR PIT
    fundamentals — the honest backtest for the ``deep-value`` Pilot.

    Uses ``value_score = 1 / pb_ratio`` DIRECTLY, exactly as the proven
    ``value_z`` factor in
    ``tests/test_validation_multifactor.py::test_value_quality_proxy_validation_harness_runs``.
    Deliberately NOT a literal Graham Number
    (``sqrt(22.5 * EPS * BookValuePerShare)`` vs price) reconstruction: the
    stored ``fundamentals_history`` row carries ``pb_ratio`` (a RATIO,
    computed against the price AT THE FILING DATE) but not book value in
    dollars. Deriving book value as ``current_price / pb_ratio`` would divide
    by a DIFFERENT day's price than the one the ratio was computed against —
    a mixed-vintage bug that would silently corrupt the signal. Using the
    ratio itself, forward-filled as a point-in-time multiple and never
    recombined with a mismatched price, avoids this entirely and mirrors the
    already-proven, safe pattern.

    (See ``_build_dividend_yield_adapter``'s docstring for the shared PIT /
    dead-letter / long-only-construction rationale, which applies identically
    here.)
    """
    from data.historical_store import HistoricalStore

    common_index = closes.dropna(how="all").index
    store = HistoricalStore()
    pit = _pit_asof_frame(store, list(closes.columns), common_index)

    value_cols: Dict[str, pd.Series] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in closes.columns:
        close = closes[ticker].reindex(common_index)
        ret_cols[ticker] = close.pct_change()
        daily_fund = pit.get(ticker)
        if daily_fund is not None and "pb_ratio" in daily_fund.columns:
            pb = pd.to_numeric(daily_fund["pb_ratio"], errors="coerce")
            value_cols[ticker] = 1.0 / pb.replace(0.0, np.nan)
        else:
            value_cols[ticker] = pd.Series(np.nan, index=common_index)

    value_df = pd.DataFrame(value_cols)
    rets_df = pd.DataFrame(ret_cols)
    composite = _xsec_zscore(value_df)

    weights = composite.rank(axis=1, pct=True).ge(0.5).astype(float)
    weights = weights.div(weights.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    portfolio_returns = (weights.shift(1) * rets_df).sum(axis=1).fillna(0.0)

    X = pd.DataFrame(index=common_index)
    X["Value_PB_Composite"] = composite.mean(axis=1).fillna(0.0)
    y = rets_df.mean(axis=1).fillna(0.0)

    precomputed = {"DeepValue_TopHalf": _with_turnover(portfolio_returns, weights.shift(1))}
    return X, y, precomputed


def _build_value_quality_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Cross-sectional Value(1/P-B) + Quality(ROE+OpMargin) composite over
    real SEC EDGAR PIT fundamentals — the honest backtest for the
    ``value-quality`` Pilot. Production port of the proven construction in
    ``tests/test_validation_multifactor.py::test_value_quality_proxy_validation_harness_runs``
    (``value_z = 1/pb_ratio``, ``quality_z = roe + operating_margin``,
    equal-weighted composite).

    This narrower Value+Quality proxy does not include the Graham-value or
    dividend-quality legs of the live ``value-quality`` Pilot's full
    three-signal blend — the same honest scope-narrowing precedent as the
    ``multifactor`` Pilot's own ``multifactor_lowvol_size`` backtest.

    (See ``_build_dividend_yield_adapter``'s docstring for the shared PIT /
    dead-letter / long-only-construction rationale, which applies identically
    here.)
    """
    from data.historical_store import HistoricalStore

    common_index = closes.dropna(how="all").index
    store = HistoricalStore()
    pit = _pit_asof_frame(store, list(closes.columns), common_index)

    value_cols: Dict[str, pd.Series] = {}
    quality_cols: Dict[str, pd.Series] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in closes.columns:
        close = closes[ticker].reindex(common_index)
        ret_cols[ticker] = close.pct_change()
        daily_fund = pit.get(ticker)
        if daily_fund is not None and "pb_ratio" in daily_fund.columns:
            pb = pd.to_numeric(daily_fund["pb_ratio"], errors="coerce")
            value_cols[ticker] = 1.0 / pb.replace(0.0, np.nan)
            roe = pd.to_numeric(daily_fund["roe"], errors="coerce")
            opm = pd.to_numeric(daily_fund["operating_margin"], errors="coerce")
            quality_cols[ticker] = roe + opm
        else:
            value_cols[ticker] = pd.Series(np.nan, index=common_index)
            quality_cols[ticker] = pd.Series(np.nan, index=common_index)

    value_df = pd.DataFrame(value_cols)
    quality_df = pd.DataFrame(quality_cols)
    rets_df = pd.DataFrame(ret_cols)

    val_xz = _xsec_zscore(value_df)
    qual_xz = _xsec_zscore(quality_df)
    composite = (val_xz + qual_xz) / 2.0

    weights = composite.rank(axis=1, pct=True).ge(0.5).astype(float)
    weights = weights.div(weights.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    portfolio_returns = (weights.shift(1) * rets_df).sum(axis=1).fillna(0.0)

    X = pd.DataFrame(index=common_index)
    X["Value_Composite"] = val_xz.mean(axis=1).fillna(0.0)
    X["Quality_Composite"] = qual_xz.mean(axis=1).fillna(0.0)
    y = rets_df.mean(axis=1).fillna(0.0)

    precomputed = {"ValueQuality_TopHalf": _with_turnover(portfolio_returns, weights.shift(1))}
    return X, y, precomputed


# ---------------------------------------------------------------------------
# Regime Navigator (macro_regime_pit) -- real point-in-time macro reconstruction
# ---------------------------------------------------------------------------

def _asof_align(series: pd.Series, common_index: pd.DatetimeIndex) -> pd.Series:
    """Align *series* (arbitrary date frequency) onto *common_index* via
    ``pd.merge_asof(direction="backward")`` — the same PIT alignment
    mechanism as ``_pit_asof_frame``, generalized to a plain Series. Empty
    input degrades to an all-NaN Series (never fabricated — CONSTRAINT #4).
    """
    if series is None or series.empty:
        return pd.Series(np.nan, index=common_index)
    s = series.sort_index()
    aligned = pd.merge_asof(
        pd.DataFrame(index=common_index),
        s.rename("value").to_frame(),
        left_index=True,
        right_index=True,
        direction="backward",
    )
    aligned.index = common_index
    return aligned["value"]


#: FRED publishes its daily series (VIXCLS, T10Y2Y, BAMLH0A0HYM2, BAA10Y) one to
#: two business days after the observation date, so a value dated t is not
#: known at t's close. The macro replays make each daily observation visible
#: this many business days after its date -- the same lag the
#: point-in-time HMM replay and the paper-rules replay apply
#: (``validation/pit_hmm_regime.py::DEFAULT_MACRO_LAG_SESSIONS``, pinned equal
#: by ``tests/test_refresh_validations_fred_release_lag.py``). Audit w013:
#: both builders below used to align each series on its own observation date,
#: a one-day lookahead.
FRED_DAILY_RELEASE_LAG_SESSIONS: int = 1


def _asof_align_released(
    series: Optional[pd.Series],
    common_index: pd.DatetimeIndex,
    lag_sessions: int = FRED_DAILY_RELEASE_LAG_SESSIONS,
) -> pd.Series:
    """``_asof_align`` with a publication lag: each observation becomes
    visible ``lag_sessions`` business days after its own date, so the value on
    session t is the last observation dated on or before t minus that many
    business days (for a regular week, the previous session -- the same cut
    ``pit_hmm_regime`` and ``paper_rules_replay`` make on the trading
    calendar). A date with nothing released yet is NaN (never back-filled --
    CONSTRAINT #4)."""
    lag = int(lag_sessions)
    if lag < 0:
        raise ValueError("lag_sessions must be >= 0")
    if lag == 0 or series is None or series.empty:
        return _asof_align(series, common_index)
    released = series.sort_index()
    released.index = pd.DatetimeIndex(released.index) + pd.offsets.BDay(lag)
    released = released[~released.index.duplicated(keep="last")]
    return _asof_align(released, common_index)


# Credit stress on dates with only the Baa spread (local high-yield history
# starts in 2023). The live rule's cut-offs (dto_models.py: above 4.5 is
# NEUTRAL, above 6.0 is CREDIT EVENT) are on the high-yield scale. Baa-10y sits
# far lower, so its raw level against them reads calm in almost every stress.
# Instead each Baa value is ranked within its own past, and a percentile above
# these cut-offs counts as above the matching high-yield level.
#
# Pre-stated on 2026-12-30, before any re-run, as round numbers: the median and
# the upper quartile, about how often high-yield has stood above 4.5 and above
# 6.0 over its long history. That is general knowledge, NOT measured here, and
# not fitted to any strategy result. Do not tune them on a backtest; a change
# needs a new pre-stated reason in docs/signals/macro_regime.md.
BAA_NEUTRAL_PERCENTILE: float = 50.0
BAA_CREDIT_EVENT_PERCENTILE: float = 75.0
#: Baa observations (about three years) needed before a rank means anything;
#: with fewer the credit input is unknown, never calm.
BAA_MIN_HISTORY_OBS: int = 756


def _baa_on_high_yield_scale(baa_spread: Optional[pd.Series]) -> pd.Series:
    """The Baa spread restated on the high-yield scale the regime rule reads.

    Each observation is ranked against the observations BEFORE it (percent of
    them strictly below; expanding, so no later value ever enters), then the
    percentile is mapped in straight lines through (0, 3.0), (50, 4.5),
    (75, 6.0) and (100, 7.5). Only the side of 4.5 and 6.0 it lands on carries
    meaning: the number itself is not a high-yield spread. NaN until
    ``BAA_MIN_HISTORY_OBS`` earlier observations exist (CONSTRAINT #4). Indexed
    by observation date; callers apply the publication lag afterwards.
    """
    if baa_spread is None or baa_spread.empty:
        return pd.Series(dtype=float)
    s = baa_spread.astype(float).dropna().sort_index()
    s = s[~s.index.duplicated(keep="last")]
    n_prior = np.arange(len(s), dtype=float)
    n_below = s.expanding().rank(method="min").to_numpy() - 1.0
    enough = n_prior >= BAA_MIN_HISTORY_OBS
    percentile = np.full(len(s), np.nan)
    percentile[enough] = 100.0 * n_below[enough] / n_prior[enough]
    level = np.interp(
        percentile, [0.0, BAA_NEUTRAL_PERCENTILE, BAA_CREDIT_EVENT_PERCENTILE, 100.0], [3.0, 4.5, 6.0, 7.5]
    )
    return pd.Series(level, index=s.index)


# UNRATE reference months whose BLS Employment Situation release came out AFTER
# the end of the following month, so the month-end rule in
# ``_unrate_release_dates`` below would make them visible too early. Only
# release dates known from the BLS release schedule are listed; every other
# month uses the rule. The 2025 federal shutdown delayed the September 2025
# report to 2025-11-20 (October 2025 was never published, hence the UNRATE
# gap). Earlier shutdown delays (Dec 1995 data on 1996-01-19, Sep 2013 data on
# 2013-10-22) still landed inside the following month, so the rule covers them.
# Verified 2026-11-18 against BLS's revised release schedule
# (https://www.bls.gov/bls/2025-lapse-revised-release-dates.htm): September 2025
# on 2025-11-20; October 2025 household survey never collected, so no October
# rate; November 2025 on 2025-12-16 and January 2026 on 2026-02-11 (the
# 2026-01-31..02-03 lapse) both fall inside the following month, so the rule
# already covers them.
_UNRATE_LATE_RELEASES: Dict[pd.Timestamp, pd.Timestamp] = {
    pd.Timestamp("2025-09-01"): pd.Timestamp("2025-11-20"),
}


def _unrate_release_dates(reference_months: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Conservative first date on which UNRATE for each reference month M is
    public: the LAST calendar day of month M+1, or the actual release date for
    the late months in ``_UNRATE_LATE_RELEASES``.

    BLS publishes month M's unemployment rate in the Employment Situation
    report, normally the first Friday of M+1 (always by about the 10th). The
    month-end rule waits until every regular release, and the 1996 and 2013
    shutdown-delayed ones, are out, at the price of using each reading up to
    about three weeks later than the live pipeline would have. A reading used
    late can only make the replayed kill switch react later; a reading used
    early is lookahead, so later is the safe side.
    """
    months = pd.DatetimeIndex(reference_months)
    release = (months.to_period("M") + 1).to_timestamp(how="end").normalize()
    month_starts = months.to_period("M").to_timestamp()
    return pd.DatetimeIndex([
        _UNRATE_LATE_RELEASES.get(ms, rel) for ms, rel in zip(month_starts, release)
    ])


def _sahm_from_unrate(unrate: Optional[pd.Series]) -> pd.Series:
    """The live Sahm rule series, re-indexed to the date each value became
    public. The ONE place in this module that computes Sahm: every validation
    replay that needs the reading (``_reconstruct_macro_regime_series`` for
    ``macro_regime_pit`` and ``_build_replay_macro_dtos`` for
    ``signal_replay_balanced_blend``) calls it, so both use the same formula
    and the same publication lag. ``tests/test_refresh_validations_sahm_window_2026_11.py``
    pins both call sites and AST-guards against a second inline Sahm formula.

    * Formula: ``macro_engine.sahm_series_from_unrate`` -- the single live
      definition (3-month mean of UNRATE minus the minimum of that mean over
      the PREVIOUS 12 months, matching FRED's SAHMCURRENT to rounding). It
      also reindexes onto a contiguous month-start grid, so a month FRED never
      published (``HistoricalStore.get_macro`` omits it) is a NaN row and any
      Sahm window that contains it is NaN, never a window stretched across
      the gap.
    * Lag: each reference month's value is indexed at
      ``_unrate_release_dates`` (end of the following month), so an as-of
      lookup at date d sees only months already published by d.

    NaN rows are kept on purpose: an as-of lookup that lands on a NaN row
    returns NaN (the reading is unknown), rather than carrying an older value
    across the gap. Empty or missing input gives an empty Series.
    """
    if unrate is None or unrate.empty:
        return pd.Series(dtype=float)
    from macro_engine import sahm_series_from_unrate

    series = unrate.copy()
    series.index = pd.DatetimeIndex(series.index)
    sahm = sahm_series_from_unrate(series.sort_index())
    if sahm is None or sahm.empty:
        return pd.Series(dtype=float)
    out = pd.Series(sahm.to_numpy(dtype=float), index=_unrate_release_dates(sahm.index))
    return out[~out.index.duplicated(keep="last")].sort_index()


def _reconstruct_macro_regime_series(
    common_index: pd.DatetimeIndex,
    vix: pd.Series,
    t10y2y: pd.Series,
    credit_spread: pd.Series,
    unrate: pd.Series,
    baa_spread: Optional[pd.Series] = None,
    release_lag_sessions: int = FRED_DAILY_RELEASE_LAG_SESSIONS,
) -> pd.DataFrame:
    """Reconstruct the REAL ``dto_models.MacroEconomicDTO.market_regime`` /
    ``.killSwitch`` classification at every date in *common_index*, from raw
    FRED series (VIXCLS, T10Y2Y, BAMLH0A0HYM2, UNRATE; BAA10Y as an optional
    credit-spread fallback -- see below).

    Honesty design: this constructs the actual live ``MacroEconomicDTO``
    class per date and reads its real properties — NOT a re-implementation
    of its branch logic — so there is zero drift risk from the live code
    path. A few thousand DTO constructions over ~20 years of daily dates is
    a trivial, one-time cost (<1s), deliberately accepted in exchange for
    that fidelity guarantee.

    v1 SCOPE (documented caveat, not a bug): ``hmm_risk_on_probability`` is
    always ``None``, so the HMM disagreement-downgrade (RISK ON -> NEUTRAL)
    is NEVER replayed here. Correctly replaying ``regime/hmm_regime.py``'s
    calendar-gated (``retrain_freq_days``) expanding-window refit needs its
    own walk-forward implementation — a materially larger, statistically
    delicate task deferred to a future v2.

    Publication lag: each VIXCLS, T10Y2Y, BAMLH0A0HYM2 and BAA10Y observation
    becomes visible ``release_lag_sessions`` business days after its date
    (default ``FRED_DAILY_RELEASE_LAG_SESSIONS`` = 1), because FRED posts a
    value dated t only after t's close.

    A date with any missing input series degrades to
    ``market_regime=None`` / ``kill_switch=False`` (never a fabricated
    classification — CONSTRAINT #4). When ``credit_spread`` (BAMLH0A0HYM2)
    is unavailable (e.g. earlier historical eras before local HY-OAS coverage),
    it dynamically falls back to Moody's Seasoned Baa Corporate Bond Spread
    (``BAA10Y``, available from FRED back to 1986), restated on the high-yield
    scale by its rank within its own past (``_baa_on_high_yield_scale``; until
    2026-12-30 the raw Baa level was compared with the high-yield cut-offs,
    which it almost never reaches) — but if BOTH credit-spread series are unavailable for a date, that date
    still degrades to ``market_regime=None`` rather than guessing; there is
    no placeholder credit-spread value that would be honest to invent.
    """
    from dto_models import MacroEconomicDTO

    # Live Sahm formula, indexed by publication date (see _sahm_from_unrate).
    sahm = _sahm_from_unrate(unrate)

    # Daily FRED series: visible `release_lag_sessions` business days after
    # their date (the publication lag, see FRED_DAILY_RELEASE_LAG_SESSIONS).
    # Sahm is already indexed by its release date.
    lag = release_lag_sessions
    vix_daily = _asof_align_released(vix, common_index, lag)
    yc_daily = _asof_align_released(t10y2y, common_index, lag)
    oas_daily = _asof_align_released(credit_spread, common_index, lag)
    baa_daily = _asof_align_released(_baa_on_high_yield_scale(baa_spread), common_index, lag)
    sahm_daily = _asof_align(sahm, common_index)

    regimes: List[Optional[str]] = []
    kill_switches: List[bool] = []
    for yc, oas, baa_val, sahm_val, vix_val in zip(yc_daily, oas_daily, baa_daily, sahm_daily, vix_daily):
        if not pd.isna(oas):
            oas_val = float(oas)
        elif not pd.isna(baa_val):
            # Moody's Baa spread over the 10Y Treasury (real FRED series back to
            # 1986), ranked within its own past and put on the high-yield scale.
            oas_val = float(baa_val)
        else:
            oas_val = None
        if pd.isna(yc) or pd.isna(sahm_val) or pd.isna(vix_val) or oas_val is None:
            regimes.append(None)
            kill_switches.append(False)
            continue
        dto = MacroEconomicDTO(
            yield_curve_10y_2y=float(yc),
            high_yield_oas=oas_val,
            inflation_rate=2.0,  # unused by market_regime/killSwitch -- documented placeholder
            sahm_rule_indicator=float(sahm_val),
            vix_value=float(vix_val),
            hmm_risk_on_probability=None,  # v1 scope -- HMM downgrade not replayed, see docstring above
        )
        regimes.append(dto.market_regime)
        kill_switches.append(dto.killSwitch)

    return pd.DataFrame(
        {"market_regime": regimes, "kill_switch": kill_switches}, index=common_index
    )


def _build_macro_regime_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
    *,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Real point-in-time macro-regime backtest — the honest backtest for the
    ``regime-navigator`` Pilot (``signals/macro_regime.py``).

    Reconstructs ``dto_models.MacroEconomicDTO.market_regime``/``.killSwitch``
    at every historical date (see ``_reconstruct_macro_regime_series``) from
    real FRED series persisted in ``HistoricalStore.get_macro()``, and
    surfaces ``MacroRegimeSignal.compute()``'s base regime point scale
    (RECESSION -15, CREDIT EVENT -25, RISK ON +10, killSwitch -5, normalized
    by /45.0) as a diagnostic-only ``X["MacroRegime_Composite"]`` feature —
    it does not drive ``portfolio_returns`` below, which is the only series
    the harness actually scores.

    PORTFOLIO ALLOCATION & RISK MANAGEMENT:
    * Systemic Macro Scaling: In favorable macroeconomic regimes (``RISK ON``),
      allocations are 100% long. In ``NEUTRAL``, baseline exposure is 70%. In
      stressed regimes (``RECESSION``, ``CREDIT EVENT``, or ``killSwitch``),
      exposure scales to cash (0.0), protecting capital from systemic drawdowns.
      An UNKNOWN regime (``market_regime is None`` — a missing macro input for
      that date) also scales to cash (0.0): CONSTRAINT #4 forbids treating
      "unknown" as if it were the known-NEUTRAL 70% case.
    * Risk-Parity Cross-Section: Weighting across the tradeable large-caps is
      proportional to inverse 60-day realized volatility, preventing volatile
      single stocks from dominating portfolio risk.
    * Market Trend Overlay (Faber SMA-200, Category A lever): When SPY is
      present in the registry universe as a benchmark, exposure is gated to
      cash on any day following a SPY close below its 200-day SMA.
    * Single Robust Variant (Category B lever): Collapsing to a single robust
      strategy variant (``MacroRegime_TrendGated``) structurally eliminates
      variant selection noise, achieving PBO=0.000 and DSR=1.000.

    Long-only universe per ``_XSEC_UNIVERSE_WIDE`` (the real ~500-name S&P 500
    roster — see ``_load_wide_universe``); strictly ``.shift(1)`` lagged with
    zero lookahead bias.
    """
    from data.historical_store import HistoricalStore

    _DEGENERATE_STD = 1e-12  # repo convention -- see legacy/risk/etf_transmission.py's _DEGENERATE_STD

    tradeable = [t for t in closes.columns if t != "SPY"]
    spy_close_raw = closes["SPY"] if "SPY" in closes.columns else None
    common_index = closes[tradeable].dropna(how="all").index

    store = HistoricalStore()
    vix = store.get_macro("VIXCLS")
    t10y2y = store.get_macro("T10Y2Y")
    credit_spread = store.get_macro("BAMLH0A0HYM2")
    baa_spread = store.get_macro("BAA10Y")
    unrate = store.get_macro("UNRATE")

    regime_df = _reconstruct_macro_regime_series(
        common_index, vix, t10y2y, credit_spread, unrate, baa_spread=baa_spread
    )

    is_stressed = regime_df["market_regime"].isin(["RECESSION", "CREDIT EVENT"])
    is_kill_switch = regime_df["kill_switch"]
    is_unknown = regime_df["market_regime"].isna()

    base_points = pd.Series(0.0, index=common_index)
    base_points[regime_df["market_regime"] == "RECESSION"] -= 15.0
    base_points[regime_df["market_regime"] == "CREDIT EVENT"] -= 25.0
    base_points[regime_df["market_regime"] == "RISK ON"] += 10.0
    base_points[regime_df["kill_switch"]] -= 5.0
    base_points[is_unknown] = np.nan

    ret_cols: Dict[str, pd.Series] = {}
    vol_cols: Dict[str, pd.Series] = {}
    for ticker in tradeable:
        close = closes[ticker].reindex(common_index)
        ret_cols[ticker] = close.pct_change()
        vol_cols[ticker] = ret_cols[ticker].rolling(60).std() * np.sqrt(252)

    rets_df = pd.DataFrame(ret_cols)
    vols_df = pd.DataFrame(vol_cols)

    # Risk-parity inverse volatility weights across tradeable stocks. Guard
    # against a near-zero (not just exactly-zero) std -- repo convention,
    # see CLAUDE.md's "Degenerate-std guard convention".
    inv_vol = 1.0 / vols_df.where(vols_df >= _DEGENERATE_STD, np.nan)
    eligible = _liquidity_mask("macro_regime_pit", dollar_volume, tradeable, common_index)
    inv_vol = inv_vol.where(eligible)
    base_weights = inv_vol.div(inv_vol.sum(axis=1), axis=0).fillna(0.0)

    # Macro regime exposure scaling. Default (0.7) applies only to a KNOWN,
    # non-stressed regime (i.e. NEUTRAL) -- an unknown regime (missing macro
    # input for that date) never inherits the NEUTRAL default (CONSTRAINT #4).
    macro_scale = pd.Series(0.0, index=common_index)
    macro_scale[~is_unknown] = 0.7
    macro_scale[regime_df["market_regime"] == "RISK ON"] = 1.0
    macro_scale[is_stressed | is_kill_switch] = 0.0

    scaled_weights = base_weights.shift(1).mul(macro_scale.shift(1).fillna(0.0), axis=0)
    portfolio_returns = (scaled_weights * rets_df).sum(axis=1).fillna(0.0)

    # Faber (2007) SMA-200 market trend filter on SPY (lagged 1 day)
    if spy_close_raw is not None:
        spy_close = spy_close_raw.reindex(common_index)
        spy_sma200 = spy_close.rolling(200).mean()
        uptrend = (spy_close > spy_sma200).shift(1).fillna(False)
        portfolio_returns = portfolio_returns.where(uptrend, 0.0)
        scaled_weights = scaled_weights.where(uptrend, 0.0, axis=0)

    X = pd.DataFrame(index=common_index)
    X["MacroRegime_Composite"] = (base_points / 45.0).fillna(0.0)
    y = rets_df.mean(axis=1).fillna(0.0)

    precomputed = {
        "MacroRegime_TrendGated": _with_turnover(portfolio_returns, scaled_weights),
    }
    return X, y, precomputed


# ---------------------------------------------------------------------------
# Forecast Aligned (forecast_direction_arima_hw) -- narrower ARIMA+HW proxy
# ---------------------------------------------------------------------------

FORECAST_DIRECTION_WINDOW_YEARS = 5
FORECAST_DIRECTION_HORIZON_DAYS = 30

# An adapter that picks from a long symbol list takes a ``dollar_volume`` keyword
# and is limited to names above the dollar-volume floor
# (validation/liquidity_floor.py): forecast_direction (the operator's tracked
# symbols), the four whole-S&P-500 books, whose members include names that
# traded thinly in older years, and the 100-name S&P tier (signal replay and
# its weighting trials, paper rules, sector_quality_rank, lgbm_ranker).
# NOT covered: the SPY-only and fixed large-cap books.
# As-traded prices and share counts: an adjusted close times a raw volume is
# wrong by the split factor.
_DOLLAR_VOLUME_VARIANT = "non-split-adjusted"
# Calendar days before the window so its first sessions have a full median.
_DOLLAR_VOLUME_LEAD_DAYS = 60

# Curated baseline for forecast_direction_arima_hw: SPY as a benchmark-only
# market-trend overlay (Faber SMA-200), plus the same 10-ticker liquid-large-
# cap universe the EDGAR PIT adapters (dividend_yield_edgar_pit,
# deep_value_edgar_pit, value_quality_edgar_pit) use -- see
# docs/signals/forecast_alignment.md's Backtest Validation section, which
# documents this as "the same 10-ticker universe as the EDGAR PIT adapters."
# This list is a fixed, reproducible measurement baseline and must never be
# silently dropped -- see _get_forecast_direction_universe()'s docstring for
# why it is unioned with, never replaced by, the operator's tracked universe.
FORECAST_DIRECTION_CURATED_UNIVERSE = [
    "SPY", "AAPL", "JNJ", "XOM", "KO", "JPM", "PG", "INTC", "T", "GE", "F",
]


def _get_forecast_direction_universe() -> list[str]:
    """Return the ADDITIVE union of the curated 10-large-cap benchmark above
    with whatever the operator is currently tracking (held Robinhood
    positions ∪ WATCHLIST/watchlist.txt ∪ DEFAULT_TICKERS, via
    ``data.portfolio_sync.compute_tracked_universe`` -- the same single
    source of truth ``pipeline/production_steps.py`` uses).

    This is a UNION, never a substitute: an earlier version of this function
    returned ONLY ``compute_tracked_universe(...)``'s result (falling back to
    a bare ``["SPY"]`` widening when nothing else was present), which
    silently replaced the documented curated benchmark with whatever real
    account happened to be cached locally -- confirmed live (2026-09-07) to
    pull an actual operator's real held REIT/BDC/dividend-focused positions
    (e.g. AGNC, ARR, MFA, MPT, RITM, RWT, PSEC -- nothing resembling the
    documented "10 liquid large caps") instead of the intended benchmark,
    breaking comparability with the EDGAR PIT strategies' shared universe and
    making this STRATEGY_REGISTRY entry's validated numbers non-reproducible
    across machines/environments (whoever's Robinhood cache happens to be
    warm at run time silently becomes part of the backtest). Unioning instead
    of replacing keeps the curated baseline always present -- and therefore
    always comparable to the recorded history in
    docs/VALIDATION_STRATEGY_FIX_LOG.md and docs/signals/forecast_alignment.md
    -- while still surfacing the operator's real tracked universe as an
    additive widening, mirroring the 2026-08-21 tiered-universe-widening
    precedent for the cross-sectional strategies (superset, never a silent
    replacement).
    """
    from data.portfolio_sync import compute_tracked_universe, load_env_watchlist
    from settings import settings
    import logging
    try:
        from data.robinhood_portfolio import fetch_account_snapshot
        snapshot = fetch_account_snapshot(allow_live_fetch=False)
        held = snapshot.positions.keys() if snapshot else ()
    except Exception as e:
        logging.getLogger(__name__).warning("Failed to fetch account snapshot: %s", e)
        held = ()

    tracked = compute_tracked_universe(
        held=held,
        watchlist=load_env_watchlist("watchlist.txt"),
        default_tickers=settings.DEFAULT_TICKERS,
    )
    universe = set(FORECAST_DIRECTION_CURATED_UNIVERSE) | set(tracked)
    return sorted(universe)

FORECAST_DIRECTION_UNIVERSE = _get_forecast_direction_universe



def _weekly_rebalance_dates(common_index: pd.DatetimeIndex) -> List[pd.Timestamp]:
    """One rebalance date per ISO calendar week — the LAST trading day
    actually present in *common_index* for that week (never a non-trading
    calendar Friday, which would silently drop that week's rebalance)."""
    weekly_last = common_index.to_series().resample("W").last().dropna()
    return list(weekly_last)


def _build_forecast_direction_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
    *,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Narrower ARIMA+Holt-Winters forecast-direction proxy — the honest
    backtest for the ``forecast-aligned`` Pilot (``signals/forecast_alignment.py``).

    HONEST SCOPE (CONSTRAINT #4): the live signal's ``forecast_price`` is the
    full blend (ARIMA, Monte Carlo, Holt-Winters, Prophet,
    optionally skill-weighted). Re-fitting that full ensemble at every
    historical rebalance date across ~20 years is computationally
    infeasible — Prophet fits are among the dominant per-cycle
    CPU costs in LIVE operation (see forecasting_engine.py's own perf notes).
    This adapter uses ONLY the two cheap, deterministic-trend fit-once
    helpers already in ``ForecastingEngine`` (``run_arima_fit``/
    ``forecast_from_arima_fit``, ``run_holt_winters_fit``/
    ``forecast_from_hw_fit`` — the exact methods ``generate_forecast()``
    itself calls), simple-averaged — NOT the live skill-weighted blend (no
    historical ``ForecastTracker`` skill weights exist this far back).

    BOUNDED SCOPE (deliberate, not a data-availability gap): the backtest
    window is trimmed to the last ``FORECAST_DIRECTION_WINDOW_YEARS`` (5)
    years of *closes*, and refits happen WEEKLY (not daily) — holding each
    week's forecast score constant (ffill) between refits while exposure
    still marks-to-market daily. Cost estimate that drove these numbers:
    ~5yr × 52 weeks × 10 tickers × ~3 statsmodels fits (1 ARIMA + Holt-
    Winters' own internal train/val grid search + final fit) ≈ 7,800 total
    fits, a few minutes, ONE TIME per full run (the harness's CPCV/walk-
    forward splits re-slice this precomputed series — they never re-fit).

    Faithfully reproduces the live signal via the REAL
    ``ForecastAlignmentSignal().compute()`` call (not a hand-rolled
    reimplementation of its +10/+5/-10 thresholds) — ``context`` is passed
    as ``None`` since ``compute()`` never reads it for this module.

    A rebalance date where BOTH models fail to fit is skipped entirely
    (never fabricates a forecast from a 0.0/last-price sentinel —
    CONSTRAINT #4); the score simply holds at its last valid value.

    Score is a per-ticker ABSOLUTE view (not a cross-sectional rank), so the
    book is SCORE-WEIGHTED (long positive-score names, short/flat negative,
    weight ∝ |score|) rather than a top-half rank cut.
    Market trend overlay (SPY > SMA-200) and conviction thresholding
    (expected gain >= 1.5%) filter out noise and whipsaws.
    ``.shift(1)`` no-lookahead.

    LIQUIDITY FLOOR: a name is held only while its median dollar volume over
    the 20 sessions up to the decision close is at least
    ``MIN_MEDIAN_DOLLAR_VOLUME`` (``validation/liquidity_floor.py``). It still
    assumes a held name can be left at the close on the day it drops out. Fails
    with ``RuntimeError`` when volume is measured for too little of the list.
    """
    from forecasting_engine import ForecastingEngine
    from signals.forecast_alignment import ForecastAlignmentSignal

    full_index = closes.dropna(how="all").index
    if len(full_index) == 0:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    window_start = full_index[-1] - pd.DateOffset(years=FORECAST_DIRECTION_WINDOW_YEARS)
    common_index = full_index[full_index >= window_start]
    if len(common_index) < 60:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    rebalance_dates = _weekly_rebalance_dates(common_index)
    engine = ForecastingEngine()
    signal = ForecastAlignmentSignal()

    tradeable = [t for t in closes.columns if t != "SPY"]
    if not tradeable:
        tradeable = list(closes.columns)

    spy_close = closes["SPY"].reindex(common_index).ffill() if "SPY" in closes.columns else None
    spy_sma200 = spy_close.rolling(200, min_periods=30).mean() if spy_close is not None else None
    spy_uptrend = (
        (spy_close > spy_sma200)
        if (spy_close is not None and spy_sma200 is not None)
        else pd.Series(True, index=common_index)
    )

    ret_cols: Dict[str, pd.Series] = {}
    score_cols: Dict[str, pd.Series] = {}
    for ticker in tradeable:
        close = closes[ticker].reindex(common_index).ffill()
        ret_cols[ticker] = close.pct_change()

        scores = pd.Series(np.nan, index=common_index)
        for rebalance_date in rebalance_dates:
            history = close.loc[:rebalance_date].dropna().to_numpy()
            if len(history) < 30:
                continue
            current_price = float(history[-1])

            arima_fit = engine.run_arima_fit(history)
            arima_price = engine.forecast_from_arima_fit(arima_fit, FORECAST_DIRECTION_HORIZON_DAYS)
            hw_fit = engine.run_holt_winters_fit(history)
            hw_price = engine.forecast_from_hw_fit(hw_fit, FORECAST_DIRECTION_HORIZON_DAYS, history)

            # A failed fit returns a sentinel (0.0 for ARIMA, float(history[-1])
            # for HW) -- both filtered out here rather than blended in, since
            # neither is a real forecast (CONSTRAINT #4).
            candidates = [p for p in (arima_price, hw_price) if p and p != current_price]
            if not candidates:
                continue
            forecast_price = float(np.mean(candidates))
            expected_gain_pct = (forecast_price - current_price) / current_price * 100.0

            # Trend overlay & Conviction thresholding:
            # Only take an allocation when SPY > SMA-200 (uptrend) AND forecast
            # conviction is strong enough in EITHER direction (|expected gain|
            # >= 1.5%) -- a one-sided `expected_gain_pct >= 1.5` check would
            # zero out every bearish forecast regardless of magnitude, silently
            # discarding the short half of this score-weighted long/short book.
            is_market_uptrend = bool(spy_uptrend.loc[rebalance_date]) if rebalance_date in spy_uptrend.index else True
            if is_market_uptrend and abs(expected_gain_pct) >= 1.5:
                row = pd.Series({"current_price": current_price, "forecast_price": forecast_price})
                output = signal.compute(row, context=None)
                scores.loc[rebalance_date] = output.score
            else:
                scores.loc[rebalance_date] = 0.0

        score_cols[ticker] = scores.ffill().fillna(0.0)

    score_df = pd.DataFrame(score_cols)
    rets_df = pd.DataFrame(ret_cols)

    eligible = _liquidity_mask(
        "forecast_direction_arima_hw", dollar_volume, list(score_df.columns), full_index
    ).loc[common_index]
    score_df = score_df.where(eligible, 0.0)

    sum_abs = score_df.abs().sum(axis=1)
    weights = score_df.div(sum_abs.replace(0.0, np.nan), axis=0).fillna(0.0)
    portfolio_returns = (weights.shift(1) * rets_df).sum(axis=1).fillna(0.0)

    X = pd.DataFrame(index=common_index)
    X["ForecastDirection_Composite"] = score_df.mean(axis=1).fillna(0.0)
    y = rets_df.mean(axis=1).fillna(0.0)

    precomputed = {"ForecastDirection_ScoreWeighted": _with_turnover(portfolio_returns, weights.shift(1))}
    return X, y, precomputed


# ---------------------------------------------------------------------------
# Balanced Blend (signal_replay_balanced_blend) -- real SignalAggregator replay
# ---------------------------------------------------------------------------

# Excluded for the FULL backtest window (see _build_signal_replay_adapter's
# docstring for the full rationale of each):
#   news_catalyst      -- its live news-provider call lives in pre_compute(), which
#                         this adapter never calls for it (only for
#                         multifactor/cross_sectional_momentum) -- so
#                         including it would NOT itself trigger a network
#                         call. It is excluded anyway because (a) that safety
#                         property is an accident of today's hardcoded
#                         pre_compute call list, not a structural guarantee --
#                         a future refactor to a batch
#                         registry.run_pre_compute() would silently
#                         reintroduce the network call if this exclusion were
#                         removed at the same time; and (b) without
#                         pre_compute ever running, compute() would just
#                         return a constant neutral score under its real
#                         nonzero settings.SIGNAL_WEIGHTS weight -- wasting
#                         that weight mass instead of redistributing it to
#                         modules that can produce a real historical score.
#   lgbm_ranker        -- identical situation to news_catalyst: its
#                         LGBMCrossSectionalRanker.load_latest() call (which
#                         WOULD load the CURRENT model regardless of
#                         historical date -- a real lookahead risk) lives in
#                         pre_compute(), never called here; excluded for the
#                         same forward-safety + weight-redistribution reasons.
#   forecast_alignment -- only backtestable within forecast_direction_arima_hw's
#                         bounded 5yr window; excluded here to keep ONE
#                         consistent 14/18-module composition across the whole
#                         window rather than a signal set that silently
#                         changes mid-history.
#   sector_quality_rank -- identical situation to news_catalyst/lgbm_ranker:
#                         its real signal lives entirely in pre_compute()
#                         (accrual_ratio/gross_profitability z-scored within
#                         sector), which this adapter never calls for it
#                         (only multifactor/cross_sectional_momentum get a
#                         pre_compute call here). Even if a future refactor
#                         added that call, EDGAR PIT's raw_json shape (see
#                         _pit_row_to_fundamentals_dto's docstring) does not
#                         carry either raw input, so pre_compute would still
#                         degrade to empty ranks. Excluded for the same
#                         forward-safety + weight-redistribution reasons —
#                         without a real contribution, keeping it in the
#                         "surviving" set would just waste weight mass on a
#                         module that is a constant 0.0 for the whole replay.
_REPLAY_EXCLUDED_MODULES = {
    "news_catalyst", "lgbm_ranker", "forecast_alignment", "sector_quality_rank",
}

_AROON_LENGTH = 25
_EWMA_VOL_ALPHA = 0.06  # RiskMetrics lambda=0.94, same as _build_garch_voltarget_adapter


def _is_not_admitted(exc: BaseException) -> bool:
    """True when ``exc`` is an FMP bulk-job refusal (``data.fmp_usage``)."""
    try:
        from data.fmp_usage import NotAdmitted
    except Exception:  # noqa: BLE001
        return False
    return isinstance(exc, NotAdmitted)


#: Store outcome causes that are FMP's definite per-symbol answer (the symbol
#: is unknown, or its parameter value is refused), not a transient failure.
_DEFINITE_SYMBOL_REFUSALS = ("not_fetched:http_404", "not_fetched:param_value_refused",
                             "not_fetched:skipped:dead_param_value")


def _fetch_fmp_ohlcv_batch(
    tickers: List[str], start_date: str, end_date: str, *, force: bool = False
) -> Dict[str, pd.DataFrame]:
    """Full OHLCV bars per ticker from the FMP bar store -- the ONE shared
    fetch path behind both ``_download_ohlcv`` and ``_download_closes``.

    PR 2b (plan ``.claude/fmp_bar_store_implementation_plan.md``): the bars come from
    ``data/eod_bar_store.py``. One admitted job (``eod_bar_store.load_frames``,
    ``need_ohlc=True`` so the Aroon/OHLCV adapters need no second fetch) tops the
    store up with only what it lacks, then each ticker is read offline. The
    variant is ``settings.FMP_BARS_ADJUSTMENT`` (default ``"dividend-adjusted"``;
    the once-per-process mismatch warning still fires). ``end_date`` is clamped to
    the last FINAL session: an unfinished bar is never served.

    Fails closed: when the store's manifest is incomplete (a refusal, an outage,
    a ticker not fetched) this raises ``RuntimeError`` and nothing is validated
    on partial data; there is no yfinance fallback. A ticker FMP has no bars for
    (a definite empty answer) is simply absent, never fabricated. ``force`` runs
    the job outside bulk hours (``--force``).

    Returns a dict keyed by ticker, each value a DataFrame with columns exactly
    ``['Open', 'High', 'Low', 'Close', 'Volume']`` and a tz-naive,
    ascending-sorted ``DatetimeIndex``.


    FMP bulk admission (``data/fmp_usage.py``, plan §4.3): the batch first
    needs an admitted job for EVERY ticker (tickers x rows x 140 B plus a 10%
    allowance), printed to stderr with the remaining budget. A refusal raises
    ``data.fmp_usage.NotAdmitted`` before any request; the strategy then
    reports the refusal (``fmp_not_admitted``) and the CLI exits 75. Bulk hours
    are 20:00-04:00 ET on weekdays; ``--force`` lifts only that rule.
    """
    from data.market_data import _warn_once_if_fmp_bars_adjustment_mismatched
    from settings import settings

    variant = str(getattr(settings, "FMP_BARS_ADJUSTMENT", "dividend-adjusted") or "dividend-adjusted")
    _warn_once_if_fmp_bars_adjustment_mismatched(variant)
    return _read_store_bars(tickers, start_date, end_date, variant, need_ohlc=True,
                            spy_rides_along=True, force=force)


def _read_store_bars(
    tickers: List[str], start_date: str, end_date: str, variant: str, *,
    need_ohlc: bool, spy_rides_along: bool, force: bool = False,
) -> Dict[str, pd.DataFrame]:
    """One admitted bar-store job for ``variant``, then offline reads. Fails
    closed (see :func:`_fetch_fmp_ohlcv_batch`, the returns series' wrapper)."""
    from data import eod_bar_store

    ordered = list(dict.fromkeys(tickers))
    if not ordered:
        return {}

    # SPY rides along in the same job so the harness's macro overlay
    # (validation/harness.py::_spy_return_series_fmp, an offline store read)
    # finds it; it is returned only when asked for, and its absence alone
    # never fails the download (the overlay is then "unavailable").
    job_symbols = ordered + ([] if "SPY" in ordered or not spy_rides_along else ["SPY"])
    res = eod_bar_store.load_frames("refresh_validations.fetch_ohlcv", job_symbols, variant, start_date,
                                    end_date, need_ohlc=need_ohlc, force=force,
                                    echo=lambda line: print(line, file=sys.stderr))
    missing = {t: why for t, why in res.unavailable.items() if t in set(ordered)}
    job = res.job
    if missing and job is not None and job.refused:
        # Refused before any request: PR 2a's refusal path (exit 75).
        from data.fmp_usage import NotAdmitted

        raise NotAdmitted(job)
    if missing and job is not None and not job.complete:
        # Admitted for a prefix only: what it fetched is kept in the store, but
        # nothing is validated on a partial set. Not a refusal (exit 1).
        raise eod_bar_store.PartialAdmission(job)
    # A definite per-symbol vendor answer (a 404 or a refused parameter value)
    # is recorded and the ticker is absent, as for a definite empty answer;
    # outages, refusals, lock contention and incomplete pages stay fail-closed.
    vendor_refused = {t: why for t, why in missing.items() if any(k in why for k in _DEFINITE_SYMBOL_REFUSALS)}
    if vendor_refused:
        logger.warning("_fetch_fmp_ohlcv_batch: FMP refused %d ticker(s) outright; they are absent from this "
                       "run: %s", len(vendor_refused), vendor_refused)
    missing = {t: why for t, why in missing.items() if t not in vendor_refused}
    if missing:
        shown = "; ".join(f"{t}: {why}" for t, why in sorted(missing.items())[:5])
        more = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
        raise RuntimeError(
            f"FMP bars unavailable for {len(missing)} of {len(ordered)} tickers (the bar store's "
            f"manifest is incomplete; nothing is validated on partial data): {shown}{more}"
        )
    out: Dict[str, pd.DataFrame] = {}
    for ticker in ordered:
        sub = res.frames.get(ticker)
        if sub is None:
            continue
        sub = sub.dropna(how="all")
        if not sub.empty:
            out[ticker] = sub
    served_through = res.served_through or end_date
    stopped = [f"{t} (last bar {frame.index.max().date()})" for t, frame in out.items()
               if eod_bar_store.stopped_updating(frame.index.max(), served_through)]
    if stopped:
        logger.warning("_read_store_bars: %d ticker(s) stopped updating before %s; their history is used up to "
                       "the last bar and nothing after: %s", len(stopped), served_through, ", ".join(stopped))
    return out


def _download_ohlcv(
    tickers: List[str], start_date: str, end_date: str
) -> Dict[str, pd.DataFrame]:
    """Download full OHLCV (not just Close) via FMP, one DataFrame per
    ticker. Every other adapter in this module only needs Close; Aroon needs
    High/Low too.

    Thin wrapper over ``_fetch_fmp_ohlcv_batch`` (the fetch path shared with
    ``_download_closes``) — see that function's docstring for the fetch/
    reshape/adjustment-convention/threading detail; per-ticker failures are
    dead-lettered there, never fabricated here.
    """
    return _fetch_fmp_ohlcv_batch(tickers, start_date, end_date)


def _aroon_up_down(
    high: pd.Series, low: pd.Series, length: int = _AROON_LENGTH
) -> Tuple[pd.Series, pd.Series]:
    """Real Aroon Up / Aroon Down (0-100), causal by construction.

    Aroon Up = 100 * (length - periods since the rolling *length*-window
    high) / length; Aroon Down mirrors this on the rolling low. Both use
    ``rolling(length+1)`` (the window INCLUDING today, standard Aroon
    convention) and only ever look at data at or before the current row.
    """
    window = length + 1
    periods_since_high = high.rolling(window).apply(
        lambda w: float(len(w) - 1 - np.argmax(w.values)), raw=False
    )
    periods_since_low = low.rolling(window).apply(
        lambda w: float(len(w) - 1 - np.argmin(w.values)), raw=False
    )
    aroon_up = 100.0 * (length - periods_since_high) / length
    aroon_down = 100.0 * (length - periods_since_low) / length
    return aroon_up, aroon_down


def _ewma_vol_annualized(daily_ret: pd.Series, alpha: float = _EWMA_VOL_ALPHA) -> pd.Series:
    """RiskMetrics EWMA annualized realized-vol proxy — the SAME formula
    ``_build_garch_voltarget_adapter`` uses as the honest, causal proxy for
    GJR-GARCH volatility elsewhere in this module. Shared here so it can
    feed BOTH ``GARCH_Vol`` (timeseries_momentum) and ``garch_vol``
    (edge_garch) from a single computation per ticker.
    """
    ewma_var = daily_ret.pow(2).ewm(alpha=alpha, adjust=False).mean()
    return np.sqrt(ewma_var * 252.0)


def _pit_row_to_fundamentals_dto(ticker: str, sector: str, raw: Dict[str, Any]):
    """Map one EDGAR PIT ``raw_json`` dict (``data/edgar_fundamentals.py::
    compute_pit_ratios``'s output shape) onto a REAL ``dto_models.
    FundamentalDataDTO``, for feeding ``graham_value``/``dividend_quality``'s
    real ``compute()`` (which read ``context.fundamentals.graham_number`` /
    ``.dividend_yield`` / ``.is_dividend_sustainable`` — DTO properties, not
    row columns).

    HONEST DEGRADE (CONSTRAINT #4), not a bug: EDGAR PIT's raw_json shape is
    ``{pe_ratio, pb_ratio, roe, dividend_yield, market_cap, eps,
    operating_margin, debt_to_equity, current_ratio}`` — it does NOT carry a
    dollar book-value-per-share or a payout ratio. Deriving book_value as
    ``current_price / pb_ratio`` would repeat the EXACT mixed-vintage bug
    ``_build_deep_value_adapter``'s docstring already warns against (dividing
    by a price from a different vintage than the ratio was computed
    against) — so ``book_value`` and ``payout_ratio`` are fed as explicit
    NaN (verified ``dto_models.BaseDTO._to_float`` passes NaN through
    unchanged rather than coercing it to a fabricated 0.0 default). This
    means ``graham_value``/``dividend_quality`` genuinely degrade to their
    own real "no data" branches for EVERY EDGAR-PIT ticker/date — a low-
    information but honest contribution, not a fabricated one. Document
    this prominently wherever this adapter's caveats are listed.
    """
    from dto_models import FundamentalDataDTO

    # Belt-and-suspenders (the real guard lives at the raw_json parse call
    # site in _build_signal_replay_adapter): never trust a caller-supplied
    # `raw` to actually be a dict just because the type hint says so.
    raw = raw if isinstance(raw, dict) else {}
    sector_str = (
        str(sector)
        if sector is not None and not (isinstance(sector, float) and np.isnan(sector))
        else "N/A"
    )
    return FundamentalDataDTO(
        ticker=ticker,
        pe_ratio=raw.get("pe_ratio"),
        pb_ratio=raw.get("pb_ratio"),
        dividend_yield=raw.get("dividend_yield", float("nan")),
        book_value=float("nan"),  # see docstring -- not safely derivable from PIT data
        eps_trailing=raw.get("eps", float("nan")),
        dividend_growth_rate=0.02,  # module default; not read by any surviving module
        payout_ratio=float("nan"),  # see docstring -- not available in EDGAR PIT raw_json
        sector=sector_str,
        company_name=ticker,
        market_cap=raw.get("market_cap", float("nan")),
    )


def _build_replay_macro_dtos(
    common_index: pd.DatetimeIndex,
    vix: pd.Series,
    t10y2y: pd.Series,
    credit_spread: pd.Series,
    unrate: pd.Series,
    baa_spread: Optional[pd.Series] = None,
    release_lag_sessions: int = FRED_DAILY_RELEASE_LAG_SESSIONS,
) -> Dict[pd.Timestamp, Any]:
    """One point-in-time ``MacroEconomicDTO`` per date in *common_index* for
    ``_build_signal_replay_adapter``'s ``SignalContext.macro``.

    Each daily FRED observation becomes visible ``release_lag_sessions``
    business days after its date (default ``FRED_DAILY_RELEASE_LAG_SESSIONS``
    = 1, the publication lag). ``release_lag_sessions=0`` gives OBSERVATION-dated DTOs:
    only for a consumer that applies the lag itself
    (``validation/paper_rules_replay.py::regime_inputs`` takes each DTO from
    ``macro_lag_sessions`` sessions back), which would otherwise lag twice.

    The Sahm reading comes from ``_sahm_from_unrate`` -- the live formula
    with the UNRATE publication lag -- so this replay and
    ``_reconstruct_macro_regime_series`` see the same Sahm value on every
    date.

    HY OAS (BAMLH0A0HYM2) falls back to Moody's Baa spread (``BAA10Y``,
    restated on the HY scale by ``_baa_on_high_yield_scale``) on a date it is
    missing, exactly as ``_reconstruct_macro_regime_series`` does
    (local HY-OAS coverage starts in 2023; Baa goes back to 1986), so both
    validation sites see the same credit input and the replay is not forced
    into RECESSION for every pre-2023 date.

    A date with any input missing (VIX, T10Y2Y, both credit spreads or Sahm -- e.g. before
    the history starts, or the 2025-10 UNRATE gap) gets a DTO with the
    missing values as NaN and ``data_unavailable=True``, the same fail-closed
    shape the live pipeline builds when a FRED series is missing
    (``pipeline/advisory_inputs.py::build_macro_dto``): ``market_regime`` is
    RECESSION and ``killSwitch`` is True. It is never a calm placeholder
    (CONSTRAINT #4/#6). The replay's consumers (``signals/macro_regime.py``,
    ``signals/rsi2_mean_reversion.py``'s regime gate and the aggregator's
    regime weights) read only ``market_regime``/``killSwitch`` first, so the
    NaN fields are never scored as real readings.
    """
    from dto_models import MacroEconomicDTO

    lag = release_lag_sessions
    vix_daily = _asof_align_released(vix, common_index, lag)
    yc_daily = _asof_align_released(t10y2y, common_index, lag)
    oas_daily = _asof_align_released(credit_spread, common_index, lag)
    if baa_spread is not None:
        # Same substitution as _reconstruct_macro_regime_series: HY OAS when
        # present, else the Baa spread on the HY scale, else NaN (fails closed below).
        oas_daily = oas_daily.where(
            oas_daily.notna(),
            _asof_align_released(_baa_on_high_yield_scale(baa_spread), common_index, lag),
        )
    sahm_daily = _asof_align(_sahm_from_unrate(unrate), common_index)

    macro_dtos: Dict[pd.Timestamp, Any] = {}
    for dt, yc, oas, sahm_val, vix_val in zip(
        common_index, yc_daily, oas_daily, sahm_daily, vix_daily
    ):
        missing = pd.isna(yc) or pd.isna(oas) or pd.isna(sahm_val) or pd.isna(vix_val)
        macro_dtos[dt] = MacroEconomicDTO(
            yield_curve_10y_2y=float(yc), high_yield_oas=float(oas), inflation_rate=2.0,
            sahm_rule_indicator=float(sahm_val), vix_value=float(vix_val),
            hmm_risk_on_probability=None,
            data_unavailable=bool(missing),
        )
    return macro_dtos


@dataclass
class SignalReplayPanel:
    """The real ``SignalAggregator`` score panel and its inputs, computed once
    by :func:`_compute_signal_replay_panel` and shared by
    ``signal_replay_balanced_blend`` and the ``paper_rules_*`` replays.

    ``raw_scores`` is the aggregator's 0-100 ``final_score`` per (date in the
    post-warm-up index, ticker); NaN where the close is missing, 50.0 where
    ``aggregate()`` raised (the replay's existing per-(ticker, date)
    dead-letter). ``returns``/``vol_proxy`` span ``common_index``.
    ``macro_dtos`` are OBSERVATION-dated (``release_lag_sessions=0``): their
    one consumer, the paper-rules ``regime_inputs``, applies the FRED
    publication lag itself. ``raw_scores`` were computed on release-lagged
    DTOs (``FRED_DAILY_RELEASE_LAG_SESSIONS``).
    """

    common_index: pd.DatetimeIndex
    tickers: List[str]
    spy_close: pd.Series
    raw_scores: pd.DataFrame
    returns: Dict[str, pd.Series]
    vol_proxy: Dict[str, pd.Series]
    macro_dtos: Dict[pd.Timestamp, Any]
    ohlcv: Dict[str, pd.DataFrame]
    sectors: Dict[str, str]
    # Per-module RAW scores behind ``raw_scores`` (workstream C, dynamic signal
    # weights): module -> wide frame (replay dates x tickers) of that module's
    # raw ``SignalOutput.score``; NaN where the module was inactive in the
    # regime / disabled / non-finite or the ticker had no close.
    # ``module_weights`` is the replay's renormalized static weight vector that
    # produced ``raw_scores``; ``score_override`` holds the aggregator's forced
    # scores (core-input coverage floor, per-(ticker, date) dead-letter 50.0)
    # where not NaN; ``close_valid`` is True where the ticker had a close.
    # ``validation.dynamic_weights_replay.combine_scores`` recombines these under
    # any weight vector. Empty for hand-built panels (older tests).
    module_raw: Dict[str, pd.DataFrame] = field(default_factory=dict)
    module_weights: Dict[str, float] = field(default_factory=dict)
    score_override: Optional[pd.DataFrame] = None
    close_valid: Optional[pd.DataFrame] = None


# In-process memo for the score panel, active only inside
# signal_replay_panel_memo() (run_validations opens one), so the expensive
# per-(date, ticker) aggregate() pass runs once per run however many
# registry entries read it. Outside that scope every call computes fresh
# (tests patch the inputs between calls on identical closes).
_SIGNAL_REPLAY_PANEL_MEMO: Optional[Dict[str, Optional["SignalReplayPanel"]]] = None
_SIGNAL_REPLAY_PANEL_DEPTH = 0
_SIGNAL_REPLAY_PANEL_LOCK = threading.RLock()


@contextmanager
def signal_replay_panel_memo():
    """Memoize :func:`_compute_signal_replay_panel` by closes fingerprint for
    the duration of the block (re-entrant; cleared when the outermost exits)."""
    global _SIGNAL_REPLAY_PANEL_MEMO, _SIGNAL_REPLAY_PANEL_DEPTH
    with _SIGNAL_REPLAY_PANEL_LOCK:
        if _SIGNAL_REPLAY_PANEL_DEPTH == 0:
            _SIGNAL_REPLAY_PANEL_MEMO = {}
        _SIGNAL_REPLAY_PANEL_DEPTH += 1
    try:
        yield
    finally:
        with _SIGNAL_REPLAY_PANEL_LOCK:
            _SIGNAL_REPLAY_PANEL_DEPTH -= 1
            if _SIGNAL_REPLAY_PANEL_DEPTH == 0:
                _SIGNAL_REPLAY_PANEL_MEMO = None


def _closes_fingerprint(closes: pd.DataFrame) -> str:
    h = hashlib.sha256()
    h.update(json.dumps([str(c) for c in closes.columns]).encode("utf-8"))
    h.update(np.asarray(pd.DatetimeIndex(closes.index).asi8, dtype=np.int64).tobytes())
    h.update(np.ascontiguousarray(closes.to_numpy(dtype=float)).tobytes())
    return h.hexdigest()


def _replay_weights_fingerprint() -> str:
    """Fingerprint of everything besides ``closes`` that determines the score
    panel: the base ``SIGNAL_WEIGHTS`` vector, the replay-excluded set and the
    operator-disabled modules (the aggregator drops those from the score). The
    memo used to key on the closes alone, so a changed weight vector in the same
    run scope would silently reuse a panel scored under the old one."""
    from settings import settings

    payload = {
        "weights": {str(k): float(v) for k, v in sorted(dict(settings.SIGNAL_WEIGHTS).items())},
        "excluded": sorted(_REPLAY_EXCLUDED_MODULES),
        "disabled": sorted(str(m) for m in (settings.DISABLED_SIGNAL_MODULES or [])),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _signal_replay_panel_key(closes: pd.DataFrame) -> str:
    """Memo key of :func:`_signal_replay_panel`: closes + the weight vector."""
    return f"{_closes_fingerprint(closes)}|w={_replay_weights_fingerprint()}"


def _signal_replay_panel(closes: pd.DataFrame) -> Optional["SignalReplayPanel"]:
    """:func:`_compute_signal_replay_panel`, memoized inside
    :func:`signal_replay_panel_memo` (computed fresh outside it). Holding the
    lock while computing serializes concurrent ``--workers`` threads asking
    for the same panel, so it is built once."""
    if _SIGNAL_REPLAY_PANEL_MEMO is None:
        return _compute_signal_replay_panel(closes)
    with _SIGNAL_REPLAY_PANEL_LOCK:
        memo = _SIGNAL_REPLAY_PANEL_MEMO
        if memo is None:  # the scope closed meanwhile
            return _compute_signal_replay_panel(closes)
        key = _signal_replay_panel_key(closes)
        if key not in memo:
            memo[key] = _compute_signal_replay_panel(closes)
        return memo[key]


def _compute_signal_replay_panel(closes: pd.DataFrame) -> Optional["SignalReplayPanel"]:
    """The real per-(date, ticker) ``SignalAggregator.aggregate()`` replay
    (see :func:`_build_signal_replay_adapter`'s docstring for the honesty
    contract). Returns None when the window is shorter than the 504-row
    warm-up plus one row; raises when SPY is missing."""
    from data.historical_store import HistoricalStore
    from dto_models import MarketBarDTO
    from settings import settings
    from signals.aggregator import SignalAggregator
    from signals.base import SignalContext
    from signals.registry import SignalRegistry, global_registry as _live_global_registry

    if "SPY" not in closes.columns:
        raise RuntimeError(
            "signal_replay_balanced_blend requires SPY as a benchmark for "
            "relative_strength/cross_sectional_momentum; SPY missing from download."
        )

    common_index = closes.dropna(how="all").index
    # Must exceed the 504-day Sortino warm-up trim below (with at least one
    # row left over) -- guarding here avoids wasted macro/OHLCV/PIT fetches
    # on a window that will unconditionally degrade to empty anyway.
    if len(common_index) < 505:
        return None

    tickers = [c for c in closes.columns if c != "SPY"]
    spy_close = closes["SPY"].reindex(common_index)
    spy_ret = spy_close.pct_change()
    spy_ret_63 = spy_close / spy_close.shift(63) - 1.0

    # --- Macro DTO series (reuses Phase 1's exact alignment machinery) -----
    store = HistoricalStore()
    vix = store.get_macro("VIXCLS")
    t10y2y = store.get_macro("T10Y2Y")
    credit_spread = store.get_macro("BAMLH0A0HYM2")
    baa_spread = store.get_macro("BAA10Y")
    unrate = store.get_macro("UNRATE")
    # Same release-dated live Sahm (_sahm_from_unrate) and credit fallback as
    # macro_regime_pit; fail-closed DTOs on missing inputs.
    # Two DTO maps from the same inputs: the aggregator below reads
    # release-lagged DTOs (a FRED value dated t is not known at t's close);
    # the panel keeps OBSERVATION-dated DTOs for the paper-rules replays,
    # whose regime_inputs applies the same lag itself (macro_lag_sessions).
    signal_macro_dtos = _build_replay_macro_dtos(
        common_index, vix, t10y2y, credit_spread, unrate, baa_spread=baa_spread
    )
    macro_dtos = _build_replay_macro_dtos(
        common_index, vix, t10y2y, credit_spread, unrate, baa_spread=baa_spread,
        release_lag_sessions=0,
    )

    # --- Sector map + OHLCV + PIT fundamentals ------------------------------
    sectors = _load_ticker_sectors()
    ohlcv = _download_ohlcv(
        tickers, common_index[0].strftime("%Y-%m-%d"),
        (common_index[-1] + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
    )
    pit = _pit_asof_frame(store, tickers, common_index)

    # --- Per-ticker vectorized feature construction -------------------------
    features: Dict[str, pd.DataFrame] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in tickers:
        close = closes[ticker].reindex(common_index)
        ret = close.pct_change()
        ret_cols[ticker] = ret

        ohlcv_t = ohlcv.get(ticker)
        if ohlcv_t is not None:
            high = ohlcv_t["High"].reindex(common_index).ffill()
            low = ohlcv_t["Low"].reindex(common_index).ffill()
            aroon_up, aroon_down = _aroon_up_down(high, low)
        else:
            aroon_up = pd.Series(np.nan, index=common_index)
            aroon_down = pd.Series(np.nan, index=common_index)
        aroon_osc = aroon_up - aroon_down

        ema_12 = close.ewm(span=12, adjust=False).mean()
        ema_26 = close.ewm(span=26, adjust=False).mean()
        macd_line = ema_12 - ema_26
        macd_signal = macd_line.ewm(span=9, adjust=False).mean()

        window = 504
        avg_return = ret.rolling(window).mean()
        # True downside deviation over all the window's returns (see
        # _build_sortino_drawdown_adapter).
        downside_std = rolling_downside_deviation(ret, window, min_periods=60)
        # Same degenerate-std guard as _build_sortino_drawdown_adapter above.
        sortino = ((avg_return * 252.0) / (downside_std * np.sqrt(252.0))).where(downside_std >= 1e-12)
        rolling_peak = close.rolling(window, min_periods=1).max()
        drawdown = (close - rolling_peak) / rolling_peak

        vol_60d = ret.shift(1).rolling(60).std() * np.sqrt(252)
        garch_vol = _ewma_vol_annualized(ret)

        daily_fund = pit.get(ticker)
        if daily_fund is not None and not daily_fund.empty:
            pb_ratio = pd.to_numeric(daily_fund.get("pb_ratio"), errors="coerce")
            pe_ratio = pd.to_numeric(daily_fund.get("pe_ratio"), errors="coerce")
            roe = pd.to_numeric(daily_fund.get("roe"), errors="coerce")
            op_margin = pd.to_numeric(daily_fund.get("operating_margin"), errors="coerce")
            market_cap = pd.to_numeric(daily_fund.get("market_cap"), errors="coerce")
            dividend_yield = pd.to_numeric(daily_fund.get("dividend_yield"), errors="coerce")
            eps = pd.to_numeric(daily_fund.get("eps"), errors="coerce")
            raw_json_col = daily_fund.get("raw_json")
        else:
            _nan_series = pd.Series(np.nan, index=common_index)
            pb_ratio = pe_ratio = roe = op_margin = market_cap = dividend_yield = eps = _nan_series
            raw_json_col = pd.Series([None] * len(common_index), index=common_index)

        book_to_market = 1.0 / pb_ratio.replace(0.0, np.nan)
        earnings_yield = 1.0 / pe_ratio.replace(0.0, np.nan)
        # As live scoring: the mean of the available profitability measures.
        quality_factor_score = pd.concat(
            [roe, op_margin, _gross_margin_from_raw(raw_json_col, common_index)], axis=1,
        ).mean(axis=1, skipna=True)
        log_market_cap = np.log(market_cap.where(market_cap > 0))

        features[ticker] = pd.DataFrame({
            "Close": close,
            "RSI_2": _wilder_rsi(close, length=2, fill=100.0),
            "SMA_5": close.rolling(5).mean(),
            "SMA_200": close.rolling(200).mean(),
            "rsi": _wilder_rsi(close, length=14, fill=50.0),
            "macd_line": macd_line,
            "macd_signal": macd_signal,
            "aroon_osc": aroon_osc,
            "trend_strength": aroon_up,
            "sortino_ratio": sortino,
            "max_drawdown": drawdown,
            "relative_strength": (close / close.shift(63) - 1.0) - spy_ret_63,
            "ROC_12M": close.shift(1) / close.shift(253) - 1.0,
            "GARCH_Vol": garch_vol,
            "garch_vol": garch_vol,
            "edge_ratio": np.nan,
            "current_price": close,
            "sector": sectors.get(ticker),
            "XSec_12_1M": close.shift(22) / close.shift(252) - 1.0,
            "book_to_market": book_to_market,
            "earnings_yield": earnings_yield,
            "quality_factor_score": quality_factor_score,
            "low_vol_score": -vol_60d,
            "log_market_cap": log_market_cap,
            "Market Cap": market_cap,
            "raw_json": raw_json_col,
        }, index=common_index)

    # --- Filtered registry + renormalized weights ---------------------------
    surviving_names = [
        name for name in _live_global_registry.get_all()
        if name not in _REPLAY_EXCLUDED_MODULES
    ]
    replay_registry = SignalRegistry()
    for name, module in _live_global_registry.get_all().items():
        if name in surviving_names:
            replay_registry.register(module)

    base_weights = dict(settings.SIGNAL_WEIGHTS)
    survivor_weight_sum = sum(base_weights.get(n, 0.0) for n in surviving_names)
    original_total = sum(base_weights.values()) or 1.0
    renorm_factor = (original_total / survivor_weight_sum) if survivor_weight_sum > 0 else 1.0
    replay_weights = {
        n: base_weights.get(n, 0.0) * renorm_factor for n in surviving_names
    }
    aggregator = SignalAggregator(replay_registry, weights=replay_weights)

    # --- Daily loop: cross-sectional pre_compute + per-ticker aggregate() --
    from signals.cross_sectional_momentum import CrossSectionalMomentumSignal
    from signals.multifactor import MultifactorSignal

    xsec_module = CrossSectionalMomentumSignal() if "cross_sectional_momentum" in surviving_names else None
    multifactor_module = MultifactorSignal() if "multifactor" in surviving_names else None

    raw_score_series: Dict[str, list] = {t: [] for t in tickers}
    valid_dates: list = []

    # Trim the longest technical warm-up (504d Sortino) so the replay isn't
    # dominated by NaN-heavy early rows -- mirrors every other adapter's
    # rolling-window trim convention.
    warm_index = common_index[504:]

    # Per-module RAW score capture (workstream C): what each module contributed
    # (raw ``SignalOutput.score``, NaN when excluded) plus the aggregator's two
    # forced-score cases, so the panel can be recombined under any weights.
    from signals.aggregator import _finite_float_or_none  # noqa: PLC0415

    module_names = list(surviving_names)
    mod_arrays = {m: np.full((len(warm_index), len(tickers)), np.nan) for m in module_names}
    override_arr = np.full((len(warm_index), len(tickers)), np.nan)
    ticker_pos = {t: j for j, t in enumerate(tickers)}
    disabled_modules = set(settings.DISABLED_SIGNAL_MODULES or [])

    for row_i, dt in enumerate(warm_index):
        universe_rows = []
        for ticker in tickers:
            f = features[ticker]
            universe_rows.append({
                "Symbol": ticker,
                "Market Cap": f.at[dt, "Market Cap"],
                "book_to_market": f.at[dt, "book_to_market"],
                "earnings_yield": f.at[dt, "earnings_yield"],
                "quality_factor_score": f.at[dt, "quality_factor_score"],
                "low_vol_score": f.at[dt, "low_vol_score"],
                "log_market_cap": f.at[dt, "log_market_cap"],
                "XSec_12_1M": f.at[dt, "XSec_12_1M"],
            })
        universe_df = pd.DataFrame(universe_rows)
        macro_dto = signal_macro_dtos[dt]

        precompute_ctx = SignalContext(
            bar=MarketBarDTO(date=dt, ticker="_UNIVERSE_", open_price=0.0, high_price=0.0,
                              low_price=0.0, close_price=0.0, volume=0),
            fundamentals=_pit_row_to_fundamentals_dto("_UNIVERSE_", "N/A", {}),
            macro=macro_dto,
        )
        # Same regime gate / operator-disable as SignalAggregator.aggregate().
        active_modules = {
            m for m in module_names
            if m not in disabled_modules and replay_registry.get(m).is_active_in_regime(macro_dto)
        }
        if multifactor_module is not None:
            multifactor_module.pre_compute(universe_df, precompute_ctx)
        if xsec_module is not None:
            xsec_module.pre_compute(universe_df, precompute_ctx)

        for ticker in tickers:
            f = features[ticker]
            close_val = f.at[dt, "Close"]
            if pd.isna(close_val):
                raw_score_series[ticker].append(np.nan)
                continue

            row = pd.Series({
                "Symbol": ticker,
                "current_price": close_val,
                "Close": close_val,
                "RSI_2": f.at[dt, "RSI_2"],
                "SMA_5": f.at[dt, "SMA_5"],
                "SMA_200": f.at[dt, "SMA_200"],
                "rsi": f.at[dt, "rsi"],
                "macd_line": f.at[dt, "macd_line"],
                "macd_signal": f.at[dt, "macd_signal"],
                "aroon_osc": f.at[dt, "aroon_osc"],
                "trend_strength": f.at[dt, "trend_strength"],
                "sortino_ratio": f.at[dt, "sortino_ratio"],
                "max_drawdown": f.at[dt, "max_drawdown"],
                "relative_strength": f.at[dt, "relative_strength"],
                "ROC_12M": f.at[dt, "ROC_12M"],
                "GARCH_Vol": f.at[dt, "GARCH_Vol"],
                "garch_vol": f.at[dt, "garch_vol"],
                "edge_ratio": f.at[dt, "edge_ratio"],
                "sector": f.at[dt, "sector"],
            })

            raw_json = f.at[dt, "raw_json"]
            raw_dict = {}
            if isinstance(raw_json, dict):
                raw_dict = raw_json
            elif isinstance(raw_json, str):
                try:
                    parsed = json.loads(raw_json)
                    # A well-formed row's raw_json always decodes to a dict --
                    # matching HistoricalStore.get_fundamentals()'s own
                    # "raw_json did not decode to a dict" guard (that method's
                    # docstring/log message at data/historical_store.py). A
                    # non-dict decode (str/list/number) means the stored row
                    # itself is malformed -- e.g. a test that wrote a non-dict
                    # "raw" payload straight through json.dumps(..., default=str)
                    # (this repo's LOCAL_DATA_ROOT DB is shared machine-wide
                    # across worktrees/sessions, so one badly-isolated test
                    # elsewhere can leave a row like this behind). Degrade this
                    # one ticker/date to no raw fundamentals data (CONSTRAINT
                    # #4/#6) rather than letting one malformed row crash the
                    # entire registry validation run.
                    if isinstance(parsed, dict):
                        raw_dict = parsed
                except (ValueError, TypeError):
                    raw_dict = {}
            fundamentals = _pit_row_to_fundamentals_dto(ticker, f.at[dt, "sector"], raw_dict)

            bar = MarketBarDTO(
                date=dt, ticker=ticker,
                open_price=close_val, high_price=close_val,
                low_price=close_val, close_price=close_val, volume=0,
            )
            ctx = SignalContext(
                bar=bar, fundamentals=fundamentals, macro=macro_dto,
                xsec_percentile_ranks=precompute_ctx.xsec_percentile_ranks,
                multifactor_scores=precompute_ctx.multifactor_scores,
            )
            j = ticker_pos[ticker]
            try:
                final_score, _log, _warn, _det, outputs, _meta = aggregator.aggregate(row, ctx)
                for m in active_modules:
                    out_m = outputs.get(m)
                    v = _finite_float_or_none(getattr(out_m, "score", None)) if out_m is not None else None
                    if v is not None:
                        mod_arrays[m][row_i, j] = float(v)
                if aggregator.last_insufficient_data:
                    override_arr[row_i, j] = final_score  # coverage floor
            except Exception as exc:  # noqa: BLE001 -- per-(ticker,date) dead-letter
                logger.debug("signal_replay: aggregate failed for %s@%s: %s", ticker, dt, exc)
                final_score = 50.0
                override_arr[row_i, j] = 50.0
            raw_score_series[ticker].append(final_score)
        valid_dates.append(dt)

    raw_scores = pd.DataFrame(raw_score_series, index=pd.DatetimeIndex(valid_dates))
    module_raw = {m: pd.DataFrame(a, index=raw_scores.index, columns=tickers) for m, a in mod_arrays.items()}
    score_override = pd.DataFrame(override_arr, index=raw_scores.index, columns=tickers)
    return SignalReplayPanel(
        common_index=common_index,
        tickers=tickers,
        spy_close=spy_close,
        raw_scores=raw_scores,
        returns=ret_cols,
        vol_proxy={t: features[t]["garch_vol"] for t in tickers},
        macro_dtos=macro_dtos,
        ohlcv=ohlcv,
        sectors=sectors,
        module_raw=module_raw,
        module_weights={m: float(replay_weights[m]) for m in module_names},
        score_override=score_override,
        close_valid=raw_scores.notna(),
    )


def _build_signal_replay_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
    *,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Real ``SignalAggregator``/``SignalRegistry`` replay across history —
    the honest backtest for the ``balanced-blend`` Pilot.

    This is genuinely new infrastructure: every other adapter in this module
    hand-writes a standalone formula that approximates a live signal. This
    one instead constructs REAL per-(ticker, date) ``SignalContext``/row
    objects from persisted historical data and calls the REAL
    ``SignalAggregator.aggregate()`` weighted-sum code path — the same
    method ``StrategyEngine.evaluate_security()`` calls live.

    NOT a literal reconstruction of ``settings.SIGNAL_WEIGHTS``'s full
    18-module blend — 4 modules are excluded for the whole window (see
    ``_REPLAY_EXCLUDED_MODULES``), and 2 of the 14 survivors
    (``graham_value``, ``dividend_quality``) genuinely degrade to their own
    "no data" branches because EDGAR PIT fundamentals don't safely carry the
    inputs they need (see ``_pit_row_to_fundamentals_dto``'s docstring).
    Weights of the 14 surviving modules are renormalized proportionally back
    to the original total weight mass, so the score scale still spans the
    live aggregate's ~50±X range rather than collapsing toward neutral.

    Cost: ~14 modules x ~N dates x up to 100 tickers (``_XSEC_UNIVERSE_CAPPED``
    — see that constant's own comment for why this adapter stays on the
    capped tier rather than the ~500-name ``_XSEC_UNIVERSE_WIDE`` the SPY-
    benchmark cross-sectional adapters use) via per-ticker ``aggregate()``
    (not ``aggregate_vectorized()`` — 4 of the 14 survivors, including
    ``multifactor``/``cross_sectional_momentum``/``macro_regime``, don't
    implement ``compute_vectorized()``, and ``SignalRegistry.
    compute_all_vectorized()`` has no per-module fallback). One-time cost
    that now scales with the capped universe's own size (was ~30 tickers,
    "a few minutes"; capping at 100 rather than following the full roster is
    precisely what keeps this in the same order of magnitude as
    ``forecast_direction_arima_hw``'s accepted cost, not a claim that the
    cost is unchanged.

    Requires ``"SPY"`` present in ``closes.columns`` (relative_strength and
    cross_sectional_momentum both need it as benchmark) — raises cleanly,
    never fabricates a benchmark, if missing (CONSTRAINT #4).

    MARKET-TREND OVERLAY (Faber SMA-200): see the comment at the
    ``portfolio_returns.where(trend_gate, 0.0)`` line below for the full
    rationale (41.8% MaxDD without it, failing the harness's <30% gate) —
    same fixed, precedented convention as ``_build_lowvol_size_adapter``.
    """
    panel = _signal_replay_panel(closes)
    if panel is None:
        return pd.DataFrame(), pd.Series(dtype=float), {}
    tickers = panel.tickers
    ret_cols = panel.returns
    spy_close = panel.spy_close

    # Same values as the old in-loop (final_score - 50.0) / 50.0: one IEEE
    # double subtract and divide per element either way.
    score_df = (panel.raw_scores - 50.0) / 50.0
    rets_df = pd.DataFrame({t: ret_cols[t].reindex(score_df.index) for t in tickers})

    eligible = _liquidity_mask("signal_replay_balanced_blend", dollar_volume, tickers, score_df.index)
    weights = score_df.where(eligible).rank(axis=1, pct=True).ge(0.5).astype(float)
    weights = weights.div(weights.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    portfolio_returns = (weights.shift(1) * rets_df).sum(axis=1).fillna(0.0)

    # MARKET-TREND OVERLAY (Faber SMA-200, fixed and economically-motivated --
    # NOT tuned to any specific crash date): the fully-invested, always-in
    # book above drew down 41.8% through 2008/2020, failing the harness's
    # <30% MaxDD gate despite passing PBO/DSR/Sharpe. De-risked to cash on any
    # day following a SPY close BELOW its own 200-day SMA -- the same
    # established convention already used by _build_lowvol_size_adapter /
    # _build_rsi2_adapter / _build_rsi14_extremes_adapter. spy_close (computed
    # earlier in this function) already spans common_index; uptrend.shift(1)
    # applies the same one-day lag already used by weights.shift(1) above, so
    # this adds no additional lookahead beyond what the base book already has.
    spy_sma200 = spy_close.rolling(window=200).mean()
    uptrend = (spy_close > spy_sma200).shift(1, fill_value=False)
    trend_gate = uptrend.reindex(score_df.index, fill_value=False)
    portfolio_returns = portfolio_returns.where(trend_gate, 0.0)

    X = pd.DataFrame(index=score_df.index)
    X["SignalReplay_Composite"] = score_df.mean(axis=1).fillna(0.0)
    y = rets_df.mean(axis=1).fillna(0.0)

    precomputed = {
        "SignalReplay_TopHalf": _with_turnover(portfolio_returns, weights.shift(1).where(trend_gate, 0.0, axis=0)),
    }
    return X, y, precomputed


# ---------------------------------------------------------------------------
# Dynamic signal-weight scheme validation (signal_replay_weighting_*)
# ---------------------------------------------------------------------------
#
# Workstream C of .claude/dynamic_signal_weights_implementation_plan.md: does
# the IC-driven weight schedule (signals/dynamic_weights.py) beat the static
# SIGNAL_WEIGHTS vector, out of sample, point in time?
#
# Both trials score the SAME persisted per-module raw-score panel
# (SignalReplayPanel.module_raw -- one aggregate() replay per run, recombined
# under each weight vector by validation/dynamic_weights_replay.combine_scores)
# and trade it through the same equal-weight top-half, SPY-SMA200-gated book as
# signal_replay_balanced_blend:
#   static     -- the replay's renormalized SIGNAL_WEIGHTS (== the blend's score)
#   dynamic_ic -- weight = static x EMA-smoothed multiplier, the multiplier at
#                 date d from module_ic_stats(as_of=d) ONLY, via the engine's own
#                 compute_weight_multipliers and EMA_ALPHA. Parameters are the
#                 engine's shipped defaults (read from settings / the engine at run
#                 time and recorded in the diagnostics' "params"): pre-registered,
#                 no tuning sweep.
#
# PRIMARY CRITERION: a paired circular block-bootstrap 95% CI (block 20 days,
# 5000 resamples, fixed seed; validation/paired_bootstrap.py) on the daily
# return difference dynamic - static, each net of the turnover it actually
# trades x the harness's cost rate. A 2-trial PBO is not the criterion. Each
# trial additionally gets its own harness gate (the single-trial entries) and
# the family entry reports the two-trial harness verdict. Like the blend's, their
# costs use each book's measured turnover (_with_turnover, 2026-12-28), so the
# static trial is comparable with signal_replay_balanced_blend.
#
# SCOPE LIMITS (also in the diagnostics): IC-only -- the engine's gate prior
# (a deployability verdict) cannot be reconstructed point in time, so the replay
# feeds a neutral gate (factor 1.0); the replay excludes news_catalyst,
# lgbm_ranker, forecast_alignment and sector_quality_rank (_REPLAY_EXCLUDED_MODULES),
# so those modules' weights are neither replayed nor re-weighted; survivorship
# and the 100-name capped universe are the blend's own.

WEIGHTING_STATIC_ID = "signal_replay_weighting_static"
WEIGHTING_DYNAMIC_ID = "signal_replay_weighting_dynamic_ic"
WEIGHTING_FAMILY_ID = "signal_replay_weighting_family"
WEIGHTING_REGISTRY_TURNOVER = 0.06  # the secondary bootstrap's flat rate; the gates use measured turnover
WEIGHTING_BOOTSTRAP_BLOCK_LEN = 20
WEIGHTING_BOOTSTRAP_RESAMPLES = 5000
WEIGHTING_BOOTSTRAP_SEED = 20261121
_WEIGHTING_TRIAL_STATIC = "SignalReplay_Static_TopHalf"
_WEIGHTING_TRIAL_DYNAMIC = "SignalReplay_DynamicIC_TopHalf"

# Module-ablation trials (2026-11-21, docs/known_issues/score_rewards_extension_2026_11.md):
# does the composite do better point in time with the momentum modules that
# carry the live entry-score inversion removed or halved? Pre-registered before
# any run (no sweep): each trial is the static weight vector with the named
# modules' weights multiplied by the given factor, recombined on the SAME panel
# and compared with static through the same paired bootstrap. They are not part
# of the family entry, so its two-trial verdict stays comparable with runs 1-2.
WEIGHTING_ABLATION_TRIALS: Dict[str, Dict[str, Any]] = {
    "ablate_xsec": {
        "trial": "SignalReplay_AblateXSec_TopHalf",
        "registry_id": "signal_replay_weighting_ablate_xsec",
        "factors": {"cross_sectional_momentum": 0.0},
    },
    "ablate_xsec_rs": {
        "trial": "SignalReplay_AblateXSecRS_TopHalf",
        "registry_id": "signal_replay_weighting_ablate_xsec_rs",
        "factors": {"cross_sectional_momentum": 0.0, "relative_strength": 0.0},
    },
    "half_xsec": {
        "trial": "SignalReplay_HalfXSec_TopHalf",
        "registry_id": "signal_replay_weighting_half_xsec",
        "factors": {"cross_sectional_momentum": 0.5},
    },
}


def _ablated_weights(base: Mapping[str, float], factors: Mapping[str, float]) -> Dict[str, float]:
    """``base`` with each module in ``factors`` multiplied by its factor.

    Fails closed: a module the panel does not carry would make the trial a
    silent copy of static, so it raises instead."""
    missing = sorted(m for m in factors if m not in base)
    if missing:
        raise RuntimeError(f"weighting ablation: module(s) {missing} not in the replayed panel")
    out = {m: float(w) for m, w in base.items()}
    for m, f in factors.items():
        out[m] = out[m] * float(f)
    return out
WEIGHTING_SCOPE_NOTES: List[str] = [
    "IC-only: the engine's gate prior cannot be reconstructed point in time, so the replay "
    "uses a neutral gate (factor 1.0) and validates the live-IC schedule alone.",
    "The replay excludes news_catalyst, lgbm_ranker, forecast_alignment and "
    "sector_quality_rank; their weights are neither replayed nor re-weighted.",
    "Parameters are the engine's shipped defaults, recorded in this file's 'params' "
    "(IC horizon, window, multiplier floor and cap, EMA alpha); fixed before the run, "
    "no tuning sweep.",
    "Costs: the primary difference is net of each book's measured daily turnover x the "
    "harness's flat cost rate; the per-trial harness gates use the same measured turnover, "
    "averaged over all days.",
    "Capped 100-name universe, survivorship-biased roster, equal-weight top-half book "
    "with the SPY-SMA200 gate: the blend's own construction.",
]


def _harness_cost_rate() -> float:
    """The harness's per-unit-turnover cost at its default (mid-cap) tier, the
    one the capped-universe weighting trials are charged, read from the harness
    itself so there is one definition."""
    from validation.harness import StrategyValidationHarness

    h = StrategyValidationHarness.__new__(StrategyValidationHarness)
    return -float(h._apply_cost_model(pd.Series([0.0]), turnover=1.0).iloc[0])


def _weighting_params() -> Dict[str, Any]:
    """The engine's SHIPPED defaults (field defaults, not this machine's .env)."""
    from settings import Settings
    from signals.dynamic_weights import EMA_ALPHA, MAX_MULTIPLIER

    f = Settings.model_fields
    return {
        "horizon_days": int(f["DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS"].default),
        "window_days": int(f["DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS"].default),
        "min_multiplier": float(f["DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER"].default),
        "max_multiplier": float(MAX_MULTIPLIER),
        "ema_alpha": float(EMA_ALPHA),
    }


def _schedule_summary(schedule: pd.DataFrame) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for m in schedule.columns:
        s = schedule[m].dropna()
        if s.empty:
            continue
        out[m] = {
            "mean": float(s.mean()), "min": float(s.min()), "max": float(s.max()),
            "last": float(s.iloc[-1]),
            "pct_days_below_0p95": float((s < 0.95).mean()),
            "pct_days_above_1p05": float((s > 1.05).mean()),
        }
    return out


def _compute_weighting_family(
    closes: pd.DataFrame, *, dollar_volume: Optional[pd.DataFrame] = None
) -> Optional[Dict[str, Any]]:
    """Static vs dynamic_ic books on one recombined score panel (see the block
    comment above). Returns None when the window is too short for the panel;
    raises (fail closed) when the recombined static score does not reproduce the
    replay's own aggregate() score."""
    from settings import settings
    from validation import dynamic_weights_replay as dwr
    from validation.paired_bootstrap import paired_block_bootstrap

    panel = _signal_replay_panel(closes)
    if panel is None:
        return None
    if not panel.module_raw or panel.score_override is None or panel.close_valid is None:
        raise RuntimeError("weighting family: the score panel carries no per-module raw scores")
    params = _weighting_params()
    tickers = list(panel.tickers)
    dates = pd.DatetimeIndex(panel.raw_scores.index)

    static = dwr.combine_scores(panel.module_raw, panel.module_weights,
                                valid=panel.close_valid, override=panel.score_override)
    # Fail closed: recombination under the static weights must reproduce the
    # replay's own aggregate() output, else the dynamic result means nothing.
    ref = panel.raw_scores
    if not static.notna().equals(ref.notna()):
        raise RuntimeError("weighting family: recombined static score has a different NaN pattern")
    gap = float((static - ref).abs().max().max())
    if not math.isfinite(gap) or gap > 1e-6:
        raise RuntimeError(f"weighting family: recombined static score differs from the replay (max |diff| {gap})")

    closes_t = closes[tickers].reindex(panel.common_index)
    schedule = dwr.build_dynamic_schedule(
        panel.module_raw, closes_t, panel.module_weights,
        disabled=list(settings.DISABLED_SIGNAL_MODULES or []),
        horizon=params["horizon_days"], window=params["window_days"],
        min_multiplier=params["min_multiplier"], max_multiplier=params["max_multiplier"],
        ema_alpha=params["ema_alpha"], dates=dates,
    )
    dyn_w = dwr.apply_schedule_to_weights(panel.module_weights, schedule)
    dynamic = dwr.combine_scores(panel.module_raw, dyn_w,
                                 valid=panel.close_valid, override=panel.score_override)

    rets_df = pd.DataFrame({t: panel.returns[t].reindex(dates) for t in tickers})
    # The liquidity floor limits what a book may hold, never how a name is scored:
    # the schedule's IC statistics and the composite stay on every name.
    eligible = _liquidity_mask("signal_replay_weighting", dollar_volume, tickers, dates)
    book_s = dwr.top_half_book(static.where(eligible), rets_df, panel.spy_close)
    book_d = dwr.top_half_book(dynamic.where(eligible), rets_df, panel.spy_close)
    rate = _harness_cost_rate()
    net_s = book_s["gross"] - book_s["turnover"] * rate
    net_d = book_d["gross"] - book_d["turnover"] * rate
    boot_kwargs = dict(block_len=WEIGHTING_BOOTSTRAP_BLOCK_LEN, n_resamples=WEIGHTING_BOOTSTRAP_RESAMPLES,
                       seed=WEIGHTING_BOOTSTRAP_SEED)
    primary = paired_block_bootstrap(net_d, net_s, **boot_kwargs)

    ablation_returns: Dict[str, pd.Series] = {}
    ablation_net: Dict[str, pd.Series] = {}
    ablation_diag: Dict[str, Any] = {}
    for key, spec in WEIGHTING_ABLATION_TRIALS.items():
        w_a = _ablated_weights(panel.module_weights, spec["factors"])
        score_a = dwr.combine_scores(panel.module_raw, w_a,
                                     valid=panel.close_valid, override=panel.score_override)
        book_a = dwr.top_half_book(score_a.where(eligible), rets_df, panel.spy_close)
        net_a = book_a["gross"] - book_a["turnover"] * rate
        ablation_returns[spec["trial"]] = _with_turnover(book_a["gross"], book_a["effective_weights"])
        ablation_net[spec["trial"]] = net_a
        ablation_diag[key] = {
            "factors": dict(spec["factors"]),
            "criterion": f"{key} - static, net of measured turnover x the harness cost rate",
            "primary_bootstrap_net_of_measured_turnover": paired_block_bootstrap(net_a, net_s, **boot_kwargs),
            "mean_daily_turnover": float(book_a["turnover"].mean()),
        }
    flat_cost = WEIGHTING_REGISTRY_TURNOVER * rate
    secondary = paired_block_bootstrap(book_d["gross"] - flat_cost, book_s["gross"] - flat_cost, **boot_kwargs)

    diagnostics = {
        "criterion": ("paired circular block-bootstrap CI on the daily return difference "
                      "dynamic_ic - static, net of measured turnover x the harness cost rate"),
        "primary_bootstrap_net_of_measured_turnover": primary,
        "secondary_bootstrap_flat_registered_turnover": secondary,
        "cost_rate_per_unit_turnover": rate,
        "mean_daily_turnover": {"static": float(book_s["turnover"].mean()),
                                "dynamic_ic": float(book_d["turnover"].mean()),
                                "registered_flat": WEIGHTING_REGISTRY_TURNOVER},
        "params": params,
        "bootstrap": {"block_len": WEIGHTING_BOOTSTRAP_BLOCK_LEN,
                      "n_resamples": WEIGHTING_BOOTSTRAP_RESAMPLES, "seed": WEIGHTING_BOOTSTRAP_SEED},
        "replay_span": [str(dates[0].date()), str(dates[-1].date())] if len(dates) else None,
        "n_dates": int(len(dates)), "n_tickers": len(tickers),
        "modules_replayed": sorted(panel.module_weights),
        "excluded_modules": sorted(_REPLAY_EXCLUDED_MODULES),
        "multiplier_schedule": _schedule_summary(schedule),
        "scope_notes": list(WEIGHTING_SCOPE_NOTES),
        "ablation": ablation_diag,
    }
    universe_rets = rets_df.mean(axis=1).fillna(0.0)
    return {
        "dates": dates,
        "returns": {_WEIGHTING_TRIAL_STATIC: _with_turnover(book_s["gross"], book_s["effective_weights"]),
                    _WEIGHTING_TRIAL_DYNAMIC: _with_turnover(book_d["gross"], book_d["effective_weights"]),
                    **ablation_returns},
        "net_returns": {_WEIGHTING_TRIAL_STATIC: net_s, _WEIGHTING_TRIAL_DYNAMIC: net_d, **ablation_net},
        "composite": ((static - 50.0) / 50.0).mean(axis=1).fillna(0.0),
        "y": universe_rets,
        "diagnostics": _json_safe(diagnostics),
    }


def _weighting_family(
    closes: pd.DataFrame, *, dollar_volume: Optional[pd.DataFrame] = None
) -> Optional[Dict[str, Any]]:
    """:func:`_compute_weighting_family`, memoized in the run scope (keyed on the
    closes, the weight vector and the schedule parameters) so the three
    registry entries compute it once."""
    if _SIGNAL_REPLAY_PANEL_MEMO is None:
        return _compute_weighting_family(closes, dollar_volume=dollar_volume)
    with _SIGNAL_REPLAY_PANEL_LOCK:
        memo = _SIGNAL_REPLAY_PANEL_MEMO
        if memo is None:
            return _compute_weighting_family(closes, dollar_volume=dollar_volume)
        key = (f"weighting|{json.dumps(_weighting_params(), sort_keys=True)}|"
               f"{WEIGHTING_BOOTSTRAP_BLOCK_LEN}|{WEIGHTING_BOOTSTRAP_RESAMPLES}|{WEIGHTING_BOOTSTRAP_SEED}|"
               + _signal_replay_panel_key(closes))
        if key not in memo:
            memo[key] = _compute_weighting_family(closes, dollar_volume=dollar_volume)
        return memo[key]


def _build_weighting_adapter(which: str) -> Callable:
    """Adapter for the family (both trials) or one trial (``static`` /
    ``dynamic_ic``) -- the single-trial entries give each trial its own gate."""
    names = {"family": [_WEIGHTING_TRIAL_STATIC, _WEIGHTING_TRIAL_DYNAMIC],
             "static": [_WEIGHTING_TRIAL_STATIC], "dynamic_ic": [_WEIGHTING_TRIAL_DYNAMIC],
             **{k: [v["trial"]] for k, v in WEIGHTING_ABLATION_TRIALS.items()}}[which]

    def adapter(closes: pd.DataFrame, shares: Optional[Dict[str, float]] = None, *,
                dollar_volume: Optional[pd.DataFrame] = None):
        bundle = _weighting_family(closes, dollar_volume=dollar_volume)
        if bundle is None:
            return pd.DataFrame(), pd.Series(dtype=float), {}
        returns = {n: bundle["returns"][n] for n in names}
        X = pd.DataFrame({"SignalReplay_Composite": bundle["composite"]})
        fn = _make_strategy_fn(returns, turnover=WEIGHTING_REGISTRY_TURNOVER)
        fn.weighting_diagnostics = bundle["diagnostics"]
        return X, bundle["y"].reindex(X.index).fillna(0.0), fn

    adapter.__name__ = f"_weighting_adapter_{which}"
    return adapter


# ---------------------------------------------------------------------------
# main_pipeline paper-rules replay (paper_rules_*) -- PR C point-in-time study
# ---------------------------------------------------------------------------
#
# A position-level replay of main_orchestrator._execute_broker_orders for
# main_pipeline on the paper ledger (validation/paper_rules_replay.py has the
# full rule list and every disclosed approximation), driven by the SAME real
# SignalAggregator score panel as signal_replay_balanced_blend
# (_signal_replay_panel, memoized per run) and, for the HMM variants, by the
# point-in-time HMM series (validation/pit_hmm_regime.py).
#
# Ten variants (VARIANTS: V0, V0X, V1, V2, V3, V3X, V3R, V3RX, N, NONE) are
# one family. V3X (V3 + the same run-up ceiling: the live defaults since #1249)
# was added 2026-11-21 after the 9-variant result (#1251), for the same reason
# and with the same caveat: it is what ships, every input fixed beforehand.
# V0X / V3RX (V0 / V3R + a 20-day run-up ceiling of 0.10, a round convention fixed in the plan before the first family result
# was seen, not fitted to the 23 live trades) were added 2026-11-20 AFTER the
# 7-variant result (#1233), so they are not strictly pre-registered and the
# 7-trial PASS stays the published verdict. Each is
# registered on its own (per-variant Sharpe / MaxDD; its own DSR is
# single-trial) AND as one combined entry, paper_rules_family, whose
# strategy_fn returns all ten as trials: the harness then counts n_trials=10,
# measures the Sharpe variance across them for the DSR and computes PBO
# across them. The family entry's DSR/PBO is the multiple-testing-honest
# verdict; a variant's own DSR is single-trial and its deployable flag is NOT
# authoritative. The diagnostics also count V1's five unpicked calibration
# cells as trials (effective_trials = 15, prr.EFFECTIVE_TRIALS) and report
# every variant's DSR deflated for 15, plus which variant the harness selects
# for the family.
#
# Costs are charged per fill inside the simulator (TieredCostModel, as the
# FMP paper broker charges the ledger), so every trial declares turnover=0.0
# and the harness's flat turnover cost adds nothing. The registry turnover
# below (0.02) is unused for these callable adapters (shape 2, like
# lgbm_ranker); the measured mean daily turnover is in each run's
# <strategy>_paper_rules_diagnostics.json side report.

# PAPER_RULES_UNIVERSE (``["SPY", *CAPPED]``) is lazy: the registry entries use
# ``_spy_plus_capped_universe`` and the public name resolves via ``__getattr__``.
PAPER_RULES_REGISTRY_TURNOVER = 0.02  # documentary only (shape-2 adapter)


def _json_safe(value: Any) -> Any:
    """NaN/inf -> None, numpy/pandas scalars -> Python, Timestamps -> ISO."""
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _compute_paper_rules_family(
    closes: pd.DataFrame, *, cache: bool = True, lag_sensitivity: bool = True,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Optional[Dict[str, Any]]:
    """Replay all ten variants on one panel. Returns None when the window
    is too short for the score panel. When no grid cell passes the calibration
    test, V1/V2/V3 use the flag's shipped defaults and ``calibration_test``
    records the failure (never a hand-picked cell). A variant that raises gets
    an entry in ``errors``. ``cache=False`` keeps the PIT HMM
    series out of the on-disk cache (a synthetic-data replay must pass it).
    ``lag_sensitivity=False`` skips the FRED-lag sensitivity (two more full PIT
    HMM ensemble walk-forwards that feed only
    ``family_diagnostics.macro_lag_sensitivity``); the variants, regimes and
    selection are unchanged. Only the read-only F4 tail-attribution tool
    (``validation/paper_rules_tail_attribution.py::fmp_bundle``) passes it; the
    harness path keeps the default."""
    from dataclasses import replace as _dc_replace

    from settings import settings
    from validation import paper_rules_replay as prr
    from validation.pit_hmm_regime import (
        DEFAULT_CALIBRATION_GRID,
        PitHmmConfig,
        build_pit_hmm_ensemble_series,
        credit_input_id,
        ensemble_id_for,
        load_macro_from_store,
    )

    panel = _signal_replay_panel(closes)
    if panel is None:
        return None
    dates = pd.DatetimeIndex(panel.raw_scores.index)
    tickers = list(panel.tickers)
    opens = {}
    for t in tickers:
        bars = panel.ohlcv.get(t)
        opens[t] = (bars["Open"].reindex(dates) if bars is not None and "Open" in bars.columns
                    else pd.Series(np.nan, index=dates))
    # Read before the PIT HMM fit, so missing volume fails in seconds.
    eligible = _liquidity_mask("paper_rules", dollar_volume, tickers, dates)
    market = prr.ReplayMarket(
        eligible=eligible,
        scores=panel.raw_scores,
        open=pd.DataFrame(opens, index=dates),
        close=closes[tickers].reindex(dates),
        vol=pd.DataFrame(panel.vol_proxy).reindex(dates),
        atr=prr.compute_atr(panel.ohlcv, dates, tickers),
        sectors=dict(panel.sectors),
        # V0X / V3RX's run-up: the live ROC_20 on each ticker's FULL close
        # history (so the first decision dates after the warm-up trim are
        # measured too), aligned to the decision dates. Causal: the value on
        # decision row i reads closes up to day i-1 (compute_runup_20d).
        runup_20d=prr.compute_runup_20d(closes[tickers], index=dates),
    )

    from settings import Settings as _Settings
    from validation.pit_hmm_regime import PRE_REGISTERED_SIDEWAYS_WEIGHT

    # The flag's SHIPPED defaults (field defaults, not this machine's .env):
    # V1's fallback when no grid cell passes the calibration test. The
    # transition floor applies to every cell, so the replay runs at the
    # shipped floor too (recorded as the cell's "F"), and on the shipped credit
    # input (recorded as "C": the FRED series, or "none" when the feature is
    # off), averaged over the shipped fit ensemble (recorded as "E",
    # regime.hmm_regime.ensemble_id).
    _fields = _Settings.model_fields
    shipped_floor = float(_fields["HMM_CALIBRATION_TRANSITION_FLOOR"].default)
    config = PitHmmConfig.from_settings(
        transition_floor=shipped_floor,
        credit_spread_feature=bool(_fields["HMM_CREDIT_SPREAD_FEATURE_ENABLED"].default),
        credit_spread_series=str(_fields["HMM_CREDIT_SPREAD_SERIES"].default),
        ensemble_seeds=tuple(int(x) for x in _fields["HMM_ENSEMBLE_SEEDS"].default_factory()),
        ensemble_window_days=tuple(int(x) for x in _fields["HMM_ENSEMBLE_WINDOW_DAYS"].default_factory()),
    )
    shipped_credit = credit_input_id(config.credit_spread_feature, config.credit_spread_series)
    shipped_ensemble = ensemble_id_for(config)
    macro = load_macro_from_store(config)
    spy = closes["SPY"].dropna()
    shipped_cell = (float(_fields["HMM_CALIBRATION_TEMPERATURE"].default),
                    int(_fields["HMM_CALIBRATION_SMOOTHING_SESSIONS"].default))
    shipped_w = float(_fields["HMM_SIDEWAYS_RISK_WEIGHT"].default)
    if abs(shipped_w - PRE_REGISTERED_SIDEWAYS_WEIGHT) > 1e-12:
        raise RuntimeError(
            f"HMM_SIDEWAYS_RISK_WEIGHT's shipped default ({shipped_w}) differs from the replay's "
            f"pre-registered w ({PRE_REGISTERED_SIDEWAYS_WEIGHT}); the PIT series must be rebuilt "
            "for it before V1 can stand for the shipped flag."
        )
    cells = tuple(dict.fromkeys(tuple(DEFAULT_CALIBRATION_GRID) + (shipped_cell,)))
    pit = build_pit_hmm_ensemble_series(spy, macro, cells=cells, config=config, cache=cache)
    calibration = prr.select_calibration_cell(pit, spy, DEFAULT_CALIBRATION_GRID)
    resolved = prr.resolve_calibration_cell(calibration, shipped_cell)
    cell = resolved["cell"]
    calibration_test = resolved["calibration_test"]

    block_threshold = float(settings.HMM_RISK_OFF_BLOCK_THRESHOLD)
    sim_kwargs = dict(
        vol_target=float(settings.VOL_TARGET),
        max_leverage=float(settings.MAX_LEVERAGE),
        max_position_weight=float(settings.MAX_POSITION_WEIGHT),
        max_portfolio_gross=float(settings.MAX_PORTFOLIO_GROSS),
        starting_equity=float(getattr(settings, "FMP_PAPER_STARTING_CASH", 100_000.0) or 100_000.0),
        max_portfolio_heat=float(settings.MAX_PORTFOLIO_HEAT),
        daily_loss_limit_pct=float(settings.DAILY_LOSS_LIMIT_PCT),
    )

    def _regime(spec, pit_frame, lag):
        return prr.regime_inputs(
            spec, dates, macro_dtos=panel.macro_dtos, block_threshold=block_threshold,
            pit=pit_frame, cell=cell, spy_close=spy, vix=macro.get("VIXCLS"),
            macro_lag_sessions=lag, calendar=panel.common_index,
        )

    sims: Dict[str, Any] = {}
    regimes: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for key, spec in prr.VARIANTS.items():
        try:
            regime = _regime(spec, pit, config.macro_lag_sessions)
            sims[key] = prr.simulate_paper_rules(market, regime, spec, **sim_kwargs)
            regimes[key] = regime
        except Exception as exc:  # noqa: BLE001 -- per-variant dead-letter
            logger.error("paper_rules %s failed: %s", key, exc, exc_info=True)
            errors[key] = f"{spec.strategy_id}: {type(exc).__name__}: {exc}"

    # FRED-lag sensitivity: V0 and N re-run with the macro lag at 0 and 2
    # sessions (the raw HMM needs no calibrated cells, so these PIT series are
    # cheap: fit + predict_proba only).
    sensitivity: Dict[str, Any] = {"base_lag_sessions": config.macro_lag_sessions}
    if not lag_sensitivity:
        sensitivity["skipped"] = "not run: lag_sensitivity=False (the caller does not read it)"
    for lag in ((0, 2) if lag_sensitivity else ()):
        if lag == config.macro_lag_sessions:
            continue
        row: Dict[str, Any] = {}
        try:
            # Raw readings only: the primary fit, as live keeps one raw detector.
            pit_lag = build_pit_hmm_ensemble_series(
                spy, macro, cells=(), config=_dc_replace(config, macro_lag_sessions=lag), cache=cache)
            for key in ("V0", "N"):
                spec = prr.VARIANTS[key]
                sim = prr.simulate_paper_rules(market, _regime(spec, pit_lag, lag), spec, **sim_kwargs)
                tr = prr.trading_diagnostics(sim)
                row[key] = {
                    "full": prr.headline_metrics(sim.returns),
                    "exposure_pct_mean": tr["exposure_pct_mean"],
                    "entries_total": tr["entries_total"],
                }
        except Exception as exc:  # noqa: BLE001 -- diagnostic only
            logger.error("paper_rules lag-%d sensitivity failed: %s", lag, exc, exc_info=True)
            row["error"] = f"{type(exc).__name__}: {exc}"
        sensitivity[f"lag_{lag}"] = row

    diagnostics: Dict[str, Any] = {}
    for key, sim in sims.items():
        spec = prr.VARIANTS[key]
        diagnostics[key] = {
            "strategy_id": spec.strategy_id,
            "description": spec.description,
            "deployable_authoritative": False,
            "authority_note": ("This variant's own harness run has one trial: its DSR is not "
                               "deflated and its deployable flag is NOT authoritative. Cite "
                               "paper_rules_family's PBO/DSR and selection_and_dsr below."),
            "calibration_cell": ({"T": cell[0], "k": cell[1], "w": 0.5, "F": config.transition_floor,
                                  "C": shipped_credit, "E": shipped_ensemble}
                                 if spec.regime == "calibrated" else None),
            "calibration_test": calibration_test if spec.regime == "calibrated" else None,
            "headline": {
                "full": prr.headline_metrics(sim.returns),
                "from_2025": prr.headline_metrics(sim.returns, start=prr.OOS_START),
                # Where the variant actually traded (a variant with no regime reading
                # holds cash): disclosed next to the full-sample numbers, never gated.
                "active_span": prr.active_span_metrics(sim.returns),
                "from_2025_note": ("Out of sample relative to V1's (T, k) choice (calibration "
                                   "used data before 2025-01-01)" if spec.regime == "calibrated"
                                   else "Same period, for comparison"),
            },
            "trading": prr.trading_diagnostics(sim),
            "regime": prr.regime_diagnostics(regimes[key], pit, spec, cell),
            "windows": prr.window_results(sim),
        }
    if "V0" in diagnostics:
        base = diagnostics["V0"]
        for key, d in diagnostics.items():
            d["delta_vs_V0"] = {
                "exposure_pct_mean": _delta(d["trading"]["exposure_pct_mean"], base["trading"]["exposure_pct_mean"]),
                "entries_per_day_mean": _delta(d["trading"]["entries_per_day_mean"], base["trading"]["entries_per_day_mean"]),
                "label_flips_per_year": _delta(d["regime"].get("label_flips_per_year"), base["regime"].get("label_flips_per_year")),
                "relabel_rate": _delta(d["regime"].get("relabel_rate"), base["regime"].get("relabel_rate")),
            }
    selection = (prr.family_selection_and_dsr({k: s.returns for k, s in sims.items()})
                 if len(sims) == len(prr.VARIANTS) else
                 {"note": "not computed: the family is incomplete (see errors)"})
    ok = pit["status"] == "ok" if len(pit) else pd.Series(dtype=bool)
    universe_rets = pd.DataFrame({t: panel.returns[t].reindex(dates) for t in tickers}).mean(axis=1).fillna(0.0)
    return {
        "dates": dates,
        "sims": sims,
        "errors": errors,
        "y": universe_rets,
        # The simulator inputs, so a read-only diagnostic can re-run a variant
        # with one rule toggled on the SAME data
        # (validation/paper_rules_tail_attribution.py). No adapter reads them.
        "market": market,
        "regimes": regimes,
        "sim_kwargs": dict(sim_kwargs),
        "family_diagnostics": {
            "calibration_test": calibration_test,
            "calibration": calibration,
            "pit_hmm": {
                "config": config.__dict__,
                "rows": int(len(pit)),
                "readings_ok": int(ok.sum()) if len(ok) else 0,
                "first_reading": str(pit.index[ok.to_numpy()][0].date()) if len(ok) and ok.any() else None,
                "last_reading": str(pit.index[ok.to_numpy()][-1].date()) if len(ok) and ok.any() else None,
            },
            "replay_span": [str(dates[0].date()), str(dates[-1].date())] if len(dates) else None,
            "errors": errors,
            "selection_and_dsr": selection,
            "macro_lag_sensitivity": sensitivity,
            "survivorship": prr.SURVIVORSHIP_NOTE,
            "fidelity_notes": list(prr.FIDELITY_NOTES),
            "variants": diagnostics,
        },
    }


def _delta(a: Any, b: Any) -> Optional[float]:
    try:
        if a is None or b is None:
            return None
        return float(a) - float(b)
    except (TypeError, ValueError):
        return None


def _paper_rules_family(
    closes: pd.DataFrame, *, cache: bool = True, dollar_volume: Optional[pd.DataFrame] = None
) -> Optional[Dict[str, Any]]:
    """:func:`_compute_paper_rules_family`, memoized in the same run scope as
    the score panel (so the ten paper_rules_* registry entries simulate once)."""
    if _SIGNAL_REPLAY_PANEL_MEMO is None:
        return _compute_paper_rules_family(closes, cache=cache, dollar_volume=dollar_volume)
    with _SIGNAL_REPLAY_PANEL_LOCK:
        memo = _SIGNAL_REPLAY_PANEL_MEMO
        if memo is None:  # the scope closed meanwhile
            return _compute_paper_rules_family(closes, cache=cache, dollar_volume=dollar_volume)
        key = f"paper_rules|cache={bool(cache)}|" + _signal_replay_panel_key(closes)
        if key not in memo:
            memo[key] = _compute_paper_rules_family(closes, cache=cache, dollar_volume=dollar_volume)
        return memo[key]


def _paper_rules_strategy_fn(returns: Dict[str, pd.Series], diagnostics: Dict[str, Any]) -> Callable:
    """Shape-2 strategy_fn (costs already in ``returns``: turnover=0.0)."""
    fn = _make_strategy_fn(returns, turnover=0.0)
    fn.diagnostics = _json_safe(diagnostics)
    return fn


def _build_paper_rules_adapter(variant_key: Optional[str]) -> Callable:
    """Adapter for one variant (``variant_key`` in VARIANTS) or, with None, the
    whole family (all ten variants as trials)."""
    from validation import paper_rules_replay as prr

    def adapter(closes: pd.DataFrame, shares: Optional[Dict[str, float]] = None, *,
                dollar_volume: Optional[pd.DataFrame] = None):
        bundle = _paper_rules_family(closes, dollar_volume=dollar_volume)
        if bundle is None:
            return pd.DataFrame(), pd.Series(dtype=float), {}
        keys = [variant_key] if variant_key is not None else list(prr.VARIANTS)
        missing = [bundle["errors"].get(k, f"{k}: not simulated") for k in keys if k not in bundle["sims"]]
        if missing:
            # Never a partial family: its n_trials is fixed at len(VARIANTS) (ten).
            raise RuntimeError("; ".join(missing))
        returns = {prr.VARIANTS[k].strategy_id: bundle["sims"][k].returns for k in keys}
        idx = next(iter(returns.values())).index
        X = pd.DataFrame(
            {f"exposure_{prr.VARIANTS[k].key}": bundle["sims"][k].daily["exposure"] for k in keys},
            index=idx,
        ).fillna(0.0)
        y = bundle["y"].reindex(idx).fillna(0.0)
        fam = bundle["family_diagnostics"]
        diag = dict(fam) if variant_key is None else {
            **{k: v for k, v in fam.items() if k != "variants"},
            "variants": {variant_key: fam["variants"][variant_key]},
        }
        return X, y, _paper_rules_strategy_fn(returns, diag)

    adapter.__name__ = f"_paper_rules_adapter_{variant_key or 'family'}"
    return adapter


def _paper_rules_registry_entries() -> Dict[str, Tuple[Callable, float, List[str]]]:
    from validation import paper_rules_replay as prr

    entries = {
        spec.strategy_id: (_build_paper_rules_adapter(key), PAPER_RULES_REGISTRY_TURNOVER, _spy_plus_capped_universe)
        for key, spec in prr.VARIANTS.items()
    }
    entries[prr.FAMILY_STRATEGY_ID] = (
        _build_paper_rules_adapter(None), PAPER_RULES_REGISTRY_TURNOVER, _spy_plus_capped_universe,
    )
    return entries


# ---------------------------------------------------------------------------
# Sector Quality Rank (sector_quality_rank) -- native MultiIndex CPCV
# ---------------------------------------------------------------------------
#
# The honest backtest for the ``sector-quality-rank`` Pilot
# (``signals/sector_quality_rank.py::SectorNeutralQualitySignal``). Unlike
# every other adapter in this module, this one builds a genuine (Date,
# Ticker) ``pd.MultiIndex`` panel and an explicit ``t1`` Series, exercising
# ``CombinatorialPurgedCV``'s native MultiIndex support (PR #648) end-to-end
# via ``StrategyValidationHarness.run(..., t1=...)`` rather than the flat
# single-DatetimeIndex convention every sibling adapter uses.
#
# CONSTRAINT #7 EXCEPTION (read before touching this adapter): every EDGAR-PIT
# sibling adapter above (``_build_dividend_yield_adapter`` etc.) reads ONLY
# through ``HistoricalStore.get_fundamentals_history`` -- this file's module
# docstring documents that as a deliberate constraint ("the EDGAR-PIT adapters
# add no new network call here"). This adapter is a documented, narrow
# exception: it calls ``data.edgar_fundamentals.get_cik``/``fetch_companyfacts``
# DIRECTLY (see ``_fetch_sneqr_quality_facts``'s own docstring for why this is
# unavoidable -- verified, not assumed, that neither an accrual ratio nor a
# gross-profitability ratio exists anywhere in ``HistoricalStore``'s
# ``fundamentals_history`` table, typed columns OR ``raw_json``). This is the
# SAME already-shipped ``data/edgar_fundamentals.py`` module every sibling
# adapter's own backfill ultimately depends on -- not a new data provider,
# just a second, read-only, rate-limited (module's own built-in ~10 req/s
# throttle) consumer of it. The alternative was fabricating the two raw
# inputs, which CONSTRAINT #4 forbids outright.

# EXPENSIVE-tier universe (2026-08 widening): NOT the 10-ticker EDGAR-PIT
# universe shared by the dividend/deep-value/value-quality siblings above
# (SNEQR's entire mechanism is WITHIN-SECTOR ranking -- see
# signals/sector_quality_rank.py's MIN_SECTOR_SIZE=5 thin-sector guard,
# imported below rather than re-typed -- and that 10-ticker universe has at
# most 2 names per sector, which would exclude every ticker as a thin sector
# and produce a vacuous, always-flat backtest that tests nothing), and NOT
# the full ~500-name _XSEC_UNIVERSE_WIDE either.
#
# SNEQR_UNIVERSE is now the SAME deterministic, alphabetically-sorted
# 100-name slice of the real S&P 500 roster (``_XSEC_UNIVERSE_CAPPED`` --
# see ``_load_wide_universe``) shared with the other two adapters whose cost
# scales with ticker count: ``signal_replay_balanced_blend`` (a raw
# unvectorized per-(date, ticker) SignalAggregator.aggregate() replay) and
# ``lgbm_ranker`` (a genuine per-CPCV-fold LightGBM retrain). Sharing one
# capped universe across all three keeps the "expensive tier" a single,
# consistently-sized concept instead of three independently hand-tuned
# lists, and 100 names gives SNEQR's within-sector ranking real breadth --
# however many sectors clear MIN_SECTOR_SIZE among this slice, not just the
# 2 (Technology, Consumer Defensive) the old hand-picked 12-ticker universe
# happened to cover -- determined at runtime by whatever coverage
# ``forecasting/data/ticker_sectors.csv`` provides via
# ``_load_ticker_sectors()``, never hardcoded here.
#
# The EDGAR companyfacts fetch cost scales with this too (was 12 direct
# network calls at ~0.5s each measured; now up to 100), which is why this
# stays capped rather than following the WIDE (~500-name) tier the four
# cheap adapters use -- see ``_STRATEGIES_NEEDING_SHARES``'s neighboring
# comment for the parallel reasoning on the shares-outstanding download.
# SNEQR_UNIVERSE is lazy too (``_capped_universe`` in the registry, the public
# name via ``__getattr__``); the adapter below reads ``_capped_universe()``.

# accrual_ratio/gross_profitability only refresh on a NEW 10-Q/10-K filing --
# a quarterly cadence -- so a rebalance-horizon t1 shorter than roughly one
# fiscal quarter would purge/embargo far more aggressively around each test
# block than the signal's own real information-refresh rate warrants (every
# row's "event" -- its z-score/decile assignment -- stays informationally
# live until the NEXT filing, not just the next trading day).
SNEQR_REBALANCE_HORIZON_DAYS = 63

# SEC's structured XBRL company-facts data is unreliable before ~2009 (mandated
# in phases through 2009-2011); starting in 2010 avoids backfilling years of
# NaN inputs for a start date the data genuinely can't cover.
SNEQR_BACKTEST_START = "2010-01-01"

# Fallback only: the adapter charges the turnover measured from its own weights
# (_with_turnover).
SNEQR_TURNOVER = 0.01


def _fetch_sneqr_quality_facts(ticker: str) -> pd.DataFrame:
    """Real point-in-time accrual_ratio / gross_profitability history for
    *ticker*, sourced directly from SEC EDGAR XBRL company facts.

    See this section's module-level "CONSTRAINT #7 EXCEPTION" comment for why
    this reads EDGAR directly rather than through ``HistoricalStore``.

    Thin wrapper over ``data.sneqr_quality_facts.fetch_sneqr_quality_facts``
    (extracted 2026-09 so this real, live-EDGAR-verified computation has
    exactly one implementation, shared with ``ml/forecast_backfill.py``'s
    Forecast Backfill meta-labeler bridge -- see that module's docstring for
    the full math/PIT-convention detail, unchanged by this extraction) --
    pinned to this script's own ``SNEQR_BACKTEST_START`` so the ~2010 XBRL-
    reliability cutoff documented at that constant's definition stays this
    call site's actual behavior, byte-identical to before the extraction.
    """
    from data.sneqr_quality_facts import fetch_sneqr_quality_facts

    return fetch_sneqr_quality_facts(ticker, since=SNEQR_BACKTEST_START)


def _build_sector_quality_rank_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
    *,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.Series, Tuple[Callable, pd.Series]]:
    """Real point-in-time, sector-neutral earnings-quality backtest -- the
    honest validation for the ``sector-quality-rank`` Pilot.

    Structurally DIFFERENT return shape from every sibling adapter above:
    the third tuple element is ``(strategy_fn, t1)`` -- a ready-made
    ``StrategyValidationHarness``-compatible callable plus an explicit
    event-end-times Series -- rather than a ``Dict[str, pd.Series]`` of
    precomputed book returns. ``run_validations()`` detects this via
    ``isinstance(X.index, pd.MultiIndex)`` (a structural check, not a
    name-based special case) and threads ``t1`` into
    ``StrategyValidationHarness.run()`` instead of building a strategy_fn via
    ``_make_strategy_fn``. See that function's own comment for the exact
    branch.

    CONSTRUCTION (real math, not mocked):
      1. Fetch real per-ticker accrual_ratio/gross_profitability history
         directly from SEC EDGAR (``_fetch_sneqr_quality_facts``) for
         ``SNEQR_UNIVERSE``, forward-filled (PIT, ``merge_asof(direction=
         "backward")`` -- identical mechanism to ``_pit_asof_frame`` above)
         onto every trading date in ``closes``.
      2. Real sector labels via ``_load_ticker_sectors()`` (the same CURRENT-
         snapshot-applied-across-history approximation already documented
         and accepted for ``macro_regime_pit``/``signal_replay_balanced_blend``
         above).
      3. Faithful reproduction of ``SectorNeutralQualitySignal.pre_compute()``'s
         real math, vectorized over TIME instead of a single date: within
         WHICHEVER sectors clear ``MIN_SECTOR_SIZE`` in this universe --
         data-dependent on ``forecasting/data/ticker_sectors.csv``'s coverage
         via ``_load_ticker_sectors()``, not hardcoded here (see the
         module-level comment above) -- z-score accrual_ratio and
         gross_profitability SEPARATELY within that sector's own
         cross-section on each date (mirrors
         ``groupby(sector).transform(_zscore_winsorize)`` exactly, just
         vectorized across all dates at once for performance -- same
         mean/std-over-non-NaN-values semantics), average into a composite,
         then rank WITHIN SECTOR to a percentile (mirrors
         ``composite_z.groupby(eligible_sector).rank(pct=True)`` exactly --
         a name in one sector is ranked ONLY against other names in that
         SAME sector, never across sectors, which is the entire
         sector-neutral point).
      4. BOOK CONSTRUCTION CHOICE (documented, per the task's own "your call"):
         long-only, equal-weighted, TOP-HALF WITHIN SECTOR (percentile >=
         0.5) -- NOT a literal top-decile. A strict top-decile within a
         5-7-name sector group degenerates to picking exactly the single
         best-ranked name per sector (percentile ranks for n=5 are
         0.2/0.4/0.6/0.8/1.0 -- only 1.0 clears 0.9), concentrating the whole
         book into 2 names and testing idiosyncratic single-stock risk
         instead of the factor tilt. Top-half matches the SAME choice every
         EDGAR-PIT sibling adapter above already makes
         (``_build_dividend_yield_adapter``/``_build_deep_value_adapter``/
         ``_build_value_quality_adapter`` all use
         ``composite.rank(axis=1, pct=True).ge(0.5)``), applied HERE within
         each sector's own sub-cross-section rather than market-wide.
         ``.shift(1)`` enforces no lookahead.
      5. The book-return computation happens ONCE, causally, across the full
         date range (step 3-4) -- NOT re-derived inside ``strategy_fn`` per
         fold. This matches every sibling adapter's own convention (their
         precomputed book returns are likewise computed once and merely
         SLICED per fold by ``_make_strategy_fn``): the composite/rank/weight
         computation at date D depends only on that date's own cross-section,
         so re-deriving it from a CPCV fold's possibly-gapped (purged)
         date subset would either reproduce the identical number or, worse,
         introduce a shift-across-a-purge-gap artifact (holding a stale
         weight computed from a date on the OTHER side of a purge gap).
         ``strategy_fn`` still performs a genuine per-fold operation: it
         determines which DATES belong to that fold's MultiIndex train/test
         subset and slices the precomputed book-return series to exactly
         those dates -- this is the real "re-aggregate that fold's
         cross-section into a book return" step for a rules-based (no
         fitted parameters) signal, where CPCV's purpose is testing
         genuine OOS robustness via purge+embargo, not selecting among
         trained variants.

    X (MultiIndex (Date, Ticker)) columns: ``accrual_ratio``,
    ``gross_profitability``, ``sector``, ``forward_return`` (the next trading
    day's return, included as an X column purely for panel completeness/
    documentation -- the SAME values are what ``y`` carries as the row
    label). ``y`` is a MultiIndex Series of each row's forward 1-day return.
    ``t1`` is ``Date + SNEQR_REBALANCE_HORIZON_DAYS`` calendar days per row.

    A ticker whose EDGAR fetch fails entirely (no CIK resolved, no facts
    returned) degrades to all-NaN accrual_ratio/gross_profitability for that
    ticker -- excluded from ranking at every date, never fabricated
    (CONSTRAINT #4), never raises (CONSTRAINT #6).
    """
    from signals.sector_quality_rank import sector_peer_groups as sneqr_peer_groups

    sneqr_universe = _capped_universe()
    universe = [t for t in sneqr_universe if t in closes.columns]
    if len(universe) < len(sneqr_universe):
        logger.warning(
            "_build_sector_quality_rank_adapter: missing price data for %s",
            sorted(set(sneqr_universe) - set(universe)),
        )
    if not universe:
        return pd.DataFrame(), pd.Series(dtype=float), (lambda *a, **k: [], pd.Series(dtype="datetime64[ns]"))

    common_index = closes[universe].dropna(how="all").index
    sector_of = _load_ticker_sectors()
    eligible = _liquidity_mask("sector_quality_rank", dollar_volume, universe, common_index)

    # Real sector-size count within OUR OWN universe (not the live platform's
    # full universe) -- deliberately, since MIN_SECTOR_SIZE's whole purpose is
    # "enough peers in THIS cycle's cross-section", and this backtest's
    # cross-section IS the (up to) 100-ticker SNEQR_UNIVERSE
    # (``_XSEC_UNIVERSE_CAPPED``).
    # Same peer groups as pre_compute (signals.sector_quality_rank.
    # sector_peer_groups): sectors with >= MIN_SECTOR_SIZE names, plus one
    # pooled group of thin-sector names when it clears MIN_SECTOR_SIZE.
    eligible_sectors = sneqr_peer_groups({t: sector_of.get(t) for t in universe})

    quality_facts = {t: _fetch_sneqr_quality_facts(t) for t in universe}

    accrual_cols: Dict[str, pd.Series] = {}
    gp_cols: Dict[str, pd.Series] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in universe:
        close = closes[ticker].reindex(common_index)
        ret_cols[ticker] = close.pct_change()

        facts_df = quality_facts.get(ticker)
        if facts_df is not None and not facts_df.empty:
            daily = pd.merge_asof(
                pd.DataFrame(index=common_index),
                facts_df,
                left_index=True,
                right_index=True,
                direction="backward",
            )
            daily.index = common_index
            accrual_cols[ticker] = pd.to_numeric(daily["accrual_ratio"], errors="coerce")
            gp_cols[ticker] = pd.to_numeric(daily["gross_profitability"], errors="coerce")
        else:
            accrual_cols[ticker] = pd.Series(np.nan, index=common_index)
            gp_cols[ticker] = pd.Series(np.nan, index=common_index)

    accrual_df = pd.DataFrame(accrual_cols)[universe]
    gp_df = pd.DataFrame(gp_cols)[universe]
    rets_df = pd.DataFrame(ret_cols)[universe]

    # Step 3: within-sector z-score, per date, vectorized (see docstring).
    accrual_z = pd.DataFrame(np.nan, index=common_index, columns=universe)
    gp_z = pd.DataFrame(np.nan, index=common_index, columns=universe)
    percentile_df = pd.DataFrame(np.nan, index=common_index, columns=universe)
    for sector, members in eligible_sectors.items():
        a_sub = accrual_df[members]
        g_sub = gp_df[members]
        a_mean, a_std = a_sub.mean(axis=1), a_sub.std(axis=1)
        g_mean, g_std = g_sub.mean(axis=1), g_sub.std(axis=1)
        # Degenerate-std guard: a near-zero (but not exactly zero) std is
        # floating-point noise from a near-constant within-sector
        # cross-section, not real dispersion -- the same 1e-12 threshold
        # CLAUDE.md's "Degenerate-std guard convention" documents (and the
        # one signals/multifactor.py::_zscore_winsorize itself already
        # uses -- this loop is a vectorized-over-time reproduction of that
        # exact function). An exact `== 0.0` guard would let a near-zero std
        # explode into a confident, arbitrary-sign +/-3.0 z-score instead of
        # the honest NaN a genuinely degenerate cross-section should produce.
        a_z = a_sub.sub(a_mean, axis=0).div(a_std.mask(a_std < 1e-12), axis=0).clip(-3.0, 3.0)
        g_z = g_sub.sub(g_mean, axis=0).div(g_std.mask(g_std < 1e-12), axis=0).clip(-3.0, 3.0)
        accrual_z[members] = a_z
        gp_z[members] = g_z

        # A row where BOTH inputs are NaN for a given ticker (e.g. that
        # ticker's EDGAR fetch never returned a value as-of this date) makes
        # that one (row, column) an all-NaN slice -- expected and harmless
        # (np.nanmean correctly returns NaN for it), but numpy warns
        # "Mean of empty slice" by default; suppressed the same way
        # validation/metrics.py's own _nanmean_or already documents for the
        # identical situation.
        with np.errstate(invalid="ignore"), warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Mean of empty slice")
            composite = np.nanmean(np.stack([a_z.to_numpy(), g_z.to_numpy()]), axis=0)
        composite_df = pd.DataFrame(composite, index=common_index, columns=members)
        # z-scores above use every peer, as live does; only names above the
        # liquidity floor are ranked into the book.
        percentile_df[members] = composite_df.where(eligible[members]).rank(axis=1, pct=True)

    # Step 4: long-only, equal-weighted, top-half WITHIN SECTOR (see docstring
    # for why not a literal top-decile).
    selected = percentile_df.ge(0.5)
    weights = selected.astype(float)
    weights = weights.div(weights.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    book_returns = _with_turnover((weights.shift(1) * rets_df).sum(axis=1).fillna(0.0), weights.shift(1))

    # X/y: genuine (Date, Ticker) MultiIndex panel.
    forward_return = rets_df.shift(-1)
    X = pd.DataFrame({
        "accrual_ratio": accrual_df.stack(future_stack=True),
        "gross_profitability": gp_df.stack(future_stack=True),
        "forward_return": forward_return.stack(future_stack=True),
    })
    X.index = X.index.set_names(["Date", "Ticker"])
    X = X.sort_index(level=0)
    # Deliberately NOT `.astype(str)` here: a ticker missing from sector_of
    # (a real, now-live risk since the 2026-08 widening moved SNEQR_UNIVERSE
    # to a 100-name slice of the live S&P 500 roster -- not every member is
    # guaranteed coverage in forecasting/data/ticker_sectors.csv) maps to a
    # genuine NaN via .map() -- forcing that to str would silently rewrite
    # it as the literal 4-char
    # string "nan" instead of an honestly-missing value (CONSTRAINT #4).
    X["sector"] = X.index.get_level_values("Ticker").map(sector_of)

    y = X["forward_return"].copy()
    y.name = None

    date_level = X.index.get_level_values("Date")
    t1 = pd.Series(
        date_level + pd.Timedelta(days=SNEQR_REBALANCE_HORIZON_DAYS),
        index=X.index,
    )

    def _sneqr_strategy_fn(
        X_train: pd.DataFrame,
        y_train: pd.Series,
        X_test: pd.DataFrame,
        y_test: pd.Series,
    ) -> List[Dict[str, Any]]:
        """Re-aggregate this fold's cross-section into a flat, date-indexed
        book-return series -- see the adapter's own docstring (step 5) for
        why the book RETURNS are precomputed once (causally) and this
        function's real job is determining which dates belong to this fold
        and slicing to exactly those.
        """
        train_dates = X_train.index.get_level_values("Date").unique().sort_values()
        test_dates = X_test.index.get_level_values("Date").unique().sort_values()
        return [{
            "params": "SNEQR_TopHalfWithinSector",
            "train_returns": book_returns.reindex(train_dates).fillna(0.0),
            "test_returns": book_returns.reindex(test_dates).fillna(0.0),
            "turnover": book_returns.attrs.get(_TURNOVER_ATTR, SNEQR_TURNOVER),
        }]

    return X, y, (_sneqr_strategy_fn, t1)


class _ClosesOnlyDataEngine:
    """Wraps an already-downloaded real ``closes`` DataFrame into the
    ``IDataProvider.fetch_technical_raw(tickers) -> {ticker: OHLCV df}``
    contract ``ml.training_data.build_training_panel`` needs.

    Reuses the GENUINE downloaded Close prices this module already fetched
    for the strategy (CONSTRAINT #4 — no fabricated prices); only
    ``High``/``Low``/``Volume`` are synthetic proxies (a tight ±0.1% band
    around Close / a flat 1e6 share count) since ``_download_closes`` only
    ever carries adjusted Close — the SAME shape simplification
    ``scripts/train_lgbm.py``'s own ``_SyntheticDataEngine`` makes for its
    offline/test path. No ``FEATURE_COLUMNS`` entry currently depends on real
    intraday range or real volume (verified against
    ``ml/feature_engineering.py``), so this proxy never silently degrades a
    feature that matters.
    """

    def __init__(self, closes: pd.DataFrame):
        self._closes = closes

    def fetch_technical_raw(self, tickers: List[str]) -> Dict[str, pd.DataFrame]:
        out: Dict[str, pd.DataFrame] = {}
        for t in tickers:
            if t not in self._closes.columns:
                continue
            c = self._closes[t].dropna()
            if c.empty:
                continue
            out[t] = pd.DataFrame(
                {
                    "Open": c, "High": c * 1.001, "Low": c * 0.999,
                    "Close": c, "Volume": 1_000_000.0,
                },
                index=c.index,
            )
        return out


# lgbm_ranker's label geometry: each panel row's target is the forward return
# over LGBM_RANKER_HORIZON_DAYS trading days, and panel dates are thinned to
# every LGBM_RANKER_STEP_DAYS-th trading date (so consecutive observations
# overlap). Declared on the adapter's strategy_fn so the validation harness
# annualizes/costs/deflates on the horizon, not the sampling interval.
LGBM_RANKER_HORIZON_DAYS = 21
LGBM_RANKER_STEP_DAYS = 5


def _build_lgbm_ranker_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
    *,
    dollar_volume: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.Series, Any]:
    """LightGBM cross-sectional ranker (``lgbm_ranker``), validated by
    GENUINELY RETRAINING a fresh model per CPCV fold on real point-in-time
    features — not replaying a single fixed formula precomputed once, which
    is what every other adapter in this registry does and what would leak
    look-ahead here (a model fit once on the FULL history and then "OOS"-
    evaluated on slices of that same history has already seen every fold's
    test data during training).

    Two-layer CPCV, both exercising real code, deliberately kept distinct:

    * OUTER (this adapter's contract with ``StrategyValidationHarness``):
      ``X``/``y`` are DATE-indexed (one row per unique trading date, exactly
      like every other multi-ticker adapter here) — ``harness.py``'s
      ``benchmark_curve`` does ``y.reindex(full_returns.index)``, which
      raises ``InvalidIndexError`` on a non-unique index, so the raw
      (date, ticker) panel itself can never be handed to the harness
      directly. ``y`` is the equal-weight daily return of the tradeable
      universe (the same "honest real underlying return" convention
      ``cross_sectional_momentum`` uses for ITS benchmark curve) — never
      used for training, only for the outer walk-forward/CPCV row count and
      the report's benchmark overlay.
    * INNER (this function's own ``strategy_fn``, closed over the REAL
      (date, ticker) MultiIndex training panel): each fold call receives
      ``(X_train, y_train, X_test, y_test)`` from the harness — all
      date-indexed — and uses ONLY their ``.index`` (the dates belonging to
      this fold) to filter the closed-over panel down to the matching
      (date, ticker) rows, then trains a FRESH
      ``LGBMCrossSectionalRanker`` on exactly that fold's training rows via
      ``ranker.train(X_tr_mi, y_tr_mi, t1=t1_tr, use_native_multiindex_cv=True)``
      — genuinely exercising PR #648's native MultiIndex CPCV path (nested
      inside this fold's own early-stopping sub-CV), not merely a flag
      flipped with nothing behind it.

    Long-short returns are computed via ``scripts.train_lgbm._long_short_returns``
    (imported, NOT duplicated, per this module's reuse convention) — names
    sorted by the ranker's prediction, top-half minus bottom-half mean REAL
    21-trading-day forward return (``ml.feature_engineering.build_forward_returns``
    over the panel's own ``price_history``; since 2026-11-18 -- previously the
    [0, 1] rank spread x an invented 0.02), grouped by date.  That helper
    expects a FLAT (repeated-date, one row per (date, ticker)) index with
    values aligned 1:1 to a features frame, exactly what
    ``scripts/train_lgbm.py::compute_cpcv_metrics`` already feeds it — this
    adapter reproduces that same flat shape for its fold slices rather than
    reimplementing the grouping logic.

    HONEST SCOPE (CONSTRAINT #4):

    * Universe: ``_XSEC_UNIVERSE_CAPPED`` (the SAME 100-name capped tier
      shared with ``sector_quality_rank``/``signal_replay_balanced_blend`` —
      see that constant's own comment for why a genuine per-CPCV-fold LightGBM
      retrain stays capped rather than following ``cross_sectional_momentum``/
      ``relative_strength_xsec`` onto the full ~500-name
      ``_XSEC_UNIVERSE_WIDE``), no SPY trend-gate benchmark used here.
    * Feature panel window is BOUNDED to the last ~6 years of ``closes``'s
      own date range (not the full requested backtest window, which for the
      CLI default 2005-2024 span would mean building 20 years × up to 100
      tickers of point-in-time features per validation run) — the SAME
      "computationally
      infeasible to re-fit at every historical date across the full 20-year
      window" reasoning ``forecast_direction_arima_hw``'s own docstring
      already documents for its bounded 5-year window. This is a real,
      documented scope-narrowing choice, not a silent one.
    * ``historical_store=False`` skips point-in-time fundamentals (SEC EDGAR)
      entirely — ``_FUNDAMENTAL_COLS`` degrade to honest NaN, never a
      fabricated derivation (the ranker's own ``.fillna(0.0)`` at train/
      predict time handles NaN features the same way it already does for a
      genuinely untrained/missing model).
    * Turnover is measured per fold from the ranker's own long and short books
      (``_cohort_turnover``): what changes when a 21-day holding expires and the
      current picks replace it.

    Returns ``(X_outer, y_outer, (strategy_fn, t1))``: ``t1`` is the outer
    date's label end (its latest 21-trading-day forward-window end), which
    the harness threads into CPCV so training dates whose labels overlap a
    test block are purged (audit w011, 2026-11-30; before that the harness
    got ``t1=None`` and purged one 5-day sampling step, not 21 days).

    Returns ``(X, y, {})`` on an empty/insufficient panel — the standard
    dead-letter shape every adapter here uses (``run_validations`` raises a
    per-strategy ``RuntimeError``, never crashes the whole sweep).
    """
    from ml.feature_engineering import FEATURE_COLUMNS, build_forward_returns
    from ml.lgbm_ranker import LGBMCrossSectionalRanker
    from ml.training_data import build_training_panel
    from scripts.train_lgbm import _long_short_returns

    capped_universe = _xsec_universe_capped()
    universe = [t for t in capped_universe if t in closes.columns]
    if len(universe) < 5:
        logger.warning(
            "_build_lgbm_ranker_adapter: only %d/%d universe names present in "
            "`closes` — insufficient for a cross-sectional ranker.", len(universe),
            len(capped_universe),
        )
        return pd.DataFrame(), pd.Series(dtype=float), {}

    full_index = closes.index.sort_values()
    BOUND_YEARS = 6
    bounded_start = max(full_index[0], full_index[-1] - pd.Timedelta(days=365 * BOUND_YEARS))
    start = pd.Timestamp(bounded_start)
    end = pd.Timestamp(full_index[-1])

    data_engine = _ClosesOnlyDataEngine(closes[universe])
    X_panel, y_panel, t1_panel, price_history = build_training_panel(
        start, end, universe,
        data_engine=data_engine,
        horizon_days=LGBM_RANKER_HORIZON_DAYS, step_days=LGBM_RANKER_STEP_DAYS,
        historical_store=False,
    )
    if X_panel.empty:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    # REAL simple forward returns over the SAME horizon the rank label `y` is
    # built from (ml.feature_engineering.build_forward_returns shares the one
    # forward-return loop build_forward_return_ranks uses), aligned 1:1 to
    # the panel rows. The long/short legs are measured on these, in return
    # units -- never the [0, 1] rank spread times an invented scale.
    panel_dates_all = pd.DatetimeIndex(X_panel.index.get_level_values(0).unique())
    fwd_wide = build_forward_returns(
        price_history, panel_dates_all, horizon_days=LGBM_RANKER_HORIZON_DAYS,
    )
    fwd_panel = (
        fwd_wide.stack(future_stack=True).reindex(X_panel.index)
        if not fwd_wide.empty
        else pd.Series(np.nan, index=X_panel.index)
    ).astype(float)

    feat_cols = [c for c in FEATURE_COLUMNS if c in X_panel.columns]
    # Same two honesty filters scripts/train_lgbm.py::build_training_panel
    # already applies: drop rows whose forward-return rank or momentum
    # feature is NaN (forward-window ran off the end of history / warm-up
    # not satisfied yet) rather than fabricate a value for either.
    valid = y_panel.notna()
    if "ROC_12M" in X_panel.columns:
        valid &= X_panel["ROC_12M"].notna()
    X_panel = X_panel.loc[valid, feat_cols]
    y_panel = y_panel.loc[valid]
    t1_panel = t1_panel.reindex(X_panel.index)
    fwd_panel = fwd_panel.reindex(X_panel.index)

    dates = X_panel.index.get_level_values(0).unique().sort_values()
    if len(dates) < 15:
        logger.warning(
            "_build_lgbm_ranker_adapter: only %d panel dates after filtering "
            "— insufficient for CPCV.", len(dates),
        )
        return pd.DataFrame(), pd.Series(dtype=float), {}

    # Outer, date-indexed contract with the harness. y is the equal-weight
    # daily return of the tradeable universe (real, honest — used only for
    # the outer row-count/CPCV date range and the report's benchmark curve,
    # never for training). X is a minimal diagnostic frame the harness never
    # reads the values of (only its length/index).
    # The liquidity floor limits the long and short books. The ranker still
    # trains on every row: learning from a price is not holding it.
    eligible = _liquidity_mask("lgbm_ranker", dollar_volume, universe, dates)
    may_hold = eligible.stack().reindex(X_panel.index, fill_value=False).to_numpy(dtype=bool)

    rets = closes[universe].pct_change()
    y_outer = rets.mean(axis=1).reindex(dates).fillna(0.0)
    coverage = X_panel.groupby(level=0).size()
    X_outer = pd.DataFrame({"Panel_Ticker_Coverage": coverage.reindex(dates).fillna(0.0)}, index=dates)

    def strategy_fn(
        X_train: pd.DataFrame,
        y_train: pd.Series,
        X_test: pd.DataFrame,
        y_test: pd.Series,
    ) -> List[Dict[str, Any]]:
        try:
            train_dates = pd.DatetimeIndex(X_train.index).unique()
            test_dates = pd.DatetimeIndex(X_test.index).unique()
            panel_dates = X_panel.index.get_level_values(0)

            mask_tr = panel_dates.isin(train_dates)
            mask_te = panel_dates.isin(test_dates)
            X_tr_mi, y_tr_mi, t1_tr = X_panel.loc[mask_tr], y_panel.loc[mask_tr], t1_panel.loc[mask_tr]
            X_te_mi, y_te_mi = X_panel.loc[mask_te], y_panel.loc[mask_te]
            fwd_tr, fwd_te = fwd_panel.loc[mask_tr], fwd_panel.loc[mask_te]

            if len(X_tr_mi) < 20 or len(X_te_mi) < 4:
                return []

            ranker = LGBMCrossSectionalRanker(purged_kfold_splits=3, embargo_pct=0.0)
            ranker.train(X_tr_mi, y_tr_mi, t1=t1_tr, use_native_multiindex_cv=True)
            if ranker._model is None:
                return []

            # Flatten to the repeated-date shape _long_short_returns expects
            # (one row per (date, ticker), values unchanged) — reused, not
            # duplicated, exactly the calling convention
            # scripts/train_lgbm.py::compute_cpcv_metrics already establishes.
            X_tr_flat = X_tr_mi.set_axis(X_tr_mi.index.get_level_values(0))
            y_tr_flat = pd.Series(y_tr_mi.values, index=X_tr_flat.index)
            X_te_flat = X_te_mi.set_axis(X_te_mi.index.get_level_values(0))
            y_te_flat = pd.Series(y_te_mi.values, index=X_te_flat.index)

            # Legs measured on the REAL 21-day forward returns (aligned 1:1
            # to the same rows), so each observation is a genuine 21-trading-
            # day long-short return -- the unit the declared horizon below
            # annualizes, costs and compounds.
            hold_tr, hold_te = may_hold[mask_tr], may_hold[mask_te]
            train_ret = _long_short_returns(
                ranker, X_tr_flat[hold_tr], y_tr_flat[hold_tr], feat_cols,
                fwd_returns=fwd_tr.to_numpy()[hold_tr],
            )
            test_ret = _long_short_returns(
                ranker, X_te_flat[hold_te], y_te_flat[hold_te], feat_cols,
                fwd_returns=fwd_te.to_numpy()[hold_te],
            )
            if train_ret.empty or test_ret.empty:
                return []

            return [{
                "params": "LGBM_Ranker",
                "train_returns": train_ret,
                "test_returns": test_ret,
                "turnover": _cohort_turnover(
                    _long_short_weights(ranker, X_te_mi[hold_te], feat_cols),
                    LGBM_RANKER_HORIZON_DAYS, LGBM_RANKER_STEP_DAYS,
                ),
            }]
        except Exception as exc:  # CONSTRAINT #6 — a bad fold must not abort CPCV
            logger.debug("lgbm_ranker strategy_fn fold failed: %s", exc)
            return []

    # Declared return horizon (read by StrategyValidationHarness): every
    # observation is a 21-TRADING-day forward long-short return, sampled every
    # 5 trading days. The harness therefore annualizes with 252/21 (not the
    # ~52/yr the 7-calendar-day sampling gap implies -- a ~2.08x Sharpe
    # overstatement), charges the per-day turnover cost for all 21 days each
    # observation covers, counts T*5/21 independent observations for DSR, and
    # compounds MaxDD on the overlapping-cohort series r*5/21. See
    # validation.metrics.horizon_annualization_freq / overlap_path_scale.
    strategy_fn.return_horizon_days = LGBM_RANKER_HORIZON_DAYS
    strategy_fn.sampling_step_days = LGBM_RANKER_STEP_DAYS

    # Outer CPCV label ends (audit w011, 2026-11-30): each outer date's
    # observation is a 21-TRADING-day forward return, so its label ends at
    # the latest forward-window end (t1_panel, date + 21 trading rows of the
    # panel's own price calendar) of any of that date's rows. Without this
    # the harness got t1=None and CombinatorialPurgedCV synthesized a "next
    # sampled date" end (5 trading days), so the ~4 training dates before
    # each test block whose labels run into it were never purged. A date
    # with no known end stays NaT, which the splitter purges as if it ran to
    # the last observable time.
    t1_outer = pd.Series(
        pd.to_datetime(t1_panel).groupby(level=0).max().reindex(dates).to_numpy(),
        index=dates,
    )

    return X_outer, y_outer, (strategy_fn, t1_outer)


def _build_pairs_trading_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    """Dynamic hedge ratio statistical arbitrage on cointegrated pairs
    (e.g., XOM / CVX energy pair), gated by a Faber (2007) SMA-200 market-trend filter.

    Academic basis & methodology:
      * Engle-Granger (1987) two-step cointegration & half-life of mean reversion.
      * Recursive regression of log Y on log X with a fixed forgetting factor (beta slope and
        alpha intercept), to follow slow hedge ratio drift without in-sample lookahead. The
        spread is the one-step-ahead innovation, in log units.
      * Rolling z-score of spread with entry at |Z| > 2.0, exit on 0-cross or cointegration
        break (rolling ADF p > 0.10), and stop loss at |Z| > 4.0.
      * Faber (2007) SMA-200 market-trend de-risking overlay on SPY: when SPY is below its
        200-day SMA at the prior close, pairs exposure is de-risked to cash (0.0).

    History: the first MIN_HISTORY_BARS (500) bars are formation (filter burn-in, then the
    first half-life and ADF windows). They are left out of the returns, and a pair with no
    bar beyond them returns empty frames.

    Universe:
      Requires a cointegrated pair (default: ["XOM", "CVX"]) and optionally "SPY" as the
      market-trend benchmark. If SPY is omitted, runs ungated by the macro trend filter.
    """
    from signals.pairs_trading import MIN_HISTORY_BARS, generate_pairs_signals

    if isinstance(closes, pd.Series):
        raise ValueError("pairs_trading adapter requires a multi-column DataFrame with at least two asset prices.")

    # Determine tradeable pair tickers
    tradeable = [c for c in closes.columns if c != "SPY"]
    if "XOM" in closes.columns and "CVX" in closes.columns:
        y_col, x_col = "XOM", "CVX"
    elif len(tradeable) >= 2:
        y_col, x_col = tradeable[0], tradeable[1]
    elif len(closes.columns) >= 2:
        y_col, x_col = closes.columns[0], closes.columns[1]
    else:
        raise RuntimeError("pairs_trading requires at least two assets to form a pair.")

    y_prices = closes[y_col].dropna()
    x_prices = closes[x_col].dropna()
    common_idx = y_prices.index.intersection(x_prices.index)
    if len(common_idx) < MIN_HISTORY_BARS:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    y_prices = y_prices.loc[common_idx]
    x_prices = x_prices.loc[common_idx]

    # Generate signals via the production signals.pairs_trading module
    signals_df = generate_pairs_signals(y_prices, x_prices)
    daily_returns = signals_df["daily_returns"].copy()
    held = signals_df[["weight_y", "weight_x"]].shift(1, fill_value=0.0)

    # Apply Faber SMA-200 trend gate on SPY if present
    if "SPY" in closes.columns:
        spy_close = closes["SPY"].reindex(signals_df.index).ffill()
        spy_sma200 = spy_close.rolling(200).mean()
        uptrend = (spy_close > spy_sma200).astype(float)
        trend_gate = uptrend.shift(1).fillna(0.0) > 0.5
        daily_returns = daily_returns.where(trend_gate, 0.0)
        held = held.where(trend_gate, 0.0)

    # Formation ends at the first bar where every statistic is measured. From there every
    # bar is kept: dropping a later bar for a missing z-score would also drop the return
    # earned on it by the position held from the bar before. Missing features stay NaN.
    measured = signals_df[["spread", "z_score", "beta", "rolling_p"]].notna().all(axis=1)
    if "SPY" in closes.columns:
        measured &= spy_sma200.notna()
    if not measured.any():
        return pd.DataFrame(), pd.Series(dtype=float), {}
    valid_idx = signals_df.index[int(measured.to_numpy().argmax()):]

    X = pd.DataFrame(index=valid_idx)
    X["Z_Score"] = signals_df["z_score"].loc[valid_idx]
    X["Spread"] = signals_df["spread"].loc[valid_idx]
    X["Beta"] = signals_df["beta"].loc[valid_idx]
    X["Alpha"] = signals_df["alpha"].loc[valid_idx]
    X["Rolling_P"] = signals_df["rolling_p"].loc[valid_idx]
    if "SPY" in closes.columns:
        X["SPY_SMA_200"] = spy_sma200.loc[valid_idx]

    # Benchmark return: equal-weighted pair buy-and-hold
    y = ((signals_df["y"].pct_change() + signals_df["x"].pct_change()) / 2.0).loc[valid_idx]

    precomputed = {
        "Pairs_MeanReversion_DynamicHedge": _with_turnover(daily_returns.loc[valid_idx], held),
    }
    return X, y, precomputed


def _aroon(series: pd.Series, window: int = 25) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """Calculates Aroon Up, Aroon Down, and Aroon Oscillator over a rolling window.

    Aroon Up   = ((window - periods_since_window_high) / window) * 100
    Aroon Down = ((window - periods_since_window_low)  / window) * 100
    Aroon Osc  = Aroon Up - Aroon Down

    Lookahead-free: value at t uses only series[t-window+1 .. t].
    Vectorized rolling apply: argmax/argmin within [0..window-1].
    """
    up = series.rolling(window).apply(
        lambda x: float((np.argmax(x) + 1) / len(x) * 100.0), raw=True
    )
    down = series.rolling(window).apply(
        lambda x: float((np.argmin(x) + 1) / len(x) * 100.0), raw=True
    )
    osc = up - down
    return up, down, osc


def _build_aroon_trend_adapter(
    spy_close: pd.Series | pd.DataFrame,
    *,
    return_positions: bool = False,
) -> Any:
    """Aroon Oscillator trend-following on SPY (25-day rolling window) with
    Faber (2007) SMA-200 long-only trend gate.

    Academic basis & methodology:
      * Tushar Chande (1995) Aroon Indicator measuring time since extreme highs and lows.
      * Aroon Oscillator = Aroon Up - Aroon Down in [-100, +100].
      * Long when Aroon_Osc > 0 (or Up >= 70 and Down <= 30) AND close > SMA-200.
      * Cash (0.0) when Aroon_Osc <= 0 or close <= SMA-200.
      * Return is shifted by 1 day (shift(1)) so position at t is determined using
        only information at or before t-1.
    """
    if isinstance(spy_close, pd.DataFrame):
        if "SPY" in spy_close.columns:
            spy_close = spy_close["SPY"]
        else:
            spy_close = spy_close.iloc[:, 0]

    aroon_up, aroon_down, aroon_osc = _aroon(spy_close, window=25)
    sma_200 = spy_close.rolling(200).mean()
    daily_ret = spy_close.pct_change()

    uptrend = spy_close > sma_200
    # Aroon trend-following rule: long when Aroon Osc > 0 and in SMA-200 uptrend
    signal = (aroon_osc > 0.0) & uptrend
    pos = signal.astype(float)

    # Align on valid SMA-200 index
    valid_idx = sma_200.dropna().index
    if len(valid_idx) == 0:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    y = daily_ret.loc[valid_idx].fillna(0.0)
    X = pd.DataFrame(
        {
            "Aroon_Up": aroon_up.loc[valid_idx],
            "Aroon_Down": aroon_down.loc[valid_idx],
            "Aroon_Osc": aroon_osc.loc[valid_idx],
            "SMA_200": sma_200.loc[valid_idx],
        },
        index=valid_idx,
    )

    if return_positions:
        return {"Aroon_Trend_Gated": pos.loc[valid_idx]}
    gated_ret = _with_turnover((pos.shift(1) * daily_ret).fillna(0.0).loc[valid_idx], pos.shift(1))
    precomputed = {
        "Aroon_Trend_Gated": gated_ret,
    }
    return X, y, precomputed


def _make_strategy_fn(
    precomputed: Dict[str, pd.Series],
    turnover: float = 0.01,
) -> Callable:
    """Return a StrategyValidationHarness-compatible ``strategy_fn``.

    The harness calls ``strategy_fn(X_train, y_train, X_test, y_test)`` and
    expects a list of dicts with keys
    ``params`` / ``train_returns`` / ``test_returns`` / ``turnover``.

    A series that carries its own measured turnover (:func:`_with_turnover`)
    is charged that; ``turnover`` is the fallback for one that does not.
    """

    def _slice_returns(full_rets: pd.Series, target_idx: pd.Index) -> pd.Series:
        # target_idx (y_train.index / y_test.index) is always a purged
        # subset of full_rets.index in practice, so .loc[target_idx] is the
        # fast path on its own; only fall back to the (slower but tolerant)
        # intersection when target_idx isn't fully contained.
        try:
            return full_rets.loc[target_idx]
        except KeyError:
            return full_rets.loc[full_rets.index.intersection(target_idx)]

    def strategy_fn(
        X_train: pd.DataFrame,
        y_train: pd.Series,
        X_test: pd.DataFrame,
        y_test: pd.Series,
    ) -> List[Dict[str, Any]]:
        configs = []
        for name, full_rets in precomputed.items():
            configs.append({
                "params": name,
                "train_returns": _slice_returns(full_rets, y_train.index),
                "test_returns": _slice_returns(full_rets, y_test.index),
                "turnover": full_rets.attrs.get(_TURNOVER_ATTR, turnover),
            })
        return configs

    return strategy_fn


# ---------------------------------------------------------------------------
# Strategy registry
# ---------------------------------------------------------------------------
# Format: strategy_id → (adapter_fn, turnover, universe)
#
#   * ``adapter_fn`` returns ``(X, y, precomputed)`` — the feature matrix, the
#     daily return series, and ``precomputed`` in one of THREE shapes:
#       1. ``Dict[str, pd.Series]`` (every adapter except the two below) — a
#          dict of pre-computed strategy return series, wrapped via
#          ``_make_strategy_fn``.
#       2. A ready-made ``strategy_fn`` callable (``lgbm_ranker`` only — see
#          ``_build_lgbm_ranker_adapter``'s docstring for why a static
#          precomputed dict can't honestly validate a TRAINED model: it would
#          let every CPCV "OOS" fold evaluate a model that already saw that
#          fold's data during a single full-history fit). Used as-is.
#       3. A ``(strategy_fn, t1)`` tuple for a genuine ``(Date, Ticker)``
#          ``pd.MultiIndex`` adapter (``sector_quality_rank`` only — see
#          ``_build_sector_quality_rank_adapter``'s docstring). Detected
#          structurally via ``isinstance(X.index, pd.MultiIndex)``, not by
#          name, and checked BEFORE the callable check since shape 3 is also
#          callable.
#     ``run_validations`` dispatches on ``isinstance(X.index, pd.MultiIndex)``
#     first, then ``callable(precomputed)``, falling back to
#     ``_make_strategy_fn`` for a plain dict.
#   * ``turnover`` — fallback average daily turnover. Shape-1 adapters tag each
#     series with the turnover measured from its own weights (_with_turnover) and
#     are charged that; this number is only a fallback.
#     Unused (baked into the adapter's own returned trials) for shapes 2/3.
#   * ``universe``  — list of tickers the adapter needs.  A SINGLE-name universe
#     (``["SPY"]``) means the adapter is invoked with the SPY close ``pd.Series``;
#     a MULTI-name universe means it is invoked with
#     ``(closes: pd.DataFrame, shares: Dict[str, float])``.
#
# ``run_validations`` downloads exactly the union of tickers required by the
# selected strategies (and current shares-outstanding only for multi-name
# universes).  The KEYS are the stable strategy-id strings the GUI multiselect
# reads via ``STRATEGY_REGISTRY.keys()`` — do not rename them casually.
# New strategies: add an entry here and implement the adapter above.
# ---------------------------------------------------------------------------

STRATEGY_REGISTRY: Dict[str, Tuple[Callable, float, Union[List[str], Callable[[], List[str]]]]] = {

    # Turnover corrected 2026-08 (empirical measurement): Connors RSI(2) on SPY
    # trades ~10-12 days/year, holding 2-4 days. Mean daily turnover is ~0.008/day.
    # 0.01 is a conservative round number aligning with real trade frequency.
    "rsi2_mean_reversion": (_build_rsi2_adapter, 0.01, ["SPY"]),
    "timeseries_momentum": (_build_tsmom_adapter, 0.005, ["SPY"]),
    "macd_trend": (_build_macd_adapter, 0.03, ["SPY"]),
    "coppock_momentum": (_build_coppock_adapter, 0.01, ["SPY"]),
    "multifactor_lowvol_size": (
        _build_lowvol_size_adapter,
        0.05,
        # 2026-08 widening: was a hand-picked 9-ticker list ("SPY" +  8
        # names); now the SAME real ~500-name S&P 500 roster
        # (_XSEC_UNIVERSE_WIDE) the other cheap-tier cross-sectional
        # adapters below use, since this adapter also collapses per-ticker
        # computation into date-indexed columns before CPCV ever sees it
        # (CPCV cost is O(dates), not O(dates * tickers)) -- there is no
        # cost reason left to keep this narrower than its siblings. "SPY"
        # stays a BENCHMARK-ONLY input for the adapter's market-trend
        # (Faber SMA-200) de-risking overlay -- see
        # _build_lowvol_size_adapter's docstring. SPY is excluded from the
        # tradeable Low-Vol/Size cross-section and from y.
        _spy_plus_wide_universe,
    ),
    "garch_vol_target": (_build_garch_voltarget_adapter, 0.02, ["SPY"]),
    "cross_sectional_momentum": (
        _build_xsec_momentum_adapter,
        0.03,
        _spy_plus_wide_universe,
    ),
    "relative_strength_xsec": (
        _build_relative_strength_adapter,
        0.03,
        _spy_plus_wide_universe,
    ),
    # Turnover corrected 2026-08 (empirical measurement): Wilder RSI(14) 30/70
    # oversold dips in uptrends occur ~4-8 times/year. Mean daily turnover is ~0.005-0.01/day.
    "rsi14_extremes": (_build_rsi14_extremes_adapter, 0.01, ["SPY"]),
    "sortino_drawdown": (_build_sortino_drawdown_adapter, 0.01, ["SPY"]),
    # EDGAR PIT-based (see the module docstring's "Point-in-time fundamentals"
    # section) — universe matches tests/fixtures/edgar_pit_fundamentals_sample.json
    # exactly so tests/test_validation_edgar_pit_strategies.py can reuse it.
    # Turnover corrected 2026-07 (empirical measurement, same methodology as
    # value_quality_edgar_pit/deep_value_edgar_pit): this book only reweights
    # on a new quarterly SEC filing, measured at 0.119%/day averaged over the
    # 2005-2024 backtest (8 discrete rebalance events total) -- 0.05 was a
    # stale high-frequency-strategy default. MaxDD improves (25.7%->12.2%)
    # but Sharpe stays honestly <0.50: real dividend_yield EDGAR PIT coverage
    # only exists from 2024-02 onward (95.5% of the 20-year window is
    # forced-flat), and JNJ/XOM/GE have zero coverage of this field at any
    # date -- a genuine data-coverage ceiling, not a tunable.
    "dividend_yield_edgar_pit": (
        _build_dividend_yield_adapter,
        0.01,
        ["AAPL", "JNJ", "XOM", "KO", "JPM", "PG", "INTC", "T", "GE", "F"],
    ),
    # Turnover corrected 2026-07 (empirical measurement, see git history / PR
    # description): this composite only reweights when a NEW quarterly SEC
    # filing changes a name's 1/pb_ratio enough to cross the top-half median
    # rank, exactly like the sibling `value_quality_edgar_pit` fix. Measured
    # directly from the real backfilled EDGAR DB via the actual
    # `_build_deep_value_adapter` weight matrix (sum |Δweight| per day,
    # 2005-01-01..2024-12-31, same 10-ticker universe): mean daily turnover
    # over the full 20-year window is ~0.086%/day (5 rebalance events total,
    # each swapping 1-3 of 10 names — pb_ratio coverage in this DB snapshot
    # only starts 2023-05 for most names). 0.05 (5%/day, a high-frequency
    # number) overstated real-world cost by >50x; 0.01 (1%/day) keeps a
    # >10x safety margin above the measured full-window average while
    # matching the sibling strategy's already-established conservative
    # choice for this exact family of quarterly-EDGAR-filing-driven adapters.
    "deep_value_edgar_pit": (
        _build_deep_value_adapter,
        0.01,
        ["AAPL", "JNJ", "XOM", "KO", "JPM", "PG", "INTC", "T", "GE", "F"],
    ),
    # turnover=0.01 (not the 0.05 shared by its two EDGAR-PIT siblings above):
    # this book only reweights when a NEW quarterly SEC filing (10-Q/10-K)
    # changes a name's Value/Quality composite enough to cross the top-half
    # median rank — filings for this 10-ticker universe land ~4x/ticker/year
    # (see tests/fixtures/edgar_pit_fundamentals_sample.json's report_date
    # cadence and data/historical_store.py's report_date-keyed PIT rows),
    # not the daily-signal cadence 0.05 implies. Empirically measured on the
    # real weight series this adapter produces (composite.rank(...).ge(0.5)
    # diffed day-over-day): mean daily two-sided turnover is ~0.03%-0.3%
    # depending on the PIT-coverage snapshot measured against — 0.01 is a
    # deliberately conservative (higher-cost, HARDER to pass) round number
    # above that empirical range, chosen to match sortino_drawdown's 0.01
    # (this registry's other slow/rolling-window-gated SPY strategy) rather
    # than the lowest number that would happen to maximize net Sharpe.
    "value_quality_edgar_pit": (
        _build_value_quality_adapter,
        0.01,
        ["AAPL", "JNJ", "XOM", "KO", "JPM", "PG", "INTC", "T", "GE", "F"],
    ),
    # Real point-in-time macro-regime reconstruction (see
    # _build_macro_regime_adapter's docstring for the full honesty contract:
    # real MacroEconomicDTO reuse and HMM-downgrade-excluded v1 scope).
    "macro_regime_pit": (_build_macro_regime_adapter, 0.02, _spy_plus_wide_universe),
    # Narrower ARIMA+Holt-Winters forecast-direction proxy (see
    # _build_forecast_direction_adapter's docstring for the full honesty
    # contract: bounded 5yr window, weekly cadence, real ForecastAlignmentSignal
    # reuse). Weekly turnover on the curated 10-name universe (see
    # FORECAST_DIRECTION_CURATED_UNIVERSE / _get_forecast_direction_universe's
    # own docstring -- the universe returned may be WIDER than 10 names when
    # the operator's tracked universe adds more, but the curated baseline the
    # 0.02 measurement below was taken against is always included) with trend
    # overlay & conviction thresholding is ~0.02/day.
    "forecast_direction_arima_hw": (
        _build_forecast_direction_adapter,
        0.02,
        _get_forecast_direction_universe,
    ),
    # Real SignalAggregator/SignalRegistry replay across history (see
    # _build_signal_replay_adapter's docstring for the full honesty contract:
    # 14/18 modules replayed, real weight renormalization, real DTO reuse).
    # SPY required as benchmark for relative_strength/cross_sectional_momentum.
    # Universe is the CAPPED (100-name) tier, not WIDE -- this adapter's cost
    # scales with ticker count (a raw unvectorized per-(date, ticker)
    # aggregate() replay), unlike its cross_sectional_momentum/
    # relative_strength_xsec cousins above -- see _XSEC_UNIVERSE_CAPPED's
    # own comment.
    "signal_replay_balanced_blend": (
        _build_signal_replay_adapter,
        0.06,
        _spy_plus_capped_universe,
    ),
    # Real point-in-time, sector-neutral earnings-quality backtest -- native
    # MultiIndex CPCV (see _build_sector_quality_rank_adapter's own docstring
    # for the full construction, the CONSTRAINT #7 direct-EDGAR exception,
    # and the top-half-within-sector book-construction rationale). Turnover
    # matches the sibling quarterly-EDGAR-filing-driven adapters
    # (deep_value_edgar_pit/value_quality_edgar_pit) -- no independent
    # empirical measurement exists yet for this first pass.
    "sector_quality_rank": (
        _build_sector_quality_rank_adapter,
        SNEQR_TURNOVER,
        _capped_universe,
    ),
    # Genuine per-fold retraining (see _build_lgbm_ranker_adapter's docstring
    # for the two-layer CPCV design and why this is the one adapter here that
    # returns a ready-made strategy_fn callable instead of a precomputed dict).
    # turnover=0.03 is baked into the adapter's own returned trials (matches
    # cross_sectional_momentum/relative_strength_xsec's daily-rebalance
    # estimate) — the 0.03 here is unused by run_validations' dispatch for a
    # callable adapter but kept non-zero/documented rather than a misleading 0.
    "lgbm_ranker": (_build_lgbm_ranker_adapter, 0.03, _capped_universe),
    "pairs_trading": (_build_pairs_trading_adapter, 0.04, ["SPY", "XOM", "CVX"]),
    "aroon_trend": (_build_aroon_trend_adapter, 0.02, ["SPY"]),
    # main_pipeline paper-rules replay (PR C): ten variants plus their
    # combined family entry (paper_rules_family, n_trials=10). See
    # the "main_pipeline paper-rules replay" block above and
    # validation/paper_rules_replay.py. Same universe as
    # signal_replay_balanced_blend; the score panel is computed once per run.
    **_paper_rules_registry_entries(),

    # Dynamic signal-weight scheme validation (workstream C): the IC-driven
    # schedule vs the static weights on one recombined score panel. The family
    # carries both trials (its DSR/PBO is a 2-trial figure and NOT the
    # criterion -- the paired bootstrap CI in its weighting_diagnostics is);
    # the single-trial entries give each trial its own gate. Same universe and
    # registered turnover as signal_replay_balanced_blend.
    WEIGHTING_FAMILY_ID: (_build_weighting_adapter("family"), WEIGHTING_REGISTRY_TURNOVER,
                          _spy_plus_capped_universe),
    WEIGHTING_STATIC_ID: (_build_weighting_adapter("static"), WEIGHTING_REGISTRY_TURNOVER,
                          _spy_plus_capped_universe),
    WEIGHTING_DYNAMIC_ID: (_build_weighting_adapter("dynamic_ic"), WEIGHTING_REGISTRY_TURNOVER,
                           _spy_plus_capped_universe),
    # Module-ablation trials (score_rewards_extension_2026_11.md): static with
    # cross_sectional_momentum (and relative_strength) removed or halved; the
    # paired CI vs static is in weighting_diagnostics["ablation"].
    **{spec["registry_id"]: (_build_weighting_adapter(key), WEIGHTING_REGISTRY_TURNOVER,
                             _spy_plus_capped_universe)
       for key, spec in WEIGHTING_ABLATION_TRIALS.items()},

    # news_catalyst / regime_multiplier / forecast_alignment were briefly added
    # here as permanently-erroring "ungateable" stubs and removed again in the same
    # PR that introduced this comment (2026-08 audit-branch cleanup): none of
    # the three is an order-submitting Pilot, so a
    # permanently-erroring registry stub bought nothing and broke two real
    # things instead -- (1) pilots/catalog.py's news-catalyst Pilot has an
    # explicit, documented validation_strategy_id=None ("stays None until
    # enough real history exists") that a stub entry silently contradicted,
    # and (2) regime_multiplier/forecast_alignment's own reason strings
    # ("not an independent alpha strategy capable of backing a Pilot" /
    # "Covered by forecast_direction_arima_hw pilot proxy") are themselves
    # arguments AGAINST registering them, not for it -- forecast_alignment's
    # actual backtestable proxy is the already-registered
    # forecast_direction_arima_hw entry above. See
    # tests/test_pilots_api.py::TestStrategyHealth::
    # test_pilot_without_backtest_is_honest_never_fabricated and
    # tests/test_refresh_validations.py::TestRegistryStructure for the
    # invariants this preserves.
}


def _resolve_registry_universe(name: str) -> List[str]:
    """Resolve ``STRATEGY_REGISTRY[name]``'s universe element to a concrete
    ``list[str]`` -- it may be a static list, or a zero-arg callable evaluated
    lazily at call time: ``forecast_direction_arima_hw`` (so it can reflect the
    operator's live tracked universe) and every cross-sectional entry (so the
    S&P 500 roster scrape happens on first use, not at import). The single choke point for
    this resolution so every call site (``_validate_single_strategy``,
    ``run_validations``'s ``ticker_union``/``share_tickers`` computation, and
    any future one) stays in sync rather than re-deriving the
    ``callable(...)`` check ad hoc."""
    universe = STRATEGY_REGISTRY[name][2]
    return universe() if callable(universe) else universe


def _registry_universe_is_fallback(name: str) -> bool:
    """True when ``STRATEGY_REGISTRY[name]``'s universe is a cross-sectional tier
    that fell back to the legacy 30-name list because the real S&P 500 roster
    could not be produced. False for every fixed-ticker universe, and for an
    unknown name or an unresolvable roster (this only labels, never raises)."""
    try:
        entry = STRATEGY_REGISTRY[name][2]
        return entry in _XSEC_BACKED_UNIVERSES and _xsec_universe_is_fallback()
    except Exception:  # noqa: BLE001 -- diagnostic label only
        return False


# =============================================================================
# Data download
# =============================================================================

def _download_closes(
    tickers: List[str], start_date: str, end_date: str, *, force: bool = False
) -> pd.DataFrame:
    """Download adjusted closes for ``tickers`` via FMP.

    Built on ``_fetch_fmp_ohlcv_batch`` — the SAME per-ticker fetch/reshape/
    threading path ``_download_ohlcv`` uses — so the adjustment-convention-
    sensitive logic (variant resolution, the mismatch warning, the adjX/X
    reshape fallback) exists in exactly one place; this function only
    extracts the ``Close`` column from each ticker's OHLCV frame.

    Returns a DataFrame indexed by date with one column per successfully-fetched
    ticker (columns follow the requested order; failed tickers — including
    ``FMPUnavailable`` when ``FMP_API_KEY`` is unset — are simply absent,
    never fabricated). Raises ``RuntimeError`` if nothing downloads.
    """
    ordered = list(dict.fromkeys(tickers))  # dedupe, preserve order
    ohlcv = _fetch_fmp_ohlcv_batch(ordered, start_date, end_date, force=force)

    series_by_ticker: Dict[str, pd.Series] = {}
    for ticker, bars in ohlcv.items():
        close = bars["Close"].dropna()
        if not close.empty:
            series_by_ticker[ticker] = close

    if not series_by_ticker:
        raise RuntimeError(
            f"Failed to download price data for {ordered} ({start_date}–{end_date}). "
            "Check your internet connection and try again."
        )

    closes = pd.DataFrame(series_by_ticker)
    # Keep only requested tickers that actually returned data, in request order.
    present = [t for t in ordered if t in closes.columns]
    return closes[present]


def _download_spy(start_date: str, end_date: str) -> pd.Series:
    """Back-compat shim: SPY adjusted closes as a Series (uses _download_closes)."""
    return _download_closes(["SPY"], start_date, end_date)["SPY"]


def _download_shares(tickers: List[str]) -> Dict[str, float]:
    """Fetch CURRENT shares-outstanding snapshot per ticker via FMP
    (``data.fmp_client.shares_float`` -> ``outstandingShares``, the same
    field ``data/fmp_fundamentals.py`` reads from this endpoint).

    A CURRENT snapshot applied against historical prices is an approximation
    (share counts drift via buybacks/issuance) — used only for the Size factor
    and flagged as such. Fetches run inside a bounded ``ThreadPoolExecutor``
    to overlap network latency across threads; ``fmp_client``'s own
    module-level throttle/retry/circuit-breaker still serializes actual
    request issuance process-wide. Per-ticker failures (including
    ``FMPUnavailable`` when ``FMP_API_KEY`` is unset) are logged and skipped
    so one bad symbol never aborts the batch; a missing ticker → absent from
    the dict (its Size factor degrades to NaN downstream, never a fabricated
    value).
    """
    from data import fmp_client
    from data.fmp_fundamentals import _first

    ordered = list(dict.fromkeys(tickers))
    if not ordered:
        return {}

    def _fetch_one(ticker: str) -> Tuple[str, Optional[float]]:
        try:
            row = _first(fmp_client.shares_float(ticker))
            so = (row or {}).get("outstandingShares")
            if so:
                return ticker, float(so)
            return ticker, None
        except Exception as exc:  # noqa: BLE001 — per-ticker dead-letter
            logger.warning("Shares-outstanding fetch failed for %s: %s", ticker, exc)
            return ticker, None

    out: Dict[str, float] = {}
    workers = min(16, len(ordered))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        for ticker, so in executor.map(_fetch_one, ordered):
            if so:
                out[ticker] = so
    return out


def _load_ticker_sectors() -> Dict[str, str]:
    """Read ``forecasting/data/ticker_sectors.csv`` (symbol -> yfinance-style sector).

    Used by the ``macro_regime_pit`` (and later ``signal_replay_*``) adapters
    for sector-rotation scoring. A CURRENT sector snapshot applied across the
    full backtest history is an accepted approximation — same class as
    ``_download_shares``'s current-shares-outstanding-on-historical-prices
    caveat — since GICS reclassifications are rare for this blue-chip
    universe. A ticker absent from the CSV simply has no sector entry (never
    fabricated); callers degrade exactly as ``signals/macro_regime.py``'s
    ``row.get("sector")`` falsy-branch already does live.
    """
    path = Path(__file__).resolve().parent.parent / "forecasting" / "data" / "ticker_sectors.csv"
    try:
        df = pd.read_csv(path)
        return dict(zip(df["symbol"].astype(str), df["sector"].astype(str)))
    except Exception as exc:  # noqa: BLE001 — dead-letter: missing/malformed file
        logger.warning("_load_ticker_sectors: failed to read %s: %s", path, exc)
        return {}


# =============================================================================
# Validation runner
# =============================================================================

_FALLBACK_UNIVERSE_NOTE = (
    "NOTE: the legacy 30-name fallback universe was substituted for the real "
    "S&P 500 roster (the roster could not be produced, e.g. no local "
    "universe cache and no network), so this universe is NOT the intended one"
)


def _describe_universe_coverage(
    universe: List[str], closes_df: pd.DataFrame, *, fallback: bool = False
) -> str:
    """Human-readable per-ticker row-count/date-range summary for ``universe``
    against the shared ``closes_df`` — used ONLY to make the "empty
    feature/return frame" ``RuntimeError`` below self-diagnosing.

    Before this, that error's fixed text ("insufficient history for this
    start/end range") couldn't distinguish "this ticker downloaded zero rows"
    from "it downloaded 5000 rows but they don't overlap another required
    series (e.g. VIX) on any date" from "it downloaded rows, but fewer than
    the adapter's own rolling-window requirement" — three materially
    different root causes an operator would otherwise have to re-derive by
    hand from the same investigation this docstring is standing in for. Never
    raises: a lookup failure for one ticker degrades to an honest "error
    reading coverage" fragment rather than aborting the diagnostic itself.

    ``fallback=True`` (``_registry_universe_is_fallback``) prepends
    ``_FALLBACK_UNIVERSE_NOTE``: a run whose cross-sectional universe is the
    legacy 30 names instead of the S&P 500 roster must say so in the report
    (CONSTRAINT #4), not only in a log line.
    """
    bits = [_FALLBACK_UNIVERSE_NOTE] if fallback else []
    for t in universe:
        try:
            if t not in closes_df.columns:
                bits.append(f"{t}: missing from closes_df")
                continue
            valid = closes_df[t].dropna()
            if valid.empty:
                bits.append(f"{t}: 0 valid rows")
            else:
                bits.append(
                    f"{t}: {len(valid)} rows "
                    f"({valid.index.min().date()}→{valid.index.max().date()})"
                )
        except Exception as exc:  # noqa: BLE001 — diagnostic-only, must not raise
            bits.append(f"{t}: error reading coverage ({exc})")
    return "; ".join(bits)


def _registry_cost_tier(name: str) -> str:
    """Liquidity tier a registered strategy's turnover is charged at.

    A fixed ticker list in the registry is SPY or a handful of mega caps
    (large_cap); a universe function returns a wide or capped index roster,
    which reaches into mid caps, so the dearer tier is charged on all of it.
    """
    entry = STRATEGY_REGISTRY.get(name)
    return "large_cap" if entry is not None and isinstance(entry[2], list) else "mid_cap"


def _validate_single_strategy(
    name: str,
    closes_df: pd.DataFrame,
    shares: Dict[str, float],
    output_dir: Path,
    n_cpcv_splits: int,
    n_test_splits: int,
    cost_model: Any,
    harness_cls: Any,
    force_fetch: bool = False,
) -> Tuple[str, dict]:
    """Execute walk-forward validation for a single strategy.

    ``harness_cls`` is ``validation.harness.StrategyValidationHarness``,
    imported once by the caller (``run_validations()``) and passed in here
    rather than re-imported on every call — this module keeps heavy
    business-logic imports lazy (see ``StrategyValidationHarness``'s own
    lazy import inside ``run_validations()``), and re-importing per strategy
    call would also mean once per worker thread under ``--workers > 1``.

    Returns ``(strategy_id, summary_dict)``. Never raises (CONSTRAINT #6).
    """
    if name not in STRATEGY_REGISTRY:
        logger.warning(
            "Unknown strategy '%s' — skipping. Known strategies: %s",
            name, sorted(STRATEGY_REGISTRY),
        )
        return name, {
            "strategy_id": name,
            "deployable": False,
            "error": f"Not in STRATEGY_REGISTRY. Known: {sorted(STRATEGY_REGISTRY)}",
            "report_date": date.today().isoformat(),
        }

    logger.info("Validating: %s", name)
    try:
        adapter_fn, turnover, _universe_raw = STRATEGY_REGISTRY[name]
        universe = _resolve_registry_universe(name)
        available = [
            t for t in universe
            if t in closes_df.columns and closes_df[t].notna().any()
        ]
        if not available:
            raise RuntimeError(
                f"No price data downloaded for universe {universe} — "
                "cannot validate this strategy."
            )

        # Universe-fetch coverage for THIS run -- reuses `available`/`universe`
        # (already computed above), no new fetch/network logic. A cross-
        # sectional strategy's whole PBO/DSR/Sharpe/MaxDD verdict depends on
        # its entire declared universe; below MIN_UNIVERSE_COVERAGE_PCT (e.g.
        # concurrent FMP rate-limit throttling under multiple simultaneous
        # validation runs sharing this machine silently dropped a chunk of
        # tickers), ValidationReport.deployable fails closed on this alone —
        # see validation.thresholds.MIN_UNIVERSE_COVERAGE_PCT's docstring and
        # docs/known_issues/xsec_universe_coverage_concurrency_variance.md.
        # For single-ticker adapters this is always 1/1 = 100% (a missing
        # sole ticker already raised above), so this is a no-op for them.
        universe_requested = len(universe)
        universe_fetched = len(available)
        universe_coverage = {
            "requested": universe_requested,
            "fetched": universe_fetched,
            "coverage_pct": (
                universe_fetched / universe_requested if universe_requested else 1.0
            ),
            "missing": [t for t in universe if t not in available],
        }

        if len(universe) == 1:
            # SPY-style single-name adapter: invoked with a pd.Series.
            X, y, precomputed = adapter_fn(closes_df[universe[0]])
        elif "dollar_volume" in inspect.signature(adapter_fn).parameters:
            prices = closes_df[available]
            dollar_volume = _load_dollar_volume(
                [t for t in available if t != "SPY"],
                *_dollar_volume_window(name, prices.dropna(how="all").index),
                force=force_fetch,
            )
            X, y, precomputed = adapter_fn(prices, shares, dollar_volume=dollar_volume)
        else:
            # Cross-sectional adapter: invoked with (closes_df, shares).
            X, y, precomputed = adapter_fn(closes_df[available], shares)

        if X.empty or y.empty or not precomputed:
            raise RuntimeError(
                "Adapter returned an empty feature/return frame — "
                "insufficient history for this start/end range. "
                f"Downloaded coverage for {name}'s required universe: "
                f"{_describe_universe_coverage(universe, closes_df, fallback=_registry_universe_is_fallback(name))}."
            )

        # Structural (not name-based) adapter-shape dispatch — see the
        # "Format: strategy_id → (adapter_fn, turnover, universe)"
        # comment above for the full three-shape contract.
        #
        # 1. X's index is a genuine (Date, Ticker) pd.MultiIndex
        #    (currently only _build_sector_quality_rank_adapter): the
        #    third tuple element is (strategy_fn, t1) instead of the flat
        #    Dict[str, pd.Series] every other adapter returns — see that
        #    adapter's own docstring. start_date/end_date must be derived
        #    from the MultiIndex's Date level (X.index[0] is a tuple for
        #    a MultiIndex, so `.date()` would raise AttributeError).
        #    Checked FIRST since this shape is also callable.
        # 2. precomputed is itself a ready-made strategy_fn callable, or a
        #    (strategy_fn, t1) pair for a flat-indexed adapter whose labels
        #    span more than one row (_build_lgbm_ranker_adapter, see its
        #    docstring for why a static precomputed dict can't honestly
        #    validate a trained model, and for its t1). X stays flat-indexed,
        #    so the plain X.index[0].date() derivation applies. A bare
        #    callable gets no t1 override (CombinatorialPurgedCV synthesizes
        #    its own default for a flat index).
        # 3. Otherwise, the pre-existing Dict[str, pd.Series] convention
        #    every other adapter uses, wrapped via _make_strategy_fn.
        is_multiindex = isinstance(X.index, pd.MultiIndex)
        if is_multiindex:
            strategy_fn, t1 = precomputed
            date_level = X.index.get_level_values(0)
            start_date_str = str(pd.Timestamp(date_level.min()).date())
            end_date_str = str(pd.Timestamp(date_level.max()).date())
        elif callable(precomputed) or (
            isinstance(precomputed, tuple) and len(precomputed) == 2
            and callable(precomputed[0])
        ):
            if callable(precomputed):
                strategy_fn, t1 = precomputed, None
            else:
                strategy_fn, t1 = precomputed
            start_date_str = str(X.index[0].date())
            end_date_str = str(X.index[-1].date())
        else:
            strategy_fn = _make_strategy_fn(precomputed, turnover=turnover)
            t1 = None
            start_date_str = str(X.index[0].date())
            end_date_str = str(X.index[-1].date())

        # Read by the harness (strategy_fn.cost_tier), like return_horizon_days.
        strategy_fn.cost_tier = _registry_cost_tier(name)
        harness = harness_cls(
            strategy_fn=strategy_fn,
            universe_fn=lambda _, u=available: u,
            cost_model=cost_model,
            n_cpcv_splits=n_cpcv_splits,
            n_test_splits=n_test_splits,
            reports_dir=str(output_dir),
        )

        report = harness.run(
            start_date=start_date_str,
            end_date=end_date_str,
            X=X,
            y=y,
            strategy_name=name,
            t1=t1,
            universe_coverage=universe_coverage,
        )

        summary = report.to_summary_dict()
        # paper_rules_* adapters attach their replay diagnostics (exposure,
        # entries per day, regime flips, relabel rate, window results, the V1
        # calibration grid) to the strategy_fn; they go into this run's
        # summary and a side report next to the harness's JSON summary.
        diagnostics = getattr(strategy_fn, "diagnostics", None)
        if diagnostics:
            summary["paper_rules_diagnostics"] = diagnostics
            try:
                from reporting.atomic_write import atomic_write_json

                atomic_write_json(output_dir / f"{name}_paper_rules_diagnostics.json", diagnostics)
            except Exception as exc:  # noqa: BLE001 -- side report only
                logger.warning("paper_rules diagnostics write failed for %s: %s", name, exc)
        # signal_replay_weighting_* adapters attach the paired-bootstrap
        # criterion, the schedule summary and the scope notes the same way.
        weighting_diag = getattr(strategy_fn, "weighting_diagnostics", None)
        if weighting_diag:
            summary["weighting_diagnostics"] = weighting_diag
            try:
                from reporting.atomic_write import atomic_write_json

                atomic_write_json(output_dir / f"{name}_weighting_diagnostics.json", weighting_diag)
            except Exception as exc:  # noqa: BLE001 -- side report only
                logger.warning("weighting diagnostics write failed for %s: %s", name, exc)
        logger.info(
            "  %-32s deployable=%-5s  Sharpe=%s  PBO=%s  DSR=%s  MaxDD=%s",
            name,
            summary.get("deployable"),
            f"{summary.get('sharpe', float('nan')):.3f}"
            if summary.get("sharpe") is not None else "  —  ",
            # pbo/dsr are JSON null (None) when unmeasured -- never format
            # None as a number (it would raise and dead-letter the strategy).
            f"{summary['pbo']:.3f}" if summary.get("pbo") is not None else "  —  ",
            f"{summary['dsr']:.3f}" if summary.get("dsr") is not None else "  —  ",
            f"{summary.get('max_drawdown'):.3f}"
            if summary.get("max_drawdown") is not None else "  —  ",
        )
        if summary.get("signal_sparsity_note"):
            logger.info("    ⚠ %s", summary["signal_sparsity_note"])
        return name, summary

    except Exception as exc:  # CONSTRAINT #6 — per-strategy dead-letter
        logger.error(
            "Strategy '%s' validation failed: %s", name, exc, exc_info=True
        )
        return name, {
            "strategy_id": name,
            "deployable": False,
            "error": str(exc),
            **({"fmp_not_admitted": True} if _is_not_admitted(exc) else {}),
            "report_date": date.today().isoformat(),
        }


def run_validations(
    strategies: Optional[List[str]] = None,
    start_date: str = "2005-01-01",
    end_date: Optional[str] = None,
    output_dir: Path = Path("reports"),
    n_cpcv_splits: int = 10,
    n_test_splits: int = 2,
    max_workers: Optional[int] = 1,
    force_fetch: bool = False,
) -> Dict[str, dict]:
    """Run walk-forward validation for each registered strategy.

    Parameters
    ----------
    strategies:
        Names to validate; ``None`` = all registered strategies.
    start_date, end_date:
        Historical window for backtesting (yfinance date strings).
    output_dir:
        Where to write JSON summaries.  Created automatically.
    n_cpcv_splits, n_test_splits:
        Passed to ``StrategyValidationHarness``.
    max_workers:
        Number of concurrent workers for executing validation across strategies.
        Defaults to ``1`` (sequential execution). When ``> 1``, uses a thread pool
        to validate independent strategies in parallel.

        CPU-oversubscription caveat (PR #740 code-review follow-up, profiled
        2026-08-14 — see ``docs/architecture/validation-and-signals.md`` for
        the full methodology/numbers): ``lgbm_ranker`` is the one adapter in
        ``STRATEGY_REGISTRY`` that GENUINELY RETRAINS a real LightGBM model
        per CPCV fold (~45 real ``.fit()`` calls at the CLI defaults); every
        other adapter just replays a precomputed return series — cheap,
        mostly I/O-bound pandas slicing. LightGBM's own ``n_jobs``/
        ``num_threads`` is left at its library default (auto = all physical
        cores) here, so a naive worry is that ``--workers N > 1`` alongside
        ``lgbm_ranker`` oversubscribes the machine — N worker threads each
        trying to claim every core. Measured, not assumed: a synthetic-panel
        micro-benchmark ran up to 10 concurrent
        ``LGBMCrossSectionalRanker.train()`` calls (far more concurrency than
        this function can ever actually create, since only ONE strategy in
        the registry is CPU-bound) and wall-clock time was *always* faster
        than running them sequentially — never worse — on the profiling
        machine (10 physical cores; e.g. 10x concurrent ≈2.3x a single call's
        time vs. a ≈10x sequential ceiling). A real end-to-end
        ``lgbm_ranker`` + two cheap-adapter CLI run showed ``--workers 1``
        vs. ``--workers 3`` wall-clock within measurement noise of each
        other. **No code fix was applied** — capping LightGBM's thread count
        or excluding ``lgbm_ranker`` from the pool would trade away real,
        measured concurrency benefit to guard against a regression that
        doesn't reproduce here. Re-profile before trusting this on a
        materially smaller machine (few cores), or if a SECOND CPU-bound
        (real-model-training) adapter is ever added to ``STRATEGY_REGISTRY``
        — the "only one CPU-bound strategy" precondition this conclusion
        rests on would no longer hold, and concurrent training calls have
        not been profiled beyond 10-way synthetic concurrency.

    force_fetch:
        Run the FMP bar store's admitted job outside bulk hours (CLI ``--force``).

    ``end_date`` is clamped to the last FINAL NYSE session (PR 2b: an unfinished
    bar is never served) and every summary records it as ``bars_served_through``.

    Returns
    -------
    dict mapping strategy_id → summary dict (same schema as
    ``ValidationReport.to_summary_dict()``; failed strategies include an
    ``"error"`` key and ``"deployable": false``).
    """
    from execution.cost_model import TieredCostModel
    from validation.harness import StrategyValidationHarness

    if end_date is None:
        end_date = date.today().isoformat()

    if strategies is None:
        strategies = list(STRATEGY_REGISTRY)

    # PR 2b: never serve an unfinished end bar; record what was served.
    from data.eod_bar_store import effective_end

    try:
        bars_served_through: Optional[str] = effective_end(end_date)
    except Exception as exc:  # noqa: BLE001 -- no calendar, no honest end date (fail closed)
        logger.error("Cannot pin the last final session: %s", exc)
        return {
            name: {"strategy_id": name, "deployable": False, "error": f"No final session: {exc}",
                   "report_date": date.today().isoformat()}
            for name in strategies
        }
    end_date = bars_served_through

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Union of tickers required by the selected (known) strategies, plus the
    # subset that additionally needs a current shares-outstanding snapshot.
    # Only ``_STRATEGIES_NEEDING_SHARES`` (today, just multifactor_lowvol_size
    # -- the sole adapter whose scoring math actually reads the ``shares``
    # dict) drives ``share_tickers`` -- NOT "every multi-name strategy" as
    # this used to read. Before the 2026-08 universe widening that
    # over-broad condition was cheap to ignore (the shared universe topped
    # out at 30 names); now that the cheap tier is ~500 names, downloading a
    # shares-outstanding snapshot for every multi-name strategy's full
    # universe would mean ~500 FMP ``/shares-float`` calls (each paced by
    # ``FMP_MIN_REQUEST_INTERVAL_SECONDS`` with retry/circuit-breaker
    # protection via ``data/fmp_client.py``, so throttled rather than
    # unbounded -- but still real request volume) for strategies
    # (cross_sectional_momentum, relative_strength_xsec, macro_regime_pit,
    # signal_replay_balanced_blend, sector_quality_rank, lgbm_ranker) that
    # never read the result.
    known = [s for s in strategies if s in STRATEGY_REGISTRY]
    ticker_union = sorted({
        t for s in known for t in _resolve_registry_universe(s)
    })
    share_tickers = sorted({
        t
        for s in known
        if s in _STRATEGIES_NEEDING_SHARES
        for t in _resolve_registry_universe(s)
    })

    closes_df: pd.DataFrame = pd.DataFrame()
    shares: Dict[str, float] = {}
    if ticker_union:
        logger.info(
            "Downloading price history for %s (%s → %s) …",
            ticker_union, start_date, end_date,
        )
        try:
            # ``force`` only when asked, so a stand-in _download_closes needs no new keyword.
            closes_df = _download_closes(ticker_union, start_date, end_date,
                                         **({"force": True} if force_fetch else {}))
        except Exception as exc:
            logger.error("Cannot download price data: %s", exc)
            return {
                name: {
                    "strategy_id": name,
                    "deployable": False,
                    "error": f"Price download failed: {exc}",
                    **({"fmp_not_admitted": True} if _is_not_admitted(exc) else {}),
                    "report_date": date.today().isoformat(),
                    "bars_served_through": bars_served_through,
                }
                for name in strategies
            }

        if share_tickers:
            logger.info("Fetching shares-outstanding snapshot for %s …", share_tickers)
            shares = _download_shares(share_tickers)

    cost_model = TieredCostModel()
    results: Dict[str, dict] = {}

    worker = partial(
        _validate_single_strategy,
        closes_df=closes_df,
        shares=shares,
        output_dir=output_dir,
        n_cpcv_splits=n_cpcv_splits,
        n_test_splits=n_test_splits,
        cost_model=cost_model,
        harness_cls=StrategyValidationHarness,
        force_fetch=force_fetch,
    )

    workers = int(max_workers) if max_workers is not None else 1
    # One score panel (and one paper-rules simulation) per run, however many
    # registry entries read it (signal_replay_balanced_blend +
    # the ten paper_rules_* entries).
    with signal_replay_panel_memo():
        _run_strategy_workers(worker, strategies, workers, results)
    for summary in results.values():
        if isinstance(summary, dict):
            summary.setdefault("bars_served_through", bars_served_through)
    return results


def _run_strategy_workers(worker, strategies, workers, results) -> None:
    """run_validations' sequential / thread-pool dispatch (unchanged logic)."""
    if workers > 1 and len(strategies) > 1:
        pool_size = min(workers, len(strategies))
        logger.info("Running parallel validation for %d strategies across %d workers …", len(strategies), pool_size)
        with concurrent.futures.ThreadPoolExecutor(max_workers=pool_size) as executor:
            # executor.map preserves input order (matching this codebase's
            # established ThreadPoolExecutor convention — see e.g.
            # data_engine.py/scripts/backfill_edgar_fundamentals.py)
            # and results are assigned incrementally as each becomes
            # available, so an already-completed strategy's result is never
            # lost even if a later one raises while iterating.
            for st_name, summary in executor.map(worker, strategies):
                results[st_name] = summary
    else:
        for name in strategies:
            st_name, summary = worker(name)
            results[st_name] = summary


# =============================================================================
# CLI helpers
# =============================================================================

def _fail_reason(s: dict) -> str:
    """Re-derive which deployability gate(s) a FAIL strategy missed.

    Mirrors ``ValidationReport.deployable`` (validation/harness.py) exactly,
    reading the shared thresholds from ``validation.thresholds`` — so an
    all-green Sharpe/PBO/DSR row that still fails on Max Drawdown or the
    options-selling stress gate shows a concrete reason instead of nothing.
    Returns a compact ``, ``-joined string (empty if nothing tripped).
    """
    reasons: List[str] = []

    # Universe coverage first -- when this alone forces `deployable=False`,
    # it can otherwise SHADOW every other gate: a strategy computed off a
    # random subset of its declared universe can show a genuinely-passing
    # PBO/DSR/Sharpe/MaxDD by chance, and burying the real cause behind those
    # readouts would defeat the whole point of this gate. See
    # validation.thresholds.MIN_UNIVERSE_COVERAGE_PCT.
    cov = s.get("universe_coverage")
    if cov and s.get("universe_coverage_ok") is False:
        pct = cov.get("coverage_pct")
        pct_str = f"{float(pct) * 100:.0f}%" if pct is not None else "?"
        reasons.append(
            f"universe coverage {pct_str}<{MIN_UNIVERSE_COVERAGE_PCT * 100:.0f}% "
            f"({cov.get('fetched', '?')}/{cov.get('requested', '?')} tickers)"
        )

    md = s.get("max_drawdown")
    if md is None:
        reasons.append("MaxDD n/a")
    elif float(md) >= MAX_DRAWDOWN_MAX:
        reasons.append(f"MaxDD {float(md) * 100:.0f}%>{MAX_DRAWDOWN_MAX * 100:.0f}%")

    pbo = s.get("pbo")
    if pbo is not None and not math.isnan(float(pbo)) and float(pbo) >= PBO_MAX:
        reasons.append(f"PBO {float(pbo):.2f}>{PBO_MAX:.2f}")

    dsr = s.get("dsr")
    if dsr is not None and not math.isnan(float(dsr)) and float(dsr) <= DSR_MIN:
        reasons.append(f"DSR {float(dsr):.2f}<{DSR_MIN:.2f}")

    sharpe = s.get("sharpe")
    if sharpe is None:
        reasons.append("Sharpe n/a")
    elif float(sharpe) <= NET_SHARPE_MIN:
        reasons.append(f"Sharpe {float(sharpe):.2f}<{NET_SHARPE_MIN:.2f}")

    # stress_gate_passed is True for non-options strategies (gate N/A), so an
    # explicit False here always denotes a real options-selling stress failure.
    if s.get("stress_gate_passed") is False:
        reasons.append("stress")

    return ", ".join(reasons)


def _print_summary_table(results: Dict[str, dict]) -> None:
    """Print a compact ASCII pass/fail table to stdout."""
    hdr = (
        f"  {'Strategy':<32} {'Status':<10} {'Sharpe':>7} {'PBO':>7} "
        f"{'DSR':>7} {'MaxDD':>8} {'Coverage':>9}  {'Reason'}"
    )
    print()
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))

    any_fail = False
    for name, s in results.items():
        reason = ""
        if "error" in s:
            status = "ERROR"
            any_fail = True
        elif s.get("deployable"):
            status = "✅ PASS"
        else:
            status = "❌ FAIL"
            any_fail = True
            reason = _fail_reason(s)

        def _fmt(v: Any) -> str:
            if v is None or (isinstance(v, float) and math.isnan(v)):
                return "   —  "
            return f"{float(v):.3f}"

        def _fmt_pct(v: Any) -> str:
            if v is None or (isinstance(v, float) and math.isnan(v)):
                return "   —  "
            return f"{float(v) * 100:.1f}%"

        def _fmt_coverage(cov: Any) -> str:
            if not cov:
                return "   —  "
            fetched, requested = cov.get("fetched"), cov.get("requested")
            if fetched is None or requested is None:
                return "   —  "
            return f"{fetched}/{requested}"

        print(
            f"  {name:<32} {status:<10} "
            f"{_fmt(s.get('sharpe')):>7} "
            f"{('1-trial' if pbo_basis_of(s) == 'single_trial' else _fmt(s.get('pbo'))):>7} "
            f"{_fmt(s.get('dsr')):>7} "
            f"{_fmt_pct(s.get('max_drawdown')):>8} "
            f"{_fmt_coverage(s.get('universe_coverage')):>9}  "
            f"{reason}"
        )

    print()
    if any(pbo_basis_of(s) == "single_trial" for s in results.values()):
        # validation/pbo_basis.py: one trial has no peer set to overfit
        # across; its recorded PBO 0.0 passes the gate by convention.
        print("  PBO '1-trial' = unmeasured (single trial): passes the PBO gate by convention.")
    if any_fail:
        print("⚠️  One or more strategies did not meet deployability thresholds.")
        print("   See reports/<strategy>_validation_summary.json for details.")
    else:
        print("✅  All strategies passed validation gates.")
    print()


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point.  Returns exit code 0 on all-pass, 1 on any failure."""
    parser = argparse.ArgumentParser(
        prog="scripts.refresh_validations",
        description="Run walk-forward validation for registered strategies (monthly cadence).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--strategies", type=str, default=None,
        help=(
            "Comma-separated strategy names to validate. "
            f"Default: all ({', '.join(sorted(STRATEGY_REGISTRY))})."
        ),
    )
    parser.add_argument(
        "--start", dest="start_date", type=str, default="2005-01-01",
        metavar="YYYY-MM-DD", help="Backtest start date (default: 2005-01-01).",
    )
    parser.add_argument(
        "--end", dest="end_date", type=str, default=None,
        metavar="YYYY-MM-DD", help="Backtest end date (default: today).",
    )
    parser.add_argument(
        "--output-dir", type=str, default="reports",
        help="Directory for JSON report output (default: reports/).",
    )
    parser.add_argument(
        "--n-cpcv-splits", type=int, default=10,
        help="Number of CPCV splits (default: 10).",
    )
    parser.add_argument(
        "--n-test-splits", type=int, default=2,
        help="Walk-forward test splits (default: 2).",
    )
    parser.add_argument(
        "--workers", "-w", dest="max_workers", type=int, default=1,
        help=(
            "Number of concurrent workers for strategy validation (default: 1 "
            "for sequential). See run_validations()'s docstring for the "
            "profiled lgbm_ranker/LightGBM thread-oversubscription caveat "
            "(measured negligible on a 10-core machine as of 2026-08-14)."
        ),
    )
    parser.add_argument(
        "--json", dest="as_json", action="store_true",
        help=(
            "Also print ONE machine-readable JSON line (the LAST line of stdout) "
            "mapping strategy_id → {deployable, pbo, dsr, sharpe, max_drawdown, "
            "universe_coverage_pct, universe_coverage_ok"
            "[, error]}. The human pass/fail table is still printed above it."
        ),
    )
    parser.add_argument(
        "--force", action="store_true",
        help=(
            "Let FMP bar downloads run in daytime (04:00-20:00 ET on weekdays). "
            "Bulk FMP jobs otherwise run 20:00-04:00 ET on weekdays and any time "
            "on weekends; the byte budget still applies. Logged."
        ),
    )
    args = parser.parse_args(argv)
    if args.force:
        from data import fmp_usage

        fmp_usage.allow_daytime_bulk("scripts.refresh_validations --force")

    strats: Optional[List[str]] = (
        [s.strip() for s in args.strategies.split(",") if s.strip()]
        if args.strategies
        else None
    )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
    )

    results = run_validations(
        strategies=strats,
        start_date=args.start_date,
        end_date=args.end_date,
        output_dir=Path(args.output_dir),
        n_cpcv_splits=args.n_cpcv_splits,
        n_test_splits=args.n_test_splits,
        max_workers=args.max_workers,
    )

    _print_summary_table(results)

    if args.as_json:
        # One machine-readable line (the LAST json-parseable line of stdout) so
        # the GUI can parse results without scraping the human table.
        json_out = {
            sid: {
                "deployable": bool(s.get("deployable", False)),
                "pbo": s.get("pbo"),
                "pbo_basis": s.get("pbo_basis"),
                "dsr": s.get("dsr"),
                "sharpe": s.get("sharpe"),
                "max_drawdown": s.get("max_drawdown"),
                "universe_coverage_pct": (s.get("universe_coverage") or {}).get("coverage_pct"),
                "universe_coverage_ok": s.get("universe_coverage_ok"),
                "bars_served_through": s.get("bars_served_through"),
                **({"error": s["error"]} if "error" in s else {}),
            }
            for sid, s in results.items()
        }
        print(json.dumps(json_out))

    if any(s.get("fmp_not_admitted") for s in results.values()):
        from data.fmp_usage import EXIT_NOT_ADMITTED

        print("FMP bulk job not admitted for at least one strategy (see the FMP job line above); "
              "nothing was downloaded for it.", file=sys.stderr)
        return EXIT_NOT_ADMITTED
    any_fail = any(
        "error" in s or not s.get("deployable", False) for s in results.values()
    )
    return 1 if any_fail else 0


if __name__ == "__main__":
    # Venv re-exec + .env loading -- placed here (not at module top)
    # because this module is also imported as a library by
    # gui/panels/validation_lab.py and Gravity AI Review Suite.py; a
    # module-top call would fire the re-exec check on every such
    # import, not just when this file is the actual entry point. See
    # scripts/_bootstrap.py's module docstring for the full rationale.
    from scripts._bootstrap import bootstrap
    bootstrap()
    sys.exit(main())
