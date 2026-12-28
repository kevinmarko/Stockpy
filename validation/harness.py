"""
InvestYo Quant Platform - Strategy Validation Harness
======================================================
Acts as a master gatekeeper for quantitative trading strategies.
Performs Combinatorial Purged CV (CPCV), walk-forward stability checks,
computes DSR/PBO, and enforces strict deployability gates.
"""

import os
import argparse
import logging
import threading
from datetime import datetime, date
from typing import Callable, List, Dict, Any, Tuple, Optional
import numpy as np
import pandas as pd
import jinja2

from universe_engine import get_universe_with_survivorship_warning
from execution.cost_model import TieredCostModel
from validation.metrics import (
    run_cpcv_evaluation, sharpe_ratio, deflated_sharpe_ratio,
    probability_of_backtest_overfitting, infer_annualization_freq,
    describe_signal_sparsity, horizon_annualization_freq, overlap_path_scale,
    sortino_ratio,
)
from validation.stress_scenarios import (
    StressResult,
    run_stress_tests,
    passes_stress_gate,
    format_stress_summary,
    compute_max_drawdown,
)
from validation.pbo_basis import pbo_basis
from validation.thresholds import (
    PBO_MAX,
    DSR_MIN,
    NET_SHARPE_MIN,
    MAX_DRAWDOWN_MAX,
    FAMILY_WISE_ALPHA,
    MIN_UNIVERSE_COVERAGE_PCT,
)
from validation.multiple_testing import (
    benjamini_hochberg,
    deflated_sharpe_family,
    format_multiple_testing_summary,
)

# Per-strategy cap on reports/history/<strategy>_validation_history.jsonl —
# bounds on-disk growth from repeated dev/CI harness runs while still keeping
# a useful multi-run trend window.
MAX_VALIDATION_HISTORY_ROWS = 1000

# Configure module logger
logger = logging.getLogger("Validation_Harness")
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

# Cap on the number of persisted equity-curve points per validation summary.
# The curve is illustrative (a downsampled OOS equity line for the Pilots PWA),
# not tick-exact, so ~120 evenly-spaced points bound the on-disk JSON size while
# still rendering smoothly across the 1W–2Y range toggles.
MAX_EQUITY_CURVE_POINTS = 120


def _build_equity_curve(
    returns: "pd.Series", max_points: int = MAX_EQUITY_CURVE_POINTS
) -> List[Dict[str, Any]]:
    """Downsampled base-100 equity curve from a net-of-cost return series.

    ``equity = (1 + returns).cumprod() * 100`` (base-100 indexed), downsampled to
    at most ``max_points`` evenly-spaced points as ``[{"date": iso, "value": float}]``.
    Returns ``[]`` (never a fabricated flat line — CONSTRAINT #4) on empty, all-NaN,
    all-zero (the no-trials degenerate fallback), or non-finite input; never raises
    (CONSTRAINT #6).
    """
    try:
        if returns is None or len(returns) == 0:
            return []
        r = returns.dropna()
        if r.empty or bool((r == 0).all()):
            return []
        equity = (1.0 + r).cumprod() * 100.0
        equity = equity[np.isfinite(equity.to_numpy())]
        if equity.empty:
            return []
        n = len(equity)
        if n > max_points:
            idx = np.unique(np.linspace(0, n - 1, max_points).round().astype(int))
            equity = equity.iloc[idx]
        out: List[Dict[str, Any]] = []
        for ts, val in equity.items():
            try:
                iso = pd.Timestamp(ts).date().isoformat()
            except Exception:
                iso = str(ts)
            out.append({"date": iso, "value": round(float(val), 4)})
        return out
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("_build_equity_curve failed (%s); returning empty curve", exc)
        return []


def _spy_return_series_yfinance(
    oos_index: "pd.Index", start_date: str, end_date: str
) -> Optional["pd.Series"]:
    """Fetch SPY daily returns over ``[start_date, end_date]`` reindexed to
    ``oos_index`` through ``data.market_data.get_provider()
    .get_daily_bars_between`` (FMP, then yfinance as that provider's logged
    fallback; until 2026-11 this called ``yf.download`` directly, and the
    name is kept because the tier still ends in yfinance and tests patch it).
    Returns ``None`` (never raises, never fabricates — CONSTRAINT #6/#4) on
    any fetch failure or empty response.

    Used only while ``EOD_BAR_STORE_ENABLED`` is off (PR 2b) -- see
    :func:`_spy_return_series` below.
    """
    try:
        from data.market_data import get_provider

        df = get_provider().get_daily_bars_between("SPY", start_date, end_date)
        if df is None or df.empty:
            return None
        df.index = pd.to_datetime(df.index)
        close = df["Close"].squeeze()
        spy_ret = close.pct_change()
        return spy_ret.reindex(oos_index)
    except Exception as exc:  # pragma: no cover - network/parse defensive
        logger.debug("_spy_return_series_yfinance failed (%s); no macro benchmark", exc)
        return None


def _spy_return_series_fmp(
    oos_index: "pd.Index", start_date: str, end_date: str
) -> Optional["pd.Series"]:
    """SPY daily returns from the FMP bar store (``data/eod_bar_store.py``,
    PR 2b), reindexed to ``oos_index``: an OFFLINE read of the same
    ``FMP_BARS_ADJUSTMENT`` variant the strategy-side bars use
    (``scripts/refresh_validations.py`` tops SPY up in its admitted job).

    The harness is study code: it never fetches. Returns ``None`` (never
    raises, never fabricates -- CONSTRAINT #6/#4) when the store does not cover
    SPY through ``end_date``, holds no SPY bar on it, is switched off, or
    yields an empty ``Close`` series.
    """
    try:
        from data import eod_bar_store
        from data.market_data import _warn_once_if_fmp_bars_adjustment_mismatched
        from settings import settings as _settings

        if not eod_bar_store.store_enabled():
            return None
        variant = str(
            getattr(_settings, "FMP_BARS_ADJUSTMENT", "dividend-adjusted")
            or "dividend-adjusted"
        )
        _warn_once_if_fmp_bars_adjustment_mismatched(variant)
        df = eod_bar_store.get_store().read("SPY", variant, start_date, end_date)
        close = df["Close"].dropna()
        if close.empty:
            return None
        return close.pct_change().reindex(oos_index)
    except Exception as exc:  # noqa: BLE001 -- unavailable, never a raise (CONSTRAINT #6)
        logger.debug("_spy_return_series_fmp: SPY unavailable from the bar store (%s)", exc)
        return None


def _spy_return_series(
    oos_index: "pd.Index", start_date: str, end_date: str
) -> Optional["pd.Series"]:
    """SPY daily returns over ``[start_date, end_date]`` reindexed to
    ``oos_index``, from the FMP bar store (the same provider and variant as the
    strategy-side price fetch, so ``equity_curve`` and
    ``macro_benchmark_curve`` cover the same real-world dates; see
    ``docs/known_issues/sp500_macro_overlay_yfinance_truncation.md``).

    PR 2b (plan I7): while ``EOD_BAR_STORE_ENABLED`` is on there is **no
    yfinance tier** -- a store that cannot serve SPY means the overlay is
    unavailable (``None``), never another vendor's series. With the store
    switched off (a metered pass-through) the provider path
    (:func:`_spy_return_series_yfinance`) is used. Never raises.
    """
    try:
        spy_ret = _spy_return_series_fmp(oos_index, start_date, end_date)
    except Exception as exc:  # pragma: no cover - defensive, see docstring
        logger.debug("_spy_return_series: bar store tier raised (%s)", exc)
        spy_ret = None
    if spy_ret is not None:
        logger.debug("_spy_return_series: served by the FMP bar store")
        return spy_ret
    try:
        from data import eod_bar_store

        store_on = eod_bar_store.store_enabled()
    except Exception:  # noqa: BLE001 -- unknown = on (no other vendor)
        store_on = True
    if store_on:
        logger.debug("_spy_return_series: SPY not in the bar store; overlay unavailable")
        return None
    logger.debug("_spy_return_series: bar store off; provider path")
    return _spy_return_series_yfinance(oos_index, start_date, end_date)


def _build_macro_benchmark_curve(
    oos_index: "pd.Index",
    underlying_returns: Optional["pd.Series"],
    start_date: str,
    end_date: str,
) -> List[Dict[str, Any]]:
    """Base-100 SPY buy-&-hold aligned to the OOS index — a SEPARATE, explicitly
    labeled macro (broad-market) overlay, distinct from ``benchmark_curve`` (the
    strategy's OWN underlying).

    This is NOT a read-time fallback for a missing strategy benchmark — it is an
    independent market reference computed over the strategy's REAL OOS window.
    Returns ``[]`` (→ surfaces downstream as ``macro_benchmark: None``, never a
    fabricated line — CONSTRAINT #4) when:

      * SPY data is unavailable, OR
      * the strategy's underlying ALREADY IS SPY (a separate SPY overlay would
        just duplicate ``benchmark_curve``, so it is redundant).

    Never raises (CONSTRAINT #6).
    """
    try:
        spy_ret = _spy_return_series(oos_index, start_date, end_date)
        if spy_ret is None:
            return []
        # Redundancy guard: if the strategy's own underlying return series is
        # (numerically) SPY, the macro overlay duplicates benchmark_curve — skip.
        if underlying_returns is not None:
            try:
                aligned = pd.concat(
                    [underlying_returns.reindex(oos_index), spy_ret], axis=1
                ).dropna()
                if len(aligned) >= 2:
                    a = aligned.iloc[:, 0].to_numpy(dtype=float)
                    b = aligned.iloc[:, 1].to_numpy(dtype=float)
                    if np.allclose(a, b, rtol=1e-3, atol=1e-6):
                        return []
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("macro-benchmark redundancy check failed (%s)", exc)
        return _build_equity_curve(spy_ret)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("_build_macro_benchmark_curve failed (%s); empty curve", exc)
        return []


