"""Dynamic signal weights: evidence -> bounded per-module multiplier -> resolver.

Plan: ``.claude/dynamic_signal_weights_implementation_plan.md`` (sections 0-3, 6).

The live entry score is ``50 + sum(module score x weight)``. This module turns
the evidence the platform already has about each module into a weight
multiplier, smooths it, records it, and -- only when
``settings.DYNAMIC_SIGNAL_WEIGHTS_MODE == "on"`` -- applies it.

Evidence per module
-------------------
* **Gate prior** -- the latest deployability verdict of the module's validated
  strategy (``validation_runs`` DB first, ``reports/*_validation_summary.json``
  as fallback). The module -> strategy join is the reviewed Pilot-catalog join
  in ``shared/live_weight_deployability.py::module_strategy_map``; a module that
  is validated only inside a small blend Pilot gets that blend's verdict as a
  *proxy*. A standalone verdict says little about a module's marginal value
  inside the blend, so it is a weak prior that fades as live evidence matures.
* **Live IC** -- :func:`module_ic_stats`: the daily cross-sectional Spearman
  correlation of the module's RAW score (``signal_module_scores_daily``) with
  the forward ``h``-day close-to-close return, using only days whose horizon has
  matured by ``as_of``; mean IC with a Newey-West standard error (Bartlett lag
  ``h - 1``, the overlap of consecutive h-day returns) and ``n_eff = n_days / h``.
  This ONE function is shared by the live path and the point-in-time replay.
  A module whose score definition changed (:data:`MODULE_DEFINITION_CUTOVERS`)
  uses only panel rows dated on/after its cut-over.

Multiplier (:func:`compute_weight_multipliers`, pure)
-----------------------------------------------------
``gate`` factor: deployable 1.0, failed 0.5, never_validated / unknown 0.75; a
proxy verdict sits halfway toward 0.75. ``ic`` factor (mature only):
``1 + 0.5 * clip(t_NW / 2, -1, 1)``. Combined as a decaying prior
``m = lam * gate + (1 - lam) * ic`` with ``lam = 6 / (6 + n_eff)``; while the IC
is immature/undefined/unavailable ``m = gate``. Clipped to
``[DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER, 1.25]``; above 1.0 ONLY from a mature
positive IC. **No rescaling**: total weight is not preserved, so downweighting
shrinks scores toward 50 (the fail-closed direction) and the fixed action
cut-offs keep their meaning. ``macro_regime`` (cycle-wide, IC undefined),
``regime_multiplier``, disabled and weight-0 modules are pinned at 1.0.

Realized paper evidence (third input)
-------------------------------------
A module with a paper sleeve (``module/<name>``, WS1) vs the random control
(``module/control_random``) has a measured excess expectancy
(``pilots/paper_outcomes.py``). It is shrunk toward 0 by ``n / (n +
DYNAMIC_WEIGHTS_PAPER_PRIOR_N)`` (default 30) and mapped by :func:`paper_factor`
to ``1 + 0.25 * clip(shrunk / 0.01, -1, 1)`` (range 0.75-1.25), then blended with
fixed weight 0.4 into the gate/IC multiplier. No sleeve / below-min-n / failed
read -> the input is excluded and the blend is exactly the gate/IC blend
(graduated degrade). It can upweight (above 1.0) only when positive. Like the
other inputs it is recorded every cycle but applied only in mode ``on``.

Smoothing and state
-------------------
An EMA (alpha 0.3) on the proposed multiplier, updated at most once per ET
trading day (no catch-up for missed days), persisted atomically to
``OUTPUT_DIR/dynamic_signal_weights_state.json`` (never on a synthetic cycle;
re-seeded from the last snapshot's decision block when the file is lost). If
the evidence cannot be read, the last good vector is held for up to 3 trading
days (``stale``), then every multiplier is 1.0 (``unavailable``) and the EMA
memory resets to 1.0 so it never snaps back. Nothing here raises into a cycle.

Resolver
--------
:func:`resolve_effective_weights` is the one place weights are resolved:
base ``SIGNAL_WEIGHTS`` -> ``resolve_regime_weights`` -> x multiplier (``on``
only). ``SignalAggregator`` calls it whenever it was built without explicit
weights, so the daemon, the per-ticker fallback, the advisory path, the metrics
API and the MCP server all score with the same vector. In ``off`` / ``shadow``
it returns today's regime-resolved weights unchanged.

Scope limits (also carried in every decision block's ``scope_notes``).
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

__all__ = [
    "MODE_OFF",
    "MODE_SHADOW",
    "MODE_ON",
    "module_ic_stats",
    "MODULE_DEFINITION_CUTOVERS",
    "newey_west_t",
    "naive_t",
    "gate_factor",
    "compute_weight_multipliers",
    "gate_evidence",
    "refresh_daily_decision",
    "resolve_effective_weights",
    "entry_context_fields",
    "closes_from_tech_raw",
    "state_path",
]

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"

#: Gate-prior factors (plan §2). Unknown evidence never upweights.
GATE_FACTORS: Dict[str, float] = {
    "deployable": 1.0,
    "failed": 0.5,
    "never_validated": 0.75,
    "unknown": 0.75,
}
#: A proxy (blend-strategy) verdict sits halfway between its factor and this.
PROXY_ANCHOR: float = 0.75
#: Upper multiplier bound; reachable only from a mature, positive IC.
MAX_MULTIPLIER: float = 1.25
#: IC factor = 1 + IC_FACTOR_SPAN * clip(t_NW / IC_T_SCALE, -1, 1).
IC_FACTOR_SPAN: float = 0.5
IC_T_SCALE: float = 2.0
#: n_eff below this -> "immature"; also the prior strength in lam = K/(K+n_eff).
MIN_N_EFF: float = 6.0
PRIOR_STRENGTH: float = 6.0
#: Fewer names than this in a day's cross-section -> that day's IC is undefined.
MIN_CROSS_SECTION: int = 15
#: A day's score (or return) cross-section with std below this is "constant".
_DEGENERATE_STD: float = 1e-9
#: EMA smoothing of the proposed multiplier.
EMA_ALPHA: float = 0.3
#: Realized paper evidence (third input; pilots/paper_outcomes.py). A module
#: sleeve's excess expectancy over the random control, shrunk toward 0 by
#: n / (n + DYNAMIC_WEIGHTS_PAPER_PRIOR_N), maps to
#: ``paper_factor = 1 + PAPER_FACTOR_SPAN * clip(shrunk_excess / PAPER_EXCESS_SCALE, -1, 1)``
#: -- i.e. within [0.75, 1.25]; a +1.0% per-trade shrunk excess saturates it. It is
#: blended in with fixed weight PAPER_BLEND_WEIGHT (the gate/IC blend keeps the rest)
#: so evidence this noisy can never dominate; with no measurable sleeve the input is
#: excluded and the blend is exactly the gate/IC blend.
PAPER_FACTOR_SPAN: float = 0.25
PAPER_EXCESS_SCALE: float = 0.01
PAPER_BLEND_WEIGHT: float = 0.4
DEFAULT_PAPER_PRIOR_N: float = 30.0
#: Evidence failure: hold the last good vector this many trading days.
STALE_TRADING_DAYS: int = 3

#: Modules pinned at 1.0 regardless of evidence, with the reason shown.
PINNED_MODULES: Dict[str, str] = {
    "macro_regime": "pinned: cycle-wide regime score (same for every symbol), so its cross-sectional IC is undefined",
    "regime_multiplier": "pinned: sizing-only module (weight must stay 0)",
}

#: Module -> ISO date its RAW score definition last changed. The live IC
#: (:func:`module_ic_stats`) ignores that module's panel rows dated before it,
#: so one IC window never blends two score definitions (the module reads
#: ``immature`` until enough post-cut-over days mature -- correct, not a gap).
#: * edge_garch: its realized Edge Ratio half started scoring on 2026-11-22
#:   (#1284) and was redefined on 2026-11-23 (model trades only, unmeasurable
#:   holds skipped, minimum 10 trades, shrinkage toward 1.0). The cut-over is
#:   2026-11-24, the first session AFTER that change deploys: the score panel
#:   keeps the first row written per day, so 2026-11-23 rows may predate it.
#: The point-in-time replay (validation/dynamic_weights_replay.py) does not
#: read the live panel: it recomputes raw scores from its own replay data, with
#: edge_garch's ``edge_ratio`` NaN (scripts/refresh_validations.py), so these
#: cut-overs do not apply there.
MODULE_DEFINITION_CUTOVERS: Dict[str, str] = {"edge_garch": "2026-11-24"}

STATE_FILENAME = "dynamic_signal_weights_state.json"
STATE_VERSION = 1

SCOPE_NOTES: List[str] = [
    "Live IC is a cross-sectional rank IC of each module's raw score against the forward "
    "close-to-close return; it measures ranking power within the current universe, not "
    "the module's marginal value inside the blend.",
    "The gate prior is a module's standalone deployability verdict (often PBO-driven); it is "
    "a weak prior that fades as live IC matures (lam = 6 / (6 + n_eff)).",
    "No rescaling: total weight is not preserved, so downweighting shrinks scores toward 50.",
    "macro_regime and regime_multiplier are pinned at 1.0; disabled and weight-0 modules too.",
    "The point-in-time replay (Workstream C) validates the IC-only schedule; the gate prior "
    "cannot be replayed point-in-time, and the replay excludes news_catalyst, lgbm_ranker, "
    "forecast_alignment and sector_quality_rank.",
]


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, (bool, np.bool_)):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _round(value: Optional[float], nd: int = 4) -> Optional[float]:
    return None if value is None else round(float(value), nd)


def current_mode() -> str:
    try:
        from settings import settings

        mode = str(getattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_MODE", MODE_OFF) or "").strip().lower()
    except Exception:  # noqa: BLE001
        return MODE_OFF
    return mode if mode in (MODE_OFF, MODE_SHADOW, MODE_ON) else MODE_OFF


def _safe_mode() -> str:
    """current_mode() that can never raise (it already never does)."""
    try:
        return current_mode()
    except Exception:  # noqa: BLE001
        return MODE_OFF


def state_path() -> Path:
    from settings import settings

    return Path(settings.OUTPUT_DIR) / STATE_FILENAME


def _nyse_holidays(start: date, end: date) -> List[date]:
    try:
        import holidays

        cal = holidays.NYSE(years=range(start.year, end.year + 1))
        return [d for d in cal if start <= d <= end]
    except Exception:  # noqa: BLE001 -- no calendar: weekdays only
        return []


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in _nyse_holidays(day, day)


def trading_days_between(start: date, end: date) -> int:
    """Trading days in ``(start, end]`` (0 when ``end <= start``)."""
    if end <= start:
        return 0
    from datetime import timedelta

    s = start + timedelta(days=1)
    e = end + timedelta(days=1)
    hol = [np.datetime64(d) for d in _nyse_holidays(s, end)]
    return int(np.busday_count(np.datetime64(s), np.datetime64(e), holidays=hol))


def _et_date(now_utc: datetime) -> date:
    from shared.market_hours import et_session_date

    return et_session_date(now_utc)


# ---------------------------------------------------------------------------
# Live IC (shared by the live path and the point-in-time replay)
# ---------------------------------------------------------------------------
def naive_t(x: Iterable[float]) -> Optional[float]:
    """Mean / (std / sqrt(n)) ignoring autocorrelation. None when undefined."""
    arr = np.asarray([v for v in x if v is not None and math.isfinite(v)], dtype=float)
    n = arr.size
    if n < 2:
        return None
    sd = float(arr.std(ddof=1))
    if sd < 1e-12:
        return None
    return float(arr.mean() / (sd / math.sqrt(n)))


def newey_west_t(x: Iterable[float], lag: int) -> Tuple[Optional[float], Optional[float]]:
    """``(t, se)`` of the mean of ``x`` with a Newey-West (Bartlett) SE.

    ``var(mean) = (gamma_0 + 2 * sum_{l=1..L} (1 - l/(L+1)) * gamma_l) / n``,
    with ``gamma_l = sum_t e_t e_{t-l} / n``. ``(None, None)`` when ``n < 2``
    or the SE is degenerate (never a fabricated t).
    """
    arr = np.asarray([v for v in x if v is not None and math.isfinite(v)], dtype=float)
    n = arr.size
    if n < 2:
        return None, None
    lag = max(0, min(int(lag), n - 1))
    e = arr - arr.mean()
    var = float(np.dot(e, e)) / n
    for lg in range(1, lag + 1):
        gamma = float(np.dot(e[lg:], e[:-lg])) / n
        var += 2.0 * (1.0 - lg / (lag + 1.0)) * gamma
    var_mean = var / n
    if not math.isfinite(var_mean) or var_mean <= 0:
        return None, None
    se = math.sqrt(var_mean)
    if se < 1e-12:
        return None, None
    return float(arr.mean() / se), se


def _forward_returns(closes: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """Close-to-close forward ``horizon``-row return. A missing or
    non-positive close at either end is NaN (the pair is dropped), never 0."""
    c = closes.apply(pd.to_numeric, errors="coerce").astype(float)
    c = c.where(c > 0)
    return c.shift(-horizon) / c - 1.0


def _normalize_closes(closes: pd.DataFrame) -> pd.DataFrame:
    if closes is None or not isinstance(closes, pd.DataFrame) or closes.empty:
        return pd.DataFrame()
    idx = pd.to_datetime(closes.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert("America/New_York").tz_localize(None)
    out = closes.copy()
    out.index = idx.normalize()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    out.columns = [str(c).upper() for c in out.columns]
    return out


def _usable_closes(closes: pd.DataFrame, as_of: Any, min_cross_section: int) -> pd.DataFrame:
    """Normalized closes cut to ``as_of``, minus rows with fewer than
    ``min_cross_section`` real closes (a half-empty bar row -- a holiday or a
    late vendor day -- would otherwise shift the row-based horizon)."""
    c = _normalize_closes(closes)
    if as_of is not None and not c.empty:
        c = c.loc[c.index <= pd.Timestamp(as_of).normalize()]
    if c.empty:
        return c
    numeric = c.apply(pd.to_numeric, errors="coerce")
    return c.loc[(numeric > 0).sum(axis=1) >= int(min_cross_section)]


def daily_ic_series(
    module_panel: pd.DataFrame,
    closes: pd.DataFrame,
    horizon: int,
    *,
    as_of: Any = None,
    min_cross_section: int = MIN_CROSS_SECTION,
) -> Tuple[pd.Series, pd.Series]:
    """``(ic, matured)`` for ONE module's long panel rows.

    ``ic`` is indexed by matured panel dates (NaN where the day's IC is
    undefined: fewer than ``min_cross_section`` paired names, or a ~constant
    score/return cross-section). ``matured`` lists every panel date whose
    ``horizon`` has matured by ``as_of`` (closes after ``as_of`` are ignored).
    """
    c = _usable_closes(closes, as_of, min_cross_section)
    if c.empty or module_panel is None or module_panel.empty:
        empty = pd.Series(dtype=float)
        return empty, empty
    fwd = _forward_returns(c, horizon)
    matured_idx = c.index[: max(0, len(c.index) - horizon)]
    p = module_panel.copy()
    p["trading_date"] = pd.to_datetime(p["trading_date"]).dt.normalize()
    p["symbol"] = p["symbol"].astype(str).str.upper()
    scores = p.pivot_table(index="trading_date", columns="symbol", values="raw_score", aggfunc="first")
    dates = scores.index.intersection(matured_idx).sort_values()
    if len(dates) == 0:
        empty = pd.Series(dtype=float)
        return empty, empty
    S = scores.loc[dates].astype(float)
    F = fwd.reindex(index=dates, columns=S.columns)
    return _rank_ic_rows(S, F, min_cross_section), pd.Series(1.0, index=dates)


def _rank_ic_rows(S: pd.DataFrame, F: pd.DataFrame, min_cross_section: int = MIN_CROSS_SECTION) -> pd.Series:
    """Per-row Spearman rank IC of scores ``S`` against forward returns ``F``
    (same index and columns). NaN where the row is undefined: fewer than
    ``min_cross_section`` paired names, or a ~constant score/return
    cross-section. The one definition shared by :func:`daily_ic_series` (live)
    and the point-in-time replay (``validation/dynamic_weights_replay.py``)."""
    mask = S.notna() & F.notna()
    Sv = S.where(mask)
    Fv = F.where(mask)
    n = mask.sum(axis=1)
    s_std = Sv.std(axis=1, ddof=0)
    f_std = Fv.std(axis=1, ddof=0)
    defined = (n >= int(min_cross_section)) & (s_std > _DEGENERATE_STD) & (f_std > _DEGENERATE_STD)
    rS = Sv.rank(axis=1)
    rF = Fv.rank(axis=1)
    rS = rS.sub(rS.mean(axis=1), axis=0)
    rF = rF.sub(rF.mean(axis=1), axis=0)
    num = (rS * rF).sum(axis=1)
    den = np.sqrt((rS ** 2).sum(axis=1) * (rF ** 2).sum(axis=1))
    with np.errstate(invalid="ignore", divide="ignore"):
        ic = num / den
    ic = ic.where(defined & (den > 1e-12))
    return ic.astype(float)


def module_ic_stats(
    panel: pd.DataFrame,
    closes: pd.DataFrame,
    horizon: int = 10,
    window: int = 120,
    *,
    as_of: Any = None,
    min_cross_section: int = MIN_CROSS_SECTION,
    modules: Optional[Iterable[str]] = None,
    definition_cutovers: Optional[Mapping[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Live IC evidence per module.

    Parameters
    ----------
    panel:
        Long frame ``[trading_date, symbol, module, raw_score]`` (raw scores,
        pre-weight; ``data/signal_score_panel_store.py``).
    closes:
        Wide daily closes, index = session dates, columns = symbols. Rows after
        ``as_of`` are ignored, and a missing bar drops the pair (never a 0
        return). No forward fill.
    horizon, window:
        Forward-return horizon (trading rows) and the number of most recent
        matured panel dates with a DEFINED IC used (undefined days are
        skipped, not counted). Closes rows with fewer than
        ``min_cross_section`` real closes are dropped first.
    as_of:
        The decision date; defaults to the last closes date. A panel date is
        used only if its ``horizon``-row-later close is on or before it.
    modules:
        Modules to report (default: every module in ``panel``). A requested
        module with no panel rows is ``unavailable``.
    definition_cutovers:
        ``{module: ISO date}`` (default :data:`MODULE_DEFINITION_CUTOVERS`).
        A listed module's panel rows dated before its cut-over are ignored, so
        its window never blends two score definitions; its record carries
        ``"definition_cutover"``. A module whose rows all predate the cut-over
        reads ``immature`` (n_days 0), not ``unavailable``.

    Returns ``{module: {"status", "mean_ic", "t_nw", "se_nw", "t_naive",
    "n_days", "n_eff", "n_matured_days", "n_undefined_days", "horizon_days",
    "window_days"}}`` (+ ``"definition_cutover"`` for a cut-over module).
    ``status``: ``ok`` | ``immature`` (n_eff < 6) |
    ``undefined`` (every matured day undefined -- constant scores or a
    cross-section under 15) | ``unavailable`` (no panel rows). Unmeasured
    numbers are ``None``, never 0.
    """
    horizon = int(horizon)
    window = int(window)
    out: Dict[str, Dict[str, Any]] = {}
    if panel is None or not isinstance(panel, pd.DataFrame):
        panel = pd.DataFrame(columns=["trading_date", "symbol", "module", "raw_score"])
    present = [str(m) for m in panel["module"].dropna().unique()] if not panel.empty else []
    wanted = list(modules) if modules is not None else present
    base = _base_ic_record(horizon, window)
    _raw = _normalize_closes(closes)
    if as_of is not None and not _raw.empty:
        _raw = _raw.loc[_raw.index <= pd.Timestamp(as_of).normalize()]
    thin_only = (not _raw.empty) and _usable_closes(closes, as_of, min_cross_section).empty
    cutovers = MODULE_DEFINITION_CUTOVERS if definition_cutovers is None else definition_cutovers
    for module in wanted:
        rec = dict(base)
        sub = panel[panel["module"] == module] if not panel.empty else panel
        if sub is None or sub.empty:
            rec["status"] = "unavailable"
            out[module] = rec
            continue
        cut = cutovers.get(module)
        if cut:
            # The module's score definition changed on ``cut``: earlier rows
            # measure a different signal and are not evidence about this one.
            rec["definition_cutover"] = str(cut)
            days = pd.to_datetime(sub["trading_date"])
            if days.dt.tz is not None:
                days = days.dt.tz_localize(None)
            days = days.dt.normalize()
            sub = sub[(days >= pd.Timestamp(cut).normalize()).to_numpy()]
        ic, matured = daily_ic_series(
            sub, closes, horizon, as_of=as_of, min_cross_section=min_cross_section,
        )
        if len(matured) == 0:
            if thin_only:
                # Closes exist but no row has a cross-section of
                # min_cross_section names: undefined, not "not yet matured".
                rec.update(status="undefined", n_days=0, n_eff=0.0, n_matured_days=0, n_undefined_days=0)
            else:
                rec.update(status="immature", n_days=0, n_eff=0.0, n_matured_days=0, n_undefined_days=0)
            out[module] = rec
            continue
        out[module] = _fill_ic_record(rec, ic.sort_index(), window, horizon)
    return out


