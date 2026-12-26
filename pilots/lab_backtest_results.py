"""pilots/lab_backtest_results.py -- each lab study's FINISHED backtest, and the forecast studies.
==============================================================================================

Two read-only sources for the scoreboard (``pilots/lab_scoreboard.py``):

* :func:`load_backtests` -- ``{group: block}`` from the write-once frozen reads
  (``OUTPUT_DIR/lab_studies/<group>_backtest.json``) and the guard log beside them. Nothing is
  recomputed: every number is copied from the file. A read exists only once its study was read by its
  registered rule, so showing it is not peeking; the PAPER comparison of a running sleeve is never
  read here.
* :func:`load_forecast_studies` -- F1 and F2, and whether each has its saved read. Never a result.

**Why the guard log.** A frozen read carries the two luck checks (Holm and the random-strategy
lottery) as they stood the moment it froze, often before the other studies of its family were read.
``lab_guards_log.jsonl`` gets a new line whenever one of them freezes, so its last line for a group is the
current answer. A line whose p-value is not the frozen read's own is not used.

**Outcome** (each study file's decision rule, backtest half): ``passed`` when every check is true;
``not_passed`` when one is false (the study files call this "inconclusive"); ``pending`` when none is
false but a luck check is not measured or not final yet; ``not_measurable`` when the read itself, which is
never run again, has no p-value or no gate result. A Holm "no" is final only when its whole family has been
read: a later small p-value from another study can still raise this one's threshold. A Holm "yes"
cannot be lost that way, and a p at or above the family's alpha can never pass.

Stdlib only at import; every project import is lazy. Nothing here writes, and a file that cannot be read
is reported as unavailable, never as a pass (CONSTRAINT #4 / #6).
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = ["load_backtests", "load_forecast_studies", "unavailable", "P_MAX"]

STUDIES_DIR = "lab_studies"                # scripts/lab_scheduler.py
GUARDS_LOG_FILE = "lab_guards_log.jsonl"   # scripts/lab_scheduler.py::LOG_FILE
ALPHA_METRIC = "alpha_vs_control"          # scripts/lab_guards.py::ALPHA_METRIC
#: Every study file's own one-sided bar for beating its control (docs/experiments/lab_README.md,
#: the edge read, item 1).
P_MAX = 0.05
#: A study registered with a stricter bar. Same number as scripts/lab_guards.py::FAMILY_ALPHA (pinned by a test).
P_BARS: Mapping[str, float] = {"l17_low_turnover_reversal": P_MAX / 3}
#: Studies closed by a dated note in their own study file, with no saved file to read it from.
CLOSED: Mapping[str, str] = {
    "l10_insider": "closed on 2026-12-02 before any backtest: too few companies had net insider buying "
                   "(a median of 23 a quarter, 25 required)",
}
RELEASES_FILE = "lab_scheduler_releases.json"   # scripts/lab_guards.py
#: L9 is the luck benchmark: it has no arms to compare and can never pass or fail.
BENCHMARK_GROUPS = ("l9_random_lottery",)


def _fin(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _map(v: Any) -> Mapping[str, Any]:
    return v if isinstance(v, Mapping) else {}


def _blank(state: str, reason: Optional[str]) -> Dict[str, Any]:
    return {"state": state, "reason": reason, "outcome": None, "treatment": None, "control": None,
            "metric": None, "p_bar": None, "diff_annualized": None, "ci90_low": None, "ci90_high": None,
            "p_better": None, "p_worse": None, "start": None, "end": None, "years": None,
            "sharpe_treatment": None, "sharpe_control": None,
            "checks": [], "guards_as_of": None, "guards_label": None, "caveat": None,
            "gap_flattered": False}


def unavailable(reason: str) -> Dict[str, Any]:
    """The block of a study whose saved result could not be loaded at all."""
    return _blank("unavailable", reason)


def _check(cid: str, label: str, passes: Optional[bool], detail: Optional[str]) -> Dict[str, Any]:
    return {"id": cid, "label": label, "passes": passes, "detail": detail}


# ---------------------------------------------------------------------------
# guard log
# ---------------------------------------------------------------------------
def _latest_guards(studies: Path) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    """``({group: {"at", "group", "report"}}, reason)``: each group's last logged guard result. A
    torn line is skipped."""
    out: Dict[str, Dict[str, Any]] = {}
    try:
        text = (studies / GUARDS_LOG_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return out, "no guard log yet"
    except Exception as exc:  # noqa: BLE001
        return out, f"guard log unreadable: {type(exc).__name__}"
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        for key, report in _map(row).items():
            if not str(key).endswith("guards"):
                continue
            for name, g in _map(_map(report).get("groups")).items():
                if _map(_map(g).get("holm")).get("read") is True:
                    out[str(name)] = {"at": row.get("at"), "group": g, "report": report}
    return out, None


def _pick_guards(group: str, frozen: Mapping[str, Any], p: Optional[float],
                 latest: Mapping[str, Dict[str, Any]]) -> Tuple[Mapping[str, Any], Mapping[str, Any], Optional[str]]:
    """``(group result, family report, as_of)``: the log's last line when it is about this very
    read (same p), else the read's own copy from the moment it froze."""
    hit = latest.get(group)
    if hit is not None:
        logged = _fin(_map(hit["group"].get("holm")).get("p"))
        if p is not None and logged is not None and abs(logged - p) < 1e-9:
            return hit["group"], _map(hit["report"]), hit["at"]
        logger.warning("lab backtests: %s's last guard line is for another p-value; using the read's own", group)
    own = _map(frozen.get("guards"))
    return _map(_map(own.get("groups")).get(group)), own, None


