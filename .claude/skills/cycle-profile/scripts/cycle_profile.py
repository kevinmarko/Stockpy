#!/usr/bin/env python3
"""Profile Stockpy daemon cycles from investyo.log (read-only, stdlib only).

Run on the Mac from the live checkout root (it only reads log files):

    python3 .claude/skills/cycle-profile/scripts/cycle_profile.py --last 3
    python3 .claude/skills/cycle-profile/scripts/cycle_profile.py --include-rotated --last 2 \
        --baseline 40d43540
    python3 .claude/skills/cycle-profile/scripts/cycle_profile.py --since "2026-12-04 05:00" \
        --baseline-time "11:05" --json

A cycle starts at a ``Daemon memory (timer wake)`` line (or a manual-run start
context) and ends at ``Daemon memory (after run <uuid>)``. Per cycle it reports:
wall seconds, the ordered step table (``name#occurrence``; ``run_pipeline``
CONTAINS the steps that finished just before it, so those are marked nested and
left out of the top-level sum), the strategy-step, forecasting and
forecast-ledger phase fields, budget-hit warnings, the memory lines, and log "floods": message
templates (numbers, uuids, quoted or parenthesised tickers and ``for XYZ``
symbols replaced by placeholders) counted per cycle. A template repeated at
least 0.8 x the cycle's symbol count is flagged per-symbol repetition, the
signature of per-cycle work running inside a per-symbol loop.

With --fmp (or --fmp-ledger PATH) it also attributes each FMP ledger request (opened read-only)
to the innermost step window containing it, see SKILL.md "FMP attribution".

A cycle cut by a restart (or still running) is reported incomplete: its end and
wall seconds are null, never invented. Times are ET wall clock as logged.
Malformed lines are skipped and counted. Nothing is written and no network is
touched. Exit 0 ok, 2 when no log is readable or no cycle matches.
"""
from __future__ import annotations

import argparse
import json
import re
import math
import sqlite3
import statistics
import sys
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

NESTING_STEPS = ("run_pipeline",)  # steps that contain the steps logged just before them
PER_SYMBOL_FRACTION = 0.8
DEFAULT_LOG = Path.home() / ".stockpy_local" / "logs" / "investyo.log"
DEFAULT_FMP_LEDGER = Path.home() / ".stockpy_local" / "fmp_usage" / "ledger.db"
LOG_TZ = ZoneInfo("America/New_York")  # the Mac's local zone: log timestamps are naive local time
STEP_WINDOW_TAIL_S = 1.0  # log resolution is 1 s, so a step's window ends 1 s after its log line
FMP_REQUIRED_COLUMNS = ("ts", "path", "bytes", "caller", "elapsed_ms")
DEFAULT_FMP_LABEL = "daemon"  # requests.label of the orchestrator daemon process
BETWEEN_STEPS = "(between steps)"
FMP_TOP_PATHS = 8
FMP_TOP_CALLERS = 5

_TS_FMT = "%Y-%m-%d %H:%M:%S"
RECORD_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+([A-Z]+)\s+(\S+) \u2014 (.*)$")
DATED_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d")
STEP_RE = re.compile(r"Pipeline step '([^']+)' finished in ([0-9.]+)s")
MEM_RE = re.compile(r"^Daemon memory \(([^)]*)\): RSS ([0-9.]+) GiB; ([0-9.]+) of ([0-9.]+) GiB available"
                    r"(?:, pressure (\w+))?(?:, swap ([0-9.]+)/([0-9.]+) GiB)?")
AFTER_RUN_RE = re.compile(r"^after run ([0-9a-fA-F-]{8,36})")
FC_HEAD_RE = re.compile(r"Forecasting phases \((\d+) symbols, (\d+) workers, step wall=([0-9.]+)s")
STRAT_HEAD_RE = re.compile(r"Strategy phases \((?:(\d+) symbols scored|symbols scored n/a), "
                           r"step wall=(nan|[0-9.]+)s")
STRAT_FEEDS_SEP = " | feeds: "
KV_S_RE = re.compile(r"\b([a-z_]+)=([0-9.]+)s\b")
LEDGER_RE = re.compile(r"Forecast ledger phases: prefetch=([0-9.]+)s \((\d+) symbols\) flush=([0-9.]+)s "
                       r"\((\d+) records written, (\d+) dropped, (\d+) failed\)")
START_CTX_RE = re.compile(r"timer wake|manual|before run|run start|trigger", re.IGNORECASE)
BREAK_CTX_RE = re.compile(r"startup|shutdown|restart|stopping|stop", re.IGNORECASE)

_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_QUOTED_SYM_RE = re.compile(r"""(['"])[A-Z][A-Z0-9.\-^=]{0,9}\1""")
_PAREN_SYM_RE = re.compile(r"\(([A-Z][A-Z0-9.\-]{0,9})\)")
_FOR_SYM_RE = re.compile(r"\b(for|of|symbol|ticker|sym)([ =:]+)[A-Z][A-Z0-9.\-]{0,5}\b")
_TRAIL_SYM_RE = re.compile(r"( - )[A-Z][A-Z0-9.\-]{0,5}$")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def normalize(message: str) -> str:
    """Collapse the parts of a message that vary per symbol/run into placeholders."""
    text = _UUID_RE.sub("<uuid>", message)
    text = _QUOTED_SYM_RE.sub("<SYM>", text)
    text = _PAREN_SYM_RE.sub("(<SYM>)", text)
    text = _FOR_SYM_RE.sub(lambda m: m.group(1) + m.group(2) + "<SYM>", text)
    text = _TRAIL_SYM_RE.sub(lambda m: m.group(1) + "<SYM>", text)
    return _NUM_RE.sub("<N>", text.strip())


