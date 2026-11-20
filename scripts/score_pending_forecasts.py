"""
scripts/score_pending_forecasts.py
==================================
Score the forecast ledger's PENDING rows for EVERY symbol -- including
symbols that have left the universe -- from the price bars already STORED in
``price_bars``. **DRY RUN BY DEFAULT**: it opens the ledger read-only and
prints what it would do. ``--write`` applies it.

Why
---
``ForecastTracker.update_actuals`` only runs inside
``ForecastingEngine.generate_forecast``, i.e. only for symbols in the current
cycle. A symbol that leaves the universe keeps its pending rows forever
(~768k on the live ledger, 2026-11), so every skill statistic is computed on
the survivors only. This script scores them with the SAME code path the
pipeline uses (``ForecastTracker.update_actuals`` / ``plan_actuals``: each
row against the close of its own due date, never a later price), fed the
symbol's stored bars instead of a live fetch. See
``docs/known_issues/forecast_ledger_unscored_and_subpenny_2026_11.md``.

It also applies the minimum-scorable-price rule
(``forecasting.forecast_tracker.MIN_SCORABLE_ORIGIN_PRICE``, $1 at forecast
ORIGIN): a pending row with a sub-$1 origin is marked unscorable (it gets its
realized close but no error), and an ALREADY-SCORED sub-$1-origin row is
marked unscorable with its ``squared_error`` set to NULL
(``ForecastTracker.mark_unscorable``; ``actual_price`` and
``forecast_price`` are kept, so the error is recomputable). Rows are never
deleted.

Rules
-----
* **No network.** Bars come from ``HistoricalStore.read_stored_bars`` (the
  stored rows only); nothing is fetched and no bar is written.
* **Never fabricate an actual.** A row whose due date has no stored bar (and
  is not an NYSE-holiday gap) stays pending. A row not yet due stays pending.
* **Scale check (vendor re-adjustment).** ``price_bars`` is rescaled in place
  when the vendor re-adjusts a symbol's history (split / dividend), but a
  ledger row's prices are in its forecast day's scale. Scoring runs with
  ``check_scale=True``: when a row's exact origin price (own column or
  naive) and a stored close around its forecast day both exist and differ by
  more than ``ORIGIN_BAR_SCALE_TOLERANCE`` (5%), the row stays PENDING
  (``scale_mismatch``) -- never scored, never marked. A row whose origin
  price is unknown (no naive row and no stored close in the 7 calendar days
  before its forecast day) also stays pending (``origin_unknown``).
* **Synthetic-data gate (fails closed).** A symbol whose stored closes are
  ALL exactly the ``MockDataEngine`` price (``MOCK_CLOSE``, $10.00 -- the same
  signature ``scripts/audit_synthetic_data_leftovers.py`` uses) is skipped:
  nothing is scored or marked for it, and it is listed under
  ``skipped_synthetic``. If the check itself fails, the symbol is skipped
  too. A merely flat series is NOT treated as synthetic: real illiquid
  sub-penny names (e.g. a $0.0002 OTC stock) can print the same close for
  months.
* **Per-symbol isolation.** One symbol's failure is counted under
  ``errors`` and never stops the run.
* **No hidden write shortfalls.** With ``--write``, a symbol whose writes
  changed fewer rows than its plan (a lock timeout, or the daemon scoring
  the same rows meanwhile) is listed under ``errors`` and the exit code is
  1. Every write is conditional on the row's current state, so rerunning is
  safe.

Usage::

    python scripts/score_pending_forecasts.py                 # dry run (read-only)
    python scripts/score_pending_forecasts.py --json
    python scripts/score_pending_forecasts.py --symbol ABC --symbol XYZ
    python scripts/score_pending_forecasts.py --write         # apply (operator's OK first)

Exit code: 0 on success (dry run or write); 1 when any symbol failed or a
``--write`` fell short of its plan (rerunning is safe); 2 when the ledger
could not be read at all (nothing was checked, so it must not look like a
clean run).
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Stdlib-only module (safe before bootstrap); imported at module level so a
# broken import fails loudly instead of silently disabling the gate.
from scripts.audit_synthetic_data_leftovers import MOCK_CLOSE  # noqa: E402

logger = logging.getLogger("score_pending_forecasts")

#: Hint attached to every write shortfall.
_RERUN_HINT = "rerunning is safe (every write is conditional on the row's current state)"

#: Calendar days of stored bars read per symbol: the tracker's own maximum
#: due-date lookback (``ForecastTracker._load_closes`` caps at 3650 too).
BARS_LOOKBACK_DAYS = 3650

#: Tolerance for "exactly the MockDataEngine close".
_MOCK_CLOSE_TOL = 1e-9


def is_synthetic_bars(bars: Any) -> bool:
    """True when ``bars`` (a frame with ``Close``) holds at least two closes
    and every one of them is the ``MockDataEngine`` close (``MOCK_CLOSE``,
    $10.00, shared with ``scripts/audit_synthetic_data_leftovers.py``). An
    empty or one-bar frame is NOT synthetic (it is simply too short to score
    from); a flat series at any other price is not either. May raise on a
    malformed frame: the caller then SKIPS the symbol (fail closed)."""
    if bars is None or getattr(bars, "empty", True) or "Close" not in bars.columns:
        return False
    closes = bars["Close"].astype(float).dropna()
    if len(closes) < 2:
        return False
    return bool(((closes - float(MOCK_CLOSE)).abs() < _MOCK_CLOSE_TOL).all())


def _default_bars_loader(db_path: Optional[str]) -> Callable[[str], Any]:
    """Stored-bars reader: a read-only ``HistoricalStore`` on the same
    database as the ledger. Never touches the network."""
    from data.historical_store import HistoricalStore

    store = HistoricalStore(db_path=db_path, readonly=True) if db_path else HistoricalStore(readonly=True)

    def _load(symbol: str):
        return store.read_stored_bars(symbol, lookback_days=BARS_LOOKBACK_DAYS)

    return _load


def _ledger_symbol_horizons(db_path: str) -> Dict[str, List[int]]:
    """``{symbol: [horizons...]}`` over the whole ledger, read through a
    read-only connection. Raises on a DB error (the caller reports it)."""
    from db_config import sqlite_readonly_uri

    conn = sqlite3.connect(sqlite_readonly_uri(db_path), uri=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT symbol, horizon_days FROM forecast_errors"
        ).fetchall()
    finally:
        conn.close()
    out: Dict[str, List[int]] = defaultdict(list)
    for sym, h in rows:
        if sym is None or h is None:
            continue
        out[str(sym)].append(int(h))
    return {s: sorted(set(hs)) for s, hs in sorted(out.items())}


def run(
    db_path: Optional[str] = None,
    *,
    write: bool = False,
    symbols: Optional[Sequence[str]] = None,
    as_of: Optional[datetime] = None,
    bars_loader: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Plan (and with ``write=True`` apply) scoring of pending ledger rows.

    Returns a JSON-able report: totals, ``by_model`` counts, per-symbol
    detail, ``skipped_synthetic``, ``errors`` and ``reason`` (non-None when
    the ledger could not be read at all). The dry run opens the ledger
    read-only and writes nothing.
    """
    import pandas as pd

    from forecasting.forecast_tracker import MIN_SCORABLE_ORIGIN_PRICE, ForecastTracker

    now = as_of or datetime.now(timezone.utc)
    tracker = ForecastTracker(db_path=db_path, readonly=not write)
    ledger = tracker._db_path  # noqa: SLF001 -- report which ledger was read
    report: Dict[str, Any] = {
        "mode": "write" if write else "dry_run",
        "as_of": now.isoformat(),
        "db_path": ledger,
        "min_scorable_origin_price": MIN_SCORABLE_ORIGIN_PRICE,
        "symbols_seen": 0,
        "totals": defaultdict(int),
        "by_model": defaultdict(lambda: defaultdict(int)),
        "by_symbol": {},
        "unscorable_origin_sources": defaultdict(int),
        "unscorable_symbols": [],
        "skipped_synthetic": [],
        "errors": {},
        "write_shortfalls": 0,
        "reason": None,
    }
    try:
        sym_h = _ledger_symbol_horizons(ledger)
    except Exception as exc:  # noqa: BLE001
        report["reason"] = f"could not read the forecast ledger: {exc}"
        return _plain(report)
    if symbols:
        wanted = {s.upper() for s in symbols}
        sym_h = {s: h for s, h in sym_h.items() if s.upper() in wanted}
    loader = bars_loader or _default_bars_loader(db_path)

    totals = report["totals"]
    by_model = report["by_model"]
    for sym, horizons in sym_h.items():
        report["symbols_seen"] += 1
        try:
            bars = loader(sym)
            if bars is None:
                # Never None into the tracker: bars=None would mean "fetch
                # them yourself" (a live HistoricalStore.get_bars call).
                bars = pd.DataFrame(columns=["Close"])
            try:
                synthetic = is_synthetic_bars(bars)
            except Exception:  # noqa: BLE001 -- fail closed: an unverifiable symbol is skipped
                synthetic = True
            if synthetic:
                report["skipped_synthetic"].append(sym)
                continue
            plan = tracker.plan_actuals(sym, horizons, now, bars=bars, check_scale=True)
            scored_marks = tracker.plan_unscorable_scored(sym, bars=bars)
            models = plan["models"]
            row: Dict[str, int] = {
                "would_score": len(plan["score"]),
                "unscorable_pending": len(plan["unscorable"]),
                "unscorable_actuals": len(plan["unscorable_actuals"]),
                "unscorable_scored": len(scored_marks),
                "scale_mismatch": len(plan["scale_mismatch"]),
                "origin_unknown": len(plan["origin_unknown"]),
                "waiting_no_bar": len(plan["waiting"]),
                "not_due": int(plan["not_due"]),
            }
            for rid in plan["score"]:
                by_model[models[rid][0]]["would_score"] += 1
            for rid, (_origin, source) in plan["unscorable"].items():
                by_model[models[rid][0]]["unscorable_pending"] += 1
                report["unscorable_origin_sources"][source] += 1
            for key in ("waiting", "scale_mismatch", "origin_unknown"):
                label = "waiting_no_bar" if key == "waiting" else key
                for rid in plan[key]:
                    by_model[models[rid][0]][label] += 1
            for model, _h, _o, source in scored_marks.values():
                by_model[model]["unscorable_scored"] += 1
                report["unscorable_origin_sources"][source] += 1
            if plan["unscorable"] or scored_marks:
                report["unscorable_symbols"].append(sym)
            if write:
                detail = tracker.update_actuals_detail(sym, horizons, None, now, bars=bars,
                                                       check_scale=True)
                marked_scored = tracker.mark_unscorable(scored_marks.keys())
                row["scored"] = int(detail["scored"])
                row["marked_unscorable_pending"] = int(detail["marked"])
                row["unscorable_actuals_written"] = int(detail["unscorable_actuals"])
                row["marked_unscorable_scored"] = int(marked_scored)
                short = []
                if detail.get("error"):
                    short.append(f"write failed ({detail['error']}); nothing written for this symbol")
                for got, want, what in (
                    (detail["scored"], detail["planned_scored"], "scored"),
                    (detail["marked"], detail["planned_marked"], "marked unscorable"),
                    (detail["unscorable_actuals"], detail["planned_unscorable_actuals"],
                     "unscorable rows given their close"),
                    (marked_scored, len(scored_marks), "already-scored rows marked unscorable"),
                ):
                    if int(got) < int(want) and not detail.get("error"):
                        short.append(f"{what}: wrote {got} of {want} planned")
                if short:
                    report["write_shortfalls"] += 1
                    report["errors"][sym] = "; ".join(short) + f" -- {_RERUN_HINT}"
            for k, v in row.items():
                totals[k] += v
            if any(row.values()):
                report["by_symbol"][sym] = row
        except Exception as exc:  # noqa: BLE001 -- per-symbol isolation
            report["errors"][sym] = str(exc)
    return _plain(report)


