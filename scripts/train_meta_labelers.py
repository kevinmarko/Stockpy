#!/usr/bin/env python3
"""
InvestYo Quant Platform - Meta-Labeler Training CLI
===================================================
Trains the two primary-signal meta-labelers (Lopez de Prado AFML Ch. 3) and
persists them so ``ml/meta_bootstrap.bootstrap_meta_registry()`` can register
them at runtime and the ``SignalAggregator`` meta_hard_gate can actually fire.

For each configured signal (``timeseries_momentum``, ``cross_sectional_momentum``):
  1. Build a price panel for a small universe of names.
  2. Sample events via ``cusum_filter`` and label them with
     ``apply_triple_barrier`` (ml/triple_barrier.py).
  3. Derive a primary-signal direction per event (momentum sign) plus a small
     feature matrix.
  4. Train ``MetaLabeler(signal_id).fit_from_primary(X, y_primary, y_barrier)``
     (ml/meta_labeling.py) and ``.save()`` it to
     ``ml/models/meta_<signal_id>_<YYYYMMDD>.pkl``.
  5. Update the corresponding row of ``ml/registry.yaml``
     (trained_date, cpcv_dsr, pbo, n_train, deployable).

Data sourcing
-------------
This script builds its training panel self-contained. It uses the live
``CompositeProvider`` (FMP, then yfinance) for real price history. A symbol
whose live fetch fails or comes back short is DROPPED, never replaced with
synthetic data (sw198, 2026-11). The deterministic synthetic
geometric-random-walk panel is used only with ``--synthetic`` /
``force_synthetic=True`` (the offline tests), and such a run refuses to write
the shared models dir or registry (the synthetic-data gate).

    Deliberately NOT converged onto ``ml.training_data.build_training_panel()``:
    that helper builds a date-grid forward-return-rank panel for the LGBM
    ranker (see ``scripts/train_lgbm.py``). Meta-labeler training needs
    CUSUM-sampled *event* rows with triple-barrier labels
    (``ml/triple_barrier.py``) — a different panel shape entirely, not a
    duplicate of the ranker's panel builder.

Registry write
--------------
Converged onto ``ml/registry_io.update_model_metrics`` (the shared,
honesty-enforcing registry writer also used by ``scripts/train_lgbm.py``) —
no more local YAML round-tripping here.

Metric honesty
--------------
This script runs a real Combinatorial Purged Cross-Validation (CPCV) over the
CUSUM-sampled event set (``compute_cpcv_metrics`` below, mirroring
``scripts/train_lgbm.py``'s LGBM path) and writes the resulting ``cpcv_dsr`` /
``pbo`` into the registry. ``deployable`` is then derived by
``ml.registry_io.compute_deployable`` (DSR > 0.95 AND PBO < 0.5) — it is NEVER
passed in, so the gate can never be spoofed. Per CONSTRAINT #4 (no fabricated
metrics), when CPCV cannot run (too few events / no CPCV path), the metrics stay
``None`` and ``deployable`` stays ``false`` honestly — a genuinely-weak model
that fails the gate correctly reports ``deployable: false``. Thresholds are
never loosened to force a green result.

Usage
-----
    python scripts/train_meta_labelers.py
    python scripts/train_meta_labelers.py --signal timeseries_momentum
    python scripts/train_meta_labelers.py --synthetic     # force offline panel
                                                          # (still runs real CPCV)
    python scripts/train_meta_labelers.py --no-registry   # skip YAML update
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# Repo-root import shim so `python scripts/train_meta_labelers.py` works.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import ml.meta_labeling as _meta_mod  # noqa: E402
from ml import model_promotion  # noqa: E402
from ml.meta_labeling import MetaLabeler, build_meta_label_target  # noqa: E402
from ml.triple_barrier import apply_triple_barrier, cusum_filter, get_volatility  # noqa: E402
from ml.meta_bootstrap import META_LABELED_SIGNAL_IDS, check_feature_compatibility  # noqa: E402
from ml.registry_io import update_model_metrics  # noqa: E402
from validation.metrics import horizon_annualization_freq, run_cpcv_evaluation  # noqa: E402

logger = logging.getLogger("ML.TrainMetaLabelers")

_DEFAULT_REGISTRY_PATH = _REPO_ROOT / "ml" / "registry.yaml"
_REGISTRY_PATH = _DEFAULT_REGISTRY_PATH

# Universe used to build the training panel: liquid, multi-sector individual
# equities (deliberately no broad index ETFs like SPY/QQQ -- mixing an
# index into a CROSS-SECTIONAL ranking dilutes the idiosyncratic signal
# every other row is being ranked on, since an ETF's return is by
# construction close to the universe's own average). Broad enough (~24
# names, 8 sectors) to give both the per-symbol CUSUM event count and the
# cross-sectional rank at each date real statistical breadth -- the
# previous 10-name set (of which 2 were index ETFs) was undersized for a
# genuine DSR/PBO read, not just for a "few hundred events" smoke test.
_DEFAULT_UNIVERSE: Tuple[str, ...] = (
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "AVGO",  # tech
    "JPM", "BAC", "GS", "MA", "V",                            # financials
    "JNJ", "UNH", "PFE", "ABBV",                              # healthcare
    "XOM", "CVX",                                             # energy
    "WMT", "PG", "KO", "HD", "MCD",                           # consumer
    "CAT", "HON",                                             # industrials
)

# br004 (batch review 18, operator decision 2026-12-03): minimum breadth of the
# training panel. A signal is NOT trained when fewer than this share of the
# REQUESTED universe survives in the price panel (symbols with no bars or
# < 200 bars are dropped, never substituted). Plain constants, not settings;
# the 0.80 mirrors settings.DATA_FETCH_PARTIAL_MIN_COVERAGE without coupling.
from ml.meta_panel_floor import (  # noqa: E402  (shared with ml/forecast_backfill.py, r19-05)
    MIN_CROSS_SECTIONAL_NAMES,
    MIN_PANEL_COVERAGE,
    CROSS_SECTIONAL_SIGNAL_IDS,
    panel_refusal_reason,
)

# Signals whose primary-signal target is a rank ACROSS the surviving names
# (see _build_primary_signal_series): a rank over a handful of names is a
# different object from the production signal, so they also need an absolute
# minimum number of names.
_CROSS_SECTIONAL_SIGNAL_IDS: frozenset = CROSS_SECTIONAL_SIGNAL_IDS

# Requested real-data lookback for _build_price_panel's live fetch, in
# calendar days. NOTE: the actual ceiling delivered today is ~5 years, not
# this constant's face value -- CompositeProvider's yfinance path
# (data/market_data.py::YFinanceProvider.get_intraday_bars) buckets any
# lookback_days > 500 into yfinance's "5y" period string (there is no
# longer daily-interval bucket), so requesting more than that is a no-op
# via this provider. Getting genuinely more than ~5 years would mean
# routing through FMP instead (arbitrary date ranges, like
# ml/forecast_backfill.py's primary path), which requires FMP_API_KEY to be
# configured -- not assumed here. Kept at a value larger than the real
# ceiling anyway so this constant doesn't silently become the bottleneck if
# that ceiling is ever raised. Independent of _synthetic_price_series's own
# n_days default (900, kept short for the offline test suite's speed) --
# tests always force_synthetic=True, which never reaches this constant.
_DEFAULT_LOOKBACK_DAYS = 3650

# Triple-barrier vertical barrier, in trading days: every event's label looks
# up to this far ahead, so each CPCV return observation spans (at most) this
# horizon. Shared by the labeler call and the CPCV horizon declaration (sw199).
_VERTICAL_BARRIER_DAYS = 21

# CPCV sampling step declared for the event series (sw199, 2026-11). CUSUM
# events are irregular and a date shared by several symbols counts once, so
# consecutive observations can be a single trading day apart. Declaring the
# minimum spacing (1 day) is the conservative choice: the DSR sample count
# becomes T * 1 / 21, the most the 21-day windows can overlap.
_CPCV_SAMPLING_STEP_DAYS = 1.0


# ---------------------------------------------------------------------------
# 1. Price panel construction (self-contained)
# ---------------------------------------------------------------------------

def _synthetic_price_series(
    symbol: str,
    n_days: int = 900,
    seed: int = 0,
) -> pd.Series:
    """Deterministic geometric-random-walk close series for offline training.

    Produces genuine trend + volatility structure (unlike MockDataEngine's flat
    preset prices) so ``cusum_filter`` samples real events and
    ``apply_triple_barrier`` yields a mix of +1/-1/0 labels.
    """
    rng = np.random.default_rng(abs(hash((symbol, seed))) % (2**32))
    # Modest positive drift + regime-switching vol so labels aren't degenerate.
    drift = rng.uniform(0.0002, 0.0006)
    vol = rng.uniform(0.010, 0.020)
    shocks = rng.normal(drift, vol, n_days)
    # Inject a few volatility bursts to create clear barrier touches.
    burst_idx = rng.choice(n_days, size=max(1, n_days // 120), replace=False)
    shocks[burst_idx] += rng.normal(0.0, vol * 4.0, len(burst_idx))
    log_price = np.cumsum(shocks) + np.log(rng.uniform(50.0, 200.0))
    dates = pd.date_range(end=datetime.now(timezone.utc).date(), periods=n_days, freq="B")
    return pd.Series(np.exp(log_price), index=pd.DatetimeIndex(dates), name=symbol)


def _load_store_closes(
    universe: Tuple[str, ...], lookback_days: int, *, force: bool = False
) -> Dict[str, pd.Series]:
    """``{symbol: Close}`` for ``universe`` over the trailing
    ``lookback_days`` calendar days, from the FMP bar store
    (``data.eod_bar_store.load_frames``: an admitted job tops the store up
    with only the missing bars, then each symbol is read offline). The
    variant is ``settings.FMP_BARS_ADJUSTMENT`` (default dividend-adjusted).

    Raises ``NotAdmitted`` when the whole job was refused before any request
    and ``PartialAdmission`` when only a prefix fit the budget. A symbol the
    store could not serve is simply absent (logged)."""
    from datetime import timedelta

    from data import eod_bar_store
    from data.fmp_usage import NotAdmitted
    from settings import settings

    variant = str(getattr(settings, "FMP_BARS_ADJUSTMENT", "dividend-adjusted") or "dividend-adjusted")
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=int(lookback_days))
    res = eod_bar_store.load_frames(
        "train_meta_labelers", list(universe), variant, start.isoformat(), end.isoformat(),
        force=force, echo=lambda line: print(line, file=sys.stderr),
    )
    if res.job is not None and res.job.refused:
        raise NotAdmitted(res.job)
    if res.job is not None and not res.job.complete:
        raise eod_bar_store.PartialAdmission(res.job)
    out: Dict[str, pd.Series] = {}
    for symbol, frame in res.frames.items():
        close = frame["Close"].dropna() if "Close" in frame.columns else pd.Series(dtype=float)
        if not close.empty:
            out[symbol] = close
    if res.unavailable:
        logger.warning("FMP bar store could not serve %d symbol(s): %s",
                       len(res.unavailable), res.unavailable)
    logger.info("Read stored price history for %d/%d symbols (lookback=%d days).",
                len(out), len(universe), lookback_days)
    return out


def _build_price_panel(
    universe: Tuple[str, ...],
    *,
    force_synthetic: bool = False,
    n_days: int = 900,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
    seed: int = 0,
    force_admission: bool = False,
) -> Dict[str, pd.Series]:
    """Return ``{symbol: close_series}`` for the training universe.

    Live closes come from the FMP bar store (FMP PR 4,
    :func:`_load_store_closes`): one admitted job tops the store up with
    only what it lacks, then ``lookback_days`` calendar days are read
    offline, so the monthly run (and the second signal of the same run) no
    longer re-downloads ten years per symbol outside admission. A whole-list
    refusal raises ``data.fmp_usage.NotAdmitted`` (CLI exit 75) and a
    budget-truncated prefix ``eod_bar_store.PartialAdmission``, as the
    forecast backfill does: no model is trained on a partial real panel.
    ``force_admission`` (CLI ``--force``) lifts only the bulk-hours rule.
    The deterministic synthetic panel is used ONLY when ``force_synthetic``
    is set; on a live run a symbol the store has no bars for, or with fewer
    than 200 bars, is dropped from the panel, never replaced by a synthetic
    series (sw198, 2026-11: that fallback mixed fabricated prices into a
    model saved to the shared models dir and registry).

    Previously used ``DataEngine.fetch_technical_raw()``, which hardcodes
    ``yf.Ticker(symbol).history(period="2y")`` -- there is no way to ask it
    for more history, and 2 years is too short a sample for the CPCV
    DSR/PBO gate to have a fair shot at clearing 0.95 (DSR is explicitly a
    function of sample size: the same true edge needs more independent
    observations to become statistically distinguishable from luck).
    ``CompositeProvider.get_intraday_bars`` takes an explicit
    ``lookback_days``, so this can span multiple market regimes instead of
    whatever the last 2 years happened to look like.

    ``n_days`` (unrelated to ``lookback_days``) sizes ONLY the synthetic
    fallback and keeps its own small default for the offline test suite's
    speed; tests always pass ``force_synthetic=True``, which skips the live
    fetch entirely and never touches ``lookback_days``.

    Future: replace with ``ml.training_data.build_training_panel()`` (Agent 1 PR).
    """
    panel: Dict[str, pd.Series] = {}

    live_frames: Dict[str, pd.Series] = {}
    if not force_synthetic:
        live_frames = _load_store_closes(universe, lookback_days, force=force_admission)

    dropped: List[str] = []
    for i, symbol in enumerate(universe):
        if force_synthetic:
            panel[symbol] = _synthetic_price_series(symbol, n_days=n_days, seed=seed + i)
            continue
        close = live_frames.get(symbol)
        if close is not None and len(close) >= 200:
            close = close.copy()
            close.index = pd.DatetimeIndex(close.index)
            panel[symbol] = close
        else:
            # sw198 (2026-11): a live run never substitutes a synthetic
            # random walk for a symbol whose fetch failed or came back short.
            # The substitute used to be silently mixed into the training set
            # of a model saved to the shared models dir and registry row that
            # live sizing reads (the synthetic-data gate). Drop the symbol.
            dropped.append(symbol)

    if dropped:
        logger.warning(
            "Live price history missing or < 200 bars for %d/%d symbols; dropped "
            "from the training panel (never replaced with synthetic data): %s",
            len(dropped), len(universe), ", ".join(dropped),
        )
    return panel


def _panel_refusal_reason(
    signal_id: str,
    universe: Tuple[str, ...],
    panel: Dict[str, pd.Series],
) -> Optional[str]:
    """Why ``signal_id`` must not train on ``panel``, or None when it may.

    Refuses when fewer than ``MIN_PANEL_COVERAGE`` of the requested universe
    survived, and, for cross-sectional signals, when fewer than
    ``MIN_CROSS_SECTIONAL_NAMES`` names did. Fails closed on an empty
    request (CONSTRAINT #6); never substitutes data.
    """
    return panel_refusal_reason(
        signal_id, universe, panel.keys(),
        cross_sectional=signal_id in _CROSS_SECTIONAL_SIGNAL_IDS,
    )


# ---------------------------------------------------------------------------
# 2. Feature + label construction per name
# ---------------------------------------------------------------------------

# Bars of EWMA vol the trailing CUSUM threshold needs before any event can
# fire (about one quarter): an expanding median over fewer bars is noise.
_CUSUM_VOL_WARMUP_BARS = 63


def _trailing_cusum_threshold(vol: pd.Series) -> pd.Series:
    """Per-bar CUSUM threshold: 2x the median EWMA vol of bars up to and
    including t (an expanding median), NaN during the warm-up.

    Lookahead-free: ``vol[t]`` uses only returns up to t
    (``ml.triple_barrier.get_volatility``), and the expanding median at t
    only those vols. Until 2026-11-30 the threshold was 2x the median vol of
    the WHOLE sample, so which dates became training events depended on
    volatility that had not happened yet (audit w010).
    """
    return 2.0 * vol.expanding(min_periods=_CUSUM_VOL_WARMUP_BARS).median()


def _sample_event_dates(close: pd.Series) -> pd.DatetimeIndex:
    """CUSUM event dates of one name (``cusum_filter`` at
    ``_trailing_cusum_threshold``). Empty when there is too little history or
    volatility to sample from. Lookahead-free."""
    empty = pd.DatetimeIndex([])
    if close is None or len(close) < 200:
        return empty
    thr = _trailing_cusum_threshold(get_volatility(close, span=50))
    if not (thr > 0).any():
        return empty
    try:
        return cusum_filter(close, threshold=thr)
    except ValueError:
        return empty


# Bars ROC_12M needs (Close[t-1] / Close[t-253]). Repeats
# engine.advisory.ROC_12M_MIN_BARS, whose module is too heavy to import here;
# tests/test_meta_labeler_primary_score_parity.py pins the two together.
_ROC_12M_MIN_BARS = 254

# Sessions a name with no new bar stays in the training cross-section: covers
# a hole in its stored history, not a name that has stopped trading.
_XSEC_MISSING_BAR_LIMIT = 5


def _served_window_starts(index: pd.DatetimeIndex) -> np.ndarray:
    """Position of the first bar a live cycle run on each date of ``index``
    would have been served (``data/bars_window.py``: a trailing window of
    calendar days, never the whole history)."""
    from data.bars_window import serving_lookback_days

    return index.searchsorted(index - pd.Timedelta(days=serving_lookback_days()), side="left")


def _bars_served(index: pd.DatetimeIndex) -> np.ndarray:
    """How many bars that cycle would have had, the date's own bar included."""
    return np.arange(len(index)) - _served_window_starts(index) + 1


def _point_in_time_garch_vol(close: pd.Series, dates: pd.DatetimeIndex) -> pd.Series:
    """The live ``GARCH_Vol`` at each of ``dates``: the production GJR-GARCH
    fit on only the bars served on that date. NaN where the estimator cannot
    measure one (CONSTRAINT #4). One fit per date (about 25 ms)."""
    from volatility.garch import GarchVolatilityEstimator

    estimator = GarchVolatilityEstimator()
    # The estimator reads only Close, but drops a bar with any OHLCV field
    # missing. The panel holds closes, so Close fills the other columns.
    ohlcv = pd.DataFrame({c: close for c in ("Open", "High", "Low", "Close", "Volume")})
    ends = close.index.get_indexer(dates)
    starts = _served_window_starts(close.index)[ends]
    return pd.Series(
        [estimator.estimate_gjr_garch_volatility(ohlcv.iloc[i:j + 1]) for i, j in zip(starts, ends)],
        index=dates, dtype=float,
    )


def _timeseries_momentum_scores(symbol: str, close: pd.Series, dates: pd.DatetimeIndex) -> pd.Series:
    """The live timeseries_momentum score of ``symbol`` at each of ``dates``
    (NaN everywhere else and wherever ROC_12M or GARCH_Vol is unmeasured)."""
    from processing_engine import ProcessingEngine
    from signals.base import SignalOutput
    from signals.registry import global_registry

    module = global_registry.get("timeseries_momentum")
    roc = ProcessingEngine().calculate_momentum_metrics(close.to_frame("Close"))["ROC_12M"]
    roc = roc.where(_bars_served(close.index) >= _ROC_12M_MIN_BARS).reindex(dates).dropna()
    inputs = pd.DataFrame({"ROC_12M": roc, "GARCH_Vol": _point_in_time_garch_vol(close, roc.index)})
    if not inputs.empty and inputs["GARCH_Vol"].isna().any():
        logger.warning(
            "%s: GARCH_Vol could not be measured at %d of %d event dates; their "
            "timeseries_momentum score is unmeasured (NaN) and they are not trained on.",
            symbol, int(inputs["GARCH_Vol"].isna().sum()), len(inputs),
        )
    # The module reads only the row for this score, never the context.
    out = module.compute_vectorized(inputs, None)
    measured = [
        not module.is_missing_input(symbol, SignalOutput(score=s, confidence=c, explanation=""))
        for s, c in zip(out["score"], out["confidence"])
    ]
    return out["score"].where(np.array(measured, dtype=bool)).reindex(close.index)


def _cross_sectional_momentum_scores(panel: Dict[str, pd.Series]) -> Dict[str, pd.Series]:
    """The live cross_sectional_momentum score of every panel name on every
    date (NaN where live could not rank the name)."""
    from data.bars_window import XSEC_REQUIRED_BARS
    from signals.cross_sectional_momentum import xsec_unit_ranks_wide
    from signals.registry import global_registry

    returns = {}
    for symbol, close in panel.items():
        base = close.shift(252)
        ret = close.shift(22) / base.where(base > 0) - 1.0
        # Live ranks a name only from XSEC_REQUIRED_BARS served closes.
        returns[symbol] = ret.where(_bars_served(close.index) >= XSEC_REQUIRED_BARS)
    # Live ranks each name on its latest closes, so a name with no bar on a
    # date keeps its last return for a few sessions (only absent dates are
    # filled: an unmeasured return stays NaN).
    dates = pd.DatetimeIndex([]).append([r.index for r in returns.values()]).unique().sort_values()
    ranks = xsec_unit_ranks_wide(pd.DataFrame({
        symbol: r.reindex(dates, method="ffill", limit=_XSEC_MISSING_BAR_LIMIT)
        for symbol, r in returns.items()
    }))
    scores = global_registry.get("cross_sectional_momentum").compute_batch_xsec(ranks)
    return {symbol: scores[symbol].reindex(close.index) for symbol, close in panel.items()}


def _build_primary_signal_series(
    signal_id: str,
    panel: Dict[str, pd.Series],
) -> Dict[str, pd.Series]:
    """Per-symbol primary-signal SCORE series: the number the live pipeline
    hands the meta-labeler as ``primary_score``
    (``signals/aggregator.py``: ``feat_row["primary_score"] = output.score``).

    The caller uses the sign as the trade's side AND the value as a feature,
    so both must be the live ones. The registered ``SignalModule`` computes
    the score; this function only supplies its inputs as a cycle run on that
    date would have had them:

    - ``"timeseries_momentum"``: ``ROC_12M`` lagged one bar
      (``ProcessingEngine.calculate_momentum_metrics``) and a GJR-GARCH
      ``GARCH_Vol`` refitted on the bars served that day. Only event dates
      are scored (every other date is NaN): the fit is too slow for each bar.
    - ``"cross_sectional_momentum"``: the 12-1m return, unit-ranked across
      the WHOLE panel at each date. It must never be per-symbol independent:
      both meta-labelers once trained on the same momentum sign that way.

    An unmeasured score is NaN, not the 0.0 placeholder the modules return
    for a missing input, and its event is left out of training. Until 2026-12
    this returned the raw ``pct_change(252)`` and ``rank(pct=True) - 0.5``,
    which differ from the live scores in scale, shape and sometimes sign.

    Raises ValueError for any other ``signal_id``.
    """
    if signal_id not in META_LABELED_SIGNAL_IDS:
        raise ValueError(f"no primary-signal definition for {signal_id!r}")

    panel = {symbol: close.dropna().sort_index() for symbol, close in panel.items()}
    events = {symbol: _sample_event_dates(close) for symbol, close in panel.items()}
    if signal_id == "cross_sectional_momentum":
        scores = _cross_sectional_momentum_scores(panel)
    else:
        scores = {s: _timeseries_momentum_scores(s, close, events[s]) for s, close in panel.items()}

    n_events = sum(len(dates) for dates in events.values())
    n_unmeasured = sum(int(scores[s].reindex(dates).isna().sum()) for s, dates in events.items())
    logger.info(
        "%s: primary score unmeasured at %d of %d sampled events (mostly each "
        "name's first year of bars); they are not trained on.",
        signal_id, n_unmeasured, n_events,
    )
    return scores


#: Live-row columns the meta-labelers train on, beside ``primary_score``.
_LIVE_ROW_FEATURES = ("ROC_20", "ROC_6M", "Vol_20", "Vol_50", "RSI_14")


def _live_row_features(close: pd.Series) -> pd.DataFrame:
    """The meta-labeler's market-context features on every bar, under the
    live row's names and from the live row's own code.

    Only columns that mean the same for every name: the model is fitted across
    all of them, so the live row's price levels (Close, SMA_*, MACD) are left
    out. Every one is measured by the time a primary score is (254+ bars).
    """
    from processing_engine import ProcessingEngine, close_only_indicators

    technical = close_only_indicators(close)
    momentum = ProcessingEngine().calculate_momentum_metrics(close.to_frame("Close"))
    return pd.DataFrame({
        "ROC_20": technical["ROC_20"],
        "ROC_6M": momentum["ROC_6M"],
        "Vol_20": technical["Vol_20"],
        "Vol_50": technical["Vol_50"],
        "RSI_14": technical["RSI"],
    })[list(_LIVE_ROW_FEATURES)]


def _events_features_labels_for_symbol(
    close: pd.Series,
    *,
    primary_signal: pd.Series,
) -> Tuple[pd.DataFrame, pd.Series, pd.Series, pd.Series]:
    """Build (X, y_primary, y_barrier, t1) for one name's price history.

    - Events: sampled by ``cusum_filter`` at a time-varying threshold of 2x
      the TRAILING median EWMA vol (``_trailing_cusum_threshold``; adaptive,
      the AFML convention, and lookahead-free).
    - y_barrier: triple-barrier label per event, as the price direction (+1
      upper barrier, -1 lower, 0 timeout). Barriers depend on the side of
      y_primary: profit 2 sigma and stop 1 sigma in the trade's direction.
    - t1: the barrier touch time of each event (the end of the window its
      label looked at), for CPCV purging. All four are indexed by event date.
    - y_primary: sign of ``primary_signal`` (the live module's score, built by
      ``_build_primary_signal_series``) at each event date — the "primary
      signal" whose correctness the meta-labeler learns to predict.
    - X: a small PIT feature matrix (``_live_row_features`` and the primary
      signal's own strength) evaluated at each event date only.
      ``primary_score`` is the caller-supplied
      ``primary_signal`` value itself (not just its sign) -- mirroring
      ``signals/aggregator.py``'s live meta-label query, which feeds the
      registered MetaLabeler ``feat_row["primary_score"] = output.score`` so
      it conditions on how strong the original bet was, not just its
      direction. Without it the classifier never sees the bet's magnitude at
      all (y_primary collapses it to a bare sign).

    ``vertical_barrier_days=21`` (~1 trading month) matches these signals'
    actual rebalance cadence (``signals/cross_sectional_momentum.py``'s own
    docstring: "Holding period: 1 month, rebalanced by the orchestrator") --
    a 10-day window was evaluating whether a monthly-rebalanced bet paid off
    over less than half its actual holding period, mostly capturing
    short-term noise rather than the outcome the primary signal is betting on.

    CUSUM threshold is 2x the (trailing) median EWMA vol, not the raw median. At 1x,
    events fired roughly every ~6-7 trading days per name (9,471 events
    across 25 tickers over ~10y) -- far more often than a "significant
    cumulative move" filter is meant to isolate, which dilutes the label set
    with routine noise no classifier could reasonably call. 2x is a
    standard significance-style multiplier (AFML's own CUSUM convention
    scales the threshold off the volatility estimate rather than using it
    directly), producing rarer but more economically meaningful events.
    """
    empty = (
        pd.DataFrame(), pd.Series(dtype=int), pd.Series(dtype=int),
        pd.Series(dtype="datetime64[ns]"),
    )
    events = _sample_event_dates(close)
    if len(events) == 0:
        return empty

    # Profit at 2 sigma, stop at 1 sigma, in the direction of the trade.
    # apply_triple_barrier takes (upper, lower) price multiples, so a short is
    # mirrored: stop above, profit below. Its label stays the PRICE direction
    # (+1 upper, -1 lower), which build_meta_label_target matches to the side.
    # An event with no short signal (long, flat or unmeasured) keeps the long
    # barriers; flat and unmeasured events are not trained on.
    is_short = primary_signal.reindex(events).to_numpy(dtype=float) < 0
    parts = [
        apply_triple_barrier(
            side_events, close, pt_sl_multiples=multiples,
            vertical_barrier_days=_VERTICAL_BARRIER_DAYS,
        )
        for side_events, multiples in (
            (events[~is_short], (2.0, 1.0)),
            (events[is_short], (1.0, 2.0)),
        )
    ]
    parts = [part for part in parts if not part.empty]
    if not parts:
        return empty
    barrier = pd.concat(parts).sort_index()

    y_barrier = barrier["label"].astype(int)
    ev_index = y_barrier.index

    # PIT feature matrix at each event date (strictly trailing windows).
    X = _live_row_features(close).assign(primary_score=primary_signal).reindex(ev_index)

    # Primary signal direction = sign of the caller-supplied primary_signal
    # series at the event date (dropna: an event date the cross-sectional
    # rank or the time-series score has no valid value for -- too little
    # history, or an unmeasurable GARCH_Vol -- is excluded rather than
    # defaulting to a fabricated 0/neutral). A score of exactly 0 (the median
    # of an odd cross-section) is no trade: fit_from_primary skips it, and here
    # it would only pad the CPCV returns with zeros.
    sig_at_event = primary_signal.reindex(ev_index).dropna()
    sig_at_event = sig_at_event[sig_at_event != 0]
    if sig_at_event.empty:
        return empty
    y_primary = np.sign(sig_at_event).astype(int)
    X = X.loc[y_primary.index]
    y_barrier = y_barrier.loc[y_primary.index]
    t1 = pd.to_datetime(barrier["t1"]).loc[y_primary.index]

    return X, y_primary, y_barrier, t1


def _assemble_training_set(
    panel: Dict[str, pd.Series],
    primary_series_by_symbol: Dict[str, pd.Series],
) -> Tuple[pd.DataFrame, pd.Series, pd.Series, pd.DataFrame]:
    """Stack per-symbol (X, y_primary, y_barrier) into one training set,
    plus each event's timing for CPCV purging.

    Returns ``(X, y_primary, y_barrier, event_times)`` on a shared RangeIndex
    (duplicate dates across symbols are expected), rows SORTED by event date
    (stable: same-date events keep symbol order). ``event_times`` has columns
    ``date`` (the event date) and ``t1`` (its triple-barrier touch time, the
    end of the window its label looked at). CPCV needs both in date order:
    stacking symbol after symbol made its contiguous blocks partition
    SYMBOLS, not time, and with no ``t1`` the overlapping 21-day barrier
    windows were never purged or embargoed (audit w010, 2026-11-30).
    """
    X_parts: List[pd.DataFrame] = []
    yp_parts: List[pd.Series] = []
    yb_parts: List[pd.Series] = []
    time_parts: List[pd.DataFrame] = []

    for symbol, close in panel.items():
        try:
            X, yp, yb, t1 = _events_features_labels_for_symbol(
                close,
                primary_signal=primary_series_by_symbol.get(symbol, pd.Series(dtype=float)),
            )
        except Exception as exc:
            logger.warning("Feature/label build failed for %s (%s) — skipping.", symbol, exc)
            continue
        if X.empty:
            continue
        X_parts.append(X.reset_index(drop=True))
        yp_parts.append(yp.reset_index(drop=True))
        yb_parts.append(yb.reset_index(drop=True))
        time_parts.append(pd.DataFrame({
            "date": pd.DatetimeIndex(X.index),
            "t1": pd.DatetimeIndex(t1.reindex(X.index)),
        }))

    if not X_parts:
        return (
            pd.DataFrame(), pd.Series(dtype=int), pd.Series(dtype=int),
            pd.DataFrame(columns=["date", "t1"]),
        )

    X_all = pd.concat(X_parts, ignore_index=True)
    yp_all = pd.concat(yp_parts, ignore_index=True)
    yb_all = pd.concat(yb_parts, ignore_index=True)
    times_all = pd.concat(time_parts, ignore_index=True)

    order = np.argsort(times_all["date"].to_numpy(), kind="stable")
    X_all = X_all.iloc[order].reset_index(drop=True)
    yp_all = yp_all.iloc[order].reset_index(drop=True)
    yb_all = yb_all.iloc[order].reset_index(drop=True)
    times_all = times_all.iloc[order].reset_index(drop=True)
    return X_all, yp_all, yb_all, times_all


# ---------------------------------------------------------------------------
# 2b. CPCV out-of-sample metrics (DSR / PBO) — mirrors scripts/train_lgbm.py
# ---------------------------------------------------------------------------

# Default meta-gating probability threshold for the CPCV returns proxy. Sourced
# from settings.META_LABEL_MIN_CONFIDENCE (the SAME threshold the live
# SignalAggregator hard-gate uses) so the validated strategy matches production
# behaviour; falls back to 0.4 if settings is unavailable (dead-letter).
def _meta_gate_threshold() -> float:
    try:
        from settings import settings  # noqa: PLC0415
        thr = getattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.4)
        return float(thr)
    except Exception:  # dead-letter: never let a settings import abort CPCV
        return 0.4