def _ts(text: str) -> datetime:
    return datetime.strptime(text, _TS_FMT)


class Cycle:
    def __init__(self, start: datetime, inferred: bool) -> None:
        self.start = start
        self.start_inferred = inferred
        self.end: datetime | None = None
        self.last_seen = start
        self.run_id: str | None = None
        self.raw_steps: list[tuple[str, float, datetime]] = []
        # Every "Forecasting phases" line in the cycle, in log order. A cycle can log more
        # than one: an on-demand forecast during a later step (e.g. a 1-symbol forecast in
        # `execution`) logs its own line. See _pick_forecasting for which one counts.
        self.fc_lines: list[dict[str, Any]] = []
        # How many forecasting lines had been seen when step 'forecasting' finished.
        self.fc_lines_at_step_end: int | None = None
        self.strategy: dict[str, Any] = {}
        self.ledger: dict[str, Any] = {}
        self.memory: dict[str, Any] = {}
        self.floods: Counter = Counter()
        self.flood_example: dict[tuple[str, str, str], str] = {}
        self.budget: Counter = Counter()
        self.budget_example: dict[tuple[str, str], str] = {}
        self.timeouts = 0
        self.by_logger: Counter = Counter()
        self.lines = 0
        self.errors = 0
        self.tracebacks = 0

    @property
    def forecasting(self) -> dict[str, Any]:
        return _pick_forecasting(self)[0]

    @property
    def symbols_hint(self) -> int | None:
        """Symbol count for the per-symbol flood flag: the chosen forecasting line's,
        else the strategy line's "N symbols scored", else the ledger prefetch count."""
        fc = self.forecasting
        if fc:
            return fc["symbols"]
        if self.strategy.get("symbols") is not None:
            return self.strategy["symbols"]
        return self.ledger.get("prefetch_symbols")


def _pick_forecasting(c: Cycle) -> tuple[dict[str, Any], str | None]:
    """Pick the forecasting line that belongs to the `forecasting` step.

    1. "forecasting_step": the last line logged before `Pipeline step 'forecasting'
       finished` (ForecastingStep logs its summary just before the runner logs the
       step's end, so this is that step's own line).
    2. "most_symbols": with no such step line (a truncated cycle, a renamed step), the
       line with the most symbols, earliest on a tie. The step forecasts the whole
       universe; later on-demand forecasts cover a handful of symbols.
    Never "the last line": that was the 2026-12-11 bug, where a 1-symbol forecast during
    `execution` replaced the 274-symbol step line.
    """
    if c.fc_lines_at_step_end:
        return c.fc_lines[c.fc_lines_at_step_end - 1], "forecasting_step"
    if c.fc_lines:
        return max(c.fc_lines, key=lambda f: f["symbols"]), "most_symbols"  # max keeps the first
    return {}, None


def _mem_dict(m: re.Match[str]) -> dict[str, Any]:
    def f(i: int) -> float | None:
        return float(m.group(i)) if m.group(i) is not None else None
    return {"context": m.group(1), "rss_gib": f(2), "available_gib": f(3), "total_gib": f(4),
            "pressure": m.group(5), "swap_used_gib": f(6), "swap_total_gib": f(7)}


def read_lines(paths: Iterable[Path]) -> Iterable[str]:
    for p in paths:
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield line.rstrip("\n")


def parse_cycles(lines: Iterable[str]) -> tuple[list[Cycle], int, int]:
    """Return (cycles, skipped_malformed_lines, idle_wakes)."""
    cycles: list[Cycle] = []
    cur: Cycle | None = None
    skipped = 0
    idle = 0
    seen_record = False

    def close(c: Cycle | None) -> None:
        nonlocal idle
        if c is None:
            return
        if not c.raw_steps and c.end is None:
            idle += 1
        else:
            cycles.append(c)

    for line in lines:
        if not line.strip():
            continue
        m = RECORD_RE.match(line)
        if not m:
            if DATED_RE.match(line) or not seen_record:
                skipped += 1  # looks like a record but is not parseable, or orphan text
            elif cur is not None:
                cur.lines += 1
                if line.startswith("Traceback (most recent call last)"):
                    cur.tracebacks += 1
            continue
        try:
            when = _ts(m.group(1))
        except ValueError:
            skipped += 1
            continue
        seen_record = True
        level, logger, msg = m.group(2), m.group(3), m.group(4)

        mem = MEM_RE.match(msg) if logger == "OrchestratorDaemon" else None
        if mem:
            ctx = mem.group(1)
            after = AFTER_RUN_RE.match(ctx)
            if after:
                if cur is None:  # end line whose start fell outside the log we have
                    cur = Cycle(when, True)
                    cur.start_inferred = True
                cur.run_id = after.group(1)
                cur.end = when
                cur.last_seen = when
                cur.memory["end"] = _mem_dict(mem)
                _count(cur, level, logger, msg)
                close(cur)
                cur = None
                continue
            if START_CTX_RE.search(ctx):
                close(cur)
                cur = Cycle(when, False)
                cur.memory["start"] = _mem_dict(mem)
                _count(cur, level, logger, msg)
                continue
            if BREAK_CTX_RE.search(ctx):
                close(cur)
                cur = None
                continue
            # an unknown context mid-cycle: just a log line

        step = STEP_RE.search(msg) if logger.endswith("runner") else None
        if cur is None:
            if not step:
                continue
            cur = Cycle(when, True)  # no wake line (standalone run): start inferred below
        if step:
            secs = float(step.group(2))
            if not cur.raw_steps and cur.start_inferred:
                cur.start = _shift(when, secs)
            cur.raw_steps.append((step.group(1), secs, when))
            if step.group(1) == "forecasting" and cur.fc_lines_at_step_end is None:
                cur.fc_lines_at_step_end = len(cur.fc_lines)
        cur.last_seen = when
        _count(cur, level, logger, msg)
        _extract(cur, level, logger, msg)
    close(cur)
    return cycles, skipped, idle


