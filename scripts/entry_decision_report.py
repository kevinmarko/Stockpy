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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from execution.entry_decision_stats import (  # noqa: E402
    HORIZONS,
    NO_BARS_GRACE_SESSIONS,
    REGISTERED_STUDIES,
    collapse_decisions,
    compare_groups,
    excess_returns,
    session_positions,
    terciles,
)

RULE_COLUMNS = ("rule_runup", "rule_earnings", "rule_cooldown", "rule_caps")
# "not_evaluated" marks a candidate the order loop never reached (kill switch, crash):
# no rule judged it, so it belongs in neither the treated nor the control group.
NON_VERDICTS = {"off", "error", "not_evaluated"}
STUDIES = REGISTERED_STUDIES
COUNT_HORIZON = 10  # resolved/unresolved counts are reported at the registered primary horizon
LABEL = "DESCRIPTIVE ONLY: not a causal estimate; forward returns ignore stops and exits."
_ET = ZoneInfo("America/New_York")


def _today_et() -> pd.Timestamp:
    return pd.Timestamp(datetime.now(timezone.utc).astimezone(_ET).date())


def _past_window(d: pd.DataFrame, sessions: Any, today: Any) -> pd.Series:
    """True for rows more than 20 + grace sessions old (strictly between the
    decision date and today)."""
    if d.empty:
        return pd.Series(False, index=d.index)
    pos = session_positions(list(d["trading_date"].values) + [today], sessions)
    elapsed = pos[-1] - pos[:-1] - 1
    return pd.Series(np.isfinite(elapsed) & (elapsed > max(HORIZONS) + NO_BARS_GRACE_SESSIONS), index=d.index)


def _group_counts(d: pd.DataFrame, mask: pd.Series, h: int, past: pd.Series) -> Dict[str, Any]:
    g = d[mask]
    ex = excess_returns(g, h)
    resolved = ex.notna()
    status = g["fill_status"].fillna("pending") if "fill_status" in g.columns else pd.Series("pending", index=g.index)
    p = past.loc[g.index] & (status != "not_a_session")
    n_past = int(p.sum())
    n_nb = int((p & (status == "no_bars")).sum())
    return {
        "rows": int(len(g)),
        "distinct_dates": int(g["trading_date"].nunique()),
        "distinct_symbols": int(g["symbol"].nunique()),
        "resolved_rows": int(resolved.sum()),
        "resolved_dates": int(g.loc[resolved, "trading_date"].nunique()),
        "unresolved_pending": int(((~resolved) & (~status.isin(["no_bars", "not_a_session"]))).sum()),
        "unresolved_no_bars": int(((~resolved) & (status == "no_bars")).sum()),
        "not_a_session": int((status == "not_a_session").sum()),
        "rows_past_window": n_past,
        "no_bars_share": (n_nb / n_past) if n_past else None,
    }


def _kelly_strata(d: pd.DataFrame, cmp: Dict[str, Any], treated: pd.Series, control: pd.Series, h: int,
                  sessions: Any) -> Dict[str, Any]:
    """Strata on the RAW dashboard Kelly Target over the thinned rows."""
    kept = d.loc[cmp["kept_index"]]
    k = pd.to_numeric(kept["kelly_target"], errors="coerce") if "kelly_target" in kept.columns \
        else pd.Series(np.nan, index=kept.index)
    k = k.where(np.isfinite(k))
    terc = terciles(k)
    labels = pd.Series("unmeasured", index=kept.index, dtype=object)
    labels[k.notna()] = "unstratified"
    for lab, name in ((0, "low"), (1, "mid"), (2, "high")):
        labels[terc == lab] = name
    formed = int(terc.dropna().nunique())
    out = []
    for name in ("low", "mid", "high", "unstratified", "unmeasured"):
        idx = labels.index[labels == name]
        if len(idx) == 0:
            continue
        sub = d.loc[idx]
        st = compare_groups(sub, treated.loc[idx], control.loc[idx], h, sessions=sessions)
        st.pop("kept_index", None)
        st["stratum"] = name
        out.append(st)
    note = None if formed >= 3 else f"only {formed} Kelly tercile(s) formed (ties or < 3 measured values)"
    return {"strata_formed": formed, "note": note, "strata": out}


def _groups(d: pd.DataFrame) -> List[Dict[str, Any]]:
    taken = d["outcome"] == "taken"
    by_reason = {cfg["reason"]: name for name, cfg in STUDIES.items()}
    by_col = {cfg["rule_column"]: name for name, cfg in STUDIES.items()}
    groups = []
    for reason in sorted(d.loc[~taken, "reason"].dropna().unique()):
        groups.append({"name": f"reason={reason}", "treated": (~taken) & (d["reason"] == reason), "control": taken,
                       "protected_by": by_reason.get(reason)})
    for col in RULE_COLUMNS:
        if col not in d.columns:
            continue
        v = d[col]
        would = v.notna() & ~v.isin(NON_VERDICTS)
        if would.any():
            groups.append({"name": f"{col}: would withhold vs pass", "treated": would, "control": v.isna(),
                           "protected_by": by_col.get(col)})
    return groups


