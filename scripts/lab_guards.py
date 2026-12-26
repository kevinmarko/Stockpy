"""The paper lab's multiple-testing guard, read from the frozen backtest reads.

``docs/experiments/lab_README.md`` (signed off 2026-11-25) makes two guards
required for adoption on top of every group's own rule:

* **(A) Holm** across the groups' backtest one-sided p-values, with m fixed
  at 8 (L1 to L8). A group without a frozen read counts as p = 1. Holm is
  re-run every time a read is frozen; ``scripts/lab_backtest.py`` attaches
  this module's result to each read it prints, and so to the frozen file.
* **(B) Beat the lottery**: the group's treatment arm's annualized mean e_t
  (net return minus ``lab/control/equal_weight``'s) must be strictly higher
  than the 90th percentile of L9's 20 random strategies over the same window.
  L4 trades ETFs, so its guard B is the same bar over 20 seeded random in/out
  rules on its own slots against its own control (``l4_random_rules_guard``;
  operator decision of 2026-11-30).

The math is in ``validation/lab_stats.py`` (``holm_step_down``,
``beats_lottery``). This module only collects the inputs. It reads the
frozen JSON files under ``OUTPUT_DIR/lab_studies``, opens no database, makes
no network call and writes nothing.

Neither guard is an adoption: a group still needs its own decision rule and
its 12-month paper edge read. Both fail closed: a missing, unreadable or
mismatched input never passes.

Usage::

    python -m scripts.lab_guards [--output-dir DIR] [--json] [--family wave1|wave2|wave3|wave4|wave5]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from validation import lab_stats  # noqa: E402

logger = logging.getLogger("lab_guards")

#: The fixed Holm family: the groups that can adopt (L1 to L8), by study file
#: name. L9 is a benchmark and never counted. Must match
#: ``scripts/lab_backtest.py::LOTTERY_GROUP_FILES`` (a test pins it).
GUARD_GROUP_FILES: Tuple[str, ...] = (
    "l1_momentum", "l2_ml_ranker", "l3_quality", "l4_etf_trend",
    "l5_short_term_reversal", "l6_low_volatility", "l7_earnings_drift", "l8_value",
)
LOTTERY_FILE = "l9_random_lottery"
EQUAL_WEIGHT_LABEL = "equal_weight"

# --- Wave 2 (lab_README.md, 2026-12-08 amendments, registered in code 2026-12-17) ---------
#: Wave 2's own Holm family (m = 3), fixed before any wave-2 read. A family's size
#: is never reduced to let a group pass, and L1 to L8 stay m = 8.
WAVE2_GROUP_FILES: Tuple[str, ...] = ("l11_net_issuance", "l12_residual_momentum", "l13_announcement_return")
#: Wave 3's own Holm family (m = 3), registered 2026-12-21 before any wave-3 read
#: (lab_README.md, note "wave 3 registered"). Same rules as wave 2.
WAVE3_GROUP_FILES: Tuple[str, ...] = ("l14_residual_reversal", "l15_earnings_cycle", "l16_dividend_month")
#: L17 alone, registered 2026-12-23 before its code (lab_README.md, note "L17 registered"): the
#: third loser study on the same bars, so its one test uses alpha 0.05 / 3 (:data:`FAMILY_ALPHA`).
#: No later group joins this family.
WAVE4_GROUP_FILES: Tuple[str, ...] = ("l17_low_turnover_reversal",)
#: Wave 5's own Holm family (m = 3), registered 2026-12-26 before its code (lab_README.md, note "wave 5
#: registered"). Same rules as wave 3, the STOP included.
WAVE5_GROUP_FILES: Tuple[str, ...] = ("l18_cash_profitability", "l19_volume_trend", "l20_profitable_low_issuance")
#: The families, by label. ``guard_report`` picks one from the read it is given.
FAMILIES: Dict[str, Tuple[str, ...]] = {"wave1": GUARD_GROUP_FILES, "wave2": WAVE2_GROUP_FILES,
                                        "wave3": WAVE3_GROUP_FILES, "wave4": WAVE4_GROUP_FILES,
                                        "wave5": WAVE5_GROUP_FILES}
#: A family's own Holm alpha where it is not ``lab_stats.HOLM_ALPHA`` (0.05).
FAMILY_ALPHA: Dict[str, float] = {"wave4": lab_stats.HOLM_ALPHA / 3}
#: The families whose reads carry their own 200-draw lottery (always under
#: ``guard_inputs.wave2_lottery``: waves 3 to 5 use wave 2's registered table, so they keep
#: the key), take the pre-freeze check (``lab_backtest.wave2_freeze_problems``), never
#: use L9's window, and get provisional/final Holm labels and a family-final line. The
#: one place that says so: the scheduler and the runner read it through
#: :func:`carries_own_lottery`.
OWN_LOTTERY_FAMILIES: Tuple[str, ...] = ("wave2", "wave3", "wave4", "wave5")
#: The families whose registrations say a STOP in the coverage means the read never runs
#: (:func:`coverage_stop`). Wave 2's L11 keeps its own ``stop_rule`` block, not read here.
STOP_FAMILIES: Tuple[str, ...] = ("wave3", "wave5")
#: The operator's ``--release-short`` record, written by ``scripts/lab_scheduler.py``.
RELEASES_FILE = "lab_scheduler_releases.json"
#: A read's ``primary_read.metric`` when its primary metric is alpha against the control.
ALPHA_METRIC = "alpha_vs_control"
#: The corrected false-adoption bounds reported beside every read (note of 2026-12-08, later):
#: Holm keeps each family's chance of any false adoption at or below alpha; the union bound
#: covers all three families. A read frozen before wave 3 existed keeps its own 10% line (two
#: families): it is stored in the read and never rewritten.
BOUNDS_LINE = ("false-adoption bound: within a family <= 5% (Holm, alpha 0.05); across the three families "
               "(L1 to L8, L11 to L13 and L14 to L16) <= 15% (union bound)")
#: L17's own line (lab_README.md, 2026-12-23): the earlier families' reads keep the one above.
FAMILY_BOUNDS: Dict[str, str] = {
    "wave4": "false-adoption bound: L17's own <= 1.67% (one test, alpha 0.05 / 3); across the four families "
             "(L1 to L8, L11 to L13, L14 to L16 and L17) <= 16.7% (union bound)",
    "wave5": "false-adoption bound: within the family <= 5% (Holm, alpha 0.05); across the five families "
             "(L1 to L8, L11 to L13, L14 to L16, L17 and L18 to L20) <= 21.7% (union bound). Neither covers the "
             "screen of 206 published signals these three came from"}


def family_of(name: Optional[str]) -> Optional[str]:
    """``"wave1"`` to ``"wave5"`` for a study file name in a Holm family, else ``None``."""
    for fam, names in FAMILIES.items():
        if name in names:
            return fam
    return None


def carries_own_lottery(name: Optional[str]) -> bool:
    """Whether a study file's family is in :data:`OWN_LOTTERY_FAMILIES`."""
    return family_of(name) in OWN_LOTTERY_FAMILIES


