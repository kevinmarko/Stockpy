"""Pure rules of the agent paper test (study A1): packet, decision, plan, exits.

Plan: ``.claude/agent_paper_test_implementation_plan.md``. No I/O, no settings,
no network and no clock (time is passed in). Both arms (``agent/picks`` and the
``agent/twin`` control) share :func:`apply_caps` and :func:`shared_exit`; only
the picks differ. A missing value is ``None``, never a guess (CONSTRAINT #4).

The ranking "score" is the dashboard column ``Score``: ``StrategyEngine``'s
0-100 aggregate (``SignalAggregator`` clamps it), higher is more bullish.

``build_packet`` takes ONLY the picks arm's holdings, so the twin's positions
cannot reach the agent.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from execution.paper_entry_rules import (
    STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO, UNKNOWN_SECTOR, evaluate_atr_stop, normalize_sector,
)
from execution.rule_shadow import signal_exit_reason

POSITION_USD = 2400.0
MAX_POSITIONS = 10
MAX_NEW_PER_SESSION = 3
MAX_PER_SECTOR = 3
MAX_CANDIDATES = 40
ATR_STOP_MULTIPLE = 2.5
REASON_MAX_CHARS = 300
MAX_DECISION_CHARS = 20_000
PACKET_VERSION = 1
BUY_SIGNALS = frozenset({"BUY", "STRONG BUY"})
UNKNOWN_BUCKET = "unknown"

#: Numeric dashboard columns shown to the agent. Numbers only: no free text.
INDICATOR_COLUMNS: Tuple[str, ...] = (
    "RSI", "MACD_Line", "MACD_Signal", "SMA_50", "SMA_200", "Aroon Oscillator",
    "RS vs SPY", "ROC_6M", "ROC_12M", "Momentum_Vol_Scaled", "XSec_Momentum_Rank",
    "GARCH_Vol", "Max Drawdown", "Beta", "P/E", "Value_Z", "Quality_Z",
    "Days_To_Earnings",
)
_COLUMN_ALIASES = {"RS vs SPY": ("RS vs SPY", "Relative_Strength")}
#: Columns where the pipeline writes 0 for "not computed".
_POSITIVE_ONLY = frozenset({"SMA_50", "SMA_200"})

SKIP_HELD = "already_held"
SKIP_DUPLICATE = "duplicate_symbol"
SKIP_SESSION_CAP = "max_new_per_session"
SKIP_POSITION_CAP = "max_positions"
SKIP_SECTOR_CAP = "sector_cap"

_DECISION_KEYS = frozenset({"packet_hash", "buys", "sells", "summary"})
_PICK_KEYS = frozenset({"symbol", "reason"})
_FENCE = re.compile(r"\A```json[ \t]*\r?\n(.*?)\r?\n?```\Z", re.DOTALL)


@dataclass(frozen=True)
class Holding:
    symbol: str
    qty: float
    entry_price: float
    entry_atr: Optional[float]
    sector: Optional[str]
    opened_session: str


@dataclass(frozen=True)
class Pick:
    symbol: str
    reason: str

    def to_dict(self) -> dict:
        return {"symbol": self.symbol, "reason": self.reason}


@dataclass(frozen=True)
class Decision:
    packet_hash: str
    buys: Tuple[Pick, ...]
    sells: Tuple[Pick, ...]
    summary: str

    def to_dict(self) -> dict:
        return {"packet_hash": self.packet_hash,
                "buys": [p.to_dict() for p in self.buys],
                "sells": [p.to_dict() for p in self.sells],
                "summary": self.summary}

    @classmethod
    def from_dict(cls, data: Any) -> "Decision":
        """Inverse of :meth:`to_dict`; raises ``ValueError`` on anything else.
        Shape only: packet-dependent rules live in :func:`validate_decision`."""
        parsed = _parse_shape(data)
        if isinstance(parsed, Rejection):
            raise ValueError(f"{parsed.code}: {parsed.detail}")
        return parsed


@dataclass(frozen=True)
class Rejection:
    code: str
    detail: str

    def to_dict(self) -> dict:
        return {"code": self.code, "detail": self.detail}


@dataclass(frozen=True)
class PlannedBuy:
    symbol: str
    usd: float
    sector: Optional[str]


# ---------------------------------------------------------------------------
# Packet
# ---------------------------------------------------------------------------

def _num(value: Any) -> Optional[float]:
    """A finite float, else None. Strings and bools are not numbers."""
    if value is None or isinstance(value, (bool, str, bytes)) or type(value).__name__ == "bool_":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _pos(value: Any) -> Optional[float]:
    out = _num(value)
    return out if out is not None and out > 0.0 else None


def _sym(value: Any) -> str:
    return value.strip().upper() if isinstance(value, str) else ""


def _bucket(sector: Any) -> str:
    name = normalize_sector(sector)
    return UNKNOWN_BUCKET if name == UNKNOWN_SECTOR else name


def _sector_or_none(sector: Any) -> Optional[str]:
    name = _bucket(sector)
    return None if name == UNKNOWN_BUCKET else name


def _signal(row: Mapping[str, Any]) -> Optional[str]:
    value = row.get("Action Signal")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().upper()


def with_pre_macro_actions(rows: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """``rows`` with a BUY that only the macro kill switch turned into HOLD put
    back (``Action_Signal_Pre_Macro``), the main paper account's rule
    (``main_orchestrator._paper_action_signal``). Only for arms that skip that
    veto, on measured macro data: the caller decides. The heat-limit halt
    rewrites both columns, so it stays."""
    restored: List[Mapping[str, Any]] = []
    for row in rows:
        pre = row.get("Action_Signal_Pre_Macro")
        if (_signal(row) == "HOLD" and isinstance(pre, str)
                and pre.strip().upper() in BUY_SIGNALS):
            row = {**row, "Action Signal": pre.strip().upper()}
        restored.append(row)
    return restored


def _indicator(row: Mapping[str, Any], column: str) -> Optional[float]:
    for key in _COLUMN_ALIASES.get(column, (column,)):
        value = _pos(row.get(key)) if column in _POSITIVE_ONLY else _num(row.get(key))
        if value is not None:
            return value
    return None


def _record(row: Mapping[str, Any], symbol: str) -> dict:
    sector = _sector_or_none(row.get("sector"))
    if sector is None:
        sector = _sector_or_none(row.get("Sector"))
    return {
        "symbol": symbol,
        "sector": sector,
        "signal": _signal(row),
        "price": _pos(row.get("Price")),
        "score": _num(row.get("Score")),
        "atr": _pos(row.get("ATR")),
        "indicators": {c: _indicator(row, c) for c in INDICATOR_COLUMNS},
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(body: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _rank(candidate: Mapping[str, Any], session: str) -> Tuple[float, str, str]:
    """Highest score first. Equal scores (common: they are capped at 100) are
    ordered by ``sha256("<session>|<symbol>")``, then symbol, so the alphabet
    never decides and the order changes from session to session. ``session`` is
    the ISO session date."""
    symbol = candidate["symbol"]
    tie = hashlib.sha256(f"{session}|{symbol}".encode("utf-8")).hexdigest()
    return (-candidate["score"], tie, symbol)


def _caps() -> dict:
    return {"position_usd": POSITION_USD, "max_positions": MAX_POSITIONS,
            "max_new_per_session": MAX_NEW_PER_SESSION, "max_per_sector": MAX_PER_SECTOR,
            "max_candidates": MAX_CANDIDATES, "atr_stop_multiple": ATR_STOP_MULTIPLE,
            "reason_max_chars": REASON_MAX_CHARS}


def build_packet(
    rows: Iterable[Mapping[str, Any]],
    picks_holdings: Sequence[Holding],
    *,
    session: str,
    generated_at: str,
    split_unknown: Iterable[str] = (),
) -> dict:
    """The frozen JSON-safe candidate packet the agent decides on. A holding named
    in ``split_unknown`` gets no price and no return: today's price may be on
    another share basis than its entry. Candidates are the top
    ``MAX_CANDIDATES`` in :func:`_rank` order."""
    unknown = {_sym(s) for s in split_unknown}
    records: dict = {}
    for row in rows:
        symbol = _sym(row.get("Symbol"))
        if not symbol:
            continue
        record = _record(row, symbol)
        # Duplicate rows: a content-based choice, so row order never matters.
        if symbol not in records or _canonical(record) < _canonical(records[symbol]):
            records[symbol] = record
    candidates = sorted(
        (rec for rec in records.values()
         if rec["signal"] in BUY_SIGNALS and rec["price"] is not None and rec["score"] is not None),
        key=lambda rec: _rank(rec, str(session)),
    )[:MAX_CANDIDATES]

    holdings = []
    for held in picks_holdings:
        symbol = _sym(held.symbol)
        current = records.get(symbol, {})
        price = None if symbol in unknown else current.get("price")
        entry = _pos(held.entry_price)
        holdings.append({
            "symbol": symbol,
            "qty": _num(held.qty),
            "entry_price": entry,
            "entry_atr": _pos(held.entry_atr),
            "sector": _sector_or_none(held.sector),
            "opened_session": str(held.opened_session),
            "price": price,
            "signal": current.get("signal"),
            "unrealised_return": (price / entry - 1.0) if price and entry else None,
        })
    holdings.sort(key=lambda h: (h["symbol"], _canonical(h)))

    body = {"version": PACKET_VERSION, "session": str(session),
            "generated_at": str(generated_at), "caps": _caps(),
            "candidates": candidates, "holdings": holdings}
    return {**body, "packet_hash": _hash(body)}


def verify_packet(packet: Any) -> bool:
    """True when ``packet_hash`` matches the rest of the packet."""
    if not isinstance(packet, Mapping) or not isinstance(packet.get("packet_hash"), str):
        return False
    try:
        return _hash({k: v for k, v in packet.items() if k != "packet_hash"}) == packet["packet_hash"]
    except (TypeError, ValueError, RecursionError):
        return False


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------

class _Reject(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.rejection = Rejection(code, detail)


def _unique_keys(pairs: List[Tuple[str, Any]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise _Reject("duplicate_key", f"key repeated: {key[:40]!r}")
        out[key] = value
    return out


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _Reject("non_finite_number", "NaN and infinity are not allowed")
    return value


def _text(value: str) -> str:
    """Stored as data: cut to length, unpaired surrogates replaced."""
    return value[:REASON_MAX_CHARS].encode("utf-8", "replace").decode("utf-8")


def _parse_picks(value: Any, name: str) -> Tuple[Pick, ...]:
    if not isinstance(value, list):
        raise _Reject("bad_type", f"{name} must be a list")
    picks = []
    for item in value:
        if not isinstance(item, Mapping):
            raise _Reject("bad_type", f"{name} entries must be objects")
        if set(item) != _PICK_KEYS:
            raise _Reject("bad_entry_keys", f"{name} entries need exactly symbol and reason")
        if not isinstance(item["symbol"], str) or not isinstance(item["reason"], str):
            raise _Reject("bad_type", f"{name} symbol and reason must be strings")
        picks.append(Pick(item["symbol"], _text(item["reason"])))
    return tuple(picks)


def _parse_shape(data: Any) -> Union[Decision, Rejection]:
    try:
        if not isinstance(data, Mapping):
            raise _Reject("not_object", "decision must be a JSON object")
        if set(data) != _DECISION_KEYS:
            raise _Reject("bad_keys", "need exactly packet_hash, buys, sells, summary")
        if not isinstance(data["packet_hash"], str) or not isinstance(data["summary"], str):
            raise _Reject("bad_type", "packet_hash and summary must be strings")
        return Decision(data["packet_hash"], _parse_picks(data["buys"], "buys"),
                        _parse_picks(data["sells"], "sells"), _text(data["summary"]))
    except _Reject as exc:
        return exc.rejection


def validate_decision(raw_text: str, packet: dict) -> Union[Decision, Rejection]:
    """Strict parse of the agent's reply. Any fault rejects the WHOLE decision."""
    if not isinstance(raw_text, str):
        return Rejection("not_text", "reply is not text")
    if len(raw_text) > MAX_DECISION_CHARS:
        return Rejection("input_too_large", f"over {MAX_DECISION_CHARS} characters")
    if not verify_packet(packet):
        return Rejection("bad_packet", "packet hash does not verify")
    text = raw_text.strip()
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group(1)
    try:
        data = json.loads(text, object_pairs_hook=_unique_keys,
                          parse_float=_finite_float, parse_constant=_finite_float)
    except _Reject as exc:
        return exc.rejection
    except (ValueError, RecursionError):
        return Rejection("invalid_json", "reply is not one JSON object or one json fence")

    decision = _parse_shape(data)
    if isinstance(decision, Rejection):
        return decision
    if decision.packet_hash != packet["packet_hash"]:
        return Rejection("packet_hash_mismatch", "decision is for another packet")
    if len(decision.buys) > MAX_NEW_PER_SESSION:
        return Rejection("too_many_buys", f"more than {MAX_NEW_PER_SESSION} buys")
    buys = [p.symbol for p in decision.buys]
    sells = [p.symbol for p in decision.sells]
    if len(set(buys)) != len(buys) or len(set(sells)) != len(sells):
        return Rejection("duplicate_symbol", "a symbol is listed twice")
    if set(buys) & set(sells):
        return Rejection("symbol_in_both", "a symbol is in both buys and sells")
    held = {h["symbol"] for h in packet["holdings"]}
    known = {c["symbol"] for c in packet["candidates"]}
    if any(s in held for s in buys):
        return Rejection("buy_held", "buy of a symbol already held")
    if any(s not in known for s in buys):
        return Rejection("unknown_symbol", "buy of a symbol that is not a candidate")
    if any(s not in held for s in sells):
        return Rejection("sell_not_held", "sell of a symbol that is not held")
    return decision


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

