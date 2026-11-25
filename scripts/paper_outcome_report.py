"""
scripts/paper_outcome_report.py
===============================
Read-only operator report of realized paper outcomes per strategy, per module
sleeve (vs the random control) and per forward-test sleeve
(``pilots/paper_outcomes.py::compute_paper_outcomes``).

Usage::

    python scripts/paper_outcome_report.py            # tables
    python scripts/paper_outcome_report.py --json     # machine output
    python scripts/paper_outcome_report.py --since 2026-11-01
    python scripts/paper_outcome_report.py --crosscheck   # + sleeve vs IC cross-check

Percentages are shown as percent; "-" means unmeasurable (below its minimum n or
missing) -- the reason is printed under each table, never a fabricated 0.
Exit code 0 on success, 1 when the read itself failed (top-level ``error``).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from pilots.paper_outcomes import compute_paper_outcomes  # noqa: E402


def _pct(v: Optional[float], nd: int = 2) -> str:
    return "-" if v is None else f"{v * 100:.{nd}f}%"


def _num(v: Optional[float], nd: int = 2) -> str:
    return "-" if v is None else f"{v:.{nd}f}"


def _table(headers: List[str], rows: List[List[str]]) -> str:
    if not rows:
        return "  (none)"
    widths = [max(len(str(r[i])) for r in [headers] + rows) for i in range(len(headers))]
    line = lambda r: "  " + "  ".join(str(c).ljust(w) for c, w in zip(r, widths))  # noqa: E731
    return "\n".join([line(headers), line(["-" * w for w in widths])] + [line(r) for r in rows])


def render(out: Dict[str, Any]) -> str:
    parts: List[str] = [f"Paper outcomes  generated {out['generated_at']}  since {out['since'] or 'all time'}",
                        f"min n: {out['min_n']}"]
    if out.get("error"):
        parts.append(f"ERROR: {out['error']}")
    parts.append("\nSTRATEGIES")
    parts.append(_table(
        ["strategy", "family", "closed", "open", "win", "expect", "hold_d", "sharpe~", "trd/day", "pnl", "last"],
        [[s["strategy_id"], s["family"],
          str(s["n_closed"]) + (f" (+{s['excluded']} excl)" if s.get("excluded") else ""), str(s["n_open"]), _pct(s["win_rate"], 1),
          _pct(s["expectancy_pct"]), _num(s["median_hold_days"], 1), _num(s["sharpe_proxy"]),
          _num(s["trades_per_day"]), _num(s["total_realized_pnl"], 0), (s["last_trade"] or "-")[:10]]
         for s in out["strategies"]]))
    parts.append("\nMODULES  (sleeve vs module/control_random | main_pipeline attribution)")
    rows = []
    for m in out["modules"]:
        sl, at = m["sleeve"], m["pipeline_attribution"]
        rows.append([
            m["module"],
            "-" if sl is None else str(sl["n_closed"]),
            "-" if sl is None else _pct(sl["expectancy_pct"]),
            "-" if sl is None else _pct(sl["excess_vs_control_pct"]),
            str(at["n"]), _num(at["spearman_ic"], 3),
            _pct(at["top_tercile_expectancy_pct"]), _pct(at["bottom_tercile_expectancy_pct"]),
        ])
    parts.append(_table(["module", "sl_n", "sl_expect", "excess", "attr_n", "IC", "top_terc", "bot_terc"], rows))
    parts.append("\nFORWARD TESTS  (realized vs latest backtest, strategy-level)")
    parts.append(_table(
        ["sleeve", "closed", "win", "expect", "sharpe~", "bt_sharpe", "bt_win"],
        [[f["strategy_id"], str(f["n_closed"]), _pct(f["win_rate"], 1), _pct(f["expectancy_pct"]),
          _num(f["sharpe_proxy"]), _num(f["backtest_sharpe"]), _pct(f["backtest_win_rate"], 1)]
         for f in out["forward_tests"]]))
    notes: List[str] = []
    for s in out["strategies"]:
        if s["reason"]:
            notes.append(f"  {s['strategy_id']}: {s['reason']}")
    for m in out["modules"]:
        for label, rec in (("sleeve", m["sleeve"]), ("attribution", m["pipeline_attribution"])):
            if rec and rec.get("reason"):
                notes.append(f"  {m['module']} {label}: {rec['reason']}")
    if notes:
        parts.append("\nREASONS (why a cell is '-')")
        parts.extend(notes)
    kp = out.get("kelly_pace")
    if kp is not None:
        from scripts.feature_freeze_status import format_kelly_pace

        parts.append("\nKELLY SAMPLE PACE  (transactions ledger; ignores --since)")
        parts.append("  " + format_kelly_pace(kp))
    return "\n".join(parts)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Realized paper outcome report (read-only).")
    ap.add_argument("--json", action="store_true", help="machine-readable JSON")
    ap.add_argument("--since", default=None, help="ISO date/datetime; only trades closed/opened on or after it")
    ap.add_argument("--crosscheck", action="store_true",
                    help="add the module sleeve vs panel IC cross-check (signals/sleeve_ic_crosscheck.py)")
    ap.add_argument("--crosscheck-weeks", type=int, default=4, help="cross-check window in weeks")
    args = ap.parse_args(argv)
    out = compute_paper_outcomes(since=args.since)
    if args.crosscheck:
        from signals.sleeve_ic_crosscheck import collect_crosscheck

        out["sleeve_ic_crosscheck"] = collect_crosscheck(weeks=args.crosscheck_weeks)
    if args.json:
        print(json.dumps(out, indent=2, allow_nan=False, default=str))
    else:
        text = render(out)
        if args.crosscheck:
            from signals.sleeve_ic_crosscheck import render as render_crosscheck

            text += "\n\n" + "\n".join(render_crosscheck(out["sleeve_ic_crosscheck"]))
        print(text)
    return 1 if out.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