def _family_final(report: Mapping[str, Any]) -> bool:
    if isinstance(report.get("holm_final"), bool):
        return report["holm_final"]
    groups = [_map(_map(g).get("holm")) for g in _map(report.get("groups")).values()]
    return bool(groups) and all(h.get("read") is True for h in groups)


def _holm_check(g: Mapping[str, Any], report: Mapping[str, Any]) -> Dict[str, Any]:
    label = "Survives testing many ideas (Holm)"
    holm = _map(g.get("holm"))
    ok, p, bar = holm.get("passes"), _fin(holm.get("p")), _fin(holm.get("threshold"))
    if holm.get("read") is not True or not isinstance(ok, bool) or p is None or bar is None:
        return _check("holm", label, None, "not measured")
    m = report.get("m")
    detail = f"p {p:.4f} against {bar:.4f}" + (f", {m} {'study' if m == 1 else 'studies'} in the family" if isinstance(m, int) else "")
    alpha = _fin(report.get("alpha"))
    # The easiest threshold Holm ever gives is alpha itself, so a p at or above it is a final "no".
    if not ok and not _family_final(report) and not (alpha is not None and p >= alpha):
        return _check("holm", label, None, f"{detail}; not final until the whole family is read")
    return _check("holm", label, ok, detail)


def _lottery_check(g: Mapping[str, Any]) -> Dict[str, Any]:
    label = "Beats 90% of random strategies"
    lot = _map(g.get("lottery"))
    ok = lot.get("passes")
    if lot.get("measurable") is not True or not isinstance(ok, bool):
        return _check("lottery", label, None, str(lot.get("reason") or "not measured"))
    mine, bar = _fin(lot.get("e_t_mean_annualized")), _fin(lot.get("lottery_p90"))
    detail = (f"{mine:+.1%} a year over its benchmark, against a bar of {bar:+.1%}" if mine is not None and bar is not None else None)
    return _check("lottery", label, ok, detail)


# ---------------------------------------------------------------------------
# one frozen read
# ---------------------------------------------------------------------------
def _gate_check(read: Mapping[str, Any], cid: str, arm: Optional[str], role: str) -> Dict[str, Any]:
    from execution import lab_eligibility as le

    label = f"{role} passes the quality gate"
    if not arm:
        return _check(cid, label, None, "the read names no such arm")
    gate = le.arm_gate(read, arm)
    raw = _map(read.get("gate")).get(arm)
    if not isinstance(raw, Mapping):
        return _check(cid, label, None, str(gate.get("reason")))
    if "error" in raw:   # the gate run crashed: not measured (a sleeve still fails closed on it)
        return _check(cid, label, None, f"{arm}; the gate run failed")
    parts = [f"{name} {v:{fmt}}" for name, v, fmt in (
        ("Sharpe", _fin(gate.get("sharpe")), ".2f"), ("DSR", _fin(gate.get("dsr")), ".3f"),
        # The gate also stores the harness's own, smaller ``max_drawdown``; the comparison with SPY is
        # made on this one (scripts/lab_backtest.py, the relative drawdown leg).
        ("worst drop", _fin(raw.get("drawdown_window")), ".1%"),
        ("SPY's on the same days", _fin(raw.get("benchmark_drawdown")), ".1%")) if v is not None]
    if not gate["passes"]:
        parts.append(str(gate.get("reason")))
    return _check(cid, label, bool(gate["passes"]), "; ".join([arm] + parts))