def _study_status(d: pd.DataFrame, name: str, sessions: Any, past: pd.Series) -> Dict[str, Any]:
    cfg = STUDIES[name]
    h = cfg["horizon"]
    taken = d["outcome"] == "taken"
    treated = (~taken) & (d["reason"] == cfg["reason"])
    ct, cc = _group_counts(d, treated, h, past), _group_counts(d, taken, h, past)
    cmp = compare_groups(d, treated, taken, h, sessions=sessions)
    ct.update(thinned_rows=cmp["n_thinned_treated"], thinned_dates=cmp["thinned_dates_treated"])
    cc.update(thinned_rows=cmp["n_thinned_control"], thinned_dates=cmp["thinned_dates_control"])
    failures = []
    for label, c in (("skipped", ct), ("taken", cc)):
        if c["thinned_dates"] < cfg["min_dates"] or c["thinned_rows"] < cfg["min_rows"]:
            failures.append(f"{label}: thinned n below the planned floor")
        share = c["no_bars_share"]
        if share is None:
            failures.append(f"{label}: no_bars share unmeasured (no rows past the 20-session + grace window)")
        elif share > cfg["max_no_bars_share"]:
            failures.append(f"{label}: no_bars share {share * 100:.1f}% exceeds {cfg['max_no_bars_share'] * 100:.0f}% "
                            f"(attrition; outcomes missing, no verdict)")
    floor_met = all(c["thinned_dates"] >= cfg["min_dates"] and c["thinned_rows"] >= cfg["min_rows"] for c in (ct, cc))
    return {"study": name, "horizon": h, "cfg": cfg, "treated": treated, "control": taken, "cmp": cmp,
            "skipped": ct, "taken": cc, "floor_met": bool(floor_met), "gate_met": not failures,
            "gate_failures": failures}


def _public_cmp(cmp: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in cmp.items() if k != "kept_index"}


def build_report(df: pd.DataFrame, *, study: Optional[str] = None, all_reasons: bool = False,
                 sessions: Any = None, today: Any = None) -> Dict[str, Any]:
    """``sessions``: the SPY session index (thinning, time blocks, attrition
    window); None falls back to an NYSE business-day calendar."""
    raw_rows = int(len(df)) if df is not None else 0
    rep: Dict[str, Any] = {"label": LABEL, "raw_rows": raw_rows, "horizons": list(HORIZONS),
                           "calendar": "spy_sessions" if sessions is not None and len(sessions) else "nyse_business_days"}
    if df is None or df.empty:
        rep.update(collapsed_rows=0, groups=[], study=None)
        return rep
    today_ts = pd.Timestamp(today).normalize() if today is not None else _today_et()
    d = collapse_decisions(df).reset_index(drop=True)
    past = _past_window(d, sessions, today_ts)
    rep["collapsed_rows"] = int(len(d))
    rep["distinct_dates"] = int(d["trading_date"].nunique())
    rep["distinct_symbols"] = int(d["symbol"].nunique())
    rep["taken_rows"] = int((d["outcome"] == "taken").sum())
    rep["reason_counts"] = {str(k): int(v) for k, v in d["reason"].value_counts().items()}
    statuses = {name: _study_status(d, name, sessions, past) for name in STUDIES}
    groups = _groups(d)

    def _entry(g: Dict[str, Any], with_stats: bool) -> Dict[str, Any]:
        e: Dict[str, Any] = {
            "name": g["name"],
            "treated": _group_counts(d, g["treated"], COUNT_HORIZON, past),
            "control": _group_counts(d, g["control"], COUNT_HORIZON, past),
        }
        prot = g.get("protected_by")
        if with_stats and prot and not statuses[prot]["gate_met"]:
            e["withheld"] = (f"{prot.upper()} hypothesis: difference, SE and p withheld until the planned n "
                             f"({STUDIES[prot]['doc']}; see --study {prot})")
            return e
        if with_stats:
            e["by_horizon"] = {}
            for h in HORIZONS:
                cmp = compare_groups(d, g["treated"], g["control"], h, sessions=sessions)
                e["by_horizon"][str(h)] = {
                    "pooled": _public_cmp(cmp),
                    "kelly_strata": _kelly_strata(d, cmp, g["treated"], g["control"], h, sessions),
                }
        return e

    rep["groups"] = [_entry(g, False) for g in groups]
    if all_reasons:
        rep["exploratory_header"] = "EXPLORATORY: every reason and rule verdict, no multiplicity correction. " + LABEL
        rep["groups"] = [_entry(g, True) for g in groups]

    if study:
        st = statuses[study]
        cfg = st["cfg"]
        s: Dict[str, Any] = {
            "study": study, "horizon": st["horizon"], "floor_met": st["floor_met"], "gate_met": st["gate_met"],
            "gate_failures": st["gate_failures"],
            "floor": {"min_dates_each": cfg["min_dates"], "min_rows_each": cfg["min_rows"],
                      "applies_to": "thinned rows with the return resolved",
                      "max_no_bars_share": cfg["max_no_bars_share"]},
            "skipped": st["skipped"], "taken": st["taken"],
        }
        if st["gate_met"]:
            s["pooled"] = _public_cmp(st["cmp"])
            s["kelly_strata"] = _kelly_strata(d, st["cmp"], st["treated"], st["control"], st["horizon"], sessions)
        rep["study"] = s
    return rep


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


def _load_sessions(df: pd.DataFrame, today: pd.Timestamp):
    """SPY session index from STORED bars only (read-only, no network)."""
    try:
        from data.historical_store import HistoricalStore
        from execution.entry_decision_stats import spy_sessions
        from scripts.fill_entry_decision_outcomes import close_series

        lo = pd.to_datetime(df["trading_date"], errors="coerce").min() if not df.empty else today
        lookback = int((today - lo).days + 120) if pd.notna(lo) else 365
        return spy_sessions(close_series(HistoricalStore(readonly=True).read_stored_bars("SPY", lookback)))
    except Exception:  # noqa: BLE001 - fall back to the NYSE business-day calendar
        return None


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
