"""
Entry discipline and a protective ATR stop for the pipeline's own paper orders.

``main_orchestrator._execute_broker_orders`` uses these pure helpers to decide
WHICH ``main_pipeline`` paper orders go. Nothing here sizes an order: every
BUY weight still comes from ``sizing/position_sizer.py::size_position()`` (via
the dashboard's ``Kelly Target``) or the cold-start probe, and every stop is a
full close of the held quantity, exactly like a signal exit.

Three operator settings, each defaulting to today's behavior (off):

* ``PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`` (0 = unlimited) -- at most this
  many ``main_pipeline`` BUY fills per US/Eastern calendar day, counting the
  ones already on the paper ledger today. If today's count can't be read, no
  new entries this cycle (fail closed).
* ``PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR`` (0 = off) -- at most this many
  open ``main_pipeline`` positions per dashboard ``sector`` after the BUY. A
  missing or blank sector is the bucket ``"UNKNOWN"``, capped like any other
  (never exempt).
* ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` (0 = off) -- close a held position when
  the dashboard ``Price`` is at or below ``entry - m x ATR``. ATR is the value
  recorded at entry (``key_indicators_json["atr_at_entry"]``) when present,
  else the current dashboard ``ATR``. No usable ATR or price -> no stop for
  that symbol (the signal exits still apply).

When either cap is on, BUY candidates are tried in a deterministic order:
``Kelly Target`` descending, ties broken by a NEUTRAL key,
``sha256(f"{ET date}|{symbol}")``, then by symbol. They are deliberately NOT
ranked by signal score (it correlated -0.61 with outcome on the first 26
closed trades, see ``docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md``).
The hash tie-break matters at cold start, when the probe sizes every BUY and
every Kelly Target is 0: a plain symbol tie-break would always favour the
start of the alphabet. The hash is fixed within an ET day (reproducible) and
reshuffles daily. Duplicate dashboard rows for one BUY symbol keep only the
best-ranked row, so one symbol can never spend two slots.

While the stop is on, ``PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`` (default 5)
withholds BUYs for a symbol stopped out (``close_reason='stop_atr'``) on ET day
D through D + N, so a name whose row still says BUY is not re-bought the next
cycle.

Stdlib only, plus ``execution.agentic_preflight.UNKNOWN_SECTOR_NAMES`` (a light
module: stdlib + ``execution.receipts_store``), so it is cheap to import and test.
"""

from __future__ import annotations

import hashlib
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from execution.agentic_preflight import UNKNOWN_SECTOR_NAMES

logger = logging.getLogger(__name__)

UNKNOWN_SECTOR = "UNKNOWN"
ET = ZoneInfo("America/New_York")

# Skip reasons (log counters; stable strings so tests and logs agree).
SKIP_ENTRY_COUNT_UNAVAILABLE = "entry_count_unavailable"
SKIP_DAILY_ENTRY_CAP = "daily_entry_cap"
SKIP_SECTOR_CAP = "sector_cap"
SKIP_STOP_REENTRY_COOLDOWN = "stop_reentry_cooldown"
SKIP_STOP_COOLDOWN_UNAVAILABLE = "stop_cooldown_unavailable"
SKIP_ENTRY_RULES_ERROR = "entry_rules_error"

STOP_SKIP_NOT_TRIGGERED = "not_triggered"
STOP_SKIP_NOT_IN_DASHBOARD = "not_in_dashboard"
STOP_SKIP_PRICE_UNAVAILABLE = "price_unavailable"
STOP_SKIP_ATR_UNAVAILABLE = "atr_unavailable"
STOP_SKIP_ENTRY_PRICE_UNAVAILABLE = "entry_price_unavailable"
STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO = "implausible_price_ratio"

# price / avg_entry_price outside this band is more likely an unadjusted split
# or a bad quote than a real move, so the stop does not act on it.
STOP_MIN_PRICE_RATIO = 0.5
STOP_MAX_PRICE_RATIO = 2.0

ATR_SOURCE_ENTRY = "entry_snapshot"
ATR_SOURCE_DASHBOARD = "dashboard"

# The key build_entry_context writes the entry-time ATR under.
ENTRY_ATR_KEY = "atr_at_entry"


def _positive_finite(value: Any) -> Optional[float]:
    """``value`` as a float when it is finite and > 0, else None (never 0.0)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out > 0.0 else None


# ---------------------------------------------------------------------------
# Sectors and candidate ordering
# ---------------------------------------------------------------------------

def normalize_sector(raw: Any) -> str:
    """Dashboard ``sector`` cell -> a bucket name. Missing/blank/NaN -> ``UNKNOWN``.

    Uses the Agentic preflight's "no sector" vocabulary so the two paths agree
    on what counts as unknown. Unlike the preflight, UNKNOWN here is a capped
    bucket of its own.
    """
    if raw is None or isinstance(raw, bool):
        return UNKNOWN_SECTOR
    if isinstance(raw, float) and not math.isfinite(raw):
        return UNKNOWN_SECTOR
    text = str(raw).strip()
    if text.lower() in UNKNOWN_SECTOR_NAMES or text.lower() == "nan":
        return UNKNOWN_SECTOR
    return text


def row_sector(row: Mapping[str, Any]) -> str:
    """The sector bucket of a dashboard row (``sector``, else ``Sector``)."""
    raw = row.get("sector")
    if normalize_sector(raw) == UNKNOWN_SECTOR:
        raw = row.get("Sector")
    return normalize_sector(raw)


def is_buy_candidate(row: Mapping[str, Any], open_symbols: Iterable[str]) -> bool:
    """Same test as the orchestrator's BUY branch, minus the weight check."""
    symbol = str(row.get("Symbol", "")).upper()
    signal = str(row.get("Action Signal", "")).upper()
    return bool(symbol) and "BUY" in signal and symbol not in set(open_symbols)