def _fill_ic_record(rec: Dict[str, Any], ic: pd.Series, window: int, horizon: int) -> Dict[str, Any]:
    """Fill ``rec`` (a :func:`module_ic_stats` base record) from a non-empty,
    date-sorted series of matured daily ICs (NaN = undefined day). Shared by
    the live stats and the point-in-time replay."""
    n_matured = int(len(ic))
    # The window counts DEFINED days (an undefined day carries no
    # evidence), so n_eff can reach window / horizon.
    valid = ic.dropna().iloc[-window:]
    n_days = int(len(valid))
    rec["n_matured_days"] = n_matured
    rec["n_undefined_days"] = int(ic.isna().sum())
    rec["n_days"] = n_days
    rec["n_eff"] = n_days / float(horizon)
    if n_days == 0:
        rec["status"] = "undefined"
        return rec
    values = valid.to_numpy(dtype=float)
    rec["mean_ic"] = float(values.mean())
    t_nw, se_nw = newey_west_t(values, horizon - 1)
    rec["t_nw"] = t_nw
    rec["se_nw"] = se_nw
    rec["t_naive"] = naive_t(values)
    rec["status"] = "immature" if rec["n_eff"] < MIN_N_EFF else "ok"
    return rec


def _base_ic_record(horizon: int, window: int) -> Dict[str, Any]:
    """The empty :func:`module_ic_stats` record (every unmeasured number None)."""
    return {
        "mean_ic": None, "t_nw": None, "se_nw": None, "t_naive": None,
        "n_days": None, "n_eff": None, "n_matured_days": None, "n_undefined_days": None,
        "horizon_days": int(horizon), "window_days": int(window),
    }


