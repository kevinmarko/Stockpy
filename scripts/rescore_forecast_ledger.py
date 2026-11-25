"""
scripts/rescore_forecast_ledger.py
==================================
Re-score the forecast ledger's ALREADY-SCORED rows with today's scoring rule,
from the price bars already STORED in ``price_bars``. **DRY RUN BY DEFAULT**:
it opens the ledger read-only and prints what it would change. ``--write``
applies it.

Why
---
Older ``forecast_errors`` rows were scored by rules that have since been
fixed, and no fix went back over them:

* up to 5 days EARLY (``docs/known_issues/forecast_tracker_early_actualization.md``);
* at whatever price was current when a backlog cleared, not the due date's
  close (F5, ``docs/known_issues/forecast_ito_double_correction_and_horizon_units.md``);
* against a bar the vendor had rescaled for a dividend or split after the
  forecast (``price_bars`` is dividend-adjusted and re-adjusted in place after
  every ex-date, while a row's origin and forecast stay raw; see
  ``docs/known_issues/forecast_scoring_dividend_readjustment_2026_11.md``).

On the 2026-11-25 ledger, for example, AGNC's 30-day forecasts from nine
different days (Jul 30 to Aug 7) all carried the same stored actual. Every
skill statistic, the skill-weighted blend and the naive gate read these rows.

This script recomputes each scored row the way
``ForecastTracker.plan_actuals`` scores a pending row today
(``ForecastTracker.plan_rescore``): the close of its own due date
(US/Eastern day + ``BDay(h)``, NYSE-holiday gaps only), measured inside one
bar series and applied to the row's origin price, so no later re-adjustment
can change it.

It also fills the **price score** ``actual_price_raw`` (the plain share price
on the due date: the naive row recorded that day, else the stored due-date
close) on scored rows that lack it. The Monte Carlo band's calibration and
coverage read that column; without it they fall back to ``actual_price``.

Rules
-----
* **No network.** Bars come from ``HistoricalStore.read_stored_bars`` (stored
  rows only); nothing is fetched and no bar is written.
* **Never fabricate an actual.** A row whose due date has no stored bar, or
  whose reference close is missing, keeps its stored value and is counted as
  ``unresolved``.
* **Only scored, scorable rows.** Pending rows (``score_pending_forecasts.py``
  handles those) and rows marked ``unscorable_reason`` are never touched.
  ``forecast_price`` and every other column are kept; nothing is deleted.
* **Synthetic-data gate (fails closed)**, the same one
  ``score_pending_forecasts.py`` uses: a symbol whose stored closes are all
  the ``MockDataEngine`` price is skipped.
* **Per-symbol isolation.** One symbol's failure is counted under ``errors``
  and never stops the run.

Usage::

    python scripts/rescore_forecast_ledger.py                 # dry run (read-only)
    python scripts/rescore_forecast_ledger.py --json
    python scripts/rescore_forecast_ledger.py --symbol AGNC --symbol MFA
    python scripts/rescore_forecast_ledger.py --write         # apply (operator's OK first)

Exit code: 0 on success (dry run or write); 1 when any symbol failed or a
``--write`` changed fewer rows than planned (rerunning is safe); 2 when the
ledger could not be read at all.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.score_pending_forecasts import (  # noqa: E402
    _default_bars_loader,
    _ledger_symbol_horizons,
    is_synthetic_bars,
)

logger = logging.getLogger("rescore_forecast_ledger")


def run(
    db_path: Optional[str] = None,
    *,
    write: bool = False,
    symbols: Optional[Sequence[str]] = None,
    bars_loader: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Plan (and with ``write=True`` apply) re-scoring of scored ledger rows.

    Returns a JSON-able report: totals, per model/horizon counts and the
    median / largest absolute log change of the actual, per-symbol counts,
    ``skipped_synthetic``, ``errors`` and ``reason`` (non-None when the
    ledger could not be read at all). The dry run writes nothing.
    """
    import pandas as pd

    from forecasting.forecast_tracker import RESCORE_REL_TOLERANCE, ForecastTracker

    tracker = ForecastTracker(db_path=db_path, readonly=not write)
    report: Dict[str, Any] = {
        "mode": "write" if write else "dry_run",
        "db_path": tracker._db_path,  # noqa: SLF001 -- report which ledger was read
        "rel_tolerance": RESCORE_REL_TOLERANCE,
        "symbols_seen": 0,
        "totals": defaultdict(int),
        "by_model_horizon": {},
        "by_symbol": {},
        "skipped_synthetic": [],
        "errors": {},
        "write_shortfalls": 0,
        "reason": None,
    }
    # report["totals"] keys: checked, would_change, unresolved, raw_would_fill
    # (+ changed, raw_filled with --write).
    try:
        sym_h = _ledger_symbol_horizons(report["db_path"])
    except Exception as exc:  # noqa: BLE001
        report["reason"] = f"could not read the forecast ledger: {exc}"
        return _plain(report)
    if symbols:
        wanted = {s.upper() for s in symbols}
        sym_h = {s: h for s, h in sym_h.items() if s.upper() in wanted}
    loader = bars_loader or _default_bars_loader(db_path)

    totals = report["totals"]
    log_moves: Dict[str, List[float]] = defaultdict(list)
    for sym in sym_h:
        report["symbols_seen"] += 1
        try:
            bars = loader(sym)
            if bars is None:
                # Never None into the tracker: bars=None means "fetch them".
                bars = pd.DataFrame(columns=["Close"])
            try:
                synthetic = is_synthetic_bars(bars)
            except Exception:  # noqa: BLE001 -- fail closed
                synthetic = True
            if synthetic:
                report["skipped_synthetic"].append(sym)
                continue
            plan = tracker.plan_rescore(sym, bars=bars)
            changes = plan["changes"]
            raw = plan.get("rescore_raw") or {}
            row = {
                "checked": int(plan["checked"]),
                "would_change": len(changes),
                "unresolved": len(plan["unresolved"]),
                "raw_would_fill": len(raw),
            }
            for model, h, old, new in changes.values():
                key = f"{model}|{h}"
                if old is not None and old > 0 and new > 0:
                    log_moves[key].append(abs(math.log(new / old)))
                else:
                    log_moves[key].append(float("nan"))
            if write and changes:
                written = tracker.apply_rescore(plan["rescore"])
                row["changed"] = int(written)
                if written < len(plan["rescore"]):
                    report["write_shortfalls"] += 1
                    report["errors"][sym] = (
                        f"re-scored {written} of {len(plan['rescore'])} planned rows "
                        "-- rerunning is safe"
                    )
            if write and raw:
                filled = tracker.apply_raw_rescore(raw)
                row["raw_filled"] = int(filled)
                if filled < len(raw):
                    report["write_shortfalls"] += 1
                    report["errors"][sym] = (
                        f"wrote the price score on {filled} of {len(raw)} planned rows "
                        "-- rerunning is safe"
                    )
            for k, v in row.items():
                totals[k] += v
            if row["would_change"] or row["unresolved"] or row["raw_would_fill"]:
                report["by_symbol"][sym] = row
        except Exception as exc:  # noqa: BLE001 -- per-symbol isolation
            report["errors"][sym] = str(exc)

    for key, moves in sorted(log_moves.items()):
        model, h = key.split("|")
        finite = [m for m in moves if math.isfinite(m)]
        report["by_model_horizon"][key] = {
            "model": model,
            "horizon_days": int(h),
            "would_change": len(moves),
            "median_abs_log_change": statistics.median(finite) if finite else None,
            "max_abs_log_change": max(finite) if finite else None,
        }
    return _plain(report)