def family_label(family: str, sep: str = " ") -> str:
    """``"wave2"`` -> ``"wave 2"`` (or ``"wave-2"`` with ``sep="-"``), for messages."""
    return f"{family[:4]}{sep}{family[4:]}"
# --- end wave 2


def frozen_path(output_dir: Path, name: str) -> Path:
    return Path(output_dir) / "lab_studies" / f"{name}_backtest.json"


def lottery_window_path(output_dir: Path, name: str) -> Path:
    """L9's window for one group frozen after L9's own read
    (``scripts/lab_scheduler.py`` writes it once; l9_random_lottery.md item 14)."""
    return Path(output_dir) / "lab_studies" / "l9_windows" / f"{name}.json"


def read_lottery_window(output_dir: Path, name: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(window, None)``, ``(None, None)`` when no file exists, or ``(None, reason)``."""
    path = lottery_window_path(output_dir, name)
    if not path.exists():
        return None, None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        w = rec.get("window") if isinstance(rec, dict) else None
        if not isinstance(w, dict) or rec.get("group") != name:
            raise ValueError("not a window record for this group")
        return w, None
    except Exception as exc:  # noqa: BLE001 -- an unreadable file is reported, never skipped silently
        return None, f"unreadable: {exc}"


def read_frozen(output_dir: Path, name: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(report, None)``, ``(None, None)`` when nothing is frozen, or
    ``(None, reason)`` when the file exists but cannot be read."""
    path = frozen_path(output_dir, name)
    if not path.exists():
        return None, None
    try:
        rep = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rep, dict):
            raise ValueError("not a JSON object")
        return rep, None
    except Exception as exc:  # noqa: BLE001 -- an unreadable file is reported, never skipped silently
        return None, f"unreadable: {exc}"


