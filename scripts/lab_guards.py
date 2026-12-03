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

    python -m scripts.lab_guards [--output-dir DIR] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from validation import lab_stats  # noqa: E402

#: The fixed Holm family: the groups that can adopt (L1 to L8), by study file
#: name. L9 is a benchmark and never counted. Must match
#: ``scripts/lab_backtest.py::LOTTERY_GROUP_FILES`` (a test pins it).
GUARD_GROUP_FILES: Tuple[str, ...] = (
    "l1_momentum", "l2_ml_ranker", "l3_quality", "l4_etf_trend",
    "l5_short_term_reversal", "l6_low_volatility", "l7_earnings_drift", "l8_value",
)
LOTTERY_FILE = "l9_random_lottery"
EQUAL_WEIGHT_LABEL = "equal_weight"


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


def read_p_value(report: Dict[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    """The read's one-sided backtest p (``primary_read.d_t.p_better``)."""
    d = ((report.get("primary_read") or {}).get("d_t") or {})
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


def guard_report(output_dir: Path,
                 current: Optional[Tuple[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Both guards for every group, from the frozen reads under ``output_dir``.

    ``current`` = ``(study file name, report)`` adds a read that is not frozen
    yet (``scripts/lab_backtest.py`` passes the read it is printing), so Holm
    is shown as it would stand if that read were frozen. A frozen file for the
    same group is ignored in that case: the current read replaces it.
    """
    if current is not None and current[0] not in GUARD_GROUP_FILES:
        raise ValueError(f"{current[0]} is not in the Holm family (L1 to L8)")
    reports: Dict[str, Optional[Dict[str, Any]]] = {}
    notes: Dict[str, Optional[str]] = {}
    for name in GUARD_GROUP_FILES:
        if current is not None and name == current[0]:
            reports[name], notes[name] = current[1], None
        else:
            reports[name], notes[name] = read_frozen(output_dir, name)
    lottery, lottery_error = read_frozen(output_dir, LOTTERY_FILE)

    pvalues: Dict[str, Optional[float]] = {}
    sources: Dict[str, Dict[str, Any]] = {}
    for name in GUARD_GROUP_FILES:
        rep, err = reports[name], notes[name]
        if rep is None:
            pvalues[name] = None
            sources[name] = {"read": "not frozen" if err is None else err}
            continue
        p, why = read_p_value(rep)
        pvalues[name] = p
        is_current = current is not None and name == current[0]
        sources[name] = {"read": "this read (not frozen yet)" if is_current else "frozen",
                         "p_reason": why}
    holm = lab_stats.holm_step_down(pvalues, GUARD_GROUP_FILES)

    groups: Dict[str, Dict[str, Any]] = {}
    for name in GUARD_GROUP_FILES:
        rep = reports[name]
        h = holm["groups"][name]
        if rep is None:
            b = lab_stats.beats_lottery(None, None)
            b["reason"] = "unavailable: no read"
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
            "both_pass": bool(h["passes"] and b["passes"]),
        }
    return {
        "family": list(GUARD_GROUP_FILES),
        "m": holm["m"],
        "alpha": holm["alpha"],
        "thresholds": holm["thresholds"],
        "holm_order": holm["order"],
        "lottery_read": ("frozen" if lottery is not None else (lottery_error or "not frozen")),
        "groups": groups,
        "note": ("Exploratory input to each group's decision, not an adoption: a group also needs its "
                 "own rule and its 12-month paper edge read (lab_README.md, 2026-11-25)."),
    }


def _pct(v: Optional[float]) -> str:
    return "unavailable" if v is None else f"{v * 100:.2f}%"


def guard_lines(guards: Dict[str, Any], only: Optional[str] = None) -> List[str]:
    """Plain-text lines. ``only`` limits the per-group lines to one group."""
    lines = [f"Multiple-testing guard (Holm m = {guards['m']}, alpha = {guards['alpha']}; "
             f"L9 lottery read: {guards['lottery_read']})"]
    names = [only] if only else list(guards["groups"])
    for name in names:
        g = guards["groups"][name]
        h, b = g["holm"], g["lottery"]
        p = f"p = {h['p']:.4f}" if h["read"] else "p = 1 (no read)"
        lines.append(
            f"  {name}: Holm rank {h['rank']}, {p} vs {h['threshold']:.5f}: {'PASS' if h['passes'] else 'fail'}; "
            f"lottery: " + (
                f"e_t {_pct(b['e_t_mean_annualized'])} vs 90th pct {_pct(b['lottery_p90'])}: "
                f"{'PASS' if b['passes'] else 'fail'}" if b["measurable"] else b["reason"])
            + f"; both: {'PASS' if g['both_pass'] else 'no'}")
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
    args = p.parse_args(argv)
    guards = guard_report(args.output_dir or default_output_dir())
    if args.json:
        print(json.dumps(guards, indent=2, sort_keys=True))
    else:
        print("\n".join(guard_lines(guards)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    from scripts._bootstrap import bootstrap

    bootstrap()
    raise SystemExit(main())
