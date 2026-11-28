"""
shared/research_diagnostics.py
==============================
The Diagnostics bench behind ``GET /diagnostics`` and ``GET /diagnostics/{id}``
(Pilots API, contract C-6 of ``.claude/ui_rewire_cockpit_experiments_diagnostics_implementation_plan.md``).

One card per read-only diagnostic. Every card has the same envelope::

    {id, group, title, question, source, available, reason, cached, computed_at,
     sample: {n, n_effective, note}, headline: [{label, value, unit, tone}],
     how_to_produce, detail}

``source`` says where the numbers come from:

* ``computed`` -- computed here, at request time, by a library function on
  read-only stores (``signal_influence``, ``sleeve_ic``, ``forecast_honest_n``);
* ``readiness`` -- read from the readiness payload (``independent_bets``);
* ``snapshot`` -- read from ``OUTPUT_DIR/state_snapshot.json`` (``ic_coverage``);
* ``artifact`` -- a JSON file a script wrote to ``OUTPUT_DIR/diagnostics/``
  (``record_integrity``, ``paper_cost_calibration``, ``v3x_tail_attribution``);
  ``how_to_produce`` is the exact command that writes it;
* ``store`` -- one read-only query on a store (``fill_realism``).

Honesty (CONSTRAINT #4): an unmeasured value is ``null`` with a reason, never
``0`` or a plausible default; NaN/inf become ``null`` everywhere. ``tone`` is set
only where the library itself states a verdict or a flag, otherwise ``null``.

Resilience (CONSTRAINT #6): a builder never raises out of :func:`get_diagnostic`;
a failing library, a broken store or a corrupt artifact gives
``available: false`` with the reason. A broken store is reported as broken, not
as "no data" (the score panel is read with ``raise_on_error=True``).

Cache: the ``computed`` and ``readiness`` cards are cached in-process for
:data:`CACHE_TTL_SECONDS`, only on the default (route) call path and only when
the result is ``available``; a failure is retried on the next request.
``cached`` says whether this response came from the cache. Artifact, snapshot
and store cards are cheap and always read fresh.

Imports: stdlib + ``settings`` at module level; every heavy library (numpy,
pandas, ``signals``, ``forecasting``, the stores) is imported lazily inside its
builder, so importing this module from ``api/pilots_api.py`` costs nothing.
Builders take optional keyword arguments (loaders, stores, a tracker) so tests
never reach the default database.
"""
from __future__ import annotations

import copy
import json
import logging
import math
import shlex
import statistics
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = [
    "CACHE_TTL_SECONDS",
    "ARTIFACT_STALE_DAYS",
    "REGISTRY",
    "clear_cache",
    "is_known",
    "list_diagnostics",
    "get_diagnostic",
    "unavailable_envelope",
]

#: Seconds a successful computed/readiness card is served from the cache.
CACHE_TTL_SECONDS = 300.0
#: An artifact older than this is still served, with its age in ``reason``.
ARTIFACT_STALE_DAYS = 7.0
#: Score-panel window for ``signal_influence`` (calendar days).
INFLUENCE_LOOKBACK_DAYS = 60
#: Window for ``sleeve_ic`` (weeks), as the weekly cross-check.
SLEEVE_IC_WEEKS = 4
#: Horizons (trading days) for ``forecast_honest_n``, as the CLI report.
FORECAST_HORIZONS: Tuple[int, ...] = (10, 30, 60, 90)
#: Window for ``fill_realism`` (calendar days).
FILL_REALISM_DAYS = 30

ARTIFACTS_SUBDIR = "diagnostics"
NOT_PRODUCED = "Not produced yet."


class DiagnosticMeta(NamedTuple):
    id: str
    group: str  # track_record | signals | costs
    title: str
    question: str
    source: str  # computed | artifact | readiness | snapshot | store


REGISTRY: Tuple[DiagnosticMeta, ...] = (
    DiagnosticMeta(
        "independent_bets", "track_record", "Independent bets",
        "How many independent bets does the paper track record hold once trades entered on the "
        "same session are treated as one cluster?", "readiness"),
    DiagnosticMeta(
        "record_integrity", "track_record", "Record integrity",
        "Did synthetic cycles or leaked test runs leave rows in the live record?", "artifact"),
    DiagnosticMeta(
        "signal_influence", "signals", "Signal influence",
        "How much does each signal module actually move the composite score, beyond its nominal "
        "weight?", "computed"),
    DiagnosticMeta(
        "sleeve_ic", "signals", "Sleeve vs panel IC",
        "Does each module's paper sleeve agree with its cross-sectional IC?", "computed"),
    DiagnosticMeta(
        "ic_coverage", "signals", "IC coverage",
        "Which modules have a measured IC in the dynamic weights, and on how many days?", "snapshot"),
    DiagnosticMeta(
        "forecast_honest_n", "signals", "Forecast honest N",
        "How many independent outcomes back each horizon's forecast-vs-naive numbers?", "computed"),
    DiagnosticMeta(
        "paper_cost_calibration", "costs", "Paper cost calibration",
        "Does the paper cost model charge what real Robinhood fills cost?", "artifact"),
    DiagnosticMeta(
        "v3x_tail_attribution", "costs", "V3X tail attribution",
        "Where does the V3X paper-rules replay's left tail come from?", "artifact"),
    DiagnosticMeta(
        "fill_realism", "costs", "Partial fills",
        "How often does the paper participation cap cut an order short, what market impact do "
        "paper fills pay, and in which sleeves?", "store"),
)
_META: Dict[str, DiagnosticMeta] = {m.id: m for m in REGISTRY}
_CACHED_SOURCES = frozenset({"computed", "readiness"})

