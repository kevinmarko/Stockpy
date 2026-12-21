#!/usr/bin/env python3
"""Classify Stockpy Pilot headlines against the deployability gate.

Input : the output of the investyo MCP `list_pilots` tool (markdown with an
        embedded ```json block, the {"result": "..."} wrapper, or a bare JSON
        array). Pass a file path, or "-" / nothing to read stdin.
Output: a markdown table (default) or JSON (--json).

Why a script and not "have the model compare numbers": threshold comparisons
are exactly where a plausible-but-wrong verdict slips in (0.4935 vs 0.50,
DSR 0.9534 vs 0.95). A deterministic pass makes the verdict reproducible and
lets the model spend its effort on interpretation.

Only the Python standard library is used. Run with `python3 -I` so a stray
module in the current directory can never be imported.

THRESHOLDS mirror validation/thresholds.py as documented in
docs/VALIDATION_STRATEGY_FIX_LOG.md and docs/architecture/validation-and-signals.md.
They are a copy and can drift: the skill tells the caller to confirm them
against the docs before reporting (see references/gate-semantics.md).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys

THRESHOLDS = {
    "sharpe": (">", 0.50),
    "dsr": (">", 0.95),
    "pbo": ("<", 0.50),
    "max_drawdown": ("<", 0.30),
}
# How close to a threshold counts as "thin margin" (absolute distance).
THIN = {"sharpe": 0.05, "dsr": 0.01, "pbo": 0.05, "max_drawdown": 0.03}
LABEL = {"sharpe": "Sharpe", "dsr": "DSR", "pbo": "PBO", "max_drawdown": "MaxDD"}


def load_records(text: str) -> list[dict]:
    """Extract the list of pilot records from any of the accepted shapes."""
    text = text.strip()
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("result"), str):
        return load_records(obj["result"])
    if isinstance(obj, list):
        return obj
    m = re.search(r"```json\s*(\[.*?\])\s*```", text, re.DOTALL)
    if m:
        return json.loads(m.group(1))
    start, end = text.find("["), text.rfind("]")
    if start != -1 and end > start:
        return json.loads(text[start : end + 1])
    raise ValueError("no pilot JSON array found in input")


def crosscheck(text: str, records: list[dict]) -> list[str]:
    """Compare the JSON records with the rounded markdown table in the same tool output.

    Catches the failure that matters when the JSON was pasted by hand: a dropped record or a
    mistyped number. Returns warnings; empty when everything agrees or there is no table.
    The table is `| `id` | name | category | deployable | Sharpe | DSR | PBO | Holdings |`.
    """
    rows = {}
    for line in text.splitlines():
        m = re.match(r"^\|\s*`([^`]+)`\s*\|(.*)\|\s*$", line)
        if m:
            rows[m.group(1)] = [c.strip() for c in m.group(2).split("|")]
    if not rows:
        return []
    warns: list[str] = []
    by_id = {r.get("id"): r for r in records}
    for pid in rows:
        if pid not in by_id:
            warns.append(f"{pid}: in the markdown table but missing from the JSON (dropped record?)")
    for pid, r in by_id.items():
        cells = rows.get(pid)
        if cells is None:
            if rows:
                warns.append(f"{pid}: in the JSON but not in the markdown table")
            continue
        head = r.get("headline") or {}
        # cells: name, category, deployable, sharpe, dsr, pbo, holdings
        for label, idx, val in (("Sharpe", 3, head.get("sharpe")), ("DSR", 4, head.get("dsr"))):
            if idx < len(cells) and finite(val) and cells[idx] != f"{val:.2f}":
                warns.append(f"{pid}: {label} is {val!r} in the JSON but {cells[idx]} in the table")
        if 6 < len(cells) and cells[6].isdigit() and r.get("holdings_count") != int(cells[6]):
            warns.append(f"{pid}: holdings_count {r.get('holdings_count')} in the JSON but {cells[6]} in the table")
    return warns


def finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def passes(metric: str, value: float) -> bool:
    op, thr = THRESHOLDS[metric]
    return value > thr if op == ">" else value < thr


def classify(rec: dict) -> dict:
    head = rec.get("headline") or {}
    basis = head.get("pbo_basis")
    vals = {m: head.get(m) for m in THRESHOLDS}
    flags: list[str] = []

    out = {
        "id": rec.get("id"),
        "name": rec.get("name"),
        "validation_strategy_id": rec.get("validation_strategy_id"),
        "holdings_count": rec.get("holdings_count"),
        "platform_deployable": head.get("deployable"),
        "pbo_basis": basis,
        "metrics": vals,
    }

    # 1. Never gated: no registry id, or no headline numbers at all.
    if rec.get("validation_strategy_id") is None or not any(finite(v) for v in vals.values()):
        out.update(state="NEVER_GATED", failing=[], unmeasured=list(THRESHOLDS), flags=flags,
                   recomputed_deployable=None)
        if (rec.get("holdings_count") or 0) > 0:
            flags.append("HOLDINGS_WITHOUT_GATE")
        return out

    failing, unmeasured, thin = [], [], []
    for m in THRESHOLDS:
        v = vals[m]
        if not finite(v):
            unmeasured.append(m)  # fails closed: never counted as a pass
        elif not passes(m, v):
            failing.append(m)
        elif abs(v - THRESHOLDS[m][1]) <= THIN[m]:
            thin.append(m)

    state = "FAIL" if failing else ("INCOMPLETE" if unmeasured else "PASS")
    out.update(state=state, failing=failing, unmeasured=unmeasured, flags=flags)
    out["recomputed_deployable"] = state == "PASS"

    # 2. Informational / suspicious labels.
    if basis == "single_trial":
        flags.append("PBO_SINGLE_TRIAL")  # 0.0 by convention; not evidence of low overfitting
        d = vals["dsr"]
        if finite(d) and d >= 1.0 - 1e-12:
            flags.append("DSR_EXACTLY_1_SINGLE_TRIAL")  # looks like the n_trials<=1 shortcut
    for m in thin:
        flags.append(f"THIN_MARGIN_{LABEL[m].upper()}")

    # 3. Does the platform's own verdict agree with the four headline metrics?
    p = out["platform_deployable"]
    if p is True and state != "PASS":
        flags.append("PLATFORM_DEPLOYABLE_BUT_HEADLINE_FAILS")  # real inconsistency: investigate
    elif p is False and state == "PASS":
        flags.append("PLATFORM_BLOCKED_BY_EXTRA_GATE")  # stress / universe coverage not shown in headline
    if p is None:
        flags.append("PLATFORM_VERDICT_MISSING")

    # 4. Target holdings exist but the strategy does not pass.
    if state != "PASS" and (rec.get("holdings_count") or 0) > 0:
        flags.append("HOLDINGS_WITHOUT_PASS")
    return out


def fmt(v, nd=3):
    return f"{v:.{nd}f}" if finite(v) else "unmeasured"


def render_table(rows: list[dict]) -> str:
    hdr = "| Pilot | Registry id | State | Sharpe | DSR | PBO (basis) | MaxDD | Platform | Holdings | Flags |"
    sep = "|---|---|---|---|---|---|---|---|---|---|"
    lines = [hdr, sep]
    for r in rows:
        m = r["metrics"]
        pbo = fmt(m["pbo"])
        if r["pbo_basis"]:
            pbo += f" ({r['pbo_basis']})"
        def mark(k, r=r, m=m):
            return ("✗ " if k in r["failing"] else "") + fmt(m[k])

        plat = {True: "deployable", False: "not deployable", None: "—"}[r["platform_deployable"]]
        lines.append(
            f"| `{r['id']}` | `{r['validation_strategy_id'] or '—'}` | **{r['state']}** | "
            f"{mark('sharpe')} | {mark('dsr')} | {('✗ ' if 'pbo' in r['failing'] else '') + pbo} | "
            f"{mark('max_drawdown')} | {plat} | {r['holdings_count']} | {', '.join(r['flags']) or '—'} |"
        )
    return "\n".join(lines)


def _unwrap(text: str) -> str:
    """Return the inner markdown of a {"result": "..."} wrapper, else the text unchanged."""
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return text
    return obj["result"] if isinstance(obj, dict) and isinstance(obj.get("result"), str) else text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("path", nargs="?", default="-", help="file with list_pilots output, or - for stdin")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a markdown table")
    ap.add_argument("--only", help="comma-separated pilot ids to keep")
    args = ap.parse_args()

    if args.path == "-":
        text = sys.stdin.read()
    else:
        with open(args.path, encoding="utf-8") as fh:
            text = fh.read()
    records = load_records(text)
    # Cross-check before --only narrows anything, so a dropped record is seen.
    warnings = crosscheck(text if not text.lstrip().startswith("{") else _unwrap(text), records)
    rows = [classify(r) for r in records]
    if args.only:
        keep = {s.strip() for s in args.only.split(",")}
        rows = [r for r in rows if r["id"] in keep]

    counts: dict[str, int] = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    flag_counts: dict[str, int] = {}
    for r in rows:
        for f in r["flags"]:
            flag_counts[f] = flag_counts.get(f, 0) + 1

    if args.json:
        json.dump({"n": len(rows), "state_counts": counts, "flag_counts": flag_counts,
                   "crosscheck_warnings": warnings, "rows": rows}, sys.stdout, indent=2)
        print()
        return 0

    if warnings:
        print("CROSSCHECK WARNINGS (the JSON does not match the table in the same output; fix the paste before trusting anything below):")
        for w in warnings:
            print(f"  - {w}")
        print()
    print(render_table(rows))
    print(f"\nn={len(rows)}  states: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    if flag_counts:
        print("flags: " + ", ".join(f"{k}={v}" for k, v in sorted(flag_counts.items())))
    print("ids: " + ", ".join(r["id"] for r in rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
