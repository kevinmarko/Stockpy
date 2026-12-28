"""pilots/lab_paper_read_results.py -- the SAVED paper reads, worded for the scoreboard, and when the next one is due.
=====================================================================================================================

Opens only the write-once read files under ``OUTPUT_DIR/lab_studies``, the clock-restart file and the eligibility records
handed in. It never opens a mark, a ledger, the fidelity progress file or the agent's records, so nothing it returns is a
comparison that has not been frozen (docs/experiments/lab_README.md, the no-peeking rule).

A saved read becomes ``{"kind", "title", "label", "tone", "headline", "details"}``; the webapp renders it and derives
nothing. ``tone`` is ``good`` | ``warn`` | ``neutral``. Due dates come from the readers' own rules
(``scripts/lab_paper_read.py``, ``scripts/paper_study_reads.py``).

Stdlib only at import; every project import is lazy. Writes nothing. A file that cannot be read is shown as unreadable,
never as a pass and never as "due" (CONSTRAINT #4 / #6).
"""
from __future__ import annotations

import logging
import math
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

__all__ = ["load_paper_reads"]

_TESTS = (("overlap", "same holdings"), ("tracking_error", "tracking error"), ("cost", "trading cost"), ("cash", "cash"))
_EDGE_VIEW = {"adopt": ("Adopt", "good", "A proposal only: nothing changes by itself."),
              "drop": ("Drop", "warn", "Nothing changes by itself: the sleeves keep trading until you stop them."),
              "inconclusive": ("Inconclusive", "neutral", "It runs 12 more months.")}


class _Bad(Exception):
    """A saved file that cannot be read, or does not hold what a read holds."""


def _map(v: Any) -> Mapping[str, Any]:
    return v if isinstance(v, Mapping) else {}