_cache_lock = threading.Lock()
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
# Single-flight: one compute per card id at a time on a cold cache. Never held
# while returning a cached copy.
_compute_locks: Dict[str, threading.Lock] = {}
_compute_locks_guard = threading.Lock()


def _compute_lock_for(diag_id: str) -> threading.Lock:
    with _compute_locks_guard:
        lock = _compute_locks.get(diag_id)
        if lock is None:
            lock = _compute_locks[diag_id] = threading.Lock()
        return lock


def clear_cache() -> None:
    """Drop every cached card (tests; also safe in production)."""
    with _cache_lock:
        _cache.clear()


# ---------------------------------------------------------------------------
# envelope helpers
# ---------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _json_safe(value: Any) -> Any:
    """NaN/inf -> None, numpy scalars -> Python, tuples -> lists, datetimes -> ISO."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if type(value).__module__ == "numpy" and hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:  # noqa: BLE001 -- an array, not a scalar: leave it to the branches below
            pass
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    return value


def _num(v: Any) -> Optional[float]:
    """A finite float or None (bool is not a number)."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _int(v: Any) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    f = _num(v)
    return int(f) if f is not None and f == int(f) else None


def _h(label: str, value: Any, unit: Optional[str] = None, tone: Optional[str] = None) -> Dict[str, Any]:
    return {"label": label, "value": value, "unit": unit, "tone": tone}


def _sample(n: Any = None, n_effective: Any = None, note: Optional[str] = None) -> Dict[str, Any]:
    return {"n": n, "n_effective": n_effective, "note": note}


def _envelope(meta: DiagnosticMeta, *, available: bool, reason: Optional[str] = None,
              computed_at: Optional[str] = None, sample: Optional[Dict[str, Any]] = None,
              headline: Optional[List[Dict[str, Any]]] = None, how_to_produce: Optional[str] = None,
              detail: Any = None) -> Dict[str, Any]:
    return _json_safe({
        "id": meta.id,
        "group": meta.group,
        "title": meta.title,
        "question": meta.question,
        "source": meta.source,
        "available": bool(available),
        "reason": reason,
        "cached": False,
        "computed_at": computed_at,
        "sample": sample or _sample(),
        "headline": headline or [],
        "how_to_produce": how_to_produce,
        "detail": detail,
    })


def _unavailable(meta: DiagnosticMeta, reason: str, *, how_to_produce: Optional[str] = None,
                 computed_at: Optional[str] = None, detail: Any = None) -> Dict[str, Any]:
    return _envelope(meta, available=False, reason=reason, how_to_produce=how_to_produce,
                     computed_at=computed_at, detail=detail)


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


# ---------------------------------------------------------------------------
# independent_bets (readiness)
# ---------------------------------------------------------------------------
def _default_readiness_loader() -> Callable[[], Dict[str, Any]]:
    from pilots import readiness as _readiness

    return getattr(_readiness, "cached_readiness", None) or _readiness.readiness


def build_independent_bets(*, readiness_loader: Optional[Callable[[], Dict[str, Any]]] = None) -> Dict[str, Any]:
    meta = _META["independent_bets"]
    try:
        loader = readiness_loader or _default_readiness_loader()
        payload = loader()
    except Exception as exc:  # noqa: BLE001
        return _unavailable(meta, f"Readiness unavailable ({_err(exc)})")
    if not isinstance(payload, dict):
        return _unavailable(meta, "Readiness payload is malformed (not an object).")
    generated_at = payload.get("generated_at")
    freeze = payload.get("freeze")
    if not isinstance(freeze, dict) or not freeze.get("available"):
        reason = (freeze or {}).get("reason") if isinstance(freeze, dict) else None
        return _unavailable(meta, f"Track-record status unavailable: {reason or 'no freeze block'}",
                            computed_at=generated_at)
    quality = freeze.get("quality")
    if not isinstance(quality, dict):
        return _unavailable(meta, "The freeze status carries no quality block.", computed_at=generated_at)
    if "error" in quality:
        return _unavailable(meta, f"Quality block failed: {quality.get('error')}", computed_at=generated_at)
    ind = quality.get("independence")
    if not isinstance(ind, dict):
        return _unavailable(meta, "The quality block carries no independence statistics.",
                            computed_at=generated_at)
    if "error" in ind:
        return _unavailable(meta, f"Independence statistics failed: {ind.get('error')}",
                            computed_at=generated_at)

    n_trades = _int(ind.get("n_trades"))
    eff = _num(ind.get("effective_n"))
    reasons = ind.get("reasons") if isinstance(ind.get("reasons"), dict) else {}
    note_parts = ["Closed main_pipeline paper trades, clustered by US/Eastern entry session; "
                  "effective n = n / design effect, an upper bound."]
    if ind.get("effective_n_caveat"):
        note_parts.append(str(ind["effective_n_caveat"]))
    if eff is None and reasons.get("design_effect"):
        note_parts.append(f"Effective n unavailable: {reasons['design_effect']}")
    return _envelope(
        meta, available=True, reason=None, computed_at=generated_at,
        sample=_sample(n_trades, eff, " ".join(note_parts)),
        headline=[
            _h("Closed trades", n_trades, "trades"),
            _h("Effective independent bets", eff, "bets"),
            _h("Entry sessions", _int(ind.get("n_clusters")), "sessions"),
            _h("Design effect", _num(ind.get("design_effect")), None),
        ],
        detail=ind,
    )


