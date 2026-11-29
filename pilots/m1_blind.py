"""M1 blinding for the operator read paths outside ``pilots/paper_outcomes.py``
and ``pilots/experiments.py``: the trade retrospective (one trade and the
cohort insights) and the Strategy Report Card (batch review 11).

M1 (``docs/experiments/m1_module_sleeves.md``) keeps its sample hidden
server-side until its read is frozen (operator answer 5, 2026-11-27): a
module-sleeve trip (``strategy_id`` ``module/<name>``, the control included)
entered after ``execution.module_sleeve_study.BLIND_CUTOFF`` is served without
its outcome. This module only applies that rule; the cutoff, the frozen check
and :func:`~execution.module_sleeve_study.withhold` stay in
``execution/module_sleeve_study.py``, the one place that holds them.

Fail closed, as ``pilots/paper_broker.py::blind_m1_closed_trades`` does: when
the blinding state cannot be read at all, every module-sleeve trip is withheld
(pre-cutoff ones too) with :data:`FALLBACK_REASON`. Nothing here raises.

Machine consumers that drive trading (``signals/dynamic_weights.py``,
``compute_paper_outcomes(blind_m1=False)``) never call this module.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

#: Same text ``pilots/paper_broker.py::blind_m1_closed_trades`` uses on a failed check.
FALLBACK_REASON = "M1 blinding state unreadable: withheld"

#: ``excursion.evaluation_status`` / ``exit_context_status`` of a withheld trip.
STATUS_WITHHELD = "withheld"

WithholdCheck = Callable[[Any, Any], bool]


def _is_module_sleeve(strategy_id: Any) -> bool:
    return isinstance(strategy_id, str) and strategy_id.strip().lower().startswith("module/")


def withhold_check() -> tuple[WithholdCheck, dict[str, Any]]:
    """``(check, info)``. ``check(strategy_id, entry_ts)`` is True when that
    trip's outcome must be hidden now. ``info`` is the blinding block
    (``blinded``, ``basis``, ``as_of_cutoff``, ``m1_read_state``, ``detail``,
    ``note``) plus ``reason``, the text a withheld trip carries. Never raises."""
    try:
        from execution.module_sleeve_study import WITHHELD_REASON, blinding, withhold

        blind = blinding()

        def check(strategy_id: Any, entry_ts: Any) -> bool:
            try:
                return withhold(strategy_id, entry_ts, blind)
            except Exception:  # noqa: BLE001 -- fail closed
                return _is_module_sleeve(strategy_id)

        return check, {**blind, "reason": WITHHELD_REASON if blind.get("blinded") else None}
    except Exception as exc:  # noqa: BLE001 -- fail closed: every module trip withheld
        logger.warning("M1 blinding unavailable (%s); module-sleeve outcomes withheld", exc)
        detail = f"{type(exc).__name__}: {exc}"
        return (lambda strategy_id, _entry_ts: _is_module_sleeve(strategy_id)), {
            "blinded": True, "basis": None, "as_of_cutoff": None, "m1_read_state": None,
            "detail": detail, "note": f"{FALLBACK_REASON} (every module-sleeve trip; {detail})",
            "reason": FALLBACK_REASON,
        }


def _withheld(record: Mapping[str, Any], check: WithholdCheck) -> bool:
    try:
        return bool(check(record.get("strategy_id"), record.get("entry_ts")))
    except Exception:  # noqa: BLE001 -- fail closed
        return _is_module_sleeve(record.get("strategy_id"))


# ---------------------------------------------------------------------------
# Trade retrospective
# ---------------------------------------------------------------------------
#: Top-level outcome fields of a composed retrospective record
#: (``pilots/retrospective_composer.py::compose_trade_retrospective``).
RETRO_OUTCOME_KEYS = ("exit_price", "realized_pnl", "realized_pnl_pct")


def _withheld_excursion(original: Any, reason: str) -> dict[str, Any]:
    reached = original.get("bridge_reached") if isinstance(original, Mapping) else None
    return {"evaluation_status": STATUS_WITHHELD, "status": STATUS_WITHHELD, "bridge_reached": reached,
            "mae": None, "mfe": None, "edge_ratio": None, "realized_slippage": None, "reason": reason}


def withheld_narrative(record: Mapping[str, Any], reason: str) -> str:
    """The narrative of a withheld trip: what is known before the outcome, and why the rest is hidden."""
    side = str(record.get("side") or "").upper() or "trade"
    sym = record.get("symbol") or "this symbol"
    sid = record.get("strategy_id") or "a module sleeve"
    return f"{sid} {side} on {sym}: the outcome, the hold-period excursion and the exit context are {reason}."


def redact_retrospective(record: Any, check: WithholdCheck | None = None,
                         info: Mapping[str, Any] | None = None) -> Any:
    """A served copy of one composed retrospective record. A withheld M1 trip
    keeps the record's shape with its outcome fields (exit price, P&L, return),
    its excursion (MAE/MFE/edge ratio/slippage), its exit context and its
    outcome-derived narrative replaced, and ``outcome_withheld`` giving why.
    Entry facts, the entry snapshot and the calibration bin (read from the
    ``trades`` ledger, which module sleeves never reach) are kept. Any other
    record is returned unchanged. Never mutates its input; never raises."""
    if not isinstance(record, Mapping):
        return record
    if check is None:
        check, info = withhold_check()
    if not _withheld(record, check):
        return record
    reason = str((info or {}).get("reason") or FALLBACK_REASON)
    out = dict(record)
    for k in RETRO_OUTCOME_KEYS:
        out[k] = None
    out["exit_context"] = None
    out["exit_context_status"] = STATUS_WITHHELD
    for k in ("excursion", "evaluation"):
        if k in out:
            out[k] = _withheld_excursion(record.get(k), reason)
    text = withheld_narrative(record, reason)
    out["narrative"] = text
    if "narrative_text" in out:
        out["narrative_text"] = text
    out["outcome_withheld"] = reason
    return out


def drop_withheld(records: Any, check: WithholdCheck | None = None) -> tuple[list[Any], int]:
    """``(kept, withheld count)``: the records whose outcome M1 hides are left
    out (never served with a nulled outcome inside an aggregate). A non-list is
    treated as empty. Never raises."""
    if not isinstance(records, list):
        return [], 0
    if check is None:
        check, _ = withhold_check()
    kept = [r for r in records if not (isinstance(r, Mapping) and _withheld(r, check))]
    return kept, len(records) - len(kept)


def insights_blinding_fields(n_withheld: int, info: Mapping[str, Any]) -> dict[str, Any]:
    """The fields ``GET /pilots/paper-broker/retrospective/insights`` adds."""
    blinded = bool(info.get("blinded"))
    return {
        "m1_blinded": blinded,
        "m1_withheld_trips": int(n_withheld),
        "m1_withheld_reason": (str(info.get("reason") or FALLBACK_REASON) if n_withheld else None),
        "m1_as_of_cutoff": info.get("as_of_cutoff") if blinded else None,
    }


# ---------------------------------------------------------------------------
# Strategy Report Card
# ---------------------------------------------------------------------------
def report_card_blinding(withheld_count: int, info: Mapping[str, Any]) -> dict[str, Any]:
    """The ``m1_blinding`` block a module-sleeve Report Card row carries while
    M1 is blinded: the row's ``actual`` covers only the trips not withheld."""
    cutoff = info.get("as_of_cutoff")
    if cutoff:
        note = (f"M1 collecting: these figures cover trips entered on or before {cutoff} only "
                f"(already seen); {int(withheld_count)} later trip(s) withheld until M1's read is frozen.")
    else:
        note = (f"{FALLBACK_REASON}: every trip of this module sleeve is withheld "
                f"({int(withheld_count)} trip(s)).")
    return {
        "blinded": True,
        "basis": info.get("basis"),
        "as_of_cutoff": cutoff,
        "withheld_trade_count": int(withheld_count),
        "reason": str(info.get("reason") or FALLBACK_REASON),
        "note": note,
    }