def _shift(when: datetime, seconds: float) -> datetime:
    from datetime import timedelta
    return when - timedelta(seconds=seconds)


def _count(c: Cycle, level: str, logger: str, msg: str) -> None:
    c.lines += 1
    c.by_logger[logger] += 1
    if level in ("ERROR", "CRITICAL"):
        c.errors += 1
    key = (logger, level, normalize(msg))
    c.floods[key] += 1
    c.flood_example.setdefault(key, msg)


def _extract(c: Cycle, level: str, logger: str, msg: str) -> None:
    m = FC_HEAD_RE.search(msg)
    if m:
        fc: dict[str, Any] = {"symbols": int(m.group(1)), "workers": int(m.group(2)),
                              "step_wall_s": float(m.group(3))}
        for k, v in KV_S_RE.findall(msg.split(":", 1)[-1]):
            fc[k + "_s"] = float(v)
        c.fc_lines.append(fc)
    m = STRAT_HEAD_RE.search(msg)
    if m:
        c.strategy = {"symbols": int(m.group(1)) if m.group(1) is not None else None}
        if m.group(2) != "nan":
            c.strategy["step_wall_s"] = float(m.group(2))
        # Everything after the first "): " (the header's own text ends there);
        # the nested feed sub-spans follow the " | feeds: " separator.
        body = msg.split("): ", 1)[1] if "): " in msg else ""
        main, _, feeds = body.partition(STRAT_FEEDS_SEP)
        for k, v in KV_S_RE.findall(main):
            c.strategy[k + "_s"] = float(v)
        for k, v in KV_S_RE.findall(feeds):
            c.strategy["feeds." + k + "_s"] = float(v)
    m = LEDGER_RE.search(msg)
    if m:
        c.ledger = {"prefetch_s": float(m.group(1)), "prefetch_symbols": int(m.group(2)),
                    "flush_s": float(m.group(3)), "records_written": int(m.group(4)),
                    "dropped": int(m.group(5)), "failed": int(m.group(6))}
    if level in ("WARNING", "ERROR", "CRITICAL"):
        low = msg.lower()
        if "budget" in low:
            key = (logger, normalize(msg))
            c.budget[key] += 1
            c.budget_example.setdefault(key, msg)
        if "timed out" in low or "timeout" in low:
            c.timeouts += 1


def _top_level(c: Cycle) -> list[dict[str, Any]]:
    """Order-preserving step rows; marks children of NESTING_STEPS containers."""
    occ: Counter = Counter()
    rows: list[dict[str, Any]] = []
    for name, secs, when in c.raw_steps:
        occ[name] += 1
        rows.append({"key": "%s#%d" % (name, occ[name]), "name": name, "occurrence": occ[name],
                     "seconds": secs, "nested_in": None, "at": when.strftime(_TS_FMT)})
    for i, row in enumerate(rows):
        if row["name"] not in NESTING_STEPS:
            continue
        total, tol, j = 0.0, max(0.25, 0.001 * row["seconds"]), i - 1
        while j >= 0 and rows[j]["nested_in"] is None and rows[j]["name"] not in NESTING_STEPS:
            if total + rows[j]["seconds"] > row["seconds"] + tol:
                break
            total += rows[j]["seconds"]
            rows[j]["nested_in"] = row["key"]
            j -= 1
            if total >= row["seconds"] - tol:
                break
    return rows


def summarize(c: Cycle, symbols_override: int | None, top_floods: int) -> dict[str, Any]:
    rows = _top_level(c)
    wall = (c.end - c.start).total_seconds() if c.end else None
    observed = (c.last_seen - c.start).total_seconds()
    top_sum = round(sum(r["seconds"] for r in rows if r["nested_in"] is None), 2)
    for r in rows:
        r["pct_of_wall"] = round(100.0 * r["seconds"] / wall, 1) if wall else None
    symbols = symbols_override if symbols_override else c.symbols_hint
    floods = []
    for (logger, level, tmpl), n in c.floods.most_common():
        if n < 2:
            continue  # a message logged once is not a flood
        floods.append({"template": tmpl, "logger": logger, "level": level, "count": n,
                       "example": c.flood_example[(logger, level, tmpl)],
                       "per_symbol": bool(symbols and n >= PER_SYMBOL_FRACTION * symbols),
                       "names_symbol": "<SYM>" in tmpl})
    budget = [{"logger": k[0], "template": k[1], "count": n, "example": c.budget_example[k]}
              for k, n in c.budget.most_common()]
    return {
        "run_id": c.run_id[:8] if c.run_id else None, "run_id_full": c.run_id,
        "start": c.start.strftime(_TS_FMT), "start_inferred": c.start_inferred,
        "end": c.end.strftime(_TS_FMT) if c.end else None,
        "last_seen": c.last_seen.strftime(_TS_FMT),
        "wall_seconds": wall, "observed_seconds": observed, "complete": c.end is not None,
        "steps": rows, "top_level_sum_seconds": top_sum,
        "top_level_coverage_pct": round(100.0 * top_sum / wall, 1) if wall else None,
        "forecasting": c.forecasting, "forecasting_source": _pick_forecasting(c)[1],
        "forecasting_lines": len(c.fc_lines),
        "strategy": c.strategy, "ledger": c.ledger,
        "budget_warnings": budget, "budget_warning_count": sum(c.budget.values()),
        "timeout_lines": c.timeouts, "memory": c.memory, "symbol_count": symbols,
        "floods": floods[:top_floods],
        "per_symbol_flood_count": sum(1 for f in floods if f["per_symbol"]),
        "_flood_counts": {f"{lg}|{lv}|{t}": n for (lg, lv, t), n in c.floods.items()},
        "lines_by_logger": dict(c.by_logger.most_common(8)), "total_lines": c.lines,
        "errors": c.errors, "tracebacks": c.tracebacks,
    }