def _plain(report: Dict[str, Any]) -> Dict[str, Any]:
    """defaultdicts -> plain dicts (JSON-able, stable)."""
    report["totals"] = dict(report["totals"])
    return report


def render_text(report: Dict[str, Any]) -> str:
    """Human-readable summary of a :func:`run` report."""
    if report.get("reason"):
        return f"Forecast ledger re-score: NOT RUN -- {report['reason']}"
    t = report["totals"]
    lines = [
        f"Forecast ledger re-score ({report['mode']}) -- {report['db_path']}",
        f"  symbols seen:        {report['symbols_seen']}",
        f"  scored rows checked: {t.get('checked', 0)}",
        f"  would change:        {t.get('would_change', 0)}"
        f"  (|new/old - 1| > {report['rel_tolerance']})",
        f"  unresolved (kept):   {t.get('unresolved', 0)}",
        f"  price score to fill: {t.get('raw_would_fill', 0)}",
    ]
    if report["mode"] == "write":
        lines.append(f"  changed:             {t.get('changed', 0)}")
        lines.append(f"  price score filled:  {t.get('raw_filled', 0)}")
    if report["by_model_horizon"]:
        lines.append("")
        lines.append(f"  {'model':<14} {'h':>3} {'rows':>8} {'median |dln|':>13} {'max |dln|':>10}")
        for v in report["by_model_horizon"].values():
            med = v["median_abs_log_change"]
            mx = v["max_abs_log_change"]
            lines.append(
                f"  {v['model']:<14} {v['horizon_days']:>3} {v['would_change']:>8} "
                f"{(f'{med:.4f}' if med is not None else 'n/a'):>13} "
                f"{(f'{mx:.4f}' if mx is not None else 'n/a'):>10}"
            )
    if report["skipped_synthetic"]:
        lines.append(f"  skipped (synthetic bars): {', '.join(report['skipped_synthetic'])}")
    if report["errors"]:
        lines.append("  errors:")
        for sym, err in sorted(report["errors"].items()):
            lines.append(f"    {sym}: {err}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Re-score already-scored forecast-ledger rows with today's rule (dry run by default)."
    )
    parser.add_argument("--db", default=None, help="SQLite path (default: the platform ledger).")
    parser.add_argument("--symbol", action="append", help="Only this symbol (repeatable).")
    parser.add_argument("--write", action="store_true",
                        help="Apply the changes (default: read-only dry run).")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a table.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    report = run(args.db, write=args.write, symbols=args.symbol)
    print(json.dumps(report, indent=2, default=str) if args.json else render_text(report))
    if report.get("reason"):
        return 2
    if report["errors"]:
        return 1
    return 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    raise SystemExit(main())