# ---------------------------------------------------------------------------
# signal_influence (computed)
# ---------------------------------------------------------------------------
def _default_panel_loader(start: str):
    from data.signal_score_panel_store import SignalScorePanelStore

    store = SignalScorePanelStore(readonly=True)
    try:
        # raise_on_error: a broken store must read as broken, not as "no data".
        return store.read_panel(start=start, raise_on_error=True)
    finally:
        try:
            store.engine.dispose()
        except Exception:  # noqa: BLE001 -- cleanup must not mask the result
            pass


def build_signal_influence(*, panel_loader: Optional[Callable[[str], Any]] = None,
                           weights: Optional[Mapping[str, float]] = None,
                           now: Optional[datetime] = None) -> Dict[str, Any]:
    meta = _META["signal_influence"]
    now = now or _now()
    start = (now.date() - timedelta(days=INFLUENCE_LOOKBACK_DAYS)).isoformat()
    try:
        panel = (panel_loader or _default_panel_loader)(start)
    except Exception as exc:  # noqa: BLE001
        return _unavailable(meta, f"Score panel unreadable ({_err(exc)})", computed_at=now.isoformat())
    if panel is None or len(panel) == 0:
        return _unavailable(meta, f"No score-panel rows since {start} yet.", computed_at=now.isoformat())
    try:
        from signals.influence_stats import build_report

        if weights is None:
            from settings import settings

            weights = dict(settings.SIGNAL_WEIGHTS or {})
        report = build_report(panel, weights)
    except Exception as exc:  # noqa: BLE001
        return _unavailable(meta, f"Influence computation failed ({_err(exc)})", computed_at=now.isoformat())

    rows = [r for r in report.get("modules") or [] if isinstance(r, dict)]
    sessions = report.get("sessions") or []
    constant = sum(1 for r in rows if r.get("reason") == "constant")
    measured = [(r["module"], _num(r.get("var_share"))) for r in rows if _num(r.get("var_share")) is not None]
    top_mod, top_share = (max(measured, key=lambda t: t[1]) if measured else (None, None))
    detail = dict(report)
    detail["since"] = start
    return _envelope(
        meta, available=True, computed_at=now.isoformat(),
        sample=_sample(_int(report.get("n_rows")), None,
                       f"Raw-score panel rows (session x symbol x module) since {start}, "
                       f"{len(sessions)} sessions. Weights: {report.get('weights_source')}. "
                       "Composite = sum(weight x raw), missing = 0, ungated and unclamped."),
        headline=[
            _h("Sessions", len(sessions), "sessions"),
            _h("Modules", len(rows), "modules"),
            _h("Constant modules", constant, "modules", None),
            _h("Largest variance share", top_share, "fraction"),
            _h("Largest variance module", top_mod, None),
        ],
        detail=detail,
    )


# ---------------------------------------------------------------------------
# sleeve_ic (computed)
# ---------------------------------------------------------------------------
def _m1_blinding() -> Dict[str, Any]:
    """M1's blinding block (``execution.module_sleeve_study.blinding``); a
    failed check fails closed (blinded)."""
    try:
        from execution.module_sleeve_study import blinding

        return blinding()
    except Exception as exc:  # noqa: BLE001
        return {"blinded": True, "detail": _err(exc)}


M1_SLEEVE_IC_WITHHELD = (
    "Withheld until M1's read is frozen (docs/experiments/m1_module_sleeves.md; operator, 2026-11-27): "
    "this card compares each module sleeve's recent trades with the control, and its window holds only "
    "trips that are M1's sample. The live IC side is on the dynamic-weights panel.")


def build_sleeve_ic(*, sleeve_loader=None, panel_loader=None, closes_loader=None,
                    end: Optional[datetime] = None) -> Dict[str, Any]:
    meta = _META["sleeve_ic"]
    now = _now()
    # M1 blinding (operator answer 5): the card's window is recent sleeve trips,
    # i.e. M1's sample, so the whole card is withheld (never cached) until the
    # read is frozen.
    blind = _m1_blinding()
    if blind.get("blinded"):
        return _unavailable(meta, M1_SLEEVE_IC_WITHHELD, computed_at=now.isoformat(),
                            detail={"m1_blinding": blind})
    try:
        from signals.sleeve_ic_crosscheck import collect_crosscheck

        out = collect_crosscheck(weeks=SLEEVE_IC_WEEKS, end=end, sleeve_loader=sleeve_loader,
                                 panel_loader=panel_loader, closes_loader=closes_loader)
    except Exception as exc:  # noqa: BLE001
        return _unavailable(meta, f"Cross-check failed ({_err(exc)})", computed_at=now.isoformat())
    if not isinstance(out, dict):
        return _unavailable(meta, "Cross-check returned a malformed payload.", computed_at=now.isoformat())
    if out.get("error"):
        return _unavailable(meta, f"Cross-check unavailable: {out['error']}", computed_at=now.isoformat(),
                            detail=out)
    n_mod = _int(out.get("n_modules"))
    n_comp = _int(out.get("n_comparable"))
    flagged = out.get("flagged") or []
    th = out.get("thresholds") or {}
    note = (f"{n_comp} of {n_mod} modules have both >= {th.get('min_sleeve_n')} sleeve closes and "
            f">= {th.get('min_ic_days')} defined IC days in the {SLEEVE_IC_WEEKS}-week window "
            f"({out.get('window_start')} .. {out.get('window_end')}). The sleeve holds only the top-K "
            "names while the IC ranks the whole cross-section; read flags as prompts, not verdicts.")
    if out.get("rank_correlation_reason"):
        note += f" Rank correlation {out['rank_correlation_reason']}."
    return _envelope(
        meta, available=True, computed_at=now.isoformat(),
        sample=_sample(n_mod, None, note),
        headline=[
            _h("Comparable modules", n_comp, "modules"),
            _h("Rank correlation (IC vs sleeve)", _num(out.get("rank_correlation")), None),
            _h("Flagged modules", len(flagged), "modules", "warn" if flagged else None),
        ],
        detail=out,
    )