# ---------------------------------------------------------------------------
# Gate prior
# ---------------------------------------------------------------------------
def _blend_proxy_map() -> Dict[str, Optional[str]]:
    """Module -> the ONE small-blend Pilot strategy it is validated inside.

    Same reviewed rule as ``shared/live_weight_deployability.module_strategy_map``'s
    blend notes (a Pilot with 2-4 modules and a validation id). A module in two
    such blends with different ids maps to None (ambiguous, never guessed).
    """
    from pilots.catalog import PILOTS

    out: Dict[str, Optional[str]] = {}
    for pilot in PILOTS:
        weights = dict(pilot.weights or {})
        if 2 <= len(weights) <= 4 and pilot.validation_strategy_id:
            for module in weights:
                if module in out and out[module] != pilot.validation_strategy_id:
                    out[module] = None
                else:
                    out.setdefault(module, pilot.validation_strategy_id)
    return out


def _latest_validation_rows() -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    try:
        from validation.validation_history_store import ValidationHistoryStore

        rows = ValidationHistoryStore(readonly=True).get_latest_per_strategy()
        return (rows or {}), None
    except Exception as exc:  # noqa: BLE001
        return {}, f"validation_runs unreadable ({type(exc).__name__})"


def _gate_failures(row: Mapping[str, Any]) -> List[str]:
    try:
        from validation import thresholds as th

        pbo_max, dsr_min, sh_min, dd_max = th.PBO_MAX, th.DSR_MIN, th.NET_SHARPE_MIN, th.MAX_DRAWDOWN_MAX
    except Exception:  # noqa: BLE001
        return []
    fails = []
    pbo, dsr, sh, dd = (_finite(row.get(k)) for k in ("pbo", "dsr", "sharpe", "max_drawdown"))
    if pbo is not None and pbo >= pbo_max:
        fails.append(f"PBO {pbo:.3f} >= {pbo_max:.2f}")
    if dsr is not None and dsr <= dsr_min:
        fails.append(f"DSR {dsr:.3f} <= {dsr_min:.2f}")
    if sh is not None and sh <= sh_min:
        fails.append(f"Sharpe {sh:.2f} <= {sh_min:.2f}")
    if dd is not None and dd >= dd_max:
        fails.append(f"MaxDD {dd:.1%} >= {dd_max:.0%}")
    return fails