def _kelly_sort_value(row: Mapping[str, Any]) -> float:
    try:
        v = float(row.get("Kelly Target"))
    except (TypeError, ValueError):
        return float("-inf")
    return v if math.isfinite(v) else float("-inf")


def et_date_str(now: datetime) -> str:
    """ISO US/Eastern calendar date of ``now`` (naive = UTC)."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(ET).date().isoformat()


def neutral_tiebreak(symbol: str, now: datetime) -> str:
    """Deterministic, symbol-neutral tie-break: sha256 of ``"<ET date>|<SYMBOL>"``."""
    key = f"{et_date_str(now)}|{str(symbol).upper()}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def order_rows_for_entry_caps(
    records: Sequence[Mapping[str, Any]], open_symbols: Iterable[str], *, now: datetime
) -> List[Mapping[str, Any]]:
    """Deterministic row order for a capped cycle.

    Every non-candidate row (exits, holds, held symbols) keeps its original
    order and comes first. Then the BUY candidates, by ``Kelly Target``
    descending (non-finite last), then :func:`neutral_tiebreak`, then symbol.
    A symbol with several BUY rows keeps only its best-ranked one. Signal
    score is NOT used.
    """
    held = set(open_symbols)
    others = [r for r in records if not is_buy_candidate(r, held)]
    candidates = [r for r in records if is_buy_candidate(r, held)]

    def _key(r: Mapping[str, Any]) -> Tuple[float, str, str]:
        sym = str(r.get("Symbol", "")).upper()
        return (-_kelly_sort_value(r), neutral_tiebreak(sym, now), sym)

    candidates.sort(key=_key)
    seen: set = set()
    unique: List[Mapping[str, Any]] = []
    for r in candidates:
        sym = str(r.get("Symbol", "")).upper()
        if sym in seen:
            continue
        seen.add(sym)
        unique.append(r)
    return others + unique


def cooldown_since_utc(now: datetime, days: int) -> datetime:
    """Naive-UTC start of the ET day ``days`` before today: a stop on ET day D
    blocks re-entry through D + ``days``."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    et_date = now.astimezone(ET).date() - timedelta(days=int(days))
    return datetime.combine(et_date, time(0, 0), tzinfo=ET).astimezone(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Entry budget (daily cap + sector cap)
# ---------------------------------------------------------------------------

def et_day_bounds_utc(now: datetime) -> Tuple[datetime, datetime]:
    """Naive-UTC ``[start, end)`` of the US/Eastern calendar day containing ``now``.

    ``paper_orders.timestamp`` is stored as naive UTC, so the bounds are too.
    DST-safe: each midnight is localised separately.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    et_date = now.astimezone(ET).date()
    start = datetime.combine(et_date, time(0, 0), tzinfo=ET)
    end = datetime.combine(et_date + timedelta(days=1), time(0, 0), tzinfo=ET)
    return (
        start.astimezone(timezone.utc).replace(tzinfo=None),
        end.astimezone(timezone.utc).replace(tzinfo=None),
    )


@dataclass
class EntryBudget:
    """Per-cycle entry allowance. ``check`` is pure; ``record`` spends it.

    ``remaining_entries`` None = no daily cap. ``max_per_sector`` 0 = no sector
    cap. ``sector_counts`` starts as the open pipeline positions per sector and
    grows with every BUY recorded this cycle.
    """

    remaining_entries: Optional[int]
    max_per_sector: int
    sector_counts: Dict[str, int] = field(default_factory=dict)
    entry_count_unavailable: bool = False

    def check(self, sector: str) -> Optional[str]:
        if self.entry_count_unavailable:
            return SKIP_ENTRY_COUNT_UNAVAILABLE
        if self.remaining_entries is not None and self.remaining_entries <= 0:
            return SKIP_DAILY_ENTRY_CAP
        if self.max_per_sector > 0 and self.sector_counts.get(sector, 0) >= self.max_per_sector:
            return SKIP_SECTOR_CAP
        return None

    def record(self, sector: str) -> None:
        if self.remaining_entries is not None:
            self.remaining_entries = max(0, self.remaining_entries - 1)
        self.sector_counts[sector] = self.sector_counts.get(sector, 0) + 1


def build_entry_budget(
    *,
    max_new_entries_per_day: int,
    max_positions_per_sector: int,
    entries_today: Optional[int],
    open_symbols: Iterable[str],
    sector_by_symbol: Mapping[str, str],
) -> EntryBudget:
    """Budget for this cycle.

    ``entries_today`` None while the daily cap is on means the ledger could not
    be read: every BUY is withheld (fail closed). Open positions with no
    dashboard row this cycle count as ``UNKNOWN``.
    """
    unavailable = max_new_entries_per_day > 0 and entries_today is None
    remaining: Optional[int] = None
    if max_new_entries_per_day > 0:
        remaining = 0 if entries_today is None else max(0, max_new_entries_per_day - int(entries_today))
    counts: Dict[str, int] = {}
    for sym in open_symbols:
        sector = sector_by_symbol.get(str(sym).upper(), UNKNOWN_SECTOR)
        counts[sector] = counts.get(sector, 0) + 1
    return EntryBudget(
        remaining_entries=remaining,
        max_per_sector=max(0, int(max_positions_per_sector)),
        sector_counts=counts,
        entry_count_unavailable=unavailable,
    )


# ---------------------------------------------------------------------------
# ATR stop
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AtrStopDecision:
    """A triggered stop: everything the exit context records."""

    symbol: str
    entry_price: float
    atr: float
    atr_source: str
    multiple: float
    stop_level: float
    price_at_decision: float


def entry_atr_from_indicators(indicators: Any) -> Optional[float]:
    """The ATR recorded at entry, or None when absent/non-finite/non-positive."""
    if not isinstance(indicators, Mapping):
        return None
    return _positive_finite(indicators.get(ENTRY_ATR_KEY))


def evaluate_atr_stop(
    *,
    symbol: str,
    entry_price: Any,
    price: Any,
    entry_atr: Any,
    current_atr: Any,
    multiple: float,
) -> Tuple[Optional[AtrStopDecision], str]:
    """``(decision, reason)``. ``decision`` is set only when the stop triggers.

    Triggers when ``price <= entry_price - multiple * atr``. Entry-time ATR is
    preferred; the current ATR is the fallback. Missing price, entry price or
    ATR -> no stop (``reason`` says which), never a guessed level.
    """
    entry = _positive_finite(entry_price)
    if entry is None:
        return None, STOP_SKIP_ENTRY_PRICE_UNAVAILABLE
    px = _positive_finite(price)
    if px is None:
        return None, STOP_SKIP_PRICE_UNAVAILABLE
    ratio = px / entry
    if ratio < STOP_MIN_PRICE_RATIO or ratio > STOP_MAX_PRICE_RATIO:
        return None, STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO
    atr = _positive_finite(entry_atr)
    source = ATR_SOURCE_ENTRY
    if atr is None:
        atr = _positive_finite(current_atr)
        source = ATR_SOURCE_DASHBOARD
    if atr is None:
        return None, STOP_SKIP_ATR_UNAVAILABLE
    stop_level = entry - float(multiple) * atr
    if px <= stop_level:
        return AtrStopDecision(
            symbol=symbol,
            entry_price=entry,
            atr=atr,
            atr_source=source,
            multiple=float(multiple),
            stop_level=stop_level,
            price_at_decision=px,
        ), "triggered"
    return None, STOP_SKIP_NOT_TRIGGERED


def evaluate_atr_stops(
    *,
    positions: Iterable[Any],
    rows_by_symbol: Mapping[str, Mapping[str, Any]],
    entry_indicators_by_symbol: Mapping[str, Any],
    multiple: float,
    signal_exit_symbols: Iterable[str],
) -> Tuple[Dict[str, AtrStopDecision], Dict[str, str]]:
    """Stops for every held pipeline position not already closing on a signal.

    ``positions`` are ``PositionSnapshot``-like (``symbol``, ``avg_entry_price``,
    ``qty``); only longs are considered. Returns ``(triggered, skipped)`` where
    ``skipped`` maps a symbol to its no-stop reason (``not_triggered`` and the
    honest gaps: ``not_in_dashboard``, ``price_unavailable``,
    ``atr_unavailable``, ``entry_price_unavailable``).
    """
    triggered: Dict[str, AtrStopDecision] = {}
    skipped: Dict[str, str] = {}
    if not (multiple > 0):
        return triggered, skipped
    exiting = {str(s).upper() for s in signal_exit_symbols}
    for pos in positions:
        symbol = str(getattr(pos, "symbol", "") or "").upper()
        if not symbol or symbol in exiting or symbol in triggered:
            continue
        try:
            qty = float(getattr(pos, "qty", 0.0))
        except (TypeError, ValueError):
            continue
        if not (qty > 0):
            continue
        row = rows_by_symbol.get(symbol)
        if row is None:
            skipped[symbol] = STOP_SKIP_NOT_IN_DASHBOARD
            continue
        decision, reason = evaluate_atr_stop(
            symbol=symbol,
            entry_price=getattr(pos, "avg_entry_price", None),
            price=row.get("Price"),
            entry_atr=entry_atr_from_indicators(entry_indicators_by_symbol.get(symbol)),
            current_atr=row.get("ATR"),
            multiple=multiple,
        )
        if decision is not None:
            triggered[symbol] = decision
        else:
            skipped[symbol] = reason
    return triggered, skipped