def _outcome(checks: List[Dict[str, Any]]) -> str:
    by_id = {c["id"]: c["passes"] for c in checks}
    if by_id.get("beats_control") is None:
        return "not_measurable"
    if any(c["passes"] is False for c in checks):
        return "not_passed"
    if any(by_id.get(k) is None for k in ("gate_treatment", "gate_control")):
        return "not_measurable"
    return "passed" if checks and all(c["passes"] is True for c in checks) else "pending"


def _block(group: str, read: Mapping[str, Any], latest: Mapping[str, Dict[str, Any]]) -> Dict[str, Any]:
    from execution import lab_eligibility as le

    pr = _map(read.get("primary_read"))
    alpha = pr.get("metric") == ALPHA_METRIC
    stat = _map(pr.get("alpha") if alpha else pr.get("d_t"))
    labels = _map(read.get("labels"))
    treatment, control = labels.get("treatment"), labels.get("control")
    p = _fin(stat.get("p_better"))
    etf_note = _map(read.get("etf_data")).get("survivorship")
    bar = P_BARS.get(group, P_MAX)
    out = _blank("frozen", stat.get("reason"))
    out.update({
        "treatment": treatment, "control": control, "metric": "alpha" if alpha else "return_difference",
        "p_bar": bar,
        "diff_annualized": _fin(stat.get("alpha_annualized" if alpha else "mean_annualized")),
        "ci90_low": _fin(stat.get("ci90_low_annualized")), "ci90_high": _fin(stat.get("ci90_high_annualized")),
        "p_better": p, "p_worse": _fin(stat.get("p_worse")),
        "start": stat.get("start"), "end": stat.get("end"), "years": _fin(pr.get("years")),
        "sharpe_treatment": _fin(pr.get("sharpe_treatment")), "sharpe_control": _fin(pr.get("sharpe_control")),
        # L4 picks from ten named funds, and its own note says hindsight in that pick favours the idea itself.
        "caveat": etf_note or _map(read.get("data")).get("survivorship"), "gap_flattered": bool(etf_note),
    })
    checks = [
        _gate_check(read, "gate_treatment", treatment, "The idea"),
        _gate_check(read, "gate_control", control, "Its control"),
        _check("beats_control", f"Beats its control (one-sided p below {round(bar, 4):g})",
               None if p is None else p < bar,
               f"p {p:.4f}" if p is not None else str(stat.get("reason") or "no p-value in the read")),
    ]
    own_gate = le.EXTRA_GATES.get(group)
    if own_gate is not None:
        res = own_gate(read)
        checks.append(_check("extra_gate", f"Passes its own {res.get('name') or 'extra gate'}",
                             bool(res.get("passes")), res.get("reason")))
    g, report, as_of = _pick_guards(group, read, p, latest)
    checks += [_holm_check(g, report), _lottery_check(g)]
    out.update({"checks": checks, "outcome": _outcome(checks), "guards_as_of": as_of,
                "guards_label": "final" if report and _family_final(report) else
                (report.get("holm_label") or ("provisional" if report else None))})
    return out


def _short_and_unreleased(studies: Path, group: str, rec: Mapping[str, Any]) -> bool:
    """Whether the data check counted a short universe the operator has not accepted: its STOP is then
    not final (scripts/lab_guards.py::coverage_stop, whose verdict this must match)."""
    blocks = (rec, _map(_map(rec.get("report")).get("universe")))
    if max(int(_fin(b.get("short_rebalances")) or 0) for b in blocks) <= 0:
        return False
    try:
        released = json.loads((studies / RELEASES_FILE).read_text(encoding="utf-8"))
        return group.split("_", 1)[0] not in _map(released)
    except (OSError, ValueError):   # no file, or an unreadable one, releases nothing
        return True