def _json_float(value: Any) -> Optional[float]:
    """``float(value)``, or ``None`` when it is missing, non-numeric or
    non-finite -- so a NaN/inf metric serializes as JSON ``null`` (the
    honest "unmeasured"), never as a bare ``NaN`` token."""
    try:
        if value is None:
            return None
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if np.isfinite(f) else None


class ValidationReport:
    """Standardized validation report output by the harness."""
    def __init__(
        self,
        name: str,
        start_date: str,
        end_date: str,
        sharpe: float,
        sortino: float,
        calmar: float,
        max_dd: float,
        turnover: float,
        hit_rate: float,
        avg_trade_pct: float,
        dsr: float,
        pbo: float,
        bias_report: Dict[str, Any],
        walk_forward_60_40: float,
        walk_forward_70_30: float,
        walk_forward_80_20: float,
        distribution: np.ndarray,
        paths: List[Dict[str, Any]],
        n_trials: int,
        mean_oos_sharpe: float = 0.0,
        is_options_selling: bool = False,
        stress_test_results: Optional[Dict[str, "StressResult"]] = None,
        family_multiple_testing: Optional[Dict[str, Any]] = None,
        equity_curve: Optional[List[Dict[str, Any]]] = None,
        benchmark_curve: Optional[List[Dict[str, Any]]] = None,
        macro_benchmark_curve: Optional[List[Dict[str, Any]]] = None,
        universe_coverage: Optional[Dict[str, Any]] = None,
        signal_sparsity_note: Optional[str] = None,
        dsr_inputs: Optional[Dict[str, Any]] = None,
        oos_paths_total: Optional[int] = None,
        oos_paths_valid: Optional[int] = None,
        cost_tier: Optional[str] = None,
        cost_bps_per_side: Optional[float] = None,
    ):
        self.name = name
        self.start_date = start_date
        self.end_date = end_date
        self.sharpe = sharpe
        self.sortino = sortino
        self.calmar = calmar
        self.max_dd = max_dd
        self.turnover = turnover
        self.hit_rate = hit_rate
        self.avg_trade_pct = avg_trade_pct
        self.dsr = dsr
        self.pbo = pbo
        self.bias_report = bias_report
        self.walk_forward_60_40 = walk_forward_60_40
        self.walk_forward_70_30 = walk_forward_70_30
        self.walk_forward_80_20 = walk_forward_80_20
        self.distribution = distribution
        self.paths = paths
        self.n_trials = n_trials
        # Mean out-of-sample annualized Sharpe across all CPCV combinatorial
        # paths (validation/metrics.py::run_cpcv_evaluation's "mean_oos_sharpe"),
        # distinct from self.sharpe (the full-sample net-of-cost Sharpe used by
        # the deployable gate). Surfaced only by the dedicated CPCV HTML report
        # (see _render_cpcv_report) — not part of the deployability decision.
        self.mean_oos_sharpe = mean_oos_sharpe
        # CPCV paths evaluated / paths with a finite OOS Sharpe (disclosure only,
        # never a gate input). With the OOS gate on, sharpe/max_dd are the mean over
        # the valid paths, so valid < total means a strategy that was flat (undefined
        # Sharpe) in some periods is summarized by the periods where it traded. None =
        # not recorded (a report built by a caller that does not pass the counts).
        self.oos_paths_total = oos_paths_total
        self.oos_paths_valid = oos_paths_valid
        # Tail-scenario stress testing (validation/stress_scenarios.py). Only
        # populated/enforced for options-selling strategies, whose negatively
        # skewed payoff is not protected by the full-sample MaxDD gate below.
        self.is_options_selling = is_options_selling
        self.stress_test_results = stress_test_results
        # Family-wise multiple-testing correction (validation/multiple_testing.py),
        # computed opportunistically ACROSS every strategy's persisted
        # *_validation_summary.json on disk — see
        # compute_family_multiple_testing_report(). None until that function has
        # been called at least once for this report (e.g. by run()'s final step).
        self.family_multiple_testing = family_multiple_testing
        # Downsampled base-100 OOS equity curve ([{date, value}, ...]) for the
        # Pilots PWA performance chart. [] (never a fabricated flat line) when the
        # strategy produced no meaningful returns. See _build_equity_curve().
        self.equity_curve = equity_curve or []
        # Downsampled base-100 benchmark curve aligned to the SAME OOS index as
        # equity_curve — buy-&-hold of the underlying the strategy trades (the
        # harness's `y` return series). [] (never a fabricated line — CONSTRAINT
        # #4) when no meaningful underlying return series is available, which
        # surfaces downstream as benchmark: None. See run() / _build_equity_curve().
        self.benchmark_curve = benchmark_curve or []
        # Downsampled base-100 SPY (broad-market) buy-&-hold curve aligned to the
        # SAME OOS index as equity_curve — a SEPARATE, explicitly-labeled macro
        # overlay, DISTINCT from benchmark_curve (the strategy's own underlying).
        # [] (never fabricated — CONSTRAINT #4) when SPY data is unavailable OR the
        # strategy's underlying already IS SPY (redundant); surfaces downstream as
        # macro_benchmark: None. See run() / _build_macro_benchmark_curve().
        self.macro_benchmark_curve = macro_benchmark_curve or []
        # Universe-fetch coverage for this run — {"requested": int, "fetched":
        # int, "coverage_pct": float, "missing": [tickers]} — or None when the
        # caller doesn't track a declared universe (e.g. this class's own
        # built-in single-ticker SPY fallback in run() when no X/y is passed).
        # None is treated as "not applicable" (matches is_options_selling=False
        # skipping the stress gate below), NOT as coverage failure — see
        # universe_coverage_ok. Populated by scripts/refresh_validations.py's
        # _validate_single_strategy from data it already computes (available
        # vs. universe) -- no new fetch/network logic. See
        # validation.thresholds.MIN_UNIVERSE_COVERAGE_PCT's docstring and
        # docs/known_issues/xsec_universe_coverage_concurrency_variance.md for
        # the motivating bug (a cross-sectional strategy's whole verdict
        # silently depending on which random ticker subset happened to
        # download that run, under concurrent FMP rate-limit throttling).
        self.universe_coverage = universe_coverage
        # Self-diagnosing "insufficient trading signal" note (see
        # validation/metrics.py::describe_signal_sparsity). None when the
        # underlying return series carried genuine signal for its own
        # Sharpe/PBO/DSR/MaxDD to be a real measurement, even a poor one.
        self.signal_sparsity_note = signal_sparsity_note
        # The exact inputs behind self.dsr (validation/metrics.py::
        # run_cpcv_evaluation's "dsr_inputs": sr_observed, n_trials,
        # sr_variance, skew, kurtosis, n_observations, freq,
        # single_trial_shortcut), persisted in the JSON summary so the
        # family-wise DSR / Benjamini-Hochberg sweep uses each strategy's REAL
        # moments and sample size rather than invented defaults. None when
        # CPCV produced no measurable path (or for a report built without it).
        self.dsr_inputs = dsr_inputs
        # Liquidity tier and per-side rate every net-of-cost number above used
        # (None: a report built without them, i.e. before 2026-12-28's flat 11 bps).
        self.cost_tier = cost_tier
        self.cost_bps_per_side = cost_bps_per_side

    @property
    def universe_coverage_ok(self) -> bool:
        """Whether this run's universe coverage is trustworthy enough to
        certify a deployability verdict.

        True when coverage wasn't tracked by the caller (``universe_coverage
        is None``) OR the fraction of the declared universe actually fetched
        this run is >= ``MIN_UNIVERSE_COVERAGE_PCT``. False when a strategy's
        declared universe was only partially fetched below that bar — e.g.
        FMP rate-limit throttling under concurrent load silently dropped 40%
        of a cross-sectional strategy's ~500-name universe, producing a
        confident-looking but coverage-dependent PBO/DSR/Sharpe/MaxDD verdict
        that would flip on a re-run against a different random subset.
        """
        if self.universe_coverage is None:
            return True
        pct = self.universe_coverage.get("coverage_pct")
        if pct is None:
            return True
        return bool(pct >= MIN_UNIVERSE_COVERAGE_PCT)

    @property
    def stress_gate_passed(self) -> bool:
        """Whether the tail-scenario stress gate passed. Always True for
        non-options-selling strategies (the gate does not apply). For
        options-selling strategies, delegates to passes_stress_gate(), which
        fails closed when results are missing."""
        if not self.is_options_selling:
            return True
        return passes_stress_gate(self.stress_test_results)

    @property
    def deployable(self) -> bool:
        """
        True iff all conservative validation criteria are satisfied:
        1. PBO < 50%
        2. DSR > 95%
        3. Net-of-cost Sharpe > 0.5
        4. Max Drawdown < 30%
        5. (options-selling only) Tail-scenario stress gate: max drawdown
           < 50% AND account survives in EVERY dated shock window
           (validation/stress_scenarios.py). Fails closed if an
           options-selling strategy was never stress-tested.
        6. Universe coverage: >= MIN_UNIVERSE_COVERAGE_PCT of the strategy's
           declared universe must have actually been fetched this run (see
           universe_coverage_ok). Fails closed if coverage was tracked and
           came in below the bar -- a strategy's whole verdict can otherwise
           silently depend on which random subset of tickers happened to
           download that run (see validation.thresholds.MIN_UNIVERSE_COVERAGE_PCT).
           Always True when coverage wasn't tracked by the caller.

        Thresholds are imported from :mod:`validation.thresholds` so the GUI
        and harness always share the same values.
        """
        pbo_pass = self.pbo < PBO_MAX
        dsr_pass = self.dsr > DSR_MIN
        sharpe_pass = (not np.isnan(self.sharpe)) and (self.sharpe > NET_SHARPE_MIN)
        max_dd_pass = (not np.isnan(self.max_dd)) and (self.max_dd < MAX_DRAWDOWN_MAX)
        return bool(
            pbo_pass and dsr_pass and sharpe_pass and max_dd_pass
            and self.stress_gate_passed and self.universe_coverage_ok
        )

    @property
    def family_bh_significant(self) -> Optional[bool]:
        """Whether this strategy survives family-wise (Benjamini-Hochberg FDR)
        multiple-testing correction across every strategy summary on disk.

        ADVISORY ONLY — returns ``None`` until the family sweep has populated
        ``family_multiple_testing`` (i.e. it is unknown at the first JSON write,
        before ``compute_family_multiple_testing_report`` runs). Looks this
        strategy up by name in the parallel ``strategy_ids`` / ``bh_rejected``
        lists; ``None`` if the name isn't present or the lists are malformed.
        """
        fmt = self.family_multiple_testing
        if not fmt:
            return None
        ids = fmt.get("strategy_ids") or []
        rejected = fmt.get("bh_rejected") or []
        try:
            i = ids.index(self.name)
        except ValueError:
            return None
        if i >= len(rejected):
            return None
        # None = excluded from BH as "not tested" (e.g. a single-trial DSR
        # shortcut has no real p-value) -- unknown, never read as a verdict.
        if rejected[i] is None:
            return None
        return bool(rejected[i])

    @property
    def family_deployable(self) -> Optional[bool]:
        """ADVISORY verdict — deliberately SEPARATE from the hard ``deployable``
        gate and never a substitute for it.

        ``deployable AND family_bh_significant`` — i.e. the strategy passes all
        the single-strategy gates AND survives family-wise multiple-testing
        correction. Strictly more conservative than ``deployable``.

        Returns ``None`` when the family sweep hasn't run yet (verdict unknown),
        NOT ``False`` — an unknown family verdict must never read as a rejection.
        The family correction depends on which sibling ``*_validation_summary.json``
        files happen to be on disk (run-order / batch dependent), so it is
        surfaced as advisory context only and MUST NOT be wired into the hard
        deploy decision.
        """
        sig = self.family_bh_significant
        if sig is None:
            return None
        return bool(self.deployable and sig)

    def to_summary_dict(self) -> dict:
        """Return a JSON-serialisable summary suitable for the preflight check and dashboard."""
        from datetime import datetime, timezone
        import dataclasses

        # family_multiple_testing["family_dsr"] holds FamilyDSRResult
        # dataclass instances (validation/multiple_testing.py), which
        # json.dumps cannot serialize on its own — convert to plain dicts so
        # this summary round-trips through JSON (used by both the
        # overwritten *_validation_summary.json snapshot and the appended
        # validation-history JSONL rows).
        family_mt = self.family_multiple_testing
        if family_mt is not None:
            family_mt = dict(family_mt)
            family_dsr = family_mt.get("family_dsr")
            if family_dsr is not None:
                family_mt["family_dsr"] = [
                    {
                        k: (_json_float(v) if isinstance(v, float) else v)
                        for k, v in dataclasses.asdict(r).items()
                    } if dataclasses.is_dataclass(r) else r
                    for r in family_dsr
                ]

        return {
            "strategy_id": self.name,
            "deployable": self.deployable,
            # ADVISORY family-wise verdict (see family_deployable /
            # family_bh_significant). Separate from the hard `deployable` gate;
            # None until the family multiple-testing sweep has run.
            "family_deployable": self.family_deployable,
            "family_bh_significant": self.family_bh_significant,
            # NaN (unmeasured -- e.g. CPCV produced no measurable path) is
            # written as JSON null, never as the non-standard `NaN` token a
            # browser's JSON.parse rejects. `deployable` above already failed
            # closed on it.
            "pbo": _json_float(self.pbo),
            # What `pbo` is based on (validation/pbo_basis.py): "single_trial"
            # when n_trials <= 1 -- PBO is the documented 0.0 convention, not
            # a measurement, though it still passes the gate -- or "cpcv".
            # None when pbo itself is NaN (unmeasured; never labelled).
            "pbo_basis": pbo_basis(self.n_trials, self.pbo),
            "dsr": _json_float(self.dsr),
            # Exact inputs behind `dsr` (see ValidationReport.dsr_inputs),
            # NaN-free, for the family-wise multiple-testing sweep.
            "dsr_inputs": (
                {k: (_json_float(v) if isinstance(v, float) else v)
                 for k, v in self.dsr_inputs.items()}
                if isinstance(self.dsr_inputs, dict) else None
            ),
            "sharpe": float(self.sharpe) if not np.isnan(self.sharpe) else None,
            "max_drawdown": float(self.max_dd) if not np.isnan(self.max_dd) else None,
            # CPCV paths evaluated / with a finite OOS Sharpe (None = not recorded).
            # Disclosure only: valid < total means sharpe/max_drawdown above (OOS gate
            # on) average only the paths where the strategy was not flat.
            "oos_paths_total": self.oos_paths_total,
            "oos_paths_valid": self.oos_paths_valid,
            # Cost basis of the net-of-cost numbers. A summary without these keys
            # was charged the old flat 11 bps per side.
            "cost_tier": self.cost_tier,
            "cost_bps_per_side": self.cost_bps_per_side,
            "is_options_selling": self.is_options_selling,
            "stress_gate_passed": self.stress_gate_passed,
            # Universe-fetch coverage for this run (None when not tracked by
            # the caller) and the derived pass/fail against
            # MIN_UNIVERSE_COVERAGE_PCT -- see universe_coverage_ok's
            # docstring. Below-threshold coverage already forces `deployable`
            # False above; these two fields exist so a reader can see WHY,
            # rather than a bare False with no distinguishing signal from a
            # genuine PBO/DSR/Sharpe/MaxDD failure.
            "universe_coverage": self.universe_coverage,
            "universe_coverage_ok": self.universe_coverage_ok,
            # Self-diagnosing "insufficient trading signal" note (None when
            # not applicable) -- see validation/metrics.py::describe_signal_sparsity.
            "signal_sparsity_note": self.signal_sparsity_note,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "report_date": datetime.now(timezone.utc).date().isoformat(),
            # n_trials is persisted so validation.multiple_testing's family-wise
            # DSR correction can be computed opportunistically across every
            # strategy's *_validation_summary.json on disk, without needing to
            # re-run any backtest (see compute_family_multiple_testing_report).
            "n_trials": int(self.n_trials),
            "family_multiple_testing": family_mt,
            # Downsampled base-100 OOS equity curve for the Pilots PWA performance
            # chart ([] when no meaningful returns — never a fabricated line).
            "equity_curve": self.equity_curve or [],
            # Downsampled base-100 benchmark (buy-&-hold of the underlying) aligned
            # to the same OOS index as equity_curve ([] — never fabricated — when
            # no meaningful underlying return series is available).
            "benchmark_curve": self.benchmark_curve or [],
            # Downsampled base-100 SPY (broad-market) buy-&-hold aligned to the
            # same OOS index as equity_curve — a SEPARATE labeled macro overlay
            # ([] — never fabricated — when SPY is unavailable OR the underlying
            # already IS SPY, making a separate overlay redundant).
            "macro_benchmark_curve": self.macro_benchmark_curve or [],
        }


