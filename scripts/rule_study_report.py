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

* Cohort: the first ``planned_entries`` entries by source entry time (at the
  hard stop, only entries made at or before the hard-stop instant, 00:00 ET on
  the hard-stop date; later ones are excluded and disclosed, operator
  2026-11-29). A leg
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

**Entry studies** (``kind="entry"``, S3, ``execution/rule_studies.py``) read the
legs entered on the FIRST ``planned_days`` OBSERVED ET sessions
(``RuleShadowStore.observed_sessions``; at the hard stop only those dated
before the hard-stop date) through a calendar-time daily book:
D_arm(t) = book_arm(t) - book_A(t), book = sum of weight x (leg's daily return
from stored closes - shrunk beta x SPY's daily return) over the legs open on
session t; then a calendar-week sign-flip test (exact up to 16 non-zero weeks)
with Holm's step-down across the treatment arms, the per-arm divergent-week
requirement (NOT_MEASURED below it), the drawdown and lost-evidence rules and
the agreement check (Jaccard of arm A's entries vs the live ``taken`` entry
decisions, read sessions only). Method: the "Entry studies" comment in
``execution/rule_study_read.py`` and ``docs/experiments/s3_entry_rules.md``.
While an entry read is pending or not frozen, no D, p or verdict is printed.

**Paper sleeves** (entry studies): a separate read of each rule arm's paper
sleeve (``rulearm/<study>/<arm>``) on the shadow's method: the sleeve's real
fills entered on the same read sessions, in the same calendar-time,
beta-adjusted daily book (open positions pay their real entry fees and the
model's exit cost). Per arm: the book total; per treatment arm, ``sleeve_d``
(the summed book difference vs A) with its week-cluster SE and, once the
shadow read is frozen, ``sleeve_contradicts``: True only when the sleeve
lands on the other side of zero from the shadow's mean D by more than 0.5 SE
(``SLEEVE_CONTRADICT_SE``); None when a close is pending, when the runner did
not cover more than 10% of the read sessions for the arm or A, when the arm or
A skipped more than 10% of its attempted entries for capacity
(``capacity_skips.jsonl``), when more than 10% of the divergent sleeve legs
of the arm and A pooled, by count or by entry notional, are lost evidence with
no realized P&L for the add-back and at least 2 such legs are lost (a leg diverges when the other side has no leg on
its symbol and entry session; a never-measurable leg, e.g. a short, is
dropped from both books as in the shadow read; a trade without an entry time
counts as lost and, when the other side holds the symbol, drops that symbol
from the pair), with fewer than 4
non-zero weeks of the divergent legs' sleeve D, a degenerate SE, or not run
(sizing-only D and E). It is also True when the book with the dropped closed
legs' (market-adjusted) realized P&L added back contradicts: hidden evidence
leans toward the control. Voided sleeve entries (``execution/rule_arm_voids.py``:
the open position and its ``voided_pre_fix_seed`` sell) are not sleeve-read
legs at all. Once the shadow read is frozen the sleeve book is pinned to it
(its ``today_et``, read window and book calendar; betas shrunk toward the
shadow legs' prior). It freezes on its own, write-once, in
``<study>_sleeve_read.json``, once the shadow read is frozen and nothing is
pending, and never blocks the shadow read. Stage 3 reads only that file.

**Deferral studies** (``kind="deferral"``, S4,
``docs/experiments/s4_extended_hours_entries.md``) read one pair per
``rule_shadow_deferrals`` row: arm A (the real pre/post fill) and arm B (the
entry deferred to the first usable regular cycle; a cancelled or exited-first
deferral has a 0 return and is kept, ``a_lost`` / ``b_unpriced`` /
``b_missed_session`` drop the pair, counted). Before the read point it prints
only the extended entries counted, legs per arm by status, weeks elapsed, the
read point and the pending-B count. Read point: the first ``planned_entries``
(80) entries all resolved, or the hard stop (40 weeks; pending rows dropped,
counted). Open legs (and legs closed on the read day) are marked at the stored
close of the last completed session before the read day, which must be later
than the leg's entry (else the read pends). d = B - A clustered by the ET ISO
week of A's entry; the seeded sign-flip p (ADOPT: mean d >= 0.005, p < 0.05,
B's 5th percentile no worse) and its mirror (the ``extended_better`` label in
KEEP); UNDERPOWERED below 40 usable pairs (freezes even with the agreement
unavailable); SHADOW_INVALID below 90% agreement. ADOPT is report-only. Method:
the "Deferral studies" comment in ``execution/rule_study_read.py``.

**Sizing studies** (``kind="sizing"``, S6, ``docs/experiments/s6_sizing.md``)
read one pair per ``rule_shadow_sizing`` row: both legs at the real fill and
qty (one return r, arm A's; a differing B return is counted), arm A's weight
the logged live one, arm B's the probe as live applies it. Before the read
point it prints only the entries counted, legs per arm by status, the
divergent count (|w_B - w_A| > 1e-9, weights only), weeks elapsed and the
read point. Read point: the 100th entry, or the hard stop (26 weeks). A
complete cohort with fewer than 25 divergent entries (or the hard stop short
of 100 / 25) is UNDERPOWERED from the weights alone and freezes even with the
agreement unavailable. Otherwise open legs are marked by the S3 rule (the
read pends until every mark exists), d = 100k x (w_B - w_A) x r is clustered
by the ET ISO week of the entry and read with the seeded sign-flip lower bound
(seed 20261127): SHADOW_INVALID below 90% agreement, NOT_COMPARABLE when sum
w_B > 1.25 x sum w_A over the cohort, ADOPT when the bound > 0 and B's
5th-percentile dollar outcome is no worse than A's (it writes the paper-only
``PAPER_PIPELINE_FLAT_PROBE_SIZING``), else KEEP (``kelly_better`` when the
mirrored bound is > 0). Method: the "Sizing studies" comment in
``execution/rule_study_read.py``.

**Exit-rules studies** (``kind="exit_rules"``, S5,
``docs/experiments/s5_exit_rules.md``) are S2's exit read with the arms
differing in the exit RULE: A = the live exits (signal, then the fixed ATR
stop), B = A + a trailing stop, C = A + a time stop, every arm at k_act (the
live ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` in force at activation). Before the
read point it prints only the entries, legs per arm by status, the divergent
pairs per arm, the shadow agreement, weeks, the guard disclosure and k_act.
Read point: the first 120 entries AND 25 divergent pairs for every treatment
arm, or the hard stop (30 weeks; the cohort cut at its instant). No early read:
a complete cohort with an arm short of 25 waits for the hard stop. d = X - A,
open legs marked at ``last_price``; the seeded sign-flip one-sided 97.5% lower
bound (seed 20261127). Verdict order: SHADOW_INVALID -> UNDERPOWERED (freezes
even with the agreement unavailable) -> pending -> ADOPT (bound > 0 and the
arm's 5th-percentile trade no worse than A's; two ADOPTs: the higher bound) ->
KEEP. An ADOPT writes the arm's one paper-only key (D2 S5 PR 3: B
PAPER_PIPELINE_TRAILING_STOP_ENABLED, C PAPER_PIPELINE_TIME_STOP_SESSIONS,
via ``rule_study_promotion``). A pending read prints no
result. Method: the "Exit-rules studies" comment in
``execution/rule_study_read.py``.

Usage: python scripts/rule_study_report.py [--study s2_atr_stop] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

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
    arm_pairs,
    _bars_lookback,
    _BARS_PRE_START_DAYS,
    BETA_LOOKBACK_SESSIONS,
    BETA_MIN_SESSIONS,
    BETA_VASICEK_MIN_LEGS,
    _book_records,
    CLOSE_PENDING_GRACE_SESSIONS,
    _entry_decision_db_absent,
    estimate_beta,
    vasicek_betas,
    _holm_order,
    _leg_book,
    _load_leg_closes,
    _own_book,
    _paired_book,
    recommend_arm,
    _sizing_only_floor,
    StoredCloses,
    _build_entry_report,
    close_family,
    _day_set,
    _DEGENERATE_STD,
    _divergence,
    divergent_count,
    guard_blocked_counts,
    DRAWDOWN_MULTIPLE,
    entry_agreement,
    entry_day_legs,
    legs_from_start,
    freeze_identity,
    _frozen_is_stale,
    _sleeve_frozen_is_stale,
    _parse_instant,
    _snapshot_sleeve_cash,
    _sleeve_snapshot_fields,
    entry_sign_flip_test,
    entry_table,
    _ET,
    _et_date,
    EXACT_SIGN_FLIP_MAX_CLUSTERS,
    exact_sign_flip_p,
    _finite,
    freeze_or_load_read,
    frozen_read_path,
    holm_adjust,
    holm_thresholds,
    _leg_counts,
    _leg_day,
    _leg_net,
    _load_benchmark_closes,
    _load_entry_decisions,
    _load_observed_sessions,
    _load_real_closes,
    _load_closed_trades,
    _iso_utc,
    _NOT_GIVEN,
    _open_entry_fees,
    sleeve_strategy_ids,
    _load_sleeve_legs,
    _load_capacity_skips,
    _build_entry_core,
    _build_deferral_report,
    _DEFERRAL_DROP_KEYS,
    _deferral_exploratory,
    _deferral_mark,
    _deferral_pending_reason,
    _is_deferral,
    _leg_entry_instant,
    _load_deferrals,
    _mean,
    _PRIOR_CLOSE_REL_TOL,
    _session_close_utc,
    _split,
    DEFERRAL_B_ZERO_STATUSES,
    DEFERRAL_DROPPED_STATUSES,
    deferral_entries,
    DEFERRAL_IDENTITY_KEYS,
    DEFERRAL_KNOWN_STATUSES,
    DEFERRAL_PROGRESS_KEYS,
    DEFERRAL_STATUS_OPENED,
    DEFERRAL_STATUS_PENDING,
    _mark_leg,
    VERDICT_NOT_COMPARABLE,
    SIZING_DIVERGENT_TOL,
    SIZING_PROGRESS_KEYS,
    SIZING_IDENTITY_KEYS,
    _SIZING_RETURN_TOL,
    _SIZING_DROP_KEYS,
    _is_sizing,
    sizing_entries,
    _sizing_weight_totals,
    _sizing_exploratory,
    _build_sizing_report,
    _load_sizing,
    _sizing_pending_reason,
    # D2 S5 PR 2: the S5 exit-rules read
    EXIT_RULES_PROGRESS_KEYS,
    EXIT_RULES_IDENTITY_KEYS,
    _MARK_REL_TOL,
    _EXIT_SESSIONS,
    _is_exit_rules,
    activation_multiple,
    _exit_profile_dicts,
    _exit_rules_exploratory,
    _build_exit_rules_report,
    _exit_rules_pending_reason,
    _null_top_exploratory,
    _cut_at_hard_stop,
    _hard_stop_disclosure,
    _coverage_through,
    _cut_sessions_at_hard_stop,
    _entry_hard_stop_disclosure,
    _sign,
    SLEEVE_BLOCK_NOTE,
    SLEEVE_CONTRADICT_SE,
    SLEEVE_NOT_RUN_SIZING_ONLY,
    SLEEVE_STATUS_PROGRESS,
    SLEEVE_STATUS_PENDING,
    SLEEVE_STATUS_FROZEN,
    SLEEVE_MAX_CAPACITY_SKIP_SHARE,
    SLEEVE_MAX_COVERAGE_GAP_SHARE,
    SLEEVE_MAX_LOST_EVIDENCE_SHARE,
    SLEEVE_MIN_LOST_LEGS,
    _sleeve_hold_spy,
    _pair_parts,
    _sleeve_pair,
    _sleeve_notional,
    _sleeve_raw_pnl,
    SLEEVE_MIN_DIVERGENT_WEEKS,
    SLEEVE_ENTRY_FEES_KEY,
    _publish_once,
    _int_count,
    _shadow_beta_prior,
    _sleeve_market_caps,
    _snapshot_market_cap,
    StoredCloses,
    _sleeve_open_cost,
    _fixed_read_days,
    sleeve_run_arms,
    _week_cluster_se,
    sleeve_legs_from_rows,
    _capacity_by_arm,
    _shadow_is_frozen,
    build_sleeve_read,
    sleeve_read_path,
    capacity_skips_path,
    _hide_sleeve_verdicts,
    freeze_or_load_sleeve_read,
    LOWER_BOUND_NOTE,
    _MATCH_TOLERANCE_S,
    _parse_observed,
    _pct,
    profile_difference,
    read_pending_reason,
    ROW_LOST_WARN_SHARE,
    _same_exit,
    session_days,
    shadow_agreement,
    sign_flip_lower_bound,
    _sign_patterns,
    TAIL_PCT,
    _today_et,
    _ts,
    VERDICT_ADOPT,
    VERDICT_KEEP,
    VERDICT_NOT_MEASURED,
    VERDICT_SHADOW_INVALID,
    VERDICT_UNDERPOWERED,
    _week_key,
    weeks_elapsed,
    _weight,
    _WEIGHT_KEY_DECIMALS,
    _ZERO_CLUSTER_TOL,
)
from execution.rule_studies import (  # noqa: E402,F401
    KIND_DEFERRAL, KIND_ENTRY, KIND_EXIT_RULES, KIND_SIZING, RULE_STUDIES, STUDY_QUEUE, RuleStudy, active_studies,
    get_study, is_supported_kind, resolve_queued, study_starts_at,
)


def build_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    real_closes: Optional[List[Mapping[str, Any]]],
    today: date,
    decisions: Optional[pd.DataFrame] = None,
    *,
    observed_sessions: Optional[Iterable[Any]] = None,
    observed_error: Optional[str] = None,
    benchmark: Optional[pd.Series] = None,
    leg_closes: Optional[Mapping[str, Any]] = None,
    compute_results: bool = True,
    deferrals: Optional[pd.DataFrame] = None,
    deferrals_error: Optional[str] = None,
    sizing: Optional[pd.DataFrame] = None,
    sizing_error: Optional[str] = None,
) -> Dict[str, Any]:
    """``execution.rule_study_read.build_report`` with this module's
    ``weeks_elapsed`` / ``sign_flip_lower_bound`` (looked up at call time, so a
    patch on this module takes effect)."""
    return _read.build_report(
        study, legs, real_closes, today, decisions,
        observed_sessions=observed_sessions, observed_error=observed_error, benchmark=benchmark,
        leg_closes=leg_closes, compute_results=compute_results,
        weeks_elapsed_fn=weeks_elapsed, lower_bound_fn=sign_flip_lower_bound,
        deferrals=deferrals, deferrals_error=deferrals_error,
        sizing=sizing, sizing_error=sizing_error,
    )


def _fmt_pct(v: Any) -> str:
    return "n/a" if v is None else f"{100.0 * float(v):+.2f}%"


def _fmt_p(v: Any) -> str:
    return "n/a" if v is None else f"{float(v):.4f}"


def _fmt_money(v: Any) -> str:
    return "n/a" if v is None else f"{float(v):+,.2f}"


def _fmt_sign(v: Any) -> str:
    return "n/a" if v is None else {1: "+", -1: "-", 0: "0"}.get(int(v), "n/a")


def _format_sleeves(rep: Dict[str, Any]) -> List[str]:
    """The "Paper sleeves" section (empty when the report carries no sleeve
    read). Before the shadow read is frozen it is labelled progress and shows
    no shadow sign and no contradicts value."""
    block = rep.get("sleeves")
    if not block:
        return []
    status = block.get("status")
    head = f"Paper sleeves [{status}] ({block['note']})"
    lines = [head + ":"]
    if status == SLEEVE_STATUS_FROZEN:
        lines.append(f"  frozen sleeve read: {block.get('frozen_read_path')}")
    elif status == SLEEVE_STATUS_PROGRESS and not block.get("shadow_frozen"):
        lines.append("  progress only (the shadow read is not frozen): no shadow sign, no contradiction")
    if block.get("frozen_read_error"):
        lines.append(f"  frozen sleeve read unreadable: {block['frozen_read_error']}")
    if block.get("pending") and block.get("shadow_frozen"):
        lines.append(f"  sleeve read pending: {block['pending']}")
    if block.get("arms") is None:
        lines.append(f"  sleeves unavailable: {block.get('pending')}")
        return lines
    win = block.get("read_window")
    lines.append(f"  {block.get('read_sessions')} read sessions ({win[0]} to {win[1]})" if win
                 else f"  {block.get('read_sessions')} read sessions")
    lines.extend(_hard_stop_lines(block, sessions=True))
    if not block.get("capacity_known"):
        lines.append(f"  capacity unknown: {block.get('capacity_unknown_reason')}")
    if block.get("shadow_frozen") and block.get("book_today_et"):
        lines.append(f"  book pinned to the frozen shadow read: closes before {block['book_today_et']}, "
                     f"calendar {block.get('calendar_window')}, betas from the {block.get('beta_prior')}")
    ctl = rep["control_arm"]
    for arm, x in sorted(block["arms"].items()):
        if not x.get("run"):
            lines.append(f"  arm {arm}: not run ({x.get('not_run')})")
            continue
        line = (f"  arm {arm}: {x['legs']} legs ({x['closed']} closed / {x['open']} marked), "
                f"market-adjusted book {_fmt_pct(x['book_total'])} over {x.get('legs_measured')} of "
                f"{x.get('legs_total')} legs")
        if x.get("capacity_bound"):
            line += " [capacity-bound: " + ", ".join(f"{k} x{v}" for k, v in x["capacity_skips"].items()) + "]"
        if x.get("entries_attempted") is not None:
            share = x.get("capacity_skip_share")
            line += (f" [capacity skips {'n/a' if share is None else f'{share:.0%}'} of "
                     f"{x['entries_attempted']} attempted; {x['coverage_gaps']} read sessions not covered]")
        if arm != ctl:
            se = "n/a" if x["sleeve_d_se"] is None else f"{100.0 * x['sleeve_d_se']:.2f}%"
            line += f"; vs {ctl} {_fmt_pct(x['sleeve_d'])} (SE {se}, {x['weeks']} weeks)"
            if x.get("legs_lost"):
                pct = (lambda v: "n/a" if v is None else f"{v:.1%}")  # noqa: E731
                line += (f" [lost evidence {x['legs_lost']} legs ({x.get('legs_lost_unaccounted')} not "
                         f"accounted for: {pct(x.get('unaccounted_share'))} of divergent legs / "
                         f"{pct(x.get('unaccounted_weight_share'))} of notional); all lost: "
                         f"{pct(x.get('lost_evidence_share'))} / {pct(x.get('lost_weight_share'))} ({arm} "
                         f"{pct(x.get('lost_evidence_share_arm'))}, {ctl} "
                         f"{pct(x.get('lost_evidence_share_control'))} of legs)]")
            if x.get("sleeve_d_with_dropped") is not None:
                line += (f" [with dropped legs {_fmt_pct(x['sleeve_d_with_dropped'])}"
                         f" ({x['addback_legs']} legs added, {x.get('addback_stale_marks')} at a stale mark, "
                         f"{x['addback_unadjusted']} not "
                         f"market-adjusted)]")
            if x.get("unpriced_open_legs"):
                line += (f" [{x['unpriced_open_legs']} open legs with no usable close, left out after their "
                         f"last close ({x.get('unpriced_open_stale_close')} with stale closes)]")
            if x.get("dropped_open_legs"):
                line += f" [{x['dropped_open_legs']} dropped legs without a realized P&L]"
            if block.get("shadow_frozen"):
                c = x["sleeve_contradicts"]
                line += (f"; shadow D sign {_fmt_sign(x['shadow_sign'])}, contradicts: "
                         + (f"YES ({_FIRED_LABEL.get(x.get('contradicts_fired'), x.get('contradicts_fired'))})"
                            if c else "no" if c is False else f"n/a ({x['contradicts_reason']})"))
        lines.append(line)
        if x.get("unmeasured_reason"):
            how = "left out of its own book" if arm == ctl else "left out of the book (dropped pairwise)"
            lines.append(f"    {how}: {x['unmeasured_reason']}")
        if x.get("dropped_symbols"):
            lines.append(f"    symbols dropped from the pair (a trade without an entry time): "
                         f"{', '.join(x['dropped_symbols'])}")
        if x.get("legs_voided"):
            lines.append(f"    {x['legs_voided']} voided sleeve entries left out of the read")
    return lines


_FIRED_LABEL = {"book": "book", "with_dropped": "with dropped legs", "both": "both"}


def _format_entry_report(rep: Dict[str, Any]) -> str:
    lines = _format_entry_body(rep)
    return "\n".join(lines + _format_sleeves(rep))


def _format_entry_body(rep: Dict[str, Any]) -> List[str]:
    ctl = rep["control_arm"]
    lines = [
        f"{rep['title']}  ({rep['study_id']}, doc {rep['doc_path']})",
        f"Start {rep['start_date']}, today {rep['today_et']} ET, {rep['weeks_elapsed']} of "
        f"{rep['hard_stop_weeks']} weeks. Control {ctl}; each arm changes one thing. Calendar-time "
        f"daily book: each open leg's daily return minus its shrunk beta x {rep.get('benchmark_symbol')}'s.",
    ]
    if rep.get("sessions") is None:
        lines.append(f"Observed ET sessions: UNAVAILABLE ({rep.get('sessions_unavailable')}); "
                     "no session counts, no read.")
    else:
        lines.append(
            f"Observed ET sessions: {rep['sessions']} / {rep['planned_days']} planned "
            f"({rep['unobserved_sessions']} sessions the study did not run unpaused, left out). "
            f"The read uses the first {rep.get('read_sessions')} of them. "
            f"Arm {ctl} entries in those sessions: {rep['entries']}. Each arm needs "
            f"{rep['min_divergent_weeks']} divergent weeks to be measured."
        )
        if rep.get("legs_outside_observed_sessions"):
            lines.append(f"  {rep['legs_outside_observed_sessions']} legs entered on sessions outside the "
                         "observed set are left out.")
    if rep.get("legs_entered_today_excluded"):
        lines.append(f"  {rep['legs_entered_today_excluded']} legs entered today are left for tomorrow's read.")
    for arm, c in sorted(rep["legs_per_arm"].items()):
        share = rep["row_lost_share"].get(arm)
        diff = "control" if arm == ctl else rep["differences"].get(arm, "")
        div = ""
        if arm != ctl and rep.get("divergent_weeks_per_arm") is not None:
            div = (f", divergent {rep['divergent_days_per_arm'].get(arm, 0)} days / "
                   f"{rep['divergent_weeks_per_arm'].get(arm, 0)} weeks")
        lines.append(
            f"  arm {arm} [{diff}]: {c['total']} legs ({c['open']} open, {c['closed']} closed, "
            f"{c['row_lost']} row_lost{'' if share is None else f', {share:.0%}'}){div}"
        )
    ag = rep.get("shadow_agreement") or {}
    if ag.get("rate") is None:
        lines.append(f"Shadow agreement: unavailable ({ag.get('reason')}).")
    else:
        lines.append(
            f"Shadow agreement: {ag['rate']:.1%} Jaccard of arm {ctl} vs live taken entries in observed "
            f"sessions ({ag['matches']} shared of {ag['comparable']}; threshold {ag['threshold']:.0%})."
        )
    if ag:
        lines.append(
            f"  live taken entries: {ag['live_taken']} (need {ag.get('min_entries')}), arm {ctl} entries: "
            f"{ag['shadow_entries']}, only live: {ag['only_live']}, only shadow: {ag['only_shadow']}"
        )
    if rep.get("data_unavailable"):
        lines.append(f"DATA UNAVAILABLE: {rep['data_unavailable']}. Nothing computed or frozen; rerun.")
    if not rep["read_point"]:
        lines.append("Read point not reached: progress only (no differences, no verdict).")
        return lines
    lines.append(f"READ POINT ({rep['read_point_reason']}).")
    lines.extend(_hard_stop_lines(rep, sessions=True))
    if rep.get("benchmark_unavailable"):
        lines.append(f"  BENCHMARK UNAVAILABLE: {rep['benchmark_unavailable']}.")
    if rep.get("read_pending"):
        lines.append(f"  READ PENDING, not frozen: {rep['read_pending']}. The next run tries again.")
    if rep.get("frozen_read_path"):
        lines.append(f"  Frozen read of {rep['today_et']} ET ({rep['frozen_read_path']}); later runs print this read.")
    if rep.get("frozen_read_error"):
        lines.append(f"  WARNING: {rep['frozen_read_error']}")
    book = rep.get("book")
    if book and rep.get("results"):
        win = book.get("calendar_window") or ["n/a", "n/a"]
        lines.append(f"  daily book: {book['calendar_sessions']} calendar sessions ({win[0]} .. {win[1]}); "
                     f"beta fell back to 1 for {sum(book['beta_fallback'].values())} legs; "
                     f"{sum(book['legs_unmeasured'].values())} legs unmeasured")
    for arm, r in sorted((rep["results"] or {}).items()):
        lines.append(
            f"  arm {arm} [{r['difference']}]: {r['legs']} legs over {r['days']} calendar sessions, "
            f"divergent {r['divergent_days']} days / {r['divergent_weeks']} weeks, "
            f"mean D {_fmt_pct(r['mean_d'])}/session (beta-adjusted)"
        )
        lines.append(
            f"    p {_fmt_p(r['p_value'])} ({r['p_method'] or 'n/a'}, {r['nonzero_week_clusters']} non-zero of "
            f"{r['clusters']} week clusters, smallest attainable p {_fmt_p(r['min_attainable_p'])}), "
            f"Holm-adjusted p {_fmt_p(r['p_holm'])} (threshold {_fmt_p(r['holm_threshold'])})"
            + (f"; {r['inference_note']}" if r["inference_note"] else "")
        )
        lines.append(
            f"    {r['lower_bound_level']:.1%} lower bound {_fmt_pct(r['lower_bound'])}: "
            f"{r['lower_bound_note']}"
        )
        dd = {True: "within limit", False: "EXCEEDS limit", None: "unmeasured"}[r["drawdown_ok"]]
        lines.append(
            f"    worst calendar week of D {_fmt_pct(r['worst_week_d'])} vs control's worst week "
            f"{_fmt_pct(r['worst_week_control_r'])} (limit {DRAWDOWN_MULTIPLE:g}x): {dd}; "
            f"legs unmeasured {r['legs_unmeasured']}, leg-days dropped from both books "
            f"{r['leg_days_dropped']}, beta fallback {r['beta_fallback']}, marked to market {r['marked_to_market']}"
        )
        share = r.get("lost_evidence_share")
        lines.append(f"    lost evidence: {'n/a' if share is None else f'{share:.0%}'} of {r['divergent_legs']} "
                     f"divergent legs (limit {rep.get('max_row_lost_share'):.0%})")
        if r["lost_evidence_blocks_adopt"]:
            lines.append("    lost evidence above the limit (arm or control): cannot ADOPT.")
        elif r["row_lost_warning"]:
            lines.append(f"    WARNING: row_lost above {ROW_LOST_WARN_SHARE:.0%} of legs.")
        lines.append(f"    verdict: {r['verdict']} ({r['verdict_reason']})")
    if rep["recommended_arm"]:
        lines.append(f"Recommended arm: {rep['recommended_arm']} (smallest Holm-adjusted p among the ADOPT "
                     "arms, then the smaller |mean D|).")
    if rep.get("recommendation_note"):
        lines.append(f"  {rep['recommendation_note']}.")
    return lines


def _format_deferral_report(rep: Dict[str, Any]) -> str:
    """A deferral study (S4). Before the read point: progress only (entries,
    legs per arm by status, weeks, the read point, pending B rows). While the
    read pends or is not frozen nothing measured is printed (the results are
    None then)."""
    lines = [
        f"{rep['title']}  ({rep['study_id']}, doc {rep['doc_path']})",
        f"Start {rep['start_date']}, today {rep['today_et']} ET, {rep['weeks_elapsed']} of "
        f"{rep['hard_stop_weeks']} weeks. Arm A = the real extended-session fill; arm B = the same entry "
        "deferred to the first usable regular cycle (only if its Action Signal is still BUY). Report-only.",
    ]
    if rep.get("deferrals_unavailable"):
        lines.append(f"Deferral rows: UNAVAILABLE ({rep['deferrals_unavailable']}); no entry counts, no read.")
    else:
        lines.append(f"Extended entries counted: {rep['entries']} / {rep['planned_entries']} planned; "
                     f"pending B deferrals: {rep['pending_b']}.")
    for arm, c in sorted((rep.get("legs_per_arm") or {}).items()):
        lines.append(f"  arm {arm}: {c['total']} legs ({c['open']} open, {c['closed']} closed, "
                     f"{c['row_lost']} row_lost)")
    if rep.get("data_unavailable"):
        lines.append(f"DATA UNAVAILABLE: {rep['data_unavailable']}. Nothing computed or frozen; rerun.")
    if not rep["read_point"]:
        lines.append("Read point not reached: progress only (no differences, no verdict).")
        return "\n".join(lines)
    lines.append(f"READ POINT ({rep['read_point_reason']}); cohort {rep.get('cohort_entries')} entries.")
    lines.extend(_hard_stop_lines(rep))
    ag = rep.get("shadow_agreement") or {}
    if ag.get("rate") is None:
        lines.append(f"  Shadow agreement: unavailable ({ag.get('reason')}).")
    else:
        lines.append(f"  Shadow agreement: {ag['rate']:.1%} ({ag['matches']}/{ag['comparable']}, "
                     f"threshold {ag['threshold']:.0%}).")
    if rep.get("read_pending"):
        lines.append(f"  READ PENDING, not frozen: {rep['read_pending']}. The next run tries again.")
    if rep.get("frozen_read_path"):
        lines.append(f"  Frozen read of {rep['today_et']} ET ({rep['frozen_read_path']}); later runs print this read.")
    if rep.get("frozen_read_error"):
        lines.append(f"  WARNING: {rep['frozen_read_error']}")
    for arm, r in sorted((rep.get("results") or {}).items()):
        dropped = ", ".join(f"{k} {v}" for k, v in sorted((r.get("dropped") or {}).items()) if v) or "none"
        lines.append(
            f"  arm {arm} vs {rep['control_arm']}: {r['pairs']} usable pairs (need {r['min_usable_pairs']}), "
            f"mean d {_fmt_pct(r['mean_d'])} (needs >= {_fmt_pct(r['min_effect'])}), one-sided p "
            f"{_fmt_p(r['p_value'])}, mirrored p {_fmt_p(r['p_value_lower'])} ({r['clusters']} week clusters"
            + (f"; {r['inference_note']}" if r.get("inference_note") else "") + ")")
        lines.append(f"    p5 B {_fmt_pct(r['p5_arm'])} vs A {_fmt_pct(r['p5_control'])}; dropped: {dropped}; "
                     f"marked to market {r['marked_to_market']} (mark session {rep.get('mark_session')})")
        x = r.get("exploratory") or {}
        sess = x.get("d_by_session") or {}
        spread = x.get("d_by_spread") or {}
        lag = x.get("b_open_lag_hours") or {}
        cov = x.get("coverage") or {}
        share = x.get("cancelled_share")
        lines.append(
            "    exploratory (never changes the verdict): "
            + "; ".join(f"{k} {v['pairs']} pairs mean d {_fmt_pct(v['mean_d'])}" for k, v in sorted(sess.items()))
            + f"; spread median {spread.get('median_bps')} bps: below {_fmt_pct((spread.get('below_median') or {}).get('mean_d'))}"
            f", at/above {_fmt_pct((spread.get('at_or_above_median') or {}).get('mean_d'))}, unknown "
            f"{spread.get('unknown_spread')}")
        lines.append(
            f"    cancelled {x.get('cancelled')} ({'n/a' if share is None else f'{share:.0%}'}), exited first "
            f"{x.get('exited_first')}, B open lag median "
            f"{'n/a' if lag.get('median') is None else format(lag['median'], '.1f')} h over {lag.get('n')}, pairs opened "
            f"under different multiples {x.get('pairs_opened_under_different_multiples')}; coverage: "
            f"{cov.get('study_entries')} study entries vs {cov.get('extended_taken_decisions')} extended taken "
            "decisions" + (f" ({cov['reason']})" if cov.get("reason") else ""))
        dis = r.get("disclosures") or {}
        lines.append(f"    disclosed: {dis.get('cancelled_with_pre_macro_buy')} cancels with Action_Signal_Pre_Macro "
                     f"BUY; {dis.get('b_opened_at_prior_close')} B legs opened at the prior stored close "
                     f"({dis.get('b_prior_close_unchecked')} unchecked)")
        sub = f" [{r['verdict_sub_reason']}]" if r.get("verdict_sub_reason") else ""
        lines.append(f"    verdict: {r['verdict']}{sub} ({r['verdict_reason']})")
    if rep.get("recommended_arm"):
        lines.append(f"Recommended arm: {rep['recommended_arm']} (report-only: the operator applies it by hand).")
    return "\n".join(lines)


def _fmt_usd(x: Optional[float]) -> str:
    return "n/a" if x is None else f"${x:,.2f}"


def _format_sizing_report(rep: Dict[str, Any]) -> str:
    """A sizing study (S6). Before the read point: progress only (entries,
    legs per arm by status, the divergent count, weeks, the read point).
    While the read pends or is not frozen nothing measured is printed (the
    results are None then)."""
    lines = [
        f"{rep['title']}  ({rep['study_id']}, doc {rep['doc_path']})",
        f"Start {rep['start_date']}, today {rep['today_et']} ET, {rep['weeks_elapsed']} of "
        f"{rep['hard_stop_weeks']} weeks. Arm A = the live weight logged for each main_pipeline entry (Kelly "
        "where positive, else the probe); arm B = the probe as live applies it. Both legs: the real fill and qty.",
    ]
    if rep.get("sizing_unavailable"):
        lines.append(f"Sizing rows: UNAVAILABLE ({rep['sizing_unavailable']}); no entry counts, no read.")
    else:
        div = rep.get("divergent_pairs_in_cohort") or {}
        lines.append(f"Entries counted: {rep['entries']} / {rep['planned_entries']} planned; divergent "
                     f"(weights differ) in the cohort: {', '.join(f'{k} {v}' for k, v in sorted(div.items()))} "
                     f"(need {rep['min_divergent']}).")
    for arm, c in sorted((rep.get("legs_per_arm") or {}).items()):
        lines.append(f"  arm {arm}: {c['total']} legs ({c['open']} open, {c['closed']} closed, "
                     f"{c['row_lost']} row_lost)")
    if rep.get("data_unavailable"):
        lines.append(f"DATA UNAVAILABLE: {rep['data_unavailable']}. Nothing computed or frozen; rerun.")
    if not rep["read_point"]:
        lines.append("Read point not reached: progress only (no differences, no verdict).")
        return "\n".join(lines)
    lines.append(f"READ POINT ({rep['read_point_reason']}); cohort {rep.get('cohort_entries')} entries.")
    lines.extend(_hard_stop_lines(rep))
    ag = rep.get("shadow_agreement") or {}
    if ag.get("rate") is None:
        lines.append(f"  Shadow agreement: unavailable ({ag.get('reason')}).")
    else:
        lines.append(f"  Shadow agreement: {ag['rate']:.1%} ({ag['matches']}/{ag['comparable']}, "
                     f"threshold {ag['threshold']:.0%}).")
    if rep.get("read_pending"):
        lines.append(f"  READ PENDING, not frozen: {rep['read_pending']}. The next run tries again.")
    if rep.get("frozen_read_path"):
        lines.append(f"  Frozen read of {rep['today_et']} ET ({rep['frozen_read_path']}); later runs print this read.")
    if rep.get("frozen_read_error"):
        lines.append(f"  WARNING: {rep['frozen_read_error']}")
    for arm, r in sorted((rep.get("results") or {}).items()):
        w = r.get("weights") or {}
        ratio = w.get("ratio")
        lines.append(
            f"  arm {arm} vs {rep['control_arm']}: cohort {r['cohort_entries']} entries, {r['divergent']} divergent "
            f"(need {r['min_divergent']}); sum w_B {w.get('sum_w_b', 0.0):.4f} vs sum w_A {w.get('sum_w_a', 0.0):.4f} "
            f"(ratio {'n/a' if ratio is None else f'{ratio:.3f}'}, limit {w.get('max_weight_ratio')}; "
            f"{w.get('unreadable')} unreadable)")
        if r.get("pairs") is not None:
            dropped = ", ".join(f"{k} {v}" for k, v in sorted((r.get("dropped") or {}).items()) if v) or "none"
            lines.append(
                f"    {r['pairs']} usable pairs, mean d {_fmt_usd(r['mean_d'])} per ${r['reference_equity']:,.0f}, "
                f"{r['lower_bound_level']:.0%} lower bound {_fmt_usd(r['lower_bound'])} (mirrored, Kelly side "
                f"{_fmt_usd(r['lower_bound_kelly'])}), p {_fmt_p(r['p_value'])} ({r['clusters']} week clusters"
                + (f"; {r['inference_note']}" if r.get("inference_note") else "") + ")")
            lines.append(
                f"    p5 dollars B {_fmt_usd(r['p5_arm'])} vs A {_fmt_usd(r['p5_control'])}; dropped: {dropped}; "
                f"marked to market {r['marked_to_market']} (mark session {rep.get('mark_session')}); B return "
                f"mismatches {r['b_return_mismatch']} (A's kept), B unmarked {r.get('b_unmarked')}")
        x = r.get("exploratory") or {}
        cov = x.get("coverage") or {}
        share = x.get("divergent_share")
        lines.append(
            "    exploratory (never changes the verdict): mean weight A "
            f"{'n/a' if x.get('mean_weight_a') is None else format(x['mean_weight_a'], '.4f')}, B "
            f"{'n/a' if x.get('mean_weight_b') is None else format(x['mean_weight_b'], '.4f')}, divergent share "
            f"{'n/a' if share is None else f'{share:.0%}'}; sizing_source {x.get('sizing_source')}; "
            f"sizing path {x.get('sizing_path_entries')}; B withheld {x.get('w_b_reason')}")
        lines.append(
            f"    entries per probe setting {x.get('entries_per_probe_setting')}; pairs opened under different "
            f"multiples {x.get('pairs_opened_under_different_multiples')}; snapshot weight mismatches "
            f"{x.get('snapshot_weight_mismatches')} ({x.get('snapshot_weight_unknown')} unknown); coverage: "
            f"{cov.get('study_entries')} study entries vs {cov.get('taken_decisions')} taken decisions"
            + (f" ({cov['reason']})" if cov.get("reason") else ""))
        sub = f" [{r['verdict_sub_reason']}]" if r.get("verdict_sub_reason") else ""
        lines.append(f"    verdict: {r['verdict']}{sub} ({r['verdict_reason']})")
    if rep.get("recommended_arm"):
        lines.append(f"Recommended arm: {rep['recommended_arm']} ({rep.get('adoption_note')}).")
    return "\n".join(lines)


def _exit_rule_text(profile: Any) -> str:
    """An exit-rules arm's rule in words, from its profile (never a number
    other than the registered session count)."""
    if not isinstance(profile, Mapping):
        return "rule unavailable"
    parts = ["signal exit, fixed ATR stop"]
    if profile.get("trailing"):
        parts.append("trailing stop")
    if profile.get("time_stop_sessions"):
        parts.append(f"{profile['time_stop_sessions']}-session time stop")
    return " + ".join(parts)


def _format_exit_rules_report(rep: Dict[str, Any]) -> str:
    """An exit-rules study (S5). Before the read point: progress only
    (entries, legs per arm by status, divergent pairs, the agreement, weeks,
    the guard disclosure, k_act). While the read pends or is not frozen
    nothing measured is printed (the results are None then)."""
    k = rep.get("activation_multiple")
    profiles = rep.get("exit_profiles") or {}
    ctl = rep["control_arm"]
    lines = [
        f"{rep['title']}  ({rep['study_id']}, doc {rep['doc_path']})",
        f"Start {rep['start_date']}, today {rep['today_et']} ET, {rep['weeks_elapsed']} of "
        f"{rep['hard_stop_weeks']} weeks. Every arm stops at k_act {'n/a' if k is None else f'{k:g}'} x ATR "
        "(the live multiple in force at activation). Report-only.",
    ]
    for arm in sorted(rep.get("arms") or {}):
        role = "control" if arm == ctl else "treatment"
        lines.append(f"  arm {arm} ({role}): {_exit_rule_text(profiles.get(arm))}")
    lines.append(f"Entries with legs: {rep['entries']} / {rep['planned_entries']} planned.")
    for arm, c in sorted((rep.get("legs_per_arm") or {}).items()):
        share = (rep.get("row_lost_share") or {}).get(arm)
        lines.append(f"  arm {arm}: {c['total']} legs ({c['open']} open, {c['closed']} closed, "
                     f"{c['row_lost']} row_lost{'' if share is None else f', {share:.0%}'})")
    for arm, n in sorted((rep.get("divergent_pairs_in_cohort") or {}).items()):
        lines.append(f"  divergent pairs {arm} vs {ctl}: {n} / {rep['min_divergent']} needed")
    gb = rep.get("guard_blocked_per_arm")
    if gb and any(c.get("legs") for c in gb.values()):
        parts = [f"{arm} {c['legs']} legs ({c['cohort']} in cohort"
                 + (f", {c['cohort_pairs']} pairs vs {ctl}" if "cohort_pairs" in c else "") + ")"
                 for arm, c in sorted(gb.items())]
        lines.append("  stop blocked by the >50% bad-price guard (held, not a stop; kept in d): " + "; ".join(parts))
    ag = rep.get("shadow_agreement") or {}
    if ag.get("rate") is None:
        lines.append(f"Shadow agreement: unavailable ({ag.get('reason')}).")
    else:
        lines.append(f"Shadow agreement: {ag['rate']:.1%} ({ag['matches']}/{ag['comparable']}, "
                     f"threshold {ag['threshold']:.0%}).")
    if rep.get("data_unavailable"):
        lines.append(f"DATA UNAVAILABLE: {rep['data_unavailable']}. Nothing computed or frozen; rerun.")
    if not rep["read_point"]:
        lines.append("Read point not reached: progress only (no differences, no verdict).")
        return "\n".join(lines)
    lines.append(f"READ POINT ({rep['read_point_reason']}); cohort {rep.get('cohort_entries')} entries.")
    lines.extend(_hard_stop_lines(rep))
    if rep.get("read_pending"):
        lines.append(f"  READ PENDING, not frozen: {rep['read_pending']}. The next run tries again.")
    if rep.get("frozen_read_path"):
        lines.append(f"  Frozen read of {rep['today_et']} ET ({rep['frozen_read_path']}); later runs print this read.")
    if rep.get("frozen_read_error"):
        lines.append(f"  WARNING: {rep['frozen_read_error']}")
    for arm, r in sorted((rep.get("results") or {}).items()):
        lines.append(
            f"  arm {arm} vs {ctl} ({_exit_rule_text(r.get('exit_profile'))}, x{r['multiple']:g}): pairs {r['pairs']}, "
            f"divergent {r['divergent']}, mean d {_fmt_pct(r['mean_d'])}, {r['lower_bound_level']:.1%} lower bound "
            f"{_fmt_pct(r['lower_bound'])} ({r['clusters']} week clusters"
            + (f"; {r['inference_note']}" if r.get("inference_note") else "") + ")")
        lines.append(f"    p5 arm {_fmt_pct(r['p5_arm'])} vs control {_fmt_pct(r['p5_control'])}; dropped "
                     f"{r['dropped']}; marked to market {r['marked_to_market']}")
        x = r.get("exploratory") or {}
        rate = x.get("divergence_rate")
        hold_x, hold_a = x.get("mean_holding_days_arm"), x.get("mean_holding_days_control")
        lines.append(
            "    exploratory (never changes the verdict): divergence rate "
            f"{'n/a' if rate is None else f'{rate:.0%}'}, mean holding days {'n/a' if hold_x is None else f'{hold_x:.1f}'} "
            f"vs {'n/a' if hold_a is None else f'{hold_a:.1f}'}")
        if r.get("row_lost_warning"):
            lines.append(f"    WARNING: row_lost above {ROW_LOST_WARN_SHARE:.0%} of legs.")
        lines.append(f"    verdict: {r['verdict']} ({r['verdict_reason']})")
    x = rep.get("exploratory") or {}
    for arm, a in sorted((x.get("per_arm") or {}).items()):
        lines.append(f"  exploratory arm {arm}: closes by session {a.get('closes_by_exit_session')}, close reasons "
                     f"{a.get('close_reasons')}, time stops {a.get('time_stops')} (waits "
                     f"{a.get('time_stop_wait_cycles')} cycles), mark guard skips {a.get('mark_guard_skips')}")
    for arm, m in sorted((x.get("non_divergent_pairs_marks_differ") or {}).items()):
        lines.append(f"  marks check {arm} vs {ctl}: {m.get('differ')} of {m.get('compared')} non-divergent pairs "
                     f"differ ({m.get('unknown')} unknown; should be 0)")
    if rep.get("recommended_arm"):
        lines.append(f"Recommended arm: {rep['recommended_arm']} ({rep.get('adoption_note')}).")
    return "\n".join(lines)


def _hard_stop_lines(rep: Dict[str, Any], *, sessions: bool = False) -> List[str]:
    """The hard-stop cohort disclosure (S4/S6, batch review 11; S2/S3, operator
    2026-11-29); none before it. ``sessions``: an entry study (S3) or its
    sleeve read, whose count is of observed sessions."""
    if not rep.get("hard_stop_at"):
        return []
    unit = "observed sessions" if sessions else "entries made"
    line = (f"  Hard stop at {rep['hard_stop_at']}: {rep.get('post_stop_entries_excluded')} {unit} "
            "after it excluded (never measured, never waited on)")
    if rep.get("resolved_after_hard_stop") is not None:
        line += (f"; {rep['resolved_after_hard_stop']} cohort deferrals resolved after it "
                 "(dropped as pending at the hard stop)")
    return [line + "."]


def format_report(rep: Dict[str, Any]) -> str:
    if rep.get("kind") == KIND_EXIT_RULES:
        return _format_exit_rules_report(rep)
    if rep.get("kind") == KIND_SIZING:
        return _format_sizing_report(rep)
    if rep.get("kind") == KIND_DEFERRAL:
        return _format_deferral_report(rep)
    if rep.get("kind") == KIND_ENTRY:
        return _format_entry_report(rep)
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
    gb = rep.get("guard_blocked_per_arm")  # absent in a read frozen before 2026-11-25
    if gb and any(c.get("legs") for c in gb.values()):
        parts = [f"{arm} {c['legs']} legs ({c['cohort']} in cohort"
                 + (f", {c['cohort_pairs']} pairs vs {rep['control_arm']}" if "cohort_pairs" in c else "") + ")"
                 for arm, c in sorted(gb.items())]
        lines.append("  stop blocked by the >50% bad-price guard (held, not a stop; kept in d): "
                     + "; ".join(parts))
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
    lines.append(f"READ POINT ({rep['read_point_reason']})."
                 + (f" Cohort {rep['cohort_entries']} entries." if rep.get("cohort_entries") is not None else ""))
    lines.extend(_hard_stop_lines(rep))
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
    ap.add_argument("--study", choices=sorted([s.study_id for s in RULE_STUDIES]
                                              + [q.study_id for q in STUDY_QUEUE]), default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from data.rule_shadow_store import RuleShadowStore

    if args.study and get_study(args.study) is None:
        # A queued study that is not active: no legs, nothing to report.
        q = next(x for x in STUDY_QUEUE if x.study_id == args.study)
        r = resolve_queued(q)
        msg = {"study_id": q.study_id, "queued": True, "position": q.position, "state": r["state"],
               "reason": r["reason"]}
        print(json.dumps([msg], indent=2) if args.json else
              f"{q.study_id}: queued (position {q.position}): {r['state']}"
              + (f" ({r['reason']})" if r["reason"] else "")
              + ". See python scripts/rule_study_queue.py --status.")
        return 0
    studies = [get_study(args.study)] if args.study else list(active_studies())
    skipped = [s for s in studies if s is not None and not is_supported_kind(s)]
    for s in skipped:
        # A kind with no report code would be read as an exit study: never guessed.
        print(f"{s.study_id}: skipped, kind {s.kind!r} has no report code", file=sys.stderr)
    studies = [s for s in studies if s is None or is_supported_kind(s)]
    legs_error: Optional[str] = None
    store = None
    try:
        store = RuleShadowStore(readonly=True)
        # Only the active studies' legs, and an entry study's only from its
        # start instant (the ledger holds every study's history).
        parts = []
        for st in studies:
            if st is None:
                continue
            kw: Dict[str, Any] = {"study_ids": [st.study_id]}
            if st.kind == KIND_ENTRY:
                kw["since"] = study_starts_at(st)
            parts.append(store.read_frame(strict=True, **kw))
        legs = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    except Exception as exc:  # noqa: BLE001 -- reported; never frozen as an empty read
        legs, legs_error = pd.DataFrame(), f"shadow legs unreadable: {type(exc).__name__}: {exc}"
    today = _today_et()
    entry_studies = [s for s in studies if s is not None and s.kind == KIND_ENTRY]
    deferral_studies = [s for s in studies if s is not None and s.kind in (KIND_DEFERRAL, KIND_SIZING)]
    # main_pipeline's closes (the S2 agreement) and the sleeves' closes are read
    # SEPARATELY: an unreadable paper-sleeves ledger pends only the studies that
    # need sleeve closes, never S1/S2/sizing (main-only), and it is never
    # reported as "real main_pipeline closes unreadable".
    sleeve_ids = sorted({sid for s in entry_studies for sid in sleeve_strategy_ids(s)})
    closed_rows: Optional[List[Dict[str, Any]]] = None
    closed_error: Optional[str] = None
    main_rows: Optional[List[Dict[str, Any]]] = None
    try:
        main_rows = _load_closed_trades(["main_pipeline"])
    except Exception as exc:  # noqa: BLE001 -- agreement unavailable; sleeves pend
        closed_error = f"paper closed trades unreadable: {type(exc).__name__}: {exc}"
    if main_rows is not None:
        if not sleeve_ids:
            closed_rows = main_rows
        else:
            try:
                closed_rows = main_rows + _load_closed_trades(sleeve_ids)
            except Exception as exc:  # noqa: BLE001 -- sleeves pend, main_pipeline stays readable
                closed_error = f"paper-sleeves closed trades unreadable: {type(exc).__name__}: {exc}"
    real = _load_real_closes(main_rows)
    base_unavailable = legs_error or (None if real is not None else "real main_pipeline closes unreadable")
    decisions: Optional[pd.DataFrame] = None
    decisions_error: Optional[str] = None
    if entry_studies or deferral_studies:
        decisions, decisions_error = _load_entry_decisions(
            min(s.start_date for s in entry_studies + deferral_studies))
    capacity, capacity_error = (_load_capacity_skips() if entry_studies else (None, None))
    reports = []
    for s in studies:
        if s is None:
            continue
        unavailable = base_unavailable
        extra: Dict[str, Any] = {}
        sleeve_in: Dict[str, Any] = {}
        if s.kind == KIND_ENTRY:
            observed, observed_error, observed_raised = _load_observed_sessions(store, s)
            benchmark = _load_benchmark_closes(s.benchmark_symbol, s.start_date, today)
            sleeve_legs, sleeves_error = _load_sleeve_legs(s, closed_rows, closed_error)
            syms = set(legs.loc[legs["study_id"] == s.study_id, "symbol"].dropna().astype(str).str.upper().unique()
                       if not legs.empty and "symbol" in legs.columns else [])
            syms |= {str(leg.get("symbol")).upper() for v in (sleeve_legs or {}).values() for leg in v}
            leg_closes = _load_leg_closes(sorted(syms), s.start_date, today)
            extra = dict(observed_sessions=observed, observed_error=observed_error, benchmark=benchmark,
                         leg_closes=leg_closes)
            sleeve_in = dict(sleeve_legs=sleeve_legs, sleeves_error=sleeves_error, capacity=capacity,
                             capacity_error=capacity_error, shadow_legs=None if legs_error else legs_from_start(legs, s),
                             shadow_legs_error=legs_error, **extra)
            if unavailable is None:
                unavailable = decisions_error or (observed_error if observed_raised else None)
        elif s.kind == KIND_DEFERRAL:
            deferrals, deferrals_error = _load_deferrals(store, s)
            extra = dict(deferrals=deferrals, deferrals_error=deferrals_error)
            # Stored closes are read only at the read point (the marks).
            probe = build_report(s, legs, real, today, decisions, compute_results=False, **extra)
            if probe.get("read_point"):
                syms = set(legs.loc[legs["study_id"] == s.study_id, "symbol"].dropna().astype(str).str.upper()
                           .unique() if not legs.empty and "symbol" in legs.columns else [])
                extra["leg_closes"] = _load_leg_closes(sorted(syms), s.start_date, today)
            if unavailable is None:
                unavailable = deferrals_error or decisions_error
        elif s.kind == KIND_SIZING:
            sizing, sizing_error = _load_sizing(store, s)
            extra = dict(sizing=sizing, sizing_error=sizing_error)
            # Stored closes are read only at the read point (the marks).
            probe = build_report(s, legs, real, today, decisions, compute_results=False, **extra)
            if probe.get("read_point"):
                syms = set(legs.loc[legs["study_id"] == s.study_id, "symbol"].dropna().astype(str).str.upper()
                           .unique() if not legs.empty and "symbol" in legs.columns else [])
                extra["leg_closes"] = _load_leg_closes(sorted(syms), s.start_date, today)
            if unavailable is None:
                # The decision log feeds the coverage line only, but a transient
                # failure must not freeze an "unavailable" line into the one read.
                unavailable = sizing_error or decisions_error
        rep = freeze_or_load_read(s, build_report(s, legs, real, today, decisions, **extra),
                                  data_unavailable=unavailable)
        if s.kind == KIND_ENTRY:
            # Built after the shadow read, from its printed (frozen or not) state;
            # it never blocks or delays the shadow freeze.
            try:
                block = freeze_or_load_sleeve_read(s, build_sleeve_read(s, rep, today, **sleeve_in))
            except Exception as exc:  # noqa: BLE001 -- the shadow report still prints
                block = {"kind": "sleeve_read", "note": SLEEVE_BLOCK_NOTE, "status": SLEEVE_STATUS_PENDING,
                         "pending": f"sleeve read failed: {type(exc).__name__}: {exc}",
                         "shadow_frozen": False, "arms": None}
            rep = dict(rep, sleeves=block)
        reports.append(rep)
    if args.json:
        print(json.dumps(reports, default=str, indent=2))
    else:
        print("\n\n".join(format_report(r) for r in reports) if reports else "No rule studies registered.")
    # Non-zero when a report could not load its data (never a silent empty read).
    return 2 if any(r.get("data_unavailable") for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