def _pct(now: float, base: float) -> float | None:
    return round(100.0 * (now - base) / base, 1) if base >= 0.05 else None


def diff(now: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    bsteps = {r["key"]: r for r in base["steps"]}
    nsteps = {r["key"]: r for r in now["steps"]}
    keys = [r["key"] for r in now["steps"]] + [k for k in bsteps if k not in nsteps]
    steps = []
    for k in keys:
        b, n = bsteps.get(k), nsteps.get(k)
        bs, ns = (b["seconds"] if b else None), (n["seconds"] if n else None)
        d = round(ns - bs, 2) if bs is not None and ns is not None else None
        steps.append({"key": k, "base_s": bs, "now_s": ns, "delta_s": d,
                      "delta_pct": _pct(ns, bs) if d is not None else None})
    fc = []
    for k in sorted(set(now["forecasting"]) | set(base["forecasting"])):
        bv, nv = base["forecasting"].get(k), now["forecasting"].get(k)
        if isinstance(bv, float) or isinstance(nv, float):
            ok = bv is not None and nv is not None
            fc.append({"field": k, "base": bv, "now": nv, "delta": round(nv - bv, 2) if ok else None,
                       "delta_pct": _pct(nv, bv) if ok else None})
    strat = []
    bst, nst = base.get("strategy") or {}, now.get("strategy") or {}
    for k in sorted(set(nst) | set(bst)):
        bv, nv = bst.get(k), nst.get(k)
        if isinstance(bv, float) or isinstance(nv, float):
            ok = bv is not None and nv is not None
            strat.append({"field": k, "base": bv, "now": nv, "delta": round(nv - bv, 2) if ok else None,
                          "delta_pct": _pct(nv, bv) if ok else None})
    ledger = [{"field": k, "base": base["ledger"].get(k), "now": now["ledger"].get(k)}
              for k in ("prefetch_s", "flush_s") if k in now["ledger"] or k in base["ledger"]]
    bf, nf = base["_flood_counts"], now["_flood_counts"]
    floods = [{"key": k, "base": bf.get(k, 0), "now": nf.get(k, 0), "delta": nf.get(k, 0) - bf.get(k, 0)}
              for k in set(bf) | set(nf) if nf.get(k, 0) != bf.get(k, 0)]
    floods.sort(key=lambda f: -abs(f["delta"]))
    bw, nw = base["wall_seconds"], now["wall_seconds"]
    return {"run_id": now["run_id"], "vs": base["run_id"],
            "wall": {"base_s": bw, "now_s": nw,
                     "delta_s": round(nw - bw, 2) if bw is not None and nw is not None else None,
                     "delta_pct": _pct(nw, bw) if bw is not None and nw is not None else None},
            "steps": steps, "forecasting": fc, "strategy": strat, "ledger": ledger,
            "floods": floods[:10]}


def pick_baseline(summaries: list[dict[str, Any]], run_prefix: str | None,
                  when: str | None) -> dict[str, Any] | None:
    if run_prefix:
        hits = [s for s in summaries if s["run_id_full"] and s["run_id_full"].startswith(run_prefix)]
        return hits[-1] if hits else None
    if when:
        want_date = len(when.strip()) > 5
        try:
            target = datetime.strptime(when.strip(), "%Y-%m-%d %H:%M" if want_date else "%H:%M")
        except ValueError:
            return None
        best, best_d = None, None
        for s in summaries:
            st, en = _ts(s["start"]), _ts(s["end"] or s["last_seen"])
            t = target if want_date else datetime.combine(st.date(), target.time())
            dist = 0.0 if st <= t <= en else min(abs((t - st).total_seconds()), abs((t - en).total_seconds()))
            if best is None or dist < best_d or (dist == best_d and st > _ts(best["start"])):
                best, best_d = s, dist
        return best if best is not None and best_d <= 1800 else None
    return None


def _log_paths(args: argparse.Namespace) -> list[Path]:
    out: list[Path] = []
    for raw in (args.log or [str(DEFAULT_LOG)]):
        main = Path(raw).expanduser()
        if args.include_rotated:
            rotated = []
            for p in main.parent.glob(main.name + ".*"):
                suffix = p.name[len(main.name) + 1:]
                if suffix.isdigit():
                    rotated.append((int(suffix), p))
            out.extend(p for _, p in sorted(rotated, key=lambda t: -t[0]))  # .5 is oldest
        out.append(main)
    return out


def _f(v: float | None, fmt: str = "%.2f") -> str:
    return "-" if v is None else fmt % v


def render_cycle(s: dict[str, Any]) -> list[str]:
    out = []
    state = "COMPLETE" if s["complete"] else "INCOMPLETE (no end line: restart or still running)"
    wall = ("{:.0f}s".format(s["wall_seconds"])) if s["wall_seconds"] is not None else \
        "wall unknown (observed {:.0f}s)".format(s["observed_seconds"])
    start = s["start"] + (" (inferred)" if s["start_inferred"] else "")
    out.append("== cycle {}  {} -> {}  {}  {} ==".format(s["run_id"] or "?", start, s["end"] or "?", wall, state))
    cov = "" if s["top_level_coverage_pct"] is None else " = {:.1f}% of wall".format(s["top_level_coverage_pct"])
    out.append("steps (top-level sum {:.1f}s{}; indented rows are nested in run_pipeline, not summed)".format(s["top_level_sum_seconds"], cov))
    out.append("  %-34s %9s %7s" % ("step", "secs", "%wall"))
    for r in s["steps"]:
        label = ("  " if r["nested_in"] else "") + r["key"]
        pct = "-" if r["pct_of_wall"] is None else "{:.1f}%".format(r["pct_of_wall"])
        out.append("  %-34s %9.2f %7s" % (label, r["seconds"], pct))
    fc = s["forecasting"]
    if fc:
        extra = " ".join(f"{k[:-2]}={v:.2f}s" for k, v in fc.items()
                         if k.endswith("_s") and k != "step_wall_s")
        out.append("forecasting: %d symbols, %d workers, step wall=%.2fs | summed over workers: %s"
                   % (fc["symbols"], fc["workers"], fc["step_wall_s"], extra))
        n_fc = s.get("forecasting_lines", 1)
        if n_fc > 1:
            why = ("the line logged before step 'forecasting' finished"
                   if s.get("forecasting_source") == "forecasting_step" else "the line with the most symbols")
            out.append("  (%d forecasting lines in this cycle; using %s)" % (n_fc, why))
    st = s.get("strategy") or {}
    if st:
        main = " ".join(f"{k[:-2]}={v:.2f}s" for k, v in st.items()
                        if k.endswith("_s") and k != "step_wall_s" and not k.startswith("feeds."))
        feeds = " ".join(f"{k[6:-2]}={v:.2f}s" for k, v in st.items()
                         if k.startswith("feeds.") and k.endswith("_s"))
        scored = "%d symbols scored" % st["symbols"] if st.get("symbols") is not None else "symbols scored n/a"
        wall = "step wall=%.2fs" % st["step_wall_s"] if "step_wall_s" in st else "step wall n/a"
        out.append("strategy: %s, %s | serial seconds: %s%s"
                   % (scored, wall, main, (" | nested in feeds: " + feeds) if feeds else ""))
    lg = s["ledger"]
    if lg:
        out.append("forecast ledger: prefetch=%.2fs (%d symbols) flush=%.2fs (%d written, %d dropped, %d failed)"
                   % (lg["prefetch_s"], lg["prefetch_symbols"], lg["flush_s"], lg["records_written"],
                      lg["dropped"], lg["failed"]))
    if s["budget_warnings"]:
        out.append("budget warnings: %d" % s["budget_warning_count"])
        for b in s["budget_warnings"]:
            out.append("  [%dx] %s: %s" % (b["count"], b["logger"], b["example"][:160]))
    else:
        out.append("budget warnings: none")
    if s["timeout_lines"]:
        out.append("warning/error lines mentioning a timeout: %d" % s["timeout_lines"])
    for label in ("start", "end"):
        m = s["memory"].get(label)
        if m:
            out.append("memory %-5s RSS %s GiB; %s of %s GiB available, pressure %s, swap %s/%s GiB"
                       % (label + ":", _f(m["rss_gib"], "%.2f"), _f(m["available_gib"], "%.1f"),
                          _f(m["total_gib"], "%.1f"), m["pressure"] or "-",
                          _f(m["swap_used_gib"], "%.1f"), _f(m["swap_total_gib"], "%.1f")))
    top = ", ".join("%s %d" % kv for kv in s["lines_by_logger"].items())
    out.append("log volume: %d lines; errors %d, tracebacks %d; by logger: %s"
               % (s["total_lines"], s["errors"], s["tracebacks"], top))
    sym = s["symbol_count"]
    out.append("floods (top %d; PER-SYMBOL = count >= %.0f%% of %s symbols):"
               % (len(s["floods"]), 100 * PER_SYMBOL_FRACTION, sym if sym else "unknown"))
    for f in s["floods"]:
        out.append("  %5d %-8s %-24s %s%s" % (f["count"], f["level"], f["logger"][:24],
                                              _flood_tag(f), f["template"][:110]))
    return out


def _flood_tag(f: dict[str, Any]) -> str:
    if not f["per_symbol"]:
        return ""
    # identical text for every symbol is the per-cycle-work-in-a-symbol-loop signature;
    # text that names the symbol is usually a legitimate per-symbol progress line
    return "PER-SYMBOL(names symbol) " if f["names_symbol"] else "PER-SYMBOL(identical text: hoist?) "


def render_diff(d: dict[str, Any]) -> list[str]:
    w = d["wall"]
    out = ["-- cycle {} vs baseline {}: wall {}s -> {}s (delta {}s, {}%)".format(
        d["run_id"] or "?", d["vs"] or "?", _f(w["base_s"], "%.0f"), _f(w["now_s"], "%.0f"),
        _f(w["delta_s"], "%+.0f"), _f(w["delta_pct"], "%+.1f"))]
    out.append("  %-34s %9s %9s %9s %8s" % ("step", "base", "now", "delta", "%"))
    for r in d["steps"]:
        out.append("  %-34s %9s %9s %9s %8s" % (r["key"], _f(r["base_s"]), _f(r["now_s"]),
                                               _f(r["delta_s"], "%+.2f"), _f(r["delta_pct"], "%+.1f")))
    for r in d["forecasting"]:
        out.append("  forecasting.%-22s %9s %9s %9s %8s" % (r["field"], _f(r["base"]), _f(r["now"]),
                                                          _f(r["delta"], "%+.2f"), _f(r["delta_pct"], "%+.1f")))
    for r in d.get("strategy", []):
        out.append("  strategy.%-23s %9s %9s %9s %8s" % (r["field"], _f(r["base"]), _f(r["now"]),
                                                       _f(r["delta"], "%+.2f"), _f(r["delta_pct"], "%+.1f")))
    for r in d["ledger"]:
        out.append("  ledger.%-27s %9s %9s" % (r["field"], _f(r["base"]), _f(r["now"])))
    if d["floods"]:
        out.append("  flood count changes (largest first):")
        for f in d["floods"]:
            out.append("    %5d -> %5d  %s" % (f["base"], f["now"], f["key"][:120]))
    return out


class FmpUnavailable(Exception):
    """The FMP ledger cannot be read; the message is the reason shown to the operator."""


def _epoch(naive: datetime) -> float:
    """A naive ET log timestamp as epoch seconds (UTC)."""
    return naive.replace(tzinfo=LOG_TZ).timestamp()


def _clean_path(path: Any) -> str:
    text = str(path) if path is not None else ""
    return text.split("?", 1)[0] or "(none)"


def _clean_caller(caller: Any) -> str:
    text = str(caller) if caller is not None else ""
    return text or "(unknown)"


# One ledger row: (ts, path, bytes or None, caller, elapsed_ms or None, label or None)
FmpRow = tuple


_FMP_QUERY_WITH_LABEL = ("SELECT ts, path, bytes, caller, elapsed_ms, label FROM requests "
                         "WHERE ts >= ? AND ts < ? ORDER BY ts")
_FMP_QUERY_NO_LABEL = ("SELECT ts, path, bytes, caller, elapsed_ms, NULL FROM requests "
                       "WHERE ts >= ? AND ts < ? ORDER BY ts")


def load_fmp_requests(ledger: Path, lo: float, hi: float) -> tuple[list[FmpRow], int, bool]:
    """Read-only fetch of ledger rows with lo <= ts < hi.

    Returns (rows, malformed_rows, label_column_missing). Raises FmpUnavailable.
    The DB is opened ``mode=ro`` WITHOUT ``immutable``: the ledger is a WAL database
    and immutable=1 makes SQLite ignore the -wal file, hiding the newest rows.
    """
    if not ledger.is_file():
        raise FmpUnavailable("ledger file not found: %s" % ledger)
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % quote(str(ledger)), uri=True)
    except sqlite3.Error as exc:
        raise FmpUnavailable("cannot open ledger %s: %s" % (ledger, exc)) from exc
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        if not cols:
            raise FmpUnavailable("ledger has no 'requests' table")
        missing = [c for c in FMP_REQUIRED_COLUMNS if c not in cols]
        if missing:
            raise FmpUnavailable("ledger 'requests' table lacks column(s): %s" % ", ".join(missing))
        has_label = "label" in cols
        # Two fixed query strings (no string formatting) so the SQL text is never built at runtime.
        query = _FMP_QUERY_WITH_LABEL if has_label else _FMP_QUERY_NO_LABEL
        raw = conn.execute(query, (lo, hi)).fetchall()
    except sqlite3.Error as exc:
        raise FmpUnavailable("cannot read ledger %s: %s" % (ledger, exc)) from exc
    finally:
        conn.close()
    rows: list[FmpRow] = []
    malformed = 0
    for t, pth, b, c, e, lab in raw:
        try:
            ts = float(t)
            nbytes = None if b is None else int(b)
            elapsed = None if e is None else float(e)
        except (ValueError, TypeError, OverflowError):
            malformed += 1
            continue
        if not math.isfinite(ts):
            malformed += 1
            continue
        rows.append((ts, _clean_path(pth), nbytes, _clean_caller(c), elapsed,
                     None if lab is None else str(lab)))
    return rows, malformed, not has_label