def gate_evidence(
    modules: Iterable[str],
    *,
    latest: Optional[Mapping[str, Mapping[str, Any]]] = None,
    reports_dir: Optional[Path] = None,
    strict: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Gate-prior evidence per module; unknown is never deployable.

    ``latest`` (tests inject it) defaults to ``validation_runs``'
    latest-per-strategy rows; a strategy missing there falls back to its
    ``reports/<id>_validation_summary.json``.

    ``strict`` (the daily refresh): when the DB gave NO rows and not one
    mapped strategy has a readable report, the gate evidence as a whole is
    lost (``get_latest_per_strategy`` turns a DB error into ``{}``), so this
    raises instead of downgrading every failed verdict to ``unknown`` (0.75
    > 0.5 would RELAX it). The caller's stale-hold path then applies.
    Otherwise never raises.
    """
    modules = list(modules)
    try:
        from shared.live_weight_deployability import _DEFAULT_REPORTS_DIR, _read_summary, module_strategy_map

        exact, _notes = module_strategy_map()
        proxies = _blend_proxy_map()
    except Exception as exc:  # noqa: BLE001
        logger.warning("dynamic_weights.gate_evidence: catalog join unavailable: %s", exc)
        return {m: _gate_record("unknown", None, False, None, None, f"catalog join unavailable ({type(exc).__name__})") for m in modules}
    db_note = None
    if latest is None:
        latest, db_note = _latest_validation_rows()
    rdir = Path(reports_dir) if reports_dir is not None else _DEFAULT_REPORTS_DIR
    out: Dict[str, Dict[str, Any]] = {}
    for m in modules:
        proxy = False
        sid = exact.get(m)
        if m not in exact:
            sid = proxies.get(m)
            proxy = sid is not None
        if sid is None:
            out[m] = _gate_record("never_validated", None, False, None, None, "never validated alone")
            continue
        row = latest.get(sid) if latest else None
        source = "validation_runs" if row else None
        if not row:
            try:
                row = _read_summary(rdir, sid)
            except Exception:  # noqa: BLE001
                row = None
            source = "reports" if row else None
        dep = row.get("deployable") if row else None
        if not isinstance(dep, bool):
            note = "verdict unknown (no readable validation run)" + (f"; {db_note}" if db_note else "")
            out[m] = _gate_record("unknown", sid, proxy, row, source, note)
            continue
        out[m] = _gate_record("deployable" if dep else "failed", sid, proxy, row, source, None)
    if strict and not latest:
        mapped = [r for r in out.values() if r.get("strategy_id")]
        if mapped and not any(r.get("source") for r in mapped):
            raise RuntimeError(
                "gate evidence unavailable: validation_runs returned no rows and no mapped "
                "strategy has a readable report" + (f" ({db_note})" if db_note else "")
            )
    return out


def _pbo_basis_of(row: Mapping[str, Any]) -> Optional[str]:
    try:
        from validation.pbo_basis import pbo_basis_of

        return pbo_basis_of(row)
    except Exception:  # noqa: BLE001 - a display label, never fatal
        return None


def _gate_record(verdict, sid, proxy, row, source, note) -> Dict[str, Any]:
    row = row or {}
    run_date = row.get("report_date") or row.get("recorded_at")
    return {
        "verdict": verdict,
        "strategy_id": sid,
        "proxy": bool(proxy),
        "pbo": _finite(row.get("pbo")),
        # Display label only (never read by the gate factor): "single_trial"
        # means that pbo is the 0.0 convention, not a measurement.
        "pbo_basis": _pbo_basis_of(row),
        "dsr": _finite(row.get("dsr")),
        "sharpe": _finite(row.get("sharpe")),
        "max_drawdown": _finite(row.get("max_drawdown")),
        "run_date": str(run_date)[:10] if run_date else None,
        "source": source,
        "note": note,
        "failures": _gate_failures(row) if verdict == "failed" else [],
    }


# ---------------------------------------------------------------------------
# Multiplier (pure)
# ---------------------------------------------------------------------------
def gate_factor(verdict: Optional[str], proxy: bool = False) -> float:
    f = GATE_FACTORS.get(str(verdict or "unknown"), GATE_FACTORS["unknown"])
    if proxy:
        f = (f + PROXY_ANCHOR) / 2.0
    return f


def paper_factor(paper: Any, prior_n: float = DEFAULT_PAPER_PRIOR_N) -> Tuple[Optional[float], str]:
    """``(factor | None, reason)`` from ``{"excess_vs_control_pct", "n_closed"}``.

    ``shrunk = excess * n / (n + prior_n)``; ``factor = 1 + 0.25 * clip(shrunk / 0.01,
    -1, 1)``. None (input excluded, never 1.0) when the excess or n is missing.
    """
    p = paper if isinstance(paper, Mapping) else {}
    ex = _finite(p.get("excess_vs_control_pct"))
    n = _finite(p.get("n_closed"))
    if ex is None or n is None or n <= 0:
        why = p.get("reason") if isinstance(p.get("reason"), str) and p.get("reason") else "no module sleeve excess"
        return None, f"paper evidence unavailable ({why}); gate/IC only"
    k = _finite(prior_n)
    k = DEFAULT_PAPER_PRIOR_N if k is None or k < 0 else k
    shrunk = ex * n / (n + k)
    f = 1.0 + PAPER_FACTOR_SPAN * max(-1.0, min(1.0, shrunk / PAPER_EXCESS_SCALE))
    return f, f"paper sleeve excess {ex:+.2%} (n {n:.0f}) shrunk to {shrunk:+.2%}; factor {f:.3f}"


def compute_weight_multipliers(
    evidence: Mapping[str, Mapping[str, Any]],
    base_weights: Mapping[str, float],
    *,
    disabled: Iterable[str] = (),
    min_multiplier: float = 0.25,
    max_multiplier: float = MAX_MULTIPLIER,
    paper_prior_n: float = DEFAULT_PAPER_PRIOR_N,
) -> Dict[str, Dict[str, Any]]:
    """Proposed (unsmoothed) multiplier per module in ``base_weights``.

    ``evidence[module] = {"gate": {"verdict", "proxy", ...}, "ic": {"status",
    "t_nw", "n_eff", ...}}``; a missing entry is unknown gate + unavailable IC.
    Returns ``{module: {"multiplier", "pinned", "gate_factor", "ic_factor",
    "lambda", "reasons"}}``. Pure: no I/O, no settings, deterministic.
    """
    off = set(disabled or ())
    lo = float(min_multiplier)
    hi = float(max_multiplier)
    out: Dict[str, Dict[str, Any]] = {}
    for module, w in base_weights.items():
        weight = _finite(w)
        ev = evidence.get(module) or {}
        gate = ev.get("gate") or {}
        ic = ev.get("ic") or {}
        pin_reason = None
        if module in PINNED_MODULES:
            pin_reason = PINNED_MODULES[module]
        elif module in off:
            pin_reason = "pinned: disabled (DISABLED_SIGNAL_MODULES)"
        elif weight is None or abs(weight) < 1e-12:
            pin_reason = "pinned: weight 0"
        if pin_reason:
            out[module] = {
                "multiplier": 1.0, "pinned": True, "gate_factor": None,
                "ic_factor": None, "lambda": None, "reasons": [pin_reason],
            }
            continue
        verdict = str(gate.get("verdict") or "unknown")
        proxy = bool(gate.get("proxy"))
        g = gate_factor(verdict, proxy)
        reasons = [_gate_reason(verdict, gate, proxy, g)]
        status = str(ic.get("status") or "unavailable")
        t_nw = _finite(ic.get("t_nw"))
        n_eff = _finite(ic.get("n_eff"))
        ic_f = None
        lam = 1.0
        if status == "ok" and t_nw is not None and n_eff is not None and n_eff > 0:
            ic_f = 1.0 + IC_FACTOR_SPAN * max(-1.0, min(1.0, t_nw / IC_T_SCALE))
            lam = PRIOR_STRENGTH / (PRIOR_STRENGTH + n_eff)
            m = lam * g + (1.0 - lam) * ic_f
            sign = "positive" if t_nw > 0 else "negative" if t_nw < 0 else "flat"
            reasons.append(f"live IC {sign} (t_NW {t_nw:+.2f}, n_eff {n_eff:.1f})")
        else:
            m = g
            reasons.append(_ic_reason(status, ic, n_eff))
        if ic.get("definition_cutover"):
            reasons.append(f"ic window starts at definition cut-over {ic['definition_cutover']}")
        # Third input: realized paper evidence (module sleeve excess vs control).
        paper_f, paper_note = paper_factor(ev.get("paper"), paper_prior_n)
        if ev.get("paper") is not None:
            reasons.append(paper_note)
        if paper_f is not None:
            m = (1.0 - PAPER_BLEND_WEIGHT) * m + PAPER_BLEND_WEIGHT * paper_f
        # Upweight only when the measured evidence agrees: at least one input
        # (live IC, realized paper) is positive and none is negative. A positive
        # paper excess must never lift a module whose live IC says to cut it, or
        # the reverse -- negative evidence never upweights.
        measured = [f for f in (ic_f, paper_f) if f is not None]
        mature_positive = any(f > 1.0 for f in measured) and not any(f < 1.0 for f in measured)
        if not mature_positive:
            m = min(m, 1.0)  # unknown / immature / negative / conflicting evidence never upweights
        m = max(lo, min(hi, m))
        out[module] = {
            "multiplier": float(m), "pinned": False, "gate_factor": float(g),
            "ic_factor": None if ic_f is None else float(ic_f),
            "paper_factor": None if paper_f is None else float(paper_f),
            "lambda": float(lam), "reasons": reasons,
        }
    return out


def _gate_reason(verdict: str, gate: Mapping[str, Any], proxy: bool, factor: float) -> str:
    sid = gate.get("strategy_id")
    via = f" via blend {sid} (proxy)" if proxy else (f" ({sid})" if sid else "")
    if verdict == "failed":
        fails = gate.get("failures") or []
        detail = f" ({'; '.join(fails)})" if fails else ""
        return f"gate failed{via}{detail}; prior {factor:.3f}"
    if verdict == "deployable":
        return f"gate deployable{via}; prior {factor:.3f}"
    if verdict == "never_validated":
        return f"never validated alone; prior {factor:.3f}"
    return f"gate verdict unknown{via}; prior {factor:.3f}"


def _ic_reason(status: str, ic: Mapping[str, Any], n_eff: Optional[float]) -> str:
    if status == "immature":
        return f"live IC immature (n_eff {0.0 if n_eff is None else n_eff:.1f} < {MIN_N_EFF:g}); gate prior only"
    if status == "undefined":
        return "live IC undefined (constant scores or cross-section < 15); gate prior only"
    if status == "ok":
        return "live IC t-stat unmeasurable; gate prior only"
    return "live IC unavailable (no panel rows); gate prior only"


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_state(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """The persisted daily state, re-seeded from the last snapshot's decision
    block when the state file is missing. None when neither exists."""
    try:
        p = path or state_path()
    except Exception:  # noqa: BLE001
        return None
    state = _read_json(p)
    if state is not None and isinstance(state.get("multipliers"), dict):
        return state
    return _reseed_from_snapshot(p.parent / "state_snapshot.json")


def _reseed_from_snapshot(snapshot_path: Path) -> Optional[Dict[str, Any]]:
    snap = _read_json(snapshot_path)
    block = (snap or {}).get("dynamic_signal_weights")
    if not isinstance(block, dict) or not isinstance(block.get("modules"), list):
        return None
    mults = {}
    for row in block["modules"]:
        if isinstance(row, dict) and row.get("module") and _finite(row.get("multiplier")) is not None:
            mults[str(row["module"])] = float(row["multiplier"])
    if not mults:
        return None
    status = block.get("status")
    good = block.get("computed_for") if status in ("ok", "partial") else block.get("last_good_for")
    return {
        "version": STATE_VERSION,
        "computed_for": block.get("computed_for"),
        "computed_at": block.get("computed_at"),
        "status": status,
        "last_good_for": good,
        "multipliers": mults,
        "modules": [],
        "reseeded_from_snapshot": True,
    }


_STATE_CACHE: Dict[str, Any] = {"key": None, "state": None}


def _cached_state() -> Optional[Dict[str, Any]]:
    try:
        p = state_path()
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except Exception:  # noqa: BLE001
        return load_state()
    if _STATE_CACHE["key"] != key:
        _STATE_CACHE["state"] = load_state(p)
        _STATE_CACHE["key"] = key
    return _STATE_CACHE["state"]


def _usable_multipliers(state: Optional[Mapping[str, Any]], today: date) -> Optional[Dict[str, float]]:
    """The multipliers to APPLY in ``on`` mode, or None (-> all 1.0)."""
    if not state or state.get("status") == "unavailable":
        return None
    good = state.get("last_good_for")
    try:
        good_d = date.fromisoformat(str(good)[:10])
    except (TypeError, ValueError):
        return None
    if trading_days_between(good_d, today) > STALE_TRADING_DAYS:
        return None
    mults = state.get("multipliers") or {}
    out = {}
    for k, v in mults.items():
        f = _finite(v)
        if f is not None:
            out[str(k)] = f
    return out


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------
def resolve_effective_weights(
    market_regime: Any,
    *,
    base_weights: Optional[Mapping[str, float]] = None,
    regime_weights: Optional[Mapping[str, Mapping[str, float]]] = None,
    mode: Optional[str] = None,
    state: Optional[Mapping[str, Any]] = None,
    today: Optional[date] = None,
) -> Tuple[Dict[str, float], Dict[str, Any]]:
    """``(weights, info)`` -- the weights the aggregator applies this cycle.

    base ``SIGNAL_WEIGHTS`` (or ``base_weights``) -> ``resolve_regime_weights``
    -> x multiplier. In ``off`` / ``shadow`` the regime-resolved weights are
    returned exactly as the aggregator resolved them before this module
    existed. In ``on`` with no usable state (missing, ``unavailable``, or last
    good older than 3 trading days) every multiplier is 1.0. Never raises.
    """
    from settings import settings
    from signals.aggregator import resolve_regime_weights

    base = settings.SIGNAL_WEIGHTS if base_weights is None else base_weights
    rw = settings.REGIME_SIGNAL_WEIGHTS if regime_weights is None else regime_weights
    resolved = resolve_regime_weights(market_regime, rw, base)
    mode = current_mode() if mode is None else mode
    if mode != MODE_ON:
        return resolved, {"mode": mode, "applied": False, "status": None}
    try:
        today = today or _et_date(datetime.now(timezone.utc))
        st = _cached_state() if state is None else state
        mults = _usable_multipliers(st, today)
        if mults is None:
            return dict(resolved), {"mode": mode, "applied": False,
                                    "status": "unavailable" if st is None else (st.get("status") or "unavailable")}
        out: Dict[str, float] = {}
        for k, w in resolved.items():
            m = mults.get(k, 1.0)
            if k in PINNED_MODULES:
                m = 1.0
            fw = _finite(w)
            out[k] = (fw * m) if fw is not None else w
        return out, {"mode": mode, "applied": True, "status": st.get("status") if st else None,
                     "multipliers": {k: mults.get(k, 1.0) for k in resolved}}
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("resolve_effective_weights failed (%s); using regime-resolved weights", exc)
        return dict(resolved), {"mode": mode, "applied": False, "status": "unavailable"}


# ---------------------------------------------------------------------------
# Daily refresh (StrategyEvalStep calls this once per cycle)
# ---------------------------------------------------------------------------
def closes_from_tech_raw(tech_raw: Optional[Mapping[str, Any]]) -> pd.DataFrame:
    """Wide closes frame from ``ctx.tech_raw`` (symbol -> OHLCV DataFrame)."""
    cols = {}
    for sym, df in (tech_raw or {}).items():
        try:
            if df is None or getattr(df, "empty", True):
                continue
            col = "Close" if "Close" in df.columns else ("close" if "close" in df.columns else None)
            if col is None:
                continue
            s = pd.to_numeric(df[col], errors="coerce")
            idx = pd.to_datetime(s.index)
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_convert("America/New_York").tz_localize(None)
            s.index = idx.normalize()
            s = s[~s.index.duplicated(keep="last")]
            cols[str(sym).upper()] = s
        except Exception:  # noqa: BLE001 -- one bad symbol never breaks the frame
            continue
    if not cols:
        return pd.DataFrame()
    return pd.DataFrame(cols).sort_index()


def _default_panel_loader(start: date, end: date, modules: List[str]) -> pd.DataFrame:
    from data.signal_score_panel_store import PANEL_COLUMNS, SignalScorePanelStore

    from sqlalchemy import inspect as _sa_inspect

    from data.signal_score_panel_store import SignalModuleScoreDaily

    store = SignalScorePanelStore(readonly=True)
    if not _sa_inspect(store.engine).has_table(SignalModuleScoreDaily.__tablename__):
        # Nothing written yet (first cycles after deploy): an empty panel,
        # not an evidence failure. Any other read error still raises.
        return pd.DataFrame(columns=PANEL_COLUMNS)
    return store.read_panel(start, end, modules, raise_on_error=True)


def _registered_modules() -> Optional[set]:
    try:
        import signals  # noqa: F401
        from signals.registry import global_registry

        return set(global_registry.get_all())
    except Exception:  # noqa: BLE001
        return None


def _decision_block(
    state: Mapping[str, Any],
    *,
    mode: str,
    base: Mapping[str, float],
    today: date,
    applied_state: Optional[Mapping[str, Any]] = None,
    applied_state_given: bool = False,
) -> Dict[str, Any]:
    """The snapshot ``dynamic_signal_weights`` block (plan §6) from state.

    ``proposed_weight`` / ``multiplier`` come from ``state`` (this cycle's
    decision); ``applied`` / ``applied_weight`` from ``applied_state`` -- the
    state the aggregator's resolver actually reads (the persisted file). They
    differ when ``state`` was not persisted (synthetic cycle, failed write).
    """
    mults = state.get("multipliers") or {}
    raw = state.get("raw_multipliers") or {}
    per = {str(r.get("module")): r for r in (state.get("modules") or []) if isinstance(r, dict)}
    usable = _usable_multipliers(applied_state if applied_state_given else state, today)
    applying = mode == MODE_ON and usable is not None
    rows = []
    for module, w in base.items():
        bw = _finite(w)
        rec = per.get(module, {})
        pinned = bool(rec.get("pinned")) or module in PINNED_MODULES
        m = 1.0 if pinned else _finite(mults.get(module))
        if state.get("status") == "unavailable":
            m = 1.0
        proposed = None if (bw is None or m is None) else bw * m
        applied_m = (usable.get(module, 1.0) if not pinned else 1.0) if applying else 1.0
        rows.append({
            "module": module,
            "base_weight": bw,
            "proposed_weight": _round(proposed),
            "applied_weight": _round(None if bw is None else bw * applied_m),
            "multiplier": _round(m),
            "raw_multiplier": _round(_finite(raw.get(module))),
            "pinned": pinned,
            "gate": rec.get("gate"),
            "ic": rec.get("ic"),
            "lambda": _round(_finite(rec.get("lambda"))),
            "paper": rec.get("paper"),
            "reasons": list(rec.get("reasons") or ([PINNED_MODULES[module]] if module in PINNED_MODULES else [])),
        })
    return {
        "mode": mode,
        "computed_for": state.get("computed_for"),
        "computed_at": state.get("computed_at"),
        "last_good_for": state.get("last_good_for"),
        "status": state.get("status"),
        "applied": applying,
        "error": state.get("error"),
        "ema_alpha": EMA_ALPHA,
        "bounds": state.get("bounds"),
        "scope_notes": list(SCOPE_NOTES),
        "modules": rows,
    }


def refresh_daily_decision(
    closes: Optional[pd.DataFrame],
    *,
    market_regime: Any = "",
    persist: bool = True,
    now: Optional[datetime] = None,
    mode: Optional[str] = None,
    panel_loader: Optional[Callable[[date, date, List[str]], pd.DataFrame]] = None,
    gate_loader: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    paper_loader: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    base_weights: Optional[Mapping[str, float]] = None,
    disabled: Optional[Iterable[str]] = None,
    path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Update (at most once per ET trading day) and return the decision block.

    ``None`` in ``off`` mode. Never raises: an evidence failure holds the last
    good vector up to 3 trading days (``stale``), then 1.0 (``unavailable``).
    ``persist=False`` (synthetic cycles) computes without writing state.
    """
    mode = _safe_mode() if mode is None else mode
    try:
        from settings import settings
        from signals.aggregator import resolve_regime_weights

        if mode == MODE_OFF:
            return None
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        today = _et_date(now)
        p = path or state_path()
        base_flat = dict(settings.SIGNAL_WEIGHTS if base_weights is None else base_weights)
        base = dict(resolve_regime_weights(str(market_regime or ""), settings.REGIME_SIGNAL_WEIGHTS, base_flat))
        registered = _registered_modules()
        if registered is not None and base_weights is None:
            base = {k: v for k, v in base.items() if k in registered}
        off = set(settings.DISABLED_SIGNAL_MODULES if disabled is None else disabled)
        state = load_state(p)

        due = state is None or state.get("computed_for") != today.isoformat()
        if due and state is not None and not is_trading_day(today) and state.get("status") in ("ok", "partial"):
            due = False  # weekends/holidays: keep the last trading day's vector
        if state is not None and state.get("status") not in ("ok", "partial"):
            due = True  # retry a failed/stale day every cycle
        if state is not None and state.get("reseeded_from_snapshot"):
            due = True  # a reseeded state has no per-module evidence: rebuild it now
        if not due:
            return _decision_block(state, mode=mode, base=base, today=today,
                                   applied_state=load_state(p), applied_state_given=True)

        new_state = _compute_state(
            closes, today=today, now=now, base=base, off=off, prev=state,
            panel_loader=panel_loader, gate_loader=gate_loader,
            min_mult=float(settings.DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER),
            horizon=int(settings.DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS),
            window=int(settings.DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS),
            paper_loader=paper_loader,
            paper_prior_n=float(settings.DYNAMIC_WEIGHTS_PAPER_PRIOR_N),
        )
        if persist:
            try:
                _atomic_write_json(p, new_state)
            except Exception as exc:  # noqa: BLE001
                logger.warning("dynamic_weights: state write failed: %s", exc)
        # "applied" reflects what the resolver will read from disk, not the
        # (possibly unpersisted) new state.
        return _decision_block(new_state, mode=mode, base=base, today=today,
                               applied_state=load_state(p), applied_state_given=True)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("dynamic_weights.refresh_daily_decision failed: %s", exc)
        return {"mode": mode or _safe_mode(), "status": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:300],
                "applied": False, "scope_notes": list(SCOPE_NOTES), "modules": []}