def _fin(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _fmt(v: Any, spec: str) -> str:
    f = _fin(v)
    return "not measured" if f is None else format(f, spec)


def _pct(v: Any) -> str:
    """A value already in percent (O1's ``d_pct``)."""
    f = _fin(v)
    return "not measured" if f is None else f"{f:+.2f}%"


def _block(kind: str, title: str, label: str, tone: str, headline: str, details: Sequence[str] = ()) -> Dict[str, Any]:
    return {"kind": kind, "title": title, "label": label, "tone": tone, "headline": headline,
            "details": [str(d) for d in details]}


def _unreadable(kind: str, title: str) -> Dict[str, Any]:
    return _block(kind, title, "Unreadable", "warn", "A saved read exists but cannot be read, so nothing is shown for it.")


def _read(path: Path) -> Optional[Dict[str, Any]]:
    """The file's object, None when there is no file; :class:`_Bad` when it cannot be read."""
    from scripts.lab_paper_read import Unmeasurable, _strict_json

    try:
        return _strict_json(path)
    except Unmeasurable as exc:   # the message carries a file name only, never a server path
        logger.warning("paper reads: %s", exc)
        raise _Bad(str(exc)) from exc


def _shown(kind: str, title: str, path: Path, build: Callable[[Mapping[str, Any]], Dict[str, Any]]) -> tuple:
    """``(record, block)``; both None when there is no file, record None when it is unusable."""
    try:
        rec = _read(path)
        return (None, None) if rec is None else (rec, build(rec))
    except _Bad:
        return None, _unreadable(kind, title)
    except Exception as exc:  # noqa: BLE001 -- a malformed record is unreadable, never a crash
        logger.warning("paper reads: %s is not a usable read (%s: %s)", path.name, type(exc).__name__, exc)
        return None, _unreadable(kind, title)


# ---------------------------------------------------------------------------
# one saved read -> one block
# ---------------------------------------------------------------------------
def _fidelity_block(rec: Mapping[str, Any], title: str) -> Dict[str, Any]:
    passed = rec.get("passes")
    if not isinstance(passed, bool):
        raise _Bad("no result")
    details = []
    for sid, tests in sorted(rec["sleeves"].items()):
        for key, name in _TESTS:
            res = tests[key]
            word = {True: "passed", False: "FAILED"}.get(res.get("passes"), "not measured")
            details.append(f"{sid}, {name}: {word} ({res.get('reason')}; limit {res.get('limit')})")
    verb = "matched" if passed else "did not match"
    return _block("fidelity", title, "Passed" if passed else "Failed", "good" if passed else "warn",
                  f"The live sleeves {verb} their backtest replay, {rec['window_start']} to {rec['window_end']}.", details)


def _sleeve_line(sid: str, s: Mapping[str, Any]) -> str:
    trades, clean = _map(s.get("closed_trades")), _map(s.get("closed_trades_without_yahoo"))

    def money(t: Mapping[str, Any]) -> str:
        v = _fin(t.get("realized_pnl"))
        return "" if v is None else f", realized {'-' if v < 0 else ''}${abs(v):,.2f}"

    line = (f"{sid}: {trades.get('n')} closed trades{money(trades)}; paused {s.get('paused_sessions')} session(s); "
            f"{s.get('yahoo_fills')} fill(s) priced by Yahoo; {s.get('rejected_sells')} rejected sell(s)")
    if s.get("yahoo_fills"):
        line += f"; without the Yahoo-priced trades: {clean.get('n')} closed{money(clean)}"
    return line


def _edge_block(rec: Mapping[str, Any], title: str) -> Dict[str, Any]:
    label, tone, after = _EDGE_VIEW[rec["outcome"]]
    paper = rec.get("paper")
    treatment, control = rec["treatment"], rec["control"]
    details = [str(r) for r in rec.get("reasons") or []]
    if isinstance(paper, Mapping) and _fin(paper.get("mean_annualized")) is not None:
        headline = (f"{treatment} minus {control}: {paper['mean_annualized']:+.1%} a year over {rec['observations']} paper "
                    f"observations ({rec['window_start']} to {rec['window_end']}). {after}")
        details.append(f"90% range {_fmt(paper.get('ci90_low_annualized'), '+.1%')} to "
                       f"{_fmt(paper.get('ci90_high_annualized'), '+.1%')}; one-sided p: better "
                       f"{_fmt(paper.get('p_better'), '.3f')}, worse {_fmt(paper.get('p_worse'), '.3f')}")
        details.append(f"{rec.get('missing')} session(s) without both marks, {rec.get('gaps')} observation(s) across a gap")
    else:
        headline = f"No paper comparison was measured. {after}"
    beside = _map(rec.get("beside"))
    details += [_sleeve_line(sid, _map(s)) for sid, s in sorted(_map(beside.get("sleeves")).items())]
    for sid, c in sorted(_map(beside.get("trend_correlation")).items()):
        details.append(f"Correlation of the trend arm with {sid}: {_fmt(c, '.2f')}")
    if "pooled_max_drawdown" in beside:
        details.append(f"Worst drop of all lab sleeves together: {_fmt(beside.get('pooled_max_drawdown'), '.1%')}")
    return _block("edge", title, label, tone, headline, details)


def _a1_block(rec: Mapping[str, Any], title: str) -> Dict[str, Any]:
    outcome, final = rec["outcome"], rec.get("final")
    if not isinstance(outcome, str) or not isinstance(final, bool):
        raise _Bad("no result")
    if outcome.startswith("inconclusive"):
        label, tone = "Inconclusive", "neutral"
    elif outcome.startswith("the agent picks better"):
        label, tone = "Better", "good"
    elif outcome.startswith("the agent picks worse"):
        label, tone = "Worse", "warn"
    else:
        label, tone = "Not shown to be picking", "neutral"
    headline = outcome[0].upper() + outcome[1:] + "." + ("" if final else " A second look follows.")

    def stat(name: str, s: Any) -> str:
        s = _map(s)
        if _fin(s.get("mean_annualized")) is None:
            return f"{name}: not measured ({s.get('reason')})"
        return (f"{name}: {s['mean_annualized']:+.1%} a year; one-sided p: better {_fmt(s.get('p_better'), '.4f')}, worse "
                f"{_fmt(s.get('p_worse'), '.4f')}")

    details = [stat("Picks minus twin", rec.get("d")), stat("The same, adjusted for how much each had invested", rec.get("a")),
               f"{rec.get('n')} usable returns, {rec.get('first')} to {rec.get('last')}; a decision on {rec.get('decided')} "
               f"of {rec.get('sessions')} sessions",
               f"Average share invested: picks {_fmt(rec.get('mean_exposure_picks'), '.0%')}, twin "
               f"{_fmt(rec.get('mean_exposure_twin'), '.0%')}"]
    return _block("verdict", title, label, tone, headline, details)


def _o1_block(rec: Mapping[str, Any], title: str) -> Dict[str, Any]:
    details = []
    for arm, s in sorted(rec["arms"].items()):
        net, raw = _map(s.get("d_pct")), _map(s.get("d_raw_pct"))
        if s["closed"] == 0:
            details.append(f"{arm}: no closed trade, so nothing to measure")
            continue
        details.append(f"{arm}: {s['closed']} closed; against SPY per trade: mean {_pct(net.get('mean'))}, median "
                       f"{_pct(net.get('median'))}, {net.get('above_zero')} of {net.get('n')} above zero; before "
                       f"financing: mean {_pct(raw.get('mean'))}")
    return _block("numbers", title, "Numbers saved", "neutral",
                  f"Saved at {rec['trigger']}, covering trades closed by {rec['through']}. The study gives no verdict.", details)


# ---------------------------------------------------------------------------
# one lab group
# ---------------------------------------------------------------------------
def _lab_group(output_dir: Path, study: Any, record: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """``{"saved", "due", "moved", "note", "edge_outcome"}``. ``due`` is None unless the group trades (the row then keeps
    its own dates); else ``{"fidelity": iso|None, "edge": iso|None}`` for the reads not saved yet."""
    from scripts import lab_paper_read as fid
    from scripts import paper_study_reads as edge

    group = study.group
    saved: List[Dict[str, Any]] = []
    trading = isinstance(record, Mapping) and record.get("trades") is True
    due: Dict[str, Optional[str]] = {"fidelity": None, "edge": None}
    note, moved, edge_outcome, awaiting_restart = None, False, None, False

    # -- fidelity: one read, and a second after a failure and a restart
    first, block = _shown("fidelity", "3-month fidelity read", fid.read_file(output_dir, group),
                          lambda r: _fidelity_block(r, "3-month fidelity read"))
    if block is None:
        if trading:
            registered = fid.registered_read_date(study, record)
            due["fidelity"] = registered.isoformat() if registered else None
    else:
        saved.append(block)
    if first is not None and first.get("passes") is False:
        title = "3-month fidelity read, second attempt"
        second, block = _shown("fidelity", title, fid.read_file(output_dir, group, 2), lambda r: _fidelity_block(r, title))
        if block is not None:
            saved.append(block)
        else:
            moved = True
            try:
                restart = _read(fid.restart_file(output_dir, group))
                if restart is None:   # the restart will move the 12-month read too, so it has no date yet either
                    awaiting_restart = True
                    note = ("the 3-month read failed; the second read and the 12-month read get their dates once the clock "
                            "is restarted (scripts/lab_paper_read.py --restart)")
                elif trading:
                    due["fidelity"] = date.fromisoformat(restart["read_date"]).isoformat()
            except (_Bad, KeyError, TypeError, ValueError):
                note = "the clock-restart file cannot be read"

    # -- edge: a reading a year while it is inconclusive
    reading, last, unreadable = 1, None, False
    while True:
        title = "12-month read" + ("" if reading == 1 else f", reading {reading}")
        rec, block = _shown("edge", title, edge.edge_file(output_dir, group, reading), lambda r, t=title: _edge_block(r, t))
        if block is None:
            break
        saved.append(block)
        if rec is None:
            unreadable = True
            break
        reading, last = reading + 1, rec
    if last is not None:
        edge_outcome = last.get("outcome")
        moved = True
    if trading and not unreadable and not awaiting_restart and (last is None or edge_outcome == "inconclusive"):
        registered = record.get("edge_read") or study.edge_read
        if registered:
            try:
                _state, start, origin = edge.fidelity_state(output_dir, group)
                moved = moved or bool(start and origin and start != origin)
                due["edge"] = edge.edge_due(date.fromisoformat(str(registered)), start, origin, reading).isoformat()
            except Exception as exc:  # noqa: BLE001 -- an unreadable fidelity file leaves the date unknown, not guessed
                logger.warning("paper reads: %s's edge date is unknown (%s)", group, type(exc).__name__)
                note = note or "the 12-month date is unknown: a fidelity file cannot be read"
    return {"saved": saved, "due": due if trading else None, "moved": moved, "note": note, "edge_outcome": edge_outcome}


# ---------------------------------------------------------------------------
# A1 and O1
# ---------------------------------------------------------------------------
def _a1(output_dir: Path) -> Dict[str, Any]:
    from scripts import paper_study_reads as edge

    saved, records = [], []
    for look in (1, 2):
        title = f"Read, look {look} of 2"
        rec, block = _shown("verdict", title, edge.a1_file(output_dir, look), lambda r, t=title: _a1_block(r, t))
        records.append(rec)
        if block is not None:
            saved.append(block)
    final = any(r is not None and r.get("final") is True for r in records)
    second = not final and records[0] is not None and records[0].get("final") is False
    return {"saved": saved, "final": final, "second_look": second}


def _o1(output_dir: Path) -> Dict[str, Any]:
    from scripts import paper_study_reads as edge

    rec, block = _shown("numbers", "Read (numbers only)", edge.o1_file(output_dir),
                        lambda r: _o1_block(r, "Read (numbers only)"))
    return {"saved": [block] if block else [], "final": rec is not None, "second_look": False}


def load_paper_reads(output_dir: Any, studies: Sequence[Any],
                     decided: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """``{"lab": {group: ...}, "a1": ..., "o1": ...}``. One broken study degrades only itself."""
    output_dir = Path(output_dir)
    lab: Dict[str, Any] = {}
    for study in studies:
        try:
            lab[study.group] = _lab_group(output_dir, study, _map(decided).get(study.group))
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
            logger.warning("paper reads: %s failed: %s", study.group, exc)
            lab[study.group] = {"saved": [_unreadable("read", "Paper reads")], "due": None, "moved": False,
                                "note": None, "edge_outcome": None}
    out: Dict[str, Any] = {"lab": lab}
    for key, load in (("a1", _a1), ("o1", _o1)):
        try:
            out[key] = load(output_dir)
        except Exception as exc:  # noqa: BLE001
            logger.warning("paper reads: %s failed: %s", key, exc)
            out[key] = {"saved": [_unreadable("read", "Paper read")], "final": False, "second_look": False}
    return out