def _meta_gated_returns(
    labeler: MetaLabeler,
    X_feat: pd.DataFrame,
    y_primary: pd.Series,
    y_barrier: pd.Series,
    threshold: float,
) -> pd.Series:
    """Per-event P&L of the meta-GATED primary signal — the CPCV returns proxy.

    ``signed_outcome = sign(primary_direction) * sign(barrier_label)`` ∈ {-1,0,+1}:
      +1  the primary signal's direction MATCHED the realized triple-barrier
          outcome (it was right — profit-take/stop hit in the signalled direction),
      -1  the primary signal was directionally WRONG,
       0  a vertical-timeout event with no directional resolution.
    This is the primary signal's own raw, un-gated per-event edge (in "R"
    multiples of the barrier width).

    The meta-labeler's job is to GATE those events: take the trade only when
    ``P(primary correct) ≥ threshold``, else stay flat (0 return). A well-
    calibrated meta-labeler therefore RAISES the Sharpe of this gated series
    versus taking every event — exactly the quantity CPCV's IS/OOS Sharpe matrix
    (and hence DSR/PBO) is meant to measure. Flat (gated-out) events remain in
    the series as honest 0-return periods, not dropped, so the Sharpe reflects
    the real track record of the gated strategy.
    """
    proba = labeler.predict_proba(X_feat)  # aligned to X_feat rows
    signed_outcome = (
        np.sign(y_primary.to_numpy(dtype=float))
        * np.sign(y_barrier.to_numpy(dtype=float))
    )
    position = (np.asarray(proba, dtype=float) >= threshold).astype(float)
    rets = position * signed_outcome
    return pd.Series(rets, index=X_feat.index, dtype=float)