def _not_frozen(studies: Path, group: str) -> Dict[str, Any]:
    """No read yet: say so, or say why there will never be one (closed, or a final STOP)."""
    if group in CLOSED:
        return _blank("closed", CLOSED[group])
    path = studies / f"{group}_coverage.json"
    try:
        rec = _map(json.loads(path.read_text(encoding="utf-8")))
        report = _map(rec.get("report"))
        # Wave 3 writes ``stop.triggered``; L10 and L11 ``stop`` / ``stop_rule`` with their own ``stop``.
        stop = _map(report.get("stop") or report.get("stop_rule"))
        if stop.get("triggered") is True or stop.get("stop") is True:
            why = stop.get("reasons")
            text = "; ".join(str(r) for r in why) if isinstance(why, list) and why else "no reason recorded"
            if _short_and_unreleased(studies, group, rec):
                return _blank("not_frozen", f"on hold: its data check says STOP on an incomplete list of companies, "
                                            f"so that is not final ({text})")
            return _blank("closed", f"its data check says STOP, so the backtest never runs: {text}")
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001 -- an unreadable data check is not a STOP
        logger.warning("lab backtests: %s unreadable (%s)", path.name, exc)
    return _blank("not_frozen", "the backtest has not been read yet")


def load_backtests(output_dir: Any, groups: List[str]) -> Dict[str, Dict[str, Any]]:
    """``{group: block}`` for every group asked for. One bad file degrades only its own group."""
    from execution import lab_eligibility as le

    studies = Path(output_dir) / STUDIES_DIR
    latest, why = _latest_guards(studies)
    if why and "unreadable" in why:
        logger.warning("lab backtests: %s; using each read's own guard copy", why)
    out: Dict[str, Dict[str, Any]] = {}
    for group in groups:
        try:
            if group in BENCHMARK_GROUPS:
                done = (studies / f"{group}_backtest.json").exists()
                out[group] = _blank("benchmark", "the luck benchmark the other studies are measured against: "
                                    "it cannot pass or fail" + ("" if done else "; not read yet"))
                continue
            read, err = le.read_frozen(Path(output_dir), group)
            if err:   # the message can carry a server path: log it, never send it
                logger.warning("lab backtests: %s's saved result is %s", group, err)
                out[group] = _blank("unavailable", "the saved result is unreadable")
            elif read is None:
                out[group] = _not_frozen(studies, group)
            else:
                out[group] = _block(group, read, latest)
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
            logger.warning("lab backtests: %s failed: %s", group, exc)
            out[group] = _blank("unavailable", f"the saved result could not be shown: {type(exc).__name__}")
    return out


# ---------------------------------------------------------------------------
# F1 and F2: forecast studies, read once by a replay
# ---------------------------------------------------------------------------
#: What each study file states (docs/experiments/<doc>.md); ``read_on`` is its registered read date.
FORECAST_STUDIES: Tuple[Dict[str, Any], ...] = (
    {"id": "F1", "title": "better volatility forecasts", "doc": "f1_volatility",
     "tests": "Do other volatility models forecast the next five days better than the one Stockpy uses today?",
     "control": "gjr (the live model)", "read_on": "2027-01-15"},
    {"id": "F2", "title": "better price-forecast bands", "doc": "f2_bands",
     "tests": "Do self-correcting bands hold the real price 90% of the time, as a 90% band should?",
     "control": "mc (today's bands)", "read_on": "2027-01-15"},
)


def load_forecast_studies(output_dir: Any) -> List[Dict[str, Any]]:
    """F1 and F2 with ``frozen``: whether the study's one saved replay read exists. The file is never opened."""
    studies = Path(output_dir) / STUDIES_DIR
    return [{**{k: v for k, v in s.items() if k != "doc"}, "doc_path": f"docs/experiments/{s['doc']}.md",
             "frozen": (studies / f"{s['doc']}_replay.json").exists()} for s in FORECAST_STUDIES]
