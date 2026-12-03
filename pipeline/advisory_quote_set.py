"""Which symbols get a live ``/quote`` in the advisory step (``ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY``).

The set is: held (Robinhood snapshot, Agentic holdings file, open ``main_pipeline`` paper positions)
U pipeline buy-side this cycle (``dashboard_df["Action Signal"]`` not HOLD/blank and not a sell-side
  label such as RISK REDUCE)
U advisory buy-side last cycle (``OUTPUT_DIR/advisory_last_candidates.json``)
U symbols in ``OUTPUT_DIR/execution_queue.json``.

Sell-side signals are left out on purpose: a SELL can only act on a held symbol (the Robinhood
queue builds SELL intents for held names only and paper closes only its own positions), and every
held symbol is already in the set. A sell signal on a name nobody holds has no order to price, so
its live quote bought nothing (2026-12-01: 109 of 129 RISK REDUCE names were unheld).

Fail OPEN: any input that cannot be read returns ``live=None`` (everyone gets a live quote, today's
behaviour) with one WARNING, so a held or candidate symbol is never left without a live price.
A missing or stale last-cycle file counts as unreadable (this also bootstraps the first cycle).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Set

logger = logging.getLogger("ProductionPipeline")

LAST_CANDIDATES_FILENAME = "advisory_last_candidates.json"
#: Older than this (a long weekend is ~56 h) the last-cycle file is not trusted.
LAST_CANDIDATES_MAX_AGE_SECONDS = 72 * 3600.0
_NOT_ACTIONABLE = {"", "HOLD", "NAN", "NONE"}
#: Sell-side labels (pipeline ``Action Signal`` and advisory ``action``). Only a held symbol can act on
#: these, and held symbols are in the set already. Any label not listed here (and not HOLD) counts as
#: buy-side, so an unknown new label keeps its live quote (fail wide).
SELL_SIDE_ACTIONS = frozenset({"SELL", "STRONG SELL", "RISK REDUCE", "REDUCE", "TRIM", "EXIT"})


def is_buy_side(action: Any) -> bool:
    """True for a label that could open or add to a position (not HOLD/blank, not sell-side)."""
    a = str(action).upper().strip()
    return a not in _NOT_ACTIONABLE and a not in SELL_SIDE_ACTIONS


@dataclass
class QuoteSet:
    """``live`` is None when the set could not be built (fail open: quote everyone)."""

    live: Optional[Set[str]]
    held: int = 0
    pipeline_actionable: int = 0
    last_cycle: int = 0
    queue: int = 0
    reason: str = ""
    parts: dict = field(default_factory=dict)


def last_candidates_path(output_dir: Any) -> Path:
    return Path(output_dir) / LAST_CANDIDATES_FILENAME


def _norm(symbols: Iterable[Any]) -> Set[str]:
    return {str(s).upper().strip() for s in symbols if str(s).strip()}


def read_last_cycle_candidates(output_dir: Any, *, now: Optional[float] = None) -> Optional[Set[str]]:
    """Symbols the advisory rated buy-side last cycle, or None when unreadable/missing/stale."""
    path = last_candidates_path(output_dir)
    doc = json.loads(path.read_text(encoding="utf-8"))  # raises -> caller fails open
    if not isinstance(doc, dict) or not isinstance(doc.get("symbols"), list):
        raise ValueError("misshapen advisory_last_candidates.json")
    written = float(doc["written_at_epoch"])
    if (now if now is not None else time.time()) - written > LAST_CANDIDATES_MAX_AGE_SECONDS:
        raise ValueError("advisory_last_candidates.json is stale")
    return _norm(doc["symbols"])


def save_last_cycle_candidates(output_dir: Any, symbols: Iterable[str]) -> None:
    """Atomically write the buy-side advisory symbols. Caller checks ``should_persist``."""
    from reporting.atomic_write import atomic_write_json

    Path(output_dir).mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        last_candidates_path(output_dir),
        {"written_at_epoch": time.time(), "symbols": sorted(_norm(symbols))},
    )


def read_queue_symbols(output_dir: Any) -> Set[str]:
    """Symbols of the current ``execution_queue.json`` intents (missing file = none). Raises if corrupt."""
    path = Path(output_dir) / "execution_queue.json"
    if not path.exists():
        return set()
    doc = json.loads(path.read_text(encoding="utf-8"))
    intents = doc.get("intents") if isinstance(doc, dict) else None
    if not isinstance(intents, list):
        raise ValueError("execution_queue.json has no intents list")
    return _norm(i.get("symbol", "") for i in intents if isinstance(i, dict))


def pipeline_actionable_symbols(dashboard_df: Any) -> Set[str]:
    """Symbols whose pipeline ``Action Signal`` this cycle is buy-side. Raises if the column is absent."""
    sig = dashboard_df["Action Signal"].astype(str)
    syms = dashboard_df["Symbol"].astype(str)
    return _norm(s for s, a in zip(syms, sig) if is_buy_side(a))


def paper_held_symbols() -> Set[str]:
    """Open ``main_pipeline`` paper position symbols (DB only, no quote fetch). Raises on error."""
    from data.paper_account_store import PaperAccountStore

    rows = PaperAccountStore(readonly=True).open_positions_by_strategy(["main_pipeline"])
    return _norm(r["symbol"] for lst in rows.values() for r in lst)


def compute_live_quote_set(
    *,
    snapshot_known: bool,
    main_positions: Any,
    agentic_positions: Any,
    dashboard_df: Any,
    output_dir: Any,
) -> QuoteSet:
    """Build the live-quote set, or ``QuoteSet(live=None)`` (fail open) with one WARNING."""
    try:
        if not snapshot_known:
            raise ValueError("no account snapshot, so held names are unknown")
        from execution.agentic_holdings import read_held_symbols

        agentic_file = read_held_symbols(output_dir)
        if agentic_file is None:
            raise ValueError("Agentic holdings file unreadable or stale")
        held = _norm(main_positions or {}) | _norm(agentic_positions or {}) | _norm(agentic_file)
        held |= paper_held_symbols()
        pipe = pipeline_actionable_symbols(dashboard_df)
        last = read_last_cycle_candidates(output_dir) or set()
        queue = read_queue_symbols(output_dir)
    except Exception as exc:  # noqa: BLE001 -- fail open, never leave a candidate unpriced
        logger.warning(
            "Advisory live quotes: could not build the candidate set (%s); "
            "fetching a live quote for every symbol this cycle.", exc,
        )
        return QuoteSet(live=None, reason=str(exc))
    return QuoteSet(
        live=held | pipe | last | queue,
        held=len(held), pipeline_actionable=len(pipe), last_cycle=len(last), queue=len(queue),
    )
