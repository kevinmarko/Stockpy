"""pilots/experiments.py -- the Experiments hub (``GET /strategy/experiments`` + ``/detail``).
==========================================================================================

One cross-family leaderboard of every paper experiment against its control, composed
from helpers that already exist (contract C-5,
``.claude/ui_rewire_cockpit_experiments_diagnostics_implementation_plan.md``):

* ``paper_outcomes`` -- :func:`pilots.paper_outcomes.compute_paper_outcomes` (main
  ledger): per-strategy rate metrics, module sleeves vs ``module/control_random``,
  forward-test backtest numbers. Called with ``include_kelly_pace=False`` (the freeze
  block already carries ``kelly_pace``).
* ``readiness`` -- ``pilots.readiness.cached_readiness()`` when present, else
  ``pilots.readiness.readiness()``: the track-record (freeze) count.
* ``forward_tests`` -- :func:`pilots.forward_tests.forward_test_rows`: every registered
  forward-test sleeve, traded or not.
* ``rule_studies`` -- :func:`pilots.rule_studies.compute_rule_studies`: study cards
  (``sample_eta``, ``read_state``, ``frozen_read``, ``progress.legs_per_arm``).
* ``promotions`` -- :func:`pilots.rule_study_lab.compute_promotions`: adoption rows.
* ``lab`` -- the separate paper-lab ledger
  (``execution.paper_lab_ledger.open_lab_store(readonly=True, shared_engine=True)`` +
  ``closed_trade_stats_by_strategy``) and ``lab_status()``.

Families: ``main_pipeline | module_sleeve | forward_test | rule_arm`` come from
``paper_outcomes.family_of``; this module adds ``shadow_arm`` (rule-study shadow legs,
``shadow/<study>/<arm>``, from the study cards) and ``lab`` (``lab/...`` ids).

Isolation (CLAUDE.md): the ``track_record`` block and the ``main_pipeline`` row's
``n_closed`` / ``n_needed`` / ``progress`` come ONLY from the readiness freeze count
(``freeze.closed_pipeline_trades`` / ``target_trades``). No sleeve, shadow leg, rule arm
or lab arm number is ever added to them; ``paper_outcomes`` supplies only the
main_pipeline row's rate metrics, labelled with their own ``metrics_n``.

No peeking (``docs/experiments/README.md`` Rules): a rule arm's or shadow arm's rate
metrics and any arm-vs-control difference stay null (with a reason) until the study's
read is frozen; before that only counts are shown, as on the Rule Tests screen.

Units: every ``*_pct``, ``win_rate`` and ``progress`` is a FRACTION (0.009 = 0.9%), as
in ``pilots/paper_outcomes.py``. ``progress`` is set only when ``n_unit`` counts the
same thing as ``n_closed`` (``trades``), capped at 1.0; never trades / days.

Honesty: unmeasured is null with a reason, never 0 (CONSTRAINT #4). Each source
degrades on its own and reports ``sources[name] = {ok, reason}``; one broken source
never blanks the others. Nothing here raises (CONSTRAINT #6). Read-only throughout.

Dependency-light at import (stdlib only); every project import is lazy, inside a
function (``tests/test_pilots_strategy_matrix.py`` allowlist). The expensive parts
(readiness, rule studies) carry their own TTL caches. No module-global cache here:
M1's closed-trade rows are read per request so they agree with the counts beside them.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = ["compute_experiments", "compute_experiment_detail", "build_experiments", "load_module_targets",
           "FAMILIES", "FAMILY_META", "STATUSES", "LEDGERS", "SHADOW_PREFIX", "TRADES_LIMIT"]

# Display order and names of the families, sent to the UI as ``families`` so a new
# family is named in this one place (the webapp keeps no list of its own). "other"
# is every paper strategy id no family claims: shown, never dropped.
FAMILY_META = (
    ("main_pipeline", "Main pipeline", "main"),
    ("module_sleeve", "Module sleeves", "module"),
    ("forward_test", "Forward tests", "forward test"),
    ("rule_arm", "Rule arms", "rule arm"),
    ("shadow_arm", "Shadow arms", "shadow"),
    ("lab", "Lab arms", "lab"),
    ("other", "Other strategies", "other"),
)
FAMILIES = tuple(f for f, _, _ in FAMILY_META)
# Ids in the main ledger that are not experiments (operator trades, untagged rows).
_NOT_EXPERIMENTS = frozenset({"", "manual", "manual trade", "untagged"})
# The module-sleeve step's per-session report (execution/module_sleeves.py
# TARGETS_DIRNAME / TARGETS_FILENAME, pinned equal by a test): read with plain json
# so this read helper never imports the heavy module.
MODULE_TARGETS_DIRNAME = "module_sleeves"
MODULE_TARGETS_FILENAME = "module_sleeve_targets.json"
STATUSES = ("collecting", "ready", "decided", "adopted", "rolled_back", "control",
            "not_started", "unavailable")
#: A row's ledger. "sleeves" / "main+sleeves": a paper sleeve's rows after the
#: paper-sleeves switch (new trades on the sleeves ledger, legacy ones on main).
LEDGERS = ("main", "lab", "shadow", "sleeves", "main+sleeves")
N_UNITS = ("trades", "entries", "days", "legs")

PIPELINE_ID = "main_pipeline"
MODULE_PREFIX = "module/"
CONTROL_MODULE_ID = "module/control_random"
RULE_ARM_PREFIX = "rulearm/"
SHADOW_PREFIX = "shadow/"
LAB_PREFIX = "lab/"
LAB_CONTROL_GROUP = "control"
LAB_DOC_PATH = "docs/experiments/lab_README.md"
TRADES_LIMIT = 200
_MAX_SLEEVE_ID_LEN = 100

BASIS_NOTE = ("Counts are position round trips: the partial closes of one position count as one "
              "trade (paper_outcomes merges them, as the freeze count does). The main_pipeline count "
              "is the track-record (freeze) count. Trade lists show each close.")
CURVE_MAX_POINTS = 1000
CURVE_BASIS = "Cumulative realized P&L of closed trades only (open positions excluded)."
LAB_NOT_RUNNING = "Lab sleeves are not running yet (phase 2)."
NO_LAB_REGISTRY = "no machine-readable lab registry yet"
NO_PEEK = ("withheld until the study's frozen read (docs/experiments/README.md Rules: no arm "
           "comparison before the planned n); see Rule Tests")
LAB_NO_PEEK = ("Lab arm results stay hidden until the group's pre-registered read "
               "(docs/experiments/lab_README.md, no-peeking rule).")

_FAMILY_ORDER = {f: i for i, f in enumerate(FAMILIES)}
_BUDGET_SETTING = {
    "forward_test": "FORWARD_TEST_SLEEVE_CASH",
    "module_sleeve": "MODULE_SLEEVE_CASH",
    "rule_arm": "RULE_ARM_SLEEVE_CASH",
    "lab": "PAPER_LAB_ARM_CASH",
}
# sample_eta unit -> C-5 n_unit
_ETA_UNIT = {"entries": "entries", "sessions": "days", "legs": "legs", "trades": "trades"}
_READY_READ_STATES = ("read_point_reached_unfrozen", "read_pending")
_UNAVAILABLE_READ_STATES = ("data_unavailable", "frozen_unreadable")


# ---------------------------------------------------------------------------
# small pure helpers
# ---------------------------------------------------------------------------
def _fin(v: Any) -> Optional[float]:
    """A finite float or None (bool and non-numerics rejected)."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _count(v: Any) -> Optional[int]:
    """A non-negative integer count or None (never a guessed 0)."""
    f = _fin(v)
    if f is None or f < 0 or f != int(f):
        return None
    return int(f)