def _default_paper_loader(modules: List[str]) -> Dict[str, Dict[str, Any]]:
    """``{module: {"n_closed", "excess_vs_control_pct", "strategy_id", "reason"}}``
    from the module sleeves in :func:`pilots.paper_outcomes.compute_paper_outcomes`.
    Modules without a sleeve are absent. ``{}`` on any failure (the paper input
    simply drops out of the blend -- it is never fabricated)."""
    try:
        from pilots.paper_outcomes import compute_paper_outcomes

        out = compute_paper_outcomes(include_kelly_pace=False)
        if out.get("error"):
            return {}
        wanted = set(modules)
        res: Dict[str, Dict[str, Any]] = {}
        for rec in out.get("modules") or []:
            sleeve = rec.get("sleeve")
            if rec.get("module") in wanted and isinstance(sleeve, dict):
                res[rec["module"]] = {
                    "strategy_id": sleeve.get("strategy_id"),
                    "n_closed": sleeve.get("n_closed"),
                    "excess_vs_control_pct": sleeve.get("excess_vs_control_pct"),
                    "reason": sleeve.get("reason"),
                }
        return res
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("dynamic_weights: paper evidence unavailable (%s)", exc)
        return {}


def _compute_state(closes, *, today, now, base, off, prev, panel_loader, gate_loader,
                   min_mult, horizon, window, paper_loader=None,
                   paper_prior_n: float = DEFAULT_PAPER_PRIOR_N) -> Dict[str, Any]:
    from datetime import timedelta

    modules = list(base)
    prev_mults = dict((prev or {}).get("multipliers") or {})
    bounds = {"min": min_mult, "max": MAX_MULTIPLIER}
    try:
        # Evidence. Closes are cut to the last COMPLETED session: before
        # today's 16:00 ET close, today's (still forming) bar is not used.
        from shared.market_hours import has_regular_session_closed

        as_of = today if has_regular_session_closed(now) else today - timedelta(days=1)
        lookback_start = today - timedelta(days=int((window + horizon) * 1.6) + 30)
        loader = panel_loader or _default_panel_loader
        panel = loader(lookback_start, today, modules)
        closes = closes if isinstance(closes, pd.DataFrame) else pd.DataFrame()
        if panel is not None and not panel.empty:
            _check_closes_usable(closes, today)
        ic = module_ic_stats(panel, closes, horizon, window, as_of=as_of, modules=modules)
        gates = (gate_loader or (lambda ms: gate_evidence(ms, strict=True)))(modules)
        evidence = {m: {"gate": gates.get(m) or {}, "ic": ic.get(m) or {}} for m in modules}
        try:
            papers = (paper_loader or _default_paper_loader)(modules) or {}
        except Exception as exc:  # noqa: BLE001 -- a missing input degrades, never fails the cycle
            logger.warning("dynamic_weights: paper loader failed (%s)", exc)
            papers = {}
        for m in modules:
            if isinstance(papers.get(m), dict):
                evidence[m]["paper"] = papers[m]
        proposed = compute_weight_multipliers(
            evidence, base, disabled=off, min_multiplier=min_mult, paper_prior_n=paper_prior_n,
        )
    except Exception as exc:  # noqa: BLE001 -- evidence failure
        logger.warning("dynamic_weights: evidence unavailable (%s)", exc)
        return _failure_state(prev, today=today, now=now, error=f"{type(exc).__name__}: {exc}", bounds=bounds)

    smoothed: Dict[str, float] = {}
    rows = []
    for m in modules:
        rec = proposed[m]
        raw = rec["multiplier"]
        if rec["pinned"]:
            sm = 1.0
        else:
            prior = _finite(prev_mults.get(m))
            # First-ever value: the EMA starts from neutral 1.0, so a new
            # module (or a fresh install) ramps instead of jumping.
            sm = EMA_ALPHA * raw + (1.0 - EMA_ALPHA) * (1.0 if prior is None else prior)
            if prior is not None and (evidence[m]["gate"] or {}).get("verdict") == "unknown":
                # Lost/unknown gate evidence never RAISES a module above its
                # previous smoothed multiplier (a failed 0.5 must not drift to 0.75).
                sm = min(sm, prior)
            sm = max(min_mult, min(MAX_MULTIPLIER, sm))
        smoothed[m] = float(sm)
        g = evidence[m]["gate"]
        i = evidence[m]["ic"]
        pp = evidence[m].get("paper")
        rows.append({
            "module": m,
            "pinned": rec["pinned"],
            "paper": None if (rec["pinned"] or pp is None) else {
                "strategy_id": pp.get("strategy_id"),
                "n_closed": pp.get("n_closed"),
                "excess_vs_control_pct": _round(_finite(pp.get("excess_vs_control_pct")), 6),
                "prior_n": paper_prior_n,
                "factor": _round(rec.get("paper_factor")),
                "reason": pp.get("reason"),
            },
            "lambda": rec["lambda"],
            "reasons": rec["reasons"],
            "gate": None if rec["pinned"] and m in PINNED_MODULES else {
                "verdict": g.get("verdict"), "strategy_id": g.get("strategy_id"),
                "proxy": bool(g.get("proxy")), "pbo": _round(_finite(g.get("pbo"))),
                "pbo_basis": g.get("pbo_basis"),
                "dsr": _round(_finite(g.get("dsr"))), "sharpe": _round(_finite(g.get("sharpe"))),
                "max_drawdown": _round(_finite(g.get("max_drawdown"))), "run_date": g.get("run_date"),
                "source": g.get("source"), "factor": _round(rec["gate_factor"]),
            },
            "ic": {
                "status": i.get("status") or "unavailable", "mean_ic": _round(_finite(i.get("mean_ic"))),
                "t_nw": _round(_finite(i.get("t_nw")), 3), "n_days": i.get("n_days"),
                "n_eff": _round(_finite(i.get("n_eff")), 2), "horizon_days": horizon,
                "factor": _round(rec["ic_factor"]),
                **({"definition_cutover": i["definition_cutover"]} if i.get("definition_cutover") else {}),
            },
        })
    unknown_gate = any((not r["pinned"]) and (r["gate"] or {}).get("verdict") == "unknown" for r in rows)
    status = "partial" if unknown_gate else "ok"
    return {
        "version": STATE_VERSION,
        "computed_for": today.isoformat(),
        "computed_at": now.astimezone(timezone.utc).isoformat(),
        "status": status,
        "last_good_for": today.isoformat(),
        "error": None,
        "bounds": bounds,
        "multipliers": smoothed,
        "raw_multipliers": {m: float(proposed[m]["multiplier"]) for m in modules},
        "modules": rows,
    }