def coverage_path(output_dir: Path, name: str) -> Path:
    return Path(output_dir) / "lab_studies" / f"{name}_coverage.json"


def short_released(output_dir: Path, name: str) -> bool:
    """Whether the operator released ``name``'s short coverage (``--release-short``). An
    unreadable releases file is no release."""
    try:
        data = json.loads((Path(output_dir) / "lab_studies" / RELEASES_FILE).read_text(encoding="utf-8"))
        return isinstance(data, dict) and str(name).split("_", 1)[0] in data
    except FileNotFoundError:
        return False
    except Exception as exc:  # noqa: BLE001 -- fail closed: not released
        logger.warning("releases file unreadable (%s): nothing is released", exc)
        return False


def coverage_short(record: Dict[str, Any]) -> int:
    """How many rebalances a coverage record says were short of the universe size."""
    blocks = (record, (record.get("report") or {}).get("universe") or {})
    return max(int(b.get("short_rebalances") or 0) for b in blocks)


def coverage_stop(output_dir: Path, name: Optional[str]) -> Optional[Dict[str, Any]]:
    """The STOP verdict of ``name``'s **frozen** coverage (``{"reasons", "frozen_at"}``), or
    ``None``. Only waves 3 and 5 (:data:`STOP_FAMILIES`): the coverage is write-once, so a STOP in it
    is permanent and the read never runs. Only a real ``True`` counts: an unreadable file or a
    missing verdict is not a STOP (the group stays unresolved). A STOP counted on a short
    universe is not final either, until the operator accepts that coverage with
    ``--release-short``: the shortfall itself may have caused it."""
    if family_of(name) not in STOP_FAMILIES:
        return None
    try:
        rec = json.loads(coverage_path(output_dir, str(name)).read_text(encoding="utf-8"))
        stop = rec["report"]["stop"]
        if stop["triggered"] is not True:
            return None
        if coverage_short(rec) > 0 and not short_released(output_dir, str(name)):
            return None
        reasons = stop.get("reasons")
        return {"reasons": [str(r) for r in reasons] if isinstance(reasons, list) and reasons
                else ["no reason recorded"], "frozen_at": rec.get("frozen_at")}
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 -- unreadable is unresolved, never a STOP
        logger.warning("%s's frozen coverage has no readable STOP verdict: %s", name, exc)
        return None


