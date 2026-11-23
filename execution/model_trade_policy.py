"""Which closed trades count as MODEL outcomes -- one rule for every learner.

Production Kelly sizing (``sizing/kelly.py``), the scoring Edge Ratio
(``evaluation_engine.scoring_edge_ratios``), the ML ``paper_*`` features
(``ml/training_data.py``) and the paper -> ``trades`` bridge
(``data/paper_account_store.py``) all learn from closed trades. They must
agree on which trades are evidence about the model, or a discretionary click,
a hedge leg, a forward-test sleeve or a trade the operator ruled out leaks
into one of them (2026-11-23 paper-feedback review).

The rule (allowlist, not denylist -- a new strategy id is NOT evidence until
it is named here):

* the trade's strategy id is in ``settings.MODEL_TRADE_STRATEGIES``
  (default ``["main_pipeline"]``), case-insensitive;
* it is not an option contract;
* it is not in :data:`EXCLUDED_TRADES` (operator-ruled-out trades, each with
  a dated reason; the feature-freeze count uses the same table).

Stdlib + pandas only; never raises from the filter helpers (a bad frame
degrades to an empty one, CONSTRAINT #6).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional

import pandas as pd

logger = logging.getLogger(__name__)

__all__ = [
    "EXCLUDED_TRADES",
    "model_strategies",
    "is_model_strategy",
    "excluded_trade_reason",
    "filter_model_trades",
]

#: Pipeline-tagged trades the operator ruled out, keyed by
#: ``(paper_closed_trades.trade_id, symbol, entry_ts in UTC ISO)``. Symbol and
#: entry time guard against a reused id in another DB. Each needs a dated
#: reason; the rows stay in their ledgers and are reported as excluded, never
#: silently dropped. The transactions ``trades`` ledger has its own ids, so a
#: bridged copy is matched on ``(symbol, entry_ts)`` alone.
EXCLUDED_TRADES: Dict[tuple, str] = {
    (2, "SPY", "2026-09-30T14:34:25.398092+00:00"): (
        "2026-10-11 operator: SPY was only fetched as the benchmark and leaked into "
        "the daemon universe (docs/known_issues/daemon_benchmark_spy_leak.md)"
    ),
}


def _parse_ts(value: Any) -> Optional[datetime]:
    """ISO string / datetime / Timestamp -> aware UTC datetime (naive = UTC), else None."""
    if value is None:
        return None
    try:
        if isinstance(value, pd.Timestamp):
            if pd.isna(value):
                return None
            value = value.to_pydatetime()
        if isinstance(value, datetime):
            dt = value
        else:
            dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def model_strategies() -> frozenset:
    """Lower-cased ``settings.MODEL_TRADE_STRATEGIES`` (``{"main_pipeline"}`` on any read failure)."""
    try:
        from settings import settings

        raw = getattr(settings, "MODEL_TRADE_STRATEGIES", None)
        if raw:
            return frozenset(str(s).strip().lower() for s in raw if str(s).strip())
    except Exception as exc:  # noqa: BLE001 - a settings read never blocks learning code
        logger.debug("model_strategies: settings unavailable (%s)", exc)
    return frozenset({"main_pipeline"})


def is_model_strategy(strategy_id: Any) -> bool:
    """True when ``strategy_id`` is an allowlisted model strategy. Never raises."""
    if strategy_id is None:
        return False
    sid = str(strategy_id).strip().lower()
    return bool(sid) and sid in model_strategies()


def excluded_trade_reason(
    symbol: Any, entry_ts: Any, trade_id: Any = None, *, match_trade_id: bool = True
) -> Optional[str]:
    """The operator's reason when this trade is in :data:`EXCLUDED_TRADES`, else None.

    ``match_trade_id=False`` matches on ``(symbol, entry_ts)`` only -- for the
    transactions ``trades`` ledger, whose ids are not the paper ledger's.
    """
    sym = str(symbol or "").strip().upper()
    entry = _parse_ts(entry_ts)
    if not sym or entry is None:
        return None
    for (ex_id, ex_symbol, ex_entry), reason in EXCLUDED_TRADES.items():
        if sym != ex_symbol or entry != _parse_ts(ex_entry):
            continue
        if match_trade_id and trade_id != ex_id:
            continue
        return reason
    return None


def _is_option_symbol(symbol: Any) -> bool:
    """Paper option-contract symbol (``"AAPL 2026-12-18 $200 C"`` style) -- the
    same test as ``data/paper_account_store.py::_is_option_symbol``."""
    sym = str(symbol or "")
    return " " in sym and "$" in sym


def filter_model_trades(
    df: Optional[pd.DataFrame],
    *,
    strategy_col: str = "strategy",
    since: Any = None,
    since_col: str = "entry_ts",
    ledger: str = "transactions",
    extra_strategies: Iterable[str] = (),
) -> pd.DataFrame:
    """Rows of ``df`` that are model outcomes (see the module docstring).

    * ``strategy_col``: ``"strategy"`` for the transactions ``trades`` ledger,
      ``"strategy_id"`` for the paper ledgers.
    * ``since``: keep only rows whose ``since_col`` is at or after it (a
      date/ISO string/datetime; naive = UTC). None = no date cut. A row whose
      ``since_col`` cannot be parsed is dropped when ``since`` is set (unknown
      age is not evidence about the current model).
    * ``ledger``: ``"transactions"`` matches :data:`EXCLUDED_TRADES` on
      ``(symbol, entry_ts)``; ``"paper"`` also requires the paper ``trade_id``.
    * ``extra_strategies``: ids allowed for this call only (tests).

    Returns an empty frame (same columns when known) on a missing column or
    any error; never raises.
    """
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return df if isinstance(df, pd.DataFrame) else pd.DataFrame()
    try:
        if strategy_col not in df.columns:
            return df.iloc[0:0]
        allowed = set(model_strategies()) | {str(s).strip().lower() for s in extra_strategies}
        sid = df[strategy_col].astype(str).str.strip().str.lower()
        keep = sid.isin(allowed) & df[strategy_col].notna()
        if "symbol" in df.columns:
            keep &= ~df["symbol"].map(_is_option_symbol).astype(bool)
        if since is not None:
            cut = _parse_ts(since)
            if cut is None:
                return df.iloc[0:0]
            when = pd.to_datetime(df[since_col], utc=True, errors="coerce", format="ISO8601") \
                if since_col in df.columns \
                else pd.Series(pd.NaT, index=df.index)
            keep &= when.notna() & (when >= pd.Timestamp(cut))
        if EXCLUDED_TRADES and "symbol" in df.columns and "entry_ts" in df.columns:
            match_id = ledger == "paper" and "trade_id" in df.columns
            excl = [
                excluded_trade_reason(
                    r.get("symbol"), r.get("entry_ts"), r.get("trade_id"), match_trade_id=match_id
                ) is not None
                for r in df[["symbol", "entry_ts"] + (["trade_id"] if match_id else [])].to_dict("records")
            ]
            keep &= ~pd.Series(excl, index=df.index, dtype=bool)
        return df[keep]
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6: degrade to "no evidence"
        logger.warning("filter_model_trades: unusable frame (%s); treating as no trades", exc)
        return df.iloc[0:0]