# Serializes StrategyValidationHarness.run()'s write-summary -> glob-read
# every sibling *_validation_summary.json -> recompute family stats ->
# re-write sequence (see step 6/6b in run()). scripts/refresh_validations.py's
# --workers>1 path can call run() for multiple strategies concurrently from
# separate threads sharing one reports_dir; without this lock, one thread's
# family-wise multiple-testing snapshot could be computed mid-write of
# another thread's summary file, making the result non-deterministic and
# run-to-run inconsistent. compute_family_multiple_testing_report() is
# read-only itself (never writes), so this lock only needs to wrap the
# read-modify-write sequence in run(), not the function below.
_FAMILY_REPORT_LOCK = threading.Lock()


def compute_family_multiple_testing_report(
    reports_dir: str = "reports",
    *,
    alpha: float = FAMILY_WISE_ALPHA,
    p_from_dsr: bool = True,
) -> Dict[str, Any]:
    """Opportunistically compute the family-wise multiple-testing correction
    across EVERY strategy validation summary currently on disk, without
    requiring the caller to know in advance which strategies belong to a
    "family" — every ``*_validation_summary.json`` in *reports_dir*
    (written by ``StrategyValidationHarness._write_json_summary`` via
    ``ValidationReport.to_summary_dict()``) is treated as one member of the
    signal family (see ``signals/registry.py`` for the ~17 registered
    modules this typically corresponds to).

    Two independent corrections are surfaced:
      1. Benjamini-Hochberg FDR control over p-values derived from each
         strategy's DSR (``p = 1 - dsr``, since DSR is itself already a
         one-sided probability that the true Sharpe is > 0 — see
         ``p_from_dsr``).
      2. Family-wise Deflated Sharpe Ratio: the TOTAL trial count across every
         strategy, and the spread of Sharpes across them, in place of each
         one's own.

    Dead-letter resilient (CONSTRAINT #6): a missing/malformed
    ``reports_dir``, an unreadable JSON file, or a strategy summary lacking
    the fields needed for one of the two corrections is logged and skipped
    (or contributes NaN for that one strategy) rather than aborting the
    whole aggregate report.

    Parameters
    ----------
    reports_dir:
        Directory to scan for ``*_validation_summary.json`` files.
    alpha:
        Target false discovery rate for Benjamini-Hochberg (default
        ``validation.thresholds.FAMILY_WISE_ALPHA``).
    p_from_dsr:
        When True (default), derives each strategy's p-value as
        ``1 - dsr`` — a strategy's DSR already IS the (one minus) p-value of
        the null "true Sharpe <= 0" hypothesis under Bailey & Lopez de
        Prado's framework, so this reuses it rather than inventing a new
        statistic. A strategy whose DSR is missing/NaN, or is
        ``deflated_sharpe_ratio``'s single-trial ``return 1.0`` shortcut (no
        test ran), has no p-value: it is excluded from the BH family (it
        does not count toward m) and its ``bh_rejected`` entry is ``None``
        ("not tested") -- never p = 0, which would always read significant.

    The family-wise DSR uses each strategy's own persisted ``dsr_inputs``
    (observed Sharpe, SR variance across trials, skew, kurtosis, effective
    sample size, annualization) -- the exact inputs its own DSR used. A
    summary without them (written before 2026-11-18) gets NaN family DSR
    rather than a DSR on generic placeholder moments. Reporting/DB columns
    only: none of this feeds the hard ``deployable`` gate.

    Returns
    -------
    Dict[str, Any]
        ``{"strategy_ids": [...], "bh_rejected": [True/False/None, ...], "family_dsr":
        [FamilyDSRResult, ...], "n_strategies": int, "summary_text": str}``.
        ``{"strategy_ids": [], "bh_rejected": [], "family_dsr": [],
        "n_strategies": 0, "summary_text": "..."}`` if no summaries are
        found or the directory can't be read (never raises).
    """
    import json
    from pathlib import Path

    empty_result: Dict[str, Any] = {
        "strategy_ids": [],
        "bh_rejected": [],
        "family_dsr": [],
        "n_strategies": 0,
        "summary_text": format_multiple_testing_summary([], [], []),
    }

    try:
        dir_path = Path(reports_dir)
        if not dir_path.is_dir():
            logger.info(
                "compute_family_multiple_testing_report: reports_dir %r does not "
                "exist; nothing to aggregate.", reports_dir,
            )
            return empty_result

        summary_files = sorted(dir_path.glob("*_validation_summary.json"))
    except Exception as exc:
        logger.warning(
            "compute_family_multiple_testing_report: failed to scan %r: %s",
            reports_dir, exc,
        )
        return empty_result

    strategy_ids: List[str] = []
    sharpes: List[float] = []
    n_trials_list: List[int] = []
    dsr_list: List[float] = []
    shortcut_list: List[bool] = []
    sr_var_list: List[float] = []
    skew_list: List[float] = []
    kurt_list: List[float] = []
    n_obs_list: List[float] = []
    freq_list: List[float] = []

    def _f(v: Any) -> float:
        # None / non-numeric -> NaN (unmeasured), never a stand-in value.
        try:
            return float(v) if v is not None else float("nan")
        except (TypeError, ValueError):
            return float("nan")

    for f in summary_files:
        try:
            payload = json.loads(f.read_text(encoding="utf-8"))
            sid = str(payload.get("strategy_id", f.stem))
            n_trials = int(payload.get("n_trials", 1))
            dsr = _f(payload.get("dsr"))
            inputs = payload.get("dsr_inputs")
            inputs = inputs if isinstance(inputs, dict) else {}
            if "single_trial_shortcut" in inputs:
                shortcut = bool(inputs["single_trial_shortcut"])
            else:
                # Summary written before dsr_inputs existed: n_trials<=1 with
                # DSR exactly 1.0 is deflated_sharpe_ratio's legacy no-test
                # shortcut -- not a measured p-value of 0.
                shortcut = n_trials <= 1 and dsr == 1.0
            # The family DSR must use the SAME observed Sharpe its moments
            # describe (CPCV's mean OOS Sharpe, sr_observed); a summary
            # without dsr_inputs falls back to its headline Sharpe, and its
            # unmeasured moments below make its family DSR NaN anyway.
            sr = _f(inputs.get("sr_observed")) if "sr_observed" in inputs else _f(payload.get("sharpe"))
        except Exception as exc:  # noqa: BLE001 - one bad file must not abort the sweep
            logger.warning(
                "compute_family_multiple_testing_report: skipping unreadable "
                "summary %s: %s", f, exc,
            )
            continue
        strategy_ids.append(sid)
        sharpes.append(sr)
        n_trials_list.append(n_trials)
        dsr_list.append(dsr)
        shortcut_list.append(shortcut)
        sr_var_list.append(_f(inputs.get("sr_variance")))
        skew_list.append(_f(inputs.get("skew")))
        kurt_list.append(_f(inputs.get("kurtosis")))
        n_obs_list.append(_f(inputs.get("n_observations")))
        freq_list.append(_f(inputs.get("freq")))

    if not strategy_ids:
        return empty_result

    # Benjamini-Hochberg over the strategies that were actually TESTED. A
    # strategy whose DSR is missing/NaN, or is the single-trial `return 1.0`
    # shortcut (no test ran -- treating it as p = 1 - 1.0 = 0 would count it
    # as maximally significant), is excluded from the family entirely: its
    # bh_rejected entry is None ("not tested"), and it does not inflate m.
    try:
        bh_rejected: List[Optional[bool]] = [None] * len(strategy_ids)
        if p_from_dsr:
            tested_idx = [
                i for i, (dsr, sc) in enumerate(zip(dsr_list, shortcut_list))
                if np.isfinite(dsr) and not sc
            ]
            if tested_idx:
                tested_rejected = benjamini_hochberg(
                    [1.0 - dsr_list[i] for i in tested_idx], alpha=alpha,
                )
                for i, rej in zip(tested_idx, tested_rejected):
                    bh_rejected[i] = bool(rej)
    except Exception as exc:
        logger.warning(
            "compute_family_multiple_testing_report: benjamini_hochberg failed: %s", exc,
        )
        bh_rejected = [None] * len(strategy_ids)

    try:
        # Each strategy's REAL moments and sample size (persisted dsr_inputs);
        # a summary without them gets NaN family DSR, never invented moments.
        family_dsr = deflated_sharpe_family(
            sharpes, n_trials_list, strategy_ids=strategy_ids,
            sr_variance=sr_var_list, skew=skew_list, kurtosis=kurt_list,
            n_observations=n_obs_list, freq=freq_list,
        )
    except Exception as exc:
        logger.warning(
            "compute_family_multiple_testing_report: deflated_sharpe_family failed: %s", exc,
        )
        family_dsr = []

    summary_text = format_multiple_testing_summary(bh_rejected, strategy_ids, family_dsr)

    return {
        "strategy_ids": strategy_ids,
        "bh_rejected": bh_rejected,
        "family_dsr": family_dsr,
        "n_strategies": len(strategy_ids),
        "summary_text": summary_text,
    }


