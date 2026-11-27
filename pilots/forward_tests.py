"""Read helper for ``GET /strategy/forward-tests``: the paper forward-test sleeves.

One row per sleeve (``execution/forward_test_ids.py::all_sleeves``: every
variant of the SPY timing strategies, paper-traded by
``execution/forward_test_sleeves.py``). Two sources, each reported as it is:

* the paper ledger (``PaperAccountStore``, read-only, no quote fetch): open
  position qty and entry price, closed trades, wins, realized P&L net of costs (closed trades only), paper dividend income (``income_pnl``, apart);
* the latest cycle's targets file (``OUTPUT_DIR/forward_tests/
  forward_test_targets.json``): target exposure and its as-of bar, the
  sleeve's marked equity, the skip reason and the orders that cycle placed.

Missing data stays missing: no targets file yet -> the target fields are null
with ``targets_available=False``; a ledger error -> ``ledger_error`` set and the
ledger fields null (CONSTRAINT #4). Never raises (CONSTRAINT #6).

Dependency-light (pilots read-helper rule): ``data.paper_account_store`` and
the stdlib-only ``execution.forward_test_ids``, both imported lazily.
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

TARGETS_FILENAME = "forward_test_targets.json"


def _num(x: Any) -> Optional[float]:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _read_targets(output_dir: Path) -> Optional[Dict[str, Any]]:
    path = Path(output_dir) / "forward_tests" / TARGETS_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("forward tests: unreadable targets file (%s)", exc)
        return None


def forward_test_rows(*, output_dir: Optional[Path] = None, store: Any = None) -> Dict[str, Any]:
    """``{"enabled", "sleeve_cash", "targets_available", "generated_at",
    "session_date", "ran", "reason", "skipped_risk_checks", "ledger_error",
    "sleeves": [...]}``."""
    from execution.forward_test_ids import FORWARD_TEST_LABELS, all_sleeves
    from settings import settings

    out_dir = Path(output_dir if output_dir is not None else settings.OUTPUT_DIR)
    targets = _read_targets(out_dir)
    by_sid = {
        s.get("strategy_id"): s for s in (targets or {}).get("sleeves", []) if isinstance(s, dict)
    }
    sleeves = all_sleeves()
    ids = [sid for sid, _k, _v in sleeves]

    ledger_error: Optional[str] = None
    positions: Dict[str, List[Dict[str, Any]]] = {}
    stats: Dict[str, Dict[str, Any]] = {}
    try:
        if store is None:
            from data.paper_account_store import PaperAccountStore

            store = PaperAccountStore(readonly=True)
        positions = store.open_positions_by_strategy(ids)
        stats = store.closed_trade_stats_by_strategy(ids)
        # closed_trades / wins per position round trip (a sleeve's trims merge
        # into one trade, as paper_outcomes and the freeze count do); realized
        # P&L and the last exit stay the per-row SQL figures (sums are the same).
        rt = getattr(store, "closed_round_trip_stats_by_strategy", None)
        if callable(rt):
            for sid, counts in (rt(ids) or {}).items():
                if sid in stats:
                    stats[sid] = {**stats[sid], "n": counts["n"], "wins": counts["wins"]}
    except Exception as exc:  # noqa: BLE001
        ledger_error = f"paper ledger unavailable: {type(exc).__name__}"
        logger.error("forward tests: %s", exc)
    # Paper dividend income per sleeve (corporate-actions ledger), shown apart
    # from realized trade P&L. None = unreadable (never a made-up 0).
    income: Optional[Dict[str, float]] = None
    if not ledger_error:
        try:
            fn = getattr(store, "corporate_action_income_by_strategy", None)
            income = dict(fn(ids) or {}) if callable(fn) else {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("forward tests: dividend income unreadable (%s)", exc)

    pilot_labels = set()
    try:
        from pilots.catalog import list_pilots

        pilot_labels = {p.id for p in list_pilots()}
    except Exception as exc:  # noqa: BLE001
        logger.debug("forward tests: catalog unavailable (%s)", exc)

    rows: List[Dict[str, Any]] = []
    for sid, key, variant in sleeves:
        label = FORWARD_TEST_LABELS[key]
        t = by_sid.get(sid) or {}
        pos = [p for p in positions.get(sid, []) if p.get("symbol") == "SPY"]
        st = stats.get(sid)
        held = None if ledger_error else (pos[0]["qty"] if pos else 0.0)
        rows.append({
            "strategy_id": sid,
            "strategy": key,
            "variant": variant,
            "pilot_id": label if label in pilot_labels else None,
            "symbol": "SPY",
            "held_qty": held,
            "avg_entry_price": _num(pos[0]["avg_entry_price"]) if pos else None,
            "closed_trades": None if ledger_error else int((st or {}).get("n", 0)),
            "wins": None if ledger_error else int((st or {}).get("wins", 0)),
            "realized_pnl": None if ledger_error else _num((st or {}).get("realized_pnl", 0.0)),
            "income_pnl": None if income is None else _num(income.get(sid, 0.0)),
            "last_exit_ts": (st or {}).get("last_exit_ts"),
            "target_exposure": _num(t.get("exposure")),
            "target_as_of": t.get("as_of"),
            "target_reason": t.get("target_reason"),
            "sleeve_equity": _num(t.get("sleeve_equity")),
            "target_qty": _num(t.get("target_qty")),
            "skip": t.get("skip"),
            "last_orders": t.get("orders") or [],
        })
    return {
        "enabled": bool(getattr(settings, "FORWARD_TEST_ENABLED", True)),
        "sleeve_cash": _num(getattr(settings, "FORWARD_TEST_SLEEVE_CASH", None)),
        "targets_available": targets is not None,
        "generated_at": (targets or {}).get("generated_at"),
        "session_date": (targets or {}).get("session_date"),
        "ran": (targets or {}).get("ran"),
        "reason": (targets or {}).get("reason"),
        # Risk checks the last cycle's sleeve orders skipped (the regime
        # vetoes, FORWARD_TEST_SKIP_REGIME_GATES); null before any cycle ran.
        "skipped_risk_checks": (
            [str(c) for c in (targets or {}).get("skipped_risk_checks") or []]
            if targets is not None else None
        ),
        "ledger_error": ledger_error,
        "sleeves": rows,
    }