def compute_cpcv_metrics(
    X: pd.DataFrame,
    y_primary: pd.Series,
    y_barrier: pd.Series,
    *,
    event_dates=None,
    t1=None,
    n_splits: int = 6,
    n_test_splits: int = 2,
    min_events: int = 60,
) -> dict:
    """Run CPCV over the meta-labeler's event set →
    {'dsr','pbo','mean_oos_sharpe','mean_oos_max_dd'}.

    Mirrors ``scripts/train_lgbm.py::compute_cpcv_metrics``: each CPCV fold fits
    a fresh ``MetaLabeler`` on the train slice under EACH of several candidate
    hyper-parameter configs (so ``n_trials > 1`` and DSR/PBO actually measure
    SELECTION BIAS — with a single candidate ``n_trials == 1`` and DSR trivially
    collapses to 1.0), then produces the meta-gated returns proxy
    (``_meta_gated_returns``) on both the train and test slices. The runner
    derives DSR / PBO from the resulting IS/OOS Sharpe matrix.
    ``mean_oos_max_dd`` is deliberately left ``None`` here rather than passed
    through from ``run_cpcv_evaluation``'s own return dict -- see the comment
    at its assignment below for why: ``_meta_gated_returns`` produces a
    discrete per-event R-multiple-of-barrier-width outcome in {-1, 0, +1}
    (win/flat/loss), not a periodic fractional-of-capital return, and
    ``run_cpcv_evaluation``'s max-drawdown aggregate is a COMPOUNDED equity
    curve (``(1 + returns).cumprod()`` — see ``compute_max_drawdown``),
    which is only a meaningful statistic for genuine capital-fraction
    returns (e.g. ``scripts/train_lgbm.py``'s daily long-short spread).
    Compounding a bare +-1 outcome series either explodes (a win doubles
    "equity") or permanently zeroes it (a single loss is read as -100% of
    capital, and once compounded equity hits exactly 0 it can never
    recover) -- neither reflects real capital risk, since a live gated
    trade risks a small sized fraction of the book, not the whole account.

    ``event_dates`` / ``t1`` (array-likes aligned row-for-row with ``X``) are
    each event's date and triple-barrier touch time. CPCV runs on the events
    in DATE order with the real ``t1``, so a training event whose barrier
    window overlaps a test block is purged and the blocks partition time, not
    symbols (audit w010, 2026-11-30: the events used to be split in
    symbol-stacked order with ``t1=None``). Without them the run fails
    closed: an un-purged CPCV cannot back the deployable gate. Events that
    share a date count as one DSR observation (``run_cpcv_evaluation``'s
    convention for a repeated-date index), which is more conservative than
    the old per-event count.

    Returns metrics as ``None`` (honest — CONSTRAINT #4) when the event set is
    too small to yield any CPCV path, or when ``event_dates``/``t1`` are
    missing. Never raises: any internal failure degrades to all-``None``
    (dead-letter — the model simply stays non-deployable).
    """
    empty = {"dsr": None, "pbo": None, "mean_oos_sharpe": None, "mean_oos_max_dd": None}
    try:
        if X is None or X.empty or len(X) < min_events:
            logger.warning(
                "CPCV skipped: only %d events (< %d) — metrics stay null (honest).",
                0 if X is None else len(X), min_events,
            )
            return empty

        if event_dates is None or t1 is None:
            logger.warning(
                "CPCV skipped: no event dates / label ends (t1) to purge on -- "
                "metrics stay null (honest, fails closed)."
            )
            return empty
        dates_arr = pd.DatetimeIndex(np.asarray(event_dates))
        t1_arr = pd.DatetimeIndex(np.asarray(t1))
        if len(dates_arr) != len(X) or len(t1_arr) != len(X):
            logger.warning(
                "CPCV skipped: event dates/t1 (%d/%d) do not line up with %d events.",
                len(dates_arr), len(t1_arr), len(X),
            )
            return empty

        feat_cols = list(X.columns)
        threshold = _meta_gate_threshold()

        # Events in DATE order (stable), indexed by event date, so CPCV's
        # contiguous blocks are time blocks and its purge compares real
        # times. y_primary/y_barrier are aligned positionally to X (they come
        # from the same _assemble_training_set stack).
        order = np.argsort(dates_arr.to_numpy(), kind="stable")
        X_flat = X.reset_index(drop=True).iloc[order].copy()
        X_flat.index = dates_arr[order]
        yp_vals = np.asarray(y_primary, dtype=float)[order]
        yb_vals = np.asarray(y_barrier, dtype=float)[order]
        t1_cv = pd.Series(t1_arr[order], index=X_flat.index)
        # Stash the primary/barrier series as hidden columns so strategy_fn can
        # recover them from each fold's row slice (the CPCV splitter only carries
        # X/y through, exactly like train_lgbm stashes '_ticker').
        X_flat = X_flat.assign(_yp=yp_vals, _yb=yb_vals)
        # y is nominally the binary meta-label; the splitter only uses it
        # positionally, our strategy_fn reads _yp/_yb from the X slice instead.
        pos = pd.RangeIndex(len(X_flat))
        y_meta = pd.Series(
            build_meta_label_target(pd.Series(yp_vals, index=pos), pd.Series(yb_vals, index=pos))
            .reindex(pos).fillna(0).astype(int).to_numpy(),
            index=X_flat.index,
        )

        # ≥ 2 candidate configs → n_trials > 1 (see docstring). Kept modest
        # (small n_estimators) because this is a VALIDATION sweep run once per
        # CPCV fold, not the final persisted model — the goal is an honest
        # selection-bias estimate, not maximal per-fold fit quality.
        _CANDIDATE_PARAMS = [
            {"num_leaves": 7, "n_estimators": 60},
            {"num_leaves": 15, "n_estimators": 120},
            {"num_leaves": 31, "n_estimators": 200},
        ]

        def strategy_fn(X_tr, y_tr, X_te, y_te):
            """Fit candidate meta-labelers on the fold; return IS/OOS gated returns."""
            try:
                if len(X_tr) < 30 or len(X_te) < 8:
                    return []
                # Positional index inside the fold: the date index repeats
                # across symbols, and MetaLabeler.fit aligns X/y by label.
                X_tr = X_tr.reset_index(drop=True)
                X_te = X_te.reset_index(drop=True)
                yp_tr = X_tr["_yp"]
                yb_tr = X_tr["_yb"]
                Xf_tr = X_tr[feat_cols]
                yp_te = X_te["_yp"]
                yb_te = X_te["_yb"]
                Xf_te = X_te[feat_cols]

                trials = []
                for params in _CANDIDATE_PARAMS:
                    labeler = MetaLabeler(signal_id="_cpcv", lgbm_params=params)
                    labeler.fit_from_primary(Xf_tr, yp_tr, yb_tr)
                    if labeler._model is None:
                        continue
                    train_ret = _meta_gated_returns(labeler, Xf_tr, yp_tr, yb_tr, threshold)
                    test_ret = _meta_gated_returns(labeler, Xf_te, yp_te, yb_te, threshold)
                    if train_ret.empty or test_ret.empty:
                        continue
                    trials.append({
                        "params": str(params),
                        "train_returns": train_ret,
                        "test_returns": test_ret,
                    })
                return trials
            except Exception as exc:  # dead-letter: a bad fold must not abort CPCV
                logger.debug("CPCV fold strategy_fn failed: %s", exc)
                return []

        result = run_cpcv_evaluation(
            strategy_fn=strategy_fn,
            X=X_flat,
            y=y_meta,
            t1=t1_cv,
            n_splits=n_splits,
            n_test_splits=n_test_splits,
            # sw199 (2026-11): each observation is a triple-barrier outcome
            # over up to _VERTICAL_BARRIER_DAYS trading days, sampled as
            # often as daily. Without the horizon these overlapping 21-day
            # outcomes were annualized as if daily (Sharpe overstated by
            # ~sqrt(21)) and counted as independent in the DSR, overstating
            # the metrics that feed the deployable gate. Mirrors
            # scripts/train_lgbm.py::compute_cpcv_metrics.
            return_horizon_days=_VERTICAL_BARRIER_DAYS,
            sampling_step_days=_CPCV_SAMPLING_STEP_DAYS,
            freq=horizon_annualization_freq(_VERTICAL_BARRIER_DAYS) or 252,
        )

        if not result.get("paths"):
            logger.warning("CPCV produced no paths — leaving metrics null (honest).")
            return empty

        return {
            "dsr": float(result["dsr"]),
            "pbo": float(result["pbo"]),
            "mean_oos_sharpe": float(result["mean_oos_sharpe"]),
            # NOT passed through from result["mean_oos_max_dd"]: that value is
            # a COMPOUNDED-equity-curve drawdown, which is meaningless for
            # _meta_gated_returns' discrete +-1-per-event outcome series (see
            # this function's own docstring). Reporting it anyway would pin
            # near-exactly 1.0 for almost any realistic win/loss mix --
            # regardless of the meta-labeler's real OOS quality (confirmed:
            # both meta_labeler_timeseries_momentum, mean OOS Sharpe -0.73,
            # and meta_labeler_cross_sectional_momentum, mean OOS Sharpe
            # +0.30, reported an identical, dominating 1.0) -- a fabricated-
            # looking number for a statistic that was never computable from
            # this returns representation in the first place (CONSTRAINT #4:
            # report honest None, not a coerced value).
            "mean_oos_max_dd": None,
        }
    except Exception as exc:  # dead-letter: never crash training over validation
        logger.warning("CPCV evaluation failed (%s) — metrics stay null (honest).", exc)
        return empty