def _sum_bytes(reqs: list[FmpRow]) -> tuple[int, int]:
    """(partial byte sum over measured rows, number of rows whose bytes are NULL)."""
    return (sum(r[2] for r in reqs if r[2] is not None), sum(1 for r in reqs if r[2] is None))


def _fmp_bucket(reqs: list[FmpRow], seconds: float | None) -> dict[str, Any]:
    n = len(reqs)
    paths = Counter(r[1] for r in reqs)
    callers = Counter(r[3] for r in reqs)
    ts = sorted(r[0] for r in reqs)
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    elapsed = [r[4] for r in reqs if r[4] is not None]
    nbytes, null_rows = _sum_bytes(reqs)
    return {
        "requests": n, "bytes": nbytes, "bytes_null_rows": null_rows,
        "top_paths": [{"path": k, "count": v} for k, v in paths.most_common(FMP_TOP_PATHS)],
        "top_callers": [{"caller": k, "count": v} for k, v in callers.most_common(FMP_TOP_CALLERS)],
        "median_gap_s": round(statistics.median(gaps), 3) if n >= 2 else None,
        "seconds_per_request": round(seconds / n, 3) if n and seconds is not None else None,
        "median_elapsed_ms": round(statistics.median(elapsed), 1) if elapsed else None,
    }