def read_p_value(report: Dict[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    """The read's one-sided backtest p: ``primary_read.d_t.p_better``, or
    ``primary_read.alpha.p_better`` when the read's primary metric is alpha
    against its control (``primary_read.metric == "alpha_vs_control"``,
    amendment (a) of 2026-12-08)."""
    pr = report.get("primary_read") or {}
    d = (pr.get("alpha") if pr.get("metric") == ALPHA_METRIC else pr.get("d_t")) or {}
    p = d.get("p_better")
    if p is None:
        return None, d.get("reason") or "the read has no one-sided p"
    try:
        return float(p), None
    except (TypeError, ValueError):
        return None, f"p is not a number: {p!r}"


def guard_input(report: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``guard_inputs.e_t_vs_equal_weight`` when the read carries it
    (``scripts/lab_backtest.py::equal_weight_guard_input``)."""
    gi = (report.get("guard_inputs") or {}).get("e_t_vs_equal_weight")
    return gi if isinstance(gi, dict) else None


def e_t_window(report: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """``(start, end)`` of the days the group's e_t is measured on: its guard
    input's window when it has one, else its primary read's."""
    gi = guard_input(report)
    if gi is not None:
        return gi.get("window_start"), (gi.get("d_t") or {}).get("end")
    return report.get("comparison_start"), ((report.get("primary_read") or {}).get("d_t") or {}).get("end")


def group_e_t(report: Dict[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    """The treatment's annualized mean e_t against ``lab/control/equal_weight``.

    A read that carries a guard input (every read the scheduler freezes, and
    L1/L3 whenever they are read) is measured on it: the window L9's lottery
    uses. Otherwise only a read whose primary control *is* the equal-weight arm
    (L5, L6) carries e_t, as its d_t; for any other, guard B is unavailable
    (fails closed)."""
    gi = guard_input(report)
    if gi is not None:
        if gi.get("reason"):
            return None, str(gi["reason"])
        start = gi.get("window_start")
        cs = report.get("comparison_start")
        if not start or not cs or str(start) < str(cs):
            return None, f"its e_t window starts {start}, before its comparison ({cs}): not usable"
        v = (gi.get("d_t") or {}).get("mean_annualized")
        if v is None:
            return None, (gi.get("d_t") or {}).get("reason") or "its e_t has no annualized mean"
        return float(v), None
    ctl = (report.get("labels") or {}).get("control")
    if ctl != EQUAL_WEIGHT_LABEL:
        return None, (f"its read compares against {ctl!r}, not lab/control/equal_weight, and "
                      "carries no e_t against it")
    d = ((report.get("primary_read") or {}).get("d_t") or {})
    v = d.get("mean_annualized")
    if v is None:
        return None, d.get("reason") or "its d_t has no annualized mean"
    return float(v), None


def lottery_bar(lottery: Optional[Dict[str, Any]], lottery_error: Optional[str], name: str,
                report: Dict[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    """L9's 90th-percentile e_t over this group's own window.

    L9 computes that window only for groups already frozen when L9's read was
    frozen. The window must start where this group's comparison starts
    (L9 starts it later if its own strategies were not yet trading); any
    mismatch is unavailable, never an approximate bar."""
    if lottery_error:
        return None, f"L9's frozen read is {lottery_error}"
    if lottery is None:
        return None, "L9's read is not frozen yet"
    w = (lottery.get("windows") or {}).get(name)
    if not isinstance(w, dict):
        return None, ("L9's frozen read has no window for this group (L9 was frozen before this "
                      "group's read)")
    start, end = e_t_window(report)
    if not start or w.get("start") != start:
        return None, (f"L9's window starts {w.get('start')}, this group's e_t starts {start}: "
                      "not the same window")
    if w.get("end") is not None and end is not None and w.get("end") != end:
        return None, f"L9's window ends {w.get('end')}, this group's read ends {end}: not the same window"
    bar = w.get("p90_e_t_mean_annualized")
    if bar is None:
        return None, "L9's 90th percentile for this window is unavailable"
    return float(bar), None


# --- L4 (operator decision 1 of 2026-11-30, docs/experiments/l4_etf_trend.md,
# second 2026-11-30 note): L4 trades ETFs, not the stock universe, so its guard B
# is 20 seeded random in/out rules on its own slots, each measured against its
# risk-matched control. The same bar as L9's: strictly above their 90th
# percentile (beating at least 18 of the 20). L9's equal-weight window is never
# used for L4 (fails closed without the read's own block).
L4_FILE = "l4_etf_trend"


def l4_random_rules_guard(report: Dict[str, Any]) -> Dict[str, Any]:
    """Guard B for L4 from its read's ``guard_inputs.random_etf_rules``."""
    rr = (report.get("guard_inputs") or {}).get("random_etf_rules")
    if not isinstance(rr, dict):
        b = lab_stats.beats_lottery(None, None)
        b["reason"] = "unavailable: L4's read carries no random-rule guard input"
        return b
    b = lab_stats.beats_lottery(rr.get("e_t_mean_annualized"), rr.get("lottery_p90"))
    if rr.get("passes") is not True and b["passes"]:
        b = {**b, "passes": False}  # the read's own verdict failed closed (an unmeasurable rule)
    if not b["measurable"] or rr.get("reason"):
        b["reason"] = rr.get("reason") or b.get("reason")
    b.update({"basis": rr.get("basis"), "n_beaten": rr.get("n_beaten"), "n_rules": rr.get("n_rules")})
    return b
# --- end L4


def wave2_lottery_guard(report: Dict[str, Any]) -> Dict[str, Any]:
    """Guard B for a wave-2 or wave-3 group from its read's ``guard_inputs.wave2_lottery``
    (``validation/lab_lottery.py::wave2_lottery_guard``: the group's alpha against
    equal weight against the 90th percentile of 200 seeded random strategies' alpha).
    A read with no such block has no draw yet: the guard is **unavailable**, never
    a failure."""
    block = (report.get("guard_inputs") or {}).get("wave2_lottery")
    if not isinstance(block, dict):
        b = lab_stats.beats_lottery(None, None)
        b.update({"metric": "alpha_vs_equal_weight", "status": "unavailable",
                  "reason": "unavailable: the read carries no 200-draw lottery input (no draw yet)"})
        return b
    b = lab_stats.beats_lottery(block.get("e_t_mean_annualized"), block.get("lottery_p90"))
    measured = bool(b["measurable"]) and block.get("status") == "measured" and block.get("measurable") is True
    if not measured:
        b.update({"passes": False, "measurable": False, "status": "unavailable",
                  "reason": block.get("reason") or b.get("reason") or "unavailable: the 200-draw guard is not measured"})
    else:
        b["status"] = "measured"
    b.update({"metric": "alpha_vs_equal_weight", "percentile_rank": block.get("percentile_rank"),
              "n_measured": block.get("n_measured"), "n_strategies": block.get("n_strategies")})
    return b
# --- end wave 2


def guard_report(output_dir: Path,
                 current: Optional[Tuple[str, Dict[str, Any]]] = None,
                 family: Optional[str] = None) -> Dict[str, Any]:
    """Both guards for every group, from the frozen reads under ``output_dir``.

    ``current`` = ``(study file name, report)`` adds a read that is not frozen
    yet (``scripts/lab_backtest.py`` passes the read it is printing), so Holm
    is shown as it would stand if that read were frozen. A frozen file for the
    same group is ignored in that case: the current read replaces it.
    ``family`` (a key of :data:`FAMILIES`) picks the family when there is no
    ``current`` read; the default stays wave 1.

    ``holm_final`` is True only when every group of the family has a read (this
    read counted as frozen). Until then each group's Holm verdict is
    **provisional** (``holm_label`` "provisional (k of m frozen)"): a missing group
    counts as p = 1, so a printed fail can turn into a pass once the others
    freeze, while a pass stands (a group ranked ahead of it later must itself pass).
    A wave-3 group whose frozen coverage triggered its STOP rule never gets a read: it
    counts as p = 1 for good (m stays 3) and as resolved for ``holm_final``; its row says so
    (``stopped``, ``stop_reasons``) and the report lists it (``stopped``).
    """
    if current is not None and family_of(current[0]) is None:
        raise ValueError(f"{current[0]} is not in a Holm family (L1 to L8, L11 to L13, L14 to L16, L17, or L18 to L20)")
    if family is not None and family not in FAMILIES:
        raise ValueError(f"family must be one of {', '.join(FAMILIES)}")
    if current is not None and family is not None and family != family_of(current[0]):
        raise ValueError(f"{current[0]} is not in {family}")
    family = family_of(current[0]) if current is not None else (family or "wave1")
    names_in_family = FAMILIES[family]
    reports: Dict[str, Optional[Dict[str, Any]]] = {}
    notes: Dict[str, Optional[str]] = {}
    for name in names_in_family:
        if current is not None and name == current[0]:
            reports[name], notes[name] = current[1], None
        else:
            reports[name], notes[name] = read_frozen(output_dir, name)
    own_lottery = family in OWN_LOTTERY_FAMILIES
    if not own_lottery:
        lottery, lottery_error = read_frozen(output_dir, LOTTERY_FILE)
    else:  # waves 2 to 5 carry the 200-draw table's result in each read; L9's is not used
        lottery, lottery_error = None, None

    stops = {name: st for name in names_in_family if reports[name] is None and notes[name] is None
             and (st := coverage_stop(output_dir, name)) is not None}

    pvalues: Dict[str, Optional[float]] = {}
    sources: Dict[str, Dict[str, Any]] = {}
    for name in names_in_family:
        rep, err = reports[name], notes[name]
        if rep is None:
            pvalues[name] = None
            sources[name] = {"read": "not frozen" if err is None else err}
            if name in stops:
                sources[name] = {"read": "stopped by its coverage STOP rule; it never runs", "stopped": True,
                                 "stop_reasons": stops[name]["reasons"]}
            continue
        p, why = read_p_value(rep)
        pvalues[name] = p
        is_current = current is not None and name == current[0]
        sources[name] = {"read": "this read (not frozen yet)" if is_current else "frozen",
                         "p_reason": why}
    holm = lab_stats.holm_step_down(pvalues, names_in_family,
                                    alpha=FAMILY_ALPHA.get(family, lab_stats.HOLM_ALPHA))
    n_read = int(sum(1 for name in names_in_family if reports[name] is not None))
    holm_final = n_read + len(stops) == len(names_in_family)
    holm_label = "final" if holm_final else (f"provisional ({n_read} of {len(names_in_family)} frozen"
                                             + (f", {len(stops)} stopped)" if stops else ")"))

    groups: Dict[str, Dict[str, Any]] = {}
    for name in names_in_family:
        rep = reports[name]
        h = holm["groups"][name]
        if rep is None:
            b = lab_stats.beats_lottery(None, None)
            b["reason"] = "unavailable: " + ("stopped, no read" if name in stops else "no read")
        elif own_lottery:
            b = wave2_lottery_guard(rep)
        elif name == L4_FILE:
            b = l4_random_rules_guard(rep)
        else:
            e, e_why = group_e_t(rep)
            # The group's own write-once window file first: it was computed on
            # the group's own bars and end date (scripts/lab_scheduler.py). L9's
            # frozen read is used only when there is none (batch review #9: L9's
            # read can end before a group frozen on a later night).
            w, w_err = read_lottery_window(output_dir, name)
            if w_err:
                bar, bar_why = None, f"L9's window file for this group is {w_err}"
            elif w is not None:
                bar, bar_why = lottery_bar({"windows": {name: w}}, None, name, rep)
            else:
                bar, bar_why = lottery_bar(lottery, lottery_error, name, rep)
            b = lab_stats.beats_lottery(e, bar)
            if not b["measurable"]:
                b["reason"] = "unavailable: " + "; ".join(r for r in (e_why, bar_why) if r)
        groups[name] = {
            **sources[name],
            "holm": h,
            "lottery": b,
            # Additive (2026-12-17): every guard says whether it was measured or unavailable,
            # and an unavailable one is never read as a failure (lab_README.md, 2026-12-08 (c)).
            "holm_status": "measured" if h["read"] else "unavailable",
            "lottery_status": "measured" if b.get("measurable") else "unavailable",
            "both_pass": bool(h["passes"] and b["passes"]),
            # Freeze safety (2026-12-21): whether this Holm verdict can still change.
            "wave": family,
            "holm_final": holm_final,
            "holm_label": holm_label,
        }
    return {
        **({"stopped": sorted(stops)} if stops else {}),
        "wave": family,
        "bounds": FAMILY_BOUNDS.get(family, BOUNDS_LINE),
        "family": list(names_in_family),
        "m": holm["m"],
        "alpha": holm["alpha"],
        "thresholds": holm["thresholds"],
        "holm_order": holm["order"],
        "n_read": n_read,
        "holm_final": holm_final,
        "holm_label": holm_label,
        "lottery_read": (("frozen" if lottery is not None else (lottery_error or "not frozen"))
                         if not own_lottery else "200 seeded random strategies, carried in each read"),
        "groups": groups,
        "note": ("Exploratory input to each group's decision, not an adoption: a group also needs its "
                 "own rule and its 12-month paper edge read (lab_README.md, 2026-11-25)."),
    }


def _pct(v: Optional[float]) -> str:
    return "unavailable" if v is None else f"{v * 100:.2f}%"


def guard_lines(guards: Dict[str, Any], only: Optional[str] = None) -> List[str]:
    """Plain-text lines. ``only`` limits the per-group lines to one group."""
    lines = [f"Multiple-testing guard (Holm m = {guards['m']}, alpha = {guards['alpha']:.4g}; "
             f"lottery: {guards['lottery_read']})"]
    names = [only] if only else list(guards["groups"])
    for name in names:
        g = guards["groups"][name]
        h, b = g["holm"], g["lottery"]
        p = f"p = {h['p']:.4f}" if h["read"] else ("p = 1 (stopped by its coverage STOP rule)" if g.get("stopped")
                                                   else "p = 1 (no read)")
        metric = "alpha" if b.get("metric") == "alpha_vs_equal_weight" else "e_t"
        rank = b.get("percentile_rank")
        rank_txt = f", rank {rank * 100:.0f}th percentile of {b.get('n_measured')} draws" if rank is not None else ""
        # Wave 2's and 3's verdicts say whether they can still change (freeze safety, 2026-12-21).
        prov = (f", {g.get('holm_label')}" if guards.get("wave") in OWN_LOTTERY_FAMILIES and g.get("holm_label")
                else "")
        holm_txt = (f"Holm rank {h['rank']}, {p} vs {h['threshold']:.5f}: "
                    f"{'PASS' if h['passes'] else 'fail'} [measured{prov}]" if h["read"]
                    else f"Holm rank {h['rank']}, {p} [unavailable{prov}]")
        lines.append(
            f"  {name}: {holm_txt}; "
            f"lottery: " + (
                f"{metric} {_pct(b['e_t_mean_annualized'])} vs 90th pct {_pct(b['lottery_p90'])}"
                f"{rank_txt}: {'PASS' if b['passes'] else 'fail'} [measured]" if b["measurable"]
                else f"{b['reason']} [unavailable]")
            + f"; both: {'PASS' if g['both_pass'] else 'no'}")
    lines.append(f"  {guards.get('bounds', BOUNDS_LINE)}")
    lines.append(f"  {guards['note']}")
    return lines


def default_output_dir() -> Path:
    try:
        from settings import settings

        if getattr(settings, "OUTPUT_DIR", None):
            return Path(settings.OUTPUT_DIR)
    except Exception:  # noqa: BLE001 -- settings problems fall back to ./output
        pass
    return Path("output")


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="lab_guards",
        description="Print the paper lab's two multiple-testing guards from the frozen backtest reads "
                    "(reads files only; writes nothing).",
    )
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--family", choices=sorted(FAMILIES), default="wave1",
                   help="the Holm family to report: wave1 (L1 to L8, the default), wave2 (L11 to L13), "
                        "wave3 (L14 to L16), wave4 (L17) or wave5 (L18 to L20)")
    args = p.parse_args(argv)
    guards = guard_report(args.output_dir or default_output_dir(), family=args.family)
    if args.json:
        print(json.dumps(guards, indent=2, sort_keys=True))
    else:
        print("\n".join(guard_lines(guards)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    from scripts._bootstrap import bootstrap

    bootstrap()
    raise SystemExit(main())
