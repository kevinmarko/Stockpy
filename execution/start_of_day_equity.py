"""Start-of-day account equity for the pre-trade daily loss limit.

``execution/risk_gate.py::daily_loss_limit_check`` compares current equity to
the equity at the start of the ET trading session. The paper pipeline used to
build its ``RiskContext`` without a start-of-day value, so the check always
passed ("start-of-day equity unavailable -- skipping"). This module saves that
value once per ET session (operator decision, 2026-11) and the gate now fails
closed for BUYs when it is missing.

* ``record_if_new_session(equity, now)`` stores the FIRST finite equity > 0
  seen in an ET session and returns the stored value for that session (the
  earlier one if a value was already saved). A non-finite or non-positive
  equity is never stored.
* ``get(now)`` returns the saved value for ``now``'s ET session, or None
  (no value yet, a value from another session, or an unreadable file).
* ``for_risk_gate(account, positions, now)`` is what the gate callers use
  (2026-11-30, execution/unpriced_marks.py): it records the account's equity
  when nothing is unpriced, or when the unpriced part is measurable, long and
  within ``RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION`` (it used to refuse on ANY
  cost-basis mark, which left the daily loss check failing closed all day on
  2026-11-30), and returns the saved value plus the above-cost gain of the
  names that were unpriced when it was recorded and are priced now.

The record also lists ``unpriced_symbols``: the names valued at cost when it
was written (an additive field; a file written before 2026-11-30 reads as
none, so it behaves exactly as before).

The file is ``settings.OUTPUT_DIR / start_of_day_equity.json``, written
atomically (temp file + ``os.replace``). It holds only the current session's
value: a new session overwrites the previous one. Neither function raises.

Synthetic-data gate: a synthetic cycle must not write it. The orchestrator's
paper path (``main_orchestrator._execute_broker_orders``) is only reached on a
real-data cycle (``BrokerExecutionStep`` returns first on a synthetic one);
a caller that does know its cycle is synthetic passes ``synthetic=True`` and
nothing is written.

"Start of day" is the first equity observed by a writer during the session
(the paper pipeline records it on its first tradable cycle), not a snapshot
taken at the 09:30 open. Since extended-hours paper trading (2026-11-25) that
first tradable cycle is usually the 04:00 ET pre-market one, so the value is
the prior-close marks of that cycle and the daily loss limit includes the
overnight / pre-market gap (a changed default, disclosed in
``.claude/paper_extended_hours_walkthrough.md``). Two processes racing on the first write of a
session can each store their own reading; the later ``os.replace`` wins and
both readings are first-of-session observations of the same ledger.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

FILENAME = "start_of_day_equity.json"

#: One file per paper ledger (2026-11-25): the paper-lab ledger
#: (execution/paper_lab_ledger.py) has its own equity, so its daily loss
#: limit must not read the main account's start-of-day value, or the reverse.
#: "main" keeps the original file name. The paper-sleeves ledger
#: (execution/paper_sleeves_ledger.py, 2026-12-01) gets its own file too.
LEDGER_FILENAMES = {
    "main": FILENAME,
    "lab": "start_of_day_equity_lab.json",
    "sleeves": "start_of_day_equity_sleeves.json",
    "agent": "start_of_day_equity_agent.json",
}
#: Study A1 is blinded until its read: an agent arm's equity is never logged.
_AMOUNT_WITHHELD = frozenset({"agent"})


def _check_ledger(ledger: str) -> None:
    if ledger not in LEDGER_FILENAMES:
        raise ValueError(f"unknown paper ledger {ledger!r}; expected one of {sorted(LEDGER_FILENAMES)}")


def _path(output_dir: Optional[Any] = None, ledger: str = "main") -> Path:
    _check_ledger(ledger)
    if output_dir is None:
        from settings import settings

        output_dir = settings.OUTPUT_DIR
    return Path(output_dir) / LEDGER_FILENAMES[ledger]


def _now(now: Optional[datetime]) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


def _session_key(now: datetime) -> str:
    from shared.market_hours import et_session_date

    return et_session_date(now).isoformat()


def _positive_finite(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def get_record(now: Optional[datetime] = None, *, output_dir: Optional[Any] = None,
               ledger: str = "main") -> Optional[dict]:
    """``{"equity": float, "unpriced_symbols": tuple[str, ...]}`` saved for
    ``now``'s ET session on ``ledger``, else None. ``unpriced_symbols`` is
    ``()`` for a file written before the field existed. An unreadable
    ``unpriced_symbols`` makes the whole record unreadable (None: the gate
    then fails closed for a BUY), never "none were unpriced". Never raises,
    except ValueError for an unknown ledger (a programming error)."""
    _check_ledger(ledger)
    try:
        path = _path(output_dir, ledger)
        if not path.exists():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or doc.get("session_date") != _session_key(_now(now)):
            return None
        equity = _positive_finite(doc.get("equity"))
        if equity is None:
            return None
        raw = doc.get("unpriced_symbols", [])
        if raw is None:
            raw = []
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            logger.warning("start_of_day_equity: unreadable unpriced_symbols %r; treated as missing.", raw)
            return None
        return {"equity": equity, "unpriced_symbols": tuple(x.upper().strip() for x in raw)}
    except Exception as exc:  # noqa: BLE001 -- unreadable = unknown, never a crash
        logger.warning("start_of_day_equity: could not read the saved value (%s); treated as missing.", exc)
        return None


def get(now: Optional[datetime] = None, *, output_dir: Optional[Any] = None,
        ledger: str = "main") -> Optional[float]:
    """The saved start-of-day equity for ``now``'s ET session on ``ledger``
    ("main" or "lab"), else None. Never raises, except ValueError for an
    unknown ledger (a programming error, not a data gap)."""
    rec = get_record(now, output_dir=output_dir, ledger=ledger)
    return None if rec is None else rec["equity"]


def record_if_new_session(
    equity: Any,
    now: Optional[datetime] = None,
    *,
    synthetic: bool = False,
    output_dir: Optional[Any] = None,
    ledger: str = "main",
    unpriced_symbols: Any = (),
) -> Optional[float]:
    """Save ``equity`` as this ET session's start-of-day equity if none is saved yet.

    ``unpriced_symbols`` names the positions valued at cost in ``equity``
    (saved with it; see ``for_risk_gate``). Returns the session's
    start-of-day equity after the call: the value already saved, the one just
    saved, or None when there is none (equity not finite/positive, a
    synthetic cycle, or a failed write). Never raises.
    """
    now = _now(now)
    _check_ledger(ledger)  # ValueError for an unknown ledger, before any write
    existing = get(now, output_dir=output_dir, ledger=ledger)
    if existing is not None:
        return existing
    if synthetic:
        logger.info("start_of_day_equity: synthetic cycle; not recording a start-of-day equity.")
        return None
    value = _positive_finite(equity)
    if value is None:
        logger.warning(
            "start_of_day_equity: equity %s is not a finite number > 0; not recorded.",
            "(withheld)" if ledger in _AMOUNT_WITHHELD else repr(equity),
        )
        return None
    try:
        from reporting.atomic_write import atomic_write_json

        names = sorted({str(x).upper().strip() for x in (unpriced_symbols or ())})
        atomic_write_json(_path(output_dir, ledger), {
            "session_date": _session_key(now),
            "equity": value,
            "recorded_at": now.astimezone(timezone.utc).isoformat() if now.tzinfo else now.isoformat(),
            "unpriced_symbols": names,
        })
    except Exception as exc:  # noqa: BLE001 -- a failed write leaves the value missing (gate fails closed)
        logger.warning("start_of_day_equity: could not save the start-of-day equity (%s).", exc)
        return None
    logger.info("start_of_day_equity: recorded %s for ET session %s (%s ledger).",
                "(amount withheld)" if ledger in _AMOUNT_WITHHELD else f"{value:.2f}",
                _session_key(now), ledger)
    return value


def for_risk_gate(
    account: Any,
    positions: Any,
    now: Optional[datetime] = None,
    *,
    record: bool = True,
    synthetic: bool = False,
    output_dir: Optional[Any] = None,
    ledger: str = "main",
    max_fraction: Optional[float] = None,
) -> Optional[float]:
    """The start-of-day equity a gate caller puts in ``RiskContext``.

    ``positions`` is the WHOLE ledger's open positions (the same read as
    ``account``). With ``record`` (and not ``synthetic``) the session's first
    reading is saved when ``execution.unpriced_marks.sod_equity_to_record``
    allows it: the reported equity when nothing is unpriced, or when the
    unpriced part is measurable, long-only and at most ``max_fraction``
    (default ``settings.RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION``) of equity;
    otherwise nothing is written and the saved value (if any) is only read,
    as before. ``record=False`` only reads.

    Returns the saved value plus ``unpriced_marks.repriced_gain``: the
    above-cost unrealized gain of the names that were unpriced when it was
    saved and are priced now (recorded at cost, so without this a gain they
    made before the session could hide a loss made during it). None when
    nothing is saved for the session, or that gain cannot be measured (the
    daily loss check then fails closed for a BUY). A record without
    ``unpriced_symbols`` (written before 2026-11-30) gets no adjustment.
    Never raises, except ValueError for an unknown ledger.
    """
    _check_ledger(ledger)
    now = _now(now)
    try:
        from execution import unpriced_marks

        if max_fraction is None:
            from settings import settings

            max_fraction = getattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.0)
        positions = list(positions or [])
        if record and account is not None:
            to_record = unpriced_marks.sod_equity_to_record(account, positions, max_fraction)
            if to_record is not None:
                exp = unpriced_marks.unpriced_exposure(account, positions)
                record_if_new_session(
                    to_record, now, synthetic=synthetic, output_dir=output_dir,
                    ledger=ledger, unpriced_symbols=exp.symbols,
                )
        rec = get_record(now, output_dir=output_dir, ledger=ledger)
        if rec is None:
            return None
        gain = unpriced_marks.repriced_gain(rec["unpriced_symbols"], positions)
        if gain is None:
            logger.warning(
                "start_of_day_equity: the P&L of %s (unpriced at the start of the session) "
                "cannot be read; no start-of-day equity this cycle (BUYs fail closed).",
                list(rec["unpriced_symbols"]),
            )
            return None
        return rec["equity"] + gain
    except Exception as exc:  # noqa: BLE001 -- unknown = missing (the gate fails closed)
        logger.warning("start_of_day_equity: for_risk_gate failed (%s); treated as missing.", exc)
        return None
