"""Concrete PipelineStep implementations for the production async orchestrator: data fetch, run_pipeline, options/GARCH analysis, indicator processing, multi-horizon forecasting, strategy + advisory overlay, gated broker execution, and state-snapshot / report rendering. Each step reads and writes the shared RunContext."""

import asyncio
import logging
import math
import os
import contextvars
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import numpy as np
import pandas as pd
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from pipeline.base import PipelineStep
from pipeline.context import RunContext
from pipeline.synthetic_gate import (
    REASON_ALL_BARS_STALE,
    REASON_EMPTY_PRICE_FETCH,
    REASON_MOCK_ENGINE,
    is_cycle_synthetic,
    mark_cycle_synthetic,
    synthetic_reason,
)
from pipeline.cycle_abandon import abandon_reason, is_cycle_abandoned, should_persist
from shared.advice_label import advice_headline
from numeric_utils import finite_or_nan as _finite_or_nan_price
from settings import settings
class TelemetryProxy:
    def __getattr__(self, name):
        import main_orchestrator
        return getattr(main_orchestrator.telemetry, name)

telemetry = TelemetryProxy()

logger = logging.getLogger("ProductionPipeline")

# Fraction of a stage's INPUT symbols that must be dropped before we log a
# WARNING calling it out. 0.5 is deliberately loose (a routine handful of
# dead-lettered symbols must never spam the log) -- this exists purely so a
# repeat of the "430-symbol universe, 26 forecasted" operator report is
# visible in the logs at the moment it happens, not only reconstructable
# after the fact from state_snapshot.json (see
# docs/known_issues/universe_count_reporting_mismatch.md).
_UNIVERSE_FUNNEL_DROP_WARN_FRACTION = 0.5

# Edge Ratio for a symbol StrategyEvalStep could not measure (fewer than
# EDGE_RATIO_SCORING_MIN_TRADES past closed trades, or no bars): NaN, never a
# fabricated 0.0 (CONSTRAINT #4). Every decision input that reads it treats
# NaN as "not measured" (see StrategyEvalStep.run).
MISSING_EDGE_RATIO = float('nan')

# Scoring inputs StrategyEvalStep keeps as NaN (no fabricated 0.0) because
# every consumer treats NaN exactly as the old 0.0 fill: GARCH vol, Sortino,
# max drawdown, the 30-day forecast, ATR, the chandelier stops and ROC_12M in
# the vectorized frame, plus the per-row chandelier / ROC_12M arguments.
# Proof per consumer is in _build_scoring_inputs; the decision-identity test is
# tests/test_production_steps_input_coverage.py (it re-runs the step with
# this set to 0.0 and asserts identical decision columns). RSI keeps its
# 50.0 fill for scoring (50 is "no signal" for rsi_extremes); RSI_2 stays NaN
# (rsi2 scores both 0). "Identical" holds with no MetaLabeler registered: one trained on a
# missing input leaves the meta-label composite unmeasured (2026-12).
MISSING_NEUTRAL_INPUT = float('nan')

# Phase 2 (plan .claude/scoring_parity_and_input_defaults_implementation_plan.md,
# reason A): the inputs whose old 0.0/50.0 fill CHANGED scores and that are now
# kept as NaN on both scoring paths -- the modules score NaN as "not measured"
# (0), the 0.0 fill scored a fabricated bearish reading: Aroon Oscillator 0.0
# -> "choppy -15" (and it switched MACD scoring on), MACD 0.0/0.0 -> "bearish
# crossover -15", RS 0.0 -> "underperforming -10", SMA_200 0.0 -> a fabricated
# uptrend for the RSI(2) long. Aroon Up (trend_strength) is NaN too: with the
# oscillator missing, aroon_trend falls back to it (its documented spec), and
# a 50.0 fill there would score "+10 Bullish". The core-input coverage floor
# in signals/aggregator.py turns a ticker with too few of these measured into
# "HOLD (insufficient data)".
MISSING_SCORING_INPUT = float('nan')

# Per-cycle missing-input telemetry (StrategyEvalStep._compute_input_coverage).
# Key -> candidate dashboard columns, resolved first-present exactly as the
# vectorized scoring frame resolves them.
_SCORING_INPUT_COLUMNS: tuple = (
    ("Price", ("Price",)),
    ("Forecast_30", ("Forecast_30",)),
    ("Aroon Up", ("Aroon Up",)),
    ("Aroon Oscillator", ("Aroon Oscillator",)),
    ("ATR", ("ATR",)),
    ("MACD_Line", ("MACD_Line",)),
    ("MACD_Signal", ("MACD_Signal",)),
    ("RSI", ("RSI",)),
    ("RSI_2", ("RSI_2",)),
    ("Sortino Ratio", ("Sortino Ratio", "Sortino_Ratio")),
    ("Max Drawdown", ("Max Drawdown", "Max_Drawdown")),
    ("Relative Strength", ("Relative_Strength", "RS vs SPY", "Relative Strength")),
    ("GARCH_Vol", ("GARCH_Vol",)),
    ("SMA_200", ("SMA_200",)),
    ("SMA_5", ("SMA_5",)),
    ("ROC_12M", ("ROC_12M",)),
    ("ROC_6M", ("ROC_6M",)),
    ("ROC_5", ("ROC_5",)),
    ("ROC_20", ("ROC_20",)),
)

SCORING_PATH_VECTORIZED = "vectorized"
SCORING_PATH_PER_TICKER_FALLBACK = "per_ticker_fallback"
# ctx.context_extras / dashboard_df.attrs keys for the telemetry above.
_INPUT_COVERAGE_KEY = "input_coverage"
_SCORING_PATH_KEY = "scoring_path"
# Dynamic signal weights (signals/dynamic_weights.py): the weights the cycle's
# score was aggregated with, and the decision block. Same attrs lift as above.
_SIGNAL_WEIGHTS_USED_KEY = "signal_weights_used"
_DYNAMIC_SIGNAL_WEIGHTS_KEY = "dynamic_signal_weights"
#: This cycle's RAW per-module scores (``{"as_of", "scores": {module:
#: {SYMBOL: score}}}``): the same rows the ``signal_module_scores_daily``
#: panel records, exposed on ctx for ModuleSleeveStep (never read back from
#: the DB). Absent when the cycle had no vectorized scores.
_SIGNAL_MODULE_SCORES_KEY = "signal_module_scores"
#: Rule-study observe-only symbols (``UniverseBuild.rule_study_observe_only``)
#: and, after RunPipelineStep, their split-off dashboard rows (read only by
#: RuleShadowStep).
_RULE_STUDY_OBSERVE_ONLY_KEY = "rule_study_observe_only"
_RULE_STUDY_OBSERVE_ROWS_KEY = "rule_study_observe_rows"
#: Set on the observe-only pass's own RunContext (``_run_rule_study_observe_pass``):
#: ForecastingStep then forecasts without persisting (no ledger rows, no
#: model-artifact save), so the pass writes nothing durable of its own.
_RULE_STUDY_OBSERVE_PASS_KEY = "rule_study_observe_pass"
#: ``{"at": datetime, "open": bool}`` -- the market clock BrokerExecutionStep
#: read this cycle, reused by RuleShadowStep so a cycle that straddles the
#: close evaluates the shadow legs on the same session decision as the real
#: orders (a separate later read could say "closed" after a real close).
_BROKER_MARKET_CLOCK_KEY = "broker_market_clock"
#: ``{"cycle_id", "decided_at", "candidates": [...]}`` -- this cycle's
#: main_pipeline BUY-candidate decisions (``main_orchestrator.
#: _publish_entry_candidates``), in memory only, for RuleShadowStep's
#: entry-rule study arms (S3, ``execution/entry_rule_arms.py``).
_ENTRY_CANDIDATES_KEY = "entry_candidates"
#: ``{"session", "bids", "reasons", "not_sent"}`` -- main_pipeline's
#: decision-time extended-hours quotes for its held names (``main_orchestrator.
#: _execute_broker_orders(ext_quotes_out=)``), in memory only, so
#: RuleShadowStep's legs that mirror main_pipeline exit on the same bids.
_MAIN_EXT_QUOTES_KEY = "main_ext_quotes"


def _record_broker_market_clock(ctx: "RunContext") -> Optional[dict]:
    """Read the market clock once, store the reading for the later paper
    steps and return it (BrokerExecutionStep hands it to
    ``_execute_broker_orders``, so the paper orders, the sleeves and the
    shadow legs act on ONE reading). ``{"at", "open", "session"}``: ``open``
    is the regular-hours reading, ``session`` the paper session
    (``shared.market_hours.paper_session``: "regular" / "pre" / "post" /
    None = closed). In "regular"/"pre"/"post" the cycle's one shared
    ``ExtendedQuoteBook`` is created here and stored under
    ``execution.extended_quotes.CTX_BOOK_KEY`` (main_pipeline, every sleeve
    and the shadow ledger price off it), with the cycle-wide quote budget
    ``PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS`` counted from here, so all its
    consumers together never spend more than that on prefetches. None when
    the clock could not be read. Never raises. Synchronous and blocking (the
    clock may call FMP): async callers run it via ``asyncio.to_thread``."""
    try:
        from shared.market_hours import is_us_market_open_now, paper_session

        at = datetime.now(timezone.utc)
        is_open = bool(is_us_market_open_now(at))
        try:
            session = paper_session(at, regular_open=is_open)
        except Exception as exc:  # noqa: BLE001 -- the regular reading decides
            # The extended clock failed: regular hours still trade on the
            # regular reading; pre/post stay closed (fail closed).
            session = "regular" if is_open else None
            telemetry.warning(
                f"Paper session clock unavailable ({exc}); using the regular-hours reading "
                f"({session or 'closed'})."
            )
        clock = {"at": at, "open": is_open, "session": session}
        ctx.context_extras[_BROKER_MARKET_CLOCK_KEY] = clock
        # The regular session gets the shared book too: the paper broker
        # prices a stale-FMP-quote order off its fresh bid/ask
        # (FMPPaperBroker._bid_ask_fallback). Every other book consumer is
        # gated on the extended session, and a regular cycle fetches only the
        # stale-quote symbols (never a prefetch).
        if session in ("pre", "post", "regular"):
            from execution.extended_quotes import CTX_BOOK_KEY, ExtendedQuoteBook

            if ctx.context_extras.get(CTX_BOOK_KEY) is None:
                ctx.context_extras[CTX_BOOK_KEY] = ExtendedQuoteBook(
                    cycle_budget_seconds=float(
                        getattr(settings, "PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS", 240.0) or 240.0
                    ),
                )
        return clock
    except Exception as exc:  # noqa: BLE001 -- each consumer reads the clock itself
        telemetry.warning(f"Could not record the broker market clock ({exc}).")
        return None


def _cycle_clock(ctx: "RunContext") -> Optional[dict]:
    """The broker step's clock reading, or None when it was not taken."""
    clock = ctx.context_extras.get(_BROKER_MARKET_CLOCK_KEY)
    if isinstance(clock, dict) and isinstance(clock.get("at"), datetime):
        return clock
    return None


def _cycle_quote_book(ctx: "RunContext") -> Any:
    """The cycle's shared extended-hours quote book (None outside pre/post)."""
    from execution.extended_quotes import CTX_BOOK_KEY

    return ctx.context_extras.get(CTX_BOOK_KEY)


def _clock_kwargs(ctx: "RunContext", fn: Any) -> dict:
    """``quote_book`` for a sleeve runner that names it: the cycle's shared
    book, so every paper step prices off the same quotes.

    Deliberately NOT the broker step's ``now`` / ``market_open``: the forward-
    test and module sleeves run after main_pipeline's (possibly long, paced)
    order loop, and an earlier "15:59 regular" reading would let them send
    regular-hours orders after the close. They read a FRESH clock themselves
    (``extended_quotes.resolve_paper_session``); in pre/post the broker also
    re-checks the wall-clock session before every fill. A fresh pre/post
    reading with no shared book makes the runner its own."""
    out: dict = {}
    book = _cycle_quote_book(ctx)
    if book is not None and _accepts_kwarg(fn, "quote_book"):
        out["quote_book"] = book
    return out


def _log_ext_book_stats(ctx: "RunContext", step: str) -> None:
    """Log the shared book's running ``stats()`` (fetches, age-out
    refetches, symbols, reasons) after a paper step used it, and keep the
    latest under ``context_extras["ext_quote_stats"]``. Never raises."""
    try:
        book = _cycle_quote_book(ctx)
        if book is None:
            return
        st = book.stats()
        ctx.context_extras["ext_quote_stats"] = {"after": step, **st}
        telemetry.info(f"Extended-hours quote book after {step}: {st}")
    except Exception:  # noqa: BLE001 -- logging only
        pass


def _observe_set(ctx: "RunContext") -> set:
    """This cycle's rule-study observe-only symbols, upper-cased."""
    return {str(s).strip().upper() for s in (ctx.context_extras.get(_RULE_STUDY_OBSERVE_ONLY_KEY) or ())}


def _without_rule_study_observe(ctx: "RunContext", observe: set) -> tuple:
    """``(tickers, tech_raw, fund_raw)`` for the tradeable inner pipeline: the
    cycle's inputs with every observe-only symbol removed, i.e. exactly what a
    universe without them would have handed ``run_pipeline`` (the benchmark
    bars stay in ``tech_raw``: they are fetched for every universe)."""
    from main_orchestrator import BENCHMARK_SYMBOLS

    bench = {str(b).strip().upper() for b in (BENCHMARK_SYMBOLS or ())}

    def _keep(key: Any, keep_benchmarks: bool) -> bool:
        k = str(key).strip().upper()
        return k not in observe or (keep_benchmarks and k in bench)

    tickers = [s for s in (ctx.symbols or []) if str(s).strip().upper() not in observe]
    tech_raw = ctx.tech_raw
    if isinstance(tech_raw, dict):
        tech_raw = {k: v for k, v in tech_raw.items() if _keep(k, True)}
    fund_raw = ctx.fund_raw
    if isinstance(fund_raw, dict):
        fund_raw = {k: v for k, v in fund_raw.items() if _keep(k, False)}
    return tickers, tech_raw, fund_raw


def _run_rule_study_observe_pass(ctx: "RunContext", observe: set, shared_context: Any) -> Optional[pd.DataFrame]:
    """Score the rule-study observe-only symbols in a separate, compute-only
    pass and return their dashboard rows (RuleShadowStep's exit rows), or None.

    The tradeable inner pipeline never sees these symbols
    (``_without_rule_study_observe``), so they cannot shift a tradeable name's
    cross-sectional ranks, Action Signal or Kelly Target, nor reach a durable
    per-symbol writer there (forecast ledger, PIT capture, signal-score panel,
    cap-audit and symbol-rating rows, dead_letter.json). Here they get their
    own TrendVolatility -> Processing -> Forecasting pass (forecasts not
    persisted: ``_RULE_STUDY_OBSERVE_PASS_KEY``) on the tradeable run's
    ``macro_dto``, then StrategyEngine's per-ticker scoring against the
    TRADEABLE cycle's pre-computed ``shared_context``: a cross-sectional module
    finds no precomputed entry for them and uses its own missing-data
    behavior (never a rank computed among the observe names alone). The one
    write that remains is ProcessingEngine's raw-fundamentals archive
    (real vendor data, kept on synthetic cycles too). Skipped (None) when the
    cycle may not persist (RuleShadowStep writes nothing then) or is abandoned
    mid-pass. Never raises: on failure the legs get no row and count a
    missing session, never a guessed exit.
    """
    if not observe or not should_persist(ctx):
        return None
    try:
        from main_orchestrator import BENCHMARK_SYMBOLS
        from pipeline.cycle_abandon import cycle_abandon_event, propagate_abandon_event

        bench = {str(b).strip().upper() for b in (BENCHMARK_SYMBOLS or ())}
        symbols = [s for s in (ctx.symbols or []) if str(s).strip().upper() in observe]
        if not symbols:
            return None
        tech_raw = ctx.tech_raw if isinstance(ctx.tech_raw, dict) else {}
        fund_raw = ctx.fund_raw if isinstance(ctx.fund_raw, dict) else {}
        obs = RunContext(
            force_account=False,
            started_at=datetime.now(),
            watchlist_file="watchlist.txt",
            fetch_account_snapshot_fn=lambda *a, **kw: None,
            build_macro_dto_fn=lambda: None,
            get_provider_fn=lambda: None,
            fetch_bars_fn=lambda *a: {},
            build_context_extras_fn=lambda *a: {},
            advisory_evaluate_fn=lambda *a, **kw: None,
        )
        obs.symbols = symbols
        obs.tech_raw = {k: v for k, v in tech_raw.items()
                        if str(k).strip().upper() in observe or str(k).strip().upper() in bench}
        obs.fund_raw = {k: v for k, v in fund_raw.items() if str(k).strip().upper() in observe}
        obs.market = ctx.market
        obs.engine_context = ctx.engine_context
        obs.macro_dto = ctx.macro_dto
        obs.context_extras["robinhood_positions"] = ctx.context_extras.get("robinhood_positions")
        obs.context_extras[_RULE_STUDY_OBSERVE_PASS_KEY] = True
        propagate_abandon_event(obs, cycle_abandon_event(ctx))

        for step in (TrendVolatilityStep(), ProcessingStep(), ForecastingStep()):
            if is_cycle_abandoned(obs):
                return None
            step.run(obs)
        df = obs.dashboard_df
        if df is None or df.empty or "Symbol" not in df.columns or is_cycle_abandoned(obs):
            return None
        scored = _score_rule_study_observe_rows(obs, shared_context)
        telemetry.info(
            "Rule-study observe-only pass: %d row(s), %d scored against the tradeable "
            "cross-section (compute only, nothing persisted): %s",
            len(df), scored, ", ".join(sorted(observe)),
        )
        return obs.dashboard_df
    except Exception as exc:  # noqa: BLE001 -- the legs count a missing session instead
        telemetry.error(f"Rule-study observe-only pass failed ({exc}); their legs get no row this cycle.")
        return None


def _score_rule_study_observe_rows(obs: "RunContext", shared_context: Any) -> int:
    """StrategyEngine's per-ticker scoring of the observe-only pass's rows,
    written onto ``obs.dashboard_df``; returns how many rows were scored.

    The same inputs as StrategyEvalStep (``_build_scoring_inputs``, the scored
    Edge Ratio, ``_scoring_context_extras`` of the tradeable cycle's
    ``shared_context``), through ``evaluate_security``'s per-ticker
    aggregation, inside one ``sizing_cycle_cache``. A row without a usable
    price, or whose evaluation raises, stays unscored: Action Signal ""
    (neither a buy nor an exit signal), Kelly Target / Score NaN, never a
    guessed value. Writes nothing durable."""
    from sizing.kelly import sizing_cycle_cache

    with sizing_cycle_cache():
        from dto_models import MarketBarDTO
        from pipeline.advisory_inputs import build_scoring_edge_ratio_map
        from strategy_engine import StrategyEngine

        df = obs.dashboard_df
        engines = obs.engine_context
        se = (engines.strategy_engine
              if engines is not None and getattr(engines, "strategy_engine", None) is not None
              else StrategyEngine())
        tech_raw = obs.tech_raw or {}
        try:
            edge_store = se.transactions_store
        except Exception as exc:  # noqa: BLE001 -- unmeasured Edge Ratio
            logger.debug("Observe-only scoring: no transactions store (%s)", exc)
            edge_store = None
        edge_map = build_scoring_edge_ratio_map(
            {t: tech_raw[t] for t in obs.symbols if t in tech_raw}, edge_store,
        )
        df['Edge Ratio'] = df['Symbol'].map(edge_map).astype(float) if edge_map else MISSING_EDGE_RATIO
        vec_df, fundamentals = _build_scoring_inputs(
            df, obs.context_extras.get("fund_dtos", {}), obs.context_extras.get("trend_vol_indicators", {}),
        )
        extras = _scoring_context_extras(shared_context) if shared_context is not None else {}
        rh_positions = obs.context_extras.get("robinhood_positions") or {}
        results: Dict[str, Dict[str, Any]] = {}
        for ticker in df['Symbol'].tolist():
            if is_cycle_abandoned(obs):
                break
            if ticker in results or ticker not in vec_df.index:
                continue
            inputs_row = vec_df.loc[ticker]
            if isinstance(inputs_row, pd.DataFrame):  # duplicate Symbol: first row
                inputs_row = inputs_row.iloc[0]
            price = inputs_row['current_price']
            if not (isinstance(price, (int, float, np.floating)) and math.isfinite(price) and price > 0):
                continue
            try:
                history_df = tech_raw.get(ticker)
                volume = 0
                if history_df is not None and not history_df.empty and 'Volume' in history_df.columns:
                    _v = pd.to_numeric(pd.Series([history_df['Volume'].iloc[-1]]), errors='coerce').iloc[0]
                    volume = int(_v) if pd.notna(_v) else 0
                results[ticker] = se.evaluate_security(
                    bar=MarketBarDTO(datetime.now(), ticker, price, price, price, price, volume),
                    fundamentals=fundamentals.get(ticker) or _unavailable_fundamentals(str(ticker)),
                    macro=obs.macro_dto,
                    **_evaluate_security_kwargs(inputs_row),
                    robinhood_position=rh_positions.get(ticker),
                    precomputed_signal_tuple=None,
                    context_extras=extras,
                )
            except Exception as exc:  # noqa: BLE001 -- that row stays unscored
                telemetry.warning(f"Observe-only scoring failed for {ticker}: {exc}")
        for col in ('Action Signal', 'Action_Signal_Pre_Macro', 'Advice'):
            df[col] = df['Symbol'].map(lambda x, c=col: (results.get(x) or {}).get(c) or "")

        def _num(x: Any, col: str) -> float:
            try:
                v = float((results.get(x) or {}).get(col))
            except (TypeError, ValueError):
                return float('nan')
            return v if math.isfinite(v) else float('nan')

        for col in ('Kelly Target', 'Score'):
            df[col] = df['Symbol'].map(lambda x, c=col: _num(x, c)).astype(float)
        return len(results)


def _split_rule_study_observe_rows(ctx: "RunContext") -> None:
    """Keep the observe-only rule-study symbols out of this cycle's tradeable
    outputs: any dashboard row of theirs goes to ``context_extras[
    _RULE_STUDY_OBSERVE_ROWS_KEY]`` (RuleShadowStep's exit rows; rows the
    observe-only pass already stored there win), and they are dropped from
    ``ctx.dashboard_df``, ``ctx.symbols`` and the per-module scores, so
    AdvisoryOverlayStep, the Robinhood queue, main_pipeline's paper orders, the
    sleeves and the snapshot never see them. A symbol is observe-only only
    when no other universe source (held, watchlist, discovery, retention,
    main_pipeline paper holding) added it. ``RunPipelineStep`` no longer hands
    them to the tradeable ``run_pipeline`` at all, so this is a backstop that
    finds no row unless a stand-in ``run_pipeline`` returned one.

    Fails closed: if the split cannot be done, the observe-only symbols are
    still removed from ``ctx.symbols``, the module scores and the dashboard
    (by the simplest possible mask); only the split rows are lost (legs then
    count a missing session, never a guessed exit).
    """
    observe = _observe_set(ctx)
    if not observe:
        return
    df = ctx.dashboard_df
    if df is not None and not df.empty and "Symbol" in df.columns:
        try:
            mask = df["Symbol"].astype(str).str.strip().str.upper().isin(observe)
            if mask.any():
                split = df[mask].copy()
                prior = ctx.context_extras.get(_RULE_STUDY_OBSERVE_ROWS_KEY)
                if isinstance(prior, pd.DataFrame) and not prior.empty and "Symbol" in prior.columns:
                    have = set(prior["Symbol"].astype(str).str.strip().str.upper())
                    split = split[~split["Symbol"].astype(str).str.strip().str.upper().isin(have)]
                    split = pd.concat([prior, split], ignore_index=True) if not split.empty else prior
                ctx.context_extras[_RULE_STUDY_OBSERVE_ROWS_KEY] = split
                ctx.dashboard_df = df[~mask].copy()
                ctx.dashboard_df.attrs.update(getattr(df, "attrs", {}) or {})
        except Exception as exc:  # noqa: BLE001 -- fail closed below
            telemetry.error(f"Rule-study observe-only split failed ({exc}); dropping their rows.")
            ctx.dashboard_df = df[[str(s).strip().upper() not in observe for s in df["Symbol"]]]
    ctx.symbols = [s for s in (ctx.symbols or []) if str(s).strip().upper() not in observe]
    payload = ctx.context_extras.get(_SIGNAL_MODULE_SCORES_KEY)
    if isinstance(payload, dict) and isinstance(payload.get("scores"), dict):
        payload["scores"] = {
            module: {sym: v for sym, v in (per or {}).items() if str(sym).upper() not in observe}
            for module, per in payload["scores"].items()
        }
    telemetry.info(
        "Rule-study observe-only symbols kept off the tradeable dashboard: %s",
        ", ".join(sorted(observe)),
    )


def _finite_number(value: Any) -> bool:
    """True for a real, finite number (bools and strings are not numbers)."""
    if value is None or isinstance(value, (bool, np.bool_, str)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _compute_input_coverage(dashboard_df: pd.DataFrame, fund_dtos: dict) -> Dict[str, Any]:
    """Count, per scoring input, the rows that are missing BEFORE any fill.

    Read-only: nothing here changes a value the step scores with. A column
    absent from the dashboard counts every row as missing and is listed in
    ``absent_columns``. ``Price`` counts NaN or <= 0 (those rows are skipped,
    never scored). Fundamentals come from the per-symbol ``FundamentalDataDTO``
    (``fund_dtos``): ``fundamentals`` counts symbols with no DTO at all, and
    ``graham_number`` / ``dividend_yield`` / ``sector`` count rows whose value
    is missing (no DTO, None/NaN, or sector "Unknown"/blank).
    """
    n_rows = int(len(dashboard_df))
    missing: Dict[str, int] = {}
    absent: List[str] = []
    for key, candidates in _SCORING_INPUT_COLUMNS:
        col = next((c for c in candidates if c in dashboard_df.columns), None)
        if col is None:
            missing[key] = n_rows
            absent.append(key)
            continue
        values = pd.to_numeric(dashboard_df[col], errors="coerce")
        if key == "Price":
            missing[key] = int((values.isna() | (values <= 0)).sum())
        else:
            missing[key] = int(values.isna().sum())

    symbols = dashboard_df["Symbol"].tolist() if "Symbol" in dashboard_df.columns else []
    fund_dtos = fund_dtos or {}
    n_no_dto = n_graham = n_yield = n_sector = 0
    for sym in symbols:
        dto = fund_dtos.get(sym)
        if dto is None:
            n_no_dto += 1
            n_graham += 1
            n_yield += 1
            n_sector += 1
            continue
        if not _finite_number(getattr(dto, "graham_number", None)):
            n_graham += 1
        if not _finite_number(getattr(dto, "dividend_yield", None)):
            n_yield += 1
        sector = getattr(dto, "sector", None)
        if sector is None or str(sector).strip() in ("", "Unknown"):
            n_sector += 1
    missing["fundamentals"] = n_no_dto
    missing["graham_number"] = n_graham
    missing["dividend_yield"] = n_yield
    missing["sector"] = n_sector

    return {
        "rows": n_rows,
        "missing": missing,
        "absent_columns": absent,
    }


def _format_input_coverage(coverage: Dict[str, Any]) -> str:
    """One-line summary for the per-cycle INFO log (non-zero counts only)."""
    gaps = [f"{k}={v}" for k, v in coverage.get("missing", {}).items() if v]
    absent = coverage.get("absent_columns") or []
    parts = [
        f"rows={coverage.get('rows')}",
        f"scoring_path={coverage.get('scoring_path')}",
    ]
    if coverage.get("scoring_path_error"):
        parts.append(f"scoring_path_error={coverage['scoring_path_error']}")
    parts.append(f"per_ticker_scored={coverage.get('per_ticker_scored')}")
    parts.append("missing: " + (", ".join(gaps) if gaps else "none"))
    if absent:
        parts.append("absent columns: " + ", ".join(absent))
    return "; ".join(parts)


def _num_series(df: pd.DataFrame, candidates: tuple, fill: float = float('nan')) -> pd.Series:
    """First present column of ``candidates`` as floats (non-numeric -> NaN),
    with NaN replaced by ``fill`` (NaN by default, i.e. kept). Absent -> all
    ``fill``."""
    col = next((c for c in candidates if c in df.columns), None)
    if col is None:
        return pd.Series(fill, index=df.index, dtype=float)
    values = pd.to_numeric(df[col], errors='coerce').astype(float)
    return values if (isinstance(fill, float) and math.isnan(fill)) else values.fillna(fill)


def _scoring_price(dashboard_df: pd.DataFrame) -> pd.Series:
    """The one price both scoring paths score with: the dashboard ``Price``
    when it is a finite number > 0, else NaN (the row is not scored).

    ``Price`` is the fundamentals quote with the last bar close as fallback
    (``processing_engine.compile_dashboard``). It is chosen over the last bar
    close because it is the price the decision acts at: the paper BUY is
    sized as ``Kelly weight × equity / Price`` and the pre-trade risk gate
    reads ``Price`` (``main_orchestrator._execute_broker_orders``). Before
    2026-11 the vectorized path scored with ``Price`` and the per-ticker path
    with the last bar close, which could flip graham_value, the
    forecast_alignment band and the RSI(2) ``Close > SMA_5`` guard (plan
    reason B)."""
    price = _num_series(dashboard_df, ('Price',))
    return price.where(np.isfinite(price) & (price > 0))


def _unavailable_fundamentals(ticker: str):
    """The fundamentals DTO for a symbol with no fetched fundamentals
    (``FundamentalDataDTO.unavailable``): every per-share/dividend field "not
    reported" (NaN), never the old all-0.0 object, which scored a missing
    Graham number like a measured negative-EPS name."""
    from dto_models import FundamentalDataDTO
    return FundamentalDataDTO.unavailable(ticker)


def _build_scoring_inputs(
    dashboard_df: pd.DataFrame,
    fund_dtos: dict,
    trend_vol_indicators: dict,
) -> tuple:
    """ONE input builder for both StrategyEvalStep scoring paths.

    Returns ``(inputs, fundamentals)``: ``inputs`` is the frame
    ``aggregate_vectorized`` scores (indexed by Symbol, one column per
    module input, same names as ``StrategyEngine.evaluate_security``'s
    row), and the per-ticker fallback passes the SAME row values to
    ``evaluate_security`` (``_evaluate_security_kwargs``); ``fundamentals``
    maps each symbol to the DTO both paths score with (the fetched one, or
    ``_unavailable_fundamentals``). Before 2026-11 there were two builders
    that disagreed (plan
    ``.claude/scoring_parity_and_input_defaults_implementation_plan.md``
    reasons A and B).

    Missing values, per input (``MISSING_*`` constants above):

    * kept NaN, decision-neutral: forecast_price, atr, sortino_ratio,
      max_drawdown, garch_vol, chandelier_*, roc_12m, edge_ratio and the
      meta-label features (ROC_6M, ROC_5, ROC_20, Vol_*, RSI_14, RSI_2). Every reader
      treats NaN as "not measured" (forecast_alignment needs > 0,
      sortino_drawdown/edge_garch/timeseries_momentum need notna(); the
      range builders use a stop only when > 0). Exception: a registered
      MetaLabeler trained on it reports "unmeasured" (new entry sized at 0).
    * kept NaN, decision-CHANGING (Phase 2): aroon_osc, trend_strength,
      macd_line, macd_signal, relative_strength, SMA_200 (see
      ``MISSING_SCORING_INPUT``).
    * filled: rsi with 50.0 (see ``MISSING_NEUTRAL_INPUT``), SMA_5
      with the price (rsi2's "already reverted" guard, close <= SMA_5, then
      passes: it fails open).
    * price: ``_scoring_price``.
    """
    idx = dashboard_df.index
    symbols = dashboard_df['Symbol']
    fund_dtos = fund_dtos or {}
    trend_vol_indicators = trend_vol_indicators or {}

    fundamentals: Dict[str, Any] = {}
    for sym in symbols:
        dto = fund_dtos.get(sym)
        fundamentals[sym] = dto if dto is not None else _unavailable_fundamentals(str(sym))

    price = _scoring_price(dashboard_df)
    rsi = _num_series(dashboard_df, ('RSI',), 50.0)
    macd_line = _num_series(dashboard_df, ('MACD_Line',), MISSING_SCORING_INPUT)
    macd_signal = _num_series(dashboard_df, ('MACD_Signal',), MISSING_SCORING_INPUT)
    garch = _num_series(dashboard_df, ('GARCH_Vol',), MISSING_NEUTRAL_INPUT)
    roc_12m = _num_series(dashboard_df, ('ROC_12M',), MISSING_NEUTRAL_INPUT)
    roc_6m = _num_series(dashboard_df, ('ROC_6M',))

    def _flag(v: Any) -> bool:
        return v is True or (isinstance(v, (bool, np.bool_)) and bool(v))

    inputs = pd.DataFrame(index=symbols.values)
    inputs['forecast_price'] = _num_series(dashboard_df, ('Forecast_30',), MISSING_NEUTRAL_INPUT).values
    # Forecasting rebuild F2: only a real bool True marks the engine's
    # every-model-failed fallback forecast; NaN (row skipped forecasting)
    # is "unknown" (False).
    inputs['forecast_is_fallback'] = (
        dashboard_df['Forecast_30_Is_Fallback'].map(_flag).values
        if 'Forecast_30_Is_Fallback' in dashboard_df.columns
        else np.zeros(len(idx), dtype=bool)
    )
    inputs['trend_strength'] = _num_series(dashboard_df, ('Aroon Up',), MISSING_SCORING_INPUT).values
    inputs['atr'] = _num_series(dashboard_df, ('ATR',), MISSING_NEUTRAL_INPUT).values
    inputs['macd_line'] = macd_line.values
    inputs['macd_signal'] = macd_signal.values
    inputs['aroon_osc'] = _num_series(dashboard_df, ('Aroon Oscillator',), MISSING_SCORING_INPUT).values
    inputs['rsi'] = rsi.values
    inputs['sortino_ratio'] = _num_series(dashboard_df, ('Sortino Ratio', 'Sortino_Ratio'), MISSING_NEUTRAL_INPUT).values
    inputs['max_drawdown'] = _num_series(dashboard_df, ('Max Drawdown', 'Max_Drawdown'), MISSING_NEUTRAL_INPUT).values
    inputs['relative_strength'] = _num_series(
        dashboard_df, ('Relative_Strength', 'RS vs SPY', 'Relative Strength'), MISSING_SCORING_INPUT
    ).values
    inputs['garch_vol'] = garch.values
    inputs['GARCH_Vol'] = garch.values
    # Scored Edge Ratio (past closed trades; StrategyEvalStep writes the column
    # before scoring). NaN when unmeasured: edge_garch scores only edge > 0.
    inputs['edge_ratio'] = _num_series(dashboard_df, ('Edge Ratio', 'Edge_Ratio')).values
    inputs['chandelier_long'] = symbols.map(
        lambda x: trend_vol_indicators.get(x, {}).get('Chandelier_Long', MISSING_NEUTRAL_INPUT)
    ).astype(float).values
    inputs['chandelier_short'] = symbols.map(
        lambda x: trend_vol_indicators.get(x, {}).get('Chandelier_Short', MISSING_NEUTRAL_INPUT)
    ).astype(float).values
    inputs['current_price'] = price.values
    inputs['Close'] = price.values
    inputs['ticker'] = symbols.values
    # Cross-sectional modules look the symbol up as row["Symbol"] (Finding 2).
    inputs['Symbol'] = symbols.values
    inputs['sector'] = [fundamentals[s].sector for s in symbols]
    inputs['roc_12m'] = roc_12m.values
    inputs['ROC_12M'] = roc_12m.values
    inputs['SMA_200'] = _num_series(dashboard_df, ('SMA_200',), MISSING_SCORING_INPUT).values
    inputs['RSI_2'] = _num_series(dashboard_df, ('RSI_2',)).values
    inputs['SMA_5'] = _num_series(dashboard_df, ('SMA_5',)).fillna(price).values
    # Meta-label features evaluate_security's row carries (reason D): the
    # same values on both paths, NaN when unmeasured.
    inputs['roc_6m'] = roc_6m.values
    inputs['ROC_6M'] = roc_6m.values
    inputs['Vol_20'] = _num_series(dashboard_df, ('Vol_20',)).values
    inputs['Vol_50'] = _num_series(dashboard_df, ('Vol_50',)).values
    inputs['Vol_Ratio'] = _num_series(dashboard_df, ('Vol_Ratio',)).values
    # Meta-label feature: a gap stays a gap (a labeler reads it as unmeasured).
    inputs['RSI_14'] = _num_series(dashboard_df, ('RSI',)).values
    inputs['MACD'] = macd_line.values
    inputs['MACD_Signal'] = macd_signal.values
    inputs['ROC_5'] = _num_series(dashboard_df, ('ROC_5',)).values
    inputs['ROC_20'] = _num_series(dashboard_df, ('ROC_20',)).values
    # Fundamentals, straight from the DTO both paths score with: graham_value
    # / dividend_quality read NaN as "not reported" and None sustainability
    # as "unknown".
    inputs['dividend_yield'] = [fundamentals[s].dividend_yield for s in symbols]
    inputs['is_dividend_sustainable'] = [fundamentals[s].is_dividend_sustainable for s in symbols]
    inputs['graham_number'] = [fundamentals[s].graham_number for s in symbols]
    return inputs, fundamentals


def _evaluate_security_kwargs(row: pd.Series) -> Dict[str, Any]:
    """``evaluate_security`` keyword arguments from one ``_build_scoring_inputs``
    row, so the per-ticker path scores exactly the values the vectorized
    path scores (``evaluate_security`` rebuilds its row from these)."""
    def _f(key: str) -> float:
        try:
            return float(row.get(key))
        except (TypeError, ValueError):
            return float('nan')

    def _opt(key: str) -> Optional[float]:
        v = _f(key)
        return None if math.isnan(v) else v

    return dict(
        forecast_price=_f('forecast_price'),
        forecast_is_fallback=bool(row.get('forecast_is_fallback')),
        trend_strength=_f('trend_strength'),
        atr=_f('atr'),
        macd_line=_f('macd_line'),
        macd_signal=_f('macd_signal'),
        aroon_osc=_f('aroon_osc'),
        rsi=_f('rsi'),
        rsi_14=_f('RSI_14'),
        sortino_ratio=_f('sortino_ratio'),
        max_drawdown=_f('max_drawdown'),
        relative_strength=_f('relative_strength'),
        garch_vol=_f('garch_vol'),
        edge_ratio=_f('edge_ratio'),
        chandelier_long=_f('chandelier_long'),
        chandelier_short=_f('chandelier_short'),
        roc_12m=_f('roc_12m'),
        sma_200=_f('SMA_200'),
        rsi_2=_f('RSI_2'),
        sma_5=_opt('SMA_5'),
        roc_6m=_f('roc_6m'),
        vol_20=_opt('Vol_20'),
        vol_50=_opt('Vol_50'),
        vol_ratio=_opt('Vol_Ratio'),
        roc_5=_f('ROC_5'),
        roc_20=_f('ROC_20'),
    )


def _scoring_context_extras(shared_context: Any) -> Dict[str, Any]:
    """Every pre-computed (universe-wide ``run_pre_compute``) ``SignalContext``
    field -- all fields except the per-symbol ``bar``/``fundamentals``/
    ``macro`` -- as one dict both scoring paths use: the vectorized
    ``SignalContext`` is built from it and the per-ticker fallback passes it
    to ``evaluate_security(context_extras=...)``. Before 2026-11 the fallback
    passed none (cross_sectional_momentum and multifactor scored 0 there:
    plan reason C1) and the vectorized context copied only the xsec and
    multifactor dicts, dropping ``lgbm_scores`` / ``sector_quality_ranks``
    that the live queue's context carries. Taken from the dataclass fields so
    a newly added pre-computed field cannot be silently dropped."""
    from strategy_engine import precomputed_context_fields

    out: Dict[str, Any] = {}
    for name in precomputed_context_fields():
        value = getattr(shared_context, name, None)
        if value is not None:
            out[name] = value
    return out


def _paper_pipeline_holdings() -> Optional[Dict[str, float]]:
    """``{SYMBOL: qty}`` of the open ``main_pipeline`` positions on the FMP
    paper ledger (database only: no network, no price marking); ``{}`` for a
    measured "nothing held"; None when the ledger cannot be read (unknown).

    The book the portfolio-heat halt gates: the halt rewrites the dashboard's
    BUY signals, and those drive only ``main_pipeline`` paper orders
    (``main_orchestrator._execute_broker_orders``). Robinhood holdings are
    not part of it -- that account trades through the execution queue, which
    has its own Risk Manager."""
    try:
        from data.paper_account_store import PaperAccountStore, PaperPosition
        from db_config import session_scope
        from sqlalchemy import inspect as _sa_inspect
        from main_orchestrator import PIPELINE_STRATEGY_ID

        store = PaperAccountStore(readonly=True)
        if not _sa_inspect(store.engine).has_table("paper_positions"):
            return {}
        with session_scope(store.Session) as session:
            rows = (
                session.query(PaperPosition.symbol, PaperPosition.qty)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id == PIPELINE_STRATEGY_ID)
                .all()
            )
        holdings: Dict[str, float] = {}
        for sym, qty in rows:
            if sym:
                key = str(sym).upper()
                holdings[key] = holdings.get(key, 0.0) + float(qty)
        return holdings
    except Exception as exc:  # noqa: BLE001 -- unknown holdings, never a crash
        telemetry.warning("Paper ledger holdings unreadable for portfolio heat (%s); heat unmeasured.", exc)
        return None


def _start_paper_mark_prewarm(ctx: RunContext) -> Optional[threading.Thread]:
    """Fetch the main paper account's position quotes in the background, so
    they are already here when ``StrategyEvalStep`` marks the account.

    Without ``/batch-quote`` in the FMP plan, marking is one ``/quote`` per open
    symbol through the shared throttle: 107 symbols held ``StrategyEvalStep``
    for 29 s of a 222 s cycle (2026-12-23). The steps from macro to forecasting
    make almost no FMP request, so the same requests run beside them instead.
    ``RunPipelineStep`` starts it before all of them: the requests must be done
    when StrategyEvalStep begins, because its news refresh shares the throttle.

    Nothing reads this thread's result. ``get_account`` asks for the same quotes
    as before and either finds them inside the cycle's quote reuse window
    (``CYCLE_QUOTE_REUSE_SECONDS``) or joins the fetch still in flight, and
    fetches whatever is missing itself. So a failed prewarm costs time, never a
    price. Paper fills keep fetching their own fresh quote.

    Returns the started thread, or None: outside a cycle or with reuse turned
    off (the quotes could not be reused, so each would be asked twice), on a
    synthetic cycle, or with nothing held. Never raises (CONSTRAINT #6)."""
    try:
        from data.market_data import current_quote_reuse_seconds

        if current_quote_reuse_seconds() <= 0 or is_cycle_synthetic(ctx):
            return None
        from data import paper_account_store as pas

        symbols = pas.PaperAccountStore(readonly=True).marking_symbols()
        if not symbols:
            return None
        # The thread needs this context: it carries the reuse window.
        thread = threading.Thread(
            target=contextvars.copy_context().run, args=(pas._fetch_stock_prices, symbols),
            name="paper-mark-prewarm", daemon=True,
        )
        thread.start()
        return thread
    except Exception as exc:  # noqa: BLE001 -- only an optimization; marking fetches on its own
        telemetry.warning("Paper mark prewarm not started (%s); marking fetches its own quotes.", exc)
        return None


def _paper_account_equity() -> Optional[float]:
    """Total equity of the FMP paper ledger (cash + marked positions), the
    portfolio-heat denominator; None when unknown (unreadable ledger, or a
    non-finite / non-positive value).

    ``MAX_PORTFOLIO_HEAT`` is a fraction of ACCOUNT equity, so heat must be
    divided by it (the order-time ``PreTradeRiskGate.portfolio_heat_check``
    uses the same paper ``get_account().equity``). Marking goes through the
    paper store's shared quote seam (cached, FMP -> yfinance); a position
    with no live quote is valued at cost, as the risk gate's equity is."""
    try:
        from data.paper_account_store import PaperAccountStore

        equity = float(PaperAccountStore(readonly=True).get_account().equity)
    except Exception as exc:  # noqa: BLE001 -- unknown equity, never a crash
        telemetry.warning("Paper account equity unreadable for portfolio heat (%s); heat unmeasured.", exc)
        return None
    if not (math.isfinite(equity) and equity > 0):
        # Truly unknown denominator: stays None (CONSTRAINT #4). Logged with the
        # value so the daemon log can tell this branch from the unreadable one
        # above (it was silent until 2026-11-25:
        # docs/known_issues/paper_heat_account_equity_unknown_2026_11.md).
        telemetry.warning(
            "Paper account equity is %r (not finite and positive) for portfolio heat; "
            "heat unmeasured.", equity,
        )
        return None
    return equity


def _apply_real_position_sizes(dashboard_df: pd.DataFrame, holdings: Optional[Dict[str, float]]) -> List[str]:
    """Write ``position_size`` (|qty| × Price, the held market value) and
    ``stop_loss_pct`` (|1-day VaR 95|) for ``EvaluationEngine``'s portfolio
    heat, from REAL holdings.

    * holdings unknown (None), a held position with no finite Price, or a
      held symbol that is not in this cycle's dashboard (no VaR, no price)
      -> ``position_size`` NaN for every row: the book cannot be measured
      and heat is NaN (the halt treats NaN as "not measured" -- see
      ``EvaluationEngine.evaluate_portfolio``);
    * a row with no position -> 0.0;
    * no VaR column -> ``stop_loss_pct`` NaN, never an invented 5%.

    Returns the held symbols that are not in this cycle's dashboard (sorted;
    empty when holdings are unknown or all held symbols are present). The
    caller passes them to ``EvaluationEngine.evaluate_portfolio`` as
    ``unmeasured_held_symbols`` so the heat-limit halt fails CLOSED on a
    known-but-unmeasurable position (2026-11-19) instead of reading the
    all-NaN column as "nothing to halt on".

    Before 2026-11 every row got a fabricated $10,000 position, so "heat"
    was the universe-average VaR and the halt was blind to the real book
    (plan Phase 2 item 5)."""
    nan = float('nan')
    symbols = dashboard_df['Symbol'].astype(str).str.upper()
    missing: List[str] = []
    if holdings is None:
        dashboard_df['position_size'] = nan
    else:
        missing = sorted(s for s in set(holdings) - set(symbols) if holdings.get(s))
        qty = symbols.map(lambda s: holdings.get(s, 0.0)).astype(float)
        price = _num_series(dashboard_df, ('Price',))
        sizes = (qty.abs() * price).where(qty != 0, 0.0)
        if missing:
            telemetry.warning(
                "Portfolio heat unmeasured: held main_pipeline position(s) %s are not "
                "in this cycle's universe (no price/VaR).", ", ".join(missing),
            )
            sizes = pd.Series(nan, index=dashboard_df.index)
        dashboard_df['position_size'] = sizes.values
    if 'VaR 95' in dashboard_df.columns:
        dashboard_df['stop_loss_pct'] = pd.to_numeric(dashboard_df['VaR 95'], errors='coerce').abs()
    elif 'VaR_95' in dashboard_df.columns:
        dashboard_df['stop_loss_pct'] = pd.to_numeric(dashboard_df['VaR_95'], errors='coerce').abs()
    else:
        dashboard_df['stop_loss_pct'] = nan
    return missing


def _apply_insufficient_data_labels(dashboard_df: pd.DataFrame, insufficient: Dict[str, List[str]]) -> None:
    """Label the tickers the aggregator's core-input coverage floor held at
    neutral: ``Advice`` / ``Actionable Advice Signal`` start with
    ``"HOLD (insufficient data)"``. ``Action Signal`` stays the plain
    ``"HOLD"`` the score maps to: every consumer keys on the 4-tier
    vocabulary (the advisory overlay maps any unknown signal to SELL, the
    symbol-rating column is 20 characters), and HOLD is exactly the
    decision -- keep an open position, open no new one."""
    if not insufficient:
        return
    from signals.aggregator import INSUFFICIENT_DATA_TEXT
    mask = dashboard_df['Symbol'].isin(list(insufficient.keys())) & (
        dashboard_df['Action Signal'].astype(str) == "HOLD"
    )
    if not bool(mask.any()):
        return
    missing_text = dashboard_df.loc[mask, 'Symbol'].map(
        lambda s: ", ".join(insufficient.get(s, []))
    )
    advice = (
        INSUFFICIENT_DATA_TEXT + ": too few core technical inputs measured (not measured: "
        + missing_text + "). Hold existing exposure; no new allocation."
    )
    dashboard_df.loc[mask, 'Advice'] = advice
    dashboard_df.loc[mask, 'Actionable Advice Signal'] = advice


def _warn_on_universe_funnel_drop(before: int, after: int, stage_label: str) -> None:
    """Log a WARNING when *stage_label* dropped more than
    ``_UNIVERSE_FUNNEL_DROP_WARN_FRACTION`` of *before*'s symbols, producing
    *after*. No-op when ``before`` is 0 (nothing to drop) or ``after >=
    before`` (no drop, or a stage that can only add symbols). Never raises
    (CONSTRAINT #6) -- this is diagnostic-only and must never affect the
    pipeline it's observing.
    """
    try:
        if before <= 0 or after >= before:
            return
        dropped = before - after
        if (dropped / before) > _UNIVERSE_FUNNEL_DROP_WARN_FRACTION:
            logger.warning(
                "Universe funnel: %s dropped %d/%d symbols (%.0f%%) -- %d -> %d. "
                "See state_snapshot.json's 'universe_funnel' field for the full "
                "per-stage breakdown this cycle.",
                stage_label, dropped, before, 100.0 * dropped / before, before, after,
            )
    except Exception:  # noqa: BLE001 - diagnostic helper must never raise
        pass


def _drop_benchmark_only_rows(dashboard_df: pd.DataFrame, universe, benchmarks) -> pd.DataFrame:
    """Return *dashboard_df* without benchmark rows that aren't in *universe*.

    ``fetch_all_data_async`` adds the benchmark symbols (``BENCHMARK_SYMBOLS``)
    to tech_raw as reference data, and ``compile_dashboard`` makes a row for
    every tech_raw key -- so without this the benchmark rides through
    forecasting, strategy eval, the advisory queue and paper execution as if
    it were a tracked symbol. A benchmark that IS in the universe (held,
    watchlisted, discovered, retained) keeps its row. Logs one INFO line naming
    what it dropped. Never raises: on bad input the frame is returned unchanged.
    """
    try:
        if dashboard_df is None or dashboard_df.empty or 'Symbol' not in dashboard_df.columns:
            return dashboard_df
        # Case-insensitive: universe entries and the Symbol column don't
        # always share case. An empty/None universe drops the benchmark too --
        # with nothing tracked it is still not a tracked symbol.
        universe_upper = {str(s).upper() for s in (universe or ()) if s}
        benchmark_only = {str(b).upper() for b in (benchmarks or ())} - universe_upper
        symbols_upper = dashboard_df['Symbol'].astype(str).str.upper()
        drop_mask = symbols_upper.isin(benchmark_only)
        dropped = sorted(set(symbols_upper[drop_mask]))
        if not drop_mask.any():
            return dashboard_df
        logger.info(
            "Dropped benchmark-only row(s) not in the cycle universe: %s", ", ".join(dropped)
        )
        return dashboard_df.loc[~drop_mask].reset_index(drop=True)
    except Exception as exc:  # noqa: BLE001 - must never break ProcessingStep
        logger.warning("Benchmark-row filter failed (kept dashboard unchanged): %s", exc)
        return dashboard_df


#: ``DataFrame.attrs`` key ``HistoricalStore.get_bars`` sets (to the ISO date of
#: the frame's last bar) on a frame whose due top-up failed, i.e. a vendor
#: outage left it ending on its last cached bar. Must equal
#: ``data.historical_store.STALE_BARS_ATTR`` (kept local because that module is
#: imported lazily here; pinned by tests/test_pipeline_stale_bars_and_macro_report.py).
_STALE_BAR_ATTR = "stale_last_bar_date"
#: Most symbols named in ``universe_funnel["stale_bars"]``.
_STALE_BARS_SYMBOL_CAP = 50
#: ``DataFrame.attrs`` key ``HistoricalStore.get_bars`` sets (to the ISO date of
#: the frame's last bar) when that bar is a mid-session snapshot served after
#: its day closed (the post-close refresh failed or the store is readonly).
#: Disclosure only: NOT stale. Must equal ``data.historical_store.PARTIAL_BAR_ATTR``
#: (local for the same lazy-import reason; pinned by
#: tests/test_bar_store_partial_bar_disclosure.py).
_PARTIAL_BAR_ATTR = "partial_last_bar_date"


def _accepts_kwarg(fn: Any, name: str) -> bool:
    """True when ``fn``'s signature names the parameter ``name``.

    Name only: a ``**kwargs`` catch-all does not count, so a test double or
    mock stand-in keeps the exact call shape it was written against.
    """
    import inspect

    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _collect_stale_bars(tech_raw: Any) -> Dict[str, str]:
    """``{symbol: last_bar_date}`` for the frames in ``tech_raw`` marked stale.

    A non-DataFrame value, or a frame without the marker, is not stale. Never
    raises (CONSTRAINT #6): on bad input the result is ``{}``.
    """
    stale: Dict[str, str] = {}
    try:
        for sym, df in tech_raw.items():
            if not isinstance(df, pd.DataFrame):
                continue
            marker = df.attrs.get(_STALE_BAR_ATTR)
            if marker:
                stale[str(sym)] = str(marker)
    except Exception as exc:  # noqa: BLE001 - diagnostic helper must never raise
        logger.warning("Stale-bar scan failed (treated as none stale): %s", exc)
        return {}
    return stale


def _collect_partial_bars(tech_raw: Any) -> Dict[str, str]:
    """``{symbol: last_bar_date}`` for the frames in ``tech_raw`` whose last bar
    is a mid-session snapshot served after the close (``_PARTIAL_BAR_ATTR``).

    Same shape and never-raise contract as ``_collect_stale_bars``.
    """
    partial: Dict[str, str] = {}
    try:
        for sym, df in tech_raw.items():
            if not isinstance(df, pd.DataFrame):
                continue
            marker = df.attrs.get(_PARTIAL_BAR_ATTR)
            if marker:
                partial[str(sym)] = str(marker)
    except Exception as exc:  # noqa: BLE001 - diagnostic helper must never raise
        logger.warning("Partial-bar scan failed (treated as none partial): %s", exc)
        return {}
    return partial


def _macro_fabricated_keys_for_snapshot(ctx: Any) -> Any:
    """The cycle's macro fabricated keys for the state snapshot.

    The set captured with this cycle's ``macro_raw``; ``None`` when there is
    none. The engine attribute is never read here: a straggler fetch from a
    timed-out earlier cycle may have overwritten it. ``AsyncDataFetchStep``
    always records either the captured set or the fail-closed all-keys set, so
    ``None`` only reaches a caller that never ran that step. ``None`` here means
    "not captured" and is only for the snapshot's display; it is NOT "nothing
    fabricated" (``MacroStep`` treats an absent set as every key fabricated).
    """
    captured = ctx.context_extras.get("macro_raw_fabricated_keys")
    if isinstance(captured, (set, frozenset)):
        return captured
    return None


def _count_fund_raw_with_info(fund_raw: Any) -> tuple:
    """``(with_info, empty_info)`` over the entries of ``fund_raw``.

    A symbol whose ``info`` is ``{}`` (every fundamentals source failed for it)
    has an entry but no fundamentals, so it is not counted as fetched.
    """
    try:
        entries = list(fund_raw.values())
    except Exception:  # noqa: BLE001
        return 0, 0
    with_info = sum(
        1 for v in entries
        if isinstance(v, dict) and isinstance(v.get("info"), dict) and v["info"]
    )
    return with_info, len(entries) - with_info


class AsyncDataFetchStep(PipelineStep):
    """Fetches macro, fundamentals, and technicals concurrently."""
    name = "data"
    
    async def run(self, ctx: RunContext) -> None:
        """Fetch macro, fundamentals, and technicals concurrently into the RunContext."""
        import main_orchestrator
        import data_engine as data_engine_mod
        from data_engine import DataEngine, MockDataEngine
        from dto_models import RobinhoodPositionDTO
        from pipeline.advisory_inputs import read_macro_snapshot

        settings.warn_if_fred_key_leaked(telemetry)

        # Robinhood account snapshot first: its held symbols are one of the
        # universe's inputs. Cache only (allow_live_fetch=False): a cycle
        # never starts a Robinhood login, whatever ROBINHOOD_AUTO_REFRESH_ENABLED
        # says. A device-approval login needs a human tap; started from an
        # unattended cycle it only sends a phone prompt and blocks the cycle
        # for RH_LOGIN_DEADLINE_SECONDS (docs/known_issues/
        # robinhood_auto_refresh_prompts_2026_12.md). The best cached snapshot
        # is used, with its true age (stale or not); fresh holdings come from
        # the scheduled login and Settings -> Brokers -> Refresh (force=True).
        rh_positions = {}
        snapshot = None
        try:
            snapshot = await asyncio.to_thread(
                main_orchestrator.fetch_account_snapshot, allow_live_fetch=False
            )
            rh_positions = main_orchestrator.account_snapshot_to_robinhood_positions(snapshot)
        except Exception as rh_exc:
            snapshot = None
            telemetry.warning(
                f"Robinhood account snapshot unavailable: {rh_exc}; "
                "proceeding without holdings-aware overlay."
            )
        # None (not {}) when there is no account snapshot: StrategyEvalStep
        # then writes the Robinhood Shares/Avg Cost/Dividends columns as NaN
        # ("unknown") instead of a measured 0 holding. Every reader of the
        # value treats None exactly like {} ("no position"), so holdings-aware
        # decisions are unchanged.
        ctx.context_extras["robinhood_positions"] = rh_positions if snapshot is not None else None
        # Kept for AdvisoryOverlayStep / AgenticQueueStep (step 5.2), which
        # used to fetch the same 20 h-cached snapshot a second time. None on
        # failure; AdvisoryOverlayStep substitutes an empty snapshot (as main.py did).
        ctx.snapshot = snapshot

        # One universe builder for both orchestrators (step 5.1):
        # held ∪ WATCHLIST/watchlist.txt ∪ discovered, rating auto-drop,
        # DEFAULT_TICKERS only when that whole union is empty, then
        # recently-closed retention unioned LAST. main.py (archived) called the same
        # pipeline.advisory_inputs.build_universe_detailed(), so the two could
        # not diverge. Before 5.1 this step left held out of the union
        # (so DEFAULT_TICKERS could fire while positions were held) and had
        # no closed-position retention -- see
        # docs/known_issues/daemon_universe_watchlist_divergence.md.
        from pipeline.advisory_inputs import build_universe_detailed

        build = build_universe_detailed(snapshot, watchlist_file=ctx.watchlist_file)
        base_symbols = list(build.symbols)

        # Permanent universe-funnel diagnostic (see
        # docs/known_issues/universe_count_reporting_mismatch.md): records the
        # symbol count surviving each narrowing stage of a cycle so a future
        # "N-symbol universe but only M forecasted" report can be diagnosed
        # from state_snapshot.json directly instead of re-deriving it from
        # scratch. Never gates behavior -- purely additive telemetry.
        # Since step 5.1 held symbols go into the builder's union rather than
        # being appended afterwards, so tracked_universe_before_held now
        # counts the universe symbols that are neither held nor retained
        # (the ones only watchlist/discovery/DEFAULT_TICKERS contributed).
        universe_funnel: dict = {
            "configured_default_tickers": len(settings.DEFAULT_TICKERS or []),
            "watchlist_count": len(build.watchlist),
            "discovered_count": len(build.discovered),
            "default_tickers_is_fallback": build.default_tickers_is_fallback,
            "tracked_universe_before_held": len(
                set(base_symbols) - build.held - build.recently_closed
                - set(getattr(build, "rule_study_observe_only", ()) or ())
            ),
            "held_positions_added": len(rh_positions),
            "recently_closed_added": len(build.recently_closed),
            # Observe-only symbols kept for an open rule-study shadow leg
            # (split off the dashboard after RunPipelineStep).
            "rule_study_observe_only_added": len(getattr(build, "rule_study_observe_only", ()) or ()),
        }
        ctx.context_extras["universe_funnel"] = universe_funnel
        ctx.context_extras[_RULE_STUDY_OBSERVE_ONLY_KEY] = sorted(
            str(s).upper() for s in (getattr(build, "rule_study_observe_only", ()) or ())
        )

        # Initialize data engine
        de = ctx.market
        if de is None:
            if data_engine_mod.live_data_configured():
                settings.ensure_fred_configured()
                de = DataEngine(settings.FRED_API_KEY)
                ctx.symbols = base_symbols
            else:
                telemetry.warning("FRED_API_KEY not configured. Operating with deterministic MockDataEngine.")
                de = MockDataEngine()
                # Mock mode keeps its pre-5.1 universe: AAPL plus held.
                ctx.symbols = ["AAPL"] + [tk for tk in rh_positions if tk != "AAPL"]
            ctx.market = de
        else:
            ctx.symbols = base_symbols
        universe_funnel["tracked_universe_total"] = len(ctx.symbols)

        # Synthetic-data gate (pipeline/synthetic_gate.py): decided ONCE, here,
        # from the engine this cycle actually uses -- whether it was picked
        # keyless just above, built by OrchestratorDaemon._build_data_engine
        # (keyless, or after a failed FRED check) or injected by a caller. The
        # flag used to be set only on the empty-fetch fallback below, so a
        # keyless daemon cycle wrote the queue, snapshot and dashboards from
        # MockDataEngine data. Called through the module attribute so tests
        # can patch it (tests/_synthetic_outputs.py::allow_synthetic_outputs).
        if data_engine_mod.is_synthetic_provider(de):
            mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)

        # 1. Asynchronous concurrent data fetching
        if ctx.progress is not None:
            ctx.progress.start_stage("data", symbols_total=len(ctx.symbols))

        # Symbols a salvaged partial batch must still contain (only used with
        # settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT): everything the platform
        # holds, so no position silently drops out of a partial cycle.
        partial_required = set()
        for _field in ("held", "agentic_held", "pipeline_held"):
            partial_required |= set(getattr(build, _field, None) or ())
        partial_report: dict = {}
        # Flag off: the exact two-argument call this step always made.
        partial_kwargs = (
            {"required_symbols": partial_required, "partial_report": partial_report}
            if bool(getattr(settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", False))
            else {}
        )
        # The macro fabricated-key set / as-of dates travel with macro_raw
        # (fetch_all_data_async reads them in the fetch's own worker thread),
        # so MacroStep does not have to read them later off an engine another
        # fetch may have overwritten. Only passed to a callee that names the
        # parameter, so a stand-in keeps its exact call shape.
        macro_report: dict = {}
        if _accepts_kwarg(main_orchestrator.fetch_all_data_async, "macro_report"):
            partial_kwargs["macro_report"] = macro_report
        try:
            ctx.macro_raw, ctx.fund_raw, ctx.tech_raw = await main_orchestrator.fetch_all_data_async(
                de, ctx.symbols, **partial_kwargs,
            )
        except Exception as fetch_err:
            telemetry.critical(f"Asynchronous data gathering crashed: {fetch_err}")
            raise main_orchestrator.PipelineFatalError("Asynchronous data gathering crashed") from fetch_err

        # Fail-safe check
        if not ctx.tech_raw or all(df.empty for df in ctx.tech_raw.values()):
            telemetry.warning("Fetched pricing data is empty (likely due to network offline). Falling back to MockDataEngine for verification.")
            de = MockDataEngine()
            ctx.market = de
            # The fallback's macro data comes from the mock engine: its
            # fabricated keys replace the failed real fetch's (if any). One
            # snapshot read, so values and metadata belong together.
            ctx.macro_raw, _mock_fabricated, _mock_as_of = read_macro_snapshot(de)
            macro_report = {"fabricated_keys": _mock_fabricated, "as_of": _mock_as_of}
            ctx.fund_raw = de.fetch_fundamentals_raw(ctx.symbols)
            ctx.tech_raw = de.fetch_technical_raw(ctx.symbols)
            # Synthetic-data marker (Finding 1): this cycle's figures are now
            # MockDataEngine's flat $10 prices and fabricated fundamentals,
            # not real market data. Every durable/outward writer honors it
            # (pipeline/synthetic_gate.py). No-op if the engine was already
            # synthetic (the first reason wins).
            mark_cycle_synthetic(ctx, REASON_EMPTY_PRICE_FETCH)

        if "fabricated_keys" in macro_report:
            ctx.context_extras["macro_raw_fabricated_keys"] = macro_report["fabricated_keys"]
            ctx.context_extras["macro_raw_as_of"] = macro_report.get("as_of")
        else:
            # Macro fetch failed or timed out (macro_raw is {}), or the callee
            # predates ``macro_report``: nothing travels with the data, so which
            # keys are placeholders is unknown. Fail closed (CONSTRAINT #6):
            # report every macro key fabricated rather than reading the shared
            # engine's racy ``last_macro_raw_*`` attribute after the fact.
            from pipeline.advisory_inputs import MACRO_SNAPSHOT_KEYS
            ctx.context_extras["macro_raw_fabricated_keys"] = MACRO_SNAPSHOT_KEYS
            ctx.context_extras.pop("macro_raw_as_of", None)

        # Stale bars (HistoricalStore.get_bars marks a frame whose due top-up
        # failed): real data, but a cycle built on it is not a full successful
        # fetch. Some stale -> record it and skip the freshness stamp so the
        # next cycle re-pulls; every frame stale -> nothing current reached the
        # cycle, so gate it like a synthetic one (nothing durable or outward).
        stale_bars = _collect_stale_bars(ctx.tech_raw)
        if stale_bars:
            stale_summary = {
                "count": len(stale_bars),
                "symbols": sorted(stale_bars)[:_STALE_BARS_SYMBOL_CAP],
                "oldest_last_bar": min(stale_bars.values()),
            }
            ctx.context_extras["data_fetch_stale_bars"] = stale_summary
            universe_funnel["stale_bars"] = stale_summary
            telemetry.warning(
                f"Stale price bars: the vendor top-up failed for {len(stale_bars)} of "
                f"{len(ctx.tech_raw)} symbols (oldest last bar {stale_summary['oldest_last_bar']}); "
                "not stamping the data-freshness marker this cycle."
            )
            if len(stale_bars) == len(ctx.tech_raw) and not is_cycle_synthetic(ctx):
                mark_cycle_synthetic(ctx, REASON_ALL_BARS_STALE)

        # Partial last bars (a mid-session snapshot served after the close
        # because the refresh failed): real but not final. Never synthetic and
        # not counted as stale, so the cycle still runs and writes. The
        # freshness marker is NOT stamped (below), exactly like stale bars: the
        # next interval cycle must re-pull so the store can replace the snapshot
        # with the final bar, instead of the interval gate skipping that pull.
        partial_bars = _collect_partial_bars(ctx.tech_raw)
        if partial_bars:
            partial_summary = {
                "count": len(partial_bars),
                "symbols": sorted(partial_bars)[:_STALE_BARS_SYMBOL_CAP],
                "oldest_last_bar": min(partial_bars.values()),
            }
            ctx.context_extras["data_fetch_partial_bars"] = partial_summary
            universe_funnel["partial_last_bars"] = partial_summary
            telemetry.warning(
                f"Partial last bars: {len(partial_bars)} of {len(ctx.tech_raw)} symbols "
                f"carry a mid-session snapshot as their last bar (oldest {partial_summary['oldest_last_bar']}); "
                "the post-close refresh failed, so the price is real but not final; "
                "not stamping the data-freshness marker so the next cycle re-pulls."
            )

        # A salvaged partial batch (DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT) is real
        # data but not the whole universe: record it in the funnel (persisted in
        # state_snapshot.json) and context, and never stamp the freshness marker
        # so the next interval run re-pulls the symbols that were missed.
        partial_salvaged = {
            label: entry for label, entry in partial_report.items() if entry.get("salvaged")
        }
        if partial_salvaged:
            ctx.context_extras["data_fetch_partial"] = partial_salvaged
            universe_funnel["partial_fetch"] = partial_salvaged
        # The fundamentals batch's outcome after a timeout, salvaged OR
        # discarded: fresh / last-known-good counts and the oldest fill's
        # as-of (main_orchestrator._salvage_partial). A discarded batch means
        # this cycle scored with no fundamentals at all, which must be visible
        # in state_snapshot.json, not only in the log.
        fund_entry = partial_report.get("Fundamentals")
        if isinstance(fund_entry, dict):
            fund_outcome = dict(fund_entry)
            fund_outcome["fresh"] = fund_entry.get("kept")
            fund_outcome.setdefault("filled", 0)
            fund_outcome["discarded"] = not fund_entry.get("salvaged")
            ctx.context_extras["data_fetch_fundamentals"] = fund_outcome
            universe_funnel["fundamentals_fetch"] = fund_outcome

        # Stale scan_candidates.json: one operator alert per ET day
        # (observability/daily_alert_guard.py; the WARNING log repeats each
        # cycle). Sent here, after the synthetic decision, so a synthetic
        # cycle pushes nothing. The alert's file claim and send run on a
        # background thread: no blocking I/O in this async step.
        # getattr: test stand-ins (and any older builder shape) may lack the field.
        stale_alert = getattr(build, "stale_discovery_alert", None)
        if stale_alert and not is_cycle_synthetic(ctx):
            try:
                from observability.daily_alert_guard import send_once_per_day

                send_once_per_day("discovery_candidates_stale", "WARNING", stale_alert)
            except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
                logger.debug("stale-discovery alert failed: %s", exc)

        if not is_cycle_synthetic(ctx) and partial_salvaged:
            telemetry.warning(
                "Partial data cycle (timed-out batch kept: "
                f"{', '.join(sorted(partial_salvaged))}); not stamping the data-freshness "
                "marker so the next cycle re-pulls the full universe."
            )
        elif not is_cycle_synthetic(ctx) and (stale_bars or partial_bars):
            # Warned above; the freshness marker stays unstamped so the next
            # cycle re-pulls (stale: the missing session; partial: the final bar).
            pass
        elif should_persist(ctx):
            # Real (non-mock) data landed — stamp the cross-cycle freshness
            # marker so the daemon's interval gate (DATA_FRESHNESS_TTL_SECONDS)
            # can skip the next few pulls. A synthetic cycle (Mock engine OR
            # the fallback above) never stamps it, so it is never treated as
            # a fresh pull and the next cycle re-tries real data.
            main_orchestrator._mark_data_refreshed()

        universe_funnel["tech_raw_count"] = len(ctx.tech_raw)
        # Symbols with real fundamentals only: an entry whose ``info`` is {}
        # (every source failed for it) is not a fetched symbol.
        fund_with_info, fund_empty_info = _count_fund_raw_with_info(ctx.fund_raw)
        universe_funnel["fund_raw_count"] = fund_with_info
        universe_funnel["fund_raw_empty_info_count"] = fund_empty_info
        _warn_on_universe_funnel_drop(
            universe_funnel["tracked_universe_total"], universe_funnel["tech_raw_count"], "technical data fetch",
        )

        # Kill-switch check
        ks = main_orchestrator.GlobalKillSwitch()
        if ks.is_active():
            ks_reason = ks.reason() or "(no reason recorded)"
            telemetry.info(
                "Advisory paused by kill-switch sentinel — skipping pipeline. "
                "Reason: %s  |  Deactivate with: "
                "python -m execution.kill_switch --deactivate",
                ks_reason,
            )
            ctx.stopped = True
            ctx.stop_reason = "kill_switch"


class RunPipelineStep(PipelineStep):
    """Executes the synchronous run_pipeline step."""
    name = "run_pipeline"

    def run(self, ctx: RunContext) -> None:
        """Execute the synchronous run_pipeline stage over the fetched data."""
        import main_orchestrator
        _start_paper_mark_prewarm(ctx)
        # MacroStep runs on run_pipeline's own inner RunContext and cannot see
        # this one's context_extras, so the fabricated-key set captured with
        # macro_raw is handed over as an argument. Only to a callee that names
        # the parameter (a stand-in keeps its exact call shape).
        extra_kwargs: dict = {}
        fabricated = ctx.context_extras.get("macro_raw_fabricated_keys")
        if isinstance(fabricated, (set, frozenset)) and _accepts_kwarg(
            main_orchestrator.run_pipeline, "macro_raw_fabricated_keys",
        ):
            extra_kwargs["macro_raw_fabricated_keys"] = frozenset(fabricated)
        if _accepts_kwarg(main_orchestrator.run_pipeline, "abandon_event"):
            from pipeline.cycle_abandon import cycle_abandon_event

            extra_kwargs["abandon_event"] = cycle_abandon_event(ctx)
        observe_only = ctx.context_extras.get(_RULE_STUDY_OBSERVE_ONLY_KEY)
        if observe_only and _accepts_kwarg(main_orchestrator.run_pipeline, "rule_study_observe_only"):
            extra_kwargs["rule_study_observe_only"] = frozenset(observe_only)
        # Rule-study observe-only symbols never enter the tradeable run: its
        # cross-sectional steps (CoVaR proxy, xsec momentum, run_pre_compute
        # ranks, portfolio heat, the gross cap) and its durable per-symbol
        # writers see exactly the universe without them. They are scored
        # afterwards in their own compute-only pass (_run_rule_study_observe_pass).
        observe = _observe_set(ctx)
        tickers, tech_raw, fund_raw = (
            _without_rule_study_observe(ctx, observe) if observe
            else (ctx.symbols, ctx.tech_raw, ctx.fund_raw)
        )
        try:
            final_df, macro_dto, shared_context = main_orchestrator.run_pipeline(
                tickers=tickers,
                macro_raw=ctx.macro_raw,
                fund_raw=fund_raw,
                tech_raw=tech_raw,
                data_engine=ctx.market,
                robinhood_positions=ctx.context_extras.get("robinhood_positions"),
                engines=ctx.engine_context,
                progress=ctx.progress,
                # The inner steps run on their own RunContext; hand the
                # synthetic-data flag over so their durable writers skip too.
                data_is_synthetic=is_cycle_synthetic(ctx),
                synthetic_reason=synthetic_reason(ctx),
                **extra_kwargs,
            )
        except Exception as pipe_err:
            main_orchestrator.telemetry.critical(f"Platform execution pipeline crashed: {pipe_err}", exc_info=True)
            raise main_orchestrator.PipelineFatalError("Platform execution pipeline crashed") from pipe_err
        # StrategyEvalStep runs on run_pipeline's own inner RunContext, so its
        # per-cycle scoring telemetry rides back on the frame's attrs; lift it
        # into this (outer) context for StateSnapshotStep and drop it from the
        # frame so later frame operations don't carry it around.
        attrs = getattr(final_df, "attrs", None)
        if isinstance(attrs, dict):
            for key in (_INPUT_COVERAGE_KEY, _SCORING_PATH_KEY,
                        _SIGNAL_WEIGHTS_USED_KEY, _DYNAMIC_SIGNAL_WEIGHTS_KEY,
                        _SIGNAL_MODULE_SCORES_KEY):
                if key in attrs:
                    ctx.context_extras[key] = attrs.pop(key)
        ctx.dashboard_df = final_df
        ctx.macro_dto = macro_dto
        ctx.context_extras["shared_context"] = shared_context
        if observe:
            observe_rows = _run_rule_study_observe_pass(ctx, observe, shared_context)
            if observe_rows is not None and not observe_rows.empty:
                ctx.context_extras[_RULE_STUDY_OBSERVE_ROWS_KEY] = observe_rows
        # Observe-only rule-study symbols leave every tradeable output here,
        # before AdvisoryOverlayStep / the queue / the broker see the frame.
        _split_rule_study_observe_rows(ctx)


class MacroStep(PipelineStep):
    """Builds this cycle's ``MacroEconomicDTO`` (Sahm, macro kill switch, HMM).

    Split out of the old ``OptionsAnalysisStep`` (2026-09, step 3d) with its
    body unchanged, so the equity path no longer runs through the options
    desk to get its macro regime.
    """
    name = "macro_volatility"

    def run(self, ctx: RunContext) -> None:
        """Compute the macro regime DTO onto ``ctx.macro_dto``."""
        from main_orchestrator import MacroEngine, MacroEconomicDTO
        from macro_engine import hmm_calibration_dto_kwargs, macro_killswitch_data_unavailable

        if ctx.progress is not None:
            ctx.progress.start_stage("macro_volatility", symbols_total=len(ctx.symbols))

        engines = ctx.engine_context

        # Macro economic analysis
        telemetry.info("Routing data through Macro Engine...")
        me = (engines.macro_engine if engines is not None and engines.macro_engine is not None
              else MacroEngine(data_engine=ctx.market))
        sahm_val, sahm_used_fallback = me._calculate_sahm_rule_detailed()
        # ctx.macro_raw originates from main_orchestrator.fetch_all_data_async(de, ...)
        # calling de.fetch_macro_raw() on this SAME ctx.market instance, earlier
        # in this cycle -- so de.last_macro_raw_fabricated_keys is already set
        # by the time this step runs. Closes the populated-but-fabricated blind
        # spot: DataEngine.fetch_macro_raw()'s hardcoded emergency fallback
        # populates EVERY key with a benign literal, so a plain presence check
        # alone would report "available" even during a total FRED outage.
        #
        # Prefer the set captured WITH macro_raw (run_pipeline hands it to this
        # inner context): the daemon reuses one engine across cycles, so the
        # engine attribute holds whichever fetch_macro_raw call wrote last,
        # e.g. a straggler thread from a timed-out earlier fetch, and is never
        # read here. A caller that captured nothing leaves the provenance
        # unknown, and unknown fails closed exactly as AsyncDataFetchStep does
        # (CONSTRAINT #6): every macro key is treated as fabricated. A caller
        # that really has measured data must say so with frozenset().
        from pipeline.advisory_inputs import MACRO_SNAPSHOT_KEYS

        macro_raw_fabricated_keys = ctx.context_extras.get("macro_raw_fabricated_keys")
        if not isinstance(macro_raw_fabricated_keys, (set, frozenset)):
            macro_raw_fabricated_keys = MACRO_SNAPSHOT_KEYS
        # (The kill-switch DataFrame run_macro_killswitch() builds is not used
        # by this step -- the DTO below carries data_unavailable, which
        # MacroEconomicDTO.market_regime/killSwitch already fail closed on --
        # so it is not computed here.)

        # Synthetic-data cycle: same computation, but no macro_history upsert
        # and no change to the warm detector's fit (pipeline/synthetic_gate.py).
        # The calibration flag as compute_hmm_risk_on_probability reads it
        # (runtime flags refresh between cycles, never inside one). Off: no
        # extra DTO kwargs, the DTO and snapshot are exactly as before.
        hmm_calibration_enabled = bool(settings.HMM_REGIME_CALIBRATION_ENABLED)
        hmm_result = me.compute_hmm_risk_on_probability(
            ctx.tech_raw.get('SPY'), persist=should_persist(ctx),
        )
        hmm_risk_on_probability = hmm_result["risk_on_probability"] if hmm_result else None
        hmm_regime_state = hmm_result["regime_state_label"] if hmm_result else None

        # CONSTRAINT #4/#6: a caller substituting a benign literal default
        # (e.g. VIXCLS=15.0) for a genuinely missing FRED key must not let
        # the kill switch read that as a real "risk on" measurement. Forces
        # MacroEconomicDTO.killSwitch/_rules_based_regime to fail closed --
        # see dto_models.py and macro_engine.py::macro_killswitch_data_unavailable.
        data_unavailable = (
            macro_killswitch_data_unavailable(ctx.macro_raw, fabricated_keys=macro_raw_fabricated_keys)
            or sahm_used_fallback
        )

        ctx.macro_dto = MacroEconomicDTO(
            yield_curve_10y_2y=float(ctx.macro_raw.get('T10Y2Y', 0.5)),
            high_yield_oas=float(ctx.macro_raw.get('BAMLH0A0HYM2', 3.5)),
            # CPIAUCSL_YoY / DGS10 are never fetched into macro_raw, so these
            # resolve to NaN (unmeasured) -- never the old 2.0 / 4.0 literals,
            # which fabricated a constant 2.0 real yield every cycle
            # (CONSTRAINT #4). real_yield is then NaN and the real-yield drag
            # in research_engine is a no-op.
            inflation_rate=float(ctx.macro_raw.get('CPIAUCSL_YoY', float('nan'))),
            nominal_10y=float(ctx.macro_raw.get('DGS10', float('nan'))),
            vix_value=float(ctx.macro_raw.get('VIXCLS', 15.0)),
            sahm_rule_indicator=sahm_val,
            hmm_risk_on_probability=hmm_risk_on_probability,
            hmm_regime_state=hmm_regime_state,
            data_unavailable=data_unavailable,
            # Read by StateSnapshotStep so the snapshot's sahm_rule is null,
            # never the 0.0 fallback, when no real Sahm reading was available.
            sahm_used_fallback=bool(sahm_used_fallback),
            # Flag on: the raw P(bull) kept beside the calibrated value, plus
            # the calibrated session date as hmm_data_as_of. Flag off: {}.
            **hmm_calibration_dto_kwargs(
                hmm_result, calibration_enabled=hmm_calibration_enabled,
            ),
        )


class TrendVolatilityStep(PipelineStep):
    """Per-ticker GJR-GARCH vol and the Aroon/Coppock/Chandelier indicators.

    What is left of the old ``OptionsAnalysisStep`` once the options desk was
    cut out of core (2026-09, step 3d): the implied-vol reads, True IVR, VRP,
    realized-vol rank and the options strategy matrix are gone; ``GARCH_Vol``
    (cold-start sizing), the GARCH term structure ``ForecastingStep`` reuses,
    and the trend/exit indicators ``StrategyEvalStep`` uses are computed
    exactly as before, now from ``volatility.garch`` and ``trend_indicators``.
    """
    name = "macro_volatility"

    def run(self, ctx: RunContext) -> None:
        """Compute per-ticker trend/exit indicators and GJR-GARCH volatility."""
        from main_orchestrator import GarchVolatilityEstimator
        from trend_indicators import calculate_trend_exit_indicators
        from concurrent.futures import ThreadPoolExecutor

        engines = ctx.engine_context

        telemetry.info("Routing data through Trend & Volatility Engine...")
        garch = (engines.garch_estimator
                 if engines is not None and engines.garch_estimator is not None
                 else GarchVolatilityEstimator())

        trend_vol_indicators = {}

        def _trend_vol_one(ticker):
            if is_cycle_abandoned(ctx):  # pipeline/cycle_abandon.py: wind down
                return ticker, None, None, None
            df_hist = ctx.tech_raw.get(ticker)
            if df_hist is None or df_hist.empty:
                if ctx.progress is not None:
                    ctx.progress.advance_symbol(f"Volatility: {ticker} (no data)")
                return ticker, None, None, None
            try:
                indicators = calculate_trend_exit_indicators(df_hist)
                # ONE GJR-GARCH fit covers both the horizon=1 GARCH_Vol column
                # AND the forecasting step's per-horizon Monte Carlo sigma
                # (10/30/60/90) -- see estimate_gjr_garch_volatility_term_structure's
                # docstring. Threaded through via garch_term_structure below
                # so ForecastingStep never has to refit.
                # The real estimator also reports the fit's Student-t nu (for
                # the measurement-only monte_carlo_t ledger row); a stand-in
                # estimator without estimate_gjr_garch_fit just has no nu.
                garch_nu = None
                if isinstance(garch, GarchVolatilityEstimator):
                    _fit = garch.estimate_gjr_garch_fit(df_hist, horizons=(1, 10, 30, 60, 90))
                    garch_term_structure = _fit["term_structure"] if _fit is not None else None
                    if _fit is not None and _fit.get("fitted") and _fit.get("nu") is not None:
                        garch_nu = float(_fit["nu"])
                else:
                    garch_term_structure = garch.estimate_gjr_garch_volatility_term_structure(
                        df_hist, horizons=(1, 10, 30, 60, 90)
                    )
                # None means there isn't even enough history to measure a
                # historical-stdev fallback (CONSTRAINT #4 -- see the
                # estimator's own docstring). Degrade GARCH_Vol to NaN rather
                # than letting this whole per-ticker step crash on
                # `garch_term_structure[1]` and lose Aroon/Coppock/Chandelier
                # too, none of which depend on GARCH at all.
                vol = garch_term_structure[1] if garch_term_structure is not None else float('nan')
                result = {
                    "Aroon_Oscillator": indicators["Aroon_Oscillator"],
                    "Coppock_Curve": indicators["Coppock_Curve"],
                    "Chandelier_Long": indicators["Chandelier_Long"],
                    "Chandelier_Short": indicators["Chandelier_Short"],
                    "GARCH_Vol": vol,
                }
                if ctx.progress is not None:
                    ctx.progress.advance_symbol(f"Volatility: {ticker}")
                return ticker, result, garch_term_structure, garch_nu
            except Exception as tv_exc:
                telemetry.warning(
                    f"Trend & volatility analysis failed for {ticker}: {tv_exc}. "
                    f"Skipping GARCH/trend metrics for this ticker this cycle."
                )
                if ctx.progress is not None:
                    ctx.progress.advance_symbol(f"Volatility: {ticker} (failed)")
                return ticker, None, None, None

        tv_workers = min(int(getattr(settings, "FORECAST_MAX_CONCURRENCY", 8)), max(1, len(ctx.symbols)))
        if tv_workers <= 1 or len(ctx.symbols) <= 1:
            tv_results = [_trend_vol_one(t) for t in ctx.symbols]
        else:
            with ThreadPoolExecutor(max_workers=tv_workers) as tv_pool:
                tv_results = list(tv_pool.map(_trend_vol_one, ctx.symbols))

        garch_term_structures: dict[str, dict[int, float]] = {}
        garch_nus: dict[str, float] = {}
        for tk, res, term_structure, nu in tv_results:
            if res is not None:
                trend_vol_indicators[tk] = res
            if term_structure is not None:
                garch_term_structures[tk] = term_structure
                if nu is not None:
                    garch_nus[tk] = nu

        ctx.context_extras["trend_vol_indicators"] = trend_vol_indicators
        # Per-ticker {horizon: annualized_vol} GARCH term structure, consumed
        # by ForecastingStep below to avoid refitting GJR-GARCH a second time
        # this cycle for the SAME per-horizon Monte Carlo sigma computation.
        ctx.context_extras["garch_term_structures"] = garch_term_structures
        # Per-ticker Student-t nu of the SAME converged fit (absent when the
        # fit fell back): feeds only the measurement-only monte_carlo_t row.
        ctx.context_extras["garch_nus"] = garch_nus


class _PhaseClock:
    """Wall-clock seconds per named phase of one pipeline step run.

    Measurement only: it never touches the step's data, and its log call
    swallows its own failures (CONSTRAINT #6), so the step's output is
    identical with or without it (``tests/test_processing_step_phase_timings.py``).
    This class is ProcessingStep's clock; ``_StrategyPhaseClock`` reuses its
    timing machinery with StrategyEvalStep's phase names and line format.
    """

    PHASES = ("macro_regime", "technical", "fund_dtos", "fundamental",
              "compile_dashboard", "trend_vol_columns")

    def __init__(self) -> None:
        self.seconds: Dict[str, float] = {}
        self._t0: Dict[str, float] = {}
        self._lock = threading.Lock()

    def start(self, name: str) -> None:
        try:
            t0 = time.perf_counter()
            with self._lock:
                self._t0[name] = t0
        except Exception:  # noqa: BLE001 - measurement never breaks the step
            pass

    def stop(self, name: str) -> None:
        try:
            now = time.perf_counter()
            with self._lock:
                t0 = self._t0.pop(name, None)
                if t0 is not None:
                    self.seconds[name] = self.seconds.get(name, 0.0) + (now - t0)
        except Exception:  # noqa: BLE001 - measurement never breaks the step
            pass

    def close_open(self) -> None:
        """Record every span still open (the step raised mid-phase)."""
        with self._lock:
            names = list(self._t0)
        for name in names:
            self.stop(name)

    def __call__(self, name: str) -> "_PhaseSpan":
        return _PhaseSpan(self, name)

    def log(self, wall_s: float, n_tech: int, n_fund: int) -> None:
        try:
            telemetry.info(
                "Processing phases (%d tech frames, %d fundamentals DTOs, step wall=%.2fs): %s",
                int(n_tech), int(n_fund), float(wall_s),
                " ".join(f"{k}={self.seconds.get(k, 0.0):.2f}s" for k in self.PHASES),
            )
        except Exception as exc:  # noqa: BLE001 - logging only
            telemetry.debug("Processing phase timing log failed: %s", exc)


class _StrategyPhaseClock(_PhaseClock):
    """StrategyEvalStep's phase clock: eight serial buckets plus the feed
    sub-spans nested inside ``feeds``. A phase that never ran (a failure
    before it, or no span for it) is omitted from the line, never shown as
    a fabricated 0.00s (CONSTRAINT #4)."""

    PHASES = ("paper_features", "pre_compute", "pit_snapshot", "feeds",
              "scoring_setup", "aggregate", "per_symbol", "post")
    FEED_PHASES = ("sector_heat", "trends", "fmp_analyst", "fmp_earnings",
                   "fmp_insider", "fmp_sector", "fmp_econ", "attention")

    def __init__(self) -> None:
        super().__init__()
        self.n_scored: Optional[int] = None

    def log(self, wall_s: float) -> None:  # type: ignore[override]
        try:
            with self._lock:
                seconds = dict(self.seconds)
            main = " ".join(f"{k}={seconds[k]:.2f}s" for k in self.PHASES if k in seconds)
            feeds = " ".join(f"{k}={seconds[k]:.2f}s" for k in self.FEED_PHASES if k in seconds)
            scored = f"{int(self.n_scored)} symbols scored" if self.n_scored is not None else "symbols scored n/a"
            body = main + (" | feeds: " + feeds if feeds else "")
            telemetry.info(
                "Strategy phases (%s, step wall=%.2fs; seconds, serial): %s",
                scored, float(wall_s), body,
            )
        except Exception as exc:  # noqa: BLE001 - logging only
            try:
                telemetry.debug("Strategy phase timing log failed: %s", exc)
            except Exception:  # noqa: BLE001
                pass


class _PhaseSpan:
    """``with clock("name"):`` -- records the time even when the phase
    raises, and never swallows the phase's own exception."""

    __slots__ = ("_clock", "_name")

    def __init__(self, clock: _PhaseClock, name: str) -> None:
        self._clock = clock
        self._name = name

    def __enter__(self) -> None:
        self._clock.start(self._name)

    def __exit__(self, *exc) -> bool:
        self._clock.stop(self._name)
        return False


class ProcessingStep(PipelineStep):
    """Processes indicators and creates dashboard_df."""
    name = "processing"
    
    def run(self, ctx: RunContext) -> None:
        """Process indicators and build the dashboard DataFrame."""
        from main_orchestrator import BENCHMARK_SYMBOLS, ProcessingEngine, FundamentalDataDTO

        telemetry.info("Routing data through Computational Core (Processing)...")
        if ctx.progress is not None:
            ctx.progress.start_stage("processing")

        engines = ctx.engine_context
        pe = (engines.processing_engine if engines is not None and engines.processing_engine is not None
              else ProcessingEngine())
        
        # Phase timer (measurement only, 2026-11-25 speed wave): one INFO
        # line per cycle saying where this step's time went, so a slow
        # cycle can be attributed from the log. Never changes a result.
        phases = _PhaseClock()
        step_t0 = time.perf_counter()

        with phases("macro_regime"):
            regime_metrics = pe.process_macro_regime(ctx.macro_dto)
        with phases("technical"):
            tech_metrics = pe.calculate_technical_metrics(ctx.tech_raw, transactions_df=None)
        
        fund_dtos = {}
        phases.start("fund_dtos")
        for ticker, data in ctx.fund_raw.items():
            try:
                if data and 'info' in data:
                    fund_dtos[ticker] = FundamentalDataDTO.from_raw_dict(ticker, data['info'], dividends=data.get('dividends'))
            except Exception as fund_dto_exc:
                telemetry.warning(
                    f"Fundamental DTO construction failed for {ticker}: {fund_dto_exc}. "
                    f"Skipping fundamentals for this ticker this cycle."
                )

        phases.stop("fund_dtos")
        ctx.context_extras["fund_dtos"] = fund_dtos

        realized_vol_60d_map = {
            ticker: metrics.get('Realized_Vol_60D', float('nan'))
            for ticker, metrics in tech_metrics.items()
        }
        with phases("fundamental"):
            fund_metrics = pe.calculate_fundamental_metrics(fund_dtos, realized_vol_60d_map=realized_vol_60d_map)
        
        with phases("compile_dashboard"):
            ctx.dashboard_df = pe.compile_dashboard(tech_metrics, fund_metrics, regime_metrics)
        # tech_raw carries the benchmark (SPY) for RS/beta/HMM, and
        # compile_dashboard() turns every tech_raw key into a row -- drop it
        # unless it is genuinely in the cycle universe.
        ctx.dashboard_df = _drop_benchmark_only_rows(ctx.dashboard_df, ctx.symbols, BENCHMARK_SYMBOLS)

        # Universe-funnel diagnostic (see AsyncDataFetchStep above and
        # docs/known_issues/universe_count_reporting_mismatch.md).
        # compile_dashboard() is a UNION of tech/fund keys, so this stage can
        # only add rows relative to tech_raw/fund_raw individually -- but it
        # can still be smaller than the tracked universe if BOTH tech_raw and
        # fund_raw dropped the same ticker.
        universe_funnel = ctx.context_extras.get("universe_funnel")
        if universe_funnel is not None:
            universe_funnel["dashboard_rows"] = len(ctx.dashboard_df)
            _warn_on_universe_funnel_drop(
                universe_funnel.get("tracked_universe_total", 0),
                universe_funnel["dashboard_rows"],
                "dashboard compilation (tech ∪ fund raw data)",
            )

        trend_vol_indicators = ctx.context_extras.get("trend_vol_indicators", {})
        with phases("trend_vol_columns"):
            _apply_trend_vol_columns(ctx.dashboard_df, trend_vol_indicators)
        phases.log(time.perf_counter() - step_t0, len(ctx.tech_raw or {}), len(fund_dtos))


def _pop_forecast_phase_timings(fe):
    """``(engine_phases, tracker_timings)`` popped from a real engine and its
    tracker; ``({}, {})`` otherwise. Never raises."""
    phases: dict = {}
    tracker_t: dict = {}
    try:
        from forecasting_engine import ForecastingEngine as _FE
        from forecasting.forecast_tracker import ForecastTracker as _FT
        if isinstance(fe, _FE):
            phases = fe.pop_phase_timings() or {}
            tracker = getattr(fe, "_tracker", None)
            if isinstance(tracker, _FT):
                tracker_t = tracker.pop_timings() or {}
    except Exception as exc:  # noqa: BLE001 - measurement only
        telemetry.debug("Forecast phase timings unavailable: %s", exc)
    return phases, tracker_t


def _accepts_ledger_kwargs(fe) -> bool:
    """Whether ``fe.generate_forecast`` takes the backlog-C1 keywords
    (``ledger``/``record_sink``/``forecast_now``). A subclass that overrides
    it with the older signature keeps reading the ledger inline, and the
    step skips the prefetch for it, so nothing is actualized twice."""
    try:
        import inspect
        params = inspect.signature(fe.generate_forecast).parameters
        return all(k in params for k in ("ledger", "record_sink", "forecast_now"))
    except (TypeError, ValueError):
        return False


def _log_forecast_phase_timings(fe, wall_s: float, workers: int) -> None:
    """One INFO line per cycle: where ForecastingStep's time went (seconds
    summed over worker threads; measurement only, never changes a result)."""
    try:
        phases, tracker_t = _pop_forecast_phase_timings(fe)
        if not phases or not phases.get("symbols"):
            return
        sec = phases.get("seconds") or {}
        telemetry.info(
            "Forecasting phases (%d symbols, %d workers, step wall=%.2fs; seconds summed "
            "over workers): total=%.2fs fits=%.2fs cnn_lstm=%.2fs prophet=%.2fs "
            "monte_carlo=%.2fs monte_carlo_t=%.2fs garch_sigma=%.2fs tracker_read=%.2fs tracker_write=%.2fs "
            "tracker_commit=%.2fs (%d commits) tracker_lock_wait=%.2fs (%d contended)",
            int(phases.get("symbols", 0)), int(workers), float(wall_s),
            sec.get("total", 0.0), sec.get("fits", 0.0), sec.get("cnn_lstm", 0.0),
            sec.get("prophet", 0.0), sec.get("monte_carlo", 0.0), sec.get("monte_carlo_t", 0.0),
            sec.get("garch_sigma", 0.0),
            sec.get("tracker_read", 0.0), sec.get("tracker_write", 0.0),
            float(tracker_t.get("commit_s", 0.0)), int(tracker_t.get("commits", 0)),
            float(tracker_t.get("lock_wait_s", 0.0)), int(tracker_t.get("lock_contended", 0)),
        )
    except Exception as exc:  # noqa: BLE001 - logging only
        telemetry.debug("Forecast phase timing log failed: %s", exc)


class ForecastingStep(PipelineStep):
    """Executes multi-horizon forecasting."""
    name = "forecasting"
    
    def run(self, ctx: RunContext) -> None:
        """Run multi-horizon forecasting for each ticker."""
        from main_orchestrator import ForecastingEngine, ForecastTracker
        from concurrent.futures import ThreadPoolExecutor

        telemetry.info("Routing data through Forecasting Engine...")
        if ctx.progress is not None:
            ctx.progress.start_stage("forecasting", symbols_total=len(ctx.dashboard_df))

        engines = ctx.engine_context
        # A ForecastTracker is ALWAYS attached (2026-09 fix) so forecast-
        # coverage recording (record_forecasts/update_actuals) runs every
        # cycle regardless of settings.FORECAST_SKILL_WEIGHTING_ENABLED --
        # see main_orchestrator.py::EngineContext.build's identical comment
        # for the full rationale. The flag itself continues to gate ONLY the
        # skill-weighted ensemble blending read-back inside
        # ForecastingEngine.generate_forecast.
        #
        # The tracker (its DDL + migration PRAGMAs on the forecast ledger) is
        # built only when no engine is injected: an EngineContext engine
        # already carries its own tracker, so constructing one here every
        # cycle was pure overhead.
        if engines is not None and engines.forecasting_engine is not None:
            fe = engines.forecasting_engine
        else:
            fe = ForecastingEngine(tracker=ForecastTracker())
        
        forecast_cols = ['Target_Days', 'ARIMA', 'MC_Target', 'MC_Lower', 'MC_Upper',
                         'Forecast_10', 'Forecast_30', 'Forecast_60', 'Forecast_90',
                         # Prophet's own 30-day point forecast (yhat), set by
                         # generate_forecast only when Prophet produced output;
                         # absent -> NaN via _apply_forecast_columns.
                         'Forecast_30_Prophet',
                         'Forecast_30_Prophet_Lower', 'Forecast_30_Prophet_Upper',
                         # Disclosure flags (CONSTRAINT #4) -- True when EVERY
                         # forecasting model failed to produce output for that
                         # horizon and ForecastingEngine._blend_with_skill had
                         # nothing left to blend but current_price (see
                         # forecasting_engine.py::generate_forecast's own
                         # comment on why that's current_price, not NaN).
                         # Deliberately NOT registered in config.COLUMN_SCHEMA
                         # -- Pandera's DashboardSchema is non-strict, so an
                         # extra column here is fine, and adding it to the
                         # schema would force main.py's advisory path /
                         # report templates to also
                         # populate it, which is out of scope for this change
                         # (see docs/known_issues/forecast_fallback_current_price_disclosure.md).
                         'Forecast_10_Is_Fallback', 'Forecast_30_Is_Fallback',
                         'Forecast_60_Is_Fallback', 'Forecast_90_Is_Fallback',
                         # Forecasting rebuild F4 part 2a: per-horizon Monte-Carlo
                         # p5/p95 bounds from ForecastingEngine.generate_forecast.
                         # Also deliberately kept out of config.COLUMN_SCHEMA so
                         # missing/suppressed bounds stay NaN on dashboard_df
                         # (never 0.0, CONSTRAINT #4).
                         'Forecast_10_Lower', 'Forecast_10_Upper',
                         'Forecast_30_Lower', 'Forecast_30_Upper',
                         'Forecast_60_Lower', 'Forecast_60_Upper',
                         'Forecast_90_Lower', 'Forecast_90_Upper']
        # Forecasting rebuild F3: the gate's "published naive" disclosure
        # columns exist only when the gate drives the published forecast, so
        # the flag-off dashboard keeps exactly its pre-F3 columns.
        if bool(getattr(settings, "FORECAST_NAIVE_GATE_ENABLED", False)):
            forecast_cols += ['Forecast_10_Gated_Naive', 'Forecast_30_Gated_Naive',
                              'Forecast_60_Gated_Naive', 'Forecast_90_Gated_Naive']

        # Synthetic-data cycle (pipeline/synthetic_gate.py): forecast as
        # usual but write nothing durable -- no forecast-ledger actuals or
        # rows, no model-artifact save (generate_forecast's `persist`).
        # The rule-study observe-only pass (_run_rule_study_observe_pass) is
        # compute-only too: those symbols are not universe members.
        persist_forecasts = (not is_cycle_synthetic(ctx)
                             and not ctx.context_extras.get(_RULE_STUDY_OBSERVE_PASS_KEY))

        def _forecast_one(row) -> tuple[str, dict | None]:
            ticker = row['Symbol']
            if is_cycle_abandoned(ctx):  # pipeline/cycle_abandon.py: wind down
                return ticker, None
            price = row['Price']
            # NaN (no price, sw003) is truthy: check positive-finite instead.
            if not (_finite_or_nan_price(price) > 0):
                if ctx.progress is not None:
                    ctx.progress.advance_symbol(f"Forecasting: {ticker} (no price)")
                return ticker, None

            history_df = ctx.tech_raw.get(ticker)
            # Audit f0130: a missing / column-less history frame is "no history"
            # (None), never a KeyError that aborts the step for every symbol.
            history_series = (
                history_df['Close']
                if history_df is not None and 'Close' in getattr(history_df, 'columns', ())
                else None
            )

            try:
                # {horizon: annualized_vol}, fit ONCE by TrendVolatilityStep above
                # (against this same history_df) -- lets generate_forecast give
                # each of the 10/30/60/90-day horizons its OWN mean-reversion
                # -aware sigma without a redundant second GJR-GARCH fit here.
                precomputed_term_structure = ctx.context_extras.get(
                    "garch_term_structures", {}
                ).get(ticker)
                # In ledger mode the pool makes no ledger calls: the reads and
                # update_actuals ran in prefetch_ledger before it, and the
                # record_forecasts writes are buffered for one flush after it.
                # (Backed out 2026-11-24: a per-symbol ForecastTracker.batch()
                # held the tracker lock and an open SQLite write transaction
                # from update_actuals through every horizon's compute,
                # serializing the pool and rolling back scored actuals when a
                # later horizon raised.) Without ledger mode (a fake engine or
                # no tracker) each ledger call still commits on its own.
                # nu of the same fit, only to an engine that takes it (the
                # measurement-only monte_carlo_t row; a fake engine without
                # the keyword just records no such row).
                precomputed_nu = (
                    ctx.context_extras.get("garch_nus", {}).get(ticker)
                    if precomputed_term_structure is not None and accepts_garch_nu else None
                )
                forecasts = fe.generate_forecast(
                    row, price, history_series, history_df=history_df,
                    precomputed_garch_term_structure=precomputed_term_structure,
                    **({"precomputed_garch_nu": precomputed_nu} if precomputed_nu is not None else {}),
                    # Backlog C1: the ledger was read (and actualized) once
                    # before the pool; records are buffered and written in one
                    # commit after it. Only for a real engine with a tracker
                    # (``ledger_mode``); otherwise the engine reads inline.
                    **({"ledger": ledger_snapshots.get(str(ticker).upper()),
                        "record_sink": ledger_records,
                        "forecast_now": ledger_now} if ledger_mode else {}),
                    # Per call, not once per step: a cycle abandoned mid-loop
                    # stops persisting from the next symbol on.
                    persist=persist_forecasts and not is_cycle_abandoned(ctx),
                    # The cycle's store-served bars stand in for the
                    # tracker's own HistoricalStore read (only frames
                    # data_engine tagged as store-served qualify).
                    cycle_bars=history_df,
                )
                if ctx.progress is not None:
                    ctx.progress.advance_symbol(f"Forecasting: {ticker}")
                return ticker, forecasts
            except Exception as ml_err:
                telemetry.warning(f"Forecasting Engine failure for {ticker}: {ml_err}. Reverting to baseline default.")
                mu = float('nan')
                sigma = float('nan')
                if history_series is not None and len(history_series) > 1:
                    from forecasting_engine import clean_log_returns
                    returns = clean_log_returns(history_series)
                    sigma = float(returns.std())
                    # Same drift shrinkage as generate_forecast (finding 12):
                    # the fallback must not extrapolate the trailing trend
                    # the healthy path no longer does.
                    mu = ForecastingEngine.shrink_drift(float(returns.mean()), sigma, len(returns))

                # Target_Days follows the same sector lookup generate_forecast
                # uses (its own "Unknown"/unlisted fallback is 60 days), so the
                # fallback row's MC_Target/_Lower/_Upper horizon matches what a
                # healthy cycle would have reported for this symbol.
                target_days = _fallback_target_days(fe, row)
                # The published Monte Carlo point is the GBM MEDIAN (the 4th
                # value of return_median=True), as in generate_forecast since
                # the 2026-12 forecast review: the mean adds a variance-only
                # upward bias exp(sigma^2 h / 2). The p5/p95 band is kept.
                # A result without a median (e.g. a stub) gives NaN, never
                # the mean in its place (CONSTRAINT #4).
                def _mc_median_band(days: int):
                    _r = fe.run_monte_carlo(price, mu, sigma, days, return_median=True)
                    _med = _r[3] if len(_r) > 3 else float('nan')
                    return _med, _r[1], _r[2]

                mc_30, mc_30_low, mc_30_high = _mc_median_band(30)
                mc_10, mc_10_low, mc_10_high = _mc_median_band(10)
                mc_60, mc_60_low, mc_60_high = _mc_median_band(60)
                mc_90, mc_90_low, mc_90_high = _mc_median_band(90)
                _by_h = {
                    10: (mc_10, mc_10_low, mc_10_high),
                    30: (mc_30, mc_30_low, mc_30_high),
                    60: (mc_60, mc_60_low, mc_60_high),
                    90: (mc_90, mc_90_low, mc_90_high),
                }
                mc_target, mc_low, mc_high = (
                    _by_h[target_days] if target_days in _by_h
                    else _mc_median_band(target_days)
                )
                if ctx.progress is not None:
                    ctx.progress.advance_symbol(f"Forecasting: {ticker} (fallback)")
                fallback_forecasts = {
                    'Target_Days': target_days,
                    # No ARIMA model ran on this path: NaN, never today's
                    # price dressed up as an ARIMA target (CONSTRAINT #4).
                    'ARIMA': float('nan'),
                    'MC_Target': mc_target,
                    'MC_Lower': mc_low,
                    'MC_Upper': mc_high,
                    'Forecast_10': mc_10,
                    'Forecast_30': mc_30,
                    'Forecast_60': mc_60,
                    'Forecast_90': mc_90,
                    # Deliberately no Forecast_30_Prophet_Lower/_Upper here --
                    # these are MC percentiles, not Prophet output, and
                    # writing them under the Prophet name was a mislabeling
                    # bug fixed as part of the forecast-math audit (see
                    # docs/known_issues/forecast_ito_double_correction_and_horizon_units.md).
                    # The full ForecastingEngine blew up (ml_err above) and
                    # this whole row is a coarse single-model Monte Carlo
                    # recovery, not the real ARIMA/HW/Prophet
                    # ensemble -- honestly disclosed as a fallback on every
                    # horizon, same as generate_forecast's own per-horizon
                    # flag above.
                    'Forecast_10_Is_Fallback': True,
                    'Forecast_30_Is_Fallback': True,
                    'Forecast_60_Is_Fallback': True,
                    'Forecast_90_Is_Fallback': True,
                }
                for h, lo, hi in (
                    (10, mc_10_low, mc_10_high),
                    (30, mc_30_low, mc_30_high),
                    (60, mc_60_low, mc_60_high),
                    (90, mc_90_low, mc_90_high),
                ):
                    if lo is not None and math.isfinite(lo) and lo > 0:
                        fallback_forecasts[f'Forecast_{h}_Lower'] = lo
                    if hi is not None and math.isfinite(hi) and hi > 0:
                        fallback_forecasts[f'Forecast_{h}_Upper'] = hi
                return ticker, fallback_forecasts

        workers = max(1, int(getattr(settings, "FORECAST_MAX_CONCURRENCY", 8)))
        rows = ctx.dashboard_df.to_dict('records')
        # Drop timings left over from callers outside this step, so the
        # per-cycle line below covers this step only.
        _pop_forecast_phase_timings(fe)
        _step_t0 = time.perf_counter()
        # Backlog C1 (docs/known_issues/forecast_tracker_lock_contention_2026_11.md):
        # the ledger calls run on this thread, around a ledger-free pool.
        # Phase A+B (prefetch): actualize every persisting symbol, then read
        # its gate stats / band calibration / skill weights, in that order.
        # Phase C (flush, after the pool): the buffered record_forecasts in
        # one commit, only if should_persist(ctx) still holds at write time.
        from forecasting_engine import ForecastingEngine as _RealForecastingEngine
        ledger_mode = (isinstance(fe, _RealForecastingEngine) and getattr(fe, "_tracker", None) is not None
                       and _accepts_ledger_kwargs(fe))
        try:
            import inspect as _inspect
            accepts_garch_nu = "precomputed_garch_nu" in _inspect.signature(fe.generate_forecast).parameters
        except (TypeError, ValueError):
            accepts_garch_nu = False
        ledger_snapshots: dict = {}
        ledger_records: list = []
        ledger_now = datetime.now(timezone.utc)
        _prefetch_s = 0.0
        if ledger_mode:
            _t = time.perf_counter()
            try:
                _persist_now = persist_forecasts and not is_cycle_abandoned(ctx)
                ledger_snapshots = fe.prefetch_ledger(
                    [(r, r.get('Price'), ctx.tech_raw.get(r.get('Symbol')), _persist_now) for r in rows],
                    ledger_now,
                    # Write-time check per symbol: a step timeout during the
                    # serial prefetch must stop the remaining actualization.
                    should_write=lambda: persist_forecasts and not is_cycle_abandoned(ctx),
                )
            except Exception as _pf_exc:  # noqa: BLE001 - the engine reads inline instead
                telemetry.warning("Forecast ledger prefetch failed (%s); reading per symbol.", _pf_exc)
                ledger_snapshots = {}
            _prefetch_s = time.perf_counter() - _t
        if workers == 1 or len(rows) <= 1:
            pairs = [_forecast_one(r) for r in rows]
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(rows))) as pool:
                pairs = list(pool.map(_forecast_one, rows))
        forecast_results = {tk: fc for tk, fc in pairs if fc is not None}
        if ledger_mode:
            _t = time.perf_counter()
            _flush = fe.flush_ledger_records(
                ledger_records, persist=persist_forecasts and should_persist(ctx))
            telemetry.info(
                "Forecast ledger phases: prefetch=%.2fs (%d symbols) flush=%.2fs "
                "(%d records written, %d dropped, %d failed)",
                _prefetch_s, len(ledger_snapshots), time.perf_counter() - _t,
                _flush["written"], _flush["dropped"], _flush["failed"],
            )
            if _flush["dropped"]:
                telemetry.info("Forecast ledger: %d buffered records not written (cycle synthetic, "
                               "abandoned or observe-only).", _flush["dropped"])
        _log_forecast_phase_timings(
            fe, time.perf_counter() - _step_t0, min(workers, max(1, len(rows))),
        )

        # Forecasting rebuild F2: one aggregated line per cycle for the safety
        # guards (per-drop detail is at DEBUG inside the engine).
        _pop_guard_stats = getattr(fe, "pop_guard_stats", None)
        if callable(_pop_guard_stats):
            try:
                _guard_stats = _pop_guard_stats()
                if any(not k.startswith("gate_") and v
                       for k, v in _guard_stats.items()):
                    telemetry.info(
                        "Forecast guards this cycle: %d clamped, %d input-price drops, "
                        "%d symbol-horizons with every model dropped, %d symbols clamped "
                        "on realized sigma (no GARCH sigma), %d symbols with no sigma at "
                        "all (clamp skipped), %d symbols with no price history "
                        "(input check skipped).",
                        _guard_stats.get("dropped_clamp", 0),
                        _guard_stats.get("dropped_input_price", 0),
                        _guard_stats.get("all_dropped_horizons", 0),
                        _guard_stats.get("sigma_realized_fallback", 0),
                        _guard_stats.get("sigma_unavailable", 0),
                        _guard_stats.get("no_reference_close", 0),
                    )
                _gate_total = (_guard_stats.get("gate_naive_horizons", 0)
                               + _guard_stats.get("gate_admitted_horizons", 0))
                if _gate_total:
                    telemetry.info(
                        "Forecast naive gate this cycle (%s): %d symbol-horizons admitted "
                        "at least one model, %d fell back to naive, %d with no usable "
                        "ledger stats.",
                        "LIVE" if getattr(settings, "FORECAST_NAIVE_GATE_ENABLED", False) else "shadow",
                        _guard_stats.get("gate_admitted_horizons", 0),
                        _guard_stats.get("gate_naive_horizons", 0),
                        _guard_stats.get("gate_stats_unavailable", 0),
                    )
            except Exception as _guard_exc:  # noqa: BLE001 - logging only
                telemetry.debug("Forecast guard stats unavailable: %s", _guard_exc)

        # Universe-funnel diagnostic, final stage (see AsyncDataFetchStep /
        # ProcessingStep above and
        # docs/known_issues/universe_count_reporting_mismatch.md).
        # `forecasted_count` counts every ticker that got ANY forecast entry
        # (a real ForecastingEngine result OR its Monte-Carlo fallback on a
        # ForecastingEngine exception) -- `_forecast_one` returns None ONLY
        # when Price was falsy/zero, so `dashboard_rows - forecasted_count`
        # is exactly the count of rows skipped for that reason this cycle.
        universe_funnel = ctx.context_extras.get("universe_funnel")
        if universe_funnel is not None:
            universe_funnel["forecasted_count"] = len(forecast_results)
            universe_funnel["skipped_missing_price_count"] = len(rows) - len(forecast_results)
            _warn_on_universe_funnel_drop(
                len(rows), len(forecast_results), "forecasting (rows with a usable Price)",
            )

        _apply_forecast_columns(ctx.dashboard_df, forecast_results, forecast_cols)


def _fallback_target_days(fe, row) -> int:
    """Target_Days for ForecastingStep's exception fallback: the same
    sector lookup ``ForecastingEngine.generate_forecast`` uses (the engine's
    ``sector_configs`` when present, else ``SECTOR_FORECAST_CONFIGS_FROZEN``),
    with the engine's own 60-day default for an unlisted/"Unknown" sector."""
    configs = getattr(fe, "sector_configs", None)
    if not isinstance(configs, dict):
        from forecasting_engine import SECTOR_FORECAST_CONFIGS_FROZEN
        configs = SECTOR_FORECAST_CONFIGS_FROZEN
    sector = row.get('sector', 'Unknown') if hasattr(row, 'get') else 'Unknown'
    try:
        return int(configs.get(sector, {"days": 60})["days"])
    except (KeyError, TypeError, ValueError):
        return 60


def _apply_forecast_columns(
    dashboard_df: pd.DataFrame, forecast_results: dict, forecast_cols: list,
) -> None:
    """Map ``ForecastingStep``'s per-ticker ``forecast_results`` dict onto
    ``dashboard_df``'s Target_Days/ARIMA/MC_*/Forecast_* columns.

    NaN-fills every column first, then overlays whatever each ticker actually
    produced. A ticker absent from ``forecast_results`` (price was 0/missing,
    so ``_forecast_one`` short-circuited without ever calling the forecasting
    engine) or missing an individual key -- e.g. ``Forecast_30_Prophet_Lower``/
    ``_Upper``, which ``ForecastingEngine.generate_forecast`` only sets when
    Prophet actually produced output for that ticker this cycle -- stays NaN
    for that cell. "Unforecastable"/"Prophet unavailable" must never read as
    "$0.00 target price" (CONSTRAINT #4); a fabricated 0.0 there is
    indistinguishable from a genuinely-computed, near-zero forecast.

    Deliberately a module-level function (same NaN-fill-first pattern as
    ``_apply_sector_heat_factor`` below) so it's testable without going
    through ``ForecastingStep.run()``'s heavy ``main_orchestrator`` import
    chain.
    """
    nan = float("nan")
    for col in forecast_cols:
        dashboard_df[col] = nan
    for col in forecast_cols:
        dashboard_df[col] = dashboard_df['Symbol'].map(
            lambda x: forecast_results.get(x, {}).get(col, nan)
        )


# Realized_Vol_Rank / True_IVR / VRP used to be mapped here too; they were
# options-desk columns (always NaN since step 3d) and left COLUMN_SCHEMA in
# the 2026-09 settings/schema trim (step 4f).
_TREND_VOL_COLUMN_MAP = (
    ('GARCH_Vol', 'GARCH_Vol'),
    ('Aroon Oscillator', 'Aroon_Oscillator'),
    ('Coppock Curve', 'Coppock_Curve'),
    ('Chandelier Exit', 'Chandelier_Long'),
)


def _apply_trend_vol_columns(dashboard_df: pd.DataFrame, trend_vol_indicators: dict) -> None:
    """Map TrendVolatilityStep's per-ticker ``trend_vol_indicators`` dict onto
    ``dashboard_df``'s GARCH/Aroon/Coppock/Chandelier columns.

    NaN-fills every column first, then overlays whatever each ticker actually
    has in ``trend_vol_indicators``. A ticker absent from that dict (its
    ``TrendVolatilityStep._trend_vol_one()`` call failed or was dead-lettered
    this cycle) or missing an individual key stays NaN for that cell --
    "uncomputable" must never read as a computed zero (CONSTRAINT #4); a fabricated 0.0 there is indistinguishable from a
    genuinely-computed, legitimately-zero value.

    Deliberately a module-level function (same pattern as
    ``_apply_sector_heat_factor`` above) so it's testable without going
    through ``ProcessingStep.run()``'s heavy ``main_orchestrator`` import
    chain.
    """
    nan = float("nan")
    for col_key, _ in _TREND_VOL_COLUMN_MAP:
        dashboard_df[col_key] = nan
    for col_key, mapped_key in _TREND_VOL_COLUMN_MAP:
        dashboard_df[col_key] = dashboard_df['Symbol'].map(
            lambda x: trend_vol_indicators.get(x, {}).get(mapped_key, nan)
        )


def _apply_strategy_score_column(dashboard_df: pd.DataFrame, eval_results: dict) -> None:
    """Write each symbol's ``StrategyEngine.evaluate_security()`` "Score" onto
    ``dashboard_df``.

    A symbol that never reached the 'results' stage this cycle (dead-lettered,
    or skipped for a zero/missing price) gets NaN, never a fabricated number
    (CONSTRAINT #4). A genuine score of 0 stays 0.0.

    Until this helper existed the daemon path NaN-filled "Score" as if it were
    advisory-only metadata, so every snapshot carried score=NaN — see
    docs/known_issues/daemon_strategy_score_always_nan.md.
    """
    nan = float("nan")
    dashboard_df['Score'] = pd.to_numeric(
        dashboard_df['Symbol'].map(lambda x: eval_results.get(x, {}).get('Score', nan)),
        errors="coerce",
    ).astype(float)


def _daemon_should_record_ratings(now_utc: datetime) -> bool:
    """Once-per-trading-day cadence for the daemon's symbol-rating writes.

    SYMBOL_RATING_AUTO_DROP_ENABLED counts consecutive BAD *cycles*, so the
    hourly daemon must not record one per run: that would turn "5 cycles"
    into ~5 hours. Operator decision (2026-10-05): one rating cycle per
    trading day. Writes only when the US market is open (holiday-aware, the
    same check the broker step uses) AND no rating cycle exists yet for
    today's America/New_York date. main.py used to record its cycle at ~08:47
    ET, before the open, so while it ran the daemon skipped; since main.py was
    archived (step 5.5), the first in-hours daemon
    cycle records the day's one cycle (a cycle with no rateable rows writes
    nothing, so the next in-hours cycle tries again). Any error means "don't
    write" -- a read failure must never produce a duplicate cycle
    (CONSTRAINT #6). Disclosed limit: the check and the write are not one
    transaction. Daemon cycles are single-flight, so the only overlap is a
    manual standalone ``main_orchestrator.py`` run during market hours, which
    could add a second cycle that day.
    See docs/known_issues/daemon_strategy_score_always_nan.md.
    """
    if not settings.SYMBOL_RATING_ENABLED:
        return False
    try:
        from zoneinfo import ZoneInfo

        from shared.market_hours import is_us_market_open_now
        from rating.symbol_rating_store import SymbolRatingStore

        if not is_us_market_open_now(now_utc):
            telemetry.info("Symbol ratings not recorded this cycle: US market closed.")
            return False
        et = ZoneInfo("America/New_York")
        et_midnight = now_utc.astimezone(et).replace(hour=0, minute=0, second=0, microsecond=0)
        if SymbolRatingStore().has_cycle_since(et_midnight):
            telemetry.info("Symbol ratings not recorded this cycle: already recorded today.")
            return False
        return True
    except Exception as exc:  # noqa: BLE001 -- fail closed: skip the write
        telemetry.warning(f"Symbol-rating cadence check failed; not recording this cycle: {exc}")
        return False


def _record_symbol_ratings(dashboard_df: Optional[pd.DataFrame], cycle_id: str) -> int:
    """Best-effort write of this cycle's per-symbol GOOD/BAD rating
    (``rating.symbol_rating.classify_tier``) to the durable
    ``rating.symbol_rating_store.SymbolRatingStore``.

    A module-level function (same pattern as ``_apply_sector_heat_factor``
    above) so it's testable directly, without
    going through ``StrategyEvalStep.run()``'s heavy import chain. No-ops
    when ``settings.SYMBOL_RATING_ENABLED`` is off or ``dashboard_df`` is
    empty/``None`` -- mirrors the CAP-EVENT AUDIT LOG block's own guard.
    Write failures intentionally propagate (``SymbolRatingStore.record_ratings``'s
    own documented contract) -- the caller (``StrategyEvalStep.run()``) wraps
    this in its own best-effort try/except so a DB hiccup never affects the
    run's own scoring/sizing decisions (CONSTRAINT #6). Returns the number
    of rating rows written (0 when nothing was rateable).
    """
    if not settings.SYMBOL_RATING_ENABLED or dashboard_df is None or dashboard_df.empty:
        return 0

    from rating.symbol_rating import classify_tier
    from rating.symbol_rating_store import SymbolRatingStore

    events = []
    for row in dashboard_df.to_dict('records'):
        # A missing Score/Action Signal means this ticker's strategy
        # evaluation never reached the 'results' stage this cycle
        # (dead-lettered) -- skip it rather than writing a fabricated
        # rating (CONSTRAINT #4).
        _raw_score = row.get("Score")
        _raw_action = row.get("Action Signal")
        if _raw_score is None or (isinstance(_raw_score, float) and pd.isna(_raw_score)):
            continue
        if _raw_action is None or (isinstance(_raw_action, float) and pd.isna(_raw_action)):
            continue
        _score = float(_raw_score)
        # NaN "Robinhood Shares" = the account snapshot was unknown this cycle
        # (StrategyEvalStep writes 0.0 for a measured "not held"). Record the
        # holding as unknown (None), never as a fabricated "not held"
        # (CONSTRAINT #4): auto-drop reads the newest row's holding
        # (docs/known_issues/symbol_rating_unknown_holding_recorded_not_held_2026_11.md).
        _shares = pd.to_numeric(row.get("Robinhood Shares", 0.0), errors="coerce")
        _is_held = None if pd.isna(_shares) else bool(float(_shares) > 0)
        events.append({
            "symbol": row["Symbol"],
            "score": _score,
            "action_signal": str(_raw_action) or None,
            "tier": classify_tier(_score, settings.SYMBOL_RATING_BAD_SCORE_THRESHOLD),
            "is_held": _is_held,
            "cycle_id": cycle_id,
        })
    SymbolRatingStore().record_ratings(events, cycle_id=cycle_id)
    return len(events)


def _apply_symbol_rating_columns(dashboard_df: pd.DataFrame) -> None:
    """Populate the ``config.COLUMN_SCHEMA``-registered
    ``Symbol_Rating_Consecutive_Bad_Cycles`` / ``Symbol_Rating_Excluded``
    columns for every ticker in ``dashboard_df``.

    Defaults ("0 consecutive bad cycles" / ``"No"``) are set FIRST, same
    pattern as ``Attention_Score``'s NaN pre-fill above -- pandera's
    ``config.DashboardSchema`` requires both columns to exist on every row
    regardless of whether the rating store is reachable, and "0"/"No" is
    never a fabricated value here: it's the exact same floor
    ``SymbolRatingStore.get_consecutive_bad_cycles`` itself already returns
    for both "genuinely no bad-cycle streak" AND "store read failed"
    (CONSTRAINT #4 is not violated -- a failed read and "no history" are
    behaviorally identical for this purpose: neither should ever read as
    excluded).

    Deliberately INDEPENDENT of ``settings.SYMBOL_RATING_AUTO_DROP_ENABLED``
    -- these are diagnostic-only columns (HTML report/state snapshot),
    so the operator can see which symbols WOULD be excluded before ever
    opting into the auto-drop behavior. Only ``settings.SYMBOL_RATING_ENABLED``
    (default True) gates whether there's any rating history to read at all.
    """
    dashboard_df['Symbol_Rating_Consecutive_Bad_Cycles'] = 0.0
    dashboard_df['Symbol_Rating_Excluded'] = "No"

    if not settings.SYMBOL_RATING_ENABLED or dashboard_df.empty:
        return

    from rating.symbol_rating_store import SymbolRatingStore

    store = SymbolRatingStore(readonly=True)
    threshold = settings.SYMBOL_RATING_DROP_THRESHOLD_CYCLES

    # Vectorized (F5 fix, docs/module_efficiency_redundancy_audit.md): this
    # used to be a dashboard_df['Symbol'].map(_cycles) closure calling
    # get_consecutive_bad_cycles(symbol) once per ticker -- one SELECT +
    # one session open/close per row, every pipeline cycle, purely for a
    # diagnostic display column. get_consecutive_bad_cycles_bulk() issues
    # exactly ONE query for the whole universe (the same windowed-query
    # technique get_excluded_symbols already used for the real auto-drop
    # decision), matching this function's own docstring, which already
    # promised "0"/no-history and "read failed" are behaviorally identical
    # here -- a missing dict key defaults to 0.0 via fillna, same floor
    # get_consecutive_bad_cycles itself returns for either case.
    symbols_upper = dashboard_df['Symbol'].astype(str).str.upper()
    cycles_by_symbol = store.get_consecutive_bad_cycles_bulk(symbols_upper.unique().tolist())
    dashboard_df['Symbol_Rating_Consecutive_Bad_Cycles'] = (
        symbols_upper.map(cycles_by_symbol).astype(float).fillna(0.0)
    )

    # Vectorized (was dashboard_df.apply(_excluded, axis=1)). NaN shares are
    # handled explicitly below (unknown holding), not by `NaN > 0` being False.
    shares_col = (
        dashboard_df["Robinhood Shares"]
        if "Robinhood Shares" in dashboard_df.columns
        else pd.Series(0.0, index=dashboard_df.index)
    )
    shares_num = pd.to_numeric(shares_col, errors="coerce")
    # NaN shares = the Robinhood snapshot was unknown: the holding is unknown,
    # so the symbol never shows as excluded -- the same fail-open rule as
    # SymbolRatingStore.get_excluded_symbols (B5). A missing column keeps the
    # old "not held" reading (only test frames lack it).
    held_or_unknown = shares_num.isna() | (shares_num > 0)
    cycles = dashboard_df['Symbol_Rating_Consecutive_Bad_Cycles']
    dashboard_df['Symbol_Rating_Excluded'] = np.where(
        held_or_unknown, "No", np.where(cycles >= threshold, "Yes", "No")
    )


def _apply_sector_heat_factor(dashboard_df: pd.DataFrame) -> None:
    """Compute the GDELT-based "Sector Heat Factor" once per distinct SECTOR
    present in ``dashboard_df`` and map it onto every ticker row via its
    ``sector`` column -- NOT one GDELT query per ticker (see
    data/sentiment_sources.py::compute_sector_heat_factors's rate-limit
    framing).

    NaN-fills the column FIRST (same pattern as the Value_Z/Quality_Z/etc
    multifactor writeback and Credibility_Weighted_Sentiment blocks above)
    so every exit path -- disabled gate, empty universe, total failure, or a
    ticker whose sector never got a heat value -- leaves genuinely-missing
    cells NaN rather than a fabricated default (CONSTRAINT #4). Never raises
    (CONSTRAINT #6): a computation failure degrades the whole column back to
    NaN instead of aborting the pipeline.

    Deliberately a module-level function (not inlined in StrategyEvalStep.run)
    so it stays importable/testable without pulling in main_orchestrator's
    heavy top-level import chain -- the only imports here are pd (already a
    module-level import) and a single lazy import of
    data.sentiment_sources.compute_sector_heat_factors. Logs via this
    module's own plain `logger` rather than the `telemetry` proxy used
    elsewhere in this file -- `telemetry.__getattr__` lazily imports
    `main_orchestrator` (and therefore its whole heavy engine chain) on
    first attribute access, which would defeat the point of keeping this
    function's own import footprint light.
    """
    dashboard_df['Sector_Heat_Factor'] = float('nan')
    if not settings.SECTOR_HEAT_ENABLED:
        return
    try:
        from data.sentiment_sources import compute_sector_heat_factors

        if 'sector' not in dashboard_df.columns:
            return
        sectors = sorted({
            str(s).strip() for s in dashboard_df['sector'].dropna().unique()
            if s and str(s).strip() and str(s).strip().lower() != "unknown"
        })
        if not sectors:
            return
        # A wall-clock budget for the GDELT calls (batch review 31, br018):
        # 0, a negative or a non-finite value means no budget.
        try:
            budget = float(getattr(settings, "SECTOR_HEAT_MAX_SECONDS_PER_CYCLE", 0.0) or 0.0)
        except (TypeError, ValueError):
            budget = 0.0
        deadline = (
            time.monotonic() + budget if math.isfinite(budget) and budget > 0 else None
        )
        sector_heat_map = compute_sector_heat_factors(sectors, deadline=deadline)
        if not sector_heat_map:
            return
        dashboard_df['Sector_Heat_Factor'] = dashboard_df['sector'].map(sector_heat_map)
    except Exception as exc:
        logger.warning("Sector Heat Factor computation failed (non-fatal): %s", exc)
        dashboard_df['Sector_Heat_Factor'] = float('nan')


def _apply_google_trends_asvi(dashboard_df: pd.DataFrame, *, now: Optional[datetime] = None) -> None:
    """Compute Google Trends Abnormal Search Volume Index (ASVI) for each ticker.
    
    NaN-fills the column FIRST so every exit path leaves genuinely-missing
    cells NaN rather than a fabricated default. Never raises.

    A term whose stored series is stale (last stitched more than
    ``data.trends_view.stale_after_hours()`` ago, the viewer's own rule) gets
    NaN, not its old value. Downloads that kept failing left some terms
    frozen for 13+ days while the dashboard showed their ASVI as if it were
    current. A term whose age cannot be read is NaN too. ``now`` is naive
    UTC (default: the current time).
    """
    dashboard_df['Google_Trends_ASVI'] = float('nan')
    if not getattr(settings, "GOOGLE_TRENDS_ENABLED", False):
        return
    try:
        from data.trends_store import TrendsStore
        from data.trends_stitcher import ASVICalculator
        from data.trends_view import stale_after_hours
        import time as _time

        if 'Symbol' not in dashboard_df.columns:
            return
        symbols = sorted({
            str(s).strip().upper() for s in dashboard_df['Symbol'].dropna()
            if str(s).strip()
        })
        if not symbols:
            return

        store = TrendsStore(readonly=True)
        asvi_map = {}
        if now is None:
            now = datetime.now(timezone.utc).replace(tzinfo=None)
        stale_after = timedelta(hours=stale_after_hours())
        summary = store.stitched_summary()
        stale_skipped: list[str] = []
        # One bulk read (one connection) for every fresh term, instead of one
        # NullPool connection per symbol. Stale/unknown terms are not read.
        fresh = [
            sym for sym in symbols
            if (summary.get(sym) or {}).get("stitched_at") is not None
            and not (now - summary[sym]["stitched_at"] > stale_after)
        ]
        bulk_rows: dict = store.get_stitched_rows_bulk(fresh) if fresh else {}

        max_seconds = max(0.0, float(settings.GOOGLE_TRENDS_MAX_SECONDS_PER_CYCLE))
        deadline = _time.monotonic() + max_seconds
        budget_exhausted = False

        for sym in symbols:
            if not budget_exhausted and _time.monotonic() >= deadline:
                budget_exhausted = True
                logger.warning(
                    "Google Trends ASVI: cycle time budget (%.0fs) reached; "
                    "remaining symbols served from NaN only this cycle.",
                    max_seconds,
                )

            if budget_exhausted:
                continue

            try:
                stitched_at = (summary.get(sym) or {}).get("stitched_at")
                if stitched_at is None:
                    continue
                if now - stitched_at > stale_after:
                    stale_skipped.append(sym)
                    continue
                stitched_data = bulk_rows.get(sym)
                if stitched_data:
                    dates = [d["date"] for d in stitched_data]
                    values = [float(d["value"]) for d in stitched_data]
                    svi_series = pd.Series(values, index=dates)

                    # Only the last valid value is kept: the tail variant is
                    # bit-identical for it (see ASVICalculator.compute_asvi_tail).
                    asvi_series = ASVICalculator.compute_asvi_tail(svi_series)
                    if not asvi_series.empty:
                        valid_asvi = asvi_series.dropna()
                        if not valid_asvi.empty:
                            asvi_map[sym] = float(valid_asvi.iloc[-1])
            except Exception as e:
                logger.warning("Google Trends ASVI failed for %s: %s", sym, e)

        if stale_skipped:
            logger.info(
                "Google Trends ASVI: %d term(s) left NaN because their stored series is "
                "older than %.0fh: %s",
                len(stale_skipped), stale_after.total_seconds() / 3600.0,
                ", ".join(stale_skipped),
            )
        if asvi_map:
            dashboard_df['Google_Trends_ASVI'] = dashboard_df['Symbol'].str.upper().map(asvi_map)
    except Exception as exc:
        logger.warning("Google Trends ASVI computation failed (non-fatal): %s", exc)
        dashboard_df['Google_Trends_ASVI'] = float('nan')


def _apply_sector_selection(
    dashboard_df: pd.DataFrame,
    may_persist: Optional[Callable[[], bool]] = None,
) -> None:
    """Compute and durably persist each tracked symbol's semantic Related
    Sector Selection ranking (``sector_selection_engine.run_sector_selection``)
    so the webapp's Sector Selection screen (``GET /sector/selection``,
    ``pilots/sector_selection.py``) has something to read.

    Before this function existed, nothing in either orchestrator ever called
    ``run_sector_selection`` -- ``data/sector_correlation_store.py``'s
    ``sector_correlations`` table was never written in production, so the
    screen always rendered its honest-but-permanent "nothing computed yet"
    empty state for every symbol regardless of ``SECTOR_SELECTION_ENABLED``.
    See ``docs/signals/sector_selection.md``.

    No-op (CONSTRAINT #6: never raises, no side effect) when
    ``settings.SECTOR_SELECTION_ENABLED`` is False -- mirrors
    ``run_sector_selection``'s own gate, checked again here so this function
    never even constructs a ``HistoricalStore``/``SectorCorrelationStore``
    when the feature is off.

    Only recomputes a symbol whose most-recently-persisted ``as_of`` isn't
    TODAY's trading day: ``SectorCorrelationStore.record_correlations()``
    appends rows with no de-dup, so calling this every cycle under
    the daemon's interval timer without this check would insert duplicate
    per-sector rows for the same day on every pass. After the first cycle of
    a trading day this degrades to one cheap ``get_latest()`` read per
    symbol and zero SBERT/heat computation.

    Deliberately a module-level function (same pattern as
    ``_apply_sector_heat_factor`` above): stays importable/testable without
    ``main_orchestrator``'s heavy top-level import chain, and logs via this
    module's own plain ``logger`` rather than the ``telemetry`` proxy (whose
    ``__getattr__`` lazily imports ``main_orchestrator`` on first attribute
    access, defeating the light import footprint).

    ``may_persist`` is the write-time gate (``StrategyEvalStep`` passes
    ``lambda: should_persist(ctx)``): checked before any work starts and again
    right before each ``record_correlations`` write, because the cycle can be
    abandoned while the SBERT ranking runs. ``None`` keeps the old behaviour.
    """
    if not settings.SECTOR_SELECTION_ENABLED:
        return
    if dashboard_df is None or dashboard_df.empty or 'Symbol' not in dashboard_df.columns:
        return
    try:
        if may_persist is not None and not may_persist():
            # The ranking is only computed to be persisted; nothing to do.
            return
        from sector_selection_engine import run_sector_selection, _build_correlation_store
        from data.historical_store import HistoricalStore

        symbols = sorted({
            str(s).strip().upper() for s in dashboard_df['Symbol'].dropna()
            if str(s).strip()
        })
        if not symbols:
            return

        correlation_store = _build_correlation_store()
        today = HistoricalStore.resolve_trading_day(datetime.now(timezone.utc))

        stale_targets = []
        for sym in symbols:
            latest = correlation_store.get_latest(sym)
            if not latest or latest[0].get("as_of") != today:
                stale_targets.append(sym)
        if not stale_targets:
            return

        run_sector_selection(
            stale_targets, correlation_store=correlation_store, may_persist=may_persist,
        )
    except Exception as exc:
        logger.warning("Sector Selection computation failed (non-fatal): %s", exc)


# ─────────────────────────────────────────────────────────────────────────────
# Financial Modeling Prep diagnostic feeds
#
# Four writers for the eight FMP columns in config.COLUMN_SCHEMA's "FMP
# DIAGNOSTIC FEEDS" section. All four follow the ``_apply_sector_heat_factor``
# template above EXACTLY, and the ordering discipline is load-bearing:
#
#   1. NaN-fill the columns FIRST, before ANY branch. Every early return --
#      gate off, empty universe, missing column, total failure -- must leave
#      genuinely-missing cells NaN rather than a fabricated default
#      (CONSTRAINT #4), and the only way to guarantee that across every exit
#      path is to write the NaNs before the first `if`.
#   2. Then the settings gate, read via ``getattr(settings, ..., False)``.
#   3. Then a LAZY import of the feed module inside the try block.
#   4. Plain module ``logger``, never the ``telemetry`` proxy -- ``telemetry
#      .__getattr__`` lazily imports ``main_orchestrator`` (and its whole heavy
#      engine chain) on first attribute access, defeating the light import
#      footprint that makes these functions unit-testable in isolation.
#   5. ``except Exception`` that RE-NaNs the columns. Never raises
#      (CONSTRAINT #6): a feed failure degrades the column, not the cycle.
#
# **Diagnostic only, structurally.** No SignalModule reads any of these
# columns, none has a SIGNAL_WEIGHTS entry, and none enters dto_models.py or
# signals/ -- see the COLUMN_SCHEMA section comment for why that is also the
# no-lookahead guarantee mechanism for this whole series.
#
# As of this commit these are COMPLETE, WORKING NO-OPS: every gate defaults
# False, so each function NaN-fills and returns having performed zero I/O.
# The fetch/populate logic lands in wave 1 at the marked TODO in each body.
# ─────────────────────────────────────────────────────────────────────────────

_FMP_ANALYST_COLUMNS = (
    'Analyst_Target_Consensus',
    'Analyst_Target_Upside',
    'Analyst_Grade_Score',
)

_FMP_EARNINGS_COLUMNS = (
    'Days_To_Earnings',
    'Last_EPS_Surprise_Pct',
)

_FMP_INSIDER_COLUMNS = (
    'Insider_Buy_Sell_Ratio',
    'Insider_Purchases_Q',
    'Insider_Sales_Q',
)

_FMP_SECTOR_COLUMNS = (
    'Sector_PE',
    'Sector_1D_Change',
)

_FMP_ECON_CALENDAR_COLUMNS = (
    'Next_Macro_Event',
    'Next_Macro_Event_Date',
)

# Minimum per-feed reservation (seconds) the shared FMP budget tries to
# guarantee each per-symbol diagnostic feed (analyst/earnings/insider) --
# see _fmp_next_feed_deadline's docstring for the full contract.
FMP_FEED_MIN_RESERVATION_SECONDS = 15.0


def _fmp_next_feed_deadline(
    total_deadline: float, min_reservation: float, feeds_left: int
) -> float:
    """Compute ONE FMP per-symbol diagnostic feed's own sub-deadline out of
    the shared per-cycle wall-clock budget (``settings.FMP_MAX_SECONDS_PER_CYCLE``).

    Call this fresh, immediately before each feed runs, with ``feeds_left``
    counting the feed about to run plus every feed still queued behind it
    (3 before analyst, 2 before earnings, 1 before insider). This is the
    single choke point every feed's sub-deadline goes through, so the
    guarantee below applies uniformly -- no feed is special-cased to reuse
    the raw total deadline unprotected, which is what silently starved the
    LAST-queued feed to zero before this fix (an earlier feed's floor claim
    could exhaust the whole remaining budget, and the last feed had no
    floor of its own to fall back on).

    Two regimes, chosen based on whether the remaining budget can actually
    support every still-queued feed getting its floor:

    - **Plenty left** (``remaining >= min_reservation * feeds_left``): this
      feed may take up to its even fair share (``remaining / feeds_left``)
      or the floor, whichever is larger -- but is capped so it can never
      eat into the floor reserved for the feeds still queued behind it
      (``remaining - min_reservation * (feeds_left - 1)``). This is what
      guarantees every later feed still gets at least its own floor.
    - **Budget too small for everyone's floor**: degrades to a plain even
      split (``remaining / feeds_left``) so no single feed can monopolize
      what's left. Both regimes reduce to giving the LAST feed
      (``feeds_left == 1``) 100% of whatever genuinely remains, by
      construction -- there is nothing left to reserve for after it.

    If the shared budget is already fully exhausted by the time this is
    called (``remaining <= 0``), every feed correctly gets a deadline of
    "now" (0 share) -- an honest wall-clock-ceiling-reached degradation
    (CONSTRAINT #6 style), not the unfair zero-while-budget-remains
    starvation this function replaces.
    """
    import time as _time

    remaining = max(0.0, total_deadline - _time.monotonic())
    if feeds_left <= 0:
        return total_deadline
    if remaining >= min_reservation * feeds_left:
        share = min(
            max(remaining / feeds_left, min_reservation),
            remaining - min_reservation * (feeds_left - 1),
        )
    else:
        share = remaining / feeds_left
    return min(_time.monotonic() + share, total_deadline)


#: Per-symbol monotonic time before which an analyst symbol whose last fetch came
#: back empty (while a real row is archived) is not retried. In-process only: a
#: restart simply retries once. Registered in tests/_process_global_caches.py.
_ANALYST_EMPTY_RETRY_AT: dict[str, float] = {}


def _read_final_analyst_snapshots(store: Any, symbols: list[str]) -> dict[str, dict]:
    """Newest archived analyst snapshot per symbol, for the dashboard columns.

    One batched read (``store.analyst_latest_snapshots``) instead of a locked
    ``get_analyst_snapshot`` query per symbol every cycle. Call it AFTER this
    cycle's upserts so it sees them.

    Fail closed (CONSTRAINT #6): a store without the batch method, a batch that
    raises, or one that returns ``{}`` (its failure value, and also what an
    archive with no row for any symbol returns) or a non-dict falls back to the
    per-symbol read for every symbol. A bad batch therefore only costs queries;
    it never drops or invents a consensus. A non-empty batch is trusted: a
    symbol absent from it has no archived row, which is what
    ``get_analyst_snapshot`` returns for it (``{}``, omitted here).
    """
    batch_fn = getattr(store, "analyst_latest_snapshots", None)
    if callable(batch_fn):
        try:
            batch = batch_fn(symbols)
        except Exception as exc:  # noqa: BLE001 -- degrade to the per-symbol path
            logger.warning(
                "FMP analyst feed: batched snapshot read failed (%s); "
                "reading per symbol.", exc,
            )
        else:
            if isinstance(batch, dict) and batch:
                return batch
    out: dict[str, dict] = {}
    for sym in symbols:
        snapshot = store.get_analyst_snapshot(sym)
        if snapshot:
            out[sym] = snapshot
    return out


def _apply_fmp_analyst(dashboard_df: pd.DataFrame, deadline: Optional[float] = None) -> None:
    """Populate the three FMP analyst-consensus columns.

    ``Analyst_Target_Consensus`` (currency), ``Analyst_Target_Upside``
    (percent, consensus vs. current Price), ``Analyst_Grade_Score`` (number).
    Sources: FMP ``/price-target-consensus`` and ``/grades-consensus``, on a
    ``settings.FMP_ANALYST_REFRESH_HOURS`` (24h) cadence so a steady-state
    cycle spends zero requests here.

    **NO POINT-IN-TIME GUARANTEE, and that is enforced structurally rather
    than by convention:** FMP serves only the CURRENT consensus, and price
    targets get revised, so a target read today for a past date is the
    post-revision number and not what the market saw. Nothing may promote
    these columns into ``dto_models.py`` or ``signals/`` until
    ``HistoricalStore.analyst_history`` has accumulated its own real forward
    archive (see that table's DDL comment).

    NaN on every failure path, never 0.0 (CONSTRAINT #4) -- "no analyst
    coverage" and "a consensus target of zero" are different facts. Never
    raises (CONSTRAINT #6).
    """
    for col in _FMP_ANALYST_COLUMNS:
        dashboard_df[col] = float('nan')

    if not getattr(settings, "FMP_ANALYST_ENABLED", False):
        return
    if dashboard_df.empty or 'Symbol' not in dashboard_df.columns:
        return

    try:
        import time as _time

        from data.fmp_feeds_company import fetch_analyst_snapshot
        from data.historical_store import HistoricalStore

        store = HistoricalStore()
        refresh_hours = float(getattr(settings, "FMP_ANALYST_REFRESH_HOURS", 24) or 24)
        raw_budget = getattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", None)
        max_seconds = max(0.0, float(120.0 if raw_budget is None else raw_budget))
        if deadline is None:
            deadline = _time.monotonic() + max_seconds

        symbols = sorted({
            str(s).strip().upper() for s in dashboard_df['Symbol'].dropna()
            if str(s).strip()
        })
        if not symbols:
            return

        now_utc = datetime.now(timezone.utc)
        today_str = now_utc.date().isoformat()
        share_seconds = max(0.0, deadline - _time.monotonic())

        def _fetched_at_utc(status: dict) -> Optional[datetime]:
            """The real fetch instant of the newest row, else (old/unparseable
            row) midnight UTC of its as_of date, else None (never fetched)."""
            raw = status.get("fetched_at")
            try:
                parsed = datetime.fromisoformat(str(raw).strip())
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)
            except (TypeError, ValueError):
                pass
            try:
                return datetime.strptime(
                    str(status.get("as_of"))[:10], "%Y-%m-%d"
                ).replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                return None

        consensus_map: dict[str, float] = {}
        grade_map: dict[str, float] = {}

        # Freshness is the REAL age of the newest row (its fetched_at), not the
        # hours since midnight UTC of its as_of date: with the date rule every
        # symbol turned stale at 00:00 UTC together and the backlog drained
        # over ~9 cycles (docs/known_issues/fmp_analyst_refresh_midnight_stampede_2026_12.md).
        statuses = store.analyst_latest_status(symbols)
        mono_now = _time.monotonic()
        due: list[tuple[float, str]] = []
        for sym in symbols:
            status = statuses.get(sym)
            fetched = _fetched_at_utc(status) if status else None
            if fetched is not None:
                age_hours = (now_utc - fetched).total_seconds() / 3600.0
                if age_hours < -1.0:
                    # Stamped more than an hour in the future (clock step-back or
                    # skew): its real age is unknown, so it is due, never fresh
                    # forever. Under an hour is normal clock jitter.
                    logger.debug("FMP analyst feed: %s fetched_at is %.1f h in the future; "
                                 "treated as due", sym, -age_hours)
                elif age_hours < refresh_hours:
                    continue
            # An empty fetch for a symbol that already has a real row keeps no
            # sentinel (it would shadow the consensus); retry it only after a
            # short in-process back-off instead of every cycle.
            if _ANALYST_EMPTY_RETRY_AT.get(sym, 0.0) > mono_now:
                continue
            # Stalest first; never-fetched symbols lead.
            due.append((fetched.timestamp() if fetched is not None else float("-inf"), sym))
        due.sort()

        for idx, (_stamp, sym) in enumerate(due):
            if _time.monotonic() >= deadline:
                deferred = len(due) - idx
                logger.warning(
                    "FMP analyst feed: analyst share %.0fs of the %.0fs FMP budget "
                    "reached; %d of %d due symbols deferred to the next cycle, "
                    "served from archive/NaN only meanwhile.",
                    share_seconds, max_seconds, deferred, len(due),
                )
                break

            snap = fetch_analyst_snapshot(sym)
            if snap:
                _ANALYST_EMPTY_RETRY_AT.pop(sym, None)
                store.upsert_analyst_snapshot(
                    sym,
                    today_str,
                    target_consensus=snap.get("target_consensus"),
                    target_median=snap.get("target_median"),
                    target_high=snap.get("target_high"),
                    target_low=snap.get("target_low"),
                    grade_score=snap.get("grade_score"),
                    source=snap.get("source", "fmp"),
                    grade_strong_buy=snap.get("grade_strong_buy"),
                    grade_buy=snap.get("grade_buy"),
                    grade_hold=snap.get("grade_hold"),
                    grade_sell=snap.get("grade_sell"),
                    grade_strong_sell=snap.get("grade_strong_sell"),
                    grade_consensus=snap.get("grade_consensus"),
                )
            else:
                # ``{}`` means "no coverage" OR "the fetch failed"
                # (outage, 429, rejected key): fetch_analyst_snapshot
                # cannot tell them apart. A sentinel is the newest row,
                # so it would shadow the last real consensus and stop the
                # retry for a day (CONSTRAINT #4). Write it only when the
                # symbol has no real observation archived: that still
                # stops endless re-fetching for uncovered symbols, while a
                # covered symbol keeps serving its archived consensus and
                # is retried after a short back-off.
                prev = store.get_analyst_snapshot(sym)
                if prev and prev.get("source") != "fmp-no-data":
                    _ANALYST_EMPTY_RETRY_AT[sym] = (
                        _time.monotonic() + refresh_hours * 3600.0 / 4.0
                    )
                    logger.info(
                        "FMP analyst feed: empty fetch for %s (outage or lost coverage); "
                        "no sentinel written, archived consensus kept (retry in %.1f h).",
                        sym, refresh_hours / 4.0,
                    )
                else:
                    store.upsert_analyst_snapshot(
                        sym, today_str, source="fmp-no-data",
                    )

        # One batched read AFTER the upserts above (so it serves this cycle's
        # writes), not a locked query per symbol (batch review 22 br006).
        snapshots = _read_final_analyst_snapshots(store, symbols)
        for sym in symbols:
            snapshot = snapshots.get(sym)
            if not snapshot:
                continue
            tc = snapshot.get("target_consensus")
            if tc is not None:
                consensus_map[sym] = float(tc)
            gs = snapshot.get("grade_score")
            if gs is not None:
                grade_map[sym] = float(gs)

        upper_symbol = dashboard_df['Symbol'].astype(str).str.upper().str.strip()
        dashboard_df['Analyst_Target_Consensus'] = upper_symbol.map(consensus_map)
        dashboard_df['Analyst_Grade_Score'] = upper_symbol.map(grade_map)

        if 'Price' in dashboard_df.columns:
            def _upside(sym: str, price: Any) -> float:
                tc = consensus_map.get(sym)
                if tc is None:
                    return float('nan')
                try:
                    price_f = float(price)
                except (TypeError, ValueError):
                    return float('nan')
                if price_f <= 0:
                    return float('nan')
                return (tc / price_f) - 1.0

            dashboard_df['Analyst_Target_Upside'] = [
                _upside(sym, price)
                for sym, price in zip(upper_symbol, dashboard_df['Price'])
            ]
    except Exception as exc:
        logger.warning("FMP analyst feed failed (non-fatal): %s", exc)
        for col in _FMP_ANALYST_COLUMNS:
            dashboard_df[col] = float('nan')


#: Hours of headroom kept below the paper earnings blackout's freshness limit
#: (``execution/paper_entry_rules.py::EARNINGS_MAX_FETCH_AGE_HOURS``, 72 h)
#: across a closed period: a row must be at most 72 - 12 = 60 h old when the
#: next automatic cycle can run, so that cycle's BUYs read it as fresh even if
#: its own earnings refetch runs late or out of budget.
_EARNINGS_GAP_MARGIN_HOURS = 12.0

#: A closed period shorter than this (the weekday 20:00 -> 04:00 ET night,
#: 8 h) needs no special rule: the stale interval (<= 48 h) plus a night stays
#: well under the limit.
_EARNINGS_LONG_GAP_HOURS = 12.0


def _next_automatic_window_open(now_utc: datetime) -> Tuple[datetime, datetime]:
    """``(end of the current automatic window, start of the next one)`` in UTC.

    The daemon's automatic cycles run in the 04:00-20:00 ET weekday window
    (``shared.market_hours.is_automatic_run_gated``, which has no holiday
    calendar: the daemon also runs on market holidays, so the next window is
    the next weekday, not the next NYSE session). Outside a window the "end"
    is ``now_utc`` itself."""
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    now_et = now_utc.astimezone(et)
    in_window = now_et.weekday() < 5 and 4 <= now_et.hour < 20
    end = (
        now_et.replace(hour=20, minute=0, second=0, microsecond=0) if in_window else now_et
    )
    day = now_et.date()
    if not (now_et.weekday() < 5 and now_et.hour < 4):
        day = day + timedelta(days=1)
    while day.weekday() >= 5:
        day = day + timedelta(days=1)
    nxt = datetime(day.year, day.month, day.day, 4, 0, tzinfo=et)
    return end.astimezone(timezone.utc), nxt.astimezone(timezone.utc)


def _earnings_refetch_hours(
    store: Any,
    symbol: str,
    as_of: str,
    refresh_hours: float,
    now_utc: Optional[datetime] = None,
) -> float:
    """How old (hours) ``symbol``'s stored FMP earnings rows may get before
    :func:`_apply_fmp_earnings` fetches them again (FMP PR 3).

    * A stored event date within ``FMP_EARNINGS_NEAR_EVENT_DAYS`` of ``as_of``
      (either side): ``refresh_hours`` (``FMP_EARNINGS_REFRESH_HOURS``) -- the
      date can still move, and the reported actual lands after the report.
    * Otherwise ``FMP_EARNINGS_STALE_HOURS`` (FMP can reschedule a date) times
      a fixed per-symbol factor in [0.75, 1.0], so a universe fetched in one
      cycle does not come due in one cycle. Never longer than the setting
      (at most 48 h).
    * Before a long closed period (a weekend; a run outside the window): the
      row must be at most ``72 - 12 = 60`` h old when the next automatic window
      opens (the paper earnings blackout reads a row older than
      ``EARNINGS_MAX_FETCH_AGE_HOURS`` = 72 h as unavailable), so once a fetch
      now would satisfy that (from 16:00 ET on a Friday), the allowed age is
      ``60 - hours until that window opens``. A row fetched then needs no second
      fetch before the weekend: its age plus the hours left stays 60 or less.

    A failed read of the stored rows uses ``refresh_hours`` (the old cadence:
    refetching more often is the safe side). Never raises."""
    import zlib

    try:
        near_days = max(0, int(getattr(settings, "FMP_EARNINGS_NEAR_EVENT_DAYS", 2)))
    except (TypeError, ValueError):
        near_days = 2
    try:
        stale_hours = float(getattr(settings, "FMP_EARNINGS_STALE_HOURS", 48))
    except (TypeError, ValueError):
        stale_hours = 48.0
    if not (stale_hours > 0.0):
        stale_hours = refresh_hours
    frac = zlib.crc32(str(symbol).upper().encode("utf-8")) / float(0xFFFFFFFF)
    stale = stale_hours * (0.75 + 0.25 * frac)

    # Long closed period ahead: bound the age at the next window's open.
    try:
        from execution.paper_entry_rules import EARNINGS_MAX_FETCH_AGE_HOURS

        now = now_utc if now_utc is not None else datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        window_end, next_open = _next_automatic_window_open(now)
        gap_h = (next_open - window_end).total_seconds() / 3600.0
        if gap_h > _EARNINGS_LONG_GAP_HOURS:
            budget = float(EARNINGS_MAX_FETCH_AGE_HOURS) - _EARNINGS_GAP_MARGIN_HOURS
            hours_to_open = (next_open - now).total_seconds() / 3600.0
            if hours_to_open <= budget:
                stale = min(stale, budget - hours_to_open)
    except Exception:  # noqa: BLE001 - the plain stale interval still applies
        pass

    try:
        today = datetime.strptime(str(as_of)[:10], "%Y-%m-%d").date()
        lower = (today - timedelta(days=near_days + 1)).isoformat()
        rows = store.get_earnings_events(symbol, after=lower, limit=1)
    except Exception:  # noqa: BLE001 - refetch on the old cadence
        return float(min(refresh_hours, stale))
    if rows:
        try:
            event = datetime.strptime(str(rows[0].get("event_date"))[:10], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return float(min(refresh_hours, stale))
        if abs((event - today).days) <= near_days:
            return float(min(refresh_hours, stale))
    return float(stale)


def _apply_fmp_earnings(dashboard_df: pd.DataFrame, deadline: Optional[float] = None) -> None:
    """Populate the FMP earnings columns.

    ``Days_To_Earnings`` (number) and ``Last_EPS_Surprise_Pct`` (percent) are
    new; the EXISTING ``Earnings_Date`` column is ALSO written when this gate
    is on, making this gate a SECOND writer of it alongside the news-catalyst
    write-back (which reads FMP's earnings calendar via
    ``fetch_next_earnings_any``).
    That column is deliberately shared rather than duplicated -- see
    config.COLUMN_SCHEMA's FMP section.

    **Why a future-dated row is not lookahead.** A scheduled earnings DATE is
    publicly announced in advance, so knowing it is legitimate; knowing the
    RESULT is not. The four rules that keep those apart (each with a test in
    the wave-1 feed module, and restated on the ``earnings_events`` DDL):

      1. A row counts as "actual" IFF ``eps_actual`` is not None. NULL is
         never read as 0.0 -- that would turn an unreported quarter into a
         100% miss (CONSTRAINT #4).
      2. ``Last_EPS_Surprise_Pct`` uses only rows with ``event_date <= as_of``
         AND a non-null actual -- BOTH, so a vendor bug populating an actual
         on a future row cannot slip through the date filter alone.
      3. ``Days_To_Earnings`` / the next date come from ``event_date > as_of``.
         Deliberate. Do not "fix" this later.
      4. The vendor's ``lastUpdated`` is persisted verbatim to make a future
         PIT replay possible -- an IMPERFECT defense, not a guarantee (a
         backfilled actual with a stale stamp defeats it).

    Never raises (CONSTRAINT #6); every failure path leaves NaN.
    """
    for col in _FMP_EARNINGS_COLUMNS:
        dashboard_df[col] = float('nan')

    if not getattr(settings, "FMP_EARNINGS_ENABLED", False):
        return
    if dashboard_df.empty or 'Symbol' not in dashboard_df.columns:
        return

    try:
        import time as _time

        from data.fmp_feeds_company import earnings_fetch_limit, fetch_earnings_rows
        from data.historical_store import HistoricalStore

        store = HistoricalStore()
        fetch_limit = earnings_fetch_limit()
        refresh_hours = float(getattr(settings, "FMP_EARNINGS_REFRESH_HOURS", 12) or 12)
        raw_budget = getattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", None)
        max_seconds = max(0.0, float(120.0 if raw_budget is None else raw_budget))
        if deadline is None:
            deadline = _time.monotonic() + max_seconds

        symbols = sorted({
            str(s).strip().upper() for s in dashboard_df['Symbol'].dropna()
            if str(s).strip()
        })
        if not symbols:
            return

        as_of = datetime.now(timezone.utc).date().isoformat()

        def _hours_since_fetched_at(fetched_at_str: str) -> Optional[float]:
            try:
                fetched_dt = datetime.fromisoformat(str(fetched_at_str))
            except (TypeError, ValueError):
                return None
            if fetched_dt.tzinfo is None:
                now_cmp = datetime.now(timezone.utc).replace(tzinfo=None)
            else:
                now_cmp = datetime.now(timezone.utc)
            return (now_cmp - fetched_dt).total_seconds() / 3600.0

        days_map: dict[str, float] = {}
        surprise_map: dict[str, float] = {}
        next_date_map: dict[str, str] = {}
        budget_exhausted = False

        for sym in symbols:
            if not budget_exhausted and _time.monotonic() >= deadline:
                budget_exhausted = True
                logger.warning(
                    "FMP earnings feed: cycle time budget (%.0fs) reached; "
                    "remaining symbols served from archive/NaN only this cycle.",
                    max_seconds,
                )

            latest_fetched_at = store.latest_earnings_fetched_at(sym)
            age_hours = (
                _hours_since_fetched_at(latest_fetched_at) if latest_fetched_at else None
            )
            # FMP PR 3 refresh rule: near a stored event (the date can move and
            # the actual lands after the report) every FMP_EARNINGS_REFRESH_HOURS,
            # otherwise every FMP_EARNINGS_STALE_HOURS (jittered).
            fresh_enough = age_hours is not None and 0.0 <= age_hours < _earnings_refetch_hours(
                store, sym, as_of, refresh_hours, datetime.now(timezone.utc),
            )

            if not fresh_enough and not budget_exhausted:
                rows = fetch_earnings_rows(sym, strict=True, limit=fetch_limit)
                if rows:
                    store.upsert_earnings_events(rows)
                elif rows is not None:
                    # FMP answered and lists nothing: persist the no-data
                    # sentinel so fresh_enough evaluates True on subsequent
                    # cycles (prevents endlessly re-fetching symbols with no
                    # earnings data).
                    store.mark_earnings_fetched(sym)
                else:
                    # The fetch FAILED (rows is None). Write nothing: a
                    # sentinel here would claim "checked, none listed" for
                    # an unchecked symbol (CONSTRAINT #4), and the paper
                    # path's earnings blackout reads that sentinel as
                    # "allowed". The symbol stays stale, so the blackout
                    # withholds its BUY (fails closed) and the next cycle
                    # retries the fetch.
                    logger.info(
                        "FMP earnings feed: fetch failed for %s; no sentinel written "
                        "(retried next cycle).", sym,
                    )

            # Trailing surprise: rules 1 + 2 -- event_date <= as_of AND a
            # non-null actual, BOTH filters, so a vendor bug populating an
            # actual on a future row cannot slip through the date filter
            # alone. Never treat a null actual as 0.0 (CONSTRAINT #4).
            past_rows = store.get_earnings_events(
                sym, on_or_before=as_of, actuals_only=True, limit=1,
            )
            if past_rows:
                row = past_rows[0]
                eps_actual = row.get("eps_actual")
                eps_estimated = row.get("eps_estimated")
                if eps_actual is not None and eps_estimated not in (None, 0, 0.0):
                    try:
                        surprise_map[sym] = (
                            (float(eps_actual) - float(eps_estimated))
                            / abs(float(eps_estimated))
                        )
                    except (TypeError, ValueError, ZeroDivisionError):
                        pass

            # Next scheduled date: rule 3 -- event_date > as_of. A publicly
            # announced future date is not lookahead; the RESULT would be.
            # prefer_latest_fetch: a date the company moved leaves its old
            # row behind; read the newest fetch's date, not the earliest row.
            future_rows = store.get_earnings_events(
                sym, after=as_of, limit=1, prefer_latest_fetch=True,
            )
            if future_rows:
                row = future_rows[0]
                event_date = row.get("event_date")
                if event_date and not str(event_date).startswith("1900"):
                    next_date_map[sym] = str(event_date)
                    try:
                        d_next = datetime.strptime(str(event_date)[:10], "%Y-%m-%d").date()
                        d_as_of = datetime.strptime(as_of, "%Y-%m-%d").date()
                        days_map[sym] = float((d_next - d_as_of).days)
                    except (TypeError, ValueError):
                        pass

        upper_symbol = dashboard_df['Symbol'].astype(str).str.upper().str.strip()
        dashboard_df['Days_To_Earnings'] = upper_symbol.map(days_map)
        dashboard_df['Last_EPS_Surprise_Pct'] = upper_symbol.map(surprise_map)

        # Rule 4 / the shared-column discipline: only overwrite 'Earnings_Date'
        # for symbols FMP actually covered (a real next-event date) this
        # cycle -- a NaN/absent FMP row must never blank a date the
        # news-catalyst write-back already resolved earlier in this same
        # cycle. If the column doesn't exist yet (unit tests calling this
        # function standalone), there is nothing to preserve or overwrite.
        if next_date_map and 'Earnings_Date' in dashboard_df.columns:
            dashboard_df['Earnings_Date'] = [
                next_date_map.get(sym, current)
                for sym, current in zip(upper_symbol, dashboard_df['Earnings_Date'])
            ]
    except Exception as exc:
        logger.warning("FMP earnings feed failed (non-fatal): %s", exc)
        for col in _FMP_EARNINGS_COLUMNS:
            dashboard_df[col] = float('nan')


def _int_setting(name: str, default: int) -> int:
    """Integer setting where ONLY a missing/invalid value falls back to
    *default*. A legitimate ``0`` stays ``0`` (``int(x or default)`` would turn
    a lag of 0 into the default)."""
    value = getattr(settings, name, None)
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _apply_fmp_insider(dashboard_df: pd.DataFrame, deadline: Optional[float] = None) -> None:
    """Populate the insider diagnostic columns from FMP insider-trading statistics.

    Columns (all from the SAME stored quarter, the latest one usable under the
    lag rule): ``Insider_Purchases_Q`` / ``Insider_Sales_Q`` (open-market
    ``total_purchases`` / ``total_sales`` transaction counts, the real
    buying-versus-selling signal) and ``Insider_Buy_Sell_Ratio`` (FMP's
    acquired/disposed TRANSACTION ratio, which is mostly awards, exercises and
    tax withholding rather than buying versus selling; kept for continuity,
    NaN whenever there are no dispositions).

    Source: ``/insider-trading/statistics``, quarterly aggregates keyed
    ``(symbol, year, quarter)``, on a ``settings.FMP_INSIDER_REFRESH_DAYS``
    (7d) cadence.

    **The leakage trap here is not the date filter.** A quarter's aggregate
    KEEPS CHANGING after the quarter ends, because Form 4s continue to land
    (late filings, amendments) for weeks afterwards. Reading the most recent
    quarter therefore reads a number that did not exist in that form at the
    time. The read applies a minimum-lag filter -- only a quarter that ended
    at least ``settings.FMP_INSIDER_MIN_LAG_DAYS`` (default 45; 0 is a valid
    setting) days ago -- via ``HistoricalStore.get_insider_stats(
    min_lag_days=...)``, which also drops sentinel, junk and future-dated rows.

    That 45 is a conservative judgment call, not a constant derived from any
    SEC rule. A symbol with no sufficiently-lagged quarter gets NaN, never a
    fabricated value. Never raises (CONSTRAINT #6).

    Wall-clock budget: ``settings.FMP_MAX_SECONDS_PER_CYCLE`` bounds the
    NETWORK FETCH loop only (measured via ``time.monotonic()``, matching the
    ``legacy/data/etf_holdings.py`` precedent). Once it is spent the fetch loop
    stops, but EVERY symbol is then filled from the store: a symbol the budget
    did not reach keeps its stored value (an honest, if older, read) and is
    NaN only when nothing usable is stored.
    """
    for col in _FMP_INSIDER_COLUMNS:
        dashboard_df[col] = float('nan')

    if not getattr(settings, "FMP_INSIDER_ENABLED", False):
        return
    if dashboard_df.empty or 'Symbol' not in dashboard_df.columns:
        return

    try:
        import time as _time

        from data.fmp_feeds_market import fetch_insider_stats
        from data.historical_store import HistoricalStore

        symbols = sorted({
            str(s).strip().upper() for s in dashboard_df['Symbol'].dropna()
            if str(s).strip()
        })
        if not symbols:
            return

        store = HistoricalStore()
        # Floor of 1 day: 0 would refetch every tracked symbol every cycle
        # (about 555 requests). None/invalid fall back to the 7-day default.
        refresh_days = max(1, _int_setting("FMP_INSIDER_REFRESH_DAYS", 7))
        min_lag_days = max(0, _int_setting("FMP_INSIDER_MIN_LAG_DAYS", 45))
        max_seconds = float(getattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", 120.0) or 120.0)

        if deadline is None:
            deadline = _time.monotonic() + max_seconds

        # ── Phase 1: budgeted network fetch ─────────────────────────────────
        reached = 0
        for sym in symbols:
            if _time.monotonic() >= deadline:
                logger.warning(
                    "FMP insider feed: wall-clock ceiling (%.0fs) reached "
                    "after fetching %d/%d symbols; the rest are read from "
                    "the stored archive without a refresh this cycle.",
                    max_seconds, reached, len(symbols),
                )
                break
            reached += 1

            # Cadence gate (per symbol, in DAYS -- not the hour-based
            # cadence the analyst/earnings feeds use).
            due = True
            try:
                last_fetched_str = store.latest_insider_fetched_at(sym)
            except Exception:
                last_fetched_str = None
            if last_fetched_str:
                try:
                    last_fetched = datetime.fromisoformat(str(last_fetched_str))
                    if last_fetched.tzinfo is None:
                        last_fetched = last_fetched.replace(tzinfo=timezone.utc)
                    age_days = (
                        datetime.now(timezone.utc) - last_fetched
                    ).total_seconds() / 86400.0
                    due = age_days >= refresh_days
                except Exception:
                    due = True

            if not due:
                continue
            fetched_rows = fetch_insider_stats(sym, strict=True)
            if fetched_rows:
                store.upsert_insider_stats(fetched_rows)
            elif fetched_rows is not None:
                # FMP answered and lists no insider quarters: persist the
                # no-data sentinel so the cadence gate evaluates as fresh
                # on subsequent cycles -- prevents endlessly re-fetching
                # symbols with no insider data.
                store.mark_insider_fetched(sym)
            else:
                # The fetch FAILED (None: an outage, a 429, a rejected
                # key, an unreadable payload). Stamp nothing: a stamp
                # would claim "checked" for an unchecked symbol and
                # suppress retries for FMP_INSIDER_REFRESH_DAYS. Archived
                # rows are still read back below; the next cycle retries.
                logger.info(
                    "FMP insider feed: fetch failed for %s; not stamped "
                    "fetched (retried next cycle).", sym,
                )

        # ── Phase 2: read EVERY symbol back from the store (no budget; a
        # local SQLite read). get_insider_stats(min_lag_days=...) returns real
        # rows only, newest first, lag-filtered, so limit=1 IS the most recent
        # usable quarter. ───────────────────────────────────────────────────
        ratio_map: dict = {}
        purchases_map: dict = {}
        sales_map: dict = {}
        for sym in symbols:
            try:
                usable = store.get_insider_stats(
                    sym, limit=1, min_lag_days=min_lag_days,
                )
            except Exception:
                usable = []
            row = usable[0] if usable else None

            def _num(key: str) -> float:
                value = row.get(key) if row else None
                if value is None:
                    return float('nan')
                try:
                    out = float(value)
                except (TypeError, ValueError):
                    return float('nan')
                return out if out == out and abs(out) != float('inf') else float('nan')

            ratio_map[sym] = _num('acquired_disposed_ratio')
            purchases_map[sym] = _num('total_purchases')
            sales_map[sym] = _num('total_sales')

        _upper = dashboard_df['Symbol'].astype(str).str.upper().str.strip()
        dashboard_df['Insider_Buy_Sell_Ratio'] = _upper.map(ratio_map)
        dashboard_df['Insider_Purchases_Q'] = _upper.map(purchases_map)
        dashboard_df['Insider_Sales_Q'] = _upper.map(sales_map)
    except Exception as exc:
        logger.warning("FMP insider feed failed (non-fatal): %s", exc)
        for col in _FMP_INSIDER_COLUMNS:
            dashboard_df[col] = float('nan')


def _apply_fmp_sector(dashboard_df: pd.DataFrame) -> None:
    """Populate ``Sector_PE`` and ``Sector_1D_Change`` from FMP sector snapshots.

    Sources: ``/sector-pe-snapshot`` and ``/sector-performance-snapshot`` --
    2 requests per CYCLE total for the whole universe, not per symbol, which
    is why this carries its own settings gate separate from the per-symbol
    insider feed. Values are mapped onto every ticker row via its ``sector``
    column, exactly like ``_apply_sector_heat_factor`` above.

    **The one new feed with a real point-in-time story.** Both endpoints are
    DATE-PARAMETERIZED, so a dated request returns that date's figures rather
    than today's; the dated form must ALWAYS be used, and the stored ``date``
    is the source's own snapshot date, never the fetch time. That makes this
    the only plausible future signal candidate of the four -- but it is still
    diagnostic-only in v1, because "could be backtested in principle" is not
    the same as "has accumulated history and has been".

    A symbol whose ``sector`` is missing/unknown, or a sector the snapshot did
    not cover, gets NaN -- never a universe-average stand-in. Never raises
    (CONSTRAINT #6).

    **Cadence gate, and the setting that does not exist.** This feed is
    cycle-wide (2 requests total), so it is gated ONCE per cycle via
    ``HistoricalStore.latest_sector_snapshot_date()`` rather than per symbol.
    There is no dedicated ``FMP_SECTOR_*_REFRESH_*`` setting in this series --
    this function was written by an agent that does not own ``settings.py``
    and is not authorized to add one -- so the cadence used here is a fixed
    "once per calendar day": if the most recent stored snapshot date is not
    TODAY, fetch; otherwise read the archive only. This is a deliberate
    substitute for a missing setting, not a discovered constant, and it should
    be promoted to a real ``FMP_SECTOR_SNAPSHOT_REFRESH_HOURS`` setting if an
    operator ever wants intraday sector-snapshot refreshes.
    """
    for col in _FMP_SECTOR_COLUMNS:
        dashboard_df[col] = float('nan')

    if not getattr(settings, "FMP_SECTOR_SNAPSHOT_ENABLED", False):
        return
    if dashboard_df.empty or 'sector' not in dashboard_df.columns:
        return

    try:
        from datetime import date as _date

        from data.fmp_feeds_market import fetch_sector_snapshot
        from data.historical_store import HistoricalStore

        store = HistoricalStore()
        today_str = _date.today().isoformat()

        # Cadence gate ONCE per cycle (not per symbol) -- see the docstring
        # for why "once per calendar day" rather than a settings-driven
        # refresh window.
        latest_date = store.latest_sector_snapshot_date()
        if latest_date != today_str:
            fetched_rows = fetch_sector_snapshot(today_str)
            if fetched_rows:
                store.upsert_sector_snapshots(fetched_rows)

        snapshot_map = store.get_sector_snapshots(as_of=today_str)
        if not snapshot_map:
            return

        def _to_float(value: Any) -> float:
            if value is None:
                return float('nan')
            try:
                return float(value)
            except (TypeError, ValueError):
                return float('nan')

        pe_by_sector = {
            sector: _to_float(data.get('pe')) for sector, data in snapshot_map.items()
        }
        change_by_sector = {
            sector: _to_float(data.get('change_pct'))
            for sector, data in snapshot_map.items()
        }

        # Exactly the _apply_sector_heat_factor write-back idiom: map the
        # existing 'sector' column through a {sector: value} dict. A symbol
        # whose sector is missing/unknown, or not present in the snapshot,
        # is not a key in either dict and .map() naturally leaves it NaN
        # (CONSTRAINT #4) -- never a universe-average or neighboring-sector
        # stand-in.
        dashboard_df['Sector_PE'] = dashboard_df['sector'].map(pe_by_sector)
        dashboard_df['Sector_1D_Change'] = dashboard_df['sector'].map(change_by_sector)
    except Exception as exc:
        logger.warning("FMP sector snapshot feed failed (non-fatal): %s", exc)
        for col in _FMP_SECTOR_COLUMNS:
            dashboard_df[col] = float('nan')


def _apply_fmp_econ_calendar(dashboard_df: pd.DataFrame) -> None:
    """Populate ``Next_Macro_Event`` and ``Next_Macro_Event_Date`` from FMP economics calendar.

    Source: ``/economic-calendar`` via :func:`data.fmp_feeds_market.fetch_economics_calendar`.
    1 request per CYCLE total (broadcast to all tickers). Diagnostic only,
    never a SignalModule.

    CONSTRAINT #6: Never raises.
    """
    for col in _FMP_ECON_CALENDAR_COLUMNS:
        dashboard_df[col] = float('nan')

    if not getattr(settings, "FMP_ECON_CALENDAR_ENABLED", False):
        return
    if dashboard_df.empty:
        return

    try:
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo
        from data.fmp_feeds_market import fetch_economics_calendar

        # Use US Eastern — FMP economic calendar dates are in ET, not UTC.
        # Using UTC would roll over to "tomorrow" during US evening hours,
        # incorrectly filtering out same-day events.
        today = datetime.now(ZoneInfo("America/New_York")).date()
        today_str = today.isoformat()
        # Bound the request to a 60-day lookahead window. Only the earliest
        # sorted event is ever consumed below, so this is defense-in-depth,
        # not a correctness fix -- FMP's own behavior for an unbounded `to`
        # was never confirmed, and this feed defaults ON, so an explicit cap
        # avoids depending on an unverified vendor default.
        to_date_str = (today + timedelta(days=60)).isoformat()
        # US only (FMP's documented country filter): only US releases are
        # used below, and the unfiltered answer is ~368 KB larger per call.
        events = fetch_economics_calendar(from_date=today_str, to_date=to_date_str, country="US")
        if not events:
            return

        # Filter for upcoming events (date >= today)
        valid_events = []
        for ev in events:
            ev_date = str(ev.get("date") or "")[:10]
            if ev_date >= today_str:
                valid_events.append(ev)

        if not valid_events:
            return

        # Sort ascending by date
        valid_events.sort(key=lambda x: str(x.get("date") or ""))

        # Look for US / High impact events first, falling back to first upcoming event
        us_high = [
            e for e in valid_events
            if str(e.get("country", "")).upper() == "US" and str(e.get("impact", "")).lower() == "high"
        ]
        high_impact = [e for e in valid_events if str(e.get("impact", "")).lower() == "high"]
        selected = us_high[0] if us_high else (high_impact[0] if high_impact else valid_events[0])

        event_name = selected.get("event")
        event_date = selected.get("date")

        if event_name and event_date:
            dashboard_df['Next_Macro_Event'] = str(event_name)
            dashboard_df['Next_Macro_Event_Date'] = str(event_date)[:10]
    except Exception as exc:
        logger.warning("FMP economics calendar feed failed (non-fatal): %s", exc)
        for col in _FMP_ECON_CALENDAR_COLUMNS:
            dashboard_df[col] = float('nan')


def _apply_portfolio_gross_cap(dashboard_df: pd.DataFrame, exclude: Optional[set] = None) -> None:
    """Portfolio-level gross exposure cap (``settings.MAX_PORTFOLIO_GROSS``).

    Scales every name's ``Kelly Target`` uniformly via
    ``sizing.position_sizer.apply_portfolio_gross_cap`` (the sum-of-|weight|
    path, ``cov_matrix=None``) and, for each name whose weight actually
    moved, overrides its guardrail telemetry to ``"portfolio_gross"``.

    Split out of ``StrategyEvalStep.run()`` in step 4d. It used to share a
    ``try`` with the ETF-transmission covariance build, so any failure in
    that ETF code (including an ImportError once the module moved to
    legacy/) would have skipped this live risk limit. It now depends on
    nothing but ``sizing.position_sizer`` and settings.

    ``exclude`` (upper-case symbols) are rows left out of the cap entirely:
    the rule-study observe-only names, which are split off the dashboard
    after ``run_pipeline`` and must never shrink a tradeable name's target.
    Their ``Kelly Target`` is left as it is.

    Failures propagate; the caller logs them. Tested directly in
    ``tests/test_production_steps_portfolio_gross_cap.py``.
    """
    from sizing.position_sizer import apply_portfolio_gross_cap

    excluded = {str(s).strip().upper() for s in (exclude or ())}
    per_name = {
        sym: kt for sym, kt in zip(dashboard_df["Symbol"], dashboard_df["Kelly Target"])
        if str(sym).strip().upper() not in excluded
    }
    cap_result = apply_portfolio_gross_cap(
        per_name, max_gross=settings.MAX_PORTFOLIO_GROSS, cov_matrix=None,
    )
    if cap_result.was_capped:
        telemetry.info(
            "Portfolio gross cap bound this cycle: scale_factor=%.4f "
            "(max_gross=%.2f, method=%s).",
            cap_result.scale_factor, settings.MAX_PORTFOLIO_GROSS, cap_result.method,
        )
        _in_cap = dashboard_df["Symbol"].map(lambda x: x in per_name)
        dashboard_df["Kelly Target"] = dashboard_df["Symbol"].map(
            lambda x: cap_result.scaled_weights.get(x, per_name.get(x, 0.0))
        ).where(_in_cap, dashboard_df["Kelly Target"])
        # Only mark names whose weight actually moved (a 0.0 name is
        # trivially unaffected by a uniform scalar) -- avoids fabricating
        # a "capped" flag on a name that never had exposure to cap.
        _affected = dashboard_df["Symbol"].map(lambda x: x in per_name and abs(per_name.get(x, 0.0)) > 1e-9)
        dashboard_df.loc[_affected, "Sizing_Was_Capped"] = "Yes"
        # The gross scalar is cycle-wide, not one asset's ceiling: it only
        # supplies the label where no per-name binding exists (empty / NaN /
        # cold_start_kelly_cap). A per-name ceiling or `escalation` (plain or the
        # latched `escalation:<per-name>` form) is kept so
        # the escalation streak still sees real per-name caps and the audit
        # table shows escalation while it applies.
        _existing = dashboard_df["Sizing_Binding_Constraint"]
        _no_per_name = _existing.isna() | _existing.astype(str).str.strip().isin(["", "cold_start_kelly_cap", "None", "nan"])
        dashboard_df.loc[_affected & _no_per_name, "Sizing_Binding_Constraint"] = "portfolio_gross"


def _compute_xsec_momentum(
    tech_raw: dict,
    skip_days: int = 22,
    lookback_days: int = 252,
) -> tuple[dict, "pd.Series"]:
    """Single source for both the raw 12-1m cross-sectional momentum returns
    AND their percentile ranks (Finding 15 fix).

    Before this fix, StrategyEvalStep computed the percentile ranks via
    main_orchestrator.compute_xsec_momentum_ranks() and SEPARATELY
    re-derived the raw XSec_12_1M return with its own hand-inlined loop
    using hardcoded -23/-253 iloc offsets -- two independent
    implementations of the exact same Jegadeesh-Titman 12-1m formula that
    could silently diverge if skip_days/lookback_days were ever changed in
    only one of the two places. This helper computes both from ONE pass
    over ``tech_raw`` so ``XSec_12_1M`` and ``XSec_Momentum_Rank`` can never
    disagree about which tickers/returns they're built from.

    Mirrors main_orchestrator.compute_xsec_momentum_ranks()'s exact
    formula, defaults, and insufficient-history exclusion -- duplicated
    here (not imported) because this fix's file scope is deliberately
    restricted to pipeline/production_steps.py.

    NOTE: this formula is actually hand-duplicated a THIRD time, in
    pipeline/advisory_inputs.py::build_context_extras (its own inline copy,
    for the advisory path -- search for ``SKIP_DAYS = 22``). Keep all three
    (main_orchestrator.py::compute_xsec_momentum_ranks, this function, and
    advisory_inputs.build_context_extras) in lockstep if skip_days/lookback_days
    ever change in any one of them. This is no longer just a hand-maintained
    comment: tests/test_xsec_momentum_advisory_parity.py numerically
    cross-checks all three at their shared default constants and will fail
    CI the moment one of them drifts from the other two (tests/test_xsec_
    momentum.py separately covers the first two, including custom
    skip_days/lookback_days).

    Parameters
    ----------
    tech_raw : dict[str, pd.DataFrame]
        OHLCV DataFrames keyed by ticker.
    skip_days : int
        Trading days to skip at the end (default 22 ~= 1 month).
    lookback_days : int
        Total lookback window in trading days (default 252 ~= 12 months).

    Returns
    -------
    tuple[dict[str, float], pd.Series]
        (raw 12-1m returns keyed by ticker, percentile rank Series in
        [0, 1] indexed by ticker). Both share the exact same universe of
        eligible tickers (those with >= lookback_days + skip_days + 1
        valid Close observations).
    """
    returns: dict = {}
    required = lookback_days + skip_days + 1

    for ticker, df in tech_raw.items():
        if df is None or df.empty or "Close" not in df.columns:
            continue
        close = df["Close"].dropna()
        if len(close) < required:
            continue
        p_recent = float(close.iloc[-(skip_days + 1)])   # price at t - skip_days
        p_old = float(close.iloc[-(lookback_days + 1)])  # price at t - lookback_days
        if p_old <= 0:
            continue
        returns[ticker] = p_recent / p_old - 1.0

    if not returns:
        return returns, pd.Series(dtype=float)

    ranks = pd.Series(returns).rank(pct=True, ascending=True)
    return returns, ranks


#: Below this share of priced symbols ranked, the cross-sectional momentum
#: input is treated as collapsed and a WARNING names the likely cause.
XSEC_COLLAPSE_SHARE = 0.5
#: Too few symbols to judge a cross-section (tests, tiny universes).
XSEC_COLLAPSE_MIN_SYMBOLS = 20


def _warn_if_xsec_coverage_collapsed(frames: dict, ranked: dict) -> Optional[str]:
    """WARNING when cross-sectional momentum ranked under half the priced
    symbols (batch-review follow-up, 2026-12-21).

    On 2026-12-07, 12-14 and 12-21 a 400-calendar-day bar window held 274 of
    the 275 closes the 12-1m formula needs, so the rank vanished for nearly
    every symbol on Monday mornings and the only trace was an INFO line
    ("2 xsec ranks"). Ratings flipped and flipped back after the open
    (docs/known_issues/xsec_momentum_short_bar_window_2026_12.md). Returns the
    message it logged, or None. Never raises.
    """
    try:
        from data.bars_window import XSEC_REQUIRED_BARS, serving_lookback_days

        lengths = []
        for df in frames.values():
            if isinstance(df, pd.DataFrame) and not df.empty and "Close" in df.columns:
                lengths.append(int(df["Close"].notna().sum()))
        priced = len(lengths)
        if priced < XSEC_COLLAPSE_MIN_SYMBOLS or len(ranked) >= XSEC_COLLAPSE_SHARE * priced:
            return None
        median_bars = int(np.median(lengths))
        message = (
            f"Cross-sectional momentum ranked only {len(ranked)} of {priced} priced symbols: "
            f"the 12-1m rank needs {XSEC_REQUIRED_BARS} closes and the median symbol has "
            f"{median_bars} (bar window {serving_lookback_days()} calendar days). Its signal "
            "module scores without it this cycle, so ratings near a threshold can flip."
        )
        telemetry.warning(message)
        return message
    except Exception as exc:  # noqa: BLE001 - a diagnostic must never fail the step
        logger.debug("xsec coverage check skipped: %s", exc)
        return None


def _refresh_dynamic_signal_weights(ctx: RunContext, *, persist: bool) -> Optional[dict]:
    """This cycle's dynamic signal-weight decision block (None in ``off``).

    Closes come from this cycle's own ``ctx.tech_raw`` (the bars scoring
    used); the regime from ``ctx.macro_dto``. Never raises.
    """
    try:
        from signals.dynamic_weights import closes_from_tech_raw, refresh_daily_decision

        return refresh_daily_decision(
            closes_from_tech_raw(getattr(ctx, "tech_raw", None)),
            market_regime=getattr(ctx.macro_dto, "market_regime", ""),
            persist=persist,
        )
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        telemetry.warning("Dynamic signal weights unavailable this cycle (non-fatal): %s", exc)
        return None


def _module_score_rows(vectorized_results: Optional[dict],
                       dropped: Optional[Dict[str, Dict[str, Any]]] = None) -> list:
    """``[(ticker, module, raw score)]`` for every finite per-module score in
    this cycle's vectorized results: what the ``signal_module_scores_daily``
    panel records and what the signal-module paper sleeves rank on.

    A module whose pre_compute was skipped (operator-disabled) has only
    neutral placeholder outputs this cycle: it is left out (an honest gap)
    rather than recorded as a day of fabricated 0.0 scores. Likewise a single
    output the module itself marks as its missing-input placeholder
    (``SignalModule.is_missing_input``: e.g. lgbm_ranker's neutral 0.5 rank,
    a cross-sectional rank that was unavailable) is left out, while a real
    0.0 score is kept; the dynamic-weights IC must not rank placeholders
    (docs/known_issues/ic_panel_placeholder_scores_2026_11.md). A hook that
    raises drops that row too (never record a value we could not vouch for).
    Never raises.

    ``dropped`` (optional, filled in place) gets, per module, why its rows
    were left out: ``{"skipped": bool, "placeholder": n, "hook_failed": n,
    "nonfinite": n, "explanations": {text: n}}`` -- read by
    ``_module_unscored_reasons`` so a module with no rows says why.
    """
    def _drop(module: str, kind: str, explanation: Any = None) -> None:
        if dropped is None:
            return
        d = dropped.setdefault(module, {"skipped": False, "placeholder": 0, "hook_failed": 0,
                                        "nonfinite": 0, "explanations": {}})
        if kind == "skipped":
            d["skipped"] = True
            return
        d[kind] += 1
        if kind == "placeholder":
            text = str(explanation or "").strip().splitlines()
            key = text[0] if text else ""
            d["explanations"][key] = d["explanations"].get(key, 0) + 1

    try:
        from signals.registry import global_registry
        skipped_modules = set(getattr(global_registry, "last_pre_compute_skipped", ()) or ())
        modules = global_registry.get_all()
    except Exception:  # noqa: BLE001 -- telemetry only
        skipped_modules = set()
        modules = {}
    rows = []
    hook_failures: Dict[str, str] = {}
    try:
        for ticker, result in (vectorized_results or {}).items():
            outputs = result[4] if isinstance(result, tuple) and len(result) > 4 else {}
            for module, out in (outputs or {}).items():
                if str(module) in skipped_modules:
                    _drop(str(module), "skipped")
                    continue
                score = getattr(out, "score", None)
                if not _finite_number(score):
                    _drop(str(module), "nonfinite")
                    continue
                signal_module = modules.get(str(module))
                if signal_module is not None:
                    try:
                        if signal_module.is_missing_input(str(ticker), out):
                            _drop(str(module), "placeholder", getattr(out, "explanation", ""))
                            continue
                    except Exception as exc:  # noqa: BLE001 -- drop the row, keep the cycle
                        hook_failures.setdefault(str(module), str(exc))
                        _drop(str(module), "hook_failed")
                        continue
                rows.append((str(ticker), str(module), float(score)))
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        telemetry.warning("Per-module score extraction failed (non-fatal): %s", exc)
        return []
    if hook_failures:
        telemetry.warning(
            "Per-module score rows dropped: is_missing_input raised for %s (non-fatal)",
            hook_failures,
        )
    return rows


def _module_unscored_reasons(dropped: Mapping[str, Mapping[str, Any]],
                             scored_modules: Iterable[str]) -> Dict[str, str]:
    """``{module: reason}`` for every module that produced outputs this cycle
    but no recordable score: why it has no rows (pre_compute skipped or
    raised, every output its own missing-input placeholder -- with the
    module's ``unscored_reason()`` or its placeholder text --, the
    missing-input hook raised, or no finite score). Never raises."""
    out: Dict[str, str] = {}
    try:
        from signals.registry import global_registry
        modules = global_registry.get_all()
        failed = set(getattr(global_registry, "last_pre_compute_failed", ()) or ())
        skipped = set(getattr(global_registry, "last_pre_compute_skipped", ()) or ())
    except Exception:  # noqa: BLE001 -- telemetry only
        modules, failed, skipped = {}, set(), set()
    scored = set(scored_modules)
    dropped = dict(dropped or {})
    # A module whose pre_compute was skipped or raised may have no outputs at
    # all (the vectorized path leaves a failed module out): still say why.
    for module in skipped | failed:
        dropped.setdefault(str(module), {"skipped": True})
    for module, d in sorted(dropped.items()):
        if module in scored:
            continue
        try:
            if d.get("skipped"):
                out[module] = ("pre_compute raised this cycle" if module in failed
                               else "operator-disabled (DISABLED_SIGNAL_MODULES)")
                continue
            n_ph = int(d.get("placeholder") or 0)
            n_hook = int(d.get("hook_failed") or 0)
            n_nan = int(d.get("nonfinite") or 0)
            total = n_ph + n_hook + n_nan
            parts = []
            if n_ph:
                why = None
                mod = modules.get(module)
                if mod is not None:
                    try:
                        why = mod.unscored_reason()
                    except Exception:  # noqa: BLE001 -- fall back to the text
                        why = None
                if not why:
                    texts = d.get("explanations") or {}
                    top = max(texts.items(), key=lambda kv: (kv[1], kv[0]))[0] if texts else ""
                    why = f"'{top}'" if top else "no reason text"
                parts.append(f"{n_ph} of {total} outputs were missing-input placeholders: {why}")
            if n_hook:
                parts.append(f"{n_hook} dropped because is_missing_input raised")
            if n_nan:
                parts.append(f"{n_nan} non-finite scores")
            if parts:
                out[module] = "; ".join(parts)
        except Exception:  # noqa: BLE001 -- one module's reason never blocks the rest
            continue
    return out


def _publish_module_scores(ctx: "RunContext", vectorized_results: Optional[dict]) -> None:
    """Expose this cycle's raw per-module scores on ctx (and the frame's
    attrs, which RunPipelineStep lifts into the outer context) for
    ModuleSleeveStep. Nothing is attached when there are none (the per-ticker
    fallback path, an empty universe): the sleeves then report "no scores",
    never a guess. A module that produced outputs but no recordable score
    gets its reason under ``"unscored"`` (``_module_unscored_reasons``), which
    the sleeves report as their skip reason. Never raises."""
    try:
        dropped: Dict[str, Dict[str, Any]] = {}
        rows = _module_score_rows(vectorized_results, dropped)
        if not rows:
            return
        scores: Dict[str, Dict[str, float]] = {}
        for ticker, module, score in rows:
            scores.setdefault(module, {})[str(ticker).upper()] = score
        payload = {"as_of": datetime.now(timezone.utc).isoformat(), "scores": scores}
        unscored = _module_unscored_reasons(dropped, scores)
        if unscored:
            payload["unscored"] = unscored
        ctx.context_extras[_SIGNAL_MODULE_SCORES_KEY] = payload
        df = getattr(ctx, "dashboard_df", None)
        if df is not None:
            df.attrs[_SIGNAL_MODULE_SCORES_KEY] = payload
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        telemetry.warning("Per-module scores not published (non-fatal): %s", exc)


def _publish_dynamic_signal_weights(
    ctx: RunContext,
    aggregator: Any,
    decision: Optional[dict],
    *,
    vectorized_results: Optional[dict],
    write_panel: bool,
) -> None:
    """Attach ``signal_weights_used`` / ``dynamic_signal_weights`` for the
    snapshot and write today's raw score panel row. Never raises."""
    try:
        used = getattr(aggregator, "last_effective_weights", None)
        if used is None:
            from signals.dynamic_weights import resolve_effective_weights

            used, _ = resolve_effective_weights(getattr(ctx.macro_dto, "market_regime", ""))
        used = {str(k): float(v) for k, v in (used or {}).items() if _finite_number(v)}
        ctx.context_extras[_SIGNAL_WEIGHTS_USED_KEY] = used
        ctx.context_extras[_DYNAMIC_SIGNAL_WEIGHTS_KEY] = decision
        try:
            ctx.dashboard_df.attrs[_SIGNAL_WEIGHTS_USED_KEY] = used
            ctx.dashboard_df.attrs[_DYNAMIC_SIGNAL_WEIGHTS_KEY] = decision
        except Exception:  # noqa: BLE001 -- telemetry only
            pass
    except Exception as exc:  # noqa: BLE001
        telemetry.warning("signal_weights_used not recorded (non-fatal): %s", exc)
    if not write_panel or not vectorized_results:
        return
    try:
        from shared.market_hours import et_session_date
        from signals.dynamic_weights import is_trading_day

        now = datetime.now(timezone.utc)
        day = et_session_date(now)
        if not is_trading_day(day):
            return
        rows = _module_score_rows(vectorized_results)
        if not rows:
            return
        from data.signal_score_panel_store import SignalScorePanelStore

        inserted = SignalScorePanelStore().write_day(day, rows, run_id=now.isoformat())
        telemetry.info("Signal score panel: %d row(s) written for %s", inserted, day.isoformat())
    except Exception as exc:  # noqa: BLE001 -- observability write never blocks a cycle
        telemetry.warning("Signal score panel write failed (non-fatal): %s", exc)


def map_in_copied_contexts(pool: Any, fn: Any, items: List[Any]) -> Any:
    """``pool.map(fn, items)`` with each job run in its own copy of the
    CALLING thread's context, so context variables set for the cycle (the quote
    reuse window, data.market_data.cycle_quote_reuse) reach the pool's workers.

    The copies are taken here, on the submitting thread: calling
    ``copy_context()`` inside the job would copy the worker's own, empty
    context. One copy per job, because one ``Context`` cannot be entered by two
    threads at once."""
    contexts = [contextvars.copy_context() for _ in items]
    return pool.map(lambda c, item: c.run(fn, item), contexts, items)


_STRATEGY_CLOCK: "contextvars.ContextVar[Optional[_StrategyPhaseClock]]" = contextvars.ContextVar(
    "strategy_phase_clock", default=None,
)


def _current_strategy_clock() -> "_StrategyPhaseClock":
    """The running ``StrategyEvalStep.run``'s clock (a throwaway one when
    the body runs without the decorator, so spans are always safe)."""
    clock = _STRATEGY_CLOCK.get()
    return clock if clock is not None else _StrategyPhaseClock()


def _strategy_phase_timed(fn):
    """Give ``fn`` a ``_StrategyPhaseClock`` and log its ONE "Strategy phases"
    INFO line per call, from a ``finally`` so a step that raises midway still
    logs the phases it finished. Measurement only: the clock and the log can
    never raise out of here (CONSTRAINT #6), so ``fn``'s result and exception
    flow are exactly what they were without it."""
    import functools

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        clock = _StrategyPhaseClock()
        try:
            step_t0: Optional[float] = time.perf_counter()
        except Exception:  # noqa: BLE001 - measurement never breaks the step
            step_t0 = None
        token = _STRATEGY_CLOCK.set(clock)
        try:
            return fn(*args, **kwargs)
        finally:
            _STRATEGY_CLOCK.reset(token)
            try:
                clock.close_open()
                wall = (time.perf_counter() - step_t0) if step_t0 is not None else float("nan")
                clock.log(wall)
            except Exception:  # noqa: BLE001 - logging only
                pass

    return _wrapped


def _in_sizing_cycle_cache(fn):
    """Run ``fn`` inside ``sizing.kelly.sizing_cycle_cache()``: one closed-trades
    read (and one Kelly bootstrap) per cycle instead of one per symbol
    (codebase review 2026-11-22)."""
    import functools

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        from sizing.kelly import sizing_cycle_cache
        with sizing_cycle_cache():
            return fn(*args, **kwargs)

    return _wrapped


class StrategyEvalStep(PipelineStep):
    """Evaluates strategy and overlaying advisory logic."""
    name = "strategy"
    
    @_in_sizing_cycle_cache
    @_strategy_phase_timed
    def run(self, ctx: RunContext) -> None:
        """Evaluate the strategy and apply the holding-aware advisory overlay."""
        # Phase timer (measurement only): the ``_strategy_phase_timed``
        # decorator owns the clock and logs its one line; the body only adds
        # spans. See ``_StrategyPhaseClock``.
        clock = _current_strategy_clock()
        from main_orchestrator import StrategyEngine, EvaluationEngine, MarketBarDTO, FundamentalDataDTO, global_registry, SignalContext, DualMomentumAllocator

        telemetry.info("Routing data through Strategy and Evaluation Engines...")
        if ctx.progress is not None:
            ctx.progress.start_stage("strategy", symbols_total=len(ctx.dashboard_df))

        # Synthetic-data gate (pipeline/synthetic_gate.py): on a MockDataEngine
        # cycle every scoring/sizing step below still runs; only this step's
        # durable/outward writes are skipped -- the PIT feature snapshot,
        # dead_letter.json, the cap-audit and symbol-rating rows and the
        # sizing-cap alert.
        synthetic = is_cycle_synthetic(ctx)

        def _writes_blocked() -> bool:
            # Synthetic (fixed for the cycle) OR abandoned (can turn on at any
            # moment if the outer RunPipelineStep timed out): checked at each
            # write below, not once here (pipeline/cycle_abandon.py).
            return synthetic or is_cycle_abandoned(ctx)

        # Populate the six paper_* ML-inference features on ctx.dashboard_df
        # as early as possible in this step -- BEFORE both of this cycle's
        # real consumers: (1) global_registry.run_pre_compute() below, which
        # reaches signals/lgbm_ranker.py::LGBMRankerSignal.pre_compute ->
        # build_pit_feature_matrix(universe_df=ctx.dashboard_df, ...) directly,
        # and (2) the PIT snapshot's `pit_df = ctx.dashboard_df.copy()`
        # further down, which would otherwise snapshot a copy taken before
        # these columns existed. Previously this call sat AFTER both
        # consumers (and inside settings.PIT_CAPTURE_ENABLED, a flag that
        # only controls whether today's PIT snapshot is written to disk for
        # future retrains -- see that field's own settings.py description --
        # and has nothing to do with live inference), making it a pure
        # train/serve-skew no-op: the columns it wrote were never read by
        # anything (CONSTRAINT #4). Dead-lettered (CONSTRAINT #6): a failure
        # here logs and never aborts the pipeline.
        pit_as_of = pd.Timestamp(datetime.now(timezone.utc)).normalize()
        with clock("paper_features"):
            try:
                from ml.training_data import populate_live_paper_features
                populate_live_paper_features(ctx.dashboard_df, pit_as_of)
            except Exception as exc:
                telemetry.warning(f"Failed to populate live paper features: {exc}")

        engines = ctx.engine_context
        se = (engines.strategy_engine if engines is not None and engines.strategy_engine is not None
              else StrategyEngine())
        ee = (engines.evaluation_engine if engines is not None and engines.evaluation_engine is not None
              else EvaluationEngine())

        ctx.dashboard_df['XSec_12_1M'] = float('nan')
        ctx.dashboard_df['XSec_Momentum_Rank'] = float('nan')

        # Finding 15: raw returns and percentile ranks are now sourced from
        # ONE helper (_compute_xsec_momentum) instead of two independent
        # formula implementations that could silently diverge.
        # Ranked over the cycle universe only (as main.py's cross-section was): tech_raw
        # also holds the benchmark, which must not shift every symbol's rank.
        _xsec_frames = {t: ctx.tech_raw[t] for t in ctx.symbols if t in ctx.tech_raw}
        xsec_return_dict, xsec_rank_series = _compute_xsec_momentum(_xsec_frames)
        _warn_if_xsec_coverage_collapsed(_xsec_frames, xsec_return_dict)

        ctx.dashboard_df['XSec_12_1M'] = ctx.dashboard_df['Symbol'].map(xsec_return_dict)
        ctx.dashboard_df['XSec_Momentum_Rank'] = ctx.dashboard_df['Symbol'].map(xsec_rank_series)

        stub_bar = MarketBarDTO(datetime.now(), "__UNIVERSE__", 100.0, 100.0, 100.0, 100.0, 0)
        # Universe stub: no ticker's fundamentals (pre_compute reads the
        # universe frame, never this), so every field is "not reported".
        stub_fund = FundamentalDataDTO.unavailable("__UNIVERSE__")
        shared_context = SignalContext(
            bar=stub_bar,
            fundamentals=stub_fund,
            macro=ctx.macro_dto,
        )

        with clock("pre_compute"):
            try:
                from ml.meta_bootstrap import bootstrap_meta_registry
                bootstrap_meta_registry()
            except Exception as meta_exc:
                telemetry.warning("Meta-labeler bootstrap failed (%s); continuing.", meta_exc)

            global_registry.run_pre_compute(ctx.dashboard_df, shared_context)
        ctx.context_extras["shared_context"] = shared_context

        # PIT snapshot capture. Skipped on a synthetic cycle: the store keeps
        # ONE file per day (features_<YYYYMMDD>.parquet), so a Mock cycle
        # would overwrite today's real snapshot that ML retraining reads.
        if settings.PIT_CAPTURE_ENABLED and _writes_blocked():
            telemetry.info("PIT snapshot not written: synthetic-data or abandoned cycle.")
        elif settings.PIT_CAPTURE_ENABLED:
            with clock("pit_snapshot"):
                try:
                    from ml.feature_engineering import build_pit_feature_matrix
                    from ml.data.store import PITFeatureStore

                    # pit_as_of/populate_live_paper_features already ran at the top
                    # of this step's run() (before run_pre_compute() and before
                    # this copy is taken) -- reusing the same timestamp here keeps
                    # the written PIT snapshot's as_of_date consistent with what
                    # the paper_* features were computed against.
                    pit_df = ctx.dashboard_df.copy()
                    if 'Symbol' in pit_df.columns:
                        pit_df = pit_df.set_index('Symbol')
                    pit_vix = getattr(ctx.macro_dto, 'vix_value', None)

                    pit_feat = build_pit_feature_matrix(
                        pit_df, as_of_date=pit_as_of, macro_vix=pit_vix,
                    )
                    pit_feat = pit_feat.copy()
                    pit_feat.attrs = {}
                    PITFeatureStore().write(pit_as_of, pit_feat)
                except Exception as pit_exc:
                    telemetry.warning("PIT snapshot capture failed (non-fatal): %s", pit_exc)

        for col in ('Value_Z', 'Quality_Z', 'LowVol_Z', 'Size_Z', 'Multifactor_Composite'):
            ctx.dashboard_df[col] = float('nan')
        for col in ('Value_Z', 'Quality_Z', 'LowVol_Z', 'Size_Z', 'Multifactor_Composite'):
            ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(
                lambda x: shared_context.multifactor_scores.get(x, {}).get(col, float('nan'))
                if shared_context.multifactor_scores else float('nan')
            )

        ctx.dashboard_df['News_Sentiment'] = float('nan')
        ctx.dashboard_df['Earnings_Date'] = ""
        if shared_context.news_sentiment_scores:
            ctx.dashboard_df['News_Sentiment'] = ctx.dashboard_df['Symbol'].map(
                lambda x: shared_context.news_sentiment_scores.get(str(x).upper(), float('nan'))
            )
        if shared_context.earnings_dates:
            ctx.dashboard_df['Earnings_Date'] = ctx.dashboard_df['Symbol'].map(
                lambda x: shared_context.earnings_dates.get(str(x).upper(), "")
            )

        # Sentiment Pipeline Phase 4 -- multi-source credibility-weighted
        # aggregate, keyed by symbol with keys "credibility_weighted_sentiment"
        # (-> Credibility_Weighted_Sentiment), "bot_activity_ratio"
        # (-> Bot_Activity_Ratio), "aggregated_source_credibility"
        # (-> Aggregated_Source_Credibility). NaN when no multi-source social
        # documents exist for a symbol this trading day (distinct from
        # News_Sentiment, which is news-headline-only) -- same write-back
        # pattern as the Value_Z/etc multifactor columns above.
        _SENTIMENT_CREDIBILITY_COLS = {
            'Credibility_Weighted_Sentiment': 'credibility_weighted_sentiment',
            'Bot_Activity_Ratio': 'bot_activity_ratio',
            'Aggregated_Source_Credibility': 'aggregated_source_credibility',
        }
        for col in _SENTIMENT_CREDIBILITY_COLS:
            ctx.dashboard_df[col] = float('nan')
        for col, context_key in _SENTIMENT_CREDIBILITY_COLS.items():
            ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(
                lambda x: shared_context.sentiment_credibility_scores.get(str(x).upper(), {}).get(
                    context_key, float('nan')
                )
                if shared_context.sentiment_credibility_scores else float('nan')
            )

        ctx.dashboard_df['Correlation_Cluster'] = float('nan')

        # Sector Heat Factor (GDELT article-volume attention proxy, PR #416
        # scaffolding + this follow-on branch) -- one GDELT query per
        # distinct sector present this cycle, Gaussian-smoothed, mapped onto
        # every ticker row via its `sector` column. NaN-filled (never
        # fabricated -- CONSTRAINT #4) when settings.SECTOR_HEAT_ENABLED is
        # False (byte-identical to the prior placeholder behavior), on any
        # computation failure, or for a sector the GDELT query didn't cover.
        # See data/sentiment_sources.py::compute_sector_heat_factors and
        # docs/signals/sector_heat_factor.md.
        # Phase clock: ``feeds`` spans this whole block through the attention
        # score (start/stop rather than ``with``: ~100 lines of block would
        # re-indent into an unreviewable diff; ``close_open`` records it if
        # a feed raises). Its sub-spans below are nested inside it.
        clock.start("feeds")
        with clock("sector_heat"):
            _apply_sector_heat_factor(ctx.dashboard_df)

        # Google Trends Abnormal Search Volume Index (ASVI)
        with clock("trends"):
            _apply_google_trends_asvi(ctx.dashboard_df)

        # Semantic Related Sector Selection (sector_selection_engine.py) --
        # persists each tracked symbol's top-N related-sector ranking so the
        # webapp's Sector Selection screen has data to read. A no-op when
        # settings.SECTOR_SELECTION_ENABLED is False (the default). See
        # _apply_sector_selection's own docstring for the daily-refresh gate
        # that keeps this from inserting duplicate rows under --interval.
        _apply_sector_selection(ctx.dashboard_df, may_persist=lambda: should_persist(ctx))

        # Financial Modeling Prep diagnostic feeds -- eight columns across
        # four independently-gated feeds (analyst / earnings / insider /
        # sector snapshot). Complete no-ops (zero network calls, every column
        # NaN) while their FMP_*_ENABLED gates are False, which is the
        # default, so this block is byte-identical to the pre-feature
        # behavior until an operator flips a flag in .env. Placed here, next
        # to the other _apply_* feature writers and AFTER the Earnings_Date
        # write-back above, because _apply_fmp_earnings becomes a SECOND
        # source for that shared column. Seven of these eight are read by
        # nothing that scores, sizes or executes -- see config.COLUMN_SCHEMA's
        # "FMP DIAGNOSTIC FEEDS" section for why that is also the no-lookahead
        # guarantee for those series. The exception is the earnings feed: its
        # ``earnings_events`` table gates paper BUYs (the earnings blackout,
        # ``next_earnings_by_symbol``), so it is a gate input, not a display
        # column.
        # Shared monotonic wall-clock budget for per-symbol FMP diagnostic
        # feeds, split via _fmp_next_feed_deadline (see its docstring) so
        # EVERY feed -- including the last-queued one -- is guaranteed at
        # least FMP_FEED_MIN_RESERVATION_SECONDS whenever the total budget
        # can support it, degrading to a fair even split otherwise. Fixed
        # 2026-08 (PR #737 follow-up): the prior version special-cased
        # insider to reuse the raw total deadline with no floor of its own,
        # which let analyst+earnings jointly exhaust the whole budget and
        # silently starve insider to zero symbols every cycle whenever
        # FMP_MAX_SECONDS_PER_CYCLE was configured below ~45s (the webapp
        # settings slider permits values as low as 1.0, with no warning).
        import time as _time
        _raw_fmp_budget = getattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", 120.0)
        _fmp_max_seconds = max(0.0, float(120.0 if _raw_fmp_budget is None else _raw_fmp_budget))
        _fmp_total_deadline = _time.monotonic() + _fmp_max_seconds
        _fmp_min_reservation = min(FMP_FEED_MIN_RESERVATION_SECONDS, _fmp_max_seconds)

        with clock("fmp_analyst"):
            _apply_fmp_analyst(
                ctx.dashboard_df,
                deadline=_fmp_next_feed_deadline(_fmp_total_deadline, _fmp_min_reservation, 3),
            )
        with clock("fmp_earnings"):
            _apply_fmp_earnings(
                ctx.dashboard_df,
                deadline=_fmp_next_feed_deadline(_fmp_total_deadline, _fmp_min_reservation, 2),
            )
        with clock("fmp_insider"):
            _apply_fmp_insider(
                ctx.dashboard_df,
                deadline=_fmp_next_feed_deadline(_fmp_total_deadline, _fmp_min_reservation, 1),
            )
        with clock("fmp_sector"):
            _apply_fmp_sector(ctx.dashboard_df)
        with clock("fmp_econ"):
            _apply_fmp_econ_calendar(ctx.dashboard_df)

        # Wikipedia-pageviews investor-attention feature (follow-on branch
        # to PR #416/#417) -- data/attention_sources.py
        # ::compute_attention_scores_for_universe() returns {} (zero network
        # calls) whenever settings.WIKIPEDIA_ATTENTION_ENABLED is False, so
        # the NaN-fill immediately below reproduces today's exact disabled
        # behavior byte-identically. Same dict-then-.map() write-back
        # pattern as the Value_Z/etc multifactor columns and
        # Credibility_Weighted_Sentiment block above. company_name (when
        # available from this cycle's fundamentals) improves Wikipedia
        # article-title resolution -- see that module's docstring for the
        # documented ticker->title-resolution limitation.
        ctx.dashboard_df['Attention_Score'] = float('nan')
        with clock("attention"):
            try:
                from data.attention_sources import compute_attention_scores_for_universe
                _attn_fund_dtos = ctx.context_extras.get("fund_dtos", {}) or {}
                _attn_company_names = {
                    sym: dto.company_name for sym, dto in _attn_fund_dtos.items() if dto is not None
                }
                attention_scores = compute_attention_scores_for_universe(
                    ctx.dashboard_df['Symbol'].tolist(), _attn_company_names,
                )
            except Exception as attention_exc:
                telemetry.warning("Attention score computation failed (non-fatal): %s", attention_exc)
                attention_scores = {}
            if attention_scores:
                ctx.dashboard_df['Attention_Score'] = ctx.dashboard_df['Symbol'].map(
                    lambda x: attention_scores.get(x, float('nan'))
                )
        clock.stop("feeds")

        # docs/plans/CONFIG_SCHEMA_PLAN.md Phase C1 — four of the five ADVISORY
        # METADATA columns (config.COLUMN_SCHEMA's "# --- ADVISORY METADATA ---"
        # section) are populated only by the advisory path (engine/advisory.py's
        # Recommendation; the Sheet sink that mapped it was archived in step
        # 4e); this orchestrator
        # path has no equivalent per-symbol conviction/data-quality concept,
        # so blank/NaN-fill them here — same pattern already used above for
        # "Correlation_Cluster" / "News_Sentiment" — so DashboardSchema.validate()
        # keeps passing (every declared column must be present) without
        # fabricating advisory-only values (CONSTRAINT #4). The fifth, "Score",
        # is StrategyEngine's own score and is written from eval_results after
        # the loop below (_apply_strategy_score_column).
        ctx.dashboard_df['Forecast_30_Pct'] = float('nan')
        ctx.dashboard_df['Advisory_Conviction'] = float('nan')
        ctx.dashboard_df['Advisory_Position_Pct'] = float('nan')
        ctx.dashboard_df['Advisory_Data_Quality'] = ""

        # Strategy evaluation loop
        strategy_cols = ['Action Signal', 'Advice', 'Actionable Advice Signal', 'Kelly Target',
                         'Sizing_Was_Capped', 'Sizing_Binding_Constraint',
                         'buyRange', 'sellRange', 'Strategy Explainer Notes',
                         'Robinhood Shares', 'Robinhood Avg Cost', 'Robinhood Dividends', 'Robinhood Advice']
        for col in strategy_cols:
            ctx.dashboard_df[col] = ""
        ctx.dashboard_df['Kelly Target'] = 0.0
        # Edge Ratio that SCORES: mean MFE / mean MAE of each symbol's PAST
        # closed trades (transactions_store, read once per cycle through the
        # sizing cache), measured on this cycle's bars up to each trade's exit
        # only -- lookahead-free (evaluation_engine.scoring_edge_ratios). The
        # advisory/live-queue path gets the same map from the same wrapper
        # (pipeline.advisory_inputs.build_context_extras), so both score alike.
        # NaN -- never 0.0 (CONSTRAINT #4) -- for a symbol with fewer than
        # EDGE_RATIO_SCORING_MIN_TRADES measurable trades: edge_garch scores
        # only `edge_ratio > 0`, and a MetaLabeler trained on it reads NaN as
        # unmeasured.
        # ee.evaluate_portfolio() below later overwrites this column with its
        # DISPLAY value (the latest trade, open or closed); scoring is done by then.
        from pipeline.advisory_inputs import build_scoring_edge_ratio_map

        with clock("scoring_setup"):
            try:
                _edge_store = se.transactions_store
            except Exception as exc:  # noqa: BLE001 - unmeasured Edge Ratio, never a crash
                logger.debug("Scoring Edge Ratio: no transactions store (%s)", exc)
                _edge_store = None
            scoring_edge_map = build_scoring_edge_ratio_map(
                {t: ctx.tech_raw[t] for t in ctx.symbols if t in (ctx.tech_raw or {})},
                _edge_store,
            )
            ctx.dashboard_df['Edge Ratio'] = (
                ctx.dashboard_df['Symbol'].map(scoring_edge_map).astype(float)
                if scoring_edge_map else MISSING_EDGE_RATIO
            )
        eval_results = {}
        dead_letter_entries = []
        fund_dtos = ctx.context_extras.get("fund_dtos", {})
        trend_vol_indicators = ctx.context_extras.get("trend_vol_indicators", {})
        robinhood_positions = ctx.context_extras.get("robinhood_positions")
        # None = no Robinhood account snapshot this cycle (AsyncDataFetchStep
        # sets None on a failed fetch; {} is a measured account with no
        # positions). Unknown holdings are written as NaN, a measured "no
        # position" as 0.0. Decisions don't read these columns: the
        # holdings-aware overlay below gets rh_position=None either way.
        rh_snapshot_available = robinhood_positions is not None
        _rh_default = 0.0 if rh_snapshot_available else float('nan')
        ctx.dashboard_df['Robinhood Shares'] = _rh_default
        ctx.dashboard_df['Robinhood Avg Cost'] = _rh_default
        ctx.dashboard_df['Robinhood Dividends'] = _rh_default

        # Per-cycle input coverage, measured on the dashboard BEFORE any of
        # the fills below (observability only: nothing reads it to decide).
        with clock("scoring_setup"):
            input_coverage = _compute_input_coverage(ctx.dashboard_df, fund_dtos)

        # -- Vectorized Signal Aggregation --
        # ONE input builder for both scoring paths (_build_scoring_inputs:
        # the vectorized frame AND the per-ticker fallback's evaluate_security
        # arguments), one price (_scoring_price), one fundamentals DTO per
        # symbol and one pre-computed context (_scoring_context_extras). The
        # fallback therefore scores exactly what the vectorized path scores
        # (plan .claude/scoring_parity_and_input_defaults_implementation_plan.md
        # Phase 2; reasons A, B, C1). Missing-value rules per input are in
        # _build_scoring_inputs' docstring.
        with clock("scoring_setup"):
            vec_df, scoring_fundamentals = _build_scoring_inputs(
                ctx.dashboard_df, fund_dtos, trend_vol_indicators,
            )
        scoring_context_extras = _scoring_context_extras(shared_context)

        from signals.base import SignalContext
        from signals import global_registry, SignalAggregator
        from dto_models import MarketBarDTO, FundamentalDataDTO
        dummy_bar = MarketBarDTO(date=datetime.now(), ticker="DUMMY", open_price=0.0, high_price=0.0, low_price=0.0, close_price=0.0, volume=0)
        # The vectorized modules read fundamentals from vec_df, never from this
        # context (only the per-ticker compute() reads context.fundamentals,
        # and evaluate_security builds its own); "not reported", not zeros.
        dummy_fund = FundamentalDataDTO.unavailable("DUMMY")
        # Finding 2: without the pre-computed ranks every ticker hit
        # cross_sectional_momentum's "ticker not in ranks" branch (score 0).
        sig_ctx = SignalContext(
            bar=dummy_bar, fundamentals=dummy_fund, macro=ctx.macro_dto,
            **scoring_context_extras,
        )
        # Dynamic signal weights: update the (once per ET trading day) decision
        # BEFORE scoring, so in "on" mode the aggregator's resolver applies
        # today's vector. Computed but not persisted on a synthetic cycle.
        # off -> None. Never raises (signals/dynamic_weights.py).
        with clock("scoring_setup"):
            dynamic_decision = _refresh_dynamic_signal_weights(ctx, persist=not _writes_blocked())
        aggregator = SignalAggregator(global_registry)
        with clock("aggregate"):
            try:
                vectorized_results = aggregator.aggregate_vectorized(vec_df, sig_ctx)
            except Exception as vec_exc:
                # Dead-letter, don't crash: a bug in any one vectorized signal
                # module must not abort the whole cycle. Falling back to {} makes
                # every ticker's precomputed_signal_tuple=None below, which routes
                # evaluate_security() through the per-ticker aggregator.aggregate()
                # path -- with the SAME inputs and pre-computed context as the
                # vectorized path (one builder), so its scores are comparable.
                # Grep-able: "scoring_path=per_ticker_fallback"; input_coverage
                # records it for the snapshot.
                input_coverage["scoring_path"] = SCORING_PATH_PER_TICKER_FALLBACK
                input_coverage["scoring_path_error"] = type(vec_exc).__name__
                telemetry.warning(
                    "scoring_path=per_ticker_fallback: aggregate_vectorized failed universe-wide "
                    "(%s: %s); falling back to per-ticker aggregate() for this cycle.",
                    type(vec_exc).__name__, vec_exc,
                )
                vectorized_results = {}
            else:
                input_coverage["scoring_path"] = SCORING_PATH_VECTORIZED
                input_coverage["scoring_path_error"] = None
            # Core-input coverage floor (signals/aggregator.py): the tickers held
            # at "HOLD (insufficient data)". Computed once from the shared inputs
            # with the aggregator's own rule, so it is the same set on either path.
            try:
                from signals.aggregator import core_input_coverage
                insufficient_data = core_input_coverage(vec_df, global_registry, ctx.macro_dto)
            except Exception as floor_exc:  # noqa: BLE001 -- labels/telemetry only
                telemetry.warning("Coverage-floor labelling failed (non-fatal): %s", floor_exc)
                insufficient_data = {}
        input_coverage["insufficient_data"] = len(insufficient_data)
        # Tickers whose evaluate_security() call had no vectorized tuple and so
        # ran the per-ticker aggregate() (every scored ticker on a fallback
        # cycle; normally 0).
        per_ticker_scored = 0
        # -----------------------------------

        # Phase clock: ``per_symbol`` is the whole serial loop (start/stop, not
        # ``with``: re-indenting ~100 lines would bury the bit-identical diff).
        clock.start("per_symbol")
        for row in ctx.dashboard_df.to_dict('records'):
            ticker = row['Symbol']
            # The scoring price (_scoring_price): rows without a finite
            # price > 0 are not scored (as before for 0/missing; a NaN Price
            # used to slip through `not price`).
            if ticker not in vec_df.index:
                continue
            inputs_row = vec_df.loc[ticker]
            if isinstance(inputs_row, pd.DataFrame):  # duplicate Symbol: first row
                inputs_row = inputs_row.iloc[0]
            price = inputs_row['current_price']
            if not (isinstance(price, (int, float, np.floating)) and math.isfinite(price) and price > 0):
                continue

            stage = "dto_construction"
            try:
                # A quote bar at the scoring price: evaluate_security reads
                # only bar.close and bar.ticker, and the close must be the
                # same price the vectorized path scored (MarketBarDTO clamps
                # close into [low, high], so OHLC are all the price).
                history_df = ctx.tech_raw.get(ticker)
                volume = 0
                if history_df is not None and not history_df.empty and 'Volume' in history_df.columns:
                    _v = pd.to_numeric(pd.Series([history_df['Volume'].iloc[-1]]), errors='coerce').iloc[0]
                    volume = int(_v) if pd.notna(_v) else 0
                bar_dto = MarketBarDTO(datetime.now(), ticker, price, price, price, price, volume)

                fund_dto = scoring_fundamentals.get(ticker) or _unavailable_fundamentals(str(ticker))

                rh_position = robinhood_positions.get(ticker) if robinhood_positions else None

                stage = "strategy"
                strategy_output = se.evaluate_security(
                    bar=bar_dto,
                    fundamentals=fund_dto,
                    macro=ctx.macro_dto,
                    **_evaluate_security_kwargs(inputs_row),
                    robinhood_position=rh_position,
                    precomputed_signal_tuple=vectorized_results.get(ticker),
                    context_extras=scoring_context_extras,
                    signal_weights=aggregator.last_effective_weights if vectorized_results else None,
                )
                if vectorized_results.get(ticker) is None:
                    per_ticker_scored += 1

                stage = "edge_ratio"
                # The Edge Ratio this ticker was scored with (scoring_edge_map
                # above: past closed trades only). ee.evaluate_portfolio()
                # below overwrites the dashboard column with the display value.
                # NaN when unmeasured, never a fabricated 0.0.
                edge_ratio_val = float(scoring_edge_map.get(ticker, MISSING_EDGE_RATIO))

                stage = "results"
                eval_results[ticker] = {
                    'Edge Ratio': edge_ratio_val,
                    'Action Signal': strategy_output['Action Signal'],
                    # Paper-only (PAPER_PIPELINE_SKIP_REGIME_GATES): the action
                    # before the macro kill-switch override. "" when absent,
                    # like an unscored ticker's Action Signal (never a BUY).
                    'Action_Signal_Pre_Macro': strategy_output.get('Action_Signal_Pre_Macro', ''),
                    'Advice': strategy_output['Advice'],
                    'Actionable Advice Signal': strategy_output['Actionable Advice Signal'],
                    # Tri-state: 1 / 0, NaN when unknown (payout not reported).
                    'is_dividend_sustainable': (
                        float('nan') if fund_dto.is_dividend_sustainable is None
                        else int(fund_dto.is_dividend_sustainable)
                    ),
                    'eps_trailing': fund_dto.eps_trailing,
                    'book_value': fund_dto.book_value,
                    'graham_number': fund_dto.graham_number,
                    'Kelly Target': float(strategy_output['Kelly Target']),
                    # StrategyEngine's 0-100 score (the one that set Action
                    # Signal). Bare .get(): absent stays absent -> NaN.
                    'Score': strategy_output.get('Score'),
                    # Guardrail telemetry (sizing/position_sizer.py) -- schema-driven
                    # ("format": "string" in config.COLUMN_SCHEMA), so serialize the
                    # bool/Optional[str] into the plain-text convention
                    # ("Yes"/"No" + the constraint name or "") that every other
                    # string strategy_col in this loop already defaults to.
                    'Sizing_Was_Capped': "Yes" if strategy_output.get('Sizing_Was_Capped') else "No",
                    'Sizing_Binding_Constraint': strategy_output.get('Sizing_Binding_Constraint') or "",
                    'buyRange': strategy_output['buyRange'],
                    'sellRange': strategy_output['sellRange'],
                    'Strategy Explainer Notes': strategy_output['Strategy Explainer Notes'],
                    # NaN (unknown) when there was no account snapshot this
                    # cycle; 0.0 only for a measured "no position".
                    'Robinhood Shares': float(strategy_output.get('Robinhood Shares', 0.0)) if rh_snapshot_available else float('nan'),
                    'Robinhood Avg Cost': float(strategy_output.get('Robinhood Avg Cost', 0.0)) if rh_snapshot_available else float('nan'),
                    'Robinhood Dividends': float(strategy_output.get('Robinhood Dividends', 0.0)) if rh_snapshot_available else float('nan'),
                    'Robinhood Advice': str(strategy_output.get('Robinhood Advice', 'N/A')),
                    # Per-module weighted score breakdown (strategy_engine.py
                    # evaluate_security()'s Score_Components dict) — threaded
                    # through so _write_state_snapshot can surface it the same
                    # way reporting/state_snapshot.py's advisory writer already
                    # does. {} (never fabricated) when the strategy engine
                    # didn't produce a breakdown for this ticker.
                    'Score_Components': strategy_output.get('Score_Components') or {},
                    # Position-sizing decomposition (strategy_engine.py
                    # evaluate_security() lines ~388-408) — threaded through so
                    # _write_state_snapshot can surface the pre/post-regime Kelly
                    # breakdown the same way reporting/state_snapshot.py's
                    # advisory writer already does. Bare .get() — NEVER `or 1.0`/
                    # `or 0.0` here: a genuine 0.0 (e.g. a MetaLabeler hard-gating
                    # the signal below settings.META_LABEL_MIN_CONFIDENCE) must
                    # survive, and an absent key must stay None, not be coerced
                    # into a fabricated no-op (CONSTRAINT #4).
                    'Meta_Label_Composite': strategy_output.get('Meta_Label_Composite'),
                    'Regime_Multiplier': strategy_output.get('Regime_Multiplier'),
                    'Kelly_Target_Pre_Regime': strategy_output.get('Kelly_Target_Pre_Regime'),
                    'Kelly_Target_Post_Regime': strategy_output.get('Kelly_Target_Post_Regime'),
                    # Pre-clamp score (measurement only; 'Score' is capped at
                    # 100). Bare .get(): absent stays None -> NaN.
                    'Score_Uncapped': strategy_output.get('Score_Uncapped'),
                    # Which sizing path set the Kelly Target (the path tag up to
                    # its first "("): log-only, for the entry-decision log (rule
                    # study S6, operator answer 5). Bare .get(): absent -> None.
                    'Sizing_Path': strategy_output.get('Sizing_Path'),
                }

            except Exception as ticker_exc:
                dead_letter_entries.append({
                    "symbol": ticker,
                    "stage": stage,
                    "error": str(ticker_exc),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
                telemetry.error(
                    "Dead-lettered %s at stage=%s: %s", ticker, stage, ticker_exc,
                    exc_info=True,
                )

        clock.stop("per_symbol")
        clock.n_scored = len(eval_results)
        clock.start("post")  # everything after the loop, up to the coverage log

        # Write dead-letter. Skipped on a synthetic cycle: the rewrite would
        # replace (or, with no failures, "clear") the last REAL cycle's report
        # with one about fabricated data. The failures are still logged.
        dl_path = settings.OUTPUT_DIR / "dead_letter.json"
        if _writes_blocked():
            telemetry.info(
                "dead_letter.json not written: synthetic-data or abandoned cycle (%d symbol(s) "
                "dead-lettered this cycle; the previous report stays in place).",
                len(dead_letter_entries),
            )
        else:
            try:
                import json as _json
                dl_payload = {
                    "run_id": datetime.now(timezone.utc).isoformat(),
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "entries": dead_letter_entries,
                }
                dl_tmp = dl_path.with_suffix(".tmp")
                dl_path.parent.mkdir(parents=True, exist_ok=True)
                from main_orchestrator import _json_safe
                # Strict JSON: non-finite floats -> null, then allow_nan=False.
                dl_tmp.write_text(
                    _json.dumps(_json_safe(dl_payload), indent=2, allow_nan=False),
                    encoding="utf-8",
                )
                dl_tmp.replace(dl_path)
                if dead_letter_entries:
                    telemetry.warning(
                        "Dead-letter report: %d symbol(s) failed — see %s",
                        len(dead_letter_entries), dl_path,
                    )
                else:
                    telemetry.info("All symbols processed cleanly — dead_letter.json cleared.")
            except Exception as dl_exc:
                telemetry.warning("Failed to write dead-letter report: %s", dl_exc)

        try:
            _apply_strategy_score_column(ctx.dashboard_df, eval_results)
        except Exception as score_exc:  # noqa: BLE001 -- display column only; never abort the cycle
            telemetry.warning("Strategy Score column write failed (non-critical): %s", score_exc)
            ctx.dashboard_df['Score'] = float('nan')

        _SIZING_DECOMPOSITION_COLS = (
            'Meta_Label_Composite', 'Regime_Multiplier',
            'Kelly_Target_Pre_Regime', 'Kelly_Target_Post_Regime',
            'Score_Uncapped',
        )
        # Guardrail telemetry (sizing/position_sizer.py) -- UNLIKE
        # _SIZING_DECOMPOSITION_COLS these ARE real config.COLUMN_SCHEMA
        # columns ("format": "string", nullable=True), but the same CONSTRAINT
        # #4 concern applies: a ticker missing from eval_results (dead-lettered
        # -- its strategy evaluation raised this cycle, see dead_letter.json)
        # must NOT default to "" here, because "" is downstream coerced into
        # the ACTIVE FALSE CLAIM "No sizing ceiling bound" (main_orchestrator.py
        # / the GUI) rather than "not computed". None is the honest default;
        # every ticker that DID reach the 'results' stage still gets its real
        # "Yes"/"No" + constraint-name string via eval_results.get(x, {}).
        _SIZING_GUARDRAIL_COLS = ('Sizing_Was_Capped', 'Sizing_Binding_Constraint')
        for col in [
            'Edge Ratio', 'Action Signal', 'Action_Signal_Pre_Macro', 'Advice', 'Actionable Advice Signal',
            'is_dividend_sustainable', 'eps_trailing', 'book_value', 'graham_number',
            'Kelly Target', 'Sizing_Was_Capped', 'Sizing_Binding_Constraint',
            'buyRange', 'sellRange',
            'Strategy Explainer Notes', 'Robinhood Shares', 'Robinhood Avg Cost',
            'Robinhood Dividends', 'Robinhood Advice', 'Score_Components',
            *_SIZING_DECOMPOSITION_COLS, 'Sizing_Path',
        ]:
            if col == 'Edge Ratio':
                # A ticker the evaluator did not score (dead-lettered) has no
                # Edge Ratio: NaN (-> JSON null), never 0.0 (CONSTRAINT #4).
                ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(
                    lambda x: eval_results.get(x, {}).get(col, MISSING_EDGE_RATIO)
                ).astype(float)
            elif col in ['Kelly Target', 'Robinhood Shares', 'Robinhood Avg Cost', 'Robinhood Dividends', 'is_dividend_sustainable', 'eps_trailing', 'book_value', 'graham_number']:
                # A ticker the evaluator did not score (price 0/missing or
                # dead-lettered) has no Kelly Target / fundamentals / measured
                # holding this cycle: NaN (-> JSON null), never a fabricated
                # 0.0 (CONSTRAINT #4). Robinhood columns are 0.0 for an
                # unscored ticker only when the account snapshot was measured.
                # Unscored rows keep Action Signal "" (neither BUY nor an exit
                # signal), so no order path reads their Kelly Target; the
                # portfolio gross cap excludes non-finite weights; the broker
                # step's `float(nan or 0.0)` is NaN, and `nan > 0` / `nan <= 0`
                # are both False, so it can neither size nor probe-size a buy.
                # is_dividend_sustainable included: an unscored ticker's
                # sustainability is unknown (NaN, as for a scored ticker whose
                # payout ratio is not reported), never a measured "0 = not
                # sustainable". No consumer reads the column as an int.
                if col.startswith('Robinhood'):
                    default_val = _rh_default
                else:
                    default_val = float('nan')
                ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(lambda x: eval_results.get(x, {}).get(col, default_val))
            elif col == 'Score_Components':
                # Dict-valued column — "" is not a sensible default (CONSTRAINT #4:
                # an empty breakdown, not a fabricated one).
                ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(lambda x: eval_results.get(x, {}).get(col, {}))
            elif col in _SIZING_GUARDRAIL_COLS:
                # None (never "" -- see the comment on _SIZING_GUARDRAIL_COLS
                # above) for a ticker missing from eval_results entirely.
                ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(lambda x: eval_results.get(x, {}).get(col, None))
            elif col in _SIZING_DECOMPOSITION_COLS:
                # Position-sizing decomposition (Meta_Label_Composite/
                # Regime_Multiplier/Kelly_Target_{Pre,Post}_Regime) — deliberately
                # NOT in config.COLUMN_SCHEMA (like Score_Components above): these
                # are read-only diagnostic fields for the webapp's Strategy Matrix/
                # Symbol Detail screens, not an HTML-report column or a
                # quant_platform.db field. Adding them to COLUMN_SCHEMA would
                # trigger a DailySignals DDL migration for no reason (pandera
                # is strict=False so a non-schema column here is already safe).
                # Default None (-> NaN), NEVER 0.0/1.0 — a fabricated sizing
                # value is actively misleading (CONSTRAINT #4), and 0.0 is a
                # real, operationally significant value (a MetaLabeler hard
                # gate) that must never be confused with "not computed".
                ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(lambda x: eval_results.get(x, {}).get(col, None))
            elif col == 'Sizing_Path':
                # Log-only and NOT in config.COLUMN_SCHEMA (like the
                # decomposition columns): None for a ticker the evaluator did
                # not score, never "" read as a path.
                ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(lambda x: eval_results.get(x, {}).get(col, None))
            else:
                ctx.dashboard_df[col] = ctx.dashboard_df['Symbol'].map(lambda x: eval_results.get(x, {}).get(col, ""))

        if 'Avg Cost' in ctx.dashboard_df.columns:
            ctx.dashboard_df['Entry_Price'] = ctx.dashboard_df['Avg Cost']

        # "HOLD (insufficient data)" advice text for the tickers the
        # aggregator's coverage floor held at neutral (Action Signal stays HOLD).
        _apply_insufficient_data_labels(ctx.dashboard_df, insufficient_data)

        # Portfolio heat from the REAL paper book (main_pipeline positions on
        # the FMP paper ledger), never a fabricated $10,000 per row: see
        # _apply_real_position_sizes / _paper_pipeline_holdings.
        unmeasured_held = _apply_real_position_sizes(ctx.dashboard_df, _paper_pipeline_holdings())

        if 'Sector' in ctx.dashboard_df.columns and 'sector' not in ctx.dashboard_df.columns:
            ctx.dashboard_df['sector'] = ctx.dashboard_df['Sector']
        
        if 'RS vs SPY' in ctx.dashboard_df.columns and 'Relative_Strength' not in ctx.dashboard_df.columns:
            ctx.dashboard_df['Relative_Strength'] = ctx.dashboard_df['RS vs SPY']
        elif 'Relative Strength' in ctx.dashboard_df.columns and 'Relative_Strength' not in ctx.dashboard_df.columns:
            ctx.dashboard_df['Relative_Strength'] = ctx.dashboard_df['Relative Strength']
        elif 'Relative_Strength' not in ctx.dashboard_df.columns:
            # No RS column at all: NaN (unmeasured), never a fabricated 0.0.
            ctx.dashboard_df['Relative_Strength'] = float('nan')

        # Brinson-Fachler needs a real sector benchmark (weights and returns).
        # None is wired: the old frame here invented one (every sector
        # "returned 2%" at equal weight), which made BF_* entirely synthetic.
        # An empty benchmark makes evaluate_portfolio report attribution as
        # unavailable (BF_* NaN -> JSON null) until a measured benchmark
        # exists. Attribution is display-only: nothing decides on BF_*.
        benchmark_df = pd.DataFrame()

        # Heat is a fraction of the paper account's EQUITY (the unit of
        # MAX_PORTFOLIO_HEAT), not of the held notional; None -> heat NaN
        # when anything is held (see EvaluationEngine.calculate_portfolio_heat).
        ctx.dashboard_df = ee.evaluate_portfolio(
            ctx.dashboard_df, benchmark_df, data_provider=ctx.tech_raw,
            account_equity=_paper_account_equity(),
            unmeasured_held_symbols=unmeasured_held,
        )

        # NaN (-> JSON null) when uncomputable, never a fabricated 0.0. The
        # heat halt (BUY/STRONG BUY -> "AVOID (HEAT LIMIT)") already ran inside
        # evaluate_portfolio on the unfilled value, so this post-pass fill
        # never reached a decision; dropping it changes display only.
        export_keys = ['MAE', 'MFE', 'Edge Ratio', 'Portfolio_Heat', 'BF_Allocation', 'BF_Selection', 'BF_Interaction']
        for key in export_keys:
            if key not in ctx.dashboard_df.columns:
                ctx.dashboard_df[key] = np.nan

        # Dual Momentum Overlay
        if settings.USE_DUAL_MOMENTUM_OVERLAY:
            telemetry.info("Running Dual Momentum Overlay...")
            try:
                dm = DualMomentumAllocator(
                    risky_assets=list(settings.DUAL_MOMENTUM_RISKY_ASSETS),
                    safe_asset=settings.DUAL_MOMENTUM_SAFE_ASSET,
                )
                # ctx.tech_raw holds the universe plus SPY; the allocator
                # fetches the proxies it lacks (VEU, the safe asset) through
                # the provider. "Unavailable" (missing data) is NOT the
                # safe-asset decision: no Kelly zeroing, and the signal
                # column says "unavailable", never the safe asset's ticker.
                dm_decision = dm.decide_detailed(
                    as_of_date=datetime.now(timezone.utc).date(),
                    price_data=ctx.tech_raw,
                )
                if not dm_decision.available or not dm_decision.allocation:
                    telemetry.warning(
                        f"Dual Momentum unavailable: {dm_decision.reason}. Overlay "
                        f"skipped (no Kelly Target zeroing)."
                    )
                    ctx.context_extras["dual_momentum_unavailable"] = {
                        "reason": dm_decision.reason,
                        "missing_tickers": list(dm_decision.missing_tickers),
                    }
                    ctx.dashboard_df["DualMomentum_Signal"] = "unavailable"
                else:
                    dm_alloc = dm_decision.allocation
                    dm_winner = next(iter(dm_alloc))
                    telemetry.info(
                        f"Dual Momentum decision: {dm_winner} ({dm_alloc}; "
                        f"{dm_decision.reason})"
                    )
                    if dm_winner == settings.DUAL_MOMENTUM_SAFE_ASSET:
                        risky_set = set(settings.DUAL_MOMENTUM_RISKY_ASSETS)
                        mask = ctx.dashboard_df["Symbol"].isin(risky_set)
                        ctx.dashboard_df.loc[mask, "Kelly Target"] = 0.0
                        telemetry.info(
                            f"Dual Momentum: safe-asset regime. Kelly Target zeroed for "
                            f"{list(risky_set & set(ctx.dashboard_df['Symbol'].tolist()))}"
                        )
                    ctx.dashboard_df["DualMomentum_Signal"] = dm_winner
            except Exception as dm_err:
                telemetry.warning(f"Dual Momentum Overlay failed (non-critical): {dm_err}")
                ctx.dashboard_df["DualMomentum_Signal"] = "N/A"
        else:
            ctx.dashboard_df["DualMomentum_Signal"] = "disabled"

        # ---------------------------------------------------------------------
        # PORTFOLIO-LEVEL GROSS EXPOSURE CAP (sizing/position_sizer.py)
        # ---------------------------------------------------------------------
        # Applied ACROSS the whole cycle's universe, AFTER every name's own
        # per-symbol sizing (Kelly/vol-target + MAX_POSITION_WEIGHT clamp +
        # regime/meta-label composition) and after the Dual Momentum overlay
        # above, so it sees the FINAL per-name weights. Scales every name
        # uniformly (never alters relative sizing between names) via
        # apply_portfolio_gross_cap(); this is the new constraint layered on
        # top of -- not instead of -- the existing per-name ceiling. A name
        # whose weight is reduced here has its guardrail telemetry overridden
        # to "portfolio_gross": applied chronologically last, it is the most
        # authoritative reason a position ended up smaller than its raw
        # Kelly/vol-target recommendation for this cycle.
        #
        # Runs unconditionally, in its own try: it no longer shares one with
        # any optional feature (see _apply_portfolio_gross_cap's docstring).
        try:
            _apply_portfolio_gross_cap(
                ctx.dashboard_df,
                exclude=set(ctx.context_extras.get(_RULE_STUDY_OBSERVE_ONLY_KEY) or ()),
            )
        except Exception as portfolio_cap_exc:
            telemetry.warning(f"Portfolio gross cap application failed (non-critical): {portfolio_cap_exc}")

        # ---------------------------------------------------------------------
        # CAP-EVENT AUDIT LOG + THRESHOLD ALERT (sizing/cap_audit_store.py)
        # ---------------------------------------------------------------------
        # Persist this cycle's FINAL guardrail telemetry (after the portfolio
        # cap above) to the durable sizing_cap_events table, and (opt-in, see
        # settings.SIZING_CAP_ALERT_ENABLED below) fire a WARNING alert if an
        # unusually large fraction of names were capped this cycle. Both are
        # best-effort: a DB/alert-channel hiccup only logs a warning, never
        # affects the run's own sizing decisions (CONSTRAINT #6) or its
        # SUCCEEDED/FAILED state.
        #
        # cycle_id is hoisted above both this try block and the symbol-rating
        # audit block below it so the two share one identical cycle
        # identity regardless of which of SIZING_CAP_AUDIT_ENABLED /
        # SYMBOL_RATING_ENABLED is on -- it must not live only inside the
        # SIZING_CAP_AUDIT_ENABLED-gated branch, or referencing it from the
        # symbol-rating block below would raise UnboundLocalError whenever
        # cap-event auditing is disabled but symbol rating isn't.
        cycle_id = datetime.now(timezone.utc).isoformat()
        # Synthetic cycle: no cap-audit rows (they feed StrategyEngine's
        # consecutive-capped-cycles escalation read) and no symbol-rating rows
        # (they drive BAD streaks and universe auto-drops).
        if _writes_blocked() and (settings.SIZING_CAP_AUDIT_ENABLED or settings.SYMBOL_RATING_ENABLED):
            telemetry.info("Cap-audit and symbol-rating rows not written: synthetic-data or abandoned cycle.")
        try:
            if settings.SIZING_CAP_AUDIT_ENABLED and not _writes_blocked() and not ctx.dashboard_df.empty:
                from sizing.cap_audit_store import CapAuditStore

                events = []
                for row in ctx.dashboard_df.to_dict('records'):
                    # None (never "" -- see _SIZING_GUARDRAIL_COLS above) means
                    # this ticker's strategy evaluation never reached the
                    # 'results' stage this cycle (dead-lettered). Skip it
                    # entirely rather than writing a fabricated was_capped=False
                    # row -- CONSTRAINT #4: no event recorded is honest; a
                    # false "not capped" event would corrupt the escalation
                    # rule's consecutive-capped-cycles read for this symbol.
                    _raw_capped = row.get("Sizing_Was_Capped")
                    if _raw_capped is None or (isinstance(_raw_capped, float) and pd.isna(_raw_capped)):
                        continue
                    events.append({
                        "symbol": row["Symbol"],
                        "raw_weight": None,  # not retained at this cycle-wide stage; see per-symbol Kelly_Target_Pre_Regime
                        "final_weight": float(row["Kelly Target"]) if pd.notna(row["Kelly Target"]) else None,
                        "binding_constraint": (row.get("Sizing_Binding_Constraint") or None),
                        "was_capped": str(_raw_capped).strip().lower() == "yes",
                        "cycle_id": cycle_id,
                    })
                CapAuditStore().record_cap_events(events, cycle_id=cycle_id)
        except Exception as audit_exc:
            telemetry.warning(f"Sizing cap-event audit write failed (non-critical): {audit_exc}")

        # ---------------------------------------------------------------------
        # SYMBOL-RATING AUDIT LOG (rating/symbol_rating_store.py)
        # ---------------------------------------------------------------------
        # Records this cycle's GOOD/BAD verdict (rating.symbol_rating.classify_tier)
        # for every symbol that actually reached the 'results' stage this
        # cycle, mirroring the CAP-EVENT AUDIT LOG block directly above:
        # best-effort, a DB hiccup only logs a warning and never affects the
        # run's own scoring/sizing decisions or its SUCCEEDED/FAILED state
        # (CONSTRAINT #6). The write itself lives in the module-level
        # _record_symbol_ratings() helper below (same pattern as
        # _apply_sector_heat_factor) so it can be
        # exercised directly in tests without going through the whole of
        # StrategyEvalStep.run().
        # Once per trading day only — see _daemon_should_record_ratings.
        # A synthetic cycle skips even the cadence check (it opens a
        # write-mode store); logged with the cap-audit skip above.
        if _writes_blocked():
            pass
        elif _daemon_should_record_ratings(datetime.now(timezone.utc)):
            try:
                n_rated = _record_symbol_ratings(ctx.dashboard_df, cycle_id)
                telemetry.info(f"Symbol ratings recorded for cycle {cycle_id}: {n_rated} symbols.")
            except Exception as rating_exc:
                telemetry.warning(f"Symbol-rating audit write failed (non-critical): {rating_exc}")

        # Populate the two config.COLUMN_SCHEMA-registered rating columns on
        # the dashboard itself (HTML report/state snapshot) -- a
        # SEPARATE try/except from the write above so a read-back failure
        # can never suppress the write, and vice versa. Always runs
        # (independent of SYMBOL_RATING_AUTO_DROP_ENABLED -- see
        # _apply_symbol_rating_columns's own docstring) so
        # config.DashboardSchema.validate() always finds both columns, even
        # when the rating store itself is unreachable this cycle.
        try:
            if not ctx.dashboard_df.empty:
                _apply_symbol_rating_columns(ctx.dashboard_df)
        except Exception as rating_col_exc:
            telemetry.warning(f"Symbol-rating column population failed (non-critical): {rating_col_exc}")
            ctx.dashboard_df['Symbol_Rating_Consecutive_Bad_Cycles'] = 0.0
            ctx.dashboard_df['Symbol_Rating_Excluded'] = "No"

        try:
            # No outward alert about sizing computed from synthetic data.
            if settings.SIZING_CAP_ALERT_ENABLED and not _writes_blocked() and not ctx.dashboard_df.empty:
                _capped_mask = ctx.dashboard_df["Sizing_Was_Capped"].astype(str).str.strip().str.lower() == "yes"
                _capped_frac = float(_capped_mask.mean())
                if _capped_frac >= settings.SIZING_CAP_ALERT_THRESHOLD_PCT:
                    from observability.alerts import send_alert as _sizing_cap_alert

                    _capped_symbols = ctx.dashboard_df.loc[_capped_mask, "Symbol"].tolist()
                    _sizing_cap_alert(
                        "WARNING",
                        f"Position sizing: {_capped_frac:.0%} of names capped this cycle "
                        f"(>= {settings.SIZING_CAP_ALERT_THRESHOLD_PCT:.0%} threshold): "
                        f"{', '.join(_capped_symbols[:20])}"
                        + (f" (+{len(_capped_symbols) - 20} more)" if len(_capped_symbols) > 20 else ""),
                        extra={
                            "type": "sizing_cap_threshold",
                            "capped_fraction": _capped_frac,
                            "threshold": settings.SIZING_CAP_ALERT_THRESHOLD_PCT,
                            "capped_symbols": _capped_symbols,
                        },
                        dedup_key="sizing_cap_threshold",
                    )
        except Exception as alert_exc:
            telemetry.warning(f"Sizing cap-threshold alert failed (non-critical): {alert_exc}")

        # Per-cycle scoring telemetry: one INFO line, plus ctx.context_extras
        # and the frame's attrs (this step runs on run_pipeline's inner
        # context; RunPipelineStep lifts the attrs into the outer one for the
        # state snapshot). Observability only -- nothing reads it to decide.
        input_coverage["per_ticker_scored"] = per_ticker_scored
        # Dynamic signal weights: the weights actually applied this cycle and
        # the decision block (state snapshot, orchestrator-only fields), plus
        # today's raw per-module score panel row -- vectorized real-data
        # cycles only (synthetic and per-ticker-fallback cycles write nothing).
        _publish_dynamic_signal_weights(
            ctx, aggregator, dynamic_decision,
            vectorized_results=vectorized_results,
            write_panel=(not _writes_blocked() and input_coverage.get("scoring_path") == SCORING_PATH_VECTORIZED),
        )
        # The same raw per-module scores, on ctx for the signal-module paper
        # sleeves (ModuleSleeveStep gates its own orders and writes).
        _publish_module_scores(ctx, vectorized_results)
        ctx.context_extras[_INPUT_COVERAGE_KEY] = input_coverage
        ctx.context_extras[_SCORING_PATH_KEY] = input_coverage["scoring_path"]
        try:
            ctx.dashboard_df.attrs[_INPUT_COVERAGE_KEY] = input_coverage
            ctx.dashboard_df.attrs[_SCORING_PATH_KEY] = input_coverage["scoring_path"]
        except Exception as attrs_exc:  # noqa: BLE001 -- telemetry only
            telemetry.debug("input_coverage attrs not attached: %s", attrs_exc)
        clock.stop("post")
        telemetry.info("Scoring input coverage: %s", _format_input_coverage(input_coverage))


# ---------------------------------------------------------------------------
# Advisory overlay + agentic queue (step 5.2 of
# .claude/shrink_step5_retire_main_py_implementation_plan.md)
# ---------------------------------------------------------------------------

_ADVISORY_COLUMNS = (
    'Advisory_Action', 'Advisory_Conviction', 'Advisory_Rationale',
    'Advisory_Position_Pct', 'Advisory_Data_Quality',
)
_ADVISORY_NUMERIC_COLUMNS = ('Advisory_Conviction', 'Advisory_Position_Pct')


def _select_precomputed_for_row(row: Optional[dict], reuse_pipeline_compute: bool) -> tuple:
    """Return ``(precomputed_garch, precomputed_forecast, precomputed_forecast_is_fallback)``
    for one ticker's ``engine.advisory.evaluate()`` call.

    ``settings.ADVISORY_REUSE_PIPELINE_COMPUTE`` off (or no dashboard row for
    the ticker): all three are None, so evaluate() refits GARCH and the
    forecast itself, exactly as the retired main.py did. On: the row's own
    ``GARCH_Vol``/``Forecast_30`` are passed through, and
    ``Forecast_30_Is_Fallback`` only when it is an actual bool -- the cell can
    also be NaN (the row skipped forecasting) or absent, neither of which says
    anything about fallback status.
    """
    if not reuse_pipeline_compute or row is None:
        return None, None, None
    raw_fallback = row.get('Forecast_30_Is_Fallback')
    return (
        row.get('GARCH_Vol'),
        row.get('Forecast_30'),
        raw_fallback if isinstance(raw_fallback, bool) else None,
    )


def _empty_account_snapshot():
    """The empty account main.py's AccountStep evaluated with when the
    Robinhood snapshot was unavailable (archived pipeline/steps.py)."""
    from data.robinhood_portfolio import AccountSnapshot

    return AccountSnapshot(
        positions={},
        buying_power=0.0,
        total_equity=0.0,
        total_dividends=0.0,
        fetched_at=datetime.now(timezone.utc),
    )


def _cycle_benchmark_bars(ctx: RunContext) -> Optional[pd.DataFrame]:
    """The cycle's SPY bars from ``ctx.tech_raw`` (the frame the pipeline's
    relative strength was measured against), or None when absent/empty."""
    from pipeline.advisory_inputs import BENCHMARK_SYMBOL

    bench = (getattr(ctx, "tech_raw", None) or {}).get(BENCHMARK_SYMBOL)
    if isinstance(bench, pd.DataFrame) and not bench.empty:
        return bench
    return None


def _cycle_bars_for_advisory(ctx: RunContext, symbols: List[str]) -> Dict[str, pd.DataFrame]:
    """The advisory bars this cycle already holds: ``ctx.tech_raw`` frames
    for ``symbols``, or ``{}`` when they can't stand in for
    ``fetch_bars_for_universe``'s.

    They stand in only when (a) the cycle is not synthetic -- a mock-fallback
    cycle's tech_raw is MockDataEngine data, while the advisory path has always
    read the real provider -- and (b) the pipeline's window
    (``data.bars_window.serving_lookback_days()``) equals the advisory window
    (``advisory_bars_lookback_days()``); both floor at 450 days since
    2026-12-21, so they are equal by construction. Empty or
    non-DataFrame entries are left for the fetch. Never raises.
    """
    try:
        from pipeline.advisory_inputs import advisory_bars_lookback_days

        if is_cycle_synthetic(ctx):
            return {}
        from data.bars_window import serving_lookback_days

        # Equal by construction since 2026-12-21 (both floor at 450); kept as
        # a guard should either window rule change on its own.
        if serving_lookback_days() != advisory_bars_lookback_days():
            return {}
        tech_raw = getattr(ctx, "tech_raw", None) or {}
        out: Dict[str, pd.DataFrame] = {}
        for sym in symbols:
            df = tech_raw.get(sym)
            if isinstance(df, pd.DataFrame) and not df.empty and "Close" in df.columns:
                out[sym] = df
        return out
    except Exception as exc:  # noqa: BLE001 -- fall back to the full fetch
        telemetry.warning("Advisory: cycle bars unavailable (%s); fetching all.", exc)
        return {}


class AdvisoryOverlayStep(PipelineStep):
    """Runs ``engine.advisory.evaluate()`` for every universe symbol, the same
    way main.py's run_once() (archived in step 5.5) did, and keeps the full ``Recommendation``
    objects in ``ctx.recommendations``.

    Split out of ``BrokerExecutionStep`` in step 5.2. It is a SYNC step so
    ``AsyncPipelineRunner`` runs it under ``PIPELINE_STEP_TIMEOUT_SECONDS``
    (the async broker step has no timeout). Its inputs matched main.py's:

    * the universe is ``ctx.symbols`` (the same ``build_universe_detailed``
      main.py used, since step 5.1), in the same order;
    * the account snapshot is the one ``AsyncDataFetchStep`` already fetched
      (``ctx.snapshot``; before 5.2 this step fetched it a second time), or
      main.py's empty snapshot when that fetch failed;
    * the context extras come from ``pipeline.advisory_inputs``'s
      ``fetch_bars_for_universe`` + ``build_context_extras`` -- the same
      functions main.py called. Before 5.2 this step passed only the pipeline's
      xsec ranks and multifactor scores. Since scoring-parity Phase 1
      (2026-11-17) it hands ``build_context_extras`` the pipeline's own
      pre-computed context (``ctx.context_extras["shared_context"]``) and SPY
      bars (``ctx.tech_raw["SPY"]``), so the pass is not re-run and SPY is not
      re-fetched.

    ``ctx.macro_dto`` is the daemon's own (built by ``RunPipelineStep``), so a
    difference from main.py's former macro inputs shows up here; see the plan's
    section 1 "Macro".

    It writes the same five ``Advisory_*`` dashboard columns as before.
    ``settings.ADVISORY_REUSE_PIPELINE_COMPUTE`` is honoured exactly as the old
    block did. Never raises: a failure is logged, the columns stay at their
    blank defaults, and ``advisory_overlay_ok`` is not set, which makes
    ``AgenticQueueStep`` skip the cycle.
    """

    # Same progress-stage label the advisory loop always reported under.
    name = "execution"

    def run(self, ctx: RunContext) -> None:
        """Evaluate every symbol and fill ctx.recommendations + the Advisory_* columns."""
        if ctx.dashboard_df is None or ctx.dashboard_df.empty:
            return
        # Captured once per step: the daemon can apply runtime_flags.json to
        # the shared settings object between (and during) cycles.
        reuse_pipeline_compute = bool(getattr(settings, 'ADVISORY_REUSE_PIPELINE_COMPUTE', False))
        max_workers = int(getattr(settings, 'ADVISORY_MAX_CONCURRENCY', 8))
        try:
            self._evaluate(ctx, reuse_pipeline_compute, max_workers)
        except Exception as adv_loop_err:
            telemetry.warning(
                "Advisory evaluation loop failed (non-critical): %s", adv_loop_err
            )
            return
        ctx.context_extras["advisory_overlay_ok"] = True

    @staticmethod
    def _save_last_cycle_candidates(ctx: RunContext, symbols, recommendations, results_by_symbol) -> None:
        """Persist this cycle's buy-side advisory symbols so an advisory-only candidate gets a
        live quote from the next cycle on. A symbol whose evaluation failed keeps its previous
        membership. Skipped on a synthetic or abandoned cycle. Never raises."""
        try:
            from pipeline.advisory_quote_set import (
                is_buy_side,
                read_last_cycle_candidates,
                save_last_cycle_candidates,
            )

            if not should_persist(ctx):
                return
            # Buy-side only: a SELL acts on a held symbol, and held symbols are in the live set.
            actionable = {r.symbol.upper() for r in recommendations if is_buy_side(r.action)}
            failed = {s_.upper() for s_ in symbols if results_by_symbol.get(s_, ("", None))[0] == "err"}
            # br15-002: a fallback HOLD (no price at all this cycle) is not a real HOLD rating:
            # a transient quote outage must not drop a candidate from the live set.
            failed |= {r.symbol.upper() for r in recommendations
                       if getattr(r, "price_source", None) == "unavailable"}
            if failed:
                try:
                    actionable |= failed & (read_last_cycle_candidates(settings.OUTPUT_DIR) or set())
                except Exception:  # noqa: BLE001 -- nothing to carry over
                    pass
            if should_persist(ctx):  # re-check at write time
                save_last_cycle_candidates(settings.OUTPUT_DIR, actionable)
        except Exception as exc:  # noqa: BLE001
            telemetry.warning("Advisory: could not save the last-cycle candidate set (non-critical): %s", exc)

    def _evaluate(self, ctx: RunContext, reuse_pipeline_compute: bool, max_workers: int) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from data.market_data import get_provider as _get_market_provider
        from pipeline.advisory_quote_set import is_buy_side as _is_buy_side
        from engine.advisory import evaluate as _advisory_evaluate
        from pipeline.advisory_inputs import build_context_extras, fetch_bars_for_universe

        dashboard_df = ctx.dashboard_df
        for col in _ADVISORY_COLUMNS:
            dashboard_df[col] = ""
        # NaN, not 0.0: a symbol whose evaluate() fails keeps this value, and
        # a 0.0 would read as a measured zero conviction/position (CONSTRAINT #4).
        for col in _ADVISORY_NUMERIC_COLUMNS:
            dashboard_df[col] = float('nan')

        snapshot_was_empty_fallback = ctx.snapshot is None
        if ctx.snapshot is None:
            telemetry.warning(
                "Advisory: Robinhood account snapshot unavailable — evaluating "
                "with an empty account; Kelly sizing still runs."
            )
            ctx.snapshot = _empty_account_snapshot()
        snapshot = ctx.snapshot

        # Agentic-account holdings (contract K2): the daemon's snapshot is the
        # MAIN account only, so a position the rh-* agents opened in the Agentic
        # account is evaluated as held from the MCP-fed holdings file. Read once
        # per cycle; the main account wins for a name held in both. Stashed for
        # the queue step so it need not re-read the file. No file -> {}.
        from execution.agentic_holdings import load_agentic_positions

        agentic_positions = load_agentic_positions()
        ctx.context_extras["agentic_positions"] = agentic_positions
        if agentic_positions:
            telemetry.info(
                "Advisory: %d Agentic-account position(s) loaded (the main account "
                "wins for a name held in both): %s", len(agentic_positions),
                ", ".join(sorted(agentic_positions)),
            )
        main_positions = snapshot.positions or {}

        symbols = [str(s) for s in ctx.symbols if s]
        # Defensive: the dashboard is built from ctx.symbols, so this is
        # normally empty. A row that isn't in ctx.symbols still gets its
        # Advisory_* columns, as it did before step 5.2.
        known = set(symbols)
        dashboard_only = [
            s for s in (str(v).upper() for v in dashboard_df['Symbol'].tolist())
            if s and s not in known
        ]
        if dashboard_only:
            telemetry.warning(
                "Advisory: %d dashboard symbol(s) not in the cycle universe "
                "(evaluated anyway): %s", len(dashboard_only), ", ".join(dashboard_only[:10]),
            )
            symbols.extend(dict.fromkeys(dashboard_only))

        # Synthetic-data cycle: evaluate() still forecasts, but its forecast
        # ledger rows / model-cache saves are skipped (pipeline/synthetic_gate.py).
        persist_forecast = not is_cycle_synthetic(ctx)

        market = _get_market_provider()
        # Reuse the bars AsyncDataFetchStep already loaded this cycle
        # (ctx.tech_raw, same store and same BARS_BACKFILL_DAYS window) and
        # fetch only the symbols it lacks: the per-symbol re-read cost a
        # store pass, an in-progress-bar refresh during market hours and a
        # network refetch for any substituted (not stored) frame. Both paths
        # then score the exact same bars (scoring parity).
        bars_dict = _cycle_bars_for_advisory(ctx, symbols)
        missing_bar_symbols = [s for s in symbols if s not in bars_dict]
        if missing_bar_symbols:
            bars_dict.update(fetch_bars_for_universe(missing_bar_symbols, market))
            # Keep the universe order the all-fetch path produced.
            bars_dict = {s: bars_dict[s] for s in symbols if s in bars_dict}
        # One source of truth per cycle (scoring-parity plan Phase 1.2): the
        # live queue scores with the SAME pre-computed context the paper
        # pipeline scored with (StrategyEvalStep's run_pre_compute, lifted
        # into ctx.context_extras["shared_context"] by RunPipelineStep) and
        # measures relative strength against the SAME SPY bars
        # (ctx.tech_raw["SPY"], fetched by AsyncDataFetchStep). Either one
        # missing (pipeline step failed, SPY fetch failed) -> build_context_extras
        # recomputes the pass / fetches SPY itself, as before.
        #
        # Macro: evaluate() builds a missing macro DTO itself (a FRED fetch + HMM
        # fit); resolve it ONCE here so a cycle whose pipeline step left
        # ctx.macro_dto unset does not repeat that per symbol. The same DTO feeds
        # build_context_extras below, so scoring context and evaluate agree.
        # macro_dto_is_fallback keeps evaluate()'s "macro_unavailable" PARTIAL
        # disclosure when that resolved DTO could not be measured.
        cycle_macro_dto = ctx.macro_dto
        cycle_macro_is_fallback = False
        if cycle_macro_dto is None:
            from engine.advisory import _resolve_missing_macro_dto
            cycle_macro_dto = _resolve_missing_macro_dto()
            cycle_macro_is_fallback = True
        context_extras = build_context_extras(
            symbols, bars_dict, cycle_macro_dto, market,
            benchmark_bars=_cycle_benchmark_bars(ctx),
            shared_context=ctx.context_extras.get("shared_context"),
        )
        ctx.bars_dict = bars_dict
        ctx.context_extras["advisory_context_extras"] = context_extras

        rows_by_symbol = {}
        if reuse_pipeline_compute:
            for row in dashboard_df.to_dict('records'):
                ticker = str(row.get('Symbol', '')).upper()
                if ticker:
                    rows_by_symbol[ticker] = row

        # Live /quote only for symbols we might trade (ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY);
        # the rest are priced from their stored bar close. None = quote everyone
        # (setting off, or an input could not be read: fail open).
        live_quote_set = None
        if bool(getattr(settings, "ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY", False)):
            from pipeline.advisory_quote_set import compute_live_quote_set

            qs = compute_live_quote_set(
                snapshot_known=not snapshot_was_empty_fallback,
                main_positions=main_positions,
                agentic_positions=agentic_positions,
                dashboard_df=dashboard_df,
                output_dir=settings.OUTPUT_DIR,
            )
            live_quote_set = qs.live
            if qs.live is not None:
                n_live = sum(1 for s_ in symbols if s_.upper() in qs.live)
                telemetry.info(
                    "Advisory live quotes: %d of %d symbols (held %d, pipeline-actionable %d, "
                    "last-cycle advisory %d, queue %d); others priced from stored bar close.",
                    n_live, len(symbols), qs.held, qs.pipeline_actionable, qs.last_cycle, qs.queue,
                )

        if ctx.progress is not None:
            ctx.progress.start_stage("execution", symbols_total=len(symbols))

        def _eval_one(symbol: str) -> tuple:
            """('ok', Recommendation), ('err', error_dict) or ('abandoned',
            None) once the cycle was abandoned (pipeline/cycle_abandon.py).
            Never raises."""
            if is_cycle_abandoned(ctx):
                return "abandoned", None
            try:
                garch, forecast, forecast_is_fallback = _select_precomputed_for_row(
                    rows_by_symbol.get(symbol.upper()), reuse_pipeline_compute,
                )
                # The keyword is passed only for a symbol outside the live-quote set,
                # so every other call keeps its exact old shape.
                extra_kwargs = (
                    {"live_quote": False}
                    if live_quote_set is not None and symbol.upper() not in live_quote_set
                    else {}
                )
                rec = _advisory_evaluate(
                    symbol=symbol,
                    position=main_positions.get(symbol) or agentic_positions.get(symbol),
                    market=market,
                    snapshot=snapshot,
                    macro_dto=cycle_macro_dto,
                    macro_dto_is_fallback=cycle_macro_is_fallback,
                    context_extras=context_extras,
                    precomputed_garch=garch,
                    precomputed_forecast=forecast,
                    precomputed_forecast_is_fallback=forecast_is_fallback,
                    # Per call: an abandoned cycle stops persisting at once.
                    persist_forecast=persist_forecast and not is_cycle_abandoned(ctx),
                    **extra_kwargs,
                )
                if (
                    extra_kwargs
                    and str(getattr(rec, "action", "HOLD")).upper() != "HOLD"
                    and getattr(rec, "price_source", None) == "bar_close"
                    and not is_cycle_abandoned(ctx)
                    # A sell-side rec on a symbol neither account holds can never become an
                    # order (the queue builds SELLs for held names only), so it keeps its
                    # bar close rather than buying a live quote nothing uses.
                    and (
                        _is_buy_side(getattr(rec, "action", "HOLD"))
                        or symbol in main_positions
                        or symbol in agentic_positions
                    )
                ):
                    # br15-001: a name the advisory rates actionable for the first time is
                    # outside the live-quote set (the set is built before this cycle's
                    # evaluation). Its bar close must never reach the queue's
                    # decision_price: the agentic preflight's drift veto measures the ask
                    # against it, and a stale-high close (gap down, old bar, unadjusted
                    # split) loosens that veto. Re-evaluate on a live quote; the first
                    # pass already persisted this symbol's forecast.
                    rec = _advisory_evaluate(
                        symbol=symbol,
                        position=main_positions.get(symbol) or agentic_positions.get(symbol),
                        market=market,
                        snapshot=snapshot,
                        macro_dto=cycle_macro_dto,
                        macro_dto_is_fallback=cycle_macro_is_fallback,
                        context_extras=context_extras,
                        precomputed_garch=garch,
                        precomputed_forecast=forecast,
                        precomputed_forecast_is_fallback=forecast_is_fallback,
                        # Deliberately not re-persisted: the first pass already stored this
                        # symbol's forecast, anchored on the bar close it was computed from
                        # (operator 2026-12-02, batch review 16 br002, closed by design).
                        persist_forecast=False,
                    )
                    if getattr(rec, "price_source", None) != "live_quote":
                        # Batch review 16: the retry found no live quote either. The
                        # queue builder holds this intent out of placement
                        # (decision_price_not_live); say so here, where the cause is.
                        telemetry.warning(
                            "Advisory %s %s: no live quote on re-evaluation (price_source=%s); "
                            "the Robinhood queue holds it until a live quote prices it.",
                            symbol, getattr(rec, "action", "?"), getattr(rec, "price_source", None),
                        )
                if ctx.progress is not None:
                    ctx.progress.advance_symbol(f"Advisory: {symbol}")
                return "ok", rec
            except Exception as exc:
                if ctx.progress is not None:
                    ctx.progress.advance_symbol(f"Advisory: {symbol} (failed)")
                return "err", {
                    "symbol": symbol,
                    "stage": "advisory_evaluate",
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }

        from sizing.kelly import sizing_cycle_cache

        workers = max(1, max_workers)
        with sizing_cycle_cache():  # one closed-trades read for the whole universe
            if workers == 1 or len(symbols) <= 1:
                results_by_symbol = {sym: _eval_one(sym) for sym in symbols}
            else:
                with ThreadPoolExecutor(max_workers=min(workers, len(symbols))) as pool:
                    # Each job runs in a copy of this thread's context, so the
                    # cycle quote reuse window (data.market_data.cycle_quote_reuse)
                    # reaches the workers' live quotes; a plain pool drops it.
                    results_by_symbol = dict(zip(
                        symbols, map_in_copied_contexts(pool, _eval_one, symbols),
                    ))

        # Assemble in universe order so the recommendations (and so the queue
        # source) are deterministic regardless of worker completion order.
        recommendations = []
        column_values: dict = {}
        for symbol in symbols:
            kind, payload = results_by_symbol[symbol]
            if kind == "abandoned":
                continue
            if kind != "ok":
                telemetry.warning("Advisory failed for %s: %s", symbol, payload["message"])
                ctx.errors.append(payload)
                continue
            rec = payload
            recommendations.append(rec)
            telemetry.info(
                "  %-6s  %-10s  conviction=%.2f  quality=%-7s  pos=%.1f%%",
                symbol, rec.action, rec.conviction, rec.data_quality,
                rec.suggested_position_pct * 100.0,
            )
            column_values[symbol.upper()] = {
                'Advisory_Action': rec.action,
                'Advisory_Conviction': round(rec.conviction, 4),
                'Advisory_Rationale': rec.rationale,
                'Advisory_Position_Pct': round(rec.suggested_position_pct, 6),
                'Advisory_Data_Quality': rec.data_quality,
            }
        ctx.recommendations = recommendations

        if bool(getattr(settings, "ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY", False)):
            self._save_last_cycle_candidates(ctx, symbols, recommendations, results_by_symbol)

        for col in _ADVISORY_COLUMNS:
            blank = float('nan') if col in _ADVISORY_NUMERIC_COLUMNS else ""
            dashboard_df[col] = dashboard_df['Symbol'].map(
                lambda x, _c=col, _b=blank: column_values.get(str(x).upper(), {}).get(_c, _b)
            )

        telemetry.info(
            "Advisory evaluation complete for %d tickers (%d recommendations).",
            len(symbols), len(recommendations),
        )


# The mode resolver lives in the light pipeline.agentic_queue module (main.py
# read it too); re-exported here under the names 5.2 introduced.
from pipeline.agentic_queue import (  # noqa: E402
    DAEMON_AGENTIC_QUEUE_MODES,
    MODE_USED_KEY,
    OWNER_TOKEN_KEY,
    claim_queue_writer,
    guard_for,
    is_current_queue_writer,
    release_queue_writer,
    resolve_daemon_agentic_queue_mode,
    run_watch_engine,
    send_run_summary_push,
)

SHADOW_OUTPUT_SUBDIR = "shadow"


def shadow_output_dir(output_dir: Any) -> Path:
    """Where the shadow queue lives: ``<OUTPUT_DIR>/shadow``."""
    return Path(output_dir) / SHADOW_OUTPUT_SUBDIR


def shadow_collision_reason(real_dir: Any, shadow_dir: Any) -> Optional[str]:
    """Return why a shadow write could land on a real queue file, or None.

    ``shadow_dir`` is a subdirectory of ``real_dir``, so the plain paths never
    collide. A symlink or hard link could still make them the same file (for
    example ``OUTPUT_DIR/shadow`` pointing back at ``OUTPUT_DIR``), so every
    path the shadow writer touches is compared with its real counterpart after
    resolving links.
    """
    real_dir = Path(real_dir)
    shadow_dir = Path(shadow_dir)
    pairs = (
        ("output dir", real_dir, shadow_dir),
        ("queue_sources dir", real_dir / "queue_sources", shadow_dir / "queue_sources"),
        ("advisory source", real_dir / "queue_sources" / "advisory.json",
         shadow_dir / "queue_sources" / "advisory.json"),
        ("execution queue", real_dir / "execution_queue.json",
         shadow_dir / "execution_queue.json"),
    )
    for label, real_path, shadow_path in pairs:
        try:
            if real_path.resolve() == shadow_path.resolve():
                return f"shadow {label} resolves to the real one ({real_path.resolve()})"
            if real_path.exists() and shadow_path.exists() and os.path.samefile(real_path, shadow_path):
                return f"shadow {label} is the same file as the real one ({real_path})"
        except OSError as exc:
            return f"could not verify the shadow {label} path ({exc})"
    return None


SHADOW_HISTORY_SUBDIR = "history"
# Two files per cycle; 480 files is ~10 days of hourly cycles, enough for
# the 5-trading-day comparison (scripts/compare_shadow_queue.py).
SHADOW_HISTORY_MAX_FILES = 480


def archive_shadow_run(
    shadow_dir: Path, now: datetime, source_path: Optional[Path], queue_path: Optional[Path],
) -> None:
    """Keep a timestamped copy of this cycle's shadow files under
    ``shadow/history/`` so ``scripts/compare_shadow_queue.py`` can find the
    shadow run nearest after the real queue (main.py's, now archived; the live
    shadow files are overwritten every cycle). Only files written THIS cycle are copied: a
    ``None`` queue path means compose wrote nothing, so the previous shadow
    queue is not re-archived under a new timestamp. Best effort; never raises.
    """
    try:
        history = Path(shadow_dir) / SHADOW_HISTORY_SUBDIR
        history.mkdir(parents=True, exist_ok=True)
        stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        for kind, path in (("advisory", source_path), ("execution_queue", queue_path)):
            if path is not None and Path(path).exists():
                (history / f"{stamp}_{kind}.json").write_bytes(Path(path).read_bytes())
        files = sorted(p for p in history.glob("*.json") if p.is_file())
        for old in files[:-SHADOW_HISTORY_MAX_FILES]:
            old.unlink()
    except Exception as exc:  # noqa: BLE001 - archive is diagnostics only
        telemetry.warning("Shadow agentic queue: history archive failed (%s).", exc)


class AgenticQueueStep(PipelineStep):
    """Writes the daemon's copy of the Robinhood execution queue from
    ``ctx.recommendations``, behind ``settings.DAEMON_AGENTIC_QUEUE_MODE``.

    * ``off`` (default): does nothing, so nothing writes the queue (main.py, the old writer, is archived).
    * ``shadow`` (step 5.2): writes ``queue_sources/advisory.json`` and
      ``execution_queue.json`` under ``OUTPUT_DIR/shadow/`` ONLY, with the same
      ``write_advisory_source`` + ``compose_and_emit`` calls main.py's
      ``_run_cycle`` made. ``side_effects=False`` means no push notification,
      no risk-gate alert and no ``risk_gate_blocks.jsonl`` entry. Refuses to
      write if a link makes a shadow path resolve to a real queue path. A
      timestamped copy of each cycle's shadow files goes to
      ``shadow/history/`` for ``scripts/compare_shadow_queue.py``.
    * ``primary`` (step 5.3): the daemon is the writer. In main.py's (archived)
      ``_run_cycle`` order it (1) logs the run summary and sends main.py's
      summary push, (2) runs the symbol watch engine (``watch_state.json`` +
      watch alerts), and (3) writes the REAL ``queue_sources/advisory.json``
      and ``execution_queue.json`` under ``OUTPUT_DIR`` with the same
      ``write_advisory_source`` + ``compose_and_emit`` calls, WITH their side
      effects (the new-intent push, risk-gate alerts and block log), exactly
      as main.py did. main.py skipped all of these in primary
      (``pipeline.agentic_queue.daemon_owns_agentic_side_effects``).

    Skips (and logs why): in every mode, the whole step when the cycle
    stopped, the data is synthetic (a MockDataEngine engine or the empty-fetch
    fallback, ``pipeline/synthetic_gate.py``) or the advisory overlay did not
    finish; the queue write alone when there are no
    recommendations (primary still sends the summary push, which then reports
    the per-symbol errors, and runs the watch engine, as main.py did).

    ``compose_and_emit`` leaves the previous ``execution_queue.json`` in place
    when nothing is composable, the source is stale/corrupt, or the account
    has no positive equity (``execution/compose.py``). Primary keeps that
    exactly: a cycle with no BUY/SELL clearing the 0.85 floor rewrites
    ``advisory.json`` but leaves the old queue file. The skill's
    ``generated_at`` freshness rule is what stops an old queue being placed.

    The mode, ``ROBINHOOD_EXECUTION_MODE`` and ``OUTPUT_DIR`` are captured
    once at step start and passed explicitly, because the daemon can
    hot-reload runtime flags while a cycle runs. The mode actually used is
    recorded in ``ctx.context_extras[MODE_USED_KEY]`` for ``StateSnapshotStep``.

    Run ownership (primary): the step claims a token at start
    (``pipeline.agentic_queue.claim_queue_writer``); the cycle releases it
    when the runner returns or raises (``main_orchestrator._main_body_impl``).
    Every real file commit goes through ``commit_guard``, so if this step
    times out and its thread keeps running after the cycle was marked failed,
    it cannot write the queue, the advisory source or ``watch_state.json``.

    A separate, short, sync step on purpose: if ``AdvisoryOverlayStep`` times
    out, the runner raises and this step never runs for that cycle. Never
    raises (a native crash would take the daemon's APIs down with it; Python
    errors are logged and swallowed).
    """

    name = "agentic_queue"

    def __init__(self, *, clock: Optional[Any] = None) -> None:
        # ``clock`` (a zero-arg callable returning an aware datetime) exists
        # for the frozen-input equivalence test; production uses UTC now.
        self._clock = clock

    def run(self, ctx: RunContext) -> None:
        """Write (or skip) this cycle's daemon queue."""
        token: Optional[int] = None
        try:
            mode = resolve_daemon_agentic_queue_mode(
                getattr(settings, "DAEMON_AGENTIC_QUEUE_MODE", "off")
            )
            execution_mode = str(getattr(settings, "ROBINHOOD_EXECUTION_MODE", "off") or "off")
            output_dir = settings.OUTPUT_DIR
            ctx.context_extras[MODE_USED_KEY] = mode
            if mode == "primary":
                token = claim_queue_writer(ctx.context_extras)
                if token is None:
                    telemetry.warning(
                        "Agentic queue (primary): this cycle already ended (the step "
                        "timed out before it started); nothing written."
                    )
                    return
            self.write_queue(
                ctx, mode=mode, execution_mode=execution_mode, output_dir=output_dir,
                owner_token=token,
            )
        except Exception as exc:  # noqa: BLE001 - must never fail the cycle
            telemetry.warning("Agentic queue step failed (non-critical): %s", exc)
        finally:
            # Normal return: nothing more to write this cycle. (A timed-out
            # thread never gets here in time; the cycle's own finally in
            # main_orchestrator._main_body_impl releases the token instead.)
            release_queue_writer(token)

    @staticmethod
    def cycle_skip_reason(ctx: RunContext) -> Optional[str]:
        """Why this cycle must produce nothing at all (queue, pushes, watch), or None."""
        if ctx.stopped:
            return f"the cycle stopped ({ctx.stop_reason or 'no reason recorded'})"
        if is_cycle_synthetic(ctx):
            return "this cycle ran on synthetic MockDataEngine data"
        if not ctx.context_extras.get("advisory_overlay_ok"):
            return "the advisory overlay did not complete this cycle"
        return None

    @classmethod
    def skip_reason(cls, ctx: RunContext) -> Optional[str]:
        """Why this cycle must not produce a queue, or None."""
        reason = cls.cycle_skip_reason(ctx)
        if reason is not None:
            return reason
        if not ctx.recommendations:
            return "there are no recommendations"
        return None

    def _now(self) -> datetime:
        return self._clock() if self._clock is not None else datetime.now(timezone.utc)

    def write_queue(
        self,
        ctx: RunContext,
        *,
        mode: str,
        execution_mode: str,
        output_dir: Any,
        owner_token: Optional[int] = None,
    ) -> Optional[Path]:
        """Write this cycle's queue for ``mode``.

        Returns the written ``execution_queue.json`` path (the shadow one in
        shadow mode, the real one in primary), or None when nothing was
        written (mode off, a skip reason, a refused path, lost ownership, or
        ``compose_and_emit`` writing nothing, e.g. ``execution_mode=off``).
        ``owner_token`` is the primary-mode ownership token; when None in
        primary (a direct call, e.g. from a test) one is claimed and released
        here.
        """
        mode = resolve_daemon_agentic_queue_mode(mode)
        if mode == "off":
            telemetry.debug("DAEMON_AGENTIC_QUEUE_MODE=off — daemon writes no execution queue.")
            return None
        if mode == "primary":
            own_token = owner_token is None
            token = claim_queue_writer() if own_token else owner_token
            try:
                return self._write_primary(
                    ctx, execution_mode=execution_mode, output_dir=output_dir, token=token,
                )
            finally:
                if own_token:
                    release_queue_writer(token)
        return self._write_shadow(ctx, execution_mode=execution_mode, output_dir=output_dir)

    def _write_shadow(self, ctx: RunContext, *, execution_mode: str, output_dir: Any) -> Optional[Path]:
        reason = self.skip_reason(ctx)
        if reason is not None:
            telemetry.info("Shadow agentic queue skipped: %s.", reason)
            return None

        real_dir = Path(output_dir)
        shadow_dir = shadow_output_dir(real_dir)
        shadow_dir.mkdir(parents=True, exist_ok=True)
        collision = shadow_collision_reason(real_dir, shadow_dir)
        if collision is not None:
            telemetry.error("Shadow agentic queue refused: %s.", collision)
            return None

        from execution.compose import compose_and_emit, write_advisory_source
        from execution.queue_builder import normalize_symbol_sectors

        now = self._now()
        source_path = write_advisory_source(ctx.recommendations, output_dir=shadow_dir, now=now)
        if source_path is None:
            telemetry.warning("Shadow agentic queue: advisory source write failed; no queue composed.")
            return None
        queue_path = compose_and_emit(
            ctx.snapshot,
            output_dir=shadow_dir,
            mode=execution_mode,
            now=now,
            macro_dto=ctx.macro_dto,
            side_effects=False,
            agentic_positions=ctx.context_extras.get("agentic_positions"),
            symbol_sectors=normalize_symbol_sectors(ctx.recommendations),
        )
        if queue_path is None:
            telemetry.info(
                "Shadow agentic queue: advisory source written to %s; no queue composed "
                "(ROBINHOOD_EXECUTION_MODE=%s, or nothing composable -- any previous shadow "
                "queue is left in place).",
                source_path, execution_mode,
            )
        else:
            telemetry.info("Shadow agentic queue written → %s", queue_path)
        archive_shadow_run(shadow_dir, now, source_path, queue_path)
        return queue_path

    def _write_primary(
        self, ctx: RunContext, *, execution_mode: str, output_dir: Any, token: int,
    ) -> Optional[Path]:
        reason = self.cycle_skip_reason(ctx)
        if reason is not None:
            telemetry.info(
                "Agentic queue (primary) skipped: %s. No queue write, watch alerts or "
                "summary push this cycle; the previous queue is left in place.", reason,
            )
            return None
        real_dir = Path(output_dir)

        # (1) main.py's summary push.
        try:
            started_at = ctx.started_at
            if started_at.tzinfo is None:
                started_at = started_at.astimezone()  # naive local -> aware
            send_run_summary_push(
                ctx.recommendations, ctx.errors,
                started_at=started_at, owner_token=token,
            )
        except Exception as exc:  # noqa: BLE001
            telemetry.warning("Run-summary push failed (non-critical): %s", exc)

        # (2) main.py's symbol watch engine, same inputs.
        run_watch_engine(
            ctx.recommendations,
            rules_file=settings.WATCH_RULES_FILE,
            state_path=real_dir / "watch_state.json",
            dashboard_url=settings.NTFY_DASHBOARD_URL,
            owner_token=token,
        )

        # (3) the real queue.
        if not ctx.recommendations:
            telemetry.info(
                "Agentic queue (primary): no recommendations this cycle; queue not written "
                "(the previous advisory.json and execution_queue.json are left in place)."
            )
            return None
        if not is_current_queue_writer(token):
            telemetry.warning(
                "Agentic queue (primary): this cycle no longer owns the queue "
                "(it timed out or a newer cycle started); nothing written."
            )
            return None

        from execution.compose import compose_and_emit, write_advisory_source
        from execution.queue_builder import normalize_symbol_sectors

        guard = guard_for(token)
        now = self._now()
        source_path = write_advisory_source(
            ctx.recommendations, output_dir=real_dir, now=now, commit_guard=guard,
        )
        if source_path is None:
            telemetry.warning(
                "Agentic queue (primary): advisory source not written; no queue composed."
            )
            return None
        queue_path = compose_and_emit(
            ctx.snapshot,
            output_dir=real_dir,
            mode=execution_mode,
            now=now,
            macro_dto=ctx.macro_dto,
            commit_guard=guard,
            agentic_positions=ctx.context_extras.get("agentic_positions"),
            symbol_sectors=normalize_symbol_sectors(ctx.recommendations),
        )
        if queue_path is None:
            telemetry.info(
                "Agentic queue (primary): advisory source written to %s; no queue composed "
                "(ROBINHOOD_EXECUTION_MODE=%s, nothing composable, or ownership lost) -- "
                "the previous execution_queue.json is left in place.",
                source_path, execution_mode,
            )
        else:
            telemetry.info("Robinhood execution queue emitted → %s", queue_path)
        return queue_path


class PaperCorporateActionsStep(PipelineStep):
    """Applies stock splits and cash dividends to the paper
    ledger, and to the paper-lab and paper-sleeves ledgers once they exist
    (``execution/paper_corporate_actions.py``; their reports go to
    ``context_extras["paper_corporate_actions_lab"]`` / ``["..._sleeves"]``).
    One ``FetchMemo`` per run: each symbol's splits and dividends are fetched
    from FMP at most once per cycle across the three ledgers. Right after
    ``AsyncDataFetchStep``: the first point the cycle knows whether its data is
    synthetic, and before any step marks or trades the paper account.

    Paper ledger only (never the Robinhood account), so ``ADVISORY_ONLY`` does
    not gate it; ``PAPER_CORPORATE_ACTIONS_ENABLED`` does. Writes nothing on a
    synthetic, abandoned or forced-account (dry-run) cycle, and checks
    ``should_persist(ctx)`` again before every write. Each symbol is fetched
    from FMP once per ET session; FMP unavailable = nothing applied, retried
    next cycle. Never raises.
    """
    name = "paper_corporate_actions"

    async def run(self, ctx: RunContext) -> None:
        if not getattr(settings, "PAPER_CORPORATE_ACTIONS_ENABLED", True):
            return
        if not should_persist(ctx) or ctx.force_account:
            telemetry.info("Paper corporate actions skipped: synthetic, abandoned or dry-run cycle.")
            return
        memo = self._fetch_memo()
        try:
            from data.paper_account_store import PaperAccountStore
            from execution.paper_corporate_actions import run_paper_corporate_actions

            def _run() -> Any:
                return run_paper_corporate_actions(
                    PaperAccountStore(), may_persist=lambda: should_persist(ctx),
                    **self._memo_kwargs(run_paper_corporate_actions, memo))

            report = await asyncio.to_thread(_run)
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: never crash the cycle
            telemetry.error(f"Paper corporate actions failed (nothing applied this cycle): {exc}")
            report = None
        # The paper-sleeves ledger (execution/paper_sleeves_ledger.py) gets the
        # same splits and dividends for the positions it holds; sleeve
        # positions still on the main account keep the main run's. Its own
        # store, so its own once-per-session check markers; the shared memo
        # means no second FMP fetch for a symbol main already asked about.
        sleeves_report = await asyncio.to_thread(self._run_sleeves, ctx, memo)
        if sleeves_report is not None:
            ctx.context_extras["paper_corporate_actions_sleeves"] = sleeves_report.to_dict()
            self._log(sleeves_report, "sleeves ledger")
        # The paper-lab ledger gets the same splits and dividends (lab_README.md
        # phase 2 prerequisite, before the lab trades from 2026-12-01). Its own
        # store, so its own once-per-session FMP check markers; nothing held =
        # no FMP call. Independent of the main ledger's run: one failing never
        # skips the other.
        lab_report = await asyncio.to_thread(self._run_lab, ctx, memo)
        if lab_report is not None:
            ctx.context_extras["paper_corporate_actions_lab"] = lab_report.to_dict()
            self._log(lab_report, "lab ledger")
        # The agent-test ledger (execution/paper_agent_ledger.py): same splits
        # and dividends, its own store; nothing held = no FMP call.
        agent_report = await asyncio.to_thread(self._run_agent, ctx, memo)
        if agent_report is not None:
            ctx.context_extras["paper_corporate_actions_agent"] = agent_report.to_dict()
            self._log(agent_report, "agent ledger")
        if report is None:
            return
        ctx.context_extras["paper_corporate_actions"] = report.to_dict()
        self._log(report, "main ledger")

    @staticmethod
    def _fetch_memo() -> Any:
        try:
            from execution.paper_corporate_actions import FetchMemo

            return FetchMemo()
        except Exception as exc:  # noqa: BLE001 -- each ledger then fetches on its own
            telemetry.warning(f"Paper corporate actions: no shared fetch memo ({exc}).")
            return None

    @staticmethod
    def _memo_kwargs(fn: Any, memo: Any) -> Dict[str, Any]:
        """The memo's fetchers, only for a runner that names those parameters
        (a test stand-in keeps its call shape)."""
        if memo is None or not (_accepts_kwarg(fn, "fetch_splits") and _accepts_kwarg(fn, "fetch_dividends")):
            return {}
        return {"fetch_splits": memo.splits, "fetch_dividends": memo.dividends}

    @staticmethod
    def _calendar_kwargs(fn: Any, memo: Any) -> Dict[str, Any]:
        """The split and dividend calendar gates' inputs (lab ledger only), for a
        runner that names them and a memo that can serve them."""
        out: Dict[str, Any] = {}
        if memo is None:
            return out
        if _accepts_kwarg(fn, "split_calendar") and _accepts_kwarg(fn, "memo_holds_splits"):
            out.update({"split_calendar": memo.split_calendar, "memo_holds_splits": memo.holds_splits})
        if (_accepts_kwarg(fn, "dividend_calendar") and _accepts_kwarg(fn, "memo_holds_dividends")
                and hasattr(memo, "dividend_calendar") and hasattr(memo, "holds_dividends")):
            out.update({"dividend_calendar": memo.dividend_calendar,
                        "memo_holds_dividends": memo.holds_dividends})
        return out

    @staticmethod
    def _run_lab(ctx: RunContext, memo: Any = None) -> Any:
        """The lab ledger's corporate actions, or None when it is disabled, not
        created yet (never created here), or the run failed (logged)."""
        try:
            from execution import paper_lab_ledger as _pll
            from execution.paper_corporate_actions import run_paper_corporate_actions

            url, _reason = _pll.lab_ledger_url()
            if url is None or not _pll._lab_database_exists(url):
                return None
            store = _pll.open_lab_store()
            if store is None:
                return None
            try:
                # Only the lab ledger gets the split and dividend calendar gates (the split gate
                # has the lab marks' price-evidence backstop; a late dividend is booked by the
                # weekly full check); main and sleeves keep the daily per-symbol check.
                return run_paper_corporate_actions(
                    store, may_persist=lambda: should_persist(ctx),
                    **PaperCorporateActionsStep._memo_kwargs(run_paper_corporate_actions, memo),
                    **PaperCorporateActionsStep._calendar_kwargs(run_paper_corporate_actions, memo))
            finally:
                store.release()
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
            telemetry.error(f"Paper corporate actions (lab ledger) failed (nothing applied): {exc}")
            return None

    @staticmethod
    def _run_sleeves(ctx: RunContext, memo: Any = None) -> Any:
        """The paper-sleeves ledger's corporate actions, or None when it is
        disabled, not created yet (never created here), or the run failed
        (logged)."""
        try:
            from execution import paper_sleeves_ledger as _psl
            from execution.paper_corporate_actions import run_paper_corporate_actions

            url, _reason = _psl.sleeves_ledger_url()
            if url is None or not _psl._database_exists(url):
                return None
            store = _psl.open_sleeves_store()
            if store is None:
                return None
            try:
                return run_paper_corporate_actions(
                    store, may_persist=lambda: should_persist(ctx),
                    **PaperCorporateActionsStep._memo_kwargs(run_paper_corporate_actions, memo))
            finally:
                store.release()
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
            telemetry.error(f"Paper corporate actions (sleeves ledger) failed (nothing applied): {exc}")
            return None

    @staticmethod
    def _run_agent(ctx: RunContext, memo: Any = None) -> Any:
        """The agent-test ledger's corporate actions, or None when it is
        disabled, not created yet (never created here), or the run failed
        (logged)."""
        try:
            from execution import paper_agent_ledger as _pal
            from execution.paper_corporate_actions import run_paper_corporate_actions

            url, _reason = _pal.agent_ledger_url()
            if url is None or not _pal.database_exists(url):
                return None
            store = _pal.open_agent_store()
            if store is None:
                return None
            try:
                return run_paper_corporate_actions(
                    store, may_persist=lambda: should_persist(ctx),
                    **PaperCorporateActionsStep._memo_kwargs(run_paper_corporate_actions, memo))
            finally:
                store.release()
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
            telemetry.error(f"Paper corporate actions (agent ledger) failed (nothing applied): {exc}")
            return None

    @staticmethod
    def _log(report: Any, which: str) -> None:
        applied = [s for s in report.splits if s.get("status") == "applied"]
        booked = [d for d in report.dividends if d.get("status") == "applied"]
        if applied or booked or report.payments or report.fetch_failed or report.new_attention:
            telemetry.info(
                "Paper corporate actions, %s (%s): %d split(s) applied, %d dividend(s) booked, "
                "%d dividend payment(s), %d fetch/symbol failure(s) (retried next cycle), "
                "%d new item(s) needing review.",
                which, report.session_date, len(applied), len(booked), len(report.payments),
                len(report.fetch_failed), len(report.new_attention),
            )
        # The split calendar gate's counterpart of the dividend line below (lab ledger only:
        # the other ledgers leave both lists empty, so they log nothing). Telemetry about a
        # saving must never fail a cycle (CONSTRAINT #6): any error here is dropped.
        try:
            split_skipped = getattr(report, "split_calendar_skipped", None) or []
            split_disagreed = getattr(report, "calendar_disagreements", None) or []
            if split_skipped or split_disagreed:
                telemetry.info(
                    "Paper corporate actions, %s (%s): %d split call(s) skipped by the calendar, "
                    "%d calendar row(s) /splits did not list.",
                    which, report.session_date, len(split_skipped), len(split_disagreed))
        except Exception:  # noqa: BLE001 -- CONSTRAINT #6: a log line never fails the cycle
            logger.debug("Paper corporate actions: split calendar telemetry line skipped.", exc_info=True)
        skipped = getattr(report, "dividend_calendar_skipped", None) or []
        disagreed = getattr(report, "dividend_calendar_disagreements", None) or []
        if skipped or disagreed:
            telemetry.info(
                "Paper corporate actions, %s (%s): %d dividend call(s) skipped by the calendar, "
                "%d calendar row(s) /dividends did not list.",
                which, report.session_date, len(skipped), len(disagreed))
        if report.attention:
            telemetry.warning(
                "Paper corporate actions, %s: %d ledger item(s) need operator review (see "
                "context paper_corporate_actions%s.attention).", which, len(report.attention),
                {"lab ledger": "_lab", "sleeves ledger": "_sleeves"}.get(which, ""))


class BrokerExecutionStep(PipelineStep):
    """Executes gated paper orders on the local FMP paper ledger
    (``main_orchestrator._execute_broker_orders``) from the strategy Kelly
    targets. Separate from the Robinhood queue (``AgenticQueueStep``).

    Before step 5.2 this step also ran the advisory overlay; that now lives in
    ``AdvisoryOverlayStep``, which runs first.
    """
    name = "execution"

    async def run(self, ctx: RunContext) -> None:
        """Execute gated BUY/SELL orders on the paper ledger (never when going live)."""
        import main_orchestrator

        if ctx.dashboard_df is None or ctx.dashboard_df.empty:
            return

        # 6. Broker Execution
        # ctx.force_account IS the cycle's effective dry run: main_orchestrator.
        # _main_body_impl sets it from --dry-run OR settings.DRY_RUN, and it
        # reaches OrderManager(dry_run=...) inside _execute_broker_orders
        # (pinned end to end by tests/test_main_orchestrator.py::
        # TestDryRunReachesTheRunContext, sw096).
        effective_dry_run = ctx.force_account

        # Synthetic-data gate (Finding 1, pipeline/synthetic_gate.py): a cycle
        # on MockDataEngine data -- the engine itself (no FRED key, a failed
        # FRED check in the daemon, an injected engine) or AsyncDataFetchStep's
        # empty-fetch fallback (a total market-data outage) -- must NEVER
        # submit a paper broker order priced off flat $10 fabricated data.
        # Checked BEFORE the ADVISORY_ONLY/broker-credential branches below,
        # and returns unconditionally without calling main_orchestrator.
        # _execute_broker_orders. This never touches broker-selection code --
        # that selection happens one layer deeper inside _execute_broker_orders,
        # keyed off execution.broker_selection.resolve_broker_backend().
        if is_cycle_synthetic(ctx):
            telemetry.critical(
                "Synthetic (MockDataEngine) data detected for this cycle -- "
                "skipping broker execution entirely regardless of "
                "ADVISORY_ONLY/broker credentials to avoid submitting orders "
                "off fabricated prices."
            )
            return
        if is_cycle_abandoned(ctx):
            telemetry.warning(
                "Broker execution skipped: the cycle was abandoned ({}).".format(
                    abandon_reason(ctx) or "no reason recorded"
                )
            )
            return

        # Off the event loop: the clock may call FMP (market hours).
        clock = await asyncio.to_thread(_record_broker_market_clock, ctx)
        if getattr(settings, "ADVISORY_ONLY", True):
            telemetry.info(
                "📋 ADVISORY_ONLY=True — pipeline produced %d signals; broker "
                "execution is disabled for this run.",
                0 if ctx.dashboard_df is None else len(ctx.dashboard_df),
            )
        elif not ctx.dashboard_df.empty:
            # Going live (PAPER_TRADING=False) is handled inside:
            # resolve_broker_backend() returns None and no order is placed.
            # A zero-Kelly BUY with unmeasured GARCH vol gets no cold-start
            # probe (``main_orchestrator._probe_weight_for_row``: vol_unmeasured).
            broker_kwargs: dict = {}
            # The same clock reading RuleShadowStep reuses (only to a callee
            # that names the parameter; a stand-in keeps its call shape).
            if clock is not None and _accepts_kwarg(main_orchestrator._execute_broker_orders, "market_open"):
                broker_kwargs["market_open"] = bool(clock["open"])
            # The paper session of that reading ("regular"/"pre"/"post"/None)
            # and, in pre/post, the cycle's one shared quote book (held paper
            # symbols prefetched first: every strategy's exits and stops).
            if clock is not None and _accepts_kwarg(main_orchestrator._execute_broker_orders, "paper_session"):
                broker_kwargs["paper_session"] = clock.get("session") or "closed"
            # The broker orders prefetch it once, inside their own gates
            # (main_pipeline's held names first, then its BUY candidates; the
            # sleeves prefetch their own held names when they run).
            book = _cycle_quote_book(ctx)
            if book is not None and _accepts_kwarg(main_orchestrator._execute_broker_orders, "quote_book"):
                broker_kwargs["quote_book"] = book
            # The cycle's BUY-candidate decisions, copied back in memory for
            # RuleShadowStep's entry-rule arms (S3).
            candidates_out: dict = {}
            if _accepts_kwarg(main_orchestrator._execute_broker_orders, "entry_candidates_out"):
                broker_kwargs["entry_candidates_out"] = candidates_out
            # main_pipeline's decision-time extended-hours bids (pre/post
            # only), copied back for RuleShadowStep's mirrored legs.
            ext_quotes_out: dict = {}
            if _accepts_kwarg(main_orchestrator._execute_broker_orders, "ext_quotes_out"):
                broker_kwargs["ext_quotes_out"] = ext_quotes_out
            await main_orchestrator._execute_broker_orders(
                ctx.dashboard_df, effective_dry_run, macro_dto=ctx.macro_dto,
                # Entry-decision log: checked at write time, so a cycle that is
                # abandoned mid-step writes nothing (pipeline/cycle_abandon.py).
                may_persist=lambda: should_persist(ctx),
                **broker_kwargs,
            )
            # Handed off even with no BUY candidate (``candidates == []``): a
            # session the live loop ran with nothing to buy is a measured zero
            # for the S3 arms (it gets its run marker). Nothing published
            # (no recorder, log write failed) leaves the key unset.
            if isinstance(candidates_out.get("candidates"), list):
                ctx.context_extras[_ENTRY_CANDIDATES_KEY] = candidates_out
            if isinstance(ext_quotes_out.get("reasons"), dict):
                ctx.context_extras[_MAIN_EXT_QUOTES_KEY] = ext_quotes_out
            _log_ext_book_stats(ctx, "execution")


class StrategyForwardTestStep(PipelineStep):
    """Paper-trades every SPY timing strategy variant as its own sleeve
    (``execution/forward_test_sleeves.py``), after main_pipeline's own paper
    orders so main_pipeline gets the account's cash first.

    Same gates as ``BrokerExecutionStep``: nothing on a synthetic or
    abandoned cycle (checked again before the targets file is written),
    ``ADVISORY_ONLY``, going live, or outside regular US hours. Bounded by
    ``PIPELINE_STEP_TIMEOUT_SECONDS``; never raises.
    """
    name = "forward_test"

    async def run(self, ctx: RunContext) -> None:
        if not getattr(settings, "FORWARD_TEST_ENABLED", True):
            return
        if not should_persist(ctx):
            telemetry.info("Forward-test sleeves skipped: synthetic or abandoned cycle.")
            return
        try:
            from execution.forward_test_sleeves import run_forward_tests, write_targets_file

            timeout = float(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 300) or 300)
            report = await asyncio.wait_for(
                run_forward_tests(
                    bars_by_symbol=ctx.tech_raw,
                    macro_dto=ctx.macro_dto,
                    dry_run=bool(ctx.force_account),
                    may_persist=lambda: should_persist(ctx),
                    # The shared quote book only (the sleeve reads its own clock).
                    **_clock_kwargs(ctx, run_forward_tests),
                ),
                timeout=timeout,
            )
            ctx.context_extras["forward_test"] = {
                "ran": report.ran, "reason": report.reason,
                "orders": sum(len(s.get("orders") or []) for s in report.sleeves),
            }
            _log_ext_book_stats(ctx, "forward_test")
            if report.ran and should_persist(ctx):
                await asyncio.to_thread(write_targets_file, report, Path(settings.OUTPUT_DIR))
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            telemetry.error(f"Forward-test sleeves failed: {exc}")


class ModuleSleeveStep(PipelineStep):
    """Paper-trades every registered SignalModule as its own long-only top-K
    sleeve, plus a random control (``execution/module_sleeves.py``), after
    main_pipeline's paper orders and the forward-test sleeves so both get the
    account's cash first.

    Ranks this cycle's raw per-module scores (``_SIGNAL_MODULE_SCORES_KEY``,
    published by StrategyEvalStep), never the DB. Same gates as
    ``StrategyForwardTestStep``: nothing on a synthetic or abandoned cycle
    (checked again before every write), ``ADVISORY_ONLY``, going live, or
    outside regular US hours. Bounded by ``PIPELINE_STEP_TIMEOUT_SECONDS``;
    never raises.
    """
    name = "module_sleeves"

    async def run(self, ctx: RunContext) -> None:
        if not getattr(settings, "MODULE_SLEEVES_ENABLED", True):
            return
        if not should_persist(ctx):
            telemetry.info("Module sleeves skipped: synthetic or abandoned cycle.")
            return
        try:
            from execution.module_sleeves import run_module_sleeves, write_targets_file

            timeout = float(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 300) or 300)
            output_dir = Path(settings.OUTPUT_DIR)
            report = await asyncio.wait_for(
                run_module_sleeves(
                    scores_payload=ctx.context_extras.get(_SIGNAL_MODULE_SCORES_KEY),
                    macro_dto=ctx.macro_dto,
                    dry_run=bool(ctx.force_account),
                    may_persist=lambda: should_persist(ctx),
                    output_dir=output_dir,
                    # The shared quote book only (the sleeve reads its own clock).
                    **_clock_kwargs(ctx, run_module_sleeves),
                ),
                timeout=timeout,
            )
            ctx.context_extras["module_sleeves"] = {
                "ran": report.ran, "reason": report.reason,
                "orders": sum(1 for s in report.sleeves for o in (s.get("orders") or [])
                              if o.get("status") not in ("skipped", "deferred")),
                "deferred": report.deferred,
            }
            _log_ext_book_stats(ctx, "module_sleeves")
            if report.ran and should_persist(ctx):
                await asyncio.to_thread(write_targets_file, report, output_dir)
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            telemetry.error(f"Module sleeves failed: {exc}")


class RuleShadowStep(PipelineStep):
    """Advances the pre-registered rule studies' shadow ledger
    (``execution/rule_shadow.py``, studies in ``execution/rule_studies.py``,
    table ``rule_shadow_legs``) right after ``BrokerExecutionStep``.

    Each new main_pipeline paper entry opens one virtual leg per study arm at
    main_pipeline's own entry price; every regular-hours cycle evaluates the
    open legs on this cycle's dashboard rows (signal exit, then the arm's ATR
    stop). Places no orders and touches neither the paper account, the
    feature freeze nor Kelly, so ``ADVISORY_ONLY`` does not gate it. Writes
    nothing on a synthetic, abandoned or forced-account (dry-run) cycle,
    checked again before every write. Bounded by
    ``PIPELINE_STEP_TIMEOUT_SECONDS``; never raises.
    """
    name = "rule_shadow"

    async def run(self, ctx: RunContext) -> None:
        if not getattr(settings, "RULE_STUDIES_ENABLED", True):
            return
        frames = [f for f in (ctx.dashboard_df, ctx.context_extras.get(_RULE_STUDY_OBSERVE_ROWS_KEY))
                  if isinstance(f, pd.DataFrame) and not f.empty]
        if not frames:
            return
        shadow_rows = frames[0] if len(frames) == 1 else pd.concat(frames, ignore_index=True)
        if not should_persist(ctx) or ctx.force_account:
            telemetry.info("Rule-study shadow ledger skipped: synthetic, abandoned or dry-run cycle.")
            return
        try:
            from datetime import datetime, timezone

            from data.paper_account_store import PaperAccountStore
            from data.rule_shadow_store import RuleShadowStore
            from execution.rule_shadow import run_rule_shadow
            from shared.market_hours import is_us_market_open_now

            clock = ctx.context_extras.get(_BROKER_MARKET_CLOCK_KEY)
            session_known = False
            session = None
            if isinstance(clock, dict) and isinstance(clock.get("at"), datetime):
                # The session decision BrokerExecutionStep acted on this cycle.
                now, market_open = clock["at"], bool(clock.get("open"))
                if "session" in clock:
                    session_known, session = True, clock.get("session")
            else:
                now = datetime.now(timezone.utc)
                market_open = None
            book = _cycle_quote_book(ctx)
            timeout = float(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 300) or 300)
            # wait_for only stops WAITING: the worker thread keeps running.
            # Setting this on a timeout (or cancellation) makes the next
            # may_persist() False, so a leftover thread writes nothing more
            # (docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md).
            stop = threading.Event()

            # Entry-rule arms (S3) decide from this cycle's BUY candidates;
            # passed only to a runner that names the parameter.
            shadow_kwargs: dict = {}
            entry_candidates = ctx.context_extras.get(_ENTRY_CANDIDATES_KEY)
            if entry_candidates is not None and _accepts_kwarg(run_rule_shadow, "entry_candidates"):
                shadow_kwargs["entry_candidates"] = entry_candidates
            # Deferral studies (S4): arm B opens only in a cycle that STARTED
            # after the open plus the bars-cache TTL; unknown = wait.
            started_at = getattr(ctx, "started_at", None)
            if isinstance(started_at, datetime) and _accepts_kwarg(run_rule_shadow, "cycle_started_at"):
                # RunContext.started_at is naive local time (datetime.now()).
                shadow_kwargs["cycle_started_at"] = (
                    started_at.astimezone() if started_at.tzinfo is None else started_at
                ).astimezone(timezone.utc)

            def _run() -> dict:
                is_open = market_open if market_open is not None else bool(is_us_market_open_now(now))
                if _accepts_kwarg(run_rule_shadow, "paper_session"):
                    # The shadow evaluates in every paper session (regular,
                    # pre, post) with the same quotes the orders used.
                    from execution.extended_quotes import ExtendedQuoteBook, resolve_paper_session

                    sess = session if session_known else resolve_paper_session(now, lambda _n: is_open)
                    shadow_kwargs["paper_session"] = sess
                    if sess in ("pre", "post"):
                        shadow_kwargs["quote_book"] = book if book is not None else ExtendedQuoteBook()
                        # main_pipeline's decision-time bids: the legs that
                        # mirror its positions exit on them, not a later quote.
                        main_ext = ctx.context_extras.get(_MAIN_EXT_QUOTES_KEY)
                        if main_ext is not None and _accepts_kwarg(run_rule_shadow, "main_ext_quotes"):
                            shadow_kwargs["main_ext_quotes"] = main_ext
                return run_rule_shadow(
                    dashboard_df=shadow_rows,
                    store=RuleShadowStore(),
                    paper_store=PaperAccountStore(readonly=True),
                    now=now,
                    may_persist=lambda: not stop.is_set() and should_persist(ctx),
                    market_open=is_open,
                    **shadow_kwargs,
                )

            try:
                summary = await asyncio.wait_for(asyncio.to_thread(_run), timeout=timeout)
            except asyncio.TimeoutError:
                stop.set()
                telemetry.error(
                    f"Rule-study shadow ledger timed out after {timeout:g}s; "
                    "its worker thread writes nothing more this cycle."
                )
                return
            except asyncio.CancelledError:
                stop.set()
                raise
            ctx.context_extras["rule_shadow"] = summary
            _log_ext_book_stats(ctx, "rule_shadow")
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            telemetry.error(f"Rule-study shadow ledger failed: {exc}")


def _rule_arm_rows_by_symbol(frames: List[pd.DataFrame]) -> Dict[str, Dict[str, Any]]:
    """``{SYMBOL: row}`` for the rule-arm sleeves: the cycle's dashboard rows
    plus the rule-study observe-only rows (sleeve-held names main_pipeline no
    longer tracks). Where a symbol has several rows, the first one carrying
    an exit signal wins (the live exit loop exits on any row), else the
    first row."""
    from main_orchestrator import EXIT_SIGNALS

    out: Dict[str, Dict[str, Any]] = {}
    for frame in frames:
        for row in frame.to_dict("records"):
            sym = str(row.get("Symbol") or "").strip().upper()
            if not sym:
                continue
            is_exit = str(row.get("Action Signal") or "").strip().upper() in EXIT_SIGNALS
            have = out.get(sym)
            if have is None:
                out[sym] = row
            elif is_exit and str(have.get("Action Signal") or "").strip().upper() not in EXIT_SIGNALS:
                out[sym] = row
    return out


class RuleArmSleeveStep(PipelineStep):
    """Paper-trades every arm of each active entry-rule study (S3) as its own
    sleeve, ``rulearm/<study>/<arm>`` (``execution/rule_arm_sleeves.py``):
    exits first (the live signal exits and ATR stop), then entries from this
    cycle's main_pipeline BUY candidates under each arm's rules. Arm A runs
    too, as the like-for-like control; sizing-only arms (S3's D and E) get no
    sleeve; with ``RULE_ARM_SLEEVES_ENABLED`` off it runs exits only. It runs after ``ModuleSleeveStep``, last before the snapshot, so
    the other sleeves never wait behind its order pacer and get the account's
    cash first. The runner re-reads the real clock before ordering (the
    broker clock only fixes the session date and the candidates' freshness).

    Same gates as the other sleeves (checked by the runner): nothing on a
    synthetic, abandoned or forced-account cycle (``may_persist`` re-checked
    before every order), ``ADVISORY_ONLY``, going live, or outside regular US
    hours; the kill switch and risk gate act through OrderManager. Sleeve
    trades never count toward the freeze, never reach transactions_store and
    never enter main_pipeline's risk context. Bounded by
    ``PIPELINE_STEP_TIMEOUT_SECONDS``; never raises.
    """
    name = "rule_arm_sleeves"

    async def run(self, ctx: RunContext) -> None:
        # No RULE_ARM_SLEEVES_ENABLED gate here: with it off the runner still
        # runs the exits for held rulearm/ positions (and opens nothing), so
        # turning the sleeves off never strands a real paper position.
        if not should_persist(ctx) or ctx.force_account:
            telemetry.info("Rule-arm sleeves skipped: synthetic, abandoned or dry-run cycle.")
            return
        frames = [f for f in (ctx.dashboard_df, ctx.context_extras.get(_RULE_STUDY_OBSERVE_ROWS_KEY))
                  if isinstance(f, pd.DataFrame) and not f.empty]
        timeout = float(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 300) or 300)
        # wait_for only stops WAITING; a set stop makes may_persist() False so
        # nothing more is ordered for an abandoned cycle.
        stop = threading.Event()
        try:
            from datetime import datetime

            from execution.rule_arm_sleeves import run_rule_arm_sleeves

            rows_by_symbol = _rule_arm_rows_by_symbol(frames)
            clock = ctx.context_extras.get(_BROKER_MARKET_CLOCK_KEY)
            now = None
            market_open = None
            if isinstance(clock, dict) and isinstance(clock.get("at"), datetime):
                # The session decision BrokerExecutionStep acted on this cycle.
                now = clock["at"]
                _open = bool(clock.get("open"))
                market_open = lambda _now: _open  # noqa: E731
            arm_kwargs: dict = {}
            book = _cycle_quote_book(ctx)
            if book is not None and _accepts_kwarg(run_rule_arm_sleeves, "quote_book"):
                arm_kwargs["quote_book"] = book
            report = await asyncio.wait_for(
                run_rule_arm_sleeves(
                    entry_candidates=ctx.context_extras.get(_ENTRY_CANDIDATES_KEY),
                    rows_by_symbol=rows_by_symbol,
                    macro_dto=ctx.macro_dto,
                    now=now,
                    market_open=market_open,
                    **arm_kwargs,
                    may_persist=lambda: not stop.is_set() and should_persist(ctx),
                    # The runner stops ordering (deferred, counted) before wait_for
                    # would cancel it mid-order.
                    deadline_s=0.8 * timeout,
                ),
                timeout=timeout,
            )
            summary = report.to_dict() if hasattr(report, "to_dict") else report
            ctx.context_extras["rule_arm_sleeves"] = summary
            _log_ext_book_stats(ctx, "rule_arm_sleeves")
        except asyncio.TimeoutError:
            stop.set()
            ctx.context_extras["rule_arm_sleeves"] = {"ran": False, "reason": "timed_out"}
            telemetry.error(f"Rule-arm sleeves timed out after {timeout:g}s; nothing more is ordered this cycle.")
        except asyncio.CancelledError:
            stop.set()
            raise
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            telemetry.error(f"Rule-arm sleeves failed: {exc}")


class LabSleeveStep(PipelineStep):
    """Paper-trades the paper lab's eligible arms on the SEPARATE paper-lab
    ledger (``execution/lab_sleeves.py``; ``docs/experiments/lab_README.md``
    phase 2), toward the target books the nightly lab-scheduler stage froze,
    at the first regular-hours cycle of each fill day, from
    ``PAPER_LAB_START_DATE``. Last before the snapshot: its own ledger and cash,
    so it never delays main_pipeline or the other sleeves within a cycle. On a
    fill day with many orders (the first session of a month, when the weekly,
    monthly and quarterly arms coincide) the 60/min lab rate can hold this step
    for most of its deadline (0.8 x ``PIPELINE_STEP_TIMEOUT_SECONDS``), so the
    NEXT cycle starts that much later (batch review #10; ``docs/RUNBOOK.md``
    §3.25).

    Same gates as the other sleeves (checked by the runner): nothing on a
    synthetic, abandoned or forced-account cycle (``may_persist`` re-checked
    before every write and order), ``LAB_SLEEVES_ENABLED``, ``ADVISORY_ONLY``,
    going live, outside regular hours, or while the lab's safety stops hold a
    sleeve (``execution/lab_safety_stops.py::trading_status``). Lab trades never
    reach the main account, the feature freeze, Kelly or main_pipeline's risk
    context. Bounded by ``PIPELINE_STEP_TIMEOUT_SECONDS``; never raises.
    """
    name = "lab_sleeves"

    async def run(self, ctx: RunContext) -> None:
        if not getattr(settings, "LAB_SLEEVES_ENABLED", True):
            return
        if not should_persist(ctx) or ctx.force_account:
            telemetry.info("Lab sleeves skipped: synthetic, abandoned or dry-run cycle.")
            return
        timeout = float(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 300) or 300)
        stop = threading.Event()
        try:
            import alerting
            from execution.lab_sleeves import run_lab_sleeves

            kwargs: dict = {}
            book = _cycle_quote_book(ctx)
            if book is not None and _accepts_kwarg(run_lab_sleeves, "quote_book"):
                kwargs["quote_book"] = book
            report = await asyncio.wait_for(
                run_lab_sleeves(
                    output_dir=Path(settings.OUTPUT_DIR),
                    macro_dto=ctx.macro_dto,
                    may_persist=lambda: not stop.is_set() and should_persist(ctx),
                    deadline_s=0.8 * timeout,
                    notify=alerting.notify,
                    **kwargs,
                ),
                timeout=timeout,
            )
            ctx.context_extras["lab_sleeves"] = {
                "ran": report.ran, "reason": report.reason, "deferred": report.deferred,
                "orders": sum(1 for s in report.sleeves for o in (s.get("orders") or [])
                              if not str(o.get("status", "")).startswith(("skipped", "deferred"))),
            }
        except asyncio.TimeoutError:
            stop.set()
            ctx.context_extras["lab_sleeves"] = {"ran": False, "reason": "timed_out"}
            telemetry.error(f"Lab sleeves timed out after {timeout:g}s; nothing more is ordered this cycle.")
        except asyncio.CancelledError:
            stop.set()
            raise
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            telemetry.error(f"Lab sleeves failed: {exc}")


class OptionsShadowStep(PipelineStep):
    """Study O1 (``execution/options_shadow.py``,
    ``docs/experiments/o1_options_shadow.md``): one SPY option-chain snapshot
    per session and a no-cash shadow book. No order, no account.

    Nothing on a synthetic, abandoned or dry-run cycle (``may_persist`` is
    re-checked before every write); ``OPTIONS_SHADOW_ENABLED`` is the off
    switch. The blocking runner goes to a worker thread, bounded by
    ``PIPELINE_STEP_TIMEOUT_SECONDS`` and a stop flag; never raises.
    """
    name = "options_shadow"

    async def run(self, ctx: RunContext) -> None:
        if not getattr(settings, "OPTIONS_SHADOW_ENABLED", True):
            return
        if not should_persist(ctx) or ctx.force_account:
            telemetry.info("Options shadow skipped: synthetic, abandoned or dry-run cycle.")
            return
        timeout = float(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 300) or 300)
        stop = threading.Event()
        try:
            from execution.options_shadow import run_options_shadow

            report = await asyncio.wait_for(
                asyncio.to_thread(
                    run_options_shadow,
                    may_persist=lambda: not stop.is_set() and should_persist(ctx),
                    stop=stop,
                ),
                timeout=timeout,
            )
            ctx.context_extras["options_shadow"] = report
        except asyncio.TimeoutError:
            stop.set()
            ctx.context_extras["options_shadow"] = {"ran": False, "reason": "timed_out"}
            telemetry.error(f"Options shadow timed out after {timeout:g}s; nothing more is written.")
        except asyncio.CancelledError:
            stop.set()
            raise
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            telemetry.error(f"Options shadow failed: {exc}")


class AgentPaperStep(PipelineStep):
    """The agent paper test (study A1, ``execution/agent_paper.py``;
    ``docs/experiments/a1_agent_picks.md``): the AI agent's picks and their
    no-agent twin, on the separate agent ledger, from 2027-01-04.

    The packet's candidates come from the cycle's dashboard rows; the
    observe-only rows (held names main_pipeline no longer tracks) are passed
    apart, for exit signals. Nothing on a synthetic, abandoned or
    forced-account cycle. Its trades never reach the main account, the track
    record, Kelly or main_pipeline's risk context. Bounded by
    ``PIPELINE_STEP_TIMEOUT_SECONDS``; never raises.
    """
    name = "agent_paper"

    async def run(self, ctx: RunContext) -> None:
        if not getattr(settings, "AGENT_PAPER_ENABLED", True):
            return
        if not should_persist(ctx) or ctx.force_account:
            telemetry.info("Agent paper test skipped: synthetic, abandoned or dry-run cycle.")
            return
        timeout = float(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 300) or 300)
        stop = threading.Event()
        try:
            from execution.agent_paper import run_agent_paper

            def _rows(frame: Any) -> List[Dict[str, Any]]:
                return frame.to_dict("records") if isinstance(frame, pd.DataFrame) else []

            report = await asyncio.wait_for(
                run_agent_paper(
                    dashboard_rows=_rows(ctx.dashboard_df),
                    observe_rows=_rows(ctx.context_extras.get(_RULE_STUDY_OBSERVE_ROWS_KEY)),
                    output_dir=Path(settings.OUTPUT_DIR),
                    macro_dto=ctx.macro_dto,
                    may_persist=lambda: not stop.is_set() and should_persist(ctx),
                    deadline_s=0.8 * timeout,
                    quote_book=_cycle_quote_book(ctx),
                ),
                timeout=timeout,
            )
            ctx.context_extras["agent_paper"] = {
                "ran": report.ran, "reason": report.reason, "packet": report.packet,
                "entries": report.entries, "orders": len(report.orders), "marked": report.marked,
            }
        except asyncio.TimeoutError:
            stop.set()
            ctx.context_extras["agent_paper"] = {"ran": False, "reason": "timed_out"}
            telemetry.error(f"Agent paper test timed out after {timeout:g}s; nothing more is ordered this cycle.")
        except asyncio.CancelledError:
            stop.set()
            raise
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            telemetry.error(f"Agent paper test failed: {exc}")


def _advisory_readings(recommendations: Any) -> Dict[str, Optional[str]]:
    """Symbol -> this cycle's advisory action, or None when it is not a
    measurement: synthetic bars or no RSI is the engine's no-data HOLD; no
    score components means the strategy engine produced no score (its failure
    leaves a default HOLD beside a real RSI); a ``coverage_floor`` component is
    its "HOLD (insufficient data)"."""
    readings: Dict[str, Optional[str]] = {}
    for rec in recommendations or []:
        measured = (
            not getattr(rec, "synthetic_inputs", False)
            and bool(getattr(rec, "score_components", None))
            and "coverage_floor" not in rec.score_components
            and _finite_number((getattr(rec, "key_indicators", None) or {}).get("rsi"))
        )
        readings[str(rec.symbol).strip().upper()] = str(rec.action) if measured else None
    return readings


def _ledger_database_absent(url: str) -> bool:
    """True only for a SQLite ledger file that was never created. Any other
    failure to look at it raises: unknown is not empty."""
    from db_config import sqlite_file_path

    path = sqlite_file_path(url)
    if path is None:
        return False
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    return False


def _discovery_watch_protected(ctx: "RunContext") -> Optional[set]:
    """Every symbol held (main or Agentic account) or with an open position on a
    paper ledger, or None when any of those cannot be read or is too old to
    trust (the auto-watch then removes nothing)."""
    def unknown(why: str) -> None:
        telemetry.warning(f"Discovery auto-watch: holdings unknown ({why}); nothing will be removed.")

    held = ctx.context_extras.get("robinhood_positions")
    if held is None or ctx.snapshot is None:  # the account snapshot failed this cycle
        return unknown("no account snapshot")
    try:
        from data.paper_account_store import PaperAccountStore
        from execution import paper_agent_ledger as agent
        from execution import paper_lab_ledger as lab
        from execution import paper_sleeves_ledger as sleeves
        from execution.agentic_holdings import MAX_AGE_HOURS, read_held_symbols

        # The account fetch falls back to a cache of any age.
        if ctx.snapshot.is_stale(MAX_AGE_HOURS):
            return unknown(f"account snapshot is {ctx.snapshot.age_hours():.0f} h old")
        agentic = read_held_symbols(settings.OUTPUT_DIR)
        if agentic is None:
            return unknown("Agentic holdings file is stale or unreadable")
        symbols = set(held) | set(ctx.snapshot.positions or {}) | agentic
        stores = [PaperAccountStore(readonly=True)]
        for enabled, url_of, opener in (
            (lab.ledger_enabled, lab.lab_ledger_url, lab.open_lab_store),
            (sleeves.ledger_enabled, sleeves.sleeves_ledger_url, sleeves.open_sleeves_store),
            (agent.ledger_enabled, agent.agent_ledger_url, agent.open_agent_store),
        ):
            if not enabled():  # switched off on purpose
                continue
            url, reason = url_of()
            if url is None:
                return unknown(str(reason))
            if _ledger_database_absent(url):
                continue
            store = opener(readonly=True)
            if store is None:
                return unknown("a paper ledger could not be opened")
            stores.append(store)
        for store in stores:
            try:
                symbols |= store.all_open_position_symbols()
            finally:
                store.release()
        return {str(s).strip().upper() for s in symbols}
    except Exception as exc:  # noqa: BLE001 -- unknown holdings: remove nothing
        return unknown(f"{type(exc).__name__}: {exc}")


def _discovery_watch_excluded() -> Optional[set]:
    """The rating-auto-dropped symbols (empty when auto-drop is off), or None
    when the rating history cannot be read."""
    if not settings.SYMBOL_RATING_AUTO_DROP_ENABLED:
        return set()
    try:
        from rating.symbol_rating_store import SymbolRatingStore

        found = SymbolRatingStore(readonly=True).get_excluded_symbols(
            threshold_cycles=settings.SYMBOL_RATING_DROP_THRESHOLD_CYCLES,
            raise_on_error=True,
        )
        return {str(s).upper() for s in found}
    except Exception as exc:  # noqa: BLE001 -- unknown, never "nothing dropped"
        telemetry.warning(f"Discovery auto-watch: rating-drop list unreadable ({type(exc).__name__}: {exc}).")
        return None


class DiscoveryWatchlistStep(PipelineStep):
    """Adds each new discovery scan's candidates to ``watchlist.txt`` and removes
    the ones it added that read SELL for ``DISCOVERY_AUTO_WATCH_SELL_DAYS``
    trading days or that the ``DISCOVERY_AUTO_WATCH_MAX_ACTIVE`` limit rotates
    out (``pilots/discovery_watchlist_sync.py``). Near the end of the cycle, so a
    change takes effect at the NEXT universe build and never moves this cycle's
    queue or orders. Writes nothing on a synthetic, abandoned, forced-account or
    failed-advisory cycle. Never raises.
    """
    name = "discovery_watchlist"

    def run(self, ctx: RunContext) -> None:
        if not getattr(settings, "DISCOVERY_AUTO_WATCH_ENABLED", True):
            return
        if not should_persist(ctx) or ctx.force_account:
            telemetry.info("Discovery auto-watch skipped: synthetic, abandoned or dry-run cycle.")
            return
        if not ctx.context_extras.get("advisory_overlay_ok"):
            telemetry.info("Discovery auto-watch skipped: the advisory overlay did not complete.")
            return
        try:
            from pilots.discovery_watchlist_sync import sync

            report = sync(
                readings=_advisory_readings(ctx.recommendations),
                # Lazy: the holdings and rating-drop reads run only when this
                # cycle has a removal or an import to decide (batch review 14,
                # br009); None still means unknown (nothing removed/imported).
                protected=lambda: _discovery_watch_protected(ctx),
                excluded=_discovery_watch_excluded,
                watchlist_path=Path(ctx.watchlist_file or "watchlist.txt"),
                may_persist=lambda: should_persist(ctx),
            )
            ctx.context_extras["discovery_watchlist"] = report
            if report.added or report.removed_sell or report.removed_cap or report.released:
                telemetry.info(
                    f"Discovery auto-watch: added {report.added}, removed for SELL "
                    f"{report.removed_sell}, rotated out {report.removed_cap}, handed back "
                    f"{report.released}."
                )
            if report.over_cap:
                from observability.daily_alert_guard import send_once_per_day

                send_once_per_day(
                    "discovery_watch_limit", "WARNING",
                    f"Watchlist limit ({settings.DISCOVERY_AUTO_WATCH_MAX_ACTIVE} active) "
                    f"reached: {len(report.over_cap)} scan candidate(s) were not added.",
                )
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            telemetry.error(f"Discovery auto-watch failed: {exc}")


class StateSnapshotStep(PipelineStep):
    """Saves state snapshots for telemetry and UI, and renders Jinja reports.

    Writes nothing on a synthetic-data cycle (``pipeline/synthetic_gate.py``):
    no ``state_snapshot.json`` (nor its ``history/`` rotation), no
    ``volatility_bands_dashboard.html`` / ``daily_report_dashboard.html`` and no
    printed payload. Readers keep the last REAL snapshot, whose own
    ``timestamp`` ages; no placeholder or "synthetic" snapshot is written
    (CONSTRAINT #4). The gate lives here, not in ``_write_state_snapshot``, so
    the writer itself (``tests/test_state_snapshot_parity.py``) is unchanged.
    """
    name = "snapshot"
    
    def run(self, ctx: RunContext) -> None:
        """Write state snapshots for telemetry/UI and render the Jinja HTML report."""
        if is_cycle_synthetic(ctx):
            telemetry.critical(
                "Synthetic (MockDataEngine) data this cycle (%s) -- skipping the state "
                "snapshot, its history/ copy and the HTML dashboards; the previous "
                "files are left in place.",
                synthetic_reason(ctx) or "no reason recorded",
            )
            return
        if is_cycle_abandoned(ctx):
            telemetry.warning(
                "State snapshot and dashboards skipped: the cycle was abandoned ({}).".format(
                    abandon_reason(ctx) or "no reason recorded"
                )
            )
            return

        from main_orchestrator import (
            _write_state_snapshot, _macro_raw_reading, _snapshot_regime_label,
            generate_plotly_volatility_bands, generate_html_report, json, _json_safe,
        )
        
        out_dir = str(settings.OUTPUT_DIR)
        if ctx.symbols:
            primary_ticker = ctx.symbols[0]
            primary_hist = ctx.tech_raw.get(primary_ticker)
            if primary_hist is not None and not primary_hist.empty:
                try:
                    if is_cycle_abandoned(ctx):
                        raise RuntimeError("cycle abandoned")
                    plotly_df = primary_hist.copy()
                    plotly_df.columns = [col.lower() for col in plotly_df.columns]
                    generate_plotly_volatility_bands(plotly_df, primary_ticker, os.path.join(out_dir, "volatility_bands_dashboard.html"))
                except Exception as plot_err:
                    telemetry.warning(f"Failed to generate interactive Plotly chart: {plot_err}")

        # The live MacroEconomicDTO's values, never re-derived from ctx.macro_raw
        # (the raw FRED dict has no HMM / regime / Sahm keys -- see
        # docs/known_issues/state_snapshot_macro_fields_from_raw_dict.md).
        macro_dto = ctx.macro_dto
        # Only a Sahm reading the DTO marks as real (sahm_used_fallback is
        # False); unknown or fallback -> None, never the 0.0 placeholder.
        sahm_rule = None
        if macro_dto is not None and getattr(macro_dto, "sahm_used_fallback", None) is False:
            sahm_rule = getattr(macro_dto, "sahm_rule_indicator", None)
        snapshot_kwargs = dict(
            macro_kill_switch=getattr(macro_dto, "killSwitch", None),
            hmm_regime_state=getattr(macro_dto, "hmm_regime_state", None),
            universe_funnel=ctx.context_extras.get("universe_funnel"),
            hmm_risk_on_probability=getattr(macro_dto, "hmm_risk_on_probability", None),
            market_regime=getattr(macro_dto, "market_regime", None),
            sahm_rule=sahm_rule,
            macro_fabricated_keys=_macro_fabricated_keys_for_snapshot(ctx),
            macro_data_unavailable=getattr(macro_dto, "data_unavailable", None),
            # StrategyEvalStep's per-cycle missing-input counts and scoring
            # path (lifted from the inner run by RunPipelineStep). None when
            # the step did not run this cycle.
            input_coverage=ctx.context_extras.get(_INPUT_COVERAGE_KEY),
            signal_weights_used=ctx.context_extras.get(_SIGNAL_WEIGHTS_USED_KEY),
            dynamic_signal_weights=ctx.context_extras.get(_DYNAMIC_SIGNAL_WEIGHTS_KEY),
        )
        # HMM_REGIME_CALIBRATION_ENABLED: the snapshot's hmm_risk_on_probability
        # is the calibrated value, so the raw P(bull) and the calibrated
        # session date are published beside it. Flag off: kwargs not passed,
        # snapshot unchanged.
        if macro_dto is not None and getattr(macro_dto, "hmm_calibration_enabled", False) is True:
            snapshot_kwargs["hmm_calibration_enabled"] = True
            snapshot_kwargs["hmm_raw_risk_on_probability"] = getattr(
                macro_dto, "hmm_raw_risk_on_probability", None
            )
            snapshot_kwargs["hmm_data_as_of"] = getattr(macro_dto, "hmm_data_as_of", None)
        # Step 5.3: once the daemon is the primary agentic writer, main.py
        # stopped writing its advisory snapshot, so this writer adds the two
        # per-signal fields only that writer had (garch_vol,
        # suggested_exit_pct). Keyed on the mode AgenticQueueStep actually
        # used this cycle, so off/shadow snapshots stay byte-identical.
        if ctx.context_extras.get(MODE_USED_KEY) == "primary":
            snapshot_kwargs["recommendations"] = list(ctx.recommendations or [])
        # PaperCorporateActionsStep's summary (only to a writer that names the
        # parameter; a stand-in keeps its call shape).
        if _accepts_kwarg(_write_state_snapshot, "paper_corporate_actions"):
            from execution.paper_corporate_actions import snapshot_summary

            snapshot_kwargs["paper_corporate_actions"] = snapshot_summary(
                ctx.context_extras.get("paper_corporate_actions"))
        # Re-checked right before the write (pipeline/cycle_abandon.py): the
        # cycle may have been abandoned while this step was building the payload.
        if is_cycle_abandoned(ctx):
            telemetry.warning("State snapshot not written: the cycle was abandoned (%s).", abandon_reason(ctx))
            return
        _write_state_snapshot(ctx.macro_raw, ctx.dashboard_df, ctx.symbols, **snapshot_kwargs)

        # Jinja HTML report
        try:
            portfolio_dicts = ctx.dashboard_df.to_dict(orient="records")
            # One measured edge covers the whole cycle (shared/advice_label.py), so
            # any recommendation's evidence labels every row's raw signal.
            evidence = next((e for e in (getattr(r, "evidence_status", None) for r in getattr(ctx, "recommendations", None) or [])
                             if isinstance(e, str)), None)
            for row in portfolio_dicts:
                if "Max Drawdown" in row:
                    row["Max_Drawdown"] = row["Max Drawdown"]
                row["Headline"] = advice_headline(row.get("Action Signal"), evidence)
            # Same sourcing as the snapshot above: raw FRED readings unless
            # missing or fabricated, Sahm only when the DTO marks it real,
            # None otherwise -- the template renders None as "unavailable"
            # (it used to fall back to 0.5 / 3.5 / 0.3 placeholders here).
            # Real yield needs DGS10 and CPIAUCSL_YoY, which macro_raw never
            # carries, so it is honestly None (the old 4.0 - 2.0 was invented).
            fabricated_keys = snapshot_kwargs["macro_fabricated_keys"]
            yield_curve_val = _macro_raw_reading(ctx.macro_raw, "T10Y2Y", fabricated_keys)
            credit_spread_val = _macro_raw_reading(ctx.macro_raw, "BAMLH0A0HYM2", fabricated_keys)
            sahm_rule_val = sahm_rule if isinstance(sahm_rule, (int, float)) and math.isfinite(sahm_rule) else None
            dgs10 = _macro_raw_reading(ctx.macro_raw, "DGS10", fabricated_keys)
            cpi_yoy = _macro_raw_reading(ctx.macro_raw, "CPIAUCSL_YoY", fabricated_keys)
            real_yield_val = dgs10 - cpi_yoy if dgs10 is not None and cpi_yoy is not None else None
            regime_val = (
                ctx.dashboard_df["Macro Status"].iloc[0]
                if "Macro Status" in ctx.dashboard_df.columns and not ctx.dashboard_df.empty
                else (_snapshot_regime_label(snapshot_kwargs["market_regime"], {}))
            )
            
            snapshot_diff_payload = None
            try:
                from scripts.snapshot_diff import compute_diff_from_history
                diff = compute_diff_from_history(
                    settings.OUTPUT_DIR,
                    conviction_delta_threshold=settings.SNAPSHOT_CONVICTION_DELTA_THRESHOLD,
                )
                if diff.prev_ts is not None or diff.curr_ts is not None:
                    snapshot_diff_payload = diff.to_dict()
            except Exception as diff_exc:
                telemetry.debug("Δ-band diff unavailable: %s", diff_exc)

            if is_cycle_abandoned(ctx):
                raise RuntimeError("cycle abandoned; HTML report not written")
            generate_html_report(
                portfolio_dicts,
                regime_val,
                os.path.join(out_dir, "daily_report_dashboard.html"),
                yield_curve=yield_curve_val,
                credit_spread=credit_spread_val,
                sahm_rule=sahm_rule_val,
                real_yield=real_yield_val,
                snapshot_diff=snapshot_diff_payload,
            )
        except Exception as html_err:
            telemetry.warning(f"Failed to generate daily HTML report: {html_err}")

        # Export Final JSON Payload Representation
        if not ctx.dashboard_df.empty:
            # "Option Strategy" / "True_IVR" left this payload with the 2026-09
            # schema trim (step 4f); both were always blank/NaN by then.
            payload_cols = ["Symbol", "Price", "Action Signal", "buyRange", "sellRange",
                            "Kelly Target", "GARCH_Vol"]
            for ac in ("Advisory_Action", "Advisory_Conviction",
                        "Advisory_Rationale", "Advisory_Position_Pct", "Advisory_Data_Quality"):
                if ac in ctx.dashboard_df.columns:
                    payload_cols.append(ac)
            output_payload = ctx.dashboard_df[payload_cols].to_dict(orient="records")
            print("\n=== FINAL ACTIONABLE PAYLOAD REPRESENTATION ===")
            # NaN (e.g. an unscored ticker's Kelly Target) prints as null.
            print(json.dumps(_json_safe(output_payload), indent=4, allow_nan=False))
            print("================================================\n")