def read_validation_history(
    strategy_id: str,
    history_dir: str = "reports/history",
) -> List[Dict[str, Any]]:
    """Read the persisted run-over-run validation history for one strategy.

    Unlike ``reports/<strategy>_validation_summary.json`` (overwritten every
    harness run — the CURRENT snapshot only), ``StrategyValidationHarness``
    also appends one row per run to
    ``reports/history/<strategy>_validation_history.jsonl`` (see
    ``_append_validation_history``), so PBO/DSR/Sharpe/MaxDD can be plotted
    as a time series across runs.

    Dead-letter resilient (CONSTRAINT #6): a missing directory/file or a
    corrupt line is skipped rather than raising — returns ``[]`` (never
    fabricates rows, CONSTRAINT #4) when no history exists yet.

    Parameters
    ----------
    strategy_id:
        The strategy's ``name`` (as passed to ``StrategyValidationHarness.run``).
    history_dir:
        Directory containing the per-strategy ``*_validation_history.jsonl``
        files. Defaults to ``reports/history``.

    Returns
    -------
    list[dict]
        Chronological (oldest-first) list of ``ValidationReport.to_summary_dict()``
        snapshots, one per past run. Empty list if none exist or the file
        can't be read.
    """
    import json
    from pathlib import Path

    safe_name = strategy_id.replace(" ", "_").replace("/", "_")
    target = Path(history_dir) / f"{safe_name}_validation_history.jsonl"
    if not target.exists():
        return []

    rows: List[Dict[str, Any]] = []
    try:
        for line in target.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception as exc:  # noqa: BLE001 - one bad line must not abort the read
                logger.debug("read_validation_history(%s): skipping corrupt line: %s", strategy_id, exc)
                continue
    except Exception as exc:
        logger.warning("read_validation_history(%s): failed to read %s: %s", strategy_id, target, exc)
        return []
    return rows


