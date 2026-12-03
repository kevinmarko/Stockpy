"""M1: does each signal module beat a random pick? The read's library.

Pre-registration: ``docs/experiments/m1_module_sleeves.md`` (REGISTERED
2026-11-27). Plan: ``.claude/study_automation_d1_implementation_plan.md`` Part 1.
The CLI that freezes the read is ``scripts/module_sleeve_read.py``.

What is read. The module sleeves' closed paper round trips
(``paper_closed_trades``, ``strategy_id`` ``module/<name>``, written by
``execution/module_sleeves.py``), each of the 18 registered modules against
the random control ``module/control_random``. The primary metric is the round
trip's net return on its entry notional, ``realized_pnl_pct`` (net of both
sides' costs; ``PaperAccountStore._record_closed_trade``), in percent points.
Partial closes of one position (same strategy, symbol, side, ``entry_ts``) are
merged into one round trip (``model_trade_policy.merge_round_trips``).

Which trips count (:func:`study_trips`). Entered on an ET session after the
registration date (2026-11-27), closed (the trip's last close row is not a
partial close), long, with a measured return. Every dropped trip is counted by
reason, never silently lost (CONSTRAINT #4).

Read point (:func:`read_point`). D* = the ET exit date of the control's 120th
measured trip; the read day R = D* when it is on or before the hard stop
(2027-11-26, 52 weeks after sign-off), else the hard stop. The read is due on
the first run whose ET date is AFTER R, and it uses only trips that exited on
or before R: the result does not depend on when the timer ran, and a close in
R's post session is never missed.

Before the read point only :func:`progress` is shown: counts and dates, no
mean, no difference, no p, no verdict (``docs/experiments/README.md``, Rules).

The read (:func:`build_read`), per module m, against the control:

* ``n < 60`` -> UNDERPOWERED (p := 1). A control under 60 (only possible at the
  hard stop) makes every module UNDERPOWERED.
* D = mean(module) - mean(control), percent points.
* Week-clustered bootstrap (:func:`cluster_bootstrap_p`): the clusters are the
  ISO weeks of the ET entry date in which either group has a trip; each of
  10,000 seeded draws takes that many weeks with replacement and both groups'
  trips from them. A draw with no trip in one group is undefined, dropped and
  counted; above 1% undefined the module is UNDERPOWERED (operator,
  2026-11-27). p = the share of defined draws with D_b - D >= D (one-sided).
* Holm step-down across all 18 (``rule_study_read.holm_adjust``; an
  UNDERPOWERED module stays in m with p = 1).
* PASS when the Holm-adjusted p < 0.05 and D > 0; otherwise NOT_DETECTED
  ("not detected at about 3.7 points"), or UNDERPOWERED.

Exploratory numbers (mean dollars per trip, Welch's t, the entry-session
split) are labelled so and never enter a verdict. Two context items the study
file asks for are not measurable and say so (``unavailable``).

Report only: nothing here adopts, writes a setting or places an order. Pure
functions except :func:`load_rows` (one read-only query). numpy at import;
scipy and the Holm helper are imported where used.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np

from execution.module_sleeve_ids import CONTROL_SLEEVE_ID, module_sleeve_id

STUDY_ID = "m1_module_sleeves"
DOC_PATH = "docs/experiments/m1_module_sleeves.md"

#: The 18 registered modules, in the study file's order. m is fixed at sign-off:
#: a module added later is not in this study.
M1_MODULES: Tuple[str, ...] = (
    "aroon_trend", "cross_sectional_momentum", "dividend_quality", "edge_garch",
    "forecast_alignment", "graham_value", "lgbm_ranker", "macd_momentum",
    "macro_regime", "multifactor", "news_catalyst", "regime_multiplier",
    "relative_strength", "rsi2_mean_reversion", "rsi_extremes",
    "sector_quality_rank", "sortino_drawdown", "timeseries_momentum",
)
M1_M = len(M1_MODULES)
CONTROL_ID = CONTROL_SLEEVE_ID

#: The sign-off date. Only trips entered on an ET session AFTER it count.
REGISTERED_ON = date(2026, 11, 27)
FIRST_ENTRY_DATE = REGISTERED_ON + timedelta(days=1)
PLANNED_N = 120
FLOOR_N = 60
HARD_STOP = REGISTERED_ON + timedelta(weeks=52)

DRAWS = 10_000
SEED = 20261127
ALPHA = 0.05
#: Above this share of undefined bootstrap draws the module is UNDERPOWERED.
MAX_UNDEFINED_SHARE = 0.01

READ_DIRNAME = "module_sleeves"
READ_FILENAME = "m1_read.json"
NOTE_FILENAME = "m1_note.md"

VERDICT_PASS = "PASS"
VERDICT_NOT_DETECTED = "NOT_DETECTED"
VERDICT_UNDERPOWERED = "UNDERPOWERED"

REASON_POINT = "control_reached_planned_n"
REASON_HARD_STOP = "hard_stop"

DROP_REASONS: Tuple[str, ...] = (
    "entry_ts_unknown", "before_registration", "still_open", "not_long",
    "exit_ts_unknown", "return_unmeasured",
)

#: The study file's two context items that no stored data can answer.
UNAVAILABLE: Dict[str, str] = {
    "entries_against_plan": ("unavailable: OUTPUT_DIR/module_sleeves/module_sleeve_targets.json keeps "
                             "only the latest session's plan, so planned entries per sleeve are not stored"),
    "regime_share": "unavailable: no dated HMM regime series is stored",
}

_ET = ZoneInfo("America/New_York")


def _et() -> ZoneInfo:
    return _ET


def sleeve_ids() -> List[str]:
    """The 18 module sleeve ids, then the control."""
    return [module_sleeve_id(m) for m in M1_MODULES] + [CONTROL_ID]


def read_path(output_dir: Optional[Any] = None) -> Path:
    """``OUTPUT_DIR/module_sleeves/m1_read.json`` (the path the study registers)."""
    if output_dir is None:
        from settings import settings  # noqa: PLC0415

        output_dir = settings.OUTPUT_DIR
    return Path(output_dir) / READ_DIRNAME / READ_FILENAME


def note_path(output_dir: Optional[Any] = None) -> Path:
    return read_path(output_dir).with_name(NOTE_FILENAME)


def today_et(now: Optional[datetime] = None) -> date:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(_et()).date()


def load_rows(store: Any = None, *, sleeves_store: Any = None) -> List[Dict[str, Any]]:
    """The 19 sleeves' closed-trade rows (one read-only query per ledger,
    partial-close tags included), each tagged ``ledger`` ("main" / "sleeves").

    From the paper-sleeves switch new trips close on the sleeves ledger
    (``execution/paper_sleeves_ledger.py``) and legacy ones on main; the
    study pools both (operator Q5, 2026-11-30; dated note in
    docs/experiments/m1_module_sleeves.md). ``store`` is the main store;
    ``sleeves_store`` overrides the sleeves ledger (tests); a ``store`` on
    any other database than the main paper ledger is read alone. Raises on any
    database error, or when the switch is in effect and the sleeves ledger
    cannot be read: the caller reports "data unavailable" and never freezes."""
    from execution import paper_sleeves_ledger as psl  # noqa: PLC0415

    if store is None:
        from data.paper_account_store import PaperAccountStore  # noqa: PLC0415

        store = PaperAccountStore(readonly=True)
    stores = [(psl.MAIN_LEDGER, store)]
    if sleeves_store is None and psl.is_main_store(store):
        # Only the main paper ledger pools the production sleeves ledger; a
        # store on another database is read alone (batch review 15, br017).
        sleeves_store = psl.sleeves_reader_store(main_engine=getattr(store, "engine", None))
    if sleeves_store is not None:
        stores.append((psl.LEDGER, sleeves_store))
    return psl.pooled_rows("closed_trades_for_strategies", sleeve_ids(), stores=stores)


# ---------------------------------------------------------------------------
# Trips
# ---------------------------------------------------------------------------

def _utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if hasattr(value, "to_pydatetime"):
        try:
            value = value.to_pydatetime()
        except Exception:  # noqa: BLE001
            return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def iso_week(d: date) -> str:
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def entry_session(entry_utc: datetime) -> str:
    """"pre" / "regular" / "post" by the ET clock (exploratory split only):
    before 09:30 ET pre; at or after the close (13:00 on an NYSE early-close
    day, else 16:00) post. An unknown early-close reading counts 16:00."""
    et = entry_utc.astimezone(_et())
    if et.time() < time(9, 30):
        return "pre"
    close = time(16, 0)
    try:
        from shared.market_hours import nyse_early_close  # noqa: PLC0415

        if nyse_early_close(et.date()) is True:
            close = time(13, 0)
    except Exception:  # noqa: BLE001 -- exploratory only
        pass
    return "post" if et.time() >= close else "regular"


def study_trips(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """The study's round trips from closed-trade rows. Pure.

    Returns ``{"trips": {sleeve_id: [trip, ...]}, "dropped": {sleeve_id:
    {reason: n}}, "not_registered": {strategy_id: rows}}`` for every one of
    the 19 sleeves (an empty list is a real zero). A trip is ``{"strategy_id",
    "symbol", "trade_id", "entry_ts", "exit_ts" (ISO UTC), "entry_date",
    "exit_date" (ET dates), "week" (ISO week of the entry date), "ret_pct"
    (percent points), "pnl" (dollars or None), "session", "rows"}``, sorted by
    exit time then ``trade_id``."""
    from execution.model_trade_policy import is_partial_close, merge_round_trips  # noqa: PLC0415

    wanted = set(sleeve_ids())
    trips: Dict[str, List[Dict[str, Any]]] = {sid: [] for sid in sleeve_ids()}
    dropped: Dict[str, Dict[str, int]] = {sid: {r: 0 for r in DROP_REASONS} for sid in sleeve_ids()}
    not_registered: Dict[str, int] = {}
    keep: List[Dict[str, Any]] = []
    for r in rows or []:
        sid = str((r or {}).get("strategy_id") or "")
        if sid in wanted:
            keep.append(dict(r))
        elif sid.lower().startswith("module/"):
            not_registered[sid] = not_registered.get(sid, 0) + 1
    # Round trips merge within one ledger only (each ledger has its own
    # trade ids; a position never moves between ledgers).
    by_ledger: Dict[str, List[Dict[str, Any]]] = {}
    for r in keep:
        by_ledger.setdefault(str(r.get("ledger") or "main"), []).append(r)
    merged_rows: List[Dict[str, Any]] = []
    for lg in sorted(by_ledger, key=_ledger_rank):
        for t in merge_round_trips(by_ledger[lg], strategy_key="strategy_id", qty_key="qty"):
            t = dict(t)
            t["ledger"] = lg
            merged_rows.append(t)
    for t in merged_rows:
        sid = str(t.get("strategy_id"))
        entry = _utc(t.get("entry_ts"))
        if entry is None:
            dropped[sid]["entry_ts_unknown"] += 1
            continue
        entry_date = entry.astimezone(_et()).date()
        if entry_date <= REGISTERED_ON:
            dropped[sid]["before_registration"] += 1
            continue
        if is_partial_close(t):
            dropped[sid]["still_open"] += 1
            continue
        if str(t.get("side") or "").strip().lower() not in ("buy", "long"):
            dropped[sid]["not_long"] += 1
            continue
        exit_ = _utc(t.get("exit_ts"))
        if exit_ is None:
            dropped[sid]["exit_ts_unknown"] += 1
            continue
        ret = _finite(t.get("realized_pnl_pct"))
        if ret is None:
            dropped[sid]["return_unmeasured"] += 1
            continue
        trips[sid].append({
            "strategy_id": sid,
            "symbol": str(t.get("symbol") or "").upper(),
            "trade_id": t.get("trade_id"),
            "entry_ts": entry.isoformat(),
            "exit_ts": exit_.isoformat(),
            "entry_date": entry_date,
            "exit_date": exit_.astimezone(_et()).date(),
            "week": iso_week(entry_date),
            "ret_pct": 100.0 * ret,
            "pnl": _finite(t.get("realized_pnl")),
            "session": entry_session(entry),
            "rows": int(t.get("round_trip_rows") or 1),
            "ledger": t["ledger"],
        })
    for lst in trips.values():
        lst.sort(key=_trip_order)
    return {"trips": trips, "dropped": dropped, "not_registered": not_registered}


def _ledger_rank(ledger: Any) -> int:
    """Main first, then the paper-sleeves ledger (F4)."""
    return {"main": 0, "sleeves": 1}.get(str(ledger or "main"), 9)


def _trip_order(x: Mapping[str, Any]) -> Tuple[Any, ...]:
    """Pooled trips: ``(exit_ts, ledger, trade_id)``, main first on a tie
    (trade ids are per ledger, so the ledger is part of a trip's key)."""
    return (x["exit_ts"], _ledger_rank(x.get("ledger")), _tid(x.get("trade_id")))


def _tid(v: Any) -> Tuple[int, Any]:
    f = _finite(v)
    return (0, f) if f is not None else (1, str(v))


# ---------------------------------------------------------------------------
# Read point and progress
# ---------------------------------------------------------------------------

def read_point(control_trips: Sequence[Mapping[str, Any]], today: date) -> Dict[str, Any]:
    """``{"d_star", "read_day", "reason", "reached"}``. D* is the ET exit date
    of the control's PLANNED_N-th measured trip (trips sorted by exit time,
    then trade_id). R = D* when D* <= HARD_STOP, else HARD_STOP; None while
    neither exists. ``reached`` = today is after R (R's own day is complete)."""
    ordered = sorted(control_trips, key=_trip_order)
    d_star = ordered[PLANNED_N - 1]["exit_date"] if len(ordered) >= PLANNED_N else None
    if d_star is not None and d_star <= HARD_STOP:
        r, why = d_star, REASON_POINT
    elif d_star is not None or today > HARD_STOP:
        r, why = HARD_STOP, REASON_HARD_STOP
    else:
        r, why = None, None
    return {
        "d_star": d_star.isoformat() if d_star is not None else None,
        "read_day": r.isoformat() if r is not None else None,
        "reason": why,
        "reached": bool(r is not None and today > r),
    }


def progress(trip_set: Mapping[str, Any], today: date) -> Dict[str, Any]:
    """Counts and dates only: trips per sleeve toward PLANNED_N, the drop
    counts, weeks elapsed, the control's projected read date. No mean, no
    difference, no p and no verdict."""
    from shared.study_sample_eta import project_eta  # noqa: PLC0415

    trips = trip_set["trips"]
    sleeves = {sid: {"n": len(trips[sid]), "planned_n": PLANNED_N, "floor_n": FLOOR_N,
                     "dropped": dict(trip_set["dropped"][sid])} for sid in sleeve_ids()}
    ctrl = trips[CONTROL_ID]
    rp = read_point(ctrl, today)
    eta = project_eta([t["exit_date"] for t in ctrl], n=len(ctrl), planned_n=PLANNED_N, today=today,
                      unit="round trips", start=FIRST_ENTRY_DATE, hard_stop=HARD_STOP)
    return {
        "study": STUDY_ID,
        "doc_path": DOC_PATH,
        "kind": "m1_progress",
        "today_et": today.isoformat(),
        "registered_on": REGISTERED_ON.isoformat(),
        "first_entry_date": FIRST_ENTRY_DATE.isoformat(),
        "hard_stop": HARD_STOP.isoformat(),
        "weeks_elapsed": round(max(0.0, (today - FIRST_ENTRY_DATE).days / 7.0), 1),
        "weeks_to_hard_stop": round(max(0.0, (HARD_STOP - today).days / 7.0), 1),
        "m": M1_M,
        "control_id": CONTROL_ID,
        "sleeves": sleeves,
        "not_registered": dict(trip_set.get("not_registered") or {}),
        "read_point": rp,
        "control_eta": eta,
    }


# ---------------------------------------------------------------------------
# Inference
# ---------------------------------------------------------------------------

def _week_arrays(weeks: List[str], trips: Sequence[Mapping[str, Any]]) -> Tuple[np.ndarray, np.ndarray]:
    idx = {w: i for i, w in enumerate(weeks)}
    s = np.zeros(len(weeks))
    n = np.zeros(len(weeks))
    for t in trips:
        i = idx[t["week"]]
        s[i] += float(t["ret_pct"])
        n[i] += 1.0
    return s, n


def cluster_bootstrap_p(module_trips: Sequence[Mapping[str, Any]], control_trips: Sequence[Mapping[str, Any]],
                        *, draws: int = DRAWS, seed: Any = SEED) -> Dict[str, Any]:
    """One-sided week-clustered bootstrap p of "module beats the control".

    Clusters: the ISO entry weeks in which either group has a trip. Each draw
    takes that many weeks with replacement and BOTH groups' trips from them
    (keeping the same-week correlation). A draw with no trip in one group is
    undefined (dropped, counted). p = share of defined draws with
    ``D_b - D >= D``. ``{"d", "p", "clusters", "defined_draws",
    "undefined_draws", "undefined_share"}``; p None when no draw is defined."""
    weeks = sorted({t["week"] for t in module_trips} | {t["week"] for t in control_trips})
    d = (float(np.mean([t["ret_pct"] for t in module_trips])) - float(np.mean([t["ret_pct"] for t in control_trips]))
         if module_trips and control_trips else None)
    out: Dict[str, Any] = {"d": d, "p": None, "clusters": len(weeks), "draws": int(draws),
                           "defined_draws": 0, "undefined_draws": int(draws), "undefined_share": 1.0}
    if d is None or not weeks:
        return out
    sm, nm = _week_arrays(weeks, module_trips)
    sc, nc = _week_arrays(weeks, control_trips)
    rng = np.random.default_rng(seed)
    pick = rng.integers(0, len(weeks), size=(int(draws), len(weeks)))
    m_n, c_n = nm[pick].sum(axis=1), nc[pick].sum(axis=1)
    ok = (m_n > 0) & (c_n > 0)
    defined = int(ok.sum())
    out.update(defined_draws=defined, undefined_draws=int(draws) - defined,
               undefined_share=(int(draws) - defined) / float(draws))
    if defined == 0:
        return out
    d_b = sm[pick][ok].sum(axis=1) / m_n[ok] - sc[pick][ok].sum(axis=1) / c_n[ok]
    out["p"] = float(np.mean((d_b - d) >= d))
    return out


def _welch_p(a: Sequence[float], b: Sequence[float]) -> Tuple[Optional[float], Optional[str]]:
    if len(a) < 2 or len(b) < 2:
        return None, "fewer than 2 trips in a group"
    if float(np.std(a, ddof=1)) < 1e-12 and float(np.std(b, ddof=1)) < 1e-12:
        return None, "no variance in either group"
    try:
        from scipy import stats  # noqa: PLC0415

        res = stats.ttest_ind(a, b, equal_var=False, alternative="greater")
        p = _finite(res.pvalue)
        return (p, None) if p is not None else (None, "undefined")
    except Exception as exc:  # noqa: BLE001 -- exploratory only
        return None, f"{type(exc).__name__}"


def _dollars(trips: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    vals = [t["pnl"] for t in trips if t.get("pnl") is not None]
    return {"mean_usd": float(np.mean(vals)) if vals else None, "n": len(vals),
            "unmeasured": len(trips) - len(vals)}


def _sessions(trips: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    out = {"pre": 0, "regular": 0, "post": 0}
    for t in trips:
        out[t["session"]] = out.get(t["session"], 0) + 1
    return out


def build_read(trip_set: Mapping[str, Any], today: date, *, draws: int = DRAWS) -> Dict[str, Any]:
    """The pre-registered read. Call only when :func:`read_point` is reached
    (raises ``ValueError`` otherwise: no read is ever computed early)."""
    from execution.rule_study_read import holm_adjust  # noqa: PLC0415

    trips = trip_set["trips"]
    rp = read_point(trips[CONTROL_ID], today)
    if not rp["reached"]:
        raise ValueError("M1 read point not reached: progress only")
    r_day = date.fromisoformat(rp["read_day"])

    def _window(lst: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
        return [t for t in lst if t["exit_date"] <= r_day]

    ctrl = _window(trips[CONTROL_ID])
    n_c = len(ctrl)
    ctrl_mean = float(np.mean([t["ret_pct"] for t in ctrl])) if ctrl else None
    results: Dict[str, Dict[str, Any]] = {}
    pvals: Dict[str, Optional[float]] = {}
    for i, mod in enumerate(M1_MODULES):
        sid = module_sleeve_id(mod)
        mt = _window(trips[sid])
        n_m = len(mt)
        res: Dict[str, Any] = {
            "strategy_id": sid, "n": n_m, "n_control": n_c,
            "mean_pct": float(np.mean([t["ret_pct"] for t in mt])) if mt else None,
            "d_pct": None, "p": None, "p_used": 1.0, "p_holm": None,
            "clusters": None, "defined_draws": None, "undefined_draws": None, "undefined_share": None,
            "verdict": None, "verdict_reason": None,
        }
        if n_c < FLOOR_N:
            res.update(verdict=VERDICT_UNDERPOWERED,
                       verdict_reason=f"control has {n_c} trips, under the {FLOOR_N} floor: not measured")
        elif n_m < FLOOR_N:
            res.update(verdict=VERDICT_UNDERPOWERED,
                       verdict_reason=f"{n_m} trips, under the {FLOOR_N} floor: not measured")
        else:
            bs = cluster_bootstrap_p(mt, ctrl, draws=draws, seed=[SEED, i])
            res.update(d_pct=bs["d"], p=bs["p"], clusters=bs["clusters"], defined_draws=bs["defined_draws"],
                       undefined_draws=bs["undefined_draws"], undefined_share=bs["undefined_share"])
            if bs["p"] is None or bs["undefined_share"] > MAX_UNDEFINED_SHARE:
                res.update(verdict=VERDICT_UNDERPOWERED,
                           verdict_reason=(f"{bs['undefined_draws']} of {bs['draws']} bootstrap draws had an "
                                           f"empty group (above {MAX_UNDEFINED_SHARE:.0%}): not measured"))
            else:
                res["p_used"] = bs["p"]
        pvals[mod] = res["p_used"]
        results[mod] = res
    adj = holm_adjust(pvals)
    for mod, res in results.items():
        res["p_holm"] = adj.get(mod)
        if res["verdict"] is not None:
            continue
        if res["p_holm"] is not None and res["p_holm"] < ALPHA and res["d_pct"] is not None and res["d_pct"] > 0:
            res.update(verdict=VERDICT_PASS,
                       verdict_reason=f"Holm-adjusted p {res['p_holm']:.4f} < {ALPHA} and D > 0")
        else:
            res.update(verdict=VERDICT_NOT_DETECTED,
                       verdict_reason="no edge detected at this n (minimum detectable about 3.7 points per trip); "
                                      "not evidence that the module does not work")
    exploratory: Dict[str, Any] = {"note": "exploratory: never part of a verdict"}
    ctrl_ret = [t["ret_pct"] for t in ctrl]
    exploratory["control"] = {"dollars": _dollars(ctrl), "sessions": _sessions(ctrl)}
    for mod in M1_MODULES:
        mt = _window(trips[module_sleeve_id(mod)])
        wp, wr = _welch_p([t["ret_pct"] for t in mt], ctrl_ret)
        exploratory[mod] = {"dollars": _dollars(mt), "sessions": _sessions(mt),
                            "welch_p": wp, "welch_reason": wr}
    passing = [m for m in M1_MODULES if results[m]["verdict"] == VERDICT_PASS]
    return {
        "study": STUDY_ID,
        "doc_path": DOC_PATH,
        "kind": "m1_read",
        "report_only": True,
        "today_et": today.isoformat(),
        "read_day": rp["read_day"],
        "read_point_reason": rp["reason"],
        "d_star": rp["d_star"],
        "registered_on": REGISTERED_ON.isoformat(),
        "first_entry_date": FIRST_ENTRY_DATE.isoformat(),
        "hard_stop": HARD_STOP.isoformat(),
        "planned_n": PLANNED_N,
        "floor_n": FLOOR_N,
        "m": M1_M,
        "modules": list(M1_MODULES),
        "control_id": CONTROL_ID,
        "alpha": ALPHA,
        "seed": SEED,
        "draws": int(draws),
        "max_undefined_share": MAX_UNDEFINED_SHARE,
        "control": {"n": n_c, "mean_pct": ctrl_mean},
        "results": results,
        "passing": passing,
        "underpowered": [m for m in M1_MODULES if results[m]["verdict"] == VERDICT_UNDERPOWERED],
        "dropped": {sid: dict(v) for sid, v in trip_set["dropped"].items()},
        "trips_after_read_day": {sid: len(lst) - len(_window(lst)) for sid, lst in trips.items()},
        "not_registered": dict(trip_set.get("not_registered") or {}),
        "exploratory": exploratory,
        "unavailable": dict(UNAVAILABLE),
    }


def frozen_identity_problem(frozen: Any) -> Optional[str]:
    """Why a stored file is not this study's read (None when it is)."""
    if not isinstance(frozen, dict):
        return "not a JSON object"
    if frozen.get("study") != STUDY_ID or frozen.get("kind") != "m1_read":
        return "not an M1 read"
    if list(frozen.get("modules") or []) != list(M1_MODULES):
        return "registered module list differs"
    return None


# ---------------------------------------------------------------------------
# Blinding the operator screens until the read freezes (operator answer 5)
# ---------------------------------------------------------------------------
#
# Until ``m1_read.json`` is frozen, every API response that serves module
# sleeve outcomes (expectancy, excess over the control, P&L, per-trip returns,
# curves) computes them only over trips ENTERED on an ET date on or before
# BLIND_CUTOFF: data the operator had already seen when M1 was registered.
# Trips entered later are M1's sample and stay hidden, server-side. Counts of
# trips may still be shown (they are progress). This is the ONE place that
# holds the cutoff and the "is M1 frozen" check; ``pilots/paper_outcomes.py``,
# ``pilots/experiments.py``, ``pilots/paper_broker.py``,
# ``pilots/paper_portfolio.py``, ``pilots/dynamic_weights.py``,
# ``shared/research_diagnostics.py``, ``api/state_api.py`` and ``pilots/m1_blind.py``
# (the trade retrospective, its insights and the Strategy Report Card) all call it.
# The dynamic weights' machine input (``signals/dynamic_weights.py``) is NOT
# blinded (operator, 2026-11-27): only what the operator reads is.

#: Trips entered on an ET date on or before this are already-seen data.
BLIND_CUTOFF = REGISTERED_ON
BASIS_SEEN = "seen_before_m1"
BASIS_ALL = "all_trips"
BLIND_NOTE = (f"M1 is collecting (docs/experiments/m1_module_sleeves.md): module-sleeve outcomes are shown "
              f"only for trips entered on or before {BLIND_CUTOFF.isoformat()}, data already seen when M1 was "
              f"registered. Later trips are M1's sample and stay hidden until its read is frozen; their "
              f"count is shown, not their outcome.")
WITHHELD_REASON = (f"withheld until M1's read is frozen: entered after {BLIND_CUTOFF.isoformat()} "
                   f"(M1's sample; docs/experiments/m1_module_sleeves.md)")

M1_FROZEN = "frozen"
M1_NOT_FROZEN = "not_frozen"
M1_FROZEN_UNREADABLE = "frozen_unreadable"


def frozen_state(output_dir: Optional[Any] = None) -> Dict[str, Any]:
    """``{"frozen", "state", "detail", "read", "path"}`` for M1's read file.

    ``frozen`` is True only when the file exists, parses and is this study's
    read (:func:`frozen_identity_problem`). A file that exists but is not a
    usable read is ``frozen_unreadable`` and counts as NOT frozen (the screens
    stay blinded: fail closed). Never raises."""
    import json  # noqa: PLC0415

    out: Dict[str, Any] = {"frozen": False, "state": M1_NOT_FROZEN, "detail": None, "read": None, "path": None}
    try:
        path = read_path(output_dir)
        out["path"] = str(path)
        if not path.exists():
            return out
        try:
            rd = json.loads(path.read_text(encoding="utf-8"))
            problem = frozen_identity_problem(rd)
        except Exception as exc:  # noqa: BLE001
            rd, problem = None, f"{type(exc).__name__}: {exc}"
        if problem is not None:
            out.update(state=M1_FROZEN_UNREADABLE, detail=problem)
            return out
        out.update(frozen=True, state=M1_FROZEN, read=rd)
        return out
    except Exception as exc:  # noqa: BLE001 -- unreadable: not frozen, blinded
        out.update(state=M1_FROZEN_UNREADABLE, detail=f"{type(exc).__name__}: {exc}")
        return out


def blinding(output_dir: Optional[Any] = None, *, state: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The label block a blinded response carries: ``{"blinded", "basis",
    "as_of_cutoff", "m1_read_state", "detail", "note"}``. ``blinded`` is True
    unless M1's read is frozen (an unreadable file keeps it True). Never raises."""
    st = state if state is not None else frozen_state(output_dir)
    blinded = not bool(st.get("frozen"))
    return {
        "blinded": blinded,
        "basis": BASIS_SEEN if blinded else BASIS_ALL,
        "as_of_cutoff": BLIND_CUTOFF.isoformat() if blinded else None,
        "m1_read_state": st.get("state"),
        "detail": st.get("detail"),
        "note": BLIND_NOTE if blinded else None,
    }


def is_blinded_strategy(strategy_id: Any) -> bool:
    """True for every module sleeve id, the control included (``module/...``)."""
    return isinstance(strategy_id, str) and strategy_id.strip().lower().startswith("module/")


def entered_by_cutoff(entry_ts: Any) -> bool:
    """True when the trip was entered on an ET date on or before
    :data:`BLIND_CUTOFF` (a naive timestamp is UTC, as the ledger stores it).
    An unknown entry time is False: it is withheld (fail closed)."""
    t = _utc(entry_ts)
    return t is not None and t.astimezone(_et()).date() <= BLIND_CUTOFF


def withhold(strategy_id: Any, entry_ts: Any, blind: Mapping[str, Any]) -> bool:
    """True when this row's outcome must be hidden under ``blind`` (a
    :func:`blinding` block): a module sleeve trip entered after the cutoff
    while M1 is not frozen."""
    return bool(blind.get("blinded")) and is_blinded_strategy(strategy_id) and not entered_by_cutoff(entry_ts)


#: The dynamic weights' paper input is computed over every sleeve trip (its
#: machine input is not blinded), so a served copy hides it whole.
DW_PAPER_WITHHELD = ("withheld until M1's read is frozen: the dynamic weights read each module sleeve's "
                     "excess over the control on every trip, M1's sample included (the machine input is "
                     "unchanged; only this display is hidden)")
_DW_PAPER_REASON_PREFIX = "paper sleeve excess"
_DW_PAPER_HIDDEN_KEYS = ("excess_vs_control_pct", "factor", "shrunk_excess_pct")


def blind_weight_rows(rows: Any, blind: Mapping[str, Any]) -> Any:
    """A served copy of the dynamic-weights module rows with each row's paper
    excess, its paper factor and the reason string that quotes them hidden
    while ``blind`` is blinded. ``rows`` is returned unchanged when not
    blinded or not a list. Never mutates its input; never raises."""
    if not blind.get("blinded") or not isinstance(rows, list):
        return rows
    out = []
    for r in rows:
        if not isinstance(r, dict):
            out.append(r)
            continue
        r = dict(r)
        paper = r.get("paper")
        if isinstance(paper, dict):
            paper = dict(paper)
            for k in _DW_PAPER_HIDDEN_KEYS:
                if k in paper:
                    paper[k] = None
            paper["withheld_reason"] = DW_PAPER_WITHHELD
            r["paper"] = paper
        if "paper_factor" in r:
            r["paper_factor"] = None
        reasons = r.get("reasons")
        if isinstance(reasons, list):
            r["reasons"] = [f"paper evidence {DW_PAPER_WITHHELD}"
                            if isinstance(x, str) and x.startswith(_DW_PAPER_REASON_PREFIX) else x
                            for x in reasons]
        out.append(r)
    return out


#: A closed-trade row's outcome fields (``PaperAccountStore.get_full_closed_trades``
#: plus ``pilots.paper_sessions.enrich_closed_trades``): with the entry price
#: and qty, any one of them gives the trip's return.
TRADE_OUTCOME_KEYS = ("realized_pnl", "realized_pnl_pct", "exit_price", "exit_ext_quote", "exit_context_json")


def redact_trade_rows(rows: Any, blind: Mapping[str, Any]) -> Any:
    """Copies of closed-trade rows with every outcome field of a withheld
    module-sleeve trip (:func:`withhold`) set to None and ``outcome_withheld``
    giving why. Other rows pass through unchanged. Never raises."""
    if not blind.get("blinded") or not isinstance(rows, list):
        return rows
    out = []
    for r in rows:
        if isinstance(r, dict) and withhold(r.get("strategy_id"), r.get("entry_ts"), blind):
            r = {**r, **{k: None for k in TRADE_OUTCOME_KEYS if k in r}, "outcome_withheld": WITHHELD_REASON}
        out.append(r)
    return out