# ---------------------------------------------------------------------------
# ic_coverage (snapshot)
# ---------------------------------------------------------------------------
def _cached_payload(diag_id: str) -> Optional[Dict[str, Any]]:
    """A non-expired cached card, read-only peek (never computes)."""
    with _cache_lock:
        hit = _cache.get(diag_id)
        if hit is not None and hit[0] > time.monotonic():
            return copy.deepcopy(hit[1])
    return None


def build_ic_coverage(*, snapshot_path: Optional[str] = None,
                      influence_payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = _META["ic_coverage"]
    try:
        from pilots.dynamic_weights import dynamic_weights
        from settings import settings

        path = snapshot_path or str(Path(settings.OUTPUT_DIR) / "state_snapshot.json")
        block = dynamic_weights(path)
    except Exception as exc:  # noqa: BLE001
        return _unavailable(meta, f"Dynamic-weights block unreadable ({_err(exc)})")
    if not isinstance(block, dict) or block.get("status") == "unavailable":
        reason = block.get("reason") if isinstance(block, dict) else None
        return _unavailable(meta, reason or "Dynamic-weights block unavailable.",
                            computed_at=(block or {}).get("computed_at") if isinstance(block, dict) else None)

    if influence_payload is None:
        influence_payload = _cached_payload("signal_influence")
    missing: Dict[str, Optional[float]] = {}
    if isinstance(influence_payload, dict) and influence_payload.get("available"):
        for r in ((influence_payload.get("detail") or {}).get("modules") or []):
            if isinstance(r, dict) and r.get("module"):
                missing[str(r["module"])] = _num(r.get("missing_pct"))

    rows: List[Dict[str, Any]] = []
    counts = {"ok": 0, "immature": 0, "none": 0}
    days: List[int] = []
    for m in block.get("modules") or []:
        ic = m.get("ic") if isinstance(m.get("ic"), dict) else {}
        status = ic.get("status") or "unavailable"
        n_days = _int(ic.get("n_days"))
        if status == "ok":
            counts["ok"] += 1
        elif status == "immature":
            counts["immature"] += 1
        else:
            counts["none"] += 1
        if n_days is not None:
            days.append(n_days)
        rows.append({
            "module": m.get("module"),
            "ic_status": status,
            "ic_n_days": n_days,
            "ic_mean": _num(ic.get("mean_ic")),
            "ic_n_eff": _num(ic.get("n_eff")),
            "missing_pct": missing.get(str(m.get("module"))) if missing else None,
        })
    note = (f"IC status per module from the last cycle's dynamic-weights block (computed for "
            f"{block.get('computed_for') or 'an unknown session'}). 'No IC' (undefined or unavailable) "
            "cannot tell a module whose inputs were missing from one that was never computed: the "
            "panel does not record which, so no module is reported as 'missing input'.")
    if missing:
        note += (" missing_pct = share of the score panel's (session, symbol) pairs with no row for "
                 "the module, from the Signal influence card computed in the last "
                 f"{int(CACHE_TTL_SECONDS // 60)} minutes.")
    else:
        note += " missing_pct is shown only after the Signal influence card has been computed."
    return _envelope(
        meta, available=True, reason=block.get("reason"), computed_at=block.get("computed_at"),
        sample=_sample(len(rows), None, note),
        headline=[
            _h("Modules", len(rows), "modules"),
            _h("IC measured", counts["ok"], "modules"),
            _h("IC immature", counts["immature"], "modules"),
            _h("No IC", counts["none"], "modules"),
            _h("Median IC days", statistics.median(days) if days else None, "days"),
        ],
        detail={"status": block.get("status"), "mode": block.get("mode"),
                "computed_for": block.get("computed_for"), "scope_notes": block.get("scope_notes") or [],
                "missing_pct_source": "signal_influence" if missing else None, "modules": rows},
    )


# ---------------------------------------------------------------------------
# forecast_honest_n (computed)
# ---------------------------------------------------------------------------
def _honest_model_row(s: Mapping[str, Any]) -> Dict[str, Any]:
    th = s.get("thinned") if isinstance(s.get("thinned"), dict) else {}
    bd = s.get("by_date") if isinstance(s.get("by_date"), dict) else {}
    bn = s.get("by_date_non_overlapping") if isinstance(s.get("by_date_non_overlapping"), dict) else {}
    return {
        "n": _int(s.get("n")),
        "n_symbols": _int(s.get("n_symbols")),
        "n_dates": _int(s.get("n_dates")),
        "independent_windows_approx": _num(s.get("independent_windows_approx")),
        "error_ratio": _num(s.get("error_ratio")),
        "error_ratio_reason": s.get("error_ratio_reason"),
        "thinned_n": _int(th.get("n")),
        "thinned_win_share": _num(th.get("win_share")),
        "thinned_sign_test_p": _num(th.get("sign_test_p")),
        "hac_t": _num(bd.get("hac_t")),
        "hac_p": _num(bd.get("hac_p")),
        "hac_reason": bd.get("hac_reason"),
        "non_overlapping_sign_test_p": _num(bn.get("sign_test_p")),
    }


def _pairs_n(ns: List[int], basis: Optional[str]) -> Optional[int]:
    """The pair count of a horizon. On the matched basis every model scores the same
    (symbol, day) pairs, so the matched n is that common value (the smallest if the
    models ever disagree: never the largest); on the own basis, the largest own n."""
    if not ns:
        return None
    return min(ns) if basis == "matched" else max(ns)


def build_forecast_honest_n(*, tracker: Any = None,
                            horizons: Tuple[int, ...] = FORECAST_HORIZONS) -> Dict[str, Any]:
    meta = _META["forecast_honest_n"]
    now = _now()
    try:
        from forecasting.forecast_skill_report import build_report, json_safe

        report = json_safe(build_report(horizons, honest=True, tracker=tracker))
    except Exception as exc:  # noqa: BLE001
        return _unavailable(meta, f"Forecast ledger unreadable ({_err(exc)})", computed_at=now.isoformat())

    summary: List[Dict[str, Any]] = []
    for res in report.get("horizons") or []:
        h = _int(res.get("horizon_days"))
        honest = res.get("honest") if isinstance(res.get("honest"), dict) else {}
        matched = res.get("matched") if isinstance(res.get("matched"), dict) else {}
        block, basis = honest.get("matched") or {}, "matched"
        if not block:
            block, basis = honest.get("own") or {}, "own"
        models = {str(k): _honest_model_row(v) for k, v in block.items() if isinstance(v, dict)}
        indep = [m["independent_windows_approx"] for m in models.values()
                 if m["independent_windows_approx"] is not None]
        raw = [m["n"] for m in models.values() if m["n"] is not None]
        dates = [m["n_dates"] for m in models.values() if m["n_dates"] is not None]
        summary.append({
            "horizon_days": h,
            "basis": basis if models else None,
            "models_compared": matched.get("models_compared") or [],
            "n_common_days": _int(matched.get("n_common_days")),
            "raw_pairs": _pairs_n(raw, basis if models else None),
            "distinct_dates": max(dates) if dates else None,
            "independent_windows": max(indep) if indep else None,
            "reason": honest.get("reason") or (None if models else matched.get("reason")),
            "dedup": res.get("dedup"),
            "models": models,
        })
    scored = [s for s in summary if s["models"]]
    detail = {"window_days": report.get("window_days"), "min_price": report.get("min_price"),
              "horizons": summary}
    if not scored:
        first = next((s["reason"] for s in summary if s.get("reason")), None)
        return _unavailable(meta, f"No matured forecast/naive pairs in the window yet"
                            + (f" ({first})." if first else "."), computed_at=now.isoformat(), detail=detail)
    head = scored[0]
    def _show(v: Any) -> str:
        return "unknown" if v is None else (f"{v:g}" if isinstance(v, float) else str(v))

    note = (f"h={head['horizon_days']}d, {head['basis']} pairs: {_show(head['raw_pairs'])} raw (symbol, day) "
            f"pairs over {_show(head['distinct_dates'])} origin dates ~ "
            f"{_show(head['independent_windows'])} independent "
            f"{head['horizon_days']}-day windows (dates / h). Daily origins overlap and symbols share "
            f"market days, so the raw n overstates the evidence. Window {report.get('window_days')} days.")
    return _envelope(
        meta, available=True, computed_at=now.isoformat(),
        sample=_sample(head["raw_pairs"], head["independent_windows"], note),
        headline=[_h(f"Independent windows ({s['horizon_days']}d)", s["independent_windows"], "windows")
                  for s in summary],
        detail=detail,
    )


# ---------------------------------------------------------------------------
# artifacts (record_integrity, paper_cost_calibration, v3x_tail_attribution)
# ---------------------------------------------------------------------------
def _artifacts_dir() -> Path:
    from settings import settings

    return Path(settings.OUTPUT_DIR) / ARTIFACTS_SUBDIR


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _read_artifact(path: Path, *, now: Optional[datetime] = None
                   ) -> Tuple[Optional[Dict[str, Any]], Optional[datetime], Optional[str], bool]:
    """``(payload, produced_at, reason, missing)``. Never raises.

    ``produced_at`` is the payload's ``generated_at`` when it parses, else the
    file's mtime. ``reason`` is the staleness note (served) or the read error."""
    now = now or _now()
    try:
        if not path.is_file():
            return None, None, NOT_PRODUCED, True
        raw = path.read_text(encoding="utf-8")
        payload = json.loads(raw)
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except (OSError, ValueError) as exc:
        return None, None, f"Artifact unreadable or corrupt ({_err(exc)})", False
    if not isinstance(payload, dict):
        return None, None, "Artifact is malformed (not a JSON object).", False
    produced = _parse_ts(payload.get("generated_at")) or mtime
    age_days = (now - produced).total_seconds() / 86400.0
    reason = None
    if age_days > ARTIFACT_STALE_DAYS:
        reason = (f"Artifact is {age_days:.0f} days old (produced {produced.date().isoformat()}); "
                  "re-run the command in how_to_produce to refresh it.")
    return payload, produced, reason, False


def _record_integrity_cmd(d: Path) -> str:
    out = d / "record_integrity.json"
    return (f"mkdir -p {shlex.quote(str(d))} && python scripts/audit_synthetic_data_leftovers.py "
            f"--out {shlex.quote(str(out))}")


def _paper_cost_cmd(d: Path) -> str:
    out = d / "paper_cost_calibration.json"
    return (f"python -m scripts.paper_cost_calibration --fetch --interval 1min "
            f"--json-out {shlex.quote(str(out))}  # Mac: needs the real broker fills and FMP")


def _v3x_cmd(d: Path) -> str:
    return (f"python -m validation.paper_rules_tail_attribution --source fmp --out-dir "
            f"{shlex.quote(str(d))}  # Mac only: needs FMP and the macro store")


def _section_count(report: Mapping[str, Any], key: str, getter: Callable[[Mapping[str, Any]], Any]) -> Any:
    sec = report.get(key)
    if not isinstance(sec, dict) or not sec.get("available", True):
        return None
    try:
        return getter(sec)
    except (KeyError, TypeError, ValueError):
        return None


def _macro_synthetic_rows(sec: Mapping[str, Any]) -> Optional[int]:
    """Sum of the ``synthetic_rows`` the series actually report; None when none do
    (a missing key is unmeasured, never 0)."""
    series = sec["series"]
    vals = [int(v["synthetic_rows"]) for v in series.values()
            if isinstance(v, dict) and v.get("synthetic_rows") is not None]
    return sum(vals) if vals else None


def build_record_integrity(*, artifacts_dir: Optional[Path] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    meta = _META["record_integrity"]
    d = Path(artifacts_dir) if artifacts_dir is not None else _artifacts_dir()
    cmd = _record_integrity_cmd(d)
    payload, produced, reason, _missing = _read_artifact(d / "record_integrity.json", now=now)
    if payload is None:
        return _unavailable(meta, reason or NOT_PRODUCED, how_to_produce=cmd)
    mock = _section_count(payload, "daemon_starts", lambda s: len(s["mock_starts"]))
    near = _section_count(payload, "forecast_actuals", lambda s: int(s["near_certain"]["rows"]))
    macro = _section_count(payload, "macro_history", _macro_synthetic_rows)
    cap = _section_count(payload, "cap_audit", lambda s: int(s["likely_test_rows"]))
    gate = _section_count(payload, "risk_gate_blocks", lambda s: int(s["suspect_lines"]))
    test_rows = _section_count(payload, "test_source_rows", lambda s: int(s["rows_source_test"]))
    if payload.get("db_error"):
        db_note = f"Database checks were skipped: {payload['db_error']}"
        reason = f"{reason} {db_note}" if reason else db_note
    return _envelope(
        meta, available=True, reason=reason, computed_at=produced.isoformat() if produced else None,
        sample=_sample(None, None, "A read-only heuristic audit: each count is a suspect, not proof. A section "
                                   "that did not run is null."),
        headline=[
            _h("Mock daemon starts", mock, "starts"),
            _h("Forecast actuals at the synthetic $10 (near-certain)", near, "rows"),
            _h("Synthetic macro rows", macro, "rows"),
            _h("Likely test cap-audit rows", cap, "rows"),
            _h("Suspect risk-gate lines", gate, "lines"),
            _h("source='test' rows", test_rows, "rows"),
        ],
        how_to_produce=cmd,
        detail=payload,
    )


def build_paper_cost_calibration(*, artifacts_dir: Optional[Path] = None,
                                 now: Optional[datetime] = None) -> Dict[str, Any]:
    meta = _META["paper_cost_calibration"]
    d = Path(artifacts_dir) if artifacts_dir is not None else _artifacts_dir()
    cmd = _paper_cost_cmd(d)
    payload, produced, reason, _missing = _read_artifact(d / "paper_cost_calibration.json", now=now)
    if payload is None:
        return _unavailable(meta, reason or NOT_PRODUCED, how_to_produce=cmd)
    buckets = [b for b in payload.get("buckets") or [] if isinstance(b, dict)]
    allb = next((b for b in buckets if b.get("dimension") == "all"), {})
    verdict = allb.get("verdict") if isinstance(allb.get("verdict"), str) else None
    n_meas = _int(payload.get("n_measured"))
    return _envelope(
        meta, available=True, reason=reason, computed_at=produced.isoformat() if produced else None,
        sample=_sample(n_meas, None,
                       "Real Robinhood fills (broker fills store); realized slippage in bps against the quote "
                       "mid or the last completed intraday bar close, next to the TieredCostModel charge. "
                       "A verdict needs enough compared fills in the bucket."),
        headline=[
            _h("Measured fills", n_meas, "fills"),
            _h("Unmeasured fills", _int(payload.get("n_unmeasured")), "fills"),
            _h("Realized median (all fills)", _num(allb.get("realized_median")), "bps"),
            _h("Model median (all fills)", _num(allb.get("model_median")), "bps"),
            _h("Verdict (all fills)", verdict, None),
        ],
        how_to_produce=cmd,
        detail=payload,
    )


V3X_ARTIFACT = "fmp_V3X_tail_attribution.json"


def build_v3x_tail_attribution(*, artifacts_dir: Optional[Path] = None,
                               now: Optional[datetime] = None) -> Dict[str, Any]:
    meta = _META["v3x_tail_attribution"]
    d = Path(artifacts_dir) if artifacts_dir is not None else _artifacts_dir()
    cmd = _v3x_cmd(d)
    # Only the fmp_ file is ever read; a synthetic_* replay says nothing about V3X.
    payload, produced, reason, _missing = _read_artifact(d / V3X_ARTIFACT, now=now)
    if payload is None:
        return _unavailable(meta, reason or NOT_PRODUCED, how_to_produce=cmd)
    if payload.get("data_source") != "fmp":
        return _unavailable(meta, f"Refused: the artifact's data_source is {payload.get('data_source')!r}, "
                                  "not 'fmp'; a synthetic replay is never served.", how_to_produce=cmd)
    base = payload.get("base") if isinstance(payload.get("base"), dict) else {}
    stats = base.get("stats") if isinstance(base.get("stats"), dict) else {}
    wt = base.get("worst_trades") if isinstance(base.get("worst_trades"), dict) else {}
    span = payload.get("replay_span") or []
    return _envelope(
        meta, available=True, reason=reason, computed_at=produced.isoformat() if produced else None,
        sample=_sample(_int(wt.get("n_trades")), None,
                       f"{payload.get('label') or 'In-sample diagnostic.'} Replay span "
                       f"{' .. '.join(str(s) for s in span) or 'unknown'}; n = replayed trades."),
        headline=[
            _h("Sharpe", _num(stats.get("sharpe")), None),
            _h("Skew", _num(stats.get("skew")), None),
            _h("Excess kurtosis", _num(stats.get("excess_kurtosis")), None),
            _h("Max drawdown", _num(stats.get("max_drawdown")), "fraction"),
            _h("Worst-trade share of losses", _num(wt.get("tail_share_of_all_losses")), "fraction"),
        ],
        how_to_produce=cmd,
        detail=payload,
    )


# ---------------------------------------------------------------------------
# fill_realism (store)
# ---------------------------------------------------------------------------
_FILL_SQL = (
    "SELECT strategy_id AS sid, COUNT(*) AS n, "
    "SUM(CASE WHEN lower(status) = 'partially_filled' THEN 1 ELSE 0 END) AS p "
    "FROM paper_orders WHERE timestamp >= :since AND lower(status) IN ('filled', 'partially_filled') "
    "GROUP BY strategy_id"
)
# The stored per-order fill context (paper_orders.fill_context_json), same
# window and statuses, for impact bps and ADV participation.
_FILL_CTX_SQL = (
    "SELECT strategy_id, fill_context_json, filled_qty, filled_avg_price "
    "FROM paper_orders WHERE timestamp >= :since AND lower(status) IN ('filled', 'partially_filled')"
)


def build_fill_realism(*, store: Any = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    meta = _META["fill_realism"]
    now = now or _now()
    since = (now.astimezone(timezone.utc) - timedelta(days=FILL_REALISM_DAYS)).replace(tzinfo=None)
    owned = store is None
    try:
        if owned:
            from data.paper_account_store import PaperAccountStore

            store = PaperAccountStore(readonly=True, shared_engine=True)
        from sqlalchemy import inspect, text

        if not inspect(store.engine).has_table("paper_orders"):
            return _unavailable(meta, "No paper_orders table yet (no paper order has been recorded).",
                                computed_at=now.isoformat())
        params = {"since": since.strftime("%Y-%m-%d %H:%M:%S")}
        has_ctx = "fill_context_json" in {c["name"] for c in inspect(store.engine).get_columns("paper_orders")}
        with store.engine.connect() as conn:
            rows = [tuple(r) for r in conn.execute(text(_FILL_SQL), params)]
            ctx_rows = ([tuple(r) for r in conn.execute(text(_FILL_CTX_SQL), params)]
                        if has_ctx else None)
    except Exception as exc:  # noqa: BLE001
        return _unavailable(meta, f"Paper order store unreadable ({_err(exc)})", computed_at=now.isoformat())
    finally:
        if owned and store is not None:
            try:
                store.release()
            except Exception:  # noqa: BLE001
                pass

    from pilots.fill_impact import NO_COLUMN_REASON, summarize_fill_impact

    by_sid_ctx: Dict[Any, List[Tuple[Any, ...]]] = {}
    for r in ctx_rows or []:
        by_sid_ctx.setdefault(r[0], []).append(r[1:])
    if ctx_rows is None:
        impact = {**summarize_fill_impact([]), "reason": NO_COLUMN_REASON}
    else:
        impact = summarize_fill_impact([r[1:] for r in ctx_rows])

    by_strategy = []
    for sid, n, p in rows:
        n_i, p_i = int(n or 0), int(p or 0)
        s_imp = summarize_fill_impact(by_sid_ctx.get(sid, [])) if ctx_rows is not None else None
        by_strategy.append({"strategy_id": sid, "orders": n_i, "partial_fills": p_i,
                            "share": (p_i / n_i) if n_i else None,
                            "impact_bps": s_imp["impact_bps_weighted"] if s_imp else None,
                            "impact_measured": s_imp["impact_measured"] if s_imp else None})
    by_strategy.sort(key=lambda r: (-r["orders"], str(r["strategy_id"] or "")))
    total = sum(r["orders"] for r in by_strategy)
    partial = sum(r["partial_fills"] for r in by_strategy)
    share = (partial / total) if total else None
    reason = None if total else f"No filled paper orders in the last {FILL_REALISM_DAYS} days."
    return _envelope(
        meta, available=True, reason=reason, computed_at=now.isoformat(),
        sample=_sample(total, None,
                       f"Filled or partially filled orders in the main paper ledger since "
                       f"{since.isoformat(sep=' ')} UTC, every strategy (main_pipeline and sleeves); "
                       "rejected orders and the separate paper-lab ledger are not counted. A partial fill "
                       "is an order the paper participation cap cut short. Impact is the notional-weighted "
                       "square-root market impact the paper broker charged, over the orders whose stored "
                       "fill context has a measured impact (regular-hours fills with impact modelled; "
                       "extended-hours fills at the touch pay none and are not counted)."),
        headline=[
            _h(f"Filled orders ({FILL_REALISM_DAYS}d)", total, "orders"),
            _h("Partial fills", partial, "orders"),
            _h("Partial-fill share", share, "fraction"),
            _h("Impact (notional-weighted)", impact["impact_bps_weighted"], "bps"),
            _h("ADV participation (median)", impact["adv_participation_median"], "fraction"),
        ],
        detail={"window_days": FILL_REALISM_DAYS, "since": since.isoformat(sep=" "),
                "orders_total": total, "partial_fills": partial, "share": share,
                "share_reason": None if total else reason,
                "by_strategy": by_strategy,
                "impact_bps": impact["impact_bps_weighted"],
                "impact_bps_median": impact["impact_bps_median"],
                "adv_participation": impact["adv_participation_median"],
                "adv_participation_max": impact["adv_participation_max"],
                "impact_measured": impact["impact_measured"],
                "impact_recorded": impact["recorded"],
                "impact_reason": impact["reason"]},
    )


# ---------------------------------------------------------------------------
# registry dispatch + cache
# ---------------------------------------------------------------------------
_BUILDERS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "independent_bets": build_independent_bets,
    "record_integrity": build_record_integrity,
    "signal_influence": build_signal_influence,
    "sleeve_ic": build_sleeve_ic,
    "ic_coverage": build_ic_coverage,
    "forecast_honest_n": build_forecast_honest_n,
    "paper_cost_calibration": build_paper_cost_calibration,
    "v3x_tail_attribution": build_v3x_tail_attribution,
    "fill_realism": build_fill_realism,
}


def is_known(diag_id: str) -> bool:
    return diag_id in _META


def list_diagnostics() -> Dict[str, Any]:
    """``{"items": [{id, group, title, question, source}]}`` (the static registry)."""
    return {"items": [m._asdict() for m in REGISTRY]}


def unavailable_envelope(diag_id: str, reason: str) -> Dict[str, Any]:
    """The envelope for a known id that could not be built (route fallback)."""
    meta = _META.get(diag_id) or DiagnosticMeta(diag_id, "", "", "", "")
    return _unavailable(meta, reason)


def get_diagnostic(diag_id: str, **overrides: Any) -> Optional[Dict[str, Any]]:
    """The card for ``diag_id``, or None when the id is unknown. Never raises.

    ``overrides`` are passed to the builder (tests inject loaders/stores); a call
    with overrides bypasses the cache entirely (never read, never written)."""
    meta = _META.get(diag_id)
    if meta is None:
        return None
    use_cache = not overrides and meta.source in _CACHED_SOURCES
    if not use_cache:
        return _build_card(meta, diag_id, overrides, False)
    hit = _cache_hit(diag_id)
    if hit is not None:
        return hit
    with _compute_lock_for(diag_id):
        hit = _cache_hit(diag_id)  # double-check after acquiring the compute lock
        if hit is not None:
            return hit
        return _build_card(meta, diag_id, overrides, True)


def _cache_hit(diag_id: str) -> Optional[Dict[str, Any]]:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(diag_id)
        if hit is not None and hit[0] > now:
            payload = copy.deepcopy(hit[1])
            payload["cached"] = True
            return payload
    return None


def _build_card(meta: DiagnosticMeta, diag_id: str, overrides: Dict[str, Any],
                use_cache: bool) -> Dict[str, Any]:
    try:
        payload = _BUILDERS[diag_id](**overrides)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: never raise to the route
        logger.warning("diagnostic %s failed: %s", diag_id, exc)
        return _unavailable(meta, f"{meta.title} failed ({_err(exc)})")
    if not isinstance(payload, dict):
        return _unavailable(meta, f"{meta.title} returned a malformed payload.")
    payload["cached"] = False
    if use_cache and payload.get("available") is True:
        with _cache_lock:
            _cache[diag_id] = (time.monotonic() + CACHE_TTL_SECONDS, copy.deepcopy(payload))
    return payload