def _json_safe(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _parse_ts(v: Any) -> Optional[datetime]:
    """DB timestamps are naive UTC; an aware UTC datetime or None."""
    if v is None:
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        try:
            dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso_ts(v: Any) -> Optional[str]:
    dt = _parse_ts(v)
    return dt.isoformat() if dt is not None else None


def _join(*parts: Optional[str]) -> Optional[str]:
    kept = [p for p in parts if p]
    return "; ".join(kept) if kept else None


def _budget(family: str) -> Optional[float]:
    name = _BUDGET_SETTING.get(family)
    if name is None:
        return None
    try:
        from settings import settings

        return _fin(getattr(settings, name, None))
    except Exception:  # noqa: BLE001
        return None


def _doc_exists(rel: Optional[str]) -> Optional[str]:
    if not rel:
        return None
    try:
        return rel if (Path(__file__).resolve().parent.parent / rel).exists() else None
    except OSError:
        return None


def _family_of(sid: str) -> str:
    if sid.startswith(SHADOW_PREFIX):
        return "shadow_arm"
    if sid.strip().lower().startswith(LAB_PREFIX):
        return "lab"
    try:
        from pilots.paper_outcomes import family_of

        return family_of(sid)
    except Exception:  # noqa: BLE001
        return "other"


def _parse_arm_id(sid: str, prefix: str) -> Optional[Tuple[str, str]]:
    if not sid.startswith(prefix):
        return None
    parts = sid[len(prefix):].split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return parts[0], parts[1]


def _source(ok: bool, reason: Optional[str] = None) -> Dict[str, Any]:
    return {"ok": bool(ok), "reason": reason}


# ---------------------------------------------------------------------------
# source loaders (each returns a payload or raises; compute_experiments isolates them)
# ---------------------------------------------------------------------------
def _main_db_url(db_url: Optional[str]) -> Optional[str]:
    """The main paper ledger's URL as the paper store resolves it, so every read here
    (paper_outcomes' raw engine and the store-based reads) opens the same database."""
    if db_url:
        return db_url
    from data import paper_account_store as _pas

    return _pas.resolve_database_url()


def _load_paper_outcomes(db_url: Optional[str]) -> Dict[str, Any]:
    from pilots.paper_outcomes import compute_paper_outcomes

    # blind_m1: module rows show figures over trips entered by M1's cutoff only
    # until its read is frozen (operator answer 5).
    return compute_paper_outcomes(db_url=_main_db_url(db_url), include_kelly_pace=False, blind_m1=True)


def _load_readiness() -> Dict[str, Any]:
    from pilots import readiness as _readiness

    fn = getattr(_readiness, "cached_readiness", None) or _readiness.readiness
    return fn()


def _load_forward_tests(db_url: Optional[str]) -> Dict[str, Any]:
    from data.paper_account_store import PaperAccountStore
    from pilots.forward_tests import forward_test_rows

    store = PaperAccountStore(_main_db_url(db_url), readonly=True, shared_engine=True)
    try:
        return forward_test_rows(store=store)
    finally:
        _release(store)


def _load_sleeves_ledger(now: Optional[datetime]) -> Dict[str, Any]:
    """The paper-sleeves ledger's switch state (database-only status)."""
    from execution.paper_sleeves_ledger import sleeves_status

    return sleeves_status(now)


def _load_rule_studies() -> Dict[str, Any]:
    from pilots.rule_studies import compute_rule_studies

    return compute_rule_studies()


def _load_module_targets() -> Dict[str, Any]:
    """Every module sleeve the module-sleeve step planned in its latest session,
    ``{"sleeves": {strategy_id: skip_reason_or_None}, "note": ...}``. A file not
    written yet (the step has not run) is an empty, ok payload with a note; an
    unreadable one raises (the source is then reported not ok)."""
    import json

    from settings import settings

    path = Path(str(settings.OUTPUT_DIR)) / MODULE_TARGETS_DIRNAME / MODULE_TARGETS_FILENAME
    if not path.exists():
        return {"sleeves": {}, "session_date": None,
                "note": "module sleeves have not written their targets yet"}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("module sleeve targets file is not an object")
    out: Dict[str, Optional[str]] = {}
    sel = raw.get("selections")
    if isinstance(sel, Mapping):
        for sid, v in sel.items():
            if isinstance(sid, str) and sid.startswith(MODULE_PREFIX):
                skip = (v or {}).get("skip") if isinstance(v, Mapping) else None
                out[sid] = str(skip) if skip else None
    for v in raw.get("sleeves") or []:
        sid = (v or {}).get("strategy_id") if isinstance(v, Mapping) else None
        if isinstance(sid, str) and sid.startswith(MODULE_PREFIX):
            skip = v.get("skip")
            out[sid] = str(skip) if skip else out.get(sid)
    return {"sleeves": out, "session_date": raw.get("session_date"), "note": None}


#: Public name for the lab scoreboard (``pilots/lab_scoreboard.py``): each module sleeve's
#: latest skip reason, read by the same loader the hub uses (no second reader).
load_module_targets = _load_module_targets


def _load_rule_arm_registry() -> Dict[str, Any]:
    """Every rule-arm paper sleeve the registry plans: each arm of each active
    entry study, minus the sizing-only arms (they get no sleeve), exactly as
    RuleArmSleeveStep enumerates them. ``{"arms": [{sleeve_id, study_id, arm}]}``."""
    from execution.rule_arm_ids import rule_arm_id
    from execution.rule_studies import KIND_ENTRY, active_studies, sizing_only_arms

    arms = []
    for st in active_studies():
        if getattr(st, "kind", None) != KIND_ENTRY:
            continue
        skip = sizing_only_arms(st)
        for arm in st.arm_ids:
            if arm in skip:
                continue
            arms.append({"sleeve_id": rule_arm_id(st.study_id, arm), "study_id": st.study_id, "arm": arm})
    return {"arms": arms}


def _load_promotions() -> Dict[str, Any]:
    from pilots.rule_study_lab import compute_promotions

    return compute_promotions()


def _distinct_strategy_ids(engine: Any) -> List[str]:
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    ids: set = set()
    with engine.connect() as conn:
        for table in ("paper_closed_trades", "paper_positions"):
            if insp.has_table(table):
                where = " WHERE ABS(qty) > 1e-9" if table == "paper_positions" else ""
                sql = f"SELECT DISTINCT strategy_id FROM {table}{where}"  # nosec B608 -- fixed names
                ids.update(str(r[0]) for r in conn.execute(text(sql)) if r[0])
    return sorted(ids)


def _load_lab(now: Optional[datetime] = None) -> Dict[str, Any]:
    """``{"status": lab_status(), "store_open": bool, "stats": {...}, "open": {...}}``."""
    from execution import paper_lab_ledger as _pll

    status = _pll.lab_status(now)
    out: Dict[str, Any] = {"status": status, "store_open": False, "stats": {}, "open": {}}
    if not status.get("available"):
        return out
    store = _pll.open_lab_store(readonly=True, shared_engine=True)
    if store is None:  # not created yet (read-only cannot create it) or failed to open
        return out
    try:
        out["store_open"] = True
        ids = [s for s in _distinct_strategy_ids(store.engine) if s.lower().startswith(LAB_PREFIX)]
        if ids:
            # Round trips (the basis note's unit), not close rows.
            out["stats"] = store.closed_round_trip_stats_by_strategy(ids)
            out["open"] = {sid: len(v or []) for sid, v in store.open_positions_by_strategy(ids).items()}
        out["ids"] = ids
        return out
    finally:
        _release(store)


def _release(store: Any) -> None:
    try:
        store.release()
    except Exception as exc:  # noqa: BLE001
        logger.debug("experiments: store release failed: %s", exc)


# ---------------------------------------------------------------------------
# M1 (docs/experiments/m1_module_sleeves.md): progress before the freeze, the
# frozen verdicts after. A GET never computes a mean, a difference or a p: it
# calls execution.module_sleeve_study.progress (counts and dates only) or reads
# the frozen file m1_read.json, which only scripts/module_sleeve_read.py writes.
# ---------------------------------------------------------------------------
M1_READ_STATES = ("collecting", "frozen", "frozen_unreadable", "data_unavailable")
_M1_VERDICT_KEYS = ("verdict", "verdict_reason", "n", "n_control", "mean_pct", "d_pct", "p_holm")


def _m1_blind_cutoff() -> Optional[str]:
    """M1's blinding cutoff, from the study module (function-local import: pilots/*
    stays off heavy imports at module load). Never raises: a failed import is an
    honest None, not a stale literal."""
    try:
        from execution.module_sleeve_study import BLIND_CUTOFF

        return BLIND_CUTOFF.isoformat()
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("experiments: M1 blind cutoff unavailable: %s", exc)
        return None


def _m1_unavailable(reason: str) -> Dict[str, Any]:
    return {"study_id": "m1_module_sleeves", "doc_path": "docs/experiments/m1_module_sleeves.md",
            "read_state": "data_unavailable", "read_state_detail": reason,
            "registered_on": None, "first_entry_date": None, "hard_stop": None,
            "planned_n": None, "floor_n": None, "m": None, "control_id": CONTROL_MODULE_ID,
            "blinding": {"blinded": True, "basis": "seen_before_m1", "as_of_cutoff": _m1_blind_cutoff(),
                         "m1_read_state": None, "detail": reason,
                         "note": "M1's state is unavailable: module-sleeve outcomes stay blinded."},
            "progress": None, "verdicts": None, "read": None}


def _m1_progress_view(prog: Mapping[str, Any], m1: Any) -> Dict[str, Any]:
    sleeves = []
    for sid in m1.sleeve_ids():
        sl = (prog.get("sleeves") or {}).get(sid) or {}
        dropped = sl.get("dropped") if isinstance(sl.get("dropped"), Mapping) else {}
        sleeves.append({"strategy_id": sid, "module": None if sid == m1.CONTROL_ID else sid[len(MODULE_PREFIX):],
                        "is_control": sid == m1.CONTROL_ID, "n": _count(sl.get("n")),
                        "planned_n": _count(sl.get("planned_n")), "floor_n": _count(sl.get("floor_n")),
                        "dropped": {str(k): _count(v) for k, v in dropped.items()}})
    return {"today_et": prog.get("today_et"), "weeks_elapsed": _fin(prog.get("weeks_elapsed")),
            "weeks_to_hard_stop": _fin(prog.get("weeks_to_hard_stop")),
            "read_point": prog.get("read_point"), "control_eta": prog.get("control_eta"),
            "sleeves": sleeves, "not_registered": dict(prog.get("not_registered") or {})}


def build_m1_block(m1: Any, *, today: Any, state: Mapping[str, Any],
                   rows_loader: Callable[[], Any]) -> Dict[str, Any]:
    """The Experiments ``m1`` block (pure but for ``rows_loader``). Never raises."""
    out = _m1_unavailable("not built")
    out.update(registered_on=m1.REGISTERED_ON.isoformat(), first_entry_date=m1.FIRST_ENTRY_DATE.isoformat(),
               hard_stop=m1.HARD_STOP.isoformat(), planned_n=m1.PLANNED_N, floor_n=m1.FLOOR_N, m=m1.M1_M,
               control_id=m1.CONTROL_ID, read_state_detail=None, blinding=m1.blinding(state=state))
    if state.get("frozen"):
        rd = state.get("read") or {}
        results = rd.get("results") if isinstance(rd.get("results"), Mapping) else {}
        out["read_state"] = "frozen"
        out["verdicts"] = [
            {"module": mod, "strategy_id": (results.get(mod) or {}).get("strategy_id") or f"{MODULE_PREFIX}{mod}",
             **{k: (results.get(mod) or {}).get(k) for k in _M1_VERDICT_KEYS}}
            for mod in (rd.get("modules") or [])]
        ctrl = rd.get("control") if isinstance(rd.get("control"), Mapping) else {}
        out["read"] = {"read_day": rd.get("read_day"), "read_point_reason": rd.get("read_point_reason"),
                       "frozen_at": rd.get("frozen_at"), "frozen_read_path": state.get("path"),
                       "passing": list(rd.get("passing") or []), "underpowered": list(rd.get("underpowered") or []),
                       "alpha": rd.get("alpha"), "control_n": _count(ctrl.get("n")),
                       "control_mean_pct": _fin(ctrl.get("mean_pct")), "report_only": rd.get("report_only")}
        return out
    if state.get("state") == "frozen_unreadable":
        out["read_state"] = "frozen_unreadable"
        out["read_state_detail"] = f"{state.get('path')}: {state.get('detail')}"
    try:
        trip_set = m1.study_trips(rows_loader())
        out["progress"] = _m1_progress_view(m1.progress(trip_set, today), m1)
        if out["read_state"] != "frozen_unreadable":
            out["read_state"] = "collecting"
    except Exception as exc:  # noqa: BLE001 -- counts unavailable; never a 0
        if out["read_state"] != "frozen_unreadable":
            out["read_state"] = "data_unavailable"
            out["read_state_detail"] = f"module sleeve trades unreadable: {_err(exc)}"
        else:
            out["read_state_detail"] = _join(out["read_state_detail"], f"trades unreadable: {_err(exc)}")
    return out


def _load_m1(db_url: Optional[str], now: Optional[datetime]) -> Dict[str, Any]:
    from execution import module_sleeve_study as m1

    def _rows() -> Any:
        # Read fresh on every request: build_m1_block calls this only while M1's
        # read is not frozen. Not cached: the rows must agree with the closed-trade
        # counts the same response reads (batch review 11 tried a 30 s cache; it
        # let m1_trips lag n_closed).
        from data.paper_account_store import PaperAccountStore

        store = PaperAccountStore(_main_db_url(db_url), readonly=True, shared_engine=True)
        try:
            return m1.load_rows(store)
        finally:
            _release(store)

    return build_m1_block(m1, today=m1.today_et(now), state=m1.frozen_state(), rows_loader=_rows)


# ---------------------------------------------------------------------------
# composition (pure: payloads in, payload out)
# ---------------------------------------------------------------------------
def _blank_row(sleeve_id: str, family: str, group: Optional[str], ledger: str) -> Dict[str, Any]:
    return {
        "sleeve_id": sleeve_id, "family": family, "group": group, "ledger": ledger,
        "n_closed": None, "n_open": None,
        "n_needed": None, "n_unit": None, "n_needed_basis": None, "progress": None,
        "eta_date": None, "eta_reason": None,
        "win_rate": None, "expectancy_pct": None, "sharpe_proxy": None, "total_realized_pnl": None,
        "metrics_n": None, "metrics_reason": None,
        "control": {"sleeve_id": None, "excess_pct": None, "reason": None},
        "status": "collecting", "status_reason": None, "verdict": None, "verdict_reason": None,
        "budget": _budget(family), "doc_path": None,
        # M1 (module sleeves only; null on every other row): the figures' basis while
        # M1's read is not frozen, withheld trip counts, M1 trips and the frozen verdict.
        "basis": None, "as_of_cutoff": None, "n_withheld": None,
        "m1_trips": None, "m1_verdict": None, "m1_verdict_reason": None,
        # Paper sleeves (forward tests, module sleeves, rule arms): their
        # positions still open on the main account after the paper-sleeves
        # switch (a legacy tail winding down there); null elsewhere.
        "legacy_open_on_main": None,
    }


def _trade_progress(row: Dict[str, Any], n_needed: Optional[int], basis: str) -> None:
    """Fill n_needed / n_unit=trades / progress / eta for a trades-counted row."""
    row["n_unit"] = "trades"
    if n_needed is None or n_needed <= 0:
        row["n_needed"] = None
        row["n_needed_basis"] = None
        row["eta_reason"] = row["eta_reason"] or "no minimum n available"
        return
    row["n_needed"] = n_needed
    row["n_needed_basis"] = basis
    n = row["n_closed"]
    if n is None:
        row["eta_reason"] = "closed-trade count unavailable"
        return
    row["progress"] = min(1.0, n / n_needed)
    row["eta_reason"] = "reached" if n >= n_needed else "no projected date for this family (no pace model)"


def _apply_metrics(row: Dict[str, Any], st: Optional[Mapping[str, Any]]) -> None:
    if st is None:
        return
    for k in ("win_rate", "expectancy_pct", "sharpe_proxy", "total_realized_pnl"):
        row[k] = _fin(st.get(k))
    row["metrics_n"] = _count(st.get("n_closed"))
    row["metrics_reason"] = st.get("reason")


def _main_row(po: Optional[Mapping[str, Any]], po_err: Optional[str],
              freeze: Optional[Mapping[str, Any]], freeze_err: Optional[str],
              by_sid: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    row = _blank_row(PIPELINE_ID, "main_pipeline", "main_pipeline", "main")
    row["control"]["reason"] = "main_pipeline is the live paper strategy; it has no control sleeve"
    row["n_unit"] = "trades"
    if freeze is not None and freeze.get("available"):
        row["n_closed"] = _count(freeze.get("closed_pipeline_trades"))
        target = _count(freeze.get("target_trades"))
        opened = freeze.get("open_pipeline_positions")
        row["n_open"] = len(opened) if isinstance(opened, list) else None
        _trade_progress(row, target, "freeze.target_trades (paper track-record target)")
        if row["n_closed"] is None:
            row["status"], row["status_reason"] = "unavailable", "freeze count unreadable"
        elif target and row["n_closed"] >= target:
            row["status"] = "ready"
    else:
        row["status"] = "unavailable"
        row["status_reason"] = (freeze or {}).get("reason") or freeze_err or "readiness unavailable"
        row["eta_reason"] = "track-record (freeze) count unavailable"
    st = by_sid.get(PIPELINE_ID)
    if st is not None:
        _apply_metrics(row, st)
        row["metrics_reason"] = _join(
            row["metrics_reason"],
            "rate metrics from paper_outcomes round trips (metrics_n); n_closed is the freeze count")
    elif po is not None and not po_err:
        row["metrics_reason"] = "no main_pipeline closed trades in paper_outcomes"
    else:
        row["metrics_reason"] = f"paper_outcomes unavailable: {po_err}" if po_err else "paper_outcomes unavailable"
    return row


def _sleeve_rows_from_outcomes(po: Mapping[str, Any], family: str) -> List[Dict[str, Any]]:
    return [s for s in (po.get("strategies") or []) if isinstance(s, Mapping)
            and s.get("family") == family and s.get("strategy_id")]


def _module_rows(po: Optional[Mapping[str, Any]], po_err: Optional[str],
                 planned: Optional[Mapping[str, Optional[str]]] = None,
                 m1: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """Module sleeves from the ledger, plus every sleeve the module-sleeve step
    planned (``planned``: ``{strategy_id: skip_reason}``) that has no ledger row
    yet, so a newly registered signal module appears before its first fill.

    M1 blinding (operator answer 5): ``paper_outcomes`` was loaded with
    ``blind_m1=True``, so until M1's read is frozen every rate metric and the
    excess over the control cover only trips entered by the cutoff
    (``basis`` / ``as_of_cutoff``; ``metrics_n`` counts them). ``n_closed`` is
    every closed round trip (a count, never an outcome). ``m1_trips`` /
    ``m1_verdict`` come from the ``m1`` block (counts before the freeze, the
    frozen verdict after)."""
    if po is None or po_err:
        return []
    blind = po.get("m1_blinding") if isinstance(po.get("m1_blinding"), Mapping) else None
    m1_trips, m1_verdicts = _m1_row_index(m1)
    min_n = _count((po.get("min_n") or {}).get("sharpe"))
    excess_by_sid: Dict[str, Mapping[str, Any]] = {}
    for m in po.get("modules") or []:
        sl = (m or {}).get("sleeve") if isinstance(m, Mapping) else None
        if isinstance(sl, Mapping) and sl.get("strategy_id"):
            excess_by_sid[str(sl["strategy_id"])] = sl
    rows = []
    ledger_rows = {str(st["strategy_id"]): st for st in _sleeve_rows_from_outcomes(po, "module_sleeve")}
    for sid in sorted(set(ledger_rows) | set(planned or {})):
        st = ledger_rows.get(sid)
        row = _blank_row(sid, "module_sleeve", "modules", "main")
        if st is not None:
            total = _count(st.get("n_closed_total"))
            row["n_closed"] = total if total is not None else _count(st.get("n_closed"))
            row["n_open"] = _count(st.get("n_open"))
        else:
            # paper_outcomes lists every strategy with a closed OR open position, so a
            # planned sleeve missing from it has none of either (a real zero).
            row["n_closed"], row["n_open"] = 0, 0
        _apply_metrics(row, st)
        if st is None:
            skip = (planned or {}).get(sid)
            row["metrics_reason"] = "no closed trades yet" + (f"; latest session: {skip}" if skip else "")
        _trade_progress(row, min_n, "min_n.sharpe (paper_outcomes' minimum n for sharpe_proxy; "
                                    "not a pre-registered sample size)")
        blinded = bool(blind and blind.get("blinded"))
        row["basis"] = (st or {}).get("basis") or ((blind or {}).get("basis") if blind else None)
        row["as_of_cutoff"] = (blind or {}).get("as_of_cutoff") if blinded else None
        row["n_withheld"] = _count((st or {}).get("n_withheld")) if blinded else None
        row["m1_trips"] = m1_trips.get(sid)
        v = m1_verdicts.get(sid)
        row["m1_verdict"] = (v or {}).get("verdict")
        row["m1_verdict_reason"] = (v or {}).get("verdict_reason")
        if blinded:
            row["metrics_reason"] = _join(row["metrics_reason"], (blind or {}).get("note"))
        if sid == CONTROL_MODULE_ID:
            row["status"] = "control"
            row["status_reason"] = "the seeded random-entry control every module sleeve is compared with"
            row["control"]["reason"] = "this row is the control"
        else:
            sl = excess_by_sid.get(sid)
            row["control"] = {
                "sleeve_id": CONTROL_MODULE_ID,
                "excess_pct": _fin((sl or {}).get("excess_vs_control_pct")),
                "reason": (sl or {}).get("reason") if sl is not None else "no module comparison row in paper_outcomes",
            }
            if row["m1_verdict"]:
                row["status"] = "decided"
                row["status_reason"] = "M1's read is frozen (report only; nothing was adopted)"
                row["verdict"], row["verdict_reason"] = row["m1_verdict"], row["m1_verdict_reason"]
            elif blinded:
                # sharpe_proxy is measured on the already-seen trips only: "ready" counts those.
                seen_n, need = row["metrics_n"], row["n_needed"]
                if seen_n is not None and need and seen_n >= need:
                    row["status"] = "ready"
                    row["status_reason"] = (f"min_n.sharpe reached on trips entered on or before {row['as_of_cutoff']} "
                                            "(already seen): sharpe_proxy is measurable (not a read point)")
                else:
                    row["status_reason"] = ("M1 collecting: figures cover trips entered on or before "
                                            f"{row['as_of_cutoff']} only (already seen); see the M1 block")
            elif row["progress"] is not None and row["progress"] >= 1.0:
                row["status"] = "ready"
                row["status_reason"] = "min_n.sharpe reached: sharpe_proxy is measurable (not a read point)"
        rows.append(row)
    return rows


def _m1_row_index(m1: Optional[Mapping[str, Any]]) -> Tuple[Dict[str, Optional[int]], Dict[str, Mapping[str, Any]]]:
    """``({strategy_id: trips}, {strategy_id: verdict row})`` from the ``m1`` block."""
    trips: Dict[str, Optional[int]] = {}
    verdicts: Dict[str, Mapping[str, Any]] = {}
    if not isinstance(m1, Mapping):
        return trips, verdicts
    prog = m1.get("progress") if isinstance(m1.get("progress"), Mapping) else {}
    for sl in prog.get("sleeves") or []:
        if isinstance(sl, Mapping) and sl.get("strategy_id"):
            trips[str(sl["strategy_id"])] = _count(sl.get("n"))
    for v in m1.get("verdicts") or []:
        if isinstance(v, Mapping) and v.get("strategy_id"):
            verdicts[str(v["strategy_id"])] = v
            trips.setdefault(str(v["strategy_id"]), _count(v.get("n")))
    return trips, verdicts


def _other_rows(po: Optional[Mapping[str, Any]], po_err: Optional[str]) -> List[Dict[str, Any]]:
    """Every paper strategy no family claims (paper_outcomes' ``family == "other"``),
    except operator and untagged trades: a new kind of strategy is shown, never
    dropped. Group = the id's prefix before the first "/"."""
    if po is None or po_err:
        return []
    min_n = _count((po.get("min_n") or {}).get("sharpe"))
    rows = []
    for st in _sleeve_rows_from_outcomes(po, "other"):
        sid = str(st["strategy_id"])
        if sid.strip().lower() in _NOT_EXPERIMENTS:
            continue
        group = sid.split("/", 1)[0] if "/" in sid else "other"
        row = _blank_row(sid, "other", group, "main")
        row["n_closed"] = _count(st.get("n_closed"))
        row["n_open"] = _count(st.get("n_open"))
        _apply_metrics(row, st)
        _trade_progress(row, min_n, "min_n.sharpe (paper_outcomes' minimum n for sharpe_proxy; "
                                    "not a pre-registered sample size)")
        row["control"]["reason"] = "no control sleeve registered for this strategy family"
        if row["progress"] is not None and row["progress"] >= 1.0:
            row["status"] = "ready"
            row["status_reason"] = "min_n.sharpe reached: sharpe_proxy is measurable (not a read point)"
        rows.append(row)
    return rows


def _families(rows: List[Mapping[str, Any]]) -> List[Dict[str, str]]:
    """``FAMILY_META`` in order, plus any family a row carries that it does not
    name (label = id), so the UI can always place every row."""
    out = [{"id": f, "label": label, "short": short} for f, label, short in FAMILY_META]
    known = {f for f, _, _ in FAMILY_META}
    for r in rows:
        fam = str(r.get("family") or "")
        if fam and fam not in known:
            known.add(fam)
            out.append({"id": fam, "label": fam, "short": fam})
    return out


def _forward_rows(po: Optional[Mapping[str, Any]], po_err: Optional[str],
                  ft: Optional[Mapping[str, Any]], ft_err: Optional[str]) -> List[Dict[str, Any]]:
    po_ok = po is not None and not po_err
    stats = {str(s["strategy_id"]): s for s in _sleeve_rows_from_outcomes(po, "forward_test")} if po_ok else {}
    ft_rows = {str(r.get("strategy_id")): r for r in ((ft or {}).get("sleeves") or [])
               if isinstance(r, Mapping) and r.get("strategy_id")} if ft is not None and not ft_err else {}
    min_n = _count(((po or {}).get("min_n") or {}).get("sharpe")) if po_ok else None
    ledger_error = (ft or {}).get("ledger_error") if ft_rows else None
    rows = []
    for sid in sorted(set(stats) | set(ft_rows)):
        st, fr = stats.get(sid), ft_rows.get(sid)
        group = (fr or {}).get("strategy") or "forward_tests"
        row = _blank_row(sid, "forward_test", str(group), "main")
        if st is not None:
            row["n_closed"], row["n_open"] = _count(st.get("n_closed")), _count(st.get("n_open"))
        elif po_ok:  # a real 0 closed: the ledger has no row for this sleeve; open is unknown
            row["n_closed"] = 0
            held = _fin(fr.get("held_qty")) if fr is not None and not ledger_error else None
            row["n_open"] = None if held is None else (1 if abs(held) > 1e-9 else 0)
        elif fr is not None and not ledger_error:
            row["n_closed"] = _count(fr.get("closed_trades"))
            held = _fin(fr.get("held_qty"))
            row["n_open"] = None if held is None else (1 if abs(held) > 1e-9 else 0)
        _apply_metrics(row, st)
        if st is None:
            row["metrics_reason"] = ("no closed trades yet" if po_ok
                                     else f"paper_outcomes unavailable: {po_err}")
        _trade_progress(row, min_n, "min_n.sharpe (paper_outcomes' minimum n for sharpe_proxy; "
                                    "not a pre-registered sample size)")
        row["control"]["reason"] = "forward-test sleeves are compared with their backtest, not a control sleeve"
        if row["progress"] is not None and row["progress"] >= 1.0:
            row["status"] = "ready"
            row["status_reason"] = "min_n.sharpe reached: sharpe_proxy is measurable (not a read point)"
        if row["n_closed"] is None:
            row["status"], row["status_reason"] = "unavailable", ledger_error or "paper ledger unavailable"
        rows.append(row)
    return rows


def _study_index(rs: Optional[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    return {str(c.get("study_id")): c for c in ((rs or {}).get("studies") or [])
            if isinstance(c, Mapping) and c.get("study_id")}


def _promotion_index(pr: Optional[Mapping[str, Any]]) -> Dict[Tuple[str, str], Mapping[str, Any]]:
    """(study, arm) -> the newest applied / rolled_back promotion row (rows are newest first)."""
    out: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    for r in (pr or {}).get("rows") or []:
        if not isinstance(r, Mapping) or r.get("status") not in ("applied", "rolled_back"):
            continue
        key = (str(r.get("study_id")), str(r.get("arm")))
        out.setdefault(key, r)
    return out


def _arm_eta(row: Dict[str, Any], card: Optional[Mapping[str, Any]], arm: str) -> None:
    """n_needed / n_unit / eta from the study card's ``sample_eta`` (arm row). Progress
    stays null: an arm's planned n counts entries, legs or sessions, never trades."""
    eta = (card or {}).get("sample_eta") if card else None
    if not isinstance(eta, Mapping):
        row["eta_reason"] = "study sample_eta unavailable"
        return
    arm_row = (eta.get("arms") or {}).get(arm) if isinstance(eta.get("arms"), Mapping) else None
    if not isinstance(arm_row, Mapping):
        row["eta_reason"] = f"no sample_eta row for arm {arm}"
        return
    row["n_unit"] = _ETA_UNIT.get(str(arm_row.get("unit") or eta.get("unit")), None)
    planned = _count(arm_row.get("planned_n"))
    if planned is not None and planned > 0:
        row["n_needed"] = planned
        row["n_needed_basis"] = f"sample_eta.{eta.get('planned_n_field') or 'planned_n'} (pre-registered)"
    row["eta_date"] = arm_row.get("eta_date")
    row["eta_reason"] = "reached" if arm_row.get("reached") else arm_row.get("eta_unavailable_reason")


def _apply_study_state(row: Dict[str, Any], card: Optional[Mapping[str, Any]], study_id: str, arm: str,
                       promos: Mapping[Tuple[str, str], Mapping[str, Any]], now: datetime) -> bool:
    """Status / verdict / control from the study card and the promotions; returns
    True when the study's read is frozen (rate metrics may be shown)."""
    if card is None:
        row["status"], row["status_reason"] = "unavailable", f"study {study_id!r} not in the rule-study cards"
        row["control"]["reason"] = "study card unavailable"
        return False
    row["doc_path"] = card.get("doc_path")
    pre = card.get("preregistered") if isinstance(card.get("preregistered"), Mapping) else {}
    control_arm = pre.get("control_arm")
    frozen = card.get("read_state") == "frozen" and isinstance(card.get("frozen_read"), Mapping)
    if frozen:
        res = ((card["frozen_read"].get("results") or {}).get(arm)
               if isinstance(card["frozen_read"].get("results"), Mapping) else None)
        if isinstance(res, Mapping):
            row["verdict"] = res.get("verdict")
            row["verdict_reason"] = res.get("verdict_reason")
    prefix = SHADOW_PREFIX if row["family"] == "shadow_arm" else RULE_ARM_PREFIX
    if control_arm and arm != control_arm:
        row["control"] = {"sleeve_id": f"{prefix}{study_id}/{control_arm}", "excess_pct": None,
                          "reason": ("arm comparison is in the study's frozen read (Rule Tests)" if frozen
                                     else f"arm comparison {NO_PEEK}")}
    elif control_arm:
        row["control"]["reason"] = "this row is the control"
    else:
        row["control"]["reason"] = "study has no control arm registered"

    starts = _parse_ts(pre.get("starts_at"))
    promo = promos.get((study_id, arm))
    read_state = card.get("read_state")
    if control_arm and arm == control_arm:
        row["status"], row["status_reason"] = "control", f"the study's control arm ({arm})"
    elif promo is not None:
        row["status"] = "adopted" if promo.get("status") == "applied" else "rolled_back"
        row["status_reason"] = _join(f"promotion #{promo.get('id')}: {promo.get('key')} "
                                     f"{promo.get('value_before')} -> {promo.get('value_after')}",
                                     promo.get("reason"))
    elif starts is not None and starts > now.astimezone(timezone.utc):
        row["status"], row["status_reason"] = "not_started", f"study starts {starts.isoformat()}"
    elif frozen and row["verdict"] is not None:
        row["status"], row["status_reason"] = "decided", card.get("read_state_detail")
    elif read_state in _READY_READ_STATES:
        row["status"], row["status_reason"] = "ready", card.get("read_state_detail")
    elif read_state in _UNAVAILABLE_READ_STATES:
        row["status"], row["status_reason"] = "unavailable", card.get("read_state_detail")
    else:
        row["status"] = "collecting"
        row["status_reason"] = card.get("pause_reason") if card.get("paused") else None
    return frozen


def _rule_arm_rows(po: Optional[Mapping[str, Any]], po_err: Optional[str],
                   cards: Mapping[str, Mapping[str, Any]], rs_err: Optional[str],
                   promos: Mapping[Tuple[str, str], Mapping[str, Any]], now: datetime,
                   planned: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Rule-arm sleeves from the ledger, plus every sleeve the study registry plans
    (``planned``: sleeve ids from ``_load_rule_arm_registry``) with no ledger row yet,
    so a new entry study's arms appear before their first fill."""
    if po is None or po_err:
        return []
    rows = []
    ledger_rows = {str(st["strategy_id"]): st for st in _sleeve_rows_from_outcomes(po, "rule_arm")}
    for sid in sorted(set(ledger_rows) | set(planned or [])):
        # Not in paper_outcomes = no closed and no open position (a real zero).
        st = ledger_rows.get(sid) or {"strategy_id": sid, "n_closed": 0, "n_open": 0}
        parsed = _parse_arm_id(sid, RULE_ARM_PREFIX)
        study_id, arm = parsed if parsed else (None, None)
        row = _blank_row(sid, "rule_arm", study_id, "main")
        row["n_closed"], row["n_open"] = _count(st.get("n_closed")), _count(st.get("n_open"))
        row["metrics_n"] = row["n_closed"]
        if parsed is None:
            row["status"], row["status_reason"] = "unavailable", "unparseable rule-arm id"
            rows.append(row)
            continue
        card = cards.get(study_id)
        _arm_eta(row, card, arm)
        frozen = _apply_study_state(row, card, study_id, arm, promos, now)
        if card is None and rs_err:
            row["status_reason"] = f"rule studies unavailable: {rs_err}"
        if frozen:
            _apply_metrics(row, st)
        else:
            row["metrics_reason"] = f"rate metrics {NO_PEEK}"
        rows.append(row)
    return rows


def _shadow_rows(cards: Mapping[str, Mapping[str, Any]],
                 promos: Mapping[Tuple[str, str], Mapping[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    rows = []
    for study_id, card in sorted(cards.items()):
        pre = card.get("preregistered") if isinstance(card.get("preregistered"), Mapping) else {}
        arms = list((pre.get("arms") or {}).keys()) if isinstance(pre.get("arms"), Mapping) else []
        if not arms and isinstance((card.get("sample_eta") or {}).get("arms"), Mapping):
            arms = list(card["sample_eta"]["arms"].keys())
        progress = card.get("progress") if isinstance(card.get("progress"), Mapping) else {}
        per_arm = progress.get("legs_per_arm") if isinstance(progress.get("legs_per_arm"), Mapping) else None
        for arm in sorted(str(a) for a in arms):
            row = _blank_row(f"{SHADOW_PREFIX}{study_id}/{arm}", "shadow_arm", study_id, "shadow")
            counts = per_arm.get(arm) if per_arm is not None else None
            if isinstance(counts, Mapping):
                row["n_closed"] = _count(counts.get("closed"))
                row["n_open"] = _count(counts.get("open"))
            _arm_eta(row, card, arm)
            _apply_study_state(row, card, study_id, arm, promos, now)
            row["metrics_reason"] = ("shadow legs are zero-capital virtual legs: per-arm outcomes are only "
                                     f"in the study's frozen read; before it they are {NO_PEEK}")
            if per_arm is None and row["status"] not in ("control", "adopted", "rolled_back"):
                row["status_reason"] = _join(row["status_reason"], "shadow leg counts unreadable")
            rows.append(row)
    return rows


def _load_lab_registry() -> Dict[str, Any]:
    """Every pre-registered lab arm that could get paper cash
    (``execution/lab_registry.py``, which mirrors docs/experiments/l<N>_*.md;
    stdlib only). ``{"sleeves": [PlannedSleeve as dict, ...]}``."""
    from execution import lab_registry as _lr

    return {"sleeves": _lr.planned_sleeve_dicts()}


def _lab_rows(lab: Optional[Mapping[str, Any]], min_stats: Optional[int],
              registry: Optional[Mapping[str, Any]] = None,
              now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Lab arms: every pre-registered arm (the lab registry) plus any id the lab
    ledger holds that the registry does not know (shown, never dropped).

    Counts come from the lab ledger. Before the lab starts nothing can have
    traded, so an arm with no ledger row is a real 0; once it has started and
    the ledger cannot be read, the counts are unknown (None, with the reason).
    No-peeking: no rate metrics until the group's pre-registered read."""
    lab = lab or {}
    status = lab.get("status") or {}
    store_open = bool(lab.get("store_open"))
    stats = lab.get("stats") or {}
    opened = lab.get("open") or {}
    planned = {str(p.get("sleeve_id")): p for p in ((registry or {}).get("sleeves") or [])
               if isinstance(p, Mapping) and p.get("sleeve_id")}
    ledger_ids = set(lab.get("ids") or []) | set(stats) | set(opened) if store_open else set()
    if not planned and not store_open:
        return []
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    not_started = status.get("started") is False
    rows = []
    for sid in sorted(set(planned) | ledger_ids):
        p = planned.get(sid)
        parts = sid[len(LAB_PREFIX):].split("/")
        group = (p or {}).get("group") or (parts[0] if parts and parts[0] else None)
        row = _blank_row(sid, "lab", group, "lab")
        row["doc_path"] = _doc_exists(str((p or {}).get("doc_path") or LAB_DOC_PATH))
        if store_open:
            st = stats.get(sid) or {}
            row["n_closed"] = _count(st.get("n")) if st else 0
            row["n_open"] = _count(opened.get(sid, 0))
        elif not_started:
            row["n_closed"], row["n_open"] = 0, 0  # the lab has not started: nothing has traded
        else:
            row["n_closed"] = row["n_open"] = None
        row["n_unit"] = "trades"
        # no-peeking rule (lab_README.md): counts only until the group's pre-registered read
        row["metrics_n"] = None
        row["metrics_reason"] = LAB_NO_PEEK
        traded = bool(row["n_closed"]) or bool(row["n_open"])
        if p is None:
            row["eta_reason"] = "not in the lab registry (execution/lab_registry.py)"
            row["control"]["reason"] = "not in the lab registry: no registered control"
            if group == LAB_CONTROL_GROUP:
                row["status"], row["status_reason"] = "control", "a lab control arm"
                row["control"]["reason"] = "this row is the control"
            elif not_started:
                row["status"], row["status_reason"] = "not_started", f"lab starts {status.get('start_date')}"
        else:
            _apply_lab_registry(row, p, today, traded, not_started, status)
        if row["n_closed"] is None and not store_open and not not_started:
            row["status"] = "unavailable"
            row["status_reason"] = status.get("reason") or "lab ledger unreadable"
        rows.append(row)
    return rows


def _apply_lab_registry(row: Dict[str, Any], p: Mapping[str, Any], today: Any, traded: bool,
                        not_started: bool, status: Mapping[str, Any]) -> None:
    """Fill a lab row from its registry entry: study, control, next read, status."""
    from execution.lab_registry import DATES_MOVE_RULE, ROLE_CONTROL

    study = p.get("study_id")
    control = p.get("primary_control")
    if p.get("role") == ROLE_CONTROL and control is None:
        users = ", ".join(p.get("used_by") or []) if not study else study
        row["control"]["reason"] = "this row is the control" + (f" (for {users})" if users else "")
    else:
        row["control"] = {"sleeve_id": control, "excess_pct": None,
                          "reason": f"{study} reads d_t against {control}; {NO_PEEK}"}
    reads = [(k, d) for k, d in (("fidelity read", p.get("fidelity_read")), ("edge read", p.get("edge_read")))
             if d]
    upcoming = [(k, d) for k, d in reads if datetime.fromisoformat(d).date() >= today]
    if upcoming:
        kind, d = upcoming[0]
        row["eta_date"] = d
        row["eta_reason"] = f"{study} {kind} (planned; {DATES_MOVE_RULE[0].lower()}{DATES_MOVE_RULE[1:]})"
    elif reads:
        row["eta_reason"] = f"{study}: every planned read date has passed"
    elif p.get("start_rule"):
        row["eta_reason"] = f"{study} {p['start_rule']} (the dates are set when it is decided)"
    else:
        row["eta_reason"] = ("a shared control: it has no read of its own" if not study
                             else f"{study} plans no paper read")
    start = p.get("planned_start")
    if p.get("needs_operator_ok"):
        row["status"], row["status_reason"] = "not_started", f"{study}: {p['needs_operator_ok']}"
    elif traded:
        row["status"] = "control" if p.get("role") == ROLE_CONTROL and control is None else "collecting"
    elif not_started or (start and datetime.fromisoformat(start).date() > today):
        cond = p.get("paper_condition")
        row["status"] = "not_started"
        row["status_reason"] = (f"{study} {p['start_rule']}, {cond}" if study and not start and p.get("start_rule")
                                else f"{study}: paper from {start} {cond}" if study and cond and cond.startswith(("if", "only"))
                                else f"{study}: {cond}" if study and cond
                                else f"paper from {start}" + (f" ({status.get('reason')})" if status.get("reason") else ""))
    elif p.get("role") == ROLE_CONTROL and control is None:
        row["status"], row["status_reason"] = "control", "a lab control arm"
    elif row["n_closed"] == 0 and row["n_open"] == 0:
        # The lab is running and this arm has never traded: it collects nothing yet (an undecided
        # group, one whose first fill day is still ahead, or one its gate keeps out).
        cond = p.get("paper_condition")
        row["status"] = "not_started"
        row["status_reason"] = (f"{study} {p['start_rule']}" + (f", {cond}" if cond else "")
                                if not start and p.get("start_rule")
                                else f"{study}: {p.get('arm')} has no paper trade yet; paper from {start}" + (f" {cond}" if cond else ""))


def _ledgers(po_err: Optional[str], lab: Optional[Mapping[str, Any]], lab_err: Optional[str],
             rs: Optional[Mapping[str, Any]], rs_err: Optional[str],
             sleeves: Optional[Mapping[str, Any]] = None, sleeves_err: Optional[str] = None) -> Dict[str, Any]:
    main = {"available": po_err is None, "reason": po_err}
    if lab is None:
        lab_block: Dict[str, Any] = {"available": False, "reason": lab_err or "lab ledger unavailable",
                                     "started": None, "start_date": None, "arm_cash": _budget("lab")}
    else:
        st = lab.get("status") or {}
        traded = bool(lab.get("stats") or lab.get("open"))
        reason = st.get("reason")
        if st.get("available") and (not lab.get("store_open") or not traded or st.get("started") is False):
            reason = LAB_NOT_RUNNING
        lab_block = {"available": bool(st.get("available")), "reason": reason,
                     "started": st.get("started"), "start_date": st.get("start_date"),
                     "arm_cash": _fin(st.get("arm_cash"))}
    shadow_err = rs_err or ((rs or {}).get("error") if rs is not None else "rule studies unavailable")
    shadow = {"available": shadow_err is None, "reason": shadow_err}
    return {"main": main, "lab": lab_block, "shadow": shadow, "sleeves": _sleeves_block(sleeves, sleeves_err)}


#: Sleeve families whose rows can span the main and paper-sleeves ledgers.
_SLEEVE_FAMILIES = ("module_sleeve", "forward_test", "rule_arm")


def _sleeves_block(st: Optional[Mapping[str, Any]], err: Optional[str]) -> Dict[str, Any]:
    """The paper-sleeves ledger (``execution/paper_sleeves_ledger.py``): switch
    date, the switch marker's instant once recorded (the honest switch time)
    and availability. Database-only status; no equity (aggregate only)."""
    if st is None:
        return {"available": False, "reason": err or "paper-sleeves ledger status unavailable",
                "switch_date": None, "switched": None, "switched_at_utc": None}
    marker = st.get("switch_marker") if isinstance(st.get("switch_marker"), Mapping) else None
    available, reason = bool(st.get("available")), st.get("reason")
    # Once the switch is in effect (date reached or marker recorded) a missing
    # sleeves database or a failed read means pooled sleeve figures undercount:
    # the ledger is unavailable, not healthy. Before the switch a missing
    # database is normal.
    if available and (st.get("switch_date_reached") or marker):
        ledger = st.get("sleeves_ledger")
        errors = [str(e) for e in (st.get("errors") or [])]
        # Sleeves-database read errors first: a failed read leaves ``ledger``
        # None, which is "unreadable", not "not created". A main-database
        # error is not a sleeves-ledger fault and is not reported as one.
        s_errors = [e for e in errors if e.startswith("sleeves database")]
        if s_errors:
            available, reason = False, "paper-sleeves ledger unreadable after the switch: " + "; ".join(s_errors)[:200]
        elif not isinstance(ledger, Mapping) or ledger.get("created") is False:
            available, reason = False, "paper-sleeves ledger not created after the switch"
        elif errors:
            available, reason = False, "paper-sleeves status read errors after the switch: " + "; ".join(errors)[:200]
    return {"available": available, "reason": reason,
            "switch_date": st.get("switch_date"),
            "switched": bool(marker) if st.get("entries_moved") is not None or marker else None,
            "switched_at_utc": (marker or {}).get("switched_at_utc")}


def _tag_sleeve_ledgers(rows: List[Dict[str, Any]], by_sid: Mapping[str, Mapping[str, Any]]) -> None:
    """Each sleeve row's ``ledger`` ("main", "sleeves" or "main+sleeves", from
    the ledgers its paper rows are on) and ``legacy_open_on_main`` (its
    positions still open on main while it also has rows on the sleeves
    ledger). Rows with no paper rows keep "main"."""
    for row in rows:
        if row.get("family") not in _SLEEVE_FAMILIES:
            continue
        st = by_sid.get(str(row.get("sleeve_id")))
        ledgers = [str(x) for x in (st or {}).get("ledgers") or []] if st else []
        if not ledgers:
            continue
        row["ledger"] = "+".join(ledgers)
        if "sleeves" in ledgers:
            n = (st or {}).get("n_open_main")
            row["legacy_open_on_main"] = int(n) if isinstance(n, int) and not isinstance(n, bool) else None


def _track_record(freeze: Optional[Mapping[str, Any]], freeze_err: Optional[str]) -> Dict[str, Any]:
    """From the readiness freeze block ONLY: no sleeve/shadow/rule-arm/lab number enters it."""
    if freeze is not None and freeze.get("available"):
        return {"closed": _count(freeze.get("closed_pipeline_trades")),
                "target": _count(freeze.get("target_trades")),
                "kelly_pace": freeze.get("kelly_pace"), "reason": None}
    return {"closed": None, "target": None, "kelly_pace": None,
            "reason": (freeze or {}).get("reason") or freeze_err or "readiness unavailable"}


def build_experiments(payloads: Mapping[str, Any], errors: Mapping[str, Optional[str]],
                      now: Optional[datetime] = None) -> Dict[str, Any]:
    """Compose the C-5 list payload from already-loaded source payloads.

    ``payloads[name]`` is a source's payload (None when it failed) and
    ``errors[name]`` its failure reason (None when it loaded). Pure: no I/O."""
    now = now or datetime.now(timezone.utc)
    po = payloads.get("paper_outcomes")
    po_err = errors.get("paper_outcomes") or ((po or {}).get("error") if po is not None else "not loaded")
    rd = payloads.get("readiness")
    freeze = rd.get("freeze") if isinstance(rd, Mapping) and isinstance(rd.get("freeze"), Mapping) else None
    freeze_err = errors.get("readiness") or (None if freeze is not None else "readiness has no freeze block")
    ft = payloads.get("forward_tests")
    ft_err = errors.get("forward_tests") or (None if ft is not None else "not loaded")
    rs = payloads.get("rule_studies")
    rs_err = errors.get("rule_studies") or (None if rs is not None else "not loaded")
    cards = _study_index(rs) if not rs_err else {}
    pr = payloads.get("promotions")
    promos = _promotion_index(pr) if pr is not None and not errors.get("promotions") else {}
    lab = payloads.get("lab")
    lab_err = errors.get("lab")
    min_stats = _count(((po or {}).get("min_n") or {}).get("stats")) if po is not None else None
    if min_stats is None:
        try:
            from pilots.paper_outcomes import MIN_N

            min_stats = int(MIN_N["stats"])
        except Exception:  # noqa: BLE001
            min_stats = None

    by_sid = ({str(s["strategy_id"]): s for s in (po.get("strategies") or [])
               if isinstance(s, Mapping) and s.get("strategy_id")} if po is not None and not po_err else {})

    mt = payloads.get("module_sleeve_targets")
    planned_modules = (mt or {}).get("sleeves") if isinstance(mt, Mapping) else None
    ra = payloads.get("rule_arm_registry")
    planned_arms = [str(a["sleeve_id"]) for a in ((ra or {}).get("arms") or [])
                    if isinstance(a, Mapping) and a.get("sleeve_id")] if isinstance(ra, Mapping) else None

    m1_block = payloads.get("m1") if isinstance(payloads.get("m1"), Mapping) else None
    if m1_block is None:
        m1_block = _m1_unavailable(errors.get("m1") or "not loaded")

    rows: List[Dict[str, Any]] = []
    builders: List[Tuple[str, Callable[[], List[Dict[str, Any]]]]] = [
        ("main_pipeline", lambda: [_main_row(po, po_err, freeze, freeze_err, by_sid)]),
        ("module_sleeve", lambda: _module_rows(po, po_err, planned_modules, m1_block)),
        ("forward_test", lambda: _forward_rows(po, po_err, ft, ft_err)),
        ("rule_arm", lambda: _rule_arm_rows(po, po_err, cards, rs_err, promos, now, planned_arms)),
        ("shadow_arm", lambda: _shadow_rows(cards, promos, now)),
        ("lab", lambda: _lab_rows(lab, min_stats, payloads.get("lab_registry"), now)),
        ("other", lambda: _other_rows(po, po_err)),
    ]
    family_errors: Dict[str, str] = {}
    for family, build in builders:
        try:
            rows.extend(build())
        except Exception as exc:  # noqa: BLE001 -- one family's failure never blanks the rest
            logger.warning("experiments: %s rows failed: %s", family, exc)
            family_errors[family] = _err(exc)
    rows.sort(key=lambda r: (_FAMILY_ORDER.get(r["family"], 99), r["sleeve_id"]))
    try:
        _tag_sleeve_ledgers(rows, by_sid)
    except Exception as exc:  # noqa: BLE001 -- the rows keep "main"
        logger.warning("experiments: sleeve ledger tags failed: %s", exc)

    sources = {name: _source(errors.get(name) is None and payloads.get(name) is not None, errors.get(name))
               for name in ("paper_outcomes", "readiness", "forward_tests", "rule_studies", "promotions", "lab",
                            "module_sleeve_targets", "rule_arm_registry", "lab_registry", "m1")}
    # A payload that loaded but reports its own error is not ok either.
    if po is not None and po.get("error"):
        sources["paper_outcomes"] = _source(False, str(po["error"]))
    if freeze is not None and not freeze.get("available"):
        sources["readiness"] = _source(False, freeze.get("reason"))
    if ft is not None and ft.get("ledger_error"):
        sources["forward_tests"] = _source(False, str(ft["ledger_error"]))
    if rs is not None and rs.get("error"):
        sources["rule_studies"] = _source(False, str(rs["error"]))
    if pr is not None and pr.get("error"):
        sources["promotions"] = _source(False, str(pr["error"]))
    for family, msg in family_errors.items():
        sources[f"rows:{family}"] = _source(False, msg)

    return _json_safe({
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "basis_note": BASIS_NOTE,
        "track_record": _track_record(freeze, freeze_err),
        "ledgers": _ledgers(po_err, lab, lab_err, rs, rs_err, payloads.get("sleeves_ledger"),
                            errors.get("sleeves_ledger")),
        "families": _families(rows),
        "rows": rows,
        "sources": sources,
        "m1": m1_block,
    })


def _empty(reason: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    return {
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "basis_note": BASIS_NOTE,
        "track_record": {"closed": None, "target": None, "kelly_pace": None, "reason": reason},
        "ledgers": {"main": {"available": False, "reason": reason},
                    "lab": {"available": False, "reason": reason, "started": None, "start_date": None,
                            "arm_cash": None},
                    "shadow": {"available": False, "reason": reason},
                    "sleeves": _sleeves_block(None, reason)},
        "families": _families([]),
        "rows": [],
        "sources": {},
        "m1": _m1_unavailable(reason),
        "error": reason,
    }


def compute_experiments(*, db_url: Optional[str] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The ``GET /strategy/experiments`` payload (contract C-5). ``db_url`` (the main
    paper ledger) and ``now`` are test injection. Never raises, never writes."""
    try:
        now = now or datetime.now(timezone.utc)
        loaders: Dict[str, Callable[[], Any]] = {
            "paper_outcomes": lambda: _load_paper_outcomes(db_url),
            "readiness": _load_readiness,
            "forward_tests": lambda: _load_forward_tests(db_url),
            "rule_studies": _load_rule_studies,
            "promotions": _load_promotions,
            "lab": lambda: _load_lab(now),
            "module_sleeve_targets": _load_module_targets,
            "rule_arm_registry": _load_rule_arm_registry,
            "lab_registry": _load_lab_registry,
            "m1": lambda: _load_m1(db_url, now),
            "sleeves_ledger": lambda: _load_sleeves_ledger(now),
        }
        payloads: Dict[str, Any] = {}
        errors: Dict[str, Optional[str]] = {}
        for name, load in loaders.items():
            try:
                payloads[name] = load()
                errors[name] = None
            except Exception as exc:  # noqa: BLE001 -- each source degrades alone (CONSTRAINT #6)
                logger.warning("experiments: source %s failed: %s", name, exc)
                payloads[name] = None
                errors[name] = _err(exc)
        return build_experiments(payloads, errors, now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("compute_experiments failed: %s", exc)
        return _empty(f"experiments unavailable: {_err(exc)}", now)


# ---------------------------------------------------------------------------
# detail
# ---------------------------------------------------------------------------
def _closed_rows(engine: Any, sid: str) -> Tuple[List[Dict[str, Any]], bool]:
    """Every closed trade of ``sid`` (oldest first) by a strategy_id-filtered query;
    ``(rows, table_exists)``."""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    if not insp.has_table("paper_closed_trades"):
        return [], False
    cols = {c["name"] for c in insp.get_columns("paper_closed_trades")}
    extra = ", partial_close" if "partial_close" in cols else ""
    ctx = ", exit_context_json" if "exit_context_json" in cols else ""
    sql = ("SELECT trade_id, symbol, side, entry_ts, exit_ts, realized_pnl, realized_pnl_pct, close_reason"
           f"{ctx}{extra} FROM paper_closed_trades WHERE strategy_id = :sid "  # nosec B608 -- fixed column names
           "ORDER BY exit_ts ASC, trade_id ASC")
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(sql), {"sid": sid})]
        if rows:
            # Unresolved unverified closes (execution/model_trade_policy.py):
            # the detail's exclusion drops them. Unreadable markers are put on
            # every row; the caller discloses EXCLUSIONS_UNREADABLE.
            from execution.model_trade_policy import UnverifiedMarkersUnreadable, read_unverified_closes

            try:
                unverified = read_unverified_closes(conn, key="paper")
            except UnverifiedMarkersUnreadable:
                for r in rows:
                    r["unverified_markers_unreadable"] = True
                unverified = {}
            for r in rows:
                if r.get("trade_id") in unverified:
                    r["unverified_reason"] = unverified[r["trade_id"]]
        return rows, True


def _num_or_str(v: Any) -> Tuple[int, Any]:
    try:
        return (0, float(v))
    except (TypeError, ValueError):
        return (1, str(v))


def _has_any_rows(engine: Any, sid: str) -> bool:
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    with engine.connect() as conn:
        for table in ("paper_closed_trades", "paper_positions", "paper_orders"):
            if insp.has_table(table):
                sql = f"SELECT 1 FROM {table} WHERE strategy_id = :sid LIMIT 1"  # nosec B608 -- fixed names
                if conn.execute(text(sql), {"sid": sid}).first() is not None:
                    return True
    return False


def _partial_fills(engine: Any, sid: str) -> Dict[str, Any]:
    from sqlalchemy import inspect, text

    try:
        if not inspect(engine).has_table("paper_orders"):
            return {"orders": None, "partial": None, "reason": "no paper_orders table in this ledger yet"}
        with engine.connect() as conn:
            row = conn.execute(text(
                "SELECT COUNT(*), SUM(CASE WHEN LOWER(status) = 'partially_filled' THEN 1 ELSE 0 END) "
                "FROM paper_orders WHERE strategy_id = :sid"), {"sid": sid}).first()
        n = int(row[0] or 0) if row is not None else 0
        return {"orders": n, "partial": int(row[1] or 0) if row is not None else 0, "reason": None}
    except Exception as exc:  # noqa: BLE001
        return {"orders": None, "partial": None, "reason": f"paper_orders unreadable: {_err(exc)}"}


def _impact_shell(reason: Optional[str]) -> Dict[str, Any]:
    return {"bps": None, "bps_median": None, "adv_participation": None,
            "measured": None, "orders": None, "reason": reason}


def _impact(engine: Any, sid: str) -> Dict[str, Any]:
    """Impact bps and ADV participation over the sleeve's filled orders, from
    the stored fill contexts (``paper_orders.fill_context_json``;
    ``pilots/fill_impact.py``). Gaps are reasons, never 0."""
    from sqlalchemy import inspect, text

    from pilots.fill_impact import NO_COLUMN_REASON, summarize_fill_impact

    try:
        insp = inspect(engine)
        if not insp.has_table("paper_orders"):
            return _impact_shell("no paper_orders table in this ledger yet")
        if "fill_context_json" not in {c["name"] for c in insp.get_columns("paper_orders")}:
            return _impact_shell(NO_COLUMN_REASON)
        with engine.connect() as conn:
            rows = [tuple(r) for r in conn.execute(text(
                "SELECT fill_context_json, filled_qty, filled_avg_price FROM paper_orders "
                "WHERE strategy_id = :sid AND LOWER(status) IN ('filled', 'partially_filled')"),
                {"sid": sid})]
    except Exception as exc:  # noqa: BLE001
        return _impact_shell(f"paper_orders unreadable: {_err(exc)}")
    s = summarize_fill_impact(rows)
    return {"bps": s["impact_bps_weighted"], "bps_median": s["impact_bps_median"],
            "adv_participation": s["adv_participation_median"],
            "measured": s["impact_measured"], "orders": s["orders"], "reason": s["reason"]}


def _exit_session(raw: Any) -> Optional[str]:
    import json

    try:
        ctx = json.loads(raw) if isinstance(raw, str) and raw else None
    except (TypeError, ValueError):
        return None
    if not isinstance(ctx, dict):
        return None
    try:
        from pilots.paper_sessions import normalize_session

        return normalize_session(ctx.get("exit_session"))
    except Exception:  # noqa: BLE001
        return None


EXCLUSIONS_UNREADABLE = "Operator exclusions could not be read; excluded trades may be listed."


def _curve(rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """(curve, rows skipped for a null realized_pnl or a null exit ts)."""
    out, cum, skipped = [], 0.0, 0
    for r in rows:
        pnl = _fin(r.get("realized_pnl"))
        ts = _iso_ts(r.get("exit_ts"))
        if pnl is None or ts is None:
            skipped += 1
            continue
        cum += pnl
        out.append({"ts": ts, "cum_realized_pnl": cum})
    return out, skipped


def _downsample(curve: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[int]]:
    """``(curve, original_count_or_None)``: a curve above CURVE_MAX_POINTS keeps its
    first and last point and evenly spaced points between; shorter curves pass
    through untouched (``None``)."""
    n = len(curve)
    if n <= CURVE_MAX_POINTS:
        return curve, None
    last = CURVE_MAX_POINTS - 1
    idx = sorted({round(i * (n - 1) / last) for i in range(CURVE_MAX_POINTS)})
    return [curve[i] for i in idx], n


def _rule_arm_withheld(sid: str) -> Optional[str]:
    """None when the arm's study read is frozen; else the reason its outcomes are withheld
    (fails closed: an unreadable study is treated as not frozen)."""
    parsed = _parse_arm_id(sid, RULE_ARM_PREFIX)
    if parsed is None:
        return f"rule-arm outcomes {NO_PEEK} (unparseable rule-arm id)"
    try:
        rs = _load_rule_studies()
        card = _study_index(rs).get(parsed[0])
    except Exception as exc:  # noqa: BLE001
        return f"rule-arm outcomes {NO_PEEK} (rule studies unavailable: {_err(exc)})"
    if card is not None and card.get("read_state") == "frozen" and isinstance(card.get("frozen_read"), Mapping):
        return None
    return f"rule-arm outcomes {NO_PEEK}"


def _m1_detail_blinding(family: str) -> Optional[Dict[str, Any]]:
    """M1's blinding block for a module sleeve's detail (None for any other
    family). A failed state check fails closed: blinded."""
    if family != "module_sleeve":
        return None
    try:
        from execution.module_sleeve_study import blinding

        return blinding()
    except Exception as exc:  # noqa: BLE001 -- fail closed
        return {**_m1_unavailable(_err(exc))["blinding"]}


def _drop_withheld(sid: str, rows: List[Dict[str, Any]], blind: Mapping[str, Any]) -> Tuple[List[Dict[str, Any]], int]:
    """``(kept rows, withheld count)``: the closes M1 hides (entered after the cutoff)."""
    from execution.module_sleeve_study import withhold

    kept = [r for r in rows if not withhold(sid, r.get("entry_ts"), blind)]
    return kept, len(rows) - len(kept)


def _trade_view(r: Mapping[str, Any]) -> Dict[str, Any]:
    pc = r.get("partial_close")
    return {
        "symbol": r.get("symbol"),
        "entry_ts": _iso_ts(r.get("entry_ts")),
        "exit_ts": _iso_ts(r.get("exit_ts")),
        "realized_pnl_pct": _fin(r.get("realized_pnl_pct")),
        "realized_pnl": _fin(r.get("realized_pnl")),
        "close_reason": r.get("close_reason"),
        "partial_close": None if pc is None else bool(pc),
        "exit_session": _exit_session(r.get("exit_context_json")),
    }


def _detail_shell(sleeve_id: Any, ledger: Optional[str], reason: Optional[str], available: bool) -> Dict[str, Any]:
    return {
        "sleeve_id": sleeve_id, "ledger": ledger, "available": available, "reason": reason,
        "family": None, "control_sleeve_id": None,
        "trades": [], "equity_curve": [], "control_curve": [],
        "control_curve_reason": "no control sleeve for this family",
        "curve_basis": CURVE_BASIS, "curve_skipped": 0, "curve_downsampled": None,
        "partial_fills": {"orders": None, "partial": None, "reason": reason},
        "impact": _impact_shell(reason or "detail unavailable"),
        "independence": {"effective_n": None, "n": None, "reason": "independence is measured for main_pipeline only"},
        "backtest": {"sharpe": None, "win_rate": None, "reason": "backtest figures exist for forward-test sleeves only"},
    }


def _independence_reason(reasons: Any) -> Optional[str]:
    """``independence.reasons`` is a mapping (validation/cluster_bootstrap.py); a list is tolerated."""
    if isinstance(reasons, Mapping):
        vals = [str(v) for v in reasons.values() if v]
    elif isinstance(reasons, (list, tuple)):
        vals = [str(v) for v in reasons if v]
    else:
        return None
    return _join(*vals)


def _independence() -> Dict[str, Any]:
    try:
        rd = _load_readiness()
        freeze = rd.get("freeze") if isinstance(rd, Mapping) else None
        if not isinstance(freeze, Mapping) or not freeze.get("available"):
            return {"effective_n": None, "n": None,
                    "reason": (freeze or {}).get("reason") or "readiness freeze block unavailable"}
        quality = freeze.get("quality")
        ind = quality.get("independence") if isinstance(quality, Mapping) else None
        if not isinstance(quality, Mapping) or quality.get("error"):
            return {"effective_n": None, "n": None,
                    "reason": f"freeze quality unavailable: {(quality or {}).get('error')}"}
        if not isinstance(ind, Mapping) or ind.get("error"):
            return {"effective_n": None, "n": None,
                    "reason": f"independence unavailable: {(ind or {}).get('error')}"}
        return {"effective_n": _fin(ind.get("effective_n")), "n": _count(ind.get("n_trades")),
                "reason": _independence_reason(ind.get("reasons"))}
    except Exception as exc:  # noqa: BLE001
        return {"effective_n": None, "n": None, "reason": f"readiness unavailable: {_err(exc)}"}


def _backtest(sid: str, db_url: Optional[str]) -> Dict[str, Any]:
    try:
        po = _load_paper_outcomes(db_url)
        if po.get("error"):
            return {"sharpe": None, "win_rate": None, "reason": f"paper_outcomes unavailable: {po['error']}"}
        row = next((f for f in po.get("forward_tests") or [] if f.get("strategy_id") == sid), None)
        if row is None:
            return {"sharpe": None, "win_rate": None, "reason": "no closed trades for this sleeve in paper_outcomes yet"}
        return {"sharpe": _fin(row.get("backtest_sharpe")), "win_rate": _fin(row.get("backtest_win_rate")),
                "reason": row.get("reason")}
    except Exception as exc:  # noqa: BLE001
        return {"sharpe": None, "win_rate": None, "reason": f"paper_outcomes unavailable: {_err(exc)}"}


def _shadow_known(study_id: str, arm: str) -> bool:
    try:
        from execution import rule_studies as _rs

        return any(s.study_id == study_id and arm in s.arms for s in _rs.registered_studies())
    except Exception:  # noqa: BLE001
        return False


def _control_for(sid: str, family: str) -> Optional[str]:
    if family == "module_sleeve" and sid != CONTROL_MODULE_ID:
        return CONTROL_MODULE_ID
    return None


def compute_experiment_detail(sleeve_id: Any, *, db_url: Optional[str] = None) -> Dict[str, Any]:
    """The ``GET /strategy/experiments/detail`` payload. An unknown or non-experiment
    ``sleeve_id`` is ``available: false`` (never a 404). Never raises, never writes."""
    try:
        return _json_safe(_detail(sleeve_id, db_url))
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("experiment detail failed: %s", exc)
        return _detail_shell(sleeve_id if isinstance(sleeve_id, str) else None, None,
                             f"experiment detail unavailable: {_err(exc)}", False)


def _detail(sleeve_id: Any, db_url: Optional[str]) -> Dict[str, Any]:
    if not isinstance(sleeve_id, str) or not sleeve_id.strip() or len(sleeve_id) > _MAX_SLEEVE_ID_LEN:
        return _detail_shell(sleeve_id if isinstance(sleeve_id, str) else None, None,
                             "unknown sleeve_id", False)
    sid = sleeve_id.strip()
    family = _family_of(sid)
    if family not in FAMILIES:
        return _detail_shell(sid, None, "unknown sleeve_id (not an experiment sleeve)", False)

    if family == "shadow_arm":
        parsed = _parse_arm_id(sid, SHADOW_PREFIX)
        if parsed is None or not _shadow_known(*parsed):
            return _detail_shell(sid, "shadow", "unknown sleeve_id", False)
        out = _detail_shell(sid, "shadow", None, True)
        out["family"] = family
        out["reason"] = ("Shadow legs are zero-capital virtual legs: they place no orders, and per-leg "
                         f"outcomes are {NO_PEEK}.")
        out["partial_fills"] = {"orders": None, "partial": None, "reason": "shadow legs place no orders"}
        out["impact"] = _impact_shell("shadow legs place no orders")
        return out

    ledger = "lab" if family == "lab" else "main"
    store = None
    try:
        if ledger == "lab":
            from execution import paper_lab_ledger as _pll

            store = _pll.open_lab_store(readonly=True, shared_engine=True)
            if store is None:
                _url, why = _pll.lab_ledger_url()
                return _detail_shell(sid, "lab", why or LAB_NOT_RUNNING, False)
        else:
            from data.paper_account_store import PaperAccountStore

            store = PaperAccountStore(_main_db_url(db_url), readonly=True, shared_engine=True)
        engine = store.engine
        # A paper sleeve's history spans both ledgers from the paper-sleeves
        # switch: its closed trades (and the control's) are pooled from the
        # sleeves ledger too. Partial fills and impact stay main-only here
        # (disclosed in ``reason``).
        s_engine = None
        from execution.paper_sleeves_ledger import is_main_database, sleeves_reader_store

        if family in _SLEEVE_FAMILIES and is_main_database(db_url):

            s_store = sleeves_reader_store(main_engine=engine)
            s_engine = getattr(s_store, "engine", None)

        def _closed(sid_: str) -> Tuple[List[Dict[str, Any]], bool]:
            rows_, has_ = _closed_rows(engine, sid_)
            if s_engine is None:
                return rows_, has_
            s_rows, s_has = _closed_rows(s_engine, sid_)
            if not s_rows:
                return rows_, has_ or s_has
            pooled = [dict(r, ledger="main") for r in rows_] + [dict(r, ledger="sleeves") for r in s_rows]
            pooled.sort(key=lambda r: (str(r.get("exit_ts") or ""), 0 if r["ledger"] == "main" else 1,
                                       _num_or_str(r.get("trade_id"))))
            return pooled, True

        known = sid == PIPELINE_ID or _has_any_rows(engine, sid) or (
            s_engine is not None and _has_any_rows(s_engine, sid))
        if not known and family == "forward_test":
            known = True  # a registered sleeve (family_of checked the registry): a real empty history
        if not known:
            return _detail_shell(sid, ledger, "unknown sleeve_id (no paper rows for it in this ledger)", False)

        out = _detail_shell(sid, ledger, None, True)
        out["family"] = family
        withheld = LAB_NO_PEEK if family == "lab" else (
            _rule_arm_withheld(sid) if family == "rule_arm" else None)
        if withheld is not None:  # no-peeking rule: no trades or curves before the frozen read
            out["trades"], out["equity_curve"], out["control_curve"] = [], [], None
            out["control_curve_reason"] = withheld
            out["reason"] = withheld
            out["partial_fills"] = _partial_fills(engine, sid)
            out["impact"] = _impact(engine, sid)  # execution cost, not an outcome (like partial fills)
            return out
        rows, has_table = _closed(sid)
        blind = _m1_detail_blinding(family)
        withheld_closes = 0
        if blind is not None and blind.get("blinded"):
            rows, withheld_closes = _drop_withheld(sid, rows, blind)
            out["m1_blinding"] = {**blind, "n_withheld": withheld_closes}
        excluded = 0
        exclusions_unreadable = sid == PIPELINE_ID and any(
            r.get("unverified_markers_unreadable") for r in rows)
        if sid == PIPELINE_ID:
            try:
                # Per position round trip (the freeze count's and Kelly's rule):
                # every close of a position one of whose closes is excluded.
                from execution.model_trade_policy import excluded_round_trip_flags

                flags = excluded_round_trip_flags([{**r, "strategy_id": sid} for r in rows])
                kept = [r for r, f in zip(rows, flags) if not f]
                excluded = len(rows) - len(kept)
                rows = kept
            except Exception:  # noqa: BLE001 -- fail open is disclosed, never silent
                exclusions_unreadable = True
        out["trades"] = [_trade_view(r) for r in reversed(rows[-TRADES_LIMIT:])]
        curve, skipped = _curve(rows)
        out["equity_curve"], down = _downsample(curve)
        out["curve_skipped"] = skipped
        out["curve_downsampled"] = down
        if skipped:
            out["curve_basis"] = (f"{CURVE_BASIS} {skipped} closed trade(s) with no realized P&L "
                                  "or exit time are left out of the curve.")
        notes = []
        if exclusions_unreadable:
            notes.append(EXCLUSIONS_UNREADABLE)
        if not has_table:
            notes.append("no paper_closed_trades table in this ledger yet")
        if excluded:
            notes.append(f"{excluded} operator-excluded close(s) left out (EXCLUDED_TRADES and unverified closes, per position round trip)")
        if len(rows) > TRADES_LIMIT:
            notes.append(f"newest {TRADES_LIMIT} of {len(rows)} closed trades listed; the curve uses all")
        if blind is not None and blind.get("blinded"):
            notes.append(f"{withheld_closes} close(s) entered after {blind.get('as_of_cutoff')} withheld until "
                         "M1's read is frozen (M1's sample); trades and curves cover already-seen trips only")
        if any(r.get("ledger") == "sleeves" for r in rows):
            notes.append("trades and curves pool the main and paper-sleeves ledgers; partial fills and "
                         "impact are the main ledger's only")
        out["reason"] = _join(*notes)

        control = _control_for(sid, family)
        out["control_sleeve_id"] = control
        if control is not None:
            c_rows, _ = _closed(control)
            if blind is not None and blind.get("blinded"):
                c_rows, _c_withheld = _drop_withheld(control, c_rows, blind)
            c_curve, _ = _curve(c_rows)
            out["control_curve"], c_down = _downsample(c_curve)
            if c_down is not None:
                out["curve_downsampled"] = max(c_down, out["curve_downsampled"] or 0)
            out["control_curve_reason"] = None if c_rows else f"{control} has no closed trades yet"
        out["partial_fills"] = _partial_fills(engine, sid)
        out["impact"] = _impact(engine, sid)
        if family == "main_pipeline":
            out["independence"] = _independence()
        if family == "forward_test":
            out["backtest"] = _backtest(sid, db_url)
        return out
    finally:
        if store is not None:
            _release(store)
