"""Strategy-id convention for the paper forward-test sleeves (stdlib only).

``execution/forward_test_sleeves.py`` paper-trades every variant of the SPY
timing strategies in ``scripts/refresh_validations.py::STRATEGY_REGISTRY`` as
its own sleeve in the main FMP paper account. Each sleeve's ``strategy_id`` is
``"<label>/<variant>"`` -- the Pilot id when the strategy has a Pilot
(``pilots/catalog.py``), else the registry name -- e.g.
``macd-trend/MACD_LongOnly``.

This leaf module has no project imports so the paper store, the main
pipeline's order path, the Report Card and the freeze tooling can all tell a
sleeve apart without import cycles. Sleeve trades are kept OUT of
main_pipeline's inputs: they are never bridged into ``transactions_store``
(Kelly sizing, the scoring Edge Ratio) and never enter main_pipeline's risk
context.
"""
from __future__ import annotations

from typing import Optional

SLEEVE_SEP = "/"

#: strategy key in STRATEGY_REGISTRY -> sleeve label (Pilot id, else the key).
FORWARD_TEST_LABELS = {
    "rsi2_mean_reversion": "dip-buyer",
    "timeseries_momentum": "trend-following",
    "macd_trend": "macd-trend",
    "coppock_momentum": "coppock_momentum",
    "garch_vol_target": "edge-garch",
    "rsi14_extremes": "rsi-reversal",
    "sortino_drawdown": "risk-adjusted",
    "aroon_trend": "aroon_trend",
}

#: strategy key -> the variants its adapter backtests (its ``precomputed``
#: keys); each is one sleeve. Pinned against the adapters by
#: tests/test_strategy_forward_test.py.
FORWARD_TEST_VARIANTS = {
    "rsi2_mean_reversion": ("RSI2_Gated",),
    "timeseries_momentum": ("TSMOM_ROC_12M_vol10pct",),
    "macd_trend": ("MACD_LongOnly", "MACD_LongShort", "MACD_TrendFilter"),
    "coppock_momentum": ("Coppock_Long", "Coppock_Rising"),
    "garch_vol_target": ("GARCH_VolTarget_10pct", "GARCH_VolTarget_15pct"),
    "rsi14_extremes": ("RSI14_OversoldLong", "RSI14_LongShort", "RSI14_TrendFilteredLong"),
    "sortino_drawdown": ("SortinoDD_HighSortino", "SortinoDD_DrawdownGate", "SortinoDD_Combined"),
    "aroon_trend": ("Aroon_Trend_Gated",),
}

_LABELS = frozenset(FORWARD_TEST_LABELS.values())

#: The strategy_id columns of the paper tables are String(100); the
#: transactions_store column is String(50) (never written by a sleeve, but
#: keeping ids within it costs nothing).
MAX_SLEEVE_ID_LEN = 50


def sleeve_id(label: str, variant: str) -> str:
    """``"<label>/<variant>"``. Raises ValueError for an unknown label or an
    id longer than :data:`MAX_SLEEVE_ID_LEN`."""
    if label not in _LABELS:
        raise ValueError(f"unknown forward-test label {label!r}")
    sid = f"{label}{SLEEVE_SEP}{variant}"
    if not variant or SLEEVE_SEP in variant or len(sid) > MAX_SLEEVE_ID_LEN:
        raise ValueError(f"invalid forward-test sleeve id {sid!r}")
    return sid


def sleeve_label(strategy_id: Optional[str]) -> Optional[str]:
    """The sleeve's label (Pilot id or registry name), or None when
    ``strategy_id`` is not a forward-test sleeve. Never raises."""
    if not isinstance(strategy_id, str) or SLEEVE_SEP not in strategy_id:
        return None
    label, _, variant = strategy_id.partition(SLEEVE_SEP)
    if label in _LABELS and variant:
        return label
    return None


def is_forward_test_strategy(strategy_id: Optional[str]) -> bool:
    """True when ``strategy_id`` is a forward-test sleeve. Never raises."""
    return sleeve_label(strategy_id) is not None


def all_sleeves() -> list:
    """``[(strategy_id, strategy key, variant), ...]`` in registry order."""
    return [
        (sleeve_id(FORWARD_TEST_LABELS[key], v), key, v)
        for key, variants in FORWARD_TEST_VARIANTS.items()
        for v in variants
    ]
