"""Importable core of the entry-decision report (skipped vs taken forward excess returns).

The pure report code behind ``scripts/entry_decision_report.py``, moved here
unchanged so the Pilots API (``pilots/entry_decisions.py``) can import it: this
module never calls ``scripts._bootstrap.bootstrap()``. The script stays the CLI
(``bootstrap()``, ``main()``, ``format_report``) and re-exports every name
defined here. Method, no-peek rules and the S1 gate are documented in that
script's module docstring.

Read-only. :func:`_load_sessions` reads STORED SPY bars only (no network).
"""
from __future__ import annotations

import math

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from execution.entry_decision_stats import (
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


def _s1_sample_eta(d: pd.DataFrame, st: Dict[str, Any], today_ts: pd.Timestamp) -> Dict[str, Any]:
    """Per group (skipped / taken): thinned resolved rows toward the registered
    ``min_rows`` floor, with a projected date at the trailing-window rate
    (``shared.study_sample_eta.project_eta``), and the ``min_dates`` floor's
    progress. Counts and decision dates only, never an outcome: safe before
    the gate (docs/experiments/README.md, Rules).

    A row counts only once its forward return resolves (``horizon`` sessions
    plus the fill job), so the rate window ends ``lag_days`` before today,
    about the horizon in calendar days plus one (a weekday approximation of
    the session calendar, disclosed in the payload)."""
    from shared.study_sample_eta import DEFAULT_WINDOW_DAYS, MIN_ENTRIES_FOR_RATE, project_eta

    cfg = st["cfg"]
    h = int(st["horizon"])
    lag_days = math.ceil(h * 7 / 5) + 1
    kept = d.loc[st["cmp"]["kept_index"]]
    tmask = st["treated"].loc[kept.index].astype(bool)
    first = pd.to_datetime(d["trading_date"], errors="coerce").min()
    start = first.date() if pd.notna(first) else None
    today = pd.Timestamp(today_ts).date()
    groups: Dict[str, Any] = {}
    for name, mask in (("skipped", tmask), ("taken", ~tmask)):
        dates = list(pd.to_datetime(kept.loc[mask.values, "trading_date"], errors="coerce").dt.date)
        row = project_eta(dates, n=st[name]["thinned_rows"], planned_n=cfg["min_rows"], today=today,
                          unit="thinned rows", start=start, lag_days=lag_days)
        dn = st[name]["thinned_dates"]
        row["dates_n"] = dn
        row["dates_planned"] = cfg["min_dates"]
        row["dates_progress"] = (dn / cfg["min_dates"]) if cfg["min_dates"] else None
        row["is_control"] = name == "taken"
        groups[name] = row
    return {
        "unit": "thinned rows",
        "planned_n_field": "min_rows",
        "window_days": DEFAULT_WINDOW_DAYS,
        "min_entries": MIN_ENTRIES_FOR_RATE,
        "lag_days": lag_days,
        "lag_note": (f"rows count once their {h}-session return resolves, so the rate window ends "
                     f"{lag_days} days before today (calendar-day approximation)"),
        "note": ("Counts and arrival rate only. No difference, SE or p-value is shown before the "
                 "planned n (docs/experiments/README.md, Rules)."),
        "groups": groups,
    }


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
        s["sample_eta"] = _s1_sample_eta(d, st, today_ts)
        if st["gate_met"]:
            s["pooled"] = _public_cmp(st["cmp"])
            s["kelly_strata"] = _kelly_strata(d, st["cmp"], st["treated"], st["control"], st["horizon"], sessions)
        rep["study"] = s
    return rep


def _load_sessions(df: pd.DataFrame, today: pd.Timestamp):
    """SPY session index from STORED bars only (read-only, no network)."""
    try:
        from data.historical_store import HistoricalStore
        from execution.entry_decision_stats import spy_sessions

        lo = pd.to_datetime(df["trading_date"], errors="coerce").min() if not df.empty else today
        lookback = int((today - lo).days + 120) if pd.notna(lo) else 365
        return spy_sessions(close_series(HistoricalStore(readonly=True).read_stored_bars("SPY", lookback)))
    except Exception:  # noqa: BLE001 - fall back to the NYSE business-day calendar
        return None


def close_series(bars: Optional[pd.DataFrame]) -> Optional[pd.Series]:
    """Same as ``scripts.fill_entry_decision_outcomes.close_series`` (copied, not
    imported: that script bootstraps at import)."""
    if bars is None or not isinstance(bars, pd.DataFrame) or bars.empty or "Close" not in bars.columns:
        return None
    return pd.to_numeric(bars["Close"], errors="coerce")
