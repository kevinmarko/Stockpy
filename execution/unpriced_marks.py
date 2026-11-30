"""Unpriced paper marks: how much of a ledger's equity has no live quote.

``data/paper_account_store.py`` values a position with no live quote (or no
option chain data) at its cost basis so equity stays defined, and flags it
(``PositionSnapshot.mark_is_estimated``; account level:
``AccountSnapshot.mark_is_estimated`` plus ``unpriced_value`` /
``unpriced_symbols`` / ``unpriced_has_short``). Until 2026-11-30 the risk gate
failed closed for every risk-increasing order while ANY mark was estimated,
and no start-of-day equity was recorded from such a book, so one illiquid
holding worth ~0.3% of the account froze every paper BUY for a whole session
(docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md).

The rule now (risk-increasing orders only; exits are never judged here):

* Let U be the ledger's unpriced value (what the store put into equity for
  the positions it valued at cost) and E the account's reported equity.
* **Block** (fail closed, as before) when U cannot be measured, when an
  unpriced position is short (no bounded worst case), when E is not a finite
  number > 0, or when ``U / E > RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION``.
* **Otherwise write the unpriced positions down to $0**: size against
  ``E - U``, count their cost as adverse open P&L in the heat check, and
  compare ``E - U`` with start-of-day equity in the daily loss check.

This is strictly more conservative than "an unpriced holding is worth $0".

Two scopes (``UnpricedExposure``): ``ledger_value`` (the whole ledger's U,
used for ``E - U`` and the threshold) is the larger of the account's
``unpriced_value`` and the cost of the flagged positions the caller passed;
``context_value`` (only the flagged positions passed in) is what the heat
check adds as adverse P&L. The two can name different symbols when a caller
marked the account and its positions in two separate reads.

Pure: stdlib and ``execution.broker_base`` types only, no I/O, never raises.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Optional

__all__ = [
    "UnpricedExposure",
    "unpriced_exposure",
    "exposure_block_reason",
    "sod_equity_to_record",
    "repriced_gain",
]


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


@dataclass(frozen=True)
class UnpricedExposure:
    """The unpriced part of one ledger, as seen by one caller.

    ``any`` is False when nothing is unpriced (every value below is then 0 /
    empty and the caller's old, fully priced path applies unchanged).
    ``measurable`` is False when U cannot be measured; ``ledger_value`` and
    ``context_value`` are then None. ``equity`` is the account's finite
    equity or None; ``fraction`` is ``ledger_value / equity`` when both are
    known and equity > 0, else None.
    """

    any: bool
    measurable: bool
    ledger_value: Optional[float]
    context_value: Optional[float]
    symbols: tuple[str, ...]
    has_short: bool
    equity: Optional[float]
    fraction: Optional[float]

    @property
    def priced_equity(self) -> Optional[float]:
        """``E - U`` (the equity with every unpriced position at $0), or None."""
        if self.equity is None or self.ledger_value is None:
            return None
        return self.equity - self.ledger_value


def unpriced_exposure(account: Any, positions: Optional[Iterable[Any]]) -> UnpricedExposure:
    """The union of the account-level unpriced fields and the given positions'
    ``mark_is_estimated`` flags (see the module docstring).

    * A flagged position's cost is ``|qty x avg_entry_price|`` (the larger of
      that and ``|market_value|`` when both are finite). A non-finite or
      unreadable qty/price on a flagged row, or a row whose flag cannot be
      read, makes the exposure unmeasurable.
    * An account flagged ``mark_is_estimated`` (or naming unpriced symbols)
      whose ``unpriced_value`` is None or not finite is unmeasurable: a
      source that flags estimates must say how large they are. An account
      that is not flagged and reports no value (any non-paper source, an
      older test double) contributes nothing; the positions still count.
    """
    acc_flag = False
    acc_value_raw: Any = None
    acc_symbols: tuple[str, ...] = ()
    acc_short = False
    equity: Optional[float] = None
    if account is not None:
        # ``is True`` / a real sequence: an AccountSnapshot carries bools and
        # a tuple; anything else (an untyped stand-in) reports nothing here.
        acc_flag = getattr(account, "mark_is_estimated", False) is True
        acc_value_raw = getattr(account, "unpriced_value", None)
        if not isinstance(acc_value_raw, (int, float)) or isinstance(acc_value_raw, bool):
            acc_value_raw = None  # not reported (only the paper store sets a number)
        raw_symbols = getattr(account, "unpriced_symbols", ())
        if isinstance(raw_symbols, (tuple, list, set, frozenset)):
            acc_symbols = tuple(str(s).upper().strip() for s in raw_symbols)
        acc_short = getattr(account, "unpriced_has_short", False) is True
        equity = _finite(getattr(account, "equity", None))

    measurable = True
    context_value = 0.0
    ctx_symbols: list[str] = []
    ctx_short = False
    for p in positions or []:
        try:
            flagged = bool(getattr(p, "mark_is_estimated", False))
            readable = True
        except Exception:  # noqa: BLE001 -- an unreadable row counts as estimated AND unmeasured
            flagged, readable = True, False
        if not flagged:
            continue
        try:
            sym = str(getattr(p, "symbol", "?")).upper().strip()
        except Exception:  # noqa: BLE001
            sym, readable = "?", False
        ctx_symbols.append(sym)
        if not readable:
            measurable = False
            continue
        qty = _finite(getattr(p, "qty", None))
        avg = _finite(getattr(p, "avg_entry_price", None))
        if qty is None or avg is None:
            measurable = False
            continue
        if qty < 0:
            ctx_short = True
        cost = abs(qty * avg)
        mv = _finite(getattr(p, "market_value", None))
        if mv is not None:
            cost = max(cost, abs(mv))
        context_value += cost

    acc_value = _finite(acc_value_raw)
    if acc_value is not None and acc_value < 0:
        acc_value = None
        measurable = False
    elif acc_value_raw is not None and acc_value is None:
        measurable = False  # reported but non-finite / unreadable
    acc_any = acc_flag or bool(acc_symbols) or acc_short or (acc_value is not None and acc_value > 0)
    if (acc_flag or acc_symbols) and acc_value is None:
        measurable = False

    is_any = acc_any or bool(ctx_symbols) or not measurable
    if not is_any:
        return UnpricedExposure(
            any=False, measurable=True, ledger_value=0.0, context_value=0.0,
            symbols=(), has_short=False, equity=equity, fraction=None,
        )
    symbols = tuple(sorted(set(acc_symbols) | set(ctx_symbols)))
    has_short = acc_short or ctx_short
    if not measurable:
        return UnpricedExposure(
            any=True, measurable=False, ledger_value=None, context_value=None,
            symbols=symbols, has_short=has_short, equity=equity, fraction=None,
        )
    ledger_value = max(acc_value or 0.0, context_value)
    fraction = ledger_value / equity if equity is not None and equity > 0 else None
    return UnpricedExposure(
        any=True, measurable=True, ledger_value=ledger_value, context_value=context_value,
        symbols=symbols, has_short=has_short, equity=equity, fraction=fraction,
    )


def _names(exp: UnpricedExposure) -> str:
    return ", ".join(exp.symbols) if exp.symbols else "(unnamed)"


def exposure_block_reason(exp: UnpricedExposure, max_fraction: Any) -> Optional[str]:
    """Why a risk-increasing order must be blocked on this exposure, or None
    when the unpriced positions can be written down to $0 instead.

    Every reason names the symbols and says "no live mark", the wording the
    gate used before 2026-11-30. None for ``exp.any`` False (nothing unpriced).
    """
    if not exp.any:
        return None
    names = _names(exp)
    if not exp.measurable:
        return (
            f"open position(s) {names} have no live mark and their cost-basis value "
            "cannot be measured — unpriced exposure unknown; failing closed for BUY"
        )
    if exp.has_short:
        return (
            f"open position(s) {names} have no live mark and include a SHORT "
            "(no bounded worst case) — failing closed for BUY"
        )
    if exp.equity is None or exp.equity <= 0:
        return (
            f"open position(s) {names} have no live mark and account equity is not a "
            f"finite number > 0 ({exp.equity!r}) — failing closed for BUY"
        )
    limit = _finite(max_fraction)
    if limit is None or limit < 0:
        return (
            f"unpriced-equity limit is not a finite number >= 0 ({max_fraction!r}) — "
            "failing closed for BUY"
        )
    if exp.ledger_value is None or exp.fraction is None:  # pragma: no cover - measurable, equity > 0
        return "unpriced exposure could not be computed — failing closed for BUY"
    if exp.fraction > limit:
        return (
            f"open position(s) {names} have no live mark: ${exp.ledger_value:,.0f} unpriced = "
            f"{exp.fraction*100:.2f}% of ${exp.equity:,.0f} equity > limit {limit*100:.2f}% "
            "(RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION) — failing closed for BUY"
        )
    if not (exp.equity - exp.ledger_value > 0):
        return (
            f"open position(s) {names} have no live mark and no equity is left once they "
            "are valued at $0 — failing closed for BUY"
        )
    return None


def sod_equity_to_record(account: Any, positions: Optional[Iterable[Any]],
                         max_fraction: Any) -> Optional[float]:
    """The equity a start-of-day writer may record for ``account``, or None.

    Nothing unpriced: the account's equity, as before. Some positions
    unpriced: the REPORTED equity E (not ``E - U``) when the exposure would
    pass the gate (measurable, long-only, ``U / E`` within ``max_fraction``),
    else None (the writer then only reads, as before). ``positions`` is the
    whole ledger's open positions. Why E: the daily loss check compares the
    start-of-day value with ``E - U`` now, so a name unpriced at both ends is
    counted as a loss of its cost (conservative); the case where a name
    unpriced at the start is priced ABOVE its cost later is closed by
    ``repriced_gain`` (``execution/start_of_day_equity.py::for_risk_gate``).
    """
    if account is None:
        return None
    exp = unpriced_exposure(account, positions)
    if not exp.any:
        return getattr(account, "equity", None)
    if exposure_block_reason(exp, max_fraction) is not None:
        return None
    return exp.equity


def repriced_gain(recorded_unpriced: Iterable[str],
                  positions: Optional[Iterable[Any]]) -> Optional[float]:
    """Σ max(0, unrealized P&L) of the open positions whose symbol was unpriced
    when the start-of-day equity was recorded and is priced NOW.

    Such a name went into the recorded equity at cost; if it is now marked
    above cost, that gain is treated as having happened before the session
    started, so it is added to the start-of-day value and never hides a loss
    (conservative). A loss below cost is left in (it already counts against
    the day). None when one of those positions' P&L cannot be read (the
    caller then has no start-of-day value: the daily loss check fails closed).
    A name unpriced then and closed since is not covered (its realized P&L
    is in cash; disclosed in docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md).
    """
    names = {str(s).upper().strip() for s in (recorded_unpriced or ())}
    if not names:
        return 0.0
    gain = 0.0
    for p in positions or []:
        try:
            sym = str(p.symbol).upper().strip()
            if sym not in names or bool(getattr(p, "mark_is_estimated", False)):
                continue
        except Exception:  # noqa: BLE001 -- unreadable row: cannot rule it out
            return None
        upl = _finite(getattr(p, "unrealized_pl", None))
        if upl is None:
            return None
        gain += max(0.0, upl)
    return gain