def _plain(report: Dict[str, Any]) -> Dict[str, Any]:
    """defaultdicts -> plain dicts (JSON-able, stable)."""
    report["totals"] = dict(report["totals"])
    report["unscorable_origin_sources"] = dict(report["unscorable_origin_sources"])
    report["by_model"] = {m: dict(c) for m, c in sorted(report["by_model"].items())}
    return report


def render_text(report: Dict[str, Any]) -> str:
    head = "DRY RUN (read-only, nothing written)" if report["mode"] == "dry_run" else "WRITE"
    lines = [
        f"score_pending_forecasts -- {head}",
        f"ledger: {report['db_path']}",
        f"as of: {report['as_of']}   min scorable origin price: ${report['min_scorable_origin_price']:.2f}",
    ]
    if report.get("reason"):
        lines.append(f"NOT RUN: {report['reason']}")
        return "\n".join(lines)
    t = report["totals"]
    lines.append(f"symbols: {report['symbols_seen']}   with work: {len(report['by_symbol'])}   "
                 f"skipped (synthetic bars): {len(report['skipped_synthetic'])}   errors: {len(report['errors'])}")
    lines.append(
        f"rows that {'would be' if report['mode'] == 'dry_run' else 'were planned to be'} scored: "
        f"{t.get('would_score', 0)}"
    )
    lines.append(f"pending rows marked unscorable (sub-$1 origin): {t.get('unscorable_pending', 0)}"
                 f"   (of unscorable rows, given their close with no error: {t.get('unscorable_actuals', 0)})")
    lines.append(f"already-scored rows marked unscorable (sub-$1 origin, error -> NULL): "
                 f"{t.get('unscorable_scored', 0)}")
    if report.get("unscorable_origin_sources"):
        src = ", ".join(f"{k} {v}" for k, v in sorted(report["unscorable_origin_sources"].items()))
        lines.append(f"  origin price taken from: {src}   "
                     f"({len(report.get('unscorable_symbols') or [])} symbols)")
    lines.append(f"scale mismatch: origin price vs stored bars off by > 5% (stay pending): "
                 f"{t.get('scale_mismatch', 0)}")
    lines.append(f"origin price unknown (stay pending): {t.get('origin_unknown', 0)}")
    lines.append(f"past due, no stored bar for the due date (stay pending): {t.get('waiting_no_bar', 0)}")
    lines.append(f"not yet due (stay pending): {t.get('not_due', 0)}")
    if report["mode"] == "write":
        lines.append(f"WRITTEN: scored {t.get('scored', 0)}, "
                     f"marked unscorable (pending) {t.get('marked_unscorable_pending', 0)}, "
                     f"marked unscorable (already scored) {t.get('marked_unscorable_scored', 0)}; "
                     f"symbols short of plan: {report.get('write_shortfalls', 0)}")
    lines.append("")
    lines.append(f"  {'model':<20}{'score':>9}{'unsc pend':>11}{'unsc done':>11}"
                 f"{'scale mm':>10}{'orig unk':>10}{'no bar':>9}")
    for model, c in report["by_model"].items():
        lines.append(
            f"  {model:<20}{c.get('would_score', 0):>9}{c.get('unscorable_pending', 0):>11}"
            f"{c.get('unscorable_scored', 0):>11}{c.get('scale_mismatch', 0):>10}"
            f"{c.get('origin_unknown', 0):>10}{c.get('waiting_no_bar', 0):>9}"
        )
    if report["skipped_synthetic"]:
        lines.append("")
        lines.append("skipped (synthetic flat bars): " + ", ".join(report["skipped_synthetic"]))
    if report["errors"]:
        lines.append("")
        lines.append("errors:")
        for sym, err in sorted(report["errors"].items()):
            lines.append(f"  {sym}: {err}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score pending forecast-ledger rows from stored bars (dry run by default)."
    )
    parser.add_argument("--db", default=None, help="SQLite path (default: the platform ledger).")
    parser.add_argument("--symbol", action="append", help="Only this symbol (repeatable).")
    parser.add_argument("--write", action="store_true",
                        help="Apply: score rows and mark sub-$1-origin rows unscorable.")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a table.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    report = run(args.db, write=args.write, symbols=args.symbol)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_text(report))
    if report.get("reason"):
        return 2
    return 1 if report.get("errors") else 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