def attribute_fmp(summary: dict[str, Any], ledger: Path, label: str = DEFAULT_FMP_LABEL) -> dict[str, Any]:
    """Attribute every ledger request in the cycle to the innermost step window containing it.

    A step's window is [log_time - secs, log_time + 1 s) (the log has 1 s resolution). Nested
    steps beat run_pipeline, which only keeps requests outside every nested step. Each request
    lands in exactly one bucket, so the buckets sum to the cycle total. All paths are counted.
    """
    steps = summary["steps"]
    wins = []  # (rank, start, end, index); lower rank = more specific
    for i, r in enumerate(steps):
        end = _epoch(_ts(r["at"]))
        rank = 0 if r["nested_in"] else (2 if r["name"] in NESTING_STEPS else 1)
        wins.append((rank, end - r["seconds"], end + STEP_WINDOW_TAIL_S, i))
    c_start = _epoch(_ts(summary["start"]))
    c_end = _epoch(_ts(summary["end"] or summary["last_seen"])) + STEP_WINDOW_TAIL_S
    lo = min([c_start] + [w[1] for w in wins])
    hi = max([c_end] + [w[2] for w in wins])
    all_rows, malformed, label_missing = load_fmp_requests(ledger, lo, hi)
    if label == "all" or label_missing:
        reqs, others = all_rows, []
    else:
        reqs = [r for r in all_rows if r[5] == label]
        others = [r for r in all_rows if r[5] != label]
    buckets: dict[int, list] = {i: [] for i in range(len(steps))}
    between: list = []
    for req in reqs:
        hits = [w for w in wins if w[1] <= req[0] < w[2]]
        if hits:
            # most specific rank first, then the step that started most recently
            best = min(hits, key=lambda w: (w[0], -w[1], -w[3]))
            buckets[best[3]].append(req)
        else:
            between.append(req)
    out_steps = []
    for i, r in enumerate(steps):
        b = _fmp_bucket(buckets[i], r["seconds"])
        b.update({"key": r["key"], "nested_in": r["nested_in"], "seconds": r["seconds"]})
        out_steps.append(b)
    attributed = sum(b["requests"] for b in out_steps)
    total = len(reqs)
    total_bytes, total_null = _sum_bytes(reqs)
    by_label = Counter(r[5] if r[5] is not None else "(none)" for r in others)
    o_bytes, o_null = _sum_bytes(others)
    return {
        "ledger": str(ledger), "window_resolution_s": 1.0,
        "label": label, "label_column_missing": label_missing, "malformed_rows": malformed,
        "other_processes": {"requests": len(others), "bytes": o_bytes, "bytes_null_rows": o_null,
                            "by_label": [{"label": k, "count": v} for k, v in by_label.most_common()]},
        "total_requests": total, "total_bytes": total_bytes, "total_bytes_null_rows": total_null,
        "attributed_requests": attributed,
        "attributed_share_pct": round(100.0 * attributed / total, 1) if total else None,
        "steps": out_steps, "between_steps": _fmp_bucket(between, None),
    }


