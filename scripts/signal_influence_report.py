#!/usr/bin/env python3
"""Read-only report: each signal module's REAL influence on the composite score.

A module's nominal weight says how much its raw score is multiplied by; it does
not say how much it moves the ranking. A module that scores 0 on every name, or
nearly the same on every name, has weight but no influence on which symbols
rank high -- yet a constant non-zero score still shifts the whole composite
(the "level shift" column) and so changes how many names clear a buy threshold.

Source: the ``signal_module_scores_daily`` panel (raw scores before weights),
opened read-only. Weights: flat ``settings.SIGNAL_WEIGHTS`` -- the panel does
not record the regime-resolved or dynamic weights in force each session, so
those are NOT reflected. The composite is ``sum(weight * raw)`` per symbol-
session with a missing module counted as 0; it ignores the aggregator's
``50 +`` base and 0-100 clamp, regime/operator gates and the core-coverage
floor (see ``signals/influence_stats.py`` for the exact definitions).

Usage::

    python scripts/signal_influence_report.py
    python scripts/signal_influence_report.py --since 2026-10-01 --by-session
    python scripts/signal_influence_report.py --json
    python scripts/signal_influence_report.py --db /path/to/copy.db
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_WEIGHTS_SOURCE = "settings.SIGNAL_WEIGHTS (flat; regime/dynamic weights are not recorded in the panel)"


def _clean(obj: Any) -> Any:
    """NaN -> None so --json is valid JSON."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    return obj


def build_report(panel, weights: Mapping[str, float], *, by_session: bool = False,
                 weights_source: str = _WEIGHTS_SOURCE) -> Dict[str, Any]:
    from signals.influence_stats import influence_table

    report: Dict[str, Any] = {
        "weights_source": weights_source,
        "composite": "sum(weight*raw), missing module = 0; no 50-base/clamp/gates/coverage floor",
        "n_rows": int(len(panel)),
        "sessions": [],
        "modules": influence_table(panel, weights),
    }
    if len(panel):
        days = panel["trading_date"].astype(str).str[:10]
        report["sessions"] = sorted(set(days))
        if by_session:
            report["by_session"] = {d: influence_table(panel[days == d], weights)
                                    for d in report["sessions"]}
    return _clean(report)


def _pct(v: Any) -> Optional[float]:
    return None if v is None else v * 100.0


def _f(v: Any, spec: str) -> str:
    return "n/a" if v is None else format(v, spec)


def _table(rows: List[Dict[str, Any]]) -> List[str]:
    hdr = (f"{'module':<26}{'weight':>7}{'w%':>6}{'sd':>7}{'sd0':>7}{'infl%':>7}{'var%':>7}"
           f"{'zero%':>7}{'miss%':>7}{'pos%':>6}{'mean':>8}{'w*mean':>8}  note")
    out = [hdr, "-" * len(hdr)]
    for r in rows:
        note = "; ".join(x for x in (r.get("reason"), r.get("note")) if x)
        out.append(
            f"{r['module']:<26}{_f(r['weight'], '.1f'):>7}{_f(_pct(r['weight_share']), '.1f'):>6}"
            f"{_f(r['sd'], '.3f'):>7}{_f(r['sd_filled'], '.3f'):>7}"
            f"{_f(_pct(r['influence_share']), '.1f'):>7}"
            f"{_f(_pct(r['var_share']), '.1f'):>7}{_f(_pct(r['zero_pct']), '.1f'):>7}"
            f"{_f(_pct(r['missing_pct']), '.1f'):>7}{_f(_pct(r['pos_pct']), '.1f'):>6}"
            f"{_f(r['mean'], '.3f'):>8}{_f(r['level_shift'], '.2f'):>8}  {note}"
        )
    return out


def render_text(report: Dict[str, Any]) -> str:
    s = report["sessions"]
    lines = [
        "Signal influence report (read-only)",
        f"rows={report['n_rows']}  sessions={len(s)} ({s[0] if s else '-'} .. {s[-1] if s else '-'})",
        f"weights: {report['weights_source']}",
        f"composite: {report['composite']}",
        "w% = nominal weight share; sd = within-session sd where present; sd0 = same with "
        "missing as 0 (what the composite sees);",
        "infl% = |w|*sd0 share; var% = share of composite variance (cov decomposition on the "
        "zero-filled contribution, sums to 100); w*mean = level shift.",
        "",
    ]
    if not report["modules"]:
        lines.append("No panel rows in range.")
        return "\n".join(lines)
    lines += _table(report["modules"])
    for d, rows in (report.get("by_session") or {}).items():
        lines += ["", f"Session {d}"] + _table(rows)
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--since", default=None, help="Only sessions on/after YYYY-MM-DD.")
    parser.add_argument("--by-session", action="store_true", help="Also print each session separately.")
    parser.add_argument("--db", default=None, help="SQLite path (default: the platform ledger).")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a table.")
    args = parser.parse_args(argv)

    from data.signal_score_panel_store import SignalScorePanelStore
    from settings import settings

    store = SignalScorePanelStore(f"sqlite:///{args.db}" if args.db else None, readonly=True)
    panel = store.read_panel(start=args.since)
    report = build_report(panel, settings.SIGNAL_WEIGHTS, by_session=args.by_session)
    print(json.dumps(report, indent=2, default=str) if args.json else render_text(report))
    return 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