def _declared_trading_days(value: Any) -> Optional[float]:
    """A declared horizon/step in trading days, as a float, when ``value`` is
    a real finite number > 0; ``None`` otherwise (not declared). Only plain
    ``int``/``float`` count -- a ``bool``, a string or a test double's
    auto-attribute (e.g. ``MagicMock().return_horizon_days``) must never be
    mistaken for a declaration and silently change a strategy's numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        return None
    v = float(value)
    if not np.isfinite(v) or v <= 0:
        return None
    return v


#: Tier charged when neither the caller nor the adapter declares one.
DEFAULT_COST_TIER = "mid_cap"


class StrategyValidationHarness:
    """
    Validation harness that runs Walk-Forward and CPCV tests on strategies.
    Gates strategy deployment using DSR, PBO, Sharpe, and Drawdown.
    """
    def __init__(
        self,
        strategy_fn: Callable[[pd.DataFrame, pd.Series, pd.DataFrame, pd.Series], List[Dict[str, Any]]],
        universe_fn: Callable[[date], List[str]],
        cost_model: TieredCostModel,
        n_cpcv_splits: int = 10,
        n_test_splits: int = 2,
        is_options_selling: bool = False,
        stress_returns_fn: Optional[Callable[[str, str], pd.Series]] = None,
        reports_dir: str = "reports",
        record_to_history_db: bool = True,
        return_horizon_days: Optional[float] = None,
        sampling_step_days: Optional[float] = None,
        cost_tier: Optional[str] = None,
    ):
        """
        Args:
            strategy_fn: Callable returning [ {"params": str/dict, "train_returns": pd.Series, "test_returns": pd.Series} ]
            universe_fn: Callable taking date and returning list of constituents.
            cost_model: TieredCostModel instance.
            is_options_selling: When True, the report enforces the tail-scenario
                stress gate (validation/stress_scenarios.py) in addition to the
                standard PBO/DSR/Sharpe/MaxDD gates.
            stress_returns_fn: Callable (start, end) -> daily strategy returns
                Series, used to replay the strategy across each dated shock
                window. REQUIRED for options-selling strategies — if omitted,
                the stress gate fails closed (strategy is not deployable).
            reports_dir: Directory for JSON summaries, run history, and
                rendered HTML reports (default "reports" — the real repo
                directory consumed by scripts/preflight_check.py and the
                Command Center's Observability / Gravity Audit tabs
                (gui/panels/observability.py, gui/panels/gravity_audit.py)).
                Tests and audit sandboxes MUST override this to an isolated
                tmp directory so smoke-test/negative-control runs never
                clobber real strategy reports.
            record_to_history_db: When False, skip the durable copy in the
                ``validation_runs`` DB table. ``reports_dir`` only isolates the
                FILES a run writes; the DB lives at the shared
                ``settings.LOCAL_DATA_ROOT``, so audit sandboxes running
                synthetic controls (e.g. the Gravity suite's Random_Audit /
                Trending_Audit) MUST pass False or their fake strategies land
                in the operator's real validation history and read back as
                real deployability results.
            return_horizon_days: Optional per-observation return horizon in
                TRADING days, for an adapter whose every return observation
                spans more than one trading day (``lgbm_ranker``: 21-day
                forward spreads). When ``None`` (the default), it is read
                from ``strategy_fn.return_horizon_days`` if the adapter
                declared it there; when still ``None``, every number is
                computed exactly as before (sampling-interval annualization,
                once-per-observation cost, ``len(X)``-based DSR T). When
                declared: Sharpe/Sortino/Calmar annualize with ``252 / h``,
                the per-day turnover cost is charged for the ``h`` trading
                days each observation covers, and (with
                ``sampling_step_days``) the DSR sample count is the effective
                ``T * step / h`` and the compounded MaxDD / equity curve use
                the overlapping-cohort series ``r * step / h``. See
                ``validation.metrics.horizon_annualization_freq`` /
                ``overlap_path_scale`` / ``effective_n_observations``.
            sampling_step_days: Trading days between consecutive observations
                (``lgbm_ranker``: 5). Defaults to
                ``strategy_fn.sampling_step_days`` when the adapter declared
                it, else to ``return_horizon_days`` (non-overlapping).
            cost_tier: Liquidity tier (a ``TieredCostModel.
                spread_bps_by_liquidity`` key) the turnover is charged at.
                Defaults to ``strategy_fn.cost_tier``, else ``"mid_cap"``: an
                undeclared universe is charged the dearer of the two tiers the
                registry uses.
        """
        if return_horizon_days is None:
            return_horizon_days = getattr(strategy_fn, "return_horizon_days", None)
        if sampling_step_days is None:
            sampling_step_days = getattr(strategy_fn, "sampling_step_days", None)
        self.return_horizon_days = _declared_trading_days(return_horizon_days)
        step = _declared_trading_days(sampling_step_days)
        self.sampling_step_days = step if step is not None else self.return_horizon_days
        self.cost_tier = cost_tier or getattr(strategy_fn, "cost_tier", None) or DEFAULT_COST_TIER
        self.strategy_fn = strategy_fn
        self.universe_fn = universe_fn
        self.cost_model = cost_model
        self.n_cpcv_splits = n_cpcv_splits
        self.n_test_splits = n_test_splits
        self.is_options_selling = is_options_selling
        self.stress_returns_fn = stress_returns_fn
        self.reports_dir = reports_dir
        self.record_to_history_db = record_to_history_db

    def run(
        self,
        start_date: str,
        end_date: str,
        X: Optional[pd.DataFrame] = None,
        y: Optional[pd.Series] = None,
        strategy_name: str = "Strategy",
        t1: Optional[pd.Series] = None,
        universe_coverage: Optional[Dict[str, Any]] = None,
    ) -> ValidationReport:
        """
        Runs the full validation suite. If X/y are not provided, downloads data.

        Args:
            t1: Optional event-end-times Series, forwarded verbatim to
                ``run_cpcv_evaluation`` -> ``CombinatorialPurgedCV.split()``.
                ``None`` (the default) reproduces the pre-existing behavior
                exactly for every flat-``DatetimeIndex`` adapter already
                registered in ``scripts.refresh_validations.STRATEGY_REGISTRY``
                — CPCV synthesizes its own default t1 in that case, same as
                before this parameter existed. REQUIRED (raises inside
                ``CombinatorialPurgedCV.split()`` otherwise) when ``X.index``
                is a ``pd.MultiIndex`` — see that method's own docstring.
            universe_coverage: Optional ``{"requested": int, "fetched": int,
                "coverage_pct": float, "missing": [tickers]}`` describing how
                much of the caller's declared universe was actually fetched
                this run. ``None`` (the default) reproduces the pre-existing
                behavior exactly — see ``ValidationReport.universe_coverage_ok``.
                Forwarded verbatim into the constructed ``ValidationReport``.
        """
        logger.info(f"Starting validation harness for {strategy_name}...")
        
        # 1. Load universe with survivorship report. Guarded (mirrors
        # simulation_engine.py::print_survivorship_warning_for_backtest's
        # existing try/except around the same call): a universe-loader
        # failure (network down, Wikipedia page shape changed, FMP
        # unavailable) must never crash the whole validation run over one
        # diagnostic metric. Degrades to an honestly NaN/None-flagged
        # bias_report (CONSTRAINT #4 -- never fabricate n_current/
        # estimated_bias_pct) rather than raising.
        start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
        try:
            _, bias_report = get_universe_with_survivorship_warning(start_dt)
        except Exception as exc:
            logger.warning(
                "Survivorship-bias universe lookup failed, degrading to NaN sentinel: %s", exc
            )
            bias_report = {
                "n_current": None,
                "n_at_date": None,
                "n_delisted_in_period": None,
                "estimated_bias_pct": float("nan"),
                "data_unavailable": True,
                "error": str(exc),
            }

        # 2. Get Data
        if X is None or y is None:
            logger.info("No input data provided. Fetching SPY benchmark data for validation...")
            # Default to SPY for CLI/benchmark validation
            try:
                from data.market_data import get_provider

                # FMP first, yfinance only as the provider's logged fallback.
                df = get_provider().get_daily_bars_between("SPY", start_date, end_date)
            except Exception as exc:
                logger.warning("SPY validation bars fetch failed: %s", exc)
                df = pd.DataFrame()
            if df.empty:
                raise RuntimeError("Failed to download validation data.")
            # Standardize index
            df.index = pd.to_datetime(df.index)
            
            # Squeeze columns to handle potential DataFrame structure from yfinance download
            close_col = df["Close"].squeeze()
            vol_col = df["Volume"].squeeze()
            
            # Create features
            X_df = pd.DataFrame(index=df.index)
            X_df["close_lag1"] = close_col.shift(1)
            X_df["vol_lag1"] = vol_col.shift(1)
            X_df = X_df.dropna()
            
            y_series = close_col.pct_change().loc[X_df.index]
            X = X_df
            y = y_series
            
        n_samples = len(X)

        # Infer this run's annualization frequency ONCE, from the adapter's own `y`
        # return-observation cadence (validation/metrics.py::infer_annualization_freq)
        # -- threaded through every Sharpe/Sortino/Calmar/DSR computation below so a
        # single run never mixes two different annualization assumptions across its
        # own walk-forward/CPCV/full-sample metrics (see that function's own
        # docstring for the motivating lgbm_ranker bug and the daily-cadence-snap
        # math). `y` is used (rather than `full_returns`, which isn't computed until
        # step 5) because it is available this early and, for every adapter in
        # scripts.refresh_validations.STRATEGY_REGISTRY, its own DatetimeIndex
        # already carries the SAME cadence the adapter's precomputed/strategy_fn
        # returns are sliced onto (see the STRATEGY_REGISTRY cadence survey in the
        # PR that introduced this fix).
        inferred_freq = infer_annualization_freq(y)
        # A declared per-observation return HORIZON overrides the sampling
        # cadence above: an h-trading-day return annualizes with 252/h no
        # matter how often it is sampled (lgbm_ranker: 21-day spreads sampled
        # every 5 days -> 12/yr, not the ~52/yr the 7-calendar-day gap
        # implies). Undeclared (every other adapter): unchanged.
        return_horizon_days = getattr(self, "return_horizon_days", None)
        sampling_step_days = getattr(self, "sampling_step_days", None)
        horizon_freq = horizon_annualization_freq(return_horizon_days)
        if horizon_freq is not None:
            inferred_freq = horizon_freq
        # Overlapping-cohort scale for COMPOUNDED quantities (MaxDD, Calmar's
        # denominator, the equity curve) -- 1.0 unless an overlapping horizon
        # is declared. See validation.metrics.overlap_path_scale.
        path_scale = overlap_path_scale(return_horizon_days, sampling_step_days)

        # 3. Walk-Forward Stability Checks (60/40, 70/30, 80/20)
        wf_sharpes = {}
        for split_pct in [0.60, 0.70, 0.80]:
            split_idx = int(n_samples * split_pct)
            X_train, y_train = X.iloc[:split_idx], y.iloc[:split_idx]
            X_test, y_test = X.iloc[split_idx:], y.iloc[split_idx:]
            
            trials = self.strategy_fn(X_train, y_train, X_test, y_test)
            if trials:
                # Find best in-sample configuration
                is_sharpes = [sharpe_ratio(t["train_returns"], freq=inferred_freq) for t in trials]
                # nanargmax raises ValueError on an all-NaN slice (e.g. constant
                # returns have zero std → NaN Sharpe); guard with any-valid check.
                has_valid = any(not np.isnan(s) for s in is_sharpes)
                best_idx = int(np.nanargmax(is_sharpes)) if has_valid else 0
                best_trial = trials[best_idx]

                # Apply transaction cost model to test returns
                turnover = best_trial.get("turnover", 0.05)
                net_test_returns = self._apply_cost_model(best_trial["test_returns"], turnover=turnover)
                wf_sr = sharpe_ratio(net_test_returns, freq=inferred_freq)
                wf_sharpes[split_pct] = wf_sr if not np.isnan(wf_sr) else float("nan")
            else:
                wf_sharpes[split_pct] = float("nan")

        # settings.VALIDATION_HARNESS_OOS_GATE_ENABLED (opt-in, default False —
        # see settings.py for the full honesty writeup): when True, CPCV's own
        # DSR/PBO Sharpes are computed net-of-cost (same turnover-scaled cost
        # model as the rest of this harness) instead of on gross returns.
        oos_gate_enabled = False
        try:
            from settings import settings as _oos_gate_settings
            oos_gate_enabled = bool(
                getattr(_oos_gate_settings, "VALIDATION_HARNESS_OOS_GATE_ENABLED", False)
            )
        except Exception:  # noqa: BLE001 - never let a settings read block validation
            oos_gate_enabled = False

        # 4. CPCV across full sample
        cpcv_results = run_cpcv_evaluation(
            self.strategy_fn,
            X,
            y,
            t1=t1,
            n_splits=self.n_cpcv_splits,
            n_test_splits=self.n_test_splits,
            freq=inferred_freq,
            cost_model_fn=self._apply_cost_model if oos_gate_enabled else None,
            return_horizon_days=return_horizon_days,
            sampling_step_days=sampling_step_days,
        )

        # 5. Performance Metrics (over the full sample)
        # Evaluate strategy over full sample
        full_trials = self.strategy_fn(X, y, X, y)
        if full_trials:
            is_sharpes = [sharpe_ratio(t["train_returns"], freq=inferred_freq) for t in full_trials]
            has_valid = any(not np.isnan(s) for s in is_sharpes)
            best_idx = int(np.nanargmax(is_sharpes)) if has_valid else 0
            best_trial = full_trials[best_idx]
            # Net returns over full sample
            turnover = best_trial.get("turnover", 0.05)
            # Kept RAW (pre-cost-model) for describe_signal_sparsity below --
            # _apply_cost_model subtracts a flat per-day cost from every day,
            # which doesn't change std() (a constant shift never changes
            # variance) but WOULD make every true "never traded" 0.0 day read
            # as "nonzero", defeating that diagnostic's own observation count.
            raw_test_returns = best_trial["test_returns"]
            full_returns = self._apply_cost_model(raw_test_returns, turnover=turnover)
            n_trials = len(full_trials)
        else:
            raw_test_returns = None
            full_returns = pd.Series(0.0, index=X.index)
            turnover = 0.0
            n_trials = 1

        # Self-diagnosing "insufficient trading signal" note -- explains a
        # NaN Sharpe/PBO/DSR (and a same-magnitude cost-drag-only MaxDD) that
        # stems from the adapter's underlying strategy essentially never
        # actually trading over this window, rather than a computation bug.
        # See validation/metrics.py::describe_signal_sparsity for the exact
        # (causally-gated) trigger condition. None when the series carries
        # genuine signal, even if that signal is sparse or poor.
        signal_sparsity_note = describe_signal_sparsity(raw_test_returns)

        # Standard Performance calculations
        sharpe = sharpe_ratio(full_returns, freq=inferred_freq)

        # Sortino: true downside deviation over all periods
        # (validation.metrics.sortino_ratio, the one shared formula); NaN on
        # a degenerate (< 1e-12) downside deviation, e.g. an all-zero book.
        sortino = sortino_ratio(full_returns, freq=inferred_freq)
        
        # Max Drawdown — reuse the shared computation (returns NaN, not a
        # fabricated 0.0, on empty input; the Calmar guard below tolerates NaN).
        # For a declared OVERLAPPING horizon the compounded path is the
        # overlapping-cohort series r * step / h (compounding raw 21-day
        # returns every 5 days would book 4.2x gross leverage); path_scale is
        # 1.0 -- full_returns itself -- for every undeclared adapter.
        path_returns = full_returns * path_scale if path_scale != 1.0 else full_returns
        max_dd = compute_max_drawdown(path_returns)
        
        # Calmar
        # Same degenerate-value guard as the Sortino calc above -- a near-zero
        # (but not exactly zero) max_dd is floating-point noise from a
        # constant/near-constant compounded equity curve, not a real drawdown;
        # dividing by it would explode into an absurd ratio.
        #
        # NOTE ON CONVENTION: this is an ARITHMETIC-MEAN-annualized Calmar
        # (mean(returns) * freq / max_dd), matching this function's own
        # Sharpe/Sortino annualization convention above (mean * freq /
        # (std * sqrt(freq))-style scaling) for internal consistency within
        # this file. It is NOT directly comparable to
        # evaluation_engine.py::calculate_equity_curve_metrics's Calmar, which
        # uses compounded CAGR / abs(max_drawdown) -- the textbook definition.
        # Arithmetic-mean annualization and CAGR annualization diverge for any
        # non-trivial return series (arithmetic mean overstates the true
        # compounded growth rate for a volatile series, a Jensen's-inequality-
        # style effect), so a "Calmar" reported here and one reported by
        # evaluation_engine.py for the SAME underlying returns are not
        # cross-comparable numbers, even though both are internally correct.
        calmar = (full_returns.mean() * inferred_freq / max_dd) if max_dd >= 1e-12 else np.nan
        
        # Turnover & Trade metrics
        # No trade days -> hit rate and average trade are unmeasured (NaN),
        # never a 0.0 stand-in (CONSTRAINT #4). Neither feeds the gate.
        # Traded days come from the PRE-cost series: the daily cost makes every
        # flat day negative, so `full_returns != 0` counted them all as losses.
        trade_days = (raw_test_returns if raw_test_returns is not None else full_returns) != 0
        hit_rate = float((full_returns[trade_days] > 0).mean()) if trade_days.any() else float("nan")
        avg_trade_pct = float(full_returns[trade_days].mean()) if trade_days.any() else float("nan")

        # settings.VALIDATION_HARNESS_OOS_GATE_ENABLED (see the settings-read
        # above and settings.py's description for the full honesty writeup):
        # sharpe/max_dd/sortino/calmar/hit_rate/avg_trade_pct/turnover above
        # were computed on strategy_fn(X, y, X, y) -- an in-sample "test" set
        # IDENTICAL to the training set -- while PBO/DSR were already
        # genuinely out-of-sample via CPCV. When enabled, replace these seven
        # gate/report numbers with the mean of each metric computed
        # independently on every CPCV path's own genuinely held-out
        # (purged+embargoed), now-also-cost-adjusted OOS returns for the
        # DSR-selected strategy (see run_cpcv_evaluation's docstring).
        # equity_curve/benchmark_curve/macro_benchmark_curve deliberately stay
        # on full_returns either way -- a single non-overlapping OOS equity
        # curve needs the AFML CPCV backtest-path-recombination algorithm,
        # which is not implemented here (a real follow-up, not silently faked).
        if oos_gate_enabled:
            sharpe = cpcv_results["mean_oos_sharpe"]
            max_dd = cpcv_results["mean_oos_max_dd"]
            sortino = cpcv_results["mean_oos_sortino"]
            # Match the non-OOS-gate Calmar's UNCONDITIONAL-mean convention
            # (full_returns.mean() above, averaged over every day) -- using
            # mean_oos_avg_trade_pct here would mix a trade-CONDITIONAL mean
            # (averaged only over days a trade actually occurred) into a
            # full-period (*252) annualization, silently overstating Calmar
            # for any strategy that doesn't trade every day.
            # mean_oos_return is validation/metrics.py::run_cpcv_evaluation's
            # unconditional per-path-mean-return aggregate, purpose-built to
            # mirror full_returns.mean() for exactly this calculation.
            #
            # Same arithmetic-mean-annualized Calmar convention as the
            # full-sample calculation above (see that comment) -- still NOT
            # directly comparable to evaluation_engine.py's CAGR-based Calmar
            # for the same underlying returns.
            calmar = (
                (cpcv_results["mean_oos_return"] * inferred_freq / max_dd)
                if (not np.isnan(max_dd) and max_dd >= 1e-12) else np.nan
            )
            hit_rate = cpcv_results["mean_oos_hit_rate"]
            avg_trade_pct = cpcv_results["mean_oos_avg_trade_pct"]
            turnover = cpcv_results["mean_oos_turnover"]

        # Downsampled base-100 OOS equity curve for the Pilots PWA (same
        # net-of-cost series that fed sharpe/max_dd above — no extra backtest).
        # Same overlapping-cohort path as max_dd (== full_returns unless an
        # overlapping horizon is declared).
        equity_curve = _build_equity_curve(path_returns)

        # Honest benchmark: buy-&-hold of the SAME underlying the strategy trades.
        # `y` IS that underlying's per-period return series (SPY for single-name
        # adapters; the equal-weighted universe return for cross-sectional ones),
        # so its base-100 cumprod is a genuine passive benchmark — never a
        # fabricated line (CONSTRAINT #4). Reindexing to full_returns.index aligns
        # the benchmark to exactly the same OOS dates/downsampling as equity_curve
        # so the two overlay on one x-axis. When `y` is unavailable/empty,
        # _build_equity_curve returns [] (→ surfaces as benchmark: None downstream).
        #
        # `y` may be a MultiIndex Series (Date, Ticker) for a native-MultiIndex-CPCV
        # adapter (see scripts.refresh_validations._build_sector_quality_rank_adapter)
        # — reindexing a MultiIndex Series onto full_returns' flat DatetimeIndex
        # raises ValueError (verified: "cannot include dtype 'M' in a buffer"),
        # not a silent all-NaN result, so this is wrapped rather than left to the
        # bare `if y is not None` guard above. Degrades to no benchmark overlay
        # (never fabricated — CONSTRAINT #4), never crashes (CONSTRAINT #6).
        try:
            benchmark_returns = y.reindex(full_returns.index) if y is not None else None
        except Exception as exc:  # noqa: BLE001 - defensive, see comment above
            logger.debug("benchmark_returns reindex failed (%s); no benchmark overlay", exc)
            benchmark_returns = None
        benchmark_curve = _build_equity_curve(benchmark_returns)

        # Honest LABELED macro benchmark: buy-&-hold of SPY (the broad market),
        # a SEPARATE overlay from benchmark_curve above (which is the strategy's
        # OWN underlying). Computed over exactly the same OOS index as
        # equity_curve so it overlays on one x-axis. This is NOT a read-time
        # fallback for a missing strategy benchmark — it is an independent market
        # reference. When SPY data is unavailable, OR the strategy's underlying
        # ALREADY IS SPY (making a separate SPY overlay redundant with
        # benchmark_curve), _build_macro_benchmark_curve returns [] (→ surfaces as
        # macro_benchmark: None downstream). NEVER synthesized (CONSTRAINT #4).
        macro_benchmark_curve = _build_macro_benchmark_curve(
            full_returns.index, y, start_date, end_date
        )

        # 5b. Tail-scenario stress testing for options-selling strategies.
        # Replays the strategy across each dated shock window (Lehman, Volmageddon,
        # COVID, yen-unwind). Required for options-selling deployability; the gate
        # fails closed if is_options_selling but no stress_returns_fn was supplied.
        stress_test_results: Optional[Dict[str, StressResult]] = None
        if self.is_options_selling:
            if self.stress_returns_fn is not None:
                logger.info("Options-selling strategy: running tail-scenario stress tests...")
                stress_test_results = run_stress_tests(self.stress_returns_fn)
            else:
                logger.warning(
                    "Options-selling strategy '%s' has no stress_returns_fn; "
                    "stress gate will FAIL CLOSED (not deployable).", strategy_name
                )

        report = ValidationReport(
            name=strategy_name,
            start_date=start_date,
            end_date=end_date,
            sharpe=sharpe,
            sortino=sortino,
            calmar=calmar,
            max_dd=max_dd,
            turnover=turnover,
            hit_rate=hit_rate,
            avg_trade_pct=avg_trade_pct,
            dsr=cpcv_results["dsr"],
            pbo=cpcv_results["pbo"],
            bias_report=bias_report,
            walk_forward_60_40=wf_sharpes.get(0.60, 0.0),
            walk_forward_70_30=wf_sharpes.get(0.70, 0.0),
            walk_forward_80_20=wf_sharpes.get(0.80, 0.0),
            distribution=cpcv_results["distribution"],
            paths=cpcv_results["paths"],
            n_trials=n_trials,
            mean_oos_sharpe=cpcv_results["mean_oos_sharpe"],
            is_options_selling=self.is_options_selling,
            stress_test_results=stress_test_results,
            equity_curve=equity_curve,
            benchmark_curve=benchmark_curve,
            macro_benchmark_curve=macro_benchmark_curve,
            universe_coverage=universe_coverage,
            signal_sparsity_note=signal_sparsity_note,
            dsr_inputs=cpcv_results.get("dsr_inputs"),
            oos_paths_total=cpcv_results.get("oos_paths_total"),
            oos_paths_valid=cpcv_results.get("oos_paths_valid"),
            cost_tier=self.cost_tier,
            # None: the strategy declared no turnover (it charges its own costs).
            cost_bps_per_side=self._cost_rate() * 10000.0 if turnover else None,
        )

        # Print the stress summary at the TOP of every options-selling report so
        # the tail risk is the first thing surfaced (task 3.3 requirement).
        if self.is_options_selling:
            print(format_stress_summary(report.stress_test_results))

        # 6/6b. Write the JSON summary, then compute the family-wise
        # multiple-testing correction across every summary on disk, then
        # re-write. Serialized via _FAMILY_REPORT_LOCK: a concurrent
        # scripts/refresh_validations.py --workers>1 run may have another
        # strategy's run() executing this same sequence against the same
        # reports_dir at once, and without a lock the glob-read below could
        # observe a sibling summary mid-write (see _write_json_summary's own
        # atomic-replace, which prevents a torn read) or simply an
        # inconsistent, run-order-dependent subset of strategies.
        with _FAMILY_REPORT_LOCK:
            # 6. Write machine-readable JSON summary for preflight_check and
            # dashboard FIRST — the family-wise multiple-testing sweep below
            # scans reports/ for every *_validation_summary.json on disk, so
            # this strategy's own summary must already be present for it to
            # participate.
            self._write_json_summary(report)

            # 6b. Opportunistic family-wise multiple-testing correction (Benjamini-
            # Hochberg + family-corrected DSR) across every strategy validation
            # summary currently on disk — see validation/multiple_testing.py and
            # compute_family_multiple_testing_report()'s docstring for rationale.
            # Dead-letter resilient: any failure here must never abort an
            # otherwise-successful validation run.
            try:
                report.family_multiple_testing = compute_family_multiple_testing_report(
                    reports_dir=self.reports_dir
                )
                # Re-write the JSON summary now that family_multiple_testing is
                # populated, so downstream consumers (preflight, dashboard) see it
                # without needing a second harness run.
                self._write_json_summary(report)
            except Exception as exc:
                logger.warning(
                    "StrategyValidationHarness.run(%s): family multiple-testing "
                    "correction failed (non-fatal): %s", strategy_name, exc,
                )

        # 6c. Append this run's snapshot to the per-strategy history file
        # (reports/history/<strategy>_validation_history.jsonl) so PBO/DSR/
        # Sharpe/MaxDD can be plotted as a time series across runs — unlike
        # the *_validation_summary.json above, this file is append-only
        # (capped), not overwritten. One call per run() regardless of
        # whether the family multiple-testing sweep above succeeded, so the
        # history reflects the report's final state either way.
        self._append_validation_history(report)

        # 6d. Best-effort durable copy of this run in the validation_runs DB
        # table — a second, durable home alongside reports/history/*.jsonl,
        # which is worktree-local (invisible across the many git worktrees
        # this repo runs) — see validation/validation_history_store.py's
        # module docstring. Independent of 6c: a DB hiccup must never abort
        # an otherwise-successful validation run, and vice versa.
        self._record_validation_run_to_db(report)

        # 7. Render HTML report (after family_multiple_testing is populated so
        # the template can surface it if desired).
        self._render_html_report(report)

        # 8. Render the dedicated CPCV/overfitting-audit report — the per-path
        # Sharpe table and OOS Sharpe distribution histogram that
        # validation_report_template.html.j2 does not surface even though it
        # already receives report.paths/.distribution/.n_trials.
        self._render_cpcv_report(report)

        return report

    def _write_json_summary(self, report: "ValidationReport") -> None:
        """Write a compact JSON summary to reports/<strategy_id>_validation_summary.json.

        This is the CURRENT-snapshot file, overwritten on every run — see
        ``_append_validation_history`` for the accumulated multi-run trend.
        """
        import json
        from pathlib import Path
        try:
            reports_dir = Path(self.reports_dir)
            reports_dir.mkdir(parents=True, exist_ok=True)
            safe_name = report.name.replace(" ", "_").replace("/", "_")
            dest = reports_dir / f"{safe_name}_validation_summary.json"
            # Write to a sibling temp file then atomically replace, so a
            # concurrent compute_family_multiple_testing_report() glob-read
            # (possibly from another thread validating a different strategy
            # against the same reports_dir) can never observe a torn/partial
            # file mid-write.
            tmp_dest = dest.with_suffix(dest.suffix + f".tmp-{os.getpid()}-{threading.get_ident()}")
            tmp_dest.write_text(
                json.dumps(report.to_summary_dict(), indent=2), encoding="utf-8"
            )
            os.replace(tmp_dest, dest)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to write validation JSON summary: %s", exc
            )

    def _append_validation_history(self, report: "ValidationReport") -> None:
        """Append this run's summary as one row to
        reports/history/<strategy_id>_validation_history.jsonl.

        Unlike ``_write_json_summary``'s per-strategy snapshot (overwritten
        every run), this file accumulates one JSON line per historical run
        so PBO/DSR/Sharpe/MaxDD can be read back as a time series across
        runs (see ``read_validation_history``). Capped to the most recent
        ``MAX_VALIDATION_HISTORY_ROWS`` entries per strategy to bound on-disk
        growth. Dead-letter resilient (CONSTRAINT #6): a failure here must
        never abort an otherwise-successful validation run.
        """
        import json
        from pathlib import Path
        try:
            history_dir = Path(self.reports_dir) / "history"
            history_dir.mkdir(parents=True, exist_ok=True)
            safe_name = report.name.replace(" ", "_").replace("/", "_")
            dest = history_dir / f"{safe_name}_validation_history.jsonl"

            rows: List[Dict[str, Any]] = []
            if dest.exists():
                for line in dest.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        continue  # skip a corrupt line rather than aborting

            rows.append(report.to_summary_dict())
            rows = rows[-MAX_VALIDATION_HISTORY_ROWS:]

            dest.write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
            )
        except Exception as exc:
            logger.warning(
                "Failed to append validation history row for %s: %s", report.name, exc
            )

    def _record_validation_run_to_db(self, report: "ValidationReport") -> None:
        """Best-effort durable copy of this run's summary in the
        ``validation_runs`` DB table (see ``validation/validation_history_store.py``).

        A second, durable home alongside ``reports/history/*.jsonl`` — that
        file is worktree-local (this repo runs many simultaneous git
        worktrees, and an untracked file written in one is invisible from
        every other one), while the DB lives at the shared
        ``settings.LOCAL_DATA_ROOT``. Dead-letter resilient (CONSTRAINT #6):
        a DB hiccup must never abort an otherwise-successful validation run,
        matching ``_append_validation_history``'s own contract.
        """
        # getattr: some tests build the harness via __new__ without __init__.
        if not getattr(self, "record_to_history_db", True):
            return
        try:
            from validation.validation_history_store import ValidationHistoryStore

            ValidationHistoryStore().record_run(report.to_summary_dict())
        except Exception as exc:
            logger.warning(
                "Failed to record validation run to DB for %s: %s", report.name, exc
            )

    def _cost_rate(self) -> float:
        """Cost of trading 1.0 of turnover, as a fraction.

        ``turnover`` is ``sum(|Δweight|)``, so buying and later selling a full
        position is 2.0 of turnover and each unit pays ONE side: the average of
        a buy and a sell from the supplied cost model at ``cost_tier``. Until
        2026-12-28 this was a hard-coded 11 bps, about a large-cap round trip
        charged on every side.
        """
        # getattr: some tests (and _harness_cost_rate) build the harness via __new__.
        model = getattr(self, "cost_model", None) or TieredCostModel()
        tier = getattr(self, "cost_tier", DEFAULT_COST_TIER)
        if tier not in model.spread_bps_by_liquidity:
            raise ValueError(f"unknown cost tier {tier!r}")
        # $100 share price only scales the per-share FINRA TAF (~0.02 bps here).
        sides = [
            model.calculate_cost(side, 100.0, 100.0, unknown_cap_tier=tier)["total_bps"]
            for side in ("BUY", "SELL")
        ]
        return float(np.mean(sides)) / 10000.0

    def _apply_cost_model(self, returns: pd.Series, turnover: float = 0.05) -> pd.Series:
        """Applies execution costs based on turnover to the return series.

        ``turnover`` is a PER-TRADING-DAY rate (``STRATEGY_REGISTRY``'s
        average daily ``sum(|Δweight|)``), so each observation is charged for
        the trading days it covers: one day by default (every undeclared
        adapter -- unchanged), or ``return_horizon_days`` when the adapter
        declared that each observation is an h-day return (``lgbm_ranker``:
        21). Charging one day's cost against a 21-day return understated its
        cost 21x.
        """
        daily_cost = turnover * self._cost_rate()
        # getattr: some tests build the harness via __new__ without __init__.
        days_per_obs = getattr(self, "return_horizon_days", None)
        if days_per_obs is not None:
            daily_cost = daily_cost * float(days_per_obs)
        net_returns = returns - daily_cost
        return net_returns

    def _render_html_report(self, report: ValidationReport) -> None:
        """Renders validation report via Jinja2.

        The Jinja2 template itself is a checked-in source asset that always
        lives in the real repo ``reports/`` directory regardless of
        ``self.reports_dir`` — only the rendered OUTPUT HTML is written to
        the (possibly isolated) ``self.reports_dir``.
        """
        template_dir = "reports"
        template_file = "validation_report_template.html.j2"

        # Load environment. autoescape=True (no template here uses `|safe`)
        # HTML-escapes every interpolated value -- e.g. report.name (a
        # STRATEGY_REGISTRY id) and stress-scenario error strings -- so a
        # stray `<`/`&` in either can't break the rendered markup.
        loader = jinja2.FileSystemLoader(searchpath=template_dir)
        env = jinja2.Environment(loader=loader, autoescape=True)
        template = env.get_template(template_file)
        
        # Render HTML
        html_out = template.render(
            name=report.name,
            start_date=report.start_date,
            end_date=report.end_date,
            deployable=report.deployable,
            dsr=report.dsr,
            pbo=report.pbo,
            sharpe=report.sharpe,
            max_dd=report.max_dd,
            sortino=report.sortino,
            calmar=report.calmar,
            hit_rate=report.hit_rate,
            turnover=report.turnover,
            avg_trade_pct=report.avg_trade_pct,
            walk_forward_60_40=report.walk_forward_60_40,
            walk_forward_70_30=report.walk_forward_70_30,
            walk_forward_80_20=report.walk_forward_80_20,
            bias_report=report.bias_report,
            paths=report.paths,
            distribution=report.distribution.tolist(),
            n_trials=report.n_trials,
            pbo_basis=pbo_basis(report.n_trials, report.pbo),
            is_options_selling=report.is_options_selling,
            stress_gate_passed=report.stress_gate_passed,
            stress_summary=format_stress_summary(report.stress_test_results) if report.is_options_selling else "",
            signal_sparsity_note=report.signal_sparsity_note,
            stress_results=[
                {
                    "scenario": r.scenario,
                    "start": r.start,
                    "end": r.end,
                    "max_drawdown": r.max_drawdown,
                    "final_return": r.final_return,
                    "survived": r.survived,
                    "passed": r.passed,
                    "expected_max_dd": r.expected_max_dd_for_short_vol,
                    "error": r.error,
                }
                for r in (report.stress_test_results or {}).values()
            ],
            family_multiple_testing=report.family_multiple_testing,
            universe_coverage=report.universe_coverage,
            universe_coverage_ok=report.universe_coverage_ok,
            min_universe_coverage_pct=MIN_UNIVERSE_COVERAGE_PCT,
        )

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_filename = f"{self.reports_dir}/validation_{report.name.lower()}_{timestamp}.html"

        os.makedirs(self.reports_dir, exist_ok=True)
        with open(report_filename, "w") as f:
            f.write(html_out)
        logger.info(f"Validation HTML report successfully written to {report_filename}")

    def _render_cpcv_report(self, report: ValidationReport) -> None:
        """Renders the dedicated Combinatorial Purged CV / overfitting-audit
        report (reports/cpcv_report.html.j2) — the per-path OOS Sharpe table
        and Sharpe-distribution histogram that validation_report_template.html.j2
        does not surface.

        Same checked-in-template / possibly-isolated-output-dir split as
        _render_html_report.
        """
        template_dir = "reports"
        template_file = "cpcv_report.html.j2"

        # autoescape=True -- same rationale as _render_html_report above.
        loader = jinja2.FileSystemLoader(searchpath=template_dir)
        env = jinja2.Environment(loader=loader, autoescape=True)
        template = env.get_template(template_file)

        # Annualize the per-path mean return with the frequency the CPCV run
        # actually used (observations per year: the sampling interval, or
        # 252/h for a declared return horizon -- persisted in dsr_inputs),
        # not a hard-coded 252, which overstated it for any adapter sampled
        # less than daily. None (unknown) -> the template shows N/A.
        ann_freq = None
        if isinstance(getattr(report, "dsr_inputs", None), dict):
            ann_freq = _json_float(report.dsr_inputs.get("freq"))

        html_out = template.render(
            dsr=report.dsr,
            pbo=report.pbo,
            mean_oos_sharpe=report.mean_oos_sharpe,
            n_trials=report.n_trials,
            pbo_basis=pbo_basis(report.n_trials, report.pbo),
            paths=report.paths,
            distribution=report.distribution.tolist(),
            ann_freq=ann_freq,
        )

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_filename = f"{self.reports_dir}/cpcv_{report.name.lower()}_{timestamp}.html"

        os.makedirs(self.reports_dir, exist_ok=True)
        with open(report_filename, "w") as f:
            f.write(html_out)
        logger.info(f"CPCV overfitting-audit HTML report successfully written to {report_filename}")


def main() -> None:
    """CLI endpoint for strategy validation harness.

    ``--strategy NAME`` runs a placeholder Buy-and-Hold-SPY strategy (this CLI
    has no access to ``scripts.refresh_validations.STRATEGY_REGISTRY``'s real
    per-strategy adapters -- use ``python -m scripts.refresh_validations
    --strategy NAME`` for those).

    The options-strategy path (``run_options_validation``, the options-only
    ``--strategies`` bulk mode and ``--ticker``) was removed with the options
    desk (2026-09, step 4a).
    """
    parser = argparse.ArgumentParser(description="InvestYo Strategy Validation Harness")
    parser.add_argument("--strategy", type=str, required=True, help="Name of the strategy to validate")
    parser.add_argument("--start", type=str, default="2020-01-01", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end", type=str, default="2023-12-31", help="End date (YYYY-MM-DD)")
    args = parser.parse_args()

    # Define a default mock strategy (Buy-and-Hold SPY) for CLI invocation
    def default_spy_bh_strategy(X_train, y_train, X_test, y_test):
        return [
            {
                "params": "SPY_Buy_and_Hold",
                "train_returns": y_train,
                "test_returns": y_test
            }
        ]

    cost_model = TieredCostModel()
    from universe_engine import get_sp500_constituents

    harness = StrategyValidationHarness(
        strategy_fn=default_spy_bh_strategy,
        universe_fn=get_sp500_constituents,
        cost_model=cost_model
    )

    report = harness.run(
        start_date=args.start,
        end_date=args.end,
        strategy_name=args.strategy
    )

    print("\n" + "=" * 60)
    print(f" STRATEGY VALIDATION COMPLETE: {args.strategy}")
    print("=" * 60)
    print(f" Deployability Status:  {'PASS (DEPLOYABLE)' if report.deployable else 'FAIL (REJECTED)'}")
    print(f" Net Sharpe Ratio:      {report.sharpe:.4f}")
    print(f" Max Drawdown:          {report.max_dd*100:.2f}%")
    print(f" Deflated Sharpe (DSR): {report.dsr*100:.2f}%")
    print(f" Overfitting Prob (PBO):{report.pbo*100:.2f}%")
    print("=" * 60 + "\n")

if __name__ == "__main__":
    main()