def fmp_diff(now: dict[str, Any], base: dict[str, Any]) -> list[dict[str, Any]]:
    bmap = {r["key"]: r for r in base["steps"]}
    nmap = {r["key"]: r for r in now["steps"]}
    out = []
    for k in [r["key"] for r in now["steps"]] + [k for k in bmap if k not in nmap]:
        b, n = bmap.get(k), nmap.get(k)
        row: dict[str, Any] = {"key": k, "base_requests": b["requests"] if b else None,
                               "now_requests": n["requests"] if n else None,
                               "base_s_per_req": b["seconds_per_request"] if b else None,
                               "now_s_per_req": n["seconds_per_request"] if n else None}
        row["delta_requests"] = row["now_requests"] - row["base_requests"] if b and n else None
        both = row["base_s_per_req"] is not None and row["now_s_per_req"] is not None
        row["delta_s_per_req"] = round(row["now_s_per_req"] - row["base_s_per_req"], 3) if both else None
        out.append(row)
    return out


def _fmt_bytes(n: int, null_rows: int = 0) -> str:
    text = "%.2f MB" % (n / 1e6) if n >= 1e5 else "%d B" % n
    return text + (" (%d rows unmeasured)" % null_rows if null_rows else "")


def render_fmp(f: dict[str, Any]) -> list[str]:
    share = "n/a" if f["attributed_share_pct"] is None else "%.1f%%" % f["attributed_share_pct"]
    out = ["fmp requests: %d total, %s; %d attributed to steps (%s); step windows have 1-second log "
           "resolution, so boundary requests can land in a neighbor"
           % (f["total_requests"], _fmt_bytes(f["total_bytes"], f["total_bytes_null_rows"]),
              f["attributed_requests"], share)]
    if f["label_column_missing"]:
        out.append("ledger has no 'label' column: rows from every process are attributed")
    elif f["label"] == "all":
        out.append("label filter: all (rows from every process are attributed)")
    else:
        out.append("label filter: %s" % f["label"])
    o = f["other_processes"]
    if o["requests"]:
        out.append("other processes: %d req, %s, by label: %s" % (
            o["requests"], _fmt_bytes(o["bytes"], o["bytes_null_rows"]),
            ", ".join("%s %d" % (x["label"], x["count"]) for x in o["by_label"])))
    if f["malformed_rows"]:
        out.append("malformed ledger rows skipped: %d" % f["malformed_rows"])
    rows = f["steps"] + [dict(f["between_steps"], key=BETWEEN_STEPS, nested_in=None, seconds=None)]
    for r in rows:
        label = ("  " if r.get("nested_in") else "") + r["key"]
        line = "  %-32s %6d req %10s" % (label, r["requests"], _fmt_bytes(r["bytes"], r["bytes_null_rows"]))
        if r["requests"]:
            if r["seconds_per_request"] is not None:
                line += "  %.3f s/req" % r["seconds_per_request"]
            if r["median_gap_s"] is not None:
                line += "  median gap %.3fs" % r["median_gap_s"]
            if r["median_elapsed_ms"] is not None:
                line += "  median elapsed %.1f ms" % r["median_elapsed_ms"]
        out.append(line)
        if r["requests"]:
            out.append("      paths:   " + ", ".join("%s %d" % (p["path"], p["count"]) for p in r["top_paths"]))
            out.append("      callers: " + ", ".join("%s %d" % (p["caller"], p["count"]) for p in r["top_callers"]))
    return out