# ---------------------------------------------------------------------------
# 3. Registry write — converged onto ml.registry_io.update_model_metrics
# ---------------------------------------------------------------------------

def _registry_target(registry_path: Optional[Path]) -> Optional[Path]:
    """The registry file a row update (and the champion read) goes to.

    An explicit ``registry_path`` wins; otherwise a test's monkeypatched
    module-level ``_REGISTRY_PATH``; otherwise None (the shared, merged
    registry resolved by ``ml.registry_io``).
    """
    if registry_path is not None:
        return registry_path
    if _REGISTRY_PATH != _DEFAULT_REGISTRY_PATH:
        return _REGISTRY_PATH
    return None


def _update_registry_row(
    signal_id: str,
    *,
    trained_date: str,
    n_train: int,
    cpcv_dsr: Optional[float],
    pbo: Optional[float],
    registry_path: Optional[Path] = None,
    artifact_file: Optional[str] = None,
    hyperparameters: Optional[dict] = None,
    train_window: Optional[dict] = None,
    features: Optional[list] = None,
    cpcv_mean_oos_sharpe: Optional[float] = None,
    cpcv_mean_oos_max_dd: Optional[float] = None,
) -> bool:
    """Update the ``meta_labeler_<signal_id>`` row in ml/registry.yaml.

    Thin wrapper around the shared ``ml.registry_io.update_model_metrics`` (the
    same writer ``scripts/train_lgbm.py`` uses) — ``deployable`` is derived
    there from ``cpcv_dsr``/``pbo``, never passed in (no spoofing the gate).
    Optional provenance (``artifact_file``, ``hyperparameters``, ``train_window``,
    ``features``, ``cpcv_mean_oos_sharpe``, ``cpcv_mean_oos_max_dd``) is
    forwarded verbatim and never affects the gate.
    ``registry_path`` defaults to the module-level ``_REGISTRY_PATH`` resolved
    at call time (so tests can monkeypatch it). Returns True on success, False
    (and a logged warning) on any failure — never raises (dead-letter).
    """
    target_path = _registry_target(registry_path)

    model_key = f"meta_labeler_{signal_id}"
    try:
        update_model_metrics(
            model_key,
            trained_date=trained_date,
            cpcv_dsr=cpcv_dsr,
            pbo=pbo,
            n_train=n_train,
            path=target_path,
            artifact_file=artifact_file,
            hyperparameters=hyperparameters,
            train_window=train_window,
            features=features,
            cpcv_mean_oos_sharpe=cpcv_mean_oos_sharpe,
            cpcv_mean_oos_max_dd=cpcv_mean_oos_max_dd,
        )
        logger.info("Updated registry row %r (n_train=%d).", model_key, n_train)
        return True
    except Exception as exc:
        logger.warning("Registry update for %r failed (%s).", model_key, exc)
        return False


