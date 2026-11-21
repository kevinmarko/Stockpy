#!/usr/bin/env python3
"""One-time backfill of ``signal_module_scores_daily`` from rotated snapshots.

Plan: ``.claude/dynamic_signal_weights_implementation_plan.md`` §0. The live
panel starts filling only when the dynamic-signal-weights change ships; the
rotated ``OUTPUT_DIR/history/state_snapshot_*.json`` files already hold each
symbol's ``score_components`` (``raw score x weight in force``), so the raw
score can be backed out for the days they cover::

    raw = contribution / weight_in_force

* ``weight_in_force`` is the snapshot's own ``signal_weights_used`` when it
  has one; older snapshots fall back to today's regime-resolved
  ``settings.SIGNAL_WEIGHTS`` for that snapshot's ``market_regime``. Git shows
  no change to the default weights over the snapshot history, but an
  operator ``.env`` change is not recorded anywhere: that caveat is printed.
* Only where that weight is known and non-zero (``regime_multiplier`` and
  weight-0 modules are skipped), and only for finite contributions. A backed
  out ``|raw| > 1`` means the weight did not match and the row is skipped
  (counted, never clipped into range).
* ``coverage_floor`` is not a module and is skipped. Modules gated off for the
  regime that cycle have no contribution in the snapshot, so they have no
  backfilled row (the live writer stores them).
* One row per ET trading day per (symbol, module): the EARLIEST snapshot of
  the day wins, matching the live writer's first-write-wins rule, and rows
  already in the table are never overwritten.

Default is a dry run (counts only). ``--write`` writes; ``--db-url`` points at
another database (e.g. a COPY of the live DB for inspection).

    python scripts/backfill_signal_score_panel.py                 # dry run
    python scripts/backfill_signal_score_panel.py --write
    python scripts/backfill_signal_score_panel.py --write --db-url sqlite:////tmp/copy.db
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

logger = logging.getLogger("backfill_signal_score_panel")

#: Tolerance on |raw| <= 1 (float noise from the JSON round trip).
_RAW_TOLERANCE = 1e-6


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def rows_from_snapshot(
    snapshot: Dict[str, Any], fallback_weights: Dict[str, float]
) -> Tuple[List[Tuple[str, str, float]], Dict[str, int]]:
    """``(rows, counts)`` -- ``(symbol, module, raw_score)`` rows backed out of
    one snapshot, and skip counters. Pure."""
    counts = {"rows": 0, "skipped_no_weight": 0, "skipped_out_of_range": 0, "skipped_non_finite": 0}
    used = snapshot.get("signal_weights_used")
    weights: Dict[str, float] = {}
    if isinstance(used, dict) and used:
        weights = {str(k): f for k, v in used.items() if (f := _finite(v)) is not None}
    if not weights:
        weights = dict(fallback_weights)
    rows: List[Tuple[str, str, float]] = []
    for sig in snapshot.get("signals") or []:
        if not isinstance(sig, dict):
            continue
        symbol = str(sig.get("symbol") or "").strip().upper()
        comps = sig.get("score_components")
        if not symbol or not isinstance(comps, dict):
            continue
        for module, contrib in comps.items():
            if module == "coverage_floor":
                continue
            w = _finite(weights.get(module))
            if w is None or abs(w) < 1e-12:
                counts["skipped_no_weight"] += 1
                continue
            c = _finite(contrib)
            if c is None:
                counts["skipped_non_finite"] += 1
                continue
            raw = c / w
            if abs(raw) > 1.0 + _RAW_TOLERANCE:
                counts["skipped_out_of_range"] += 1
                continue
            rows.append((symbol, str(module), raw))
    counts["rows"] = len(rows)
    return rows, counts


def collect(history_dir: Path) -> Tuple[Dict[date, Tuple[str, List[Tuple[str, str, float]]]], Dict[str, int]]:
    """Earliest snapshot per ET trading day -> its backed-out rows."""
    from settings import settings
    from scripts.snapshot_diff import _parse_snapshot_filename
    from shared.market_hours import et_session_date
    from signals.aggregator import resolve_regime_weights
    from signals.dynamic_weights import is_trading_day

    totals = {"snapshots": 0, "days": 0, "rows": 0, "skipped_no_weight": 0,
              "skipped_out_of_range": 0, "skipped_non_finite": 0, "skipped_non_trading_day": 0,
              "unreadable": 0, "used_recorded_weights": 0}
    entries = []
    for p in sorted(history_dir.glob("state_snapshot_*.json")):
        ts = _parse_snapshot_filename(p.name)
        if ts is not None:
            entries.append((ts, p))
    entries.sort()
    by_day: Dict[date, Tuple[str, List[Tuple[str, str, float]]]] = {}
    for ts, p in entries:
        totals["snapshots"] += 1
        day = et_session_date(ts)
        if not is_trading_day(day):
            totals["skipped_non_trading_day"] += 1
            continue
        if day in by_day:
            continue  # earliest snapshot of the day wins
        try:
            snap = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            totals["unreadable"] += 1
            continue
        if not isinstance(snap, dict):
            totals["unreadable"] += 1
            continue
        if isinstance(snap.get("signal_weights_used"), dict) and snap["signal_weights_used"]:
            totals["used_recorded_weights"] += 1
        fallback = resolve_regime_weights(
            str(snap.get("market_regime") or ""), settings.REGIME_SIGNAL_WEIGHTS, settings.SIGNAL_WEIGHTS,
        )
        rows, counts = rows_from_snapshot(snap, fallback)
        for k, v in counts.items():
            totals[k] += v
        if rows:
            by_day[day] = (p.name, rows)
    totals["days"] = len(by_day)
    return by_day, totals


def main(argv: Optional[List[str]] = None) -> int:
    from settings import settings

    ap = argparse.ArgumentParser(description="Backfill signal_module_scores_daily from rotated snapshots.")
    ap.add_argument("--write", action="store_true", help="write rows (default: dry run)")
    ap.add_argument("--db-url", default=None, help="target database URL (default: db_config's)")
    ap.add_argument("--history-dir", default=None, help="default: OUTPUT_DIR/history")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    history_dir = Path(args.history_dir) if args.history_dir else Path(settings.OUTPUT_DIR) / "history"
    if not history_dir.is_dir():
        print(f"history directory not found: {history_dir}")
        return 1
    by_day, totals = collect(history_dir)
    print(json.dumps(totals, indent=2, sort_keys=True))
    if totals["used_recorded_weights"] < totals["days"]:
        print("CAVEAT: snapshots without signal_weights_used were backed out with TODAY's "
              "settings.SIGNAL_WEIGHTS; an operator weight change in .env over that period "
              "is not recorded and would mis-scale those rows (|raw| > 1 rows are skipped).")
    if by_day:
        print(f"days: {min(by_day)} .. {max(by_day)}")
    if not args.write:
        print("dry run: nothing written (pass --write)")
        return 0
    from data.signal_score_panel_store import SignalScorePanelStore

    store = SignalScorePanelStore(args.db_url)
    inserted = 0
    for day in sorted(by_day):
        name, rows = by_day[day]
        inserted += store.write_day(day, rows, run_id=f"backfill:{name}")
    print(f"inserted {inserted} row(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
