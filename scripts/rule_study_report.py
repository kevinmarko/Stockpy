"""Pre-registered read of a rule study's shadow ledger (``rule_shadow_legs``).

Studies: ``execution/rule_studies.py``; pre-registration: each study's doc
(``docs/experiments/s2_atr_stop.md``). Read-only: the shadow ledger and
``paper_closed_trades`` are opened through ``db_config`` in read-only mode.

**Before the read point** the report prints progress only: entries, legs per
arm by status, divergent pairs per arm, weeks elapsed, row_lost share and the
A-shadow agreement with the real main_pipeline closes. It prints no
difference, no mean and no verdict (no peeking).

**Read point**: ``planned_entries`` entries have legs AND every treatment arm
has ``min_divergent`` divergent pairs among them; or the hard stop
(``hard_stop_weeks`` after ``start_date``) has passed.

**At the read point**, per treatment arm X:

* Cohort: the first ``planned_entries`` entries by source entry time. A leg
  still open is marked to market at its ``last_price`` (with the exit cost);
  ``row_lost`` legs and unpriced legs drop that pair (counted).
* ``d_X = net_ret_X - net_ret_A`` per entry. A pair is divergent when X's
  close reason or exit cycle differs from A's (an open leg vs a closed one
  differs).
* Mean d with a sign-flip (wild cluster, Rademacher) bootstrap clustered by
  the entry's ET ISO week, seeded; the one-sided ``1 - alpha`` lower bound
  (alpha 0.025: Bonferroni over two arms).
* Tail: X's 5th-percentile trade vs A's over the same pairs.
* Verdict: SHADOW_INVALID when the A-shadow agreement is below
  ``min_shadow_agreement``; none when agreement is unavailable (< 10
  comparable closes); UNDERPOWERED when the hard stop came short of n or of
  divergent pairs; ADOPT when the lower bound is > 0 and the tail is no
  worse than A's; otherwise KEEP. Changing the setting stays the operator's call.

Shadow agreement: among A-shadow legs whose real main_pipeline position (same
symbol and entry time) has closed with a ``signal_*`` or ``stop_atr`` reason,
the share where the close family (signal vs stop) and the ET exit date match.
Real closes with any other reason (e.g. ``flatten``, an operator action the
shadow cannot see) are left out and counted; a real close today while the
shadow leg is still open is pending, not a mismatch.

Usage: python scripts/rule_study_report.py [--study s2_atr_stop] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

import pandas as pd  # noqa: E402

# The report code lives in execution/rule_study_read.py (importable by the API:
# no bootstrap). Every moved name is re-exported here, so
# ``from scripts.rule_study_report import X`` keeps working.
from execution import rule_study_read as _read  # noqa: E402
from execution.rule_study_read import (  # noqa: E402,F401
    _DEGENERATE_STD,
    _ET,
    _MATCH_TOLERANCE_S,
    ROW_LOST_WARN_SHARE,
    TAIL_PCT,
    VERDICT_ADOPT,
    VERDICT_KEEP,
    VERDICT_SHADOW_INVALID,
    VERDICT_UNDERPOWERED,
    _et_date,
    _finite,
    _leg_counts,
    _leg_net,
    _load_real_closes,
    _pct,
    _same_exit,
    _today_et,
    _ts,
    arm_pairs,
    close_family,
    divergent_count,
    entry_table,
    freeze_or_load_read,
    frozen_read_path,
    read_pending_reason,
    shadow_agreement,
    sign_flip_lower_bound,
    weeks_elapsed,
)
from execution.rule_studies import RULE_STUDIES, RuleStudy, active_studies, get_study  # noqa: E402,F401


def build_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    real_closes: Optional[List[Mapping[str, Any]]],
    today: date,
    *,
    compute_results: bool = True,
) -> Dict[str, Any]:
    """``execution.rule_study_read.build_report`` with this module's
    ``weeks_elapsed`` / ``sign_flip_lower_bound`` (looked up at call time, so a
    patch on this module takes effect)."""
    return _read.build_report(
        study, legs, real_closes, today, compute_results=compute_results,
        weeks_elapsed_fn=weeks_elapsed, lower_bound_fn=sign_flip_lower_bound,
    )


def _fmt_pct(v: Any) -> str:
    return "n/a" if v is None else f"{100.0 * float(v):+.2f}%"


def format_report(rep: Dict[str, Any]) -> str:
    lines = [
        f"{rep['title']}  ({rep['study_id']}, doc {rep['doc_path']})",
        f"Start {rep['start_date']}, today {rep['today_et']} ET, {rep['weeks_elapsed']} of "
        f"{rep['hard_stop_weeks']} weeks. Arms: "
        + ", ".join(f"{a}={m:g}" for a, m in sorted(rep["arms"].items()))
        + f" (control {rep['control_arm']}).",
        f"Entries with legs: {rep['entries']} / {rep['planned_entries']} planned.",
    ]
    for arm, c in sorted(rep["legs_per_arm"].items()):
        share = rep["row_lost_share"].get(arm)
        lines.append(
            f"  arm {arm}: {c['total']} legs ({c['open']} open, {c['closed']} closed, "
            f"{c['row_lost']} row_lost{'' if share is None else f', {share:.0%}'})"
        )
    for arm, n in sorted(rep["divergent_pairs_in_cohort"].items()):
        lines.append(f"  divergent pairs {arm} vs {rep['control_arm']}: {n} / {rep['min_divergent']} needed")
    ag = rep["shadow_agreement"]
    if ag["rate"] is None:
        lines.append(f"Shadow agreement: unavailable ({ag['reason']}).")
    else:
        lines.append(
            f"Shadow agreement: {ag['rate']:.1%} ({ag['matches']}/{ag['comparable']}, "
            f"threshold {ag['threshold']:.0%})."
        )
    lines.append(
        f"  excluded non-rule real closes: {ag['excluded_non_rule_close']}, pending today: {ag['pending_today']}"
    )
    if rep.get("data_unavailable"):
        lines.append(f"DATA UNAVAILABLE: {rep['data_unavailable']}. Nothing computed or frozen; rerun.")
    if not rep["read_point"]:
        lines.append("Read point not reached: progress only (no differences, no verdict).")
        return "\n".join(lines)
    lines.append(f"READ POINT ({rep['read_point_reason']}).")
    if rep.get("read_pending"):
        lines.append(f"  READ PENDING, not frozen: {rep['read_pending']}. The next run tries again.")
    if rep.get("frozen_read_path"):
        lines.append(f"  Frozen read of {rep['today_et']} ET ({rep['frozen_read_path']}); later runs print this read.")
    if rep.get("frozen_read_error"):
        lines.append(f"  WARNING: {rep['frozen_read_error']}")
    for arm, r in sorted((rep["results"] or {}).items()):
        lines.append(
            f"  arm {arm} (x{r['multiple']:g}): pairs {r['pairs']}, divergent {r['divergent']}, "
            f"mean d {_fmt_pct(r['mean_d'])}, {r['lower_bound_level']:.1%} lower bound "
            f"{_fmt_pct(r['lower_bound'])} ({r['clusters']} week clusters"
            + (f"; {r['inference_note']}" if r["inference_note"] else "") + ")"
        )
        lines.append(
            f"    p5 arm {_fmt_pct(r['p5_arm'])} vs control {_fmt_pct(r['p5_control'])}; "
            f"dropped {r['dropped']}; marked to market {r['marked_to_market']}"
        )
        if r["row_lost_warning"]:
            lines.append(f"    WARNING: row_lost above {ROW_LOST_WARN_SHARE:.0%} of legs.")
        lines.append(f"    verdict: {r['verdict']} ({r['verdict_reason']})")
    if rep["recommended_arm"]:
        lines.append(f"Recommended arm: {rep['recommended_arm']} (the operator decides).")
    return "\n".join(lines)



def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--study", choices=sorted(s.study_id for s in RULE_STUDIES), default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from data.rule_shadow_store import RuleShadowStore

    studies = [get_study(args.study)] if args.study else list(active_studies())
    legs_error: Optional[str] = None
    try:
        legs = RuleShadowStore(readonly=True).read_frame(strict=True)
    except Exception as exc:  # noqa: BLE001 -- reported; never frozen as an empty read
        legs, legs_error = pd.DataFrame(), f"shadow legs unreadable: {type(exc).__name__}: {exc}"
    real = _load_real_closes()
    unavailable = legs_error or (None if real is not None else "real main_pipeline closes unreadable")
    today = _today_et()
    reports = [
        freeze_or_load_read(s, build_report(s, legs, real, today), frozen_read_path(s),
                            data_unavailable=unavailable)
        for s in studies if s is not None
    ]
    if args.json:
        print(json.dumps(reports, default=str, indent=2))
    else:
        print("\n\n".join(format_report(r) for r in reports) if reports else "No rule studies registered.")
    # Non-zero when a report could not load its data (never a silent empty read).
    return 2 if any(r.get("data_unavailable") for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