# ---------------------------------------------------------------------------
# 4. Train one signal
# ---------------------------------------------------------------------------

def train_signal(
    signal_id: str,
    *,
    force_synthetic: bool = False,
    update_registry: bool = True,
    universe: Tuple[str, ...] = _DEFAULT_UNIVERSE,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
    seed: int = 0,
    registry_path: Optional[Path] = None,
    models_dir: Optional[Path] = None,
    force_admission: bool = False,
    force_promote: bool = False,
) -> Optional[Path]:
    """Train and persist a MetaLabeler for ``signal_id``.

    Champion/challenger check (``ml/model_promotion.py``, 2026-12-29): when
    ``update_registry`` is set, the new model's CPCV DSR/PBO are compared with
    the current ``meta_labeler_<signal_id>`` row before anything is saved. A
    new model that loses is saved under ``<models dir>/challengers/`` (never
    read by ``MetaLabeler.load_latest``), the registry row is left untouched,
    and that path is returned. Every decision is appended to
    ``<models dir>/promotion_log.jsonl``. ``force_promote`` (CLI
    ``--force-promote``) puts the new model live anyway.

    ``force_admission`` runs the FMP bar store's admitted job outside bulk
    hours (CLI ``--force``); a refusal raises ``NotAdmitted``.

    Returns the saved pickle path, or None if training was skipped (insufficient
    data, or a thin price panel: see ``MIN_PANEL_COVERAGE`` and
    ``MIN_CROSS_SECTIONAL_NAMES``, checked before anything is written). A
    training failure is logged and returns None.

    ``models_dir`` (default: ``ml.meta_labeling``'s machine-global models dir)
    is where the pickle goes; ``registry_path`` the registry row's file.

    Synthetic-data guard (audit w137, 2026-11-30): a ``force_synthetic`` run
    trains on a fabricated random-walk panel, so it must never write into the
    shared model dir or registry that live sizing reads (CLAUDE.md's
    synthetic-data gate). It raises ``ValueError`` before any work unless
    ``models_dir`` is given and, when ``update_registry``, ``registry_path``
    is too (isolated locations, e.g. a test's tmp_path).
    """
    if force_synthetic and (
        models_dir is None or (update_registry and registry_path is None)
    ):
        raise ValueError(
            "train_signal(force_synthetic=True) refuses to write a synthetic-"
            "data meta-labeler into the shared model dir/registry. Pass "
            "isolated models_dir=... and registry_path=... (or "
            "update_registry=False), or train on real data."
        )
    # bootstrap_meta_registry would refuse such a model, so don't download
    # prices, fit or save anything for it.
    is_compat, missing = check_feature_compatibility([*_LIVE_ROW_FEATURES, "primary_score"])
    if not is_compat:
        logger.warning(
            "Meta-labeler %r: features %s are not in the live row, so it could "
            "never be used live -- not trained; the previous model and "
            "registry row are left unchanged.", signal_id, missing,
        )
        return None
    logger.info("Training meta-labeler for %r ...", signal_id)
    # Vary the seed per signal so the two labelers see different (still
    # deterministic) synthetic-panel fallbacks when force_synthetic=True or
    # live data is unavailable -- immaterial once real data is used, and no
    # longer the thing that differentiates the two signals: that's now
    # _build_primary_signal_series (see its docstring for why the previous
    # seed-only differentiation was a real bug on live-data runs).
    sig_seed = seed + (7 if signal_id == "cross_sectional_momentum" else 0)
    panel = _build_price_panel(
        universe, force_synthetic=force_synthetic, lookback_days=lookback_days, seed=sig_seed,
        force_admission=force_admission,
    )

    # br004: refuse a thin panel BEFORE any fit, pickle save, CPCV or registry
    # write, so the previous model file and registry row stay untouched.
    refusal = _panel_refusal_reason(signal_id, universe, panel)
    if refusal is not None:
        logger.warning(
            "Meta-labeler %r: %s -- not trained; the previous model and "
            "registry row are left unchanged.", signal_id, refusal,
        )
        return None

    primary_series_by_symbol = _build_primary_signal_series(signal_id, panel)
    X, y_primary, y_barrier, event_times = _assemble_training_set(panel, primary_series_by_symbol)
    if X.empty or len(X) < 30:
        logger.warning(
            "Meta-labeler %r: only %d events (< 30 required) — not trained.",
            signal_id, len(X),
        )
        return None

    try:
        labeler = MetaLabeler(signal_id=signal_id)
        labeler.fit_from_primary(X, y_primary, y_barrier)
    except Exception as exc:
        logger.warning("Meta-labeler %r fit failed (%s) — not saved.", signal_id, exc)
        return None

    if labeler._model is None:
        logger.warning(
            "Meta-labeler %r: model is None after fit (too few directional "
            "events) — not saved.", signal_id,
        )
        return None

    # Real CPCV out-of-sample validation over the SAME event set the model was
    # fit on (dead-letter: honest None on failure/too-few-events → non-deployable).
    # Computed BEFORE saving so the champion/challenger check below knows the
    # outcome before any file lands in the live models dir.
    cpcv = compute_cpcv_metrics(
        X, y_primary, y_barrier,
        event_dates=event_times["date"], t1=event_times["t1"],
    )
    cpcv_dsr, pbo = cpcv["dsr"], cpcv["pbo"]
    logger.info(
        "Meta-labeler %r CPCV: dsr=%s pbo=%s mean_oos_sharpe=%s",
        signal_id, cpcv_dsr, pbo, cpcv.get("mean_oos_sharpe"),
    )

    model_key = f"meta_labeler_{signal_id}"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    file_name = f"meta_{signal_id}_{stamp}.pkl"
    target_models_dir = Path(models_dir) if models_dir is not None else Path(_meta_mod._MODELS_DIR)

    # Champion/challenger check (ml/model_promotion.py). Only a run that
    # updates the registry is checked: the row is what describes the live
    # champion, and a run that leaves it alone keeps its old behavior.
    decision = None
    if update_registry:
        decision = model_promotion.evaluate(
            model_key,
            models_dir=target_models_dir,
            registry_path=_registry_target(registry_path),
            challenger_dsr=cpcv_dsr,
            challenger_pbo=pbo,
            challenger_artifact=file_name,
            force=force_promote,
        )
        logger.info("Promotion check: %s", model_promotion.describe(model_key, decision))
    promote = decision is None or decision.promote

    try:
        if not promote:
            path = labeler.save(model_promotion.challenger_path(target_models_dir, file_name))
        elif models_dir is not None:
            path = labeler.save(Path(models_dir) / file_name)
        else:
            path = labeler.save()
    except Exception as exc:
        logger.warning("Meta-labeler %r save failed (%s).", signal_id, exc)
        if decision is not None:
            model_promotion.append_promotion_log(target_models_dir, model_key, decision, saved_to=None)
        return None

    if decision is not None:
        model_promotion.append_promotion_log(
            target_models_dir, model_key, decision, saved_to=str(path),
        )
    if not promote:
        logger.info(
            "Meta-labeler %r: the current model stays live; the new one was saved "
            "to %s and the registry row is unchanged.", signal_id, path,
        )
        return path

    if update_registry:
        # Provenance: the training window spans the union of the price panel's
        # per-symbol date ranges (the events were CUSUM-sampled from within it).
        train_window: Optional[dict] = None
        starts = [s.index.min() for s in panel.values() if len(s)]
        ends = [s.index.max() for s in panel.values() if len(s)]
        if starts and ends:
            train_window = {
                "start": pd.Timestamp(min(starts)).strftime("%Y-%m-%d"),
                "end": pd.Timestamp(max(ends)).strftime("%Y-%m-%d"),
                "n_dates": len(pd.DatetimeIndex(np.concatenate(
                    [s.index.values for s in panel.values() if len(s)]
                )).normalize().unique()),
            }
        _update_registry_row(
            signal_id,
            trained_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            n_train=labeler._n_train_samples,
            # Real CPCV metrics (honest None when CPCV couldn't run). deployable
            # is derived from these by update_model_metrics — never spoofed.
            cpcv_dsr=cpcv_dsr,
            pbo=pbo,
            artifact_file=Path(path).name,
            hyperparameters=labeler.lgbm_params,
            train_window=train_window,
            features=list(labeler._feature_names),
            cpcv_mean_oos_sharpe=cpcv.get("mean_oos_sharpe"),
            cpcv_mean_oos_max_dd=cpcv.get("mean_oos_max_dd"),
            registry_path=registry_path,
        )

    logger.info(
        "Meta-labeler %r trained on %d samples → %s",
        signal_id, labeler._n_train_samples, path,
    )
    return path


