"""Descriptive report over the entry-decision log (skipped vs taken forward excess returns).

DESCRIPTIVE ONLY. Rows are collapsed to one per (trading_date, symbol): the
taken row if any that day, else a registered study's skip reason if any
(``PROTECTED_REASONS``), else the first skip. Excess return = stock - SPY,
close-to-close over 5/10/20 SPY sessions (ignores the ATR stop and exits).

Inference (``execution.entry_decision_stats.compare_groups``): per symbol the
rows are thinned to non-overlapping h-session windows, then standard errors
are clustered two ways -- by symbol and by the h-session block of the
decision date -- with a CR1 factor G/(G-1) per dimension and a t reference
with min(G_time, G_symbol) - 1 df. The thinned n is shown beside the raw n.
Cap-skipped names have lower Kelly by construction, so a stratified
comparison on the RAW dashboard Kelly Target (same definition for both
groups; None -> an explicit "unmeasured" stratum, never 0) is shown beside
every pooled one.

* default: counts and registered-study progress only (no differences).
* ``--study s1``: the registered S1 read. Progress only (no difference, no
  p-value) until BOTH groups have >= 40 distinct dates and >= 100 rows among
  the THINNED rows with the 10-session return resolved, AND each group's
  ``no_bars`` share (final ``no_bars`` rows / rows past the 20-session +
  grace window) is <= 10%. A failed attrition check is printed instead of a
  verdict.
* ``--all-reasons``: descriptive tables for every reason and rule verdict,
  under an explicit EXPLORATORY header. A registered study's own comparison
  (its skip reason vs taken, and its rule column's would-withhold vs pass)
  shows counts only until that study's gate is met: no peeking.

Usage: python scripts/entry_decision_report.py [--study s1] [--all-reasons] [--since YYYY-MM-DD] [--json]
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

# The report code lives in execution/entry_decision_read.py (importable by the
# API: no bootstrap). Every moved name is re-exported here, so
# ``from scripts.entry_decision_report import X`` keeps working.
from execution.entry_decision_read import (  # noqa: E402,F401
    _ET,
    COUNT_HORIZON,
    LABEL,
    NON_VERDICTS,
    RULE_COLUMNS,
    STUDIES,
    _group_counts,
    _groups,
    _kelly_strata,
    _load_sessions,
    _past_window,
    _public_cmp,
    _study_status,
    _today_et,
    build_report,
)
from execution.entry_decision_stats import (  # noqa: E402,F401
    HORIZONS,
    NO_BARS_GRACE_SESSIONS,
    REGISTERED_STUDIES,
    collapse_decisions,
    compare_groups,
    excess_returns,
    session_positions,
    terciles,
)


def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x * 100:+.2f}%"


def _share(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _strata_lines(ks: Dict[str, Any], indent: str) -> List[str]:
    L = []
    if ks.get("note"):
        L.append(f"{indent}kelly strata: {ks['note']}")
    for k in ks["strata"]:
        L.append(f"{indent}kelly {k['stratum']}: n_t={k['n_thinned_treated']} n_c={k['n_thinned_control']} "
                 f"diff {_pct(k['diff'])} se {_pct(k['se'])}")
    return L


def format_report(rep: Dict[str, Any]) -> str:
    L = [rep["label"], f"raw rows={rep['raw_rows']} collapsed rows={rep.get('collapsed_rows', 0)} "
         f"dates={rep.get('distinct_dates', 0)} symbols={rep.get('distinct_symbols', 0)} taken={rep.get('taken_rows', 0)} "
         f"calendar={rep.get('calendar')}"]
    for g in rep.get("groups", []):
        t, c = g["treated"], g["control"]
        L.append(f"- {g['name']}: treated rows={t['rows']} dates={t['distinct_dates']} syms={t['distinct_symbols']} "
                 f"resolved={t['resolved_rows']} pending={t['unresolved_pending']} no_bars={t['unresolved_no_bars']} "
                 f"(share {_share(t['no_bars_share'])}) | control rows={c['rows']} dates={c['distinct_dates']} "
                 f"resolved={c['resolved_rows']} no_bars share {_share(c['no_bars_share'])}")
        if g.get("withheld"):
            L.append(f"    {g['withheld']}")
        for h, blk in (g.get("by_horizon") or {}).items():
            p = blk["pooled"]
            L.append(f"    {h}d excess (raw n {p['n_raw_treated']}/{p['n_raw_control']}, thinned n "
                     f"{p['n_thinned_treated']}/{p['n_thinned_control']}): treated mean "
                     f"{_pct(p['treated_summary']['mean'])} median {_pct(p['treated_summary']['median'])}; control mean "
                     f"{_pct(p['control_summary']['mean'])} median {_pct(p['control_summary']['median'])}; "
                     f"diff {_pct(p['diff'])} se {_pct(p['se'])} ({p['se_method']})")
            L.extend(_strata_lines(blk["kelly_strata"], "      "))
    if rep.get("exploratory_header"):
        L.insert(1, rep["exploratory_header"])
    s = rep.get("study")
    if s:
        sk, tk = s["skipped"], s["taken"]
        L.append(f"\nStudy {s['study'].upper()} (registered, {s['horizon']}d horizon): "
                 f"skipped resolved rows={sk['resolved_rows']} thinned rows={sk['thinned_rows']} "
                 f"thinned dates={sk['thinned_dates']} no_bars share={_share(sk['no_bars_share'])}; "
                 f"taken resolved rows={tk['resolved_rows']} thinned rows={tk['thinned_rows']} "
                 f"thinned dates={tk['thinned_dates']} no_bars share={_share(tk['no_bars_share'])} "
                 f"(floor each, thinned: {s['floor']['min_dates_each']} dates, {s['floor']['min_rows_each']} rows; "
                 f"no_bars share <= {s['floor']['max_no_bars_share'] * 100:.0f}%)")
        if not s["gate_met"]:
            for f in s["gate_failures"]:
                L.append(f"Gate not met: {f}.")
            L.append("Planned n not reached or attrition check failed: progress only, no difference or p-value.")
        else:
            p = s["pooled"]
            L.append(f"Gate met. skipped - taken = {_pct(p['diff'])} se {_pct(p['se'])} p={p['p']} df={p['df']} "
                     f"({p['se_method']}; raw n {p['n_raw_treated']}/{p['n_raw_control']}, thinned n "
                     f"{p['n_thinned_treated']}/{p['n_thinned_control']})")
            L.extend(_strata_lines(s["kelly_strata"], "  "))
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--study", choices=sorted(STUDIES))
    ap.add_argument("--all-reasons", action="store_true")
    ap.add_argument("--since", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from data.entry_decision_store import EntryDecisionStore

    df = EntryDecisionStore(readonly=True).read_frame(since_trading_date=args.since)
    today = _today_et()
    sessions = _load_sessions(df, today)
    rep = build_report(df, study=args.study, all_reasons=args.all_reasons, sessions=sessions, today=today)
    print(json.dumps(rep, default=str, indent=2) if args.json else format_report(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