def _previous_trading_day(day: date) -> date:
    from datetime import timedelta

    d = day - timedelta(days=1)
    for _ in range(15):
        if is_trading_day(d):
            return d
        d -= timedelta(days=1)
    return d


def _check_closes_usable(closes: pd.DataFrame, today: date) -> None:
    """Raise (-> the stale-hold path) when the panel has rows but the closes
    cannot measure an IC honestly: fewer than MIN_CROSS_SECTION symbols, or a
    last bar older than the previous trading day (a stale or degraded fetch
    would otherwise be locked in as an ``ok`` day)."""
    c = _normalize_closes(closes)
    if c.empty or c.shape[1] < MIN_CROSS_SECTION:
        raise RuntimeError(
            f"closes unusable: {0 if c.empty else c.shape[1]} symbol(s) < {MIN_CROSS_SECTION}"
        )
    last = c.index.max().date()
    need = _previous_trading_day(today)
    if last < need:
        raise RuntimeError(f"closes stale: last bar {last} older than previous trading day {need}")


def _failure_state(prev, *, today, now, error, bounds) -> Dict[str, Any]:
    prev = dict(prev or {})
    good = prev.get("last_good_for")
    held = False
    try:
        held = good is not None and trading_days_between(date.fromisoformat(str(good)[:10]), today) <= STALE_TRADING_DAYS \
            and prev.get("status") != "unavailable"
    except (TypeError, ValueError):
        held = False
    if held:
        out = dict(prev)
        out.update(status="stale", error=error[:300], last_attempt_at=now.astimezone(timezone.utc).isoformat())
        return out
    mults = {k: 1.0 for k in (prev.get("multipliers") or {})}
    return {
        "version": STATE_VERSION,
        "computed_for": prev.get("computed_for"),
        "computed_at": prev.get("computed_at"),
        "status": "unavailable",
        "last_good_for": good,
        "error": error[:300],
        "bounds": bounds,
        # EMA memory resets to 1.0 so a recovery ramps from neutral, never snaps.
        "multipliers": mults,
        "raw_multipliers": {},
        "modules": [dict(r, reasons=["evidence unavailable; multiplier 1.0"]) for r in (prev.get("modules") or [])
                    if isinstance(r, dict)],
        "last_attempt_at": now.astimezone(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Paper entry context
# ---------------------------------------------------------------------------
def entry_context_fields(regime: Any = "") -> Dict[str, Any]:
    """``signal_weights_mode`` + the APPLIED multiplier map (``on`` only; None
    otherwise, when every applied multiplier is 1.0 by construction)."""
    try:
        mode = current_mode()
        _w, info = resolve_effective_weights(regime, mode=mode)
        mults = info.get("multipliers") if info.get("applied") else None
        return {
            "signal_weights_mode": mode,
            "signal_weight_multipliers_applied": (
                {k: round(float(v), 4) for k, v in mults.items()} if mults else None
            ),
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("entry_context_fields failed: %s", exc)
        return {"signal_weights_mode": None, "signal_weight_multipliers_applied": None}