# ---------------------------------------------------------------------------
# 5. CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Train InvestYo primary-signal meta-labelers.")
    parser.add_argument(
        "--signal",
        choices=list(META_LABELED_SIGNAL_IDS),
        default=None,
        help="Train only this signal_id (default: train all).",
    )
    parser.add_argument(
        "--synthetic",
        action="store_true",
        help="Force the deterministic offline synthetic panel (skip live fetch).",
    )
    parser.add_argument(
        "--no-registry",
        action="store_true",
        help="Skip updating ml/registry.yaml.",
    )
    parser.add_argument("--seed", type=int, default=0, help="Base RNG seed for synthetic panel.")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=_DEFAULT_LOOKBACK_DAYS,
        help=f"Live-data lookback window in calendar days (default: {_DEFAULT_LOOKBACK_DAYS}).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run the FMP bar store's admitted job outside bulk hours (20:00-04:00 ET weekdays).",
    )
    parser.add_argument(
        "--force-promote",
        action="store_true",
        help="Put each new model live even when the champion/challenger check "
             "would keep the current one (ml/model_promotion.py).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    from data import eod_bar_store
    from data.fmp_usage import EXIT_NOT_ADMITTED, NotAdmitted

    targets = [args.signal] if args.signal else list(META_LABELED_SIGNAL_IDS)
    trained: List[str] = []
    for signal_id in targets:
        try:
            path = train_signal(
                signal_id,
                force_synthetic=args.synthetic,
                update_registry=not args.no_registry,
                lookback_days=args.lookback_days,
                seed=args.seed,
                force_admission=args.force,
                force_promote=args.force_promote,
            )
        except NotAdmitted as exc:
            logger.error("FMP bar store job refused before any request (%s); nothing trained. "
                         "Rerun after 20:00 ET or with --force.", exc)
            return EXIT_NOT_ADMITTED
        except eod_bar_store.PartialAdmission as exc:
            logger.error("FMP bar store admitted only part of the universe (%s); nothing trained "
                         "on a partial panel.", exc)
            return 1
        if path is not None:
            trained.append(signal_id)

    if not trained:
        logger.error("No meta-labelers were trained.")
        return 1

    logger.info("Trained %d meta-labeler(s): %s", len(trained), ", ".join(trained))
    return 0


if __name__ == "__main__":
    # Venv re-exec + .env loading -- placed here (not at module top)
    # because this module is also imported as a library by
    # scripts/retrain_models.py; a module-top call would fire the
    # re-exec check on every such import, not just when this file is
    # the actual entry point. See scripts/_bootstrap.py's module
    # docstring for the full rationale.
    from scripts._bootstrap import bootstrap
    bootstrap()
    raise SystemExit(main())
