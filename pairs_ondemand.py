"""pairs_ondemand.py — on-demand (operator-triggered, synchronous) pairs-
trading compute, used by the MCP server's ``analyze_pairs_arbitrage`` and
``scan_pairs_arbitrage`` tools (``investyo_mcp_server.py``). It works on an
arbitrary, request-scoped symbol list or named pair and persists nothing.

The Pilots PWA's Pairs radar screen, its ``GET /pairs`` /
``POST /data/pairs/{analyze,scan}`` endpoints and the pipeline-side writer
``reporting/pairs_snapshot.py`` were removed in 2026-10 (the writer is in
``legacy/reporting/``).

Row shape mirrors ``reporting.pairs_snapshot.write_pairs_snapshot``'s
persisted ``pairs[]`` entries: ``ticker1``/``ticker2``/``p_value``/
``half_life``/``z_score``/``beta``/``rolling_p``/``position``/``signal``. Scan
rows add ``adjusted_p_value``.

Advisory only (CONSTRAINT: no order code — a signal label is displayed, never
acted on). Honesty (CONSTRAINT #4): every numeric leaf is ``None`` (never
fabricated) when the underlying primitive is unavailable. Dead-letter
resilient (CONSTRAINT #6): one bad symbol/pair degrades honestly; nothing here
raises.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

import pandas as pd

logger = logging.getLogger(__name__)

__all__ = [
    "ANALYZE_LOOKBACK_DAYS",
    "ENTRY_THRESHOLD",
    "EXIT_THRESHOLD",
    "STOP_LOSS_THRESHOLD",
    "ADF_EXIT_THRESHOLD",
    "MIN_HALF_LIFE_DAYS",
    "MAX_HALF_LIFE_DAYS",
    "SCAN_MIN_SYMBOLS",
    "SCAN_MAX_SYMBOLS",
    "analyze_pair",
    "scan_pairs",
]

# Canonical pairs-trading rule thresholds — mirror the defaults in
# signals.pairs_trading.generate_pairs_signals, gui/panels/pairs.py's module
# constants, and reporting/pairs_snapshot.py's _ENTRY/_STOP/_EXIT/_ADF_EXIT.
from signals.pairs_trading import MIN_HISTORY_BARS
from validation.thresholds import (
    PAIRS_ENTRY_Z_SCORE,
    PAIRS_STOP_LOSS_Z_SCORE,
    PAIRS_ADF_EXIT_PVALUE
)

ENTRY_THRESHOLD = PAIRS_ENTRY_Z_SCORE
EXIT_THRESHOLD = 0.0
STOP_LOSS_THRESHOLD = PAIRS_STOP_LOSS_Z_SCORE
ADF_EXIT_THRESHOLD = PAIRS_ADF_EXIT_PVALUE
MIN_HALF_LIFE_DAYS = 5
MAX_HALF_LIFE_DAYS = 60
# Bars fetched per symbol: about three years. The signal needs MIN_HISTORY_BARS (500) before
# its first z-score, so this leaves about a year of readings after it.
ANALYZE_LOOKBACK_DAYS = 756

# On-demand full-scan cap. The cointegration scan is O(n^2) Engle-Granger
# tests (both directions per pair) plus a filtered signal per surviving candidate, so this stays
# well below "whole universe" scale (the gated pipeline writer's job). 2 is
# the minimum meaningful scan (one candidate pair); 15 symbols is 105 pairwise
# tests — still comfortably synchronous for a single HTTP request.
SCAN_MIN_SYMBOLS = 2
SCAN_MAX_SYMBOLS = 15


from numeric_utils import safe_float as _finite_or_none  # shared finite-number helper (one implementation; 2026-11-19)


def _signal_label(signals_df: pd.DataFrame) -> str:
    """Advisory display label for the latest bar of ``generate_pairs_signals``.

    ADVISORY DISPLAY ONLY: a *string* saying what the state machine did on this
    bar; never places, modifies, or proposes a trade. It reads the position of
    the last two bars, so "ENTER" appears only on the bar the machine entered.
    """
    last = signals_df.iloc[-1]
    z, p = _finite_or_none(last.get("z_score")), _finite_or_none(last.get("rolling_p"))
    if z is None or p is None:
        if len(signals_df) >= MIN_HISTORY_BARS and _finite_or_none(last.get("half_life")) is None:
            return "No signal — spread is not mean-reverting"
        return "No signal — insufficient history"
    pos = _finite_or_none(last.get("position")) or 0.0
    prev = (_finite_or_none(signals_df["position"].iloc[-2]) or 0.0) if len(signals_df) > 1 else 0.0
    if pos != 0.0:
        side = "LONG" if pos > 0 else "SHORT"
        if prev == 0.0:
            return f"ENTER {side} spread"
        return f"Hold {side} spread " + ("(long Y / short X)" if pos > 0 else "(short Y / long X)")
    if prev != 0.0:
        side = "long" if prev > 0 else "short"
        if abs(z) > STOP_LOSS_THRESHOLD:
            return f"STOP — |z|>{STOP_LOSS_THRESHOLD:g} (exit {side} spread)"
        if p > ADF_EXIT_THRESHOLD:
            return f"Exit — no longer cointegrated (ADF p>{ADF_EXIT_THRESHOLD:.2f})"
        return "Exit — z-score crossed 0"
    if p > ADF_EXIT_THRESHOLD:
        return f"No signal — not cointegrated (ADF p>{ADF_EXIT_THRESHOLD:.2f})"
    if abs(z) >= STOP_LOSS_THRESHOLD:
        return f"No entry — |z| at or past the stop ({STOP_LOSS_THRESHOLD:g})"
    if abs(z) > ENTRY_THRESHOLD:
        return f"No entry — waiting for |z|<{ENTRY_THRESHOLD:g} after a stop"
    return f"Flat — no entry (|z|<{ENTRY_THRESHOLD:g})"


def _align_closes(series_by_symbol: Dict[str, pd.Series]) -> pd.DataFrame:
    """Inner-join ``{symbol: Close series}`` on common dates; drop any-NaN rows.

    Empty/``None`` series are dropped. Returns an empty DataFrame when fewer
    than two usable series remain. Never raises.
    """
    frame = {
        s: ser
        for s, ser in series_by_symbol.items()
        if ser is not None and len(ser) > 0
    }
    if len(frame) < 2:
        return pd.DataFrame()
    return pd.DataFrame(frame).dropna(how="any")


def _fetch_close(
    provider: Any, symbol: str, lookback_days: int = ANALYZE_LOOKBACK_DAYS
) -> pd.Series:
    """Fetch one symbol's Close series via the market-data provider.

    Returns an empty Series (never raises) so one dead symbol can't abort a
    scan/analyze call — callers drop empties in :func:`_align_closes`.
    """
    try:
        bars = provider.get_intraday_bars(symbol, lookback_days=lookback_days)
        if bars is None or bars.empty or "Close" not in bars.columns:
            return pd.Series(dtype=float, name=symbol)
        close = bars["Close"].copy()
        close.name = symbol
        return close
    except Exception as exc:  # noqa: BLE001 - dead-letter per symbol
        logger.debug("pairs_ondemand: close fetch failed for %s: %s", symbol, exc)
        return pd.Series(dtype=float, name=symbol)


def analyze_pair(symbol_y: str, symbol_x: str, provider: Any) -> Dict[str, Any]:
    """Cointegration + current spread-signal state for ONE named pair.

    Ports ``gui/panels/pairs.py::_render_analyze_mode`` to a stateless,
    synchronous call. Returns a dict shaped like one
    ``reporting.pairs_snapshot`` pair row (``ticker1``/``ticker2``/``p_value``/
    ``half_life``/``z_score``/``beta``/``rolling_p``/``position``/``signal``)
    PLUS a ``found``/``reason`` honesty envelope, ``half_life_tradeable``, and
    a ``z_score_series`` for the frontend's own mini chart (the server has no
    rendering surface of its own). Never raises (CONSTRAINT #6).
    """
    sym_y = str(symbol_y or "").upper().strip()
    sym_x = str(symbol_x or "").upper().strip()
    base: Dict[str, Any] = {
        "ticker1": sym_y,
        "ticker2": sym_x,
        "p_value": None,
        "half_life": None,
        "half_life_tradeable": None,
        "z_score": None,
        "beta": None,
        "rolling_p": None,
        "position": None,
        "signal": "No signal — insufficient history",
        "z_score_series": [],
        "aligned_bars": 0,
        "found": False,
        "reason": None,
    }
    if not sym_y or not sym_x:
        base["reason"] = "Both Symbol Y and Symbol X are required."
        return base
    if sym_y == sym_x:
        base["reason"] = "Symbol Y and Symbol X must be different tickers."
        return base

    y_close = _fetch_close(provider, sym_y)
    x_close = _fetch_close(provider, sym_x)
    aligned = _align_closes({sym_y: y_close, sym_x: x_close})
    if aligned.shape[0] < MIN_HISTORY_BARS or aligned.shape[1] < 2:
        base["aligned_bars"] = int(aligned.shape[0])
        base["reason"] = (
            f"Insufficient aligned history for {sym_y}/{sym_x} — need "
            f"{MIN_HISTORY_BARS}+ overlapping daily bars, have {aligned.shape[0]}. "
            "One or both symbols may be newly listed or unavailable from the provider."
        )
        return base

    try:
        from signals.pairs_trading import generate_pairs_signals

        signals_df = generate_pairs_signals(aligned[sym_y], aligned[sym_x])
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "pairs_ondemand: signal generation failed for %s/%s: %s", sym_y, sym_x, exc
        )
        base["reason"] = (
            f"Could not generate a pairs signal for {sym_y}/{sym_x} "
            "(a degenerate or too-short pair)."
        )
        return base

    if signals_df is None or signals_df.empty:
        base["reason"] = "No signal rows produced for this pair."
        return base

    base["aligned_bars"] = int(aligned.shape[0])
    last = signals_df.iloc[-1]
    base["z_score"] = _finite_or_none(last.get("z_score"))
    base["beta"] = _finite_or_none(last.get("beta"))
    base["rolling_p"] = _finite_or_none(last.get("rolling_p"))
    base["position"] = _finite_or_none(last.get("position"))

    # Fitted on the spread after burn-in, up to the last bar. The hedge ratio adapts, so even
    # unrelated prices leave a spread with a half-life (about 48 days in simulation): it is
    # called tradeable only while the cointegration check passes.
    half_life = _finite_or_none(last.get("half_life"))
    base["half_life"] = half_life
    base["half_life_tradeable"] = (
        half_life is not None and MIN_HALF_LIFE_DAYS <= half_life <= MAX_HALF_LIFE_DAYS
        and base["rolling_p"] is not None and base["rolling_p"] <= ADF_EXIT_THRESHOLD
    )

    base["signal"] = _signal_label(signals_df)

    z = signals_df["z_score"].dropna()
    series: List[Dict[str, Any]] = []
    for idx, val in z.items():
        fv = _finite_or_none(val)
        if fv is None:
            continue
        date_str = idx.isoformat() if hasattr(idx, "isoformat") else str(idx)
        series.append({"date": date_str, "z_score": fv})
    base["z_score_series"] = series
    base["found"] = True
    return base


def scan_pairs(
    symbols: List[str],
    provider: Any,
    *,
    p_threshold: float = 0.05,
    max_pairs: int = 20,
) -> Dict[str, Any]:
    """Cointegration scan across an operator-chosen, request-scoped symbol list.

    Ports ``gui/panels/pairs.py::_render_scan_mode``. Returns ``{"pairs": [...],
    "missing": [...], "short_history": [...], "aligned_symbols": N,
    "aligned_bars": N, "reason": Optional[str]}``; ``pairs`` rows match
    ``reporting.pairs_snapshot``'s persisted shape plus ``adjusted_p_value``.
    ``p_threshold`` is a false-discovery rate over every pair tested. A symbol
    that fails to fetch is dead-lettered into ``missing``, and one with fewer
    than ``MIN_HISTORY_BARS`` bars into ``short_history``, rather than aborting
    the whole scan. Never raises (CONSTRAINT #6).
    """
    syms = sorted({str(s).upper().strip() for s in symbols if str(s or "").strip()})
    series_by_symbol: Dict[str, pd.Series] = {
        sym: _fetch_close(provider, sym) for sym in syms
    }

    fetched = [s for s, ser in series_by_symbol.items() if not ser.empty]
    missing = [s for s in syms if s not in fetched]

    # One recent listing would shorten the inner-join for every other symbol, so a symbol
    # without enough bars of its own is left out and named in the result.
    short_history = [
        s for s in fetched if series_by_symbol[s].notna().sum() < MIN_HISTORY_BARS
    ]
    price_df = _align_closes(
        {s: ser for s, ser in series_by_symbol.items() if s not in short_history}
    )
    if price_df.shape[1] < 2 or price_df.shape[0] < MIN_HISTORY_BARS:
        return {
            "pairs": [],
            "missing": missing,
            "short_history": short_history,
            "aligned_symbols": int(price_df.shape[1]) if not price_df.empty else 0,
            "aligned_bars": int(price_df.shape[0]) if not price_df.empty else 0,
            "reason": (
                "Insufficient aligned history to scan — need at least two "
                f"symbols with {MIN_HISTORY_BARS}+ overlapping daily bars after the "
                "inner-join."
            ),
        }

    try:
        from pairs.cointegration import find_cointegrated_pairs

        candidates = find_cointegrated_pairs(
            price_df, p_threshold=p_threshold, max_pairs=max_pairs
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("pairs_ondemand: cointegration scan failed: %s", exc)
        return {
            "pairs": [],
            "missing": missing,
            "short_history": short_history,
            "aligned_symbols": int(price_df.shape[1]),
            "aligned_bars": int(price_df.shape[0]),
            "reason": f"Cointegration scan failed: {exc}",
        }

    try:
        from signals.pairs_trading import generate_pairs_signals
    except Exception as exc:  # noqa: BLE001
        logger.debug("pairs_ondemand: generate_pairs_signals unavailable: %s", exc)
        generate_pairs_signals = None  # type: ignore[assignment]

    rows: List[Dict[str, Any]] = []
    for pair in candidates or []:
        t1 = str(getattr(pair, "ticker1", "") or "").upper()
        t2 = str(getattr(pair, "ticker2", "") or "").upper()
        row: Dict[str, Any] = {
            "ticker1": t1,
            "ticker2": t2,
            "p_value": _finite_or_none(getattr(pair, "p_value", None)),
            "adjusted_p_value": _finite_or_none(getattr(pair, "adjusted_p_value", None)),
            "half_life": _finite_or_none(getattr(pair, "half_life", None)),
            "z_score": None,
            "beta": None,
            "rolling_p": None,
            "position": None,
            "signal": "No signal — insufficient history",
        }
        if generate_pairs_signals is not None:
            try:
                sig = generate_pairs_signals(price_df[t1], price_df[t2])
                if sig is not None and not sig.empty:
                    last = sig.iloc[-1]
                    row["z_score"] = _finite_or_none(last.get("z_score"))
                    row["beta"] = _finite_or_none(last.get("beta"))
                    row["rolling_p"] = _finite_or_none(last.get("rolling_p"))
                    row["position"] = _finite_or_none(last.get("position"))
                    row["signal"] = _signal_label(sig)
            except Exception as exc:  # noqa: BLE001 - one bad pair never aborts
                logger.debug(
                    "pairs_ondemand: signal failed for %s/%s: %s", t1, t2, exc
                )
        rows.append(row)

    return {
        "pairs": rows,
        "missing": missing,
        "short_history": short_history,
        "aligned_symbols": int(price_df.shape[1]),
        "aligned_bars": int(price_df.shape[0]),
        "reason": None
        if rows
        else (
            "No cointegrated pairs found for this universe at the selected "
            "false-discovery rate (corrected for the number of pairs tested) "
            "with a 5–60 day half-life. Statistical arbitrage "
            "candidates are genuinely rare — this is an honest empty result."
        ),
    }