def apply_caps(
    ordered_candidates: Iterable[PlannedBuy],
    holdings: Sequence[Holding],
    *,
    already_opened_this_session: int = 0,
) -> Tuple[List[PlannedBuy], List[Tuple[str, str]]]:
    """The one cap rule both arms go through: ``(accepted, [(symbol, reason)])``."""
    held = {_sym(h.symbol) for h in holdings}
    sectors: dict = {}
    for h in holdings:
        sectors[_bucket(h.sector)] = sectors.get(_bucket(h.sector), 0) + 1
    accepted: List[PlannedBuy] = []
    skipped: List[Tuple[str, str]] = []
    taken: set = set()
    for candidate in ordered_candidates:
        symbol, bucket = _sym(candidate.symbol), _bucket(candidate.sector)
        if symbol in held:
            reason = SKIP_HELD
        elif symbol in taken:
            reason = SKIP_DUPLICATE
        elif already_opened_this_session + len(accepted) >= MAX_NEW_PER_SESSION:
            reason = SKIP_SESSION_CAP
        elif len(holdings) + len(accepted) >= MAX_POSITIONS:
            reason = SKIP_POSITION_CAP
        elif sectors.get(bucket, 0) >= MAX_PER_SECTOR:
            reason = SKIP_SECTOR_CAP
        else:
            accepted.append(candidate)
            taken.add(symbol)
            sectors[bucket] = sectors.get(bucket, 0) + 1
            continue
        skipped.append((symbol, reason))
    return accepted, skipped