def render_fmp_diff(rows: list[dict[str, Any]]) -> list[str]:
    out = ["  fmp requests per step (base -> now):"]
    for r in rows:
        spr = "" if r["delta_s_per_req"] is None else "  s/req %.3f -> %.3f (%+.3f)" % (
            r["base_s_per_req"], r["now_s_per_req"], r["delta_s_per_req"])
        out.append("    %-32s %6s -> %6s%s" % (r["key"], _f(r["base_requests"], "%d"),
                                              _f(r["now_requests"], "%d"), spr))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Profile Stockpy daemon cycles from investyo.log (read-only).")
    ap.add_argument("--log", action="append", help="log path (repeatable; default ~/.stockpy_local/logs/investyo.log)")
    ap.add_argument("--include-rotated", action="store_true", help="also read PATH.N rotations, oldest first")
    ap.add_argument("--last", type=int, default=3, help="show the last N cycles (default 3)")
    ap.add_argument("--since", help='only cycles starting at/after "YYYY-MM-DD HH:MM"')
    ap.add_argument("--baseline", help="run id prefix of the cycle to compare against")
    ap.add_argument("--baseline-time", help='"HH:MM" or "YYYY-MM-DD HH:MM": the cycle containing/nearest that time')
    ap.add_argument("--symbols", type=int, help="override the symbol count used for per-symbol flood flags")
    ap.add_argument("--top-floods", type=int, default=10)
    ap.add_argument("--fmp", action="store_true",
                    help="attribute FMP ledger requests to each step by time window")
    ap.add_argument("--fmp-ledger", help="FMP ledger path (implies --fmp; default "
                                         "~/.stockpy_local/fmp_usage/ledger.db)")
    ap.add_argument("--fmp-label", default=DEFAULT_FMP_LABEL,
                    help="only attribute ledger rows with this requests.label (default daemon; "
                         "'all' = every process); other labels are reported on one line")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    use_fmp = bool(args.fmp or args.fmp_ledger)

    paths = [p for p in _log_paths(args) if p.is_file()]
    if not paths:
        print("no readable log (looked for {})".format(", ".join(str(p) for p in _log_paths(args))))
        return 2
    cycles, skipped, idle = parse_cycles(read_lines(paths))
    summaries = [summarize(c, args.symbols, args.top_floods) for c in cycles]
    if args.since:
        try:
            floor = datetime.strptime(args.since, "%Y-%m-%d %H:%M")
        except ValueError:
            print('--since must look like "YYYY-MM-DD HH:MM"')
            return 2
        picked = [s for s in summaries if _ts(s["start"]) >= floor]
    else:
        picked = list(summaries)
    picked = picked[-args.last:] if args.last > 0 else picked
    if not picked:
        print("no cycle found in {}".format(", ".join(str(p) for p in paths)))
        return 2

    base = None
    if args.baseline or args.baseline_time:
        base = pick_baseline(summaries, args.baseline, args.baseline_time)
        if base is None:
            print("baseline not found among %d cycles in the log (rotated logs need --include-rotated)"
                  % len(summaries))
            return 2
    fmp_note: str | None = None
    if use_fmp:
        ledger = Path(args.fmp_ledger).expanduser() if args.fmp_ledger else DEFAULT_FMP_LEDGER
        targets = list(picked) + ([base] if base is not None and not any(base is s for s in picked) else [])
        try:
            for s in targets:
                s["fmp"] = attribute_fmp(s, ledger, args.fmp_label)
        except FmpUnavailable as exc:
            fmp_note = str(exc)
            for s in targets:
                s["fmp"] = {"unavailable": fmp_note}
    diffs = [diff(s, base) for s in picked if base is not None and s is not base]
    if use_fmp and base is not None and fmp_note is None:
        for d, s in zip(diffs, [s for s in picked if s is not base]):
            d["fmp"] = fmp_diff(s["fmp"], base["fmp"])

    if args.json:
        picked = [{k: v for k, v in s.items() if not k.startswith("_")} for s in picked]
        base_out = {k: v for k, v in base.items() if not k.startswith("_")} if base else None
        print(json.dumps({"logs": [str(p) for p in paths], "skipped_lines": skipped, "idle_wakes": idle,
                          "cycles": picked, "baseline": base_out, "diffs": diffs}, indent=2))
        return 0
    print("logs: %s | cycles parsed: %d | idle wakes: %d | skipped malformed lines: %d"
          % (", ".join(str(p) for p in paths), len(summaries), idle, skipped))
    if fmp_note is not None:
        print("fmp attribution unavailable: %s" % fmp_note)
    for s in picked:
        print()
        print("\n".join(render_cycle(s)))
        if use_fmp and fmp_note is None:
            print("\n".join(render_fmp(s["fmp"])))
    if base is not None:
        print("\nbaseline: cycle {} started {}".format(base["run_id"] or "?", base["start"]))
        for d in diffs:
            print()
            print("\n".join(render_diff(d)))
            if d.get("fmp"):
                print("\n".join(render_fmp_diff(d["fmp"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