def _plan(symbols: Iterable[str], packet: Mapping[str, Any], holdings: Sequence[Holding],
          sold_symbols: Iterable[str], already_opened_this_session: int) -> List[PlannedBuy]:
    """A name sold this cycle frees its slot and is not bought back."""
    sold = {_sym(s) for s in sold_symbols}
    by_symbol = {c["symbol"]: c for c in packet["candidates"]}
    ordered = [PlannedBuy(s, POSITION_USD, by_symbol[s]["sector"])
               for s in symbols if s in by_symbol and s not in sold]
    remaining = [h for h in holdings if _sym(h.symbol) not in sold]
    accepted, _ = apply_caps(ordered, remaining,
                             already_opened_this_session=already_opened_this_session)
    return accepted


def plan_picks_entries(
    decision: Decision,
    packet: dict,
    holdings: Sequence[Holding],
    sold_symbols: Iterable[str],
    *,
    already_opened_this_session: int = 0,
) -> List[PlannedBuy]:
    """The agent's buys, in the agent's order. Empty on a packet mismatch."""
    if not verify_packet(packet) or decision.packet_hash != packet["packet_hash"]:
        return []
    return _plan([p.symbol for p in decision.buys], packet, holdings, sold_symbols,
                 already_opened_this_session)


def plan_twin_entries(
    packet: dict,
    holdings: Sequence[Holding],
    *,
    sold_symbols: Iterable[str] = (),
    already_opened_this_session: int = 0,
) -> List[PlannedBuy]:
    """Highest score first, ties in the packet's session order (:func:`_rank`).
    Pass the same keywords as for picks."""
    if not verify_packet(packet):
        return []
    ranked = [c["symbol"] for c in
              sorted(packet["candidates"], key=lambda c: _rank(c, packet["session"]))]
    return _plan(ranked, packet, holdings, sold_symbols, already_opened_this_session)


# ---------------------------------------------------------------------------
# Exits
# ---------------------------------------------------------------------------

def stop_check(holding: Holding, price: Optional[float], *,
               splits_checked: bool = False) -> Tuple[bool, Optional[str]]:
    """``(triggered, why the stop could not be checked)``; entry ATR only.

    ``paper_entry_rules.evaluate_atr_stop`` ignores a price below half or above
    twice the entry, because an unapplied split looks like that. With
    ``splits_checked`` (this session) a split is ruled out, so the same level is
    tested without that guard: otherwise the stop goes dead on a real crash.
    """
    entry, px, atr = _pos(holding.entry_price), _pos(price), _pos(holding.entry_atr)
    if entry is None:
        return False, "no entry price"
    if atr is None:
        return False, "no ATR at entry"
    if px is None:
        return False, "no live quote"
    if splits_checked:
        return px <= entry - ATR_STOP_MULTIPLE * atr, None
    decision, why = evaluate_atr_stop(
        symbol=holding.symbol, entry_price=entry, price=px, entry_atr=atr,
        current_atr=None, multiple=ATR_STOP_MULTIPLE,
    )
    if why == STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO:
        return False, "price implausible against entry"
    return decision is not None, None


def shared_exit(holding: Holding, *, signal: Optional[str], price: Optional[float],
                splits_checked: bool = False) -> Optional[str]:
    """``signal_<x>``, ``stop_atr`` or None. A pipeline exit signal wins and
    needs no price; otherwise :func:`stop_check`."""
    reason = signal_exit_reason({"Action Signal": signal})
    if reason is not None:
        return reason
    triggered, _ = stop_check(holding, price, splits_checked=splits_checked)
    return "stop_atr" if triggered else None
